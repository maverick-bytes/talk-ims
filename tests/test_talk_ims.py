"""Run with: python3 -m unittest discover tests"""

import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlencode

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import talk_ims  # noqa: E402
from talk_ims import Settings, SetupError  # noqa: E402

NUMBER = "+12025550100"
OTHER_NUMBER = "+12025550199"


def sample_talk():
    """A trunk whose number belongs to extension 0001, and a group with everybody in it."""
    return {
        ("trunk", 1, "name"): "My line",
        ("trunk", 1, "param", "realm"): "voice.example.net",
        ("trunk", 1, "param", "proxy"): "proxy.example.net",
        ("number", NUMBER): 1,
        ("user", 1, "ext"): "0001",
        ("user", 1, "did"): NUMBER,
        ("user", 1, "outbound_caller_id"): "self",
        ("user", 2, "ext"): "0002",
        ("user", 3, "ext"): "0003",
        ("user", 3, "did"): OTHER_NUMBER,
        ("user", 3, "outbound_caller_id"): "self",
        ("group", 7, "name"): "Front desk",
        ("group", 7, "member", 1): True,
        ("group", 7, "member", 2): True,
        ("group", 7, "member", 3): True,
        ("group", 8, "name"): "Nobody",
    }


def assigned(text):
    """The sample after talk_ims has assigned the number the way this [talk] section says."""
    talk = sample_talk()
    talk_ims.assign_number(talk, 1, Settings("[talk]\n" + text))
    return talk


class SettingsTest(unittest.TestCase):
    def test_example_file_matches_the_defaults(self):
        example = talk_ims.load_settings(os.path.join(ROOT, "config.ini.example"))
        self.assertEqual(vars(example), vars(Settings()))

    def test_byte_order_mark_is_ignored(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "config.ini")
            with open(path, "wb") as handle:
                handle.write("\ufeff[talk]\r\ngroup = Zoë's desk\r\n".encode())
            self.assertEqual(talk_ims.load_settings(path).group, "Zoë's desk")

    def test_values_are_tidied_up(self):
        settings = Settings(
            "[provider]\nproxy_ip = 172.20.0.1, 172.20.0.2\nims_network = 172.20.1.9/16\ntransport = UDP\n"
            "[talk]\ndialing_country = us\n[audio]\ncodecs = PCMA, PCMU\n")
        self.assertEqual(settings.proxies, ["172.20.0.1", "172.20.0.2"])
        self.assertEqual(settings.network, "172.20.0.0/16")
        self.assertEqual(settings.transport, "udp")
        self.assertEqual(settings.country, "US")
        self.assertEqual(settings.codecs, ["PCMA", "PCMU"])

    def test_codecs(self):
        self.assertEqual(Settings().codecs, ["G722", "PCMA", "PCMU"])
        self.assertTrue(Settings().hd_line)
        self.assertEqual(Settings("[audio]\ncodecs = pcmu, g.722").codecs, ["PCMU", "G722"])
        self.assertTrue(Settings("[audio]\ncodecs = OPUS, PCMU").hd_line)
        self.assertFalse(Settings("[audio]\ncodecs = PCMA, PCMU").hd_line)
        self.assertEqual(Settings("[audio]\ncodecs =").codecs, [])

    def test_box_on_the_lan(self):
        self.assertEqual(Settings().box, "")
        self.assertEqual(Settings("[provider]\nlan_box = 192.168.1.50").box, "192.168.1.50:5060")
        self.assertEqual(Settings("[provider]\nlan_box = 192.168.1.50:5062").box, "192.168.1.50:5062")

    def test_mistakes_are_reported(self):
        for text in (
            "proxy_ip = 172.20.0.1",
            "[provider]\nproxy_ip = proxy.example.net",
            "[provider]\nims_network = 172.20.0.0/40",
            "[provider]\ntransport = tls",
            "[provider]\nlan_box = box.example.net",
            "[provider]\nlan_box = 192.168.1.50:sip",
            "[provider]\nlan_box = 192.168.1.50:70000",
            "[provider]\nlan_box = 198.51.100.7",
            "[provider]\nlan_box = 192.168.1.50\nproxy_ip = 172.20.0.1",
            "[talk]\ndialing_country = USA",
            "[talk]\ndialling_country = US",
            "[talk]\ngroup = A\nextension = 0001",
            "[talk]\nphone_number = 100",
            "[audio]\ncodecs = G729, PCMA",
            "[audio]\ncodecs = G722, OPUS",
            "[audio]\nhd_line = maybe",
            "[shortcodes]\nenabled = maybe",
            "[shortcodes]\npattern = [1-9",
        ):
            with self.subTest(text), self.assertRaises(SetupError):
                Settings(text)


