"""M83 网络准备、选卡与授权边界。"""

from dataclasses import replace
from ipaddress import IPv4Address, IPv4Interface, IPv4Network
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from satellite_debug_tool.core.production.motion_network import (
    Adapter, AuthorizationCancelled, LOCAL, Request, Route, Snapshot, apply, decide,
)
from satellite_debug_tool.core.production.motion_network_system import (
    MacNetwork, WindowsNetwork, mac_snapshot, windows_snapshot,
)


@pytest.mark.parametrize("customer", [True, False])
def test_network_precedes_session(tmp_path, monkeypatch, customer):
    from satellite_debug_tool.tests.test_fixture_debug_workspace import _m74_workspace

    view = _m74_workspace(tmp_path, monkeypatch, customer_mode=customer)
    events = []

    def require(parent, profile):
        events.append("network")
        raise RuntimeError("address missing")

    def begin(*args, **kwargs):
        events.append("lease")
        raise RuntimeError("address missing")

    view._fixture_runtime = SimpleNamespace(network=SimpleNamespace(require=require))
    monkeypatch.setattr(view._session_coordinator, "begin", begin)
    for check in view._safety_checks:
        check.setChecked(True)
    try:
        with pytest.raises(RuntimeError, match="address missing"):
            view.start_engineering_session()
        assert events == ["network"]
    finally:
        view.shutdown()
        view.close()


MAIN = IPv4Interface("192.168.251.100/24")
ETH = Adapter("en5", "usb", (MAIN,), True, True, "Manual/")
WIFI = Adapter("en0", "wifi", (IPv4Interface("10.0.0.2/24"),), False, True)
DEFAULT = Route(IPv4Network("0.0.0.0/0"), "en0", "10.0.0.1")
DIRECT = Route(MAIN.network, ETH.name)
PLATFORM = Route(LOCAL.network, ETH.name)
BEFORE = Snapshot((WIFI, ETH), (DEFAULT, DIRECT), "dns")
AFTER = Snapshot((WIFI, replace(ETH, addresses=(MAIN, LOCAL))), (DEFAULT, DIRECT, PLATFORM), "dns")
REQUEST = Request((IPv4Address("192.168.251.12"),))


class Fake:
    def __init__(self, snapshot=BEFORE, after=AFTER):
        self.snapshot = snapshot
        self.after = after
        self.calls = []
        self.cancel = False

    def read(self):
        self.calls.append("read")
        return self.snapshot

    def change(self, snapshot, card, permit, *, remove):
        assert permit.is_file() and snapshot == self.snapshot and card.identity == "usb"
        self.calls.append("remove" if remove else "add")
        if self.cancel:
            raise AuthorizationCancelled()
        self.snapshot = BEFORE if remove else self.after


def test_direct_terminal_route_and_existing_dedicated_adapter():
    assert decide(BEFORE, REQUEST).card == ETH
    assert decide(BEFORE, REQUEST).state == "add"
    other = IPv4Interface("172.23.4.3/16")
    snap = Snapshot((replace(ETH, addresses=(other,)),), (Route(other.network, "en5"),))
    assert decide(snap, Request((IPv4Address("172.23.1.8"),))).state == "add"
    dedicated = Adapter("en7", "other", (LOCAL,), True, True)
    snap = Snapshot((ETH, dedicated), (DIRECT, replace(PLATFORM, interface="en7")))
    assert decide(snap, Request((), automatic=False)).ready
    assert decide(snap, replace(REQUEST, selected="usb")).state == "conflict"
    assert decide(BEFORE, Request((), "usb")).state == "add"
    assert decide(BEFORE, Request((), "replaced")).state == "select"


