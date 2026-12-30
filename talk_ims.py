#!/usr/bin/env python3
"""Use an ISP's IMS voice line as a SIP trunk in UniFi Talk.

Runs as root on the UniFi gateway. README.md explains the setup and lists what gets changed.
"""

import argparse
import configparser
import filecmp
import http.client
import ipaddress
import json
import os
import re
import select
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import namedtuple
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs
from xml.sax.saxutils import quoteattr

VERSION = "1.2.0"

HOME = "/data/talk-ims"
STATE_PATH = HOME + "/state.json"
SCRIPT_PATH = HOME + "/talk_ims.py"
UNIT_DIR = "/etc/systemd/system"
XML_CURL = "/etc/freeswitch/autoload_configs/xml_curl.conf.xml"
MODULES = "/etc/freeswitch/autoload_configs/modules.conf.xml"

# Where FreeSWITCH asks Talk what to do with a call, and the short code helper in front of it.
TALK_DIALPLAN = "http://127.0.0.1:3423/api/pbx/dialplan"
HELPER_ADDRESS = ("127.0.0.1", 3424)
HELPER_DIALPLAN = "http://%s:%d/api/pbx/dialplan" % HELPER_ADDRESS
HELPER_GREETING = b"talk-ims\n"

# FreeSWITCH's SIP profiles for trunks and for phones.
TRUNK_PROFILE = "external_talk"
PHONE_PROFILE = "internal"

# Talk's FreeSWITCH contains the G.722 code, but not the module that offers it to calls.
G722_MODULE = "mod_g722.so"
G722_PATH = HOME + "/" + G722_MODULE
G722_LINE = '\n    <load module="mod_g722" path="%s"/>' % HOME

# What Talk's FreeSWITCH can convert between. It also knows G.729, but can only pass that on.
HD_CODECS = ("G722", "OPUS")
CODECS = HD_CODECS + ("PCMA", "PCMU")

# A provider's box on the LAN. FreeSWITCH only leaves its Internet address out of calls to loopback
# addresses, so to FreeSWITCH the box has one of those. Boxes expect a phone system on port 5060, but that
# is where Talk has its phones. What the box sends there goes to our port, and from there to Talk's port
# for providers.
BOX_ALIAS = "127.0.0.50"
SIP_PORT = 5060
RELAY_PORT = 3425
TRUNK_PORT = 6767

RULE_PRIORITY = "99"
PROXY_NAMES = ("p-cscf", "pcscf", "proxy", "sbc")

# RFC 1918 and RFC 6598, as first address and prefix length.
PRIVATE_RANGES = (("10.0.0.0", 8), ("172.16.0.0", 12), ("192.168.0.0", 16), ("100.64.0.0", 10))

SERVICES = {
    "talk-ims-watch": ("Talk IMS routing and HD voice", "watch"),
    "talk-ims-guard": ("Talk IMS settings guard", "guard"),
    "talk-ims-shortcode": ("Talk IMS short codes", "shortcodes"),
}

UNIT = """[Unit]
Description={description}
After=network.target freeswitch.service

[Service]
ExecStart=/usr/bin/python3 {script} {command}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""

DEFAULTS = {
    "provider": {
        "proxy_ip": "auto",
        "realm": "",
        "trunk": "",
        "ims_network": "auto",
        "transport": "",
        "dns_servers": "",
        "search_domain": "",
        "lan_box": "",
    },
    "network": {"wan_interface": "auto", "voip_interface": "auto"},
    "talk": {
        "dialing_country": "",
        "extension": "",
        "group": "",
        "phone_number": "",
        "remove_unused_gateways": "yes",
    },
    "audio": {"codecs": "G722,PCMA,PCMU", "hd_line": "yes"},
    "shortcodes": {"enabled": "yes", "pattern": "[1-9][0-9]{1,5}"},
}


class SetupError(Exception):
    """Something the user has to fix. Shown as a plain message, without a traceback."""


def log(message):
    print(message, flush=True)


def split_list(text):
    return [item for item in re.split(r"[,\s]+", text) if item]


def only(items):
    """The single item in a list, or "" when there are none or several."""
    items = list(items)
    return items[0] if len(items) == 1 else ""


class Settings:
    """config.ini, checked. Settings left empty or on "auto" are empty here."""

    def __init__(self, text=""):
        parser = configparser.ConfigParser(interpolation=None)
        parser.read_dict(DEFAULTS)
        try:
            parser.read_string(text, "config.ini")
        except configparser.Error as error:
            raise SetupError(" ".join(str(error).split()))
        for section in parser.sections():
            for key in parser[section]:
                if key not in DEFAULTS.get(section, {}):
                    raise SetupError("config.ini: there is no setting %s.%s" % (section, key))

        def get(name, pattern=None, hint=""):
            section, key = name.split(".")
            value = parser[section][key]
            if DEFAULTS[section][key] == "auto" and value.lower() == "auto":
                return ""
            if value and pattern and not re.fullmatch(pattern, value):
                raise SetupError("config.ini: %s must be %s" % (name, hint))
            return value

        def get_addresses(name):
            try:
                return [str(ipaddress.IPv4Address(item)) for item in split_list(get(name))]
            except ValueError as error:
                raise SetupError("config.ini: %s: %s" % (name, error))

        def get_flag(name):
            try:
                return parser.getboolean(*name.split("."))
            except ValueError:
                raise SetupError("config.ini: %s must be yes or no" % name)

        self.proxies = get_addresses("provider.proxy_ip")
        self.realm = get("provider.realm", r"[A-Za-z0-9.-]+", "a domain name")
        self.trunk = get("provider.trunk")
        self.network = get("provider.ims_network")
        self.transport = get("provider.transport", r"(?i:udp|tcp)", "udp or tcp").lower()
        self.dns_servers = get_addresses("provider.dns_servers")
        self.search_domains = split_list(get("provider.search_domain"))
        self.box = get("provider.lan_box")
        self.wan = get("network.wan_interface", r"[\w.-]+", "an interface name")
        self.voip = get("network.voip_interface", r"[\w.-]+", "an interface name")
        self.country = get("talk.dialing_country", r"[A-Za-z]{2}", "a two-letter country code").upper()
        self.extension = get("talk.extension", r"[0-9]+", "an extension such as 0001")
        self.group = get("talk.group")
        self.phone_number = get("talk.phone_number", r"[0-9+ ().-]+", "a phone number")
        self.remove_gateways = get_flag("talk.remove_unused_gateways")
        self.codecs = [codec.upper().replace(".", "") for codec in split_list(get("audio.codecs"))]
        self.pattern = get("shortcodes.pattern") or DEFAULTS["shortcodes"]["pattern"]

        if self.network:
            try:
                network = str(ipaddress.IPv4Network(self.network, strict=False))
            except ValueError as error:
                raise SetupError("config.ini: provider.ims_network: %s" % error)
            self.network = re.sub(r"/32$", "", network)  # the way "ip rule" prints a single address
        if self.box:
            address, _, port = self.box.partition(":")
            try:
                port = int(port or SIP_PORT)
                if not 0 < port < 65536:
                    raise ValueError
                self.box = "%s:%d" % (ipaddress.IPv4Address(address), port)
            except ValueError:
                raise SetupError("config.ini: provider.lan_box must be an IP address, with a port if needed, "
                                 "such as 192.168.1.50:5062")
            if not private_range(address):
                raise SetupError("config.ini: provider.lan_box must be an address in your own network")
            if self.proxies:
                raise SetupError("config.ini: set provider.lan_box or provider.proxy_ip, not both")
        if self.group and self.extension:
            raise SetupError("config.ini: set talk.group or talk.extension, not both")
        if self.phone_number and not (self.group or self.extension):
            raise SetupError("config.ini: talk.phone_number needs talk.group or talk.extension to go to")
        for codec in self.codecs:
            if codec not in CODECS:
                raise SetupError("config.ini: audio.codecs: %s is not one of %s" % (codec, ", ".join(CODECS)))
        if self.codecs and not {"PCMA", "PCMU"}.intersection(self.codecs):
            raise SetupError("config.ini: audio.codecs needs PCMA or PCMU too, for calls without HD voice")
        self.shortcodes = get_flag("shortcodes.enabled")
        self.hd_line = get_flag("audio.hd_line") and any(codec in HD_CODECS for codec in self.codecs)
        try:
            re.compile(self.pattern)
        except re.error as error:
            raise SetupError("config.ini: shortcodes.pattern: %s" % error)


def load_settings(path):
    try:
        # Some Windows editors put a byte order mark in front.
        with open(path, encoding="utf-8-sig") as handle:
            return Settings(handle.read())
    except FileNotFoundError:
        raise SetupError("%s not found. Copy config.ini.example to config.ini and fill it in." % path)
    except UnicodeDecodeError:
        raise SetupError("%s is not UTF-8 text" % path)


def run(*command, timeout=60):
    """Run a command and return its exit code and output. Not being able to run it counts as failing."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return done.returncode, done.stdout