class NumberTest(unittest.TestCase):
    def test_group_gets_the_number(self):
        talk = assigned("group = Front desk")
        self.assertTrue(talk[("group", 7, "number", NUMBER)])
        self.assertNotIn(("user", 1, "did"), talk)
        self.assertEqual(talk[("user", 1, "outbound_caller_id")], "7")
        self.assertEqual(talk[("user", 2, "outbound_caller_id")], "7")

    def test_member_with_an_own_number_keeps_it(self):
        talk = assigned("group = Front desk")
        self.assertEqual(talk[("user", 3, "did")], OTHER_NUMBER)
        self.assertEqual(talk[("user", 3, "outbound_caller_id")], "self")

    def test_extension_gets_the_number_from_its_previous_owner(self):
        talk = assigned("extension = 0002\nphone_number = +1 (202) 555-0100")
        self.assertEqual(talk_ims.find(talk, "user", "did", NUMBER), [2])
        self.assertEqual(talk[("user", 2, "outbound_caller_id")], "self")
        self.assertNotIn(("user", 1, "outbound_caller_id"), talk)

    def test_impossible_requests_are_refused(self):
        for text in (
            "group = Back desk",
            "group = Nobody",
            "extension = 0099",
            "extension = 0003",
            "extension = 0002\nphone_number = 5550123",
        ):
            with self.subTest(text), self.assertRaises(SetupError):
                assigned(text)

    def test_number_of_another_group_is_not_taken(self):
        talk = sample_talk()
        talk[("group", 8, "number", NUMBER)] = True
        with self.assertRaises(SetupError):
            talk_ims.assign_number(talk, 1, Settings("[talk]\ngroup = Front desk"))


class UndoTest(unittest.TestCase):
    def setUp(self):
        self.before = sample_talk()
        self.after = {
            **assigned("group = Front desk"),
            **talk_ims.trunk_settings(1, "voice.example.net", ["172.20.0.1"], "udp"),
            ("config", "dialing_country"): "US",
        }
        self.changes = talk_ims.changes_between(self.before, self.after)

    def test_undo_brings_everything_back(self):
        self.assertEqual(talk_ims.undo(self.after, self.changes), self.before)

    def test_later_changes_in_talk_survive(self):
        self.after[("config", "dialing_country")] = "CA"
        self.assertEqual(talk_ims.undo(self.after, self.changes)[("config", "dialing_country")], "CA")

    def test_reassigned_number_is_not_given_to_two_people(self):
        del self.after[("group", 7, "number", NUMBER)]
        self.after[("user", 2, "did")] = NUMBER
        restored = talk_ims.undo(self.after, self.changes)
        self.assertEqual(talk_ims.find(restored, "user", "did", NUMBER), [2])


class SqlTest(unittest.TestCase):
    def test_quotes_are_escaped(self):
        self.assertEqual(talk_ims.quote("Zoë's"), "'Zoë''s'")
        self.assertEqual(talk_ims.quote(None), "null")
        self.assertIn("O''Neill", talk_ims.statement(("trunk", 1, "param", "from-domain"), "O'Neill"))

    def test_every_kind_of_setting_can_be_set_and_removed(self):
        for path in (
            ("config", "dialing_country"),
            ("trunk", 1, "param", "proxy"),
            ("trunk", 1, "allow", "172.20.0.1/32"),
            ("group", 7, "number", NUMBER),
            ("user", 1, "did"),
        ):
            with self.subTest(path):
                self.assertNotEqual(talk_ims.statement(path, "x"), talk_ims.statement(path, None))


ADDRESSES = """\
1: lo    inet 127.0.0.1/8 scope host lo\\       valid_lft forever preferred_lft forever
5: eth0.20    inet 172.20.4.7/19 brd 172.20.31.255 scope global dynamic eth0.20\\       valid_lft 900sec
9: ppp0    inet 198.51.100.7 peer 198.51.100.1/32 scope global ppp0\\       valid_lft forever
12: br0    inet 192.168.1.1/24 brd 192.168.1.255 scope global br0\\       valid_lft forever
"""
ROUTES = """\
default via 172.20.0.1 dev eth0.20 table 201.ppp0 metric 200
default via 172.20.0.1 dev eth0.20 table 178.eth0.20 proto dhcp
default dev ppp0 table 201.ppp0 scope link
192.168.1.0/24 dev br0 proto kernel scope link src 192.168.1.1
"""
VLANS = """\
14: eth0.30@eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue
15: eth0.20@eth0: <BROADCAST,MULTICAST,UP,LOWER_UP> mtu 1500 qdisc noqueue
"""


