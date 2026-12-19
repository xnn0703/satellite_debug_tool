"""夹具线程对直接运动平台组件的适配测试。"""

from __future__ import annotations

from dataclasses import replace
import struct
import threading
import time

import pytest
from PySide6.QtCore import Qt

from satellite_debug_tool.core.production import (
    FixtureAxisLimits,
    FixtureControlWorker,
    PlatformPose,
    WorkstationFixtureProfile,
    fixture_model_preset,
)
from satellite_debug_tool.core.motion_platform import (
    CONTINUOUS_TRAJECTORY_PERIOD_MS,
    DirectMotionPlatformController,
    SineAxis,
    SineTrajectory,
    build_position_frame,
    solve_actuator_targets,
)
from satellite_debug_tool.core.production.fixture_control import GeoMotionAuthorization
from satellite_debug_tool.tests.motion_fakes import ConfirmedMotionController
from satellite_debug_tool.tests.test_motion_platform_component import _FakeSocket, _feedback_frame


def _profile() -> WorkstationFixtureProfile:
    limits = FixtureAxisLimits(15.0, 0.5, 30.0, 100.0)
    return WorkstationFixtureProfile(
        profile_id="fixture-control",
        revision=1,
        model_id="lingjing-a6-200mm",
        local_ipv4="192.168.15.101",
        feedback_port=8410,
        controller_ipv4="192.168.15.201",
        command_port=7408,
        center_pose=PlatformPose(0, 0, 0, 0, 0, 100),
        roll_limits=limits,
        pitch_limits=limits,
        yaw_limits=limits,
        calibration_id="axis-map-1",
    )


