# DEBUG设备协议接口规范 v2

## 文档信息

| 项目 | 内容 |
|------|------|
| 协议版本 | v2.0 |
| 上一版本 | v1.0（`DEBUG设备协议接口规范.md`） |
| 发布日期 | 2026-04-16 |
| 最近修订 | 2026-10-10（AFD01D 产品注册合同；帧格式未变） |
| 兼容设备 | 任意实现本规范的 `device_type=0x0D` 设备（当前有 afd01 / afd01a / afd01b2 / afd01c / afd01d / esa01 / ufd45，后续新型号无需改协议） |
| 适用上位机 | 实现 DEBUG protocol v2 及相应产品扩展的 `satellite_debug_tool` |

---

## 1. 版本变更摘要

相对 v1 的核心变化：

| 变化 | 动机 |
|------|------|
| 数据通道改为 **ID 寻址**，通道名通过一次性 `CHANNEL_DEFINE` 定义 | 单帧带宽从 ~300B 降至 ~110B（16通道），下位机 SPI/UDP 压力降至 1/5 |
| 新增 **状态字** 帧（`STATE_REPORT`），支持 BOOL / ENUM 离散量 | 锁星、GPS_FIX、PLL_LOCK 等原本丢弃的离散量可上报 |
| 新增 **事件** 帧（`EVENT_REPORT`），带 event_id + level + 可选文本 | 状态切换、错误等一次性事件单独通道，上位机可图形化标注 |
| 新增 **心跳** 帧（`HEARTBEAT`），含 CPU 负载 / 剩余堆 | 上位机可检测链路健康和下位机健康 |
| 新增 **META_INFO** 帧，启动时交换协议版本、固件版本、硬件型号 | 上位机据此做**设备自适应**，不同型号可各自一套通道/状态/事件 |
| 扩展 `CONTROL` 子命令（用户标记、请求重发定义、设置采样率、切换模式） | 双向调试能力 |
| CRC / 帧头 / 帧尾 / 设备类型 **保持不变** | 兼容现有 FrameReceiver 状态机骨架 |

**核心设计原则（v2 新确立）**：

> **协议与具体设备完全解耦**。通道、状态字、事件的 ID、名称、单位、分组、枚举值——
> **全部**由下位机通过 DEFINE 帧自描述。协议规范只定义**编码格式**，不规定"哪个 ID 必须是什么含义"。
> 这样 afd01 / afd01a / afd01b2 / afd01c / afd01d / esa01 / ufd45 / 未来新型号各自发各自的表，上位机可按自描述 Debug profile 呈现。
> 客户 Product Service、OTA 和试产准入仍必须使用显式注册的产品身份、协议版本和能力合同，不能从 Debug profile 名称推断。

**兼容性**：v2 **完全取代 v1**，上下位机同步切换（本项目决定放弃 v1 兼容层以简化代码路径）。设备启动即发 `META_INFO`，上位机校验 `protocol_ver == 0x02`，否则断连并提示升级固件。

---

## 2. 物理层与传输层

同 v1：

- **UDP**（当前已登记设备的常用实现）：端口 4004
- **串口**：115200 bps，8N1
- 字节序：**小端（Little Endian）**

建议上位机同时打开 UDP 与串口，任一路收到 `META_INFO` 即完成握手。

---

## 3. 通用帧格式（不变）

```
┌────────┬──────────┬──────────┬──────────┬────────┬────────┬────────┐
│  帧头   │ 设备类型  │ 命令类型  │ 数据长度  │  数据  │  CRC   │  帧尾  │
│ 2字节   │ 1字节     │ 1字节     │ 2字节    │ 可变   │ 2字节   │ 1字节  │
│ AA 55   │ 0D       │ 01..36*  │ 小端序   │        │ 小端序  │ EE    │
└────────┴──────────┴──────────┴──────────┴────────┴────────┴────────┘
```

`*` 命令空间分段分配：通用 Debug/GNSS/Tracking/INS 工程流为 `0x01..0x12`，Product Service（AFD01 / AFD01A / AFD01B2 / AFD01C / AFD01D / ESA01 / UFD45）为
`0x20..0x2F`。AFD01 系列和 UFD45 另有可选周扫时长 `0x35`、设备监测 `0x36`、弱信号搜星回读 `0x37`、设备时间 `0x38` 和阵面指向 `0x39`，UFD45 极化报告为 `0x33..0x34`。
XESA01 和 UFD45 Orbit 为 `0x30..0x31`。中间保留值以命令表为准。

CRC16-CCITT（poly=0x1021, init=0xFFFF），计算范围：帧头起至数据末尾（不含 CRC 和帧尾）。

`DATA` 段最大长度：**1536 字节**。早期 v2 版本按 512 字节设计，后续曾上调到 1024 字节以兼容 esa01 27 路 `CHANNEL_DEFINE` 长帧；现统一以 1536 字节作为上位机接收与协议测试上限。afd01 / ufd45 等旧设备继续发送较短帧时仍兼容。

> 下位机调整点：若设备端支持 1536 字节 DATA 长帧，`DEBUG_MAX_FRAME_LENGTH` 应按 **至少 1548 字节** 预留。这是 `MAX_DATA_LENGTH + 12` 的保守缓冲值；实际线上帧固定开销为帧头 2 B、设备类型 1 B、命令 1 B、长度 2 B、CRC 2 B、帧尾 1 B，合计 9 B，最大实际 wire 长度为 1545 B。

---

## 4. 命令类型总览

| Cmd | 名称 | 方向 | 触发 | 典型频率 |
|-----|------|------|------|----------|
| 0x01 | `DATA_REPORT`      | D→H | 周期 | 50~100 Hz |
| 0x02 | `COMMAND_RESPONSE` | D→H | 响应上位机控制 | 按需 |
| 0x03 | `CONTROL`          | H→D | 上位机控制 | 按需 |
| 0x04 | `META_INFO`        | D→H | 启动/请求时 | 一次 |
| 0x05 | `CHANNEL_DEFINE`   | D→H | 启动 + 周期 | 0.2 Hz |
| 0x06 | `STATE_DEFINE`     | D→H | 启动 + 周期 | 0.2 Hz |
| 0x07 | `EVENT_DEFINE`     | D→H | 启动 + 周期 | 0.2 Hz |
| 0x08 | `STATE_REPORT`     | D→H | 状态变化 或 周期 | 5 Hz |
| 0x09 | `EVENT_REPORT`     | D→H | 事件触发 | 按需 |
| 0x0A | `HEARTBEAT`        | D→H | 周期 | 1 Hz |
| 0x0B | `PARA_TABLE_REPORT`| D→H | 参数表请求响应 | 按需 |
| 0x0C | `PROFILE_SEMANTICS`| D→H | 启动 + 周期 / 请求 | 0.2 Hz |
| 0x0D | `GNSS_SKY_REPORT`   | D→H | GSV 完整 talker 快照 | 约 1 Hz |
| 0x0E | `GNSS_CNR_REPORT`   | D→H | RANGECMPB 逐信号 C/N₀ 分片 | 约 1 Hz |
| 0x0F | `GNSS_SAT_REPORT`   | D→H | MG902 NAV-SAT 分片 | 约 1 Hz |
| 0x10 | `GNSS_SIGNAL_REPORT`| D→H | MG902 NAV-SIG 分片 | 约 1 Hz |
| 0x11 | `TRACKING_SIMULATION`| H→D | Debug Tracking 场景仿真 | 50 Hz / 按需 |
| 0x12 | `INS_TRACE` | D→H | 原始输入、内部 ESKF 与 RF 观测工程录制 | 按新输入 / 20 Hz |
| 0x20 | `SERVICE_IDENTITY` | D→H | 产品身份 | 接入时 + 0.2 Hz |
| 0x21 | `SERVICE_FAST_STATE` | D→H | 客户实时状态 | 默认 10 Hz，可配 1~20 Hz |
| 0x22 | `SERVICE_SLOW_STATE` | D→H | 位置/RF 回读 | 1 Hz |
| 0x23 | `SERVICE_COMPONENT_HEALTH` | D→H | 部件健康 | 1 Hz |
| 0x24 | `SERVICE_CAPABILITIES` | D→H | 控制能力 | 接入时 + 0.2 Hz |
| 0x25 | `SERVICE_CONTROL_REQUEST` | H→D | 类型化客户控制 | 按需 |
| 0x26 | `SERVICE_CONTROL_RESPONSE` | D→H | 带 request_id 的精确响应 | 按需 |
| 0x27 | `SERVICE_LINK_DETAIL` | D→H | Modem、本振和卫星信息 | 1 Hz |
| 0x28 | `SERVICE_RF_LOCK_STATUS` | D→H | 时钟/收发本振锁定 | 与快速状态同频 |
| 0x29 | `SERVICE_HARDWARE_IDENTITY` | D→H | MCU UID 与实际 MAC | 接入时 + 0.2 Hz |
| 0x2A | `SERVICE_NAV_SOURCE_INFO` | D→H | 导航源角色与外部 INS 能力 | 接入时 + 0.2 Hz |
| 0x2B | `SERVICE_EXTERNAL_INS_DIAGNOSTICS` | D→H | 已配置外部 INS 的类型化诊断 | 1 Hz |
| 0x2C | `SERVICE_MOUNT_STATUS` | D→H | 设备安装姿态、期望/读回 RBV | 接入时 + 1 Hz |
| 0x2D | `SERVICE_RECEIVER_SIGNAL` | D→H | UFD45 接收量、质量与采样龄期 | 订阅期间 |
| 0x2E | `SERVICE_MANUAL_GEO_STATUS` | D→H | UFD45 手动 GEO 目标、调谐与发射证据 | 订阅期间 |
| 0x2F | `SERVICE_RF_ACTUATION` | D→H | 阵面开关写出证据和执行结果 | 订阅期间 |
| 0x30 | `ORBIT_REQUEST` | H→D | TLE 目录、预测、选星和上传请求 | 按需 |
| 0x31 | `ORBIT_REPORT` | D→H | 带 request_id 的 Orbit 分页响应/确认 | 按需 |
| 0x33 | `SERVICE_RX_BEAM_POLARIZATION` | D→H | UFD45 接收阵面极化写出证据 | 订阅期间 |
| 0x34 | `SERVICE_TX_BEAM_POLARIZATION` | D→H | UFD45 发射阵面极化写出证据 | 订阅期间 |
| 0x35 | `SERVICE_GLOBAL_SWEEP` | D→H | AFD01 系列和 UFD45 的 360° GLOBAL 名义扫描时长 | 接入时 + 1 Hz |
| 0x36 | `SERVICE_DEVICE_MONITOR` | D→H | 设备温度通道能力与风扇状态 | 接入时 + 1 Hz |
| 0x37 | `SERVICE_WEAK_SCAN` | D→H | 弱信号辅助搜星开关、请求结果及粗扫周期 | 就绪后 1 Hz |
| 0x38 | `SERVICE_DEVICE_TIME` | D→H | 软件时钟授时状态、UTC 与生效时区偏移 | 常规订阅 1 Hz |
| 0x39 | `SERVICE_BEAM_POINTING` | D→H | RX/TX 阵面写出角度和可选 PA_EN | 随快状态 |

**定义帧（0x04/0x05/0x06/0x07/0x0C）**：下位机启动后立刻全量发送，之后每 5 秒重发一次（处理 UDP 丢包 / 上位机后接入）。上位机也可主动 `CONTROL` 请求重发。`PROFILE_SEMANTICS` 是 M13 扩展帧，不参与握手 ready 判定；旧上位机可忽略，旧下位机缺失时上位机按名称 fallback。

---

## 5. 命令详细定义

### 5.1 `DATA_REPORT` (0x01) — 数据通道上报

**用途**：连续物理量（姿态、SNR、指向角、PID 中间量等）。

**DATA 段格式**：

```
timestamp      uint32      设备启动后毫秒数
channel_count  uint8       本帧携带的通道数 (1~64)
channel[N]     { uint8 channel_id; float32 value; }   每条 5 字节
```

**帧长估算**：`9 + 4 + 1 + 5×N + 2 + 1 = 17 + 5N`。N=64 时 337 字节；100 Hz 时 33.7 KB/s。

**下位机实现建议**：
- 按 `channel_id` 自增顺序一次打包全部通道，避免分帧
- 某通道数据暂无（如 trace 未启动）时可整帧不发，不要发 nan

### 5.2 `COMMAND_RESPONSE` (0x02) — 命令响应

同 v1。

```
code     uint8      响应码（见 §6）
msg[]    utf8       可选，最长 63 字节
```

当 Profile 声明 `command_response_context` 能力时，参数响应在成功和失败时都必须
携带可归属上下文：`PARA_SET=<name>` 或 `PARA_RESET=<result>`。上位机只消费与
当前参数事务匹配的响应；Debug、OTA、其他参数或无上下文响应不能结束当前事务。

### 5.3 `CONTROL` (0x03) — 上位机控制（H→D）

**v2 扩展为子命令结构**：

```
sub_cmd   uint8
payload   bytes      长度由 sub_cmd 决定
```

**子命令表**：

| sub_cmd | 名称 | payload | 说明 |
|---------|------|---------|------|
| 0x01 | `DEBUG_ENABLE`         | `bool (1B)`                | 开/关 Debug 总输出 |
| 0x02 | `REQUEST_META_INFO`    | —                          | 请求重发 0x04 |
| 0x03 | `REQUEST_CHANNEL_DEFINE`| —                         | 请求重发 0x05 |
| 0x04 | `REQUEST_STATE_DEFINE` | —                          | 请求重发 0x06 |
| 0x05 | `REQUEST_EVENT_DEFINE` | —                          | 请求重发 0x07 |
| 0x06 | `USER_MARK`            | `u16 mark_id + u8 len + utf8 text` | 上位机打标记，下位机以 EVENT_REPORT(event_id=0xFFFF) 回传，用于曲线对齐 |
| 0x07 | `SET_SAMPLE_RATE`      | `u16 hz`                   | 设置 DATA_REPORT 频率（5~200Hz），超范围下位机拒收并 resp=PARAM_ERROR |
| 0x08 | `SET_TRACE_MODE`       | `u8 mode`                  | 切换跟踪模式，mode 定义同固件 `trace_mode_t` |
| 0x09 | `CHANNEL_ENABLE_MASK`  | `u32 bitmask_lo + u32 bitmask_hi` | 仅上报置位通道（节省带宽） |
| 0x0A | `RESET_STATS`          | —                          | 复位下位机统计（丢包、错误计数等） |
| 0x0B | `REQUEST_PARA_TABLE`   | —                          | 请求参数表，设备以 `PARA_TABLE_REPORT` 响应 |
| 0x0C | `PARA_SET`             | `name_len + name + value_len + value` | 设置参数 |
| 0x0D | `PARA_RESET`           | —                          | 恢复参数默认值 |
| 0x0E | `OTA_BEGIN`            | `file_size u32 + name_len + filename` | OTA 开始 |
| 0x0F | `OTA_DATA`             | `seq u16 + chunk[1..1021]` | OTA 数据块；chunk 上限固定为 1021 B，不随 DEBUG 长帧上限变化 |
| 0x10 | `OTA_END`              | `crc32 u32`                | OTA 结束校验 |
| 0x11 | `OTA_ABORT`            | —                          | OTA 中止 |
| 0x12 | `DEVICE_REBOOT`        | —                          | 请求设备重启 |
| 0x13 | `REQUEST_PROFILE_SEMANTICS` | —                      | 请求重发 `PROFILE_SEMANTICS` |
| 0x14 | `MODEM_POWER`          | `action u8 + request_id u32 LE` | 控制 Modem 供电引脚，见 §5.3.1 |

