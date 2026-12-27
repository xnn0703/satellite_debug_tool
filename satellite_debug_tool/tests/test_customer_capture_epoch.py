"""客户录制沿用同一 SDB，采集档位按设备代际独立确认。"""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import time

import pytest

from satellite_debug_tool.core.protocol import (
    SERVICE_CAPABILITY_WEAK_SCAN,
    ServiceCapabilities,
    ServiceControlOp,
    ServiceControlResponse,
    ServiceHardwareIdentity, ServiceWeakScan, build_service_set_weak_scan,
)
from satellite_debug_tool.core.session import RuntimeOperationGateState
from satellite_debug_tool.io.data_importer import DataImporter
from satellite_debug_tool.tests.test_ops_mcp_device import (
    KEY, TARGET, _fast, _identity, _mount, _nav, host,
)


def _ack(device, rid: int) -> None:
    device.feed(ServiceControlResponse(1, rid, ServiceControlOp.SET_CAPTURE_PROFILE, 0, 64,
                                       0, 0, 0, 0, 0, False))


def _reboot(device) -> None:
    store = device.runtime.core.product_store
    epoch = store.telemetry_epoch
    tick = (time.time_ns(), time.monotonic_ns())
    for timestamp in (1000, 1100, 1200):
        device.feed(_fast(timestamp, 0), received=tick)
    assert store.telemetry_epoch == epoch + 1


def _caps() -> ServiceCapabilities:
    return ServiceCapabilities(1, 1250, 0xff | SERVICE_CAPABILITY_WEAK_SCAN,
                               17700., 21200., 27500., 31000., 0x0c, 0x07, 0x03)


@pytest.mark.parametrize("offline,confirmed,gap_ns", [
    (False, True, 0), (True, True, 0),
    (False, True, 5_000_000), (True, True, 5_000_000),
    (False, False, 5_000_000),
])
def test_epoch_requires_new_identity_capabilities_and_ack(
    host, tmp_path: Path, qapplication_session, monkeypatch, offline: bool, confirmed: bool, gap_ns: int,
) -> None:
    live = host.bundle.live
    # 单调时钟允许相邻事件同刻度。先后顺序由代际与回执确定，覆盖只累计各段实测时长。
    start_ns = 193_467_000_000
    interrupted_ns = start_ns + 1_000_000
    resumed_ns = interrupted_ns + gap_ns
    stopped_ns = resumed_ns + 2_000_000
    now_ns = start_ns
    monkeypatch.setattr(live, "_customer_capture_clock_ns", lambda: now_ns)
    host.feed(_fast(600000, 0), _mount(600000))
    path = tmp_path / "epoch.sdb"
    started = host.call("recording_start", dict(TARGET, path=str(path)))
    old = live._capture_pending_id
    assert old is not None
    assert not live._customer_capture_confirmed
    if confirmed:
        _ack(host, old)
        assert host.call("recording_status", KEY)["capture_stage"] == "full"
        assert live._customer_capture_confirmed
        assert host.runtime.operation_gate.state == RuntimeOperationGateState.IDLE
    now_ns = interrupted_ns
    if offline:
        host.runtime.refresh_presence(time.monotonic() + 100)
    _reboot(host)
    assert not live._customer_capture_confirmed
    interrupted = host.call("recording_status", KEY)
    assert interrupted["capture_stage"] == "waiting_device"
    assert interrupted["state"] == "active" and interrupted["path"] == started["path"]
    assert live._capture_pending_id is None
    assert host.runtime.operation_gate.state == RuntimeOperationGateState.IDLE

    _ack(host, old)
    first, second = (_identity(1250), _caps()) if offline else (_caps(), _identity(1250))
    host.feed(host.meta, first, _nav(1250), _mount(1250))
    assert live._capture_pending_id is None
    host.feed(second)
    qapplication_session.processEvents()
    current = live._capture_pending_id
    assert current is not None and current != old
    _ack(host, old)
    assert host.call("recording_status", KEY)["capture_stage"] == "negotiating_full"
    assert not live._customer_capture_confirmed
    now_ns = resumed_ns
    _ack(host, current)
    resumed = host.call("recording_status", KEY)
    assert resumed["capture_stage"] == "full" and resumed["path"] == started["path"]
    assert live._customer_capture_confirmed
    now_ns = stopped_ns
    assert host.call("recording_stop", TARGET)["state"] == "restoring"
    assert not live._customer_capture_confirmed
    _ack(host, live._capture_pending_id)
    assert host.call("recording_status", KEY)["stop_result"] == "closed"
    assert host.runtime.operation_gate.state == RuntimeOperationGateState.IDLE

    sdb = DataImporter.open_sdb(path)
    facts = sdb.quality["session_facts"]
    expected = [[start_ns, interrupted_ns]] if confirmed else []
    expected.append([resumed_ns, stopped_ns])
    assert facts["support_full_intervals_monotonic_ns"] == expected
    assert facts["support_full_coverage_ns"] == (3_000_000 if confirmed else 2_000_000)
    events = sdb.metadata_events
    stages = [e["stage"] for e in events if e.get("type") == "customer_capture_stage/v1"]
    assert "passive" not in stages
    assert stages.count("full") == 1 + int(confirmed)
    assert stages[-3:] == ["waiting_device", "negotiating_full", "full"]
    if offline:
        assert [e["event"] for e in events if "event" in e] == ["device_offline", "device_online"]
    else:
        assert [e["event"] for e in events if "event" in e] == ["device_telemetry_epoch"]


