"""M92 离线集成，固定会话和控制器使用真实实现，UDP 传输在 broker 边界截断。"""
from __future__ import annotations

from dataclasses import replace
import json
import struct
import time
from types import SimpleNamespace

import pytest

from satellite_debug_tool.core.comm import EndpointDatagram, UdpEndpointBroker
from satellite_debug_tool.core.config import Settings
from satellite_debug_tool.core.customer.device_directory import CustomerDeviceDirectory
from satellite_debug_tool.core.protocol import (
    SERVICE_CAPABILITY_MANUAL_GEO, SERVICE_FEATURE_MANUAL_GEO, ServiceManualGeoStatus, ManualGeoConfig, ManualGeoMode,
    BeamWrite, ServiceBeamPointing, ServiceRfActuation, SERVICE_CAPABILITY_RF_CONTROLS,
    SERVICE_CAPABILITY_BEAM_POINTING, SERVICE_CAPABILITY_TX_PA, SERVICE_CAPABILITY_TX_ARRAY_SWITCH,
    SERVICE_CAPABILITY_MANUAL_RX_BEAM, build_service_set_manual_beam, build_service_set_tx_pa,
    CmdType, MetaInfo, MODEM_POWER_CAPABILITY, ModemPowerAction, SERVICE_CAPABILITY_WEAK_SCAN,
    ServiceCapabilities, ServiceControlOp, ServiceControlResponse, ServiceFastState,
    ServiceIdentity, ServiceMountStatus, ServiceNavigationSourceInfo, ServiceSlowState,
    ServiceWeakScan, build_device_reboot, build_frame,
)
from satellite_debug_tool.core.session import EndpointSessionDirectory, RuntimeOperationGateState
from satellite_debug_tool.ops_mcp.device import Handler, READ, WRITE
from satellite_debug_tool.ui.customer_session_bundle import CustomerEndpointSessionBundleFactory


EP = ("127.0.0.1", 4004)
KEY = {"endpoint": "127.0.0.1:4004"}
TARGET = dict(KEY, serial_number="M92-001")


def _mount(timestamp, yaw=0., restart=False):
    return ServiceMountStatus(1, timestamp, 0x7f, 0x31445246, yaw, 0., 0., 0., 180., -90.,
                              0., 180., -90., 0, True, restart)


def _fast(timestamp, mode):
    return ServiceFastState(1, timestamp, 0xfff, mode, 0, False, 3, 3, False, 0., 0., 0., 0., 0., 15.)


def _identity(timestamp):
    return ServiceIdentity(1, timestamp, 0x17, "AFD01C", TARGET["serial_number"], "0.0.143_beta", "", 8)


def _nav(timestamp):
    return ServiceNavigationSourceInfo(1, timestamp, 0x7f, 2, 1, 1, 3, 0x00, 0x01, 0)


@pytest.fixture
def host(qapplication_session, tmp_path, monkeypatch, request):
    settings = Settings(config_directory=tmp_path)
    settings.set("customer.devices", [{"ip": EP[0], "port": EP[1]}])
    broker = UdpEndpointBroker(local_port=0)
    sent = []
    monkeypatch.setattr(broker, "start_broker", lambda: True)
    monkeypatch.setattr(broker, "send_to", lambda ep, frame: not sent.append(bytes(frame)))
    sessions = EndpointSessionDirectory(broker)
    factory = CustomerEndpointSessionBundleFactory(settings=settings, session_directory=sessions)
    devices = CustomerDeviceDirectory(settings, sessions, supplemental_facts_provider=factory)
    factory.bind_device_directory(devices)
    customer = SimpleNamespace(shell_uses_endpoint=lambda ep: False)
    window = SimpleNamespace(_customer_bundle_factory=factory, _customer_devices=devices,
                             _customer=customer, _mcp_server=None)
    bundle = factory.bundle(EP)
    assert bundle.binding.attach()
    runtime = bundle.binding.runtime

    def feed(*records, received=None):
        stamp = received or (time.time_ns(), time.monotonic_ns())
        # 已解码入口仍按时间与载荷去重。同一时钟刻度内的不同报告须保留各自的内容。
        dg = EndpointDatagram(EP, repr(records).encode("utf-8"), *stamp)
        runtime.feed_decoded_datagram(dg, records)

    def wire(data):
        runtime.feed_datagram(EndpointDatagram(EP, data, time.time_ns(), time.monotonic_ns()))

    model = getattr(request, "param", "afd01c")
    meta = MetaInfo(2, "0.0.143_beta", model, TARGET["serial_number"])
    if model == "ufd45":
        feed(meta, ServiceIdentity(1, 10, 0x17, "UFD45", TARGET["serial_number"], "0.0.143_beta", "", 10),
             ServiceCapabilities(1, 10, SERVICE_CAPABILITY_MANUAL_GEO, 0, 0, 0, 0, 0, SERVICE_FEATURE_MANUAL_GEO, 0),
             _fast(10, 0), ServiceManualGeoStatus(1, 10, 0, None, 0, False, False, False, False))
    else:
        feed(meta, _identity(10), ServiceCapabilities(1, 10, 0xff | SERVICE_CAPABILITY_WEAK_SCAN,
             17700., 21200., 27500., 31000., 0x0c, 0x07, 0x03), _fast(10, 0), _nav(10), _mount(10),
             ServiceSlowState(1, 10, 0xff, 31.8, 118.8, 10., 19798., 29798., 2, 3, False),
             ServiceWeakScan(1, 10, 0, 0, False, 0, 100, 100))
    sent.clear()
    try:
        yield SimpleNamespace(call=Handler(window).dispatch, feed=feed, wire=wire, sent=sent, bundle=bundle,
                              customer=customer, runtime=runtime, meta=meta, sessions=sessions, devices=devices)
    finally:
        factory.shutdown_all()
        devices.shutdown()
        broker.stop_broker()