`OTA_DATA` 的 payload 为 2 B 序号加 1..1021 B 数据块；当前上位机通常按 512 B 分片，最后一片可更短。
1021 B 是独立于 `MAX_DATA_LENGTH=1536` 的兼容上限，不得因长帧能力自动增大。
`seq` 是 `u16`，单次传输最多 65536 片；按当前 512 B 分片时，上位机允许的镜像上限为
33,554,432 B。选包阶段必须拒绝超限镜像，编码层必须拒绝超出 `0..65535` 的序号。

Device OTA 的 `COMMAND_RESPONSE` 上下文分别为 `OTA_BEGIN=...`、`OTA_DATA=<seq>` 和
`OTA_END=...`。上位机只消费当前阶段且序号匹配的响应；迟到的参数、Debug 或其他
OTA 阶段响应不能结束当前事务。`OTA_END=VERIFIED` 只证明传输镜像已在设备端通过
完整性校验；上位机仍必须将回机身份与目标固件版本分别确认。

AFD01 系列 `0.0.130_beta` 及更早版本曾返回 `OK`、`dup OK`、`OK, rebooting`。客户侧
上位机只在已认证解密的客户包、已注册 AFD01 系列身份且当前固件明确早于 `0.0.131_beta` 时，
按当前 stop-and-wait 阶段解释这些精确文本。`0.0.131_beta` 是上下文响应合同的首个
正式版本；该版本及以后、原始工程 BIN、未知型号或未知版本均只使用正式合同。

#### 5.3.1 `MODEM_POWER` (0x14) — Modem 供电控制

当前实现适用于在本次设备会话内报告 `modem_power_control=1` 的 AFD01B2/C/D App。
上位机可发送 `REQUEST_PROFILE_SEMANTICS` 查询能力。该能力和请求独立于工程采集开关。

请求 `DATA` 固定为 6 字节，依次为 `0x14`、`action` 和小端 `request_id`。请求编号范围为
`1..0xFFFFFFFF`。动作 `1` 重启 Modem，`2` 上电，`3` 断电。

设备使用 `COMMAND_RESPONSE (0x02)` 回复，`code` 见 §6。消息为 ASCII
`MODEM_POWER=<request_id>,<action>,<phase>,<gpio>`，以 GPIO 字符结束。编号为 8 位大写
十六进制，动作是十进制。格式错误的请求在可提取编号和动作时也携带上述上下文。

| 阶段 | `code` | `gpio` | 含义 |
| --- | --- | --- | --- |
| `LOW` | `SUCCESS (0)` | `0` | 重启已读回 PD6 低电平，等待恢复上电。 |
| `DONE` | `SUCCESS (0)` | 重启或上电为 `1`，断电为 `0` | 设备已执行请求并读回目标 PD6 电平。重启在保持低电平至少 5 秒后恢复。 |
| `REJECTED` | `PARAM_ERROR (2)`、`BUSY (3)`、`NOT_SUPPORTED (5)`、`STATE_NOT_ALLOWED (6)` | `?` | 设备拒绝请求，GPIO 状态未知。 |
| `FAILED` | `INTERNAL_ERROR (4)` | 实际读回的 `0` 或 `1`，无法读回为 `?` | 执行后读回电平与该步骤的目标不一致，或读回失败。 |

示例请求 `AA 55 0D 03 06 00 14 01 EF CD AB 89 1B A3 EE` 发起编号 `89ABCDEF` 的重启。
设备先回复 `MODEM_POWER=89ABCDEF,1,LOW,0`，恢复 PD6 后回复
`MODEM_POWER=89ABCDEF,1,DONE,1`。

设备在本次固件运行中保留进行中的操作和最近 8 个已受理的 DEBUG 请求结果。记录内的
相同编号和动作沿用该操作，回复已产生的阶段或终态。记录内相同编号与不同动作返回
`PARAM_ERROR`。运行中的重启和手工维护入口共享同一操作槽，冲突请求返回 `BUSY`。

上位机按 UDP 端点、会话及设备身份代际、请求编号和动作关联回执。设备切换、断线或
身份代际变更后，以新会话的能力报告重新准入。`LOW` 用于呈现复位进度，匹配的 `DONE`
直接确认设备完成请求。回执沿用 AFD01 单逻辑上位机 DEBUG UDP
回包路径。上位机在超时后显示结果待确认，后续请求由操作员主动发起。GPIO 读回证明 PD6
电平。供电轨和 Modem 恢复通信分别以现场测量和通信证据确认。

### 5.4 `META_INFO` (0x04) — 元信息

**DATA 段格式**：

```
protocol_ver   uint8          本协议版本号（v2 = 0x02）
fw_ver_len     uint8
fw_ver         utf8            固件版本字符串，如 "afd01-1.3.2"
hw_type_len    uint8
hw_type        utf8            硬件型号字符串，如 "afd01"
device_sn_len  uint8
device_sn      utf8            设备序列号
```

**触发**：上电/启动后发 1 次；上位机可通过 `CONTROL.REQUEST_META_INFO` 再请求。

### 5.5 `CHANNEL_DEFINE` (0x05) — 数据通道定义表

**用途**：一次性告诉上位机每个 `channel_id` 的名称、单位、分组、显示范围。之后 `DATA_REPORT` 只发 ID，大幅省带宽。

**DATA 段格式**：

```
table_ver      uint8          表版本号，固件内常量，内容变化时递增
channel_count  uint8
channel[N]:
    channel_id   uint8         0..63
    data_type    uint8         0x01=float32 (v2 唯一支持)
    group_id     uint8         Y 轴分组 ID（上位机分离绘制）
    flags        uint8         bit0=default_visible; bit1=critical（Dashboard 必显）
    name_len     uint8
    name         utf8          通道名，最大 31 字节
    unit_len     uint8
    unit         utf8          单位，如 "dB" "°" "m"，最大 15 字节
    display_min  float32       建议显示下界
    display_max  float32       建议显示上界
```

**group_id 约定**（推荐）：

| group_id | 含义 | 建议 Y 轴 |
|----------|------|-----------|
| 0 | 姿态角 | -180° ~ 180° |
| 1 | 波束指向 / 天线角 | 0 ~ 360° |
| 2 | 信号质量 | 0 ~ 60 dB |
| 3 | PID / 误差 | 自动 |
| 4 | 位置 / GPS | 自动 |
| 5 | 其它 | 自动 |

**容量边界**：注册 ID 范围为 0..63；整张定义表必须放入 1536 字节 DATA 段。
条目大小随名称和单位长度变化，设备 profile 注册后必须验证序列化结果非 0。当前 AFD01
31 个已注册通道的定义表约 774 字节。

### 5.6 `STATE_DEFINE` (0x06) — 状态字定义表

**用途**：定义离散状态量，上位机用指示灯 / 标签显示。

**DATA 段格式**：

```
table_ver    uint8
state_count  uint8
state[N]:
    state_id   uint8
    state_type uint8        0=BOOL, 1=ENUM
    flags      uint8        bit0=critical (Dashboard 必显); bit1=inverse（正常=0 时显红）
    name_len   uint8
    name       utf8
    enum_count uint8        BOOL 时为 0；ENUM 时为选项数
    enum[M]:                仅 ENUM 类型
        value          uint8
        level          uint8     0=INFO(绿), 1=WARN(黄), 2=ERROR(红), 3=NEUTRAL(灰)
        name_len       uint8
        name           utf8       如 "SCAN_GLOBAL", "LOCK"
```

**注意**：状态字 ID 和含义由**下位机自定**，不同设备型号（afd01 / ufd45 / ...）可以有完全不同的状态字集合。上位机通过 `META_INFO.hw_type` 识别设备类型，按 DEFINE 表动态渲染 UI。附录 §8 给出 afd01 参考实现（**仅作示例，非协议强制**）。

当前 AFD01 `STATE_DEFINE` 序列化后为 1170 字节（包含完整 owner wire 枚举），属于 1024 字节
历史上限无法承载、但在
1536 字节上限内的典型 DEFINE 长帧；设备 profile 变化后仍必须以实际序列化长度校验。

### 5.7 `EVENT_DEFINE` (0x07) — 事件定义表

```
table_ver   uint8
event_count uint8
event[N]:
    event_id  uint16        ID 编码见 §8（按子系统分段）
    level     uint8          0=DEBUG 1=INFO 2=WARN 3=ERROR
    name_len  uint8
    name      utf8            "LOCK_ACQUIRED" "TLE_PARSE_FAIL" 等短名
```

### 5.8 `STATE_REPORT` (0x08) — 状态字上报

**触发策略**（下位机侧实现要点）：
- 任一状态字变化时 **立即上报** 该条
- 周期 1~5 Hz **全量重发** 一次（处理丢包，保证上位机重连后能拿到完整状态）

**DATA 段格式**：

```
timestamp    uint32
state_count  uint8
state[N]:
    state_id  uint8
    value     uint8         BOOL: 0/1;  ENUM: 枚举值
```

每条 2 字节，16 条全量 = 32 字节。

### 5.9 `EVENT_REPORT` (0x09) — 事件上报

**DATA 段格式**：

```
timestamp   uint32
event_id    uint16
payload_len uint8           0~200
payload     bytes           可选附加信息（UTF-8 文本或结构化数据）
```

**上报时机**：事件发生时立即上报；非周期性；同一事件 1 秒内不应重复上报（下位机做去重）。

**上位机处理**：
- 写入事件时间线
- 在曲线上画垂直标记（颜色随 level）
- 若 level≥WARN，闪烁状态栏

### 5.10 `HEARTBEAT` (0x0A) — 心跳

```
uptime_ms       uint32
cpu_load        uint8         0~100 %
free_heap       uint32        剩余堆（字节）
rx_frame_rate   uint16        从上位机收到的帧率（用于双向链路诊断）
tx_frame_rate   uint16        向上位机发送的帧率
reserved        uint32
```

上位机若 **3 秒未收到心跳**，应视为下位机断线。

### 5.11 `PROFILE_SEMANTICS` (0x0C) — Profile 语义扩展

**用途**：在不修改 `CHANNEL_DEFINE` / `STATE_DEFINE` 二进制格式的前提下，补充通道角色、状态角色、控制绑定和设备能力。上位机应优先使用本帧中的显式语义；缺失时继续按历史名称约定 fallback。

**兼容性**：

- 新上位机收到本帧后写入 profile JSON schema v2 / SDB header。
- 旧上位机遇到未知 `cmd=0x0C` 应忽略为 RawFrame。

**DATA 段格式**：

```
table_ver      uint8         语义表内容修订号，表内容变更时递增
channel_count  uint8
channel[N]:
    channel_id   uint8
    role_count   uint8
    role[M]:     uint8 len + utf8 role

state_count    uint8
state[N]:
    state_id             uint8
    role                 uint8 len + utf8 role
    control_subcmd       uint8      0=无控制绑定；非 0 时对应 CONTROL 子命令
    control_value_from   uint8      0=enum_value

capability_count uint8
capability[N]:
    name       uint8 len + utf8
    supported  uint8      0/1
```

首批推荐 role：

| 类型 | role |
|------|------|
| channel | `gps_lat`, `gps_lon`, `gps_alt`, `gps_num_sv`, `gps_speed`, `gps_cog`, `gps_vel_n`, `gps_vel_e`, `gps_vel_d`, `gps_cog_std`, `roll`, `pitch`, `yaw`, `internal_ins_yaw`, `antenna_az`, `antenna_el`, `target_az`, `target_el`, `snr`, `pointing_error` |
| state | `trace_mode`, `lock_flag`, `gps_fix`, `ins_status`, `ins_ready`, `internal_ins_state`, `internal_ins_yaw_reference`, `pll_locked`, `modem_connected` |
| capability | `parameters`, `ota`, `sample_rate`, `user_mark`, `channel_enable_mask`, `gnss_sky_report`, `gnss_cnr_report`, `modem_power_control` |

下位机只有在实际支持某控制子命令时，才应声明对应 `control_subcmd`；例如当前 debug core 尚未实现 `SET_TRACE_MODE` 时，应只声明 `trace_mode` role，不声明 control binding。

`modem_power_control` 在每份报告中最多声明一次，`supported=1` 时表示固件支持 §5.3.1。
上位机使用当前连接实际收到的能力声明。

内部 INS 航向必须与业务绝对航向分开：

- `yaw`：业务主输出；新固件仅在绝对航向有效时更新。
- `internal_ins_yaw`：内部滤波器实时航向，允许在无外部航向观测时作为相对航向显示。
- `internal_ins_yaw_reference`：`0=UNAVAILABLE`、`1=RELATIVE`、`2=ABSOLUTE`。上位机只有在
  `RELATIVE` 时才用 `internal_ins_yaw` 驱动诊断 3D；`ABSOLUTE` 优先使用业务 `yaw`。
- `ABSOLUTE` 表示滤波器已经建立过北向参考，不等同于当前仍有外部航向量测。来源失效后可继续
  惯性保持绝对参考；是否仍被外部修正应结合来源/退化状态判断。
- 旧 v2 固件没有该 state 时，上位机保持历史 `yaw` 绑定，不推断相对/绝对属性。

### 5.12 `GNSS_SKY_REPORT` (0x0D) — GSV 天空快照

```text
version          u8 = 1
timestamp_ms     u32 LE
talker           char[2]
total_visible    u8
satellite_count  u8
flags            u8          bit0=truncated
satellite[N]:
    prn             u16 LE
    elevation_deg   i8
    azimuth_deg     u16 LE
    snr             u8
    valid_flags     u8       bit0=elevation, bit1=azimuth, bit2=snr
```

该帧只承载 GSV 的天空位置与单值 SNR。它不得用于生成多个频点的伪 C/N₀。

### 5.13 `GNSS_CNR_REPORT` (0x0E) — RANGECMPB 逐信号 C/N₀

```text
version             u8 = 1
timestamp_ms        u32 LE
report_id           u16 LE
chunk_index         u8
chunk_count         u8
total_observations  u16 LE
observation_count   u8
flags               u8       bit0=source_truncated
observation[N]:
    system             u8
    prn                u8
    signal_type        u8
    cn0_dbhz           u8
    tracking_state     u8
    lock_flags         u8    bit0=phase, bit1=code, bit2=prn, bit3=primary
    glo_freq_channel   u8    非 GLONASS 为 0xFF
```

