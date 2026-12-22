"""适配器端单次同步调用，在 MCP 工作线程执行。"""
from __future__ import annotations

import json
from pathlib import Path
import time

from PySide6.QtNetwork import QLocalSocket
from . import protocol


def call(method: str, params: dict, *, instance: str | None = None, root: Path | None = None) -> dict:
    root = root or protocol.registry_dir()
    instance = protocol.select_instance(root, instance)
    request = protocol.encode(dict(version=protocol.VERSION, instance=instance, method=method, params=params))
    if len(request) > protocol.MAX_REQUEST:
        raise ValueError("request_too_large")
    socket = QLocalSocket()
    socket.setReadBufferSize(protocol.MAX_RESPONSE + 1)
    try:
        socket.connectToServer(protocol.address(root, instance))
        if not socket.waitForConnected(protocol.TIMEOUT_MS):
            raise ConnectionError("instance_unreachable")
        socket.write(request)
        if socket.bytesToWrite() and not socket.waitForBytesWritten(protocol.TIMEOUT_MS):
            raise ConnectionError("request_write_failed")
        budget = protocol.SHELL_TIMEOUT_MS if method.startswith("shell_") else protocol.TIMEOUT_MS
        deadline = time.monotonic() + budget / 1000
        while not socket.canReadLine():
            if socket.bytesAvailable() > protocol.MAX_RESPONSE:
                raise ValueError("response_too_large")
            remaining = int(1000 * (deadline - time.monotonic()))
            if remaining <= 0 or not socket.waitForReadyRead(remaining):
                raise ConnectionError("response_incomplete")
        response = json.loads(bytes(socket.readLine()))
        if "error" in response:
            raise ValueError(response["error"])
        if response.get("version") != protocol.VERSION or response.get("instance") != instance:
            raise ValueError("unexpected_instance_or_version")
        return response
    finally:
        socket.abort()
