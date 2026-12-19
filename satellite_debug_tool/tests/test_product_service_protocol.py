"""Golden vectors for the registered customer Product Service protocol."""

from __future__ import annotations

import struct

import pytest

import satellite_debug_tool.core.protocol as protocol

from satellite_debug_tool.core.product import (
    Availability,
    ControlMode,
    ExternalInsState,
    NavigationSource,
    ProductServiceStore,
    SatelliteMode,
    TrackingPhase,
    U32UptimeUnwrapper,
)
from satellite_debug_tool.core.protocol import (
    CmdType,
    CodecError,
    FrameReceiverV2,
    ServiceCapabilities,
    ServiceComponentHealth,
    ServiceFastState,
    ServiceExternalInsDiagnostics,
    ServiceHardwareIdentity,
    ServiceIdentity,
    ServiceLinkDetail,
    ServiceMountStatus,
    ServiceNavigationSourceInfo,
    ServiceRfLockStatus,
    ServiceSlowState,
    SERVICE_PERSISTED_DEVICE_MOUNT,
    build_frame,
    build_service_apply_rf,
    build_service_set_capture_profile,
    build_service_set_control_mode,
    build_service_set_device_mount,
    build_service_subscribe,
    decode_service_mount_status,
)


def _decode(cmd: int, payload: bytes):
    records = FrameReceiverV2().feed(build_frame(cmd, payload))
    assert len(records) == 1
    return records[0]


def test_service_identity_and_fixed_records_decode() -> None:
    identity_payload = struct.pack("<BII", 1, 1234, 0x17)
    for text in ("afd01", "AFD01-A1B2", "0.0.130", ""):
        encoded = text.encode()
        identity_payload += bytes([len(encoded)]) + encoded
    identity_payload += b"\x02"
    identity = _decode(CmdType.SERVICE_IDENTITY, identity_payload)
    assert isinstance(identity, ServiceIdentity)
    assert identity.serial_number == "AFD01-A1B2"
    assert identity.valid_mask == 0x17

    hardware = _decode(
        CmdType.SERVICE_HARDWARE_IDENTITY,
        struct.pack(
            "<BIIIII6sB",
            1,
            1234,
            0x07,
            0x12345678,
            0x9ABCDEF0,
            0x0BADBEEF,
            bytes.fromhex("4A65A6999E4B"),
            1,
        ),
    )
    assert isinstance(hardware, ServiceHardwareIdentity)
    assert hardware.device_uid == "123456789ABCDEF00BADBEEF"
    assert hardware.mac_text == "4A:65:A6:99:9E:4B"
    assert hardware.mac_source == 1

    fast_payload = struct.pack(
        "<BII6B6f",
        1,
        2000,
        0xFFF,
        0,
        3,
        1,
        3,
        3,
        1,
        1.0,
        2.0,
        3.0,
        120.0,
        35.0,
        18.5,
    )
    fast = _decode(CmdType.SERVICE_FAST_STATE, fast_payload)
    assert isinstance(fast, ServiceFastState)
    assert fast.locked is True
    assert fast.snr_db == 18.5

    slow_payload = struct.pack(
        "<BII5f3B", 1, 2000, 0xFF, 31.8, 118.8, 12.0, 19798.0, 29798.0, 2, 3, 1
    )
    slow = _decode(CmdType.SERVICE_SLOW_STATE, slow_payload)
    assert isinstance(slow, ServiceSlowState)
    assert slow.tx_frequency_mhz == 29798.0

    link_payload = struct.pack(
        "<BIIBffBfI",
        1,
        2000,
        0x7F,
        1,
        18250.0,
        28050.0,
        2,
        0.0,
        25544,
    ) + b"\x03ISS"
    link = _decode(CmdType.SERVICE_LINK_DETAIL, link_payload)
    assert isinstance(link, ServiceLinkDetail)
    assert link.modem_online is True
    assert link.satellite_id == 25544
    assert link.satellite_name == "ISS"

    rf_lock = _decode(
        CmdType.SERVICE_RF_LOCK_STATUS,
        struct.pack("<BIIB", 1, 2000, 0x07, 0x05),
    )
    assert isinstance(rf_lock, ServiceRfLockStatus)
    assert rf_lock.valid_mask == 0x07
    assert rf_lock.lock_mask == 0x05

    item = struct.pack("<BBffI", 0x0F, 1, 42.0, 12.1, 0x24)
    components = _decode(
        CmdType.SERVICE_COMPONENT_HEALTH,
        struct.pack("<BI", 1, 2000) + item * 3,
    )
    assert isinstance(components, ServiceComponentHealth)
    assert components.tx_array.version == 0x24

    capabilities = _decode(
        CmdType.SERVICE_CAPABILITIES,
        struct.pack(
            "<BII4fBBB", 1, 2000, 0xFF, 17700.0, 21200.0, 27500.0, 31000.0, 0x0F, 0x03, 0x03
        ),
    )
    assert isinstance(capabilities, ServiceCapabilities)
    assert capabilities.feature_flags == 0x03


