"""Guarded product RF controls backed by product-service readback."""

from __future__ import annotations

from contextlib import ExitStack
from math import ceil
import time
from typing import Any, Callable, Optional

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QBoxLayout,
    QButtonGroup,
    QSizePolicy,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from satellite_debug_tool.core.product import Availability, ControlMode, CustomerServiceState, ProductSnapshot, ProductValue
from satellite_debug_tool.core.product.service_store import PRODUCT_FAST_STATE_STALE_SECONDS
from satellite_debug_tool.core.protocol import ManualGeoConfig, ManualGeoMode, ServiceControlOp
from satellite_debug_tool.core.session import (
    ProductControlController,
    ProductControlStatus,
    SessionOperationGateway,
)
from satellite_debug_tool.i18n import register_translatable, tr, tr_source
from satellite_debug_tool.ui import styles as S
from satellite_debug_tool.ui.semantic_style import set_semantic_property


class _SymbolRateSpinBox(QDoubleSpinBox):
    """Show only the decimal places needed to represent the symbol rate."""

    def textFromValue(self, value: float) -> str:
        text = super().textFromValue(value)
        locale = self.locale()
        decimal_point = locale.decimalPoint()
        if decimal_point in text:
            return text.rstrip(locale.zeroDigit()).removesuffix(decimal_point)
        return text


