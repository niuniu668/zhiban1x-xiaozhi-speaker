# v0.2 — 新增无 USB 控制通道（sair_agent）与双通道调度

发布日期：2026-12-20

本版本在 v0.1 基础上合入已验证的 **`sair_agent` 无 USB / 无 ADB 控制通道**与双通道调度，使智伴1X（小智社区固件）在拔掉 USB 后也能通过局域网接收音乐台播放与停止命令。仓库继续保持“仅源码与构建脚本、不提交预编译二进制”的原则。

## 本版新增与变更

- **机器人端 `sair_agent`（`agent/`）**：
  - `sair_agent.c`：纯 C、静态 ARMv7（cortex-a5 / musl）守护进程，仅出站向服务端媒体端口发起 HTTP 长轮询（`POST /agent/poll`），不监听端口、不执行 shell、不读麦克风、不记录密钥或完整 URL。
  - `build-agent.cmd`：已泛化，支持通过环境变量 `ZIG` 或 `PATH` 中的 **Zig 0.13.0** 编译（不再写死本机路径）。
  - `sair_agent.conf.example`（RFC 5737 占位 IP）、`sair_agent_watchdog.sh`、`test_campus.sh`（开机钩子参考，LF-only）及 [`agent/README.md`](agent/README.md)。
- **服务端双通道调度（`server.py`）**：
  - 新增 `POST /agent/poll`（限定来源 IP 等于 `robot_source_ip`），双向 HMAC-SHA256 签名、32-hex nonce 绑定、60 秒重放窗口、常量时间比较、`cmdid` 单调去重及 ack 机制。
  - `agent` 在线时优先经 `agent` 下发命令；离线或未配置 `agent_key` 时自动回退到原有的 `ssh → adb` 通道。
  - `/api/status` 新增 `agent` 在线状态与统计字段。
- **Windows 体验优化**：`server.py` 与 `probe_robot.py` 调用 `ssh` / `ffmpeg` 子进程时启用 `CREATE_NO_WINDOW`，避免 `pythonw` 启动时闪现控制台窗口。
- **配置与兼容迁移**：`config.example.json` 新增 `agent_key`（64 位 hex 全零占位；使用前请生成随机值替换）。该字段可选，保留原 v0.1 配置仍可启动并回退至 ADB 通道。

## 构建与校验参考

- 参考目标：`zig cc -target arm-linux-musleabi -mcpu=cortex_a5 -Os -static`（Zig 0.13.0）。
- 真机已验证的旧构建参考体积：`sair_agent` 42,032 B（本发布版 `sair_agent.c` 移除了硬编码默认 IP，要求配置文件显式填写 `host`；如需二进制请按 `agent/README.md` 自行编译）。

## 已知限制 / 安全提示

- `sair_agent` 当前为 HTTP + HMAC 签名（无 TLS），仅限可信局域网/校园网使用；`/var/upgrade` 多为 vfat 分区，文件权限位可能不生效。
- 部署时 `test.sh` 与 `sair_agent_watchdog.sh` **必须保持 LF-only 行尾**（CRLF 会导致 BusyBox `sh` 无法解析）。
- PC / 机器人若经 DHCP 更换 IP，需同步更新 `config.json` 与 `/var/upgrade/sair_agent.conf`。
- 电脑声音投送仍未做 30 分钟以上长时压测，延迟约 1.5–4 秒；Windows 本机扬声器默认仍会响。
- 不支持外链直链点歌、多用户/多房间、DLNA/AirPlay/蓝牙或麦克风采集；Windows 防火墙规则需管理员手动配置。

## 致谢与许可

感谢小智（xiaozhi）社区固件生态、Navidrome 与 FFmpeg。本仓库不含固件、预编译二进制或素材；原创代码与文档采用 [MIT License](LICENSE)。
