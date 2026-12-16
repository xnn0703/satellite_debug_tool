# M83 运维版摇摆台网络开发记录

2026-12-16 · [计划](M83_motion_platform_network_plan.md) · [验收标准](M83_motion_platform_network_acceptance.md)

## 基线

- 原入口在安全确认后直接调用会话协调器，正式批次直接准备电源。控制器在工作线程内绑定本地反馈端点，缺少地址时才报错。
- 本机实际有线接口 en5 的两个手动 IPv4 服务配置了 192.168.251.49/24 和 192.168.15.101/24。首次只读检查时链路 inactive，两个地址均未发布。选卡应区分服务配置与运行期地址，保留用户原有网络服务。

## 实施与核验

- 用户确认计划后接入正常交互启动。主窗口显示后装配 `FixtureRuntime.network`，调试页、客户弹窗和正式工况复用它，用户包、冒烟、更新健康试运行、配置恢复和无桌面自动化入口保持原有流程。首次检查沿用已登记终端的地址及本机直连路由，无需等待终端回包。
- `core/production/motion_network.py` 管理地址归属、前缀、链路、稳定身份、子网与路由的判断及写后回读。`motion_network_system.py` 负责 macOS 和 Windows 的系统快照与固定目标追加。授权后的系统操作重算快照摘要，检查本次请求的临时许可文件。关闭或撤销时移除许可。授权超时、外部添加、归属不明确时只读回现场状态。
- `ui/motion_network.py` 用 Qt 全局线程池执行系统操作，按操作完成信号推进。设置中的“摇摆台网络”只读刷新当前地址，点击“保存并重新检查”后保存开关与选卡，允许重新申请授权。重复请求共享在途检查。诊断会话在取租约前、正式批次在电源预留前等待回读。自动资格流程在等待授权后重新核对 MS-6222 新鲜参考。
- **平台实现取舍**。macOS 使用系统授权及 `ifconfig alias`。Windows 在明确为静态 IPv4 的有线网卡上使用系统 NetTCPIP 的 `New-NetIPAddress -PolicyStore ActiveStore`，UAC 授权后复核原配置，等待地址判重。该方案沿用 Windows 自带的管理命令，避免在应用内维护原生 IP Helper 结构体和独立提权程序。微软说明此命令在 DHCP 网卡上会关闭 DHCP，故 DHCP 和模式未知的网卡保持只读。详见 [Microsoft Learn](https://learn.microsoft.com/en-us/powershell/module/nettcpip/new-netipaddress?view=windowsserver2025-ps)。Windows 原生 IP Helper 路径尚未实测，后续 DHCP 支持仍需独立验证。
- **A1** 旧代码两处入口模拟缺少地址，均首先记录 `lease`，两项失败。原控制器缺少本地地址的错误用例通过。接入后同组 3 项通过。
- **A2–A5、B1–B4、C1–C4** 新增文件 `tests/test_motion_network.py` 45 项通过。验证同卡双网段、已配专用卡、十次重查只追加一次、断线时已配置但未发布的服务、掩码和路由冲突、网卡替换、撤销归属、等待授权中关闭、两处会话及正式批次入口、绑定错误与反馈超时。测试使用内存适配器和本地系统只读检查。macOS AppleScript 授权语句经 `osacompile` 编译，真实快照与写入前摘要比对通过。没有向工位发送控制指令。
- **D1–D3** 现场待验。当前 Mac 的有线链路未激活。未执行管理员授权、真实地址追加和撤销、重启、控制器反馈与终端并行抓包。Windows 仅覆盖快照与命令构造，待在 Windows 上验收 UAC、网卡模式、地址状态和实机通信。

## 回归与构建

- 最终定向回归覆盖 `test_motion_network`、`test_motion_platform_component`、`test_fixture_debug_workspace`、`test_production_configuration_workspace`、`test_production_workspace`、`test_settings_dialog`、`test_editions` 和 `test_application_icon`，184 项通过，耗时 173.17 秒。包括常规启动、`--production` 和配置恢复时的调用顺序。
- 翻译 `update` 和 `check` 通过，1,838 条消息。macOS 使用隔离目录调用 `scripts/build_editions.py`，保留仓库内原有同版本发布包。双版模型、打包身份、TOC 审计、签名验证和离屏启动冒烟通过。检查可执行文件内的 PYZ，用户版没有 M83 模块，运维版包含决策、系统适配和设置界面 3 个模块。离屏冒烟只确认程序启动、页面和收尾，未验证原生图形显示或系统提权交互。
- 客户设备切换性能对照。保持原测试 200 次切换、P95 ≤ 10 ms 和单次 ≤ 50 ms，在计时循环结束后打印结果。按原提交、工作区、工作区、原提交的顺序分别运行。原提交 `a4dfb94` 的 P95 / 最大值为 7.41 / 51.02 ms 和 10.03 / 67.85 ms，工作区为 8.80 / 46.63 ms 和 9.73 / 46.89 ms。工作区早一轮独立 pytest 也出现过 P95 14.04 ms。该测试直接构造主窗口，未调用启动网络服务的入口。原提交也可超限，现有证据不足以确定波动来源。保留原断言和失败记录。
- **全量回归保留失败**。执行 `PYTHONPATH=. .venv/bin/python -m pytest satellite_debug_tool/tests -q`，2,793 项通过，1 项失败，耗时 1,058.64 秒。唯一失败为 `test_two_endpoints_share_one_socket_route_once_and_switch_fixed_pages`，P95 10.26075 ms，门限 10 ms。该轮开始时 M83 已收集 33 项，后来新增的 12 项及收尾调整由最终定向回归覆盖。构建结束后使用原 pytest 命令单独运行该失败用例，1 项通过，耗时 4.59 秒。全量仍按原结果记录。
- **交付位置**。收尾调整后重新构建 macOS arm64 运维版，核对 12 份变更应用文件与构建输入字节一致，重新执行包审计和离屏冒烟。验证用应用位于本机 `build/M83/SatelliteTerminalManagerOps.app`，移动后 `codesign --verify --deep --strict` 通过。保留原版本号 1.9.18，构建身份沿用基线 HEAD，含本次未提交工作区修改，仅用于本机验证。测试与冒烟记录保存在 `build/M83/verification/`。本轮未安装、发布或推送。

## v1.9.19 发布前回归

- 对上轮超限的 200 次设备切换做函数计时。等待态每次递归重建 106 个字段，累计 0.256 秒。设备列表对两个未变更的行重复应用快照 400 次。两项新增断言在修正前均失败。
- 等待态复用无设备数据、全树冻结的空快照。设备行按快照内容和布局位置分别更新，选中态继续取自当前 endpoint。两项回归及原性能测试共 3 项通过。单独计时 200 次切换中位数 1.28 ms、P95 2.27 ms、最大 32.76 ms。保留原门限及上轮失败记录。
- v1.9.19 提交前全量回归 2,807 项通过，耗时 734.71 秒。翻译检查 1,838 条通过，compileall 和 git diff --check 通过。实机授权、网卡写入和摇摆台反馈仍按 D1–D3 待验。
