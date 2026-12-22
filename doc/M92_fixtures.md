# M92 运维 MCP 夹具使用说明

本组共 15 个工具。四个查询工具允许只读调用，连接、采集、预检和动作需要 `full`。多实例运行时，所有调用传入同一个 `instance`。先取得用户对具体设备、端口或动作的明确授权。下文尖括号表示上一步返回的实际字段。

## MS-6222

| 顺序 | 工具 | 参数与判据 |
|---|---|---|
| 1 | `ms6222_ports` | `{}` 枚举本机串口。需现场核对 MS 对应串口，枚举结果不识别仪器型号。 |
| 2 | `ms6222_connect` | `{"port":"COM7"}`，macOS 使用列表中的完整设备路径。沿用独立 MS 页的 460800 波特率。保存 `connection_id`。 |
| 3 | `ms6222_status` | `{}` 查询。等待 `connected=true`。仅 `attitude.status=valid` 时使用 `attitude.angles` 的横滚、俯仰、航向角，单位为度。串口已打开与收到有效姿态是独立事实。 |
| 4 | `ms6222_capture_start` | `{"connection_id":"<connection_id>"}`，保存 `capture_id` 和 `evidence_dir`。沿用工程采集，原始串口记录由已有配置决定。 |
| 5 | `ms6222_capture_stop` | `{"connection_id":"<connection_id>","capture_id":"<capture_id>"}`。查询状态，等待 `capture` 由 `finalizing` 转为 `complete`、`incomplete` 或 `failed`。核对 `summary.json` 中的有效帧计数与写入错误。自动收尾采用 `INCONCLUSIVE`，精度另行判定。 |
| 6 | `ms6222_disconnect` | `{"connection_id":"<connection_id>"}`。等到 `connection_id` 为空，确认租约释放。 |

独立采集复用试产工作区的 MS 页面和参考租约。共享参考总线可能来自其他持有者，`connected` 和采集信息只描述独立 MS 页。打开手动 Shell 时先关闭其窗口。MCP Shell 占用同一串口、已有试产或人工会话时拒绝连接。人工采集由人工结束。打开、关闭和记录故障请查 `last_error`。

## 摇摆台

1. 调用 `motion_profiles({})` 核对 `selected`、型号、控制器地址、反馈端点和运动包线。使用已保存且选定的档案。首次未建档或需要换型时，先在运维版摇摆台页确认并保存。MCP 仅检查当前网卡和地址，网络未就绪时在设置中处理。
2. 现场人员逐项确认区域已清空、物理急停可用、夹具已固定后，才可调用 `motion_connect`。三项均须来自本次现场确认，禁止代填。该操作打开共享摇摆台工作区，申请独占租约并启动工程记录。
   ```json
   {"profile_id":"<profile_id>","sha256":"<sha256>","area_clear":true,"emergency_stop_available":true,"fixture_secured":true}
   ```
3. 保存返回的 `session_id`，用 `motion_status({})` 观察 `feedback`、`busy`、`safety_confirmed` 和 `last_error`。等待控制器 READY、新鲜反馈、运行状态正常且六轴无伺服错误。连接失败也需对仍持有的会话执行收尾。
4. 仅按用户明确指令执行下表对应动作。每次动作完成后才可继续。超时先查询状态，禁止盲目重发。
5. 空闲时调用 `motion_disconnect({"session_id":"<session_id>"})`，等待 `session_id` 为空，核对 `evidence_status` 与 `evidence_dir`。关闭不会主动执行归中。

| 工具 | 参数示例 | 含义 |
|---|---|---|
| `motion_pose` | `{"session_id":"<session_id>","roll_deg":1,"pitch_deg":0,"yaw_deg":0,"duration_ms":3000}` | 使用绝对 FRD 三轴角度，其余位置沿用档案中心。整姿态经过六缸逆解。 |
| `motion_center` | `{"session_id":"<session_id>","duration_ms":3000}` | 移到档案规定的中心姿态。 |
| `motion_preflight` | `{"session_id":"<session_id>","ramp_in_s":2,"steady_duration_s":10,"ramp_out_s":2,"roll":{"amplitude_deg":0.5,"frequency_hz":0.1,"phase_deg":0}}` | 后台编译，无运动。可组合 roll、pitch、yaw，省略轴保持关闭。总时长上限 600 秒，渐出至少 0.1 秒。 |
| `motion_run` | `{"session_id":"<session_id>","fingerprint":"<preflight.fingerprint>"}` | 只提交本会话预检通过的不可变轨迹，指纹单次使用。 |
| `motion_soft_stop` | `{"session_id":"<session_id>","request_id":"<action.request_id>"}` | 请求当前 MCP 轨迹渐出并归中。仅在 `action.state=running` 时使用。危险状态使用现场物理急停。 |

预检后查询 `motion_status.preflight`，从 `checking` 等到 `ready`，检查参数和行程余量。失败时查 `preflight.error`。运行阶段以 `action.request_id` 匹配请求，`submitted` 表示已提交，`running` 表示工作线程开始执行，`finished` 表示结果可查，`failed` 查看 `action.error`。定姿及归中需同时核对 `result.motion_stopped` 和 `result.target_guard_passed`。轨迹检查 `result.arrival`、`timing_fault` 及缓停时的 `center_confirmed`。控制器反馈与机械现场验收需分别留证。

## 离线验证边界

`test_ops_mcp_fixtures.py` 使用临时工位、实际租约、工作区和记录器，串口与控制器使用测试替身。覆盖只读查询、串口冲突与收尾、档案摘要、现场确认、反馈时效、越界拒绝、预检指纹、轨迹运行及缓停。真实网卡、串口、姿态精度、平台运动与物理急停未在本轮现场验收。