class NetworkTest(unittest.TestCase):
    def outputs(self, **answers):
        def output(*command):
            return next((text for word, text in answers.items() if word in command), "")
        return mock.patch.object(talk_ims, "output", output)

    def test_both_wans_are_found(self):
        with self.outputs(addr=ADDRESSES, route=ROUTES):
            self.assertEqual(talk_ims.find_links(), (
                "ppp0", "198.51.100.7", "eth0.20", "172.20.4.7", "178.eth0.20"))

    def test_two_candidates_are_no_answer(self):
        second = "6: eth1    inet 192.168.8.20/24 scope global dynamic eth1\\       valid_lft 900sec\n"
        route = "default via 192.168.8.1 dev eth1 table 177.eth1\n"
        with self.outputs(addr=ADDRESSES + second, route=ROUTES + route):
            self.assertEqual(talk_ims.find_links().voip, "")
            self.assertEqual(talk_ims.find_links(voip="eth0.20").voip_ip, "172.20.4.7")

    def test_shared_mac_address_is_noticed(self):
        macs = {"eth0": "02:00:00:00:00:01", "eth0.30": "02:00:00:00:00:01", "eth0.20": "02:00:00:00:00:01"}
        with self.outputs(link=VLANS), mock.patch.object(talk_ims, "mac_address", macs.get):
            self.assertEqual(talk_ims.shared_mac("eth0.20"), ["eth0", "eth0.30"])
            macs["eth0.20"] = "02:00:00:00:00:02"
            self.assertEqual(talk_ims.shared_mac("eth0.20"), [])

    def test_only_our_own_rules_are_touched(self):
        rules = (
            "0:\tfrom all lookup local\n"
            "99:\tfrom 192.168.1.50 lookup 201.ppp0\n"
            "99:\tfrom 198.51.100.7 to 172.16.0.0/12 lookup 178.eth0.20\n")
        with self.outputs(rule=rules), mock.patch.object(talk_ims, "run") as run:
            wanted = ("198.51.100.7", "172.16.0.0/12", "178.eth0.20")
            self.assertFalse(talk_ims.ensure_rule(*wanted))
            talk_ims.drop_rules("172.16.0.0/12")
        self.assertEqual(run.call_count, 1)
        self.assertIn("198.51.100.7", run.call_args.args)

    def test_private_ranges(self):
        self.assertEqual(talk_ims.private_range("172.31.0.1"), "172.16.0.0/12")
        self.assertEqual(talk_ims.private_range("100.64.0.1"), "100.64.0.0/10")
        self.assertEqual(talk_ims.private_range("203.0.113.1"), "")


class DnsTest(unittest.TestCase):
    IDENT = b"\x12\x34"

    def answer(self):
        """proxy.example.net is an alias of sbc.example.net, which has two addresses."""
        question = talk_ims.dns_query("proxy.example.net", self.IDENT)[12:]
        domain = b"\xc0\x12"  # points at "example.net" in the question
        alias = b"\xc0\x0c\x00\x05\x00\x01\x00\x00\x00\x3c\x00\x06\x03sbc" + domain
        address = b"\x03sbc" + domain + b"\x00\x01\x00\x01\x00\x00\x00\x3c\x00\x04"
        records = alias + address + b"\xac\x14\x00\x01" + address + b"\xac\x14\x00\x02"
        return self.IDENT + b"\x81\x80\x00\x01\x00\x03\x00\x00\x00\x00" + question + records

    def test_addresses_behind_an_alias(self):
        self.assertEqual(talk_ims.parse_dns_answer(self.answer(), self.IDENT), ["172.20.0.1", "172.20.0.2"])

    def test_damaged_and_foreign_answers(self):
        self.assertEqual(talk_ims.parse_dns_answer(self.answer(), b"\x00\x00"), [])
        for length in range(len(self.answer())):
            found = talk_ims.parse_dns_answer(self.answer()[:length], self.IDENT)
            self.assertLessEqual(set(found), {"172.20.0.1"})

    def test_names_to_try(self):
        names = talk_ims.proxy_names(["ims.example.net"], "voice.ims.example.net")
        self.assertEqual(names[0], "p-cscf.ims.example.net")
        self.assertIn("sbc.example.net", names)
        self.assertEqual(len(names), len(set(names)))
        self.assertEqual(talk_ims.proxy_names([], ""), [])


class ShortCodeTest(unittest.TestCase):
    NO_ROUTE = b'<action application="hangup" data="NO_ROUTE_DESTINATION"/>'

    def fields(self, number, profile="internal"):
        return parse_qs(urlencode({
            "Hunt-Destination-Number": number,
            "Hunt-Context": "phones",
            "variable_sofia_profile_name": profile,
        }))

    def test_which_calls_count(self):
        pattern = Settings().pattern
        for number, profile, status, answer, expected in (
            ("123", "internal", 200, self.NO_ROUTE, True),
            ("123456", "internal", 200, self.NO_ROUTE, True),
            ("1234567", "internal", 200, self.NO_ROUTE, False),
            ("0123", "internal", 200, self.NO_ROUTE, False),
            ("123", "internal", 200, b"<action/>", False),
            ("123", "internal", 500, self.NO_ROUTE, False),
            ("123", "external_talk", 200, self.NO_ROUTE, False),
            ("1{x}", "internal", 200, self.NO_ROUTE, False),
        ):
            with self.subTest(number=number, profile=profile, status=status):
                self.assertEqual(
                    talk_ims.is_short_code(self.fields(number, profile), status, answer, pattern), expected)
        self.assertFalse(talk_ims.is_short_code(self.fields("123"), 200, self.NO_ROUTE, None))

    def test_dialplan(self):
        xml = talk_ims.short_code_dialplan(self.fields("*123#"), "Myline.1", "PCMA")
        self.assertIn('context name="phones"', xml)
        self.assertIn('data="sofia/gateway/Myline.1/*123#"', xml)
        self.assertIn('application="export" data="absolute_codec_string=PCMA"', xml)