def test_service_control_builders_include_context() -> None:
    subscribe = build_service_subscribe(0x12345678, 10)
    assert subscribe[3] == CmdType.SERVICE_CONTROL_REQUEST
    assert subscribe[6:13] == struct.pack("<BIBB", 1, 0x12345678, 0, 10)

    apply_rf = build_service_apply_rf(7, 19798.0, 29798.0, 2, 3)
    assert apply_rf[6:12] == struct.pack("<BIB", 1, 7, 2)
    assert struct.unpack("<ffBB", apply_rf[12:22]) == (19798.0, 29798.0, 2, 3)

    capture = build_service_set_capture_profile(8, True)
    assert capture[6:13] == struct.pack("<BIBB", 1, 8, 4, 1)

    mount = build_service_set_device_mount(9, 12.5, -3.0, 1.5)
    assert mount[6:24] == struct.pack("<BIBfff", 1, 9, 5, 12.5, -3.0, 1.5)
    assert len(mount[6:-3]) == 18


def test_service_mount_status_decodes_the_fixed_frd1_contract() -> None:
    payload = struct.pack(
        "<BIII9fBBB",
        1,
        2500,
        0x7F,
        0x31445246,
        12.5,
        -3.0,
        1.5,
        0.0,
        180.0,
        -90.0,
        0.0,
        180.0,
        -90.0,
        2,
        1,
        0,
    )

    status = _decode(CmdType.SERVICE_MOUNT_STATUS, payload)

    assert isinstance(status, ServiceMountStatus)
    assert status.mount_contract_id == 0x31445246
    assert status.mount_yaw_deg == pytest.approx(12.5)
    assert status.expected_rbv_z_deg == pytest.approx(-90.0)
    assert status.rbv_verified is True
    assert status.restart_required is False
    assert SERVICE_PERSISTED_DEVICE_MOUNT == 1 << 7
    assert not hasattr(protocol, "SERVICE_APPLIED_DEVICE_MOUNT")


def _mount_status_payload(
    *,
    valid_mask: int = 0x7F,
    angles: tuple[float, ...] = (12.5, -3.0, 1.5, 0.0, 180.0, -90.0, 0.0, 180.0, -90.0),
    rbv_verified: int = 1,
    restart_required: int = 0,
) -> bytes:
    return struct.pack(
        "<BIII9fBBB",
        1,
        2500,
        valid_mask,
        0x31445246,
        *angles,
        2,
        rbv_verified,
        restart_required,
    )


@pytest.mark.parametrize("index", range(9))
def test_service_mount_status_rejects_each_non_finite_float(index: int) -> None:
    angles = [12.5, -3.0, 1.5, 0.0, 180.0, -90.0, 0.0, 180.0, -90.0]
    angles[index] = float("nan")

    with pytest.raises(CodecError, match="non-finite"):
        decode_service_mount_status(_mount_status_payload(angles=tuple(angles)))


def test_service_mount_status_rejects_infinite_float() -> None:
    angles = (float("inf"), -3.0, 1.5, 0.0, 180.0, -90.0, 0.0, 180.0, -90.0)

    with pytest.raises(CodecError, match="non-finite"):
        decode_service_mount_status(_mount_status_payload(angles=angles))


def test_service_mount_status_rejects_unknown_valid_mask_bits() -> None:
    with pytest.raises(CodecError, match="valid-mask"):
        decode_service_mount_status(_mount_status_payload(valid_mask=0x80))


@pytest.mark.parametrize(
    ("rbv_verified", "restart_required"),
    ((2, 0), (0, 2)),
)
def test_service_mount_status_rejects_non_boolean_flags(
    rbv_verified: int,
    restart_required: int,
) -> None:
    with pytest.raises(CodecError, match="boolean"):
        decode_service_mount_status(
            _mount_status_payload(
                rbv_verified=rbv_verified,
                restart_required=restart_required,
            )
        )


@pytest.mark.parametrize(
    "angles",
    (
        (181.0, 0.0, 0.0),
        (0.0, 91.0, 0.0),
        (0.0, 0.0, -181.0),
        (float("nan"), 0.0, 0.0),
    ),
)
def test_service_mount_builder_rejects_out_of_range_angles(angles) -> None:
    with pytest.raises(CodecError):
        build_service_set_device_mount(1, *angles)


def test_telemetry_generation_does_not_reuse_a_cleared_connection_waterline() -> None:
    store = ProductServiceStore()
    fast = ServiceFastState(
        1, 1, 0xFFF, 0, 0, False, 3, 3, False,
        0.0, 0.0, 0.0, 0.0, 0.0, 15.0,
    )
    store.feed(fast)
    assert store.fast_telemetry_generation == 1
    assert store.fast_telemetry_cursor.epoch == 0
    assert store.fast_telemetry_cursor.timestamp_ms == 1

    store.clear()
    assert store.fast_telemetry_cursor.epoch == 1
    assert store.fast_telemetry_cursor.generation == 1
    assert store.fast_telemetry_cursor.timestamp_ms is None
    store.feed(fast)

    assert store.fast_telemetry_generation == 2
    assert store.fast_telemetry_cursor.epoch == 1
    assert store.fast_telemetry_cursor.timestamp_ms == 1

    mount = ServiceMountStatus(
        1, 1, 0x7F, 0x31445246,
        0.0, 0.0, 0.0,
        0.0, 180.0, -90.0,
        0.0, 180.0, -90.0,
        0, True, False,
    )
    store.feed(mount)
    assert store.mount_status_generation == 1
    assert store.mount_status_cursor.epoch == 1
    assert store.mount_status_cursor.timestamp_ms == 1
    store.clear()
    assert store.mount_status_record is None
    assert store.mount_status_cursor.epoch == 2
    assert store.mount_status_cursor.generation == 1
    assert store.mount_status_cursor.timestamp_ms is None
    store.feed(mount)
    assert store.mount_status_generation == 2


