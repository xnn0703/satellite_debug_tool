"""Customer attachment binding and dynamic capability isolation tests."""

from __future__ import annotations

import struct
import time
from dataclasses import replace

import pytest

from satellite_debug_tool.core.comm import EndpointDatagram, UdpEndpointBroker
from satellite_debug_tool.core.config import Settings
from satellite_debug_tool.core.customer.device_directory import CustomerDeviceDirectory
from satellite_debug_tool.core.customer.session_binding import (
    CustomerEndpointSessionBinding,
)
from satellite_debug_tool.core.external_power_monitor import ExternalPowerSample
from satellite_debug_tool.core.production.power_supply import PowerIdentity
from satellite_debug_tool.core.product import CustomerCaptureStage, CustomerRecordingState
from satellite_debug_tool.core.protocol import (
    CmdType, DataReport, ManualGeoConfig, ManualGeoMode, OrbitOperation,
    SERVICE_CAPABILITY_MANUAL_GEO, SERVICE_FEATURE_MANUAL_GEO,
    ServiceCapabilities, ServiceControlOp, ServiceFastState, ServiceIdentity,
    ServiceManualGeoStatus, build_frame, build_service_apply_manual_geo, build_service_set_capture_profile,
)
from satellite_debug_tool.core.session import (
    EndpointSessionDirectory,
    ProductControlController,
    ProductControlStatus,
    SessionOperationClass,
)
from satellite_debug_tool.io.data_importer import DataImporter
from satellite_debug_tool.ui.customer_session_bundle import (
    CustomerEndpointSessionBundleFactory,
)
from satellite_debug_tool.ui.customer_overview_view import CustomerOverviewView
from satellite_debug_tool.ui.live_view import LiveView


ENDPOINT = ("192.168.1.13", 4004)


def _meta(serial_number: str, *, model: str = "afd01c", firmware: str = "0.0.130") -> bytes:
    payload = bytes([2])
    for value in (firmware, model, serial_number):
        encoded = value.encode("utf-8")
        payload += bytes([len(encoded)]) + encoded
    return build_frame(CmdType.META_INFO, payload)