- 每片最多 128 条，完整 report 最多 256 条，因此当前 `chunk_count` 最大为 2。
- 上位机必须按 `(timestamp_ms, report_id)` 隔离分片；新 report 到达时丢弃未完成旧 report，晚到的旧时间戳分片不得反向覆盖新 report。
- C/N₀ 是设备从 RANGECMPB 恢复后的整数 dB-Hz，不再缩放，也不从 GSV SNR 换算。
- 协议版本仍为 `0x02`。旧上位机把 0x0D/0x0E 当 RawFrame 忽略；它们与 CONTROL 内同值子命令互不冲突。
- 本帧不参与握手 ready 条件，丢失或旧固件不发送时不影响基本调试。

### 5.14 `GNSS_SAT_REPORT` (0x0F) — MG902 NAV-SAT

本帧与 0x10 使用相同的 14 字节分片头。`source` 固定定义为
`0=UNKNOWN, 1=MG902, 2=BYNAV, 3=MANUAL, 4=MS6222`。

```text
version        u8 = 1
source         u8
timestamp_ms   u32 LE
report_id      u16 LE
chunk_index    u8
chunk_count    u8
total_records  u16 LE
record_count   u8
flags          u8
satellite[N]:
    system         u8
    sv_id          u8
    cn0_dbhz       u8
    elevation_deg  i8
    azimuth_deg    u16 LE
    raw_sat_flags  u32 LE
```

### 5.15 `GNSS_SIGNAL_REPORT` (0x10) — MG902 NAV-SIG

```text
common_header  14B，同 0x0F
signal[N]:
    system          u8
    sv_id           u8
    raw_signal_id   u8
    freq_id         i8      GLONASS 归一化频槽 -7..+6；非 GLONASS 固定 -128
    cn0_dbhz        u8
    quality_ind     u8
    corr_source     u8
    iono_model      u8
    pr_res_0p1m     i16 LE
    raw_sig_flags   u16 LE
```

- 0x0F/0x10 每片最多 64 条、完整 report 最多 92 条，因此 `chunk_count` 最大为 2。
- `freq_id` 不保留 UBX 的原始 `freqId=slot+7`：GLONASS 上报前减 7，线上值为
  `-7..+6`；非 GLONASS 信号统一写 `-128`，不得解读为频槽。
- 上位机按 `(source, timestamp_ms, report_id)` 重组；source 变化时清除上一接收机的当前快照和未完成分片。
- Bynav 0x0D/0x0E 的 `signal_type` 属于 `UG016` namespace；MG902 的 `raw_signal_id` 属于 `UBX_M9` namespace，禁止交叉解释。
- `GNSS_SAT_REPORT.azimuth_deg=0xFFFF` 是“方位未知”哨兵。固件在 NAV-SAT 原始 elevation/azimuth
  越界时写入该值；接收端必须保留记录，但不得把它取模成有效方位。
- NAV-SAT 只驱动天空图。上位机仅绘制 `0<=elevation_deg<=90` 且
  `0<=azimuth_deg<=360` 的记录；越界值表示当前没有可用天空位置，仍可保留为接收机原始记录，
  但不得投影或计入可绘星数。
- 只有 NAV-SIG 才能生成逐信号/逐频段柱图。MG902 的 `quality_ind=4..7` 单独表示信号已锁定；
  在已锁定基础上 `cn0_dbhz>0` 才表示 C/N0 可进入柱图和有效值统计。C/N0 为 0 不得清除
  `LOCK`，但也不得生成零高柱。
- `raw_sig_flags` bit3/bit4/bit5 分别为 `prUsed/crUsed/doUsed`，仅说明对应观测是否参与当前解算；
  `LOCK` 与 `USED` 是两个独立维度，未参与解算的锁定信号仍应显示 C/N0。
- 旧上位机把 0x0F/0x10 当 RawFrame 忽略；新上位机继续兼容 0x0D/0x0E 和旧 SDB。

### 5.16 产品服务扩展 (0x20~0x2F / 0x33~0x39)

**用途**：为客户工作台提供稳定的产品语义。该扩展复用 v2 帧包络，但不依赖动态
`CHANNEL_DEFINE/STATE_DEFINE` 名称；工程 Debug 与产品服务可以同时存在。上位机当前登记
AFD01、AFD01A、AFD01B2、AFD01C 与 ESA01：旧 AFD01 兼容 service protocol 2~8；
AFD01A、AFD01B2、AFD01C、AFD01D 使用 protocol 8。ESA01 使用完整的 protocol 6。
UFD45 使用 protocol 9、10 或 11，产品身份为 `ufd45` / `UFD45`。v10 起支持直接提交 GEO 参数。
v11 以实际波束执行模式报告 `control_mode`，并增加阵面操作。
AFD01A 是后续出货的原 AFD01 型号，仍使用独立 `afd01a` / `AFD01A` 设备身份；
AFD01B2 使用 `afd01b2` / `AFD01B2`。四种 AFD01 产品的 OTA 包和试产 recipe 精确匹配各自身份。
其他 `hw_type` 不支持客户 Product Service，收到 0x25 必须明确返回不支持，不能靠同名 Debug
字段猜测产品能力。能力差异必须由 `valid_mask`、极化掩码和 feature flags 明确声明。

所有多字节整数和 `float32` 均为小端。每个产品服务 payload 首字节为 `schema`，当前固定为
`1`；接收端必须拒绝未知 schema，不能按 schema 1 强行解析。遥测帧的 `timestamp_ms` 是设备
启动后毫秒数。`valid_mask` 中未置位的字段必须显示为不支持/不可用，数值 0 仍是合法值。

#### 5.16.1 `SERVICE_IDENTITY` (0x20)

```text
schema              u8 = 1
timestamp_ms        u32
valid_mask          u32       bit0=model, bit1=serial, bit2=main firmware,
                              bit3=boot firmware, bit4=service protocol
model               u8 len + utf8
serial_number       u8 len + utf8
main_firmware       u8 len + utf8
boot_firmware       u8 len + utf8
service_protocol    u8
```

AFD01 序列号由参数 `DeviceType` 与 10 位生产后缀 `dev_sn` 组合，例如
`AFD01-202607N001`。未写入合法后缀时 bit1=0 且字符串为空，不得用 MCU UID 冒充生产 SN。
当前未取得 boot 版本时 bit3=0，空字符串不得当成有效版本。AFD01 与 AFD01C 当前使用
`service_protocol=8`，ESA01 使用 `service_protocol=6`；ESA01 无权威生产 SN 时必须清除 bit1
并发送空字符串。版本 8 表示支持 operation 5 和可选的 0x2C；版本 7 明确控制响应是
accepted 证据、完成必须等待后续读回；版本 6 表示支持可选的 0x2A/0x2B，版本 5 表示支持可选的 0x29，
版本 4 表示支持可选的 0x28，版本 3 表示
支持可选的 0x27，版本 2 仅包含 0x20~0x26。该字段不改变外层 Debug v2 的
`META_INFO.protocol_ver`。

#### 5.16.2 `SERVICE_FAST_STATE` (0x21)

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
control_mode, tracking_phase, locked   u8, u8, u8
navigation_state, gnss_fix, tx_enabled u8, u8, u8
roll, pitch, yaw                       float32 x3, deg
beam_az, beam_el, snr                  float32 x3, deg/deg/dB
```

`valid_mask` bit0..11 依次对应上述 12 个业务字段。枚举约定：

`tx_enabled` 表示最终 TX gate GPIO 的 MCU 引脚读回；只有 gate 写入并读回一致时才置 bit5。该字段不表示
阵面或 PA 已应用，也不构成物理 RF 输出证据。

- `control_mode`: `0=AUTO, 1=MANUAL`，其他值为 UNKNOWN。UFD45 v9/v10 的该字段报告 GEO 参数来源，见 §5.16.14。
- `tracking_phase`: `0=STANDBY, 1=ACQUIRING, 2=FINE_TRACKING, 3=LOCKED, 4=REACQUIRING, 5=FAULT`。
- `navigation_state`: `0=UNAVAILABLE, 1=INITIALIZING, 2=ALIGNING, 3=READY, 4=DEGRADED, 5=FAULT`。
- `gnss_fix`: 与 §5.11 `gps_fix` role 一致：`0=NO_FIX, 1=2D, 2=3D, 3=RTK_FIXED,
  4=DGNSS, 5=RTK_FLOAT, 6=STALE`。

UFD45 的 `navigation_state`（bit3）取自 Locate 读到的新鲜 MS6222 `INSPVAXB` 组合导航状态。
模块状态 `1` 上报 `ALIGNING`，状态 `3` 上报 `READY`。姿态帧缺失、过期或状态未知时上报 `UNAVAILABLE`。

UFD45 的 `yaw`（bit8）取 Tracking 发布的有效业务航向。RF 相对航向接收锁定且波束已写出时，可上报当前 RF 航向。融合航向生效时，上报有效的融合航向。`ALIGNING` 可以和有效业务航向同时出现。上位机总览用 bit8 判断航向读数和三维姿态。

#### 5.16.3 `SERVICE_SLOW_STATE` (0x22)

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
latitude, longitude, altitude          float32 x3, deg/deg/m
rx_frequency, tx_frequency             float32 x2, MHz
rx_polarization, tx_polarization       u8, u8
tx_enabled                             u8
```

`valid_mask` bit0..7 依次对应纬度、经度、高度、接收频点、发射频点、接收极化、发射极化和
发射使能。位置位只有在 `GPS_FIX=2D..RTK_FLOAT` 且最近位置更新时间不超过 3000 ms 时才可置 1；
`NO_FIX/STALE` 时允许保留 payload 数值，但不得置有效位。
其中 bit7 与 FAST bit5 使用同一 TX gate GPIO 读回事实，不表示物理 RF 输出。

产品服务极化枚举固定为 `0=VERTICAL, 1=HORIZONTAL, 2=LEFT_CIRCULAR,
3=RIGHT_CIRCULAR`。AFD01、AFD01C 与 ESA01/503 阵面当前只声明并接受 2/3；设备端负责与内部阵面枚举转换，禁止把产品
服务值 2/3 直接写入阵面驱动。

#### 5.16.4 `SERVICE_COMPONENT_HEALTH` (0x23)

```text
schema, timestamp_ms                 u8, u32
component[3]                         converter, tx_array, rx_array
    valid_mask                       u8    bit0=online, bit1=temperature,
                                           bit2=voltage, bit3=version
    online                           u8
    temperature_c, voltage_v         float32, float32
    version                          u32
```

各部件独立使用有效位。当前 AFD01 变频板只保证 online/temperature；无来源的电压和版本必须
保持未置位。阵列板字段由阵面健康快照提供。

#### 5.16.5 `SERVICE_CAPABILITIES` (0x24)

```text
schema, timestamp_ms, valid_mask                      u8, u32, u32
rx_min, rx_max, tx_min, tx_max                        float32 x4, MHz
polarization_mask, feature_flags, capture_profile_mask u8, u8, u8
```

`valid_mask` bit0..7 对应四个频率边界、极化掩码、独立极化能力、发射控制能力、全量录制能力。
`polarization_mask` 的 bit 位置等于极化枚举值；AFD01、AFD01C 与 ESA01/503 当前均为 `0x0C`。
ESA01/503 当前声明的 RX 范围为 17700~21200 MHz，TX 范围为 27500~31000 MHz。
`feature_flags.bit0` 表示
收发极化可独立设置，bit1 表示支持发射控制，bit2 表示支持设备安装姿态原子配置与 0x2C 读回。
UFD45 的 `valid_mask.bit8=1` 且 `feature_flags.bit3=1` 声明 §5.16.14 的手动 GEO 能力。
`valid_mask` bit9 声明对星参数可在任一波束执行模式提交，且 op 1 对应实际执行模式。
bit10/11 声明手动 RX/TX 波束，bit12/13 声明 RX/TX 阵面开关。
bit14 声明支持操作 9 及 §5.16.19 的辅助搜星回读。bit15 声明支持 §5.16.20 的设备时间报告。
bit16 声明支持 §5.16.21 的两路指向。bit17 声明独立发射阵面 PA 操作与诊断，配合 bit9、bit16 使用。
`capture_profile_mask.bit0=customer_live`，
bit1=`support_full`。
客户 RF 控制只有在 bit0..5 均有效且 `feature_flags.bit0=1` 时才可启用；bit5 缺失或 bit0 为
0 时，上位机必须保持 RF 控制禁用并说明该设备未声明可独立设置收发极化。

#### 5.16.6 `SERVICE_CONTROL_REQUEST/RESPONSE` (0x25/0x26)

请求公共头：

```text
schema        u8 = 1
request_id    u32
operation     u8
payload       bytes
```

| operation | 名称 | payload |
|-----------|------|---------|
| 0 | `SUBSCRIBE` | `fast_rate_hz u8`，范围 1~20 |
| 1 | `SET_CONTROL_MODE` | `mode u8`，0=AUTO / 1=MANUAL |
| 2 | `APPLY_RF` | `rx_freq f32 + tx_freq f32 + rx_polar u8 + tx_polar u8`，原子应用 |
| 3 | `SET_TX_ENABLE` | AFD01 为 `enabled u8`；UFD45 手动 GEO 为 `target_request_id u32 + enabled u8`，0/1 |
| 4 | `SET_CAPTURE_PROFILE` | `profile u8`，0=customer_live / 1=support_full |
| 5 | `SET_DEVICE_MOUNT` | `mount_yaw f32 + mount_pitch f32 + mount_roll f32`，单位度；总 DATA 长度固定18 B |
| 6 | `APPLY_MANUAL_GEO` | UFD45 手动 GEO 收发配置，详见 §5.16.14 |
| 7 | `SET_MANUAL_BEAM` | `role u8 + theta f32 + phi f32`，阵面原生离轴角、方位角，单位度 |
| 8 | `SET_ARRAY_ENABLED` | `role u8 + enabled u8`，0=关闭 / 1=开启 |
| 9 | `SET_WEAK_SCAN` | `enabled u8`，0 关闭，1 开启。非零 request_id，DATA 共 7 B |
| 10 | `SET_TX_PA` | 发射阵面 PA，`enabled u8`，0 关闭，1 开启。非零 request_id，DATA 共 7 B |

`SUBSCRIBE` 是上位机的 Product Service 发现与保活请求：连接后立即发送一次，确认后每 1000 ms
使用新的 `request_id` 幂等重发，断开后停止。未收到保活时是否执行发射 fail-close 属于具体产品和
固件版本的安全合同，不是本通用包络能够证明的事实；只有产品合同明确声明且设备回读确认后，
上位机才能显示对应状态。停止发送 `SUBSCRIBE` 本身不能作为发射已关闭的证据。发现阶段的快速/
慢速重试仅用于尚未确认的设备，不替代已确认会话的 1 s 保活。

声明 bit9 的设备允许在当前模式提交对星参数，并保留该模式。旧版 AFD01 的 RF 配置和发射输出使用
MANUAL 门禁。手动波束由实际 MANUAL 回读准入。阵列操作见 §5.16.15。各控制操作与 OTA、参数写入共用设备事务租约。三个安装角一次性校验和持久化，不允许逐轴部分成功：yaw/roll范围
`[-180,180]`，pitch范围`[-90,90]`，所有值必须有限。切换到
`support_full` 会打开动态 Debug 数据用于全量 SDB；恢复 `customer_live` 会关闭动态 Debug。
上位机必须记住录制前 Debug 状态，并在 customer_live 响应成功后通过严格 Debug ACK 流程恢复。