def test_navigation_source_and_external_ins_diagnostics_decode() -> None:
    source = _decode(
        CmdType.SERVICE_NAV_SOURCE_INFO,
        struct.pack("<BII7B", 1, 3000, 0x7F, 3, 3, 3, 3, 0x07, 0x0F, 0),
    )
    assert isinstance(source, ServiceNavigationSourceInfo)
    assert source.external_role_mask == 0x07
    assert source.capability_flags == 0x0F

    payload = struct.pack(
        "<BII9B3I3f4I14f",
        1,
        3000,
        0xFFF,
        3,
        0x07,
        1,
        4,
        1,
        3,
        56,
        50,
        18,
        1000,
        10000,
        1000,
        10.0,
        100.0,
        10.0,
        2,
        3,
        4,
        5,
        123.0,
        1.0,
        -2.0,
        0.2,
        0.1,
        0.1,
        0.4,
        0.5,
        0.8,
        0.05,
        0.06,
        0.07,
        0.25,
        0.5,
    )
    diagnostics = _decode(CmdType.SERVICE_EXTERNAL_INS_DIAGNOSTICS, payload)
    assert isinstance(diagnostics, ServiceExternalInsDiagnostics)
    assert diagnostics.online is True
    assert diagnostics.inspvax_hz == pytest.approx(10.0)
    assert diagnostics.yaw_std_deg == pytest.approx(0.2)
    assert diagnostics.differential_age_s == pytest.approx(0.5)


def test_service_store_distinguishes_external_ins_na_online_and_stale() -> None:
    store = ProductServiceStore()
    store.feed(
        ServiceNavigationSourceInfo(1, 100, 0x7F, 2, 1, 0, 0, 0, 0x01, 0),
        received_monotonic=10.0,
    )
    store.feed(
        ServiceExternalInsDiagnostics(
            1,
            100,
            0x01,
            0,
            0,
            False,
            0,
            False,
            0,
            0,
            0,
            0,
            0,
            0,
            0,
            0.0,
            0.0,
            0.0,
            0,
            0,
            0,
            0,
            *([0.0] * 14),
        ),
        received_monotonic=10.0,
    )
    not_applicable = store.snapshot(now_monotonic=10.1)
    assert not_applicable.navigation_sources.external_ins_supported.value is True
    assert not_applicable.navigation_sources.external_ins_configured.value is False
    assert not_applicable.navigation_sources.external_role_mask.value == 0
    assert not_applicable.external_ins.source.value == NavigationSource.NONE
    assert not_applicable.external_ins.online.availability == Availability.UNSUPPORTED

    store.feed(
        ServiceNavigationSourceInfo(1, 200, 0x7F, 3, 3, 3, 3, 0x07, 0x0F, 0),
        received_monotonic=20.0,
    )
    configured = ServiceExternalInsDiagnostics(
        1,
        200,
        0xFFF,
        3,
        0x07,
        True,
        4,
        True,
        3,
        56,
        50,
        18,
        1000,
        10000,
        1000,
        10.0,
        100.0,
        10.0,
        2,
        3,
        4,
        5,
        123.0,
        1.0,
        -2.0,
        0.2,
        0.1,
        0.1,
        0.4,
        0.5,
        0.8,
        0.05,
        0.06,
        0.07,
        0.25,
        0.5,
    )
    store.feed(configured, received_monotonic=20.0)
    online = store.snapshot(now_monotonic=20.5)
    assert online.navigation_sources.external_ins_source.value == NavigationSource.BYNAV
    assert online.navigation_sources.external_ins_configured.value is True
    assert online.external_ins.state.value == ExternalInsState.YAW_ALIGNED
    assert online.external_ins.online.value is True
    assert online.external_ins.inspvax_hz.value == pytest.approx(10.0)

    stale = store.snapshot(now_monotonic=23.1)
    assert stale.external_ins.online.availability == Availability.STALE
    assert stale.external_ins.yaw_std_deg.availability == Availability.STALE


def test_service_store_overrides_legacy_and_marks_stale() -> None:
    store = ProductServiceStore()
    store.feed(
        ServiceIdentity(1, 10, 0x17, "afd01", "AFD01-A1B2", "0.0.130", "", 2),
        received_monotonic=100.0,
    )
    store.feed(
        ServiceHardwareIdentity(
            1,
            10,
            0x07,
            (0x12345678, 0x9ABCDEF0, 0x0BADBEEF),
            bytes.fromhex("4A65A6999E4B"),
            1,
        ),
        received_monotonic=100.0,
    )
    store.feed(
        ServiceFastState(1, 20, 0xFFF, 0, 3, True, 3, 3, False, 1, 2, 3, 4, 5, 6),
        received_monotonic=100.0,
    )
    store.feed(
        ServiceLinkDetail(
            1, 20, 0x3F, True, 18250.0, 28050.0, 2, 0.0, 25544, ""
        ),
        received_monotonic=100.0,
    )
    store.feed(
        ServiceRfLockStatus(1, 20, 0x07, 0x05),
        received_monotonic=100.0,
    )
    snapshot = store.snapshot(now_monotonic=100.5)
    assert snapshot.source == "product_service"
    assert snapshot.identity.serial_number.value == "AFD01-A1B2"
    assert snapshot.identity.device_uid.value == "123456789ABCDEF00BADBEEF"
    assert snapshot.identity.mac_address.value == "4A:65:A6:99:9E:4B"
    assert snapshot.identity.mac_source.value == 1
    assert snapshot.operation.control_mode.value == ControlMode.AUTO
    assert snapshot.operation.tracking_phase.value == TrackingPhase.LOCKED
    assert snapshot.operation.snr_db.availability == Availability.VALID
    assert snapshot.operation.modem_online.value is True
    assert snapshot.operation.rx_lo_mhz.value == 18250.0
    assert snapshot.operation.satellite_mode.value == SatelliteMode.LEO_TLE
    assert snapshot.operation.satellite_id.value == 25544
    assert snapshot.operation.clock_pll_locked.value is True
    assert snapshot.operation.tx_pll_locked.value is False
    assert snapshot.operation.rx_pll_locked.value is True

    stale = store.snapshot(now_monotonic=102.0)
    assert stale.operation.snr_db.value == 6
    assert stale.operation.snr_db.availability == Availability.STALE
    assert stale.operation.modem_online.availability == Availability.VALID
    link_stale = store.snapshot(now_monotonic=104.0)
    assert link_stale.operation.modem_online.availability == Availability.STALE