class PatchedTest(unittest.TestCase):
    def patch(self, **replacements):
        for name, value in replacements.items():
            patcher = mock.patch.object(talk_ims, name, value, create=name == "print")
            patcher.start()
            self.addCleanup(patcher.stop)


class FreeSwitchFilesTest(PatchedTest):
    CURL = '<param name="gateway-url" value="%s" bindings="dialplan"/>\n' % talk_ims.TALK_DIALPLAN
    MODULES = '<modules>\n    <load module="mod_opus"/>\n\n    <!-- more -->\n  </modules>\n</document>\n'

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.restarts = []
        self.patch(XML_CURL=os.path.join(folder.name, "curl"), MODULES=os.path.join(folder.name, "modules"),
                   restart_freeswitch=lambda: self.restarts.append(self.read()) or True)
        self.write(self.CURL, self.MODULES)

    def write(self, curl, modules):
        for path, text in ((talk_ims.XML_CURL, curl), (talk_ims.MODULES, modules)):
            with open(path, "w") as handle:
                handle.write(text)

    def read(self):
        texts = []
        for path in (talk_ims.XML_CURL, talk_ims.MODULES):
            with open(path) as handle:
                texts.append(handle.read())
        return tuple(texts)

    def test_both_are_added_and_removed_again(self):
        self.assertTrue(talk_ims.set_up_freeswitch(True, True))
        curl, modules = self.read()
        self.assertIn(talk_ims.HELPER_DIALPLAN, curl)
        self.assertIn('<load module="mod_g722" path="/data/talk-ims"/>\n  </modules>', modules)
        self.assertTrue(talk_ims.set_up_freeswitch(False, False))
        self.assertEqual(self.read(), (self.CURL, self.MODULES))
        self.assertEqual(len(self.restarts), 2)

    def test_whether_something_has_to_change(self):
        self.assertTrue(talk_ims.freeswitch_is_set_up(False, False))
        self.assertFalse(talk_ims.freeswitch_is_set_up(True, False))
        self.assertFalse(talk_ims.freeswitch_is_set_up(False, True))
        talk_ims.set_up_freeswitch(True, True)
        self.assertTrue(talk_ims.freeswitch_is_set_up(True, True))

    def test_another_g722_line_is_replaced(self):
        line = '    <load module="mod_g722" path="/somewhere/else"/>\n'
        self.write(self.CURL, self.MODULES.replace("\n\n", "\n" + line + "\n"))
        talk_ims.set_up_freeswitch(False, True)
        self.assertEqual(self.read()[1].count("mod_g722"), 1)
        talk_ims.set_up_freeswitch(False, False)
        self.assertEqual(self.read()[1], self.MODULES)

    def test_module_has_to_fit_freeswitch(self):
        path = talk_ims.MODULES + ".so"
        self.patch(fs_cli=lambda command: "FreeSWITCH Version 1.11.5-release (git 9cc7c23)")
        self.assertIn("is missing", talk_ims.g722_problem(path))
        for content, answer in (
            (b"\x7fELF made for FreeSWITCH 1.11\0", ""),
            (b"\x7fELF made for FreeSWITCH 1.12\0", "made for FreeSWITCH 1.12, and Talk has 1.11"),
            (b"\x7fELF", "unknown version"),
        ):
            with open(path, "wb") as handle:
                handle.write(content)
            self.assertIn(answer, talk_ims.g722_problem(path))
            self.assertEqual(answer == "", talk_ims.g722_problem(path) == "")

    def test_both_are_left_out_when_freeswitch_does_not_start(self):
        self.patch(restart_freeswitch=lambda: "mod_g722" not in self.read()[1])
        self.assertFalse(talk_ims.set_up_freeswitch(True, True))
        self.assertEqual(self.read(), (self.CURL, self.MODULES))


