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
    ServiceHardwareIdentity,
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


@pytest.mark.parametrize("offline,confirmed", [(False, True), (True, True), (False, False)])
def test_epoch_requires_new_identity_capabilities_and_ack(
    host, tmp_path: Path, qapplication_session, offline: bool, confirmed: bool,
) -> None:
    live = host.bundle.live
    host.feed(_fast(600000, 0), _mount(600000))
    path = tmp_path / "epoch.sdb"
    started = host.call("recording_start", dict(TARGET, path=str(path)))
    old = live._capture_pending_id
    assert old is not None
    owner = host.runtime.operation_gate.owner
    assert not live.customer_full_capture_active(owner)
    if confirmed:
        _ack(host, old)
        assert host.call("recording_status", KEY)["capture_stage"] == "full"
        assert live.customer_full_capture_active(owner)
        assert not live.customer_full_capture_active(object())
    if offline:
        host.runtime.refresh_presence(time.monotonic() + 100)
    _reboot(host)
    assert not live.customer_full_capture_active(owner)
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
    assert not live.customer_full_capture_active(owner)
    _ack(host, current)
    resumed = host.call("recording_status", KEY)
    assert resumed["capture_stage"] == "full" and resumed["path"] == started["path"]
    assert live.customer_full_capture_active(host.runtime.operation_gate.owner)
    assert host.call("recording_stop", TARGET)["state"] == "restoring"
    assert not live.customer_full_capture_active(owner)
    _ack(host, live._capture_pending_id)
    assert host.call("recording_status", KEY)["stop_result"] == "closed"
    assert host.runtime.operation_gate.state == RuntimeOperationGateState.IDLE

    sdb = DataImporter.open_sdb(path)
    intervals = sdb.quality["session_facts"]["support_full_intervals_monotonic_ns"]
    assert len(intervals) == 1 + int(confirmed)
    if confirmed:
        assert intervals[0][1] < intervals[1][0]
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