def test_service_fields_keep_their_record_receipt_time_when_timestamps_collide() -> None:
    store = ProductServiceStore()
    store.feed(
        ServiceFastState(1, 20, 0xFFF, 0, 3, True, 3, 3, False, 1, 2, 3, 4, 5, 6),
        received_monotonic=100.0,
    )
    store.feed(
        ServiceLinkDetail(
            1, 20, 0x3F, True, 18250.0, 28050.0, 2, 0.0, 25544, ""
        ),
        received_monotonic=101.0,
    )

    operation = store.snapshot(now_monotonic=101.0).operation

    assert operation.snr_db.received_monotonic_s == 100.0
    assert operation.modem_online.received_monotonic_s == 101.0


def test_rf_lock_status_preserves_partial_and_stale_paths() -> None:
    store = ProductServiceStore()
    store.feed(
        ServiceRfLockStatus(1, 50, 0x01, 0x01),
        received_monotonic=100.0,
    )

    partial = store.snapshot(now_monotonic=100.1).operation
    assert partial.clock_pll_locked.value is True
    assert partial.clock_pll_locked.availability == Availability.VALID
    assert partial.tx_pll_locked.availability == Availability.UNSUPPORTED
    assert partial.rx_pll_locked.availability == Availability.UNSUPPORTED

    stale = store.snapshot(now_monotonic=101.1).operation
    assert stale.clock_pll_locked.value is True
    assert stale.clock_pll_locked.availability == Availability.STALE


def test_link_detail_rejects_trailing_or_invalid_utf8_data() -> None:
    fixed = struct.pack("<BIIBffBfI", 1, 20, 0, 0, 0.0, 0.0, 0, 0.0, 0)
    receiver = FrameReceiverV2()

    assert receiver.feed(build_frame(CmdType.SERVICE_LINK_DETAIL, fixed + b"\x01\xff")) == []
    assert receiver.decode_errors == 1

    receiver = FrameReceiverV2()
    assert receiver.feed(build_frame(CmdType.SERVICE_LINK_DETAIL, fixed + b"\x00\x00")) == []
    assert receiver.decode_errors == 1


def test_unsupported_service_schema_is_rejected() -> None:
    payload = struct.pack("<BII6B6f", 2, 20, 0xFFF, 0, 3, 1, 3, 3, 0, *([0.0] * 6))
    receiver = FrameReceiverV2()

    assert receiver.feed(build_frame(CmdType.SERVICE_FAST_STATE, payload)) == []
    assert receiver.decode_errors == 1


def test_unknown_control_mode_is_not_mapped_to_auto() -> None:
    store = ProductServiceStore()
    store.feed(ServiceFastState(1, 20, 0x01, 7, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))

    assert store.snapshot().operation.control_mode.value == ControlMode.UNKNOWN


def test_fast_tx_state_remains_authoritative_after_partial_slow_state() -> None:
    store = ProductServiceStore()
    store.feed(
        ServiceFastState(
            1, 20, 1 << 5, 0, 0, False, 0, 0, True,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
        ),
        received_monotonic=10.0,
    )
    store.feed(
        ServiceSlowState(
            1, 20, 1 << 0,
            31.8, 0.0, 0.0, 0.0, 0.0, 0, 0, False,
        ),
        received_monotonic=10.0,
    )

    operation = store.snapshot(now_monotonic=10.1).operation

    assert operation.tx_enabled.value is True
    assert operation.tx_enabled.availability is Availability.VALID


def test_slow_tx_initializes_state_until_fast_tx_field_arrives() -> None:
    store = ProductServiceStore()
    store.feed(
        ServiceSlowState(
            1, 20, 1 << 7,
            0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, True,
        ),
        received_monotonic=10.0,
    )

    assert store.snapshot(now_monotonic=10.1).operation.tx_enabled.value is True


def _fast_snr(timestamp: int, snr_db: float) -> ServiceFastState:
    return ServiceFastState(
        1, timestamp, 1 << 11, 0, 0, False, 0, 0, False,
        0.0, 0.0, 0.0, 0.0, 0.0, snr_db,
    )


def test_u32_uptime_unwrapper_handles_rollover_and_rejects_old_packets() -> None:
    clock = U32UptimeUnwrapper()
    first = clock.add(0xFFFFFF00)
    wrapped = clock.add(0x00000100)

    assert first == 0xFFFFFF00
    assert wrapped == 0x100000100
    assert clock.add(0x00000080) is None
    assert clock.add(0x00000200) == 0x100000200

    clock.reset()
    assert clock.add(250) == 250


