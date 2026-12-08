"""0x36 protocol, current-device topology and source-time regression tests."""

from __future__ import annotations

import struct
import time

import numpy as np
import pytest

from satellite_debug_tool.core.product import Availability, ProductServiceStore
from satellite_debug_tool.core.playback import build_customer_playback
from satellite_debug_tool.core.protocol import (
    CmdType,
    CodecError,
    MonitorFanMetric,
    MonitorFanStatus,
    MonitorTemperatureSource,
    ServiceDeviceMonitor,
    ServiceIdentity,
    build_frame,
    decode_service_device_monitor,
)
from satellite_debug_tool.core.session import DeviceSessionCore
from satellite_debug_tool.io.data_recorder import DataRecorder, SDB_VERSION_V3


def _payload(timestamp, temperatures=(), fans=(), *, schema=1):
    return (
        struct.pack("<BIBB", schema, timestamp, len(temperatures), len(fans))
        + b"".join(struct.pack("<BBBIf", *item) for item in temperatures)
        + b"".join(struct.pack("<BBBBII", *item) for item in fans)
    )


def _identity(model, timestamp=0, serial=None):
    return ServiceIdentity(1, timestamp, 0x17, model, serial or f"{model}-202612N001", "0.0.132", "", 11 if model == "UFD45" else 8)


def _identity_frame(identity):
    payload = struct.pack("<BII", identity.schema, identity.timestamp, identity.valid_mask)
    for text in (identity.model, identity.serial_number, identity.main_firmware, identity.boot_firmware):
        encoded = text.encode("ascii")
        payload += bytes([len(encoded)]) + encoded
    return build_frame(CmdType.SERVICE_IDENTITY, payload + bytes([identity.protocol_version]))


@pytest.mark.parametrize("data", [
    _payload(500, schema=2),
    _payload(500, [(5, 2, 1, 500, 0.0)])[:-1],
    _payload(500, [(5, 2, 1, 500, 0.0)] * 2),
    _payload(500, [(5, 2, 1, 501, 0.0)]),
    _payload(500, [(5, 2, 1, 500, float("nan"))]),
    _payload(500, [(4, 4, 1, 500, 0.0)]),
    _payload(500, [(1, 2, 0, 0, 0.0)]),
    _payload(500, [(8, 2, 0, 0, 0.0)]),
    _payload(500, fans=[(1, 2, 6, 0, 0, 0)] * 2),
    _payload(500, fans=[(1, 2, 1, 1, 500, 10001)]),
    _payload(500, fans=[(1, 2, 5, 1, 500, 10000)]),
    _payload(500, fans=[(1, 1, 5, 0, 0, 0)]),
    _payload(500, fans=[(1, 1, 1, 2, 500, 1200)]),
])
def test_monitor_decoder_rejects_malformed_or_contradictory_evidence(data):
    with pytest.raises(CodecError, match="SERVICE_DEVICE_MONITOR"):
        decode_service_device_monitor(data)


def test_ufd45_wire_projection_retains_true_zero_and_independent_source_age():
    core = DeviceSessionCore(endpoint=("192.168.1.20", 4004))
    core.apply_records((_identity("UFD45"),), received_monotonic=9.0)
    store = core.product_store
    waiting = core.product_snapshot_resolver.snapshot(now_monotonic=9.0).device_monitoring
    assert waiting.waiting and not waiting.temperatures

    data = _payload(2000, [
        (4, 4, 0, 0, 0.0), (5, 2, 1, 1800, 0.0), (6, 2, 1, 2000, -3.5), (7, 3, 0, 0, 0.0),
    ], [(2, 2, 1, 1, 2000, 10000), (1, 2, 1, 1, 2000, 0)])
    assert len(core.feed_bytes(build_frame(0x36, data), received_monotonic=10.0)) == 1
    monitor = store.snapshot(now_monotonic=10.0).device_monitoring
    assert not monitor.waiting
    assert [temp.key for temp in monitor.temperatures] == ["acu", "lnb", "buc", "array"]
    assert monitor.temperatures[0].source is MonitorTemperatureSource.SOURCE_PENDING
    assert monitor.temperatures[3].source is MonitorTemperatureSource.PROTOCOL_PENDING
    assert [temp.health.temperature_c.value for temp in monitor.temperatures[1:3]] == [0.0, -3.5]
    assert [(fan.index, fan.metric, fan.value.value) for fan in monitor.fans] == [
        (1, MonitorFanMetric.PWM, 0.0), (2, MonitorFanMetric.PWM, 100.0),
    ]

    # Like a real slow publisher, repeat one old temperature while the other changes.
    data_next = _payload(5000, [(5, 2, 1, 1800, 0.0), (6, 2, 1, 5000, -4.0)], [
        (1, 2, 5, 0, 0, 0), (2, 2, 6, 0, 0, 0),
    ])
    assert store.feed(decode_service_device_monitor(data_next), received_monotonic=14.0)
    assert not store.feed(decode_service_device_monitor(data_next), received_monotonic=15.0)
    assert not store.feed(decode_service_device_monitor(data), received_monotonic=15.0)
    monitor = store.snapshot(now_monotonic=15.0).device_monitoring
    first, second = (temp.health.temperature_c for temp in monitor.temperatures)
    assert first.availability is Availability.STALE
    assert second.availability is Availability.VALID
    assert [fan.status for fan in monitor.fans] == [MonitorFanStatus.DEFAULT_OUTPUT, MonitorFanStatus.OUTPUT_ERROR]
    times, values = store.component_temperature_history("lnb")
    assert times.tolist() == [1.8]
    assert values.tolist() == [0.0]

    continued = _payload(6000, [(5, 2, 0, 0, 0.0), (6, 2, 1, 6000, -5.0)], [])
    assert store.feed(decode_service_device_monitor(continued), received_monotonic=15.1)
    latest = store.snapshot(now_monotonic=15.1).device_monitoring
    assert latest.temperatures[0].health.temperature_c.availability is Availability.STALE
    assert np.isnan(store.component_temperature_history("lnb")[1][-1])
    assert store.snapshot(now_monotonic=19.0).device_monitoring.temperatures[1].health.temperature_c.availability is Availability.STALE


