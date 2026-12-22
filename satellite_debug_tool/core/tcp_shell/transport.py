"""Byte-stream link layer for the shell session (TCP or serial).

The shell terminal, YMODEM batch sender and session evidence treat the device
as one raw byte stream. Physical entry points verified on the firmware side:
TCP 1235 and the shell UART (letter shell console / RT-Thread msh console).
No firmware provides a UDP shell, so UDP is not a supported transport here.
"""

from __future__ import annotations

import socket

# M45 读取合同：TCP 与串口单次读取的统一上限；worker 任一时刻最多持有
# 一个未入环的读取块，停止残余（push_final）因此有同一上界。
MAX_READ_CHUNK = 65536


class ShellLinkError(RuntimeError):
    """Link open/reopen failure with an operator-readable reason."""


class ShellLink:
    """One byte-stream link owned and driven by the session worker thread."""

    label = ""

    def open(self) -> None:
        raise NotImplementedError

    def recv(self, timeout_s: float) -> bytes:
        """Return whatever arrived within the timeout (empty on timeout)."""
        raise NotImplementedError

    def send(self, data: bytes) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError


class TcpShellLink(ShellLink):
    def __init__(self, host: str, port: int, *, connect_timeout_s: float = 3.0) -> None:
        self._host = str(host)
        self._port = int(port)
        self._connect_timeout_s = float(connect_timeout_s)
        self._socket: socket.socket | None = None
        self.label = f"{self._host}:{self._port}"

    def open(self) -> None:
        try:
            connection = socket.create_connection(
                (self._host, self._port), timeout=self._connect_timeout_s
            )
        except OSError as exc:
            raise ShellLinkError(f"{type(exc).__name__}: {exc}") from exc
        connection.settimeout(0.05)
        self._socket = connection

    def recv(self, timeout_s: float) -> bytes:
        connection = self._require_open()
        connection.settimeout(max(timeout_s, 0.001))
        try:
            data = connection.recv(MAX_READ_CHUNK)
        except socket.timeout:
            return b""
        except OSError as exc:
            self.close()
            raise ShellLinkError(f"{type(exc).__name__}: {exc}") from exc
        if not data:
            self.close()
            raise ShellLinkError("peer-closed")
        return data

    def send(self, data: bytes) -> None:
        connection = self._require_open()
        try:
            connection.sendall(data)
        except OSError as exc:
            self.close()
            raise ShellLinkError(f"{type(exc).__name__}: {exc}") from exc

    def close(self) -> None:
        connection, self._socket = self._socket, None
        if connection is not None:
            try:
                connection.close()
            except OSError:
                pass

    def _require_open(self) -> socket.socket:
        if self._socket is None:
            raise ShellLinkError("socket-closed")
        return self._socket


class SerialShellLink(ShellLink):
    """Raw byte pipe over pyserial (8N1); the shell console on the device side.

    开口合同：8N1、无流控，DTR 与 RTS 保持不置位。Shell 控制台不拥有调制解调器线；
    置位会经 USB CDC 桥下发 SET_CONTROL_LINE_STATE 并改变桥的行为（实测置位后
    首段长输出截断、此后设备不再回应）。
    """

    def __init__(self, port: str, baudrate: int, *, write_timeout_s: float | None = None) -> None:
        self._port = str(port)
        self._baudrate = int(baudrate)
        self._write_timeout_s = write_timeout_s
        self._serial = None
        self.label = f"{self._port}@{self._baudrate}"

    def open(self) -> None:
        import serial

        try:
            # pyserial 带 port 即打开，且不接受 dtr/rts 构造参数；先建未打开对象，
            # 确定线状态后再 open。
            stream = serial.Serial()
            stream.port = self._port
            stream.baudrate = self._baudrate
            stream.bytesize = serial.EIGHTBITS
            stream.stopbits = serial.STOPBITS_ONE
            stream.parity = serial.PARITY_NONE
            stream.timeout = 0.05
            if self._write_timeout_s is not None:
                stream.write_timeout = self._write_timeout_s
            stream.dtr = False
            stream.rts = False
            stream.open()
        except Exception as exc:  # noqa: BLE001 - pyserial raises device-specific types
            self._serial = None
            raise ShellLinkError(f"{type(exc).__name__}: {exc}") from exc
        self._serial = stream

    def recv(self, timeout_s: float) -> bytes:
        stream = self._require_open()
        try:
            timeout = max(timeout_s, 0.001)
            # pyserial 的 timeout setter 每次赋值都重走端口重配置；USB CDC 虚拟 COM 上该调用
            # 实测约 1 ms（in_waiting 为 1 µs）。读取热路径只在取值变化时赋值。
            if stream.timeout != timeout:
                stream.timeout = timeout
            waiting = stream.in_waiting
            if waiting:
                return bytes(stream.read(min(waiting, MAX_READ_CHUNK)))
            return bytes(stream.read(1))
        except Exception as exc:  # noqa: BLE001 - unplug mid-read raises OSError
            self.close()
            raise ShellLinkError(f"{type(exc).__name__}: {exc}") from exc

    def send(self, data: bytes) -> None:
        """提交字节；返回只表示系统已接收，不等待线上发完。"""
        stream = self._require_open()
        try:
            accepted = stream.write(data)
            if accepted != len(data):
                raise OSError(f"serial short write: {accepted}/{len(data)}")
        except Exception as exc:  # noqa: BLE001
            self.close()
            raise ShellLinkError(f"{type(exc).__name__}: {exc}") from exc

    def close(self) -> None:
        stream, self._serial = self._serial, None
        if stream is not None:
            try:
                stream.close()
            except Exception:  # noqa: BLE001 - close must never raise upstream
                pass

    def _require_open(self):
        if self._serial is None:
            raise ShellLinkError("serial-closed")
        return self._serial


def create_link(target: dict, *, connect_timeout_s: float = 3.0) -> ShellLink:
    """Build the link for a target dict; unknown transports are refused."""

    transport = str(target.get("transport", "")).lower()
    if transport == "tcp":
        return TcpShellLink(
            target["host"], int(target["port"]), connect_timeout_s=connect_timeout_s
        )
    if transport == "serial":
        return SerialShellLink(target["port"], int(target.get("baudrate", 115200)),
                               write_timeout_s=target.get("write_timeout_s"))
    raise ShellLinkError(f"unsupported shell transport: {transport!r}")


def list_serial_ports() -> list[str]:
    import serial.tools.list_ports

    return [port.device for port in serial.tools.list_ports.comports()]


__all__ = [
    "ShellLink",
    "ShellLinkError",
    "SerialShellLink",
    "TcpShellLink",
    "create_link",
    "list_serial_ports",
]
