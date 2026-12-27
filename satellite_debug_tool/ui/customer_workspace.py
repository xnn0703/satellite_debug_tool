"""Customer-facing product workspace sharing the engineering Live session."""

from __future__ import annotations

from typing import Callable, Optional
from satellite_debug_tool.edition import Edition, edition_of

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from satellite_debug_tool.core.session.modem_power_controller import (
    ModemPowerAction,
    ModemPowerStatus,
)
from satellite_debug_tool.i18n import register_translatable, tr, tr_source
from satellite_debug_tool.ui import icons, styles as S
from satellite_debug_tool.ui.customer_overview_view import CustomerOverviewView
from satellite_debug_tool.ui.customer_maintenance_view import CustomerMaintenanceView
from satellite_debug_tool.ui.customer_playback_view import CustomerPlaybackView
from satellite_debug_tool.ui.customer_rf_control_view import CustomerRfControlView
from satellite_debug_tool.ui.customer_device_list import (
    CustomerDeviceList,
    CustomerDeviceSnapshot,
    Endpoint,
    coerce_endpoint,
    format_endpoint,
)
from satellite_debug_tool.ui.customer_endpoint_pages import (
    CustomerEndpointPageStack,
    CustomerPageBundleRegistry,
)
from satellite_debug_tool.ui.lazy_view_host import LazyViewHost
from satellite_debug_tool.ui.view_lifecycle import activate_view, deactivate_view


