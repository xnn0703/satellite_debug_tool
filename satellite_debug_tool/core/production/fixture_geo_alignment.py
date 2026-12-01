"""Bounded GEO alignment and single-point path validation for the fixture."""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from enum import Enum
from itertools import product
import math

from satellite_debug_tool.core.motion_platform import (
    MotionPlatformConfig,
    MotionPlatformError,
    PlatformPose,
    solve_actuator_targets,
)
from satellite_debug_tool.core.production.fixture_geo import (
    MountAngles,
    Vector3,
    apply_rotation,
    frd_rotation,
    panel_normal,
)


_AXES = ("roll", "pitch", "yaw")
_COARSE_INTERVALS = 8
_REFINEMENT_STEPS = (1.0, 0.25, 0.0625)
_MAX_PATH_STEP_DEG = 0.25
_MAX_PATH_INTERVALS = 4096
_LENGTH_ROUNDING_MM = 0.005
_ANGLE_TIE_DEG = 1e-7

Angles = tuple[float, float, float]
AngleBounds = tuple[tuple[float, float], ...]


class AlignmentStatus(str, Enum):
    READY = "ready"
    PATH_UNVERIFIED = "path_unverified"
    ALREADY_ALIGNED = "already_aligned"
    NO_IMPROVEMENT = "no_improvement"
    UNREACHABLE = "unreachable"


@dataclass(frozen=True)
class AlignmentEnvelope:
    """Field-qualified low-speed point move on the installed controller.

    The evidence must establish a common monotonic progress parameter for all
    three FRD angles at fixed center translation. It also covers observed
    peak motion rates over this duration and angular travel range.
    The default contract name identifies the supported model; it grants no
    authority to move by itself.
    """

    evidence_id: str
    duration_ms: int
    max_axis_travel_deg: float
    path_margin_mm: float
    interpolation: str = "linear_frd"

    def validate(self, config: MotionPlatformConfig) -> None:
        if self.interpolation != "linear_frd" or not self.evidence_id.strip():
            raise MotionPlatformError("verified linear FRD point-move evidence is required")
        if (
            type(self.duration_ms) is not int
            or not config.minimum_duration_ms <= self.duration_ms <= 65_535
        ):
            raise MotionPlatformError("point-move duration is outside controller limits")
        if not math.isfinite(self.max_axis_travel_deg) or self.max_axis_travel_deg <= 0.0:
            raise MotionPlatformError("point-move angle range must be positive and finite")
        if not math.isfinite(self.path_margin_mm) or self.path_margin_mm < config.target_guard_mm:
            raise MotionPlatformError("point-move leg margin must cover the controller target guard")


@dataclass(frozen=True)
class AlignmentPlan:
    status: AlignmentStatus
    target_pose: PlatformPose | None
    duration_ms: int | None
    current_off_axis_deg: float
    predicted_off_axis_deg: float
    improvement_deg: float
    remaining_leg_margin_mm: float | None = None
    search_resolution_deg: float = _REFINEMENT_STEPS[-1]
    limitation: str = ""


def preflight_alignment_path(
    config: MotionPlatformConfig,
    current_pose: PlatformPose,
    target_pose: PlatformPose,
    envelope: AlignmentEnvelope,
) -> float:
    """Return the lower bound on leg clearance over the qualified path."""

    envelope.validate(config)
    _require_center_translation(config, current_pose)
    _require_center_translation(config, target_pose)
    start = _angles(current_pose)
    delta = tuple(end - value for value, end in zip(start, _angles(target_pose)))
    for axis, travel in zip(_AXES, map(abs, delta)):
        if travel > envelope.max_axis_travel_deg:
            raise MotionPlatformError("point move exceeds the verified angular travel")
        if travel > _axis_travel_limit(config, envelope, axis):
            raise MotionPlatformError(f"point move exceeds the {axis} motion limits")

    angular_travel_deg = sum(map(abs, delta))
    if angular_travel_deg > _MAX_PATH_INTERVALS * _MAX_PATH_STEP_DEG:
        raise MotionPlatformError("point move exceeds the supported path length")
    intervals = max(1, math.ceil(angular_travel_deg / _MAX_PATH_STEP_DEG))
    # Leg-length variation is bounded by top-joint motion. A product of
    # rotations moves a joint by at most radius times the sum of angle changes.
    # Every point is within half a sampling interval of a checked pose.
    half_step_bound_mm = (
        config.geometry.top_diameter_mm / 2.0
        * math.radians(angular_travel_deg) / (2.0 * intervals)
    )
    minimum_margin = math.inf
    # Check the exact target first so an invalid target retains core IK's
    # specific error. Then cover the start and all interior samples.
    for index in (intervals, *range(intervals)):
        if index == intervals:
            sample = target_pose
        else:
            fraction = index / intervals
            sample = _compose_pose(current_pose, tuple(a + fraction * d for a, d in zip(start, delta)))
        targets = solve_actuator_targets(config, sample)
        extensions = targets.extensions_mm
        sampled_margin = min(min(extensions), config.geometry.maximum_extension_mm - max(extensions))
        margin = sampled_margin - _LENGTH_ROUNDING_MM - half_step_bound_mm
        if margin < envelope.path_margin_mm:
            raise MotionPlatformError("point-move path has insufficient leg clearance")
        minimum_margin = min(minimum_margin, margin)
    return minimum_margin


