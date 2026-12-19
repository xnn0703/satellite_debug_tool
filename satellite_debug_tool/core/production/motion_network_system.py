"""工位系统网络适配。提权端只接受固定地址动作，并在授权后重新核对快照。"""

from __future__ import annotations

import base64
import hashlib
from ipaddress import IPv4Interface, IPv4Network
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

from .motion_network import Adapter, AuthorizationCancelled, LOCAL, Route, Snapshot


def _run(*args: str, timeout: int = 15) -> str:
    try:
        p = subprocess.run(
            args, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{Path(args[0]).name} timeout ({timeout}s)") from exc
    if p.returncode:
        message = p.stderr.decode("utf-8", errors="replace").strip()[-480:]
        if p.returncode == 1223 or "(-128)" in message:
            raise AuthorizationCancelled()
        raise RuntimeError(f"{Path(args[0]).name} ({p.returncode}) {message}")
    return p.stdout.decode("utf-8").strip()


# 仅保留稳定的接口、服务配置、路由和 DNS。过滤 ARP 克隆、租约倒计时等瞬态字段。
_MAC_READ = r"""
set -eu
export LC_ALL=C
interfaces=$(/sbin/ifconfig -a)
printf '%s\n' "$interfaces" | /usr/bin/awk '
/^[^ \t]+: flags=/ {sub(/:$/, "", $1); dev=$1; print "dev",dev}
/^[ \t]+(inet|status:|member:) / {print $0}'
for nic in $(/sbin/ifconfig -l); do
    case "$nic" in en[0-9]*)
        /usr/sbin/ipconfig getsummary "$nic" 2>/dev/null | /usr/bin/awk -v n="$nic" '
        /IPv6 :/ {v6=1}
        $1=="InterfaceType" || (!v6 && ($1=="ManualAddress" || $1=="ConfigMethod" || $1=="ServiceID")) {
            print "service", n, $1, $3
        }'
    esac
done
routes=$(/usr/sbin/netstat -rn -f inet)
printf '%s\n' "$routes" | /usr/bin/awk '$3 ~ /^U/ && $3 !~ /W/ && $4!="lo0" {
    print "route", $1, $2, $3, $4
}'
dns=$(/usr/sbin/scutil --dns)
printf '%s\n' "$dns" | /usr/bin/awk '/nameserver\[/ {print "dns", $3}'
""".strip()


def _mac_prefix(dest: str) -> IPv4Network:
    if dest == "default":
        return IPv4Network("0.0.0.0/0")
    ip, _, prefix = dest.partition("/")
    fields = ip.split(".")
    full = ".".join(fields + ["0"] * (4 - len(fields)))
    return IPv4Network((full, int(prefix) if prefix else len(fields) * 8), strict=False)


def mac_snapshot(raw: str) -> Snapshot:
    devices = {}
    services: dict[str, set[str]] = {}
    members = set()
    routes, dns = [], []
    for line in raw.splitlines():
        key, *args = line.split()
        if key == "dev":
            name = args[0]
            services[name] = set()
            devices[name] = dict(name=name, identity="", addresses=[], active=False, wired=False,
                                 mode="", reserved=False, address_state="preferred")
        elif key == "service":
            dev, field, value = args
            record = devices[dev]
            if field == "InterfaceType":
                record["wired"] = value == "Ethernet" and bool(re.fullmatch(r"en[0-9]+", dev))
            elif field == "ServiceID" and re.fullmatch(
                r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value, re.IGNORECASE
            ):
                services[dev].add(value.lower())
            elif field == "ManualAddress" and value == str(LOCAL.ip):
                record["reserved"] = True
            elif field == "ConfigMethod":
                record["mode"] += value + "/"
        elif key == "status:":
            devices[name]["active"] = args[0] == "active"
        elif key == "member:":
            members.add(args[0])
        elif key == "inet":
            mask = int(args[args.index("netmask") + 1], 16)
            devices[name]["addresses"].append(IPv4Interface((args[0], bin(mask).count("1"))))
            if args[0] == str(LOCAL.ip) and {"duplicated", "tentative"}.intersection(args):
                devices[name]["address_state"] = "conflict"
        elif key == "route":
            dest, via, flags, interface = args
            routes.append(Route(_mac_prefix(dest), interface, via if "G" in flags else ""))
        elif key == "dns":
            dns.append(args[0])
    for item in devices.values():
        # 同卡可以有多个手动 IPv4 服务。只用系统服务 UUID，避免应用与授权进程看到不同的硬件地址。
        ids = services[item["name"]]
        if ids:
            item["identity"] = "macos:" + ",".join(sorted(ids))
        item["addresses"] = tuple(item["addresses"])
        if item["name"] in members:
            item["wired"] = False
    if not devices or not routes:
        raise ValueError("incomplete macOS network snapshot")
    return Snapshot(tuple(Adapter(**d) for d in devices.values()), tuple(routes), ",".join(dns),
                    hashlib.sha256(raw.encode()).hexdigest())


class MacNetwork:
    def read(self) -> Snapshot:
        return mac_snapshot(_run("/bin/sh", "-c", _MAC_READ))

    @staticmethod
    def script(snapshot: Snapshot, card: Adapter, permit: Path, remove: bool) -> str:
        if not re.fullmatch(r"en[0-9]+", card.name) or not re.fullmatch("[0-9a-f]{64}", snapshot.guard):
            raise ValueError("invalid Ethernet interface or digest")
        action = "-alias" if remove else f"netmask {LOCAL.netmask} alias"
        # 授权窗口期间热拔插或外部已经加址时，摘要变化即停止。
        return f'''set -eu
read_network() {{
{_MAC_READ}
}}
live=$(read_network)
digest=$(printf '%s' "$live" | /usr/bin/openssl dgst -sha256 -r)
[ "${{digest%% *}}" = "{snapshot.guard}" ] || exit 75
[ -f {shlex.quote(str(permit))} ] || exit 76
exec /sbin/ifconfig {card.name} inet {LOCAL.ip} {action}'''

    def change(self, snapshot: Snapshot, card: Adapter, permit: Path, *, remove: bool) -> None:
        script = self.script(snapshot, card, permit, remove)
        # 将脚本作为参数传递，AppleScript 源码固定。系统弹窗显示本次变更。
        source = """on run argv
do shell script (item 1 of argv) with administrator privileges with prompt (item 2 of argv)
end run"""
        addresses = ", ".join(map(str, card.addresses))
        prompt = f"Motion platform · {card.name} ({addresses})  {'−' if remove else '+'} {LOCAL}"
        _run("/usr/bin/osascript", "-e", source, script, prompt, timeout=100)


# NetTCPIP 返回结构化对象，避免依赖 Windows 显示语言和网卡别名。
_WIN_READ = r"""
$ErrorActionPreference='Stop'
$env:PSModulePath="$PSHOME\Modules"
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$interfaces = @(Get-NetIPInterface -AddressFamily IPv4 | Sort-Object InterfaceIndex)
$cards = @(Get-NetAdapter -IncludeHidden | Sort-Object InterfaceIndex | ForEach-Object {
    $nic=$_
    $mode=($interfaces | Where-Object InterfaceIndex -eq $nic.InterfaceIndex).Dhcp
    [ordered]@{index=[int]$nic.InterfaceIndex; id=[string]$nic.InterfaceGuid;
      wired=($nic.HardwareInterface -and !$nic.Virtual -and [int]$nic.InterfaceType -eq 6 -and
             [int]$nic.NdisPhysicalMedium -in 0,14);
      active=([int]$nic.InterfaceOperationalStatus -eq 1); mode=[string]$mode}
})
$ips = @(Get-NetIPAddress -AddressFamily IPv4 | Sort-Object InterfaceIndex,IPAddress |
    ForEach-Object { [ordered]@{index=$_.InterfaceIndex; ip=$_.IPAddress; prefix=$_.PrefixLength;
        state=[string]$_.AddressState} })
$routes = @(Get-NetRoute -AddressFamily IPv4 | Sort-Object InterfaceIndex,DestinationPrefix,NextHop |
    Select-Object InterfaceIndex,DestinationPrefix,NextHop)
$dns = @(Get-DnsClientServerAddress -AddressFamily IPv4 | Sort-Object InterfaceIndex |
    Select-Object InterfaceIndex,ServerAddresses)
$raw = [ordered]@{cards=$cards; ips=$ips; routes=$routes; dns=$dns} | ConvertTo-Json -Depth 6 -Compress
""".strip()


def windows_snapshot(raw: str) -> Snapshot:
    data = json.loads(raw)
    cards = {a["index"]: a for a in data["cards"]}
    adapters = []
    for index in sorted(set(cards) | {a["index"] for a in data["ips"]}):
        card = cards.get(index, {})
        addresses, state = [], "preferred"
        for entry in data["ips"]:
            if entry["index"] == index:
                addresses.append(IPv4Interface((entry["ip"], int(entry["prefix"]))))
                if entry["ip"] == str(LOCAL.ip):
                    state = entry["state"].lower()
        mode = {"Enabled": "windows-dhcp", "Disabled": "windows-static"}.get(card.get("mode"), "windows-unknown")
        adapters.append(Adapter(str(index), card.get("id", ""), tuple(addresses), card.get("wired", False),
                                card.get("active", False), mode, address_state=state))
    routes = tuple(Route(IPv4Network(r["DestinationPrefix"]), str(r["InterfaceIndex"]),
                         "" if r["NextHop"] == "0.0.0.0" else r["NextHop"]) for r in data["routes"])
    if not adapters or not routes:
        raise ValueError("incomplete Windows network snapshot")
    return Snapshot(tuple(adapters), routes, json.dumps(data["dns"]), hashlib.sha256(raw.encode()).hexdigest())


class WindowsNetwork:
    @staticmethod
    def _powershell(source: str, timeout: int = 25) -> str:
        executable = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        return _run(str(executable), "-NoLogo", "-NonInteractive", "-NoProfile", "-EncodedCommand",
                    base64.b64encode(source.encode("utf-16le")).decode("ascii"), timeout=timeout)

    def read(self) -> Snapshot:
        return windows_snapshot(self._powershell(_WIN_READ + "\n$raw"))

    @staticmethod
    def script(snapshot: Snapshot, card: Adapter, permit: Path, remove: bool) -> str:
        if (not re.fullmatch("[0-9]+", card.name) or card.mode != "windows-static"
                or not re.fullmatch("[0-9a-f]{64}", snapshot.guard)):
            raise ValueError("invalid static Ethernet interface or digest")
        args = f"-InterfaceIndex {card.name} -IPAddress {LOCAL.ip} -PolicyStore ActiveStore"
        action = f"Remove-NetIPAddress {args} -Confirm:$false" if remove else f"""
New-NetIPAddress {args} -PrefixLength {LOCAL.network.prefixlen} | Out-Null
# 系统 DAD 异步完成。只等本次新建地址，重复或失败交由实际回读处理。
$limit=[DateTime]::UtcNow.AddSeconds(8)
while ([DateTime]::UtcNow -lt $limit) {{
    if ((Get-NetIPAddress {args} -ErrorAction SilentlyContinue).AddressState -ne 'Tentative') {{ break }}
    Start-Sleep -Milliseconds 200
}}"""
        token = base64.b64encode(str(permit).encode("utf-8")).decode("ascii")
        return _WIN_READ + f"""
$hash=[Security.Cryptography.SHA256]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($raw))
if ([BitConverter]::ToString($hash).Replace('-','') -ne '{snapshot.guard}') {{exit 75}}
$permit=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{token}'))
if (!(Test-Path -LiteralPath $permit -PathType Leaf)) {{exit 76}}
{action}
"""

    def change(self, snapshot: Snapshot, card: Adapter, permit: Path, *, remove: bool) -> None:
        script = self.script(snapshot, card, permit, remove)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        self._powershell(r"""
$ErrorActionPreference='Stop'
try {
    $p=Start-Process "$PSHOME\powershell.exe" -Verb RunAs -WindowStyle Hidden -Wait -PassThru -ArgumentList (
        '-NoProfile -NonInteractive -EncodedCommand """ + encoded + r"""')
    exit $p.ExitCode
} catch {
    if ($_.Exception.GetBaseException().NativeErrorCode -eq 1223) {exit 1223}
    throw
}""", timeout=110)


def system_network() -> MacNetwork | WindowsNetwork:
    if sys.platform == "darwin":
        return MacNetwork()
    if sys.platform == "win32":
        return WindowsNetwork()
    raise RuntimeError("unsupported operating system")