def test_afd01_legacy_temperatures_and_independent_fg_do_not_cross_epochs():
    core = DeviceSessionCore(endpoint=("192.168.1.21", 4004))
    store = core.product_store
    core.apply_records((_identity("AFD01B2"),), received_monotonic=10.0)
    assert [temp.key for temp in store.snapshot().device_monitoring.temperatures] == [
        "converter", "tx_array", "rx_array",
    ]
    item = struct.pack("<BBffI", 0x0F, 1, 0.0, 12.1, 0x24)
    core.feed_bytes(build_frame(CmdType.SERVICE_COMPONENT_HEALTH, struct.pack("<BI", 1, 8000) + item * 3), received_monotonic=10.0)
    declaration = [(key, 1, 0, 0, 0.0) for key in (1, 2, 3)]
    initial = _payload(8000, declaration, [(1, 1, 1, 1, 7990, 2640), (2, 1, 4, 0, 0, 0)])
    core.feed_bytes(build_frame(CmdType.SERVICE_DEVICE_MONITOR, initial), received_monotonic=10.0)
    view = store.snapshot(now_monotonic=10.2).device_monitoring
    assert view.temperatures[0].health.temperature_c.value == 0.0
    assert [fan.value.value for fan in view.fans] == [2640.0, None]
    assert [fan.status for fan in view.fans] == [MonitorFanStatus.READY, MonitorFanStatus.FAULT]
    assert store.component_temperature_history("converter")[1].tolist() == [0.0]
    core.feed_bytes(build_frame(CmdType.SERVICE_COMPONENT_HEALTH, struct.pack("<BI", 1, 8000) + item * 3), received_monotonic=12.0)
    assert store.component_temperature_history("converter")[1].tolist() == [0.0]
    assert store.snapshot(now_monotonic=13.1).converter.temperature_c.availability is Availability.STALE

    # Three progressing reports confirm a new telemetry epoch through the real session.
    prior_epoch = store.telemetry_epoch
    for idx, tick in enumerate((200, 1200, 2200)):
        new = _payload(tick, declaration, [(1, 1, 2, 0, 0, 0), (2, 1, 2, 0, 0, 0)])
        core.feed_bytes(build_frame(0x36, new), received_monotonic=12.0 + idx)
    assert store.telemetry_epoch == prior_epoch + 1
    assert not store.component_temperature_history("converter")[1].size
    assert [fan.status for fan in store.snapshot(now_monotonic=14.0).device_monitoring.fans] == [MonitorFanStatus.WARMING] * 2

    store.feed(_identity("UFD45", serial="UFD45-202612N007"), received_monotonic=15.0)
    view = store.snapshot(now_monotonic=15.0).device_monitoring
    assert view.waiting and not view.fans and not view.temperatures


def test_monitor_sample_timestamp_accepts_u32_wrap_and_boot_zero():
    store = ProductServiceStore()
    store.feed(_identity("UFD45"), received_monotonic=0.0)
    prior = _payload(0xFFFFFFFC, [(5, 2, 1, 0xFFFFFFF0, 22.0)])
    after = _payload(100, [(5, 2, 1, 0, 23.0)])
    store.feed(decode_service_device_monitor(prior), received_monotonic=1.0)
    store.feed(decode_service_device_monitor(after), received_monotonic=1.104)
    times, values = store.component_temperature_history("lnb")
    assert times[1] - times[0] == pytest.approx(0.016)
    assert values.tolist() == [22.0, 23.0]
    store.clear_history()
    repeated_sample = _payload(200, [(5, 2, 1, 0, 23.0)])
    assert store.feed(decode_service_device_monitor(repeated_sample), received_monotonic=1.204)
    assert not store.component_temperature_history("lnb")[1].size