@pytest.mark.parametrize("snapshot,request_,expected", [
    (Snapshot((WIFI,), (DEFAULT,)), REQUEST, "offline"),
    (replace(BEFORE, adapters=(replace(ETH, wired=False),)), REQUEST, "offline"),
    (replace(BEFORE, adapters=(replace(ETH, active=False),)), REQUEST, "offline"),
    (replace(BEFORE, adapters=(replace(ETH, reserved=True),)), REQUEST, "reserved"),
    (replace(BEFORE, adapters=(ETH, replace(ETH, name="en6", identity="alt"))), REQUEST, "select"),
    (replace(BEFORE, routes=(DEFAULT,)), REQUEST, "select"),
    (BEFORE, Request(()), "select"),
    (BEFORE, replace(REQUEST, automatic=False), "manual"),
    (replace(BEFORE, adapters=(replace(ETH, mode="windows-dhcp"),)), REQUEST, "dhcp"),
    (replace(BEFORE, routes=(DIRECT, replace(PLATFORM, interface="utun0"))), REQUEST, "route"),
    (replace(AFTER, routes=(DEFAULT, DIRECT)), REQUEST, "route"),
    (replace(AFTER, adapters=(replace(WIFI, addresses=(LOCAL,)),)), REQUEST, "conflict"),
    (replace(AFTER, adapters=(replace(ETH, addresses=(IPv4Interface("192.168.15.101/16"),)),)), REQUEST, "conflict"),
    (replace(AFTER, adapters=(replace(AFTER.adapters[1], address_state="duplicate"),)), REQUEST, "conflict"),
    (replace(AFTER, adapters=(*AFTER.adapters, replace(ETH, name="en7", addresses=(LOCAL,)))), REQUEST, "conflict"),
])
def test_blocked_snapshots(snapshot, request_, expected):
    assert decide(snapshot, request_).state == expected


@pytest.mark.parametrize("after", [
    replace(AFTER, dns="changed"),
    replace(AFTER, routes=(replace(DEFAULT, gateway="10.0.0.8"), DIRECT, PLATFORM)),
    replace(AFTER, routes=(DEFAULT, DIRECT)),
    replace(AFTER, routes=(DEFAULT, replace(DIRECT, interface="en0"), PLATFORM)),
    replace(AFTER, adapters=(WIFI, replace(AFTER.adapters[1], mode="DHCP/"))),
    replace(AFTER, adapters=(WIFI, replace(ETH, addresses=(LOCAL,)))),
])
def test_readback_and_rollback(after, tmp_path):
    permit = tmp_path / "permit"
    permit.touch()
    adapter = Fake(after=after)
    assert apply(adapter, decide(BEFORE, REQUEST), REQUEST, permit).state == "reverted"
    assert adapter.calls == ["add", "read", "remove", "read"]


def test_ambiguous_ownership_never_deletes(tmp_path):
    permit = tmp_path / "permit"
    permit.touch()
    for changed in (BEFORE, replace(AFTER, adapters=(replace(ETH, identity="other", addresses=(LOCAL,)),))):
        adapter = Fake(after=changed)
        assert apply(adapter, decide(BEFORE, REQUEST), REQUEST, permit).state == "verify"
        assert adapter.calls == ["add", "read"]

    def concurrent_add(*args, **kwargs):
        assert not kwargs["remove"]
        adapter.snapshot = AFTER
        raise RuntimeError("external addition")

    adapter = Fake()
    adapter.change = concurrent_add
    result = apply(adapter, decide(BEFORE, REQUEST), REQUEST, permit)
    assert result.state == "error" and result.snapshot == AFTER
    assert decide(adapter.read(), REQUEST).ready


def test_mac_hardware_and_service_types():
    data = """dev en0
ether aa
status: active
inet 10.0.0.2 netmask 0xffffff00
dev en5
ether bb
status: inactive
dev en6
ether cc
status: active
dev bridge0
member: en6
service en0 InterfaceType WiFi
service en5 InterfaceType Ethernet
service en5 ServiceID 11111111-2222-3333-4444-555555555555
service en5 ManualAddress 192.168.15.101
service en6 InterfaceType Ethernet
route default 10.0.0.1 UGSc en0
route 192.168.251 link#4 UCS en5
dns 10.0.0.1"""
    snap = mac_snapshot(data)
    assert snap.routes == (DEFAULT, DIRECT)
    assert snap.adapters[1].reserved and decide(snap, REQUEST).state == "offline"
    assert decide(mac_snapshot(data.replace("inactive", "active")), REQUEST).state == "reserved"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS read-only guard")
def test_mac_guard_is_executable_without_write(tmp_path):
    snap = MacNetwork().read()
    source = MacNetwork.script(snap, ETH, tmp_path / "missing", False)
    check = source.split("exec /sbin/ifconfig")[0]
    assert subprocess.run(["/bin/sh", "-c", check]).returncode in (75, 76)
    assert source.endswith("exec /sbin/ifconfig en5 inet 192.168.15.101 netmask 255.255.255.0 alias")
    with pytest.raises(ValueError):
        MacNetwork.script(snap, replace(ETH, name="en5 extra"), tmp_path, False)