def _make(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    settings.set(
        "customer.devices",
        [{"ip": ENDPOINT[0], "port": ENDPOINT[1]}],
    )
    settings.set(
        "customer.active_endpoint",
        {"ip": ENDPOINT[0], "port": ENDPOINT[1]},
    )
    settings.save()
    broker = UdpEndpointBroker(local_port=0)
    monkeypatch.setattr(broker, "start_broker", lambda: True)
    sent = []
    monkeypatch.setattr(
        broker,
        "send_to",
        lambda endpoint, frame: sent.append((endpoint, bytes(frame))) or True,
    )
    sessions = EndpointSessionDirectory(broker)
    devices = CustomerDeviceDirectory(settings, sessions)
    binding = CustomerEndpointSessionBinding(devices, ENDPOINT)
    return broker, sessions, devices, binding, sent


def test_detached_binding_sends_zero_and_attach_projects_presence(
    tmp_path, monkeypatch, qapplication_session
) -> None:
    broker, sessions, devices, binding, sent = _make(tmp_path, monkeypatch)
    frame = build_frame(CmdType.CONTROL, b"\x00")

    assert not binding.attached
    assert not binding.command_sender.send(
        frame,
        operation=SessionOperationClass.READ_ONLY_QUERY,
    )
    assert sent == []
    assert binding.attach()
    assert binding.connection_phase.value == "waiting"

    runtime = sessions.runtime(ENDPOINT)
    runtime.feed_datagram(
        EndpointDatagram(
            endpoint=ENDPOINT,
            data=_meta("SN-A"),
            wall_time_ns=1,
            monotonic_ns=1_000_000_000,
        )
    )
    assert binding.device_online
    assert binding.connection_phase.value == "online"

    gateway = binding.new_operation_gateway()
    owner = object()
    assert gateway.try_acquire_operation(
        owner,
        purpose="test mutation",
        allowed_operations={SessionOperationClass.MUTATING},
    )
    assert gateway.send(frame, operation=SessionOperationClass.MUTATING)
    assert sent[-1] == (ENDPOINT, frame)
    assert gateway.release_operation(owner)
    assert binding.detach()
    assert not binding.attached
    devices.shutdown()
    broker.stop_broker()


@pytest.mark.parametrize("outcome", ("readback", "timeout", "offline", "late_readback", "reconnected"))
def test_managed_customer_stop_waits_for_inflight_ufd45_rf(
    tmp_path, monkeypatch, qapplication_session, outcome
) -> None:
    broker, sessions, devices, binding, sent = _make(tmp_path, monkeypatch)
    runtime = sessions.runtime(ENDPOINT)
    settings = Settings()
    live = LiveView(settings, customer_binding=binding, defer_presentation=True)
    overview = CustomerOverviewView(live, settings, enable_3d=False)
    controller = ProductControlController(
        runtime.core, parent=live, operation_gateway=binding.new_operation_gateway()
    )
    statuses = []
    controller.status_changed.connect(lambda status, _details: statuses.append(status))
    target = tmp_path / "ufd45.sdb"
    monkeypatch.setattr(
        "satellite_debug_tool.ui.live_view.QFileDialog.getSaveFileName",
        lambda *args, **kwargs: (str(target), ""),
    )
    cursor = time.monotonic_ns()

    def feed(frame: bytes, *records: object) -> None:
        nonlocal cursor
        cursor += 1_000_000
        datagram = EndpointDatagram(ENDPOINT, frame, cursor, cursor)
        if records:
            runtime.feed_decoded_datagram(datagram, records)
        else:
            runtime.feed_datagram(datagram)

    def ack(request_id: int, operation: ServiceControlOp, mask: int = 0) -> bytes:
        payload = struct.pack("<BIBBIBffBBB", 1, request_id, operation, 0, mask, 0, 0.0, 0.0, 0, 0, 0)
        return build_frame(CmdType.SERVICE_CONTROL_RESPONSE, payload)

    def capture_requests() -> list[bytes]:
        return [
            frame for _endpoint, frame in sent
            if frame[3] == CmdType.SERVICE_CONTROL_REQUEST and frame[11] == ServiceControlOp.SET_CAPTURE_PROFILE
        ]

    def geo_report(timestamp: int, request_id: int, config: ManualGeoConfig) -> bytes:
        payload = struct.pack(
            "<BIIBfIIIHBBBHIHB", 1, timestamp, request_id, 0x0F,
            config.sat_lon_deg, config.rx_rf_khz, config.rx_lo_mhz,
            config.symbol_rate_sps, config.search_khz, config.rx_polar,
            config.receiver_mode, config.roll_percent, 20,
            config.tx_rf_khz, config.tx_lo_mhz, config.tx_modem,
        )
        return build_frame(CmdType.SERVICE_MANUAL_GEO_STATUS, payload)

    identity = ServiceIdentity(1, 1, 0x17, "UFD45", "SN-UFD45", "0.0.130", "", 11)
    capabilities = ServiceCapabilities(
        1, 1, SERVICE_CAPABILITY_MANUAL_GEO, 0, 0, 0, 0, 0,
        SERVICE_FEATURE_MANUAL_GEO, 3,
    )
    original = ManualGeoConfig(134, 11404500, 9750, 0, ManualGeoMode.DVB, 19000000, 0, 0)
    status = ServiceManualGeoStatus(1, 2, 17, replace(original, sat_lon_deg=133.5), 20, True, True, True, True)
    try:
        assert binding.attach()
        feed(_meta("SN-UFD45", model="ufd45"))
        feed(
            build_frame(CmdType.COMMAND_RESPONSE, b"\x00product setup"),
            identity,
            capabilities,
            ServiceFastState(1, 1, 1, 0, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0),
            status,
        )
        live.toggle_customer_recording()
        prepare_id = live._capture_pending_id
        assert prepare_id is not None
        assert capture_requests() == [build_service_set_capture_profile(prepare_id, True)]
        assert live._customer_capture_stage is CustomerCaptureStage.NEGOTIATING_FULL
        assert not controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
        feed(ack(prepare_id, ServiceControlOp.SET_CAPTURE_PROFILE, 1 << 6))
        assert live._customer_capture_stage is CustomerCaptureStage.FULL
        assert live.customer_recording_state() is CustomerRecordingState.ACTIVE
        assert controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
        assert not controller.transaction_available_for(ServiceControlOp.SET_ARRAY_ENABLED)
        profile_request_count = 1

        if outcome == "reconnected":
            runtime.refresh_presence(now_monotonic=cursor / 1_000_000_000 + 10.0)
            assert live._customer_capture_stage is CustomerCaptureStage.WAITING_DEVICE
            feed(_meta("SN-UFD45", model="ufd45"))
            assert live._customer_capture_stage is CustomerCaptureStage.WAITING_DEVICE
            assert not controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
            assert len(capture_requests()) == profile_request_count
            feed(
                build_frame(CmdType.COMMAND_RESPONSE, b"\x00fresh product capabilities"),
                replace(identity, timestamp=2),
                replace(capabilities, timestamp=2),
            )
            assert live._customer_capture_stage is CustomerCaptureStage.NEGOTIATING_FULL
            assert not controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
            renewed_profile_id = live._capture_pending_id
            assert renewed_profile_id != prepare_id
            profile_request_count += 1
            assert len(capture_requests()) == profile_request_count
            assert capture_requests()[-1] == build_service_set_capture_profile(renewed_profile_id, True)
            feed(ack(renewed_profile_id, ServiceControlOp.SET_CAPTURE_PROFILE, 1 << 6))
            assert live._customer_capture_stage is CustomerCaptureStage.FULL
            assert controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)

        if outcome == "readback":
            assert controller.request_manual_geo(original)
            first_request_id = controller.pending.request_id
            first_datagram = geo_report(3, first_request_id, original)
            feed(ack(first_request_id, ServiceControlOp.APPLY_MANUAL_GEO))
            feed(first_datagram)
            assert controller.pending is None
            assert runtime.recorder_count == 1

        updated = replace(original, sat_lon_deg=135)
        assert controller.request_manual_geo(updated)
        request_id = controller.pending.request_id
        if outcome == "late_readback":
            feed(ack(request_id, ServiceControlOp.APPLY_MANUAL_GEO))
            assert controller.pending is not None
        live.toggle_customer_recording()
        assert live.customer_recording_state() is CustomerRecordingState.STOPPING
        assert live.is_recording()
        assert runtime.recorder_count == 1
        assert not overview._record_btn.isEnabled()
        assert len(capture_requests()) == profile_request_count
        before_writes = len(sent)
        assert not controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
        assert not controller.request_manual_geo(original)
        assert len(sent) == before_writes

        final_datagram = geo_report(4, request_id, updated)
        if outcome in ("readback", "reconnected"):
            feed(ack(request_id, ServiceControlOp.APPLY_MANUAL_GEO))
            assert controller.pending is not None
            assert live.is_recording()
            feed(final_datagram)
        elif outcome == "timeout":
            controller._on_timeout()
        else:
            runtime.refresh_presence(now_monotonic=cursor / 1_000_000_000 + 10.0)
            assert not binding.device_online
            assert live.is_recording()
            assert controller.pending is None
            assert ProductControlStatus.SESSION_CHANGED in statuses
            if outcome == "late_readback":
                feed(final_datagram)
                assert ProductControlStatus.APPLIED not in statuses
        assert controller.pending is None
        assert live.is_recording()
        assert len(capture_requests()) == profile_request_count
        assert not controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
        qapplication_session.processEvents()
        assert not live.is_recording()
        assert runtime.recorder_count == 0
        if outcome in ("offline", "late_readback"):
            assert live.customer_recording_state() is CustomerRecordingState.IDLE
            assert len(capture_requests()) == profile_request_count
        else:
            assert live.customer_recording_state() is CustomerRecordingState.RESTORING
            restore_id = live._capture_pending_id
            assert restore_id is not None
            assert capture_requests()[-1] == build_service_set_capture_profile(restore_id, False)
            assert len(capture_requests()) == profile_request_count + 1
            assert not controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
            feed(ack(restore_id, ServiceControlOp.SET_CAPTURE_PROFILE, 1 << 6))
            assert live.customer_recording_state() is CustomerRecordingState.IDLE
        sdb = DataImporter.open_sdb(target)
        assert sdb.quality["complete"] is True
        if outcome == "readback":
            recorded_datagrams = [record.data for record in sdb.raw_records]
            assert recorded_datagrams.index(first_datagram) < recorded_datagrams.index(final_datagram)
            geo_requests = [
                record.data for record in sdb.control_records
                if record.data[3] == CmdType.SERVICE_CONTROL_REQUEST
                and record.data[11] == ServiceControlOp.APPLY_MANUAL_GEO
            ]
            assert geo_requests == [
                build_service_apply_manual_geo(first_request_id, original),
                build_service_apply_manual_geo(request_id, updated),
            ]
    finally:
        overview.close()
        if controller.pending is not None:
            controller._on_timeout()
        live._capture_profile_controller.reset()
        live._stop_recording(restore_customer_profile=False)
        live.shutdown()
        live.deleteLater()
        devices.shutdown()
        broker.stop_broker()


