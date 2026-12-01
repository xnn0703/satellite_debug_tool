from dataclasses import replace
import math

import pytest

from satellite_debug_tool.core.motion_platform import (
    MotionPlatformError,
    PlatformPose,
    solve_actuator_targets,
)
from satellite_debug_tool.core.production.fixture_geo import MountAngles
from satellite_debug_tool.core.production.fixture_geo_alignment import (
    AlignmentEnvelope,
    AlignmentStatus,
    plan_alignment,
    preflight_alignment_path,
)
from satellite_debug_tool.core.production.fixture_profile import fixture_model_presets


@pytest.fixture
def motion_config():
    return fixture_model_presets()[0].create_profile().to_motion_config()


@pytest.fixture
def verified_envelope() -> AlignmentEnvelope:
    return AlignmentEnvelope("fixture-test-record", 8000, 30.0, 0.1)


def test_alignment_finds_exact_target_and_prefers_smallest_travel(motion_config, verified_envelope) -> None:
    roll, pitch = map(math.radians, (5.0, -10.0))
    look = (-math.cos(roll) * math.sin(pitch), math.sin(roll), -math.cos(roll) * math.cos(pitch))
    center = motion_config.center_pose

    plan = plan_alignment(motion_config, center, look, MountAngles(), verified_envelope)

    assert plan.status is AlignmentStatus.READY
    assert plan.target_pose is not None
    assert plan.target_pose.as_tuple() == pytest.approx((5, -10, 0, 0, 0, 100))
    assert plan.predicted_off_axis_deg == pytest.approx(0.0, abs=1e-10)
    assert plan.improvement_deg > 11
    assert plan.duration_ms == verified_envelope.duration_ms
    assert plan.remaining_leg_margin_mm > verified_envelope.path_margin_mm
    assert plan == plan_alignment(motion_config, center, look, MountAngles(), verified_envelope)


def test_preview_and_evidence_gate_share_the_same_strict_target(motion_config, verified_envelope) -> None:
    center = motion_config.center_pose
    look = (0.18, 0.0, -1.0)
    preview = plan_alignment(motion_config, center, look, MountAngles())

    assert preview.status is AlignmentStatus.PATH_UNVERIFIED
    assert preview.target_pose is not None
    assert preview.duration_ms is None
    assert preview.predicted_off_axis_deg == pytest.approx(0.0, abs=1e-10)
    assert solve_actuator_targets(motion_config, preview.target_pose).pulses
    for envelope in (
        replace(verified_envelope, evidence_id=""),
        replace(verified_envelope, interpolation="actuator_linear"),
    ):
        with pytest.raises(MotionPlatformError, match="verified linear FRD point-move evidence"):
            plan_alignment(motion_config, center, look, MountAngles(), envelope)


def test_bounded_alignment_reports_residual(motion_config, verified_envelope) -> None:
    config = replace(motion_config, roll_abs_limit_deg=1e-6, pitch_abs_limit_deg=2.0, yaw_abs_limit_deg=1e-6)
    angle = math.radians(20.0)
    look = (math.sin(angle), 0.0, -math.cos(angle))

    plan = plan_alignment(config, config.center_pose, look, MountAngles(), verified_envelope)

    assert plan.status is AlignmentStatus.READY
    assert plan.target_pose.pitch_deg == -2.0
    assert plan.predicted_off_axis_deg == pytest.approx(18.0)
    assert plan.limitation == "bounded_search_residual"
    assert 0 < plan.search_resolution_deg <= 0.1


def test_alignment_accounts_for_exact_forward_mount_singularity(motion_config, verified_envelope) -> None:
    center = motion_config.center_pose
    pitch, yaw = map(math.radians, (4.25, -13.1))
    look = (math.cos(yaw) * math.cos(pitch), math.sin(yaw) * math.cos(pitch), -math.sin(pitch))

    plan = plan_alignment(motion_config, center, look, MountAngles(pitch_deg=-90), verified_envelope)

    assert plan.status is AlignmentStatus.READY
    assert plan.target_pose.as_tuple() == pytest.approx((0, 4.25, -13.1, 0, 0, 100))
    assert plan.predicted_off_axis_deg == pytest.approx(0.0, abs=1e-10)


def test_no_action_for_in_tolerance_or_subthreshold_improvement(motion_config, verified_envelope) -> None:
    center = motion_config.center_pose
    aligned = plan_alignment(motion_config, center, (0, 0, -1), MountAngles(), verified_envelope)
    below_threshold = plan_alignment(
        motion_config, center, (0.02, 0, -1), MountAngles(), verified_envelope,
        minimum_improvement_deg=2.0,
    )

    assert aligned.status is AlignmentStatus.ALREADY_ALIGNED
    assert aligned.target_pose is None and aligned.duration_ms is None
    assert below_threshold.status is AlignmentStatus.NO_IMPROVEMENT
    assert below_threshold.limitation == "reference_uncertainty"
    assert below_threshold.duration_ms is None


def test_preflight_rejects_coupled_endpoint_and_interior_leg_violations(motion_config, verified_envelope) -> None:
    with pytest.raises(MotionPlatformError, match="axis .* extension"):
        preflight_alignment_path(motion_config, motion_config.center_pose, PlatformPose(0, 25, 25), verified_envelope)

    start = PlatformPose(12, 14, -28)
    target = PlatformPose(26, -12, -4)
    for endpoint in (start, target):
        extensions = solve_actuator_targets(motion_config, endpoint).extensions_mm
        assert min(min(extensions), 200.0 - max(extensions)) > 4.0
    with pytest.raises(MotionPlatformError, match="axis 2 extension"):
        solve_actuator_targets(motion_config, PlatformPose(20.4, -1.6, -13.6))
    with pytest.raises(MotionPlatformError, match="path has insufficient leg clearance"):
        preflight_alignment_path(motion_config, start, target, verified_envelope)


def test_preflight_rejects_unqualified_travel_duration_and_translation(motion_config, verified_envelope) -> None:
    center = motion_config.center_pose
    target = PlatformPose(0, -10, 0)
    with pytest.raises(MotionPlatformError, match="verified angular travel"):
        preflight_alignment_path(motion_config, center, target, replace(verified_envelope, max_axis_travel_deg=5))
    with pytest.raises(MotionPlatformError, match="pitch motion limits"):
        preflight_alignment_path(motion_config, center, target, replace(verified_envelope, duration_ms=100))
    with pytest.raises(MotionPlatformError, match="fixed fixture center translation"):
        preflight_alignment_path(motion_config, center, replace(target, z_mm=99.0), verified_envelope)


def test_planner_rejects_envelope_whose_clearance_excludes_entire_move(motion_config, verified_envelope) -> None:
    envelope = replace(verified_envelope, path_margin_mm=100.0)
    plan = plan_alignment(motion_config, motion_config.center_pose, (0.18, 0, -1), MountAngles(), envelope)

    assert plan.status is AlignmentStatus.UNREACHABLE
    assert plan.limitation == "path_clearance"
    assert plan.target_pose is None and plan.duration_ms is None
