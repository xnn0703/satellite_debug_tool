"""0x35 wire and device-time scan trail regressions."""

import struct

import pytest

from satellite_debug_tool.core.product import ProductServiceStore
from satellite_debug_tool.core.product import service_store
from satellite_debug_tool.core.protocol import (
    CmdType,
    FrameReceiverV2,
    ServiceFastState,
    ServiceGlobalSweep,
    ServiceHardwareIdentity,
    ServiceIdentity,
    build_frame,
)


def beam(timestamp, azimuth, yaw=0.0, mask=0x7C0):
    return ServiceFastState(
        1, timestamp, mask, 0, 0, False, 0, 0, False,
        0.0, 0.0, yaw, azimuth, 25.0, 0.0,
    )


def test_global_sweep_is_optional_fixed_length_product_frame():
    receiver = FrameReceiverV2()
    command = CmdType.SERVICE_GLOBAL_SWEEP
    assert command == 0x35
    for duration in (0, 52326, 0xFFFFFFFF):
        data = struct.pack("<BII", 1, 0x12345678, duration)
        assert receiver.feed(build_frame(command, data)) == [ServiceGlobalSweep(1, 0x12345678, duration)]
    for malformed in (data[:-1], data + b"\x00", b"\x02" + data[1:]):
        assert receiver.feed(build_frame(command, malformed)) == []
    assert receiver.decode_errors == 3


@pytest.mark.parametrize("product", ("UFD45", "AFD01D"))
def test_global_sweep_uses_full_time_window_at_supported_update_rate(qapplication_session, product):
    store = ProductServiceStore(enforce_stale=False)
    store.feed(ServiceIdentity(1, 0, 0x11, product, "", "", "", 11))
    start = 0xFFFFFF00
    assert store.feed(ServiceGlobalSweep(1, start, 200000))
    for index in range(6201):
        assert store.feed(beam((start + index * 50) & 0xFFFFFFFF, index % 360, yaw=index % 200))

    # 300 s retains 6001 unique timestamps at 20 Hz, including the left boundary.
    trail = store.beam_trail()
    assert len(trail) == 6001
    assert trail[0][:2] == (200, 25.0)
    assert trail[-1][:2] == (80, 25.0)
    if product == "AFD01D":
        assert trail[1][2:] == (0.0, 0.0, 1)

    report_time = (start + 6200 * 50) & 0xFFFFFFFF
    assert not store.feed(ServiceGlobalSweep(1, start, 1000))
    assert store.feed(ServiceGlobalSweep(1, report_time, 4000))
    assert len(store.beam_trail()) == 121
    assert store.feed(ServiceGlobalSweep(1, report_time + 1, 0))
    if product == "UFD45":
        assert len(store.beam_trail()) == 101
    else:
        assert store.beam_trail() is None


@pytest.mark.parametrize("product", ("UFD45", "AFD01A"))
def test_global_sweep_current_session_quality_and_fallback(qapplication_session, monkeypatch, product):
    now = 100.0
    monkeypatch.setattr(service_store.time, "monotonic", lambda: now)
    store = ProductServiceStore()
    store.feed(ServiceIdentity(1, 0, 0x11, product, "", "", "", 11))
    legacy = () if product == "UFD45" else None
    assert store.beam_trail() == legacy

    store.feed(ServiceHardwareIdentity(1, 0, 1, (1, 2, 3), b"\x00" * 6, 0))
    assert store.feed(ServiceGlobalSweep(1, 100, 40000))
    store.feed(beam(100, 1.0))
    store.feed(beam(200, 1.0, yaw=5.0))
    assert len(store.beam_trail()) == (1 if product == "UFD45" else 2)

    # Losing either beam angle clears points on both devices.
    store.feed(beam(300, 2.0, mask=0x3C0))
    assert store.beam_trail() == ()
    store.feed(beam(400, 3.0))
    now += 1.1
    assert store.beam_trail() == ()
    store.feed(beam(500, 4.0))
    assert len(store.beam_trail()) == 1

    # A same-model replacement cannot inherit a report or a beam direction.
    store.feed(ServiceHardwareIdentity(1, 502, 1, (4, 5, 6), b"\x00" * 6, 0))
    assert store.beam_trail() == legacy
    store.feed(ServiceGlobalSweep(1, 510, 30000))
    store.feed(beam(600, 5.0))
    now += 3.1
    store.feed(beam(700, 6.0))
    expected = ((6.0, 25.0),) if product == "UFD45" else None
    assert store.beam_trail() == expected
    store.begin_telemetry_epoch()
    assert store.beam_trail() == legacy
    assert store.feed(ServiceGlobalSweep(1, 10, 7000))
    assert store.feed(beam(20, 7.0))
    assert len(store.beam_trail()) == 1


def test_afd01_overview_switches_between_legacy_and_device_time_trail(qapplication_session):
    from satellite_debug_tool.tests.test_customer_overview_view import _LiveDouble, _SettingsDouble
    from satellite_debug_tool.ui.customer_overview_view import CustomerOverviewView

    live = _LiveDouble()
    live.products.feed(ServiceIdentity(1, 0, 0x11, "AFD01C", "", "", "", 8))
    view = CustomerOverviewView(live, _SettingsDouble(), enable_3d=True)
    try:
        live.products.feed(beam(100, 0.0))
        view.refresh()
        attitude = view._attitude
        assert attitude._scan_trail.maxlen == 300
        assert len(attitude._scan_trail) == 1

        live.products.feed(ServiceGlobalSweep(1, 100, 22000))
        live.products.feed(beam(200, 0.0))
        live.products.feed(beam(300, 0.0, yaw=90.0))
        view.refresh()
        assert not attitude._scan_trail
        assert len(attitude._trail_line.pos) == 2
        assert attitude._trail_line.pos[0][1] < -1.0
        assert attitude._trail_line.pos[1][0] < -1.0

        live.products.feed(ServiceGlobalSweep(1, 400, 0))
        view.refresh()
        assert len(attitude._scan_trail) == 1
        assert len(attitude._trail_line.pos) == 0
    finally:
        view.deleteLater()
