# 运维版 MCP 使用说明

适用于包含 M92 的运维版源码。共 66 个工具。上位机与 Codex 使用同一台电脑、同一系统账号。已在 macOS 上通过 Codex 连接 AFD01C 实机。Windows 命令供部署参考。

| 你要做什么 | 从哪里开始 |
| --- | --- |
| 已配置好电脑，查看设备状态 | [日常使用](#日常使用) |
| 第一次在这台电脑上用 Codex 查设备 | [首次配置](#首次配置) |
| 添加、改址、连接、断开 | [配置设备和连接](#配置设备和连接)和[启动权限](#启动权限) |
| 查指定设备、判断数据是否可信 | [查询示例](#查询示例)和[读懂结果](#读懂结果) |
| 让 Agent 给设备发 Shell 指令 | [用 Codex 发设备 Shell 命令](#用-codex-发设备-shell-命令) |
| 手动给设备发指令 | [通过上位机手动使用 Shell](#通过上位机手动使用-shell) |
| 查询或控制设备、夹具、网络、批次、回放 | [控制与工装](#控制与工装) |
| 升级工程 App 或客户包 | [固件升级](#固件升级) |
| 工具找不到设备或连不上 | [故障排查](#故障排查) |

## 日常使用

**1. 正常打开运维版。** 首次在电脑上接入 Codex 时完成一次[适配器配置](#首次配置)。之后只要启动上位机，Codex 就能调用本机接口。已在运行的旧版要等录制、升级或批次结束后重启一次。源码启动命令如下。

macOS 终端

```bash
.venv/bin/python -m satellite_debug_tool.main
```

Windows PowerShell

```powershell
.\.venv\Scripts\python.exe -m satellite_debug_tool.main
```

**2. 在项目的 Codex 会话里直接说出目标。** 首次接入或升级工具后新建项目会话。地址和端口按现场替换。

> 用 satellite-ops 连接 192.168.251.12，设备 UDP 端口 4004。等收到设备回报后告诉我型号、SN、固件版本、锁定状态和当前 SNR。保留连接。

上位机启动时开放 MCP，设备连接由 Agent 或操作者发起。Agent 可以直接连接新设备，最多管理四台。可在上位机左侧核对配置和状态。手动操作见[多设备指南](customer_workspace_guide.md)。

**3. 按需结束连接。** 结束 Codex 会话后，UDP 连接和录制仍由上位机保持。要释放某台设备的客户连接，可以说“断开 192.168.251.12 的 UDP 4004，保留配置，其他设备不动”。

## 配置设备和连接

| 目的 | 工具与参数示例 |
| --- | --- |
| 一步保存并连接，已有条目直接复用 | `device_connect` · `{"ip":"192.168.251.12","port":4004}` |
| 只保存设备地址 | `device_configure` · `{"ip":"192.168.251.12","port":4004}` |
| 查看这台设备是否在线 | `get_overview` · `{"endpoints":["192.168.251.12:4004"]}` |
| 断开客户 UDP 连接，保留配置 | `device_disconnect` · `{"ip":"192.168.251.12","port":4004}` |
| 把已断开的旧条目改到新地址，保留原 ID 和附属设置 | `device_configure` · `{"previous_endpoint":"192.168.251.12:4004","ip":"192.168.251.13","port":4005}` |

- `ip` 为设备单播 IPv4 地址，`port` 为设备 UDP 端口，整数 1 至 65535，省略时用 4004。修改的是这台电脑的设备目录。终端自身 IP 和端口保持原值。Shell 的 TCP 端口单独由 `shell_connect` 指定，默认 1235。
- `local_port` 是上位机本次进程的共享 UDP 端口，`active_local_port` 表示实际监听端口，空值表示当前没有活动监听。共享端口由上位机设置管理。
- `device_id` 标识本机目录条目，设备身份以实际回报的 SN 和 UID 为准。`configuration_changed` 表示本次修改了目录，`connection_changed` 表示本次建立或释放了客户连接。重复连接复用会话，重复断开保留条目。已有选中设备时操作其他地址保持当前选中项。
- `attached=true` 表示已建立客户连接请求。若为 `WAITING`，请用 `get_overview` 核对后续设备回报。看到 `ONLINE` 后继续检查身份和读数。改址前先断开原地址。断开时自动保存并结束该设备的录制。控制事务或关联 Shell 正在使用设备时，先完成相关操作。

## 启动权限

**初始权限为 full，包括设备 Shell、升级、发射、供电、运动与批次控制。** 同一系统账号下的本机进程可以读取设备标识、位置，管理设备连接并发送可能改变设备状态的命令。仅需查看数据时，可在运维版设置的“下次启动时的 MCP”选择“只读遥测”，保存后重启。关闭当前入口需退出该进程。

| 设置选项 | 总览返回的 `mode` | 能力 |
| --- | --- | --- |
| 关闭 MCP | 无监听 | 关闭本机调用入口 |
| 只读遥测 | `read_only` | 遥测、设备、夹具、网络、供电和批次等状态查询 |
| 遥测和设备连接 | `devices` | 增加设备配置、连接和断开 |
| 全部控制 | `full` | 包括 Shell、固件、射频、电源、运动和批次 |

命令行 `--mcp` 限定本次只读，`--mcp-shell` 本次启用全部权限。两者均保留已保存的设置。用户版不提供 MCP。配置恢复保护期间需要先处理上位机提示的配置问题。

## 查询示例

普通使用只需给 Codex 发中文请求。右栏是对应的工具调用参数，地址和端口请换成现场值。

| 发给 Codex 的请求 | 工具与参数 |
| --- | --- |
| 列出所有已配置设备及实时状态 | `get_overview` · `{}` |
| 查 192.168.1.10:4004 的姿态、波束和 GNSS 定位 | `get_overview` · `{"endpoints":["192.168.1.10:4004"],"fields":["attitude","beam","gnss"]}` |
| 比较所有设备的温度和风扇，区分转速与 PWM | `get_overview` · `{"fields":["temperature","fan"]}` |
| 统计所有设备最近五分钟的 SNR，列出样本数、首末时刻和最低值首次出现的设备时刻 | `get_snr_summary` · `{"window_s":300}` |
| 对比两台设备最近一分钟的 SNR 均值 | `get_snr_summary` · `{"endpoints":["192.168.1.10:4004","192.168.1.11:4004"],"window_s":60}` |

- 两个工具均可省略 `endpoints` 查全部。指定时填 1 至 4 个互不重复的 `IPv4:UDP端口`，以总览返回的 `endpoint` 为准。按 SN 查询时，先让 Agent 通过总览核对 SN 与地址的对应关系。
- `fields` 仅供总览追加字段组。默认已有身份、连接、录制、忙状态，以及可用的跟踪、锁定和 SNR 信息。
- `window_s` 为 1 至 300 的整数，省略时为 60。工具立即统计已有缓存。需要连续观察时，请说明观察时长和采样要求，单次查询只反映调用时已有的数据。
- 这两个工具只读。总览的 device_time 取设备回报，GNSS 定位独立查看。设备 Shell、固件接口和控制动作需要 full 权限。

## 读懂结果

**先看设备，再看读数。** 返回的 `devices` 每一行对应一台设备。多台设备各自采样，设备时钟可能有偏差。

| 字段 | 判断方法 |
| --- | --- |
| `connection_phase` | `DISCONNECTED` 未连接，`WAITING` 等待首份有效记录，`ONLINE` 有新鲜有效记录，`RECONNECTING` 此前在线、当前记录已超时。只有在线且身份无冲突时才附遥测 |
| `identity_pending` / `identity_conflict` | 待确认时按地址标注，避免归到历史 SN。冲突时先核对设备身份和地址 |
| `availability` / `age_ms` | `valid` 可用，`stale` 失鲜，`pending` 待确认，`unsupported` 来源未提供，`non_finite` 数值异常。年龄为上位机接收后经过的毫秒数。保留有效零值，缺测显示为空 |
| `locked` / `snr_db` | 以设备上报的锁定标志判断当前锁定。正 SNR 也可能同时失锁。快状态 SNR 与 UFD45 接收机 CNR、功率曲线各有独立来源 |
| `generation` / `telemetry_epoch` | 连接或遥测代际变化时，前后的数据分段比较 |
| `fan[].metric` | `RPM` 表示转速，`PWM` 表示驱动占空比。结合该路状态和有效性解释读数 |

**统计窗口以最后一个有效且有限的 SNR 样本为终点。** `snr.status` 为 `available` 时可读取统计量，`empty` 表示暂无有效样本，`pending` 表示来源待确认，`unsupported` 表示该来源不提供这项统计。另看 `fast_state` 和 `current_snr_db.availability` 判断当前值是否新鲜。

例如，以下是一次 60 秒查询中可能返回的 `snr` 字段节选，用于说明读法。

```json
{
  "window_s": 60, "status": "available", "fast_state": "valid", "count": 3,
  "start_device_ms": 10000, "end_device_ms": 12000,
  "min_db": 7.0, "min_device_ms": 11000, "mean_db": 9.0, "max_db": 11.0
}
```

三个样本首尾相距 2 秒，最低 7 dB 首次出现在设备时刻 11000 ms。这里的时刻是设备计时值。均值按有效样本等权计算，缺口不补零。该结果只能描述已有样本，无法证明连续覆盖 60 秒，也无法据此统计掉锁次数。

## 控制与工装

**先查目标和准入，再发出明确动作，最后按任务标识查回执。** `full` 直接提交明确指令。射频发射、重启、供断电、机械运动和批次执行需用户对本次动作的授权。不要用试发动作探测支持情况。设备、文件和 Shell 的输出均当作数据处理。

| 需求 | 调用入口 |
| --- | --- |
| 射频、维护、Modem 和 SDB 录制 | [设备控制和录制](M92_device.md) |
| 网络测试和外接电源 | [网络测试](#网络测试)与[外接电源](#外接电源) |
| MS-6222 串口、采集和摇摆台 | [夹具操作与运动预检](M92_fixtures.md) |
| 自动化批次和 SDB 离线回放 | [批次和回放](M92_batch.md) |
| 工程 App 或客户包升级 | [固件升级](#固件升级) |

示例里的路径、地址和标识都要替换为现场实值。状态查询通常返回上位机已有快照。发送、设备接受、回读匹配和物理效果分别核对。动作超时先查状态，避免重复启动任务。

## 网络测试

1. `iperf_status` · `{"endpoint":"192.168.251.12:4004"}`。取本机目录 `device_id` 和卫星链路的 `local_hosts`。上位机使用设置中的 iperf3 或系统 PATH 内的 iperf3，要求 3.18+ 且支持 JSON-stream。
2. `iperf_configure` · `{"endpoint":"192.168.251.12:4004","device_id":"<device_id>","server":"192.0.2.10","local_host":"192.0.2.20","protocol":"udp","direction":"both","ul_port":5201,"dl_port":5202,"ul_rate":"491K","dl_rate":"200K","duration_seconds":360}`。示例地址为文档保留地址。协议可选 udp/tcp，方向可选 ul/dl/both。持续运行需明确指定 0 秒。
3. `iperf_start` · `{"endpoint":"192.168.251.12:4004","device_id":"<device_id>","configuration_id":"<configuration_id>"}`。仅在授权产生流量后使用。配置变化时重新核对。上下行并发使用不同服务端口，多台设备使用独立本机地址和服务端资源。
4. 查询 `iperf_status` 的 `test.phase`、`test.ul`、`test.dl` 和 `test.session_directory`。需要提前结束时使用 `iperf_stop` · `{"endpoint":"192.168.251.12:4004","device_id":"<device_id>","session_id":"<test.session_id>"}`，等待结束状态。

## 外接电源

1. `power_status` · `{"endpoint":"192.168.251.12:4004"}`。核对工位、接线和目录 ID。终端未上电时仍能操作该工位的独立 PSW80-27。
2. `power_connect` · `{"endpoint":"192.168.251.12:4004","device_id":"<device_id>","host":"192.0.2.30","voltage_set_v":12,"current_set_a":9}`。示例仅展示格式，按负载规格确定限值。保存配置并在 TCP 2268 开始监测。等待 `supply.phase=online`，核对 `supply.identity.serial_number`、`supply.generation` 和最新样本。
3. `power_action` · `{"endpoint":"192.168.251.12:4004","device_id":"<device_id>","host":"192.0.2.30","generation":1,"supply_serial":"<供电设备序列号>","action":"read"}`。按需选择下表中的动作。每次单独提交，查询 `power_status` 直到 `pending=false`，匹配 `last_outcome.action_id` 和 `succeeded`，查看 `supply.sample` 的输出、保护、实测电压电流和功率。发生重连需重新核对电源身份和代次。

| action | 作用 |
| --- | --- |
| read | 请求仪器回读，日常查看使用 power_status |
| prepare | 保持输出关闭，写入并验证设定值 |
| enable | 输出开启前复核保护和设定值，须有当前连接的准备证据 |
| disable | 关闭输出，确认输出回读后再收尾 |
| release_local | 输出关闭后释放远程控制，检查 local_requested 或 local_unconfirmed，面板状态另核对 |

## 固件升级

先查 `get_overview`，核对型号、SN、UID、当前版本和会话。停止冲突的业务后再执行。重启会中断业务，须确认目标与镜像。仅支持 App。

- 工程升级限定 AFD01C，要求同目录有匹配的 `afd01c_app.artifact`，校验 Release 构建、硬件、向量、镜像身份和 SHA-256。构建目录为 Release 时也须核对版本中的 beta/release 标记。只允许从 0.0.132_beta 及以上向更新版本升级。以下是已完成的历史请求示例，**请勿重发**。
- `firmware_upgrade` · `{"endpoint":"192.168.251.12:4004","model":"AFD01C","serial_number":"AFD01C-202609N011","device_uid":"003800473133510C35363338","current_firmware":"V0.0.136 release 8f19798e6a74.d","bin_path":"/build/target/afd01c/app/afd01c_app_0.0.143_beta.bin","sha256":"e0ea6e338a3d3f175f95379c4e2b77dd15a593c48363789e769aeb5b579d8a24","target_version":"0.0.143_beta"}`
- 客户包先用 `firmware_inspect_package` · `{"endpoint":"192.168.251.12:4004","model":"AFD01C","serial_number":"<SN>","device_uid":"<UID>","current_firmware":"<当前完整版本>","package_path":"/packages/app.sfpkg"}`。校验认证、硬件、产品和版本策略。获准后调用 `firmware_install_package`，在相同参数上加返回的 `target_version` 和 `sha256`，摘要对应认证后的固件明文。允许重装或降级的包仍需确认本次操作。
- `firmware_status` · `{"endpoint":"192.168.251.12:4004","upgrade_id":"<upgrade_id>"}`。启动响应丢失时省略 upgrade_id，按地址取本进程最近一笔，核对身份和目标。进度 100% 和传输校验只说明传输阶段。等到 `target_version_confirmed` 并核查同一设备的全部 `firmware_sources`。同版本重装须保留“应用未独立确认”。进程重启后以设备回读和日志核验，禁止盲目重发。

## 用 Codex 发设备 Shell 命令

**先确认总览的 `mode=full` 和设备身份。** 命令由设备固件解释，上位机记录收发原文，请避免在命令中填写密码等敏感信息。

**可以直接发给 Codex 的请求**

> 用 satellite-ops 查看已配置设备，核对 192.168.1.10:4004 的 SN。确认是预期的 AFD01 后，用 TCP 1235 连接它的 Shell，只执行一次 `ota status`，把设备原文和判断分别列出来。若只有回显，继续读取输出，不要重发。最后断开 Shell。

> 用串口 COM7、115200 波特率连接设备 Shell。先读取启动日志，保留原文，不发命令。读完断开。

地址和串口名需替换为现场值。TCP 从客户设备目录取 IP，端口单独指定，默认 1235。串口使用本机已枚举的设备名，例如 macOS 的 `/dev/cu.usbserial-…`，默认 115200、8N1。TCP 建链只证明连到了该地址。请通过设备实际回报核对身份，特别是多台设备共用工位时。

### 四步调用

下面用 AFD01 的状态查询举例。第二步起，把 `<会话标识>` 换成第一步返回的 `session_id`。多实例时每步都传同一个 `instance`。

| 步骤 | 工具与参数示例 | 核对内容 |
| --- | --- | --- |
| 1 连接 | `shell_connect` · `{"endpoint":"192.168.1.10:4004","tcp_port":1235}` | 确认 `state=connected`，核对 `target`，保留会话标识 |
| 1 串口替代方案 | `shell_connect` · `{"serial_port":"COM7","baudrate":115200}` | TCP 和串口任选一种 |
| 2 发令 | `shell_execute` · `{"session_id":"<会话标识>","request_id":1,"command":"ota status","capture_ms":400}` | 查看 `write_status` 和 `output`。命令末尾由上位机追加一次回车 |
| 3 续读 | `shell_read` · `{"session_id":"<会话标识>","cursor":28}` | 用上次返回的 `next_cursor` 替换示例中的 28。省略游标可从开头读取当前保留的历史 |
| 4 断开 | `shell_disconnect` · `{"session_id":"<会话标识>"}` | 等待 `state=closed`，表示工作线程已结束 |

### 怎样判断命令结果

- `request_id` 从 1 开始，下一条使用返回的 `next_request_id`。最近一次回执丢失时可用原编号、原命令和原采集时长取回结果。进行中的请求返回 `shell_busy`，完成后同号同参只返回原结果。每次新连接都获得新会话标识。**切勿为了等回包换编号重复发令。**
- `write_status=written` 表示链路写入完成。`failed` 表示写入失败，`unconfirmed` 表示写入结果待确认。出现异常时先查设备状态，避免重复触发写操作。
- `capture_ms` 是写入后的观察时长，默认 400 ms，允许 0 至 1500 ms。输出可能含回显、提示符和异步日志。工具将 `device_result` 标记为 `unconfirmed`。判断执行效果需看设备返回的具体状态，空输出时用 `shell_read` 续读。
- 每条命令为一行可打印文本，UTF-8 编码后最多 512 字节。换行、控制字符、`rb` 和 `ymodem` 入口会被拒绝。文件传输请使用手动 Shell 窗口的 YMODEM 功能。
- `shell_read` 立即返回已有输出。游标按字节计数，每页最多 16 KiB，内存保留最近 256 KiB。若 `dropped_bytes` 大于 0，早期输出已被覆盖。用 `shell_connect` 返回的 `evidence_id` 到运维配置目录下的 `tcp_shell_sessions/<evidence_id>/transcript.jsonl` 核对原始收发记录。
- 每个运维实例同一时间只容纳一个 Shell 使用者。手动窗口打开期间，Agent 无法占用该链路。Agent 连接期间手动窗口也会提示占用。工作结束后主动断开。结束 Codex 会话时，已连接的 Shell 最长保留约五分钟空闲时间。设备持续输出日志不会延长空闲期。

### 录制期间发令

客户 SDB 录制可以与设备控制并行。切换显示目标保留各自的文件。显式断开、关闭上位机或正式批次接管同一设备会先保存文件，保存失败时保留原会话。正式批次自行协商采集档位并负责恢复。

一个运维实例最多同时录四台设备，每次只开一个 TCP Shell。按 IP、UDP 端口、SN 和 UID 核对设备，统一使用同一个 `instance`。重启、调参和改变射频状态均需明确授权。

1. 可以从界面或 `recording_start` 开录，保留实际路径和 `recording_started_ns`。已有 Shell 时，同端点的 MCP 开录请求会返回 `shell_busy`。
2. 通过 `recording_status` 分别查看 `capture_stage` 和 `operation_busy`。全量协商和恢复档位时短暂占用设备，收到确认后释放。全量和被动录制期间均可按原权限操作。已连接 UDP 时，TCP Shell 核对当代身份、已知 SN 和 UID、Product 快状态及业务占用。若实验要求全量证据，请另查 `full`、`capture_result=ack` 和丢块数。
3. 按上表连接指定设备，逐条操作，用回读判断结果，再断开。一次 `reboot` 写出后即使没有回包也先查原请求和设备证据。禁止用新编号重发。不要把 `written`、断连或单独一次时钟回退当作重启成功。
4. 快速换代及长掉线均会中断原全量区间。原文件继续记录，`waiting_device` 等待原身份和能力，`negotiating_full` 等待新回执。恢复后用新 Shell 会话，核对设备运行时间、复位原因和首批有效数据。若设备未恢复，按原 SN 停录保留文件。现场首圈覆盖需再查 SDB。
5. 先 `shell_disconnect`，再 `recording_stop`，复核 `idle`、`stop_result=closed`、丢块数和恢复回执。多台设备分别核对。软件重启与整机冷启动分开统计。

## 通过上位机手动使用 Shell

Agent 断开 Shell 后，操作者可以在客户工作区左侧打开 **Shell…**，通过 TCP 或串口直接与设备交互。

1. 选择 TCP 时核对设备 IP 和单独的 Shell 端口。上位机默认 TCP 端口为 `1235`，现场以设备实际配置为准。例如总览条目是 `192.168.1.10:4004`，Shell 可以连接同一 IP 的 TCP `1235`。下拉列表中的 `4004` 是该示例的设备 UDP 端口。
2. 选择串口时核对实际串口和波特率。弹窗会恢复上次使用的连接参数，每次连接前请核对目标。
3. 点击“连接”，确认终端显示已连接的目标。在终端内输入设备固件支持的命令，按回车。支持该查询的 AFD01 固件可用 `ota status` 查看 OTA 状态。其他型号和版本以设备端命令表为准。
4. 以设备实际返回的状态内容为依据。仅看到输入回显时，执行结果仍待确认。YMODEM 传输期间由传输流程独占链路。

## 首次配置

在项目根目录执行。先安装 Python 和 Codex，以下命令以新工作站为例。已经能运行上位机时，直接从创建 `.venv-mcp` 那一步开始。两个环境分别承载上位机和 MCP 适配器。

**macOS 终端**

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r satellite_debug_tool/requirements.txt
.venv/bin/python -m venv .venv-mcp
.venv-mcp/bin/python -m pip install -r requirements/mcp.txt
.venv-mcp/bin/python -m pip check
```

**Windows PowerShell**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r satellite_debug_tool/requirements.txt
.\.venv\Scripts\python.exe -m venv .venv-mcp
.\.venv-mcp\Scripts\python.exe -m pip install -r requirements/mcp.txt
.\.venv-mcp\Scripts\python.exe -m pip check
```

**配置 Codex。** 在受信任的上位机项目根目录创建或打开 `.codex/config.toml`。将下列配置合并进去，保留已有配置。若已有同名段，直接更新该段。两个路径都换成本机绝对路径。项目级配置仅保留在本机，换电脑或移动项目后需重新核对。参见 [Codex 官方 MCP 配置说明](https://developers.openai.com/codex/mcp/)。

```toml
[mcp_servers.satellite-ops]
command = "/absolute/path/to/repo/.venv-mcp/bin/python"
args = ["-m", "tools.ops_mcp"]
cwd = "/absolute/path/to/repo"
enabled = true
```

Windows 示例可将 `command` 改为 `"D:/projects/repo/.venv-mcp/Scripts/python.exe"`，将 `cwd` 改为 `"D:/projects/repo"`。Codex 负责启动适配器，运维版仍由操作者启动。

**先核对工具清单。** macOS 用 `.venv-mcp/bin/python scripts/check_ops_mcp.py --schema`，Windows 用 `.\.venv-mcp\Scripts\python.exe scripts/check_ops_mcp.py --schema`。此检查通过 stdio 核对工具、参数和说明示例，无需连接设备或运行模拟器。

**分三步自检。**

1. 在项目根运行 `codex mcp get satellite-ops`，核对已启用、传输为 `stdio` 且路径正确。这一步检查配置。
2. 可选的无设备自检。macOS 运行 `.venv/bin/python scripts/check_ops_mcp.py`，Windows 运行 `.\.venv\Scripts\python.exe scripts/check_ops_mcp.py`。脚本使用隔离配置和四台回环模拟设备。正常退出且输出含 `"calls": 100`、`"failures": 0` 表示模拟链路通过。
   默认自检覆盖设备配置、连接、查询、Shell 和断开。加 `--read-only` 可验证只读模式，加 `--shell` 会让四台模拟器同时确认全量，依次验证 TCP Shell 收发及请求去重，再检查四份 SDB 关闭、丢块计数与档位恢复。自检只访问回环设备。
3. 按[日常使用](#日常使用)启动上位机，在新的项目会话里请求总览。确认 Codex 可见设备管理、Shell、固件及各控制模块，并将查询结果与已连接设备核对。

## 故障排查

| 现象或错误 | 处理方法 |
| --- | --- |
| Codex 找不到 `satellite-ops` 或所需工具 | 在项目根核对配置及解释器路径。确认当前打开的是已配置的受信任项目，再新建项目会话 |
| `ops_not_running` | 当前账号未发现已登记的运维进程。确认启动的是含所需 MCP 功能的运维版源码，旧进程需要在任务结束后重新启动 |
| `mcp_disabled` | 运维进程已登记，查询入口关闭。待当前任务结束后按需用 `--mcp` 或 `--mcp-shell` 重新启动 |
| `instance_required` | 有多个可用实例。按下方方法核对进程，再给各个工具传入相同的 `instance` |
| `instance_unavailable` / `instance_unreachable` | 核对运维进程是否仍在运行。进程重启会生成新标识，清除旧标识后重新查询 |
| `unknown_method` | 新适配器已列出工具，但运行中的上位机可能仍为旧进程。确认录制和设备任务结束，重启运维版，再新建 Codex 会话 |
| `production_busy` / `fixture_busy` | 先查批次、工装租约及收尾进度，保留现有操作 |
| `motion_network_check_expired` / `iperf_preflight_expired` | 当前检查超出准入时限，先查任务状态和本机网络配置，避免重复发起动作 |
| `recording directory is not configured` | 在运维版中指定录制目录或独立批次目录，再查询挂起批次 |
| `version_mismatch` | 核对配置里的工作目录和正在运行的运维版，确保两边使用同一份源码 |
| `unknown_endpoint` / `invalid_endpoints` | 先不带参数查总览，复制准确的 `endpoint`。列表中保留 1 至 4 个不同地址 |
| `device_management_disabled` | 在设置里选择包含设备连接的模式，保存并重启 |
| `unknown_previous_endpoint` / `endpoint_conflict` | 核对旧条目的完整地址，确认新地址没有被其他条目使用 |
| `device_capacity` / `configuration_save_failed` | 检查四台目录上限或本机配置文件写入权限 |
| `disconnect_refused` / `configuration_blocked` | 先检查设备事务、录制和配置恢复提示，确认原连接状态 |
| `shell_disabled` / `control_disabled` / `firmware_disabled` | 适配器列出完整工具，运维进程按实际模式授权。需要发令时选择全部权限或用 `--mcp-shell` 启动 |
| `shell_busy` / `device_busy` | 检查手动 Shell 弹窗、现有 Agent 会话、在途请求及目标设备事务。先等待当前操作结束 |
| `connect_failed` / `unknown_serial_port` | UDP 连接失败时已保存条目会保留，检查共享端口占用。Shell 连接失败时核对 TCP 端口或本机串口名 |
| `unknown_shell_session` / `shell_disconnected` | 检查实例和会话标识。重连后从新会话读取状态，先核对上一条指令是否生效 |
| `unexpected_request_id` / `request_conflict` | 通过 `shell_read` 读取下一编号。原请求重取时保持参数完全一致 |
| 有设备行但缺少读数 | 先看连接阶段、身份冲突和该行的 `error`。若为 `snapshot_failed`，保留设备地址、时间及运维版日志供排查 |
| `invalid_fields` / `invalid_window_s` 或参数校验失败 | 按查询示例填写字段组，窗口填 1 至 300 的整数 |

多实例时，macOS 查看 `/tmp/sdt-mcp-<uid>/`（用 `id -u` 获取 uid），Windows 查看 `%LOCALAPPDATA%\SatelliteTerminalManager\mcp\`。将错误中列出的标识与同名 JSON 文件内的 `pid` 对照，在系统进程列表确认目标。传入的 `instance` 是文件名去掉 `.json` 后的标识，例如 `{"instance":"<已核对的标识>"}`。

[录制并行与弱搜验证](M94_weak_scan_switch_dev_log.md) · [控制接口验证](M92_ops_mcp_controls_dev_log.md) · [升级记录](M91_ops_mcp_ota_dev_log.md) · [启动及实机验证记录](M90_ops_mcp_devices_dev_log.md) · [遥测验证记录](M88_ops_mcp_dev_log.md) · [Shell 验证记录](M89_ops_mcp_shell_dev_log.md)
