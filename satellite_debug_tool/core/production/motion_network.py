"""灵境工位网络。决策只消费系统快照，控制器仍独占 UDP 和设备反馈。"""

from __future__ import annotations

from dataclasses import dataclass
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
from pathlib import Path
from typing import Protocol

from .fixture_profile import fixture_model_preset

_PRESET = fixture_model_preset("lingjing-a6-200mm")
LOCAL = IPv4Interface(f"{_PRESET.local_ipv4}/24")
CONTROLLER = IPv4Address(_PRESET.controller_ipv4)
MASKED_MAC = "02:00:00:00:00:00"


@dataclass(frozen=True)
class Adapter:
    name: str
    identity: str
    addresses: tuple[IPv4Interface, ...]
    wired: bool
    active: bool
    mode: str = ""
    reserved: bool = False
    address_state: str = "preferred"

    @property
    def active_wired(self) -> bool:
        return self.wired and self.active

    def contains(self, ip: IPv4Address) -> bool:
        return any(addr.ip == ip for addr in self.addresses)


@dataclass(frozen=True, order=True)
class Route:
    network: IPv4Network
    interface: str
    gateway: str = ""  # 空串为直连


@dataclass(frozen=True)
class Snapshot:
    adapters: tuple[Adapter, ...]
    routes: tuple[Route, ...]
    dns: str = ""
    guard: str = ""

    def identifies(self, card: Adapter) -> bool:
        return (card.identity not in ("", MASKED_MAC)
                and sum(a.identity == card.identity for a in self.adapters) == 1)

    def path(self, ip: IPv4Address) -> tuple[Route, ...]:
        candidates = [r for r in self.routes if ip in r.network]
        prefix = max((r.network.prefixlen for r in candidates), default=-1)
        return tuple(sorted(r for r in candidates if r.network.prefixlen == prefix))

    def direct(self, ip: IPv4Address, card: Adapter) -> bool:
        path = self.path(ip)
        return bool(path) and all(
            r.network.prefixlen and r.interface == card.name and not r.gateway for r in path
        )

    def baseline(self) -> tuple:
        # 排除本次允许添加的唯一地址。网卡身份复用、原地址丢失也会改变基线。
        return (
            sorted((a.name, a.identity, a.active, a.mode,
                    sorted(str(ip) for ip in a.addresses if ip.ip != LOCAL.ip)) for a in self.adapters),
            sorted(r for r in self.routes if r.network.prefixlen == 0),
            self.dns,
        )


@dataclass(frozen=True)
class Request:
    terminals: tuple[IPv4Address, ...]
    selected: str = ""
    automatic: bool = True


@dataclass(frozen=True)
class Result:
    state: str
    snapshot: Snapshot
    card: Adapter | None = None
    detail: str = ""

    @property
    def ready(self) -> bool:
        return self.state == "ready"


def decide(snapshot: Snapshot, request: Request) -> Result:
    cards = snapshot.adapters
    active = [a for a in cards if a.active_wired]
    owners = [a for a in cards if a.contains(LOCAL.ip)]
    if len(owners) > 1:
        return Result("conflict", snapshot, detail=", ".join(a.name for a in owners))
    if owners:
        card = owners[0]
        # 旧设置中的占位值没有指向具体网卡，只允许核实已经存在的地址。
        if (not card.active_wired or LOCAL not in card.addresses
                or request.selected not in ("", MASKED_MAC, card.identity)
                or card.address_state != "preferred"):
            return Result("conflict", snapshot, card, card.address_state if card.address_state != "preferred" else "")
    else:
        if not active:
            return Result("offline", snapshot)
        reserved = [a for a in cards if a.reserved]
        if reserved:
            return Result("reserved", snapshot, reserved[0])
        if request.selected:
            matches = [a for a in active if a.identity == request.selected]
        else:
            matches = [
                a for a in active
                if any(ip in addr.network and ip != addr.ip and not addr.ip.is_link_local
                       for addr in a.addresses for ip in request.terminals)
            ]
        if len(matches) != 1:
            return Result("select", snapshot)
        card = matches[0]
        if not request.selected and not any(
            snapshot.direct(ip, card) and any(ip in addr.network for addr in card.addresses)
            for ip in request.terminals
        ):
            return Result("select", snapshot)
    if not snapshot.identifies(card):
        return Result("identity", snapshot, card)
    # /24 会改变整个目标网段的出口，检查同网段其它设备及更具体的路由。
    if any(a.contains(CONTROLLER) or (a != card and a.active and
           any(addr.network.overlaps(LOCAL.network) for addr in a.addresses)) for a in cards):
        return Result("route", snapshot, card)
    for route in snapshot.routes:
        if route.network.prefixlen and route.network.overlaps(LOCAL.network):
            if route.interface != card.name or route.gateway:
                return Result("route", snapshot, card, route.interface)
    if owners:
        return Result("ready" if snapshot.direct(CONTROLLER, card) else "route", snapshot, card)
    if any(ip in LOCAL.network for ip in request.terminals):
        return Result("route", snapshot, card)
    if not request.automatic:
        return Result("manual", snapshot, card)
    if card.mode in ("windows-dhcp", "windows-unknown"):
        return Result("dhcp", snapshot, card)
    return Result("add", snapshot, card)


class NetworkAdapter(Protocol):
    def read(self) -> Snapshot: ...

    def change(self, snapshot: Snapshot, card: Adapter, permit: Path, *, remove: bool) -> None: ...


class AuthorizationCancelled(RuntimeError):
    """操作员取消系统授权。"""


def apply(adapter: NetworkAdapter, before: Result, request: Request, permit: Path) -> Result:
    """唯一写入入口。仅明确成功的新建请求具有撤销资格。"""
    card = before.card
    original = before.snapshot
    if before.state != "add" or card is None or not permit.exists():
        return Result("cancelled", original, card)
    try:
        adapter.change(original, card, permit, remove=False)
    except AuthorizationCancelled:
        return Result("cancelled", original, card)
    except (OSError, RuntimeError) as exc:
        permit.unlink(missing_ok=True)
        # 外部写入、超时和权限错误均无删除资格，回读实际状态。
        try:
            current = adapter.read()
        except (OSError, ValueError, RuntimeError) as read_error:
            return Result("error", original, card, f"{exc} / {read_error}")
        return Result("error", current, card, str(exc))

    try:
        current = adapter.read()
    except (OSError, ValueError, RuntimeError) as exc:
        return Result("verify", original, card, str(exc))
    result = decide(current, request)
    stable = (current.baseline() == original.baseline()
              and all(current.path(ip) == original.path(ip) for ip in request.terminals))
    if result.ready and stable and result.card.identity == card.identity:
        return result
    reason = result.state if stable else "baseline"
    owners = [a for a in current.adapters if a.contains(LOCAL.ip)]
    if (len(owners) == 1 and owners[0].identity == card.identity and owners[0].name == card.name
            and current.identifies(card)
            and not owners[0].reserved and LOCAL in owners[0].addresses and permit.exists()):
        try:
            adapter.change(current, owners[0], permit, remove=True)
            current = adapter.read()
            if (current.baseline() == original.baseline()
                    and all(current.path(ip) == original.path(ip) for ip in request.terminals)
                    and all(not a.contains(LOCAL.ip) for a in current.adapters)):
                return Result("reverted", current, card, reason)
        except (OSError, RuntimeError, ValueError) as exc:
            return Result("verify", current, card, f"{reason} / {exc}")
    return Result("verify", current, card, reason)
