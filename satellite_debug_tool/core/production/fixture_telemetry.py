"""Typed fixture-attitude telemetry shared by recorders and fixture UI."""

from __future__ import annotations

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


@dataclass(frozen=True)
class ReferencePositionReadout:
    status: Union[_ReferenceMissing, Literal["stale", "no_fix", "unknown_fix", "invalid", "valid"]]
    position: tuple[float, float, float] | None = None
    fix_sign: int | None = None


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

    def set_reference_connected(self, connected: bool) -> None:
        self._reference_seen = True
        self._reference_connected = bool(connected)
        self._reference_raw = None
        self._reference_position = None
        self._last_ms_ns.clear()
        self._last_valid.clear()

    def publish_reference_attitude(
        self, *, host_monotonic_ns: int, roll_deg: float, pitch_deg: float,
        yaw_deg: float, gnss_state: int,
    ) -> None:
        if not self._reference_connected:
            return
        angles = (roll_deg, pitch_deg, yaw_deg)
        self._reference_raw = ReferenceAttitudeSample(
            host_monotonic_ns, angles,
            gnss_state in {1, 3} and all(math.isfinite(v) for v in angles),
        )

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
        altitude_m: float, fix_sign: int,
    ) -> None:
        if not self._reference_connected:
            return
        if fix_sign == 0:
            status = "no_fix"
        elif not 1 <= fix_sign <= 7:
            status = "unknown_fix"
        elif -90 <= latitude_deg <= 90 and -180 <= longitude_deg <= 180 and math.isfinite(altitude_m):
            status = "valid"
        else:
            status = "invalid"
        self._reference_position = ReferencePositionSample(
            host_monotonic_ns, (latitude_deg, longitude_deg, altitude_m), fix_sign, status,
        )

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
]