响应固定为：

```text
schema, request_id, operation, result_code, applied_mask u8, u32, u8, u8, u32
control_mode                                           u8
rx_frequency, tx_frequency                            float32, float32
rx_polarization, tx_polarization, tx_enabled           u8, u8, u8
```

`applied_mask` bit0..7 依次表示 mode、RX 频点、TX 频点、RX 极化、TX 极化、TX 使能、录制配置、
安装姿态请求已原子持久化。安装姿态 bit7 的语义是 `PERSISTED`，只证明 FRAM 事务完成，不证明
外部 INS RBV 已应用或设备姿态已切换。
`result_code=0` 只证明设备已接受该请求，不能表示控制完成。响应携带发送时的设备读回快照；
上位机必须同时匹配 `request_id + operation`，并等待后续 Product telemetry 与目标值一致后才显示
成功，不能接受无上下文 `OK` 或只依据请求值/响应快照显示完成。

产品服务结果码独立于 §6 的通用 Debug 响应码：`0=ACCEPTED, 1=INVALID_REQUEST,
2=OUT_OF_RANGE, 3=STATE_NOT_ALLOWED, 4=NOT_SUPPORTED, 5=BUSY, 6=INTERNAL_ERROR`。

#### 5.16.7 `SERVICE_LINK_DETAIL` (0x27)

该帧是可选扩展，不改变 0x20~0x26 的定长布局。旧上位机按未知 `RawFrame` 忽略；新上位机
在帧缺失或有效位未置位时显示不可用。

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
modem_online                           u8
rx_lo, tx_lo                           float32 x2, MHz
satellite_mode                         u8
satellite_longitude                    float32, deg
satellite_id                           u32
satellite_name                         u8 len + utf8
```

`valid_mask` bit0..6 依次对应 Modem 在线、RX LO、TX LO、卫星模式、卫星经度、卫星编号和
卫星名称。`satellite_mode` 为 `0=UNKNOWN, 1=GEO, 2=LEO_TLE`。GEO 模式置 bit3/bit4，
`satellite_longitude` 东经为正、西经为负；TLE 模式置 bit3，并在可解析时置 bit5 或 bit6。
当前 AFD01 从 TLE 第一行的 NORAD catalog number 提供 bit5，设备没有权威名称时 bit6 必须为 0。

#### 5.16.8 `SERVICE_RF_LOCK_STATUS` (0x28)

该帧是可选扩展，不改变 0x20~0x27 的既有布局。旧上位机按未知 `RawFrame` 忽略；新上位机在
帧缺失或有效位未置位时显示不可用，不得把缺失值当成锁定或失锁。

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
lock_mask                              u8
```

`valid_mask` 和 `lock_mask` 的 bit0..2 分别对应 `clock PLL`、`TX PLL`、`RX PLL`。
有效位已置且对应 `lock_mask` 位为 1 表示锁定，为 0 表示失锁。三路均锁定时等价于工程 Debug
的聚合 `PLL_LOCKED`，但客户服务必须保留三路明细，便于定位具体射频链路。

#### 5.16.9 `SERVICE_HARDWARE_IDENTITY` (0x29)

该帧是可选扩展，不改变 0x20 的字符串布局。旧上位机按未知 `RawFrame` 忽略；生产测试上位机
优先使用完整 MCU UID 绑定跨工位测试工程，旧固件缺失 0x29 时才回退到生产 SN。

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
uid_word0, uid_word1, uid_word2        u32 x3
mac_address                            u8[6]，网络显示顺序
mac_source                             u8
```

`valid_mask.bit0=UID`、`bit1=MAC`、`bit2=MAC 派生算法版本`。UID 文本展示固定按
`uid_word0/1/2` 各 8 位大写十六进制拼接为 24 字符，不改变 payload 的小端整数编码。
`mac_source=1` 表示 `SOFTHZ/AFD01/MAC/V1`：以命名空间和 UID 三个 word 的固定小端字节序
执行 FNV-1a 64，取低 48 bit 后强制 `I/G=0, U/L=1`。bootloader 与 application 必须使用
同一实现；MAC 不允许通过参数系统覆盖。由于 96-bit UID 压缩到 46 个可用地址位不可能形成
数学上的一一映射，产线必须同时保存完整 UID 并拒绝重复 MAC。

#### 5.16.10 `SERVICE_NAV_SOURCE_INFO` (0x2A)

该帧声明设备实际配置的导航来源角色，是试产流程判断外部 INS 是否适用的唯一产品服务依据。
字段名保持通用外部 INS 语义；`BYNAV` 只是当前已实现的来源枚举值，不得把通用配置事实改名为供应商专用字段。
不得根据动态通道名称或最终整机姿态反推外部模块是否安装。

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
gnss_source                            u8
imu_source                             u8
attitude_source                        u8
external_ins_source                    u8
external_role_mask                     u8
capability_flags                       u8
imu_mount_rotation                     u8
```

`valid_mask.bit0..6` 依次对应 GNSS 源、IMU 源、姿态源、外部 INS 源、外部角色掩码、能力标志和
内部原始 IMU 安装旋转。`imu_mount_rotation` 只描述当前选用的板载原始 IMU 到设备 body 的诊断事实，
不得用于推算外部 INS 的 RBV，也不得替代设备相对载具的三个安装角。来源枚举固定为 `0=NONE, 1=ICM42688, 2=MG902, 3=BYNAV, 4=TRACE,
5=IAM20680, 6=MS6222, 7=DEBUG_ORACLE`；未知值必须保留为 UNKNOWN，不得映射成 NONE。

`external_role_mask.bit0=GNSS, bit1=IMU, bit2=ATTITUDE`。`capability_flags` 定义为：

- bit0：固件支持外部 INS 类型化诊断；不代表硬件已安装。
- bit1：当前至少一个导航角色配置为外部 INS。
- bit2：本次启动已观察到外部 INS 数据。
- bit3：当前外部 INS 在线。

未配置外部 INS 时，bit0 仍可为 1，bit1..3 为 0，`external_ins_source=NONE` 且
`external_role_mask=0`。试产上位机应将外部 INS 项记为 `N/A/SKIPPED`，不能将“未安装”判为
故障；配置存在但离线时仍是应测对象。

