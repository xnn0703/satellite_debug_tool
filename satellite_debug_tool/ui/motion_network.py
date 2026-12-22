"""运维版按需准备工位网络。所有入口共享一次在途操作。"""

from __future__ import annotations

from ipaddress import IPv4Address
from pathlib import Path
import sys
import tempfile
from typing import Callable

from PySide6.QtCore import QObject, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QLabel, QMessageBox,
    QPushButton, QVBoxLayout, QWidget,
)

from satellite_debug_tool.core.config import Settings, SettingsSaveError
from satellite_debug_tool.core.production.fixture_profile import WorkstationFixtureProfile
from satellite_debug_tool.core.production.fixture_runtime import FixtureRuntime
from satellite_debug_tool.core.production.motion_network import (
    CONTROLLER, LOCAL, MASKED_MAC, NetworkAdapter, Request, Result, Snapshot, apply, decide,
)
from satellite_debug_tool.i18n import tr


def describe(result: Result) -> str:
    messages = {
        "ready": tr("Local network ready"),
        "offline": tr("Connect the platform Ethernet cable, then check again."),
        "reserved": tr("The platform address is configured but inactive. Check the Ethernet service."),
        "select": tr("Select the wired adapter in Settings > Motion platform network."),
        "identity": tr("Cannot uniquely identify this adapter. Check its network service configuration."),
        "conflict": tr("Check the platform address, subnet mask and adapter selection."),
        "route": tr("Check competing routes or addresses on the platform subnet."),
        "manual": tr("Configure the platform address manually or enable automatic configuration."),
        "dhcp": tr("Windows automatic configuration requires a verified static IPv4 interface."),
        "add": tr("Platform address available to add"),
        "cancelled": tr("Authorization cancelled. Use Save and recheck to try again."),
        "error": tr("Network check failed"),
        "verify": tr("Check the actual adapter settings. Network verification failed."),
        "reverted": tr("Verification failed. The new address was removed."),
    }
    name = f" · {result.card.name}" if result.card else ""
    detail = f" · {result.detail}" if result.detail else ""
    return f"{LOCAL}{name} · {messages[result.state]}{detail}"


class _Completion(QObject):
    done = Signal(object)


class MotionNetwork(QObject):
    finished = Signal()
    status = Signal(str, int)

    def __init__(self, runtime: FixtureRuntime, settings: Settings, adapter: NetworkAdapter) -> None:
        super().__init__(runtime)
        self.runtime = runtime
        self.settings = settings
        self.adapter = adapter
        self.result: Result | None = None
        self.busy = False
        self._pause: Result | None = None
        self._inspection: Result | None = None
        self._closed = False
        self._permit: Path | None = None
        self._request: Request | None = None
        self._completion = _Completion()
        self._completion.done.connect(self._receive)

    def preferences(self) -> Request:
        return Request(
            tuple(IPv4Address(item["ip"]) for item in self.settings.get("customer.devices", [])),
            str(self.settings.get("motion_network.adapter", "")),
            self.settings.get("motion_network.automatic", True) is True,
        )

    def _can_write(self) -> bool:
        return (self._request == self.preferences() and not self.runtime.motion_owner
                and not self.settings.read_only_recovery and not self.settings.device_configuration_blocked
                and not self._closed and self._pause is None)

    def _submit(self, operation: Callable[[], Result]) -> None:
        completion = self._completion

        def run() -> None:
            try:
                result = operation()
            except Exception as exc:
                # 后台任务边界。把系统错误交回 GUI，释放正在等待的全部入口。
                result = Result("error", Snapshot((), ()), detail=str(exc))
            completion.done.emit(result)

        QThreadPool.globalInstance().start(run)

    def check(self, *, inspect_only: bool = False, retry: bool = False) -> None:
        if self.busy or self._closed:
            return
        if retry:
            self._pause = None
        request = self.preferences()
        self.busy = True
        self._request = None if inspect_only else request
        adapter = self.adapter
        self._submit(lambda: decide(adapter.read(), request))

    @Slot(object)
    def _receive(self, result: Result) -> None:
        if result.state == "add" and self._can_write():
            card = result.card
            if sys.platform == "win32" and QMessageBox.question(
                None, tr("Motion platform network"),
                tr("Add {address} to Ethernet {name} ({current})?",
                   address=str(LOCAL), name=card.name, current=", ".join(map(str, card.addresses))),
            ) != QMessageBox.StandardButton.Yes:
                result = Result("cancelled", result.snapshot, card)
            elif self._can_write():
                try:
                    with tempfile.NamedTemporaryFile(prefix="motion-net-", delete=False) as file:
                        self._permit = Path(file.name)
                except OSError as exc:
                    result = Result("error", result.snapshot, card, str(exc))
                else:
                    adapter, request, permit = self.adapter, self._request, self._permit
                    self._submit(lambda: apply(adapter, result, request, permit))
                    return
        self._revoke()
        if result.state in ("cancelled", "error", "verify", "reverted"):
            self._pause = result
        if result.state == "add" and self._pause is not None:
            result = Result(self._pause.state, result.snapshot, result.card, self._pause.detail)
        self.result = result
        self.busy = False
        if not self._closed and result.state not in ("offline", "ready", "add"):
            self.status.emit(describe(result), 10000)
        self.finished.emit()

    def _revoke(self) -> None:
        if self._permit:
            self._permit.unlink(missing_ok=True)
            self._permit = None

    def cancel_pending(self) -> None:
        self._request = None
        self._revoke()

    @Slot()
    def close(self) -> None:
        self._closed = True
        self.cancel_pending()

    def _requires_check(self, profile: WorkstationFixtureProfile) -> bool:
        if (profile.local_ipv4, profile.controller_ipv4) != (str(LOCAL.ip), str(CONTROLLER)):
            self.cancel_pending()
            return False
        if self._closed or self.runtime.motion_owner:
            raise RuntimeError(tr("Motion platform network is busy."))
        return True

    def inspect_for_action(self, resume: Callable[[], None]) -> None:
        """后台只读检查。仅本次回调可消费检查结果，动作仍需重新核对会话。"""
        if self.busy or self._closed or self._inspection is not None:
            raise ValueError("motion_network_busy")

        def checked() -> None:
            self.finished.disconnect(checked)
            if self._closed:
                return
            self._inspection = self.result
            try:
                resume()
            finally:
                self._inspection = None

        self.finished.connect(checked)
        self.check(inspect_only=True)

    def require_ready(self, profile: WorkstationFixtureProfile) -> None:
        """在动作实际准入点复核同一轮网卡快照和当前配置。"""
        if not self._requires_check(profile):
            return
        result = self._inspection
        if self.busy or result is None:
            raise RuntimeError("motion_network_check_required")
        if result.ready:
            result = decide(result.snapshot, self.preferences())
        if not result.ready:
            raise RuntimeError(f"motion_network_{result.state}")

    def require(self, parent: QWidget, profile: WorkstationFixtureProfile) -> None:
        """业务入口等待本轮回读，模态窗口保持事件分发和实时采集。"""
        if not self._requires_check(profile):
            return
        dialog = QDialog(parent)
        dialog.setWindowTitle(tr("Motion platform network"))
        QVBoxLayout(dialog).addWidget(QLabel(tr("Checking the platform Ethernet adapter…")))
        self.finished.connect(dialog.accept)
        self.check()
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if not accepted or self._closed or self._request != self.preferences():
            self.cancel_pending()
            raise RuntimeError(tr("Network check cancelled."))
        if self.result is None or not self.result.ready:
            raise RuntimeError(describe(self.result) if self.result else tr("Network check failed"))


