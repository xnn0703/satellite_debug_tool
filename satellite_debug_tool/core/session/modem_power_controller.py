"""Modem 供电操作绑定一个客户设备会话及其事务租约。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import secrets
import time

from PySide6.QtCore import QObject, QTimer, Qt, Signal, Slot

from satellite_debug_tool.core.customer.session_binding import CustomerEndpointSessionBinding
from satellite_debug_tool.core.protocol import (
    CommandResponse,
    MetaInfo,
    MODEM_POWER_CAPABILITY,
    ModemPowerAction,
    ModemPowerPhase,
    RespCode,
    ServiceHardwareIdentity,
    ServiceIdentity,
    build_modem_power,
    parse_modem_power_response,
)
from satellite_debug_tool.core.session.command_sender import SessionOperationClass
from satellite_debug_tool.core.session.device_session import DeviceSessionScope
from satellite_debug_tool.core.session.runtime import (
    CustomerAttachmentScope,
    IdentityAuthorizationScope,
    RuntimeOperationGateState,
)


_PRODUCTS = frozenset({"afd01b2", "afd01c", "afd01d"})


class ModemPowerStatus(str, Enum):
    OFFLINE = "offline"
    CAPABILITY_PENDING = "capability_pending"
    UNSUPPORTED = "unsupported"
    READY = "ready"
    BUSY = "busy"
    SENT = "sent"
    RESET_LOW = "reset_low"
    RESET_COMPLETE = "reset_complete"
    POWER_ON_CONFIRMED = "power_on_confirmed"
    POWER_OFF_CONFIRMED = "power_off_confirmed"
    REJECTED = "rejected"
    DEVICE_ERROR = "device_error"
    SEND_FAILED = "send_failed"
    RESULT_UNKNOWN = "result_unknown"


_COMPLETE_STATUS = {
    ModemPowerAction.RESET: ModemPowerStatus.RESET_COMPLETE,
    ModemPowerAction.POWER_ON: ModemPowerStatus.POWER_ON_CONFIRMED,
    ModemPowerAction.POWER_OFF: ModemPowerStatus.POWER_OFF_CONFIRMED,
}


@dataclass(frozen=True)
class ModemPowerScope:
    device: DeviceSessionScope
    identity: IdentityAuthorizationScope
    attachment: CustomerAttachmentScope


@dataclass(frozen=True)
class _Pending:
    scope: ModemPowerScope
    action: ModemPowerAction
    request_id: int
    deadline: float


class ModemPowerController(QObject):
    """发送一次操作，并消费本会话中与请求编号和动作匹配的 GPIO 回执。"""

    changed = Signal()

    def __init__(self, binding: CustomerEndpointSessionBinding, *, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._binding = binding
        self._runtime = binding.runtime
        self._gateway = binding.new_operation_gateway()
        self._owner = object()
        self._pending: _Pending | None = None
        self._result: tuple[ModemPowerScope, ModemPowerStatus] | None = None
        self._closed = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._on_timeout)

        self._runtime.records_received.connect(self._on_records)
        self._runtime.debug_profile_changed.connect(self._on_authority_changed)
        self._runtime.identity_authorization_changed.connect(self._on_authority_changed)
        self._runtime.lease_changed.connect(self._on_authority_changed)
        self._runtime.operation_gate.changed.connect(self._on_authority_changed)
        binding.device_connection_phase_changed.connect(self._on_authority_changed)

    @property
    def status(self) -> ModemPowerStatus:
        result = self._result
        if self._closed or not self._binding.device_online:
            if result is not None and result[1] is ModemPowerStatus.RESULT_UNKNOWN:
                return ModemPowerStatus.RESULT_UNKNOWN
            return ModemPowerStatus.OFFLINE
        device = self._binding.core.device_scope()
        capability = self._runtime.debug_capability(MODEM_POWER_CAPABILITY)
        if capability is False or (device.hardware_type and device.hardware_type not in _PRODUCTS):
            return ModemPowerStatus.UNSUPPORTED
        scope = self._authority()
        if scope is None:
            return ModemPowerStatus.CAPABILITY_PENDING
        if self._pending is None and not self._gateway.operation_available(self._owner):
            return ModemPowerStatus.BUSY
        return result[1] if result is not None and result[0] == scope else ModemPowerStatus.READY

    @property
    def authorized(self) -> bool:
        """当前会话已验证身份及 Modem 能力，供界面投影控件可见性。"""
        return self._authority() is not None

    def _authority(self) -> ModemPowerScope | None:
        binding = self._binding
        attachment = binding.attachment
        identity = self._runtime.identity_authorization_scope
        if (
            self._closed
            or not binding.device_online
            or attachment is None
            or identity is None
            or self._runtime.debug_capability(MODEM_POWER_CAPABILITY) is not True
            or not self._runtime.capability_identity_ready(attachment.capability)
        ):
            return None
        device = binding.core.device_scope()
        if (
            device.endpoint != binding.endpoint
            or device.hardware_type not in _PRODUCTS
            or device.product_identity not in {"", device.hardware_type}
            or not device.identity_facts_consistent
        ):
            return None
        return ModemPowerScope(device, identity, attachment.attachment_scope)

    def capture_scope(self) -> ModemPowerScope | None:
        if self._pending is None and self._gateway.operation_available(self._owner):
            return self._authority()
        return None

    def request(self, action: ModemPowerAction, scope: ModemPowerScope) -> bool:
        if not isinstance(action, ModemPowerAction) or not isinstance(scope, ModemPowerScope):
            return False
        if self.capture_scope() != scope:
            return False
        if not self._gateway.try_acquire_operation(self._owner, purpose="modem-power"):
            self._set_result(scope, ModemPowerStatus.BUSY)
            return False

        request_id = secrets.randbelow(0xFFFFFFFF) + 1
        timeout_ms = 10000 if action is ModemPowerAction.RESET else 3000
        pending = _Pending(scope, action, request_id, time.monotonic() + timeout_ms / 1000)
        self._pending = pending
        self._result = None
        if self._authority() != scope or not self._gateway.update_operation_context(
            self._owner,
            request_id=request_id,
            target_facts=(("action", action.name),),
        ):
            self._finish(ModemPowerStatus.SEND_FAILED)
            return False
        if self._pending is not pending:
            return False
        self._timer.start(timeout_ms)
        sent = self._gateway.send(build_modem_power(action, request_id), operation=SessionOperationClass.MUTATING)
        if not sent and self._pending is pending:
            self._finish(ModemPowerStatus.SEND_FAILED)
        elif self._pending is pending and self._result is None:
            self._set_result(scope, ModemPowerStatus.SENT)
        return sent

    @Slot(object, object)
    def _on_records(self, _datagram: object, records: tuple[object, ...]) -> None:
        pending = self._pending
        if pending is None:
            if any(isinstance(record, (MetaInfo, ServiceIdentity, ServiceHardwareIdentity)) for record in records):
                self.changed.emit()
            return
        if self._authority() != pending.scope or time.monotonic() >= pending.deadline:
            self._finish(ModemPowerStatus.RESULT_UNKNOWN)
            return
        for record in records:
            if not isinstance(record, CommandResponse):
                continue
            ack = parse_modem_power_response(record)
            if ack is None or (ack.request_id, ack.action) != (pending.request_id, pending.action):
                continue
            if ack.phase is ModemPowerPhase.LOW:
                self._set_result(pending.scope, ModemPowerStatus.RESET_LOW)
                continue
            if ack.phase is ModemPowerPhase.DONE:
                result = _COMPLETE_STATUS[ack.action]
            elif ack.phase is ModemPowerPhase.FAILED:
                result = ModemPowerStatus.DEVICE_ERROR
            elif ack.code is RespCode.BUSY:
                result = ModemPowerStatus.BUSY
            else:
                result = ModemPowerStatus.REJECTED
            self._finish(result)
            break

    @Slot()
    def _on_authority_changed(self) -> None:
        pending = self._pending
        gate = self._runtime.operation_gate
        if pending is not None and (
            self._authority() != pending.scope
            or gate.state is not RuntimeOperationGateState.MUTATING
            or gate.owner is not self._owner
        ):
            self._finish(ModemPowerStatus.RESULT_UNKNOWN)
        else:
            self.changed.emit()

    @Slot()
    def _on_timeout(self) -> None:
        if self._pending is not None:
            self._finish(ModemPowerStatus.RESULT_UNKNOWN)

    def _finish(self, result: ModemPowerStatus) -> None:
        pending, self._pending = self._pending, None
        self._timer.stop()
        self._result = (pending.scope, result) if pending is not None else None
        if pending is not None:
            self._gateway.release_operation(self._owner)
        self.changed.emit()

    def _set_result(self, scope: ModemPowerScope, result: ModemPowerStatus) -> None:
        scoped_result = (scope, result)
        if scoped_result != self._result:
            self._result = scoped_result
            self.changed.emit()

    def shutdown(self) -> None:
        self._closed = True
        self._finish(ModemPowerStatus.OFFLINE)


__all__ = ["ModemPowerAction", "ModemPowerController", "ModemPowerScope", "ModemPowerStatus"]