class LineSwitcherTest(PatchedTest):
    """A call between the provider ("line") and a phone, in a FreeSWITCH that only exists here."""

    def setUp(self):
        self.now = self.refreshed = 0
        self.asked = []
        self.recorded = set()
        self.modules = {"mod_g722"}
        self.provider = "G722"
        self.connect(phone="opus")
        self.patch(fs_cli=self.fs_cli, save_state=mock.Mock(), log=mock.Mock(),
                   time=mock.Mock(monotonic=lambda: self.now, sleep=lambda seconds: None))
        self.switcher = talk_ims.LineSwitcher(
            {"hd_line": True, "codecs": "G722,OPUS,PCMA", "gateway": "Myline.1", "proxies": ["172.20.0.1"]})

    def connect(self, phone, gateway="Myline.1", number="2025550123", state="ACTIVE"):
        self.now += 100
        common = {"callstate": state, "call_uuid": "phone%d" % self.now}
        self.sides = {
            "line%d" % self.now: {**common, "name": "sofia/external_talk/" + number, "read_rate": "8000"},
            "phone%d" % self.now: {**common, "name": "sofia/internal/0001", "read_rate": "8000"},
        }
        self.line, self.phone = self.sides
        self.details = {
            self.line: {"Call-Direction": "outbound", "Caller-Destination-Number": number,
                        "variable_sip_gateway_name": gateway, "variable_rtp_use_codec_ptime": "20"},
            self.phone: {"variable_current_application": "bridge", "variable_rtp_use_codec_ptime": "20"},
        }
        self.use(self.line, "PCMA")
        self.use(self.phone, phone)

    def use(self, side, codec):
        rate = {"PCMA": "8000", "G722": "16000", "opus": "48000"}[codec]
        self.sides[side]["read_rate"] = rate
        self.details[side].update({"Channel-Read-Codec-Name": codec, "Channel-Read-Codec-Rate": rate})

    def fs_cli(self, command):
        name, side, *rest = command.split(" ", 2) + ["", ""]
        if command == "show channels as json":
            return json.dumps({"rows": [{"uuid": uuid, **row} for uuid, row in self.sides.items()]})
        if name == "module_exists":
            return "true\n" if side in self.modules else "false\n"
        if side not in self.sides:
            return "-ERR No such channel!\n"
        if name == "uuid_dump":
            return "".join("%s: %s\n" % item for item in self.details[side].items())
        if name == "uuid_buglist":
            return "<media-bug>" if side in self.recorded else "<media-bugs></media-bugs>"
        if name == "uuid_media_reneg":
            self.asked.append(rest[0])
            if self.provider == "fails":
                self.sides.clear()
            elif self.provider in rest[0]:
                self.use(side, self.provider.replace("OPUS", "opus"))
            elif self.provider != "ignores":
                self.details[side]["variable_sip_invite_failure_status"] = "488"
        if name == "uuid_broadcast":
            self.refreshed += 1
            self.details[side]["variable_current_application"] = "playback"
        if name == "uuid_setvar":
            variable, _, value = rest[0].partition(" ")
            self.details[side]["variable_" + variable] = value
        return "+OK\n"

    def wait(self, seconds):
        for _ in range(seconds):
            self.switcher.check()
            self.now += 1

    def test_provider_is_asked_once(self):
        self.wait(1)
        self.assertEqual(self.asked, [])
        self.wait(20)
        self.assertEqual(self.asked, ["=G722,OPUS"])
        self.assertEqual(self.details[self.line]["Channel-Read-Codec-Name"], "G722")

    def test_answer_is_noticed_quickly(self):
        self.connect(phone="opus", state="RINGING")
        self.assertEqual(self.switcher.check(), 0.3)
        self.connect(phone="opus")
        self.assertEqual(self.switcher.check(), 0.3)
        self.now += 1
        self.assertIsNone(self.switcher.check())
        self.assertEqual(len(self.asked), 1)
        self.sides.clear()
        self.assertIsNone(self.switcher.check())

    def test_provider_with_opus_only(self):
        self.provider = "OPUS"
        self.wait(5)
        self.assertEqual(self.details[self.line]["Channel-Read-Codec-Name"], "opus")
        self.assertEqual(self.refreshed, 0)
        self.connect(phone="G722")
        self.wait(5)
        self.assertEqual(self.refreshed, 1)
        self.assertTrue(self.switcher.state["hd_line"])

    def test_only_codecs_that_work_are_asked_for(self):
        self.modules.clear()
        self.wait(5)
        self.assertEqual(self.asked, ["=OPUS"])
        self.switcher.state["codecs"] = "G722,PCMA"
        self.connect(phone="opus")
        self.wait(5)
        self.assertEqual(self.asked, ["=OPUS"])

    def test_calls_that_are_left_alone(self):
        for call in (
            {"phone": "PCMA"},
            {"phone": "G722", "gateway": "Other line.2"},
            {"phone": "G722", "number": "112"},
            {"phone": "G722", "state": "HELD"},
        ):
            with self.subTest(call):
                self.connect(**call)
                self.wait(5)
                self.assertEqual(self.asked, [])

    def test_recorded_line_has_to_wait(self):
        self.recorded.add(self.line)
        self.wait(10)
        self.assertEqual(self.asked, [])
        self.recorded.clear()
        self.wait(3)
        self.assertEqual(len(self.asked), 1)

    def test_phone_is_refreshed_if_sound_is_converted(self):
        self.wait(5)
        self.assertEqual(self.refreshed, 1)
        self.assertEqual(self.details[self.phone]["variable_current_application"], "bridge")
        self.connect(phone="G722")
        self.wait(5)
        self.assertEqual(self.refreshed, 1)
        self.connect(phone="G722")
        self.recorded.add(self.phone)
        self.wait(5)
        self.assertEqual(self.refreshed, 2)

    def test_provider_goes_back_to_g711(self):
        self.wait(5)
        self.use(self.line, "PCMA")
        self.wait(5)
        self.assertEqual((len(self.asked), self.refreshed), (1, 2))

    def test_provider_that_ends_calls_is_not_asked_again(self):
        for provider, still_asking in (
            ("fails", True), ("refuses", True), ("fails", True), ("fails", False), ("G722", False),
        ):
            self.provider = provider
            self.connect(phone="G722")
            self.wait(5)
            self.assertEqual(self.switcher.state["hd_line"], still_asking)
        self.assertEqual(len(self.asked), 4)

    def test_provider_that_does_not_answer(self):
        self.provider = "ignores"
        for _ in range(2):
            self.connect(phone="G722")
            self.wait(30)
            self.assertTrue(self.switcher.state["hd_line"])
            self.sides.clear()
            self.wait(1)
        self.assertFalse(self.switcher.state["hd_line"])


