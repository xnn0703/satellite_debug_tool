# M91 运维版 MCP 工程 App 升级方案

用户已确认实施 M91 并安装本次 Release 构建的 beta App，配套[验收标准](M91_ops_mcp_ota_acceptance.md)。

- 在运维版 full 权限下提供工程 App OTA 发起和状态查询，复用已连接的客户 UDP 会话和 OtaController。以显式 endpoint、设备型号、SN、UID、当前版本、目标镜像和摘要绑定本次请求，传输期间冻结字节。拒绝录制、设备事务、Shell 冲突、失联及身份不清。升级期间保护断开、重入和进程关闭。
- 范围限定本机构建的 AFD01C Release App。核对相邻构建清单、BIN 文件名、产品、构建模式、目标版本和 SHA-256，明确区分 Release 构建和 beta 版本标记。仅对用户确认的 App 发起一次升级，不更改 Boot、工厂区或参数。使用 DEBUG v2 OTA，Shell 仅用于只读核对。
- 本次候选为 12 月 21 日 20:08 的 afd01c_app_0.0.143_beta.bin，SHA-256 为 e0ea6e338a3d3f175f95379c4e2b77dd15a593c48363789e769aeb5b579d8a24。设备当前 V0.0.136 release，192.168.251.12:4004。仅安装本次确认的 0.0.143_beta，保留 Boot。
- 启用新代码后核对原目标身份和忙状态，再经 MCP 发起。记录传输阶段、返回身份及版本。异常保留故障原文和已确认阶段，禁止盲目重发。补充使用说明和实机证据。