def plan_alignment(
    config: MotionPlatformConfig,
    current_pose: PlatformPose,
    direction_base: Vector3,
    panel_mount: MountAngles,
    envelope: AlignmentEnvelope | None = None,
    *,
    minimum_improvement_deg: float = 0.1,
    alignment_tolerance_deg: float = 0.1,
) -> AlignmentPlan:
    """Search deterministic bounded candidates; a missing envelope allows preview only."""

    _require_center_translation(config, current_pose)
    solve_actuator_targets(config, current_pose)
    thresholds = (minimum_improvement_deg, alignment_tolerance_deg)
    if any(not math.isfinite(value) or not 0.0 <= value <= 180.0 for value in thresholds):
        raise MotionPlatformError("alignment thresholds must be finite angles within 0..180 deg")
    if envelope is not None:
        envelope.validate(config)
    direction = _normalize(direction_base)
    normal = panel_normal(panel_mount)
    start = _angles(current_pose)
    current = _off_axis(start, normal, direction)
    if current <= alignment_tolerance_deg:
        return _plan(AlignmentStatus.ALREADY_ALIGNED, current, current)

    bounds = _bounds(config, start, envelope)
    best = (current, 0.0, start)
    best_margin = None
    checked: set[Angles] = {start}
    geometric_improves = False
    path_rejected = False

    def consider(candidates: Iterable[Angles]) -> None:
        nonlocal best, best_margin, geometric_improves, path_rejected
        ranked = []
        for angles in set(candidates) - checked:
            checked.add(angles)
            off_axis = _off_axis(angles, normal, direction)
            travel = math.dist(angles, start)
            if off_axis < current - _ANGLE_TIE_DEG:
                ranked.append((off_axis, travel, angles))
        geometric_improves = geometric_improves or bool(ranked)
        for score in sorted(ranked, key=_rank):
            if _rank(score) >= _rank(best):
                break
            pose = _compose_pose(current_pose, score[2])
            try:
                solve_actuator_targets(config, pose)
            except MotionPlatformError:
                continue
            margin = None
            if envelope is not None:
                try:
                    margin = preflight_alignment_path(config, current_pose, pose, envelope)
                except MotionPlatformError:
                    path_rejected = True
                    continue
            best = score
            best_margin = margin
            break

    grid = tuple(_axis_grid(current_axis, low, high) for current_axis, (low, high) in zip(start, bounds))
    consider((*product(*grid), *_exact_targets(grid[2], start, normal, direction, bounds)))
    # Refine around the best path-valid candidate at each resolution. Exact
    # pointing solutions are considered alongside local grid points.
    for step in _REFINEMENT_STEPS:
        neighborhood = tuple(
            tuple(_clamp(value + step * i, low, high) for i in range(-4, 5))
            for value, (low, high) in zip(best[2], bounds)
        )
        consider((*product(*neighborhood), *_exact_targets(neighborhood[2], start, normal, direction, bounds)))

    predicted, _, target = best
    if target == start:
        status = AlignmentStatus.UNREACHABLE if geometric_improves else AlignmentStatus.NO_IMPROVEMENT
        limitation = "path_clearance" if path_rejected else "angle_and_leg_limits"
        return _plan(status, current, current, limitation=limitation)
    pose = _compose_pose(current_pose, target)
    if current - predicted < minimum_improvement_deg:
        return _plan(AlignmentStatus.NO_IMPROVEMENT, current, predicted, pose,
                     limitation="reference_uncertainty")
    if envelope is None:
        return _plan(AlignmentStatus.PATH_UNVERIFIED, current, predicted, pose,
                     limitation="path_unverified")
    limitation = "" if predicted <= alignment_tolerance_deg else "bounded_search_residual"
    return _plan(AlignmentStatus.READY, current, predicted, pose, envelope.duration_ms,
                 best_margin, limitation)


def _plan(
    status: AlignmentStatus,
    current: float,
    predicted: float,
    target: PlatformPose | None = None,
    duration_ms: int | None = None,
    margin: float | None = None,
    limitation: str = "",
) -> AlignmentPlan:
    return AlignmentPlan(status, target, duration_ms, current, predicted,
                         current - predicted, margin, limitation=limitation)


def _angles(pose: PlatformPose) -> Angles:
    return pose.roll_deg, pose.pitch_deg, pose.yaw_deg


def _compose_pose(center: PlatformPose, angles: Angles) -> PlatformPose:
    return replace(center, roll_deg=angles[0], pitch_deg=angles[1], yaw_deg=angles[2])