class CustomerRfControlView(QWidget):
    """Typed controls that never infer success from an uncorrelated response."""

    status_message = Signal(str, int)

    def __init__(
        self,
        live_view,
        parent: Optional[QWidget] = None,
        *,
        operation_gateway_factory: Optional[
            Callable[[], SessionOperationGateway]
        ] = None,
    ) -> None:
        super().__init__(parent)
        if operation_gateway_factory is not None and not callable(
            operation_gateway_factory
        ):
            raise TypeError("operation_gateway_factory must be callable")
        self._live = live_view
        self._store = live_view.product_store()
        operation_gateway = (
            operation_gateway_factory()
            if operation_gateway_factory is not None
            else None
        )
        if operation_gateway_factory is not None and operation_gateway is None:
            raise ValueError("operation_gateway_factory must return a gateway")
        self._controller = ProductControlController(
            live_view.session_core(),
            parent=self,
            operation_gateway=operation_gateway,
        )
        self._theme = "dark"
        self._rf_dirty = False
        self._manual_geo_dirty = False
        self._view_active = False
        self._last_snapshot = ProductSnapshot()
        self._readback_expiry = QTimer(self)
        self._readback_expiry.setSingleShot(True)
        self._readback_expiry.setTimerType(Qt.TimerType.PreciseTimer)
        self._readback_expiry.timeout.connect(self.refresh)
        self._build_ui()
        self._store.updated.connect(self._on_store_updated)
        self._controller.pending_changed.connect(lambda _pending: self.refresh())
        self._controller.status_changed.connect(self._on_control_status)
        live_view.session_core().device_transaction_changed.connect(
            lambda _active: self.refresh()
        )
        live_view.session_core().operation_availability_changed.connect(self.refresh)
        self._live.connection_state_changed.connect(lambda _connected: self.refresh())
        phase_signal = getattr(
            self._live, "device_connection_phase_changed", None
        )
        if phase_signal is not None:
            phase_signal.connect(lambda _phase: self.refresh())
        self.retranslate_ui()
        register_translatable(self)

    @property
    def _pending(self):
        return self._controller.pending

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 18)
        root.setSpacing(14)

        header = QHBoxLayout()
        self._title = QLabel(tr("RF control"))
        self._title.setObjectName("customerPageTitle")
        header.addWidget(self._title, 1)
        self._service_state = QLabel(tr("Waiting for product service"))
        self._service_state.setObjectName("customerServiceState")
        header.addWidget(self._service_state)
        root.addLayout(header)

        self._array_band = self._build_array_band()
        self._parameter_band, parameters = self._control_band()
        self._parameter_title = self._section_title()
        parameters.addWidget(self._parameter_title)
        self._legacy_rf_form = self._build_legacy_rf_form()
        self._manual_geo_band = self._build_manual_geo_band()
        parameters.addWidget(self._legacy_rf_form)
        parameters.addWidget(self._manual_geo_band)
        root.addWidget(self._parameter_band)
        root.addWidget(self._array_band)
        self._mode_band = self._build_beam_band()
        root.addWidget(self._mode_band)

        self._transaction_state = QLabel(tr("No pending operation"))
        self._transaction_state.setObjectName("customerTransactionState")
        self._transaction_state.setWordWrap(True)
        root.addWidget(self._transaction_state)
        root.addStretch(1)

    @staticmethod
    def _control_band() -> tuple[QFrame, QVBoxLayout]:
        band = QFrame()
        band.setObjectName("customerControlBand")
        layout = QVBoxLayout(band)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(10)
        return band, layout

    @staticmethod
    def _section_title() -> QLabel:
        title = QLabel()
        title.setObjectName("customerControlTitle")
        return title

    @staticmethod
    def _parameter_apply_button(submit: Callable[[], None]) -> QPushButton:
        button = QPushButton()
        # 鼠标点击时保留输入框焦点，交由提交入口校验原文，避免失焦时 Qt 恢复旧值。
        button.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        button.setMinimumHeight(34)
        button.clicked.connect(submit)
        return button

    def _build_legacy_rf_form(self) -> QWidget:
        form = QWidget()
        form.setObjectName("customerRfSettings")
        rf_layout = QVBoxLayout(form)
        rf_layout.setContentsMargins(0, 0, 0, 0)
        rf_layout.setSpacing(10)
        self._rf_readback = QLabel("—")
        self._rf_readback.setObjectName("customerReadback")
        rf_layout.addWidget(self._rf_readback)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        self._rx_freq_label = QLabel(tr("RX frequency"))
        self._tx_freq_label = QLabel(tr("TX frequency"))
        self._rx_pol_label = QLabel(tr("RX polarization"))
        self._tx_pol_label = QLabel(tr("TX polarization"))
        self._rx_freq = self._frequency_input()
        self._tx_freq = self._frequency_input()
        self._rx_polar = self._polarization_combo()
        self._tx_polar = self._polarization_combo()
        grid.addWidget(self._rx_freq_label, 0, 0)
        grid.addWidget(self._rx_freq, 0, 1)
        grid.addWidget(self._rx_pol_label, 0, 2)
        grid.addWidget(self._rx_polar, 0, 3)
        grid.addWidget(self._tx_freq_label, 1, 0)
        grid.addWidget(self._tx_freq, 1, 1)
        grid.addWidget(self._tx_pol_label, 1, 2)
        grid.addWidget(self._tx_polar, 1, 3)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        rf_layout.addLayout(grid)
        action_row = QHBoxLayout()
        self._range_hint = QLabel("—")
        self._range_hint.setObjectName("customerRangeHint")
        self._range_hint.setWordWrap(True)
        action_row.addWidget(self._range_hint, 1)
        self._apply_rf_btn = self._parameter_apply_button(self._request_rf)
        action_row.addWidget(self._apply_rf_btn)
        rf_layout.addLayout(action_row)
        return form

    def _build_array_band(self) -> QFrame:
        band, layout = self._control_band()
        self._array_title = self._section_title()
        layout.addWidget(self._array_title)
        self._array_roles = (QLabel(), QLabel())
        self._array_switches = (QPushButton(), QPushButton())
        self._pa_switch: Optional[QPushButton] = None
        self._array_grid = arrays = QGridLayout()
        arrays.setColumnStretch(0, 1)
        arrays.setHorizontalSpacing(10)
        arrays.setVerticalSpacing(5)
        for role, (label, switch) in enumerate(zip(self._array_roles, self._array_switches)):
            arrays.addWidget(label, role, 0)
            self._configure_switch(switch)
            switch.clicked.connect(lambda checked, array=role: self._request_array_switch(array, checked))
            arrays.addWidget(switch, role, 1)
        layout.addLayout(arrays)
        return band

    @staticmethod
    def _configure_switch(switch: QPushButton) -> None:
        switch.setObjectName("customerArraySwitch")
        switch.setCheckable(True)
        switch.setAttribute(Qt.WidgetAttribute.WA_LayoutUsesWidgetRect, True)
        switch.setFixedSize(50, 28)

    def _build_pa_row(self) -> None:
        self._pa_label = QLabel()
        self._pa_switch = QPushButton()
        self._configure_switch(self._pa_switch)
        self._pa_switch.clicked.connect(self._request_pa)
        self._pa_off = QPushButton()
        self._pa_off.clicked.connect(self._request_pa)
        self._array_grid.addWidget(self._pa_label, 2, 0)
        self._array_grid.addWidget(self._pa_switch, 2, 1, Qt.AlignmentFlag.AlignRight)
        self._array_grid.addWidget(self._pa_off, 2, 1, Qt.AlignmentFlag.AlignRight)

    def _build_beam_band(self) -> QFrame:
        band, layout = self._control_band()
        self._mode_title = self._section_title()
        layout.addWidget(self._mode_title)
        modes = QHBoxLayout()
        self._mode_readback = QLabel("—")
        self._beam_readbacks = (QLabel(), QLabel())
        self._readbacks = QHBoxLayout()
        self._readbacks.setSpacing(16)
        for label in (self._mode_readback, *self._beam_readbacks):
            label.setObjectName("customerReadback")
            label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            self._readbacks.addWidget(label)
        modes.addLayout(self._readbacks, 1)
        self._auto_btn = QPushButton()
        self._manual_btn = QPushButton()
        self._mode_group = QButtonGroup(self)
        self._mode_group.setExclusive(True)
        for mode, button in ((ControlMode.AUTO, self._auto_btn), (ControlMode.MANUAL, self._manual_btn)):
            button.setObjectName("customerSegment")
            button.setCheckable(True)
            button.setMinimumSize(118, 34)
            self._mode_group.addButton(button)
            button.clicked.connect(lambda _checked, target=mode: self._request_mode(target))
            modes.addWidget(button)
        layout.addLayout(modes)
        controls = QGridLayout()
        self._beam_array_label = QLabel()
        self._theta_label = QLabel()
        self._phi_label = QLabel()
        self._beam_role = QComboBox()
        self._beam_role.addItem("", 0)
        self._beam_role.addItem("", 1)
        self._beam_role.currentIndexChanged.connect(self._on_beam_role_changed)
        self._beam_theta = QDoubleSpinBox()
        self._beam_theta.setRange(0.0, 70.0)
        self._beam_phi = QDoubleSpinBox()
        self._beam_phi.setRange(0.0, 360.0)
        self._beam_apply = QPushButton()
        self._beam_apply.setMinimumHeight(34)
        self._beam_apply.clicked.connect(self._request_beam)
        for column, (label, widget) in enumerate((
            (self._beam_array_label, self._beam_role),
            (self._theta_label, self._beam_theta),
            (self._phi_label, self._beam_phi),
        )):
            label.setBuddy(widget)
            controls.addWidget(label, 0, column)
            controls.addWidget(widget, 1, column)
            controls.setColumnStretch(column, 1)
        for angle in (self._beam_theta, self._beam_phi):
            angle.setDecimals(2)
            angle.setSuffix("°")
            angle.setKeyboardTracking(False)
        controls.addWidget(self._beam_apply, 1, 3)
        layout.addLayout(controls)
        return band

    def _build_manual_geo_band(self) -> QWidget:
        band = QWidget()
        band.setObjectName("customerRfSettings")
        layout = QVBoxLayout(band)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        self._geo_lon = QDoubleSpinBox()
        self._geo_lon.setRange(-180.0, 180.0)
        self._geo_lon.setDecimals(5)
        self._geo_lon.setSuffix("°")
        self._geo_rf = QDoubleSpinBox()
        self._geo_rf.setRange(0.0, 13500.0)
        self._geo_rf.setDecimals(3)
        self._geo_rf.setSuffix(" MHz")
        self._geo_lo = QComboBox()
        for frequency in (9750, 10600, 11300):
            self._geo_lo.addItem(f"{frequency} MHz", frequency)
        self._geo_polar = QComboBox()
        for code in range(4):
            self._geo_polar.addItem(self._polarization_text(code), code)
        self._geo_mode = QComboBox()
        for mode in ManualGeoMode:
            self._geo_mode.addItem("", mode)
        self._geo_symbol = _SymbolRateSpinBox()
        self._geo_symbol.setDecimals(3)
        self._geo_symbol.setSuffix(" ksym/s")
        self._geo_symbol.setRange(100.0, 499999.999)
        self._geo_search = QSpinBox()
        self._geo_search.setRange(50, 5000)
        self._geo_search.setSuffix(" kHz")
        self._geo_search.setValue(200)
        self._geo_roll = QSpinBox()
        self._geo_roll.setRange(1, 35)
        self._geo_roll.setSuffix(" %")
        self._geo_roll.setValue(35)

        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)
        rx_fields = (
            self._geo_lon, self._geo_rf, self._geo_lo, self._geo_polar,
            self._geo_mode, self._geo_symbol, self._geo_search, self._geo_roll,
        )
        self._geo_labels = {widget: QLabel() for widget in rx_fields}
        for index, (widget, label) in enumerate(self._geo_labels.items()):
            row, column = divmod(index, 2)
            grid.addWidget(label, row, column * 2)
            grid.addWidget(widget, row, column * 2 + 1)
            label.setBuddy(widget)
            if isinstance(widget, QComboBox):
                widget.currentIndexChanged.connect(self._on_manual_geo_input)
            else:
                widget.setKeyboardTracking(False)
                widget.lineEdit().textEdited.connect(self._mark_manual_geo_dirty)
                widget.valueChanged.connect(self._on_manual_geo_input)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        layout.addLayout(grid)

        self._geo_tx_option = QCheckBox()
        self._geo_tx_option.toggled.connect(self._on_manual_geo_input)
        layout.addWidget(self._geo_tx_option)
        self._geo_tx_section = QWidget()
        tx_grid = QGridLayout(self._geo_tx_section)
        tx_grid.setContentsMargins(0, 0, 0, 0)
        tx_grid.setHorizontalSpacing(12)
        tx_grid.setVerticalSpacing(8)
        self._geo_tx_rf = QDoubleSpinBox()
        self._geo_tx_rf.setRange(13750.0, 15249.999)
        self._geo_tx_rf.setDecimals(3)
        self._geo_tx_rf.setSuffix(" MHz")
        self._geo_tx_rf.setValue(14000.0)
        self._geo_tx_rf.setKeyboardTracking(False)
        self._geo_tx_rf.lineEdit().textEdited.connect(self._mark_manual_geo_dirty)
        self._geo_tx_rf.valueChanged.connect(self._on_manual_geo_input)
        self._geo_tx_lo = QComboBox()
        for frequency in (12800, 13050):
            self._geo_tx_lo.addItem(f"{frequency} MHz", frequency)
        self._geo_tx_modem = QComboBox()
        for code in (0, 1):
            self._geo_tx_modem.addItem("", code)
        for widget in (self._geo_tx_lo, self._geo_tx_modem):
            widget.currentIndexChanged.connect(self._on_manual_geo_input)
        tx_fields = (self._geo_tx_rf, self._geo_tx_lo, self._geo_tx_modem)
        for index, widget in enumerate(tx_fields):
            label = QLabel()
            self._geo_labels[widget] = label
            row, column = divmod(index, 2)
            tx_grid.addWidget(label, row, column * 2)
            tx_grid.addWidget(widget, row, column * 2 + 1)
            label.setBuddy(widget)
        tx_grid.setColumnStretch(1, 1)
        tx_grid.setColumnStretch(3, 1)
        self._geo_fields = rx_fields + (self._geo_tx_option,) + tx_fields
        layout.addWidget(self._geo_tx_section)

        action_row = QHBoxLayout()
        self._geo_if = QLabel("—")
        self._geo_if.setObjectName("customerRangeHint")
        action_row.addWidget(self._geo_if, 1)
        self._geo_apply = self._parameter_apply_button(self._request_manual_geo)
        action_row.addWidget(self._geo_apply)
        layout.addLayout(action_row)

        self._geo_readback = QLabel("—")
        self._geo_readback.setWordWrap(True)
        self._geo_readback.setObjectName("customerReadback")
        layout.addWidget(self._geo_readback)
        self._geo_evidence = QLabel()
        self._geo_evidence.setWordWrap(True)
        self._geo_evidence.setObjectName("customerReadback")
        layout.addWidget(self._geo_evidence)

        self._retranslate_manual_geo()
        return band

    def _retranslate_manual_geo(self) -> None:
        self._geo_apply.setText(tr("Apply GEO target"))
        self._geo_tx_option.setText(tr("Configure transmit parameters"))
        for widget, label in (
            (self._geo_lon, tr("Satellite longitude")),
            (self._geo_rf, tr("Downlink frequency")),
            (self._geo_lo, tr("LNB local oscillator")),
            (self._geo_polar, tr("RX polarization")),
            (self._geo_mode, tr("Receiver mode")),
            (self._geo_symbol, tr("Symbol rate")),
            (self._geo_roll, tr("Roll-off")),
            (self._geo_tx_rf, tr("Uplink target frequency")),
            (self._geo_tx_lo, tr("BUC local oscillator")),
            (self._geo_tx_modem, tr("BUC modem selection")),
        ):
            self._geo_labels[widget].setText(label)
        for index, mode in enumerate(ManualGeoMode):
            self._geo_mode.setItemText(index, self._manual_geo_mode_text(mode))
        for code in range(4):
            self._geo_polar.setItemText(code, self._polarization_text(code))
        for code in (0, 1):
            self._geo_tx_modem.setItemText(code, self._manual_geo_modem_text(code))
        self._update_manual_geo_fields()

    @staticmethod
    def _manual_geo_mode_text(mode: ManualGeoMode) -> str:
        return {
            ManualGeoMode.DVB: tr("DVB"),
            ManualGeoMode.DETECTOR: tr("Detector"),
            ManualGeoMode.BEACON: tr("Beacon"),
        }[mode]

    @staticmethod
    def _manual_geo_modem_text(code: int) -> str:
        return tr("External modem") if code == 1 else tr("Internal modem")

    def _update_manual_geo_fields(self) -> None:
        mode = ManualGeoMode(self._geo_mode.currentData())
        self._geo_labels[self._geo_search].setText(
            tr("Capture half-window") if mode == ManualGeoMode.BEACON else tr("Search half-window")
        )
        for widget, visible in (
            (self._geo_symbol, mode != ManualGeoMode.BEACON),
            (self._geo_search, mode != ManualGeoMode.DVB),
            (self._geo_roll, mode == ManualGeoMode.DETECTOR),
        ):
            self._geo_labels[widget].setVisible(visible)
            widget.setVisible(visible)
        with QSignalBlocker(self._geo_symbol), QSignalBlocker(self._geo_search):
            self._geo_symbol.setMaximum(40000.0 if mode == ManualGeoMode.DETECTOR else 499999.999)
            if mode == ManualGeoMode.BEACON:
                self._geo_search.setRange(50, 245)
            else:
                self._geo_search.setRange(100, 5000)
        center_mhz = self._geo_rf.value() - self._geo_lo.currentData()
        self._geo_if.setText(
            tr("Calculated IF {value:.3f} MHz", value=center_mhz) if center_mhz > 0 else "—"
        )
        tx_lo_mhz = self._geo_tx_lo.currentData()
        with QSignalBlocker(self._geo_tx_rf):
            self._geo_tx_rf.setRange(tx_lo_mhz + 950.0, tx_lo_mhz + 2199.999)
        self._geo_tx_section.setVisible(self._geo_tx_option.isChecked())

    @Slot()
    def _mark_manual_geo_dirty(self) -> None:
        self._manual_geo_dirty = True

    @Slot()
    def _on_manual_geo_input(self) -> None:
        self._mark_manual_geo_dirty()
        self._update_manual_geo_fields()

    def _commit_numeric_inputs(self, *fields: QWidget) -> bool:
        # macOS 点击应用时焦点可能留在输入框，读取 value() 前先提交当前表单的有效文本。
        for field in fields:
            if isinstance(field, QAbstractSpinBox) and field.isVisibleTo(self):
                if not field.hasAcceptableInput():
                    field.setFocus()
                    self._on_control_status(ProductControlStatus.INVALID_REQUEST, {})
                    return False
                field.interpretText()
        return True

    @Slot()
    def _request_manual_geo(self) -> None:
        if not self._commit_numeric_inputs(*self._geo_fields):
            return
        mode = ManualGeoMode(self._geo_mode.currentData())
        include_tx = self._geo_tx_option.isChecked()
        self._controller.request_manual_geo(
            ManualGeoConfig(
                sat_lon_deg=self._geo_lon.value(),
                rx_rf_khz=round(self._geo_rf.value() * 1000),
                rx_lo_mhz=int(self._geo_lo.currentData()),
                rx_polar=int(self._geo_polar.currentData()),
                receiver_mode=mode,
                symbol_rate_sps=round(self._geo_symbol.value() * 1000) if mode != ManualGeoMode.BEACON else 0,
                search_khz=self._geo_search.value() if mode != ManualGeoMode.DVB else 0,
                roll_percent=self._geo_roll.value() if mode == ManualGeoMode.DETECTOR else 0,
                tx_rf_khz=round(self._geo_tx_rf.value() * 1000) if include_tx else 0,
                tx_lo_mhz=int(self._geo_tx_lo.currentData()) if include_tx else 0,
                tx_modem=int(self._geo_tx_modem.currentData()) if include_tx else 0,
            )
        )

    def _load_manual_geo_inputs(self, config: ManualGeoConfig) -> None:
        with ExitStack() as stack:
            for widget in self._geo_fields:
                stack.enter_context(QSignalBlocker(widget))
            self._geo_lon.setValue(config.sat_lon_deg)
            self._geo_rf.setValue(config.rx_rf_khz / 1000)
            self._geo_lo.setCurrentIndex(self._geo_lo.findData(config.rx_lo_mhz))
            self._geo_polar.setCurrentIndex(self._geo_polar.findData(config.rx_polar))
            self._geo_mode.setCurrentIndex(self._geo_mode.findData(config.receiver_mode))
            self._geo_tx_option.setChecked(config.has_tx_config)
            if config.has_tx_config:
                self._geo_tx_lo.setCurrentIndex(self._geo_tx_lo.findData(config.tx_lo_mhz))
                self._geo_tx_modem.setCurrentIndex(self._geo_tx_modem.findData(config.tx_modem))
            self._update_manual_geo_fields()
            if config.has_tx_config:
                self._geo_tx_rf.setValue(config.tx_rf_khz / 1000)
            if config.symbol_rate_sps:
                self._geo_symbol.setValue(config.symbol_rate_sps / 1000)
            if config.search_khz:
                self._geo_search.setValue(config.search_khz)
            if config.roll_percent:
                self._geo_roll.setValue(config.roll_percent)

    def _refresh_manual_geo(self, available: bool, apply_allowed: bool) -> None:
        pending = self._controller.pending is not None
        operation_ready = (
            available
            and not pending
            and self._controller.transaction_available_for(ServiceControlOp.APPLY_MANUAL_GEO)
        )
        editable = operation_ready and apply_allowed
        for widget in self._geo_fields:
            widget.setEnabled(editable)
        self._geo_apply.setEnabled(editable)
        record = self._store.manual_geo_status_record if available else None
        self._geo_evidence.clear()
        if record is None:
            self._geo_readback.setText(
                tr("Device readback unavailable") if available else tr("Manual GEO capability unavailable")
            )
            return
        config = record.config
        if config is None:
            self._geo_readback.setText(tr("No active manual GEO target"))
            return
        settings = [
            tr(
                "Active GEO {longitude:.5f}° · RX {frequency:.3f} MHz · LO {lo} MHz · {polarization} · {mode}",
                longitude=config.sat_lon_deg,
                frequency=config.rx_rf_khz / 1000,
                lo=config.rx_lo_mhz,
                polarization=self._polarization_text(config.rx_polar),
                mode=self._manual_geo_mode_text(config.receiver_mode),
            )
        ]
        if config.symbol_rate_sps:
            rate = self._geo_symbol.textFromValue(config.symbol_rate_sps / 1000)
            settings.append(tr("Symbol rate {rate} ksym/s", rate=rate))
        if config.search_khz:
            settings.append(tr("Window ±{window} kHz", window=config.search_khz))
        if config.roll_percent:
            settings.append(tr("Roll-off {percent}%", percent=config.roll_percent))
        if config.has_tx_config:
            settings.append(
                tr(
                    "TX target {frequency:.3f} MHz · BUC LO {lo} MHz · {modem}",
                    frequency=config.tx_rf_khz / 1000,
                    lo=config.tx_lo_mhz,
                    modem=self._manual_geo_modem_text(config.tx_modem),
                )
            )
        self._geo_readback.setText(" · ".join(settings))
        stages = [
            tr("Receiver settings confirmed") if record.applied else tr("Waiting for receiver readback"),
            tr("RX beam sent") if record.beam_sent else tr("Waiting for RX beam"),
            tr("Valid signal") if record.signal_valid else tr("Waiting for valid signal"),
        ]
        if record.locked:
            stages.append(tr("Tracking locked"))
        if record.report_period_ms:
            stages.append(tr("Report period {period} ms", period=record.report_period_ms))
        if config.has_tx_config:
            stages.append(
                tr("BUC settings confirmed")
                if record.tx_applied
                else tr("Waiting for BUC readback")
            )
        self._geo_evidence.setText(" · ".join(stages))
        if not self._manual_geo_dirty and not pending:
            self._load_manual_geo_inputs(config)

    def _frequency_input(self) -> QDoubleSpinBox:
        field = QDoubleSpinBox()
        field.setDecimals(3)
        field.setSingleStep(1.0)
        field.setSuffix(" MHz")
        field.setKeyboardTracking(False)
        field.setRange(0.0, 100000.0)
        # 关闭键盘跟踪后，首个字符到数值提交之间的草稿由编辑框报告。
        field.lineEdit().textEdited.connect(self._mark_rf_dirty)
        field.valueChanged.connect(self._mark_rf_dirty)
        return field

    def _polarization_combo(self) -> QComboBox:
        combo = QComboBox()
        for source, value in (
            ("Vertical", 0),
            ("Horizontal", 1),
            ("Left circular", 2),
            ("Right circular", 3),
        ):
            combo.addItem(tr(source), value)
        combo.currentIndexChanged.connect(self._mark_rf_dirty)
        return combo

    @Slot()
    def _mark_rf_dirty(self) -> None:
        self._rf_dirty = True

    def _on_store_updated(self) -> None:
        if self._view_active:
            self.refresh()

    def refresh(self) -> None:
        snapshot = self._store.snapshot()
        self._last_snapshot = snapshot
        service_state = self._live.customer_service_state()
        service_ready = service_state.customer_service_ready
        self._service_state.setText(
            tr("Product service online") if service_ready else tr("Waiting for product service")
        )
        set_semantic_property(self._service_state, "online", service_ready)

        service_supported = service_state.customer_service_supported
        manual_geo_device = service_state.hardware_type == "ufd45" and service_supported
        self._manual_geo_band.setVisible(manual_geo_device)
        self._legacy_rf_form.setVisible(not manual_geo_device)

        reported_mode = snapshot.operation.control_mode
        operation_ready = service_ready and self._controller.pending is None and self._controller.transaction_available
        reported_manual = reported_mode.availability == Availability.VALID and reported_mode.value == ControlMode.MANUAL
        self._readback_expiry.stop()
        self._refresh_array_controls(service_state, operation_ready)
        self._refresh_pointing(snapshot, service_state, operation_ready)
        self._refresh_beam_controls(snapshot, service_state)

        if manual_geo_device:
            if not service_state.rf_controls_ready:
                self._watch_fast_expiry(reported_mode)
            manual_source = reported_manual and not service_state.rf_controls_ready
            self._refresh_manual_geo(
                service_state.manual_geo_control_ready,
                apply_allowed=manual_source or service_state.manual_geo_direct_apply_ready,
            )
        else:
            self._refresh_legacy_rf(snapshot, service_state, operation_ready, reported_manual)

    def _watch_fast_expiry(self, value: ProductValue) -> None:
        received = value.received_monotonic_s
        if value.availability == Availability.VALID and received is not None:
            self._watch_readback_expiry(received + PRODUCT_FAST_STATE_STALE_SECONDS)

    def _watch_readback_expiry(self, deadline: Optional[float]) -> None:
        if not self._view_active or deadline is None:
            return
        # 快照仍有效时可能已跨过截止点，保留一次按当前新鲜度刷新的机会。
        remaining = max(1, ceil((deadline - time.monotonic()) * 1000))
        scheduled = self._readback_expiry.remainingTime()
        if scheduled < 0 or remaining < scheduled:
            self._readback_expiry.start(remaining)

    def _refresh_array_controls(self, service: CustomerServiceState, operation_ready: bool) -> None:
        record = self._store.rf_actuation_record
        if record is not None:
            self._watch_readback_expiry(self._store.rf_actuation_expiry_monotonic_s)
        for role, (switch, ready) in enumerate(zip(
            self._array_switches, (service.rx_array_switch_ready, service.tx_array_switch_ready),
        )):
            bit = 1 << role
            known = ready and record is not None and bool(record.array_valid_mask & bit)
            enabled = known and bool(record.array_enabled_mask & bit)
            description = ""
            if not known:
                description = (
                    tr("Not supported") if service.customer_service_ready and not ready
                    else tr("Device readback unavailable")
                )
            switch.setChecked(enabled)
            switch.setText("●" if known else "")
            switch.setAccessibleDescription(description)
            switch.setEnabled(operation_ready and known)

    def _refresh_pointing(
        self, snapshot: ProductSnapshot, service: CustomerServiceState, operation_ready: bool,
    ) -> None:
        report = self._store.beam_pointing
        record = report.value
        fresh = report.availability == Availability.VALID
        if service.beam_pointing_supported:
            self._watch_fast_expiry(report)
        for index, label in enumerate(self._beam_readbacks):
            label.setVisible(service.beam_pointing_supported)
            if not service.beam_pointing_supported:
                label.clear()
                continue
            role = tr("RX") if index == 0 else tr("TX")
            sample = (record.rx, record.tx)[index] if record else None
            if record and record.disabled_mask & (1 << index):
                value = tr("Array off")
            elif sample is not None:
                value = tr("Off-axis {theta}°  Azimuth {phi}°",
                           theta=f"{sample.theta_deg:.2f}", phi=f"{sample.phi_deg:.2f}")
            else:
                value = "—"
            label.setText(f"{role}  {value}")
            label.setToolTip(tr("Last beam command written to this array"))
            set_semantic_property(label, "stale", report.availability == Availability.STALE)

        if service.tx_pa_supported and self._pa_switch is None:
            self._build_pa_row()
        if self._pa_switch is None:
            return
        pa = record.pa_enabled if fresh else None
        self._pa_label.setVisible(service.tx_pa_supported)
        self._pa_switch.setVisible(service.tx_pa_supported and pa is not None)
        self._pa_off.setVisible(service.tx_pa_supported and pa is None)
        title = tr("TX array PA")
        self._pa_label.setText(title if pa is not None else tr("TX array PA · awaiting readback"))
        self._pa_switch.setAccessibleName(title)
        self._pa_switch.setText("●")
        self._pa_switch.setChecked(pa is True)
        self._pa_off.setText(tr("Turn PA off"))
        allowed = operation_ready and self._controller.tx_pa_allowed(pa is False, snapshot.operation)
        self._pa_switch.setEnabled(allowed and pa is not None)
        self._pa_off.setEnabled(allowed and pa is None)

    @Slot(bool)
    def _request_pa(self, enabled: bool) -> None:
        button = self.sender()
        self.refresh()
        if button.isEnabled() and not button.isHidden() and (button is self._pa_off or enabled != button.isChecked()):
            self._controller.request_tx_pa(enabled)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._layout_readbacks()

    def _layout_readbacks(self) -> None:
        labels = [label for label in (self._mode_readback, *self._beam_readbacks) if not label.isHidden()]
        needed = sum(label.sizeHint().width() for label in labels) + 16 * (len(labels) - 1)
        wide = self.width() >= needed + 320
        self._readbacks.setDirection(QBoxLayout.Direction.LeftToRight if wide else QBoxLayout.Direction.TopToBottom)
        self._readbacks.setSpacing(16 if wide else 4)
        for index, label in enumerate(labels):
            self._readbacks.setStretch(index, max(1, label.sizeHint().width()) if wide else 0)

    @property
    def controller(self) -> ProductControlController:
        return self._controller

    def _request_array_switch(self, role: int, enabled: bool) -> None:
        # Repaint from the device before dispatch, including freshness and lease checks.
        self.refresh()
        switch = self._array_switches[role]
        if switch.isEnabled() and switch.isChecked() != enabled:
            self._controller.request_array_enabled(role, enabled)

    def _refresh_beam_controls(self, snapshot: ProductSnapshot, service: CustomerServiceState) -> None:
        reported_mode = snapshot.operation.control_mode
        ufd45 = service.hardware_type == "ufd45"
        self._beam_theta.setMinimum(-70.0 if ufd45 else 0.0)
        self._beam_phi.setMinimum(-360.0 if ufd45 else 0.0)
        mode_supported = service.rf_controls_ready or not ufd45
        actual_mode = reported_mode.value if reported_mode.availability == Availability.VALID and mode_supported else None
        mode_known = actual_mode in (ControlMode.AUTO, ControlMode.MANUAL)
        ready = service.customer_service_ready and self._controller.pending is None
        self._mode_group.setExclusive(False)
        with QSignalBlocker(self._auto_btn), QSignalBlocker(self._manual_btn):
            self._auto_btn.setChecked(actual_mode == ControlMode.AUTO)
            self._manual_btn.setChecked(actual_mode == ControlMode.MANUAL)
        self._mode_group.setExclusive(True)
        self._mode_readback.setText({
            ControlMode.AUTO: tr("Device readback: automatic"),
            ControlMode.MANUAL: tr("Device readback: manual"),
        }.get(actual_mode, tr("Device readback unavailable")))
        self._layout_readbacks()
        mode_ready = (
            ready
            and self._controller.transaction_available_for(ServiceControlOp.SET_CONTROL_MODE)
        )
        self._auto_btn.setEnabled(mode_ready and mode_known and actual_mode != ControlMode.AUTO)
        self._manual_btn.setEnabled(mode_ready and mode_known and actual_mode != ControlMode.MANUAL)
        if mode_supported:
            self._watch_fast_expiry(reported_mode)
        roles = (service.manual_rx_beam_ready, service.manual_tx_beam_ready)
        for role, available in enumerate(roles):
            self._beam_role.model().item(role).setEnabled(available)
        index = self._beam_role.currentIndex()
        if index >= 0 and not roles[index] and any(roles):
            with QSignalBlocker(self._beam_role):
                self._beam_role.setCurrentIndex(0 if roles[0] else 1)
            index = self._beam_role.currentIndex()
        editable = (
            ready
            and self._controller.transaction_available_for(ServiceControlOp.SET_MANUAL_BEAM)
            and actual_mode == ControlMode.MANUAL
            and index >= 0
            and roles[index]
        )
        for widget in (self._beam_role, self._beam_theta, self._beam_phi, self._beam_apply):
            widget.setEnabled(editable)

    def _refresh_legacy_rf(
        self, snapshot: ProductSnapshot, service: CustomerServiceState, operation_ready: bool, manual_confirmed: bool,
    ) -> None:
        caps = snapshot.rf_capabilities
        cap_values_valid = all(
            value.availability == Availability.VALID and value.value is not None
            for value in (
                caps.rx_frequency_min_mhz,
                caps.rx_frequency_max_mhz,
                caps.tx_frequency_min_mhz,
                caps.tx_frequency_max_mhz,
                caps.polarization_mask,
                caps.independent_polarization,
            )
        )
        independent_polarization_supported = (
            caps.independent_polarization.availability == Availability.VALID
            and bool(caps.independent_polarization.value)
        )
        if cap_values_valid:
            self._set_frequency_ranges(snapshot, service.rf_step_mhz)
            self._set_polarization_mask(int(caps.polarization_mask.value))
        if not independent_polarization_supported:
            self._range_hint.setText(self._rf_control_unavailable_reason(caps))
        can_edit_rf = (
            operation_ready and service.rf_control_ready and cap_values_valid
            and (manual_confirmed or service.rf_controls_ready)
        )
        for widget in (self._rx_freq, self._tx_freq, self._rx_polar, self._tx_polar, self._apply_rf_btn):
            widget.setEnabled(can_edit_rf)

        self._refresh_rf_readback(snapshot)
        if not self._rf_dirty and self._controller.pending is None:
            self._load_rf_inputs(snapshot)

    def activate_view(self) -> None:
        """Render the latest Store snapshot when the page becomes visible."""

        if self._view_active:
            return
        self._view_active = True
        self.refresh()

    def deactivate_view(self) -> None:
        """Stop high-frequency Store-driven presentation while hidden."""

        self._view_active = False
        self._readback_expiry.stop()

    @staticmethod
    def _rf_control_unavailable_reason(caps) -> str:
        independent = caps.independent_polarization
        if independent.availability == Availability.VALID and not independent.value:
            return tr("RF control unavailable: device does not support independent RX/TX polarization")
        if independent.availability != Availability.VALID:
            return tr("RF control unavailable: independent RX/TX polarization capability is unavailable")
        return tr("RF control unavailable: waiting for valid device capabilities")

    def _set_frequency_ranges(self, snapshot: ProductSnapshot, step_mhz: Optional[int]) -> None:
        caps = snapshot.rf_capabilities
        rx_min = float(caps.rx_frequency_min_mhz.value)
        rx_max = float(caps.rx_frequency_max_mhz.value)
        tx_min = float(caps.tx_frequency_min_mhz.value)
        tx_max = float(caps.tx_frequency_max_mhz.value)
        with QSignalBlocker(self._rx_freq), QSignalBlocker(self._tx_freq):
            self._rx_freq.setRange(rx_min, rx_max)
            self._tx_freq.setRange(tx_min, tx_max)
        hint = tr(
            "Allowed ranges: RX {rx_min:.0f}-{rx_max:.0f} MHz; TX {tx_min:.0f}-{tx_max:.0f} MHz",
            rx_min=rx_min, rx_max=rx_max, tx_min=tx_min, tx_max=tx_max,
        )
        if step_mhz is not None:
            hint += " · " + tr("Minimum step {step} MHz", step=step_mhz)
        self._range_hint.setText(hint)

    def _set_polarization_mask(self, mask: int) -> None:
        for combo in (self._rx_polar, self._tx_polar):
            first_supported = -1
            with QSignalBlocker(combo):
                for index in range(combo.count()):
                    value = int(combo.itemData(index))
                    supported = bool(mask & (1 << value))
                    item = combo.model().item(index)
                    if item is not None:
                        item.setEnabled(supported)
                    if supported and first_supported < 0:
                        first_supported = index
                current = int(combo.currentData()) if combo.currentData() is not None else -1
                if not (mask & (1 << current)) and first_supported >= 0:
                    combo.setCurrentIndex(first_supported)

    def _load_rf_inputs(self, snapshot: ProductSnapshot) -> None:
        op = snapshot.operation
        with QSignalBlocker(self._rx_freq):
            with QSignalBlocker(self._tx_freq):
                with QSignalBlocker(self._rx_polar):
                    with QSignalBlocker(self._tx_polar):
                        if op.rx_frequency_mhz.value is not None:
                            self._rx_freq.setValue(float(op.rx_frequency_mhz.value))
                        if op.tx_frequency_mhz.value is not None:
                            self._tx_freq.setValue(float(op.tx_frequency_mhz.value))
                        if op.rx_polarization.value is not None:
                            index = self._rx_polar.findData(int(op.rx_polarization.value))
                            if index >= 0:
                                self._rx_polar.setCurrentIndex(index)
                        if op.tx_polarization.value is not None:
                            index = self._tx_polar.findData(int(op.tx_polarization.value))
                            if index >= 0:
                                self._tx_polar.setCurrentIndex(index)

    def _refresh_rf_readback(self, snapshot: ProductSnapshot) -> None:
        op = snapshot.operation
        if op.rx_frequency_mhz.value is None or op.tx_frequency_mhz.value is None:
            self._rf_readback.setText(tr("Device readback unavailable"))
            return
        rx_pol = self._polarization_text(op.rx_polarization.value)
        tx_pol = self._polarization_text(op.tx_polarization.value)
        self._rf_readback.setText(
            tr(
                "Readback RX {rx:.3f} MHz {rx_pol}; TX {tx:.3f} MHz {tx_pol}",
                rx=float(op.rx_frequency_mhz.value),
                rx_pol=rx_pol,
                tx=float(op.tx_frequency_mhz.value),
                tx_pol=tx_pol,
            )
        )

    @staticmethod
    def _polarization_text(value: Any) -> str:
        return {
            0: tr("Vertical"),
            1: tr("Horizontal"),
            2: tr("Left circular"),
            3: tr("Right circular"),
        }.get(value, "—")

    def _request_mode(self, target: ControlMode) -> None:
        if (
            self._controller.pending is not None
            or target == self._last_snapshot.operation.control_mode.value
        ):
            self.refresh()
            return
        self._controller.request_control_mode(target)

    @Slot(int)
    def _on_beam_role_changed(self, _index: int) -> None:
        self.refresh()

    @Slot()
    def _request_beam(self) -> None:
        if self._beam_apply.isEnabled():
            self._controller.request_manual_beam(
                int(self._beam_role.currentData()), self._beam_theta.value(), self._beam_phi.value(),
            )

    @Slot()
    def _request_rf(self) -> None:
        if self._controller.pending is not None:
            return
        if not self._commit_numeric_inputs(self._rx_freq, self._tx_freq):
            return
        self._controller.request_rf(
            self._rx_freq.value(),
            self._tx_freq.value(),
            int(self._rx_polar.currentData()),
            int(self._tx_polar.currentData()),
        )

    def _on_control_status(
        self,
        status: ProductControlStatus,
        values: dict[str, Any],
    ) -> None:
        messages = {
            ProductControlStatus.IDLE: tr_source("No pending operation"),
            ProductControlStatus.SEND_FAILED: tr_source("Command could not be sent"),
            ProductControlStatus.WAITING_RESPONSE: tr_source("Waiting for device response (request {request_id})"),
            ProductControlStatus.WAITING_READBACK: tr_source("Command accepted; waiting for applied-value readback"),
            ProductControlStatus.APPLIED: tr_source("Applied values confirmed by device"),
            ProductControlStatus.INVALID_REQUEST: tr_source("Invalid request"),
            ProductControlStatus.OUT_OF_RANGE: tr_source("Value outside the device range"),
            ProductControlStatus.STATE_NOT_ALLOWED: tr_source("Operation is not allowed in the current mode"),
            ProductControlStatus.NOT_SUPPORTED: tr_source("Operation is not supported by this firmware"),
            ProductControlStatus.BUSY: tr_source("Device is busy"),
            ProductControlStatus.INTERNAL_ERROR: tr_source("Device internal error"),
            ProductControlStatus.RESPONSE_TIMEOUT: tr_source("Device response timed out"),
            ProductControlStatus.READBACK_TIMEOUT: tr_source("Applied-value readback timed out"),
            ProductControlStatus.SESSION_CHANGED: tr_source("Operation cancelled because the device session changed"),
        }
        source = messages[status]
        if "rf_step_mhz" in values:
            detail = tr("Use {step} MHz increments for RX and TX frequencies", step=values["rf_step_mhz"])
        elif values.get("pa_written"):
            detail = tr("PA command written to array, waiting for PA_EN")
        elif "pa_enabled" in values:
            detail = tr("Array reports PA on") if values["pa_enabled"] else tr("Array reports PA off")
        elif status == ProductControlStatus.APPLIED and values.get("command_sent"):
            detail = tr("Command written to array")
        else:
            detail = tr(source, **values)
        self._transaction_state.setText(detail)
        if status == ProductControlStatus.APPLIED:
            if values.get("operation") == ServiceControlOp.APPLY_RF:
                self._rf_dirty = False
            elif values.get("operation") == ServiceControlOp.APPLY_MANUAL_GEO:
                self._manual_geo_dirty = False
        ok = status == ProductControlStatus.APPLIED
        pending = status in {
            ProductControlStatus.WAITING_RESPONSE,
            ProductControlStatus.WAITING_READBACK,
        }
        set_semantic_property(
            self._transaction_state,
            "result",
            "" if pending else ("ok" if ok else "error"),
        )
        if not pending:
            self.status_message.emit(detail, 3500)
        self.refresh()

    def set_theme(self, theme: str, _scale: str = "small") -> None:
        self._theme = theme
        pal = S.palette(theme)
        self.setStyleSheet(
            f"CustomerRfControlView {{ background: {pal['bg']}; color: {pal['text']}; }}"
            "#customerRfSettings { background: transparent; }"
            f"#customerPageTitle {{ color: {pal['text']}; font-size: 20px; font-weight: 650; }}"
            f"#customerRangeHint {{ color: {pal['text_2']}; }}"
            f"#customerControlBand {{ background: {pal['panel']}; border-top: 1px solid {pal['border']}; "
            f"border-bottom: 1px solid {pal['border']}; }}"
            f"#customerControlTitle {{ color: {pal['text']}; font-weight: 600; }}"
            f"#customerReadback {{ color: {pal['text_2']}; }}"
            f"#customerReadback[stale='true'] {{ color: {pal['text_muted']}; }}"
            f"#customerServiceState {{ color: {pal['text_muted']}; padding: 5px 8px; }}"
            f"#customerServiceState[online='true'] {{ color: {pal['ok']}; }}"
            f"#customerSegment:checked {{ color: {pal['selected_text']}; border-color: {pal['selected_border']}; "
            f"background: {pal['selected_bg']}; }}"
            f"#customerArraySwitch {{ background-color: {pal['card_2']}; color: {pal['text_2']}; "
            f"border: 1px solid {pal['border_2']}; border-radius: 14px; "
            "text-align: left; padding: 0 5px; font-size: 16px; }"
            f"#customerArraySwitch:checked {{ background-color: {pal['accent']}; color: {pal['accent_ink']}; "
            f"border-color: {pal['accent']}; text-align: right; }}"
            f"#customerArraySwitch:disabled {{ border-color: {pal['border']}; }}"
            f"#customerArraySwitch:checked:disabled {{ background-color: {pal['selected_bg']}; "
            f"color: {pal['selected_text']}; }}"
            f"#customerArraySwitch:focus {{ border: 2px solid {pal['focus']}; }}"
            f"#customerTransactionState {{ color: {pal['text_2']}; padding: 7px 0; }}"
            f"#customerTransactionState[result='ok'] {{ color: {pal['ok']}; }}"
            f"#customerTransactionState[result='error'] {{ color: {pal['err']}; }}"
        )

    def retranslate_ui(self) -> None:
        self._title.setText(tr("RF control"))
        self._parameter_title.setText(tr("Pointing parameters"))
        self._array_title.setText(tr("Array switches"))
        self._mode_title.setText(tr("Beam pointing"))
        self._auto_btn.setText(tr("Automatic mode"))
        self._manual_btn.setText(tr("Manual mode"))
        self._array_roles[0].setText(tr("RX array"))
        self._array_roles[1].setText(tr("TX array"))
        for switch, label in zip(self._array_switches, self._array_roles):
            switch.setAccessibleName(label.text())
        self._beam_array_label.setText(tr("Array"))
        self._theta_label.setText(tr("Off-axis angle"))
        self._phi_label.setText(tr("Azimuth"))
        self._beam_role.setItemText(0, tr("RX array"))
        self._beam_role.setItemText(1, tr("TX array"))
        self._beam_apply.setText(tr("Apply beam pointing"))
        self._rx_freq_label.setText(tr("RX frequency"))
        self._tx_freq_label.setText(tr("TX frequency"))
        self._rx_pol_label.setText(tr("RX polarization"))
        self._tx_pol_label.setText(tr("TX polarization"))
        self._apply_rf_btn.setText(tr("Apply RF settings"))
        for combo in (self._rx_polar, self._tx_polar):
            current = combo.currentData()
            for index, source in enumerate(("Vertical", "Horizontal", "Left circular", "Right circular")):
                combo.setItemText(index, tr(source))
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)
        self._retranslate_manual_geo()
        self.refresh()