def output(*command):
    return run(*command)[1]


def fs_cli(command):
    return output("fs_cli", "-x", command)


# The settings this tool works with are read into one flat dictionary. A key is the path to a
# setting, for example ("trunk", 1, "param", "proxy"), and a setting that is not there has no key.
# Installing builds the dictionary it wants, writes what is different, and remembers those
# differences. Uninstalling plays them back.

READ_TALK = """
select json_agg(json_build_array(path, value)) from (
    select json_build_array('trunk', id, 'name') as path, data->'name' as value from sip_gateway
    union all
    select json_build_array('trunk', id, 'param', key), value
        from sip_gateway, jsonb_each(data->'gateway_params') where key not in ('username', 'password')
    union all
    select json_build_array('trunk', id, 'allow', entry), 'true'
        from sip_gateway, jsonb_array_elements_text(data->'acl_ip_cidr_list') as entry
    union all
    select json_build_array('number', did), to_jsonb(sip_gateway) from did_number
    union all
    select json_build_array('config', key), value from config, jsonb_each(data)
        where key in ('install_region', 'dialing_country', 'audio_codec_list', 'gateway_proxy',
                      'nat_needs_static_port', 'static_port')
    union all
    select json_build_array('user', id, key), value from "user", jsonb_each(
        jsonb_build_object('ext', ext, 'did', did, 'outbound_caller_id', outbound_caller_id))
    union all
    select json_build_array('group', id, 'name'), to_jsonb(name) from "group"
    union all
    select json_build_array('group', "group", 'number', did), 'true' from group_did
    union all
    select json_build_array('group', m."group", 'member', u.id), 'true'
        from group_member m join "user" u on u.ulp_id = m.member_id
) settings;
"""


def psql(sql):
    """Run SQL against Talk's database, all of it or nothing."""
    command = ["psql", "-X", "-q", "-At", "-1", "-v", "ON_ERROR_STOP=1", "-d", "unifi-talk", "-f", "-"]
    try:
        done = subprocess.run(
            command, input=sql, capture_output=True, encoding="utf-8", timeout=30,
            user="postgres", group="postgres", extra_groups=[], cwd="/",
        )
    except (OSError, KeyError, subprocess.TimeoutExpired) as error:
        raise SetupError("cannot reach Talk's database: %s" % error)
    if done.returncode != 0:
        raise SetupError("Talk's database: %s" % done.stderr.strip())
    return done.stdout.strip()


def quote(value):
    return "null" if value is None else "'%s'" % str(value).replace("'", "''")


def quote_json(value):
    return quote(json.dumps(value)) + "::jsonb"


def read_talk():
    rows = json.loads(psql(READ_TALK) or "[]")
    return {tuple(path): value for path, value in rows if value is not None}


def statement(path, value):
    """The SQL that stores one setting, or removes it when the value is None."""
    if path[0] == "config":
        if value is None:
            return "update config set data = data - %s;" % quote(path[1])
        return "update config set data = data || %s;" % quote_json({path[1]: value})
    row, field = path[1:3]
    if field == "param":
        if value is None:
            change = "data #- array['gateway_params', %s]" % quote(path[3])
        else:
            change = "jsonb_set(data, '{gateway_params}', coalesce(data->'gateway_params', '{}') || %s)" % (
                quote_json({path[3]: value}))
        return "update sip_gateway set data = %s where id = %d;" % (change, row)
    if field == "allow":
        entries = "coalesce(data->'acl_ip_cidr_list', '[]')"
        entries += " - %s" % quote(path[3]) if value is None else " || %s" % quote_json([path[3]])
        return "update sip_gateway set data = jsonb_set(data, '{acl_ip_cidr_list}', %s) where id = %d;" % (
            entries, row)
    if field == "number":
        if value is None:
            return 'delete from group_did where "group" = %d and did = %s;' % (row, quote(path[3]))
        return 'insert into group_did ("group", did) values (%d, %s) on conflict do nothing;' % (
            row, quote(path[3]))
    return 'update "user" set %s = %s where id = %d;' % (field, quote(value), row)


def write_talk(changes):
    if changes:
        psql("\n".join(statement(path, new) for path, _, new in changes))


def put(talk, path, value):
    if value is None:
        talk.pop(path, None)
    else:
        talk[path] = value


def changes_between(old, new):
    """What has to change to get from one set of settings to the other, as (path, old, new)."""
    return [(path, old.get(path), new.get(path)) for path in {**old, **new} if old.get(path) != new.get(path)]


def undo(talk, changes):
    """The settings with these changes taken back, except where Talk was changed again since."""
    talk = dict(talk)
    # If the phone number is no longer where it was put, somebody has reassigned it in Talk.
    # Handing it back to its previous owner would then give it to two people.
    reassigned = any(
        talk.get(path) != new for path, _, new in changes
        if new is not None and path[0] in ("user", "group") and path[2] in ("did", "number"))
    for path, old, new in changes:
        if talk.get(path) == new and not (reassigned and path[0] in ("user", "group")):
            put(talk, path, old)
    return talk


def find(talk, kind, field, value):
    """IDs of the trunks, users or groups with this value in this field."""
    return [path[1] for path, stored in talk.items()
            if path[0] == kind and path[2:] == (field,) and stored == value]


def pick_trunk(talk, name):
    trunks = {path[1]: value for path, value in talk.items()
              if path[0] == "trunk" and path[2] == "name" and name in ("", value)}
    if len(trunks) == 1:
        return next(iter(trunks.items()))
    if trunks:
        raise SetupError("Talk has several SIP trunks (%s). Set provider.trunk to the right one." % (
            ", ".join(sorted(trunks.values()))))
    raise SetupError("Talk has no third-party SIP trunk%s. Create it in Talk first." % (
        " named '%s'" % name if name else ""))


def trunk_settings(trunk, realm, proxies, transport):
    """What the trunk needs to register through the proxy and to accept calls from it.

    The SIP domain of an IMS network does not resolve in public DNS. It has to be in the SIP
    messages, so it stays the "proxy", while the address to talk to goes into the other two.
    """
    params = {
        "proxy": realm,
        "from-domain": realm,
        "register-proxy": proxies[0],
        "outbound-proxy": proxies[0],
    }
    if transport:
        params["register-transport"] = transport
    wanted = {("trunk", trunk, "param", key): value for key, value in params.items()}
    wanted.update({("trunk", trunk, "allow", address + "/32"): True for address in proxies})
    return wanted


def box_settings(trunk, box):
    """What the trunk needs to reach a box on the LAN, which takes calls without a login."""
    alias = "%s:%s" % (BOX_ALIAS, box.split(":")[1])
    params = {
        "proxy": box,
        "register-proxy": alias,
        "outbound-proxy": alias,
        "register": "false",
        "register-transport": "udp",
        "caller-id-in-from": "true",
    }
    wanted = {("trunk", trunk, "param", key): value for key, value in params.items()}
    wanted["trunk", trunk, "allow", BOX_ALIAS + "/32"] = True
    return wanted


def pick_number(talk, trunk, wanted):
    def digits(number):
        return re.sub(r"\D", "", number)

    numbers = sorted(path[1] for path, value in talk.items() if path[0] == "number" and value == trunk)
    if wanted:
        numbers = [number for number in numbers if digits(number) == digits(wanted)]
    if len(numbers) == 1:
        return numbers[0]
    if numbers:
        raise SetupError("the trunk has several phone numbers (%s). Set talk.phone_number." % (
            ", ".join(numbers)))
    raise SetupError("the trunk does not have the phone number %s" % wanted if wanted else
                     "the trunk has no phone number yet. Add it to the trunk in Talk first.")


