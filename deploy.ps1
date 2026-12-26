<#
.SYNOPSIS
Runs talk_ims.py on a UniFi gateway over SSH.

.DESCRIPTION
Sends talk_ims.py, config.ini and the G.722 module to the gateway, runs one command there and removes
the files again. Everything goes through a single connection, so the password is asked for only once.

.PARAMETER Action
unlock     open Talk without its setup and without a Ubiquiti account
check      show what install would do, without doing it (default)
install    install, or apply a changed config.ini
discover   look for the provider's proxy
status     show the state of the trunk and the services
proxy      print the provider's proxy addresses
uninstall  remove everything and restore Talk's settings
lock       bring Talk's own setup back

.PARAMETER Router
Address of the gateway. Asked for if missing.

.PARAMETER User
SSH user on the gateway.

.PARAMETER IgnoreMacCheck
For check and install: accept a VoIP WAN that shares its MAC address with the Internet WAN.

.EXAMPLE
.\deploy.ps1 install -Router 192.0.2.1
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [ValidateSet("unlock", "check", "install", "discover", "status", "proxy", "uninstall", "lock")]
    [string]$Action = "check",
    [string]$Router,
    [string]$User = "root",
    [switch]$IgnoreMacCheck
)

$ErrorActionPreference = "Stop"
$config = Join-Path $PSScriptRoot "config.ini"
$installing = $Action -in "check", "install"

function Get-CopyStep([string]$Path) {
    $bytes = [IO.File]::ReadAllBytes($Path)
    $buffer = New-Object IO.MemoryStream
    $gzip = New-Object IO.Compression.GZipStream($buffer, [IO.Compression.CompressionLevel]::Optimal)
    $gzip.Write($bytes, 0, $bytes.Length)
    $gzip.Close()
    "echo $([Convert]::ToBase64String($buffer.ToArray())) | base64 -d | gunzip > $(Split-Path $Path -Leaf)"
}

if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) {
    throw "ssh not found. Install the OpenSSH client from Windows' optional features."
}
if ($installing -and -not (Test-Path $config)) {
    throw "config.ini not found. Copy config.ini.example to config.ini and fill it in."
}
if (-not $Router) {
    $Router = Read-Host "Address of the gateway"
}

$files = @(Join-Path $PSScriptRoot "talk_ims.py")
if (Test-Path $config) {
    $files += $config
}
if ($installing) {
    $files += Join-Path $PSScriptRoot "g722\mod_g722.so"
}
$command = "python3 talk_ims.py $Action"
if ($installing -and $IgnoreMacCheck) {
    $command += " --ignore-mac-check"
}
$steps = @('d=$(mktemp -d) && cd $d || exit 1', 'trap ''rm -rf $d'' EXIT')
$steps += $files | Where-Object { Test-Path $_ } | ForEach-Object { Get-CopyStep $_ }
$steps += "$command < /dev/null"

# The files would be too long for a command line, so the shell on the gateway gets it all as its input.
# Because of the braces it only starts when everything has arrived, and the # keeps the line break that
# PowerShell adds out of the way.
$OutputEncoding = [Text.Encoding]::ASCII
"{ $($steps -join '; '); } #" | ssh "$User@$Router" sh
exit $LASTEXITCODE