def test_firmware_monitor_vectors_survive_sdb_raw_recording(tmp_path):
    # These vectors are output by the firmware's debug_device_monitor_encode().
    ufd45 = bytes.fromhex(
        "01b0040000040204040000000000000000000502010000000000000000060201e8030000000048c1"
        "070300000000000000000001020101b00400000000000002020101b004000000000000"
    )
    afd01b2 = bytes.fromhex(
        "01b00400000302010100000000000000000002010000000000000000000301000000000000000000"
        "01010201e8030000000a0000020104000000000000000000"
    )
    path = tmp_path / "monitor.sdb"
    recorder = DataRecorder(path, format_version=SDB_VERSION_V3)
    assert recorder.start()
    for index, payload in enumerate((ufd45, afd01b2)):
        assert recorder.write_frame(build_frame(0x36, payload), host_timestamp_ns=10_000_000_000 + index)
    assert recorder.stop()

    result = build_customer_playback(path)
    try:
        monitor_records = [record for _timestamp, record in result.sdb.iter_timed_records() if isinstance(record, ServiceDeviceMonitor)]
        assert monitor_records == [decode_service_device_monitor(ufd45), decode_service_device_monitor(afd01b2)]
        ufd, afd = monitor_records
        assert ufd.temperatures[1].valid and ufd.temperatures[1].sample_ms == 0
        assert ufd.temperatures[2].celsius == -12.5
        assert afd.fans[0].value == 2560 and afd.fans[1].status is MonitorFanStatus.FAULT
    finally:
        result.close()


def test_switching_endpoint_projects_its_monitoring_and_modem_capability(qapplication_session, tmp_path, monkeypatch):
    from satellite_debug_tool.tests.test_customer_main_window_integration import _configured_settings
    from satellite_debug_tool.tests.test_m25_session_runtime import _datagram, _meta_info
    from satellite_debug_tool.tests.test_modem_power_controller import _capability
    from satellite_debug_tool.ui.main_window import MainWindow

    settings, (afd_endpoint, ufd_endpoint) = _configured_settings(tmp_path, monkeypatch)
    window = MainWindow(settings=settings)
    directory = window._customer_devices
    afd_report = _payload(1000, [(key, 1, 0, 0, 0.0) for key in (1, 2, 3)], [
        (1, 1, 1, 1, 1000, 1980), (2, 1, 1, 1, 1000, 2130),
    ])
    ufd_report = _payload(1000, [
        (4, 4, 0, 0, 0.0), (5, 2, 0, 0, 0.0), (6, 2, 1, 990, 32.0), (7, 3, 0, 0, 0.0),
    ], [(1, 2, 1, 1, 1000, 2500), (2, 2, 1, 1, 1000, 2500)])
    try:
        for endpoint, model, report in (
            (afd_endpoint, "AFD01B2", afd_report),
            (ufd_endpoint, "UFD45", ufd_report),
        ):
            directory.attach(endpoint)
            runtime = directory.runtime(endpoint)
            identity = _identity(model)
            frames = (
                _meta_info(identity.serial_number, hardware_type=model.lower()),
                _identity_frame(identity), _capability(True, table_ver=67), build_frame(0x36, report),
            )
            for packet in frames:
                assert runtime.feed_datagram(_datagram(endpoint, packet, monotonic_s=time.monotonic()))

        directory.select_endpoint(afd_endpoint)
        afd_view = window._customer.session_page("overview", ensure=True)
        afd_view.refresh()
        assert {"converter", "tx_array", "rx_array", "fan_1", "fan_2"} <= afd_view._component_widgets.keys()
        assert afd_view._component_details["fan_1"].text() == "1980 RPM"
        assert afd_view._component_details["fan_2"].text() == "2130 RPM"
        modem_buttons = (
            window._customer._modem_reset_button,
            window._customer._modem_on_button,
            window._customer._modem_off_button,
        )
        assert all(not button.isHidden() and button.isEnabled() for button in modem_buttons)

        directory.select_endpoint(ufd_endpoint)
        ufd_view = window._customer.session_page("overview", ensure=True)
        ufd_view.refresh()
        assert {"acu", "lnb", "buc", "array", "fan_1", "fan_2"} <= ufd_view._component_widgets.keys()
        assert "converter" not in ufd_view._component_widgets
        assert ufd_view._component_details["fan_1"].text() == "25%"
        assert ufd_view._component_details["fan_2"].text() == "25%"
        assert all(button.isHidden() for button in modem_buttons)
        directory.select_endpoint(afd_endpoint)
        assert window._customer.session_page("overview") is afd_view
        assert afd_view._component_details["fan_1"].text() == "1980 RPM"
    finally:
        window.close()
        window.deleteLater()
        qapplication_session.processEvents()
