# M93　AFD01C 全量录制期间的 TCP Shell 和重启恢复

2026-12-27 · 基线 `160ba8b` · [方案](M93_ops_mcp_recording_shell_plan.md) · [验收](M93_ops_mcp_recording_shell_acceptance.md) · [操作说明](ops_mcp_guide.md#afd01c-录制期间发令)

## 复现与处理

- 同一设备目录、同一录制，原手动窗口能将普通输入送入 TCP 队列。原 MCP 对已确认全量和其他设备事务都返回 `device_busy`。AFD01C 的档位控制器有意在全量 ACK 后保留事务，供停录恢复使用。继续保留这份控制权和目录忙状态。
- 运维版 `ops_mcp/device.py` 按本实例启动时的端点、SN、实际路径及开始时间核对录制，避免人工重开同名文件时复用旧授权。检查本次在线期间真实回报的 SN、UID、能力与新鲜快状态。Product Store 的静态身份可能跨重启保留。核对操作类型、所有者、客户会话凭据、录制器在写、无丢块，且无网络测试或电源动作叠加。
- `ops_mcp/server.py` 和 `ops_mcp/shell.py` 在 TCP 连接与每次新发送使用相同判据。会话绑定连接时的录制和设备代次。中断时禁止新写，恢复后使用新连接。此前最近一次同号同参可取回已有结果。保持原有单行命令校验和实例级独占，执行范围由操作者授权。UFD45 v11 的已释放事务仍沿用原有空闲准入。
- 旧版在未出现 RECONNECTING 的快速重启后，客户录制仍显示 full，操作权进入 TERMINATING，下一代没有采集请求。现在 `ui/live_view.py` 收到遥测换代或重连事件就结束旧覆盖区间，释放原采集操作，原 SDB 继续写入。等待已知身份全部匹配、本代能力重报和新请求的精确 ACK。换机后保持等待，原录制可以按原身份和文件本地结束，验证无恢复报文发给替换机。
- 首轮实现仅在界面入口记录协商代次。生命周期测试发现直接向控制器请求全量时，停录未进入 restoring。改为订阅控制器的 `pending_changed`，控制器绑定请求后统一进入协商。保留原超时测试及预期，复测通过。

## 离线结果

| 验收项 | 结果与证据 |
| --- | --- |
| 1、2 准入、互斥和设备归属 | 通过。原版本新增测试在全量后的连接步骤失败。修复后验证了正反启动顺序、SN/UID 缺失、上代 UID、同路径人工重开、写盘异常、丢块、手动 Shell、网络和电源叠加、停录恢复及 UFD45 v11。 |
| 3 重启和文件 | 通过。设备时钟从 600000 ms 回退到 1000、1100、1200 ms。覆盖已确认、协商中、停录中、长掉线、迟到 ACK、换 SN 或 UID。读回 SDB 覆盖区间和事件。 |
| 4 四端点 | 通过。四台本机模拟器用 127.0.0.1 的不同 UDP 端口和独立 SN、UID。真实 stdio、Qt 本地 IPC、UDP、TCP 和 SDB，四机同时全量，单条 Shell 逐台发令并重取结果，均正常关文件、零丢块和恢复档位。100 次总览查询 0 失败。 |
| 5 现场 | 待验。未连接实机、未控电或运动。各机独立 IP、真实复位原因、首个 GLOBAL 及 SNR 覆盖由台架预试确认。 |

另做一次临时回环注入。首台模拟器只接收一次 `reboot`，不返回执行结果。保持 UDP 在线，模拟时钟重新起算、全量档复原与身份能力重报。其间逐台操作其余三台，随后新连接操作首台。关闭后读回首台同一文件的阶段顺序为 `waiting_device → negotiating_full → full → waiting_device → negotiating_full → full`，有一个 `device_telemetry_epoch`。其余三份文件各一段 full、无中断。该次注入仅用于补充核对，常规命令中的换代场景由下列 pytest 用例复现。

## 复核命令

```bash
.venv-mcp/bin/python scripts/check_ops_mcp.py --schema
.venv/bin/python scripts/check_ops_mcp.py --shell
.venv/bin/python scripts/check_ops_mcp.py --read-only
.venv/bin/python scripts/check_ops_mcp.py
PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider -q --tb=short satellite_debug_tool/tests/test_{ops_mcp_recording_shell,ops_mcp_four_recordings,customer_capture_epoch,m25_live_recorder_lifecycle,customer_recording_negotiation,ops_mcp_device,ops_mcp_shell}.py
PYTHONPATH=. .venv/bin/python -m pytest -p no:cacheprovider satellite_debug_tool/tests -q --tb=short
```

工具清单 66 个、文档示例 36 个通过，未知字段拒绝。只读、普通及完整权限回环均通过。相关 63 项通过。首次包含全部新增用例的单进程套件有 1 项停录恢复失败，已按上文修正。修正后全量复测按 177 个测试文件排序，每组最多 25 个文件、两个独立进程并行。各组通过 422、534、362、549、465、356、421、21 项，合计 3130 项，零失败。Qt 离屏运行，未验收 3D 渲染。无新固件、持久化配置、设备协议或对外 MCP 工具。
