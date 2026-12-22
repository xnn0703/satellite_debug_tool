# M92 自动化批次和离线回放

所有工具都可传 `instance` 指定运维版进程。批次沿用同一工作区的配置、参与设备、租约和归档。查询不会打开生产页面，也不会启动设备发现。只有 full 模式允许创建、执行和释放批次，以及打开和关闭回放。

## 自动化测试

1. 用 `batch_catalog()` 查产品模板、工位、参考传感器和电源。传入 `template_id` 可看单份模板内容。先在设置中保存需要的工位、标定和存储目录。
2. 明确要准备批次后，调用 `batch_create(batch_id="TEST-001", operator="张工", template_id="实际模板ID", device_count=1, station_id="实际工位ID")`。设备数为 1 至 4。独立车载模板改传 `reference_id`，与 `station_id` 二选一。准备会启用设备发现、冻结配置并准备录制，输出路径为 `output_dir`。
3. 调用 `batch_status(include_recipe=true)` 核对冻结的配方、型号、数量、设备、工位和 `configuration_sha256`。台架启动可能触发供电、摇摆、固件升级和参数写入。只在用户明确要求执行该批次后调用 `batch_start(batch_id="TEST-001", configuration_sha256="上一步的完整摘要")`。自动化测试沿用正式流程，允许设备尚未上电，供电后等待数量、身份和完整采集准入。摇摆台网络仅检查当前配置，需要调整时先在运维版设置中处理。
4. 用 `batch_status()` 观察 `preparation`、`admission_detail`、`fixtures`、`sessions`、`progress` 和逐设备 `attempts`。收到启动响应仅表示调用已返回。终态后核对 `archive_active`、`archive_retry_required` 和 `artifacts`，报告与证据保存在本机。归档失败用 `batch_retry_archive(batch_id="TEST-001")` 重试。收尾完成后用 `batch_next(batch_id="TEST-001")` 释放当前批次，文件保留。
5. 需要中止就调用 `batch_abort(batch_id="TEST-001")`，随后检查 `abort_state`、`abort_error` 和归档状态。软件中止不能代替现场急停。调用超时时先查询批次状态，避免重复启动或中止。

挂起的批次可以保留在当前工作区，也可用 `batch_next` 释放。重新打开时从 `batch_suspended()` 选择准确的 `batch_id` 和 `output_dir` 传给 `batch_resume`。核对 `identity_checks`，待冻结设备身份全部一致并确认本机已完成安装标定后，按明确指令调用 `batch_start_vehicle(batch_id=…, configuration_sha256=…)`。当操作员明确报告现场事件发生，才调用 `batch_vehicle_event(batch_id=…, event="driving_started")`，支持的事件还有 `power_off` 和 `power_on`。必须匹配 `expected_operator_action`，禁止从等待状态推断动作已经发生。

## 离线回放

| 调用 | 结果 |
| --- | --- |
| `playback_open(path="/绝对路径/记录.sdb", view="customer")` | 后台解析，返回 `playback_id`。工程原始通道改用 `engineering`。 |
| `playback_status(playback_id=…)` | `ready` 后查看文件设备、`source`、`first_ms`、`last_ms`、`channels`。解析失败时看 `reason`。 |
| `playback_window(playback_id=…, channel_id=0, start_ms=100, end_ms=2100, limit=512)` | 选择上一步实际通道和范围。闭区间，以回放显示时间轴的毫秒为单位。每页最多 1024 对时间和值，空值表示数据断点或非有限值。用 `next_cursor` 原样传入同一查询的 `cursor` 查看下一页。 |
| `playback_close(playback_id=…)` | 取消构建并释放缓存。若返回 `closing`，稍后重复关闭直到 `closed`。失败的加载也应关闭。 |

每个实例同时保留一份 MCP 回放，与可见回放页面分开。仅接受本机可访问的绝对路径、常规文件、`.sdb` 扩展名和 SDB 文件头。原始 SDB 保留，查询使用本机临时 SQLite，关闭时清理。导入器可在原文件旁保留可重建的 `.sdbi` 稀疏索引。文件内容仅作为数据处理。

## 验收记录

`PYTHONPATH=. .venv/bin/python -m pytest -q satellite_debug_tool/tests/test_ops_mcp_batch.py` 覆盖只读入口、批次准备和中止、启动核对、车载身份与事件、网络预检、两种 SDB 投影、分页和释放。测试隔离用户目录，设备发现、系统网络读取和硬件启动使用测试替身。未操作现场设备，真实供电、运动、装车和带设备报告待独立验收。