def test_windows_snapshot_and_static_only(tmp_path):
    data = dict(cards=[dict(index=4, id="abc", active=True, wired=True, mode="Disabled")],
                ips=[dict(index=4, ip="192.168.251.100", prefix=24, state="Preferred")],
                routes=[dict(InterfaceIndex=4, DestinationPrefix=str(MAIN.network), NextHop="0.0.0.0")], dns=[])
    snap = windows_snapshot(json.dumps(data))
    assert decide(snap, REQUEST).state == "add"
    source = WindowsNetwork.script(snap, snap.adapters[0], tmp_path, False)
    assert "New-NetIPAddress -InterfaceIndex 4 -IPAddress 192.168.15.101 -PolicyStore ActiveStore" in source
    assert "DefaultGateway" not in source
    data["cards"][0]["mode"] = "Enabled"
    snap = windows_snapshot(json.dumps(data))
    assert decide(snap, REQUEST).state == "dhcp"
    with pytest.raises(ValueError):
        WindowsNetwork.script(snap, snap.adapters[0], tmp_path, False)


@pytest.fixture
def network(tmp_path, monkeypatch):
    from satellite_debug_tool.ui.motion_network import MotionNetwork, QMessageBox
    from satellite_debug_tool.core.production import FixtureRuntime
    from satellite_debug_tool.core.config import Settings

    monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
    settings = Settings(config_directory=tmp_path)
    settings.set("customer.devices", [{"ip": "192.168.251.12", "port": 45678}])
    runtime = FixtureRuntime()
    service = MotionNetwork(runtime, settings, Fake())
    yield service
    service.close()


def wait_for_result(network):
    from PySide6.QtTest import QSignalSpy
    spy = QSignalSpy(network.finished)
    from satellite_debug_tool.tests.test_fixture_debug_workspace import _wait_until
    from PySide6.QtWidgets import QApplication
    assert _wait_until(QApplication.instance(), lambda: spy.count() == 1)
    return network.result


def test_repeated_startup_and_concurrent_session(network):
    from satellite_debug_tool.core.production import fixture_model_preset
    from PySide6.QtWidgets import QWidget
    profile = fixture_model_preset("lingjing-a6-200mm").create_profile()
    network.check()
    network.check()
    network.require(QWidget(), profile)
    assert network.adapter.calls == ["read", "add", "read"]
    for _ in range(10):
        network.check()
        assert wait_for_result(network).ready
    assert network.adapter.calls.count("add") == 1
    network.require(QWidget(), replace(profile, local_ipv4="192.168.15.99"))
    assert network.adapter.calls.count("read") == 12


def test_cancel_pause_and_manual_recovery(network):
    network.adapter.cancel = True
    network.check()
    assert wait_for_result(network).state == "cancelled"
    network.check()
    assert wait_for_result(network).state == "cancelled"
    assert network.adapter.calls.count("add") == 1
    network.adapter.snapshot = AFTER
    network.check()
    assert wait_for_result(network).ready
    network.adapter.snapshot = BEFORE
    network.adapter.cancel = False
    network.check(retry=True)
    assert wait_for_result(network).ready
    assert network.adapter.calls.count("add") == 2


def test_settings_persist_and_lease_blocks_authorization(network):
    from satellite_debug_tool.ui.motion_network import NetworkSettings
    from satellite_debug_tool.core.config import Settings
    dialog = NetworkSettings(network, None)
    assert wait_for_result(network).state == "add"
    assert dialog.cards.count() == 2
    dialog.cards.setCurrentIndex(1)
    dialog.automatic.setChecked(False)
    dialog.retry.click()
    assert wait_for_result(network).state == "manual"
    persisted = Settings(config_directory=network.settings.config_directory)
    assert persisted.get("motion_network") == {"automatic": False, "adapter": "usb"}
    handle = network.runtime.fixture_lease.acquire("batch:123")
    dialog.automatic.setChecked(True)
    dialog.retry.click()
    wait_for_result(network)
    assert "add" not in network.adapter.calls
    network.runtime.fixture_lease.release(handle)
    dialog.close()


def test_pending_scan_cancelled_before_write(network):
    network.check()
    network.cancel_pending()
    wait_for_result(network)
    assert network.adapter.calls == ["read"]