def assign_number(talk, trunk, settings):
    """Give the trunk's phone number to the group or extension from config.ini."""
    if not settings.group and not settings.extension:
        return
    number = pick_number(talk, trunk, settings.phone_number)
    if settings.group:
        owners = find(talk, "group", "name", settings.group)
        label = "group named '%s'" % settings.group
    else:
        owners = find(talk, "user", "ext", settings.extension)
        label = "extension %s" % settings.extension
    if len(owners) != 1:
        raise SetupError("Talk has %s %s" % ("more than one" if owners else "no", label))
    owner = owners[0]

    for path in [path for path in talk if path[0] == "group" and path[2:] == ("number", number)]:
        if not settings.group or path[1] != owner:
            raise SetupError("%s belongs to the group '%s'. Remove it there first." % (
                number, talk[("group", path[1], "name")]))
    for user in find(talk, "user", "did", number):
        if settings.group or user != owner:
            put(talk, ("user", user, "did"), None)
            put(talk, ("user", user, "outbound_caller_id"), None)

    if settings.group:
        members = [path[3] for path in talk if path[:3] == ("group", owner, "member")]
        if not members:
            raise SetupError("the group '%s' has no members to ring" % settings.group)
        talk[("group", owner, "number", number)] = True
        for user in members:
            # Members with a number of their own keep calling out with that one.
            if ("user", user, "did") not in talk:
                talk[("user", user, "outbound_caller_id")] = str(owner)
    else:
        existing = talk.get(("user", owner, "did"))
        if existing not in (None, number):
            raise SetupError("extension %s already has the number %s" % (settings.extension, existing))
        talk[("user", owner, "did")] = number
        talk[("user", owner, "outbound_caller_id")] = "self"


def describe(talk, path, old, new):
    """One change in words."""
    def caller(value):
        groups = [name for path, name in talk.items()
                  if path[0] == "group" and path[2:] == ("name",) and str(path[1]) == value]
        return "group %s" % groups[0] if groups else "own number" if value == "self" else value

    if path[1] == "nat_needs_static_port":
        return "static signaling port: %s" % ("on" if new else "off")
    if path[0] == "config":
        label = {"install_region": "region", "audio_codec_list": "codecs"}.get(path[1], "dialing country")
    elif path[2] == "param":
        label = "trunk %s" % path[3]
    elif path[2] == "allow":
        return "%s calls from %s" % ("accept" if new else "no longer accept", path[3])
    elif path[2] == "number":
        return "group %s %s %s" % (talk[("group", path[1], "name")], "gets" if new else "loses", path[3])
    else:
        label = "extension %s " % talk.get(("user", path[1], "ext"), "?")
        if path[2] == "outbound_caller_id":
            label, old, new = label + "calls out with", caller(old), caller(new)
        else:
            label += "number"
    return "%s: %s -> %s" % (label, old or "none", new or "none")


Links = namedtuple("Links", "wan wan_ip voip voip_ip table")


def private_range(address):
    """The private address range an address is in, or "" for a public one."""
    for block in PRIVATE_RANGES:
        network = ipaddress.ip_network(block)
        if ipaddress.ip_address(address) in network:
            return str(network)
    return ""


def parse_addresses(text):
    """Read "ip -4 -o addr show": the address of each interface, and which ones came from DHCP."""
    addresses, leased = {}, set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) > 3 and fields[2] == "inet":
            name = fields[1].split("@")[0]
            addresses.setdefault(name, fields[3].split("/")[0])
            if "dynamic" in fields:
                leased.add(name)
    return addresses, leased


def parse_tables(text):
    """Read "ip route show table all": the routing table UniFi made for each WAN interface."""
    tables = {}
    for match in re.finditer(r"^default\b.*?\bdev (\S+).*?\btable (\S+)", text, re.MULTILINE):
        name, table = match.groups()
        if name not in tables or table.endswith("." + name):
            tables[name] = table
    return tables


def parse_vlans(text):
    """Read "ip -d -o link show type vlan": the port each VLAN interface sits on."""
    return dict(re.findall(r"^\d+:\s+([^@:\s]+)@([^:\s]+):", text, re.MULTILINE))


def find_links(wan="", voip=""):
    """Find the Internet and the VoIP WAN. Fields stay empty when there is no clear answer."""
    addresses, leased = parse_addresses(output("ip", "-4", "-o", "addr", "show"))
    tables = parse_tables(output("ip", "route", "show", "table", "all"))
    wan = wan or only(name for name in addresses if name.startswith("ppp"))
    voip = voip or only(name for name in leased if name in tables and private_range(addresses[name]))
    return Links(wan, addresses.get(wan, ""), voip, addresses.get(voip, ""), tables.get(voip, ""))


def mac_address(name):
    try:
        with open("/sys/class/net/%s/address" % name) as handle:
            return handle.read().strip().lower()
    except OSError:
        return ""


def shared_mac(voip):
    """Interfaces on the same port as the VoIP WAN that also have the same MAC address."""
    ports = parse_vlans(output("ip", "-d", "-o", "link", "show", "type", "vlan"))
    port = ports.get(voip)
    if not port:
        return []
    others = [port] + [name for name in ports if ports[name] == port and name != voip]
    return [name for name in others if mac_address(name) == mac_address(voip)]


def our_rules(network):
    rules = []
    for line in output("ip", "rule", "show").splitlines():
        priority, _, rule = line.partition(":")
        if priority == RULE_PRIORITY and "to %s " % network in rule:
            rules.append(rule.split())
    return rules


def drop_rules(network):
    for rule in our_rules(network):
        run("ip", "rule", "del", *rule, "priority", RULE_PRIORITY)


def ensure_rule(wan_ip, network, table):
    """Send what Talk sends to the provider out of the VoIP WAN. Returns whether anything changed."""
    rule = ["from", wan_ip, "to", network, "lookup", table]
    if our_rules(network) == [rule]:
        return False
    drop_rules(network)
    run("ip", "rule", "add", *rule, "priority", RULE_PRIORITY)
    return True


def forget_connections(wan_ip, network):
    """Connections the kernel tracked before a change keep their old route and never get an answer."""
    run("conntrack", "-D", "-s", wan_ip, "-d", network)


def box_rules(state):
    """Bring what the box sends to port 5060 to the relay, and let the relay answer from that port."""
    address, port = state["box"].split(":")
    ours = "%s:%d" % (state["lan"], RELAY_PORT)
    return (
        ("PREROUTING", "-s", address, "-d", state["lan"], "-p", "udp", "--sport", port,
         "--dport", str(SIP_PORT), "-j", "DNAT", "--to-destination", ours),
        ("POSTROUTING", "-s", state["lan"], "-d", address, "-p", "udp", "--sport", str(RELAY_PORT),
         "-j", "SNAT", "--to-source", "%s:%d" % (state["lan"], SIP_PORT)),
    )


def has_rule(rule):
    return run("iptables", "-w", "-t", "nat", "-C", *rule)[0] == 0


def ensure_box_rules(state):
    missing = [rule for rule in box_rules(state) if not has_rule(rule)]
    for rule in missing:
        run("iptables", "-w", "-t", "nat", "-I", *rule)
    if missing:
        forget_connections(state["lan"], state["box"].split(":")[0])
        forget_connections(state["box"].split(":")[0], state["lan"])


def drop_box_rules(state):
    if state.get("box"):
        for rule in filter(has_rule, box_rules(state)):
            run("iptables", "-w", "-t", "nat", "-D", *rule)


def answers_sip(box):
    """Whether a SIP device answers when asked what it can do."""
    address, port = box.split(":")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1)
        try:
            sock.connect((address, int(port)))
            here = "%s:%d" % sock.getsockname()
            ident = os.urandom(8).hex()
            for _ in range(3):
                sock.send((
                    "OPTIONS sip:{box} SIP/2.0\r\nVia: SIP/2.0/UDP {here};branch=z9hG4bK{ident};rport\r\n"
                    "Max-Forwards: 70\r\nFrom: <sip:talk-ims@{here}>;tag={ident}\r\nTo: <sip:{box}>\r\n"
                    "Call-ID: {ident}\r\nCSeq: 1 OPTIONS\r\nContact: <sip:talk-ims@{here}>\r\n"
                    "Content-Length: 0\r\n\r\n").format(box=box, here=here, ident=ident).encode())
                try:
                    return sock.recv(4096).startswith(b"SIP/2.0 ")
                except socket.timeout:
                    pass
        except OSError:
            pass
    return False


def dns_query(name, ident):
    labels = b"".join(bytes([len(label)]) + label.encode() for label in name.strip(".").split("."))
    return ident + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + labels + b"\x00\x00\x01\x00\x01"


