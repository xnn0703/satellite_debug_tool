# M90 启动、设备连接与实机验证

2026-12-21，macOS 源码运维版。[计划](M90_ops_mcp_devices_plan.md) · [验收标准](M90_ops_mcp_devices_acceptance.md) · [使用说明](ops_mcp_guide.md)

## 实现与评审

- 启动权限归 `ops_mcp/mode.py`。普通运维启动默认 full，设置写入 `mcp.startup_mode`，保存失败回退原权限。命令行只覆盖本次。配置恢复保护阶段关闭入口，更新健康试运行和冒烟入口跳过注册。用户版拒绝运维参数并裁剪服务。适配器列出全部工具，运维进程在调用时执行权限检查。
- `tools/ops_mcp.py` 增加三项设备管理工具。请求经本机 IPC 在 Qt 主线程调用 `ops_mcp/devices.py`，共用 CustomerDeviceDirectory 的校验、持久化和连接租约。新增时保留当前选择，首台设备自动选中。编辑先检查旧地址与目标冲突。连接失败区分保存失败和配置已留存。设备侧网络配置保持原值。
- 客户设备目录按地址释放租约，固定会话继续拥有录制和控制事务。改址、断开前检查对应 Shell 会话、录制收尾和 Debug 任务。共享 UDP 端口读自 UdpEndpointBroker，设备回报驱动连接阶段，Shell TCP 端口独立。
- 修订 README 和独立使用说明。手动开启参数仍可覆盖单次权限。M88、M89 文档记录当期历史行为。

## Codex 实机结果

使用本机项目配置，经 Codex app-server 新建临时会话，调用 `satellite-ops` 的九项工具。普通启动未传 MCP 参数，关闭了本次后台应用更新检查。目标走 en5，主机 192.168.251.49，设备 192.168.251.12。

| 验收项 | 观察结果 |
| --- | --- |
| 自动开放与发现 | 普通启动发现九项工具，get_overview 返回 full，初始 DISCONNECTED，active_local_port 为空 |
| 配置 | 现场目录已有 192.168.251.12:4004。device_configure 复用原记录，configuration_changed=false，设备地址与目录均保持原值 |
| 连接 | device_connect 取得客户连接，监听 UDP 45678，先返回 WAITING。再次调用 connection_changed=false，设备有效回报后 ONLINE，generation=1 |
| 身份与遥测 | Product Service 回报 AFD01C，SN AFD01C-202609N011，主固件 V0.0.136 release 8f19798e6a74.d。重连后一次 60 秒 SNR 查询有 601 个有效样本，最小、最大和均值均为 0 dB。同期总览 acquiring、locked=false |
| Shell | TCP 1235 连接。核对 AFD01 的 ota_port.c，单次执行只读 `ota status`，回报 ota_status=0、reset_reason=POWER、err_rst_cnt=0、app version=0.0.136。shell_read 查到状态原文且 dropped_bytes=0，shell_disconnect 返回 closed。本地证据目录为 `tcp_shell_sessions/20261221T143418Z-926a8199` |
| 断开与重连 | 确认无录制和事务后断开，DISCONNECTED，监听端口释放，配置保留。再次连接经 WAITING 恢复 ONLINE，generation=2，SN 相同，保留 UDP 连接 |

## 软件验收及边界

- pytest 分组顺序执行原有 168 个测试文件，725 + 525 + 806 + 525 + 455 = 3036 项通过。增加 13 项后重跑 MCP、设备目录和设置相关 89 项，全部通过。全量收集 3049 项，合计覆盖 3049 项。翻译 update 和 check 通过，1879 条。使用适配器实际输入 schema 校验说明中九个工具的 15 个示例。git diff --check 通过。
- 权限四档、设置重读、命令行覆盖、恢复保护、用户版隔离、首次新增、改址保留 ID 和 iperf 设置、冲突、容量、无效地址和端口、保存失败、连接失败、未选中目标、重复断开、录制与 Shell 保护均有软件测试。事务保护用已具备身份的会话获取实际操作租约后验证拒绝断开。等待设备的会话尚无该事务准入资格。
- 现场按用户指定使用一台网线直连实机。未修改实机 IP、未触发升级、未做射频操作。多台实机并行、串口实机、Windows 及打包发行版仍待独立验证。
