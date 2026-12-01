"""Typed fixture-attitude telemetry shared by recorders and fixture UI."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from enum import Enum
import math
import time
from typing import Literal, Mapping, Optional, Union
from uuid import uuid4

from PySide6.QtCore import QObject, Signal


FIXTURE_ATTITUDE_SCHEMA = "fixture_attitude_sample/v1"
_REFERENCE_MAX_AGE_NS = 3_000_000_000
_ReferenceMissing = Literal["hidden", "waiting", "disconnected"]
# 这些软件门限用于识别同一连接的新鲜、稳定样本，现场运动准入需单独确认。
# 现场 MS-6222 曾配置为 GNSS 1 Hz。固定测站允许一个周期及接收抖动。
_GEO_PAIR_MAX_SKEW_NS = 1_500_000_000
_GEO_STABLE_WINDOW_NS = 500_000_000
_GEO_STABLE_MAX_GAP_NS = 200_000_000
_GEO_STABLE_MIN_SAMPLES = 5
_GEO_STABLE_SPREAD_DEG = 0.2


def _reference_sample_is_stale(host_monotonic_ns: int, now_ns: int | None) -> bool:
    now = time.monotonic_ns() if now_ns is None else now_ns
    return now - host_monotonic_ns > _REFERENCE_MAX_AGE_NS


class FixtureAttitudeSource(str, Enum):
    PLATFORM_TARGET = "platform_target_attitude"
    MS6222_RELATIVE = "ms6222_relative_attitude"
    MS6222_TRUE_HEADING = "ms6222_true_heading"


@dataclass(frozen=True)
class FixtureAttitudeSample:
    source: FixtureAttitudeSource
    host_monotonic_ns: int
    host_wall_time_ns: int
    roll_deg: Optional[float] = None
    pitch_deg: Optional[float] = None
    yaw_deg: Optional[float] = None
    valid: bool = True
    invalid_reason: str = ""
    quality: Mapping[str, object] = field(default_factory=dict)
    fixture_profile_id: str = ""
    fixture_profile_sha256: str = ""
    calibration_id: str = ""
    control_session_id: str = ""
    sample_id: str = field(default_factory=lambda: uuid4().hex)

    def __post_init__(self) -> None:
        if int(self.host_monotonic_ns) <= 0 or int(self.host_wall_time_ns) <= 0:
            raise ValueError("fixture attitude timestamps must be positive")
        values = (self.roll_deg, self.pitch_deg, self.yaw_deg)
        if any(value is not None and not math.isfinite(float(value)) for value in values):
            raise ValueError("fixture attitude values must be finite")
        if self.valid and self.source is not FixtureAttitudeSource.MS6222_TRUE_HEADING:
            if any(value is None for value in values):
                raise ValueError("valid relative attitude requires roll, pitch and yaw")
        if self.valid and self.source is FixtureAttitudeSource.MS6222_TRUE_HEADING:
            if self.yaw_deg is None:
                raise ValueError("valid true heading requires yaw")
        if not self.valid and not str(self.invalid_reason).strip():
            raise ValueError("invalid fixture attitude requires a reason")

    def metadata_event(self) -> dict[str, object]:
        return {
            "schema": FIXTURE_ATTITUDE_SCHEMA,
            "sample_id": self.sample_id,
            "source": self.source.value,
            "host_monotonic_ns": int(self.host_monotonic_ns),
            "host_wall_time_ns": int(self.host_wall_time_ns),
            "roll_deg": self.roll_deg,
            "pitch_deg": self.pitch_deg,
            "yaw_deg": self.yaw_deg,
            "valid": bool(self.valid),
            "invalid_reason": str(self.invalid_reason),
            "quality": dict(self.quality),
            "fixture_profile_id": str(self.fixture_profile_id),
            "fixture_profile_sha256": str(self.fixture_profile_sha256),
            "calibration_id": str(self.calibration_id),
            "control_session_id": str(self.control_session_id),
        }


@dataclass(frozen=True)
class ReferenceAttitudeSample:
    host_monotonic_ns: int
    angles: tuple[float, float, float]
    valid: bool
    gnss_state: int
    roll_std_deg: float | None = None
    pitch_std_deg: float | None = None
    yaw_std_deg: float | None = None


@dataclass(frozen=True)
class ReferenceAttitudeReadout:
    status: Union[_ReferenceMissing, Literal["stale", "invalid", "valid"]]
    angles: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class ReferencePositionSample:
    host_monotonic_ns: int
    position: tuple[float, float, float]
    fix_sign: int
    status: Literal["no_fix", "unknown_fix", "invalid", "valid"]
    yaw_sign: int | None = None
    heading_std_deg: float | None = None


@dataclass(frozen=True)
class ReferencePositionReadout:
    status: Union[_ReferenceMissing, Literal["stale", "no_fix", "unknown_fix", "invalid", "valid"]]
    position: tuple[float, float, float] | None = None
    fix_sign: int | None = None


@dataclass(frozen=True, eq=False)
class ReferenceConnection:
    """Opaque identity for the current MS-6222 serial connection."""

    generation: int


class GeoReferenceStatus(str, Enum):
    READY = "ready"
    CONNECTION_CHANGED = "connection_changed"
    WAITING_ATTITUDE = "waiting_attitude"
    WAITING_POSITION = "waiting_position"
    ATTITUDE_STALE = "attitude_stale"
    POSITION_STALE = "position_stale"
    ATTITUDE_INVALID = "attitude_invalid"
    POSITION_INVALID = "position_invalid"
    STREAMS_UNSYNCHRONIZED = "streams_unsynchronized"
    HEADING_QUALITY_INVALID = "heading_quality_invalid"
    WAITING_STABLE_ATTITUDE = "waiting_stable_attitude"
    ATTITUDE_UNSTABLE = "attitude_unstable"


@dataclass(frozen=True)
class GeoReferenceSnapshot:
    status: GeoReferenceStatus
    connection: ReferenceConnection | None = None
    attitude: ReferenceAttitudeSample | None = None
    position: ReferencePositionSample | None = None


@dataclass(frozen=True)
class GeoStableAttitude:
    status: GeoReferenceStatus
    samples: tuple[ReferenceAttitudeSample, ...] = ()


def _geo_attitude_valid(sample: ReferenceAttitudeSample) -> bool:
    roll, pitch, _yaw = sample.angles
    return sample.valid and -180 <= roll <= 180 and -90 <= pitch <= 90


def _heading_std_valid(std_deg: float | None, limit_deg: float) -> bool:
    return std_deg is not None and math.isfinite(std_deg) and 0 <= std_deg < limit_deg


def _geo_position_heading_valid(sample: ReferencePositionSample, limit_deg: float) -> bool:
    return (
        sample.status == "valid"
        and sample.yaw_sign == 1
        and (sample.heading_std_deg is None or _heading_std_valid(sample.heading_std_deg, limit_deg))
    )


def _geo_heading_quality_valid(
    attitude: ReferenceAttitudeSample, position: ReferencePositionSample, limit_deg: float,
) -> bool:
    return (
        math.isfinite(limit_deg)
        and _heading_std_valid(attitude.yaw_std_deg, limit_deg)
        and _geo_position_heading_valid(position, limit_deg)
    )


class FixtureTelemetryBus(QObject):
    """Publish immutable fixture facts without giving UI access to recorders."""

    sample_published = Signal(object)

    def __init__(self, parent: Optional[QObject] = None, *, ms_rate_hz: float = 50.0) -> None:
        super().__init__(parent)
        self._minimum_ms_interval_ns = int(1_000_000_000 / max(1.0, ms_rate_hz))
        self._last_ms_ns: dict[FixtureAttitudeSource, int] = {}
        self._last_valid: dict[FixtureAttitudeSource, bool] = {}
        self._reference_seen = False
        self._reference_connected = False
        self._reference_raw: ReferenceAttitudeSample | None = None
        self._reference_position: ReferencePositionSample | None = None
        self._reference_source: object | None = None
        self._reference_generation = 0
        self._reference_connection: ReferenceConnection | None = None
        self._geo_attitudes: deque[ReferenceAttitudeSample] = deque(maxlen=1024)
        self._geo_positions: deque[ReferencePositionSample] = deque(maxlen=256)

    def set_reference_connected(
        self, connected: bool, *, source: object | None = None,
    ) -> ReferenceConnection | None:
        if self._reference_connected and source is not self._reference_source:
            return None
        self._reference_seen = True
        self._reference_connected = bool(connected)
        self._reference_source = source if connected else None
        self._reference_connection = None
        self._reference_raw = None
        self._reference_position = None
        self._geo_attitudes.clear()
        self._geo_positions.clear()
        self._last_ms_ns.clear()
        self._last_valid.clear()
        if connected and source is not None:
            self._reference_generation += 1
            self._reference_connection = ReferenceConnection(self._reference_generation)
        return self._reference_connection

    def publish_reference_attitude(
        self, *, host_monotonic_ns: int, roll_deg: float, pitch_deg: float,
        yaw_deg: float, gnss_state: int, connection: ReferenceConnection | None = None,
        roll_std_deg: float | None = None, pitch_std_deg: float | None = None,
        yaw_std_deg: float | None = None,
    ) -> None:
        if not self._reference_connected or connection is not self._reference_connection:
            return
        if connection is not None and self._reference_raw is not None:
            if host_monotonic_ns < self._reference_raw.host_monotonic_ns:
                return
        angles = (roll_deg, pitch_deg, yaw_deg)
        sample = ReferenceAttitudeSample(
            host_monotonic_ns=host_monotonic_ns,
            angles=angles,
            valid=gnss_state in {1, 3} and all(math.isfinite(v) for v in angles),
            gnss_state=gnss_state,
            roll_std_deg=roll_std_deg,
            pitch_std_deg=pitch_std_deg,
            yaw_std_deg=yaw_std_deg,
        )
        self._reference_raw = sample
        if connection is not None:
            self._geo_attitudes.append(sample)

    def reference_readout(self, *, now_ns: int | None = None) -> ReferenceAttitudeReadout:
        sample = self._reference_raw
        if sample is None:
            return ReferenceAttitudeReadout(self._reference_missing_status())
        if _reference_sample_is_stale(sample.host_monotonic_ns, now_ns):
            return ReferenceAttitudeReadout("stale")
        if not sample.valid:
            return ReferenceAttitudeReadout("invalid")
        return ReferenceAttitudeReadout("valid", angles=sample.angles)

    def publish_reference_position(
        self, *, host_monotonic_ns: int, latitude_deg: float, longitude_deg: float,
        altitude_m: float, fix_sign: int, connection: ReferenceConnection | None = None,
        yaw_sign: int | None = None, heading_std_deg: float | None = None,
    ) -> None:
        if not self._reference_connected or connection is not self._reference_connection:
            return
        if connection is not None and self._reference_position is not None:
            if host_monotonic_ns < self._reference_position.host_monotonic_ns:
                return
        if fix_sign == 0:
            status = "no_fix"
        elif not 1 <= fix_sign <= 7:
            status = "unknown_fix"
        elif -90 <= latitude_deg <= 90 and -180 <= longitude_deg <= 180 and math.isfinite(altitude_m):
            status = "valid"
        else:
            status = "invalid"
        sample = ReferencePositionSample(
            host_monotonic_ns, (latitude_deg, longitude_deg, altitude_m), fix_sign, status,
            yaw_sign, heading_std_deg,
        )
        self._reference_position = sample
        if connection is not None:
            self._geo_positions.append(sample)

    def reference_position_readout(self, *, now_ns: int | None = None) -> ReferencePositionReadout:
        sample = self._reference_position
        if sample is None:
            return ReferencePositionReadout(self._reference_missing_status())
        if _reference_sample_is_stale(sample.host_monotonic_ns, now_ns):
            return ReferencePositionReadout("stale")
        return ReferencePositionReadout(
            sample.status,
            position=sample.position if sample.status == "valid" else None,
            fix_sign=sample.fix_sign,
        )

    def _reference_missing_status(self) -> _ReferenceMissing:
        if not self._reference_seen:
            return "hidden"
        if not self._reference_connected:
            return "disconnected"
        return "waiting"

    def geo_reference_snapshot(
        self, connection: ReferenceConnection | None, *, now_ns: int | None = None,
        max_heading_std_deg: float = 1.0,
    ) -> GeoReferenceSnapshot:
        """读取同连接的姿态和定位，独立返回双天线航向准入结果。"""

        status = GeoReferenceStatus
        if connection is None or connection is not self._reference_connection:
            return GeoReferenceSnapshot(status.CONNECTION_CHANGED)
        now = time.monotonic_ns() if now_ns is None else now_ns
        attitude = self._reference_raw
        position = self._reference_position
        if attitude is None:
            return GeoReferenceSnapshot(status.WAITING_ATTITUDE, connection)
        if position is None:
            return GeoReferenceSnapshot(status.WAITING_POSITION, connection)
        if not 0 <= now - attitude.host_monotonic_ns <= _REFERENCE_MAX_AGE_NS:
            return GeoReferenceSnapshot(status.ATTITUDE_STALE, connection)
        if not 0 <= now - position.host_monotonic_ns <= _REFERENCE_MAX_AGE_NS:
            return GeoReferenceSnapshot(status.POSITION_STALE, connection)
        if not _geo_attitude_valid(attitude):
            return GeoReferenceSnapshot(status.ATTITUDE_INVALID, connection)
        if position.status != "valid":
            return GeoReferenceSnapshot(status.POSITION_INVALID, connection)
        if abs(position.host_monotonic_ns - attitude.host_monotonic_ns) > _GEO_PAIR_MAX_SKEW_NS:
            return GeoReferenceSnapshot(status.STREAMS_UNSYNCHRONIZED, connection, attitude, position)
        if not _geo_heading_quality_valid(attitude, position, max_heading_std_deg):
            return GeoReferenceSnapshot(status.HEADING_QUALITY_INVALID, connection, attitude, position)
        return GeoReferenceSnapshot(status.READY, connection, attitude, position)

    def geo_stable_attitude(
        self, connection: ReferenceConnection | None, *, after_ns: int, now_ns: int | None = None,
        max_heading_std_deg: float = 1.0,
    ) -> GeoStableAttitude:
        """取反馈后的连续 500 ms，至少 5 个时间戳，最大相邻间隔 200 ms。

        三轴峰峰值各不超过 0.2°，角度差按圆周计算，双天线航向证据覆盖窗口。
        """

        status = GeoReferenceStatus
        now = time.monotonic_ns() if now_ns is None else now_ns
        snapshot = self.geo_reference_snapshot(
            connection, now_ns=now, max_heading_std_deg=max_heading_std_deg,
        )
        if snapshot.status is not status.READY:
            return GeoStableAttitude(snapshot.status)
        samples: list[ReferenceAttitudeSample] = []
        distinct_stamps: set[int] = set()
        for sample in reversed(self._geo_attitudes):
            stamp = sample.host_monotonic_ns
            if stamp <= after_ns or stamp < now - _REFERENCE_MAX_AGE_NS:
                break
            if samples and samples[-1].host_monotonic_ns - stamp > _GEO_STABLE_MAX_GAP_NS:
                break
            if not _geo_attitude_valid(sample) or not _heading_std_valid(sample.yaw_std_deg, max_heading_std_deg):
                break
            samples.append(sample)
            distinct_stamps.add(stamp)
            if (
                samples[0].host_monotonic_ns - stamp >= _GEO_STABLE_WINDOW_NS
                and len(distinct_stamps) >= _GEO_STABLE_MIN_SAMPLES
            ):
                break
        if not samples or now - samples[0].host_monotonic_ns > _GEO_STABLE_MAX_GAP_NS:
            return GeoStableAttitude(status.WAITING_STABLE_ATTITUDE)
        start_ns = samples[-1].host_monotonic_ns
        end_ns = samples[0].host_monotonic_ns
        if end_ns - start_ns < _GEO_STABLE_WINDOW_NS or len(distinct_stamps) < _GEO_STABLE_MIN_SAMPLES:
            return GeoStableAttitude(status.WAITING_STABLE_ATTITUDE)
        if not self._geo_heading_window_valid(start_ns, end_ns, max_heading_std_deg):
            return GeoStableAttitude(status.WAITING_STABLE_ATTITUDE)
        for axis in range(3):
            anchor = samples[0].angles[axis]
            offsets = [((sample.angles[axis] - anchor + 180.0) % 360.0) - 180.0 for sample in samples]
            if max(offsets) - min(offsets) > _GEO_STABLE_SPREAD_DEG:
                return GeoStableAttitude(status.ATTITUDE_UNSTABLE)
        return GeoStableAttitude(status.READY, tuple(reversed(samples)))

    def _geo_heading_window_valid(self, start_ns: int, end_ns: int, limit_deg: float) -> bool:
        previous_ns = None
        for position in self._geo_positions:
            stamp = position.host_monotonic_ns
            if stamp <= start_ns:
                previous_ns = stamp if _geo_position_heading_valid(position, limit_deg) else None
                continue
            if previous_ns is None or not _geo_position_heading_valid(position, limit_deg):
                return False
            if stamp - previous_ns > _GEO_PAIR_MAX_SKEW_NS:
                return False
            if stamp >= end_ns:
                return True
            previous_ns = stamp
        return previous_ns is not None and end_ns - previous_ns <= _GEO_PAIR_MAX_SKEW_NS

    def publish(self, sample: FixtureAttitudeSample) -> bool:
        if sample.source in {
            FixtureAttitudeSource.MS6222_RELATIVE,
            FixtureAttitudeSource.MS6222_TRUE_HEADING,
        }:
            previous_ns = self._last_ms_ns.get(sample.source, 0)
            previous_valid = self._last_valid.get(sample.source)
            if (
                previous_valid == sample.valid
                and sample.host_monotonic_ns - previous_ns < self._minimum_ms_interval_ns
            ):
                return False
            self._last_ms_ns[sample.source] = sample.host_monotonic_ns
            self._last_valid[sample.source] = sample.valid
        self.sample_published.emit(sample)
        return True

    @staticmethod
    def now(
        source: FixtureAttitudeSource,
        **values,
    ) -> FixtureAttitudeSample:
        return FixtureAttitudeSample(
            source=source,
            host_monotonic_ns=time.monotonic_ns(),
            host_wall_time_ns=time.time_ns(),
            **values,
        )


__all__ = [
    "FIXTURE_ATTITUDE_SCHEMA",
    "FixtureAttitudeSample",
    "FixtureAttitudeSource",
    "FixtureTelemetryBus",
    "GeoReferenceSnapshot",
    "GeoReferenceStatus",
    "GeoStableAttitude",
    "ReferenceConnection",
]
