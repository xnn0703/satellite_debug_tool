"""UFD45 manual GEO uses the endpoint lease and authoritative applied readback."""

from __future__ import annotations

from dataclasses import replace
import struct
import time

import pytest

from satellite_debug_tool.core.profile import ProfileStore
from satellite_debug_tool.core.protocol import (
    SERVICE_CAPABILITY_MANUAL_GEO,
    SERVICE_FEATURE_MANUAL_GEO,
    CmdType,
    CodecError,
    FrameReceiverV2,
    ManualGeoConfig,
    ManualGeoMode,
    MetaInfo,
    ServiceCapabilities,
    ServiceControlOp,
    ServiceControlResponse,
    ServiceFastState,
    ServiceIdentity,
    ServiceManualGeoStatus,
    build_frame,
    build_service_apply_manual_geo,
    build_service_set_manual_geo_tx,
    build_service_set_tx_enable,
    decode_service_manual_geo_status,
)
from satellite_debug_tool.core.session import (
    DeviceSessionCore,
    ProductControlController,
    ProductControlStatus,
)


_CONFIG = ManualGeoConfig(
    sat_lon_deg=134.0,
    rx_rf_khz=11000000,
    rx_lo_mhz=9750,
    rx_polar=0,
    receiver_mode=ManualGeoMode.DETECTOR,
    symbol_rate_sps=20000000,
    search_khz=200,
    roll_percent=35,
)


def test_manual_geo_request_and_report_golden_fields() -> None:
    target = replace(_CONFIG, tx_rf_khz=14000000, tx_lo_mhz=12800, tx_modem=1)
    request = build_service_apply_manual_geo(0x12345678, target)
    config = struct.pack("<fIIIHBBB", 134.0, 11000000, 9750, 20000000, 200, 0, 1, 35)
    tx = struct.pack("<IHB", 14000000, 12800, 1)
    assert request[3] == CmdType.SERVICE_CONTROL_REQUEST
    assert request[6:-3] == bytes.fromhex("017856341206") + config + tx

    payload = struct.pack("<BIIB", 1, 4000, 0x12345678, 0xFF) + config + b"\x14\x00" + tx
    report, = FrameReceiverV2().feed(build_frame(0x2E, payload))
    assert report == ServiceManualGeoStatus(
        1, 4000, 0x12345678, target, 20, True, True, True, True, True, True, True, True,
    )
    assert report.config.if_khz == 1250000

    with pytest.raises(CodecError):
        decode_service_manual_geo_status(payload[:-1])


def test_manual_geo_tx_scope_is_encoded_without_changing_afd01() -> None:
    enable = build_service_set_manual_geo_tx(0x12345678, 0x23456789, True)
    disable = build_service_set_manual_geo_tx(0x12345678, 0x23456789, False)
    assert enable[6:-3] == bytes.fromhex("0178563412038967452301")
    assert disable[6:-3] == bytes.fromhex("0178563412038967452300")
    assert build_service_set_tx_enable(0x12345678, True)[6:-3] == bytes.fromhex("01785634120301")
    with pytest.raises(CodecError):
        build_service_set_manual_geo_tx(0x12345678, 0, True)


@pytest.mark.parametrize(
    ("mode", "symbol_rate", "search"),
    (
        (ManualGeoMode.DVB, 20300001, 0),
        (ManualGeoMode.BEACON, 0, 245),
    ),
)
def test_manual_geo_basic_dvb_and_beacon_omit_inactive_fields(mode, symbol_rate, search) -> None:
    config = replace(
        _CONFIG, receiver_mode=mode, symbol_rate_sps=symbol_rate, search_khz=search, roll_percent=0
    )
    payload = build_service_apply_manual_geo(7, config)[6:-3]
    assert payload == struct.pack(
        "<BIBfIIIHBBBIHB", 1, 7, 6, 134.0, 11000000, 9750, symbol_rate, search, 0, mode, 0, 0, 0, 0
    )


@pytest.mark.parametrize(
    "changes",
    (
        {"sat_lon_deg": float("nan")},
        {"rx_lo_mhz": 10750},
        {"rx_rf_khz": 10700000},
        {"symbol_rate_sps": 40000001},
        {"search_khz": 5001},
        {"roll_percent": 0},
        {"tx_lo_mhz": 12800},
        {"tx_modem": 1},
        {"tx_rf_khz": 14000000, "tx_lo_mhz": 12800, "tx_modem": 2},
        {"tx_rf_khz": 13750000, "tx_lo_mhz": 13050},
        {"tx_rf_khz": 15250000, "tx_lo_mhz": 13050},
        {"receiver_mode": ManualGeoMode.DVB},
        {"receiver_mode": ManualGeoMode.BEACON},
    ),
)
def test_manual_geo_rejects_out_of_range_and_mode_mismatched_fields(changes) -> None:
    with pytest.raises(CodecError):
        build_service_apply_manual_geo(1, replace(_CONFIG, **changes))