def test_customer_detach_keeps_production_transport_but_binding_is_disconnected(
    tmp_path, monkeypatch, qapplication_session
) -> None:
    broker, sessions, devices, binding, _sent = _make(tmp_path, monkeypatch)
    runtime = sessions.runtime(ENDPOINT)
    production_transport = runtime.acquire_transport("production-test")
    generation = runtime.core.generation

    assert binding.attach()
    assert runtime.core.generation == generation
    assert binding.detach()

    assert runtime.transport_active
    assert runtime.core.connected
    assert not binding.attached
    assert binding.connection_phase.value == "disconnected"
    assert production_transport.release()
    devices.shutdown()
    broker.stop_broker()


@pytest.mark.parametrize("already_online", [False, True])
def test_orbit_discovery_survives_online_attachment_and_device_restart(
    tmp_path, monkeypatch, qapplication_session, already_online
) -> None:
    broker, sessions, devices, binding, sent = _make(tmp_path, monkeypatch)
    runtime = sessions.runtime(ENDPOINT)
    shared_transport = runtime.acquire_transport("other-consumer")
    settings = Settings()
    live = LiveView(settings, customer_binding=binding, defer_presentation=True)
    overview = CustomerOverviewView(live, settings, enable_3d=False)
    started = time.monotonic()

    def feed(frame: bytes, elapsed: float) -> None:
        runtime.feed_datagram(
            EndpointDatagram(
                endpoint=ENDPOINT,
                data=frame,
                wall_time_ns=0,
                monotonic_ns=int((started + elapsed) * 1_000_000_000),
            )
        )

    def orbit_requests() -> list[int]:
        return [
            struct.unpack_from("<I", frame, 8)[0]
            for _endpoint, frame in sent
            if frame[3] == CmdType.ORBIT_REQUEST and frame[7] == OrbitOperation.CAPABILITIES
        ]

    def reply(request: int, elapsed: float) -> None:
        payload = struct.pack(
            "<BBBIIHIIHHf",
            1, OrbitOperation.CAPABILITIES, 0, request,
            7, 32, 8192, 86400, 5, 4096, 7.0,
        )
        feed(build_frame(CmdType.ORBIT_REPORT, payload), elapsed)

    try:
        if not already_online:
            assert binding.attach()
        feed(_meta("SN-ORBIT", model="ufd45", firmware="0.0.17_beta"), 0)
        if already_online:
            assert binding.attach()
        qapplication_session.processEvents()
        assert binding.device_online and overview._orbit_btn.isEnabled()
        assert not live.orbit_store().available
        (first_request,) = orbit_requests()
        reply(first_request, 0.1)
        assert live.orbit_store().available

        for i, uptime in enumerate((600000, 1000, 1100, 1200)):
            runtime.core.apply_records((DataReport(uptime, []),), received_monotonic=started + 0.2 + i * 0.1)
        qapplication_session.processEvents()
        assert binding.device_online and overview._orbit_btn.isEnabled()
        assert not live.orbit_store().available
        _, second_request = orbit_requests()
        assert second_request != first_request
        reply(second_request, 0.7)
        assert live.orbit_store().available
    finally:
        overview.close()
        live.deleteLater()
        devices.shutdown()
        shared_transport.release()
        broker.stop_broker()


