"""运维控制按需装配。权限判断先于控制器构造，所有调用留在 Qt 主线程。"""
from __future__ import annotations

from typing import Any

from .mode import McpMode


class Controls:
    def __init__(self, window: Any):
        self.window = window
        self.handlers: dict = {}

    @staticmethod
    def modules() -> tuple:
        from . import accessories, batch, device, fixtures
        return accessories, batch, device, fixtures

    def guard_production(self) -> None:
        production = getattr(self.window, "_production", None)
        if production and (production._batch_coordinator.lease_active or production._batch_cleanup_active()
                           or production._production_power_worker is not None):
            raise ValueError("production_busy")

    def dispatch(self, mode: McpMode, method: str, params: dict) -> dict:
        for module in self.modules():
            if method not in module.READ and method not in module.WRITE:
                continue
            if mode is McpMode.OFF or (method in module.WRITE and mode is not McpMode.FULL):
                raise ValueError("control_disabled")
            if not isinstance(params, dict):
                raise ValueError("invalid_params")
            if self.window is None:
                raise ValueError("workspace_unavailable")
            if method in module.WRITE and not method.startswith(("batch_", "playback_")) and method not in {
                "iperf_stop", "recording_stop", "motion_soft_stop", "motion_disconnect",
                "ms6222_capture_stop", "ms6222_disconnect",
            }:
                self.guard_production()
            if module not in self.handlers:
                self.handlers[module] = module.Handler(self.window)
            return self.handlers[module].dispatch(method, params)
        raise ValueError("unknown_method")

    def serial_port_in_use(self, port: str) -> bool:
        from . import fixtures
        handler = self.handlers.get(fixtures)
        if handler is None and self.window is not None:
            handler = self.handlers[fixtures] = fixtures.Handler(self.window)
        return handler is not None and handler.serial_port_in_use(port)

    def shutdown(self) -> bool:
        return all(handler.shutdown() for handler in self.handlers.values())
