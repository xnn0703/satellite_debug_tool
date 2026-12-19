"""M19-A.2 fixture diagnostics workspace integration tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import struct
import threading
import time

import pytest


@pytest.mark.parametrize("customer_mode", [False, True])
def test_live_plot_is_opt_in_with_fresh_origin(qapp, tmp_path, monkeypatch, customer_mode):
    from satellite_debug_tool.core.production import Ms6222StreamParser
    from satellite_debug_tool.tests.test_ms6222_protocol import _ins_frame

    view = _m74_workspace(tmp_path, monkeypatch, customer_mode=customer_mode)
    now = time.monotonic_ns()
    monkeypatch.setattr(time, "monotonic_ns", lambda: now)
    parser = Ms6222StreamParser()

    def sample(t):
        view._on_ms_frame(parser.feed(_ins_frame(), host_monotonic_ns=t)[0])
        view._refresh_plot()

    try:
        view.activate_view()
        view._on_ms_connection_changed(True, "MS")
        plot = view._attitude_plot
        curve = plot._curves["roll"]["measured"]
        assert plot.isHidden() and not view._show_plot.isChecked()
        sample(now)
        assert view._plot_data is None and len(view._measurements) == 1
        assert "-2.500" in view._reference_attitude.text()
        for _ in range(2):
            now += 1_000_000_000
            view._show_plot.click()
            assert not plot.isHidden()
            sample(now - 1)
            assert curve.getData()[0] is None
            now += 50_000_000
            sample(now)
            assert curve.getData()[0][0] == pytest.approx(0.05)
            view._show_plot.click()
            assert view._plot_data is None and curve.getData()[0] is None
        view._show_plot.click()
        view.deactivate_view()
        now += 100_000_000
        sample(now)
        now += 100_000_000
        view.activate_view()
        sample(now - 1)
        assert curve.getData()[0] is None
        assert len(view._measurements) == 7
    finally:
        view.shutdown()
        view.close()


def test_plot_error_breaks_on_invalid_measurement_and_hidden_interval() -> None:
    import numpy as np
    from satellite_debug_tool.core.production import TimedAttitude
    from satellite_debug_tool.ui.fixture_plot_data import FixturePlotData

    plot = FixturePlotData(0)

    def feed(name: str, ms: int, valid: bool = True) -> None:
        plot.append(name, TimedAttitude(ms * 1_000_000, 0., 0., 0., valid), calibrated=True)

    feed("target", 0)
    feed("measured", 10)
    feed("measured", 15, False)
    feed("measured", 20)
    feed("target", 25)
    assert np.isnan(plot.streams["error"].series(25_000_000)[0][1]).any()
    feed("measured", 26)
    plot.resume(45_000_000)
    feed("measured", 44)
    feed("target", 50)
    feed("measured", 55)
    feed("target", 60)
    x, y = plot.streams["error"].series(60_000_000)[0]
    assert np.isnan(y).any()
    assert x[0] == pytest.approx(0.01)
    assert x[-1] == pytest.approx(0.055)
    assert not np.isin(x, [0.026, 0.044]).any()


def test_attitude_plot_series_breaks_measurement_time_gaps() -> None:
    import numpy as np
    from satellite_debug_tool.core.production import TimedAttitude
    from satellite_debug_tool.ui.fixture_plot_data import Envelope

    data = Envelope()
    for t, v in [(0, 1.), (50, 1.1), (200, 1.2), (260, 1.3)]:
        data.add(t * 1_000_000, TimedAttitude(t * 1_000_000, v, v, v))
    x, y = data.series(260_000_000)[0]
    assert np.isnan(y).any()
    assert np.all(np.diff(x) >= 0)
    assert y[0] == 1. and y[-1] == 1.3


def test_fixture_attitude_plot_uses_one_shared_degree_axis_and_hides_unmapped_curves(
    qapp,
) -> None:
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureAttitudePlot

    plot = FixtureAttitudePlot()
    plot.set_coordinate_valid(False)

    assert tuple(plot._plots) == ("combined",)
    assert all(
        not axis.getAxis("left").autoSIPrefix
        for axis in plot._plots.values()
    )
    assert all(
        curve.getViewBox() is plot._plot.vb
        for curves in plot._curves.values()
        for curve in curves.values()
    )
    assert not plot._curves["roll"]["target"].isVisible()
    assert plot._curves["roll"]["measured"].isVisible()
    assert not plot._curves["roll"]["error"].isVisible()
    plot.close()


def test_fixture_trajectory_editor_uses_platform_period_without_an_editor(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.motion_platform import CONTINUOUS_TRAJECTORY_PERIOD_MS
    from satellite_debug_tool.core.production import FixtureControlLease, FixtureProfileStore
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-qualified-period")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        session_root=tmp_path / "sessions-qualified-period",
        controller_factory=_controller_factory(),
        motion_only=True,
    )

    assert not hasattr(workspace, "_sample_period")
    assert workspace._trajectory_profile().sample_period_ms == CONTINUOUS_TRAJECTORY_PERIOD_MS

    workspace.shutdown()
    workspace.close()


def test_fixture_trajectory_preview_is_opened_only_on_demand(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import FixtureControlLease, FixtureProfileStore
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-on-demand-preview")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        session_root=tmp_path / "sessions-on-demand-preview",
        controller_factory=_controller_factory(),
        motion_only=True,
    )
    trajectory = workspace._trajectory_profile()

    assert not hasattr(workspace, "_preview")
    assert workspace._trajectory_preview_dialog is None

    monkeypatch.setattr(workspace, "_validate_trajectory", lambda: None)
    workspace._show_trajectory_preview()
    assert workspace._trajectory_preview_dialog is None

    monkeypatch.setattr(workspace, "_validate_trajectory", lambda: trajectory)
    workspace._show_trajectory_preview()
    qapp.processEvents()
    dialog = workspace._trajectory_preview_dialog
    assert dialog is not None
    assert dialog.isVisible()
    for curve in dialog._curves.values():
        x_values, y_values = curve.getData()
        assert len(x_values) == 1200
        assert len(y_values) == 1200

    dialog.close()
    qapp.processEvents()
    submitted = []
    monkeypatch.setattr(
        workspace,
        "_require_control",
        lambda: type(
            "TrajectoryControl",
            (),
            {
                "submit_trajectory": lambda _control, profile, *, preflight: submitted.append(
                    (profile, preflight)
                )
            },
        )(),
    )
    workspace._start_trajectory()
    assert submitted == [(trajectory, None)]
    assert not dialog.isVisible()

    workspace.shutdown()
    workspace.close()


@pytest.fixture(scope="module")
def qapp():
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    yield app


def _wait_until(qapp, predicate, *, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    qapp.processEvents()
    return bool(predicate())


def _profile():
    from satellite_debug_tool.core.production import (
        FixtureAxisLimits,
        PlatformPose,
        WorkstationFixtureProfile,
    )

    limits = FixtureAxisLimits(15.0, 0.5, 30.0, 100.0)
    return WorkstationFixtureProfile(
        profile_id="fixture-ui",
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
        calibration_id="fixture-axis-map-1",
    )


def _settings(tmp_path: Path, monkeypatch):
    from satellite_debug_tool.core.config import Settings

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    settings.set("production.fixture_profile_id", "fixture-ui")
    settings.set("production.last_operator", "operator-a")
    return settings


def _controller_factory(commands=None):
    from satellite_debug_tool.tests.motion_fakes import ConfirmedMotionController

    captured = commands if commands is not None else []
    return lambda profile: ConfirmedMotionController(profile.to_motion_config(), captured)


def _m74_workspace(tmp_path: Path, monkeypatch, *, commands=None, customer_mode=False):
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        fixture_model_preset,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile = fixture_model_preset("lingjing-a6-200mm").create_profile("fixture-ui")
    profile_store = FixtureProfileStore(tmp_path / "profiles")
    profile_store.save(profile)
    return FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations"),
        session_root=tmp_path / "sessions",
        controller_factory=_controller_factory(commands),
        customer_mode=customer_mode,
    )


def _m74_confirmed_calibration(profile):
    from satellite_debug_tool.core.production import FixtureCalibration

    return FixtureCalibration(
        calibration_id="MS6222-CAL-M74",
        profile_id=profile.profile_id,
        profile_sha256=profile.sha256,
        created_utc="2026-11-28T00:00:00+00:00",
        sensor_axis_for_logical=("pitch", "roll", "yaw"),
        logical_signs=(-1, 1, 1),
        zero_offsets_deg=(0.25, -0.5, 5.0),
        response_matrix=((0.0, -1.0, 0.0), (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
        cross_coupling_ratio=(0.0, 0.0, 0.0),
        static_noise_std_deg=(0.0, 0.0, 0.0),
        sample_coverage_ratio=1.0,
        confirmed=True,
    )


def test_absolute_pose_button_preserves_other_axes_and_rejects_unreachable_pose(
    qapp, tmp_path: Path, monkeypatch,
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from satellite_debug_tool.core.motion_platform import (
        MotionPlatformError,
        PlatformPose,
        build_position_frame,
        solve_actuator_targets,
    )
    from satellite_debug_tool.core.production import Ms6222StreamParser
    from satellite_debug_tool.tests.test_ms6222_protocol import _ins_frame

    commands = []
    workspace = _m74_workspace(tmp_path, monkeypatch, commands=commands)
    profile = workspace.profile
    config = profile.to_motion_config()
    targets = workspace._absolute_targets
    failures = []
    workspace.status_message.connect(lambda message, _duration: failures.append(message))

    def angles():
        return tuple(targets[axis].value() for axis in ("roll", "pitch", "yaw"))

    def send_and_check(expected_angles):
        before = len(commands)
        finished = len(workspace._run_summaries)
        workspace._move.click()
        assert _wait_until(
            qapp,
            lambda: len(workspace._run_summaries) == finished + 1 and workspace._move.isEnabled(),
        )
        pose = PlatformPose(*expected_angles, z_mm=100.0)
        expected_frame = build_position_frame(370, solve_actuator_targets(config, pose).pulses)
        assert commands[before:] == [(expected_frame, ("192.168.15.201", 7408))]
        assert angles() == expected_angles
        assert workspace._run_summaries[-1]["target_guard_passed"]

    try:
        for axis, control in targets.items():
            assert not control.isHidden()
            limit = profile.axis_limits[axis].abs_angle_deg
            assert (control.minimum(), control.maximum()) == (-limit, limit)
        for check in workspace._safety_checks:
            check.setChecked(True)
        workspace._session_start.click()
        assert _wait_until(qapp, workspace._move.isEnabled)
        assert angles() == (0.0, 0.0, 0.0)
        workspace._duration.setValue(0.37)

        targets["yaw"].setValue(20.0)
        send_and_check((0.0, 0.0, 20.0))
        targets["pitch"].setValue(10.0)
        send_and_check((0.0, 10.0, 20.0))
        combined_frame = commands[-1]
        targets["yaw"].setValue(0.0)
        send_and_check((0.0, 10.0, 0.0))

        workspace._calibration = _m74_confirmed_calibration(profile)
        workspace._on_ms_connection_changed(True, "MS-TEST")
        for envelope in Ms6222StreamParser().feed(_ins_frame()):
            workspace._on_ms_frame(envelope)
        workspace._closed_loop.setChecked(True)
        targets["yaw"].setValue(20.0)
        send_and_check((0.0, 10.0, 20.0))
        assert commands[-1] == combined_frame
        assert workspace._outer_loop_timer.isActive()

        targets["pitch"].setValue(25.0)
        targets["yaw"].setValue(25.0)
        for envelope in Ms6222StreamParser().feed(_ins_frame()):
            workspace._on_ms_frame(envelope)
        workspace._move.click()
        assert _wait_until(qapp, lambda: bool(failures) and workspace._move.isEnabled())
        assert "axis 5 extension" in failures[-1]
        assert len(commands) == 4
        assert angles() == (0.0, 25.0, 25.0)
        assert not workspace._outer_loop.active
        assert not workspace._outer_loop_timer.isActive()
        workspace._closed_loop.setChecked(False)
        workspace._on_ms_connection_changed(False, "MS-TEST")
        workspace._on_ms_connection_changed(True, "MS-TEST")
        with pytest.raises(MotionPlatformError, match="no recent valid attitude"):
            workspace._require_outer_loop_ready()

        def center_failed(**_kwargs):
            raise MotionPlatformError("center feedback not reached")

        with monkeypatch.context() as patch:
            patch.setattr(workspace._control.controller, "recover_to_center", center_failed)
            workspace._center.click()
            assert _wait_until(qapp, lambda: len(failures) == 2 and workspace._center.isEnabled())
            assert angles() == (0.0, 25.0, 25.0)

        workspace._center.click()
        assert _wait_until(
            qapp,
            lambda: len(workspace._run_summaries) == 5 and workspace._center.isEnabled(),
        )
        assert angles() == (0.0, 0.0, 0.0)
        assert commands[-1][0] == build_position_frame(
            370, solve_actuator_targets(config, profile.center_pose).pulses,
        )

        targets["yaw"].setValue(20.0)
        monkeypatch.setattr(QMessageBox, "warning", lambda *_args: QMessageBox.StandardButton.Yes)
        workspace._reset.click()
        assert _wait_until(qapp, lambda: len(workspace._run_summaries) == 6)
        assert angles() == (0.0, 0.0, 0.0)

        targets["yaw"].setValue(20.0)
        workspace._session_end.click()
        assert _wait_until(qapp, lambda: not workspace.session_active and workspace._finalizer is None)
        for check in workspace._safety_checks:
            check.setChecked(True)
        workspace._session_start.click()
        assert _wait_until(qapp, workspace._move.isEnabled)
        assert angles() == (0.0, 0.0, 0.0)
    finally:
        workspace.shutdown()
        workspace.close()


def test_reference_readouts_use_independent_ins_and_gnss_frames(
    qapp, tmp_path: Path, monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import Ms6222StreamParser
    from satellite_debug_tool.core.production.ms6222_protocol import append_ms6222_crc
    from satellite_debug_tool.i18n import tr
    from satellite_debug_tool.tests.test_ms6222_protocol import _gnss_frame, _ins_frame

    workspace = _m74_workspace(tmp_path, monkeypatch, customer_mode=True)
    parser = Ms6222StreamParser()
    now_ns = time.monotonic_ns()
    monkeypatch.setattr(time, "monotonic_ns", lambda: now_ns)

    def deliver(frame):
        envelopes = parser.feed(frame)
        assert envelopes
        for envelope in envelopes:
            workspace._on_ms_frame(envelope)
        workspace._refresh_reference_readouts()
        return envelopes[0]

    ins = bytearray(_ins_frame()[:-4])
    struct.pack_into("<d", ins, 104, -27.25)
    struct.pack_into("<f", ins, 144, 0.125)
    ins_frame = append_ms6222_crc(ins)

    def gnss_frame(*, v2, fix=2, longitude=0.0, latitude=0.0, height=51.25):
        data = bytearray(_gnss_frame(v2=v2)[:-4])
        data[23] = fix
        struct.pack_into("<ddf", data, 36, longitude, latitude, height)
        return append_ms6222_crc(data)

    attitude = workspace._reference_attitude
    position = workspace._reference_position

    try:
        disconnected = (attitude.text(), position.text())
        workspace._on_ms_connection_changed(True, "MS-TEST")
        waiting = (attitude.text(), position.text())
        assert tr("Waiting for attitude") in waiting[0]
        assert tr("Waiting for GNSS position") in waiting[1]

        assert deliver(ins_frame).valid
        assert "-2.500" in attitude.text() and "1.250" in attitude.text()
        assert "332.750" in attitude.text()
        assert "0.125" not in attitude.text()
        absolute_attitude = attitude.text()
        assert position.text() == waiting[1]

        first = gnss_frame(v2=False, longitude=112.125, latitude=28.375, height=19.5)
        assert deliver(first).protocol_version == 1
        assert all(value in position.text() for value in ("112.12500000", "28.37500000", "19.500"))
        assert all(value not in position.text() for value in ("118.80000000", "31.20000000", "12.300"))

        workspace._calibration = _m74_confirmed_calibration(workspace.profile)
        workspace.activate_view()
        workspace._show_plot.click()
        now_ns += 1_000_000_000
        assert deliver(ins_frame).valid
        workspace._refresh_plot()
        displayed = (-1.750, -2.750, -32.250)
        assert attitude.text() == absolute_attitude
        for axis, expected in zip(("roll", "pitch", "yaw"), displayed):
            assert f"{expected:.3f}" not in attitude.text()
            curve = workspace._attitude_plot._curves[axis]["measured"]
            assert curve.getData()[1][-1] == pytest.approx(expected)

        assert deliver(gnss_frame(v2=True)).protocol_version == 2
        assert position.text().count("0.00000000") == 2
        assert "51.250" in position.text()
        for kwargs, status_text in (
            ({"fix": 0}, tr("No position fix")),
            ({"fix": 8}, tr("Unknown position fix ({fix})", fix=8)),
            ({"latitude": 91.0}, tr("Invalid GNSS coordinates")),
            ({"height": float("nan")}, tr("Invalid GNSS coordinates")),
        ):
            assert deliver(gnss_frame(v2=True, **kwargs)).valid
            assert status_text in position.text()
            assert "0.00000000" not in position.text()
            assert attitude.text() == absolute_attitude

        assert deliver(gnss_frame(v2=True)).valid
        last_position = position.text()
        now_ns += 2_000_000_000
        corrupt = first[:-1] + bytes([first[-1] ^ 1])
        assert not deliver(corrupt).valid
        assert parser.statistics.crc_errors == 1
        assert position.text() == last_position
        assert attitude.text() == absolute_attitude

        workspace.deactivate_view()
        now_ns += 1_250_000_000
        workspace.activate_view()
        assert tr("Attitude data is stale") in attitude.text()
        assert tr("GNSS position is stale") in position.text()
        assert deliver(gnss_frame(v2=True)).valid
        assert tr("Attitude data is stale") in attitude.text()
        assert position.text() == last_position

        workspace._on_ms_connection_changed(False, "MS-TEST")
        assert (attitude.text(), position.text()) == disconnected
        workspace._on_ms_connection_changed(True, "MS-TEST")
        assert (attitude.text(), position.text()) == waiting
        assert deliver(gnss_frame(v2=True)).valid
        assert attitude.text() == waiting[0]
        assert position.text() == last_position
        now_ns += 3_000_000_001
        assert _wait_until(qapp, lambda: tr("GNSS position is stale") in position.text())
        assert attitude.text() == waiting[0]
    finally:
        workspace.shutdown()
        workspace.close()


def test_trajectory_result_uses_nested_arrival_settlement() -> None:
    from satellite_debug_tool.core.motion_platform import PlatformPose, TrajectoryResult
    from satellite_debug_tool.tests.motion_fakes import ConfirmedMotionController
    from satellite_debug_tool.ui.fixture_debug_workspace import _settlement_result

    controller = ConfirmedMotionController(_profile().to_motion_config())
    arrival = controller.wait_for_target(PlatformPose(0, 0, 0))
    trajectory = TrajectoryResult(
        intended_points=1680,
        sent_points=1680,
        skipped_points=0,
        maximum_lateness_ms=1.0,
        stopped=False,
        arrival=arrival,
    )

    assert _settlement_result(trajectory) is arrival
    assert _settlement_result(trajectory).target_guard_passed


def test_soft_center_resets_absolute_inputs_on_confirmation(qapp, tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    from satellite_debug_tool.core.motion_platform import TrajectoryResult
    from satellite_debug_tool.tests.motion_fakes import ConfirmedMotionController

    workspace = _m74_workspace(tmp_path, monkeypatch)
    try:
        yaw = workspace._absolute_targets["yaw"]
        yaw.setValue(20.0)
        center = workspace.profile.center_pose
        controller = ConfirmedMotionController(workspace.profile.to_motion_config())
        arrival = controller.wait_for_target(center)
        result = TrajectoryResult(
            intended_points=10,
            sent_points=10,
            skipped_points=0,
            maximum_lateness_ms=0.0,
            stopped=True,
            arrival=None,
            soft_center_requested=True,
        )
        workspace._on_control_finished("trajectory-failed", result)
        assert yaw.value() == 20.0

        workspace._on_control_finished(
            "trajectory-centered", replace(result, arrival=arrival, center_confirmed=True)
        )
        assert yaw.value() == center.yaw_deg
    finally:
        workspace.shutdown()
        workspace.close()


def test_home_confirmation_stops_pending_attitude_correction(qapp, tmp_path, monkeypatch) -> None:
    from PySide6.QtWidgets import QMessageBox

    workspace = _m74_workspace(tmp_path, monkeypatch)

    def cancel_home(*_args):
        assert not workspace._outer_loop.active
        assert not workspace._outer_loop_timer.isActive()
        return QMessageBox.StandardButton.Cancel

    try:
        workspace._outer_loop.begin(workspace.profile.center_pose)
        workspace._outer_loop_timer.start()
        monkeypatch.setattr(QMessageBox, "warning", cancel_home)
        workspace._send_reset()
    finally:
        workspace.shutdown()
        workspace.close()


def test_automatic_calibration_preview_can_be_confirmed_and_saved(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from satellite_debug_tool.core.production import (
        FixtureCalibration,
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-confirmation")
    profile_store.save(_profile())
    calibration_store = FixtureCalibrationStore(tmp_path / "calibrations-confirmation")
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=calibration_store,
        session_root=tmp_path / "sessions-confirmation",
        motion_only=True,
    )
    assert workspace.profile is not None
    original_revision = workspace.profile.revision
    preview = FixtureCalibration(
        calibration_id="MS6222-CAL-AUTO-TEST",
        profile_id=workspace.profile.profile_id,
        profile_sha256=workspace.profile.sha256,
        created_utc="2026-10-09T10:00:00+00:00",
        sensor_axis_for_logical=("roll", "pitch", "yaw"),
        logical_signs=(1, 1, 1),
        zero_offsets_deg=(0.2, -0.5, 153.5),
        response_matrix=((0.99, 0.01, 0.0), (0.0, 0.99, 0.01), (0.0, 0.0, 1.01)),
        cross_coupling_ratio=(0.01, 0.01, 0.0),
        static_noise_std_deg=(0.003, 0.003, 0.01),
        sample_coverage_ratio=1.0,
        confirmed=False,
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: QMessageBox.StandardButton.Yes,
    )

    confirmed = workspace._confirm_calibration_preview(preview)

    assert confirmed is not None and confirmed.coordinate_valid
    assert workspace.profile.revision == original_revision + 1
    assert workspace.profile.calibration_id == confirmed.calibration_id
    assert calibration_store.load(confirmed.calibration_id) == confirmed
    workspace.shutdown()
    workspace.close()

    restarted = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=calibration_store,
        session_root=tmp_path / "sessions-after-restart",
        motion_only=True,
    )
    assert restarted.profile is not None
    assert restarted.profile.calibration_id == confirmed.calibration_id
    assert restarted._calibration == confirmed
    assert restarted._attitude_plot._coordinate_valid
    restarted.shutdown()
    restarted.close()


def test_unstable_center_reference_cannot_be_confirmed(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from satellite_debug_tool.core.production import (
        FixtureCalibration,
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-unstable-reference")
    profile_store.save(_profile())
    calibration_store = FixtureCalibrationStore(tmp_path / "calibrations-unstable-reference")
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=calibration_store,
        session_root=tmp_path / "sessions-unstable-reference",
        motion_only=True,
    )
    assert workspace.profile is not None
    original_revision = workspace.profile.revision
    preview = FixtureCalibration(
        calibration_id="MS6222-CAL-UNSTABLE-TEST",
        profile_id=workspace.profile.profile_id,
        profile_sha256=workspace.profile.sha256,
        created_utc="2026-10-09T10:00:00+00:00",
        sensor_axis_for_logical=("roll", "pitch", "yaw"),
        logical_signs=(1, 1, 1),
        zero_offsets_deg=(0.2, -0.5, 153.5),
        response_matrix=((0.99, 0.01, 0.0), (0.0, 0.99, 0.01), (0.0, 0.0, 1.01)),
        cross_coupling_ratio=(0.01, 0.01, 0.0),
        static_noise_std_deg=(0.003, 0.003, 0.647),
        sample_coverage_ratio=1.0,
        confirmed=False,
    )
    warnings: list[str] = []
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda _parent, _title, message, *args, **kwargs: warnings.append(message),
    )
    monkeypatch.setattr(
        QMessageBox,
        "question",
        lambda *args, **kwargs: pytest.fail("unstable calibration must not reach confirmation"),
    )

    confirmed = workspace._confirm_calibration_preview(preview)

    assert confirmed is None
    assert warnings and "0.647" in warnings[0]
    assert workspace.profile.revision == original_revision
    assert workspace.profile.calibration_id == "fixture-axis-map-1"
    assert not (tmp_path / "calibrations-unstable-reference" / f"{preview.calibration_id}.json").exists()
    workspace.shutdown()
    workspace.close()


def test_trajectory_completion_records_execution_statistics(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace

    from satellite_debug_tool.core.motion_platform import (
        MotionActionOutcome,
        MotionActionResult,
        PlatformPose,
        TrajectoryResult,
    )
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-trajectory-statistics")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(
            tmp_path / "calibrations-trajectory-statistics"
        ),
        session_root=tmp_path / "sessions-trajectory-statistics",
        motion_only=True,
    )
    events: list[tuple[str, str, dict]] = []
    monkeypatch.setattr(
        workspace,
        "_append_event",
        lambda message, *, event_type="workspace_event", details=None: events.append(
            (message, event_type, details or {})
        ),
    )
    arrival = MotionActionResult(
        action="trajectory",
        sent=True,
        outcome=MotionActionOutcome.SETTLED,
        motion_stopped=True,
        target_guard_passed=True,
        generation=0,
        started_monotonic_ns=1,
        settled_monotonic_ns=2,
        target_pose=PlatformPose(0.0, 0.0, 0.0, z_mm=100.0),
        target_pulses=(1, 1, 1, 1, 1, 1),
        final_pulses=(1, 1, 1, 1, 1, 1),
        errors_pulses=(0, 0, 0, 0, 0, 0),
        stationary_spans_pulses=(0, 0, 0, 0, 0, 0),
        maximum_error_pulses=0,
        maximum_error_mm=0.0,
        details="settled",
    )
    result = TrajectoryResult(
        intended_points=4000,
        sent_points=3999,
        skipped_points=1,
        maximum_lateness_ms=20.4,
        stopped=False,
        arrival=arrival,
    )

    workspace._absolute_targets["yaw"].setValue(10.0)
    workspace._on_control_finished("trajectory-test", result)
    assert workspace._absolute_targets["yaw"].value() == 10.0

    execution = next(item for item in events if item[1] == "trajectory_execution_completed")
    assert "3999/4000" in execution[0]
    assert execution[2] == {
        "intended_points": 4000,
        "sent_points": 3999,
        "skipped_points": 1,
        "maximum_lateness_ms": 20.4,
        "maximum_send_interval_ms": 0.0,
        "p95_send_interval_ms": 0.0,
        "p99_send_interval_ms": 0.0,
        "control_gap_count": 0,
        "timing_fault": False,
        "command_duration_ms": 0,
            "soft_center_requested": False,
            "fade_points": 0,
            "center_confirmed": False,
    }
    workspace._on_control_finished(
        "soft-center-test",
        replace(result, soft_center_requested=True, center_confirmed=True),
    )
    assert workspace._absolute_targets["yaw"].value() == workspace.profile.center_pose.yaw_deg
    workspace.shutdown()
    workspace.close()


def test_registered_model_installation_configuration_keeps_internal_id_read_only(
    qapp,
) -> None:
    from satellite_debug_tool.core.production import fixture_model_presets
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureProfileDialog

    profile = fixture_model_presets()[0].create_profile()
    dialog = FixtureProfileDialog(profile)

    assert dialog._model_combo.currentData() == "lingjing-a6-200mm"
    assert not dialog._model_combo.isEnabled()
    assert dialog._profile_id.isReadOnly()
    assert dialog._local_ipv4.isReadOnly()
    assert dialog._controller_ipv4.isReadOnly()
    assert all(not box.isEnabled() for box in dialog._sign_boxes.values())
    assert tuple(
        int(dialog._sign_boxes[axis].currentData())
        for axis in ("roll", "pitch", "yaw")
    ) == (-1, 1, -1)
    dialog.close()


def test_fixture_plot_projection_has_fixed_point_budget() -> None:
    from satellite_debug_tool.core.production import TimedAttitude
    from satellite_debug_tool.ui.fixture_plot_data import Envelope

    data = Envelope()
    for i in range(7201):
        stamp = i * 50_000_000
        data.add(stamp, TimedAttitude(stamp, i, -i, i))
    x, y = data.series(stamp)[0]
    assert len(x) <= 480
    assert x[0] >= 300
    assert y[-1] == 7200


def test_live_plot_scrolls_over_latest_minute(qapp) -> None:
    from satellite_debug_tool.core.production import TimedAttitude
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureAttitudePlot
    from satellite_debug_tool.ui.fixture_plot_data import FixturePlotData

    plot = FixtureAttitudePlot()
    plot.set_coordinate_valid(True)
    data = FixturePlotData(1_000_000_000)
    try:
        for i in range(1501):
            stamp = data.origin_ns + i * 50_000_000
            point = TimedAttitude(stamp, i % 10, 0., 0.)
            data.append("target", point, calibrated=True)
            data.append("measured", point, calibrated=True)
        plot.set_data(data)
        assert plot._plot.viewRange()[0] == pytest.approx([15., 75.])
        for curves in plot._curves.values():
            for curve in curves.values():
                x, _ = curve.getData()
                assert 0 < len(x) <= 480
                assert 15. <= x[0] <= x[-1] <= 75.
    finally:
        plot.close()


def test_customer_mode_hides_maintenance_and_keeps_daily_pose_controls(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureControlRequestType,
        FixtureProfileStore,
        Ms6222ControlLease,
        Ms6222FrameEnvelope,
        Ms6222FrameType,
        Ms6222InsRecord,
    )
    from satellite_debug_tool.i18n import tr
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-customer-mode")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-customer-mode"),
        reference_lease=Ms6222ControlLease(),
        customer_mode=True,
    )

    assert workspace._model_combo.isEnabled() is False
    assert workspace._installation_config.isHidden()
    assert not workspace._trajectory_group.isHidden()
    assert workspace._qualification_group.isHidden()
    assert workspace._calibration_group.isHidden()
    assert workspace._reset.isHidden()
    assert not workspace._manual_group.isHidden()
    assert not workspace._live_group.isHidden()
    assert workspace._reference_attitude.objectName() == "fixtureReferenceAttitude"
    assert workspace._reference_attitude.text()
    assert workspace._profile_group.title() == "摇摆台与姿态参考"
    assert workspace._safety_group.title() == "运动控制安全确认"
    assert workspace._session_start.text() == "开始控制会话"
    assert workspace._trajectory_group.title() == "组合连续摇摆"
    assert workspace._trajectory_start.text() == "开始组合摇摆"
    assert workspace._stop.text() == "缓停并回正"
    assert workspace._stop.parentWidget() is workspace._trajectory_group
    for axis, (enabled, amplitude, frequency, phase) in workspace._trajectory_axes.items():
        enabled.setChecked(True)
        amplitude.setValue({"roll": 2.0, "pitch": 1.5, "yaw": 1.0}[axis])
        frequency.setValue(0.1)
        phase.setValue({"roll": 0.0, "pitch": 90.0, "yaw": 180.0}[axis])
    trajectory = workspace._trajectory_profile()
    assert trajectory.roll.enabled and trajectory.pitch.enabled and trajectory.yaw.enabled
    assert trajectory.total_duration_s == pytest.approx(80.0)
    session_active_property = FixtureDebugWorkspace.session_active
    monkeypatch.setattr(
        FixtureDebugWorkspace,
        "session_active",
        property(lambda _workspace: True),
    )
    soft_center_requests = []
    workspace._control = type(
        "SoftCenterControl",
        (),
        {"request_soft_center": lambda _control: soft_center_requests.append(True)},
    )()
    workspace._on_control_busy(True)
    assert not workspace._preview_button.isEnabled()
    assert all(
        not widget.isEnabled()
        for widgets in workspace._trajectory_axes.values()
        for widget in widgets
    )
    workspace._on_control_started(
        "trajectory-request",
        FixtureControlRequestType.TRAJECTORY.value,
    )
    assert workspace._stop.isEnabled()
    # 高频平台状态刷新会禁用普通动作，但不能覆盖活动轨迹的缓停入口。
    workspace._set_motion_controls_enabled(False)
    assert workspace._stop.isEnabled()
    workspace._stop.click()
    assert soft_center_requests == [True]
    assert not workspace._stop.isEnabled()
    workspace._on_control_busy(False)
    assert workspace._preview_button.isEnabled()
    assert not workspace._stop.isEnabled()
    workspace._control = None
    monkeypatch.setattr(
        FixtureDebugWorkspace,
        "session_active",
        session_active_property,
    )
    invalid_record = Ms6222InsRecord(
        gps_week=0,
        gps_ms=0,
        message_sequence=0,
        time_state=0,
        gnss_state=0,
        fix_type=0,
        ekf_state=0,
        latitude_deg=0.0,
        longitude_deg=0.0,
        altitude_m=0.0,
        height_m=0.0,
        velocity_n_m_s=0.0,
        velocity_e_m_s=0.0,
        velocity_u_m_s=0.0,
        roll_deg=0.0,
        pitch_deg=0.0,
        yaw_deg=153.5,
        latitude_std=0.0,
        longitude_std=0.0,
        altitude_std=0.0,
        velocity_n_std=0.0,
        velocity_e_std=0.0,
        velocity_u_std=0.0,
        roll_std_deg=0.0,
        pitch_std_deg=0.0,
        yaw_std_deg=0.02,
    )
    workspace._on_ms_connection_changed(True, "MS-TEST")
    workspace._on_ms_frame(
        Ms6222FrameEnvelope(
            frame_type=Ms6222FrameType.INSPVAXB,
            raw=b"valid-crc-invalid-quality",
            host_monotonic_ns=time.monotonic_ns(),
            host_wall_time_ns=time.time_ns(),
            crc_valid=True,
            protocol_version=1,
            record=invalid_record,
        )
    )
    workspace._refresh_reference_readouts()
    assert "153.500" not in workspace._reference_attitude.text()
    assert tr("Reference quality invalid") in workspace._reference_attitude.text()
    assert workspace._session_end.text() == "结束控制会话"
    workspace.retranslate_ui()
    assert workspace._profile_group.title() == "摇摆台与姿态参考"
    assert workspace._safety_group.title() == "运动控制安全确认"
    assert workspace._session_start.text() == "开始控制会话"
    assert workspace._trajectory_group.title() == "组合连续摇摆"
    assert workspace._trajectory_start.text() == "开始组合摇摆"
    workspace.shutdown()
    workspace.close()


def test_fixture_workspace_publishes_platform_target_and_invalid_reference_facts(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.motion_platform import MotionCommandEvent, PlatformPose
    from satellite_debug_tool.core.production import (
        FixtureAttitudeSource,
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        FixtureTelemetryBus,
        Ms6222FrameEnvelope,
        Ms6222FrameType,
        Ms6222InsRecord,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    monkeypatch.setenv("HOME", str(tmp_path))
    profile_store = FixtureProfileStore(tmp_path / "profiles-telemetry")
    profile_store.save(_profile())
    telemetry = FixtureTelemetryBus()
    published = []
    telemetry.sample_published.connect(published.append)
    workspace = FixtureDebugWorkspace(
        Settings(),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-telemetry"),
        telemetry=telemetry,
        motion_only=True,
    )
    pose = PlatformPose(1.0, 2.0, 3.0, z_mm=100.0)
    workspace._on_platform_send(
        MotionCommandEvent(
            action="pose",
            raw_command=b"command",
            target_pose=pose,
            target_pulses=(1, 2, 3, 4, 5, 6),
            duration_ms=1000,
            monotonic_ns=time.monotonic_ns(),
            generation=1,
        ),
        "pose",
        7,
    )
    invalid_record = Ms6222InsRecord(
        gps_week=0,
        gps_ms=0,
        message_sequence=0,
        time_state=0,
        gnss_state=0,
        fix_type=0,
        ekf_state=0,
        latitude_deg=0.0,
        longitude_deg=0.0,
        altitude_m=0.0,
        height_m=0.0,
        velocity_n_m_s=0.0,
        velocity_e_m_s=0.0,
        velocity_u_m_s=0.0,
        roll_deg=0.0,
        pitch_deg=0.0,
        yaw_deg=153.5,
        latitude_std=0.0,
        longitude_std=0.0,
        altitude_std=0.0,
        velocity_n_std=0.0,
        velocity_e_std=0.0,
        velocity_u_std=0.0,
        roll_std_deg=0.01,
        pitch_std_deg=0.01,
        yaw_std_deg=0.02,
    )
    workspace._on_ms_frame(
        Ms6222FrameEnvelope(
            frame_type=Ms6222FrameType.INSPVAXB,
            raw=b"invalid-quality",
            host_monotonic_ns=time.monotonic_ns() + 30_000_000,
            host_wall_time_ns=time.time_ns(),
            crc_valid=True,
            protocol_version=1,
            record=invalid_record,
        )
    )

    assert [sample.source for sample in published] == [
        FixtureAttitudeSource.PLATFORM_TARGET,
        FixtureAttitudeSource.MS6222_TRUE_HEADING,
        FixtureAttitudeSource.MS6222_RELATIVE,
    ]
    assert published[0].metadata_event()["quality"]["fact"] == "command_sent"
    assert not published[1].valid and not published[2].valid
    assert published[2].invalid_reason == "reference_quality_invalid"
    workspace.shutdown()
    workspace.close()


def test_fixture_workspace_selects_model_and_materializes_internal_profile(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    profile_store = FixtureProfileStore(tmp_path / "profiles-model")
    workspace = FixtureDebugWorkspace(
        settings,
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-model"),
        session_root=tmp_path / "sessions-model",
        motion_only=True,
    )

    assert workspace._model_combo.count() == 1
    assert workspace._model_combo.currentText() == "南京灵境六自由度平台（200 mm）"
    assert workspace.profile is not None
    assert workspace.profile.model_id == "lingjing-a6-200mm"
    assert workspace.profile.profile_id == "lingjing-a6-200mm-01"
    assert profile_store.load("lingjing-a6-200mm-01") == workspace.profile
    assert settings.get("production.fixture_profile_id") == "lingjing-a6-200mm-01"
    assert not hasattr(workspace, "_profile_new")
    assert not hasattr(workspace, "_profile_reload")
    workspace.shutdown()
    workspace.close()


def test_automatic_qualification_one_click_opens_reference_before_session(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    settings = _settings(tmp_path, monkeypatch)
    workspace = FixtureDebugWorkspace(
        settings,
        FixtureControlLease(),
        profile_store=FixtureProfileStore(tmp_path / "profiles-one-click"),
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-one-click"),
        session_root=tmp_path / "sessions-one-click",
        motion_only=False,
    )
    for check in workspace._safety_checks:
        check.setChecked(True)
    workspace._serial_combo.setEditText("COM7")
    opened: list[str] = []

    def open_reference() -> None:
        opened.append(workspace._serial_combo.currentText())
        workspace._ms_worker = object()  # type: ignore[assignment]

    monkeypatch.setattr(workspace, "_toggle_ms_connection", open_reference)
    workspace._update_start_gate()

    assert not workspace.session_active
    assert workspace._qualification_start.isEnabled()
    workspace._toggle_qualification()

    assert opened == ["COM7"]
    assert workspace._qualification_start_pending
    assert not workspace.session_active
    assert workspace._qualification_start.isEnabled()

    workspace._qualification_start_pending = False
    workspace._ms_worker = None
    workspace.shutdown()
    workspace.close()


def test_fixture_workspace_preserves_installation_endpoints_and_reconciles_model_facts(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from dataclasses import replace

    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        fixture_model_preset,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    settings.set("production.fixture_profile_id", "lingjing-a6-200mm-01")
    profile_store = FixtureProfileStore(tmp_path / "profiles-endpoint-upgrade")
    old_profile = replace(
        fixture_model_preset("lingjing-a6-200mm").create_profile(),
        local_ipv4="192.168.15.99",
        command_port=9800,
        pitch_sign=-1,
    )
    profile_store.save(old_profile)

    workspace = FixtureDebugWorkspace(
        settings,
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-endpoint-upgrade"),
        session_root=tmp_path / "sessions-endpoint-upgrade",
        motion_only=True,
    )

    assert workspace.profile is not None
    assert workspace.profile.revision == 2
    assert workspace.profile.local_ipv4 == "192.168.15.99"
    assert workspace.profile.feedback_port == 8410
    assert workspace.profile.controller_ipv4 == "192.168.15.201"
    assert workspace.profile.command_port == 9800
    assert (workspace.profile.roll_sign, workspace.profile.pitch_sign, workspace.profile.yaw_sign) == (-1, 1, -1)
    assert workspace.profile.center_pose == old_profile.center_pose
    assert profile_store.load(old_profile.profile_id) == workspace.profile
    workspace.shutdown()
    workspace.close()


@pytest.mark.parametrize("customer_mode", [True, False])
def test_session_requires_three_safety_checks_and_records_no_assumed_center(
    qapp, tmp_path: Path, monkeypatch, customer_mode: bool,
) -> None:
    from satellite_debug_tool.core.motion_platform import MotionPlatformError
    from satellite_debug_tool.core.production import FixtureSessionConclusion

    commands = []
    workspace = _m74_workspace(tmp_path, monkeypatch, commands=commands, customer_mode=customer_mode)
    try:
        checks = workspace._safety_checks
        assert [check.text() for check in checks] == ["运动区域已清空", "急停可用", "设备安装牢固"]
        for missing in checks:
            for check in checks:
                check.setChecked(check is not missing)
            assert not workspace._session_start.isEnabled()
            with pytest.raises(MotionPlatformError, match="safety confirmations"):
                workspace.start_engineering_session()
        for check in checks:
            check.setChecked(True)
        assert workspace._session_start.isEnabled()
        session = workspace.start_engineering_session()
        assert _wait_until(qapp, workspace._move.isEnabled)
        assert workspace._confirmed_motion_pose is None
        workspace._begin_session_finish(conclusion=FixtureSessionConclusion.INCONCLUSIVE, notes="")
        assert _wait_until(qapp, lambda: not workspace.session_active and workspace._finalizer is None)
        assert commands == []
        summary = json.loads((session / "summary.json").read_text(encoding="utf-8"))
        assert summary["counts"]["targets"] == 0
        assert all(not check.isChecked() for check in checks)
    finally:
        workspace.shutdown()
        workspace.close()


def test_motion_session_start_gate_uses_profile_and_safety_confirmation(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    monkeypatch.setenv("HOME", str(tmp_path))
    settings = Settings()
    workspace = FixtureDebugWorkspace(
        settings,
        FixtureControlLease(),
        profile_store=FixtureProfileStore(tmp_path / "profiles-service-gate"),
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-service-gate"),
        session_root=tmp_path / "sessions-service-gate",
        controller_factory=_controller_factory(),
        motion_only=True,
    )
    for check in workspace._safety_checks:
        check.setChecked(True)

    assert workspace._session_start.isEnabled()

    workspace.shutdown()
    workspace.close()


def test_engineering_session_requires_no_batch_dut_or_reference(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibration,
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        FixtureSessionConclusion,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles")
    profile_store.save(_profile())
    commands = []
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations"),
        session_root=tmp_path / "sessions",
        controller_factory=_controller_factory(commands),
    )

    assert workspace.profile is not None
    assert not workspace._session_start.isEnabled()
    for check in workspace._safety_checks:
        check.setChecked(True)
    assert workspace._session_start.isEnabled()

    session_dir = workspace.start_engineering_session()
    assert workspace.session_active
    assert workspace._ms_worker is None
    workspace._control.controller.add_command_callback(
        lambda event: workspace._recorder.record("commands", "sent", event)
    )
    assert _wait_until(
        qapp,
        lambda: workspace._control.controller.snapshot.state.value == "ready",
    )
    assert _wait_until(qapp, workspace._move.isEnabled)
    workspace._absolute_targets["roll"].setValue(4.0)
    workspace._duration.setValue(0.3)
    workspace._move.click()
    assert _wait_until(qapp, lambda: len(workspace._run_summaries) == 1)
    assert len(commands) == 1
    assert commands[0][0].startswith(b"\xAA\x55\x00\x1b\xC0")
    assert commands[0][1] == ("192.168.15.201", 7408)

    workspace._begin_session_finish(
        conclusion=FixtureSessionConclusion.INCONCLUSIVE,
        notes="reference not installed",
    )
    assert _wait_until(
        qapp,
        lambda: not workspace.session_active and workspace._finalizer is None,
    )

    manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "complete"
    assert manifest["result_class"] == "ENGINEERING_ONLY"
    assert summary["counts"]["ms_frames"] == 0
    assert summary["counts"]["commands"] == 1
    from satellite_debug_tool.core.production.fixture_binary import iter_commands
    assert next(iter_commands(session_dir)).target_pose.roll_deg == pytest.approx(4.0)
    assert summary["metrics"]["coordinate_valid"] is False
    assert all(not check.isChecked() for check in workspace._safety_checks)
    workspace.shutdown()


def test_finishing_keeps_ms_evidence_until_current_a6t_completion(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        FixtureSessionConclusion,
        Ms6222FrameEnvelope,
        Ms6222FrameType,
        TimedAttitude,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-finish-window")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(
            tmp_path / "calibrations-finish-window"
        ),
        session_root=tmp_path / "sessions-finish-window",
        controller_factory=_controller_factory(),
    )
    for check in workspace._safety_checks:
        check.setChecked(True)
    session_dir = workspace.start_engineering_session()
    completion_ns = time.monotonic_ns() + 200_000_000
    workspace._targets.append(TimedAttitude(completion_ns, 0.0, 0.0, 0.0))

    workspace._begin_session_finish(
        conclusion=FixtureSessionConclusion.INCONCLUSIVE,
        notes="finish-window evidence",
    )

    assert workspace._session_accepting_frames
    workspace._on_ms_frame(
        Ms6222FrameEnvelope(
            frame_type=Ms6222FrameType.UNKNOWN,
            raw=b"noise",
            host_monotonic_ns=time.monotonic_ns(),
            host_wall_time_ns=time.time_ns(),
            crc_valid=False,
            protocol_version=0,
            record=None,
            error="noise",
        )
    )
    assert _wait_until(
        qapp,
        lambda: not workspace.session_active and workspace._finalizer is None,
    )

    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["counts"]["ms_frames"] == 1
    assert summary["counts"]["ms_invalid"] == 1
    workspace.shutdown()


def test_long_session_analysis_runs_outside_the_ui_thread(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibration,
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        FixtureSessionConclusion,
        TimedAttitude,
    )
    from satellite_debug_tool.ui import fixture_debug_workspace as fixture_ui

    profile_store = FixtureProfileStore(tmp_path / "profiles-background-analysis")
    profile_store.save(_profile())
    finalization_threads = []
    original_finalizer = fixture_ui._SessionFinalizeThread

    def observed_finalizer(*args, **kwargs):
        finalization_threads.append(threading.get_ident())
        return original_finalizer(*args, **kwargs)

    monkeypatch.setattr(fixture_ui, "_SessionFinalizeThread", observed_finalizer)
    workspace = fixture_ui.FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(
            tmp_path / "calibrations-background-analysis"
        ),
        session_root=tmp_path / "sessions-background-analysis",
        controller_factory=_controller_factory(),
    )
    for check in workspace._safety_checks:
        check.setChecked(True)
    session_dir = workspace.start_engineering_session()
    workspace._calibration = FixtureCalibration(
        calibration_id="MS6222-CAL-BACKGROUND",
        profile_id=workspace.profile.profile_id,
        profile_sha256=workspace.profile.sha256,
        created_utc="2026-08-23T00:00:00+00:00",
        sensor_axis_for_logical=("roll", "pitch", "yaw"),
        logical_signs=(1, 1, 1),
        zero_offsets_deg=(0.0, 0.0, 0.0),
        response_matrix=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        cross_coupling_ratio=(0.0, 0.0, 0.0),
        static_noise_std_deg=(0.0, 0.0, 0.0),
        sample_coverage_ratio=1.0,
        confirmed=True,
    )
    now_ns = time.monotonic_ns()
    workspace._targets.clear()
    workspace._targets.extend(
        (
            TimedAttitude(now_ns, 0.0, 0.0, 0.0),
            TimedAttitude(now_ns + 100_000_000, 1.0, 0.0, 0.0),
        )
    )
    workspace._measurements.append(
        TimedAttitude(now_ns + 50_000_000, 0.5, 0.0, 0.0)
    )
    recorder = workspace._recorder
    assert recorder is not None
    from satellite_debug_tool.tests.test_fixture_session import _submit_target, _submit_measurement
    _submit_target(recorder, TimedAttitude(now_ns, 0.0, 0.0, 0.0))
    _submit_measurement(recorder, workspace._measurements[-1])
    analysis_threads = []
    original_generate = recorder.generate_comparison_sample

    def traced_generate(*args, **kwargs):
        analysis_threads.append(threading.get_ident())
        time.sleep(0.1)
        return original_generate(*args, **kwargs)

    monkeypatch.setattr(recorder, "generate_comparison_sample", traced_generate)
    ui_thread = threading.get_ident()
    started = time.monotonic()
    workspace._begin_session_finish(
        conclusion=FixtureSessionConclusion.INCONCLUSIVE,
        notes="background analysis",
    )
    assert time.monotonic() - started < 0.05
    assert _wait_until(
        qapp,
        lambda: not workspace.session_active and workspace._finalizer is None,
    )

    assert finalization_threads == [ui_thread]
    assert analysis_threads and analysis_threads[0] != ui_thread
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert summary["counts"]["comparisons"] == 1
    workspace.shutdown()


def test_event_recording_failure_finalizes_session_as_incomplete(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.i18n import tr
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-event-failure")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(
            tmp_path / "calibrations-event-failure"
        ),
        session_root=tmp_path / "sessions-event-failure",
        controller_factory=_controller_factory(),
    )
    for check in workspace._safety_checks:
        check.setChecked(True)
    session_dir = workspace.start_engineering_session()
    recorder = workspace._recorder
    assert recorder is not None

    def fail_record_event(*_args, **_kwargs) -> None:
        raise RuntimeError("event evidence disk failed")

    monkeypatch.setattr(recorder, "record_event", fail_record_event)
    workspace._append_event("trigger event evidence failure")

    assert _wait_until(
        qapp,
        lambda: not workspace.session_active and workspace._finalizer is None,
    )
    manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "incomplete"
    assert summary["status"] == "incomplete"
    assert "event evidence disk failed" in summary["metrics"]["abort_reason"]
    event_text = workspace._event_log.toPlainText()
    assert tr("Session incomplete: {path}", path=str(session_dir)) in event_text
    assert tr("Session saved: {path}", path=str(session_dir)) not in event_text
    workspace.shutdown()


def test_ms_frame_recording_failure_finalizes_session_as_incomplete(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        Ms6222FrameEnvelope,
        Ms6222FrameType,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-ms-failure")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-ms-failure"),
        session_root=tmp_path / "sessions-ms-failure",
        controller_factory=_controller_factory(),
    )
    for check in workspace._safety_checks:
        check.setChecked(True)
    session_dir = workspace.start_engineering_session()
    recorder = workspace._recorder
    assert recorder is not None

    def fail_record_ms_frame(*_args, **_kwargs) -> None:
        raise RuntimeError("MS evidence disk failed")

    monkeypatch.setattr(recorder, "record_ms_frame", fail_record_ms_frame)
    workspace._on_ms_frame(
        Ms6222FrameEnvelope(
            frame_type=Ms6222FrameType.UNKNOWN,
            raw=b"evidence",
            host_monotonic_ns=time.monotonic_ns(),
            host_wall_time_ns=time.time_ns(),
            crc_valid=False,
            protocol_version=0,
            record=None,
            error="test frame",
        )
    )

    assert _wait_until(
        qapp,
        lambda: not workspace.session_active and workspace._finalizer is None,
    )
    manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "incomplete"
    assert summary["status"] == "incomplete"
    assert "MS evidence disk failed" in summary["metrics"]["abort_reason"]
    workspace.shutdown()


def test_metric_finalization_failure_produces_incomplete_result(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import (
        FixtureCalibration,
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
        FixtureSessionConclusion,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-metric-failure")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(
            tmp_path / "calibrations-metric-failure"
        ),
        session_root=tmp_path / "sessions-metric-failure",
        controller_factory=_controller_factory(),
    )
    for check in workspace._safety_checks:
        check.setChecked(True)
    session_dir = workspace.start_engineering_session()
    recorder = workspace._recorder
    assert recorder is not None

    workspace._calibration = FixtureCalibration(
        calibration_id="MS6222-CAL-METRIC-FAILURE",
        profile_id=workspace.profile.profile_id,
        profile_sha256=workspace.profile.sha256,
        created_utc="2026-08-23T00:00:00+00:00",
        sensor_axis_for_logical=("roll", "pitch", "yaw"),
        logical_signs=(1, 1, 1),
        zero_offsets_deg=(0.0, 0.0, 0.0),
        response_matrix=((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),
        cross_coupling_ratio=(0.0, 0.0, 0.0),
        static_noise_std_deg=(0.0, 0.0, 0.0),
        sample_coverage_ratio=1.0,
        confirmed=True,
    )

    def fail_generate_comparisons(*_args, **_kwargs) -> None:
        raise RuntimeError("metric evidence disk failed")

    monkeypatch.setattr(
        recorder,
        "generate_comparison_sample",
        fail_generate_comparisons,
    )
    workspace._begin_session_finish(
        conclusion=FixtureSessionConclusion.INCONCLUSIVE,
        notes="metric finalization",
    )

    assert _wait_until(
        qapp,
        lambda: not workspace.session_active and workspace._finalizer is None,
    )
    manifest = json.loads((session_dir / "manifest.json").read_text(encoding="utf-8"))
    summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
    assert manifest["status"] == "incomplete"
    assert summary["status"] == "incomplete"
    assert "metric evidence disk failed" in summary["metrics"]["abort_reason"]
    workspace.shutdown()


def test_leaving_inactive_fixture_page_clears_safety_confirmations(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from satellite_debug_tool.core.production import FixtureProfileStore
    from satellite_debug_tool.ui.production_workspace import ProductionWorkspace

    settings = _settings(tmp_path, monkeypatch)
    FixtureProfileStore(tmp_path / ".satellite_debug_tool" / "fixture_profiles").save(
        _profile()
    )
    workspace = ProductionWorkspace(settings)
    workspace.activate_view()
    workspace._switch_subpage(1)
    assert workspace._fixture_debug is not None
    for check in workspace._fixture_debug._safety_checks:
        check.setChecked(True)
    assert all(check.isChecked() for check in workspace._fixture_debug._safety_checks)

    workspace._switch_subpage(0)

    assert workspace._subpages.currentIndex() == 0
    assert all(
        not check.isChecked() for check in workspace._fixture_debug._safety_checks
    )
    workspace.close()


def test_fixture_workspace_runtime_retranslates_dynamic_status(
    qapp,
    tmp_path: Path,
    monkeypatch,
    request,
) -> None:
    from itertools import combinations

    from PySide6.QtCore import QPoint, QRect
    from PySide6.QtWidgets import QSplitter

    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureProfileStore,
        FixtureRuntime,
        Ms6222StreamParser,
    )
    from satellite_debug_tool.core.production.ms6222_protocol import append_ms6222_crc
    from satellite_debug_tool.i18n import initialize_translation_manager
    from satellite_debug_tool.tests.test_ms6222_protocol import _gnss_frame, _ins_frame
    from satellite_debug_tool.ui import qss
    from satellite_debug_tool.ui.customer_fixture_dialog import CustomerFixtureDialog

    monkeypatch.delenv("SATELLITE_DEBUG_LOCALE", raising=False)
    settings = _settings(tmp_path, monkeypatch)
    settings.set("ui.language", "zh_CN")
    manager = initialize_translation_manager(qapp, settings)
    manager.set_preference("zh_CN")
    profile_store = FixtureProfileStore(tmp_path / "profiles-i18n")
    profile_store.save(_profile())
    runtime = FixtureRuntime(
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-i18n"),
    )
    dialog = CustomerFixtureDialog(settings, runtime)
    request.addfinalizer(dialog.close)
    dialog.setStyleSheet(qss.build("light", "small"))
    workspace = dialog.workspace
    workspace.set_theme("light", "small")
    # 轨迹组横向尺寸可随本机字体变宽，手动控制仍应完整显示。
    workspace._trajectory_group.setMinimumWidth(660)
    for spin in workspace._absolute_targets.values():
        spin.setValue(spin.minimum())
    dialog.resize(960, 620)
    dialog.show()
    assert workspace._attitude_plot.isHidden()
    workspace._show_plot.click()
    qapp.processEvents()
    splitter = workspace.findChild(QSplitter)
    splitter.widget(0).setMaximumWidth(438)
    splitter.setSizes([438, 520])
    workspace._manual_group.layout().setColumnMinimumWidth(1, 180)
    assert workspace._profile_status.text().startswith("档案有效")

    def assert_critical_controls_and_readouts_fit():
        qapp.processEvents()
        assert (dialog.width(), dialog.height()) == (960, 620)
        for control in (
            *workspace._manual_labels.values(),
            workspace._move,
            workspace._center,
        ):
            assert control.visibleRegion().boundingRect() == control.rect()
            assert control.fontMetrics().horizontalAdvance(control.text()) <= control.width()
        for spin in workspace._absolute_targets.values():
            assert spin.visibleRegion().boundingRect() == spin.rect()
            assert spin.suffix().strip() == "°"
            editor = spin.lineEdit()
            assert editor.fontMetrics().horizontalAdvance(editor.text()) <= editor.width()
        assert workspace._duration.visibleRegion().boundingRect() == workspace._duration.rect()
        duration_editor = workspace._duration.lineEdit()
        assert duration_editor.fontMetrics().horizontalAdvance(duration_editor.text()) <= duration_editor.width()

        readouts = (
            workspace._reference_attitude,
            workspace._reference_position,
        )
        for readout in readouts:
            assert readout.visibleRegion().boundingRect() == readout.rect()
            assert readout.heightForWidth(readout.width()) <= readout.height()
        plot = workspace._attitude_plot
        assert not plot.visibleRegion().isEmpty()
        boxes = [
            QRect(widget.mapTo(dialog, QPoint()), widget.size())
            for widget in (*readouts, plot)
        ]
        assert all(not first.intersects(second) for first, second in combinations(boxes, 2))

    manager.set_preference("en_US")
    qapp.processEvents()

    assert workspace._profile_status.text().startswith("Profile valid")
    assert workspace._ms_status.text() == "Reference disconnected"
    assert [check.text() for check in workspace._safety_checks] == [
        "Area is clear", "Emergency stop is available", "Fixture is secured",
    ]
    assert workspace._manual_labels["roll"].text() == "Target roll"
    assert workspace._manual_labels["pitch"].text() == "Target pitch"
    assert workspace._manual_labels["yaw"].text() == "Target yaw"
    duration_label = workspace._manual_labels["duration"]
    assert duration_label.text() == "Total completion time"
    # 原生 Windows 报告该英文标签有 273 px 的文字宽度。
    for font_px in range(10, 41):
        duration_label.setStyleSheet(f"font-size: {font_px}px;")
        if duration_label.fontMetrics().horizontalAdvance(duration_label.text()) >= 273:
            break
    assert duration_label.fontMetrics().horizontalAdvance(duration_label.text()) >= 273

    workspace._on_ms_connection_changed(True, "MS-TEST")
    assert "Waiting for attitude" in workspace._reference_attitude.text()
    assert "Waiting for GNSS position" in workspace._reference_position.text()
    workspace._calibration = _m74_confirmed_calibration(workspace.profile)
    ins = bytearray(_ins_frame()[:-4])
    struct.pack_into("<ddd", ins, 88, -179.5, 83.625, -27.25)
    gnss = bytearray(_gnss_frame(v2=True)[:-4])
    struct.pack_into("<ddf", gnss, 36, -179.99999999, -89.99999999, 12345.875)
    frames = append_ms6222_crc(ins) + append_ms6222_crc(gnss)
    for envelope in Ms6222StreamParser().feed(frames):
        workspace._on_ms_frame(envelope)
    workspace._refresh_reference_readouts()
    assert "absolute attitude" in workspace._reference_attitude.text()
    assert "yaw" not in workspace._reference_attitude.text().lower()
    assert "Roll -179.500° | Pitch 83.625° | Heading 332.750°" in workspace._reference_attitude.text()
    assert "Ellipsoid height 12345.875 m" in workspace._reference_position.text()
    assert "-179.99999999°" in workspace._reference_position.text()
    assert "-89.99999999°" in workspace._reference_position.text()
    assert_critical_controls_and_readouts_fit()

    manager.set_preference("zh_CN")
    qapp.processEvents()
    assert [check.text() for check in workspace._safety_checks] == [
        "运动区域已清空", "急停可用", "设备安装牢固",
    ]
    assert "横滚" in workspace._manual_labels["roll"].text()
    assert "俯仰" in workspace._manual_labels["pitch"].text()
    assert "偏航" in workspace._manual_labels["yaw"].text()
    assert "绝对姿态" in workspace._reference_attitude.text()
    assert "偏航" not in workspace._reference_attitude.text()
    assert "横滚 -179.500° | 俯仰 83.625° | 航向 332.750°" in workspace._reference_attitude.text()
    assert "椭球高 12345.875 m" in workspace._reference_position.text()
    assert_critical_controls_and_readouts_fit()


def test_active_session_requires_close_confirmation(
    qapp,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from PySide6.QtWidgets import QMessageBox

    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore,
        FixtureControlLease,
        FixtureProfileStore,
    )
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile_store = FixtureProfileStore(tmp_path / "profiles-close")
    profile_store.save(_profile())
    workspace = FixtureDebugWorkspace(
        _settings(tmp_path, monkeypatch),
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations-close"),
        session_root=tmp_path / "sessions-close",
        controller_factory=_controller_factory(),
    )
    for check in workspace._safety_checks:
        check.setChecked(True)
    workspace.start_engineering_session()

    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Cancel,
    )
    assert not workspace.confirm_shutdown()
    monkeypatch.setattr(
        QMessageBox,
        "warning",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    assert workspace.confirm_shutdown()
    workspace.shutdown()
    workspace.close()


def test_live_plot_switch_preserves_recording_and_comparisons(qapp, tmp_path, monkeypatch) -> None:
    from satellite_debug_tool.core.motion_platform import MotionCommandEvent, PlatformPose
    from satellite_debug_tool.core.production import Ms6222StreamParser
    from satellite_debug_tool.core.production.fixture_session import FixtureSessionRecorder
    from satellite_debug_tool.io import DataRecorder
    from satellite_debug_tool.io.data_importer import DataImporter
    from satellite_debug_tool.tests.test_ms6222_protocol import _ins_frame

    start = time.monotonic_ns() + 1_000_000_000
    parser = Ms6222StreamParser()
    frames = [
        parser.feed(
            _ins_frame(), host_monotonic_ns=start + i * 25_000_000 + 5_000_000,
            host_wall_time_ns=1_800_000_000_000_000_000 + i * 25_000_000,
        )[0] for i in range(9)
    ]

    def replay(name, toggles):
        root = tmp_path / name
        root.mkdir()
        view = _m74_workspace(root, monkeypatch)
        view.activate_view()
        view._on_ms_connection_changed(True, "MS")
        view._calibration = _m74_confirmed_calibration(view.profile)
        view._attitude_plot.set_coordinate_valid(True)
        recorder = FixtureSessionRecorder(view.profile, root=root)
        directory = recorder.start()
        view._recorder = recorder
        view._session_accepting_frames = True
        sdb = DataRecorder(root / "device.sdb", format_version=3)
        assert sdb.start()
        view._telemetry.sample_published.connect(
            lambda sample: sdb.write_metadata_event(sample.metadata_event(), host_timestamp_ns=sample.host_wall_time_ns)
        )
        try:
            for i, frame in enumerate(frames):
                if i in toggles:
                    view._show_plot.click()
                event = MotionCommandEvent(
                    "trajectory_point", bytes([i]), PlatformPose(i, 2, 3, z_mm=100),
                    (1,) * 6, 25, frame.host_monotonic_ns - 5_000_000, 1,
                )
                recorder.record("commands", "sent", event)
                view._on_platform_send(event, "trajectory_point", i)
                view._on_ms_frame(frame)
                view._refresh_plot()
            comparisons = recorder.generate_comparison_sample(calibration=view._calibration, max_target_gap_s=0.5)
            assert len(comparisons) == len(frames) - 1
            assert view._latest_calibrated == view._calibration.apply(view._measurements[-1])
        finally:
            view._session_accepting_frames = False
            view._recorder = None
            recorder.abort(reason="offline replay")
            assert sdb.stop()
            view.shutdown()
            view.close()
        events = DataImporter.open_sdb(sdb.filepath).metadata_events
        assert len(events) == 3 * len(frames)
        return (
            [(e["source"], e["host_monotonic_ns"], e["valid"], e["roll_deg"], e["yaw_deg"]) for e in events],
            comparisons,
            [(directory / filename).read_bytes() for filename in (
                "platform_commands.bin", "ms6222.bin",
            )],
        )

    reference = replay("closed", ())
    assert replay("open", (0,)) == reference
    assert replay("toggle", (0, 3, 6)) == reference