def test_gnss_data_entry_requires_current_session_measurement(
    tmp_path, monkeypatch, qapplication_session
) -> None:
    broker, sessions, devices, binding, _sent = _make(tmp_path, monkeypatch)
    runtime = sessions.runtime(ENDPOINT)
    settings = Settings()
    live = LiveView(settings, customer_binding=binding, defer_presentation=True)
    overview = CustomerOverviewView(live, settings, enable_3d=False)
    started = time.monotonic()

    def feed(frame: bytes, elapsed: float) -> None:
        runtime.feed_datagram(EndpointDatagram(
            endpoint=ENDPOINT, data=frame, wall_time_ns=0,
            monotonic_ns=int((started + elapsed) * 1_000_000_000),
        ))
        overview.refresh()

    def trace(kind: int, payload: bytes) -> bytes:
        header = struct.pack("<4BIIQQI", 1, kind, 3, 1, 1, 1, 1_000_000, 1_000_000, 0)
        return build_frame(CmdType.INS_TRACE, header + payload)

    def product_identity(model: bytes, serial: bytes, firmware: bytes, protocol: int) -> bytes:
        payload = struct.pack("<BII", 1, 1000, 0x17)
        for value in (model, serial, firmware, b""):
            payload += bytes([len(value)]) + value
        return build_frame(CmdType.SERVICE_IDENTITY, payload + bytes([protocol]))

    ufd45 = _meta("SN-UFD45", model="ufd45", firmware="0.0.33_beta")
    product_ufd45 = product_identity(b"UFD45", b"SN-UFD45", b"0.0.33_beta", 11)
    product_afd01d = product_identity(b"AFD01D", b"SN-AFD01D", b"0.0.131_beta", 8)
    gnss_trace = trace(2, struct.pack("<dd12f4B", 31.0, 118.0, *([0.0] * 12), 1, 0, 0, 9))
    try:
        assert binding.attach()
        feed(ufd45, 0)
        assert binding.device_online
        assert overview._gnss_btn.isHidden()
        assert overview._gnss_data_btn.isHidden()
        live.ensure_presentation()
        assert not live._gnss_fusion_action.isVisible()

        feed(trace(1, bytes(36)), 0.1)
        assert overview._gnss_data_btn.isHidden()
        assert not live._gnss_fusion_action.isVisible()

        runtime.refresh_presence(started + 30.0)
        feed(_meta("SN-AFD01D", model="afd01d", firmware="0.0.131_beta"), 31.0)
        feed(product_afd01d, 31.05)
        feed(gnss_trace, 31.1)
        assert not overview._gnss_data_btn.isHidden()
        assert live._gnss_fusion_action.isVisible()
        overview._gnss_data_btn.click()
        window = live._gnss_fusion_window
        assert window is not None
        assert window._table.rowCount() == 1

        feed(product_ufd45, 31.2)
        assert binding.device_online
        assert overview._gnss_data_btn.isHidden()
        assert not live._gnss_fusion_action.isVisible()
        assert live._gnss_fusion_window is None

        feed(product_afd01d, 31.3)
        feed(gnss_trace, 31.4)
        assert not overview._gnss_data_btn.isHidden()
        runtime.refresh_presence(started + 60.0)
        assert overview._gnss_data_btn.isHidden()
        feed(gnss_trace, 61.0)
        assert not overview._gnss_data_btn.isHidden()
        runtime.refresh_presence(started + 90.0)
        feed(ufd45, 91.0)
        assert binding.device_online
        assert overview._gnss_data_btn.isHidden()
        assert not live._gnss_fusion_action.isVisible()
        assert live._gnss_fusion_window is None
    finally:
        overview.close()
        live.deleteLater()
        devices.shutdown()
        broker.stop_broker()