def test_service_snr_history_uses_uptime_seconds_prunes_and_resets() -> None:
    store = ProductServiceStore()
    store.feed(_fast_snr(1000, 10.0))
    store.feed(_fast_snr(301000, 11.0))
    store.feed(_fast_snr(302000, 12.0))

    times, values = store.snr_history()
    assert times.tolist() == pytest.approx([301.0, 302.0])
    assert values.tolist() == pytest.approx([11.0, 12.0])

    store.clear()
    store.feed(_fast_snr(250, 13.0))
    times, values = store.snr_history()
    assert times.tolist() == pytest.approx([0.25])
    assert values.tolist() == pytest.approx([13.0])


def test_service_snr_history_remains_monotonic_across_u32_rollover() -> None:
    store = ProductServiceStore()
    store.feed(_fast_snr(0xFFFFFF00, 10.0))
    store.feed(_fast_snr(0x00000100, 11.0))

    times, values = store.snr_history()
    assert times.tolist() == pytest.approx([0xFFFFFF00 / 1000.0, 0x100000100 / 1000.0])
    assert values.tolist() == pytest.approx([10.0, 11.0])
    assert times[1] > times[0]


def test_service_clear_history_retains_current_product_facts() -> None:
    store = ProductServiceStore()
    store.feed(_fast_snr(0xFFFFFF00, 10.0))

    assert store.has_snr_stream
    current = store.snapshot().operation.snr_db
    store.clear_history()

    assert not store.has_snr_stream
    assert store.snr_history()[0].size == 0
    assert store.snapshot().operation.snr_db == current

    store.feed(_fast_snr(0x00000100, 11.0))
    times, values = store.snr_history()
    assert times.tolist() == pytest.approx([0x100000100 / 1000.0])
    assert values.tolist() == pytest.approx([11.0])


def test_service_control_builders_reject_invalid_values() -> None:
    with pytest.raises(CodecError):
        build_service_set_control_mode(1, 7)
    with pytest.raises(CodecError):
        build_service_apply_rf(1, float("nan"), 29798.0, 0, 0)
    with pytest.raises(CodecError):
        build_service_apply_rf(1, 19798.0, 29798.0, 4, 0)


def test_ufd45_receiver_signal_wire_history_and_playback_quality(qapplication_session):
    import math

    from satellite_debug_tool.core.product import CustomerPlaybackChannel, CustomerPlaybackProjector
    from satellite_debug_tool.core.protocol.codec_v2 import decode_service_receiver_signal

    store = ProductServiceStore()
    projector = CustomerPlaybackProjector(prefer_product_service=True)
    metric = protocol.ReceiverSignalMetric
    quality = protocol.ReceiverSignalQuality

    def record(timestamp, epoch, mode, state, age_ms, value):
        return _decode(
            CmdType.SERVICE_RECEIVER_SIGNAL,
            struct.pack("<BIIBBHf", 1, timestamp, epoch, mode, state, age_ms, value),
        )

    valid = record(1000, 1, metric.DVB_CNR, quality.VALID, 20, 12.5)
    assert store.feed(valid, received_monotonic=5.0)
    kind, state, reading = store.receiver_signal(now_monotonic=5.0)
    assert (kind, state, reading.value, reading.device_timestamp_ms) == (metric.DVB_CNR, quality.VALID, 12.5, 980)
    assert projector.project(valid)[0].samples[0].channel_id == CustomerPlaybackChannel.DVB_CNR

    repeated = record(1020, 1, metric.DVB_CNR, quality.VALID, 40, 12.5)
    assert store.feed(repeated, received_monotonic=5.02)
    assert list(store.receiver_signal_history()[1]) == [12.5]
    assert projector.project(repeated) == ()

    unlocked = record(1050, 1, metric.DVB_CNR, quality.UNLOCKED, 10, 0)
    assert store.feed(unlocked, received_monotonic=5.05)
    kind, state, reading = store.receiver_signal(now_monotonic=5.05)
    assert (kind, state, reading.value, reading.device_timestamp_ms) == (metric.DVB_CNR, quality.UNLOCKED, -10.0, 1040)
    assert list(store.receiver_signal_history()[1]) == [12.5, -10.0]
    assert projector.project(unlocked)[0].samples[0].value == -10.0

    repeated_unlock = record(1090, 1, metric.DVB_CNR, quality.UNLOCKED, 50, -10)
    assert store.feed(repeated_unlock, received_monotonic=5.09)
    assert list(store.receiver_signal_history()[1]) == [12.5, -10.0]
    assert projector.project(repeated_unlock) == ()

    unknown = record(1100, 1, metric.DVB_CNR, quality.UNLOCKED, 0xFFFF, 0)
    assert store.feed(unknown, received_monotonic=5.1)
    assert store.receiver_signal(now_monotonic=5.1)[2].value is None
    assert math.isnan(store.receiver_signal_history()[1][-1])
    assert math.isnan(projector.project(unknown)[0].samples[0].value)
    assert not store.feed(valid, received_monotonic=5.1)
    assert projector.project(valid) == ()

    relock = record(1200, 1, metric.DVB_CNR, quality.VALID, 10, 16.0)
    assert store.feed(relock, received_monotonic=5.2)
    assert projector.project(relock)[0].samples[0].value == 16.0
    assert store.receiver_signal(now_monotonic=6.21)[1] == quality.STALE
    resumed = record(2600, 1, metric.DVB_CNR, quality.UNLOCKED, 10, -10)
    assert store.feed(resumed, received_monotonic=6.6)
    times, values = store.receiver_signal_history()
    assert times.tolist() == pytest.approx([0.980, 1.040, 1.100, 1.190, 2.200, 2.590])
    assert values.tolist() == pytest.approx([12.5, -10.0, math.nan, 16.0, math.nan, -10.0], nan_ok=True)
    gap, fresh = projector.project(resumed)
    assert gap.timestamp == 2200 and math.isnan(gap.samples[0].value)
    assert fresh.timestamp == 2600 and fresh.samples[0].value == -10.0

    beacon = record(2800, 2, metric.BEACON_POWER, quality.VALID, 5, -82)
    assert store.feed(beacon, received_monotonic=6.8)
    assert list(store.receiver_signal_history()[1]) == [-82.0]
    assert [sample.channel_id for sample in projector.project(beacon)[0].samples] == [
        CustomerPlaybackChannel.DVB_CNR, CustomerPlaybackChannel.BEACON_POWER,
    ]
    assert store.receiver_signal(now_monotonic=7.9)[1] == quality.STALE
    store.begin_telemetry_epoch()
    assert store.receiver_signal()[0] == metric.UNKNOWN

    with pytest.raises(CodecError, match="sample"):
        decode_service_receiver_signal(struct.pack("<BIIBBHf", 1, 100, 1, metric.DEMOD_POWER, quality.VALID, 0xFFFF, 1.0))