@pytest.mark.parametrize("changed", ["sn", "uid", "same"])
def test_resume_requires_all_known_identity_facts(host, tmp_path: Path, changed: str) -> None:
    live = host.bundle.live
    host.feed(_fast(600000, 0), _mount(600000))
    host.call("recording_start", dict(TARGET, path=str(tmp_path / "identity.sdb")))
    _ack(host, live._capture_pending_id)
    # 首次全量确认后才收到的 UID 也属于本文件。
    hardware = ServiceHardwareIdentity(1, 600001, 1, (11, 12, 13), bytes(6), 0)
    host.feed(hardware)
    _reboot(host)
    serial = "CHANGED" if changed == "sn" else TARGET["serial_number"]
    host.feed(replace(host.meta, device_sn=serial), replace(_identity(1250), serial_number=serial), _caps())
    assert live._capture_pending_id is None
    uid = (21, 22, 23) if changed == "uid" else hardware.uid_words
    host.feed(replace(hardware, timestamp=1251, uid_words=uid))
    if changed == "same":
        assert live._capture_pending_id is not None
        _ack(host, live._capture_pending_id)
        assert live.customer_recording_status()["capture_stage"] == "full"
        assert live.stop_customer_recording()
        _ack(host, live._capture_pending_id)
    else:
        assert live._capture_pending_id is None
        assert live.customer_recording_status()["capture_stage"] == "waiting_device"
        assert live.stop_customer_recording()
        assert live._capture_pending_id is None
    assert live.customer_recording_status()["stop_result"] == "closed"
    if changed != "same":
        content = DataImporter.open_sdb(tmp_path / "identity.sdb")
        assert all(b"CHANGED" not in r.data and b"(21, 22, 23)" not in r.data for r in content.raw_records)


def test_epoch_while_stopping_closes_without_restoring_old_request(
    host, tmp_path: Path, qapplication_session,
) -> None:
    host.feed(_fast(600000, 0), _mount(600000))
    path = tmp_path / "stopping.sdb"
    host.call("recording_start", dict(TARGET, path=str(path)))
    old = host.bundle.live._capture_pending_id
    assert host.call("recording_stop", TARGET)["state"] == "stopping"
    _reboot(host)
    _ack(host, old)
    host.feed(host.meta, _identity(1250), _caps())
    qapplication_session.processEvents()
    ended = host.call("recording_status", KEY)
    assert ended["state"] == "idle" and ended["stop_result"] == "closed"
    assert host.bundle.live._capture_pending_id is None
    assert host.runtime.operation_gate.state == RuntimeOperationGateState.IDLE
    assert DataImporter.open_sdb(path).quality["session_facts"]["support_full_coverage_ns"] == 0


@pytest.mark.parametrize("gui", [True, False])
@pytest.mark.parametrize("full", [True, False])
def test_recording_allows_scan_and_stop_waits_for_matching_report(
    host, tmp_path, qapplication_session, gui, full,
):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QPushButton

    page = host.bundle.weak_scan
    page.activate_view()
    page.set_theme("dark" if gui else "light")
    button = page.button
    assert isinstance(button, QPushButton) and button.objectName() == "customerArraySwitch"
    assert button.accessibleName() == page.title.text() and button.isEnabled()
    live = host.bundle.live
    path = tmp_path / "scan.sdb"
    host.call("recording_start", dict(TARGET, path=str(path)))
    assert not button.isEnabled()
    if full:
        _ack(host, live._capture_pending_id)
    else:
        live._capture_profile_controller.timeout_timer.timeout.emit()
    assert button.isEnabled() and not button.isChecked()
    assert host.call("recording_status", KEY)["capture_stage"] == ("full" if full else "passive")
    before = len(host.sent)
    if gui:
        QTest.keyClick(button, Qt.Key.Key_Space)
    else:
        host.call("maintenance_set_weak_scan", dict(TARGET, enabled=True))
    rid = page.controller.pending.request_id
    button.click()
    assert host.sent[before:] == [build_service_set_weak_scan(rid, True)]
    assert not button.isEnabled() and not button.isChecked()
    assert "…" in page.detail.text()
    assert host.call("recording_stop", TARGET)["state"] == "stopping"
    host.feed(ServiceControlResponse(1, rid, ServiceControlOp.SET_WEAK_SCAN, 0, 0, 0, 0, 0, 0, 0, False))
    host.feed(ServiceWeakScan(1, 11, rid ^ 1, 1, True, 0, 100, 200))
    assert not button.isChecked() and live.is_recording()
    host.feed(ServiceWeakScan(1, 12, rid, 1, True, 0, 100, 200))
    qapplication_session.processEvents()
    assert button.isChecked() and not live.is_recording()
    if full:
        assert live._capture_pending_target is False
        _ack(host, live._capture_pending_id)
    assert button.isEnabled()
    assert host.call("recording_status", KEY)["stop_result"] == "closed"
    assert DataImporter.open_sdb(path).quality["complete"]