class GatewayTest(PatchedTest):
    def setUp(self):
        self.gateways = ["192.0.2.129", "192.0.2.128", "Myline.1", "Talk"]
        self.patch(fs_cli=self.fs_cli, log=mock.Mock())

    def fs_cli(self, command):
        """FreeSWITCH's list, in which short names are moved to the right, and its command to remove one."""
        if command == "sofia status gateway":
            rows = ["Profile::Gateway-Name"] + ["external_talk::" + name for name in self.gateways]
            return "".join("%25s\tsip:x\tNOREG\t  0.00\t0/0\t0/0\n" % row for row in rows)
        *words, name = command.split()
        self.assertEqual(words, ["sofia", "profile", "external_talk", "killgw"])
        self.gateways.remove(name)
        return "+OK gateway marked for deletion.\n"

    def test_name_of_a_trunk(self):
        self.gateways += ["Phone.21", "Phone.2.12025550100"]
        for trunk, name, gateway in (
            (1, "My line", "Myline.1"),
            (2, "Phone", "Phone.2.12025550100"),
            (3, "Fiber-Phone (new)/old_1", "FiberPhonenewold1.3"),
        ):
            self.assertEqual(talk_ims.find_gateway(trunk, name), gateway)

    def test_which_ones_are_unused(self):
        talk = sample_talk()
        self.assertEqual(talk_ims.unused_gateways(talk), ["192.0.2.129", "192.0.2.128", "Talk"])
        self.gateways.append("10.20.30.4")
        self.assertIn("10.20.30.4", talk_ims.unused_gateways(talk))
        talk[("trunk", 4, "name")] = "10.20.30"  # a peculiar name, but a trunk of the user
        self.assertNotIn("10.20.30.4", talk_ims.unused_gateways(talk))
        talk[("config", "gateway_proxy")] = "example.pstn.example.net"
        self.assertEqual(talk_ims.unused_gateways(talk), [])

    def test_guard_removes_them(self):
        state = {"remove_gateways": False}
        self.patch(installed_state=lambda: state, read_talk=sample_talk)
        guard = talk_ims.SettingsGuard()
        guard.check_trunk = guard.check_freeswitch = mock.Mock()
        guard.check()
        self.assertEqual(len(self.gateways), 4)
        state["remove_gateways"] = True
        for _ in range(2):
            guard.check()
            self.assertEqual(self.gateways, ["Myline.1"])
        talk_ims.log.assert_called_once_with("unused gateways removed: 192.0.2.129, 192.0.2.128, Talk")


def message(*lines, body=""):
    return "\r\n".join([*lines, "", body]).encode()