def test_formal_start_waits_before_power(tmp_path, monkeypatch):
    from satellite_debug_tool.tests.test_production_configuration_workspace import _catalog, _settings
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    catalog = _catalog(tmp_path / "catalog.json")
    products, powers, references, stations = catalog.load_full_catalog()
    product = replace(products[0], tests={"static_acquisition": {"enabled": True, "duration_s": 1800}})
    catalog.save_catalog([product], powers, stations, references)
    settings = _settings(tmp_path, monkeypatch)
    settings.set("production.product_template_id", product.template_id)
    view = ProductionWorkspace(settings, configuration_store=catalog)
    assert view.recipe, (view._recipe_status.text(), view._footer_status.text())
    view._batch_id_edit.setText("NET-PREP")
    view._operator_edit.setText("operator")
    view._output_edit.setText(str(tmp_path / "output"))
    calls = []

    def require(parent, profile):
        calls.append(profile.local_ipv4)
        raise RuntimeError("network pending")

    view._fixture_runtime.network = SimpleNamespace(require=require)
    try:
        view._on_begin_automatic_test()
        assert calls, view._footer_status.text()
        view._on_start_batch()
        assert calls == ["192.168.15.101"] * 2
        assert view.batch["status"] == "ready"
        assert not view._batch_coordinator.lease_active
        assert view._production_power_worker is None
    finally:
        view.shutdown()
        view.close()


def test_qualification_rechecks_reference_after_authorization(tmp_path, monkeypatch):
    import time
    from satellite_debug_tool.tests.test_fixture_debug_workspace import _m74_workspace
    view = _m74_workspace(tmp_path, monkeypatch)
    view._ms_connected = True
    view._ms_worker = object()
    view._latest_valid_ins_ns = time.monotonic_ns()

    def require(parent, profile):
        view._latest_valid_ins_ns = 0

    view._fixture_runtime = SimpleNamespace(network=SimpleNamespace(require=require))
    for check in view._safety_checks:
        check.setChecked(True)
    try:
        with pytest.raises(RuntimeError, match="recent valid attitude"):
            view._start_qualification()
        assert not view.session_active
    finally:
        view._ms_worker = None
        view.shutdown()
        view.close()


def test_workspaces_share_startup_check_and_keep_lazy_production(network, monkeypatch):
    from satellite_debug_tool.ui.main_window import MainWindow
    from satellite_debug_tool.ui.customer_fixture_dialog import CustomerFixtureDialog
    from satellite_debug_tool.core.production import motion_network_system
    adapter = Fake(snapshot=AFTER)
    monkeypatch.setattr(motion_network_system, "system_network", lambda: adapter)
    window = MainWindow(network.settings)
    try:
        window.start_motion_network()
        service = window._fixture_runtime.network
        assert wait_for_result(service).ready
        assert window._production is None
        customer = CustomerFixtureDialog(network.settings, window._fixture_runtime, window)
        assert customer.workspace._fixture_runtime.network is service
        customer.close()
        production = window._ensure_production_workspace()
        assert production._fixture_runtime.network is service
        assert adapter.calls == ["read"]
    finally:
        window.close()


def test_cleanup_failure_preserves_operator_evidence(tmp_path):
    permit = tmp_path / "permit"
    permit.touch()
    adapter = Fake(after=replace(AFTER, routes=(DIRECT, DEFAULT)))
    change = adapter.change

    def failure(snapshot, card, permit, *, remove):
        if remove:
            raise RuntimeError("denied")
        change(snapshot, card, permit, remove=False)

    adapter.change = failure
    result = apply(adapter, decide(BEFORE, REQUEST), REQUEST, permit)
    assert result.state == "verify" and "denied" in result.detail


def test_failed_readback_reports_unconfirmed_address(tmp_path):
    permit = tmp_path / "permit"
    permit.touch()
    adapter = Fake()

    def failure():
        raise OSError("read error")

    adapter.read = failure
    result = apply(adapter, decide(BEFORE, REQUEST), REQUEST, permit)
    assert result.state == "verify" and "read error" in result.detail
    assert adapter.calls == ["add"]


def test_device_configuration_recovery_blocks_writes(network):
    network.settings._read_only_recovery = True
    network.check()
    wait_for_result(network)
    assert network.adapter.calls == ["read"]