@pytest.mark.parametrize("service_protocol", (9, 10, 11))
def test_ufd45_link_reports_a_modem_target_independently_of_catalog(qapplication_session, service_protocol):
    store = ProductServiceStore()
    store.feed(ServiceIdentity(1, 10, 0x11, "UFD45", "", "", "", service_protocol), received_monotonic=1)
    link = ServiceLinkDetail(1, 30, (1 << 17) | 0x28, False, 0, 0, 2, 0, 46275, "")
    assert store.feed(link, received_monotonic=1)
    assert store.snapshot(now_monotonic=1).operation.satellite_id.value == 46275
    assert store.snapshot(now_monotonic=1).operation.satellite_target_source.value == "modem"
    assert store.snapshot(now_monotonic=5).operation.satellite_target_source.availability is Availability.STALE
    assert store.feed(ServiceLinkDetail(1, 31, 0x18, False, 0, 0, 1, 11, 0, ""), received_monotonic=5)
    assert store.snapshot(now_monotonic=5).operation.satellite_target_source.value is None


def _ufd45_beam_report(timestamp: int, az: float) -> ServiceFastState:
    return ServiceFastState(
        1, timestamp, 0x600, 0, 0, False, 0, 0, False,
        0.0, 0.0, 0.0, az, 25.0, 0.0,
    )


def test_ufd45_beam_command_trail_rolls_over_device_ticks_and_clears_when_stale(qapplication_session, monkeypatch):
    from satellite_debug_tool.core.product import service_store

    store = ProductServiceStore()
    now = 100.0
    monkeypatch.setattr(service_store.time, "monotonic", lambda: now)
    store.feed(ServiceIdentity(1, 100, 0x17, "UFD45", "", "", "", 9))

    start_ms = 0xFFFFFF00
    for i in range(12):
        now += 0.5
        assert store.feed(_ufd45_beam_report((start_ms + i * 500) & 0xFFFFFFFF, float(i)))
    # The first point is older than the 5 s trail window.
    assert store.beam_trail() == tuple((float(i), 25.0) for i in range(1, 12))
    now += 1.1
    assert not store.beam_trail()
    # Resume with a fresh pair and no line crossing the host receive gap.
    assert store.feed(_ufd45_beam_report((start_ms + 12 * 500) & 0xFFFFFFFF, 12.0))
    assert store.beam_trail() == ((12.0, 25.0),)


def test_ufd45_beam_command_trail_keeps_recent_repeated_direction(qapplication_session):
    store = ProductServiceStore(enforce_stale=False)
    store.feed(ServiceIdentity(1, 0, 0x11, "UFD45", "", "", "", 11))
    for timestamp in range(0, 10101, 100):
        assert store.feed(_ufd45_beam_report(timestamp, 180.0))
    assert store.beam_trail() == ((180.0, 25.0),)

    assert store.feed(_ufd45_beam_report(10200, 190.0))
    assert store.beam_trail() == ((180.0, 25.0), (190.0, 25.0))


@pytest.mark.parametrize("interval_ms", [1, 11])
def test_ufd45_beam_command_trail_keeps_full_five_seconds_at_high_rate(qapplication_session, interval_ms: int):
    store = ProductServiceStore(enforce_stale=False)
    store.feed(ServiceIdentity(1, 0, 0x11, "UFD45", "", "", "", 11))
    timestamps = range(0, 5001 + interval_ms, interval_ms)
    samples = [(timestamp, timestamp / 100.0) for timestamp in timestamps]
    for timestamp, az in samples:
        assert store.feed(_ufd45_beam_report(timestamp, az))

    cutoff = timestamps[-1] - 5000
    expected = tuple((az, 25.0) for timestamp, az in samples if timestamp >= cutoff)
    assert len(store.beam_trail()) == len(expected)
    assert store.beam_trail() == expected