class BoxRelayTest(unittest.TestCase):
    """The box is 192.168.1.5, Talk's LAN address is 192.168.1.1, and its Internet address 198.51.100.7."""

    def setUp(self):
        self.relay = talk_ims.BoxRelay({"box": "192.168.1.5:5062", "lan": "192.168.1.1", "trunk_port": 6767})

    def test_call_from_talk(self):
        sent = message(
            "INVITE sip:100@192.168.1.5:5062 SIP/2.0",
            "v:SIP/2.0/UDP 198.51.100.7:6767;rport;branch=z9hG4bK1",
            "f:<sip:0199@198.51.100.7>;tag=1",
            "m:<sip:gw+isp.1@198.51.100.7:6767;transport=udp;gw=isp.1>",
            "l:46",
            body="o=- 1 1 IN IP4 198.51.100.7\r\nc=IN IP4 198.51.100.7\r\nm=audio 30000 RTP/AVP 0\r\n")
        wanted = message(
            "INVITE sip:100@192.168.1.5:5062 SIP/2.0",
            "v:SIP/2.0/UDP 192.168.1.1:5060;rport;branch=z9hG4bK1",
            "f:<sip:0199@192.168.1.1>;tag=1",
            "m:<sip:gw+isp.1@192.168.1.1:5060;transport=udp;gw=isp.1>",
            "l:75",
            body="o=- 1 1 IN IP4 192.168.1.1\r\nc=IN IP4 192.168.1.1\r\nm=audio 30000 RTP/AVP 0\r\n")
        self.assertEqual(self.relay.to_box(sent), wanted)
        self.assertEqual(len(wanted.partition(b"\r\n\r\n")[2]), 75)

    def test_call_from_the_box(self):
        body = "c=IN IP4 192.168.1.5\r\n"
        self.assertEqual(
            self.relay.to_talk(message(
                "INVITE sip:0199@192.168.1.1:5060 SIP/2.0",
                "Via: SIP/2.0/UDP 192.168.1.5:5062;branch=z9hG4bK1",
                "Contact: <sip:box@192.168.1.5:5062>",
                "Record-Route: <sip:192.168.1.50>",
                "Content-Length: 22",
                body=body)),
            message(
                "INVITE sip:0199@192.168.1.1:6767 SIP/2.0",
                "Via: SIP/2.0/UDP 127.0.0.50:5062;branch=z9hG4bK1",
                "Contact: <sip:box@127.0.0.50:5062>",
                "Record-Route: <sip:192.168.1.50>",
                "Content-Length: 22",
                body=body))  # Talk sends the sound to the box itself

    def test_answers_find_their_way_back(self):
        via = "Via: SIP/2.0/UDP 192.168.1.5:5062;branch=z9hG4bK1"
        asked = self.relay.to_talk(message("OPTIONS sip:192.168.1.1 SIP/2.0", via))
        returned = asked.split(b"\r\n")[1].decode() + ";received=127.0.0.50"
        self.assertEqual(self.relay.to_box(message("SIP/2.0 200 OK", returned)),
                         message("SIP/2.0 200 OK", via + ";received=192.168.1.5"))

    def test_hold_and_other_data_stay_as_they_are(self):
        for data in (message("INVITE sip:1@192.168.1.5 SIP/2.0", "l:18", body="c=IN IP4 0.0.0.0\r\n"),
                     b"\r\n\r\n", b"\x00\xff\r\n\r\n\xfe"):
            self.assertEqual(self.relay.to_box(data), data)
            self.assertEqual(self.relay.to_talk(b"\xff\r\n\r\n" + data), b"\xff\r\n\r\n" + data)


class BoxSettingsTest(PatchedTest):
    STATE = {"box": "192.168.1.5:5062", "lan": "192.168.1.1", "trunk_port": 6767}

    def test_trunk(self):
        wanted = talk_ims.box_settings(1, "192.168.1.5:5062")
        self.assertEqual(wanted["trunk", 1, "param", "proxy"], "192.168.1.5:5062")
        self.assertEqual(wanted["trunk", 1, "param", "outbound-proxy"], "127.0.0.50:5062")
        self.assertEqual(wanted["trunk", 1, "param", "register"], "false")
        self.assertIn(("trunk", 1, "allow", "127.0.0.50/32"), wanted)

    def test_forwarding(self):
        rules, commands = set(), []

        def run(*command, **options):
            commands.append(command)
            if command[0] != "iptables":
                return 0, ""
            action, rule = command[4], command[5:]
            if action == "-C":
                return int(rule not in rules), ""
            (rules.add if action == "-I" else rules.remove)(rule)
            return 0, ""

        self.patch(run=run)
        talk_ims.ensure_box_rules(self.STATE)
        self.assertEqual(rules, set(talk_ims.box_rules(self.STATE)))
        commands.clear()
        talk_ims.ensure_box_rules(self.STATE)
        self.assertEqual([command[4] for command in commands], ["-C", "-C"])
        talk_ims.drop_box_rules(self.STATE)
        self.assertEqual(rules, set())
        commands.clear()
        talk_ims.drop_box_rules({"box": ""})
        talk_ims.drop_box_rules({})  # installed by a version that did not know about boxes
        self.assertEqual(commands, [])

    def test_static_port_in_words(self):
        path = ("config", "nat_needs_static_port")
        self.assertEqual(talk_ims.describe({}, path, None, True), "static signaling port: on")
        self.assertEqual(talk_ims.describe({}, path, True, False), "static signaling port: off")
        self.assertTrue(talk_ims.moves_trunk_port([(path, None, True)]))
        self.assertFalse(talk_ims.moves_trunk_port([(("config", "dialing_country"), None, "FR")]))


