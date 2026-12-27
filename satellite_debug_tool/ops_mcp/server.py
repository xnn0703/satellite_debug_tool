"""Qt 主线程中的本机服务，每条连接处理一份有界请求。"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
import uuid
from typing import Callable

import psutil
from PySide6.QtCore import QObject, QTimer, Slot
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from satellite_debug_tool.core.comm.udp_endpoint_broker import UdpEndpointBroker
from satellite_debug_tool.core.customer.device_directory import (
    CustomerDeviceBusyError, CustomerDeviceCapacityError, CustomerDeviceDirectory,
    CustomerDeviceDirectoryError, CustomerDevicePersistenceError, Endpoint,
)
from . import device, devices, protocol
from .mode import McpMode
from .controls import Controls
from .firmware import FirmwareUpgrade
from .queries import query
from .shell import METHODS, Reply, ShellSession, resolve_target


class OpsServer(QObject):
    def __init__(self, directory: CustomerDeviceDirectory, *, mode: McpMode,
                 broker: UdpEndpointBroker | None = None,
                 protect_endpoint: Callable[[Endpoint], None] | None = None,
                 parent: QObject | None = None, root: Path | None = None,
                 shell_root: Path | None = None, manual_open: Callable[[], bool] | None = None):
        super().__init__(parent)
        self.directory = directory
        self.mode = mode
        self._broker = broker
        self._protect_endpoint = protect_endpoint
        enabled = mode is not McpMode.OFF
        self._shell_root = shell_root if mode is McpMode.FULL else None
        self._manual_open = manual_open
        self.shell: ShellSession | None = None
        self.firmware = FirmwareUpgrade(self)
        self.controls = Controls(parent)
        self.instance = uuid.uuid4().hex
        root = root or protocol.registry_dir()
        self.marker = root / f"{self.instance}.json"
        self.server = QLocalServer(self)
        self.clients: set[QLocalSocket] = set()
        if enabled:
            self.server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            self.server.newConnection.connect(self._accept)
            if not self.server.listen(protocol.address(root, self.instance)):
                raise OSError(self.server.errorString())
        try:
            tmp = self.marker.with_suffix(".tmp")
            tmp.write_bytes(protocol.encode(dict(pid=os.getpid(), started=psutil.Process().create_time(),
                                                 enabled=enabled, mode=mode.value)))
            tmp.replace(self.marker)
        except Exception:
            self.server.close()
            raise

    def shell_active(self) -> bool:
        return self.shell is not None and self.shell.active

    def manual_shell_blocked(self) -> bool:
        return self.shell_active() or self.firmware.active

    def prepare_shutdown(self) -> bool:
        return self.controls.shutdown()

    @Slot()
    def close(self) -> None:
        self.server.close()
        if self.shell_active():
            self.shell.controller.shutdown()
        for client in tuple(self.clients):
            client.abort()
        try:
            self.marker.unlink(missing_ok=True)
        except OSError:
            logging.exception("MCP instance marker cleanup failed")

    @Slot()
    def _accept(self) -> None:
        while self.server.hasPendingConnections():
            client = self.server.nextPendingConnection()
            if len(self.clients) >= 8:
                client.abort()
                client.deleteLater()
                continue
            self.clients.add(client)
            client.setReadBufferSize(protocol.MAX_REQUEST + 1)
            client.disconnected.connect(self._finished)
            timer = QTimer(client)
            timer.setSingleShot(True)
            timer.timeout.connect(lambda socket=client: socket.abort())
            timer.start(protocol.SHELL_TIMEOUT_MS if self._shell_root else protocol.TIMEOUT_MS)
            client.readyRead.connect(self._read)
            self._receive(client)

    @Slot()
    def _finished(self) -> None:
        client = self.sender()
        self.clients.discard(client)
        client.deleteLater()

    @Slot()
    def _read(self) -> None:
        self._receive(self.sender())

    def _receive(self, client: QLocalSocket) -> None:
        if client.bytesAvailable() <= protocol.MAX_REQUEST and not client.canReadLine():
            return
        client.readyRead.disconnect(self._read)
        if client.bytesAvailable() > protocol.MAX_REQUEST:
            self._send(client, {"error": "request_too_large"})
            return
        result = self._dispatch(bytes(client.readAll()), lambda reply: self._send(client, reply), client=client)
        if result is not None:
            self._send(client, result)

    def _send(self, client: QLocalSocket, reply: dict) -> None:
        if client not in self.clients:
            return
        try:
            response = protocol.encode(dict(reply, version=protocol.VERSION, instance=self.instance))
        except (ValueError, TypeError, RecursionError):
            logging.exception("MCP response encoding failed")
            response = protocol.encode({"error": "invalid_response"})
        if len(response) > protocol.MAX_RESPONSE:
            response = protocol.encode({"error": "response_too_large"})
        client.write(response)
        client.disconnectFromServer()

    def _shell_request(self, method: str, params: dict, reply: Reply) -> None:
        if self._shell_root is None:
            raise ValueError("shell_disabled")
        if not isinstance(params, dict):
            raise ValueError("invalid_params")
        if self.firmware.active:
            raise ValueError("upgrade_busy")
        if method in ("shell_connect", "shell_execute"):
            self.controls.guard_production()
            if self._manual_open and self._manual_open():
                raise ValueError("shell_busy")
        if method == "shell_connect":
            if self.shell_active():
                raise ValueError("shell_busy")
            handler = self.controls.handlers.get(device)
            target, endpoint, scope = resolve_target(self.directory, params, handler)
            if target["transport"] == "serial" and self.controls.serial_port_in_use(target["port"]):
                raise ValueError("serial_port_busy")
            if self.shell:
                self.shell.deleteLater()
            self.shell = ShellSession(self.directory, target, endpoint, self._shell_root, self, handler, scope)
            self.shell.connect_target(reply)
        elif self.shell:
            self.shell.request(method, params, reply)
        else:
            raise ValueError("unknown_shell_session")

    def _guard_change(self, endpoint: Endpoint) -> None:
        if self.firmware.active and self.firmware.result["endpoint"] == f"{endpoint[0]}:{endpoint[1]}":
            raise ValueError("upgrade_busy")
        if self.shell_active() and self.shell.endpoint == endpoint:
            raise ValueError("shell_busy")
        if self._protect_endpoint:
            self._protect_endpoint(endpoint)

    def _inspect_network(self, method: str, data: bytes, client: QLocalSocket) -> bool:
        """系统网络读取可能慢于 IPC。响应预算到期或调用方断开时只保留检查结果。"""
        window = self.controls.window
        if window is None or window._fixture_runtime.network is None:
            return False
        if method == "batch_start":
            from satellite_debug_tool.core.production.presentation import fixture_requirements
            workspace = window._production
            if not workspace or not workspace.recipe or "motion" not in fixture_requirements(workspace.recipe):
                return False
        deadline = time.monotonic() + protocol.TIMEOUT_MS / 1000

        def resume() -> None:
            if client not in self.clients or client.state() != QLocalSocket.LocalSocketState.ConnectedState:
                return
            if time.monotonic() >= deadline:
                self._send(client, {"error": "motion_network_check_expired"})
                return
            # 从原始请求重新执行权限、配置、目标和占用核对。
            self._send(client, self._dispatch(data))

        window._fixture_runtime.network.inspect_for_action(resume)
        return True

    def _dispatch(self, data: bytes, reply: Reply | None = None, *,
                  client: QLocalSocket | None = None) -> dict | None:
        try:
            request = json.loads(data.decode("utf-8"))
        except (ValueError, RecursionError):
            return {"error": "invalid_json"}
        if not isinstance(request, dict) or request.keys() != {"version", "instance", "method", "params"}:
            return {"error": "invalid_request"}
        if type(request["version"]) is not int or request["version"] != protocol.VERSION:
            return {"error": "version_mismatch"}
        if request["instance"] != self.instance:
            return {"error": "instance_mismatch"}
        try:
            method = request["method"]
            if not isinstance(method, str):
                return {"error": "invalid_request"}
            if (client is not None and self.mode is McpMode.FULL and method in ("batch_start", "motion_connect")
                    and self._inspect_network(method, data, client)):
                return None
            if method in METHODS and reply is not None:
                self._shell_request(method, request["params"], reply)
                return None
            if method in ("firmware_upgrade", "firmware_status", "firmware_inspect_package", "firmware_install_package"):
                if self.mode is not McpMode.FULL:
                    raise ValueError("firmware_disabled")
                if method == "firmware_status":
                    result = self.firmware.status(request["params"])
                else:
                    if self.shell_active() or (self._manual_open and self._manual_open()):
                        raise ValueError("shell_busy")
                    self.controls.guard_production()
                    result = self.firmware.start(self.directory, request["params"], self._guard_change, method)
            elif method in devices.METHODS:
                if self.mode not in (McpMode.DEVICES, McpMode.FULL):
                    raise ValueError("device_management_disabled")
                self.controls.guard_production()
                result = devices.manage(self.directory, method, request["params"], self._guard_change)
            elif method in ("get_overview", "get_snr_summary"):
                result = query(self.directory, method, request["params"])
            else:
                result = self.controls.dispatch(self.mode, method, request["params"])
            result["mode"] = self.mode.value
            if self._broker:
                result.update(local_port=self._broker.local_port, active_local_port=self._broker.active_local_port)
            return result
        except CustomerDeviceCapacityError:
            return {"error": "device_capacity"}
        except CustomerDeviceBusyError as exc:
            return {"error": f"device_busy: {exc}"}
        except CustomerDevicePersistenceError:
            return {"error": "configuration_save_failed"}
        except CustomerDeviceDirectoryError as exc:
            return {"error": str(exc)}
        except ValueError as exc:
            return {"error": str(exc)}
        except Exception:
            logging.exception("MCP query failed")
            return {"error": "query_failed"}