def test_delete_then_readd_same_endpoint_replaces_bundle_runtime_and_core(
    tmp_path, monkeypatch, qapplication_session
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    settings.set(
        "customer.devices",
        [{"ip": ENDPOINT[0], "port": ENDPOINT[1]}],
    )
    settings.set(
        "customer.active_endpoint",
        {"ip": ENDPOINT[0], "port": ENDPOINT[1]},
    )
    settings.save()
    broker = UdpEndpointBroker(local_port=0)
    monkeypatch.setattr(broker, "start_broker", lambda: True)
    monkeypatch.setattr(broker, "send_to", lambda *_args: True)
    sessions = EndpointSessionDirectory(broker)
    factory = CustomerEndpointSessionBundleFactory(
        settings=settings,
        session_directory=sessions,
    )
    devices = CustomerDeviceDirectory(
        settings,
        sessions,
        supplemental_facts_provider=factory,
    )
    factory.bind_device_directory(devices)

    first = factory.bundle(ENDPOINT)
    first_runtime = first.binding.runtime
    first_core = first.binding.core

    devices.delete(ENDPOINT)
    qapplication_session.processEvents()
    assert first.binding.closed
    assert factory.existing_bundle(ENDPOINT) is None
    assert sessions.runtime(ENDPOINT) is None

    devices.add(ENDPOINT)
    second = factory.bundle(ENDPOINT)
    assert second is not first
    assert second.binding.runtime is sessions.runtime(ENDPOINT)
    assert second.binding.runtime is not first_runtime
    assert second.binding.core is not first_core

    assert devices.attach(ENDPOINT)
    frame = build_frame(CmdType.CONTROL, b"\x00")
    assert not first.binding.command_sender.send(
        frame,
        operation=SessionOperationClass.READ_ONLY_QUERY,
    )
    assert second.binding.command_sender.send(
        frame,
        operation=SessionOperationClass.READ_ONLY_QUERY,
    )

    assert devices.detach(ENDPOINT)
    factory.shutdown_all()
    devices.shutdown()
    broker.stop_broker()


def _power_sample(*, monotonic_ns: int, output_enabled: bool) -> ExternalPowerSample:
    return ExternalPowerSample(
        host_timestamp_ns=1_800_000_000_000_000_000 + monotonic_ns,
        monotonic_ns=monotonic_ns,
        connection_generation=1,
        identity=PowerIdentity("GW-INSTEK", "PSW 80-27", "PSW1234", "1.70", "raw"),
        voltage_v=24.02,
        current_a=4.42,
        power_w=106.16,
        output_enabled=output_enabled,
        operation_condition=1,
        questionable_condition=0,
        protection_tripped=False,
    )


def _bound_composition(tmp_path, monkeypatch, status_messages):
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    settings.set(
        "customer.devices",
        [{"ip": ENDPOINT[0], "port": ENDPOINT[1]}],
    )
    settings.set(
        "customer.active_endpoint",
        {"ip": ENDPOINT[0], "port": ENDPOINT[1]},
    )
    settings.save()
    broker = UdpEndpointBroker(local_port=0)
    monkeypatch.setattr(broker, "start_broker", lambda: True)
    monkeypatch.setattr(broker, "send_to", lambda *_args: True)
    sessions = EndpointSessionDirectory(broker)
    factory = CustomerEndpointSessionBundleFactory(
        settings=settings,
        session_directory=sessions,
        status_sink=lambda message, timeout: status_messages.append((message, timeout)),
    )
    devices = CustomerDeviceDirectory(
        settings,
        sessions,
        supplemental_facts_provider=factory,
    )
    factory.bind_device_directory(devices)
    return broker, sessions, devices, factory


def test_power_output_enabled_alone_keeps_customer_detach_available(
    tmp_path, monkeypatch, qapplication_session
) -> None:
    """电源输出开启是稳态事实，不构成进行中端点操作；断开连接必须可用。"""

    status_messages = []
    broker, sessions, devices, factory = _bound_composition(
        tmp_path, monkeypatch, status_messages
    )
    bundle = factory.bundle(ENDPOINT)
    assert devices.attach(ENDPOINT)
    runtime = sessions.runtime(ENDPOINT)
    assert runtime is not None
    runtime.feed_datagram(
        EndpointDatagram(
            endpoint=ENDPOINT,
            data=_meta("SN-POWER"),
            wall_time_ns=1,
            monotonic_ns=1_000_000_000,
        )
    )
    store = bundle._external_power_store
    assert store is not None
    store.apply_sample(
        _power_sample(monotonic_ns=1_000_000_000, output_enabled=True)
    )

    facts = factory.facts(ENDPOINT, runtime)
    assert facts.operation_busy is False

    assert bundle.binding.detach() is True
    assert not bundle.binding.attached
    assert factory.facts(ENDPOINT, runtime).business_state == ""

    bundle.live.shutdown()
    assert factory.shutdown_all()
    devices.shutdown()
    sessions.shutdown()
    broker.stop_broker()


def test_detach_refusal_reason_reaches_status_sink(
    tmp_path, monkeypatch, qapplication_session
) -> None:
    """目录层拒绝断开时，拒绝原因必须到达状态提示通道。"""

    status_messages = []
    broker, sessions, devices, factory = _bound_composition(
        tmp_path, monkeypatch, status_messages
    )
    bundle = factory.bundle(ENDPOINT)
    assert devices.attach(ENDPOINT)
    runtime = sessions.runtime(ENDPOINT)
    assert runtime is not None
    runtime.feed_datagram(
        EndpointDatagram(
            endpoint=ENDPOINT,
            data=_meta("SN-BUSY"),
            wall_time_ns=1,
            monotonic_ns=1_000_000_000,
        )
    )
    lease = devices.attachment(ENDPOINT)
    gate_owner = object()
    assert runtime.acquire_operation(
        lease.capability,
        gate_owner,
        purpose="rf",
        allowed_operations={SessionOperationClass.MUTATING},
    )

    assert bundle.binding.detach() is False
    assert bundle.binding.attached
    assert status_messages
    reason_message = status_messages[-1][0]
    assert "断开" in reason_message or "disconnect" in reason_message.lower()

    assert runtime.release_operation(gate_owner)
    bundle.live.shutdown()
    assert factory.shutdown_all()
    devices.shutdown()
    sessions.shutdown()
    broker.stop_broker()