class VersionTest(unittest.TestCase):
    def test_installed_version(self):
        other = ", but this copy of the script is " + talk_ims.VERSION
        for state, shown in (
            ({"version": talk_ims.VERSION}, talk_ims.VERSION),
            ({"version": "9.9.9"}, "9.9.9" + other),
            ({}, "1.0.0" + other),
        ):
            self.assertEqual(talk_ims.installed_version(state), shown)


class UnlockTest(PatchedTest):
    def setUp(self):
        self.answers = {"setup_complete": "", "owner_sso_id": ""}
        self.changes = []
        self.restart = mock.Mock()
        self.patch(psql=self.psql, run=self.restart, active_calls=lambda: 0, print=mock.Mock())

    def psql(self, sql):
        if sql.startswith("select"):
            return next(value for key, value in self.answers.items() if key in sql)
        self.changes.append(sql)
        self.answers["setup_complete"] = "true" if "||" in sql else ""
        return ""

    def test_unlock_and_lock(self):
        talk_ims.cmd_unlock(None)
        self.assertEqual(len(self.changes), 1)
        self.assertIn('{"setup_complete": true}', self.changes[0])
        self.assertEqual(self.restart.call_count, 1)
        talk_ims.cmd_unlock(None)
        self.assertEqual((len(self.changes), self.restart.call_count), (1, 1))
        talk_ims.cmd_lock(None)
        self.assertEqual(self.changes[1:], ["update config set data = data - 'setup_complete';"])
        self.assertEqual(self.restart.call_count, 2)

    def test_regular_setup_is_not_undone(self):
        self.answers.update(setup_complete="true", owner_sso_id="somebody")
        with self.assertRaises(SetupError):
            talk_ims.cmd_lock(None)
        self.assertEqual(self.changes, [])


class ServiceTest(PatchedTest):
    STATE = {
        "wan": "ppp0",
        "voip": "eth0.20",
        "network": "172.16.0.0/12",
        "gateway": "Myline.1",
        "pattern": "1..",
        "g722": True,
    }

    def guard(self, **replacements):
        """A guard in a FreeSWITCH that needs both to be set up again, unless told otherwise."""
        wanted = {
            "dialplan_source": lambda: "talk", "helper_answers": lambda: True, "active_calls": lambda: 0,
            "freeswitch_is_ready": lambda: True, "freeswitch_is_set_up": lambda *args: False,
            "g722_problem": lambda module: "", "set_up_freeswitch": mock.Mock(return_value=True),
            "log": mock.Mock(), **replacements}
        self.patch(**wanted)
        return talk_ims.SettingsGuard(), wanted["set_up_freeswitch"]

    def test_new_voip_address_forces_a_registration(self):
        links = talk_ims.Links("ppp0", "198.51.100.7", "eth0.20", "172.20.4.7", "178.eth0.20")
        thread = mock.Mock()
        self.patch(ensure_rule=lambda *args: False, forget_connections=mock.Mock(),
                   find_links=lambda *args: links, threading=mock.Mock(Thread=thread))
        watcher = talk_ims.RouteWatcher(self.STATE)
        watcher.check()
        watcher.check()
        self.assertEqual([call.kwargs["args"][1] for call in thread.call_args_list], [False])
        links = links._replace(voip_ip="172.20.9.9")
        watcher.check()
        self.assertEqual([call.kwargs["args"][1] for call in thread.call_args_list], [False, True])

    def test_guard_sets_freeswitch_up_after_an_update(self):
        guard, set_up = self.guard()
        guard.check_freeswitch(self.STATE)
        set_up.assert_called_once_with(True, True)

    def test_guard_leaves_out_a_module_that_does_not_fit(self):
        guard, set_up = self.guard(g722_problem=lambda module: "too old")
        guard.check_freeswitch(self.STATE)
        set_up.assert_called_once_with(True, False)

    def test_guard_waits_for_a_quiet_moment(self):
        busy = {"active_calls": 1, "freeswitch_is_ready": False, "freeswitch_is_set_up": True}
        for name, answer in busy.items():
            with self.subTest(name):
                guard, set_up = self.guard(**{name: lambda *args: answer})
                guard.check_freeswitch(self.STATE)
                set_up.assert_not_called()

    def test_guard_gives_up_when_freeswitch_does_not_start(self):
        guard, set_up = self.guard(set_up_freeswitch=mock.Mock(return_value=False))
        for _ in range(5):
            guard.check_freeswitch(self.STATE)
        set_up.assert_called_once_with(True, True)

    def test_guard_does_without_a_dead_helper(self):
        guard, set_up = self.guard(
            dialplan_source=lambda: "helper", helper_answers=lambda: False,
            freeswitch_is_set_up=lambda helper, g722: helper)
        for _ in range(3):
            guard.check_freeswitch(self.STATE)
        set_up.assert_not_called()
        guard.check_freeswitch(self.STATE)
        set_up.assert_called_once_with(False, True)


if __name__ == "__main__":
    unittest.main()
