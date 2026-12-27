"""运维版单个 Agent Shell 会话。Qt 线程接收事件，链路读写归既有 worker。"""
from __future__ import annotations

import codecs
from pathlib import Path
import re
import time
from typing import Callable
import uuid

from PySide6.QtCore import QObject, QTimer, Slot

from satellite_debug_tool.core.customer.device_directory import CustomerDeviceDirectory, CustomerDeviceSnapshot
from satellite_debug_tool.core.product.models import Availability
from satellite_debug_tool.core.tcp_shell.controller import TcpShellController
from satellite_debug_tool.core.tcp_shell.transport import list_serial_ports


Reply = Callable[[dict], None]
METHODS = {"shell_connect", "shell_execute", "shell_read", "shell_disconnect"}
_CAPACITY = 256 * 1024
_PAGE = 16384
_IDLE_MS = 300_000


def _integer(value: object, low: int, high: int, name: str) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"invalid_{name}")
    return value


def resolve_target(directory: CustomerDeviceDirectory, params: dict) -> tuple[dict, tuple | None, tuple | None]:
    if "serial_port" in params:
        if params.keys() - {"serial_port", "baudrate"}:
            raise ValueError("invalid_serial_target")
        port = params["serial_port"]
        if not isinstance(port, str) or port not in list_serial_ports():
            raise ValueError("unknown_serial_port")
        baud = _integer(params.get("baudrate", 115200), 1, 4_000_000, "baudrate")
        return dict(transport="serial", port=port, baudrate=baud), None, None
    if params.keys() - {"endpoint", "tcp_port"}:
        raise ValueError("invalid_tcp_target")
    port = _integer(params.get("tcp_port", 1235), 1, 65535, "tcp_port")
    for device in directory.devices():
        if device.key == params.get("endpoint"):
            scope = _check_device(directory, device)
            return dict(transport="tcp", host=device.endpoint[0], port=port), device.endpoint, scope
    raise ValueError("unknown_endpoint")


def _check_device(directory: CustomerDeviceDirectory, device: CustomerDeviceSnapshot) -> tuple | None:
    if device.identity_conflict:
        raise ValueError("identity_conflict")
    if device.operation_busy or directory.configuration_blocked:
        raise ValueError("device_busy")
    lease = directory.attachment(device.endpoint)
    if lease is None:
        return None  # 目录中单独使用 TCP Shell 的目标
    runtime = lease.runtime
    scope = lease.core.device_scope()
    current = runtime.identity_authorization_scope
    if (device.connection_phase != "ONLINE" or current is None
            or not runtime.capability_identity_ready(lease.capability)
            or not scope.identity_facts_consistent or scope.endpoint != device.endpoint):
        raise ValueError("device_busy")
    # 静态信息可跨重启保留，已知身份必须由当前代重新报告。
    facts = dict(scope.product_identity_facts)
    actual = dict(current.identity_facts)
    for field, key in (("product_serial_number", "sn"), ("product_device_uid", "uid")):
        if facts.get(field) and actual.get(key) != facts[field]:
            raise ValueError("device_busy")
    if scope.product_identity and lease.core.product_store.fast_availability(time.monotonic()) is not Availability.VALID:
        raise ValueError("device_busy")
    return (lease.capability.token, scope.generation, runtime.presence_epoch, scope.telemetry_epoch,
            current.stable_keys)


def validate_command(command: object) -> str:
    if not isinstance(command, str) or not command.strip() or not command.isprintable():
        raise ValueError("single_printable_line_required")
    if len(command.encode("utf-8")) > 512:
        raise ValueError("command_too_long")
    # 设备端的 rb 和 ymodem 共用同一条传输链路。引号或命令分隔符不能改变准入。
    tokens = command.translate(str.maketrans("", "", "'\"\\")).casefold()
    if re.search(r"(?:^|[;&|()])\s*(?:rb|ymodem)(?=\s|[;&|()]|$)", tokens):
        raise ValueError("ymodem_reserved")
    return command


