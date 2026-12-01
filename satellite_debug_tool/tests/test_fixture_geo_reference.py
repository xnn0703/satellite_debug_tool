"""M75 摇摆台 GEO 对星的 MS-6222 源绑定和反馈后参考样本。"""

import pytest

from satellite_debug_tool.core.production.fixture_telemetry import FixtureTelemetryBus, GeoReferenceStatus


_ORIGIN_NS = 10_000_000_000


def _stamp(ms: int) -> int:
    return _ORIGIN_NS + ms * 1_000_000


def _ins(bus, connection, ms, *, yaw=359.9, yaw_std=0.04, gnss_state=3):
    bus.publish_reference_attitude(
        host_monotonic_ns=_stamp(ms), connection=connection,
        roll_deg=-2.5, pitch_deg=1.25, yaw_deg=yaw, gnss_state=gnss_state,
        roll_std_deg=0.02, pitch_std_deg=0.03, yaw_std_deg=yaw_std,
    )


def _gnss(bus, connection, ms, *, fix_sign=4, yaw_sign=1, heading_std=0.05):
    bus.publish_reference_position(
        host_monotonic_ns=_stamp(ms), connection=connection,
        latitude_deg=32.0603, longitude_deg=118.7969, altitude_m=20.0,
        fix_sign=fix_sign, yaw_sign=yaw_sign, heading_std_deg=heading_std,
    )


def test_geo_snapshot_requires_current_serial_identity_and_independent_fresh_streams():
    bus = FixtureTelemetryBus()
    owner = object()
    old = bus.set_reference_connected(True, source=owner)
    assert bus.geo_reference_snapshot(old, now_ns=_stamp(0)).status is GeoReferenceStatus.WAITING_ATTITUDE
    _ins(bus, old, 0)
    assert bus.geo_reference_snapshot(old, now_ns=_stamp(0)).status is GeoReferenceStatus.WAITING_POSITION
    _gnss(bus, old, 0)
    assert bus.geo_reference_snapshot(old, now_ns=_stamp(0)).status is GeoReferenceStatus.READY

    bus.set_reference_connected(False, source=object())
    assert bus.geo_reference_snapshot(old, now_ns=_stamp(0)).status is GeoReferenceStatus.READY
    bus.set_reference_connected(False, source=owner)
    current = bus.set_reference_connected(True, source=owner)
    assert current.generation == old.generation + 1
    _ins(bus, old, 100)
    _gnss(bus, old, 100)
    _ins(bus, None, 100)
    assert bus.geo_reference_snapshot(old, now_ns=_stamp(100)).status is GeoReferenceStatus.CONNECTION_CHANGED
    assert bus.geo_reference_snapshot(current, now_ns=_stamp(100)).status is GeoReferenceStatus.WAITING_ATTITUDE
    _ins(bus, current, 100)
    _gnss(bus, current, 1601)
    waiting = bus.geo_reference_snapshot(current, now_ns=_stamp(1601))
    assert waiting.status is GeoReferenceStatus.STREAMS_UNSYNCHRONIZED
    assert waiting.connection is current and waiting.attitude is not None and waiting.position is not None
    _ins(bus, current, 1601)
    _ins(bus, current, 99, yaw=90.0)
    result = bus.geo_reference_snapshot(current, now_ns=_stamp(1601))
    assert result.status is GeoReferenceStatus.READY
    assert result.connection is current
    assert result.attitude.angles == (-2.5, 1.25, 359.9)
    assert (result.attitude.roll_std_deg, result.attitude.pitch_std_deg, result.attitude.yaw_std_deg) == (
        0.02, 0.03, 0.04,
    )
    assert result.position.position == (32.0603, 118.7969, 20.0)
    assert result.attitude.host_monotonic_ns == result.position.host_monotonic_ns == _stamp(1601)
    _ins(bus, current, 4702)
    assert bus.geo_reference_snapshot(current, now_ns=_stamp(4702)).status is GeoReferenceStatus.POSITION_STALE
    _gnss(bus, current, 7803)
    assert bus.geo_reference_snapshot(current, now_ns=_stamp(7803)).status is GeoReferenceStatus.ATTITUDE_STALE