class NetworkSettings(QDialog):
    def __init__(self, network: MotionNetwork, parent: QWidget) -> None:
        super().__init__(parent)
        self.network = network
        self.setWindowTitle(tr("Motion platform network"))
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)
        self.automatic = QCheckBox(tr("Automatically configure the motion platform network"))
        self.automatic.setChecked(network.preferences().automatic)
        self.cards = QComboBox()
        self.message = QLabel(tr("Checking the platform Ethernet adapter…"))
        self.message.setWordWrap(True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.retry = QPushButton(tr("Save and recheck"))
        self.retry.clicked.connect(self._save)
        self.retry.setEnabled(False)
        self.cards.setEnabled(False)
        self.automatic.setEnabled(False)
        layout.addWidget(self.automatic)
        layout.addWidget(QLabel(tr("Wired adapter")))
        layout.addWidget(self.cards)
        layout.addWidget(self.message)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.addButton(self.retry, QDialogButtonBox.ButtonRole.ActionRole)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        network.finished.connect(self._render)
        network.check(inspect_only=True)

    @Slot()
    def _render(self) -> None:
        result = self.network.result
        self.message.setText(describe(result))
        selected = self.network.preferences().selected
        if selected == MASKED_MAC:
            selected = result.card.identity if result.ready else ""
        self.cards.clear()
        self.cards.addItem(tr("Automatic selection"), "")
        for card in result.snapshot.adapters:
            if card.active_wired and result.snapshot.identifies(card):
                identity = "" if card.identity.startswith("macos:") else card.identity
                label = " · ".join(filter(None, (card.name, ", ".join(map(str, card.addresses)), identity)))
                self.cards.addItem(label, card.identity)
        if self.cards.findData(selected) < 0:
            self.cards.addItem(tr("Saved adapter is offline"), selected)
        self.cards.setCurrentIndex(self.cards.findData(selected))
        self.retry.setEnabled(True)
        self.cards.setEnabled(True)
        self.automatic.setEnabled(True)

    @Slot()
    def _save(self) -> None:
        if self.network.busy:
            return
        settings = self.network.settings
        previous = settings.get("motion_network", {})
        settings.set("motion_network", dict(automatic=self.automatic.isChecked(), adapter=self.cards.currentData()))
        try:
            settings.save()
        except SettingsSaveError as exc:
            settings.set("motion_network", previous)
            self.message.setText(str(exc))
            return
        self.retry.setEnabled(False)
        self.cards.setEnabled(False)
        self.automatic.setEnabled(False)
        self.message.setText(tr("Checking the platform Ethernet adapter…"))
        self.network.check(retry=True)