@pytest.mark.parametrize("action", ["gui", "directory", "production"])
def test_save_before_handoff_and_keep_session_on_failure(host, tmp_path, monkeypatch, action):
    from satellite_debug_tool.core.session.command_sender import SessionRecorderKind

    live = host.bundle.live
    path = tmp_path / "handoff.sdb"
    assert live.start_customer_recording(path)
    _ack(host, live._capture_pending_id)
    endpoint = host.runtime.endpoint
    production = None
    if action == "production":
        production = host.sessions.acquire_production_attachment(endpoint, "batch")
        host.feed(host.meta, _identity(11))
        gateway = production.new_operation_gateway()
        assert live.is_recording()

    def handoff():
        if production:
            return gateway.acquire_recorder(object(), kind=SessionRecorderKind.PRODUCTION_EVIDENCE)
        if action == "gui":
            return live.disconnect_device()
        return host.devices.detach(endpoint)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(live._recorder, "stop", lambda: False)
            assert not handoff()
            assert live.is_recording() and host.bundle.binding.attached
            assert host.runtime.recorder_count == 1
            assert live.customer_recording_status()["stop_result"] == "close_failed"
        result = handoff()
        assert result and not live.is_recording()
        if production:
            assert host.runtime.recorder_count == 1 and result.release()
        else:
            assert not host.bundle.binding.attached
            status = host.call("recording_status", KEY)
            assert status["capture_resync_required"] and status["stop_result"] == "closed"
        assert host.runtime.recorder_count == 0
        assert DataImporter.open_sdb(path).quality["complete"]
    finally:
        if production:
            production.release()

def test_recording_resumes_only_after_verified_ota_return(host, tmp_path, qapplication_session):
    from satellite_debug_tool.core.protocol import (
        CommandResponse, ProfileSemanticCapabilityEntry, ProfileSemanticsReport, RespCode,
    )
    from satellite_debug_tool.core.session import OtaController, OtaState, OtaStatus

    live = host.bundle.live
    core = host.runtime.core
    host.feed(_fast(600000, 0))
    core.profile_store.apply_profile_semantics("afd01c", ProfileSemanticsReport(
        table_ver=1, capabilities=[ProfileSemanticCapabilityEntry("ota", True),
                                  ProfileSemanticCapabilityEntry("command_response_context", True)]))
    path = tmp_path / "ota.sdb"
    assert live.start_customer_recording(path)
    _ack(host, live._capture_pending_id)
    target = "0.0.144_beta"
    ota = OtaController(core, operation_gateway=live.new_operation_gateway())
    ota._on_profile_changed("afd01c")
    statuses = []
    ota.status_changed.connect(lambda status, _: statuses.append(status))
    assert ota.configure_engineering_file(b"A", "app.bin", expected_build=target)
    assert ota.start(pause_debug=False)
    for message in ("OTA_BEGIN=READY", "OTA_DATA=0", "OTA_END=VERIFIED"):
        host.feed(CommandResponse(RespCode.SUCCESS, message))
        qapplication_session.processEvents()
    assert ota.state is OtaState.WAIT_REBOOT and live.is_recording()
    host.runtime.refresh_presence(time.monotonic() + 100)
    _reboot(host)
    host.feed(replace(_identity(1250), main_firmware=target), _caps())
    qapplication_session.processEvents()
    assert ota.active and live._capture_pending_id is None
    host.feed(replace(host.meta, fw_ver=target))
    qapplication_session.processEvents()
    assert statuses.count(OtaStatus.TARGET_VERSION_CONFIRMED) == 1 and not ota.active
    assert live._capture_pending_target is True
    _ack(host, live._capture_pending_id)
    assert live.stop_customer_recording()
    _ack(host, live._capture_pending_id)
    facts = DataImporter.open_sdb(path).quality["session_facts"]
    assert len(facts["support_full_intervals_monotonic_ns"]) == 2