def skip_name(data, position):
    while data[position]:
        if data[position] >= 0xC0:
            return position + 2
        position += data[position] + 1
    return position + 1


def parse_dns_answer(data, ident):
    """The IPv4 addresses in a DNS answer. Broken and unrelated answers are ignored."""
    found = []
    try:
        if data[:2] != ident:
            return []
        position = skip_name(data, 12) + 4
        for _ in range(int.from_bytes(data[6:8], "big")):
            position = skip_name(data, position)
            kind = int.from_bytes(data[position:position + 2], "big")
            length = int.from_bytes(data[position + 8:position + 10], "big")
            position += 10
            if kind == 1:
                found.append(socket.inet_ntoa(data[position:position + length]))
            position += length
    except (IndexError, OSError):
        return []
    return found


def lookup(name, server, source):
    """Ask one DNS server, from the address of the VoIP WAN.

    The proxy is only known to the DNS servers in that WAN's DHCP lease, and those only answer
    there. Python's resolver can choose neither, hence this small DNS client.
    """
    ident = os.urandom(2)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(1.5)
        try:
            sock.bind((source, 0))
            sock.sendto(dns_query(name, ident), (server, 53))
            return parse_dns_answer(sock.recv(2048), ident)
        except OSError:
            return []


def provider_dns(settings, voip):
    """The provider's DNS servers and search domains, from the VoIP WAN's lease unless configured."""
    servers, domains = [], []
    try:
        with open("/run/resolv.conf.d/" + voip) as handle:
            for line in handle:
                key, *values = line.split() or [""]
                if key == "nameserver":
                    servers += values
                elif key in ("search", "domain"):
                    domains += values
    except OSError:
        pass
    return settings.dns_servers or servers, settings.search_domains or domains


def proxy_names(domains, realm):
    """Names the proxy usually goes by, in the provider's domains and in the parents of its SIP domain."""
    labels = realm.split(".")
    domains = domains + [".".join(labels[start:]) for start in range(1, len(labels) - 1)]
    names = ["%s.%s" % (name, domain) for domain in domains for name in PROXY_NAMES]
    return list(dict.fromkeys(names + domains + ([realm] if realm else [])))


def discover_proxies(settings, links, realm):
    """Ask the provider's DNS servers for the proxy. Returns {address: name it was found under}."""
    servers, domains = provider_dns(settings, links.voip)
    found = {}
    for name in proxy_names(domains, realm):
        for server in servers:
            addresses = [address for address in lookup(name, server, links.voip_ip) if private_range(address)]
            for address in addresses:
                found.setdefault(address, name)
            if addresses:
                break
    return found


def gateways():
    """The names of the trunks FreeSWITCH has, which it calls gateways."""
    return re.findall(r"^\s*%s::(\S+)" % TRUNK_PROFILE, fs_cli("sofia status gateway"), re.MULTILINE)


def gateway_name(trunk, name):
    """What Talk calls a trunk in FreeSWITCH: its name, without some characters, and its ID."""
    return re.sub(r"[ /_()-]", "", "%s.%d" % (name, trunk))


def find_gateway(trunk, name):
    """The gateway of a trunk. With some providers, its name goes on with a phone number or username."""
    expected = gateway_name(trunk, name)
    return next((gateway for gateway in gateways() if (gateway + ".").startswith(expected + ".")), expected)


def unused_gateways(talk):
    """The gateways of Ubiquiti's own phone service, as long as Talk is not signed up for it.

    Talk adds them all the same, one called "Talk" and some named after addresses of Twilio. Nothing
    can go through them, but FreeSWITCH pings each one every 25 seconds and logs that it failed.
    """
    if talk.get(("config", "gateway_proxy")):
        return []
    trunks = [gateway_name(path[1], value) for path, value in talk.items()
              if path[0] == "trunk" and path[2] == "name"]
    return [name for name in gateways() if re.fullmatch(r"Talk|\d+(\.\d+){3}", name) and name not in trunks]


def gateway_state(gateway):
    match = re.search(r"^State\s+(\S+)", fs_cli("sofia status gateway " + gateway), re.MULTILINE)
    return match.group(1) if match else "unknown"


def profile_address(profile):
    """The address and port where FreeSWITCH takes calls from phones or from trunks."""
    text = fs_cli("sofia status profile " + profile)
    match = re.search(r"^BIND-URL\s+sip:\S*?@([\d.]+):(\d+)", text, re.MULTILINE)
    return match.groups() if match else ("", "")


def reload_gateway(gateway):
    fs_cli("sofia profile %s killgw %s" % (TRUNK_PROFILE, gateway))
    time.sleep(3)  # until it is really gone
    fs_cli("sofia profile %s rescan" % TRUNK_PROFILE)


def reload_settings(gateway):
    """Make FreeSWITCH pick up changed trunk settings and codecs without a restart."""
    fs_cli("sofia profile %s rescan" % PHONE_PROFILE)
    reload_gateway(gateway)


