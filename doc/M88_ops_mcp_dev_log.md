# M88 运维版本机 MCP 只读诊断

本版提供 A 阶段两项工具。适配器通过标准输入输出与 Agent 通信，按调用连接已启动的运维进程。运维版继续管理设备连接、订阅和录制。范围为客户工作区已配置的 UDP 设备，最多四台。工程串口、试产专属设备和离线文件分析另行规划。

日常使用、首次配置、参数示例、Shell 操作及故障排查见[运维版 MCP 使用说明](ops_mcp_guide.md)。

## 实现与验证

- IPC 只接收当前系统用户的本机请求。请求上限 4096 字节，并发上限 8 条，单条连接的服务端定时器为 3 秒。

- 运维版入口在 `main.py`，进程内服务在 `ops_mcp/server.py`。查询从 `CustomerDeviceDirectory.devices()`、已有 Runtime/Core 和 `ProductServiceStore` 读取。独立适配器为 `tools/ops_mcp.py`。用户版拒绝 `--mcp`，打包排除 `satellite_debug_tool.ops_mcp`。源码验证与冻结包交付分别记录。
- 回归样本在 1000、1500 ms 记录两项有限 SNR，5000 ms 记录 NaN。初版先裁剪最近一秒再过滤得到 0 个样本。Store 的统计查询现先筛选有限值再取窗口，返回 2 个样本，终点 1500 ms。默认绘图查询仍保留 5000 ms 断点。快状态新鲜度独立于 SNR 有效位。
- 本机环境为 macOS、Python 3.13.13、PySide6 6.11.0、MCP SDK 1.30.0。独立环境的 Qt Essentials 与 shiboken6 取自本机相同 Python 版本的已安装文件，按各自发行包清单复制。已验证适配器导入、pip check 与端到端调用。
- 可复跑 `.venv/bin/python scripts/check_ops_mcp.py`。该脚本以隔离的配置启动隐藏运维窗口、四个 10 Hz UDP 回环模拟器、独立适配器和 SDK 客户端，核对四份不同 SN 和 9、10、11、12 dB，检查默认 SNR 窗口及越界拒绝。实测冷启动至首次总览 349.46 ms，预热后 100 次总览零失败，P50 为 7.33 ms，P95 为 8.78 ms。
- 另用本机 Codex app-server 在该项目临时会话发现两个工具。经 `mcpServer/tool/call` 验证四台总览和 30 秒窗口内已有样本均值。100 次热调用 P50 为 6.88 ms，P95 为 7.76 ms，全部返回预期值。计时包含客户端调用和结果返回，模型推理、人工操作及设备首次建链独立。
- 实机、Windows、不同操作系统账号之间的访问隔离、Computer Use 同场景计时及双版本冻结包待验证。B 阶段录制控制保留在计划中。

## 最终源码回归

M88 定向测试 22 项通过。最后一次全量测试按 Qt 全局样式用例和其余用例分两次独立运行，避免同一进程内大量历史窗口重复应用样式。两组互斥，合计 3011 项通过。Git 差异及新增文件空白检查通过。

```bash
PYTHONPATH=. .venv/bin/python -m pytest satellite_debug_tool/tests/test_time_range_control.py satellite_debug_tool/tests/test_styles.py -q
# 50 passed in 1.02s
PYTHONPATH=. .venv/bin/python -m pytest satellite_debug_tool/tests -q --ignore=satellite_debug_tool/tests/test_time_range_control.py --ignore=satellite_debug_tool/tests/test_styles.py
# 2961 passed in 295.95s (0:04:55)
```