#### 5.16.11 `SERVICE_EXTERNAL_INS_DIAGNOSTICS` (0x2B)

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
source, role_mask, online              u8 x3
state, aligned, raw_ins_status         u8 x3
raw_position_type, gnss_position_type  u8 x2
num_svs                                u8
inspvax_count, rawimuxa_count,
bestpvt_count                          u32 x3
inspvax_hz, rawimuxa_hz, bestpvt_hz    float32 x3, Hz
ascii_crc_errors, binary_crc_errors,
binary_format_errors, rx_overflow_bytes u32 x4
yaw, pitch, roll                       float32 x3, deg
yaw_std, pitch_std, roll_std           float32 x3, deg
latitude_std, longitude_std, height_std float32 x3, m
velocity_north_std, velocity_east_std,
velocity_up_std                        float32 x3, m/s
solution_age, differential_age         float32 x2, s
```

`valid_mask` 以字段组定义：bit0=来源与角色，bit1=在线，bit2=归一化状态/对准/原始 INS 状态，
bit3=两类 position type，bit4=卫星数，bit5=帧累计与频率，bit6=错误计数，bit7=原始姿态，
bit8=姿态标准差，bit9=位置标准差，bit10=速度标准差，bit11=解算/差分龄期。

`state` 固定为 `0=NONE, 1=STALE, 2=UNALIGNED, 3=ROLL_PITCH_READY,
4=YAW_ALIGNED`。AFD01 的 Bynav 适配直接读取驱动统计和最新 `INSPVAXA/BESTPVTA`；
未配置外部 INS 时仅 bit0 可有效，其余字段不得以 0 冒充测量值。当前设备端没有权威的外部模块
型号、模块固件版本和配置哈希来源，因此本 schema 不上报这些字段；后续取得稳定来源后必须通过
新 schema 或独立可选记录扩展，禁止伪造占位值。

#### 5.16.12 `SERVICE_MOUNT_STATUS` (0x2C)

该帧只由声明`service_protocol>=8`且`feature_flags.bit2=1`的设备发送。旧上位机按未知帧忽略。

```text
schema, timestamp_ms, valid_mask       u8, u32, u32
mount_contract_id                      u32
mount_yaw, mount_pitch, mount_roll     float32 x3, deg
expected_rbv_x/y/z                     float32 x3, deg
readback_rbv_x/y/z                     float32 x3, deg
imu_mount_rotation                     u8
rbv_verified                           u8
restart_required                       u8
```

固定格式为`<BIII9fBBB>`，DATA长度52 B。`valid_mask`定义：bit0=contract、bit1=三个配置角、
bit2=期望RBV、bit3=读回RBV、bit4=`imu_mount_rotation`、bit5=`rbv_verified`、
bit6=`restart_required`。接收端必须拒绝未定义的`valid_mask`位、9个float中任一非有限值，
以及不为0/1的`rbv_verified`/`restart_required`。

`mount_contract_id=0x31445246`（小端字节文本`FRD1`）表示设备与载具均使用FRD：X前、Y右、Z下；
三个安装角表示设备相对载具的yaw-pitch-roll，旋转顺序为ZYX。数值0是合法配置，不表示未配置。
设备端以已配置的外部 INS 相对设备旋转`ext_ins_rot`和这三个安装角计算`expected_rbv`，并以模块读回填充
`readback_rbv`；上位机不得自行复算或用`imu_mount_rotation`替代其中任一输入。后者仅为内部原始 IMU
诊断字段，保留在本帧是为了与导航源信息交叉核对。上位机必须同时验证bit0、合同ID和bit1，不能把未知合同按FRD1显示。

operation 5成功后，设备发布带新角度且`restart_required=1`的新0x2C；上位机只有收到该新读回后才
发送通用`DEVICE_REBOOT`。设备重启后再次发布同一角度且`restart_required=0`，上位机才能显示完成。
整个事务必须绑定发起时可用的`SERVICE_IDENTITY.serial_number`和
`SERVICE_HARDWARE_IDENTITY.device_uid`；相同网络端点在重启窗口内换成另一台设备时，旧事务必须失败关闭。
重启后的完成判断必须使用同一设备新收到的0x2A导航配置事实；未收到或字段无效时继续等待，不得沿用重启前判断。
当`SERVICE_NAV_SOURCE_INFO`同时证明`capability_flags.bit1=1`、`external_ins_source=BYNAV`且
`external_role_mask.bit2=1`时，还必须等待bit5有效且`rbv_verified=1`。不得使用当前动态
`attitude_source`代替这三个稳定配置事实；其他配置不要求RBV验证。请求、ACK或重启指令发送成功均不能单独
作为安装姿态已应用证据。

#### 5.16.13 `SERVICE_RECEIVER_SIGNAL` (0x2D)

UFD45 Product Service 从 v9 起使用固定小端格式 `<BIIBBHf`，DATA 长度 17 B。

| 字段 | 类型 | 含义 |
|---|---|---|
| `schema` | u8 | 固定 1 |
| `timestamp_ms` | u32 | 报告时设备 uptime |
| `mode_epoch` | u32 | 接收量或中心频率变化时递增的模式代际 |
| `metric` | u8 | 0 未知，1 DVB CNR（dB），2 信标功率（dBm），3 检波功率（dBm） |
| `quality` | u8 | 0 等待，1 有效，2 未锁定，3 离线，4 陈旧 |
| `sample_age_ms` | u16 | 采样距报告的毫秒数，65535 表示未知或超出范围 |
| `value` | f32 | 有效时为物理测量。DVB 未锁报告的显示基线为 −10 dB，新固件发送 −10.0，旧固件可能发送 0 占位。 |

接收端依据 `timestamp_ms - sample_age_ms` 去除重复采样。有已知龄期的 DVB 未锁报告显示 −10 dB，保留未锁品质。
等待、未知龄期、离线和陈旧留空。总览在模式代际变化时重开该量的五分钟曲线。
回放按量纲绘制独立曲线。质量失效、模式切换和超过接收时效的停报在曲线中保留断点。

`SERVICE_LINK_DETAIL` 保持原布局。UFD45 用 valid_mask bit16 指明当前 LEO 目标来自上位机，
bit17 指明来自基带。来源位和 bit5 表示同一份当前 NORAD 回读，可表示尚未出现在上位机目录中的目标。
没有来源位时，目标来源未知。

#### 5.16.14 UFD45 手动 GEO (0x21/0x25/0x26/0x2E)

上位机依据设备身份和 0x24 能力开放手动 GEO。v9/v10 的 `SET_CONTROL_MODE` 线值 0 和 1
分别表示基带下发与手动参数，来源由 0x21 bit0 的有效值确认。v9 仅在手动参数来源下受理
`APPLY_MANUAL_GEO`，v10/v11 直接提交。设备受理 GEO 目标后使用填写的参数，保留当前波束执行模式。
上位机用同请求号的 0x2E 确认配置。本次手动 GEO 持有选星控制，Orbit 返回 GEO 清退该目标和发射许可。
v11 的 `SET_CONTROL_MODE` 与 0x21 bit0 分别设置、确认实际波束执行模式。

`APPLY_MANUAL_GEO` 的完整 DATA 为 34 B，小端格式 `<BIBfIIIHBBBIHB`。
请求头为 `schema=1`、非零 `request_id` 和 `operation=6`，其余字段按下表排列。

| 字段 | 类型 | 含义 |
|---|---|---|
| `sat_lon_deg` | f32 | GEO 经度，东经为正，范围 −180 至 180 度 |
| `rx_rf_khz` | u32 | 下行频点，kHz |
| `rx_lo_mhz` | u32 | LNB 本振，9750 / 10600 / 11300 MHz |
| `symbol_rate_sps` | u32 | DVB 或检波符号率，symbols/s |
| `search_khz` | u16 | 检波或单音信标搜索半窗，kHz |
| `rx_polar` | u8 | 0=V、1=H、2=L、3=R |
| `receiver_mode` | u8 | 0=DVB、1=检波、2=单音信标 |
| `roll_percent` | u8 | 检波滚降的百分数整数，例如 35 对应 0.35 |
| `tx_rf_khz` | u32 | 上行频点，kHz |
| `tx_lo_mhz` | u16 | BUC 本振，12800 / 13050 MHz |
| `tx_modem` | u8 | 0=内置基带、1=外置基带 |

未使用的 RX 模式字段填零。DVB 的中频为 `[950, 2200)` MHz，符号率 100000 至 499999999 symbols/s。
检波的整个搜索区间应落在该中频范围内，符号率 100000 至 40000000 symbols/s，半窗 100 至 5000 kHz，
滚降 1 至 35。单音信标半窗 50 至 245 kHz，整个区间应落在 `[950, 2200]` MHz。
三个 TX 字段均为零表示省略 TX 配置。存在 TX 配置时，TX RF 减去 BUC 本振应落在 `[950, 2200)` MHz。

UFD45 的 `SET_TX_ENABLE` 完整 DATA 为 11 B。标准六字节头之后是当前选中配置的
`target_request_id u32` 和 `enabled u8`。仅当前 MANUAL GEO 目标受理操作。
启用要求接收、锁定和 BUC 已就绪，设备在当前 TX 波束与 TX 阵面使能均已由 SPI 写出后才开启 BUC。
关闭可在失锁时发出。配置或发射操作的 0x26 只确认接受，`applied_mask=0`。同设备操作使用同一事务租约。
模式、配置及发射操作重传使用原请求号，设备在最近八条接受记录且 10 秒内复用回执。

`SERVICE_MANUAL_GEO_STATUS`（0x2E）的 DATA 为 40 B，格式 `<BIIBfIIIHBBBHIHB`。
依次编码 `schema u8`、`timestamp_ms u32`、选中的配置 `request_id u32`、`flags u8`、表中 RX 字段、
`report_period_ms u16` 和表中 TX 字段。周期为零表示周期回读待确认。没有当前手动 GEO 时，
`request_id`、`flags` 及所有配置和周期字段均为零。

| `flags` 位 | 设备证据 |
|---|---|
| 0 | 本次 LNB 和 LX-XB-M 配置回读匹配 |
| 1 | 本次目标的 RX 波束已从 SPI 写出 |
| 2 | 本次目标的有效接收样本 |
| 3 | Tracking 当前锁定 |
| 4 | BUC 本振锁定，LO 和基带选择回读与当前目标匹配 |
| 5 | 当前目标的 TX 请求已生效 |
| 6 | BUC 回读 TX 已开启，仅 bit7 有效时使用 |
| 7 | BUC TX 状态回读有效 |

上位机收到 ACK 后继续等待本次目标和配置匹配的 0x2E。发射操作等待与当前目标匹配的 TX 请求和
BUC 实际回读。TX 频点随目标提交，用于 TX 波束计算。BUC 回包提供本振、基带选择和使能状态。

#### 5.16.15 阵面操作 (0x25/0x26/0x2F)

`role=0` 为接收阵面，`role=1` 为发射阵面。手动波束需当前实际 MANUAL，阵面任务再次核对执行模式。
UFD45 接受离轴角 −70 至 70 度、原生方位 −360 至 360 度。AFD01 接受非负离轴角至该型号手动限位，
原生方位为 0 至 360 度。发射波束操作仍受产品现有发射链路约束。

接收和发射阵列开关分别与 Shell 的 `ant rp on/off`、`ant tp on/off` 共用阵面任务的执行路径。
发射阵列动作只控制阵面，BUC 的发射请求和联锁沿用原有控制。0x26 的 `applied_mask=0` 表示仅受理。
0x2F 在订阅期间返回，DATA 13 B，格式 `<BIBBIBB>`。

```text
schema, timestamp_ms                       u8, u32
array_valid_mask, array_enabled_mask        u8, u8
request_id, operation, result_code          u32, u8, u8
```

阵面掩码 bit0 为 RX、bit1 为 TX。有效位与值记录最近成功写出的阵列开关指令。
`request_id=0` 时操作和结果均为 0。其他请求 ID 携带阵面 owner 完成的操作代码及结果。
有效掩码置位且阵面值为 0 表示已写出关闭指令。阵面操作结果为成功时，对应开关指令已写出。
射频页提供接收与发射阵列开关及写出状态。BUC 状态继续通过设备遥测报告。

#### 5.16.16 `SERVICE_RX_BEAM_POLARIZATION` (0x33) 与 `SERVICE_TX_BEAM_POLARIZATION` (0x34)

UFD45 可在 Product Service v11 订阅期间发送两路可选报告，沿用该会话的产品身份与代际。
`0x33` 对应接收阵面，`0x34` 对应发射阵面。各自的 DATA 均固定为 11 B，小端格式 `<BIIBB>`。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `schema` | u8 | 固定 1 |
| `timestamp_ms` | u32 | 本次报告时设备 uptime，单位毫秒 |
| `sent_ms` | u32 | 对应阵面波束完成 SPI 写出时设备 uptime，单位毫秒 |
| `valid` | u8 | `1` 为当前写出证据有效，`0` 为当前无有效证据 |
| `native_code` | u8 | `0..179` 为线极化整数度，`254` 为左旋圆极化，`255` 为右旋圆极化 |

`valid=0` 时 `sent_ms` 与 `native_code` 均为 0。`valid=1` 时两个 uptime 均允许值 0。
KuDP 原生 180° 以等效的 0° 上报。线极化在总览按 `(native_code + 90) % 180 - 90`
归一到 `[-90°, 90°)`。圆极化显示对应旋向。

固件随快速状态同频报告当前有效的成功写出结果。手动保持同一波束或等待新跟踪目标时，接收阵面仍保持原写出值的报告保留原 `sent_ms`；当前目标的指向和轨迹有效性继续由 0x21 报告。
发射阵面在当前启用期间具有有效波束写出证据时才置位。单独启用阵面后等待本次启用的波束写出。
上位机分别按报告时间拒绝两路重复和逆序帧，每路一秒未收到新报告后将其标为陈旧。各路数据保留
`sent_ms` 作为硬件写出时间。缺少某路报告的旧固件在该路显示不支持。收到有效性为 0 的当前报告后，对应路显示待取得有效证据。
自动跟踪、手动波束和工程采集均复用同一阵面写出来源。目标配置极化继续由现有字段报告，
实际 RF 极化效果由现场独立核对。旧上位机可按未知帧忽略新增命令。

#### 5.16.17 `SERVICE_GLOBAL_SWEEP` (0x35)

AFD01 系列与 UFD45 在 Product Service 接入时及每秒可发送 360° GLOBAL 名义扫描时长。DATA 固定为 9 B，
小端格式 `<BII>`。旧上位机可忽略该可选命令。

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `schema` | u8 | 固定 1 |
| `timestamp_ms` | u32 | 本次报告时设备 uptime，单位毫秒 |
| `global_sweep_ms` | u32 | 当前跟踪画像的 360° GLOBAL 名义时长，单位毫秒，0 表示当前不可用 |

设备按当前 GLOBAL 采样点数和实际调度周期计算名义时长。实际扫描时长仍取决于捕获、波束和接收链状态。
总览使用新鲜有效的时长设定 1.5 倍的波束轨迹窗口。设备或遥测代际变更后重新获取此报告，
缺少有效报告时使用原有轨迹规则。

#### 5.16.18 `SERVICE_DEVICE_MONITOR` (0x36)

AFD01 系列与 UFD45 的可选只读扩展。设备向 Product 订阅端在接入时及每秒发送完整监测报告，兼容既有 Product Identity 版本。旧上位机可忽略此命令，`0x23` 与 SDB 封装沿用既有格式。

| 区段 | 小端格式 | 顺序 |
| --- | --- | --- |
| 头 | `<BIBB>`，7 B | `schema=1`, `report_uptime_ms`, `temperature_count`, `fan_count` |
| 温度，0–7 项 | `<BBBIf>`，每项 11 B | `channel_id`, `source`, `valid`, `sample_uptime_ms`, `celsius` |
| 风扇，0–2 项 | `<BBBBII>`，每项 12 B | `fan_index`, `metric`, `status`, `valid`, `sample_uptime_ms`, `value` |

- 温度编号依次为 `1=converter`, `2=tx_array`, `3=rx_array`, `4=acu`, `5=lnb`, `6=buc`, `7=array`。来源枚举为 `1=LEGACY_0X23`, `2=SAMPLED`, `3=PROTOCOL_PENDING`, `4=SOURCE_PENDING`。编号 1–3 固定使用来源 1，由 `0x23` 提供原部件状态。编号 4–7 使用来源 2–4。只有来源 2 可置温度有效位，摄氏值须为有限浮点数。
- 风扇编号 1、2 对应固定物理通道。读数类型为 `1=FG_RPM`、`2=PWM_DUTY`，数值分别为整数 RPM、百分之一百分点（`0..10000`）。状态为 `0=PENDING`, `1=READY`, `2=WARMING`, `3=NO_FEEDBACK`, `4=FAULT`, `5=DEFAULT_OUTPUT`, `6=OUTPUT_ERROR`。FG 使用状态 0–4，READY 必须携带有效值，WARMING 和 FAULT 可携带有效值。PWM 使用状态 0、1、5、6，仅 READY 携带有效值。PWM 数值表示驱动确认的输出开度。DEFAULT_OUTPUT 表示板级默认输出生效。
- 温度与风扇各自禁止重复通道编号。`valid` 固定为 0 或 1。无效项的采样时刻与数值均为零。有效项使用原始设备采样时刻，按 u32 模运算，距报告时刻须小于半周期。有效 `0 °C`、`0%` 与 uptime 起点 0 是合法值。已经确认且持续生效的 PWM 可用本轮状态观测时刻。
- AFD01 报告原三个 `0x23` 通道及各型号风扇。UFD45 的 ACU 温度取自 MCU 结温，LNB 与 BUC 温度分别取自各自的 UART 回报，阵列温度声明为协议待支持，并上报两路风扇。应用按来自当前连接和遥测代际的声明构建总览。连续缺报时保留本代际结构并标注过期。重复转发同一样本以原采样时刻判断时效。

#### 5.16.19 `SERVICE_WEAK_SCAN` (0x37)

AFD01A/B2/C/D 和 UFD45 的可选回读。DATA 固定 17 B，按小端 `<BIIBBHHH>` 编解码。

| 偏移 | 字段 | 含义 |
|---|---|---|
| 0 | schema u8 | 1 |
| 1 | timestamp_ms u32 | Tracking 状态快照的设备毫秒时间，允许回绕 |
| 5 | request_id u32 | 最近由 Tracking 处理的开关请求，初值 0 |
| 9 | result u8 | 0 尚无请求，1 已应用，2 拒绝。仅描述该请求 |
| 10 | enabled u8 | 当前开关，0 关、1 开，重启清除 |
| 11 | floor_ms u16 | Shell 固定周期下限，0 自动。UFD45 固定填 0 |
| 13 | default_ms u16 | 当前基准粗扫周期，含接收机标定驻留 |
| 15 | effective_ms u16 | 当前粗扫周期，辅助开启期间上限 5000 ms |

操作 9 的 `0x26` 返回 0 表示已入队，applied_mask 为 0。上位机用同一设备同一遥测代次下、
ACK 之后更新的 `0x37` 确认请求号、成功结果和开关值。超时显示未确认。固定周期和辅助开关互斥。
全范围粗扫每轮有有效采样且全部无信号时下一轮周期翻倍，5000 ms 档完成空轮后从默认值重新开始。
退出全范围粗扫恢复正常时序，开关保留。持续无有效报告时等待新帧。整轮名义时长见 `0x35`。

#### 5.16.20 `SERVICE_DEVICE_TIME` (0x38)

AFD01 系列和 UFD45 通过 `0x24.valid_mask.bit15` 声明此选配能力。常规订阅随慢状态周期发送。
DATA 为固定 12 字节，小端 `<BIBIh`。

| 偏移 | 字段 | 含义 |
| --- | --- | --- |
| 0 | schema u8 | 1 |
| 1 | timestamp_ms u32 | 报告时的设备单调毫秒，用于排序和回绕判断 |
| 5 | state u8 | 0 等待授时，1 持续授时，2 保持走时，3 时间异常 |
| 6 | utc_seconds u32 | 设备软件时钟的 Unix UTC 秒 |
| 10 | offset_minutes i16 | 该时钟生效的 UTC 偏移分钟数，范围 −720 至 +840 |

状态 1 和 2 要求 UTC 秒大于零，零偏移代表 UTC 时区。状态 0 和 3 的两个时间字段均为零。
接收方拒绝未知状态、错误长度、未知 schema 和矛盾值。时间有效时按同一帧的偏移换算当地日期时间。
例：`01 67 45 23 01 01 78 56 34 12 88 FF` 表示持续授时，UTC 秒为 `0x12345678`，偏移 −120 分钟。

设备按实际软件时钟提交成功后的单调时间判断保持走时，AFD01 系列有效期 3000 ms，UFD45 有效期 1500 ms，
含边界。计时器不可用或最近一次校时提交失败时报告时间异常。设备校时状态与上位机报告新鲜度独立，
最后一次有效报告到达 3 秒后进入过期状态，重复帧和乱序帧保持原接收时刻。

#### 5.16.21 `SERVICE_BEAM_POINTING` (0x39)

AFD01A/B2/C/D、UFD45 随快状态报告两路指向，保留已有 0x21、0x2F 和极化报告的格式。
DATA 固定 43 字节，小端 `<BIBIffIffIIIB`。角度为阵面原生度，时刻为设备启动后的毫秒。

| 偏移 | 字段 | 含义 |
| --- | --- | --- |
| 0 | schema u8 | 1 |
| 1 | timestamp_ms u32 | 本帧报告时刻 |
| 5 | flags u8 | bit0/1 为 RX/TX 角度有效，bit2/3 为 RX/TX 关闭，bit4 为 PA_EN 有效，bit5 为 PA_EN 开启，bit6/7 保留为零 |
| 6 | RX sent_ms u32, theta f32, phi f32 | 接收阵面写出时刻、离轴角、方位角 |
| 18 | TX sent_ms u32, theta f32, phi f32 | 发射阵面写出时刻、离轴角、方位角 |
| 30 | pa_info_ms u32 | TX 阵面 0x9C INFO 样本接收时刻，报告时样本年龄 ≤6500 ms |
| 34 | pa_request_id u32 | 最近完成的阵面操作为 op 10 时携带请求号 |
| 38 | pa_done_ms u32 | 对应阵面任务完成时刻 |
| 42 | pa_result u8 | 同 0x26 的结果码，0 表示 PA 指令已写出 |

同一路有效和关闭互斥，无效的三项数据均为零。有效离轴角范围为 ±90°，方位角为 ±360°，各型号下发范围仍按其控制合同执行。
两路独立保持最近的有效写出。报告时标严格递增，按 u32 半周期判序。上位机收到报告满 1 秒后灰显读数。
PA_EN 无效时 bit5 和 pa_info_ms 为零。请求号为零时完成时刻与结果均为零。UFD45 和 AFD01A 仅提供指向。

AFD01B2/C/D 在手动模式支持 op 10。阵列开关沿用 op 8，变频器发射请求沿用 op 3。
开启 PA 要求 TX 阵面开启、在线、诊断有效、变频器发射关断且整机发射请求已释放，受理和执行分别校验。
关断只要求独立 PA 能力和手动模式。0x26 受理时 applied_mask 为零。
上位机等待同一会话、同一代际、ACK 后更新的 0x39。请求号匹配、写出成功后还需 PA_EN 目标值匹配，
且 `0 < (pa_info_ms - pa_done_ms) mod 2^32 < 2^31`。切回自动后由整机策略接管。
波束写出和 PA_EN 均为设备侧证据，物理波束方向与发射功率需另行实测。

### 5.17 Orbit/TLE 扩展 (0x30~0x31)

Orbit Service 复用 Debug v2 envelope，但不依赖 `DEBUG_ENABLE`，也不会因 capability/查询请求隐式打开连续
工程遥测。所有多字节整数和 float32 均为 little-endian。

请求 DATA 头固定为：

```text
schema_version  u8      当前 1
operation       u8
request_id      u32     非零，由上位机分配
payload         bytes   由 operation 决定
```

响应 DATA 头固定为：

```text
schema_version  u8      当前 1
operation       u8      回显请求操作
status          u8      0=OK, 1=INVALID_REQUEST, 2=UNAVAILABLE, 3=BUSY,
                        4=INTERNAL_ERROR, 5=CRC_ERROR, 6=STALE_GENERATION
