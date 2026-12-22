"""运维版 MCP 启动权限。命令行只覆盖本次进程。"""
from __future__ import annotations

from enum import Enum

from satellite_debug_tool.core.config import Settings


class McpMode(str, Enum):
    OFF = "off"
    READ_ONLY = "read_only"
    DEVICES = "devices"
    FULL = "full"

    @classmethod
    def saved(cls, settings: Settings) -> McpMode:
        options = settings.get("mcp", {})
        if not isinstance(options, dict):
            return cls.OFF
        try:
            return cls(options.get("startup_mode", cls.FULL.value))
        except ValueError:
            return cls.OFF

    @classmethod
    def startup(cls, settings: Settings, args: list[str]) -> McpMode:
        if settings.read_only_recovery or settings.device_configuration_blocked:
            return cls.OFF
        if "--mcp" in args:
            return cls.READ_ONLY
        if "--mcp-shell" in args:
            return cls.FULL
        return cls.saved(settings)