def _wait_until(qapp, predicate, *, timeout_s: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return bool(predicate())


def _factory(commands):
    return lambda profile: ConfirmedMotionController(profile.to_motion_config(), commands)


def test_combined_pose_sends_one_frame_and_records_feedback_confirmed_result(
    qapplication_session,
) -> None:
    qapp = qapplication_session
    commands = []
    results = []
    profile = fixture_model_preset("lingjing-a6-200mm").create_profile()
    pose = PlatformPose(0.0, 10.0, 20.0, z_mm=profile.center_pose.z_mm)
    expected_pulses = (2193435, 5031510, 3665995, 5836520, 1221340, 3760400)
    worker = FixtureControlWorker(profile, controller_factory=_factory(commands))
    worker.confirm_preflight()
    worker.request_finished.connect(lambda _request_id, result: results.append(result))
    worker.start()
    try:
        assert _wait_until(qapp, lambda: worker.controller.snapshot.ready)
        worker.submit_pose(pose, total_duration_ms=400)
        assert _wait_until(qapp, lambda: len(results) == 1)

        assert len(commands) == 1
        frame, endpoint = commands[0]
        assert frame.startswith(b"\xAA\x55\x00\x1b\xC0")
        assert struct.unpack_from(">H", frame, 5) == (400,)
        assert struct.unpack_from("<6i", frame, 7) == expected_pulses
        assert endpoint == ("192.168.15.201", 7408)
        result = results[0]
        assert result.target_pose == pose
        assert result.target_pulses == expected_pulses
        assert result.successful
        assert result.motion_stopped
        assert result.target_guard_passed
        assert result.maximum_error_pulses == 0
    finally:
        worker.shutdown()
        assert worker.wait(2000)


def test_unreachable_combined_pose_reports_actuator_limit_without_sending(
    qapplication_session,
) -> None:
    qapp = qapplication_session
    commands = []
    failures = []
    profile = fixture_model_preset("lingjing-a6-200mm").create_profile()
    worker = FixtureControlWorker(profile, controller_factory=_factory(commands))
    worker.confirm_preflight()
    worker.request_failed.connect(lambda request_id, details: failures.append((request_id, details)))
    worker.start()
    try:
        assert _wait_until(qapp, lambda: worker.controller.snapshot.ready)
        request_id = worker.submit_pose(
            PlatformPose(0.0, 25.0, 25.0, z_mm=profile.center_pose.z_mm),
            total_duration_ms=400,
        )
        assert _wait_until(qapp, lambda: bool(failures))

        assert len(failures) == 1
        assert failures[0][0] == request_id
        assert "axis 5 extension" in failures[0][1]
        assert "outside 0..200 mm" in failures[0][1]
        assert commands == []
    finally:
        worker.shutdown()
        assert worker.wait(2000)


@pytest.mark.parametrize(
    "proof_state", ["valid", "expired", "cancelled", "generation", "position", "stale_feedback", "changed_during_encoding"],
)
def test_geo_motion_checks_confirmed_start_before_udp(qapplication_session, proof_state: str, monkeypatch) -> None:
    qapp = qapplication_session
    profile = fixture_model_preset("lingjing-a6-200mm").create_profile()
    config = replace(profile.to_motion_config(), stationary_window_ms=20, feedback_fresh_ms=2000)
    transport = _FakeSocket()
    now_ns = 1_000_000_000
    controller = DirectMotionPlatformController(
        config, socket_factory=lambda: transport, clock_ns=lambda: now_ns,
    )
    worker = FixtureControlWorker(profile, controller_factory=lambda _profile: controller)
    results = {}
    failures = {}
    worker.request_finished.connect(lambda request_id, result: results.update({request_id: result}))
    worker.request_failed.connect(lambda request_id, error: failures.update({request_id: error}))

    def feedback(pulses: tuple[int, ...], sequence: int, *, advance_ms: int = 1) -> None:
        nonlocal now_ns
        now_ns += advance_ms * 1_000_000
        expected_ns = now_ns
        transport.feedback(_feedback_frame(pulses, sequence=sequence, controller_time=sequence))
        assert _wait_until(qapp, lambda: controller.snapshot.feedback_monotonic_ns == expected_ns)

    def settle(pulses: tuple[int, ...], sequence: int) -> None:
        feedback(pulses, sequence)
        feedback(pulses, sequence + 1, advance_ms=config.stationary_window_ms)

    center_pulses = solve_actuator_targets(config, config.center_pose).pulses
    target_pose = replace(config.center_pose, pitch_deg=1.0)
    target_pulses = solve_actuator_targets(config, target_pose).pulses
    transport.feedback(_feedback_frame(center_pulses))
    worker.confirm_preflight()
    worker.start()
    try:
        assert _wait_until(qapp, lambda: controller.snapshot.ready)
        center_id = worker.submit_center(duration_ms=100)
        assert _wait_until(qapp, lambda: len(transport.sent) == 1)
        settle(center_pulses, sequence=2)
        assert _wait_until(qapp, lambda: center_id in results)
        start = results[center_id]
        assert start.successful and start.target_pose == config.center_pose
        assert start.generation == controller.snapshot.generation

        cancelled = threading.Event()

        def change_at_dispatch(_request_id: str, _request_type: str) -> None:
            nonlocal now_ns
            if proof_state == "cancelled":
                cancelled.set()
            if proof_state == "stale_feedback":
                now_ns += (config.feedback_fresh_ms + 1) * 1_000_000

        worker.request_started.connect(change_at_dispatch, Qt.ConnectionType.DirectConnection)
        if proof_state == "generation":
            start = replace(start, generation=start.generation + 1)
        if proof_state == "position":
            feedback(target_pulses, sequence=4)
            assert controller.snapshot.actual_pulses == target_pulses
        if proof_state == "changed_during_encoding":
            from satellite_debug_tool.core.motion_platform import controller as controller_module

            def encode_with_new_feedback(duration_ms, pulses):
                controller.process_feedback(controller_module.parse_feedback_frame(
                    _feedback_frame(target_pulses, sequence=4, controller_time=4),
                ))
                return build_position_frame(duration_ms, pulses)

            monkeypatch.setattr(controller_module, "build_position_frame", encode_with_new_feedback)
        deadline_ns = time.monotonic_ns() + (-1 if proof_state == "expired" else 10_000_000_000)
        authorization = GeoMotionAuthorization(start, deadline_ns, cancelled)
        request_id = worker.submit_pose(
            target_pose, total_duration_ms=100, geo_authorization=authorization,
        )

        if proof_state == "valid":
            assert _wait_until(qapp, lambda: len(transport.sent) == 2)
            settle(target_pulses, sequence=4)
            assert _wait_until(qapp, lambda: request_id in results)
            assert results[request_id].successful and results[request_id].action == "geo_alignment"
            expected_frame = build_position_frame(100, target_pulses)
            assert transport.sent[1:] == [(expected_frame, ("192.168.15.201", 7408))]
        else:
            assert _wait_until(qapp, lambda: request_id in failures)
            assert len(transport.sent) == 1
            assert request_id not in results
    finally:
        worker.shutdown()
        controller.close()
        assert worker.wait(2000)


def test_stop_drops_queued_requests_without_claiming_emergency_stop(
    qapplication_session,
) -> None:
    qapp = qapplication_session
    commands = []
    worker = FixtureControlWorker(_profile(), controller_factory=_factory(commands))
    worker.confirm_preflight()
    worker.start()
    assert _wait_until(qapp, lambda: worker.controller.snapshot.ready)
    worker.stop_sequence()
    assert commands == []
    worker.shutdown()
    assert worker.wait(2000)


def test_active_trajectory_soft_centers_without_ending_control_session(
    qapplication_session,
) -> None:
    qapp = qapplication_session
    commands = []
    results = []
    worker = FixtureControlWorker(_profile(), controller_factory=_factory(commands))
    worker.confirm_preflight()
    worker.request_finished.connect(lambda _request_id, result: results.append(result))
    worker.start()
    assert _wait_until(qapp, lambda: worker.controller.snapshot.ready)
    trajectory = SineTrajectory(
        ramp_in_s=0.0,
        steady_duration_s=2.0,
        ramp_out_s=0.2,
        roll=SineAxis(2.0, 0.2),
        pitch=SineAxis(0.0, 0.0, enabled=False),
        yaw=SineAxis(0.0, 0.0, enabled=False),
    )

    worker.submit_trajectory(trajectory)
    assert _wait_until(qapp, lambda: len(commands) >= 3)
    worker.request_soft_center()
    assert _wait_until(qapp, lambda: len(results) == 1)

    assert results[0].soft_center_requested
    assert results[0].fade_points == 200 // CONTINUOUS_TRAJECTORY_PERIOD_MS
    assert results[0].center_confirmed
    assert worker.controller.snapshot.ready

    worker.shutdown()
    assert worker.wait(2000)


def test_command_dispatch_is_reported_before_evidence_failure(
    qapplication_session,
) -> None:
    class _FailingRecorder:
        def record(self, *_args, **_kwargs) -> None:
            from satellite_debug_tool.core.production.fixture_session import FixtureSessionError
            raise FixtureSessionError("evidence disk failed")

        def record_event(self, *_args, **_kwargs) -> None:
            raise RuntimeError("evidence disk failed")

    qapp = qapplication_session
    commands = []
    sent_results = []
    evidence_failures = []
    worker = FixtureControlWorker(
        _profile(),
        controller_factory=_factory(commands),
        recorder=_FailingRecorder(),
    )
    worker.controller.add_command_callback(lambda event: worker._recorder.record("commands", "sent", event))
    worker.confirm_preflight()
    worker.send_result.connect(
        lambda result, action, sequence: sent_results.append((result.action, action, sequence))
    )
    worker.evidence_failed.connect(evidence_failures.append)
    worker.start()
    assert _wait_until(qapp, lambda: worker.controller.snapshot.ready)

    worker.submit_pose(PlatformPose(1.0, 0.0, 0.0), total_duration_ms=200)

    assert _wait_until(qapp, lambda: bool(evidence_failures))
    assert sent_results == [("absolute_pose", "absolute_pose", 1)]
    assert evidence_failures == ["evidence disk failed"]
    assert not worker.evidence_ready
    assert worker.wait(2000)


def test_shutdown_reports_failed_offline_evidence_once(qapplication_session) -> None:
    from satellite_debug_tool.core.production.fixture_session import FixtureSessionError

    class Recorder:
        def record(self, stream, event_type, payload):
            if event_type == "state" and payload["state"] == "offline":
                raise FixtureSessionError("fixture evidence queue is full")

    transport = _FakeSocket()
    transport.feedback(_feedback_frame())
    recorder = Recorder()
    worker = FixtureControlWorker(
        _profile(), recorder=recorder, controller_factory=lambda profile: DirectMotionPlatformController(
            profile.to_motion_config(), socket_factory=lambda: transport, recorder=recorder,
        ),
    )
    errors = []
    worker.evidence_failed.connect(errors.append)
    worker.connected.connect(worker.shutdown, Qt.ConnectionType.DirectConnection)
    worker.run()
    assert transport.closed
    assert errors == ["fixture evidence queue is full"]
    assert not worker.evidence_ready


@pytest.mark.parametrize("frame", [_feedback_frame(sequence=2), b"malformed"])
def test_feedback_evidence_failure_stops_worker_and_releases_transport(
    qapplication_session, tmp_path, frame: bytes,
) -> None:
    from satellite_debug_tool.core.production.fixture_session import FixtureSessionRecorder

    recorder = FixtureSessionRecorder(_profile(), root=tmp_path)
    recorder.start()
    transport = _FakeSocket()
    transport.feedback(_feedback_frame())
    worker = FixtureControlWorker(
        _profile(), recorder=recorder, controller_factory=lambda profile: DirectMotionPlatformController(
            profile.to_motion_config(), socket_factory=lambda: transport, recorder=recorder,
        ),
    )
    errors = []
    worker.evidence_failed.connect(errors.append)
    worker.start()
    try:
        assert _wait_until(qapplication_session, lambda: worker.controller.snapshot.ready)
        recorder._set_writer_error("fixture evidence queue is full")
        transport.feedback(frame)
        assert _wait_until(qapplication_session, lambda: worker.isFinished())
        assert errors == ["fixture evidence queue is full"]
        assert transport.closed
    finally:
        worker.shutdown()
        assert worker.wait(2000)
        result = recorder.abort(reason="injected failure")
    assert result.status == "incomplete"