def test_read_snapshot_and_validation(host):
    for method in READ - {"device_operation_status"}:
        row = host.call(method, KEY)
        assert row["connection_phase"] == "ONLINE"
        assert not {"version", "instance", "mode", "error"}.intersection(row)
        json.dumps(row, allow_nan=False)
    assert host.call("maintenance_status", KEY)["identity"]["serial_number"]["value"] == TARGET["serial_number"]
    assert host.call("rf_status", KEY)["readback"]["control_mode"]["value"] == "auto"
    for method in READ | WRITE:
        with pytest.raises(ValueError, match="invalid_params"):
            host.call(method, dict(TARGET, extra=True))
    with pytest.raises(ValueError, match="unknown_endpoint"):
        host.call("rf_status", {"endpoint": "127.0.0.2:4004"})
    for invalid in [1, "yes", None, {}]:
        with pytest.raises(ValueError, match="invalid_params"):
            host.call("rf_set_pa", dict(TARGET, enabled=invalid))
    with pytest.raises(ValueError, match="device_identity_mismatch"):
        host.call("modem_power", dict(TARGET, serial_number="other", action="power_off"))
    with pytest.raises(ValueError, match="state_not_allowed"):
        host.call("rf_set_pa", dict(TARGET, enabled=True))
    with pytest.raises(ValueError, match="state_not_allowed"):
        host.call("rf_set_array", dict(TARGET, enabled=True, role="tx"))
    host.customer.shell_uses_endpoint = lambda _: True
    with pytest.raises(ValueError, match="shell_busy"):
        host.call("rf_set_mode", dict(TARGET, control_mode="manual"))
    assert not host.sent


def test_rf_ack_and_readback(host):
    result = host.call("rf_set_mode", dict(TARGET, control_mode="manual"))
    assert result["status"] == "waiting_response"
    assert host.bundle.rf().controller.pending.request_id == result["request_id"]
    query = dict(KEY, operation_id=result["operation_id"])
    with pytest.raises(ValueError, match="device_busy"):
        host.call("recording_start", dict(TARGET, path="test.sdb"))
    host.feed(ServiceControlResponse(1, result["request_id"], ServiceControlOp.SET_CONTROL_MODE,
                                     0, 1, 1, 0, 0, 0, 0, False))
    assert host.call("device_operation_status", query)["status"] == "waiting_readback"
    host.feed(_fast(11, 1))
    assert host.call("device_operation_status", query)["status"] == "applied"
    rf = dict(TARGET, rx_frequency_mhz=19968, tx_frequency_mhz=28192, rx_polarization=2, tx_polarization=3)
    for bad in (dict(rx_frequency_mhz=19968.5), dict(tx_frequency_mhz=0), dict(tx_polarization=1)):
        with pytest.raises(ValueError, match="out_of_range|invalid_request"):
            host.call("rf_configure", {**rf, **bad})
    next_result = host.call("rf_configure", rf)
    assert next_result["active"] and next_result["operation_id"] != query["operation_id"]
    with pytest.raises(ValueError, match="unknown_operation"):
        host.call("device_operation_status", query)
    host.runtime.refresh_presence(time.monotonic() + 100)
    host.bundle.rf().controller._timeout.timeout.emit()
    timeout = host.call("device_operation_status", dict(KEY, operation_id=next_result["operation_id"]))
    assert not timeout["active"] and timeout["status"] == "response_timeout"


