#!/bin/sh
# Builds mod_g722.so for UniFi gateways. Usage: sh build.sh root@192.168.1.1
#
# Talk's FreeSWITCH comes with its header files, so they are taken from the gateway itself.
# Needs a cross compiler, on Debian and Ubuntu: apt install gcc-aarch64-linux-gnu libc6-dev-arm64-cross
set -eu
[ $# -eq 1 ] || { sed -n '2,5s/^# \{0,1\}//p' "$0"; exit 1; }
cd "$(dirname "$0")"

gateway=$(mktemp -d)
trap 'rm -rf "$gateway"' EXIT
ssh "$1" 'd=$(mktemp -d) && fs_cli -x version > $d/version
	tar -chzf - -C / include/freeswitch usr/local/include/spandsp usr/local/lib/libspandsp.so.4 -C $d version
	rm -rf $d' | tar -xzf - -C "$gateway"
version=$(sed -n 's/^FreeSWITCH Version \([0-9]*\.[0-9]*\).*/\1/p' "$gateway/version")
[ "$version" ] || { echo "FreeSWITCH is not running on that gateway."; exit 1; }

aarch64-linux-gnu-gcc -shared -fPIC -O2 -s -Wall -Wl,--build-id=none "-ffile-prefix-map=$gateway=." \
	"-DMADE_FOR=\"$version\"" -o mod_g722.so mod_g722.c \
	-I"$gateway/include/freeswitch" -I"$gateway/usr/local/include" "$gateway/usr/local/lib/libspandsp.so.4"
echo "mod_g722.so is ready, for FreeSWITCH $version."
