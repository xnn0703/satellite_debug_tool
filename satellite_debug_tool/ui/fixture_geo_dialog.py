"""GEO 计算和夹具自动对准的操作入口。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import math
from pathlib import Path
from threading import Event
import time
from typing import TYPE_CHECKING
from PySide6.QtCore import QPointF, QSignalBlocker, QTimer, Qt, Slot
from PySide6.QtGui import QHideEvent, QPaintEvent, QPainter, QPalette, QPen
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
    QLabel, QLineEdit, QListView, QMessageBox, QPushButton, QScrollArea, QStyledItemDelegate,
    QVBoxLayout, QWidget,
)

from satellite_debug_tool.core.motion_platform import MotionActionResult, MotionPlatformError
from satellite_debug_tool.core.production.fixture_control import GeoMotionAuthorization
from satellite_debug_tool.core.production.fixture_geo import (
    BeamDirection, GeoLook, GeoStation, Matrix3, MountAngles, apply_rotation,
    base_to_ned_rotation, beam_direction, frd_rotation, geo_look,
    transpose_rotation,
)
from satellite_debug_tool.core.production.fixture_geo_alignment import (
    AlignmentEnvelope, AlignmentPlan, AlignmentStatus, plan_alignment, preflight_alignment_path,
)
from satellite_debug_tool.core.production.fixture_geo_config import ArrayMountConfig, ArrayMountStore
from satellite_debug_tool.core.production.fixture_telemetry import (
    GeoReferenceSnapshot, GeoReferenceStatus, ReferenceAttitudeSample, ReferenceConnection,
    ReferencePositionSample,
)
from satellite_debug_tool.i18n import register_translatable, tr, tr_source

if TYPE_CHECKING:
    from satellite_debug_tool.ui.fixture_debug_workspace import FixtureDebugWorkspace


_MEASUREMENT_WAIT_NS = 3_000_000_000
_ARMED_WINDOW_NS = 200_000_000
_CORRECTION_TRAVEL_DEG = 2.0
_MIN_IMPROVEMENT_DEG = 0.1
_LOOK_VECTOR_TOLERANCE = 1e-4

_REFERENCE_MESSAGES = {
    GeoReferenceStatus.CONNECTION_CHANGED: tr_source("Connect the MS-6222 reference in this fixture page."),
    GeoReferenceStatus.WAITING_ATTITUDE: tr_source("Waiting for absolute attitude"),
    GeoReferenceStatus.WAITING_POSITION: tr_source("Waiting for GNSS position"),
    GeoReferenceStatus.ATTITUDE_STALE: tr_source("Attitude data is stale"),
    GeoReferenceStatus.POSITION_STALE: tr_source("GNSS position is stale"),
    GeoReferenceStatus.ATTITUDE_INVALID: tr_source("Reference quality invalid"),
    GeoReferenceStatus.POSITION_INVALID: tr_source("No valid GNSS position"),
    GeoReferenceStatus.STREAMS_UNSYNCHRONIZED: tr_source("Waiting for time-aligned attitude and GNSS"),
    GeoReferenceStatus.HEADING_QUALITY_INVALID: tr_source("Automatic alignment requires qualified dual-antenna heading"),
    GeoReferenceStatus.WAITING_STABLE_ATTITUDE: tr_source("Waiting for stable attitude after settlement"),
    GeoReferenceStatus.ATTITUDE_UNSTABLE: tr_source("Reference attitude is moving"),
}
_PLAN_MESSAGES = {
    AlignmentStatus.READY: tr_source("Verified path ready"),
    AlignmentStatus.PATH_UNVERIFIED: tr_source("Enter the verified point-move conditions to enable motion"),
    AlignmentStatus.ALREADY_ALIGNED: tr_source("Off-axis angle is within the alignment tolerance"),
    AlignmentStatus.NO_IMPROVEMENT: tr_source("No candidate improves the off-axis angle beyond uncertainty"),
    AlignmentStatus.UNREACHABLE: tr_source("No improving pose passed the motion limits"),
}
_LIMITATION_MESSAGES = {
    "angle_and_leg_limits": tr_source("Limited by axis and actuator travel"),
    "path_clearance": tr_source("Limited by required actuator clearance"),
    "bounded_search_residual": tr_source("Residual in the verified search envelope"),
}
_MOUNT_DIRECTIONS = (
    tr_source("Roll + · Right edge down"),
    tr_source("Pitch + · Nose up"),
    tr_source("Yaw + · Front turns right (top view)"),
)


@dataclass(frozen=True)
class _Geometry:
    look: GeoLook
    beam: BeamDirection
    deck_to_ned: Matrix3
    connection: ReferenceConnection
    attitude: ReferenceAttitudeSample
    station: GeoStation
    position: ReferencePositionSample


@dataclass(frozen=True)
class _Preview:
    geometry: _Geometry
    start: MotionActionResult
    plan: AlignmentPlan
    envelope: AlignmentEnvelope | None
    fixture_sha256: str
    mount: ArrayMountConfig
    longitude: float
    tolerance_deg: float


@dataclass
class _Run:
    preview: _Preview
    cancelled: Event
    initial_off_axis_deg: float
    request_id: str = ""
    settlement: MotionActionResult | None = None
    settled_request_id: str = ""
    submitted_plan: AlignmentPlan | None = None
    correction_used: bool = False


class _MountSignSketch(QWidget):
    """固定正向示意，避免把标注箭头误读为实时角度。"""

    def __init__(self, axis: int) -> None:
        super().__init__()
        self._axis = axis
        self.setFixedHeight(49)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(self.width() / 2, self.height() / 2 + 8)
        colors = self.palette()
        painter.setPen(QPen(
            colors.color(QPalette.ColorRole.PlaceholderText), 1.2, Qt.PenStyle.DashLine,
        ))
        if self._axis == 2:
            painter.drawLine(QPointF(0, 0), QPointF(0, -29))
            tip = QPointF(16, -24)
        else:
            painter.drawLine(QPointF(-33, 0), QPointF(33, 0))
            tip = QPointF(9 if self._axis == 0 else -9, -24)
        painter.setPen(QPen(colors.color(QPalette.ColorRole.Highlight), 2.2))
        if self._axis != 2:
            rise = 12.0 if self._axis == 0 else -12.0
            painter.drawLine(QPointF(-33, -rise), QPointF(33, rise))
        painter.drawLine(QPointF(0, 0), tip)
        size = math.hypot(tip.x(), tip.y())
        x, y = tip.x() / size, tip.y() / size
        for sign in (-1, 1):
            painter.drawLine(tip, tip - QPointF(6 * x - sign * 3 * y, 6 * y + sign * 3 * x))


class FixtureGeoDialog(QDialog):
    def __init__(self, workspace: FixtureDebugWorkspace, config_dir: Path) -> None:
        super().__init__(workspace)
        self._workspace = workspace
        self._store = ArrayMountStore(config_dir / "geo_panel_mounts")
        self._fixture_id = ""
        self._fixture_sha256 = ""
        self._mount = ArrayMountConfig()
        self._preview: _Preview | None = None
        self._run: _Run | None = None
        self._computed: _Geometry | None = None
        self._measured: tuple[float, float, float] | None = None
        self._labels: list[tuple[QLabel, str]] = []
        self._build_ui()
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self._tick)
        register_translatable(self)
        self.retranslate_ui()
        self._enable_actions()

    @property
    def motion_active(self) -> bool:
        return self._run is not None

    def _label(self, source: str) -> QLabel:
        label = QLabel()
        self._labels.append((label, source))
        return label

    @staticmethod
    def _spin(minimum: float, maximum: float, value: float, suffix: str) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setDecimals(3)
        spin.setRange(minimum, maximum)
        spin.setValue(value)
        spin.setSuffix(suffix)
        return spin

    def _angle_fields(self) -> tuple[QWidget, tuple[QDoubleSpinBox, ...]]:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        fields = tuple(self._spin(-180.0, 180.0, 0.0, "°") for _ in range(3))
        for source, field in zip(
            (tr_source("Roll"), tr_source("Pitch"), tr_source("Yaw")), fields
        ):
            label = self._label(source)
            label.setBuddy(field)
            layout.addWidget(label)
            layout.addWidget(field, 1)
        return row, fields

    def _build_ui(self) -> None:
        self.resize(800, 580)
        layout = QVBoxLayout(self)
        configuration_scroll = QScrollArea()
        configuration_scroll.setFrameShape(QFrame.Shape.NoFrame)
        configuration_scroll.setWidgetResizable(True)
        configuration = QWidget()
        config_layout = QVBoxLayout(configuration)
        config_layout.setContentsMargins(0, 0, 0, 0)
        configuration_scroll.setWidget(configuration)
        layout.addWidget(configuration_scroll, 1)
        form = QFormLayout()
        self._longitude = self._spin(0.0, 180.0, 0.0, "°")
        self._hemisphere = QComboBox()
        view = QListView(self._hemisphere)
        view.setItemDelegate(QStyledItemDelegate(view))
        self._hemisphere.setView(view)
        self._hemisphere.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._hemisphere.addItem("", 1)
        self._hemisphere.addItem("", -1)
        row = QHBoxLayout()
        row.addWidget(self._longitude, 1)
        row.addWidget(self._hemisphere)
        form.addRow(self._label(tr_source("Satellite longitude")), row)
        config_layout.addLayout(form)

        self._installation = QGroupBox()
        mount_form = QFormLayout(self._installation)
        panel_row, self._panel_angles = self._angle_fields()
        self._scan_limit = self._spin(0.0, 90.0, 0.0, "°")
        mount_form.addRow(self._label(tr_source("Array angles relative to deck")), panel_row)
        guide = QHBoxLayout()
        for axis, source in enumerate(_MOUNT_DIRECTIONS):
            column = QVBoxLayout()
            column.setSpacing(0)
            column.addWidget(_MountSignSketch(axis))
            description = self._label(source)
            description.setAlignment(Qt.AlignmentFlag.AlignHCenter)
            description.setWordWrap(True)
            column.addWidget(description)
            guide.addLayout(column, 1)
        mount_form.addRow(guide)
        zero = self._label(tr_source("All zero means face up, with the array front aligned to the deck front."))
        zero.setWordWrap(True)
        mount_form.addRow(zero)
        mount_form.addRow(self._label(tr_source("Array off-axis limit")), self._scan_limit)
        config_layout.addWidget(self._installation)

        self._auto = QGroupBox()
        self._auto.setCheckable(True)
        self._auto.setChecked(False)
        auto_layout = QVBoxLayout(self._auto)
        self._auto_options = QWidget()
        auto_form = QFormLayout(self._auto_options)
        auto_form.setContentsMargins(0, 0, 0, 0)
        self._evidence = QLineEdit()
        self._evidence.setMaxLength(120)
        self._duration = self._spin(0.02, 65.535, 5.0, " s")
        self._travel = self._spin(0.1, 60.0, 5.0, "°")
        self._clearance = self._spin(0.0, 200.0, 1.0, " mm")
        self._preview_button = QPushButton()
        self._execute = QPushButton()
        motion_row = QHBoxLayout()
        motion_row.addWidget(self._preview_button)
        motion_row.addWidget(self._execute)
        auto_form.addRow(self._label(tr_source("Verified linear FRD move record")), self._evidence)
        auto_form.addRow(self._label(tr_source("Verified move duration")), self._duration)
        auto_form.addRow(self._label(tr_source("Verified axis travel")), self._travel)
        auto_form.addRow(self._label(tr_source("Required leg clearance")), self._clearance)
        auto_form.addRow(motion_row)
        auto_layout.addWidget(self._auto_options)
        self._auto_options.hide()
        config_layout.addWidget(self._auto)
        config_layout.addStretch(1)

        self._angles = QLabel()
        self._angles.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._status = QLabel()
        self._angles.setWordWrap(True)
        self._status.setWordWrap(True)
        layout.addWidget(self._angles)
        layout.addWidget(self._status)
        self._calculate = QPushButton()
        self._cancel = QPushButton()
        actions = QHBoxLayout()
        actions.addWidget(self._calculate)
        actions.addWidget(self._cancel)
        layout.addLayout(actions)

        self._calculate.clicked.connect(self._calculate_clicked)
        self._preview_button.clicked.connect(self._preview_clicked)
        self._execute.clicked.connect(self._execute_clicked)
        self._cancel.clicked.connect(self.cancel)
        self._longitude.valueChanged.connect(self._invalidate_calculation)
        for field in (*self._panel_angles, self._scan_limit):
            field.valueChanged.connect(self._panel_angles_changed)
            field.editingFinished.connect(self._persist_mount_edit)
        for field in (self._duration, self._travel, self._clearance):
            field.valueChanged.connect(self._path_parameters_changed)
        self._hemisphere.currentIndexChanged.connect(self._invalidate_calculation)
        self._evidence.textChanged.connect(self._invalidate_preview)
        self._auto.toggled.connect(self._toggle_auto)

    @Slot()
    def retranslate_ui(self) -> None:
        self.setWindowTitle(tr("GEO pointing"))
        self._installation.setTitle(tr("Installation"))
        self._auto.setTitle(tr("Automatic GEO alignment"))
        self._hemisphere.setItemText(0, tr("East"))
        self._hemisphere.setItemText(1, tr("West"))
        metrics = self._hemisphere.fontMetrics()
        width = max(metrics.horizontalAdvance(self._hemisphere.itemText(i)) for i in range(2)) + 48
        self._hemisphere.setMinimumWidth(width)
        self._hemisphere.view().setMinimumWidth(width)
        self._calculate.setText(tr("Calculate beam direction"))
        self._preview_button.setText(tr("Preview alignment"))
        self._execute.setText(tr("Apply alignment"))
        self._cancel.setText(tr("Cancel remaining moves"))
        self._scan_limit.setSpecialValueText(tr("Unspecified"))
        for label, source in self._labels:
            label.setText(tr(source))
        self._render_angles()
        if self._preview is not None:
            self._render_preview(self._preview)
        elif self._run is None and self._computed is not None and self._measured is None:
            self._render_calculation_status(self._computed, self._workspace.geo_reference().status)

    def open_for_fixture(self) -> None:
        self.fixture_changed()
        self.show()
        self.raise_()
        self.activateWindow()

    def fixture_changed(self) -> None:
        profile = self._workspace.profile
        fixture_id = profile.profile_id if profile is not None else ""
        fixture_sha256 = profile.sha256 if profile is not None else ""
        if (fixture_id, fixture_sha256) == (self._fixture_id, self._fixture_sha256):
            return
        self.cancel()
        self._invalidate_calculation()
        self._evidence.clear()
        if fixture_id != self._fixture_id:
            self._fixture_id = fixture_id
            self._load_mount(ArrayMountConfig())
            if fixture_id:
                try:
                    self._load_mount(self._store.load(fixture_id))
                except (OSError, ValueError) as exc:
                    self._status.setText(str(exc))
        self._fixture_sha256 = fixture_sha256

    def _load_mount(self, mount: ArrayMountConfig) -> None:
        self._mount = mount
        angles = mount.angles
        for field, value in zip(
            (*self._panel_angles, self._scan_limit),
            (angles.roll_deg, angles.pitch_deg, angles.yaw_deg, mount.max_off_axis_deg or 0.0),
        ):
            with QSignalBlocker(field):
                field.setValue(value)

    def _mount_inputs(self) -> ArrayMountConfig:
        return ArrayMountConfig(
            MountAngles(*(field.value() for field in self._panel_angles)),
            self._scan_limit.value() or None,
        )

    def _persist_mount(self, mount: ArrayMountConfig) -> None:
        if self._fixture_id and self._mount != mount:
            self._store.save(self._fixture_id, mount)
            self._mount = mount

    @Slot()
    def _persist_mount_edit(self) -> None:
        try:
            self._persist_mount(self._mount_inputs())
        except (OSError, ValueError) as exc:
            self._status.setText(str(exc))

    @property
    def _signed_longitude(self) -> float:
        return self._longitude.value() * int(self._hemisphere.currentData())

    def _enable_actions(self) -> None:
        active = self.motion_active
        for widget in (
            self._installation, self._auto, self._calculate, self._longitude, self._hemisphere,
        ):
            widget.setEnabled(not active)
        self._execute.setEnabled(bool(self._preview and self._preview.plan.status is AlignmentStatus.READY))
        self._cancel.setVisible(active)
        self._cancel.setEnabled(active and not self._run.cancelled.is_set())

    @Slot(bool)
    def _toggle_auto(self, enabled: bool) -> None:
        self._auto_options.setVisible(enabled)
        self._invalidate_preview()

    @Slot()
    def _panel_angles_changed(self) -> None:
        self._evidence.clear()
        self._invalidate_calculation()

    @Slot()
    def _path_parameters_changed(self) -> None:
        self._evidence.clear()
        self._invalidate_preview()

    @Slot()
    def _invalidate_calculation(self) -> None:
        self._computed = None
        self._measured = None
        self._render_angles()
        self._invalidate_preview()

    @Slot()
    def _invalidate_preview(self) -> None:
        if self._preview is not None:
            self._status.setText(tr("Alignment preview expired. Calculate a new preview."))
        self._preview = None
        self._enable_actions()

    def _geometry(
        self, reference: GeoReferenceSnapshot, mount: ArrayMountConfig,
        longitude: float, *, attitude: ReferenceAttitudeSample | None = None,
    ) -> _Geometry:
        attitude = attitude if attitude is not None else reference.attitude
        if attitude is None or reference.position is None or reference.connection is None:
            raise ValueError(tr(_REFERENCE_MESSAGES[reference.status]))
        station = GeoStation(*reference.position.position)
        look = geo_look(station, longitude)
        deck_to_ned = frd_rotation(MountAngles(*attitude.angles))
        direction_deck = apply_rotation(transpose_rotation(deck_to_ned), look.direction_ned)
        return _Geometry(
            look, beam_direction(direction_deck, mount.angles), deck_to_ned,
            reference.connection, attitude, station, reference.position,
        )

    def _set_computed(self, geometry: _Geometry) -> None:
        self._computed = geometry
        if self.isVisible() and not self._timer.isActive():
            self._timer.start()
        self._render_angles()

    @Slot()
    def _calculate_clicked(self) -> None:
        self._invalidate_calculation()
        try:
            mount = self._mount_inputs()
            reference = self._workspace.geo_reference()
            geometry = self._geometry(reference, mount, self._signed_longitude)
        except ValueError as exc:
            self._status.setText(str(exc))
        else:
            self._set_computed(geometry)
            self._render_calculation_status(geometry, reference.status)
        self._persist_mount_edit()

    def _render_calculation_status(self, geometry: _Geometry, status: GeoReferenceStatus) -> None:
        if not geometry.look.visible:
            message = tr("Satellite is below the geometric horizon")
        elif not geometry.beam.front_hemisphere:
            message = tr("Satellite is behind the array")
        elif 0.0 < self._scan_limit.value() < geometry.beam.off_axis_deg:
            message = tr("Beam is outside the configured off-axis limit")
        else:
            message = tr("Beam direction calculated") if status is GeoReferenceStatus.READY else tr(
                _REFERENCE_MESSAGES[status]
            )
        self._status.setText(message)

    def _render_angles(self) -> None:
        geometry = self._computed
        if geometry is None:
            self._angles.clear()
            return
        def azimuth(value: float | None) -> str:
            return tr("Not applicable") if value is None else f"{round(value, 3) % 360:.3f}°"
        message = tr(
            "True azimuth {geo_az} / elevation {el:.3f}°\n"
            "Array azimuth from deck forward {array_az} / off-axis {off_axis:.3f}°",
            geo_az=azimuth(geometry.look.azimuth_deg), el=geometry.look.elevation_deg,
            array_az=azimuth(geometry.beam.azimuth_deg), off_axis=geometry.beam.off_axis_deg,
        )
        if self._measured is not None:
            before, predicted, measured = self._measured
            message += "\n" + tr(
                "Off-axis before {before:.3f}° / predicted {predicted:.3f}° / measured {measured:.3f}°",
                before=before, predicted=predicted, measured=measured,
            )
        self._angles.setText(message)

    def _envelope(self) -> AlignmentEnvelope | None:
        evidence = self._evidence.text().strip()
        return AlignmentEnvelope(
            evidence, round(self._duration.value() * 1000),
            self._travel.value(), self._clearance.value(),
        ) if evidence else None

    @staticmethod
    def _uncertainty(sample: ReferenceAttitudeSample) -> float:
        errors = (sample.roll_std_deg, sample.pitch_std_deg, sample.yaw_std_deg)
        if any(value is None or not math.isfinite(value) or value < 0.0 for value in errors):
            raise ValueError(tr("MS-6222 attitude uncertainty is unavailable"))
        return max(_MIN_IMPROVEMENT_DEG, 3.0 * math.hypot(*errors))

    def _stable_geometry(
        self, start: MotionActionResult, mount: ArrayMountConfig, longitude: float
    ) -> _Geometry:
        reference = self._workspace.geo_reference()
        if reference.status is not GeoReferenceStatus.READY:
            raise ValueError(tr(_REFERENCE_MESSAGES[reference.status]))
        stable = self._workspace.geo_stable_attitude(after_ns=start.settled_monotonic_ns)
        if stable.status is not GeoReferenceStatus.READY:
            raise ValueError(tr(_REFERENCE_MESSAGES[stable.status]))
        return self._geometry(reference, mount, longitude, attitude=stable.samples[-1])

    @staticmethod
    def _direction_at_base(geometry: _Geometry, start: MotionActionResult):
        pose = start.target_pose
        assert pose is not None
        deck_to_base = frd_rotation(MountAngles(pose.roll_deg, pose.pitch_deg, pose.yaw_deg))
        base_to_ned = base_to_ned_rotation(geometry.deck_to_ned, deck_to_base)
        return apply_rotation(transpose_rotation(base_to_ned), geometry.look.direction_ned)

    @Slot()
    def _preview_clicked(self) -> None:
        self._invalidate_calculation()
        profile = self._workspace.profile
        if not self._auto.isChecked() or profile is None:
            return
        try:
            mount = self._mount_inputs()
            self._persist_mount(mount)
            if self._store.load(profile.profile_id) != mount:
                raise ValueError(tr("Reload the fixture array mount settings before alignment"))
            start = self._workspace.geo_confirmed_start()
            if start.target_pose != profile.center_pose:
                raise ValueError(tr("Confirm the fixture center position before alignment"))
            longitude = self._signed_longitude
            geometry = self._stable_geometry(start, mount, longitude)
            self._set_computed(geometry)
            if not geometry.look.visible:
                raise ValueError(tr("Satellite is below the geometric horizon"))
            tolerance = self._uncertainty(geometry.attitude)
            envelope = self._envelope()
            plan = plan_alignment(
                profile.to_motion_config(), start.target_pose, self._direction_at_base(geometry, start),
                mount.angles, envelope, minimum_improvement_deg=tolerance,
                alignment_tolerance_deg=tolerance,
            )
        except (OSError, ValueError, MotionPlatformError) as exc:
            self._status.setText(str(exc))
            return
        self._preview = _Preview(geometry, start, plan, envelope, profile.sha256, mount, longitude, tolerance)
        self._render_preview(self._preview)
        self._enable_actions()

    def _render_preview(self, preview: _Preview) -> None:
        plan = preview.plan
        message = tr(_PLAN_MESSAGES[plan.status])
        if plan.target_pose is not None:
            target = plan.target_pose
            message += "\n" + tr(
                "Target R {roll:.2f}° / P {pitch:.2f}° / Y {yaw:.2f}°\n"
                "Off-axis {before:.3f}° → {after:.3f}° · Search step {step:.2f}°",
                roll=target.roll_deg, pitch=target.pitch_deg, yaw=target.yaw_deg,
                before=plan.current_off_axis_deg, after=plan.predicted_off_axis_deg,
                step=plan.search_resolution_deg,
            )
        if plan.limitation in _LIMITATION_MESSAGES:
            message += "\n" + tr(_LIMITATION_MESSAGES[plan.limitation])
        scan_limit = preview.mount.max_off_axis_deg
        if scan_limit is not None and plan.predicted_off_axis_deg > scan_limit:
            message += "\n" + tr("Estimated beam remains outside the configured off-axis limit")
        self._status.setText(message)

    def _verified_profile(self, preview: _Preview):
        profile = self._workspace.profile
        if (
            profile is None or profile.sha256 != preview.fixture_sha256
            or self._mount_inputs() != preview.mount
            or self._store.load(profile.profile_id) != preview.mount
        ):
            raise ValueError(tr("Alignment preview expired. Calculate a new preview."))
        return profile

    @staticmethod
    def _same_look(first: _Geometry, second: _Geometry) -> bool:
        return (
            first.connection is second.connection
            and math.dist(first.look.direction_ned, second.look.direction_ned) <= _LOOK_VECTOR_TOLERANCE
        )

    @Slot()
    def _execute_clicked(self) -> None:
        preview = self._preview
        if preview is None or preview.plan.status is not AlignmentStatus.READY:
            return
        answer = QMessageBox.question(
            self, tr("Apply alignment"), tr("Move the fixture to the previewed GEO target?"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes or self._preview is not preview:
            return
        try:
            profile = self._verified_profile(preview)
            start = self._workspace.geo_confirmed_start()
            if start != preview.start:
                raise ValueError(tr("Alignment preview expired. Calculate a new preview."))
            live = self._stable_geometry(start, preview.mount, preview.longitude)
            if not self._same_look(live, preview.geometry) or any(
                abs((now - then + 180.0) % 360.0 - 180.0) > 0.2
                for now, then in zip(live.attitude.angles, preview.geometry.attitude.angles)
            ) or not live.look.visible:
                raise ValueError(tr("Alignment preview expired. Calculate a new preview."))
            assert preview.envelope is not None and preview.plan.target_pose is not None
            target = preview.plan.target_pose
            target_to_base = frd_rotation(MountAngles(target.roll_deg, target.pitch_deg, target.yaw_deg))
            predicted = beam_direction(
                apply_rotation(transpose_rotation(target_to_base), self._direction_at_base(live, start)),
                preview.mount.angles,
            ).off_axis_deg
            before = live.beam.off_axis_deg
            if before - predicted <= max(preview.tolerance_deg, self._uncertainty(live.attitude)):
                raise ValueError(tr(_PLAN_MESSAGES[AlignmentStatus.NO_IMPROVEMENT]))
            margin = preflight_alignment_path(
                profile.to_motion_config(), start.target_pose, target, preview.envelope,
            )
            plan = replace(
                preview.plan, current_off_axis_deg=before, predicted_off_axis_deg=predicted,
                improvement_deg=before - predicted, remaining_leg_margin_mm=margin,
            )
            self._preview = None
            self._run = _Run(preview, Event(), before)
            self._workspace.geo_activity_changed()
            self._submit(start, live, plan, preview.envelope)
        except (OSError, ValueError, MotionPlatformError) as exc:
            self._invalidate_preview()
            self._finish(str(exc), "geo_alignment_rejected")
            return
        self._timer.start()
        self._enable_actions()

    def _submit(
        self, start: MotionActionResult, geometry: _Geometry, plan: AlignmentPlan, envelope: AlignmentEnvelope,
    ) -> None:
        run = self._run
        assert run is not None and plan.target_pose is not None and plan.duration_ms is not None
        run.request_id = self._workspace.geo_submit(
            plan.target_pose, plan.duration_ms,
            GeoMotionAuthorization(start, geometry.attitude.host_monotonic_ns + _ARMED_WINDOW_NS, run.cancelled),
        )
        run.settlement = None
        run.submitted_plan = plan
        self._status.setText(tr("Waiting for fixture settlement"))
        self._workspace.geo_record(tr("GEO alignment requested"), "geo_alignment_requested", {
            "request_id": run.request_id,
            "correction": run.correction_used,
            "reference_generation": geometry.connection.generation,
            "fixture_sha256": run.preview.fixture_sha256,
            "panel": asdict(run.preview.mount),
            "sensor_mount": asdict(MountAngles()),
            "path_envelope": asdict(envelope),
            "longitude_deg": run.preview.longitude,
            "station": asdict(geometry.station),
            "position": asdict(geometry.position),
            "attitude": asdict(geometry.attitude),
            "plan": asdict(plan),
        })

    def reference_changed(self) -> None:
        self.cancel()
        self._evidence.clear()
        self._invalidate_calculation()
        if not self.motion_active:
            self._status.setText(tr(_REFERENCE_MESSAGES[GeoReferenceStatus.CONNECTION_CHANGED]))

    def motion_started(self, request_id: str) -> None:
        if self._run is not None and self._run.request_id == request_id:
            return
        self.cancel()
        self._invalidate_calculation()

    def motion_finished(self, request_id: str, settlement: MotionActionResult | None) -> None:
        run = self._run
        if run is None or run.request_id != request_id:
            return
        if run.cancelled.is_set():
            self._finish(tr("Remaining alignment moves cancelled"), "geo_alignment_cancelled")
        elif settlement is None or not settlement.successful:
            self._finish(tr("Fixture settlement failed"), "geo_alignment_failed")
        else:
            run.request_id = ""
            run.settled_request_id = request_id
            run.settlement = settlement
            self._status.setText(tr("Waiting for stable attitude after settlement"))

    def motion_failed(self, request_id: str, details: str) -> None:
        if self._run is None or self._run.request_id != request_id:
            return
        if self._run.cancelled.is_set():
            self._finish(tr("Remaining alignment moves cancelled"), "geo_alignment_cancelled")
        else:
            self._finish(details, "geo_alignment_failed")

    @Slot()
    def _tick(self) -> None:
        run = self._run
        reference = self._workspace.geo_reference()
        if run is None:
            if self._computed is not None and (reference.attitude is None or reference.position is None):
                self._invalidate_calculation()
                self._status.setText(tr(_REFERENCE_MESSAGES[reference.status]))
            elif self._preview is not None and reference.status is not GeoReferenceStatus.READY:
                self._invalidate_preview()
            if not self.isVisible():
                self._timer.stop()
            return
        if reference.connection is not run.preview.geometry.connection:
            self.cancel()
            return
        if run.settlement is None:
            if reference.status not in {GeoReferenceStatus.READY, GeoReferenceStatus.STREAMS_UNSYNCHRONIZED}:
                self.cancel()
            return
        settled = run.settlement
        try:
            live = self._stable_geometry(
                settled, run.preview.mount, run.preview.longitude,
            )
        except ValueError as exc:
            if time.monotonic_ns() - settled.settled_monotonic_ns > _MEASUREMENT_WAIT_NS:
                self._finish(str(exc), "geo_alignment_measurement_unavailable")
            return
        preview = run.preview
        if not self._same_look(live, preview.geometry) or not live.look.visible:
            self._finish(tr("Alignment preview expired. Calculate a new preview."), "geo_alignment_reference_changed")
            return
        plan = run.submitted_plan
        assert plan is not None
        measured = live.beam.off_axis_deg
        self._set_computed(live)
        self._measured = (run.initial_off_axis_deg, plan.predicted_off_axis_deg, measured)
        self._render_angles()
        comparison = {
            "before_deg": self._measured[0], "predicted_deg": self._measured[1], "measured_deg": measured,
            "request_id": run.settled_request_id, "attempt_before_deg": plan.current_off_axis_deg,
            "reference_generation": live.connection.generation, "attitude": asdict(live.attitude),
            "station": asdict(live.station), "position": asdict(live.position), "settlement": asdict(settled),
        }
        self._workspace.geo_record(tr("GEO alignment measured"), "geo_alignment_measured", comparison)
        try:
            if self._try_correction(run, live, settled):
                return
        except (OSError, ValueError, MotionPlatformError) as exc:
            self._finish(str(exc), "geo_alignment_correction_unavailable")
            return
        improvement = self._measured[0] - self._measured[2]
        tolerance = max(preview.tolerance_deg, self._uncertainty(live.attitude))
        if measured <= tolerance:
            result_message = tr("Measured off-axis angle is within tolerance")
        elif improvement > tolerance:
            result_message = tr("Measured off-axis angle improved")
        elif improvement < -tolerance:
            result_message = tr("Measured off-axis angle increased")
        else:
            result_message = tr("Measured change is within reference uncertainty")
        self._finish(result_message, "geo_alignment_complete")

    def _try_correction(
        self, run: _Run, geometry: _Geometry, settled: MotionActionResult,
    ) -> bool:
        preview = run.preview
        tolerance = max(preview.tolerance_deg, self._uncertainty(geometry.attitude))
        measured = geometry.beam.off_axis_deg
        if (
            run.correction_used or not geometry.look.visible or measured <= tolerance
            or run.initial_off_axis_deg - measured <= tolerance
        ):
            return False
        profile = self._verified_profile(preview)
        if self._workspace.geo_confirmed_start() != settled:
            return False
        assert preview.envelope is not None and settled.target_pose is not None
        envelope = replace(
            preview.envelope, max_axis_travel_deg=min(preview.envelope.max_axis_travel_deg, _CORRECTION_TRAVEL_DEG)
        )
        plan = plan_alignment(
            profile.to_motion_config(), settled.target_pose, self._direction_at_base(geometry, settled),
            preview.mount.angles, envelope, minimum_improvement_deg=tolerance,
            alignment_tolerance_deg=tolerance,
        )
        if plan.status is not AlignmentStatus.READY:
            return False
        run.correction_used = True
        self._submit(settled, geometry, plan, envelope)
        return True

    @Slot()
    def cancel(self) -> None:
        if self._run is None:
            self._invalidate_preview()
            return
        self._run.cancelled.set()
        if self._run.request_id:
            self._status.setText(tr("Remaining moves cancelled. Waiting for the active move."))
            self._enable_actions()
        else:
            self._finish(tr("Remaining alignment moves cancelled"), "geo_alignment_cancelled")

    def _finish(self, message: str, event_type: str) -> None:
        run, self._run = self._run, None
        self._status.setText(message)
        self._enable_actions()
        if run is not None:
            self._workspace.geo_record(message, event_type, {"correction_used": run.correction_used})
            self._workspace.geo_activity_changed()

    def control_session_closed(self) -> None:
        if self._run is not None:
            self._run.cancelled.set()
            self._finish(tr("Fixture control session ended"), "geo_alignment_session_closed")
        self._invalidate_preview()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802
        self.cancel()
        self._persist_mount_edit()
        super().hideEvent(event)