request_id      u32
payload         bytes   status 非 OK 时为空
```

operation 和请求 payload：

| 值 | 名称 | 请求 payload | 成功响应摘要 |
|---:|---|---|---|
| 1 | `CAPABILITIES` | — | feature flags、目录/文件/窗口/步长/点数上限、stale 天数 |
| 2 | `SCAN` | — | 无 payload；请求已入队或与当前扫描合并 |
| 3 | `CATALOG` | `page:u16` | generation、total/page/count、扫描/错误统计、变长名称和来源 |
| 4 | `CURRENT` | `norad:u32, page:u16`；0=all | generation、total/page/count、卫星 LLA、az/el/range、TLE age/flags |
| 5 | `PREDICT_SUBMIT` | `norad:u32, horizon:u32, step:u16, min_el:f32` | job/generation/参数、起点 UTC、固定站位 LLA、assumption flags |
| 6 | `PREDICT_PAGE` | `job:u32, page:u16` | 单星每页 16 点；all 每页 8 颗首过境摘要 |
| 7 | `SELECT` | `norad:u32` | 无 payload。UFD45 使用非零 NORAD 激活 LEO 下行，0 恢复当前 GEO 目标 |
| 8 | `UPLOAD_BEGIN` | `size:u32, crc32:u32[, mode:u8]` | 接受的文件总长度 |
| 9 | `UPLOAD_CHUNK` | `offset:u32, len:u16, bytes[1..1012]` | 已确认的累计 offset；bytes 上限固定为 1012 B |
| 10 | `UPLOAD_END` | — | 长度/CRC/parser/原子替换和 rescan 结果 |
| 11 | `UPLOAD_ABORT` | — | 释放匹配 request ID 的上传会话 |
| 12 | `SKY_SNAPSHOT` | `snapshot_id:u32, page:u16`；0/0=新快照 | 同一 UTC/导航/姿态/阵面 profile 下的地理与规范阵面位置 |
| 13 | `CATALOG_SYNC` | `page:u16` | UFD45 目录的精确历元与原始两行 TLE |
| 14 | `ACTIVE_TARGET` | — | UFD45 Tracking 当前目标和活动视线 |
| 15 | `DELETE` | `generation:u32, count:u8, norad:u32[count]` | 无 payload，原子删除目录条目 |

`CAPABILITIES.feature_flags` 当前定义为 bit0=catalog、bit1=prediction、bit2=TLE upload、
bit3=array sky snapshot、bit4=UFD45 目录管理。未声明 bit3 的设备继续使用 `CURRENT`，地理 az/el 用于地理视图。

`CATALOG` 每页最多 4 项。每项为
`norad:u32, epoch_unix_s:u32, name_len:u8, source_len:u8, name:utf8, source:utf8`。`CURRENT` 每项为
`norad:u32, utc_unix_ms:u64, sat_lat/lon/alt:f32×3, az/el/range:f32×3, tle_age_days:f32, flags:u8`，
flags bit0=stale、bit1=地平线以上。UFD45 另用 bit2/bit3 表示当前目标由上位机/基带激活。

UFD45 声明 bit4 后，`CATALOG_SYNC` 每页最多 3 项。24 字节页头为 `generation:u32, total:u16, page:u16,
count:u8, cursor:u16, loaded:u8, invalid:u32, duplicate:u32, capacity_rejected:u32`。cursor 固定 0，
loaded 表示设备已成功读取或提交目录。每项为 `norad:u32, epoch_unix_us:u64, name_len:u8,
name:utf8[name_len], line1:ascii[69], line2:ascii[69]`。第 0 页可返回已加载的空目录。上位机收齐同一
generation 的连续分页后发布目录；代次变化时从第 0 页重读。

`ACTIVE_TARGET` 返回 `target_id:u32, norad:u32, epoch_unix_us:u64, view_utc_ms:u64, source:u8, flags:u8,
az:f32, el:f32, range:f32`。target_id 为零表示当前无目标。flags bit0 表示选中 TLE，bit1 表示视线有效。
有效视线的方位、仰角单位为度，斜距单位为米。NORAD 和历元取 Tracking 的活动 TLE，即使目录删除该项仍可读取。

`DELETE` 只接受 1–32 个数值 NORAD。设备在 Orbit owner 内检查目录代次，冲突返回 `STALE_GENERATION`，
上传占用时返回 `BUSY`。成功提交后以目录读回确认；活动跟踪仍使用原激活副本。

UFD45 的 `PREDICT_SUBMIT` 要求具体的非零 NORAD。
`PREDICT_PAGE` 首字节 `mode=0` 表示单星采样，`mode=1` 表示 XESA01 的 all-satellite 首过境摘要，之后固定包含
`job_id:u32, page:u16, generation:u32, total:u16, count:u8`。预测提交的 `assumption_flags.bit0` 表示整个
窗口固定使用请求时地面站位置。上位机不得将该结果标成未来真实平台姿态或可直接执行的 TX 波束命令。
`PREDICT_PAGE` 在 Debug RX 上只完成校验与排队，页内 SGP4 计算和回包由低优先级 Orbit owner 异步执行；
队列已满时返回 `BUSY`，上位机应按 request ID 等待对应报告，不应假定请求调用内同步完成。

`SKY_SNAPSHOT` 的首页请求固定为 `snapshot_id=0,page=0`。设备在 Orbit owner 中原子捕获
catalog generation、GNSS/UTC、body FRD 姿态、RX 阵面安装/profile、扫描包络和当前 tracking target，
分配非零 snapshot ID；后续页必须回传该 ID。每页最多 16 颗，固定元数据为：

```text
snapshot_id, catalog_generation        u32 x2
utc_unix_ms                            u64
total, page                            u16 x2
count                                  u8
hard_offaxis, recommended_offaxis      float32 x2, deg
mount_yaw, mount_pitch, mount_roll     float32 x3, deg（R_array_to_body）
azimuth_zero_offset                    float32, deg
azimuth_direction                      int8，+1=同向，-1=反向
second_angle_type                      u8，0=offaxis，1=elevation
active_target_id                       u32，0=无
profile_flags                          u8，bit0=characterized
```

每颗卫星的 41 字节记录为：

```text
norad_id                               u32
sat_lat, sat_lon, sat_alt              float32 x3, deg/deg/m
geographic_az, geographic_el, range    float32 x3, deg/deg/m
array_az, array_offaxis                float32 x2, deg（规范阵面系）
tle_age_days                           float32
flags                                  u8
```

flags bit0=stale、bit1=地平线可见、bit2=阵面正半球、bit3=硬离轴包络内、bit4=当前跟踪目标。
页内 SGP4 传播与坐标换算同样由低优先级 Orbit owner 异步执行。上位机只有完整收齐同一
snapshot ID、generation 和元数据的连续分页后才能原子替换显示；迟到页、缺页和跨 generation 页必须丢弃。
本操作只读，不执行阵面指向、自动换星或 TX 授权。

上传会话使用同一个 request ID，严格等待每片 ACK 后再发送下一 offset。XESA01 最大文件 64 KiB，UFD45 以设备声明的上限为准。
`UPLOAD_CHUNK.bytes` 为 1..1012 B，1012 B 上限独立于 `MAX_DATA_LENGTH=1536`，不得因长帧能力自动增大。
上位机可显式 `UPLOAD_ABORT`；设备会回收 10 秒无合法分片的会话。乱序、重复、越界、错误 CRC、坏 TLE
或未知版本均失败关闭，并保留旧 active catalog。

原 8 字节 `UPLOAD_BEGIN` 执行整目录替换。bit4 设备接受第 9 字节 mode：1 更新较新星历并允许追加，
2 只更新提交时目录中已存在的 NORAD。两个合并模式都保留同历元和较旧条目；无变化时保持文件和代次。
合并、删除和显式选星分别提交。

---

## 6. 响应码（扩展）

| 响应码 | 含义 |
|--------|------|
| 0 | 成功 |
| 1 | 无效命令 |
| 2 | 参数错误 |
| 3 | 设备忙 |
| 4 | 内部错误 |
| 5 | 不支持的操作 |
| 6 | 状态不允许（如跟踪中拒绝切换模式） |
| 7 | 超出范围 |

---

## 7. 通信流程

### 7.1 启动握手

```
Device                                  Host
  | --- META_INFO (0x04) ------------->|
  | --- CHANNEL_DEFINE (0x05) -------->|   上位机建立通道表
  | --- STATE_DEFINE (0x06) ---------->|   上位机建立状态字表
  | --- EVENT_DEFINE (0x07) ---------->|   上位机建立事件表
  | --- PROFILE_SEMANTICS (0x0C) ----->|   可选：上位机建立语义角色
  | --- STATE_REPORT (0x08) 全量 ----->|   上位机点亮所有指示灯
  | --- HEARTBEAT (0x0A) ------------->|
  |                                    |
  | --- DATA_REPORT × N -------------->|   高频（如 50Hz）
  | --- STATE_REPORT (变化) ---------->|   仅变化时
  | --- EVENT_REPORT (事件) ---------->|   按需
  | --- HEARTBEAT (1Hz) -------------->|
```

### 7.2 上位机后接入 / 重连

上位机成功绑定 UDP 后立即发：
```
CONTROL(REQUEST_META_INFO)
CONTROL(REQUEST_CHANNEL_DEFINE)
CONTROL(REQUEST_STATE_DEFINE)
CONTROL(REQUEST_EVENT_DEFINE)
CONTROL(REQUEST_PROFILE_SEMANTICS)   # 可选；旧固件不支持时不影响 ready
```

下位机收到应立即（500ms 内）回应所有定义帧。

### 7.3 用户标记

```
Host  -> CONTROL(USER_MARK, mark_id=1, text="test point A")
Device -> EVENT_REPORT(event_id=0xFFFF, payload="test point A")
Device -> COMMAND_RESPONSE(code=0, msg="OK")
```

下位机把 mark 作为 EVENT 回灌到数据流中，保证上位机录制文件里能看到标记的准确时间位置（考虑链路延迟）。

---

## 8. ID 规划原则与保留范围

### 8.1 协议层规定（强制）

协议层**只规定**以下内容，其它任何 ID 含义均由下位机自描述：

| 范围 | 规则 |
|------|------|
| `channel_id` 取值 | 0 ~ 63（一帧 DATA_REPORT 最多带 64 个）|
| `state_id` 取值 | 0 ~ 63 |
| `event_id` 取值 | 0x0001 ~ 0xFFFE |
| `event_id = 0xFFFF` | **保留给 USER_MARK**（上位机通过 CONTROL.USER_MARK 触发，下位机以 EVENT_REPORT 回灌到数据流），下位机**不得**用于其它事件 |
| `event_id = 0x0000` | 保留，禁止使用 |
| `state_type` 取值 | 0=BOOL, 1=ENUM（其它值保留） |
| `data_type` 取值 | 0x01=float32（其它值保留） |
| `level` 取值 | 0=DEBUG, 1=INFO, 2=WARN, 3=ERROR |

### 8.2 设备侧自由规划（建议）

下位机为各自型号规划 ID 时，建议遵循以下软约定（上位机不依赖，便于工程师阅读协议包）：

- `event_id` 按子系统分段，每段 256 个 ID，例如：`0x01xx` = trace 子系统、`0x02xx` = modem、`0x03xx` = ins
- 各型号的 ID 规划独立管理，互不冲突；在下位机 `debug_profile_xxx.c` 中集中声明
- `flags.critical` 标志只标记"车载场景必显"的项，**宁少勿多**（建议 ≤ 8 个）

### 8.3 上位机对未知 ID 的处理

- 未知 `channel_id`：按 `unknown_<id>` 显示，仍绘曲线（不丢弃）
- 未知 `state_id`：忽略本条，不阻塞其它状态
- 未知 `event_id`：显示为 `EVENT_<hex>`，level=INFO

### 8.4 示例参考

**afd01 / ufd45 的具体通道/状态/事件清单由各自固件仓库的 `debug_profile_xxx.c` 定义**，不在本协议规范内。开发者可参考附录 C 给出的 afd01 示例骨架。

---

## 9. 下位机负载估算

### 9.1 带宽

| 帧类型 | 频率 | 单帧 | 速率 |
|--------|------|------|------|
| DATA_REPORT（典型 16ch） | 100 Hz | 97 B  | 9.7 KB/s |
| STATE_REPORT (12)     | 5 Hz   | 37 B  | 0.2 KB/s |
| EVENT_REPORT          | ~5 Hz  | ~30 B | 0.15 KB/s |
| HEARTBEAT             | 1 Hz   | 21 B  | 0.02 KB/s |
| GNSS_SKY_REPORT       | 约 1 Hz | 最大 274 B | 约 0.27 KB/s |
| GNSS_CNR_REPORT       | 约 1 Hz | 最大 921 B/片，最多 2 片 | 最大约 1.8 KB/s |
| GNSS_SAT_REPORT       | 约 1 Hz | 最大 663 B/片，最多 2 片 | 最大约 1.3 KB/s |
| GNSS_SIGNAL_REPORT    | 约 1 Hz | 最大 791 B/片，最多 2 片 | 最大约 1.6 KB/s |
| CHANNEL_DEFINE（AFD01 31ch） | 0.2 Hz | 约 774 B | 约 0.15 KB/s |
| STATE_DEFINE（AFD01） | 0.2 Hz | 1170 B | 约 0.23 KB/s |
| EVENT_DEFINE | 0.2 Hz | 约 500 B | 约 0.10 KB/s |
| **合计（同时上报两类接收机数据的典型上界；不含按需 OTA/Orbit 上传）** | | | **~13.5 KB/s** |

W5500 UDP 实测吞吐 ≥ 1 MB/s，**余量充足**（利用率 ~1%）。

### 9.2 CPU

- `DATA_REPORT` 打包：扫描固定 64 个注册槽，只序列化本周期已更新的通道；实际耗时以目标板测量为准
- CRC16 计算：硬件加速可更快；软件实现约 8 μs/100B → 100Hz 时 0.08% CPU
- 状态字/事件：事件驱动，几乎零开销
- **总增量 CPU ≤ 0.3%**，相对 v1 同频率只增不超过 0.1%（主要因省去 `strncpy(32)`）

### 9.3 ROM/RAM

- ROM：定义表字符串常量，估算 ~1 KB
- RAM：channel/state/event/semantic 表均为静态容量，具体占用以目标固件 map 为准；不得用协议条目数
  直接推算，也不得把 Host/模拟器结果当作目标板 RAM 证据
- 帧缓冲：早期 afd01 / ufd45 的 512 字节 DATA 帧可继续使用约 540 B 缓冲；支持 1536 字节 DATA 长帧时，`DEBUG_MAX_FRAME_LENGTH` 必须预留至少 1548 B。1548 B 是保守缓冲值，实际最大 wire 长度为 1536 B DATA + 9 B 包络 = 1545 B。

### 9.4 实时性要求

- `EVENT_REPORT` 触发到发出 **< 20 ms**（FreeRTOS 下 debug 任务优先级至少 10）
- `STATE_REPORT` 变化到发出 **< 200 ms**
- `HEARTBEAT` 误差 **< 10%**（1Hz ± 100ms）

---

## 10. 错误处理（新增）

| 场景 | 下位机 | 上位机 |
|------|--------|--------|
| 上位机未收到 DEFINE 就收到 REPORT | — | 丢弃 REPORT，发 `REQUEST_*_DEFINE` |
| DEFINE 表版本变更（table_ver 变） | 强制下次 REPORT 前先发 DEFINE | 收到新 table_ver 后清空本地表 |
| 3 秒无 HEARTBEAT | — | 标记链路断开，保留数据 |
| CRC 错误 | 丢帧，计数+1 | 丢帧，计数+1，事件日志写一条 WARN |
| 不支持的 sub_cmd | resp=NOT_SUPPORTED | 弹提示 |

---

## 11. 版本切换策略

v2 与 v1 **不兼容**。项目采取一次性切换方式：

1. 上位机和下位机固件必须在同一次发布中同时升级到 v2
2. 混版场景（旧固件 + 新工具 / 新固件 + 旧工具）直接断连并提示版本错位
3. v1 .sdb 录制文件不再由主工具打开；如需转换旧录制，提供独立 `sdb_v1_convert.py`
4. 协议后续演进（v2.x、v3.x）沿用相同原则：小版本在 v2 内兼容扩展（如新增子命令），大版本升级由双端同步切换

---

## 附录 A：帧示例

### A.1 DATA_REPORT（3 通道）

```
AA 55 0D 01 15 00                          # 帧头+type+cmd+len=21
64 00 00 00                                 # timestamp=100ms
03                                          # channel_count=3
00 00 00 00 80 41                           # ch0=16.0
03 DA 0A D1 42                              # ch3=104.421...
0A 9A 99 0A 42                              # ch10=34.65
XX XX                                       # CRC16
EE
```

### A.2 STATE_REPORT（3 状态）

```
AA 55 0D 08 0B 00
64 00 00 00                                 # ts
03                                          # count=3
00 03                                       # TRACE_MODE=LOCK(3)
01 01                                       # LOCK_FLAG=true
02 02                                       # GPS_FIX=3D
XX XX
EE
```

### A.3 EVENT_REPORT（LOCK_ACQUIRED, 无 payload）

```
AA 55 0D 09 07 00
64 00 00 00                                 # ts
03 00                                       # event_id=0x0003
00                                          # payload_len=0
XX XX
EE
```

---

## 附录 B：固件侧 API 草案（对下位机开发者）

协议实现和设备 profile **分离**：
- `components/debug/` 放**协议核心**（编码、发送、接收、CRC），所有设备共用
- `target/<hw>/application/app/debug/<hw>_debug_profile.c` 放**具体型号的通道/状态/事件注册表**

```c
/* ---- 协议核心 API (components/debug/debug.h) ---- */