def test_scan_stale_readback_and_language_change(host, qapplication_session, monkeypatch):
    from satellite_debug_tool.i18n import get_translation_manager

    monkeypatch.delenv("SATELLITE_DEBUG_LOCALE")
    manager = get_translation_manager()
    previous = manager.preference
    view = host.bundle.weak_scan
    view.activate_view()
    store = host.runtime.core.product_store
    store._received["weak_scan"] -= 4
    try:
        for language, notice in (("zh_CN", "弱搜回读已过期"), ("en_US", "Search readback expired")):
            manager.apply_preference(language, emit=False)
            view.retranslate_ui()
            assert view.button.accessibleName() == view.title.text()
            assert view.button.accessibleDescription() == notice
            assert not view.button.isEnabled() and view.button.text() == ""
        host.feed(ServiceWeakScan(1, 11, 0, 0, True, 0, 100, 100))
        assert view.button.isEnabled() and view.button.isChecked()
    finally:
        manager.apply_preference(previous, emit=False)

def test_user_sidebar_weak_scan_follows_selected_device_during_recording(tmp_path, monkeypatch, qapplication_session):
    from satellite_debug_tool.core.comm import EndpointDatagram
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.protocol import MetaInfo
    from satellite_debug_tool.edition import Edition
    from satellite_debug_tool.ui.user_window import UserWindow

    first, second = ("127.0.0.1", 4004), ("127.0.0.2", 4004)
    settings = Settings(edition=Edition.USER, config_directory=tmp_path)
    settings.set("customer.devices", [{"ip": ip, "port": port} for ip, port in (first, second)])
    settings.set("customer.active_endpoint", {"ip": first[0], "port": first[1]})
    window = UserWindow(settings)
    sent = []
    monkeypatch.setattr(window._udp_broker, "start_broker", lambda: True)
    monkeypatch.setattr(window._udp_broker, "send_to", lambda ep, data: not sent.append((ep, bytes(data))))
    directory = window._customer_devices
    workspace = window._customer

    def feed(endpoint, *records):
        data = EndpointDatagram(endpoint, repr(records).encode(), time.time_ns(), time.monotonic_ns())
        directory.attachment(endpoint).runtime.feed_decoded_datagram(data, records)

    def capture_ack():
        feed(first, ServiceControlResponse(1, live._capture_pending_id, ServiceControlOp.SET_CAPTURE_PROFILE,
                                           0, 64, 0, 0, 0, 0, 0, False))

    try:
        for ep in (first, second):
            directory.attach(ep)
            sn = "TEST-" + ep[0]
            feed(ep, MetaInfo(2, "0.0.143_beta", "afd01c", sn), replace(_identity(1250), serial_number=sn),
                 _caps(), _fast(1250, 0), ServiceWeakScan(1, 1250, 0, 0, False, 0, 100, 100))
        bundle = window._customer_bundle_factory.bundle(first)
        live = bundle.live
        panel = bundle.weak_scan
        side = workspace._sidebar.layout()
        assert workspace._weak_scan is panel and panel.parentWidget() is workspace._sidebar
        assert side.indexOf(panel) + 1 == side.indexOf(workspace._modem_status_label)
        assert not panel.isHidden() and panel.button.isEnabled() and bundle._maintenance is None
        path = tmp_path / "user.sdb"
        assert live.start_customer_recording(path)
        capture_ack()
        for ts, desired in ((1251, True), (1252, False)):
            sent.clear()
            panel.button.click()
            rid = panel.controller.pending.request_id
            assert sent == [(first, build_service_set_weak_scan(rid, desired))]
            directory.select_endpoint(second)
            other = workspace._weak_scan
            assert other is not panel and panel.isHidden() and other.button.isEnabled()
            panel.button.click()
            feed(first, ServiceControlResponse(1, rid, ServiceControlOp.SET_WEAK_SCAN, 0, 0, 0, 0, 0, 0, 0, False))
            assert panel.controller.pending is not None
            feed(first, ServiceWeakScan(1, ts, rid, 1, desired, 0, 100, 100))
            assert not other.button.isChecked()
            directory.select_endpoint(first)
            assert workspace._weak_scan is panel and panel.button.isChecked() == desired
            assert live.is_recording() and panel.button.isEnabled()
        assert live.stop_customer_recording()
        capture_ack()
        assert DataImporter.open_sdb(path).quality["complete"]
        assert bundle._maintenance is None
    finally:
        assert window.close()
        window.deleteLater()