class _ViewportFitScrollArea(QScrollArea):
    """Fill the viewport when the page can fit; scroll only below its minimum."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._fit_pending = False

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._fit_page_height()
        if not self._fit_pending:
            self._fit_pending = True
            QTimer.singleShot(0, self._finish_fit_page_height)

    def _finish_fit_page_height(self) -> None:
        self._fit_pending = False
        self._fit_page_height()

    def _fit_page_height(self) -> None:
        page = self.widget()
        if page is None:
            return
        page.setMinimumHeight(0)
        page.setMaximumHeight(16777215)
        viewport_height = self.viewport().height()
        minimum_height = page.minimumSizeHint().height()
        if viewport_height >= minimum_height:
            page.setFixedHeight(viewport_height)
        else:
            page.setMinimumHeight(minimum_height)
            page.resize(page.width(), minimum_height)


class _PendingCustomerPage(QWidget):
    def __init__(self, state_text: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._state_source = state_text
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.addStretch(1)
        self._state = QLabel(tr(state_text))
        self._state.setObjectName("customerPendingState")
        self._state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self._state)
        layout.addStretch(1)

    def retranslate_ui(self) -> None:
        self._state.setText(tr(self._state_source))


class CustomerWorkspace(QWidget):
    """Stable navigation over endpoint-fixed Customer session bundles."""

    shell_shutdown_ready = Signal()
    status_message = Signal(str, int)
    endpoint_status_message = Signal(object, str, int)
    add_requested = Signal()
    edit_requested = Signal(object)
    delete_requested = Signal(object)

    _PAGE_DEFS = (
        ("overview", tr_source("Overview"), "grid"),
        ("rf", tr_source("RF control"), "sliders"),
        ("iperf", tr_source("Network test"), "activity"),
        ("playback", tr_source("Playback"), "history"),
        ("maintenance", tr_source("Maintenance"), "settings"),
    )

    def __init__(
        self,
        live_view,
        settings,
        device_view,
        parent: Optional[QWidget] = None,
        *,
        device_directory=None,
        page_bundle_factory=None,
        external_power_store=None,
        external_power_presenter=None,
        iperf_controller=None,
        iperf_store=None,
        fixture_runtime: Optional[FixtureRuntime] = None,
        tcp_shell_session_directory=None,
    ) -> None:
        super().__init__(parent)
        if (device_directory is None) != (page_bundle_factory is None):
            raise TypeError(
                "device_directory and page_bundle_factory must be injected together"
            )
        self._live = live_view
        self._settings = settings
        self._operations = edition_of(settings) is Edition.OPS
        if not self._operations:
            self._PAGE_DEFS = tuple((key, tr_source("Firmware update") if key == "maintenance" else label, icon) for key, label, icon in self._PAGE_DEFS if key != "iperf")
        self._device_provider = device_view if callable(device_view) else lambda: device_view
        self._device_directory = device_directory
        self._page_bundle_factory = page_bundle_factory
        self._external_power_store = external_power_store
        self._external_power_presenter = external_power_presenter
        self._iperf_controller = iperf_controller
        self._iperf_store = iperf_store
        self._fixture_runtime = fixture_runtime
        self._fixture_dialog: Optional[CustomerFixtureDialog] = None
        self._tcp_shell_session_directory = tcp_shell_session_directory
        self._tcp_shell_dialog: Optional[CustomerTcpShellDialog] = None
        self.manual_shell_blocked: Callable[[], bool] | None = None
        self._offline_orbit_dialog: Optional[QDialog] = None
        self._multi_device_enabled = device_directory is not None
        self._theme = "dark"
        self._scale = "small"
        self._page_ids: list[str] = []
        self._nav_buttons: list[QPushButton] = []
        self._page_views: list[QWidget] = []
        self._view_active = False
        self._shutdown_done = False
        self._shell_shutdown_pending = False
        self._weak_scan = None
        self._modem_controller = None
        self._modem_selection_revision = 0
        self._build_ui()
        if self._multi_device_enabled:
            registry = self._bundle_registry
            self.destroyed.connect(
                lambda _object=None, registry=registry: registry.shutdown_all()
            )
        register_translatable(self)

    @property
    def overview(self) -> Optional[QWidget]:
        if self._multi_device_enabled:
            self._overview = self._overview_pages.ensure_active_view()
        return self._overview

    @property
    def rf_control(self) -> Optional[QWidget]:
        if self._multi_device_enabled:
            self._rf_control = self._rf_pages.ensure_active_view()
            return self._rf_control
        return self._rf_host.ensure_view()

    @property
    def playback(self) -> CustomerPlaybackView:
        return self._playback_host.ensure_view()

    @property
    def iperf_test(self) -> QWidget:
        if self._multi_device_enabled:
            return self._iperf_pages.ensure_active_view() if self._iperf_pages is not None else None
        return self._iperf_host.ensure_view()

    @property
    def maintenance(self) -> Optional[QWidget]:
        if self._multi_device_enabled:
            self._maintenance = self._maintenance_pages.ensure_active_view()
            return self._maintenance
        return self._maintenance_host.ensure_view()

    @property
    def active_endpoint(self) -> Optional[Endpoint]:
        if not self._multi_device_enabled:
            return None
        return self._active_endpoint

    @property
    def device_list(self) -> Optional[CustomerDeviceList]:
        return self._device_list if self._multi_device_enabled else None

    def _create_rf_control(self) -> CustomerRfControlView:
        self._rf_control = CustomerRfControlView(self._live)
        return self._rf_control

    def _create_playback(self) -> CustomerPlaybackView:
        self._playback = CustomerPlaybackView(self._settings)
        return self._playback

    def _create_iperf(self) -> QWidget:
        if not self._operations:
            raise RuntimeError("this tool requires the operations edition")
        from satellite_debug_tool.ui.customer_iperf_view import CustomerIperfView
        if self._iperf_controller is None or self._iperf_store is None:
            self._iperf = _PendingCustomerPage("Network test is unavailable")
        else:
            self._iperf = CustomerIperfView(
                self._iperf_controller,
                self._iperf_store,
                self._external_power_store,
                self._settings,
            )
        return self._iperf

    def _create_maintenance(self) -> CustomerMaintenanceView:
        self._maintenance = CustomerMaintenanceView(
            self._live,
            self._device_provider(),
            self._settings,
        )
        return self._maintenance

    def _build_ui(self) -> None:
        if self._multi_device_enabled:
            self._build_multi_device_ui()
        else:
            self._build_legacy_ui()

    def _build_legacy_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._sidebar = QFrame()
        self._sidebar.setObjectName("customerSidebar")
        self._sidebar.setFixedWidth(158)
        side = QVBoxLayout(self._sidebar)
        side.setContentsMargins(9, 12, 9, 12)
        side.setSpacing(5)
        self._section_label = QLabel(tr("Product operation"))
        self._section_label.setObjectName("customerSidebarTitle")
        side.addWidget(self._section_label)

        self._stack = QStackedWidget()
        self._overview = CustomerOverviewView(
            self._live,
            self._settings,
            external_power_store=self._external_power_store,
            external_power_presenter=self._external_power_presenter,
            fixture_telemetry=None if self._fixture_runtime is None else self._fixture_runtime.telemetry,
        )
        self._rf_control: Optional[CustomerRfControlView] = None
        self._iperf: Optional[QWidget] = None
        self._playback: Optional[CustomerPlaybackView] = None
        self._maintenance: Optional[CustomerMaintenanceView] = None
        self._rf_host = LazyViewHost(self._create_rf_control)
        self._iperf_host = LazyViewHost(self._create_iperf)
        self._playback_host = LazyViewHost(self._create_playback)
        self._maintenance_host = LazyViewHost(self._create_maintenance)
        overview_scroll = _ViewportFitScrollArea()
        overview_scroll.setObjectName("customerOverviewScroll")
        overview_scroll.setWidgetResizable(True)
        overview_scroll.setFrameShape(QFrame.Shape.NoFrame)
        overview_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        overview_scroll.setWidget(self._overview)

        rf_scroll = QScrollArea()
        rf_scroll.setObjectName("customerRfScroll")
        rf_scroll.setWidgetResizable(True)
        rf_scroll.setFrameShape(QFrame.Shape.NoFrame)
        rf_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        rf_scroll.setWidget(self._rf_host)

        iperf_scroll = QScrollArea()
        iperf_scroll.setObjectName("customerIperfScroll")
        iperf_scroll.setWidgetResizable(True)
        iperf_scroll.setFrameShape(QFrame.Shape.NoFrame)
        iperf_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        iperf_scroll.setWidget(self._iperf_host)

        maintenance_scroll = QScrollArea()
        maintenance_scroll.setObjectName("customerMaintenanceScroll")
        maintenance_scroll.setWidgetResizable(True)
        maintenance_scroll.setFrameShape(QFrame.Shape.NoFrame)
        maintenance_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        maintenance_scroll.setWidget(self._maintenance_host)

        pages = (
            overview_scroll,
            rf_scroll,
            iperf_scroll,
            self._playback_host,
            maintenance_scroll,
        )
        self._page_views.extend(
            (
                self._overview,
                self._rf_host,
                self._iperf_host,
                self._playback_host,
                self._maintenance_host,
            )
        )
        if not self._operations:
            self._page_views = [view for i, view in enumerate(self._page_views) if i != 2]
        for index, ((page_id, label, icon_name), page) in enumerate(
            zip(self._PAGE_DEFS, tuple(pages[i] for i in (0, 1, 2, 3, 4) if self._operations or i != 2))
        ):
            button = QPushButton(tr(label))
            button.setObjectName("customerNavButton")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setProperty("iconName", icon_name)
            button.clicked.connect(lambda _checked, i=index: self.set_page(i))
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            side.addWidget(button)
            self._nav_buttons.append(button)
            self._page_ids.append(page_id)
            self._stack.addWidget(page)
        side.addStretch(1)
        self._add_modem_controls(side)
        self._add_fixture_button(side)
        self._add_tcp_shell_button(side)

        root.addWidget(self._sidebar)
        root.addWidget(self._stack, 1)
        self._overview.status_message.connect(self.status_message)
        self._rf_host.status_message.connect(self.status_message)
        self._iperf_host.status_message.connect(self.status_message)
        self._playback_host.status_message.connect(self.status_message)
        self._maintenance_host.status_message.connect(self.status_message)
        self.set_page(0)

    def _build_multi_device_ui(self) -> None:
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        self._sidebar = QFrame()
        self._sidebar.setObjectName("customerSidebar")
        self._sidebar.setFixedWidth(158)
        side = QVBoxLayout(self._sidebar)
        side.setContentsMargins(9, 12, 9, 12)
        side.setSpacing(5)

        self._snapshots: tuple[CustomerDeviceSnapshot, ...] = ()
        self._configured_endpoints: tuple[Endpoint, ...] = ()
        self._active_endpoint: Optional[Endpoint] = None
        self._device_list = CustomerDeviceList()
        self._device_list.endpoint_selected.connect(self._request_endpoint_selection)
        self._device_list.add_requested.connect(self.add_requested)
        self._device_list.edit_requested.connect(self.edit_requested)
        self._device_list.delete_requested.connect(self.delete_requested)
        side.addWidget(self._device_list)

        self._section_label = QLabel(tr("Product operation"))
        self._section_label.setObjectName("customerSidebarTitle")
        side.addWidget(self._section_label)

        self._bundle_registry = CustomerPageBundleRegistry(self._page_bundle_factory)
        self._overview_pages = CustomerEndpointPageStack(
            "overview", self._bundle_registry
        )
        self._rf_pages = CustomerEndpointPageStack("rf", self._bundle_registry)
        self._iperf_pages = CustomerEndpointPageStack("iperf", self._bundle_registry) if self._operations else None
        self._maintenance_pages = CustomerEndpointPageStack(
            "maintenance", self._bundle_registry
        )
        for page_stack in (
            self._overview_pages,
            self._rf_pages,
            self._iperf_pages,
            self._maintenance_pages,
        ):
            if page_stack is None:
                continue
            page_stack.status_message.connect(self._forward_endpoint_status)
            page_stack.view_created.connect(self._on_endpoint_view_created)
            page_stack.add_requested.connect(self.add_requested)

        self._overview: Optional[QWidget] = None
        self._rf_control: Optional[QWidget] = None
        self._iperf: Optional[QWidget] = None
        self._playback: Optional[CustomerPlaybackView] = None
        self._maintenance: Optional[QWidget] = None
        self._playback_host = LazyViewHost(self._create_playback)

        overview_scroll = _ViewportFitScrollArea()
        overview_scroll.setObjectName("customerOverviewScroll")
        overview_scroll.setWidgetResizable(True)
        overview_scroll.setFrameShape(QFrame.Shape.NoFrame)
        overview_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        overview_scroll.setWidget(self._overview_pages)

        rf_scroll = QScrollArea()
        rf_scroll.setObjectName("customerRfScroll")
        rf_scroll.setWidgetResizable(True)
        rf_scroll.setFrameShape(QFrame.Shape.NoFrame)
        rf_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        rf_scroll.setWidget(self._rf_pages)

        iperf_scroll = None
        if self._operations:
            iperf_scroll = QScrollArea()
            iperf_scroll.setObjectName("customerIperfScroll")
            iperf_scroll.setWidgetResizable(True)
            iperf_scroll.setFrameShape(QFrame.Shape.NoFrame)
            iperf_scroll.setHorizontalScrollBarPolicy(
                Qt.ScrollBarPolicy.ScrollBarAlwaysOff
            )
            iperf_scroll.setWidget(self._iperf_pages)

        maintenance_scroll = QScrollArea()
        maintenance_scroll.setObjectName("customerMaintenanceScroll")
        maintenance_scroll.setWidgetResizable(True)
        maintenance_scroll.setFrameShape(QFrame.Shape.NoFrame)
        maintenance_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        maintenance_scroll.setWidget(self._maintenance_pages)

        self._stack = QStackedWidget()
        pages = (
            overview_scroll,
            rf_scroll,
            iperf_scroll,
            self._playback_host,
            maintenance_scroll,
        )
        self._page_views.extend(
            (
                self._overview_pages,
                self._rf_pages,
                self._iperf_pages,
                self._playback_host,
                self._maintenance_pages,
            )
        )
        if not self._operations:
            self._page_views = [view for i, view in enumerate(self._page_views) if i != 2]
        for index, ((page_id, label, icon_name), page) in enumerate(
            zip(self._PAGE_DEFS, tuple(pages[i] for i in (0, 1, 2, 3, 4) if self._operations or i != 2))
        ):
            button = QPushButton(tr(label))
            button.setObjectName("customerNavButton")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setProperty("iconName", icon_name)
            button.clicked.connect(lambda _checked, i=index: self.set_page(i))
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            side.addWidget(button)
            self._nav_buttons.append(button)
            self._page_ids.append(page_id)
            self._stack.addWidget(page)
        side.addStretch(1)
        self._offline_orbit_button = QPushButton("Orbit/TLE")
        self._offline_orbit_button.clicked.connect(self._show_offline_orbit)
        side.addWidget(self._offline_orbit_button)
        self._add_modem_controls(side)
        self._add_fixture_button(side)
        self._add_tcp_shell_button(side)

        root.addWidget(self._sidebar)
        root.addWidget(self._stack, 1)
        self._playback_host.status_message.connect(self.status_message)
        self._connect_directory_signal("devices_changed", self._refresh_directory)
        self._connect_directory_signal(
            "active_endpoint_changed", self._on_active_endpoint_changed
        )
        self._connect_directory_signal("device_changed", self._refresh_directory)
        self._refresh_directory()
        self.set_page(0)

    def _show_offline_orbit(self) -> None:
        from satellite_debug_tool.core.data import OrbitStore
        from satellite_debug_tool.core.orbit_catalog import get_orbit_library
        from satellite_debug_tool.ui.orbit_widget import OrbitWidget

        dialog = self._offline_orbit_dialog
        if dialog is None:
            dialog = QDialog(self)
            dialog.setWindowTitle("Orbit/TLE")
            widget = OrbitWidget(
                OrbitStore(dialog), lambda _frame: False, lambda: 0, lambda: False, parent=dialog,
                library=get_orbit_library(edition_of(self._settings)),
            )
            widget.set_theme(self._theme, self._scale)
            QVBoxLayout(dialog).addWidget(widget)
            dialog.resize(1180, 760)
            self._offline_orbit_dialog = dialog
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _add_fixture_button(self, layout: QVBoxLayout) -> None:
        if not self._operations:
            self._fixture_button = None
            return
        self._fixture_button = QPushButton(tr("Motion platform..."))
        self._fixture_button.setObjectName("customerFixtureButton")
        self._fixture_button.setEnabled(self._fixture_runtime is not None)
        self._fixture_button.clicked.connect(self.open_fixture_dialog)
        layout.addWidget(self._fixture_button)

    def _add_modem_controls(self, layout: QVBoxLayout) -> None:
        self._modem_reset_button = QPushButton(tr("Restart modem"))
        self._modem_on_button = QPushButton(tr("Modem power on"))
        self._modem_off_button = QPushButton(tr("Modem power off"))
        self._modem_reset_button.clicked.connect(lambda: self._request_modem_action(ModemPowerAction.RESET))
        self._modem_on_button.clicked.connect(lambda: self._request_modem_action(ModemPowerAction.POWER_ON))
        self._modem_off_button.clicked.connect(lambda: self._request_modem_action(ModemPowerAction.POWER_OFF))
        self._modem_status_label = QLabel()
        self._modem_status_label.setWordWrap(True)
        self._modem_status_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self._modem_status_label)
        for button in (self._modem_reset_button, self._modem_on_button, self._modem_off_button):
            layout.addWidget(button)
        self._refresh_modem_controls()

    def _set_weak_scan(self, panel) -> None:
        if self._weak_scan is panel:
            return
        layout = self._sidebar.layout()
        if self._weak_scan is not None:
            self._weak_scan.deactivate_view()
            self._weak_scan.status_message.disconnect(self.status_message)
            layout.removeWidget(self._weak_scan)
        self._weak_scan = panel
        if panel is not None:
            layout.insertWidget(layout.indexOf(self._modem_status_label), panel)
            panel.status_message.connect(self.status_message)
            panel.set_theme(self._theme, self._scale)
            panel.retranslate_ui()
            panel.activate_view()

    def _bind_sidebar_controls(self) -> None:
        endpoint = self._active_endpoint
        self._set_weak_scan(self._bundle_registry.weak_scan(endpoint) if endpoint is not None else None)
        controller = self._bundle_registry.modem_controller(endpoint) if endpoint is not None else None
        if controller is not self._modem_controller:
            if self._modem_controller is not None:
                self._modem_controller.changed.disconnect(self._refresh_modem_controls)
            self._modem_controller = controller
            if controller is not None:
                controller.changed.connect(self._refresh_modem_controls)
        self._refresh_modem_controls()

    def _refresh_modem_controls(self) -> None:
        controller = self._modem_controller
        authorized = controller is not None and controller.authorized
        ready = controller is not None and authorized and controller.capture_scope() is not None
        for button in (self._modem_reset_button, self._modem_on_button, self._modem_off_button):
            button.setVisible(authorized)
            button.setEnabled(ready)
        self._modem_status_label.setVisible(authorized)
        if controller is None or not authorized:
            self._modem_status_label.clear()
            return
        messages = {
            ModemPowerStatus.READY: tr("Modem control ready."),
            ModemPowerStatus.BUSY: tr("The device is busy with another operation."),
            ModemPowerStatus.SENT: tr("Modem command sent. Waiting for a reply."),
            ModemPowerStatus.RESET_LOW: tr("Firmware reports PD6 low. Waiting for PD6 high."),
            ModemPowerStatus.RESET_COMPLETE: tr("Firmware reports the modem reset sequence is complete."),
            ModemPowerStatus.POWER_ON_CONFIRMED: tr("Firmware reports PD6 high."),
            ModemPowerStatus.POWER_OFF_CONFIRMED: tr("Firmware reports PD6 low."),
            ModemPowerStatus.REJECTED: tr("The device rejected the modem command."),
            ModemPowerStatus.DEVICE_ERROR: tr("The device reported a modem control failure."),
            ModemPowerStatus.SEND_FAILED: tr("Modem command could not be sent."),
            ModemPowerStatus.RESULT_UNKNOWN: tr("Modem command result could not be confirmed."),
        }
        self._modem_status_label.setText(messages[controller.status])

    def _request_modem_action(self, action: ModemPowerAction) -> None:
        controller = self._modem_controller
        if controller is None or self._shutdown_done:
            return
        scope = controller.capture_scope()
        endpoint = self._active_endpoint
        if scope is None or endpoint is None or scope.device.endpoint != endpoint:
            return
        if action is ModemPowerAction.POWER_ON:
            controller.request(action, scope)
            return

        revision = self._modem_selection_revision
        device = scope.device
        identity = device.product_serial_number or device.debug_serial_number or device.hardware_type
        target = f"{identity} · {format_endpoint(endpoint)}"
        message = (
            tr("Restart the modem on {target}?", target=target)
            if action is ModemPowerAction.RESET
            else tr("Cut modem power on {target}?", target=target)
        )
        dialog = QMessageBox(
            QMessageBox.Icon.Warning,
            tr("Modem power"),
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        answer = dialog.exec()
        dialog.deleteLater()
        if (
            answer == QMessageBox.StandardButton.Yes
            and revision == self._modem_selection_revision
            and self._active_endpoint == endpoint
            and self._modem_controller is controller
            and not self._shutdown_done
            and controller.capture_scope() == scope
        ):
            controller.request(action, scope)

    def open_fixture_dialog(self) -> None:
        if not self._operations:
            raise RuntimeError("this tool requires the operations edition")
        from satellite_debug_tool.ui.customer_fixture_dialog import CustomerFixtureDialog
        if self._fixture_runtime is None:
            return
        dialog = self._fixture_dialog
        if dialog is None:
            dialog = CustomerFixtureDialog(self._settings, self._fixture_runtime, self)
            dialog.finished.connect(lambda result, item=dialog: self._clear_fixture_dialog(item, result))
            self._fixture_dialog = dialog
        dialog.workspace.set_theme(self._theme, self._scale)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()

    def _clear_fixture_dialog(self, dialog, _result: int) -> None:
        if self._fixture_dialog is dialog:
            self._fixture_dialog = None

    def _add_tcp_shell_button(self, layout: QVBoxLayout) -> None:
        self._tcp_shell_button = QPushButton(tr("Shell..."))
        self._tcp_shell_button.setObjectName("customerTcpShellButton")
        self._tcp_shell_button.clicked.connect(self.open_tcp_shell_dialog)
        layout.addWidget(self._tcp_shell_button)

    def shell_uses_endpoint(self, endpoint: tuple[str, int]) -> bool:
        dialog = self._tcp_shell_dialog
        return dialog is not None and dialog.workspace.shell_endpoint == endpoint

    def shell_dialog_open(self) -> bool:
        return self._tcp_shell_dialog is not None

    def open_tcp_shell_dialog(self) -> CustomerTcpShellDialog | None:
        if self.manual_shell_blocked and self.manual_shell_blocked():
            self.status_message.emit(tr("Shell is unavailable during an MCP Shell session or firmware upgrade"), 5000)
            return None
        from satellite_debug_tool.ui.customer_tcp_shell_dialog import CustomerTcpShellDialog
        dialog = self._tcp_shell_dialog
        if dialog is None:
            dialog = CustomerTcpShellDialog(
                self._settings,
                device_directory=self._device_directory,
                session_directory=self._tcp_shell_session_directory,
                parent=self,
            )
            dialog.finished.connect(lambda result, item=dialog: self._clear_tcp_shell_dialog(item, result))
            dialog.close_failed.connect(lambda reason, item=dialog: self._shell_close_failed(item, reason))
            self._tcp_shell_dialog = dialog
        dialog.workspace.set_theme(self._theme, self._scale)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _shell_close_failed(self, dialog, reason: str) -> None:
        if self._tcp_shell_dialog is dialog:
            self._shell_shutdown_pending = False
            self.status_message.emit(tr("Shell shutdown failed: {reason}", reason=reason), 8000)

    def close_shell_for_shutdown(self) -> bool:
        dialog = self._tcp_shell_dialog
        if dialog is None:
            return True
        accepted = dialog.close()
        # 即使传输已停，弹窗也可能等待排队的 close 事件完成。
        if accepted or self._tcp_shell_dialog is None:
            self._shell_shutdown_pending = False
            return True
        self._shell_shutdown_pending = dialog.close_requested
        return False

    def _clear_tcp_shell_dialog(self, dialog, _result: int) -> None:
        if self._tcp_shell_dialog is not dialog:
            return
        self._tcp_shell_dialog = None
        if self._shell_shutdown_pending:
            self._shell_shutdown_pending = False
            self.shell_shutdown_ready.emit()

    def _connect_directory_signal(self, name: str, slot) -> None:
        signal = getattr(self._device_directory, name, None)
        if signal is not None and hasattr(signal, "connect"):
            signal.connect(slot)

    def _directory_devices(self) -> tuple[CustomerDeviceSnapshot, ...]:
        provider = getattr(self._device_directory, "devices", None)
        if not callable(provider):
            raise TypeError("customer device_directory must provide devices()")
        return tuple(CustomerDeviceSnapshot.from_entry(entry) for entry in provider())

    def _directory_active_endpoint(self) -> Optional[Endpoint]:
        provider = getattr(self._device_directory, "active_endpoint", None)
        if not callable(provider):
            raise TypeError("customer device_directory must provide active_endpoint()")
        endpoint = provider()
        return coerce_endpoint(endpoint) if endpoint is not None else None

    def _refresh_directory(self, *_args) -> None:
        if self._shutdown_done:
            return
        snapshots = self._directory_devices()
        endpoints = tuple(snapshot.endpoint for snapshot in snapshots)
        if len(set(endpoints)) != len(endpoints):
            raise ValueError("customer device_directory returned duplicate endpoints")
        old_endpoints = self._configured_endpoints
        self._snapshots = snapshots
        self._configured_endpoints = endpoints
        for page_stack in (
            self._overview_pages,
            self._rf_pages,
            self._iperf_pages,
            self._maintenance_pages,
        ):
            if page_stack is None:
                continue
            page_stack.set_endpoints(endpoints)
        for endpoint in old_endpoints:
            if endpoint not in endpoints:
                self._bundle_registry.discard(endpoint)
        active = self._directory_active_endpoint()
        if active not in endpoints:
            active = None
        self._apply_active_endpoint(active)

    def _on_active_endpoint_changed(self, endpoint=None) -> None:
        if self._shutdown_done:
            return
        if endpoint is None:
            endpoint = self._directory_active_endpoint()
        else:
            endpoint = coerce_endpoint(endpoint)
        if endpoint not in self._configured_endpoints:
            endpoint = None
        self._apply_active_endpoint(endpoint)

    def _apply_active_endpoint(self, endpoint: Optional[Endpoint]) -> None:
        if endpoint != self._active_endpoint:
            self._modem_selection_revision += 1
        self._active_endpoint = endpoint
        self._offline_orbit_button.setVisible(endpoint is None)
        self._device_list.set_devices(self._snapshots, endpoint)
        for page_stack in (
            self._overview_pages,
            self._rf_pages,
            self._iperf_pages,
            self._maintenance_pages,
        ):
            if page_stack is None:
                continue
            page_stack.set_active_endpoint(endpoint)
        self._overview = self._overview_pages.active_view
        self._rf_control = self._rf_pages.active_view
        self._iperf = self._iperf_pages.active_view if self._iperf_pages is not None else None
        self._maintenance = self._maintenance_pages.active_view
        if self._view_active:
            self._bind_sidebar_controls()

    def _request_endpoint_selection(self, endpoint: object) -> None:
        if self._shutdown_done:
            return
        endpoint = coerce_endpoint(endpoint)
        selector = getattr(self._device_directory, "select_endpoint", None)
        if not callable(selector):
            raise TypeError("customer device_directory must provide select_endpoint(endpoint)")
        selector(endpoint)

    def _on_endpoint_view_created(
        self,
        endpoint: object,
        page_id: str,
        view: QWidget,
    ) -> None:
        if endpoint != self._active_endpoint:
            return
        if page_id == "overview":
            self._overview = view
        elif page_id == "rf":
            self._rf_control = view
        elif page_id == "iperf":
            self._iperf = view
        elif page_id == "maintenance":
            self._maintenance = view
        if self._view_active:
            self._bind_sidebar_controls()

    def _forward_endpoint_status(
        self,
        endpoint: object,
        message: str,
        timeout: int,
    ) -> None:
        if self._shutdown_done:
            return
        endpoint = coerce_endpoint(endpoint)
        self.endpoint_status_message.emit(endpoint, message, timeout)
        snapshot = next(
            (item for item in self._snapshots if item.endpoint == endpoint),
            None,
        )
        endpoint_text = format_endpoint(endpoint)
        owner = ""
        if snapshot and not (snapshot.identity_pending or snapshot.identity_conflict):
            owner = snapshot.display_identity
        prefix = f"{owner} · {endpoint_text}" if owner else endpoint_text
        self.status_message.emit(f"{prefix}: {message}", timeout)

    def session_page(self, page_id: str, *, ensure: bool = False) -> Optional[QWidget]:
        """Return the selected endpoint's fixed page without changing selection."""

        if not self._multi_device_enabled:
            return None
        stacks = {
            "overview": self._overview_pages,
            "rf": self._rf_pages,
            "iperf": self._iperf_pages,
            "maintenance": self._maintenance_pages,
        }
        if page_id not in stacks:
            return None
        stack = stacks[page_id]
        return stack.ensure_active_view() if ensure else stack.active_view

    def set_page(self, page: int | str) -> None:
        if isinstance(page, str):
            try:
                index = self._page_ids.index(page)
            except ValueError:
                index = 0
        else:
            index = max(0, min(int(page), self._stack.count() - 1))
        previous = self._stack.currentIndex()
        if self._view_active and previous != index and 0 <= previous < len(self._page_views):
            deactivate_view(self._page_views[previous])
        self._stack.setCurrentIndex(index)
        if self._view_active and previous != index:
            activate_view(self._page_views[index])
        for button_index, button in enumerate(self._nav_buttons):
            button.setChecked(button_index == index)
        self._refresh_nav_icons()

    def activate_view(self) -> None:
        if self._view_active or self._shutdown_done:
            return
        self._view_active = True
        activate_view(self._page_views[self._stack.currentIndex()])
        if self._multi_device_enabled:
            self._bind_sidebar_controls()

    def deactivate_view(self) -> None:
        if not self._view_active:
            return
        self._view_active = False
        self._set_weak_scan(None)
        deactivate_view(self._page_views[self._stack.currentIndex()])

    def shutdown(self) -> bool:
        if self._shutdown_done:
            return True
        dialog = self._fixture_dialog
        if dialog is not None:
            if not dialog.workspace.confirm_shutdown():
                return False
            dialog.workspace.shutdown()
            dialog.close()
            self._fixture_dialog = None
        if not self.close_shell_for_shutdown():
            return False
        if not self._multi_device_enabled:
            self.deactivate_view()
            for host in (
                self._rf_host,
                self._iperf_host,
                self._playback_host,
                self._maintenance_host,
            ):
                host.shutdown()
            self._shutdown_done = True
            return True
        # Endpoint-bound bundles own their recorder and operation leases.  They
        # must release them before page hosts are dismantled.
        if not self._bundle_registry.shutdown_all():
            return False
        factory_shutdown = getattr(self._page_bundle_factory, "shutdown_all", None)
        if callable(factory_shutdown) and factory_shutdown() is False:
            return False
        self.deactivate_view()
        for page_stack in (
            self._overview_pages,
            self._rf_pages,
            self._iperf_pages,
            self._maintenance_pages,
        ):
            if page_stack is not None:
                page_stack.shutdown()
        self._playback_host.shutdown()
        self._shutdown_done = True
        return True

    def set_theme(self, theme: str, scale: str = "small") -> None:
        self._theme = theme
        self._scale = scale
        pal = S.palette(theme)
        self.setStyleSheet(
            f"CustomerWorkspace {{ background: {pal['bg']}; }}"
            f"#customerSidebar {{ background: {pal['panel']}; "
            f"border-right: 1px solid {pal['border']}; }}"
            f"#customerSidebarTitle {{ color: {pal['text_muted']}; font-weight: 600; "
            f"padding: 3px 7px 7px 7px; }}"
            f"#customerNavButton {{ background: transparent; border: 0; border-radius: 5px; "
            f"color: {pal['text_2']}; text-align: left; padding: 8px 9px; }}"
            f"#customerNavButton:hover {{ background: {pal['card_2']}; color: {pal['text']}; }}"
            f"#customerNavButton:checked {{ background: {pal['selected_bg']}; "
            f"color: {pal['selected_text']}; font-weight: 600; border-left: 2px solid {pal['selected_border']}; }}"
            f"#customerNavButton:focus {{ border: 1px solid {pal['focus']}; }}"
            f"#customerPendingState {{ color: {pal['text_muted']}; }}"
            f"#customerOverviewScroll {{ background: {pal['bg']}; }}"
            f"#customerMaintenanceScroll {{ background: {pal['bg']}; }}"
        )
        if self._weak_scan is not None:
            self._weak_scan.set_theme(theme, scale)
        if self._multi_device_enabled:
            self._device_list.set_theme(theme, scale)
            self._overview_pages.set_theme(theme, scale)
            self._rf_pages.set_theme(theme, scale)
            if self._iperf_pages is not None:
                self._iperf_pages.set_theme(theme, scale)
            self._playback_host.set_theme(theme, scale)
            self._maintenance_pages.set_theme(theme, scale)
        else:
            self._overview.set_theme(theme, scale)
            self._rf_host.set_theme(theme, scale)
            self._iperf_host.set_theme(theme, scale)
            self._playback_host.set_theme(theme, scale)
            self._maintenance_host.set_theme(theme, scale)
        if self._fixture_dialog is not None:
            self._fixture_dialog.workspace.set_theme(theme, scale)
        if self._tcp_shell_dialog is not None:
            self._tcp_shell_dialog.workspace.set_theme(theme, scale)
        self._refresh_nav_icons()

    def _refresh_nav_icons(self) -> None:
        pal = S.palette(self._theme)
        for button in self._nav_buttons:
            color = pal["selected_text"] if button.isChecked() else pal["text_2"]
            button.setIcon(
                icons.icon(str(button.property("iconName")), color=color, size=14)
            )

    def retranslate_ui(self) -> None:
        if self._weak_scan is not None:
            self._weak_scan.retranslate_ui()
        self._section_label.setText(tr("Product operation"))
        if self._operations:
            self._fixture_button.setText(tr("Motion platform..."))
        self._tcp_shell_button.setText(tr("Shell..."))
        self._modem_reset_button.setText(tr("Restart modem"))
        self._modem_on_button.setText(tr("Modem power on"))
        self._modem_off_button.setText(tr("Modem power off"))
        self._refresh_modem_controls()
        for button, (_page_id, label, _icon_name) in zip(
            self._nav_buttons, self._PAGE_DEFS
        ):
            button.setText(tr(label))
        if self._multi_device_enabled:
            self._device_list.retranslate_ui()
            self._overview_pages.retranslate_ui()
            self._rf_pages.retranslate_ui()
            if self._iperf_pages is not None:
                self._iperf_pages.retranslate_ui()
            self._playback_host.retranslate_ui()
            self._maintenance_pages.retranslate_ui()
        else:
            self._overview.retranslate_ui()
            self._rf_host.retranslate_ui()
            self._iperf_host.retranslate_ui()
            self._playback_host.retranslate_ui()
            self._maintenance_host.retranslate_ui()