def wait_for_registration(gateway, seconds):
    for _ in range(seconds // 5):
        time.sleep(5)
        if gateway_state(gateway) == "REGED":
            return True
    return False


registering = threading.Lock()


def register_again(gateway, stale=False):
    """Get the trunk registered. Stale means that FreeSWITCH believes it is, but wrongly."""
    with registering:
        for _ in range(3):
            if not stale and wait_for_registration(gateway, 20):
                return
            reload_gateway(gateway)
            stale = False


def call_details(uuid):
    """What FreeSWITCH knows about one side of a call."""
    return dict(line.split(": ", 1) for line in fs_cli("uuid_dump " + uuid).splitlines() if ": " in line)


def is_recorded(uuid):
    """Whether something listens in on this side of a call, such as Talk's call recording."""
    return "<media-bug>" in fs_cli("uuid_buglist " + uuid)


def call_sides():
    """Both sides of every call, as FreeSWITCH lists them."""
    text = fs_cli("show channels as json")
    return json.loads(text).get("rows", []) if text.startswith("{") else []


def is_trunk(side):
    return side["name"].startswith("sofia/%s/" % TRUNK_PROFILE)


def hd_calls(sides):
    """The calls between a trunk and a phone that uses HD voice, each as its two sides."""
    talking = [side for side in sides if side["callstate"] == "ACTIVE"]
    return [
        (line, phone) for line in talking for phone in talking
        if line is not phone and line["call_uuid"] == phone["call_uuid"]
        and is_trunk(line) and int(phone["read_rate"] or 0) > 8000]


def refresh_phone(line, phone):
    """Make FreeSWITCH notice the line's new sample rate on the phone's side as well.

    It would keep converting from the old rate, and the phone would play everything at the wrong
    speed. Playing something to the phone, here a moment of silence, makes it start afresh.
    """
    ours, theirs = call_details(line), call_details(phone)
    same = all(ours.get(key) == theirs.get(key) for key in (
        "Channel-Read-Codec-Name", "variable_rtp_use_codec_ptime"))
    if same and not is_recorded(phone):  # then nothing is converted
        return
    fs_cli("uuid_broadcast %s silence_stream://20 aleg" % phone)
    time.sleep(0.2)
    # Talk looks at this to see what a call is doing.
    fs_cli("uuid_setvar %s current_application %s" % (phone, theirs.get("variable_current_application", "")))


def active_calls():
    match = re.search(r"(\d+) total", fs_cli("show calls count"))
    return int(match.group(1)) if match else 0


def require_idle_line():
    if active_calls():
        raise SetupError("somebody is on a call. Try again when the line is free.")


def freeswitch_is_ready():
    return "is ready" in fs_cli("status")


def restart_freeswitch():
    run("systemctl", "restart", "freeswitch", timeout=120)
    for _ in range(40):
        if freeswitch_is_ready():
            return True
        time.sleep(2)
    return False


def dialplan_source():
    """Where FreeSWITCH is told to look up the dialplan: "talk", "helper" or "unknown"."""
    try:
        with open(XML_CURL) as handle:
            text = handle.read()
    except OSError:
        return "unknown"
    if HELPER_DIALPLAN in text:
        return "helper"
    return "talk" if TALK_DIALPLAN in text else "unknown"


def g722_problem(module):
    """Why this G.722 module cannot be used here, or "" if it can."""
    if not os.path.exists(module):
        return "%s is missing" % G722_MODULE
    with open(module, "rb") as handle:
        made_for = re.search(rb"made for FreeSWITCH (\d+\.\d+)", handle.read())
    made_for = made_for.group(1).decode() if made_for else "an unknown version"
    running = re.search(r"Version (\d+\.\d+)", fs_cli("version"))
    running = running.group(1) if running else "an unknown one"
    if made_for != running:
        return "%s is made for FreeSWITCH %s, and Talk has %s" % (G722_MODULE, made_for, running)
    return ""


def g722_is_loaded():
    return fs_cli("module_exists mod_g722").strip() == "true"


def find_g722_module():
    """The G.722 module that came with this script, or the one from the last install."""
    here = os.path.dirname(os.path.abspath(__file__))
    paths = [os.path.join(here, G722_MODULE), os.path.join(here, "g722", G722_MODULE), G722_PATH]
    return next((path for path in paths if os.path.exists(path)), paths[0])


def freeswitch_files(helper, g722):
    """The FreeSWITCH files we change, as they are now and as they should be."""
    current = {}
    try:
        for path in (XML_CURL, MODULES):
            with open(path) as handle:
                current[path] = handle.read()
    except OSError as error:
        raise SetupError("cannot read FreeSWITCH's settings: %s" % error)
    old, new = (TALK_DIALPLAN, HELPER_DIALPLAN) if helper else (HELPER_DIALPLAN, TALK_DIALPLAN)
    modules = re.sub(r'\n[ \t]*<load module="mod_g722"[^>]*/>', "", current[MODULES])
    if g722:
        end = len(modules[:modules.rindex("</modules>")].rstrip())
        modules = modules[:end] + G722_LINE + modules[end:]
    return current, {XML_CURL: current[XML_CURL].replace(old, new), MODULES: modules}


def freeswitch_is_set_up(helper, g722):
    current, wanted = freeswitch_files(helper, g722)
    return current == wanted


def set_up_freeswitch(helper, g722):
    """Switch the short code helper and the G.722 module on or off. Returns whether FreeSWITCH runs that way.

    It only reads these files when it starts. If it does not come back, both are left out.
    """
    for attempt in ((helper, g722), (False, False)):
        for path, text in freeswitch_files(*attempt)[1].items():
            with open(path, "w") as handle:
                handle.write(text)
        if restart_freeswitch():
            return attempt == (helper, g722)
    return False


def ask_talk(query):
    request = urllib.request.Request(
        TALK_DIALPLAN, query, {"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(request, timeout=8) as reply:  # FreeSWITCH gives up after 10
            return reply.status, reply.headers.get("Content-Type", "text/xml"), reply.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers.get("Content-Type", "text/plain"), error.read()
    except (OSError, http.client.HTTPException) as error:
        return 502, "text/plain", str(error).encode()


def first(fields, *names):
    return next((fields[name][0] for name in names if name in fields), "")


def is_short_code(fields, status, answer, pattern):
    """Whether a phone dialed a short code that Talk has no route for."""
    number = first(fields, "Hunt-Destination-Number", "Caller-Destination-Number")
    return bool(
        pattern
        and status == 200
        and b"NO_ROUTE_DESTINATION" in answer
        and first(fields, "variable_sofia_profile_name") == PHONE_PROFILE
        and re.fullmatch(r"[0-9*#+]+", number)
        and re.fullmatch(pattern, number)
    )


def short_code_dialplan(fields, gateway, codecs):
    """A dialplan that sends the call to the provider with the number exactly as it was dialed."""
    number = first(fields, "Hunt-Destination-Number", "Caller-Destination-Number")
    context = first(fields, "Hunt-Context", "Caller-Context") or "default"
    actions = [("set", "hangup_after_bridge=true")]
    if codecs:
        # For both sides. Otherwise the provider would only be offered what the phone can do.
        actions.append(("export", "absolute_codec_string=" + codecs))
    actions.append(("bridge", "sofia/gateway/%s/%s" % (gateway, number)))
    steps = ["<action application=%s data=%s/>" % (quoteattr(app), quoteattr(data)) for app, data in actions]
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<document type="freeswitch/xml"><section name="dialplan"><context name=%s>'
        '<extension name="short_code"><condition field="destination_number" expression=%s>%s</condition>'
        "</extension></context></section></document>\n"
    ) % (quoteattr(context), quoteattr("^%s$" % re.escape(number)), "".join(steps))


class DialplanHandler(BaseHTTPRequestHandler):
    """Hands FreeSWITCH's dialplan lookups on to Talk and only steps in for short codes."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200, "text/plain", HELPER_GREETING)

    def do_POST(self):
        state = self.server.state
        query = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        status, content_type, body = ask_talk(query)
        fields = parse_qs(query.decode("utf-8", "replace"))
        if is_short_code(fields, status, body, state.get("pattern")):
            body = short_code_dialplan(fields, state["gateway"], state["codecs"]).encode()
            content_type = "text/xml"
        self.reply(status, content_type, body)


def helper_answers():
    try:
        with urllib.request.urlopen("http://%s:%d/" % HELPER_ADDRESS, timeout=3) as reply:
            return reply.read() == HELPER_GREETING
    except (OSError, http.client.HTTPException):
        return False


class RouteWatcher:
    """Keeps the provider's traffic on the VoIP WAN.

    Talk sends from the Internet address, and that changes whenever PPPoE reconnects, so the
    routing rule has to follow it.
    """

    def __init__(self, state):
        self.state = state
        self.addresses = None

    def check(self):
        links = find_links(self.state["wan"], self.state["voip"])
        if not (links.wan_ip and links.voip_ip and links.table):
            return
        changed = ensure_rule(links.wan_ip, self.state["network"], links.table)
        previous, self.addresses = self.addresses, (links.wan_ip, links.voip_ip)
        if not changed and previous == self.addresses:
            return
        forget_connections(links.wan_ip, self.state["network"])
        # FreeSWITCH does not notice a new VoIP address. It keeps reporting the trunk as registered
        # while the provider sends incoming calls to the old address.
        stale = previous is not None and previous[1] != links.voip_ip
        threading.Thread(target=register_again, args=(self.state["gateway"], stale), daemon=True).start()


class BoxRelay:
    """Passes SIP between Talk and the provider's box on the LAN. The sound doesn't come through here.

    Talk tells providers its Internet address, where the box can't send anything. The relay puts the
    LAN address in its place. It also replaces the addresses of both sides with its own, so that the
    rest of the call comes this way too.
    """

    def __init__(self, state):
        self.box, port = state["box"].split(":")
        self.port, self.lan, self.trunk_port = int(port), state["lan"], int(state["trunk_port"])

    @staticmethod
    def replace(text, old, new):
        """Replace an address, but not one that merely starts or ends like it."""
        return re.sub(r"(?<![\d.])%s(?!\.?\d)" % re.escape(old), new, text)

    def to_talk(self, message):
        head, gap, body = message.decode("latin-1").partition("\r\n\r\n")
        head = self.replace(head, self.box, BOX_ALIAS)
        head = self.replace(head, "%s:%d" % (self.lan, SIP_PORT), "%s:%d" % (self.lan, self.trunk_port))
        return (head + gap + body).encode("latin-1")

    def to_box(self, message):
        head, gap, body = message.decode("latin-1").partition("\r\n\r\n")
        for address in set(re.findall(r"(?<![\d.])([\d.]+):%d(?!\d)" % self.trunk_port, head)):
            if address not in (BOX_ALIAS, self.box):
                head = self.replace(head, address, self.lan)
        head = self.replace(head, BOX_ALIAS, self.box)
        head = self.replace(head, "%s:%d" % (self.lan, self.trunk_port), "%s:%d" % (self.lan, SIP_PORT))
        # 0.0.0.0 is an old way to put a call on hold.
        body = re.sub(r"\bIN IP4 (?!0\.0\.0\.0\b)[\d.]+", "IN IP4 " + self.lan, body)
        head = re.sub(r"(?im)^(content-length|l)([ \t]*:[ \t]*)\d+", r"\g<1>\g<2>%d" % len(body), head)
        return (head + gap + body).encode("latin-1")

    def run(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as inside, \
                socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as outside:
            inside.bind((BOX_ALIAS, self.port))
            outside.bind((self.lan, RELAY_PORT))
            while True:
                for sock in select.select([inside, outside], [], [])[0]:
                    message, sender = sock.recvfrom(65535)
                    try:
                        if sock is inside and sender == (self.lan, self.trunk_port):
                            outside.sendto(self.to_box(message), (self.box, self.port))
                        elif sock is outside and sender[0] == self.box:
                            inside.sendto(self.to_talk(message), (self.lan, self.trunk_port))
                    except OSError:
                        pass  # The box or FreeSWITCH is away. Whoever sent this tries again.


class LineSwitcher:
    """Switches calls on the provider's line from G.711 to an HD codec.

    Providers answer with G.711 as long as it is on offer, even if they have HD voice. Asked for HD
    codecs alone during the call they agree, or they refuse and leave the call as it is.
    """

    def __init__(self, state):
        self.state = state
        self.calls = {}
        self.unanswered = set()
        self.dropped = 0

    def check(self):
        """Returns how soon to check again, if that should be earlier than usual."""
        if not self.state["hd_line"]:
            return None
        for line in list(self.unanswered):
            self.look_for_answer(line)
        sides = call_sides()
        known, self.calls, now = self.calls, {}, time.monotonic()
        for line, phone in hd_calls(sides):
            rate = line["read_rate"]
            # Leave Talk a moment to finish its part, such as starting a recording.
            call = self.calls[line["uuid"]] = known.get(line["uuid"], {"ask_at": now + 0.7, "rate": rate})
            if now >= call["ask_at"]:
                if is_recorded(line["uuid"]):
                    call["ask_at"] = now + 2  # the recording would go on at half speed
                else:
                    call["ask_at"] = float("inf")
                    rate = self.ask_for_hd(line["uuid"])
            if rate and rate != call["rate"]:
                call["rate"] = rate
                refresh_phone(line["uuid"], phone["uuid"])
        ringing = any(is_trunk(side) and side["callstate"] in ("DOWN", "RINGING", "EARLY") for side in sides)
        just_answered = any(call["ask_at"] < now + 1 for call in self.calls.values())
        return 0.3 if ringing or just_answered else None

    def ask_for_hd(self, line):
        """Returns the sample rate of the line afterwards."""
        call = call_details(line)
        ours = (call.get("variable_sip_gateway_name") == self.state["gateway"]
                or call.get("variable_sip_network_ip") in self.state["proxies"])
        # Emergency numbers are short, and those calls are not the place to try anything.
        short = (call.get("Call-Direction") == "outbound"
                 and len(call.get("Caller-Destination-Number", "")) <= 6)
        plain = call.get("Channel-Read-Codec-Name") in ("PCMA", "PCMU")
        codecs = ",".join(codec for codec in self.state["codecs"].split(",")
                          if codec in HD_CODECS and (codec != "G722" or g722_is_loaded()))
        if ours and plain and not short and codecs:
            fs_cli("uuid_media_reneg %s =%s" % (line, codecs))
            # Later in the call the provider may choose again, for instance when it moves to a network
            # that has no HD voice.
            fs_cli("uuid_setvar_multi %s codec_string==%s,PCMA,PCMU;rtp_codec_negotiation=greedy" % (
                line, codecs))
            self.unanswered.add(line)
            for _ in range(15):
                time.sleep(0.1)
                if self.look_for_answer(line):
                    break
            call = call_details(line)
        return call.get("Channel-Read-Codec-Rate")

    def look_for_answer(self, line):
        """See what became of our request, and stop asking if it ends calls.

        A refusal does no harm. But FreeSWITCH ends the call when the provider answers with a server
        error, or not at all for half a minute.
        """
        call = call_details(line)
        accepted = call.get("Channel-Read-Codec-Name", "").upper() in HD_CODECS
        if call and not accepted and "variable_sip_invite_failure_status" not in call:
            return False
        self.unanswered.discard(line)
        self.dropped = 0 if call else self.dropped + 1
        if self.dropped == 2:  # once may be a coincidence
            self.state.update(hd_line=False, hd_line_note="calls ended when the provider was asked for HD")
            save_state(self.state)
            log("%s, so they stay in G.711 from now on" % self.state["hd_line_note"])
        return True


class SettingsGuard:
    """Puts back what Talk resets: the trunk when it is saved in Talk, FreeSWITCH's files after an update.

    It also removes the unused gateways, which return whenever FreeSWITCH reads its settings.
    """

    def __init__(self):
        self.silent = 0
        self.next_try = 0

    def check(self):
        state, talk = installed_state(), read_talk()
        self.check_trunk(state, talk)
        if state["remove_gateways"]:
            self.check_gateways(talk)
        self.check_freeswitch(state)

    def check_trunk(self, state, talk):
        if any(path[:2] + ("name",) not in talk for path in state["guarded"]):
            return
        lost = changes_between(talk, {**talk, **state["guarded"]})
        if lost:
            write_talk(lost)
            log("trunk settings restored")
            register_again(state["gateway"], stale=True)

    def check_gateways(self, talk):
        unused = unused_gateways(talk)
        for name in unused:
            fs_cli("sofia profile %s killgw %s" % (TRUNK_PROFILE, name))
        if unused:
            log("unused gateways removed: %s" % ", ".join(unused))

    def check_freeswitch(self, state):
        source, answering = dialplan_source(), helper_answers()
        self.silent = self.silent + 1 if source == "helper" and not answering else 0
        dead = self.silent >= 4
        if not freeswitch_is_ready() or active_calls():
            return
        # Without an answer from the helper no call goes through at all. Then do without short codes.
        helper = not dead if source == "helper" else source == "talk" and answering and bool(state["pattern"])
        g722 = state["g722"] and not g722_problem(G722_PATH)
        if freeswitch_is_set_up(helper, g722) or time.monotonic() < self.next_try and not dead:
            return
        self.next_try = time.monotonic() + 600
        if not set_up_freeswitch(helper, g722):
            self.next_try = float("inf")
            log("FreeSWITCH does not start with short codes and G.722, leaving both out")
        elif dead:
            log("the short code helper does not answer, switched off")
        else:
            log("FreeSWITCH set up again")


def repeat(task, seconds):
    """Run a task forever, reporting an error when it first turns up rather than every time.

    A task can return a number of seconds to run again sooner.
    """
    reported = ""
    while True:
        pause = None
        try:
            pause = task()
            reported = ""
        except Exception as error:
            if str(error) != reported:
                reported = str(error)
                log("error: %s" % reported)
        time.sleep(pause or seconds)


def cmd_watch(args):
    state = installed_state()
    if state["hd_line"]:
        threading.Thread(target=repeat, args=(LineSwitcher(state).check, 2), daemon=True).start()
    if state.get("box"):
        threading.Thread(target=repeat, args=(BoxRelay(state).run, 5), daemon=True).start()
        repeat(lambda: ensure_box_rules(state), 5)
    repeat(RouteWatcher(state).check, 5)


def cmd_guard(args):
    repeat(SettingsGuard().check, 30)


def cmd_shortcodes(args):
    try:
        state = load_state()
    except SetupError as error:
        # Every call depends on this process, so it has to run even if it can only pass things on.
        log("error: %s" % error)
        state = {}
    server = ThreadingHTTPServer(HELPER_ADDRESS, DialplanHandler)
    server.state = state
    server.serve_forever()


def load_state():
    """What install left behind for the services and for uninstall. Empty when not installed."""
    try:
        with open(STATE_PATH) as handle:
            state = json.load(handle)
        state["guarded"] = {tuple(path): value for path, value in state["guarded"]}
        state["changes"] = [(tuple(path), old, new) for path, old, new in state["changes"]]
    except FileNotFoundError:
        return {}
    except (ValueError, KeyError, TypeError):
        raise SetupError("%s is damaged. Delete it to start over; what the last install changed in "
                         "Talk then stays that way." % STATE_PATH)
    return state


def save_state(state):
    state = dict(state, guarded=list(state["guarded"].items()))
    os.makedirs(HOME, exist_ok=True)
    descriptor = os.open(STATE_PATH + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as handle:
        json.dump(state, handle, indent=2)
    os.replace(STATE_PATH + ".new", STATE_PATH)


def installed_state():
    state = load_state()
    if not state:
        raise SetupError("talk-ims is not installed on this gateway")
    return state


def start_service(name):
    description, command = SERVICES[name]
    with open("%s/%s.service" % (UNIT_DIR, name), "w") as handle:
        handle.write(UNIT.format(description=description, script=SCRIPT_PATH, command=command))
    run("systemctl", "daemon-reload")
    run("systemctl", "enable", name + ".service")
    run("systemctl", "restart", name + ".service")


def remove_service(name):
    path = "%s/%s.service" % (UNIT_DIR, name)
    if os.path.exists(path):
        run("systemctl", "disable", "--now", name + ".service")
        os.remove(path)
        run("systemctl", "daemon-reload")


def start_helper():
    """Start the short code helper. Returns whether it answers."""
    start_service("talk-ims-shortcode")
    for _ in range(10):
        if helper_answers():
            return True
        time.sleep(1)
    return False


Plan = namedtuple("Plan", "links proxies state writes summary module g722_problem")


def checked_links(settings, ignore_mac_check):
    links = find_links(settings.wan, settings.voip)
    if not links.wan_ip:
        raise SetupError("cannot tell which interface is the Internet WAN. Set network.wan_interface.")
    if not links.voip_ip:
        raise SetupError("cannot find the VoIP WAN. Check in UniFi that it is up and has an address, "
                         "or set network.voip_interface.")
    if not links.table:
        raise SetupError("%s has no routing table of its own. Is it a WAN in UniFi?" % links.voip)
    twins = shared_mac(links.voip)
    if twins and not ignore_mac_check:
        raise SetupError(
            "the VoIP WAN (%s) has the same MAC address as %s. Give it one of its own in UniFi's Internet "
            "settings; the README explains why." % (links.voip, ", ".join(twins)))
    return links


def make_plan(settings, ignore_mac_check):
    """Work out everything an install would do, without doing any of it."""
    links = Links("", "", "", "", "") if settings.box else checked_links(settings, ignore_mac_check)
    lan = profile_address(PHONE_PROFILE)[0]
    if settings.box and not lan:
        raise SetupError("FreeSWITCH does not say where it takes calls from phones. Is UniFi Talk running?")
    if settings.box and settings.box.split(":")[0] == lan:
        raise SetupError("provider.lan_box is the address of this gateway. It has to be that of the box.")
    if settings.shortcodes and dialplan_source() == "unknown":
        raise SetupError("cannot find Talk's dialplan address in %s, so short codes will not work with "
                         "this version of Talk. Set shortcodes.enabled to no." % XML_CURL)

    # A second install starts from the settings as they were before the first one.
    current = read_talk()
    clean = undo(current, load_state().get("changes", []))
    trunk, name = pick_trunk(clean, settings.trunk)
    if settings.box:
        proxies, network, guarded = {settings.box: "config.ini"}, "", box_settings(trunk, settings.box)
    else:
        realm = settings.realm or clean.get(("trunk", trunk, "param", "realm")) or name
        proxies = dict.fromkeys(settings.proxies, "config.ini") or discover_proxies(settings, links, realm)
        if not proxies:
            raise SetupError("the provider's DNS does not know the proxy. Set provider.proxy_ip.")
        network = settings.network or private_range(next(iter(proxies)))
        if not network:
            raise SetupError("cannot tell which network the provider uses. Set provider.ims_network.")
        guarded = trunk_settings(trunk, realm, list(proxies), settings.transport)
    target = {**clean, **guarded}
    if settings.box:
        # Talk then takes calls from providers at its LAN address and always at the same port.
        target[("config", "nat_needs_static_port")] = True
    if settings.country:
        # Talk ignores the dialing country unless its region is "other".
        target[("config", "install_region")] = "other"
        target[("config", "dialing_country")] = settings.country
    if settings.codecs:
        target[("config", "audio_codec_list")] = ",".join(settings.codecs)
    assign_number(target, trunk, settings)

    writes = changes_between(current, target)
    state = {
        "version": VERSION,
        "installed": time.strftime("%Y-%m-%d %H:%M"),
        "trunk": name,
        "gateway": find_gateway(trunk, name),
        "proxies": list(proxies),
        "network": network,
        "wan": links.wan,
        "voip": links.voip,
        "box": settings.box,
        "lan": lan,
        "trunk_port": clean.get(("config", "static_port")) or TRUNK_PORT,
        "pattern": settings.pattern if settings.shortcodes else "",
        "codecs": ",".join(settings.codecs),
        "g722": "G722" in settings.codecs,
        "hd_line": settings.hd_line and not settings.box,  # nobody knows how such boxes take the question
        "remove_gateways": settings.remove_gateways,
        "guarded": guarded,
        "changes": changes_between(clean, target),
    }
    summary = [describe(target, *change) for change in writes]
    unused = unused_gateways(current) if settings.remove_gateways else []
    if unused:
        summary.append("unused gateways: %d -> none" % len(unused))
    module = find_g722_module()
    return Plan(links, proxies, state, writes, summary, module, g722_problem(module) if state["g722"] else "")


def is_installed(source, target):
    """Whether a file is already where it is used, in this very version."""
    return os.path.exists(target) and filecmp.cmp(source, target, shallow=False)


def moves_trunk_port(changes):
    """Whether these changes move the port where Talk takes calls from providers."""
    return any(path == ("config", "nat_needs_static_port") for path, _, _ in changes)


def print_table(rows):
    width = max(len(label) for label, _ in rows)
    for label, value in rows:
        print("%s  %s" % (label.ljust(width), value))


def box_rows(state):
    return (
        ("LAN box", "%s, %s" % (state["box"], "answers" if answers_sip(state["box"]) else "no answer")),
        ("Phone system", "%s:%d, as the box has to know it" % (state["lan"], SIP_PORT)),
    )


def print_plan(plan):
    links, state = plan.links, plan.state
    print_table([
        ("Trunk", state["trunk"]),
        *(box_rows(state) if state["box"] else (
            ("Proxy", ", ".join("%s (%s)" % item for item in plan.proxies.items())),
            ("Internet", "%s, %s" % (links.wan, links.wan_ip)),
            ("VoIP WAN", "%s, %s" % (links.voip, links.voip_ip)),
            ("Route", "to %s through the VoIP WAN (table %s)" % (state["network"], links.table)),
        )),
        ("Codecs", state["codecs"].replace(",", ", ") or "the way Talk has them"),
        ("Short codes", "numbers matching %s" % state["pattern"] if state["pattern"] else "off"),
    ])
    print("\nChanges in Talk:" if plan.summary else "\nTalk's settings are already right.")
    for line in sorted(plan.summary):
        print("  " + line)
    if plan.g722_problem:
        print("\nG.722 is left out: %s." % plan.g722_problem)
    g722 = state["g722"] and not plan.g722_problem
    new_module = g722 and not is_installed(plan.module, G722_PATH)
    if (new_module or moves_trunk_port(plan.writes)
            or not freeswitch_is_set_up(bool(state["pattern"]), g722)):
        print("\nFreeSWITCH has to restart. Phones are offline for up to a minute.")


def cmd_check(args):
    print_plan(make_plan(load_settings(args.config), args.ignore_mac_check))
    print("\nThis was only a check. Nothing has been changed.")


def cmd_install(args):
    plan = make_plan(load_settings(args.config), args.ignore_mac_check)
    require_idle_line()
    print_plan(plan)
    print("\nInstalling. This takes a minute or two.")
    links, state, previous = plan.links, plan.state, load_state()
    if previous:
        run("systemctl", "stop", "talk-ims-watch.service", "talk-ims-guard.service")
        drop_rules(previous["network"])
        drop_box_rules(previous)

    # The way back is saved before anything is changed.
    save_state(state)
    write_talk(plan.writes)
    g722 = state["g722"] and not plan.g722_problem
    new_module = g722 and not is_installed(plan.module, G722_PATH)
    for source, target in ((os.path.abspath(__file__), SCRIPT_PATH), (plan.module, G722_PATH)):
        if os.path.exists(source) and not is_installed(source, target):
            # Not overwritten in place, because FreeSWITCH crashes if its loaded module changes.
            shutil.copyfile(source, target + ".new")
            os.replace(target + ".new", target)
    if not state["box"]:
        ensure_rule(links.wan_ip, state["network"], links.table)
        forget_connections(links.wan_ip, state["network"])

    helper = bool(state["pattern"]) and start_helper()
    restarting = new_module or moves_trunk_port(plan.writes) or not freeswitch_is_set_up(helper, g722)
    if restarting and not set_up_freeswitch(helper, g722):
        print("FreeSWITCH does not start with short codes and G.722, so both are left out.")
        state.update(pattern="", g722=False, hd_line=False)
    elif state["pattern"] and not helper:
        print("The short code helper does not start here, so short codes are off.")
        state["pattern"] = ""
    save_state(state)
    if not state["pattern"]:
        remove_service("talk-ims-shortcode")
    if not restarting:
        reload_settings(state["gateway"])
    start_service("talk-ims-watch")
    start_service("talk-ims-guard")

    if state["box"]:
        time.sleep(5)  # for the services
    elif not wait_for_registration(state["gateway"], 90):
        print("The trunk has not registered yet. Check its username and password in Talk.")
    print()
    cmd_status(args)


def cmd_uninstall(args):
    state = installed_state()
    require_idle_line()
    remove_service("talk-ims-watch")
    remove_service("talk-ims-guard")
    problem, kept, restored = None, False, []
    try:
        current = read_talk()
        target = undo(current, state["changes"])
        restored = changes_between(current, target)
        write_talk(restored)
        kept = any(target.get(path) != old for path, old, _ in state["changes"])
    except SetupError as error:
        problem = error
    drop_rules(state["network"])
    drop_box_rules(state)
    if freeswitch_is_set_up(False, False) and not moves_trunk_port(restored):
        reload_settings(state["gateway"])
    else:
        set_up_freeswitch(False, False)
    remove_service("talk-ims-shortcode")  # not before FreeSWITCH has let go of it
    if problem:
        raise SetupError(
            "%s\nEverything else is removed, but Talk's settings are not restored. Run uninstall again once "
            "Talk is running, or delete %s if Talk is gone." % (problem, HOME))
    shutil.rmtree(HOME)
    print("Uninstalled. Talk's settings are back to what they were%s." % (
        ", except for what was changed in Talk since the install" if kept else ""))


def hd_voice(state):
    """How far HD voice works at the moment."""
    if state["g722"] and not g722_is_loaded():
        return "not active, " + (g722_problem(G722_PATH) or "%s does not load" % G722_MODULE)
    if state["hd_line"]:
        return "on"
    if not set(HD_CODECS).intersection(state["codecs"].split(",")):
        return "off"
    return "; ".join(filter(None, ("only between your own phones", state.get("hd_line_note"))))


def installed_version(state):
    """The version on the gateway. The script that shows it is often another copy, sent by deploy.ps1."""
    version = state.get("version", "1.0.0")
    return version if version == VERSION else "%s, but this copy of the script is %s" % (version, VERSION)


def ims_status(state):
    links = find_links(state["wan"], state["voip"])
    registration = gateway_state(state["gateway"])
    twins = shared_mac(links.voip)
    return (
        ("Trunk", "%s, %s" % (state["trunk"], "registered" if registration == "REGED" else
                              "not registered (%s)" % registration)),
        ("Proxy", ", ".join(state["proxies"])),
        ("Internet", "%s, %s" % (links.wan, links.wan_ip or "no address")),
        ("VoIP WAN", "%s, %s" % (links.voip, links.voip_ip or "no address")),
        ("MAC address", "shared with %s, see the README" % ", ".join(twins) if twins else "ok"),
        ("Route", " ".join(only(our_rules(state["network"])) or ["missing"])),
    )


def box_status(state):
    address = profile_address(TRUNK_PROFILE)
    if gateway_state(state["gateway"]) == "unknown":
        trunk = "FreeSWITCH does not have it"
    elif address != (state["lan"], str(state["trunk_port"])):
        trunk = "not reachable for the box. Is Static Signaling Port on in Talk?"
    else:
        trunk = "ready, without a login"
    return (
        ("Trunk", "%s, %s" % (state["trunk"], trunk)),
        *box_rows(state),
        ("Forwarding", "ok" if all(map(has_rule, box_rules(state))) else "missing"),
    )


def cmd_status(args):
    state = installed_state()
    source = dialplan_source()
    try:
        unused = len(unused_gateways(read_talk())) or "none"
    except SetupError:
        unused = "unknown, Talk's database does not answer"
    services = {name: output("systemctl", "is-active", name).strip() or "unknown" for name in SERVICES}
    if not state["pattern"]:
        del services["talk-ims-shortcode"]
    print_table([
        ("Version", installed_version(state)),
        ("Installed", state["installed"]),
        *(box_status(state) if state.get("box") else ims_status(state)),
        ("Codecs", state["codecs"].replace(",", ", ") or "the way Talk has them"),
        ("HD voice", hd_voice(state)),
        ("Short codes", "off" if not state["pattern"] else "on" if source == "helper" else "not active"),
        ("Unused gateways", unused),
        ("Services", ", ".join("%s %s" % item for item in services.items())),
    ])


def setup_is_done():
    return psql("select data->'setup_complete' from config") == "true"


def cmd_unlock(args):
    """Skip Talk's setup, which insists on a Ubiquiti account, one of their phones and a few countries."""
    if setup_is_done():
        print("Talk's setup is done already, there is nothing to unlock.")
        return
    psql(statement(("config", "setup_complete"), True))
    if not setup_is_done():
        raise SetupError("Talk has no settings yet. Wait until it has started for the first time.")
    run("systemctl", "restart", "unifi-talk", timeout=120)
    print("UniFi Talk is unlocked. Give it a minute to start, then open it.")


def cmd_lock(args):
    """Bring Talk's setup back, for example to sign up for Ubiquiti's own phone service."""
    if psql("select data->>'owner_sso_id' from config"):
        raise SetupError("Talk was set up with a Ubiquiti account. That is not something to undo here.")
    require_idle_line()
    psql(statement(("config", "setup_complete"), None))
    run("systemctl", "restart", "unifi-talk", timeout=120)
    print("UniFi Talk shows its own setup again.")


def cmd_proxy(args):
    print("\n".join(installed_state()["proxies"]))


def cmd_discover(args):
    settings = load_settings(args.config) if os.path.exists(args.config) else Settings()
    if settings.box:
        raise SetupError("with provider.lan_box there is no proxy to look for")
    links = find_links(settings.wan, settings.voip)
    if not links.voip_ip:
        raise SetupError("cannot find the VoIP WAN. Check in UniFi that it is up and has an address.")
    realm = settings.realm
    if not realm:
        try:
            talk = read_talk()
            trunk, name = pick_trunk(talk, settings.trunk)
            realm = talk.get(("trunk", trunk, "param", "realm")) or name
        except SetupError:
            pass  # Without a trunk there is still the search domain to go by.
    servers, domains = provider_dns(settings, links.voip)
    found = discover_proxies(settings, links, realm)
    print_table([
        ("VoIP WAN", "%s, %s" % (links.voip, links.voip_ip)),
        ("DNS servers", ", ".join(servers) or "none in the DHCP lease"),
        ("Domains", ", ".join(domains) or "none in the DHCP lease"),
        ("Proxy", ", ".join("%s (%s)" % item for item in found.items()) or "not found"),
    ])
    return 0 if found else 1


def require_gateway():
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        raise SetupError("this has to run as root on the gateway")
    missing = [tool for tool in ("fs_cli", "psql", "ip", "conntrack", "systemctl") if not shutil.which(tool)]
    if missing:
        raise SetupError("%s not found. Is UniFi Talk installed here?" % ", ".join(missing))


def main():
    parser = argparse.ArgumentParser(prog="talk_ims.py", description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(metavar="COMMAND", required=True)

    def add(name, action, **options):
        command = commands.add_parser(name, **options)
        command.set_defaults(action=action)
        return command

    config = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.ini")
    add("unlock", cmd_unlock, help="open Talk without its setup and without a Ubiquiti account")
    for name, action, text in (
        ("check", cmd_check, "show what install would do, without doing it"),
        ("install", cmd_install, "install, or apply a changed config.ini"),
    ):
        command = add(name, action, help=text)
        command.add_argument("--config", default=config, metavar="FILE")
        command.add_argument("--ignore-mac-check", action="store_true",
                             help="accept a VoIP WAN that shares its MAC address")
    add("discover", cmd_discover, help="look for the provider's proxy").add_argument(
        "--config", default=config, metavar="FILE")
    add("status", cmd_status, help="show the state of the trunk and the services")
    add("proxy", cmd_proxy, help="print the provider's proxy addresses")
    add("uninstall", cmd_uninstall, help="remove everything and restore Talk's settings")
    add("lock", cmd_lock, help="bring Talk's own setup back")
    # Run by the services.
    add("watch", cmd_watch)
    add("guard", cmd_guard)
    add("shortcodes", cmd_shortcodes)

    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)
    try:
        require_gateway()
        return args.action(args)
    except SetupError as error:
        print("error: %s" % error, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