class ShellSession(QObject):
    """每次连接独立持有一份游标与最近一次请求，旧会话不会接管新 worker。"""

    def __init__(self, directory: CustomerDeviceDirectory, target: dict, endpoint: tuple | None,
                 root: Path, parent: QObject, target_scope: tuple | None):
        super().__init__(parent)
        self.directory = directory
        self.target = target
        self.endpoint = endpoint
        self._target_scope = target_scope
        self.session_id = uuid.uuid4().hex
        self._evidence_id = ""
        self.controller = TcpShellController(device_directory=directory, session_root=root, parent=self)
        self.controller.session_started.connect(self._started)
        self.controller.connected.connect(self._connected)
        self.controller.connect_failed.connect(self._failed)
        self.controller.disconnected.connect(self._lost)
        self.controller.rx_pending.connect(self._drain)
        self.controller.shutdown_finished.connect(self._closed)
        self._idle = QTimer(self)
        self._idle.setSingleShot(True)
        self._idle.timeout.connect(self._expire)
        self._wait = QTimer(self)
        self._wait.setSingleShot(True)
        self._wait.timeout.connect(self._finish_execute)
        self._reply: Reply | None = None
        self._operation = ""
        self._ring = None
        self._buffer = bytearray()
        self._end = 0
        self._reason = ""
        self._request = 0
        self._command = ""
        self._write: dict = {}
        self._capture_ms = 0
        self._result: dict | None = None

    @property
    def active(self) -> bool:
        return self.controller.worker is not None

    def connect_target(self, reply: Reply) -> None:
        self._operation, self._reply = "connect", reply
        target = dict(self.target)
        if target["transport"] == "serial":
            target["write_timeout_s"] = 1.5
        self.controller.connect_device(target, endpoint=self.endpoint, operator="MCP")
        self.controller.worker.write_result.connect(self._written)

    def _respond(self, result: dict) -> None:
        callback = self._reply
        self._operation, self._reply = "", None
        if callback:
            callback(dict(session_id=self.session_id, target=self.target, **result))

    @Slot(str)
    def _started(self, evidence_id: str) -> None:
        self._evidence_id = evidence_id

    @Slot(str)
    def _connected(self, label: str) -> None:
        self._ring = self.controller.rx_ring
        self._idle.start(_IDLE_MS)
        self._respond(dict(state="connected", label=label, cursor=0, next_request_id=1,
                           evidence_id=self._evidence_id))

    @Slot(str)
    def _failed(self, reason: str) -> None:
        self._reason = reason
        self.controller.request_shutdown()

    @Slot(str)
    def _lost(self, reason: str) -> None:
        self._reason = reason
        self.controller.request_shutdown()

    @Slot()
    def _expire(self) -> None:
        self._reason = "idle_timeout"
        self.controller.request_shutdown()

    @Slot()
    def _closed(self) -> None:
        self._idle.stop()
        self._drain()
        self._ring = None
        if self._operation == "connect":
            self._respond({"error": "connect_failed: " + self._reason})
        elif self._operation == "execute":
            self._finish_execute()
        elif self._operation == "disconnect":
            self._respond(dict(state="closed", end_cursor=self._end))

    @Slot()
    def _drain(self) -> None:
        if self._ring is None:
            return
        data, _ = self._ring.drain(self._ring.backlog_bytes)
        self._buffer.extend(data)
        self._end += len(data)
        if len(self._buffer) > _CAPACITY:
            del self._buffer[:-_CAPACITY]

    def _read(self, cursor: int) -> dict:
        self._drain()
        base = self._end - len(self._buffer)
        start = max(base, _integer(cursor, 0, self._end, "cursor"))
        data = bytes(self._buffer[start-base:start-base+_PAGE])
        # 保留跨页与跨包 UTF-8 后缀，下一次从该字节继续。
        final = not self.active and start + len(data) == self._end
        text, consumed = codecs.utf_8_decode(data, "replace", final)
        result = dict(cursor=start, next_cursor=start + consumed, end_cursor=self._end,
                      dropped_bytes=start - cursor, output=text, state=self.controller.state.value)
        if self._reason:
            result["close_reason"] = self._reason
        return result

    def request(self, method: str, params: dict, reply: Reply) -> None:
        if params.get("session_id") != self.session_id:
            raise ValueError("unknown_shell_session")
        if method == "shell_read":
            if params.keys() - {"session_id", "cursor"}:
                raise ValueError("invalid_params")
            page = self._read(params.get("cursor", 0))
            if self.active:
                self._idle.start(_IDLE_MS)
            reply(dict(session_id=self.session_id, target=self.target,
                       next_request_id=self._request + 1, **page))
            return
        if self._reply:
            raise ValueError("shell_busy")
        if method == "shell_disconnect":
            if params.keys() != {"session_id"}:
                raise ValueError("invalid_params")
            self._operation, self._reply = "disconnect", reply
            if self.active:
                self.controller.worker.request_stop("operator")
                self.controller.request_shutdown()
            else:
                self._closed()
            return
        if method != "shell_execute" or params.keys() - {"session_id", "command", "request_id", "capture_ms"}:
            raise ValueError("invalid_params")
        command = validate_command(params.get("command"))
        number = _integer(params.get("request_id"), 1, 2**53-1, "request_id")
        capture = _integer(params.get("capture_ms", 400), 0, 1500, "capture_ms")
        if number == self._request:
            if (command, capture) != (self._command, self._capture_ms):
                raise ValueError("request_conflict")
            reply(dict(session_id=self.session_id, target=self.target, **self._result))
            return
        if number != self._request + 1:
            raise ValueError("unexpected_request_id")
        if self.endpoint:
            device = next((d for d in self.directory.devices() if d.endpoint == self.endpoint), None)
            if device is None:
                raise ValueError("unknown_endpoint")
            if _check_device(self.directory, device) != self._target_scope:
                self._reason = "target_changed"
                self.controller.request_shutdown()
                raise ValueError("shell_disconnected")
        if self._reason or not self.controller.send_text(command, request_id=number):
            raise ValueError("shell_disconnected")
        self._idle.start(_IDLE_MS)
        self._request, self._command, self._capture_ms = number, command, capture
        self._write = {}
        self._operation, self._reply = "execute", reply
        self._wait.start(2000)

    @Slot(object)
    def _written(self, report: dict) -> None:
        if self._operation != "execute" or report["request_id"] != self._request:
            return
        self._write = report
        if report["error"]:
            self._finish_execute()
        else:
            self._wait.start(self._capture_ms)

    @Slot()
    def _finish_execute(self) -> None:
        self._wait.stop()
        result = dict(request_id=self._request, next_request_id=self._request + 1,
                      device_result="unconfirmed")
        if not self._write:
            result["write_status"] = "unconfirmed"
            if self.active:
                self._reason = "write_unconfirmed"
                self.controller.request_shutdown()
        elif self._write["error"]:
            result.update(write_status="failed", write_error=self._write["error"])
        else:
            result.update(write_status="written", **self._read(self._write["rx_cursor"]))
        self._result = result
        self._respond(result)
