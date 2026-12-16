# Satellite Debug Tool - Windows Quick Start / Windows 快速使用说明

## English

1. Download the Windows `.7z` package from GitHub Releases and extract it with 7-Zip.
2. Run `SatelliteTerminalManager.exe`.
3. If Microsoft Defender SmartScreen appears, select **More info** and then **Run anyway**.
4. Open **Settings**, choose **System default**, **Simplified Chinese**, or **English**, and confirm with **OK**.
5. In **Live**, select Serial or UDP, configure the connection, and select **Connect**.

The application stores user settings under `%USERPROFILE%\.satellite_debug_tool`.
See `user_manual_en.md` for the full English guide.

### Lingjing motion platform

1. Reserve `192.168.15.101/24` for this PC. Connect the terminal and the platform controller (`192.168.15.201`) to the same Ethernet switch. Keep the existing terminal subnet.
2. Start the operations edition. It checks the active addresses and routes and reuses a correctly configured adapter. On a static IPv4 interface it can add the missing address for the current Windows session. Review the adapter and approve UAC when prompted. DHCP interfaces receive read-only checks.
3. For multiple adapters or a cancelled prompt, open **Settings → Motion platform network**, choose the wired adapter and select **Save and recheck**. To configure manually, add the address with mask `255.255.255.0` and keep the original gateway and DNS.
4. Use `--production` to open the production workspace. The application communicates directly over UDP using local port 8410 and controller port 7408. Local network readiness and controller feedback are separate checks. Confirm clearance, emergency stop availability and fixture security before any motion.

## 简体中文

1. 从 GitHub Releases 下载 Windows `.7z` 压缩包，并使用 7-Zip 解压。
2. 双击运行 `SatelliteTerminalManager.exe`。
3. 如果 Microsoft Defender SmartScreen 拦截，请选择“更多信息”，再选择“仍要运行”。
4. 打开“设置”，选择“跟随系统”“简体中文”或“English”，按“确定”立即生效。
5. 在“实时”页选择串口或 UDP，填写连接参数后点击“连接”。

应用配置保存在 `%USERPROFILE%\.satellite_debug_tool`。
完整中文说明见 `user_manual.md`。

### 灵境摇摆台

1. 为本机预留唯一的 `192.168.15.101/24`，把终端和摇摆台控制器 `192.168.15.201` 接到同一台交换机，保留终端原网段。
2. 启动运维版。软件先检查活动地址和路由，正确配置直接复用。静态 IPv4 网卡缺少地址时，核对网卡后批准 UAC 授权，地址在本次系统运行期间有效。DHCP 网卡只读检查。
3. 多块网卡或取消授权后，打开“设置 → 摇摆台网络”，选择有线网卡，点击“保存并重新检查”。手动配置时使用掩码 `255.255.255.0`，保留原网关和 DNS。
4. 使用 `--production` 进入试产工作区。上位机通过本机 UDP 8410 与控制器 UDP 7408 直连。本机网络就绪后仍需检查控制器反馈。开始动作会话前确认运动区域、急停和夹具固定状态。