/* 初始化 */
bool debug_v2_init(void);
bool debug_v2_set_meta(const char *fw_ver, const char *hw_type, const char *sn);

/* 通道注册 */
bool debug_v2_channel_register(uint8_t id, const char *name, const char *unit,
                               uint8_t group, uint8_t flags,
                               float min, float max);

/* 状态字注册 */
bool debug_v2_state_register_bool(uint8_t id, const char *name, uint8_t flags);
bool debug_v2_state_register_enum(uint8_t id, const char *name, uint8_t flags,
                                  const debug_enum_item_t *items, uint8_t count);

/* 事件注册 */
bool debug_v2_event_register(uint16_t id, uint8_t level, const char *name);

/* 周期上报（100Hz 调用，内部只打包已 set 的通道） */
bool debug_v2_data_set(uint8_t id, float value);
bool debug_v2_data_flush(void);   /* 实际打包并 send */

/* 状态字（值变化时才会触发上报） */
bool debug_v2_state_set(uint8_t id, uint8_t value);

/* 事件（立即上报） */
bool debug_v2_event_trigger(uint16_t id, const void *payload, uint8_t payload_len);


/* ---- 设备 profile 层 (afd01_debug_profile.c 示例) ---- */

void afd01_debug_profile_register(void)
{
    debug_v2_set_meta("afd01-1.3.2", "afd01", get_device_sn());

    /* channels */
    debug_v2_channel_register(0, "roll",   "°", 0, FLAG_CRITICAL, -180, 180);
    debug_v2_channel_register(1, "pitch",  "°", 0, FLAG_CRITICAL,  -90,  90);
    /* ... 其它通道 ... */

    /* states */
    debug_v2_state_register_bool(1, "LOCK_FLAG", FLAG_CRITICAL);
    static const debug_enum_item_t trace_mode_items[] = {
        {0, LVL_NEUTRAL, "STANDBY"},
        {1, LVL_WARN,    "SCAN_GLOBAL"},
        {2, LVL_WARN,    "SCAN_WIDE"},
        {3, LVL_INFO,    "LOCK"},
        {4, LVL_NEUTRAL, "MANUAL"},
    };
    debug_v2_state_register_enum(0, "TRACE_MODE", FLAG_CRITICAL,
                                 trace_mode_items, 5);
    /* ... */

    /* events */
    debug_v2_event_register(0x0003, LVL_INFO,  "LOCK_ACQUIRED");
    debug_v2_event_register(0x0004, LVL_WARN,  "LOCK_LOST");
    /* ... */
}
```

ufd45 同理实现 `ufd45_debug_profile_register()`，两套互不影响。

---

## 附录 C：afd01 参考 Profile（仅示例，非协议强制）

以下为 afd01 当前计划上报的通道/状态/事件清单，供下位机开发者起步参考。**ufd45 及未来型号应各自规划独立的 profile**。

### C.1 数据通道（afd01 示例）

| ID | 名称 | 单位 | group | critical | 来源 |
|----|------|------|-------|----------|------|
| 0  | roll           | °    | 0 | ✓ | locate_info |
| 1  | pitch          | °    | 0 | ✓ | locate_info |
| 2  | yaw            | °    | 0 | ✓ | locate_info |
| 3  | ant_az         | °    | 1 | ✓ | trace_beam.rx_angle[2] |
| 4  | ant_el         | °    | 1 | ✓ | trace_beam.rx_angle[1] |
| 5  | ant_skew       | °    | 1 |   | trace_beam.rx_angle[0] |
| 6  | tgt_az         | °    | 1 | ✓ | bp_body_view 目标方位 |
| 7  | tgt_el         | °    | 1 | ✓ | bp_body_view 目标仰角 |
| 8  | err_az         | °    | 3 |   | tgt_az - ant_az |
| 9  | err_el         | °    | 3 |   | tgt_el - ant_el |
| 10 | snr            | dB   | 2 | ✓ | trace_snr.snr |
| 11 | snr_avg        | dB   | 2 |   | 滑动平均 |
| 12 | yaw_compen     | °    | 3 |   | scan.cur_yaw_compen |
| 13 | pid_az_out     | —    | 3 |   | PID azimuth 输出 |
| 14 | pid_el_out     | —    | 3 |   | PID elevation 输出 |
| 15 | cpu_load       | %    | 5 |   | HEARTBEAT 同源 |

### C.2 状态字（afd01 示例）

| ID | 名称 | 类型 | critical | 说明 |
|----|------|------|----------|------|
| 0 | TRACE_MODE       | ENUM | ✓ | STANDBY/SCAN_GLOBAL/SCAN_WIDE/LOCK/MANUAL |
| 1 | LOCK_FLAG        | BOOL | ✓ | 锁星标志 |
| 2 | GPS_FIX          | ENUM | ✓ | NO_FIX/2D/3D/RTK_FIXED/DGNSS/RTK_FLOAT/STALE |
| 3 | INS_READY        | BOOL | ✓ | INS 对准完成 |
| 4 | PLL_LOCKED       | BOOL | ✓ | PLL 锁定（adf4002/lmx2594） |
| 5 | PA_ENABLED       | BOOL |   | 功放使能 |
| 6 | ANT_ENABLED      | BOOL |   | 天线使能 |
| 7 | WIZNET_LINK      | BOOL |   | 物理链路 |
| 8 | MODEM_CONNECTED  | BOOL | ✓ | 调制解调器就绪 |
| 9 | TLE_LOADED       | BOOL |   | TLE 已配置 |
| 10 | OTA_ACTIVE      | BOOL |   | OTA 升级中 |
| 11 | GNSS_SOURCE     | ENUM |   | UNKNOWN/MG902/BYNAV/MANUAL/MS6222 |

### C.3 事件（afd01 示例）

事件 ID 段分配建议（afd01）：

| 段 | 子系统 |
|----|--------|
| 0x0001 ~ 0x00FF | trace（跟踪）|
| 0x0100 ~ 0x01FF | modem |
| 0x0200 ~ 0x02FF | ins / locate |
| 0x0300 ~ 0x03FF | beampointing |
| 0x0400 ~ 0x04FF | transceiver / PLL |
| 0x0500 ~ 0x05FF | 系统 / 存储 / 网络 |
| 0xFFFF          | USER_MARK（协议保留，见 §8.1）|

常用事件：

| event_id | level | name | 说明 |
|----------|-------|------|------|
| 0x0001 | INFO  | SCAN_GLOBAL_START   | 进入全局扫描 |
| 0x0002 | INFO  | SCAN_WIDE_START     | 进入宽域扫描 |
| 0x0003 | INFO  | LOCK_ACQUIRED       | 锁星成功 |
| 0x0004 | WARN  | LOCK_LOST           | 失锁 |
| 0x0005 | INFO  | TRACE_MODE_CHANGED  | 模式切换（payload=new_mode）|
| 0x0006 | WARN  | SNR_BELOW_THRESHOLD | SNR 低于阈值 |
| 0x0101 | ERROR | MODEM_TIMEOUT       | 调制解调器超时 |
| 0x0201 | INFO  | INS_ALIGN_DONE      | INS 对准完成 |
| 0x0202 | WARN  | GPS_FIX_LOST        | GPS 失锁 |
| 0x0301 | ERROR | TLE_PARSE_FAIL      | TLE 解析失败 |
| 0x0401 | ERROR | PLL_UNLOCKED        | PLL 失锁 |
| 0x0501 | WARN  | FRAM_WRITE_FAIL     | 参数持久化失败 |

---

## Debug Tracking 场景仿真（0x11）

该命令只由 AFD01/AFD01C Debug 固件处理，Release 固件不提供。DATA 使用小端编码：

- 公共头：`schema:u8=1 | op:u8 | session_id:u32`。
- `op=0 START`、`op=1 SAMPLE` 的 DATA 固定 87 字节；公共头后依次为 `flags:u8`、`latitude/longitude:f64`、11 个姿态/运动/GEO `f32`、`sat_num:u32` 和 4 个 SNR 诊断 `f32`。
- `flags.bit0/1/2` 分别表示 `snr_valid/norm_valid/rx_online`。
- `op=2 STOP` 的 DATA 固定 6 字节。
- `session_id` 必须非零；活动会话只接受相同 ID，停止后的迟到包会被拒绝。

START/SAMPLE 连续 2000 ms 未到达时设备自动退出仿真。仿真期间设备强制关闭 TX；显式 STOP 或超时后恢复原 TX 策略，原请求仍成立时 TX 可能重新开启。

## INS 工程录制流（0x12）

支持此诊断的 AFD01A/B2/C/D App 在 support_full 或工程数据流开启时发送。Release 支持 kind 4、10、11，
Debug 另含其余高频输入和执行记录。默认客户总览关闭工程流。复用现有 envelope/CRC，小端编码，
不占用标量 channel ID，不改变 Product Service。普通 SDB v3 录制保存收到的全部原始 RX chunk，因此无需额外弹窗即可保留该流；
新解析器通过 `InsTraceRecord` 提供设备时标与对应字段。仅支持 kind 1～9 的解析器会累计解码错误，
原始 RX 字节仍可在新版重新解码。旧固件的录制不会生成缺失字段。

公共头固定32B：`schema:u8 | kind:u8 | source:u8 | health:u8 | seq:u32 | source_seq:u32 |
measurement_us:u64 | received_us:u64 | flags:u32`。
schema 1 支持下表全部 kind。schema 2 支持 kind 1 的 88B IMU 和 kind 2 的 164B GNSS。
未知 schema/kind、长度不匹配、非法 flags、非法枚举或非零保留字段按对应记录合同拒绝。

- `source/health` 为固件统一 nav_sensor 枚举；filter/update 的source/health为0，不代表传感器健康。
- `measurement_us` 为MCU单调测量/滤波时刻，`received_us` 为完整帧提交/consumer接收/快照时刻；不得用主机到达时间覆盖。
- `seq` 为原始topic或观测身份；filter/update采用本次状态的ms时刻。`source_seq=0`表示来源没有独立包序号。
- float无效值原样保留，用于定位数值或质量拒绝；解码成功不表示该输入被ESKF接受。

| kind | DATA总长 | 头后固定载荷与单位 |
|---:|---:|---|
| 1 IMU | schema1: 68B；schema2: 88B | `sample_type:u8,time_quality:u8,mount_rot:u16,dt:f32,temp:f32,gyro_or_delta[3]:f32,accel_or_delta[3]:f32`；schema2追加下述时间/结果尾字段 |
| 2 GNSS | schema1: 100B，schema2: 164B | `lat/lon:f64`；依次12个f32：MSL高、椭球高、水平/垂直位置std、N/E/D速度、地速、水平/垂直速度std、COG、COGstd；末尾`fix_class/raw_fix_type/raw_fix_flags/num_svs:u8` |
| 3 FILTER | 196B | 内部四元数、姿态std、bg与std、ba、静止证据、GNSS平移/激励资格、计数、载体速度辅助诊断、yaw量测累计注入，详见下文 |
| 4 RF | 80B | `target_generation/authority_epoch/rf_measurement_timestamp_ms:u32`；`type/ownership/reject/reserved:u8`；7个f32：value、variance、innovation、applied、beam_az、beam_el、SNR；最后`internal_shadow_correction_sequence:u32` |
| 5 UPDATE | 192B | 四组GNSS NIS与更新事实、实际增益、ZARU与数值诊断，详见下文 |
| 6 GEOMETRY | 120B | Tracking本轮 POSE 与 TARGET，详见下文 |
| 7 SNR_INPUT | 56B | Tracking owner 消费的 SNR 输入，详见下文 |
| 8 BEAM_ACTION | 76B | Tracking 波束动作意图，详见下文 |
| 9 BEAM_STATUS | 96B | antenna 波束发送状态，详见下文 |
| 10 YAW_FEEDBACK | 96B | Tracking 消费航向回执、结算及重基 |
| 11 MODEM_SNR | 48B | Modem 有效报告的原始位型、指示字节和业务值 |
| 12 STATIC_EL | 88B | 静态 EL 试验轮结算和控制 |
| 13 SCAN_POINT | 92B | AFD01C Debug 的 GLOBAL、WIDE 逐点判决 |

IMU为设备body FRD，`sample_type=0`时向量单位rad/s和m/s²，`sample_type=1`时为采样窗增量rad和m/s，dt为对应窗秒数；
mount_rot只说明上游已经应用的旋转，不得重复应用。温度单位℃，flags.bit0为温度有效。
IMU schema2 的偏移0–67保持 schema1 字段语义（schema字段值为2）：公共头 measurement_us 为原始测量时间，
received_us 为 locate callback 接收时间，time_quality 为原始输入的时间质量；A/B诊断标签不覆盖这些字段。
偏移68为 `driver_received_timestamp_us:u64`（driver完整帧解析提交时刻）；偏移76为
`filter_input_timestamp_us:u64`（本次拟输入内部滤波器的时间标签，不表示已接纳）；偏移84为 `input_result:u8`，
偏移85–87为保留字节，固定0。input_result只允许：0=未尝试；1=原测量/driver时间无效或原测量时间未前进；
2=timeline拒绝；3=timeline接纳且filter未输出；4=filter_updated。输入结果仍需结合FILTER状态时刻/计数判读，
不能由拟输入时间非零或出现TRACE记录推断滤波更新。上位机将尾字段原样提供于 `InsTraceRecord.values`，schema1不补造尾字段。
GNSS位置单位deg/m，速度m/s，COG及std为rad；flags.bit0..3依次为has_fix/ellipsoid_height_valid/velocity_valid/cog_valid。
RF的header.source_seq保存已发送命令身份；rf_measurement_timestamp_ms为原始RF测量时刻，公共measurement_us可为内部相对yaw传输后的状态时刻。
RF的internal_shadow_correction_sequence保存观测传输所依据的内部yaw校正身份；locate在锁内与当前filter身份比较，跨校正拒绝可由此追查。累计录制丢弃数仍由kind3记录。
RF value/innovation/applied为rad，variance为rad²，波束角deg，SNR为dB；flags.bit0/1表示accepted/affects_active_pose，影子ACK不得被当成业务姿态修正。

FILTER公共头之后：

1. `q_body_to_nav[4]`(wxyz)、`att_std_deg[3]`、`gyro_bias_dps[3]`、`bg_std_dps[3]`、`accel_bias_m_s2[3]`，均f32。
2. 7个f32：stationary gyro mean/std(dps)、accel mean/std(m/s²)、净位移(m)、要求净位移(m)、速度变化(m/s)。
3. 7个u32：ZARU接受数、yaw更新数、ZARU settle(ms)、update_mask、运动持续(ms)、激励计数、trace丢失数。
4. 12个u8：internal_state、stationary_reason、zaru_gate、filter_update_status、tilt_gate、motion_reason、motion_flags、yaw_regime、gnss_pv_reject、gnss_yaw_accepted、gnss_yaw_reject、stationary。
5. 载体方向诊断：`direction_measurement_us:u64,gnss_seq:u32,forward/lateral/down:f32,direction/external_assisted/valid/reserved:u8`。
   direction=0未知/1向前/2向后/3近静止；该诊断有独立GNSS时刻，external_assisted必须明确，不能冒充内部自主定向。
6. 偏移192的`yaw_correction_sum_deg:f32`：全部实际量测yaw注入之和，wrapped[-180,180]deg，不包含IMU传播；与nominal yaw共同复盘RF运输增量。

FILTER flags.bit0..3为RP有效/yaw有效/bias_stationary/最近P/V接受；motion_flags.bit0..2为真实平移/yaw辅助/bias学习资格。
FILTER至多20Hz，producer每次只记录内部ESKF公开快照，不以已选中北云的业务姿态替代。

UPDATE公共头后依次为水平位置、垂直位置、水平速度、垂直速度四个28B组：
`last_update_ms:u32,nis/residual_norm/effective_std:f32,update_count/reject_count:u32,status/recovery_reason/source/reserved:u8`。
随后6个f32：P/V raw/effective gyro-bias gain max、同期RAWIMU水平Δv(m/s)、IMU覆盖比、ZARU gain max、ZARU有效噪声(dps)；
4个u32：numeric_fault、covariance_repair、ZARU接受数、tilt接受数；4个u8：last_measurement/last_update/last_zaru_update/last_numeric_reason；最后yaw_correction_seq:u32（滤波更新确实改变内部yaw时递增，用于拒绝RF构造至consumer之间的校正竞态）。
UPDATE flags.bit0..3为initialized/healthy/covariance_psd/bias_converged。分组各有自身更新时间，不能将所有NIS解释成本拍新GNSS。

RF 直接观测补充流使用相同 header 和小端编码，kind 6–9 的 `source/health` 均为0，除 kind 9 的
`source_seq` 为 `tracking_command_seq`，其余为0。header 时间由毫秒乘1000表示，精度仍为毫秒。
无效 float 原样保留；接收输入或解码成功均不表示 ESKF 接受、硬件应用或物理 RF 生效。

- **GEOMETRY (6)**：`seq=pose.sequence`，measurement为pose源时刻，received为TARGET形成时刻。
  flags bit0–7 依次为 pose.valid、target.valid、TARGET ingest接受、relative_yaw_valid、
  internal_shadow_rp_valid、body_rate_valid、yaw_observation_affects_active_pose、external_heading_aligned。
  偏移32的7个u32依次为 pose_arrival_ms、target_timestamp_ms、target_sequence、target_id、
  pose_authority_epoch、internal_shadow_timestamp_ms、relative_yaw_timestamp_ms；偏移60的12个f32依次为
  heading/pitch/roll(deg)、gyro_x/y/z(dps)、relative_yaw、internal_shadow_roll/pitch/rp_std、
  target_azimuth/elevation（均deg）；偏移108为 correction_sequence:u32、correction_sum_deg:f32、
  motion_state:u8、reserved[3]=0。pose接纳须与后续动作身份精确关联，不从此flags推断。
- **SNR_INPUT (7)**：seq为Tracking消费的本地事件序号，measurement为原解析时刻，received为callback到达时刻。
  flags bit0–5依次为 input.valid、ingest接受、tracking_metric_valid、signal_present、normalized_valid、rx_online。
  偏移32依次为 owner_timestamp_ms:u32、raw_snr_db/normalized_snr_db/scan_loss_db/tracking_metric_db:f32、
  trace_dropped_records:u32。ingest接受不表示采样轮采用；丢失数为全局工程环累计值，增加时相关区间不能作为完整样本。
- **BEAM_ACTION (8)**：seq为action_sequence，measurement和received均为动作执行时刻。flags bit0/1为
  action.valid/probe_valid。偏移32的5个u32为 epoch、source_pose_timestamp_ms、source_pose_sequence、
  source_target_timestamp_ms、source_target_sequence；偏移52的5个f32为 azimuth_deg、second_angle_deg、
  offaxis_deg、probe_azimuth_deg、probe_second_angle_deg；偏移72为 probe_phase:u8、reserved[3]=0。
  此记录是登记和发布前的动作意图；须关联后续状态才能证明发送。
- **BEAM_STATUS (9)**：seq为antenna本地command_seq，source_seq为tracking_command_seq，两个时间均为状态形成时刻。
  flags bit0–3为 rx_online、tx_online、command_scan_loss_valid、tracking_probe_valid。偏移32的10个u32依次为
  command_timestamp、command_source_timestamp、command_imu_timestamp、command_rx_ms、tracking_epoch、
  coalesced_count、rx_send_start_ms、rx_send_done_ms、tx_send_start_ms、tx_send_done_ms；偏移72为
  source、beam_type、tracking_probe_phase、evidence（u8）；偏移76为 command_scan_loss_db、
  tracking_probe_az_deg、rx_angle[0..2]（f32）。evidence仅有 SEND_FAILED=0、BEAM_SENT=1；波束类型
  0=RX、1=TX、2=ALL。角度是阵面原生命令角，当前没有 ARRAY_APPLIED 或实测角证据。
  SEND_FAILED时done字段仍可能是非零的调用返回tick，不能由done非零判断完整发送。

**Release 与 Debug 的逐笔记录**

kind 10、11 均为 schema 1，source 和 health 为 0。measurement_us 使用 32 位毫秒乘 1000，
received_us 为设备启动后 64 位微秒。时标比对需考虑 32 位毫秒回绕。丢弃数为同一工程队列累计值，不能归属于单一类型。

- **YAW_FEEDBACK (10)** 的 seq 为动作号，source_seq 为回执中的修正后序号。两个时间依次为 locate 结果时刻和 Tracking 结算调用返回后记录时刻。
  flags bit0～5 依次为 INS 接受、Tracking 结算成功、进入主回执重基、几何与旧 Trim 有效、重基后 Trim 有效、命中影子事务。
  已结算的拒绝可出现 bit1=1 且 bit0=0。bit5 置位时不会重基活动姿态。
  偏移 32 为 tracking_epoch:u32、applied_error_deg:f32、actual_gain:f32、trace_dropped_records:u32。
  偏移 48 起依次为 11 个 f32，单位均为度。bit2 对应修正后的 roll、pitch、yaw，bit3 对应前后阵面名义方位和第二轴角以及旧双轴 Trim，
  bit4 对应新双轴 Trim。偏移 92 的 pose_sequence:u32 随 bit2 有效。上位机仅在对应标志成立时输出这些字段。
  kind 4 的 flags bit0、bit1 分别为 INS 接受和观测针对活动姿态。配对条件为同一连续启动段、相同 seq、
  kind 4 的 received_us 毫秒低 32 位等于 kind 10 的 measurement_us 毫秒，且记录先后顺序和身份唯一。
  缺对时保留原始记录。kind 4 的 authority_epoch、输入参考修正序号分别独立于 kind 10 的 tracking_epoch、结果修正序号。
- **MODEM_SNR (11)** 的 seq 为本次启动中有效报告本机计数，允许回绕，关闭录制期间继续推进。
  source_seq 和 flags 固定为零。两个时间依次为 Modem 解析时刻和业务接收记录时刻。
  偏移 32 起为 wire_snr_bits:u32、dal_snr_db:f32、trace_dropped_records:u32、modem_model:u8、indicator:u8、reserved:u16=0。
  型号 1 为 IOT_503，2 为 IOT_TJYD。wire_snr_db 由同一原始位型解释为 binary32。0xff800000 映射到业务零值，
  正负零保留各自位型。此记录只覆盖通过解析并送达业务回调的有效报告，不能证明物理采样时刻和 Tracking 消费结果。

AFD01C 静态 EL 试验 Release 另含 kind 12，schema 1，88 B。source、health、source_seq 为 0。
seq 为设备毫秒，允许同拍多条，measurement_us 为该值乘 1000。flags 位 0～2 依次表示四相配置、结算前已预热、结算时冻结。
32 起为小端 `<II4B11f`。前两项是 Tracking epoch 和累计丢弃数。其后是事件（1 查询、2 开、3 关、4 自动退出、5 轮结算）、
结果（0 成功、1 静态锁定条件不足、2 信号或保持、3 事务忙）、有效相位掩码和保留零。
浮点顺序为 +AZ、−AZ、+θ、−θ 的 SNR 中位数（dB），步距（°），死区后两轴梯度（dB/°），更新前 AZ、θ 及更新后 AZ、θ Trim（°）。
掩码低四位依次对应四相。仅事件 5 有相位和步距，掩码 15 且已预热才解释梯度。缺相或冻结不能作有效学习。
自动退出仅解释退出后的快照。开关事件以结果及实际配置为准，配置开启期间 HOLD 仍暂停。该记录不确认物理阵面执行。

**AFD01C Debug 逐点判决（kind 13）**

schema 1，92 B。source、health、source_seq 均为 0。seq 为非零判决序号。measurement_us 取结算时设备 32 位毫秒乘 1000，
received_us 为记录时设备微秒。flags 位 0～3 分别为首发有效（written）、动态 GLOBAL（aligned）、本轮完成（complete）、已有峰（has_peak）。

偏移 32 起按小端 `<7I4B7f` 编码。7 个 u32 依次是 tracking_epoch、trace_dropped_records、point_index（从 0 起）、
point_count、first_send_ms、snr_sequence、snr_timestamp_ms。4 个 u8 依次是 scan_stage（1 GLOBAL、2 WIDE）、
decision 和两个保留零。7 个有限 f32 依次是 yaw_deg、raw_snr_db、scan_loss_db、effective_loss_db、score_db、
peak_yaw_deg、peak_score_db。角度单位为度，信号和分数单位为 dB。

decision 1 为硬限跳过，2 为有效无信号，3 为动态 GLOBAL 有信号但缺比较量，4 为参与比较并保持峰，5 为更新峰，
6 为 GLOBAL 评分模式重开。重开时清峰且 complete 为假，其余判决的 complete 表示当前点是末点。
2～5 包含有效首发与采样，1 和 6 可有首发且无采样。首发与采样时间允许 0 ms。snr_sequence 为非零的 Tracking 输入序号，
按同一运行段的 kind 7 序号和源时刻关联，kind 11 使用独立的 Modem 序号。
仅 4、5 有比较分数并要求 has_peak，其中动态 GLOBAL 另带比较所用损失。峰位和峰分随 has_peak 有效。
所有无效字段填零，上位机从解码结果中省略这些字段。

kind6–9保留当前输入的准入事实，不补造Modem源帧序号、物理采样时刻或controller轮边界。
GEOMETRY的internal_shadow_rp_valid包含当前RP质量门；false不等于没有RP数值。
分析窗口须同时核对前后drop、Debug连续开启、SDB完整性和身份/时标；drop不变不是完整性充分条件。
Tracking的GEOMETRY/SNR_INPUT/ACTION排除仿真输入，STATUS仍记录antenna真实结果，分析排除仿真区间。

采集和发送采用既有单个有界Debug环：16槽，工程流最多占12槽，普通事件保留4槽；满时丢工程记录并计数，不阻塞IMU或滤波。
原有事件1秒去重不作用于INS_TRACE。发送失败及被普通事件挤出的工程记录也计入丢失数。
AFD01 App 的 Release 每槽 104 B，每 10 ms 最多发送 1 条。Debug 每槽 204 B，每 5 ms 最多发送 8 条。
kind 11 含包络为 57 B，按 25/50 Hz 约增加 1,425/2,850 B/s，另计低频回执及 SDB 分块开销。
切换录制时按设备时间排除上个区间的排队尾帧，丢失、重启或断链时单独分段。
以200Hz IMU、10Hz GNSS、20Hz FILTER+UPDATE计，净新增完整帧约24.6KB/s（不含原有遥测与RF观测）；
100Hz IMU时约16.9KB/s。计数/序号出现缺口的段不能作为完整原始重放验收。
新增100Hz GEOMETRY、50Hz SNR_INPUT、各约33Hz ACTION/STATUS，约增加22.4KB/s；加上100Hz IMU、
10Hz GNSS和各20Hz FILTER/UPDATE时约366条/s，另加 Modem 报告和低频航向记录。该频率是容量估算，实板丢失和
时序仍需核验；200Hz IMU或更密波束可能超限，不将不完整区间作为完整物理模型证据。

---

文档结束。
