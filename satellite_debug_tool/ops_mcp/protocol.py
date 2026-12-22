"""适配器与运维进程共用的本机寻址及单次请求格式。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat

import psutil

VERSION = 1
MAX_REQUEST = 4096
MAX_RESPONSE = 256 * 1024
TIMEOUT_MS = 3000
SHELL_TIMEOUT_MS = 5000  # 含设备 TCP 建链的 3 秒预算


def registry_dir() -> Path:
    if os.name == "nt":
        root = Path(os.environ["LOCALAPPDATA"]) / "SatelliteTerminalManager" / "mcp"
    else:
        # macOS 的 socket 路径长度有限，目录权限承担本机用户隔离。
        root = Path("/tmp") / f"sdt-mcp-{os.getuid()}"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or (os.name != "nt" and (
        info.st_uid != os.getuid() or info.st_mode & 0o077
    )):
        raise PermissionError("unsafe_instance_directory")
    return root


def address(root: Path, instance: str) -> str:
    if not re.fullmatch("[a-f0-9]{32}", instance):
        raise ValueError("invalid_instance")
    return f"sdt-mcp-{instance}" if os.name == "nt" else str(root / instance)


def encode(message: dict) -> bytes:
    return (json.dumps(message, allow_nan=False, separators=(",", ":")) + "\n").encode()


def select_instance(root: Path, target: str | None) -> str:
    active = []
    disabled = False
    for marker in root.glob("*.json"):
        try:
            data = json.loads(marker.read_bytes())
            address(root, marker.stem)
            process = psutil.Process(data["pid"])
            if process.create_time() != data["started"]:
                continue
            if data["enabled"]:
                active.append(marker.stem)
            else:
                disabled = True
        except (psutil.NoSuchProcess, FileNotFoundError):
            continue
    if target is not None:
        if target not in active:
            raise ValueError("instance_unavailable")
        return target
    if len(active) > 1:
        raise ValueError("instance_required: " + ", ".join(sorted(active)))
    if not active:
        raise ValueError("mcp_disabled" if disabled else "ops_not_running")
    return active[0]