@pytest.fixture
def device(qapplication_session):
    profiles = ProfileStore()
    profiles.apply_meta(MetaInfo(2, "0.0.13", "ufd45", "UFD45-TEST"))
    session = DeviceSessionCore(profile_store=profiles)
    sent = []
    session.attach_transport(object(), lambda frame: sent.append(frame) or True)
    store = session.product_store
    store.feed(ServiceIdentity(1, 1, 0x15, "UFD45", "", "0.0.13", "", 9))
    store.feed(ServiceFastState(1, 1, 1, 1, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0))
    return session, sent


def _advertise(session: DeviceSessionCore) -> None:
    session.product_store.feed(
        ServiceCapabilities(
            1, 1, SERVICE_CAPABILITY_MANUAL_GEO, 0, 0, 0, 0, 0, SERVICE_FEATURE_MANUAL_GEO, 0,
        )
    )


def test_manual_geo_capability_and_lease_gate_mutating_requests(device) -> None:
    session, sent = device
    controller = ProductControlController(session)
    outcomes = []
    controller.status_changed.connect(lambda status, _detail: outcomes.append(status))

    assert not controller.request_manual_geo(_CONFIG)
    assert outcomes[-1] is ProductControlStatus.NOT_SUPPORTED
    assert not sent

    _advertise(session)
    owner = object()
    assert session.try_acquire_device_transaction(owner)
    assert not controller.request_manual_geo(_CONFIG)
    assert outcomes[-1] is ProductControlStatus.BUSY
    assert not sent
    assert session.release_device_transaction(owner)


@pytest.mark.parametrize(("mode_value", "age_s"), ((0, 0.0), (1, 2.0)))
def test_manual_geo_apply_and_tx_require_fresh_manual_mode_even_with_active_target(device, mode_value, age_s) -> None:
    session, sent = device
    _advertise(session)
    controller = ProductControlController(session)
    outcomes = []
    controller.status_changed.connect(lambda status, _detail: outcomes.append(status))
    store = session.product_store
    config = replace(_CONFIG, tx_rf_khz=14000000, tx_lo_mhz=12800)
    record = ServiceManualGeoStatus(
        1, 2, 21, config, 20, True, True, True, True, tx_applied=True, tx_state_valid=True,
    )
    store.feed(record)
    store.feed(
        ServiceFastState(1, 2, 1, mode_value, 0, False, 0, 0, False, 0, 0, 0, 0, 0, 0),
        received_monotonic=time.monotonic() - age_s,
    )
    assert not controller.request_manual_geo(config)
    scope = session.device_scope()
    assert not controller.request_manual_geo_tx(True, confirmed_scope=scope, target_request_id=21)
    assert not controller.request_manual_geo_tx(False, confirmed_scope=scope, target_request_id=21)
    assert outcomes[-3:] == [ProductControlStatus.STATE_NOT_ALLOWED] * 3
    assert not sent


def test_manual_geo_waits_for_exact_fresh_device_readback(device) -> None:
    session, sent = device
    _advertise(session)
    controller = ProductControlController(session)
    outcomes = []
    controller.status_changed.connect(lambda status, _detail: outcomes.append(status))
    store = session.product_store
    store.feed(ServiceManualGeoStatus(1, 80, 0, None, 0, False, False, False, False))

    assert controller.request_manual_geo(_CONFIG)
    assert len(sent) == 1
    request_id = controller.pending.request_id
    applied = ServiceManualGeoStatus(1, 100, request_id, _CONFIG, 20, True, False, False, False)
    store.feed(applied)
    assert outcomes[-1] is ProductControlStatus.WAITING_RESPONSE

    store.feed(ServiceControlResponse(1, request_id, ServiceControlOp.APPLY_MANUAL_GEO, 0, 0, 0, 0, 0, 0, 0, False))
    assert outcomes[-1] is ProductControlStatus.WAITING_READBACK
    for record in (
        replace(applied, timestamp=100),
        replace(applied, timestamp=90),
        replace(applied, timestamp=101, request_id=request_id + 1),
        replace(applied, timestamp=102, applied=False),
        replace(applied, timestamp=103, config=replace(_CONFIG, search_khz=201)),
    ):
        store.feed(record)
        assert outcomes[-1] is ProductControlStatus.WAITING_READBACK

    store.feed(replace(applied, timestamp=104))
    assert outcomes[-1] is ProductControlStatus.APPLIED
    assert controller.pending is None
    assert not session.device_transaction_active

    store.begin_telemetry_epoch()
    assert store.manual_geo_status_record is None