@pytest.mark.parametrize("occupied", [True, False])
def test_network_ready_still_requires_controller_bind_and_feedback(network, occupied):
    import errno
    from PySide6.QtWidgets import QWidget
    from satellite_debug_tool.core.motion_platform import DirectMotionPlatformController, MotionPlatformError
    from satellite_debug_tool.core.production import fixture_model_preset
    from satellite_debug_tool.tests.test_motion_platform_component import _FakeSocket

    class Socket(_FakeSocket):
        def bind(self, endpoint):
            super().bind(endpoint)
            if occupied:
                raise OSError(errno.EADDRINUSE, "occupied")

    profile = fixture_model_preset("lingjing-a6-200mm").create_profile()
    network.adapter.snapshot = AFTER
    network.require(QWidget(), profile)
    assert network.result.ready
    transport = Socket()
    controller = DirectMotionPlatformController(profile.to_motion_config(), socket_factory=lambda: transport)
    with pytest.raises(MotionPlatformError, match="cannot bind" if occupied else "controller feedback timeout"):
        controller.connect(wait_ready_ms=10)
    assert transport.bound == ("192.168.15.101", 8410)
    assert transport.closed and not transport.sent


def test_authorization_wait_revokes_write_permit_on_close(network, qapplication_session):
    import threading
    from satellite_debug_tool.tests.test_fixture_debug_workspace import _wait_until

    waiting = threading.Event()
    authorized = threading.Event()

    def change(snapshot, card, permit, *, remove):
        waiting.set()
        if authorized.wait(3) and permit.exists():
            network.adapter.calls.append("unexpected write")
        raise AuthorizationCancelled()

    network.adapter.change = change
    network.check()
    assert _wait_until(qapplication_session, waiting.is_set)
    network.close()
    authorized.set()
    wait_for_result(network)
    assert network.adapter.calls == ["read"]


def test_mac_and_windows_use_fixed_target_and_recheck_before_write(tmp_path):
    before = replace(BEFORE, guard="b" * 64)
    token = tmp_path / "test permit"
    mac = MacNetwork.script(before, ETH, token, False)
    assert mac.index("digest=") < mac.index("[ -f") < mac.index("exec /sbin/ifconfig")
    assert "gateway" not in mac
    win = WindowsNetwork.script(before, replace(ETH, name="5", mode="windows-static"), token, False)
    assert win.index("ComputeHash") < win.index("Test-Path") < win.index("New-NetIPAddress")
    assert "ActiveStore" in win and "PersistentStore" not in win


@pytest.mark.parametrize("production,recovery", [(False, False), (True, False), (False, True)])
def test_interactive_startup_checks_after_show(qapplication_session, monkeypatch, tmp_path, production, recovery):
    from satellite_debug_tool import bootstrap
    from satellite_debug_tool.edition import Edition

    events = []
    app = qapplication_session
    settings = SimpleNamespace(config_directory=tmp_path, read_only_recovery=recovery,
                               device_configuration_blocked=recovery)
    window = SimpleNamespace(
        show=lambda: events.append("show"),
        start_motion_network=lambda: events.append("check"),
        unlock_production_for_session=lambda: events.append("production"),
    )
    monkeypatch.setattr(sys, "argv", ["ops", "--production"] if production else ["ops"])
    monkeypatch.setattr(app, "platformName", lambda: "cocoa")
    monkeypatch.setattr(app, "exec", lambda: 0)
    monkeypatch.setattr(bootstrap, "QApplication", lambda args: app)
    monkeypatch.setattr(bootstrap, "Settings", lambda **kwargs: settings)
    monkeypatch.setattr(bootstrap, "configure_application_logging", lambda **kwargs: None)
    monkeypatch.setattr(bootstrap, "initialize_translation_manager", lambda *args: None)
    monkeypatch.setattr(bootstrap.S, "load_bundled_fonts", lambda: None)
    monkeypatch.setattr(bootstrap.S, "apply_global_font", lambda *args, **kwargs: None)
    with pytest.raises(SystemExit) as stopped:
        bootstrap.run_application(Edition.OPS, lambda **kwargs: window)
    assert stopped.value.code == 0
    assert events == (["production"] if production else []) + ["show"] + ([] if recovery else ["check"])


