# M94 录制与设备控制并行、弱信号搜索开关开发记录

[计划](M94_weak_scan_switch_plan.md) · [验收标准](M94_weak_scan_switch_acceptance.md) · [MCP 使用说明](ops_mcp_guide.md#录制期间发令)

## 现场现象和复现

基线 `44c8af2`。在 AFD01C 固定客户会话和受控 UDP 发送边界上，维护页空闲时允许点击，全量采集获确认后点击发送 0 帧。停录并恢复客户档位后可点击。原有采集控制器长期占用设备事务，Runtime 又单独按录制和特定型号限制发送。现场点击时刻的设备状态未知，固定周期、回读过期和其他操作占用也会影响可用性。

## 实现和评审

- 录制文件由 LiveView 或生产会话独占。CaptureProfileController 只管理采集档位请求、超时和回执。生产批次借用已冻结事务，子请求完成时保留父事务。删去录制专用的指令白名单、型号分支和 Shell 特例。UFD45 v11 的指令类别、能力和帧检查保留。
- 客户会话遇到离线、遥测换代或身份中断时结束全量覆盖区间。已绑定身份的文件只接收当前代重新核对通过的设备数据。Runtime 在处理身份后将报文交给录制器。未绑定身份的预录制仍保存首包。等待原 SN、已知 UID、能力及事务空闲后重新协商。停录和原请求的最后一份回读按事件顺序收尾。
- 断开通过设备目录检查真实占用，再由原会话关闭文件。退出和销毁复用相同收尾。显式断开或退出只等待本地文件关闭，未收到档位恢复确认时保留 `capture_resync_required`。正常停录等待恢复回执并采用最近确认的 Debug 设置。正式批次请求同一设备的证据租约时先保存客户 SDB，再由批次接管采集档位。文件关闭失败保留原租约。
- 运维 MCP 的电源、固件和 Shell 按业务条件准入。已有 UDP 会话的 TCP Shell 按连接、在线代次、遥测代次和当前身份绑定，重启后重新连接。保留无 UDP 附着的目录目标直接连接 TCP 的用法。手动 Shell、YMODEM、只读权限、发射和运动预检继续沿用原规则。
- 用户版和运维版共用总览左下侧栏入口，在 Modem 状态与控制按钮上方显示。每个固定会话持有 WeakScanControl，切换设备只切换控件。移除原维护页入口，MCP 直接复用固定会话控制器。侧栏和射频页共用 50 × 28 开关和主题样式。等待响应和回读时显示目标方向，位置保留上次回读。0x26 成功后仍需同代、更新、请求号及目标匹配且结果成功的 0x37。固定周期、服务就绪、回读过期、设备占用、拒绝和超时分别提示。用户版保持独立升级页。

## 界面核对

以下为离屏 Qt 控件截图，输入来自测试夹具。

![浅色关闭](screenshots/M94_weak_scan_light.png)
![浅色等待开启](screenshots/M94_weak_scan_light-pending.png)
![深色开启](screenshots/M94_weak_scan_dark.png)
![深色等待关闭](screenshots/M94_weak_scan_dark-pending.png)
![英文等待关闭](screenshots/M94_weak_scan_en.png)

## 验收证据

| 验收项 | 软件验证 |
| --- | --- |
| 弱搜点击与回读 | `test_customer_capture_epoch.py` 在全量和被动录制期间分别走键盘与 MCP。重复点击只产生一个设置帧，错请求号保持等待，匹配回读更新，停录后重读 SDB。弱搜组件测试覆盖固定周期、拒绝、响应及回读超时、过期、换代、中英文及用户版页面边界。 |
| 两版入口 | `test_user_sidebar_weak_scan_follows_selected_device_during_recording` 用 UserWindow、两个固定会话和截断的 UDP 传输核对录制期间启停各一帧、等待回执期间切换设备、原端点回读隔离与文件恢复。维护页始终保持未创建。用户版打包清单纳入 `customer_switch` 和 `customer_weak_scan`。 |
| 其他操作与互斥 | `test_m25_session_runtime.py`、`test_customer_session_binding.py`、`test_modem_power_controller.py` 和 `test_ops_mcp_*.py` 覆盖射频、参数、Debug、安装角、Modem、Shell、OTA、外接电源、网络测试及工程视图准入。首轮发现 Modem 和 MCP 断开测试仍断言录制即占用，改为检查真实动作回执和文件关闭结果，保留在途互斥。 |
| 换代与身份 | 工程 OTA 受控响应验证传输、等待重启、两路固件回读和两段全量覆盖。换机测试检查其他 SN、UID 数据未写入旧文件，停录未向替换设备发送恢复请求。 |
| 文件交接 | 显式断开、退出、非当前设备、同设备生产证据接手和注入关闭失败。验证文件可读、租约唯一、失败留在原会话。 |
| MCP | `scripts/check_ops_mcp.py --schema` 通过 66 个工具和 36 个示例。`--shell` 使用四台本机回环端点，100 次查询零失败，四份 SDB 并行、逐台 Shell、停录恢复和断开均通过。 |
| 国际化 | `scripts/update_translations.py update` 及 `check` 通过，1891 条译文。 |

## 最终回归

两版左下侧栏调整后，相关专项 113 项通过。最终使用 `PYTHONPATH=. .venv/bin/python -m pytest -q --tb=short satellite_debug_tool/tests` 在单进程运行全套测试，结果为 `3147 passed in 597.56s (0:09:57)`。MCP 四路回环复测查询 P95 为 9.76 ms。已核对用户版构建排除清单保留两项共享 UI 模块并裁剪运维 MCP。

## 验证边界

macOS 源码、离屏 Qt 和本机回环。测试使用隔离配置，沙箱禁止本机端口与 Qt 本地套接字时在沙箱外运行。未下发实机指令。尚需现场核对射频效果、机械及电源行为、真实 OTA 与掉电后的采集完整性。Windows、安装包和正式发布独立验收。