def test_rf_actuation_wire_and_stale_owner_completion() -> None:
    payload = bytes.fromhex("01 e8030000 03 01 44332211 08 00")
    report = _decode(CmdType.SERVICE_RF_ACTUATION, payload)
    assert report == protocol.ServiceRfActuation(1000, 3, 1, 0x11223344, 8, 0)

    store = ProductServiceStore(enforce_stale=False)
    assert store.feed(report)
    assert not store.feed(protocol.ServiceRfActuation(999, 3, 3, 2, 7, 0))
    assert store.rf_actuation_record == report
    store.begin_telemetry_epoch()
    assert store.rf_actuation_record is None

    with pytest.raises(CodecError):
        protocol.decode_service_rf_actuation(bytes.fromhex("01 e8030000 01 02 44332211 08 00"))


def test_ufd45_rx_beam_polarization_wire_decodes_through_product_domain() -> None:
    payload = bytes.fromhex("01 32000000 feffffff 01 00")
    record = _decode(0x33, payload)
    assert record == protocol.ServiceRxBeamPolarization(1, 50, 0xFFFFFFFE, True, 0)
    held = _decode(0x33, struct.pack("<BIIBB", 1, 0x90000000, 7, 1, 139))
    assert held == protocol.ServiceRxBeamPolarization(1, 0x90000000, 7, True, 139)


@pytest.mark.parametrize("native_code", [0, 89, 90, 179, 254, 255])
@pytest.mark.parametrize(("command", "record_type"), [
    (CmdType.SERVICE_RX_BEAM_POLARIZATION, protocol.ServiceRxBeamPolarization),
    (CmdType.SERVICE_TX_BEAM_POLARIZATION, protocol.ServiceTxBeamPolarization),
])
def test_ufd45_beam_polarization_native_codes_include_zero_and_circular(command, record_type, native_code: int) -> None:
    payload = struct.pack("<BIIBB", 1, 0, 0, 1, native_code)
    assert _decode(command, payload) == record_type(1, 0, 0, True, native_code)


@pytest.mark.parametrize("payload", [
    bytes.fromhex("01 32000000 00000000 00"),
    bytes.fromhex("01 32000000 00000000 00 00 00"),
    struct.pack("<BIIBB", 2, 50, 20, 1, 0),
    struct.pack("<BIIBB", 1, 50, 0, 2, 0),
    struct.pack("<BIIBB", 1, 50, 1, 0, 0),
    struct.pack("<BIIBB", 1, 50, 0, 0, 1),
    struct.pack("<BIIBB", 1, 50, 20, 1, 180),
    struct.pack("<BIIBB", 1, 50, 20, 1, 253),
])
@pytest.mark.parametrize("decode", [
    protocol.decode_service_rx_beam_polarization,
    protocol.decode_service_tx_beam_polarization,
])
def test_ufd45_beam_polarization_rejects_malformed_report(decode, payload: bytes) -> None:
    with pytest.raises(CodecError, match="SERVICE_(RX|TX)_BEAM_POLARIZATION"):
        decode(payload)


def test_ufd45_rx_beam_polarization_is_current_session_spi_evidence(qapplication_session) -> None:
    store = ProductServiceStore()
    store.feed(ServiceIdentity(1, 100, 0x11, "UFD45", "", "", "", 11))
    store.feed(ServiceSlowState(1, 110, 0x60, 0, 0, 0, 0, 0, 2, 3, False), received_monotonic=1.0)

    def polarization(now: float):
        operation = store.snapshot(now_monotonic=now).operation
        return operation.rx_beam_polarization_code

    assert polarization(1.0).availability is Availability.UNSUPPORTED
    assert store.feed(protocol.ServiceRxBeamPolarization(1, 200, 0, False, 0), received_monotonic=1.0)
    assert polarization(1.0).availability is Availability.PENDING
    assert polarization(1.0).value is None

    report = protocol.ServiceRxBeamPolarization(1, 250, 240, True, 0)
    assert store.feed(report, received_monotonic=1.05)
    assert polarization(1.05).availability is Availability.VALID
    assert polarization(1.05).value == 0
    assert polarization(1.05).device_timestamp_ms == 240
    assert polarization(1.05).received_monotonic_s == 1.05
    assert not store.feed(report, received_monotonic=2.0)
    assert polarization(2.1).availability is Availability.STALE
    assert polarization(2.1).value == 0

    assert store.feed(protocol.ServiceRxBeamPolarization(1, 1300, 240, True, 0), received_monotonic=2.1)
    assert polarization(2.1).availability is Availability.VALID
    assert store.feed(protocol.ServiceRxBeamPolarization(1, 1350, 0, False, 0), received_monotonic=2.15)
    assert not store.feed(report, received_monotonic=2.16)
    assert polarization(2.16).availability is Availability.PENDING
    assert polarization(2.16).value is None

    store.begin_telemetry_epoch()
    assert polarization(2.2).availability is Availability.UNSUPPORTED
    assert store.feed(protocol.ServiceRxBeamPolarization(1, 4, 2, True, 255), received_monotonic=2.3)
    assert polarization(2.3).value == 255