@pytest.mark.parametrize("recording", [True, False])
def test_mount_restart_retains_owner(host, recording, tmp_path):
    if recording:
        from satellite_debug_tool.tests.test_customer_capture_epoch import _ack
        host.call("recording_start", dict(TARGET, path=str(tmp_path / "mount_restart_retains_owner.sdb")))
        _ack(host, host.bundle.live._capture_pending_id)
    host.feed(_fast(600000, 0), _mount(600000))
    result = host.call("maintenance_set_mount", dict(TARGET, yaw_deg=12., pitch_deg=0., roll_deg=0.))
    query = dict(KEY, operation_id=result["operation_id"])
    gate = host.runtime.operation_gate
    assert gate.state == RuntimeOperationGateState.MUTATING
    host.feed(ServiceControlResponse(1, result["request_id"], ServiceControlOp.SET_DEVICE_MOUNT,
                                     0, 1 << 7, 0, 0, 0, 0, 0, False))
    assert gate.state == RuntimeOperationGateState.MUTATING
    host.feed(_mount(600001, 12., True))
    assert host.sent[-1] == build_device_reboot()
    assert host.call("device_operation_status", query)["status"] == "waiting_restart"
    host.runtime.refresh_presence(time.monotonic() + 100)
    assert gate.state == RuntimeOperationGateState.VERIFYING_RETURN
    epoch = host.runtime.core.product_store.telemetry_epoch
    tick = (time.time_ns(), time.monotonic_ns())
    for timestamp in (1000, 1100, 1200):
        host.feed(_fast(timestamp, 0), received=tick)
    assert host.runtime.core.product_store.telemetry_epoch == epoch + 1
    assert gate.state == RuntimeOperationGateState.VERIFYING_RETURN
    host.feed(host.meta, _identity(1250), _nav(1250), _mount(1250, 12.))
    assert host.call("device_operation_status", query)["status"] == "applied"
    assert gate.state == RuntimeOperationGateState.IDLE


@pytest.mark.parametrize("recording", [True, False])
def test_modem_receipt(host, recording, tmp_path):
    if recording:
        from satellite_debug_tool.tests.test_customer_capture_epoch import _ack
        host.call("recording_start", dict(TARGET, path=str(tmp_path / "modem_receipt.sdb")))
        _ack(host, host.bundle.live._capture_pending_id)
    name = MODEM_POWER_CAPABILITY.encode()
    host.wire(build_frame(CmdType.PROFILE_SEMANTICS, bytes([1, 0, 0, 1, len(name)]) + name + b"\x01"))
    assert host.call("modem_status", KEY)["available"]
    assert host.call("modem_power", dict(TARGET, action="reset"))["status"] == "sent"
    action, request = struct.unpack_from("<BI", host.sent[-1], 7)
    assert action == ModemPowerAction.RESET.value
    for stage, level, status in [("LOW", 0, "reset_low"), ("DONE", 1, "reset_complete")]:
        host.wire(build_frame(CmdType.COMMAND_RESPONSE, bytes([0]) +
                  f"MODEM_POWER={request:08X},{action},{stage},{level}".encode()))
        assert host.call("modem_status", KEY)["status"] == status


def test_recording_actual_path_and_offline_stop(host, tmp_path):
    with pytest.raises(ValueError, match="invalid_recording_path"):
        host.call("recording_start", dict(TARGET, path="relative.sdb"))
    path = tmp_path / "existing.sdb"
    path.write_bytes(b"kept")
    started = host.call("recording_start", dict(TARGET, path=str(path)))
    assert started["state"] == "active" and started["path"] != str(path)
    assert host.bundle.live.is_recording()
    host.runtime.refresh_presence(time.monotonic() + 100)
    assert host.call("recording_status", KEY)["capture_stage"] == "waiting_device"
    with pytest.raises(ValueError, match="device_identity_unavailable"):
        host.call("recording_stop", dict(TARGET, serial_number="unrelated"))
    stopped = host.call("recording_stop", TARGET)
    assert stopped["path"] == started["path"]
    assert stopped["state"] == "idle" and stopped["stop_result"] == "closed"
    assert path.read_bytes() == b"kept"


def test_weak_scan_needs_matching_readback(host):
    command = host.call("maintenance_set_weak_scan", dict(TARGET, enabled=True))
    query = dict(KEY, operation_id=command["operation_id"])
    rid = command["request_id"]
    tick = (time.time_ns(), time.monotonic_ns())
    host.feed(ServiceControlResponse(1, rid, ServiceControlOp.SET_WEAK_SCAN, 0, 0, 0, 0, 0, 0, 0, False),
              ServiceWeakScan(1, 11, rid ^ 1, 1, True, 0, 100, 100), received=tick)
    assert host.call("device_operation_status", query)["status"] == "waiting_readback"
    host.feed(ServiceWeakScan(1, 12, rid, 1, True, 0, 100, 200), received=tick)
    assert host.call("device_operation_status", query)["status"] == "applied"
    assert host.call("maintenance_status", KEY)["weak_scan"]["effective_ms"] == 200