def _require_center_translation(config: MotionPlatformConfig, pose: PlatformPose) -> None:
    pose.validate_finite()
    center = config.center_pose
    if (pose.x_mm, pose.y_mm, pose.z_mm) != (center.x_mm, center.y_mm, center.z_mm):
        raise MotionPlatformError("GEO alignment requires fixed fixture center translation")


def _axis_travel_limit(config: MotionPlatformConfig, envelope: AlignmentEnvelope, axis: str) -> float:
    duration_s = envelope.duration_ms / 1000.0
    limits = [envelope.max_axis_travel_deg]
    velocity = getattr(config, f"{axis}_max_velocity_deg_s")
    acceleration = getattr(config, f"{axis}_max_acceleration_deg_s2")
    if velocity is not None:
        limits.append(velocity * duration_s)
    if acceleration is not None:
        # A rest-to-rest move cannot cover more under this acceleration bound.
        limits.append(acceleration * duration_s**2 / 4.0)
    return min(limits)


def _bounds(config: MotionPlatformConfig, start: Angles, envelope: AlignmentEnvelope | None) -> AngleBounds:
    result = []
    for axis, current in zip(_AXES, start):
        travel = math.inf if envelope is None else _axis_travel_limit(config, envelope, axis)
        absolute = getattr(config, f"{axis}_abs_limit_deg")
        result.append((max(-absolute, current - travel), min(absolute, current + travel)))
    return tuple(result)


def _axis_grid(current: float, low: float, high: float) -> tuple[float, ...]:
    interior = (low + (high - low) * i / _COARSE_INTERVALS for i in range(1, _COARSE_INTERVALS))
    return tuple(sorted({current, low, high, *interior}))


def _normalize(vector: Vector3) -> Vector3:
    if len(vector) != 3 or not all(math.isfinite(value) for value in vector):
        raise MotionPlatformError("GEO direction must be a finite three-dimensional vector")
    length = math.hypot(*vector)
    if not math.isfinite(length) or length == 0.0:
        raise MotionPlatformError("GEO direction must have a finite positive length")
    return tuple(value / length for value in vector)


def _off_axis(angles: Angles, normal: Vector3, direction: Vector3) -> float:
    x, y, z = apply_rotation(frd_rotation(MountAngles(*angles)), normal)
    dx, dy, dz = direction
    cross_norm = math.hypot(y * dz - z * dy, z * dx - x * dz, x * dy - y * dx)
    return math.degrees(math.atan2(cross_norm, x * dx + y * dy + z * dz))


def _rank(score: tuple[float, float, Angles]) -> tuple[int, float, Angles]:
    off_axis, travel, angles = score
    return round(off_axis / _ANGLE_TIE_DEG), travel, angles


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _exact_targets(
    yaw_values: Iterable[float],
    start: Angles,
    normal: Vector3,
    direction: Vector3,
    bounds: AngleBounds,
) -> Iterator[Angles]:
    """Find both exact roll/pitch solutions for each candidate fixed yaw."""

    nx, ny, nz = normal
    dx, dy, dz = direction
    radius = math.hypot(ny, nz)
    if radius <= 1e-12:
        # A normal along the roll axis does not constrain roll. The current
        # value minimizes travel for that axis.
        yaw = start[2] if math.hypot(dx, dy) <= 1e-12 else math.degrees(math.atan2(dy, dx))
        for candidate_yaw in (yaw, yaw + 180.0):
            candidate_yaw = _wrap_deg(candidate_yaw)
            y = math.radians(candidate_yaw)
            x_after_yaw = math.cos(y) * dx + math.sin(y) * dy
            pitch = math.atan2(0.0, nx) - math.atan2(dz, x_after_yaw)
            angles = (start[0], _wrap_deg(math.degrees(pitch)), candidate_yaw)
            if all(low <= value <= high for value, (low, high) in zip(angles, bounds)):
                yield angles
        return
    phase = math.atan2(nz, ny)
    for yaw in yaw_values:
        y = math.radians(yaw)
        x_after_yaw = math.cos(y) * dx + math.sin(y) * dy
        y_after_yaw = -math.sin(y) * dx + math.cos(y) * dy
        if abs(y_after_yaw) > radius + 1e-12:
            continue
        angle = math.acos(_clamp(y_after_yaw / radius, -1.0, 1.0))
        for roll in (angle - phase, -angle - phase):
            z_after_roll = math.sin(roll) * ny + math.cos(roll) * nz
            pitch = (
                math.radians(start[1]) if math.hypot(x_after_yaw, dz) <= 1e-12
                else math.atan2(z_after_roll, nx) - math.atan2(dz, x_after_yaw)
            )
            angles = (_wrap_deg(math.degrees(roll)), _wrap_deg(math.degrees(pitch)), yaw)
            if all(low - 1e-10 <= value <= high + 1e-10 for value, (low, high) in zip(angles, bounds)):
                yield tuple(_clamp(value, low, high) for value, (low, high) in zip(angles, bounds))


def _wrap_deg(angle: float) -> float:
    return (angle + 180.0) % 360.0 - 180.0
