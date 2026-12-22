"""Operations edition entry point."""
import multiprocessing
import os
import sys
import time
_ENTRY_STARTED = time.perf_counter()
from satellite_debug_tool.bootstrap import run_application
from satellite_debug_tool.edition import Edition
from satellite_debug_tool.ui.main_window import MainWindow
from satellite_debug_tool.ops_mcp.mode import McpMode


def _create_window(*, settings) -> MainWindow:
    window = MainWindow(settings=settings)
    if "--smoke-test" not in sys.argv and not os.environ.get("SATELLITE_UPDATE_HEALTH_REQUEST"):
        window.start_mcp(McpMode.startup(settings, sys.argv[1:]))
    return window


def main():
    multiprocessing.freeze_support()
    run_application(Edition.OPS, _create_window, started=_ENTRY_STARTED)


if __name__ == "__main__":
    main()