def test_recording_stop_during_negotiation_waits_for_restore(host, tmp_path, qapplication_session):
    def ack():
        rid = host.bundle.live._capture_pending_id
        host.feed(ServiceControlResponse(1, rid, ServiceControlOp.SET_CAPTURE_PROFILE, 0, 64,
                                         0, 0, 0, 0, 0, False))

    start = host.call("recording_start", dict(TARGET, path=str(tmp_path / "early.sdb")))
    assert start["capture_stage"] == "negotiating_full"
    assert host.call("recording_stop", TARGET)["state"] == "stopping"
    ack()
    qapplication_session.processEvents()
    assert host.call("recording_status", KEY)["state"] == "restoring"
    ack()
    status = host.call("recording_status", KEY)
    assert status["state"] == "idle" and status["stop_result"] == "closed"
    assert host.runtime.operation_gate.state == RuntimeOperationGateState.IDLE


def test_array_pa_and_beam_interlocks(host):
    mask = (SERVICE_CAPABILITY_BEAM_POINTING | SERVICE_CAPABILITY_TX_PA | SERVICE_CAPABILITY_RF_CONTROLS
            | SERVICE_CAPABILITY_TX_ARRAY_SWITCH | SERVICE_CAPABILITY_MANUAL_RX_BEAM | 0xff)
    report = ServiceBeamPointing(1, 100, BeamWrite(32, 10., 0.), BeamWrite(33, 12.5, 2.),
                                 0, False, 70, 0, 0, 0)
    host.feed(ServiceCapabilities(1, 11, mask, 17700., 21200., 27500., 31000., 0x0c, 7, 3),
              _fast(11, 1), ServiceRfActuation(11, 3, 1, 0, 0, 0), report)
    with pytest.raises(ValueError, match="state_not_allowed"):
        host.call("rf_set_pa", dict(TARGET, enabled=True))
    with pytest.raises(ValueError, match="out_of_range"):
        host.call("rf_set_beam", dict(TARGET, role="rx", theta_deg=-1., phi_deg=30.))
    result = host.call("rf_set_array", dict(TARGET, role="tx", enabled=True))
    rid = result["request_id"]
    op = ServiceControlOp.SET_ARRAY_ENABLED
    host.feed(ServiceControlResponse(1, rid, op, 0, 0, 0, 0, 0, 0, 0, False), ServiceRfActuation(12, 3, 3, rid, op, 0))
    result = host.call("rf_set_pa", dict(TARGET, enabled=True))
    rid = result["request_id"]
    assert host.sent[-1] == build_service_set_tx_pa(rid, True)
    query = dict(KEY, operation_id=result["operation_id"])
    host.feed(ServiceControlResponse(1, rid, ServiceControlOp.SET_TX_PA, 0, 0, 0, 0, 0, 0, 0, False))
    assert host.call("device_operation_status", query)["status"] == "waiting_readback"
    host.feed(replace(report, timestamp=110, pa_enabled=True, pa_info_ms=108, pa_request_id=rid, pa_done_ms=104))
    assert host.call("device_operation_status", query)["status"] == "applied"
    assert host.call("rf_status", KEY)["pointing"]["value"]["pa_enabled"]
    beam = host.call("rf_set_beam", dict(TARGET, role="rx", theta_deg=10., phi_deg=45.))
    assert host.sent[-1] == build_service_set_manual_beam(beam["request_id"], 0, 10., 45.)
    host.bundle.rf().controller._timeout.timeout.emit()


@pytest.mark.parametrize("host", ["ufd45"], indirect=True)
def test_geo_requires_valid_receiver_and_target_readback(host):
    args = dict(TARGET, sat_lon_deg=125., rx_rf_khz=11405500, rx_lo_mhz=9750, rx_polar=2,
                receiver_mode="dvb", symbol_rate_sps=19500000, search_khz=0, roll_percent=0, tx_rf_khz=0,
                tx_lo_mhz=0, tx_modem=0)
    with pytest.raises(ValueError, match="out_of_range"):
        host.call("rf_set_geo", dict(args, rx_lo_mhz=11000))
    result = host.call("rf_set_geo", args)
    rid = result["request_id"]
    op = ServiceControlOp.APPLY_MANUAL_GEO
    config = ManualGeoConfig(125., 11405500, 9750, 2, ManualGeoMode.DVB, 19500000)
    host.feed(ServiceControlResponse(1, rid, op, 0, 0, 0, 0, 0, 0, 0, False),
              ServiceManualGeoStatus(1, 11, rid, config, 20, True, False, False, False))
    query = dict(KEY, operation_id=result["operation_id"])
    assert host.call("device_operation_status", query)["status"] == "applied"
    assert host.call("rf_status", KEY)["manual_geo"]["request_id"] == rid