def _mac_dual_service() -> str:
    return """dev en0
ether 02:00:00:00:00:00
status: active
dev en5
ether 02:00:00:00:00:00
status: active
inet 192.168.251.49 netmask 0xffffff00
inet 192.168.15.101 netmask 0xffffff00
service en0 InterfaceType WiFi
service en0 ServiceID 00000000-1111-2222-3333-444444444440
service en5 InterfaceType Ethernet
service en5 ServiceID 00000000-1111-2222-3333-444444444441
service en5 ServiceID 00000000-1111-2222-3333-444444444442
route default 10.0.0.1 UGSc en0
route 192.168.251 link#4 UCS en5
route 192.168.15 link#4 UCS en5"""


def test_mac_dual_service_reuses_address_with_masked_hardware_ids(network):
    from satellite_debug_tool.ui.motion_network import NetworkSettings

    network.adapter.snapshot = mac_snapshot(_mac_dual_service())
    assert decide(network.adapter.snapshot, REQUEST).ready
    network.settings.set("motion_network.adapter", "02:00:00:00:00:00")
    dialog = NetworkSettings(network, None)
    try:
        result = wait_for_result(network)
        assert result.ready and result.card.name == "en5"
        assert dialog.cards.currentData() == result.card.identity
        assert "02:00:00" not in dialog.cards.currentText()
        dialog.retry.click()
        assert wait_for_result(network).ready
        assert network.preferences().selected == result.card.identity
        assert network.adapter.calls == ["read", "read"]
    finally:
        dialog.close()


def test_mac_saved_service_identity_tracks_interface_across_renames():
    raw = _mac_dual_service().replace("inet 192.168.15.101 netmask 0xffffff00\n", "")
    before = mac_snapshot(raw)
    card = before.adapters[1]
    assert decide(before, Request((), "02:00:00:00:00:00")).state == "select"
    saved = Request((), card.identity)
    assert decide(before, saved).state == "add"
    changed = raw.replace("en5", "en7").replace("02:00:00:00:00:00", "10:20:30:40:50:60")
    changed = changed.replace("444441", "swap").replace("444442", "444441").replace("swap", "444442")
    assert decide(mac_snapshot(changed), saved).card.name == "en7"
    assert decide(mac_snapshot(changed.replace("444441", "444443")), saved).state == "select"
    missing = "\n".join(line for line in raw.splitlines() if "ServiceID" not in line)
    assert decide(mac_snapshot(missing), REQUEST).state == "identity"
    duplicate = raw.replace("service en0 ServiceID 00000000-1111-2222-3333-444444444440",
                            "service en0 ServiceID 00000000-1111-2222-3333-444444444441\n"
                            "service en0 ServiceID 00000000-1111-2222-3333-444444444442")
    assert decide(mac_snapshot(duplicate), saved).state == "identity"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS snapshot shell")
def test_mac_authorization_guard_uses_same_service_snapshot_with_masked_ether():
    from satellite_debug_tool.core.production.motion_network_system import _MAC_READ

    def read(hardware: str) -> Snapshot:
        # 复用实际过滤管道，只替换系统命令的只读输出。
        command = _MAC_READ.replace("/sbin/ifconfig -a", f"""echo 'en5: flags=1
    ether {hardware}
    status: active
    inet 192.168.251.49 netmask 0xffffff00'""")
        command = command.replace("/sbin/ifconfig -l", "echo en5")
        command = command.replace('/usr/sbin/ipconfig getsummary "$nic"', """echo '
    IPv4 : <array> {
      ConfigMethod : Manual
      ServiceID : 00000000-1111-2222-3333-444444444441
      ServiceID : LINKLOCAL-en5
    }
    IPv6 : <array> {
      ServiceID : 00000000-1111-2222-3333-444444444442
    }
    InterfaceType : Ethernet'""")
        command = command.replace("/usr/sbin/netstat -rn -f inet", "echo '192.168.251 link#4 UCS en5'")
        command = command.replace("/usr/sbin/scutil --dns", "echo ''")
        return mac_snapshot(subprocess.check_output(["/bin/sh", "-c", command], text=True).strip())

    visible = read("10:20:30:40:50:60")
    masked = read("02:00:00:00:00:00")
    assert masked == visible
    assert masked.adapters[0].identity == "macos:00000000-1111-2222-3333-444444444441"
    assert decide(masked, REQUEST).state == "add"
