"""M75 GEO 弹窗交互与摇摆台运动入口回归。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import struct
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QComboBox, QLabel, QMessageBox, QPushButton, QWidget

from satellite_debug_tool.core.motion_platform import MotionActionResult, PlatformPose
from satellite_debug_tool.core.production.fixture_control import GeoMotionAuthorization
from satellite_debug_tool.core.production.fixture_geo import GeoStation, MountAngles
from satellite_debug_tool.core.production.fixture_geo_alignment import AlignmentStatus
from satellite_debug_tool.core.production.fixture_profile import fixture_model_presets
from satellite_debug_tool.core.production.fixture_telemetry import FixtureTelemetryBus
from satellite_debug_tool.i18n import tr
from satellite_debug_tool.tests.motion_fakes import ConfirmedMotionController
from satellite_debug_tool.ui import fixture_geo_dialog
from satellite_debug_tool.ui.fixture_geo_dialog import FixtureGeoDialog


_STATION = (32.0603, 118.7969, 20.0)
_SATELLITE_AZIMUTH_DEG = 190.836621
_SATELLITE_EL_DEG = 52.177861
_NS_PER_MS = 1_000_000


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance() or QApplication([])
    yield app


class _Workspace(QWidget):
    def __init__(self) -> None:
        super().__init__()
        self.now_ns = 10_000_000_000
        self.profile = fixture_model_presets()[0].create_profile()
        self.telemetry = FixtureTelemetryBus(self)
        self.connection = self.telemetry.set_reference_connected(True, source=self)
        self.controller = ConfirmedMotionController(
            self.profile.to_motion_config(), clock_ns=lambda: self.now_ns,
        )
        self.confirmed = self.controller.wait_for_target(
            self.profile.center_pose, action="recover_to_center",
        )
        self.start_queries = 0
        self.submissions: list[tuple[PlatformPose, int, GeoMotionAuthorization]] = []
        self.events: list[tuple[str, dict]] = []

    def geo_reference(self):
        return self.telemetry.geo_reference_snapshot(self.connection, now_ns=self.now_ns)

    def geo_stable_attitude(self, *, after_ns: int):
        return self.telemetry.geo_stable_attitude(
            self.connection, after_ns=after_ns, now_ns=self.now_ns,
        )

    def geo_confirmed_start(self) -> MotionActionResult:
        self.start_queries += 1
        return self.confirmed

    def geo_submit(self, pose: PlatformPose, duration_ms: int, authorization: GeoMotionAuthorization) -> str:
        self.submissions.append((pose, duration_ms, authorization))
        return f"request-{len(self.submissions)}"

    def geo_activity_changed(self) -> None:
        pass

    def geo_record(self, _message: str, event_type: str, details: dict) -> None:
        self.events.append((event_type, details))

    def sample(
        self, *, roll: float = 0.0, pitch: float = 0.0,
        heading: float = _SATELLITE_AZIMUTH_DEG, heading_fix: int = 1, longitude: float = _STATION[1],
    ) -> None:
        self.now_ns += 100 * _NS_PER_MS
        latitude, _, height = _STATION
        self.telemetry.publish_reference_attitude(
            host_monotonic_ns=self.now_ns, connection=self.connection,
            gnss_state=3, roll_deg=roll, pitch_deg=pitch, yaw_deg=heading,
            roll_std_deg=0.02, pitch_std_deg=0.02, yaw_std_deg=0.03,
        )
        self.telemetry.publish_reference_position(
            host_monotonic_ns=self.now_ns, connection=self.connection,
            latitude_deg=latitude, longitude_deg=longitude, altitude_m=height,
            fix_sign=4, yaw_sign=heading_fix, heading_std_deg=0.03,
        )


@pytest.fixture
def geo_dialog(qapp, tmp_path: Path, monkeypatch):
    workspace = _Workspace()
    monkeypatch.setattr(fixture_geo_dialog, "time", SimpleNamespace(monotonic_ns=lambda: workspace.now_ns))
    dialog = FixtureGeoDialog(workspace, tmp_path)
    dialog.open_for_fixture()
    dialog._longitude.setValue(113.0)
    yield dialog, workspace
    dialog.close()
    workspace.close()


def _prepare_preview(dialog: FixtureGeoDialog, workspace: _Workspace, *, evidence: str = "") -> None:
    for _ in range(6):
        workspace.sample()
    dialog._panel_angles[1].setValue(-30.0)
    dialog._auto.setChecked(True)
    dialog._travel.setValue(15.0)
    dialog._duration.setValue(8.0)
    dialog._evidence.setText(evidence)
    dialog._preview_button.click()
    assert dialog._preview is not None, dialog._status.text()


def test_calculation_uses_current_ins_and_gnss_without_opening_motion_gate(geo_dialog) -> None:
    dialog, workspace = geo_dialog
    workspace.sample(heading_fix=2)
    assert not dialog._auto.isChecked()
    assert not dialog._execute.isEnabled()

    dialog._calculate.click()

    flat = dialog._computed
    assert flat is not None, dialog._status.text()
    assert flat.station == GeoStation(*_STATION)
    assert flat.look.azimuth_deg == pytest.approx(_SATELLITE_AZIMUTH_DEG, abs=1e-6)
    assert flat.look.elevation_deg == pytest.approx(_SATELLITE_EL_DEG, abs=1e-6)
    assert flat.beam.off_axis_deg == pytest.approx(90.0 - _SATELLITE_EL_DEG, abs=1e-6)
    assert "190.837°" in dialog._angles.text()
    assert "52.178°" in dialog._angles.text()
    assert "37.822°" in dialog._angles.text()

    dialog._panel_angles[1].setValue(-30.0)
    dialog._calculate.click()
    assert dialog._computed.look == flat.look
    assert dialog._computed.beam.off_axis_deg == pytest.approx(7.822139, abs=1e-6)

    dialog._panel_angles[1].setValue(30.0)
    dialog._calculate.click()
    assert dialog._computed.beam.off_axis_deg == pytest.approx(67.822139, abs=1e-6)

    dialog._panel_angles[1].setValue(0.0)
    workspace.sample(pitch=-30.0, heading_fix=2)
    dialog._calculate.click()
    assert dialog._computed.look == flat.look
    assert dialog._computed.beam.off_axis_deg == pytest.approx(7.822139, abs=1e-6)

    dialog._hemisphere.setCurrentIndex(dialog._hemisphere.findData(-1))
    dialog._calculate.click()
    assert dialog._signed_longitude == -113.0
    assert tr("Satellite is below the geometric horizon") in dialog._status.text()
    assert workspace.start_queries == 0
    assert workspace.submissions == []


def test_installation_displays_inline_array_controls(geo_dialog) -> None:
    dialog, _workspace = geo_dialog
    assert all(field.isVisible() for field in (*dialog._panel_angles, dialog._scan_limit))
    text = {
        child.text()
        for child_type in (QLabel, QPushButton, QCheckBox)
        for child in dialog.findChildren(child_type)
    }
    text.update(
        combo.itemText(index)
        for combo in dialog.findChildren(QComboBox)
        for index in range(combo.count())
    )
    assert text.isdisjoint({
        tr("Flat mount"),
        tr("Array mount preset"),
        tr("Preset name"),
        tr("Save preset"),
        tr("Save as new preset"),
        tr("Array mount verified"),
        tr("MS-6222 angles relative to deck"),
        tr("MS-6222 true-north FRD ZYX and mount verified"),
    })


@pytest.mark.parametrize("commit", ["edit_finished", "calculate", "hide"])
def test_array_angles_and_scan_limit_are_restored_in_new_dialog(geo_dialog, tmp_path: Path, commit) -> None:
    dialog, workspace = geo_dialog
    workspace.sample()
    dialog._panel_angles[1].setValue(-30.0)
    dialog._panel_angles[0].setValue(4.5)
    dialog._scan_limit.setValue(55.0)
    if commit == "edit_finished":
        dialog._scan_limit.editingFinished.emit()
    elif commit == "calculate":
        dialog._calculate.click()
        assert dialog._computed is not None
    dialog.close()

    reopened = FixtureGeoDialog(workspace, tmp_path)
    try:
        reopened.open_for_fixture()
        assert tuple(field.value() for field in reopened._panel_angles) == (4.5, -30.0, 0.0)
        assert reopened._scan_limit.value() == 55.0
        assert not reopened._auto.isChecked()
        assert reopened._evidence.text() == ""
        assert workspace.submissions == []
    finally:
        reopened.close()


def test_preview_requires_path_and_explicit_confirmation_and_remeasures_after_settlement(
    geo_dialog, monkeypatch,
) -> None:
    dialog, workspace = geo_dialog
    _prepare_preview(dialog, workspace)
    assert dialog._preview.plan.status is AlignmentStatus.PATH_UNVERIFIED
    assert not dialog._execute.isEnabled()
    assert workspace.submissions == []

    dialog._evidence.setText("Verified fixture path report")
    dialog._preview_button.click()
    plan = dialog._preview.plan
    assert plan.status is AlignmentStatus.READY, dialog._status.text()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Cancel)
    dialog._execute.click()
    assert workspace.submissions == []

    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    dialog._execute.click()
    (target, duration_ms, authorization), = workspace.submissions
    assert (target, duration_ms) == (plan.target_pose, 8_000)
    assert authorization.start == workspace.confirmed
    assert dialog.motion_active

    workspace.now_ns += _NS_PER_MS
    workspace.confirmed = workspace.controller.wait_for_target(target, action="absolute_pose")
    dialog.motion_finished("request-1", workspace.confirmed)
    dialog._tick()
    assert dialog.motion_active
    assert not any(event == "geo_alignment_measured" for event, _ in workspace.events)

    for _ in range(6):
        workspace.sample(
            roll=target.roll_deg, pitch=target.pitch_deg + 0.05,
            heading=_SATELLITE_AZIMUTH_DEG + target.yaw_deg,
        )
    dialog._tick()

    assert not dialog.motion_active
    assert len(workspace.submissions) == 1
    measured, = (value for name, value in workspace.events if name == "geo_alignment_measured")
    assert measured["attitude"]["host_monotonic_ns"] > workspace.confirmed.settled_monotonic_ns
    assert measured["before_deg"] == pytest.approx(7.822139, abs=1e-6)
    assert measured["predicted_deg"] == pytest.approx(plan.predicted_off_axis_deg)
    assert measured["measured_deg"] == pytest.approx(0.05, abs=0.06)
    assert f"{measured['measured_deg']:.3f}°" in dialog._angles.text()


@pytest.mark.parametrize("change", ["reference_expired", "longitude_edited"])
def test_expired_preview_while_confirmation_open_never_submits(geo_dialog, monkeypatch, change) -> None:
    dialog, workspace = geo_dialog
    _prepare_preview(dialog, workspace, evidence="Verified fixture path report")
    assert dialog._execute.isEnabled()

    def confirm_after_change(*_args):
        if change == "reference_expired":
            workspace.now_ns += 3_001 * _NS_PER_MS
        else:
            dialog._longitude.setValue(113.1)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "question", confirm_after_change)
    dialog._execute.click()

    assert workspace.submissions == []
    assert not dialog.motion_active
    assert not dialog._execute.isEnabled()


@pytest.mark.parametrize(
    ("field", "index", "value"),
    [("_panel_angles", 0, 1.0), ("_scan_limit", None, 30.0), ("_duration", None, 9.0)],
)
def test_array_or_path_edit_requires_new_authorization(geo_dialog, field, index, value) -> None:
    dialog, workspace = geo_dialog
    _prepare_preview(dialog, workspace, evidence="Verified fixture path report")
    assert dialog._execute.isEnabled()

    control = getattr(dialog, field)
    if index is not None:
        control = control[index]
    control.setValue(value)

    assert dialog._evidence.text() == ""
    assert dialog._preview is None
    assert not dialog._execute.isEnabled()
    dialog._preview_button.click()
    assert dialog._preview.plan.status is AlignmentStatus.PATH_UNVERIFIED
    assert not dialog._execute.isEnabled()
    assert workspace.submissions == []


def test_cancelled_active_move_cannot_trigger_a_follow_up(geo_dialog, monkeypatch) -> None:
    dialog, workspace = geo_dialog
    _prepare_preview(dialog, workspace, evidence="Verified fixture path report")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    dialog._execute.click()
    (target, _duration, authorization), = workspace.submissions

    dialog._cancel.click()
    assert authorization.cancelled.is_set()
    assert dialog.motion_active
    workspace.confirmed = workspace.controller.wait_for_target(target)
    dialog.motion_finished("request-1", workspace.confirmed)
    for _ in range(6):
        workspace.sample(pitch=-3.0)
    dialog._tick()

    assert len(workspace.submissions) == 1
    assert not dialog.motion_active
    assert workspace.events[-1][0] == "geo_alignment_cancelled"


def test_measured_residual_allows_one_bounded_correction(geo_dialog, monkeypatch) -> None:
    dialog, workspace = geo_dialog
    _prepare_preview(dialog, workspace, evidence="Verified fixture path report")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    dialog._execute.click()
    initial = workspace.submissions[0][0]
    workspace.confirmed = workspace.controller.wait_for_target(initial)
    dialog.motion_finished("request-1", workspace.confirmed)
    for _ in range(6):
        workspace.sample(
            roll=initial.roll_deg, pitch=initial.pitch_deg + 1.0,
            heading=_SATELLITE_AZIMUTH_DEG + initial.yaw_deg,
        )
    dialog._tick()
    assert len(workspace.submissions) == 2
    correction = workspace.submissions[1][0]
    assert 0.0 < abs(correction.pitch_deg - initial.pitch_deg) <= 2.0
    workspace.confirmed = workspace.controller.wait_for_target(correction)
    dialog.motion_finished("request-2", workspace.confirmed)
    for _ in range(6):
        workspace.sample(
            roll=correction.roll_deg, pitch=correction.pitch_deg + 1.0,
            heading=_SATELLITE_AZIMUTH_DEG + correction.yaw_deg,
        )
    dialog._tick()
    assert len(workspace.submissions) == 2
    assert not dialog.motion_active
    requests = [values for event, values in workspace.events if event == "geo_alignment_requested"]
    measurements = [values for event, values in workspace.events if event == "geo_alignment_measured"]
    assert requests[1]["path_envelope"]["max_axis_travel_deg"] == 2.0
    for request, measurement in zip(requests, measurements):
        assert measurement["request_id"] == request["request_id"]
        assert measurement["predicted_deg"] == request["plan"]["predicted_off_axis_deg"]
        assert measurement["position"]["host_monotonic_ns"] > request["position"]["host_monotonic_ns"]
        assert measurement["position"]["yaw_sign"] == 1


@pytest.mark.parametrize("change", ["escape", "position"])
def test_alignment_requires_same_context_to_correct_after_first_motion(geo_dialog, monkeypatch, change):
    dialog, workspace = geo_dialog
    _prepare_preview(dialog, workspace, evidence="Verified fixture path report")
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    dialog._execute.click()
    target, _duration, authorization = workspace.submissions[0]
    longitude = _STATION[1]
    if change == "escape":
        QTest.keyClick(dialog, Qt.Key.Key_Escape)
        assert not dialog.isVisible()
        assert authorization.cancelled.is_set()
    else:
        longitude += 0.1
    workspace.confirmed = workspace.controller.wait_for_target(target)
    dialog.motion_finished("request-1", workspace.confirmed)
    for _ in range(6):
        workspace.sample(
            roll=target.roll_deg, pitch=target.pitch_deg + 1.0,
            heading=_SATELLITE_AZIMUTH_DEG + target.yaw_deg, longitude=longitude,
        )
    dialog._tick()
    assert len(workspace.submissions) == 1 and not dialog.motion_active
    assert workspace.events[-1][0] == (
        "geo_alignment_cancelled" if change == "escape" else "geo_alignment_reference_changed"
    )


def test_open_dialog_reloads_array_configuration_when_fixture_changes(geo_dialog):
    dialog, workspace = geo_dialog
    workspace.sample()
    dialog._panel_angles[1].setValue(-30.0)
    dialog._calculate.click()
    saved = dialog._mount
    original = workspace.profile
    workspace.profile = replace(original, profile_id="another-fixture")
    dialog.fixture_changed()
    assert tuple(field.value() for field in dialog._panel_angles) == (0.0, 0.0, 0.0)
    assert dialog._mount.angles == MountAngles()
    dialog._panel_angles[1].setValue(20.0)
    dialog._calculate.click()
    assert dialog._store.load(workspace.profile.profile_id).angles.pitch_deg == 20.0
    assert dialog._store.load(original.profile_id) == saved


def test_calculation_reports_configured_array_scan_limit(geo_dialog) -> None:
    dialog, workspace = geo_dialog
    workspace.sample()
    dialog._scan_limit.setValue(30.0)
    dialog._calculate.click()
    assert dialog._computed.beam.off_axis_deg > 30.0
    assert tr("Beam is outside the configured off-axis limit") in dialog._status.text()
    assert workspace.submissions == []


def test_customer_fixture_button_opens_read_only_calculation_from_serial_frames(
    qapp, tmp_path: Path,
) -> None:
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.production import (
        FixtureCalibrationStore, FixtureControlLease, FixtureProfileStore, Ms6222StreamParser,
    )
    from satellite_debug_tool.core.production.ms6222_protocol import append_ms6222_crc
    from satellite_debug_tool.tests.test_ms6222_protocol import _gnss_frame, _ins_frame
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile = fixture_model_presets()[0].create_profile()
    profile_store = FixtureProfileStore(tmp_path / "fixture_profiles")
    profile_store.save(profile)
    settings = Settings(config_directory=tmp_path)
    settings.set("production.fixture_profile_id", profile.profile_id)
    workspace = FixtureDebugWorkspace(
        settings,
        FixtureControlLease(),
        profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "fixture_calibrations"),
        controller_factory=lambda _profile: pytest.fail("calculation must not open the controller"),
        customer_mode=True,
    )
    try:
        workspace.show()
        qapp.processEvents()
        assert workspace._geo_button.isVisible() and workspace._geo_button.isEnabled()
        workspace._geo_button.click()
        dialog = workspace._geo_dialog
        assert dialog is not None and dialog.isVisible()
        dialog._longitude.setValue(113.0)
        dialog._calculate.click()
        assert dialog._computed is None

        ins = bytearray(_ins_frame()[:-4])
        struct.pack_into("<ddd", ins, 88, 0.0, 0.0, _SATELLITE_AZIMUTH_DEG)
        gnss = bytearray(_gnss_frame(v2=True)[:-4])
        latitude, longitude, height = _STATION
        struct.pack_into("<ddf", gnss, 36, longitude, latitude, height)
        workspace._on_ms_connection_changed(True, "MS-TEST")
        for envelope in Ms6222StreamParser().feed(append_ms6222_crc(ins) + append_ms6222_crc(gnss)):
            workspace._on_ms_frame(envelope)
        dialog._calculate.click()

        assert dialog._computed is not None, dialog._status.text()
        assert "190.837°" in dialog._angles.text() and "37.822°" in dialog._angles.text()
        assert not dialog._execute.isEnabled()
        assert not workspace.session_active
    finally:
        workspace.shutdown()
        workspace.close()


@pytest.mark.parametrize("delayed_feedback", [False, True])
def test_workspace_alignment_flows_through_existing_worker_and_feedback(qapp, tmp_path, monkeypatch, delayed_feedback):
    from satellite_debug_tool.core.config import Settings
    from satellite_debug_tool.core.motion_platform import (
        DirectMotionPlatformController, build_position_frame, solve_actuator_targets,
    )
    from satellite_debug_tool.core.production import FixtureCalibrationStore, FixtureControlLease, FixtureProfileStore
    from satellite_debug_tool.tests.test_fixture_control import _wait_until
    from satellite_debug_tool.tests.test_motion_platform_component import _DelayedFeedbackSocket, _FakeSocket, _feedback_frame
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace

    profile = fixture_model_presets()[0].create_profile()
    profile_store = FixtureProfileStore(tmp_path / "fixture_profiles")
    profile_store.save(profile)
    settings = Settings(config_directory=tmp_path)
    settings.set("production.fixture_profile_id", profile.profile_id)
    transport = _DelayedFeedbackSocket() if delayed_feedback else _FakeSocket()
    config = replace(profile.to_motion_config(), stationary_window_ms=20, feedback_fresh_ms=1600)
    controller = DirectMotionPlatformController(
        config, socket_factory=lambda: transport,
        clock_ns=transport.clock_ns if delayed_feedback else time.monotonic_ns,
    )
    workspace = FixtureDebugWorkspace(
        settings, FixtureControlLease(), profile_store=profile_store,
        calibration_store=FixtureCalibrationStore(tmp_path / "calibrations"),
        session_root=tmp_path / "sessions", controller_factory=lambda _profile: controller,
    )
    sequence = 0

    def feedback(pulses):
        nonlocal sequence
        sequence += 1
        transport.feedback(_feedback_frame(pulses, sequence=sequence, controller_time=sequence * 25))

    def finish_target(pose):
        pulses = solve_actuator_targets(config, pose).pulses
        # 回中时旧脉冲也可能等于目标，只从发送后首个新反馈开始计算静止窗口。
        previous_ns = controller.snapshot.feedback_monotonic_ns
        feedback(pulses)
        assert _wait_until(qapp, lambda: controller.snapshot.feedback_monotonic_ns > previous_ns)
        first = controller.snapshot
        assert first.actual_pulses == pulses
        assert workspace._confirmed_motion_pose is None
        end_ns = first.feedback_monotonic_ns + config.stationary_window_ms * 1_000_000
        assert _wait_until(qapp, lambda: time.monotonic_ns() >= end_ns)
        feedback(pulses)
        assert _wait_until(qapp, lambda: workspace._confirmed_motion_pose is not None)

    def publish_stable_attitude(pose):
        result = workspace._confirmed_motion_pose
        end_ns = result.settled_monotonic_ns + 600_000_000
        assert _wait_until(qapp, lambda: time.monotonic_ns() >= end_ns)
        bus, connection = workspace._telemetry, workspace._geo_reference_connection
        bus.publish_reference_position(
            host_monotonic_ns=result.settled_monotonic_ns, connection=connection,
            latitude_deg=_STATION[0], longitude_deg=_STATION[1], altitude_m=_STATION[2],
            fix_sign=4, yaw_sign=1, heading_std_deg=0.03,
        )
        for index in range(1, 7):
            bus.publish_reference_attitude(
                host_monotonic_ns=result.settled_monotonic_ns + index * 100_000_000,
                connection=connection, gnss_state=3, roll_deg=pose.roll_deg,
                pitch_deg=pose.pitch_deg, yaw_deg=_SATELLITE_AZIMUTH_DEG + pose.yaw_deg,
                roll_std_deg=0.02, pitch_std_deg=0.02, yaw_std_deg=0.03,
            )

    try:
        workspace.show()
        workspace.activate_view()
        workspace._on_ms_connection_changed(True, "MS-TEST")
        for check in workspace._safety_checks:
            check.setChecked(True)
        feedback(solve_actuator_targets(config, profile.center_pose).pulses)
        workspace.start_engineering_session()
        assert _wait_until(qapp, workspace._center.isEnabled)
        workspace._center.click()
        assert _wait_until(qapp, lambda: len(transport.sent) == 1)
        finish_target(profile.center_pose)
        workspace._geo_button.click()
        dialog = workspace._geo_dialog
        dialog._longitude.setValue(113.0)
        dialog._panel_angles[1].setValue(-30.0)
        dialog._auto.setChecked(True)
        dialog._travel.setValue(15.0)
        dialog._duration.setValue(8.0)
        dialog._evidence.setText("bench fixture path record")
        publish_stable_attitude(profile.center_pose)
        dialog._preview_button.click()
        assert dialog._execute.isEnabled(), dialog._status.text()
        target = dialog._preview.plan.target_pose
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
        dialog._execute.click()
        assert dialog.motion_active and not workspace._move.isEnabled(), dialog._status.text()
        assert _wait_until(qapp, lambda: len(transport.sent) == 2)
        frame = build_position_frame(8000, solve_actuator_targets(config, target).pulses)
        assert transport.sent[-1][0] == frame
        finish_target(target)
        publish_stable_attitude(target)
        dialog._tick()
        assert not dialog.motion_active, dialog._status.text()
        assert dialog._measured[-1] < 0.15
        assert workspace._move.isEnabled()
        assert len(transport.sent) == 2
    finally:
        workspace.shutdown()
        workspace.close()
