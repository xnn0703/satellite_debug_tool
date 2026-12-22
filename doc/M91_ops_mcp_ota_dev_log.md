# M91 工程 App 升级记录

[计划](M91_ops_mcp_ota_plan.md) · [验收](M91_ops_mcp_ota_acceptance.md) · [操作指南](ops_mcp_guide.md#固件升级)

## 2026-12-21 实机

用户确认安装 Release 构建中的 beta App。通过 Codex 的 satellite-ops 对 192.168.251.12:4004 执行了一次 firmware_upgrade。只写 App，Boot 保持原样。

| 项目 | 证据 |
| --- | --- |
| 身份 | AFD01C，SN AFD01C-202609N011，UID 003800473133510C35363338 |
| 升级前 | V0.0.136 release 8f19798e6a74.d |
| 构建 | cmake-build-release/target/afd01c/app/afd01c_app_0.0.143_beta.bin，784392 字节，SHA-256 为 e0ea6e338a3d3f175f95379c4e2b77dd15a593c48363789e769aeb5b579d8a24 |
| 任务 | 63aaeee17f574d339543e6f94b206385，22:46:25 开始，22:46:46 校验通过，22:47:17 设备返回 |
| 传输 | 运维 application.log 记录 BEGIN READY、序号 0 至 1532 的 DATA 回执和 END VERIFIED |
| 重启回读 | 同一地址、型号、SN、UID，DEBUG 和 Product 两个来源均为 V0.0.143 beta a87b51114915.d |
| 设备 Shell | MCP 执行 ota status，OTA NONE、err_rst_cnt=0、app_boot_state=1。原始记录位于运维数据目录 tcp_shell_sessions/20261221T144750Z-a5038467 |

## 状态机和验收差异

这次设备应用结果由独立回读确认。首次 firmware_status 在重启时返回 transaction_active，未自动给出 target_version_confirmed。已用运行时测试复现。设备重启期间先出现 stale，再出现设备时间回绕导致遥测代际切换，原事务网关提前撤销了回读资格。运行时现在将校验后等待返回设为独占的 VERIFYING_RETURN，保留只读核验，清除旧代际证据，在新代际核对全部原有来源和目标构建。另修正正式 release 字符串解析。M92 安装姿态保存重启复用相同的返回阶段。

软件覆盖错误目标、摘要、清单、镜像角色和向量、旧版本、忙碌与权限、重复请求保护、重启后跨代际回读、构建标识。M91 共 170 个测试文件分五组通过 3073 项。关键回归为 test_verified_udp_ota_reserves_readback_through_stale_and_clock_reset。修复后未为验证自动终态重复刷写，后续授权升级时再做该项现场验收。结果仅保留本进程最近一笔，退出后以设备回读和日志为准。
