![talk-ims: your ISP's phone line in UniFi Talk](assets/banner.png)

# talk-ims

UniFi Talk turns a UniFi gateway into a phone system, but it is built around Ubiquiti's own service. Its setup asks for an online account and a Ubiquiti phone, it only knows a handful of countries, and it has no way to reach the phone line that comes with your Internet connection. ISPs run that line on IMS, a SIP service in a private network behind a separate voice VLAN, and only expect their own router there.

talk-ims lifts these limits. It lets you use Talk with a local account, in any country, on the phone line of your ISP.

## What it does

- [x] Opens UniFi Talk with a local account, so no Ubiquiti online account or Ubiquiti phone is needed
- [x] Works in every country, not just the few on Talk's list, with the right country code for national numbers
- [x] Connects your ISP's IMS line to Talk, by finding the SIP proxy and sending the calls through the voice VLAN
- [x] Unlocks HD voice with G.722 as the default codec and Opus as an option, for your phones and for the ISP's line
- [x] Dials the short numbers that Talk refuses, such as local emergency and customer service numbers
- [x] Keeps FreeSWITCH's log short by removing gateways that only Ubiquiti's own phone service needs
- [x] Keeps working after reboots, new IP addresses, edits to the trunk in Talk, and Talk updates
- [x] Shows every change before making it, and puts Talk's settings back when you uninstall it
- [x] Never reads or stores your SIP password
- [x] Experimental: connects lines that come out of a [box in your network](#lines-from-a-box-in-your-network) instead of a voice VLAN

> [!WARNING]
> This is an unofficial tool. It edits Talk's database and FreeSWITCH configuration directly, which Ubiquiti doesn't support and any update can break. Download a backup of your console before you start, and don't make this your only way to call emergency services.

## Requirements

- A UniFi gateway that can run UniFi Talk, with SSH enabled. talk-ims was developed on UniFi Network 11.1 and UniFi Talk 5.4.
- An ISP that delivers voice on its own VLAN and assigns an address there by DHCP.
- The SIP username, password and domain of your line. Some ISPs only give them out on request, others not at all.

If your line comes out of a box or a telephone socket instead, see [Lines from a box in your network](#lines-from-a-box-in-your-network).

## Commands

All the work is done by `talk_ims.py`, which runs on the gateway. On Windows, `deploy.ps1` sends it there over SSH and runs it from PowerShell:

```powershell
.\deploy.ps1 check
```

It asks for the address of the gateway, unless you add `-Router 192.168.1.1`, and for its SSH password. If PowerShell refuses to run scripts, `Set-ExecutionPolicy -Scope Process Bypass` allows them in the current window.

On Linux and macOS, copy the files to the gateway and run the script there:

```sh
scp talk_ims.py config.ini g722/mod_g722.so root@192.168.1.1:/tmp/
ssh root@192.168.1.1 python3 /tmp/talk_ims.py check
```

| Command | Description |
| --- | --- |
| `unlock` | Open Talk without its setup and without a Ubiquiti account |
| `check` | Show what `install` would do |
| `install` | Install, or apply a changed `config.ini` |
| `status` | Show the installed version and the state of the trunk, the routing and the services |
| `discover` | Look for the ISP's proxy |
| `proxy` | Print the proxy addresses in use |
| `uninstall` | Remove everything and restore Talk's settings |
| `lock` | Bring Talk's own setup back |

Only `check` and `install` need `config.ini`. `install` leaves a copy of the script on the gateway, in `/data/talk-ims`.

## Installation

### 1. Add the voice VLAN

In UniFi Network, add another Internet connection: same port as your Internet, the ISP's voice VLAN ID, DHCP. The installer calls this one the VoIP WAN. Having several VLANs on one port requires UniFi Network 11.1 or later.

Give it a MAC address of its own, using the MAC address clone option in its advanced settings. Any address starting with `02` will do, for example `02:12:34:56:78:9a`. Otherwise both connections share the MAC address of the port, and some ISPs' equipment then sends part of your Internet traffic down the voice VLAN. That causes packet loss and PPPoE sessions that keep dropping, so the installer refuses to continue until the addresses differ. If you know that your ISP copes, `-IgnoreMacCheck` (`--ignore-mac-check` outside PowerShell) skips the check.

Put the VoIP WAN last in the failover order. It doesn't lead to the Internet, so it must never stand in for the connection that does.

### 2. Open UniFi Talk

Install UniFi Talk on the console, if it isn't there yet. With a local account, all you get to see is a setup that you can't finish. Skip it with `unlock`:

```powershell
.\deploy.ps1 unlock
```

After a minute, Talk opens normally. This doesn't include Ubiquiti's own phone service, which still needs their account. If you want to sign up for it one day, `lock` brings the setup back.

### 3. Add your line

In UniFi Talk, add your line as a third-party SIP provider with the ISP's credentials and your phone number. It won't register yet. Create the extensions for your phones too, and a group if several of them should ring.

### 4. Install

Copy `config.ini.example` to `config.ini` and fill in two lines:

```ini
[talk]
dialing_country = FR
group = Family
```

`dialing_country` is your country as a two-letter code. Without it, Talk takes you to be in the United States, unless its own setup was told otherwise.

`group` is who gets the phone number. Talk only lets one person own a number, so the way to share it is to give it to a group. If a single extension should have it, set `extension` instead. Leave both empty to assign the number in Talk yourself.

Then run `check`. It shows what was detected and what `install` would change, and leaves everything as it is:

```
Trunk        My ISP
Proxy        172.20.0.1 (p-cscf.ims.example.net), 172.20.0.2 (p-cscf.ims.example.net)
Internet     ppp0, 198.51.100.7
VoIP WAN     eth8.20, 172.20.4.7
Route        to 172.16.0.0/12 through the VoIP WAN (table 178.eth8.20)
Codecs       G722, PCMA, PCMU
Short codes  numbers matching [1-9][0-9]{1,5}

Changes in Talk:
  accept calls from 172.20.0.1/32
  accept calls from 172.20.0.2/32
  codecs: PCMU,PCMA -> G722,PCMA,PCMU
  dialing country: none -> FR
  extension 0001 calls out with: own number -> group Family
  extension 0001 number: +33199000100 -> none
  extension 0002 calls out with: none -> group Family
  group Family gets +33199000100
  region: none -> other
  trunk from-domain: none -> voice.example.net
  trunk outbound-proxy: none -> 172.20.0.1
  trunk register-proxy: none -> 172.20.0.1
  unused gateways: 5 -> none

FreeSWITCH has to restart. Phones are offline for up to a minute.
```

If that looks right, run `install`. It takes a minute or two and ends with a status report, in which the trunk should be listed as registered. If somebody is on a call, it stops and asks you to try again later.

To update later, replace the files with those of the new version, keep your `config.ini`, and run `install` again. `status` shows which version is on the gateway.

### 5. Set up your phones

The server is the gateway's LAN address, and the username and password are those of an extension in Talk. Switch on G.722 if the phone has it, keep PCMA and PCMU on as well, and turn SRTP off.

## Configuration

`config.ini.example` explains every setting, and most of them can stay as they are. Apart from the two above, these are the ones you are most likely to need:

- `wan_interface`, if your Internet connection doesn't use PPPoE. Only PPPoE is detected.
- `proxy_ip`, if `check` can't find the ISP's proxy in the DNS of the voice VLAN. Look for a "SIP server" or "outbound proxy" in the voice settings of the ISP's own router.
- `codecs` and `hd_line`, if you want Opus as well, or no HD at all. The next section explains both.
- `remove_unused_gateways`, if you want to keep the gateways of Ubiquiti's phone service. They are explained under [How it works](#how-it-works).

Run `install` again after changing `config.ini`, and also after adding people to the group, creating the trunk anew, or moving a connection to another port.

## HD voice

Out of the box, Talk only uses G.711, which sounds like a landline. talk-ims adds G.722, the HD codec of most desk phones and ISPs. Talk's FreeSWITCH has the code for it but not the module that offers it to calls, so talk-ims brings one along. Calls between two of your own phones are in HD if both use G.722.

On the ISP's line, it depends on the ISP. Even those that support G.722 tend to pick G.711 when a call is set up. So about a second after it is answered, talk-ims asks for HD alone. If the ISP agrees, there is a gap of about a tenth of a second, and the rest of the call is in HD. If it refuses, the call goes on as before. The other end has to play along too: a call to an ordinary landline phone won't sound any better.

Two kinds of calls are left alone: those to numbers of up to six digits, because emergency numbers are among them, and incoming ones that Talk records. If two calls in a row end because the ISP was asked, talk-ims stops asking. You can also turn this off with `hd_line = no`.

The G.722 module is made for FreeSWITCH 1.11, which current versions of Talk use. With any other version it is left out, and `status` tells you so. In that case, `sh g722/build.sh root@192.168.1.1` builds one that fits, on any Linux machine with a cross compiler. Run `install` again afterwards.

### Opus

Many SIP apps have Opus, and Talk comes with it but doesn't use it. To add it as a second HD codec, set this in `config.ini` and run `install` again:

```ini
[audio]
codecs = G722,OPUS,PCMA,PCMU
```

Everything above then goes for Opus too, and the gateway converts between the two where necessary. Phones and ISPs that support both normally use the one that comes first. The G.722 module also works around a FreeSWITCH bug that keeps Opus from working with apps such as MicroSIP.

Opus is off by default because Talk has a single codec list. Whatever is on it is offered not only to your phones but also to your ISP, with every call, and an ISP that doesn't support Opus may trip over that. If some calls stop getting through, take it out again.

### Other codecs

G.729 isn't available, although many ISPs offer it. Talk's FreeSWITCH can pass it on but not convert it, so calls would fail whenever the other end uses something else.

## Lines from a box in your network

> [!NOTE]
> This is experimental. It has only been tested with a simulated box, not with the devices named here. If you try it, please open an issue and say how it went.

Some lines have no voice VLAN and no login. The provider puts a box at your site, and your phone system talks to that box in your own network. Spectrum's SIP trunks in the USA are an example.

If your ISP only gives you a telephone socket, there is no SIP that Talk could use. An adapter with an **FXO** port, such as the Grandstream HT813, plugs into that socket and turns it into such a box. Adapters with only FXS ports are for connecting phones and don't help.

1. Give the box a fixed address in the same network as the gateway's own LAN address, where your Talk phones register.
2. In UniFi Talk, add the line as a third-party SIP provider with your phone number. If it insists on a username and password, anything will do. Use the address of the box as the proxy and as the IP address range.
3. In `config.ini`, enter the address of the box, with its SIP port if that isn't 5060. For the line port of an HT813 it is normally 5062:

   ```ini
   [provider]
   lan_box = 192.168.1.50:5062
   ```

4. Run `check` and `install` as described above. Skip step 1 of the installation, because there is no voice VLAN.
5. In the box, enter the LAN address of the gateway as the phone system, with port 5060 and UDP. `check` and `status` show the exact address. An adapter also wants to know which number to send incoming calls to: your phone number, the way it is written in Talk.

`status` tells you whether the box answers. If calls go out with a wrong number, look at how the box expects numbers, for example without the country code, and at the number format of the provider in Talk.

Boxes that want a username and password, such as a FRITZ!Box, shouldn't need this, because Talk can log in to them like to any other provider.

What it does behind the scenes: Talk takes calls from phones on port 5060, where these boxes expect the phone system, and it tells every provider to answer to its Internet address, where a box in your network doesn't reach it. So `install` turns on Talk's static signaling port, and `talk-ims-watch` passes the call setup on between the box and Talk and puts the right addresses in. Two `iptables` rules bring it what the box sends to port 5060. Your phones aren't affected, the sound goes directly between Talk and the box, and `uninstall` reverses all of it. The line isn't asked for HD voice.

## How it works

SIP messages on an IMS line have to name the ISP's domain, while the packets have to go to a proxy inside the ISP's network, the P-CSCF. talk-ims sets the two separately in Talk's trunk settings and adds the proxy to the addresses that calls are accepted from. It also sets the codecs and, if configured, the dialing country and the owner of the phone number. `unlock` only sets the mark that Talk's own setup leaves when it is done, `setup_complete`, and restarts Talk.

Talk sends from the address of your Internet connection. A routing rule (`ip rule`, priority 99) picks out what goes from there to the ISP's voice network and sends it through the VoIP WAN instead.

Three services keep this working, also after a reboot:

- `talk-ims-watch` updates the rule when your Internet address changes, registers the trunk again when the VoIP WAN gets a new address, and switches calls to HD.
- `talk-ims-guard` puts back what Talk resets: the trunk settings when somebody saves the trunk in Talk, and FreeSWITCH's configuration after an update. It also removes unused gateways.
- `talk-ims-shortcode` makes short numbers work.

Talk refuses to dial numbers it can't turn into international ones, unless it knows them as emergency or service numbers of your country. The short code helper sits between FreeSWITCH and Talk, passes every dialplan request on, and only steps in for short numbers that Talk has no route for. Those go to the ISP exactly as dialed. If you don't need short numbers, set `enabled = no` under `[shortcodes]`.

Talk also adds the gateways of Ubiquiti's own phone service to FreeSWITCH, usually five of them, even if it isn't signed up for that service. Nothing can go through them then, but FreeSWITCH tries to reach each one every 25 seconds and logs that it failed, which can make up most of its log. So talk-ims removes these gateways, which stops the attempts and the log entries in the first place. They come back with `uninstall`, and they are left alone if Talk is signed up. Don't expect this to spare the flash memory of your UniFi gateway, though: those lines only add up to about a megabyte a day.

Two of FreeSWITCH's files in `/etc/freeswitch/autoload_configs` are changed: `xml_curl.conf.xml` sends dialplan requests to the short code helper, and `modules.conf.xml` loads the G.722 module. Everything else is in `/data/talk-ims`: the script, the module, and a `state.json` with the original value of every setting that was changed. `uninstall` writes those values back, except where you have changed something in Talk since, and removes the rest. It leaves the VoIP WAN and the trunk itself alone, and Talk stays unlocked. The SIP username and password are never read or stored.

## Troubleshooting

Start with `status`. On the gateway, `journalctl -u 'talk-ims-*'` shows what the services have logged.

### The trunk doesn't register

Check the username and password in Talk, then whether `discover` finds the proxy you expect. Some ISPs want TCP instead of UDP, or the other way around. That's the `transport` setting in `config.ini`.

### A phone can call out but never rings

It is probably behind another router, or behind a PC that shares its Wi-Fi, where incoming calls can't get through. Connect it to the gateway's own network. SIP apps on smartphones also need permission to stay active in the background.

### Calls fail with "488 Not Acceptable Here"

The phone insists on a codec or on encryption that Talk doesn't offer. Make sure that PCMA and PCMU are switched on, and turn SRTP off.

### Calls aren't in HD

`status` should say that HD voice is on, and the phone needs G.722 switched on, or Opus if you have added it. To see what a call uses, run `fs_cli -x "show channels"` on the gateway while it is going on. The side called `external_talk` is the ISP's. If it stays at PCMA or PCMU, the ISP or the other end has no HD voice.

### Outgoing calls fail or never ring at the other end

Your ISP may have trouble with the codecs it is offered. If you have added `OPUS` to `codecs`, take it out and run `install` again. If that isn't enough, leave `codecs` empty. Talk then uses its own list, without HD.

The ringing you hear doesn't tell you whether the call got through, because Talk plays it itself as soon as you dial.

### The Internet is slow or unstable since the VoIP WAN was added

Look at the MAC address line in `status` and at [step 1](#1-add-the-voice-vlan) of the installation.

### SSH rejects the right password

After three wrong ones, UniFi OS locks the login for three minutes.

### Something is missing after a firmware update

Run `install` again. The original values are kept, so `uninstall` still works afterwards.

## Limitations

Setting `dialing_country` switches Talk's region to "other", and Talk then no longer offers Ubiquiti's own softphone app. Other SIP apps aren't affected.

Calls to short numbers don't appear in Talk's call log.

Talk's call queues only offer their members the first codec on the list. With the default settings, the phones of those members need G.722.

## Tests

The tests need Python 3.9 or later, but no gateway. Those for `deploy.ps1` are skipped where PowerShell isn't installed.

```sh
python3 -m unittest discover tests
```

## Want to help out and buy me a coffee ?

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/H2H31UPAFR)

## License

GNU General Public License v2.0, see [LICENSE](LICENSE). The G.722 module in `g722` becomes a part of FreeSWITCH, so it is under FreeSWITCH's license, the [MPL 1.1](https://www.mozilla.org/MPL/1.1/).

---

UniFi and UniFi Talk are trademarks of Ubiquiti Inc. This project is not affiliated with or endorsed by Ubiquiti.