def test_ufd45_rx_beam_polarization_does_not_follow_replacement_identity(qapplication_session) -> None:
    store = ProductServiceStore(enforce_stale=False)
    original = ServiceIdentity(1, 1, 0x17, "UFD45", "DUT-A", "0.0.27", "", 11)
    report = protocol.ServiceRxBeamPolarization(1, 100, 90, True, 47)
    store.feed(original)
    assert store.feed(report)
    assert store.snapshot().operation.rx_beam_polarization_code.value == 47
    store.feed(ServiceIdentity(1, 2, 0x17, "UFD45", "DUT-B", "0.0.27", "", 11))
    assert store.snapshot().operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    assert store.feed(report)
    store.invalidate_presence_reports()
    assert not store.feed(report)
    assert store.snapshot().operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    store.feed(original)
    assert store.feed(report)
    assert store.snapshot().operation.rx_beam_polarization_code.value == 47


def test_ufd45_rx_and_tx_beam_polarization_have_independent_evidence(qapplication_session) -> None:
    store = ProductServiceStore()
    store.feed(ServiceIdentity(1, 100, 0x11, "UFD45", "", "0.0.28", "", 11))
    rx = protocol.ServiceRxBeamPolarization(1, 200, 180, True, 254)
    assert store.feed(rx, received_monotonic=1.0)
    operation = store.snapshot(now_monotonic=1.0).operation
    assert operation.rx_beam_polarization_code.value == 254
    assert operation.tx_beam_polarization_code.availability is Availability.UNSUPPORTED

    assert store.feed(protocol.ServiceTxBeamPolarization(1, 200, 0, False, 0), received_monotonic=1.0)
    operation = store.snapshot(now_monotonic=1.0).operation
    assert operation.rx_beam_polarization_code.availability is Availability.VALID
    assert operation.tx_beam_polarization_code.availability is Availability.PENDING

    tx = protocol.ServiceTxBeamPolarization(1, 250, 245, True, 0)
    assert store.feed(tx, received_monotonic=1.4)
    assert not store.feed(rx, received_monotonic=1.5)
    operation = store.snapshot(now_monotonic=2.1).operation
    assert operation.rx_beam_polarization_code.availability is Availability.STALE
    assert operation.tx_beam_polarization_code.availability is Availability.VALID
    assert operation.tx_beam_polarization_code.value == 0
    assert operation.tx_beam_polarization_code.device_timestamp_ms == 245

    store.begin_telemetry_epoch()
    operation = store.snapshot().operation
    assert operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    assert operation.tx_beam_polarization_code.availability is Availability.UNSUPPORTED
    assert store.feed(tx)
    store.invalidate_presence_reports()
    assert not store.feed(tx)
    operation = store.snapshot().operation
    assert operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    assert operation.tx_beam_polarization_code.availability is Availability.UNSUPPORTED


def test_ufd45_rx_beam_polarization_requires_current_product_identity(qapplication_session) -> None:
    store = ProductServiceStore(enforce_stale=False)
    store.feed(protocol.ServiceRxBeamPolarization(1, 100, 90, True, 254))
    assert store.snapshot().operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    store.feed(ServiceIdentity(1, 110, 0x11, "UFD45", "", "", "", 11))
    assert store.snapshot().operation.rx_beam_polarization_code.value == 254
    store.feed(ServiceIdentity(1, 120, 0x11, "UFD45", "", "", "", 10))
    store.feed(protocol.ServiceRxBeamPolarization(1, 130, 125, True, 255))
    assert store.snapshot().operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    store.feed(ServiceIdentity(1, 140, 0x11, "UFD45", "", "", "", 11))
    assert store.snapshot().operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    store.feed(ServiceIdentity(1, 150, 0x11, "AFD01B2", "", "", "", 8))
    assert store.snapshot().operation.rx_beam_polarization_code.availability is Availability.UNSUPPORTED
    with pytest.raises(CodecError):
        protocol.decode_service_rf_actuation(bytes.fromhex("01 e8030000 03 01 00000000 08 00"))


def test_pointing_and_tx_pa_wire_vectors() -> None:
    # 与固件 debug_device_monitor_codec 的固定字节向量逐字节对照。
    data = bytes.fromhex("016400000033 0a000000 00000000 00002041 14000000 000048c1 00000040 "
                         "5a000000 2a000000 50000000 00")
    record = _decode(0x39, data)
    assert record.rx == protocol.BeamWrite(10, 0, 10)
    assert record.tx == protocol.BeamWrite(20, -12.5, 2)
    assert record.pa_enabled and record.pa_info_ms == 90
    assert (record.pa_request_id, record.pa_done_ms, record.pa_result) == (42, 80, 0)
    assert protocol.build_service_set_tx_pa(1, True) == bytes.fromhex("aa550d25070001010000000a0194b6ee")
    assert protocol.build_service_set_tx_pa(42, False) == build_frame(0x25, bytes.fromhex("012a0000000a00"))
    for request, enabled in [(0, True), (1, 2), (1 << 32, False)]:
        with pytest.raises(CodecError):
            protocol.build_service_set_tx_pa(request, enabled)
    for index, value in [(0, b"\x02"), (5, b"\x37"), (5, b"\x80"), (5, b"\x23"), (5, b"\x31"),
                         (10, struct.pack("<f", float("nan"))), (26, struct.pack("<f", 361)),
                         (30, struct.pack("<I", 101)), (34, bytes(4)), (42, b"\x07")]:
        with pytest.raises(CodecError):
            protocol.decode_service_beam_pointing(data[:index] + value + data[index+len(value):])
    for malformed in (data[:-1], data + b"\x00"):
        with pytest.raises(CodecError):
            protocol.decode_service_beam_pointing(malformed)
