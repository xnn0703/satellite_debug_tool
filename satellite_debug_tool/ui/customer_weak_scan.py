"""左侧栏弱信号辅助搜星。一个固定设备会话对应一套控件和请求。"""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, Signal, Slot
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from satellite_debug_tool.core.session import ProductControlController, ProductControlStatus, SessionOperationGateway
from satellite_debug_tool.i18n import tr
from satellite_debug_tool.ui import styles as S
from satellite_debug_tool.ui.customer_switch import configure_switch, switch_style


class WeakScanControl(QFrame):
    status_message = Signal(str, int)

    def __init__(self, live, *, operation_gateway: SessionOperationGateway | None = None) -> None:
        super().__init__()
        self._live = live
        self._store = live.product_store()
        core = live.session_core()
        self.controller = ProductControlController(core, parent=self, operation_gateway=operation_gateway)
        self._scan_result = ProductControlStatus.IDLE
        self._scan_result_epoch = None
        self._active = False
        self.hide()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 4, 2, 6)
        layout.setSpacing(4)
        self.title = QLabel()
        self.title.setWordWrap(True)
        layout.addWidget(self.title)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.button = QPushButton()
        configure_switch(self.button)
        self.button.clicked.connect(self._request_scan)
        self.title.setBuddy(self.button)
        row.addWidget(self.button)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        self.detail.setMinimumWidth(0)
        row.addWidget(self.detail, 1)
        layout.addLayout(row)
        self.controller.status_changed.connect(self._on_scan_status)
        self._store.updated.connect(self.refresh)
        core.operation_availability_changed.connect(self.refresh)
        core.device_transaction_changed.connect(self.refresh)
        live.connection_state_changed.connect(self.refresh)
        phase = getattr(live, "device_connection_phase_changed", None)
        if phase is not None:
            phase.connect(self.refresh)
        self.retranslate_ui()

    def set_theme(self, theme: str, _scale: str = "small") -> None:
        pal = S.palette(theme)
        self.setStyleSheet(switch_style(pal))
        self.detail.setStyleSheet(f"color: {pal['text_2']};")

    def retranslate_ui(self) -> None:
        self.title.setText(tr("Weak signal search assistance"))
        self.button.setAccessibleName(self.title.text())
        self.refresh()

    def activate_view(self) -> None:
        self._active = True
        self.refresh()

    def deactivate_view(self) -> None:
        self._active = False
        self.button.setDown(False)
        self.button.setEnabled(False)
        self.hide()

    @Slot()
    def refresh(self) -> None:
        controller = self.controller
        if not self._active:
            return
        if self._scan_result_epoch != self._store.telemetry_epoch:
            self._scan_result = ProductControlStatus.IDLE
        service = self._live.customer_service_state()
        self.setVisible(service.weak_scan_supported)
        checker = getattr(self._live, "is_device_online", self._live.is_connected)
        online = service.weak_scan_supported and checker() and service.customer_service_ready
        record = self._store.weak_scan_record if online else None
        pending = controller.pending
        self.button.setEnabled(bool(
            record and not record.floor_ms and not pending and controller.transaction_available
        ))
        if pending is None:
            with QSignalBlocker(self.button):
                self.button.setText("●" if record else "")
                self.button.setChecked(bool(record and record.enabled))
        summary = ""
        if pending:
            detail = tr("Turning on…") if pending.expected else tr("Turning off…")
        elif not online:
            summary = tr("Waiting for device")
            detail = tr("Waiting for device service")
        elif record is None:
            expired = self._store.weak_scan_telemetry_cursor.timestamp_ms is not None
            summary = tr("Expired") if expired else tr("Unknown")
            detail = tr("Search readback expired") if expired else tr("Search setting unknown")
        elif record.floor_ms:
            summary = tr("Fixed period")
            detail = tr("Fixed scan period active. Run track scan auto first.")
        elif not controller.transaction_available:
            summary = tr("Device is busy")
            detail = tr("Device operation in progress")
        elif self._scan_result == ProductControlStatus.RESPONSE_TIMEOUT:
            summary = tr("Timeout")
            detail = tr("Search request timed out")
        elif self._scan_result == ProductControlStatus.READBACK_TIMEOUT:
            summary = tr("Timeout")
            detail = tr("Search readback timed out")
        elif self._scan_result == ProductControlStatus.SEND_FAILED:
            summary = tr("Send failed")
            detail = tr("Search request could not be sent")
        elif self._scan_result not in (ProductControlStatus.IDLE, ProductControlStatus.APPLIED,
                                       ProductControlStatus.SESSION_CHANGED):
            summary = tr("Rejected")
            detail = tr("Search request rejected ({reason})", reason=self._scan_result.value)
        elif record.enabled and record.effective_ms > record.default_ms:
            summary = tr("{ms} ms/point", ms=record.effective_ms)
            detail = tr("Slow search · {ms} ms per point · 5 s maximum", ms=record.effective_ms)
        elif record.enabled:
            summary = tr("Enabled")
            detail = tr("Enabled · Default {ms} ms per point · Resets on restart", ms=record.default_ms)
        else:
            summary = tr("Disabled")
            detail = tr("Double the interval after each empty sweep, up to 5 s per point.")
        if online and record is None and self._scan_result in (
            ProductControlStatus.RESPONSE_TIMEOUT, ProductControlStatus.READBACK_TIMEOUT,
        ):
            summary = tr("Timeout")
            detail += " · " + tr("Search setting change unconfirmed")
        self.detail.setText(summary or detail)
        self.setToolTip(detail)
        self.button.setAccessibleDescription(detail)

    @Slot(bool)
    def _request_scan(self, enabled: bool) -> None:
        # 点击仅提交意图，开关位置以同一设备的回读为准。
        self.refresh()
        if self._active and self.button.isEnabled():
            self.controller.request_weak_scan(enabled)

    @Slot(object, object)
    def _on_scan_status(self, status: ProductControlStatus, _values: dict) -> None:
        self._scan_result = status
        self._scan_result_epoch = self._store.telemetry_epoch
        if not self._active:
            return
        self.refresh()
        if status in (ProductControlStatus.RESPONSE_TIMEOUT, ProductControlStatus.READBACK_TIMEOUT,
                      ProductControlStatus.SESSION_CHANGED):
            self.status_message.emit(tr("Search setting change unconfirmed"), 5000)
        elif status not in (ProductControlStatus.WAITING_RESPONSE, ProductControlStatus.WAITING_READBACK,
                            ProductControlStatus.APPLIED):
            self.status_message.emit(tr("Search setting request failed"), 5000)