@pytest.mark.parametrize(("yaw_std", "yaw_sign", "heading_std"), [
    (None, 1, 0.05), (1.0, 1, 0.05), (-0.01, 1, 0.05),
    (0.04, 2, 0.05), (0.04, None, 0.05), (0.04, 1, float("nan")), (0.04, 1, 1.1),
])
def test_geo_snapshot_allows_geometry_with_unqualified_heading(yaw_std, yaw_sign, heading_std):
    bus = FixtureTelemetryBus()
    connection = bus.set_reference_connected(True, source=object())
    _ins(bus, connection, 0, yaw_std=yaw_std)
    _gnss(bus, connection, 0, yaw_sign=yaw_sign, heading_std=heading_std)
    readout = bus.geo_reference_snapshot(connection, now_ns=_stamp(0))
    assert readout.status is GeoReferenceStatus.HEADING_QUALITY_INVALID
    assert readout.attitude.angles[2] == 359.9
    assert readout.position.fix_sign == 4
    assert bus.geo_stable_attitude(
        connection, after_ns=_stamp(-100), now_ns=_stamp(0),
    ).status is GeoReferenceStatus.HEADING_QUALITY_INVALID


def test_geo_stability_requires_ordered_feedback_samples_and_circular_heading():
    bus = FixtureTelemetryBus()
    connection = bus.set_reference_connected(True, source=object())
    _gnss(bus, connection, 0)
    for ms, yaw in ((0, 359.95), (100, 0.05), (200, 359.95), (300, 0.05), (400, 359.95), (500, 0.05)):
        _ins(bus, connection, ms, yaw=yaw)
    _gnss(bus, connection, 500)
    result = bus.geo_stable_attitude(connection, after_ns=_stamp(0), now_ns=_stamp(500))
    assert result.status is GeoReferenceStatus.WAITING_STABLE_ATTITUDE
    _ins(bus, connection, 600, yaw=359.95)
    _gnss(bus, connection, 600)
    result = bus.geo_stable_attitude(connection, after_ns=_stamp(0), now_ns=_stamp(600))
    assert result.status is GeoReferenceStatus.READY
    assert tuple(sample.host_monotonic_ns for sample in result.samples) == tuple(
        _stamp(ms) for ms in range(100, 601, 100)
    )
    _ins(bus, connection, 700, yaw=2.0)
    assert bus.geo_stable_attitude(
        connection, after_ns=_stamp(0), now_ns=_stamp(700),
    ).status is GeoReferenceStatus.ATTITUDE_UNSTABLE
    _ins(bus, connection, 950, yaw=0.0)
    _gnss(bus, connection, 950)
    assert bus.geo_stable_attitude(
        connection, after_ns=_stamp(0), now_ns=_stamp(950),
    ).status is GeoReferenceStatus.WAITING_STABLE_ATTITUDE


def test_geo_stability_rejects_heading_dropout_between_good_packets():
    bus = FixtureTelemetryBus()
    connection = bus.set_reference_connected(True, source=object())
    _gnss(bus, connection, 0, heading_std=None)
    _gnss(bus, connection, 250, yaw_sign=2)
    _gnss(bus, connection, 300)
    _gnss(bus, connection, 600)
    for ms in range(100, 601, 100):
        _ins(bus, connection, ms)
    assert bus.geo_reference_snapshot(connection, now_ns=_stamp(600)).status is GeoReferenceStatus.READY
    assert bus.geo_stable_attitude(
        connection, after_ns=_stamp(0), now_ns=_stamp(600),
    ).status is GeoReferenceStatus.WAITING_STABLE_ATTITUDE


def test_geo_stability_accepts_the_field_one_hz_gnss_stream():
    bus = FixtureTelemetryBus()
    connection = bus.set_reference_connected(True, source=object())
    _gnss(bus, connection, 0)
    _gnss(bus, connection, 1000)
    for ms in range(700, 1301, 100):
        _ins(bus, connection, ms)
    stable = bus.geo_stable_attitude(connection, after_ns=_stamp(700), now_ns=_stamp(1300))
    assert stable.status is GeoReferenceStatus.READY
    assert stable.samples[0].host_monotonic_ns > _stamp(700)
