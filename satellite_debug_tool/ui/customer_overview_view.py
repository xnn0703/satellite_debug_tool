"""AFD01 customer live overview built on the shared Live device session."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
import math
from typing import Callable, Optional

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import QSize, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from satellite_debug_tool.core.comm import DeviceConnectionPhase
from satellite_debug_tool.core.product import (
    Availability,
    ControlMode,
    CustomerRecordingState,
    LegacyV2Projector,
    NavigationState,
    ProductSnapshot,
    ProductValue,
    SatelliteMode,
    TrackingPhase,
)
from satellite_debug_tool.core.product.models import (
    DeviceMonitoring,
    MonitorFan,
    MonitorFanMetric,
    MonitorFanStatus,
    MonitorTemperature,
    MonitorTemperatureSource,
)
from satellite_debug_tool.core.profile import CHANNEL_ROLE_SNR
from satellite_debug_tool.core.protocol import DeviceTimeState, ReceiverSignalMetric, ReceiverSignalQuality
from satellite_debug_tool.i18n import register_translatable, tr, tr_source
from satellite_debug_tool.ui import icons, styles as S
from satellite_debug_tool.core.production.fixture_telemetry import FixtureTelemetryBus
from satellite_debug_tool.ui.attitude_widget import AttitudeWidget
from satellite_debug_tool.ui.beam_polar_widget import BeamPolarWidget, BeamSatelliteMarker
from satellite_debug_tool.ui.component_temperature_window import (
    ComponentTemperatureAnchor,
    ComponentTemperatureWindow,
)
from satellite_debug_tool.ui.semantic_style import (
    refresh_semantic_style,
    set_semantic_properties,
    set_semantic_property,
)


_TEMPERATURE_TITLES = {
    "converter": tr_source("Converter"),
    "tx_array": tr_source("TX array"),
    "rx_array": tr_source("RX array"),
    "acu": tr_source("ACU temperature"),
    "lnb": tr_source("LNB"),
    "buc": tr_source("BUC"),
    "array": tr_source("Array temperature"),
}
_CONVERTER_TEMPERATURES = ("lnb", "buc")
_FAN_STATUS_TEXT = {
    MonitorFanStatus.PENDING: tr_source("Pending"),
    MonitorFanStatus.WARMING: tr_source("Spinning up"),
    MonitorFanStatus.NO_FEEDBACK: tr_source("No tachometer feedback"),
    MonitorFanStatus.FAULT: tr_source("Fault"),
    MonitorFanStatus.DEFAULT_OUTPUT: tr_source("Default output"),
    MonitorFanStatus.OUTPUT_ERROR: tr_source("Output error"),
}


def _control_mode_text(value: ControlMode) -> str:
    return {
        ControlMode.AUTO: tr("Automatic"),
        ControlMode.MANUAL: tr("Manual"),
        ControlMode.UNKNOWN: tr("Unknown"),
    }.get(value, tr("Unknown"))


def _tracking_text(value: TrackingPhase) -> str:
    return {
        TrackingPhase.STANDBY: tr("Standby"),
        TrackingPhase.ACQUIRING: tr("Acquiring"),
        TrackingPhase.FINE_TRACKING: tr("Fine tracking"),
        TrackingPhase.LOCKED: tr("Locked"),
        TrackingPhase.REACQUIRING: tr("Reacquiring"),
        TrackingPhase.FAULT: tr("Fault"),
        TrackingPhase.UNKNOWN: tr("Unknown"),
    }.get(value, tr("Unknown"))


def _navigation_text(value: NavigationState) -> str:
    return {
        NavigationState.UNAVAILABLE: tr("Unavailable"),
        NavigationState.INITIALIZING: tr("Initializing"),
        NavigationState.ALIGNING: tr("Aligning"),
        NavigationState.READY: tr("Ready"),
        NavigationState.DEGRADED: tr("Degraded"),
        NavigationState.FAULT: tr("Fault"),
        NavigationState.UNKNOWN: tr("Unknown"),
    }.get(value, tr("Unknown"))


def format_polarization(
    value: Optional[int],
    *,
    linear_angle_deg: Optional[float] = None,
) -> str:
    """Format the current enum or a future authoritative linear angle."""

    if linear_angle_deg is not None and math.isfinite(float(linear_angle_deg)):
        return tr("{angle}° linear", angle=f"{float(linear_angle_deg):.1f}")
    return {
        0: tr("Vertical"),
        1: tr("Horizontal"),
        2: tr("Left circular"),
        3: tr("Right circular"),
    }.get(value, tr("Unknown"))


def combined_polarization(
    rx: ProductValue[int],
    tx: ProductValue[int],
) -> ProductValue[str]:
    """Combine independent RX/TX polarization without inventing missing data."""

    entries: list[tuple[str, ProductValue[int]]] = []
    if rx.value is not None:
        entries.append(("RX", rx))
    if tx.value is not None:
        entries.append(("TX", tx))
    if not entries:
        if rx.availability is Availability.PENDING or tx.availability is Availability.PENDING:
            return ProductValue.pending()
        return ProductValue.unsupported()

    if len(entries) == 2 and rx.value == tx.value:
        text = format_polarization(rx.value)
    elif len(entries) == 2:
        text = tr(
            "RX {rx} / TX {tx}",
            rx=format_polarization(rx.value),
            tx=format_polarization(tx.value),
        )
    elif entries[0][0] == "RX":
        text = tr("RX {value}", value=format_polarization(entries[0][1].value))
    else:
        text = tr("TX {value}", value=format_polarization(entries[0][1].value))

    timestamp = max(
        (
            item.device_timestamp_ms
            for _, item in entries
            if item.device_timestamp_ms is not None
        ),
        default=None,
    )
    if any(item.availability == Availability.STALE for _, item in entries):
        return ProductValue.stale(text, timestamp)
    return ProductValue.valid(text, timestamp)


def ufd45_beam_polarization(code: ProductValue[int]) -> ProductValue[str]:
    """显示 UFD45 阵面实际写出的极化码及其可用状态。"""
    native = code.value
    if native is None:
        return replace(code, value=None)
    if 0 <= native <= 179:
        angle = (native + 90) % 180 - 90
        text = tr("{angle}° linear", angle=angle)
    else:
        text = format_polarization({254: 2, 255: 3}.get(native))
    return replace(code, value=text)


def pll_lock_summary(
    clock: ProductValue[bool],
    tx: ProductValue[bool],
    rx: ProductValue[bool],
) -> tuple[ProductValue[str], str]:
    """Format explicit CLK/TX/RX lock states without inventing missing paths."""

    entries = (("clock", clock), ("tx", tx), ("rx", rx))
    if all(value.value is None for _, value in entries):
        if any(value.availability is Availability.PENDING for _, value in entries):
            return ProductValue.pending(), "neutral"
        return ProductValue.unsupported(), "neutral"

    markers = {
        key: "—" if value.value is None else "✓" if value.value else "×"
        for key, value in entries
    }
    text = tr(
        "CLK {clock} · TX {tx} · RX {rx}",
        clock=markers["clock"],
        tx=markers["tx"],
        rx=markers["rx"],
    )
    timestamp = max(
        (value.device_timestamp_ms for _, value in entries if value.device_timestamp_ms is not None),
        default=None,
    )
    if any(value.availability == Availability.STALE for _, value in entries):
        return ProductValue.stale(text, timestamp), "neutral"
    if any(value.value is False for _, value in entries):
        return ProductValue.valid(text, timestamp), "warn"
    if all(value.value is True for _, value in entries):
        return ProductValue.valid(text, timestamp), "ok"
    return ProductValue.valid(text, timestamp), "neutral"


def _availability_placeholder(value: ProductValue) -> str:
    if value.availability is Availability.PENDING:
        return tr("Pending")
    if value.availability is Availability.UNSUPPORTED:
        return tr("Not supported")
    return "—"


class _MetricValue(QWidget):
    def __init__(self, title: str, unit: str = "", parent: Optional[QWidget] = None):
        super().__init__(parent)
        self._title_source = title
        self._unit = unit
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(10, 8, 10, 8)
        self._layout.setSpacing(3)
        self.title = QLabel(tr(title))
        self.title.setObjectName("customerMetricTitle")
        self.value = QLabel("—")
        self.value.setObjectName("customerMetricValue")
        self.value.setWordWrap(False)
        self.value.setMinimumWidth(0)
        self.value.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.quality = QLabel()
        self.quality.setObjectName("customerMetricQuality")
        self._layout.addWidget(self.title)
        self._layout.addWidget(self.value)
        self._layout.addWidget(self.quality)
        self.quality.hide()

    def set_density(self, density: str) -> None:
        margins = {
            "regular": (10, 8, 10, 8, 3),
            "compact": (7, 5, 7, 5, 2),
            "dense": (5, 3, 5, 3, 1),
        }.get(density, (10, 8, 10, 8, 3))
        self._layout.setContentsMargins(*margins[:4])
        self._layout.setSpacing(margins[4])
        set_semantic_property(self, "density", density)

    def set_quantity(self, title_source: str, unit: str) -> None:
        if (self._title_source, self._unit) == (title_source, unit):
            return
        self._title_source = title_source
        self._unit = unit
        self.retranslate_ui()

    def set_product_value(
        self, value: ProductValue, decimals: int = 2, *, missing_text: Optional[str] = None
    ) -> None:
        if value.value is None:
            text = _availability_placeholder(value) if missing_text is None else missing_text
        elif isinstance(value.value, bool):
            text = tr("On") if value.value else tr("Off")
        elif isinstance(value.value, float):
            text = f"{value.value:.{decimals}f}"
        else:
            text = str(value.value)
        if text != "—" and self._unit:
            text = f"{text} {self._unit}"
        stale = value.availability == Availability.STALE
        self.quality.setText(tr("{value} (stale)", value="").strip() if stale else "")
        self.quality.setVisible(stale)
        self.value.setText(text)
        self.value.setToolTip(text)
        set_semantic_property(self, "availability", value.availability.value)

    def retranslate_ui(self) -> None:
        self.title.setText(tr(self._title_source))


class CustomerOverviewView(QWidget):
    status_message = Signal(str, int)

    _STATUS_DEFS = (
        ("link", tr_source("Connection")),
        ("mode", tr_source("Control mode")),
        ("tracking", tr_source("Tracking")),
        ("lock", tr_source("Lock")),
        ("navigation", tr_source("Navigation")),
        ("gnss", tr_source("GNSS fix")),
        ("tx", tr_source("TX")),
        ("modem", tr_source("Modem")),
    )

    _DATA_DEFS = (
        ("longitude", tr_source("Longitude"), "°"),
        ("latitude", tr_source("Latitude"), "°"),
        ("altitude", tr_source("Altitude"), "m"),
        ("rx_rf", tr_source("RX RF"), "MHz"),
        ("tx_rf", tr_source("TX RF"), "MHz"),
        ("rx_lo", tr_source("RX LO"), "MHz"),
        ("tx_lo", tr_source("TX LO"), "MHz"),
        ("satellite", tr_source("Satellite"), ""),
    )

    def __init__(
        self,
        live_view,
        settings,
        parent: Optional[QWidget] = None,
        *,
        enable_3d: bool = True,
        playback_mode: bool = False,
        external_power_store: Optional[ExternalPowerStore] = None,
        enable_external_power: bool = True,
        external_power_presenter: Optional[Callable[[QWidget], None]] = None,
        fixture_telemetry: Optional[FixtureTelemetryBus] = None,
    ) -> None:
        super().__init__(parent)
        self._live = live_view
        self._fixture_telemetry = fixture_telemetry
        self._settings = settings
        self._theme = "dark"
        self._playback_mode = bool(playback_mode)
        self._enable_external_power = bool(enable_external_power)
        self._external_power_store = external_power_store
        self._external_power_presenter = external_power_presenter
        self._projector = LegacyV2Projector(
            live_view.profile_store(),
            live_view.data_store(),
            live_view.state_store(),
            stale_after_s=float("inf") if playback_mode else 3.0,
        )
        self._service_store = (
            live_view.product_store() if hasattr(live_view, "product_store") else None
        )
        orbit_store_getter = getattr(live_view, "orbit_store", None)
        self._orbit_store = orbit_store_getter() if orbit_store_getter is not None else None
        self._last_model = ""
        self._density = ""
        self._view_active = False
        self._temperature_windows: dict[str, ComponentTemperatureWindow] = {}
        self._setup_ui(enable_3d)
        if self._external_power_store is not None:
            self._external_power_store.updated.connect(self._on_external_power_updated)
        self._live.connection_state_changed.connect(self._on_connection_changed)
        phase_signal = getattr(
            self._live, "device_connection_phase_changed", None
        )
        if phase_signal is not None:
            phase_signal.connect(self._on_device_connection_phase_changed)
        self._live.profile_ready.connect(self._on_profile_ready)
        self._live.recording_state_changed.connect(self._on_recording_changed)
        recording_state_signal = getattr(
            self._live, "customer_recording_state_changed", None
        )
        if recording_state_signal is not None:
            recording_state_signal.connect(self._on_customer_recording_state_changed)
        if self._orbit_store is not None:
            self._orbit_store.sky_changed.connect(self._on_orbit_sky_changed)
            self._orbit_store.cleared.connect(self._on_orbit_cleared)
        self._timer = QTimer(self)
        self._timer.setInterval(100)
        self._timer.timeout.connect(self.refresh)
        self._apply_theme()
        register_translatable(self)

    def _setup_ui(self, enable_3d: bool) -> None:
        self._root_layout = QVBoxLayout(self)
        # 允许先按新视口切换密度。上一档固定图高不应成为下一次缩放的硬下限。
        self._root_layout.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        self._root_layout.setContentsMargins(10, 8, 10, 10)
        self._root_layout.setSpacing(8)

        connection = QFrame()
        connection.setObjectName("customerConnectionBar")
        self._connection_layout = QHBoxLayout(connection)
        self._connection_layout.setContentsMargins(10, 6, 10, 6)
        self._connection_layout.setSpacing(7)
        self._identity_label = QLabel(tr("No device connected"))
        self._identity_label.setObjectName("customerIdentity")
        self._identity_label.setMinimumWidth(0)
        self._identity_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self._connection_layout.addWidget(self._identity_label, 1)
        self._ip_label = QLabel(tr("Device IP"))
        self._connection_layout.addWidget(self._ip_label)
        self._ip_edit = QLineEdit(str(self._settings.get("udp.remote_ip", "192.168.1.12")))
        self._ip_edit.setFixedWidth(132)
        self._connection_layout.addWidget(self._ip_edit)
        self._remote_port = QSpinBox()
        self._remote_port.setRange(1, 65535)
        self._remote_port.setValue(int(self._settings.get("udp.remote_port", 4004)))
        self._remote_port.setFixedWidth(78)
        self._connection_layout.addWidget(self._remote_port)
        self._connect_btn = QPushButton(tr("Connect"))
        self._connect_btn.clicked.connect(self._toggle_connection)
        self._connection_layout.addWidget(self._connect_btn)
        self._gnss_btn = QPushButton("GNSS")
        self._gnss_btn.setEnabled(False)
        self._gnss_btn.clicked.connect(self._live.show_gnss_details)
        self._connection_layout.addWidget(self._gnss_btn)
        self._gnss_btn.hide()
        self._gnss_data_btn = QPushButton(tr("GNSS data"))
        self._gnss_data_btn.setEnabled(False)
        self._gnss_data_btn.setToolTip(
            tr("Live GNSS measurements (position, velocity, COG) with fusion summary (requires Debug + full capture)"))
        self._gnss_data_btn.clicked.connect(self._live.show_gnss_fusion_window)
        self._connection_layout.addWidget(self._gnss_data_btn)
        self._gnss_data_btn.hide()
        self._orbit_btn = QPushButton("Orbit/TLE")
        show_orbit = getattr(self._live, "show_orbit_details", None)
        self._orbit_btn.setEnabled(show_orbit is not None)
        if show_orbit is not None:
            self._orbit_btn.clicked.connect(show_orbit)
        self._connection_layout.addWidget(self._orbit_btn)
        self._record_btn = QPushButton(tr("Record"))
        record_action = getattr(self._live, "toggle_customer_recording", None)
        if record_action is None:
            record_action = self._live.toggle_recording
        self._record_btn.clicked.connect(record_action)
        self._connection_layout.addWidget(self._record_btn)
        self._clear_btn = QPushButton("")
        self._clear_btn.setObjectName("customerClearDisplayButton")
        self._clear_btn.setProperty("variant", "ghost")
        self._clear_btn.setFixedSize(30, 29)
        self._clear_btn.clicked.connect(self._clear_display_data)
        self._connection_layout.addWidget(self._clear_btn)
        fixed_endpoint = getattr(self._live, "fixed_endpoint", None)
        if fixed_endpoint is not None:
            self._ip_edit.setText(fixed_endpoint[0])
            self._remote_port.setValue(int(fixed_endpoint[1]))
            self._ip_edit.setReadOnly(True)
            self._remote_port.setReadOnly(True)
            self._remote_port.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
            self._ip_edit.setToolTip(
                tr("Edit this endpoint from the device list")
            )
            self._remote_port.setToolTip(
                tr("Edit this endpoint from the device list")
            )
        if self._playback_mode:
            for widget in (
                self._ip_edit,
                self._ip_label,
                self._remote_port,
                self._connect_btn,
                self._record_btn,
                self._clear_btn,
            ):
                widget.hide()
        self._root_layout.addWidget(connection)

        info_band = QFrame()
        info_band.setObjectName("customerInfoBand")
        info_band.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self._info_layout = QHBoxLayout(info_band)
        self._info_layout.setContentsMargins(5, 4, 5, 4)
        self._info_layout.setSpacing(6)

        # 标题行随文本和密度改变，两个分组在同一轮布局中分配宽度。
        self._state_group_layout = QVBoxLayout()
        self._state_group_layout.setContentsMargins(4, 2, 4, 2)
        self._state_group_layout.setSpacing(3)
        self._state_group_title = QLabel(tr("Status"))
        self._state_group_title.setObjectName("customerInfoTitle")
        self._state_group_layout.addWidget(self._state_group_title)
        self._status_grid = QGridLayout()
        self._status_grid.setContentsMargins(0, 0, 0, 0)
        self._status_grid.setSpacing(4)
        self._status_values: dict[str, QLabel] = {}
        for index, (key, title) in enumerate(self._STATUS_DEFS):
            item = QLabel(f"{tr(title)}: —")
            item.setObjectName("customerStatusItem")
            item.setProperty("status", "neutral")
            item.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            item.setMinimumHeight(24)
            item.setWordWrap(False)
            item.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            self._status_values[key] = item
            self._status_grid.addWidget(item, index // 4, index % 4)
        for column in range(4):
            self._status_grid.setColumnStretch(column, 1)
        self._state_group_layout.addLayout(self._status_grid)

        self._data_group_layout = QVBoxLayout()
        self._data_group_layout.setContentsMargins(4, 2, 4, 2)
        self._data_group_layout.setSpacing(3)
        self._data_group_title = QLabel(tr("Runtime data"))
        self._data_group_title.setObjectName("customerInfoTitle")
        data_title_row = QHBoxLayout()
        data_title_row.setContentsMargins(0, 0, 0, 0)
        data_title_row.setSpacing(6)
        data_title_row.addWidget(self._data_group_title)
        self._time_summary = QLabel()
        self._time_summary.setObjectName("customerTimeSummary")
        self._time_summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._time_summary.hide()
        data_title_row.addWidget(self._time_summary, 1)
        self._pll_lock_summary = QLabel(tr("PLL lock: —"))
        self._pll_lock_summary.setObjectName("customerPllLockSummary")
        self._pll_lock_summary.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self._pll_lock_summary.setProperty("availability", Availability.UNSUPPORTED.value)
        self._pll_lock_summary.setProperty("status", "neutral")
        data_title_row.addWidget(self._pll_lock_summary)
        self._data_group_layout.addLayout(data_title_row)
        self._data_grid = QGridLayout()
        self._data_grid.setContentsMargins(0, 0, 0, 0)
        self._data_grid.setSpacing(4)
        self._data_values: dict[str, QLabel] = {}
        for index, (key, title, _unit) in enumerate(self._DATA_DEFS):
            item = QLabel(f"{tr(title)}: —")
            item.setObjectName("customerDataItem")
            item.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            item.setMinimumHeight(24)
            item.setWordWrap(False)
            item.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            self._data_values[key] = item
            self._data_grid.addWidget(item, index // 4, index % 4)
        for column in range(4):
            self._data_grid.setColumnStretch(column, 1)
        self._data_group_layout.addLayout(self._data_grid)

        self._info_layout.addLayout(self._state_group_layout, 5)
        self._info_layout.addLayout(self._data_group_layout, 7)
        self._root_layout.addWidget(info_band)

        self._main_grid = QGridLayout()
        self._main_grid.setSpacing(8)
        self._model_panel = QFrame()
        self._model_panel.setObjectName("customerSection")
        self._model_layout = QVBoxLayout(self._model_panel)
        self._model_layout.setContentsMargins(6, 6, 6, 6)
        self._attitude = AttitudeWidget() if enable_3d else None
        if self._attitude is not None:
            self._attitude.setMinimumSize(180, 150)
            self._attitude.set_readout_emphasis(True)
            self._attitude.set_auto_bindings(
                roll="customer_roll",
                pitch="customer_pitch",
                yaw="customer_yaw",
                ant_az="customer_beam_az",
                ant_el="customer_beam_el",
            )
            self._model_layout.addWidget(self._attitude)
        else:
            placeholder = QLabel(tr("3D model"))
            placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self._model_layout.addWidget(placeholder)

        self._reference_readout = QLabel()
        self._reference_readout.setObjectName("ms6222AttitudeReadout")
        self._reference_readout.setWordWrap(True)
        self._reference_readout.setToolTip(tr("Shared MS-6222 reference for device attitude comparison"))
        self._reference_readout.hide()
        self._model_layout.addWidget(self._reference_readout)

        self._beam_panel = QFrame()
        self._beam_panel.setObjectName("customerSection")
        self._beam_layout = QVBoxLayout(self._beam_panel)
        self._beam_layout.setContentsMargins(8, 6, 8, 6)
        self._beam_layout.setSpacing(4)
        self._beam_title = QLabel(tr("Beam direction"))
        self._beam_title.setObjectName("customerSectionTitle")
        self._beam_layout.addWidget(self._beam_title)
        self._beam_legend = QLabel()
        self._beam_legend.setObjectName("customerBeamLegend")
        self._beam_legend.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._beam_legend.setTextFormat(Qt.TextFormat.RichText)
        self._beam_legend.setWordWrap(True)
        self._beam_legend.hide()
        self._beam_layout.addWidget(self._beam_legend)
        self._beam_polar = BeamPolarWidget()
        self._beam_polar.satellite_clicked.connect(self._on_satellite_clicked)
        self._beam_layout.addWidget(self._beam_polar, 1)
        beam_footer = QWidget()
        footer_layout = QHBoxLayout(beam_footer)
        footer_layout.setContentsMargins(0, 0, 0, 0)
        footer_layout.setSpacing(4)
        self._beam_values: dict[str, _MetricValue] = {}
        for key, title, unit in (
            ("beam_el", tr_source("Elevation / off-axis"), "°"),
            ("beam_az", tr_source("Azimuth"), "°"),
            ("polarization", tr_source("Polarization"), ""),
            ("rx_polarization", tr_source("RX polarization"), ""),
            ("tx_polarization", tr_source("TX polarization"), ""),
        ):
            metric = _MetricValue(title, unit)
            metric.setObjectName("customerBeamValue")
            if key in ("polarization", "rx_polarization", "tx_polarization"):
                metric.title.setWordWrap(True)
                metric.value.setWordWrap(True)
            metric.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
            )
            self._beam_values[key] = metric
            footer_layout.addWidget(metric, 2 if key == "polarization" else 1)
            if key in ("rx_polarization", "tx_polarization"):
                metric.hide()
        self._beam_layout.addWidget(beam_footer)

        self._main_grid.addWidget(self._model_panel, 0, 0)
        self._main_grid.addWidget(self._beam_panel, 0, 1)
        self._main_grid.setColumnStretch(0, 1)
        self._main_grid.setColumnStretch(1, 1)
        self._main_grid.setRowStretch(0, 1)
        self._root_layout.addLayout(self._main_grid, 1)

        self._signal_panel = QFrame()
        self._signal_panel.setObjectName("customerSection")
        self._signal_panel.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self._signal_panel.setMinimumHeight(188)
        self._signal_panel.setMaximumHeight(220)
        self._signal_layout = QVBoxLayout(self._signal_panel)
        self._signal_layout.setContentsMargins(10, 7, 10, 7)
        self._signal_layout.setSpacing(3)
        self._snr_title = QLabel(tr("Signal strength - last 5 minutes"))
        self._snr_title.setObjectName("customerSectionTitle")
        self._signal_layout.addWidget(self._snr_title)
        signal_body = QWidget()
        self._signal_body_layout = QHBoxLayout(signal_body)
        self._signal_body_layout.setContentsMargins(0, 0, 0, 0)
        self._signal_body_layout.setSpacing(10)
        self._snr_readout = _MetricValue(tr_source("SNR"), "dB")
        self._snr_readout.setObjectName("customerSnrReadout")
        self._snr_readout.value.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred
        )
        self._snr_readout.setMinimumWidth(150)
        self._snr_readout.setFixedHeight(150)
        self._signal_body_layout.addWidget(
            self._snr_readout, 0, Qt.AlignmentFlag.AlignTop
        )
        self._snr_plot = pg.PlotWidget()
        self._snr_plot.setMinimumHeight(150)
        self._snr_plot.setMouseEnabled(x=False, y=False)
        self._snr_plot.hideButtons()
        self._snr_plot.showGrid(x=True, y=True, alpha=0.18)
        self._snr_plot.setLabel("left", "SNR", units="dB")
        self._snr_plot.setLabel("bottom", tr("Device uptime"), units="s")
        self._snr_plot.getAxis("bottom").enableAutoSIPrefix(False)
        self._snr_curve = self._snr_plot.plot([], [], connect="finite")
        self._signal_body_layout.addWidget(self._snr_plot, 1)
        self._signal_layout.addWidget(signal_body)

        self._component_panel = QFrame()
        self._component_panel.setObjectName("customerSection")
        # 列数由可用宽度决定，旧列布局的最小宽度不能阻止窗口缩小。
        self._component_panel.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Minimum
        )
        self._component_layout = QGridLayout(self._component_panel)
        self._component_layout.setSpacing(4)
        self._component_widgets: dict[str, QWidget] = {}
        self._component_names: dict[str, QLabel] = {}
        self._component_details: dict[str, QLabel] = {}
        self._component_readouts: dict[
            tuple[str, bool], tuple[QWidget, Optional[QLabel], QLabel]
        ] = {}
        self._component_cards: list[QWidget] = []
        self._converter_temperature_card: Optional[QFrame] = None
        self._converter_temperature_name: Optional[QLabel] = None
        self._component_structure: Optional[tuple] = None
        self._component_columns = 0

        if self._enable_external_power:
            from satellite_debug_tool.ui.external_power_window import ExternalPowerAnchor

            power_item = ExternalPowerAnchor(self._component_panel)
            power_item.activated.connect(self._show_external_power_history)
            self._add_component_readout("external_power", power_item, title=tr("External power"))
            self._use_component_readout("external_power")

        self._root_layout.addWidget(self._signal_panel)
        self._root_layout.addWidget(self._component_panel)
        self._apply_density("dense")

    def _toggle_connection(self) -> None:
        if self._live.is_connected():
            self._live.disconnect_device()
            return
        ip = self._ip_edit.text().strip()
        if not ip:
            self.status_message.emit(tr("Enter a device IP address"), 3000)
            return
        ok = self._live.connect_udp(
            ip,
            self._remote_port.value(),
            int(self._settings.get("device_udp.local_port", 45678)),
            auto_debug=False,
        )
        if not ok:
            self.status_message.emit(tr("Connection failed"), 3000)

    def _on_connection_changed(self, connected: bool) -> None:
        phase = self._connection_phase()
        if not connected:
            label = tr("Connect")
        elif phase == DeviceConnectionPhase.WAITING:
            label = tr("Cancel")
        else:
            label = tr("Disconnect")
        self._connect_btn.setText(label)
        fixed_endpoint = getattr(self._live, "fixed_endpoint", None)
        self._ip_edit.setEnabled(fixed_endpoint is None and not connected)
        self._remote_port.setEnabled(fixed_endpoint is None and not connected)
        self.refresh()

    def _on_device_connection_phase_changed(self, _phase: str) -> None:
        self._on_connection_changed(self._live.is_connected())

    def _connection_phase(self) -> DeviceConnectionPhase:
        getter = getattr(self._live, "connection_phase", None)
        if getter is None:
            return (
                DeviceConnectionPhase.ONLINE
                if self._live.is_connected()
                else DeviceConnectionPhase.DISCONNECTED
            )
        raw = getter()
        if isinstance(raw, DeviceConnectionPhase):
            return raw
        try:
            return DeviceConnectionPhase(str(raw))
        except ValueError:
            return DeviceConnectionPhase.DISCONNECTED

    def _device_online(self) -> bool:
        checker = getattr(self._live, "is_device_online", None)
        return bool(checker()) if checker is not None else bool(self._live.is_connected())

    def _on_profile_ready(self, hw_type: str) -> None:
        if self._attitude is not None and hw_type != self._last_model:
            self._attitude.try_load_device_model(hw_type)
            self._last_model = hw_type

    def _on_recording_changed(self, recording: bool, _path: str) -> None:
        self._render_recording_control(recording=recording)

    def _on_customer_recording_state_changed(self, _state: str, _path: str) -> None:
        self._render_recording_control()

    def _recording_state(self) -> CustomerRecordingState:
        getter = getattr(self._live, "customer_recording_state", None)
        if getter is None:
            return (
                CustomerRecordingState.ACTIVE
                if self._live.is_recording()
                else CustomerRecordingState.IDLE
            )
        raw = getter()
        if isinstance(raw, CustomerRecordingState):
            return raw
        try:
            return CustomerRecordingState(str(raw))
        except ValueError:
            return CustomerRecordingState.IDLE

    def _render_recording_control(self, *, recording: Optional[bool] = None) -> None:
        state = self._recording_state()
        if state == CustomerRecordingState.STOPPING:
            text = tr("Stopping")
            enabled = False
        elif state == CustomerRecordingState.ACTIVE or recording is True:
            text = tr("Stop recording")
            enabled = True
        elif state == CustomerRecordingState.RESTORING:
            text = tr("Restoring...")
            enabled = False
        else:
            text = tr("Record")
            enabled = True
        self._record_btn.setText(text)
        self._record_btn.setEnabled(enabled)

    @Slot()
    def _clear_display_data(self) -> None:
        self._live.clear_display_data()
        self.refresh()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if hasattr(self, "_main_grid"):
            self._apply_density(self._density_for_height(event.size().height()))
            self._reflow_info_groups()
            self._reflow_component_cards()

    def minimumSizeHint(self) -> QSize:
        size = super().minimumSizeHint()
        # 滚动容器按最紧凑档计算可收缩高度；保留其余项目的真实布局需求。
        if self._density:
            dense = self._DENSITIES["dense"]
            extra = (self._signal_panel.minimumHeight() - dense["lower"][0]
                     + self._model_panel.minimumHeight() - dense["main_min"])
            cards = self._component_panel
            wrapped = 0
            if cards.isVisibleTo(self):
                wrapped = max(0, cards.heightForWidth(cards.width()) - cards.minimumHeight())
            size.setHeight(size.height() - extra + wrapped)
        return size

    def sizeHint(self) -> QSize:
        # QScrollArea otherwise prefers the tall beam plot's natural hint and
        # creates a page scrollbar even though every panel can fit its minimum.
        return self.minimumSizeHint()

    @staticmethod
    def _density_for_height(height: int) -> str:
        if height >= 860:
            return "regular"
        if height >= 680:
            return "compact"
        return "dense"

    _DENSITIES = {
        "regular": {
            "root": (10, 8, 10, 10, 8),
            "connection": (10, 6, 10, 6, 7),
            "info": (5, 4, 5, 4, 6, 4, 28),
            "panel": (6, 6, 6, 6, 5),
            "beam": (8, 6, 8, 6, 4),
            "lower": (240, 188, 180, 60),
            "attitude": (240, 220),
            "polar": (210, 180),
            "main_min": 300,
        },
        "compact": {
            "root": (7, 5, 7, 7, 5),
            "connection": (8, 4, 8, 4, 5),
            "info": (4, 3, 4, 3, 4, 3, 25),
            "panel": (4, 4, 4, 4, 3),
            "beam": (5, 4, 5, 4, 3),
            "lower": (175, 132, 126, 52),
            "attitude": (180, 155),
            "polar": (170, 135),
            "main_min": 235,
        },
        "dense": {
            "root": (5, 4, 5, 5, 3),
            "connection": (6, 3, 6, 3, 4),
            "info": (3, 2, 3, 2, 3, 2, 22),
            "panel": (3, 3, 3, 3, 2),
            "beam": (4, 3, 4, 3, 2),
            "lower": (122, 90, 86, 44),
            "attitude": (150, 120),
            "polar": (135, 105),
            "main_min": 175,
        },
    }

    def _apply_density(self, density: str) -> None:
        if self._density == density:
            return
        self._density = density
        config = self._DENSITIES[density]

        root = config["root"]
        self._root_layout.setContentsMargins(*root[:4])
        self._root_layout.setSpacing(root[4])
        connection = config["connection"]
        self._connection_layout.setContentsMargins(*connection[:4])
        self._connection_layout.setSpacing(connection[4])

        info = config["info"]
        self._info_layout.setContentsMargins(*info[:4])
        self._info_layout.setSpacing(info[4])
        for group_layout in (self._state_group_layout, self._data_group_layout):
            group_layout.setContentsMargins(info[5], 1, info[5], 1)
            group_layout.setSpacing(info[5])
        self._status_grid.setSpacing(info[5])
        self._data_grid.setSpacing(info[5])
        self._reflow_status(4)
        for item in self._status_values.values():
            item.setFixedHeight(info[6])
            set_semantic_property(item, "density", density)
        for item in self._data_values.values():
            item.setFixedHeight(info[6])
            set_semantic_property(item, "density", density)
        for item in (self._time_summary, self._pll_lock_summary):
            set_semantic_property(item, "density", density)

        panel = config["panel"]
        self._model_layout.setContentsMargins(*panel[:4])
        beam = config["beam"]
        self._beam_layout.setContentsMargins(*beam[:4])
        self._beam_layout.setSpacing(beam[4])

        main_min = config["main_min"]
        for item in (self._model_panel, self._beam_panel):
            item.setMinimumHeight(main_min)
        if self._attitude is not None:
            self._attitude.setMinimumSize(*config["attitude"])
        self._beam_polar.setMinimumSize(*config["polar"])

        for metric in self._beam_values.values():
            metric.set_density(density)
        self._snr_readout.set_density(density)
        for label in (self._snr_readout.title, self._snr_readout.value):
            refresh_semantic_style(label)

        signal_height, readout_height, plot_height, component_height = config["lower"]
        self._signal_panel.setFixedHeight(signal_height)
        self._component_panel.setMinimumHeight(component_height)
        side_margin = 10 if density == "regular" else 6 if density == "compact" else 4
        vertical_margin = 7 if density == "regular" else 4 if density == "compact" else 3
        self._signal_layout.setContentsMargins(
            side_margin, vertical_margin, side_margin, vertical_margin
        )
        self._component_layout.setContentsMargins(
            side_margin, vertical_margin, side_margin, vertical_margin
        )
        for item in self._component_cards:
            self._apply_component_density(item)
        self._signal_body_layout.setSpacing(
            10 if density == "regular" else 6 if density == "compact" else 4
        )
        self._snr_readout.setFixedHeight(readout_height)
        self._snr_readout.setMinimumWidth(
            150 if density == "regular" else 122 if density == "compact" else 94
        )
        self._snr_plot.setMinimumHeight(plot_height)

    def _reflow_info_groups(self) -> None:
        # 按两组当前内容的最小宽度分配空间，长模式名和授时标题并排放不下时分行。
        layout = self._info_layout
        state_width = self._state_group_layout.minimumSize().width()
        data_width = self._data_group_layout.minimumSize().width()
        margins = self._root_layout.contentsMargins() + layout.contentsMargins()
        edges = margins.left() + margins.right() + 2 * layout.parentWidget().frameWidth()
        minimum = max(state_width, data_width) + edges
        if self.minimumWidth() != minimum:
            self.setMinimumWidth(minimum)
        required = state_width + layout.spacing() + data_width + edges
        direction = QBoxLayout.Direction
        layout.setDirection(direction.LeftToRight if required <= self.width() else direction.TopToBottom)

    def _reflow_status(self, columns: int) -> None:
        items = list(self._status_values.values())
        for item in items:
            self._status_grid.removeWidget(item)
        for column in range(4):
            self._status_grid.setColumnStretch(column, 1 if column < columns else 0)
        for index, item in enumerate(items):
            self._status_grid.addWidget(item, index // columns, index % columns)

    @staticmethod
    def _display(value: ProductValue) -> str:
        if value.value is None:
            return _availability_placeholder(value)
        text = str(value.value)
        return tr("{value} (stale)", value=text) if value.availability == Availability.STALE else text

    def _set_status(self, key: str, title: str, value: str, status: str = "neutral") -> None:
        label = self._status_values[key]
        text = f"{tr(title)}: {value}"
        label.setText(text)
        label.setToolTip(text)
        set_semantic_property(label, "status", status)

    def refresh(self) -> None:
        snapshot_getter = getattr(self._live, "product_snapshot", None)
        if snapshot_getter is not None:
            snapshot = snapshot_getter()
        elif self._service_store is not None and self._service_store.service_available:
            snapshot = self._service_store.snapshot()
        else:
            snapshot = self._projector.snapshot()
        self._refresh_identity(snapshot)
        self._refresh_status(snapshot)
        self._refresh_data_and_beam(snapshot)
        self._refresh_model(snapshot)
        self._refresh_reference_attitude()
        self._refresh_snr(snapshot)
        self._refresh_components(snapshot)
        self._refresh_external_power()

    def activate_view(self) -> None:
        """Refresh and animate the customer overview while it is visible."""
        if self._view_active:
            return
        self._view_active = True
        consumer = getattr(self._live, "set_orbit_sky_consumer", None)
        if consumer is not None and not self._playback_mode:
            consumer("customer_overview", True)
        self.refresh()
        self._timer.start()

    def deactivate_view(self) -> None:
        """Suspend overview rendering while preserving the shared live session."""
        if not self._view_active:
            return
        self._view_active = False
        self._timer.stop()
        consumer = getattr(self._live, "set_orbit_sky_consumer", None)
        if consumer is not None:
            consumer("customer_overview", False)

    def _refresh_identity(self, snapshot: ProductSnapshot) -> None:
        raw_model = snapshot.identity.model.value
        if self._attitude is not None and raw_model:
            model_key = str(raw_model).strip().lower()
            if model_key and model_key != self._last_model:
                self._attitude.try_load_device_model(model_key)
                self._last_model = model_key
        model = self._display(snapshot.identity.display_model)
        serial = self._display(snapshot.identity.serial_number)
        firmware = self._display(snapshot.identity.main_firmware)
        if self._device_online():
            self._identity_label.setText(
                tr("{model} | SN {serial} | Firmware {firmware}", model=model, serial=serial, firmware=firmware)
            )
        elif self._connection_phase() == DeviceConnectionPhase.WAITING:
            self._identity_label.setText(tr("Waiting for device..."))
        elif self._connection_phase() == DeviceConnectionPhase.RECONNECTING:
            self._identity_label.setText(tr("Reconnecting to device..."))
        else:
            self._identity_label.setText(tr("No device connected"))
        self._identity_label.setToolTip(self._identity_label.text())

    def _refresh_device_time(self, snapshot: ProductSnapshot) -> None:
        clock = snapshot.device_time
        visible = clock is not None and not self._playback_mode
        self._time_summary.setVisible(visible)
        if not visible:
            return

        report = clock.value
        if report is None:
            state = (
                tr("Waiting for report") if clock.availability is Availability.PENDING
                else _availability_placeholder(clock)
            )
            text = tr("Time sync: {state}", state=state)
            status = "neutral"
        else:
            state, status = {
                DeviceTimeState.WAITING: (tr("Unsynced"), "err"),
                DeviceTimeState.SYNCHRONIZED: (tr("Synced"), "ok"),
                DeviceTimeState.HOLDOVER: (tr("Holdover"), "warn"),
                DeviceTimeState.ERROR: (tr("Time sync error"), "err"),
            }[report.state]
            local_time = "---"
            if report.utc_seconds:
                zone = timezone(timedelta(minutes=report.offset_minutes))
                local_time = datetime.fromtimestamp(report.utc_seconds, zone).strftime("%Y-%m-%d %H:%M:%S")
            text = tr("{state}: {time}", state=state, time=local_time)

        self._time_summary.setText(f"● {text}")
        set_semantic_properties(self._time_summary, status=status, availability=clock.availability.value)

    def _refresh_status(self, snapshot: ProductSnapshot) -> None:
        op = snapshot.operation
        phase = self._connection_phase()
        if self._playback_mode and self._live.is_connected():
            link_value = tr("Loaded")
        elif phase == DeviceConnectionPhase.ONLINE:
            link_value = tr("Online")
        elif phase == DeviceConnectionPhase.WAITING:
            link_value = tr("Waiting")
        elif phase == DeviceConnectionPhase.RECONNECTING:
            link_value = tr("Reconnecting")
        else:
            link_value = tr("Offline")
        self._set_status(
            "link",
            "Connection",
            link_value,
            "ok" if phase == DeviceConnectionPhase.ONLINE else "neutral",
        )
        product = snapshot.identity.model.value or self._live.profile_store().current_hw_type() or ""
        is_ufd45 = product.casefold() == "ufd45"
        actual_tracking_mode = is_ufd45 and self._service_store is not None and self._service_store.service_protocol == 11
        legacy_geo_source = is_ufd45 and not actual_tracking_mode
        if op.control_mode.value is None:
            mode = _availability_placeholder(op.control_mode)
        elif legacy_geo_source and op.control_mode.value in (ControlMode.AUTO, ControlMode.MANUAL):
            mode = tr("Baseband") if op.control_mode.value == ControlMode.AUTO else tr("Manual parameters")
        else:
            mode = _control_mode_text(op.control_mode.value)
        if op.control_mode.availability == Availability.STALE:
            mode = tr("{value} (stale)", value=mode)
        mode_label = "Control mode"
        if actual_tracking_mode:
            mode_label = tr_source("Tracking mode")
        elif legacy_geo_source:
            mode_label = tr_source("GEO parameter source")
        self._set_status("mode", mode_label, mode)
        mode_width = self._status_values["mode"].sizeHint().width() if is_ufd45 else 0
        mode_column = 1
        if self._status_grid.columnMinimumWidth(mode_column) != mode_width:
            self._status_grid.setColumnMinimumWidth(mode_column, mode_width)
        tracking = (
            _availability_placeholder(op.tracking_phase)
            if op.tracking_phase.value is None
            else _tracking_text(op.tracking_phase.value)
        )
        if op.tracking_phase.availability == Availability.STALE:
            tracking = tr("{value} (stale)", value=tracking)
        self._set_status(
            "tracking", "Tracking", tracking,
            (
                "ok"
                if op.tracking_phase.availability is Availability.VALID
                and op.tracking_phase.value == TrackingPhase.LOCKED
                else "warn"
                if op.tracking_phase.availability in (Availability.VALID, Availability.STALE)
                else "neutral"
            ),
        )
        lock = (
            _availability_placeholder(op.locked)
            if op.locked.value is None
            else tr("Locked") if op.locked.value else tr("Unlocked")
        )
        if op.locked.availability is Availability.STALE:
            lock = tr("{value} (stale)", value=lock)
        self._set_status(
            "lock",
            "Lock",
            lock,
            (
                "ok"
                if op.locked.availability is Availability.VALID and op.locked.value
                else "warn"
                if op.locked.availability in (Availability.VALID, Availability.STALE)
                else "neutral"
            ),
        )
        navigation = (
            _availability_placeholder(op.navigation)
            if op.navigation.value is None
            else _navigation_text(op.navigation.value)
        )
        if op.navigation.availability == Availability.STALE:
            navigation = tr("{value} (stale)", value=navigation)
        self._set_status(
            "navigation", "Navigation", navigation,
            (
                "ok"
                if op.navigation.availability is Availability.VALID
                and op.navigation.value == NavigationState.READY
                else "warn"
                if op.navigation.availability in (Availability.VALID, Availability.STALE)
                else "neutral"
            ),
        )
        self._set_status("gnss", "GNSS fix", self._display(op.gnss_fix))
        tx_control_supported = (
            snapshot.rf_capabilities.tx_control.availability is Availability.VALID
            and bool(snapshot.rf_capabilities.tx_control.value)
        )
        if op.tx_enabled.value is not None:
            tx = tr("On") if op.tx_enabled.value else tr("Off")
        elif tx_control_supported:
            tx = tr("Device readback unavailable")
        else:
            tx = _availability_placeholder(op.tx_enabled)
        if op.tx_enabled.availability is Availability.STALE:
            tx = tr("{value} (stale)", value=tx)
        tx_status = (
            "ok"
            if op.tx_enabled.availability is Availability.VALID and op.tx_enabled.value
            else "neutral"
            if op.tx_enabled.availability is Availability.VALID
            else "warn"
            if tx_control_supported or op.tx_enabled.availability is Availability.STALE
            else "neutral"
        )
        self._set_status("tx", "TX", tx, tx_status)
        modem = (
            _availability_placeholder(op.modem_online)
            if op.modem_online.value is None
            else tr("Online") if op.modem_online.value else tr("Offline")
        )
        if op.modem_online.availability == Availability.STALE:
            modem = tr("{value} (stale)", value=modem)
        self._set_status(
            "modem",
            "Modem",
            modem,
            (
                "ok"
                if op.modem_online.availability is Availability.VALID
                and op.modem_online.value
                else "warn"
                if op.modem_online.value is False
                or op.modem_online.availability is Availability.STALE
                else "neutral"
            ),
        )
        gnss_details_received = self._live.gnss_store().has_data()
        device_online = self._live.is_device_online()
        self._gnss_btn.setVisible(
            gnss_details_received
            or (device_online and self._live.profile_store().has_gnss_details_capability())
        )
        self._gnss_btn.setEnabled(gnss_details_received)
        gnss_fusion_available = self._live.gnss_fusion_sample() is not None
        self._gnss_data_btn.setVisible(gnss_fusion_available)
        self._gnss_data_btn.setEnabled(gnss_fusion_available)

    def _refresh_data_and_beam(self, snapshot: ProductSnapshot) -> None:
        op = snapshot.operation
        product = snapshot.identity.model.value or self._live.profile_store().current_hw_type() or ""
        is_ufd45 = product.casefold() == "ufd45"
        data_values = {
            "longitude": (op.longitude_deg, 6),
            "latitude": (op.latitude_deg, 6),
            "altitude": (op.altitude_m, 2),
            "rx_rf": (op.rx_frequency_mhz, 2),
            "tx_rf": (op.tx_frequency_mhz, 2),
            "rx_lo": (op.rx_lo_mhz, 2),
            "tx_lo": (op.tx_lo_mhz, 2),
            "satellite": (self._satellite_summary(op), 2),
        }
        for key, (value, decimals) in data_values.items():
            self._set_data_value(key, value, decimals)
        self._refresh_device_time(snapshot)
        pll_summary, pll_status = pll_lock_summary(
            op.clock_pll_locked,
            op.tx_pll_locked,
            op.rx_pll_locked,
        )
        self._set_pll_lock_summary(pll_summary, pll_status)
        self._reflow_info_groups()

        beam_values = {
            "beam_el": op.beam_el_deg,
            "beam_az": op.beam_az_deg,
        }
        self._beam_values["polarization"].setVisible(not is_ufd45)
        self._beam_values["rx_polarization"].setVisible(is_ufd45)
        self._beam_values["tx_polarization"].setVisible(is_ufd45)
        if is_ufd45:
            beam_values["rx_polarization"] = ufd45_beam_polarization(op.rx_beam_polarization_code)
            beam_values["tx_polarization"] = ufd45_beam_polarization(op.tx_beam_polarization_code)
        else:
            beam_values["polarization"] = combined_polarization(op.rx_polarization, op.tx_polarization)
        for key, value in beam_values.items():
            self._beam_values[key].set_product_value(value, 2)

        beam_stale = (
            op.beam_az_deg.availability == Availability.STALE
            or op.beam_el_deg.availability == Availability.STALE
        )
        beam_az = None if op.beam_az_deg.value is None else float(op.beam_az_deg.value)
        beam_second = None if op.beam_el_deg.value is None else float(op.beam_el_deg.value)
        sky = None if self._orbit_store is None else self._orbit_store.sky_snapshot()

        if sky is not None and beam_az is not None and beam_second is not None:
            beam_az = sky.azimuth_direction * (beam_az - sky.azimuth_zero_offset_deg) % 360.0
            if sky.second_angle_type != 0:
                beam_second = 90.0 - beam_second
        if beam_az is not None and beam_second is not None and beam_second < 0.0:
            if is_ufd45:
                beam_az += 180.0
                beam_second = -beam_second
        self._beam_polar.set_beam(beam_az, beam_second, stale=beam_stale)
        self._refresh_satellite_layer()

    def _refresh_satellite_layer(self) -> None:
        snapshot = None if self._orbit_store is None else self._orbit_store.sky_snapshot()
        self._update_beam_legend(
            profile_characterized=None if snapshot is None else snapshot.profile_characterized,
        )
        if snapshot is None:
            self._beam_polar.set_satellites((), max_off_axis_deg=90.0)
            return
        catalog = {
            entry.norad_id: entry.name
            for entry in self._orbit_store.catalog_snapshot().entries
        }
        available = tuple(
            sample
            for sample in snapshot.samples
            if sample.geographic_visible
            and sample.front_hemisphere
            and sample.in_hard_envelope
        )
        candidates = tuple(
            sample
            for sample in available
            if not sample.stale and not sample.active_target
        )
        candidate_id = (
            min(candidates, key=lambda item: (item.array_offaxis_deg, item.norad_id)).norad_id
            if candidates
            else 0
        )
        markers = []
        for sample in available:
            name = catalog.get(sample.norad_id, "")
            label = name[:12] if name else str(sample.norad_id)
            trail = tuple(
                (point.array_azimuth_deg, point.array_offaxis_deg)
                for point in self._orbit_store.sky_trail(sample.norad_id)
            )
            tooltip = tr(
                "{name} (NORAD {norad})\n"
                "Array az/off-axis: {array_az}° / {offaxis}°\n"
                "Geographic az/el: {geo_az}° / {geo_el}°\n"
                "Range: {range_km} km · TLE age: {age_days} d",
                name=name or "NORAD",
                norad=sample.norad_id,
                array_az=f"{sample.array_azimuth_deg:.2f}",
                offaxis=f"{sample.array_offaxis_deg:.2f}",
                geo_az=f"{sample.azimuth_deg:.2f}",
                geo_el=f"{sample.elevation_deg:.2f}",
                range_km=f"{sample.slant_range_m / 1000.0:.1f}",
                age_days=f"{sample.tle_age_days:.1f}",
            )
            markers.append(
                BeamSatelliteMarker(
                    sample.norad_id,
                    label,
                    sample.array_azimuth_deg,
                    sample.array_offaxis_deg,
                    stale=sample.stale,
                    active_target=sample.active_target,
                    candidate=sample.norad_id == candidate_id,
                    trail=trail,
                    tooltip=tooltip,
                )
            )
        self._beam_polar.set_satellites(
            tuple(markers),
            max_off_axis_deg=snapshot.hard_offaxis_limit_deg,
        )

    @Slot(object)
    def _on_orbit_sky_changed(self, _snapshot: object) -> None:
        self._refresh_satellite_layer()

    @Slot()
    def _on_orbit_cleared(self) -> None:
        self._refresh_satellite_layer()

    def _update_beam_legend(self, *, profile_characterized: Optional[bool]) -> None:
        pal = S.palette(self._theme)
        entries = []
        if profile_characterized is not None:
            entries.extend([
                f'<span style="color:{pal["ok"]}">●</span> {tr("Current target")}',
                f'<span style="color:{pal["warn"]}">●</span> {tr("Geometric candidate")}',
                f'<span style="color:{pal["info"]}">●</span> {tr("Other satellite")}',
                f'<span style="color:{pal["text_muted"]}">●</span> {tr("Stale")}',
            ])
            if not profile_characterized:
                entries.append(f'<span style="color:{pal["warn"]}">⚠</span> {tr("Profile fallback")}')
        self._beam_legend.setText(" · ".join(entries))
        self._beam_legend.setVisible(bool(entries))

    @Slot(int)
    def _on_satellite_clicked(self, norad_id: int) -> None:
        if self._orbit_store is None:
            return
        name = next(
            (
                entry.name
                for entry in self._orbit_store.catalog_snapshot().entries
                if entry.norad_id == norad_id
            ),
            str(norad_id),
        )
        answer = QMessageBox.question(
            self,
            tr("Tracking target"),
            tr(
                "Set {name} (NORAD {norad}) as the tracking target? This does not enable TX.",
                name=name,
                norad=norad_id,
            ),
        )
        action = getattr(self._live, "select_orbit_tracking_target", None)
        if answer == QMessageBox.Yes and (action is None or not action(norad_id)):
            self.status_message.emit(tr("Failed to send tracking target request"), 3500)

    def _set_data_value(self, key: str, value: ProductValue, decimals: int) -> None:
        title, unit = next(
            (title, unit) for item_key, title, unit in self._DATA_DEFS if item_key == key
        )
        if value.value is None:
            rendered = _availability_placeholder(value)
        elif isinstance(value.value, float):
            rendered = f"{value.value:.{decimals}f}"
        else:
            rendered = str(value.value)
        if rendered != "—" and unit and value.availability is not Availability.PENDING:
            rendered = f"{rendered} {unit}"
        if value.availability == Availability.STALE:
            rendered = tr("{value} (stale)", value=rendered)
        label = self._data_values[key]
        text = f"{tr(title)}: {rendered}"
        label.setText(text)
        label.setToolTip(text)
        label.setToolTip(label.text())
        set_semantic_property(label, "availability", value.availability.value)

    def _set_pll_lock_summary(self, value: ProductValue[str], status: str) -> None:
        rendered = (
            _availability_placeholder(value)
            if value.value is None
            else str(value.value)
        )
        if value.availability == Availability.STALE:
            rendered = tr("{value} (stale)", value=rendered)
        self._pll_lock_summary.setText(tr("PLL lock: {value}", value=rendered))
        self._pll_lock_summary.setToolTip(self._pll_lock_summary.text())
        set_semantic_properties(
            self._pll_lock_summary,
            availability=value.availability.value,
            status=status,
        )

    @staticmethod
    def _satellite_summary(op) -> ProductValue[str]:
        mode = op.satellite_mode
        selected: list[ProductValue] = [mode]
        text = ""
        if mode.value == SatelliteMode.GEO:
            longitude = op.satellite_longitude_deg
            selected.append(longitude)
            if longitude.value is None:
                text = "GEO"
            else:
                direction = "E" if float(longitude.value) >= 0.0 else "W"
                text = f"GEO {abs(float(longitude.value)):.2f}°{direction}"
        elif mode.value == SatelliteMode.LEO_TLE:
            name = op.satellite_name
            sat_id = op.satellite_id
            origin = op.satellite_target_source
            if name.value:
                selected.append(name)
                text = str(name.value)
                if sat_id.value is not None and origin.value is not None:
                    selected.append(sat_id)
                    text = tr("{name} · NORAD {id}", name=name.value, id=sat_id.value)
            elif sat_id.value is not None:
                selected.append(sat_id)
                text = tr("NORAD {id}", id=sat_id.value)
            else:
                text = tr("LEO/TLE")
            if origin.value == "desktop":
                selected.append(origin)
                text += " · " + tr("Active via desktop")
            elif origin.value == "modem":
                selected.append(origin)
                text += " · " + tr("Active via modem")
        else:
            for candidate in (op.satellite_name, op.satellite_id):
                if candidate.value is not None:
                    selected.append(candidate)
                    text = str(candidate.value)
                    break
        if not text:
            if mode.availability is Availability.PENDING:
                return ProductValue.pending()
            return ProductValue.unsupported()
        timestamp = max(
            (item.device_timestamp_ms for item in selected if item.device_timestamp_ms is not None),
            default=None,
        )
        if any(item.availability == Availability.STALE for item in selected):
            return ProductValue.stale(text, timestamp)
        return ProductValue.valid(text, timestamp)

    def _refresh_reference_attitude(self) -> None:
        telemetry = self._fixture_telemetry
        if telemetry is None or self._attitude is None:
            self._reference_readout.hide()
            return
        readout = telemetry.reference_readout()
        self._reference_readout.setVisible(readout.status != "hidden")
        if readout.status == "valid":
            basis = tr("Raw INS, true heading")
            roll, pitch, yaw = readout.angles
            self._reference_readout.setText(tr(
                "MS-6222 ({basis}) · Roll: {roll:.3f}°  Pitch: {pitch:.3f}°  Yaw: {yaw:.3f}°",
                basis=basis, roll=roll, pitch=pitch, yaw=yaw,
            ))
        else:
            states = {
                "hidden": "",
                "waiting": tr("Waiting for attitude"),
                "disconnected": tr("Reference disconnected"),
                "stale": tr("Attitude data is stale"),
                "invalid": tr("Reference quality invalid"),
            }
            self._reference_readout.setText(f"MS-6222 · {states[readout.status]}")

    def _refresh_model(self, snapshot: ProductSnapshot) -> None:
        if self._attitude is None:
            return
        op = snapshot.operation
        roll, pitch, yaw = (
            value.value if value.availability is Availability.VALID else None
            for value in (op.roll_deg, op.pitch_deg, op.yaw_deg)
        )
        product = snapshot.identity.model.value or self._live.profile_store().current_hw_type() or ""
        is_ufd45 = product.casefold() == "ufd45"
        self._attitude.update_attitude(
            roll, pitch, yaw,
            "customer_roll", "customer_pitch", "customer_yaw",
            show_tilt_preview=is_ufd45,
        )
        trail = None if self._service_store is None else self._service_store.beam_trail()
        if is_ufd45 or (trail is not None and snapshot.source == "product_service"):
            az, off_axis = op.beam_az_deg, op.beam_el_deg
            current = None
            if (
                az.availability is Availability.VALID and az.value is not None
                and off_axis.availability is Availability.VALID and off_axis.value is not None
            ):
                current = (float(az.value), float(off_axis.value))
            if is_ufd45:
                self._attitude.update_kudp_pointing(current, trail or ())
            else:
                self._attitude.update_afd01_product_pointing(current, trail)
            return
        self._attitude.update_pointing(
            None, None,
            None if op.beam_az_deg.value is None else float(op.beam_az_deg.value),
            None if op.beam_el_deg.value is None else float(op.beam_el_deg.value),
        )

    def _refresh_snr(self, snapshot: ProductSnapshot) -> None:
        report_time = None
        product = snapshot.identity.model.value or self._live.profile_store().current_hw_type() or ""
        if product.casefold() == "ufd45" and self._service_store is not None:
            metric, quality, value = self._service_store.receiver_signal()
            labels = {
                ReceiverSignalMetric.DVB_CNR: (tr_source("DVB CNR"), "dB"),
                ReceiverSignalMetric.BEACON_POWER: (tr_source("Beacon power"), "dBm"),
                ReceiverSignalMetric.DEMOD_POWER: (tr_source("Demodulated power"), "dBm"),
            }
            title, unit = labels.get(metric, (tr_source("Signal strength"), ""))
            self._snr_readout.set_quantity(title, unit)
            self._snr_plot.setLabel("left", tr(title), units=unit)
            self._snr_readout.set_product_value(value, 2, missing_text="—")
            quality_text = {
                ReceiverSignalQuality.WAITING: tr("Waiting for signal"),
                ReceiverSignalQuality.UNLOCKED: tr("Signal unlocked"),
                ReceiverSignalQuality.OFFLINE: tr("Receiver offline"),
                ReceiverSignalQuality.STALE: tr("Signal stale"),
            }.get(quality, "")
            self._snr_readout.quality.setText(quality_text)
            self._snr_readout.quality.setVisible(bool(quality_text))
            times, values = self._service_store.receiver_signal_history()
            report_time = self._service_store.receiver_signal_report_time_s
        else:
            self._snr_readout.set_quantity(tr_source("SNR"), "dB")
            self._snr_plot.setLabel("left", tr("SNR"), units="dB")
            self._snr_readout.set_product_value(snapshot.operation.snr_db, 2)
            if (self._service_store is not None
                    and self._service_store.telemetry_ready
                    and snapshot.source == "product_service"):
                times, values = self._service_store.snr_history(window_s=300.0)
            else:
                times, values = self._projector.channel_history(CHANNEL_ROLE_SNR, window_s=300.0)
        self._snr_curve.setData(times, values)
        if report_time is not None:
            end = max(1.0, report_time)
        else:
            end = max(300.0, float(times[-1])) if times.size else 300.0
        start = max(0.0, end - 300.0)
        finite = np.isfinite(values)
        if report_time is not None:
            finite &= (times >= start) & (times <= end)
        finite_values = values[finite]
        if finite_values.size:
            minimum = float(finite_values.min())
            maximum = float(finite_values.max())
            spread = maximum - minimum
            if spread < 2.0:
                center = (minimum + maximum) / 2.0
                minimum = center - 2.0
                maximum = center + 2.0
            else:
                padding = max(0.5, spread * 0.1)
                minimum -= padding
                maximum += padding
            self._snr_plot.setYRange(minimum, maximum, padding=0.0)
        else:
            self._snr_plot.setYRange(-1.0, 1.0, padding=0.0)
        self._snr_plot.setXRange(start, end, padding=0.0)

    def _add_component_readout(
        self, key: str, item: QWidget, *, title: Optional[str], nested: bool = False
    ) -> None:
        item.setObjectName("customerComponentAction" if nested else "customerComponentItem")
        item.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(item)
        layout.setContentsMargins(0, 1, 0, 1)
        layout.setSpacing(1)
        name = None
        if title is not None:
            name = QLabel(title)
            name.setObjectName("customerComponentName")
            name.setWordWrap(True)
            name.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            layout.addWidget(name)
        detail = QLabel()
        detail.setObjectName("customerComponentDetail")
        detail.setWordWrap(True)
        detail.setMinimumWidth(0)
        detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        detail.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        layout.addWidget(detail)
        layout.addStretch()
        history = isinstance(item, ComponentTemperatureAnchor)
        self._component_readouts[(key, history)] = (item, name, detail)

    def _use_component_readout(self, key: str, *, history: bool = False) -> QWidget:
        item, name, detail = self._component_readouts[(key, history)]
        self._component_widgets[key] = item
        self._component_details[key] = detail
        if name is not None:
            self._component_names[key] = name
        return item

    def _temperature_readout(self, entry: MonitorTemperature, parent: QWidget) -> QWidget:
        key = entry.key
        title = _TEMPERATURE_TITLES[key]
        nested = key in _CONVERTER_TEMPERATURES
        history = entry.source in (MonitorTemperatureSource.LEGACY, MonitorTemperatureSource.SAMPLED)
        if (key, history) not in self._component_readouts:
            if history:
                item = ComponentTemperatureAnchor(title, parent)
                item.activated.connect(partial(self._show_component_temperature_history, key))
            else:
                item = QWidget(parent)
            self._add_component_readout(key, item, title=None if nested else tr(title), nested=nested)
        item = self._use_component_readout(key, history=history)
        if not nested:
            self._component_names[key].setText(tr(title))
        if isinstance(item, ComponentTemperatureAnchor):
            item.retranslate_ui()
        return item

    def _converter_card(self) -> QFrame:
        if self._converter_temperature_card is None:
            card = QFrame(self._component_panel)
            card.setObjectName("customerComponentItem")
            layout = QVBoxLayout(card)
            layout.setSpacing(1)
            self._converter_temperature_name = QLabel(tr("Converter temperature"))
            self._converter_temperature_name.setObjectName("customerComponentName")
            self._converter_temperature_name.setWordWrap(True)
            layout.addWidget(self._converter_temperature_name)
            layout.addStretch()
            self._converter_temperature_card = card
        return self._converter_temperature_card

    def _apply_component_density(self, item: QWidget) -> None:
        margin = {"regular": 10, "compact": 6, "dense": 4}[self._density]
        item.layout().setContentsMargins(margin, 1, margin, 1)
        set_semantic_property(item, "density", self._density)

    def _reflow_component_cards(self, *, structure_changed: bool = False) -> None:
        # Balance the rows while keeping the two converter channels in one card.
        count = len(self._component_cards)
        capacity = max(1, self.width() // 175)
        rows = max(1, (count + capacity - 1) // capacity)
        columns = (count + rows - 1) // rows
        if self._component_columns == columns and not structure_changed:
            return
        if not structure_changed:
            for item in self._component_cards:
                self._component_layout.removeWidget(item)
        for column in range(max(columns, self._component_columns)):
            self._component_layout.setColumnStretch(column, int(column < columns))
        self._component_columns = columns
        for index, item in enumerate(self._component_cards):
            self._component_layout.addWidget(item, index // columns, index % columns)

    def _build_component_cards(self, monitoring: DeviceMonitoring) -> None:
        # The panel owns each readout for its lifetime, including across telemetry epochs.
        for item in self._component_cards:
            self._component_layout.removeWidget(item)
            if item is not self._component_widgets.get("external_power"):
                item.hide()
        converter = self._converter_temperature_card
        if converter is not None:
            for key in _CONVERTER_TEMPERATURES:
                item = self._component_widgets.get(key)
                if item is not None:
                    converter.layout().removeWidget(item)
                    item.hide()
        self._component_cards.clear()
        self._component_widgets.clear()
        self._component_details.clear()
        self._component_names.clear()

        for entry in monitoring.temperatures:
            if entry.key in _CONVERTER_TEMPERATURES:
                converter = self._converter_card()
                if converter not in self._component_cards:
                    self._component_cards.append(converter)
                item = self._temperature_readout(entry, converter)
                layout = converter.layout()
                layout.insertWidget(layout.count() - 1, item)
            else:
                self._component_cards.append(self._temperature_readout(entry, self._component_panel))

        for fan in monitoring.fans:
            key = f"fan_{fan.index}"
            if (key, False) not in self._component_readouts:
                self._add_component_readout(key, QWidget(self._component_panel), title="")
            self._component_cards.append(self._use_component_readout(key))
        if monitoring.waiting:
            if ("waiting", False) not in self._component_readouts:
                self._add_component_readout("waiting", QWidget(self._component_panel), title=None)
            self._component_cards.append(self._use_component_readout("waiting"))
        if self._enable_external_power:
            self._component_cards.append(self._use_component_readout("external_power"))

        for item in self._component_cards:
            self._apply_component_density(item)
        self._reflow_component_cards(structure_changed=True)
        for item in self._component_cards:
            item.show()
        for key in _CONVERTER_TEMPERATURES:
            item = self._component_widgets.get(key)
            if item is not None:
                item.show()
        self._component_panel.setVisible(bool(self._component_cards))

    def _set_component_detail(self, key: str, text: str, *, stale: bool = False) -> None:
        item = self._component_widgets[key]
        label = self._component_details[key]
        if set_semantic_property(item, "stale", stale):
            name = self._component_names.get(key)
            if name is not None:
                refresh_semantic_style(name)
            refresh_semantic_style(label)
        if label.text() != text:
            label.setText(text)
            label.setToolTip(text)
        description = tr("{value} (stale)", value=text) if stale else text
        if item.accessibleDescription() != description:
            item.setAccessibleDescription(description)

    def _refresh_components(self, snapshot: ProductSnapshot) -> None:
        monitoring = snapshot.device_monitoring
        structure = (
            tuple((entry.key, entry.source) for entry in monitoring.temperatures),
            tuple(fan.index for fan in monitoring.fans),
            monitoring.waiting,
        )
        if self._component_structure != structure:
            self._component_structure = structure
            self._build_component_cards(monitoring)
        for entry in monitoring.temperatures:
            text, stale = self._temperature_detail(entry)
            self._set_component_detail(entry.key, text, stale=stale)
        for fan in monitoring.fans:
            key = f"fan_{fan.index}"
            title = tr("Fan {index}", index=fan.index)
            metric = "FG" if fan.metric is MonitorFanMetric.RPM else "PWM"
            self._component_names[key].setText(f"{title} · {metric}")
            self._set_component_detail(
                key, self._fan_text(fan), stale=fan.value.availability is Availability.STALE
            )
        if monitoring.waiting:
            self._set_component_detail("waiting", tr("Waiting for monitoring data"))

    def _temperature_detail(self, entry: MonitorTemperature) -> tuple[str, bool]:
        component = entry.health
        if entry.source is MonitorTemperatureSource.LEGACY:
            online = "—"
            if component.online.availability is Availability.VALID and component.online.value is not None:
                online = tr("Online") if component.online.value else tr("Offline")
            fields = (component.online, component.temperature_c, component.voltage_v, component.version)
            stale = any(field.availability is Availability.STALE for field in fields)
            version = (
                str(component.version.value)
                if component.version.value is not None else _availability_placeholder(component.version)
            )
            text = " · ".join((
                online,
                self._format_component_value(component.temperature_c, "°C"),
                self._format_component_value(component.voltage_v, "V"),
                version,
            ))
            return text, stale

        value = component.temperature_c
        if entry.source is MonitorTemperatureSource.PROTOCOL_PENDING:
            text = tr("Protocol support pending")
        elif entry.source is MonitorTemperatureSource.SOURCE_PENDING:
            text = tr("Temperature source pending")
        elif value.value is not None:
            text = self._format_component_value(value, "°C")
        else:
            text = _availability_placeholder(value)
        if entry.key in _CONVERTER_TEMPERATURES:
            text = f"{tr(_TEMPERATURE_TITLES[entry.key])} · {text}"
        return text, value.availability is Availability.STALE

    @staticmethod
    def _fan_text(fan: MonitorFan) -> str:
        status_source = _FAN_STATUS_TEXT.get(fan.status)
        status = tr(status_source) if status_source else None
        readout = None
        if fan.value.value is not None:
            number = float(fan.value.value)
            readout = f"{number:.0f} RPM" if fan.metric is MonitorFanMetric.RPM else f"{number:g}%"
        return " · ".join(part for part in (readout, status) if part) or _availability_placeholder(fan.value)

    def _show_component_temperature_history(self, component_key: str) -> None:
        anchor = self._component_widgets.get(component_key)
        if self._service_store is None or not isinstance(anchor, ComponentTemperatureAnchor):
            return
        window = self._temperature_windows.get(component_key)
        if window is None:
            window = ComponentTemperatureWindow(
                self._service_store,
                component_key,
                _TEMPERATURE_TITLES[component_key],
                theme=self._theme,
                parent=self,
            )
            self._temperature_windows[component_key] = window
        window.present_near(anchor)

    @Slot()
    def _on_external_power_updated(self) -> None:
        if self._view_active:
            self._refresh_external_power()

    def _refresh_external_power(self) -> None:
        if not self._enable_external_power:
            return
        from satellite_debug_tool.core.external_power_monitor import ExternalPowerPhase
        store = self._external_power_store
        if store is None:
            text = tr("Not configured")
        else:
            snapshot = store.snapshot
            if snapshot.phase is ExternalPowerPhase.UNCONFIGURED:
                text = tr("Not configured")
            elif snapshot.phase is ExternalPowerPhase.INACTIVE:
                text = tr("Monitoring inactive")
            elif snapshot.phase is ExternalPowerPhase.CONNECTING:
                text = tr("Connecting")
            elif snapshot.phase is ExternalPowerPhase.READ_FAILED:
                text = tr("Read failed")
            elif snapshot.sample is None:
                text = tr("Data unavailable")
            else:
                sample = snapshot.sample
                text = (
                    f"{tr('Online')} · {sample.voltage_v:.2f} V · "
                    f"{sample.current_a:.3f} A · {sample.power_w:.2f} W"
                )
        self._set_component_detail("external_power", text)

    @Slot()
    def _show_external_power_history(self) -> None:
        if self._external_power_presenter is not None:
            self._external_power_presenter(self._component_widgets["external_power"])

    @staticmethod
    def _format_component_value(value: ProductValue[float], unit: str) -> str:
        if value.value is None:
            return "—"
        return f"{float(value.value):.1f} {unit}"

    def set_theme(self, theme: str, _scale: str = "small") -> None:
        self._theme = theme
        self._apply_theme()
        if self._attitude is not None:
            self._attitude.set_theme(theme, "small")
        self._beam_polar.set_theme(theme)
        for window in self._temperature_windows.values():
            window.set_theme(theme, "small")

    def _apply_theme(self) -> None:
        pal = S.palette(self._theme)
        self._clear_btn.setIcon(
            icons.icon("trash", color=pal["text_2"], size=14)
        )
        self.setStyleSheet(
            f"CustomerOverviewView {{ background: {pal['bg']}; color: {pal['text']}; }}"
            f"#customerConnectionBar, #customerInfoBand, #customerSection {{ "
            f"background: {pal['panel']}; border: 1px solid {pal['border']}; border-radius: 6px; }}"
            f"#customerIdentity, #customerSectionTitle, #customerInfoTitle {{ color: {pal['text']}; font-weight: 600; }}"
            f"#customerStatusItem {{ background: {pal['card_2']}; border: 1px solid {pal['border']}; "
            f"border-radius: 5px; padding: 3px 7px; color: {pal['text_2']}; }}"
            f"#customerStatusItem[density='dense'] {{ padding: 1px 3px; font-size: 10px; }}"
            f"#customerStatusItem[status='ok'] {{ color: {pal['ok']}; }}"
            f"#customerStatusItem[status='warn'] {{ color: {pal['warn']}; }}"
            f"#customerDataItem {{ background: {pal['card_2']}; border: 1px solid {pal['border']}; "
            f"border-radius: 4px; padding: 2px 5px; color: {pal['text_2']}; }}"
            f"#customerDataItem[density='dense'] {{ padding: 1px 3px; font-size: 10px; }}"
            f"#customerDataItem[availability='stale'] {{ color: {pal['text_3']}; }}"
            f"#ms6222AttitudeReadout {{ color: {pal['text_2']}; }}"
            f"#customerTimeSummary, #customerPllLockSummary {{ color: {pal['text_2']}; font-size: 11px; font-weight: 600; }}"
            f"#customerTimeSummary[density='dense'], #customerPllLockSummary[density='dense'] {{ font-size: 10px; }}"
            f"#customerTimeSummary[status='ok'], #customerPllLockSummary[status='ok'] {{ color: {pal['ok']}; }}"
            f"#customerTimeSummary[status='warn'], #customerPllLockSummary[status='warn'] {{ color: {pal['warn']}; }}"
            f"#customerTimeSummary[status='err'] {{ color: {pal['err']}; }}"
            f"#customerTimeSummary[availability='stale'], #customerPllLockSummary[availability='stale'] {{ color: {pal['text_3']}; }}"
            f"#customerMetric {{ background: {pal['card_2']}; border: 1px solid {pal['border']}; "
            f"border-radius: 5px; }}"
            f"#customerMetricTitle {{ color: {pal['text_2']}; font-size: 11px; }}"
            f"#customerMetricValue {{ color: {pal['text']}; font-family: '{S.monospace_family()}'; "
            f"font-size: 17px; font-weight: 600; }}"
            f"#customerMetric[density='compact'] #customerMetricTitle {{ font-size: 10px; }}"
            f"#customerMetric[density='compact'] #customerMetricValue {{ font-size: 15px; }}"
            f"#customerMetric[density='dense'] #customerMetricTitle {{ font-size: 9px; }}"
            f"#customerMetric[density='dense'] #customerMetricValue {{ font-size: 14px; }}"
            f"#customerMetric[availability='stale'] #customerMetricValue {{ color: {pal['text_3']}; }}"
            f"#customerBeamValue {{ border-right: 1px solid {pal['border']}; }}"
            f"#customerBeamValue #customerMetricTitle {{ font-size: 10px; }}"
            f"#customerBeamValue #customerMetricValue {{ font-size: 14px; }}"
            f"#customerBeamValue[density='dense'] #customerMetricTitle {{ font-size: 9px; }}"
            f"#customerBeamValue[density='dense'] #customerMetricValue {{ font-size: 12px; }}"
            f"#customerBeamValue[availability='stale'] #customerMetricValue {{ color: {pal['text_3']}; }}"
            f"#customerBeamLegend {{ color: {pal['text_2']}; font-size: 10px; }}"
            f"#customerSnrReadout {{ border-right: 1px solid {pal['border_2']}; }}"
            f"#customerSnrReadout #customerMetricTitle {{ font-size: 13px; }}"
            f"#customerSnrReadout #customerMetricValue {{ color: {pal['value_number']}; "
            f"font-size: 32px; font-weight: 700; }}"
            f"#customerSnrReadout[density='compact'] #customerMetricValue {{ font-size: 27px; }}"
            f"#customerSnrReadout[density='dense'] #customerMetricTitle {{ font-size: 10px; }}"
            f"#customerSnrReadout[density='dense'] #customerMetricValue {{ font-size: 23px; }}"
            f"#customerSnrReadout[availability='stale'] #customerMetricValue {{ color: {pal['text_3']}; }}"
            f"#customerComponentItem {{ background: {pal['card']}; "
            f"border: 1px solid {pal['border']}; border-radius: 4px; padding: 0; }}"
            f"#customerComponentAction {{ background: transparent; "
            f"border: 1px solid transparent; border-radius: 3px; padding: 0; }}"
            f"QPushButton#customerComponentItem:hover, QPushButton#customerComponentAction:hover "
            f"{{ background: {pal['card_2']}; }}"
            f"#customerComponentItem[stale='true'], #customerComponentAction[stale='true'] "
            f"{{ background: {pal['card_2']}; border-color: {pal['border']}; }}"
            f"QPushButton#customerComponentItem:focus, QPushButton#customerComponentAction:focus "
            f"{{ border-color: {pal['focus']}; }}"
            f"#customerComponentName {{ color: {pal['text_2']}; font-size: 10px; }}"
            f"#customerComponentDetail {{ color: {pal['text']}; font-size: 12px; "
            f"font-family: '{S.monospace_family()}'; font-weight: 600; }}"
            f"#customerComponentItem[stale='true'] #customerComponentName, "
            f"#customerComponentItem[stale='true'] #customerComponentDetail, "
            f"#customerComponentAction[stale='true'] #customerComponentDetail "
            f"{{ color: {pal['text_3']}; }}"
            f"#customerComponentItem[density='dense'] #customerComponentName {{ font-size: 9px; }}"
            f"#customerComponentItem[density='dense'] #customerComponentDetail {{ font-size: 10px; }}"
        )
        sky = None if self._orbit_store is None else self._orbit_store.sky_snapshot()
        self._update_beam_legend(profile_characterized=None if sky is None else sky.profile_characterized)
        self._snr_plot.setBackground(pal["panel"])
        self._snr_curve.setPen(pg.mkPen(pal["accent_2"], width=2))
        for axis in ("left", "bottom"):
            self._snr_plot.getAxis(axis).setPen(pg.mkPen(pal["border_2"]))
            self._snr_plot.getAxis(axis).setTextPen(pg.mkPen(pal["text_2"]))

    def retranslate_ui(self) -> None:
        self._reference_readout.setToolTip(tr("Shared MS-6222 reference for device attitude comparison"))
        self._refresh_reference_attitude()
        clear_text = tr("Clear this device's local display data")
        self._clear_btn.setToolTip(clear_text)
        self._clear_btn.setAccessibleName(clear_text)
        self._beam_title.setText(tr("Beam direction"))
        sky = None if self._orbit_store is None else self._orbit_store.sky_snapshot()
        self._update_beam_legend(profile_characterized=bool(sky is None or sky.profile_characterized))
        self._snr_title.setText(tr("Signal strength - last 5 minutes"))
        self._state_group_title.setText(tr("Status"))
        self._data_group_title.setText(tr("Runtime data"))
        if self._converter_temperature_name is not None:
            self._converter_temperature_name.setText(tr("Converter temperature"))
        for key, component_item in self._component_widgets.items():
            if key in _TEMPERATURE_TITLES and key in self._component_names:
                self._component_names[key].setText(tr(_TEMPERATURE_TITLES[key]))
            if isinstance(component_item, ComponentTemperatureAnchor):
                component_item.retranslate_ui()
        if self._enable_external_power:
            from satellite_debug_tool.ui.external_power_window import ExternalPowerAnchor
            self._component_names["external_power"].setText(tr("External power"))
            power_item = self._component_widgets["external_power"]
            if isinstance(power_item, ExternalPowerAnchor):
                power_item.retranslate_ui()
        self._refresh_external_power()
        for window in self._temperature_windows.values():
            window.retranslate_ui()
        for metric in self._beam_values.values():
            metric.retranslate_ui()
        self._snr_readout.retranslate_ui()
        self._snr_plot.setLabel("bottom", tr("Device uptime"), units="s")
        self._on_connection_changed(self._live.is_connected())
        self._render_recording_control(recording=self._live.is_recording())
        self.refresh()
