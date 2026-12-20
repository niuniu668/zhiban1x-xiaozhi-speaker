# Changelog

本项目版本按“主版本.次版本”简写。

## v0.2 — 2026-12-20

### Added

- 新增无 USB / 无 ADB 控制通道 `agent/`：`sair_agent.c`（纯 C、静态 ARMv7 / musl、仅出站 HTTP 长轮询）、泛化构建脚本 `build-agent.cmd`（支持 `ZIG` 环境变量或 `PATH` 中的 Zig 0.13.0）、`sair_agent.conf.example`、`sair_agent_watchdog.sh`、`test_campus.sh` 参考启动钩子与 `agent/README.md`。
- `server.py` 新增 `POST /agent/poll` 长轮询接口（限定 `robot_source_ip`）、HMAC-SHA256 双向签名校验、32-hex nonce 绑定、60 秒重放窗口、常量时间比较、`cmdid` 单调递增去重与 ack 机制。
- `/api/status` 返回 `agent` 在线状态、最近心跳秒数、待处理命令号及统计计数（`polls` / `acks` / `via_agent` / `via_adb` / `rejected`）。
- `config.example.json` 新增 `agent_key` 64 位 hex 占位字段（兼容迁移时若不填则告警并回退 ADB）。
- `.gitignore` 增加本地编译产物与运行文件（`agent/sair_agent`、`agent/sair_agent.conf`、`agent/sair_agent.key`）。

### Changed

- `send_robot_command` 改为双通道调度：`sair_agent` 在线时优先经 `agent` 下发并等待 ack；离线或未配置 `agent_key` 时自动回退到原有的 `ssh → adb` 通道。
- `server.py` 与 `probe_robot.py` 在 Windows 下调用子进程（`ssh` / `ffmpeg`）时设置 `CREATE_NO_WINDOW`，避免 `pythonw` 启动时闪现控制台窗口。
- `sair_agent.c` 发布版移除硬编码默认主机地址，`host` 改为配置必填项。
- 更新 `README.md` 与 `RELEASE_NOTES.md`，补充 `sair_agent` 架构、安全边界、迁移说明、LF-only 行尾注意事项与已知限制。

### Verified

- `sair_agent` 经 Zig 0.13.0 编译为静态 ARMv7 二进制（参考体积 42,032 B；仓库不提交预编译二进制）。
- 验证双通道控制流程、`agent` 签名/nonce/URL 白名单校验、离线回退 ADB 及无弹窗子进程启动。

### Known limitations

- `agent` 协议为 HTTP + HMAC 签名（无 TLS），仅限可信局域网/校园网使用；机器人 `/var/upgrade` 多为 vfat，文件权限位限制有限。
- PC/机器人经 DHCP 换 IP 后需同步更新配置；机器人端脚本必须保持 LF-only。
- 仍未做 30 分钟以上连续投送压力测试；投送时本机扬声器默认仍响；不支持外链直链点歌、多用户/多房间、DLNA/AirPlay/蓝牙。

## v0.1 — 2026-12-18

### Added

- 基于 Python 标准库的本机音乐服务与中文控制网页：Navidrome 搜索、随机推荐、点播与停止。
- Navidrome Subsonic 流式音频代理：MP3/WAV 原样转发，FLAC/M4A 等由服务端转码为 MP3 320 kbps 后转发；机器人只拿到随机 UUID 媒体短链，不接触 Navidrome 凭据或 token。
- 临时网络音响：网页上传 MP3/WAV（单文件 ≤50 MB）后播放、列出与删除。
- Windows 系统声音投送：标准库 `ctypes` 实现 WASAPI loopback 捕获默认播放设备混音，FFmpeg 编码 160 kbps MP3，经无限 chunked HTTP 流向机器人实时投送。
- 控制链路 `ssh → adb → /tmp/sair_cmd.json + SIGUSR1`，命令仅允许 `play_url` / `stop_media`。
- 双端口安全边界：控制面仅 `127.0.0.1`；媒体面只读并按机器人来源 IP 白名单过滤。
- PowerShell 启动、停止与当前用户登录后自启脚本，以及只读探测脚本 `probe_robot.py`。
- `config.example.json`（脱敏模板）与本 README；不包含真实凭据或内部网络信息。

### Verified

- 在 Windows 主机 + Linux ADB 跳板主机 + 智伴1X（`sair 4.2.6`）+ Navidrome 0.64.2 上真机验证：搜索、FLAC→MP3 320k 与 MP3 播放/停止、MP3/WAV 上传播放/停止。
- 验证 WASAPI 捕获到非静音系统混音，投送短时（约 7–8 秒/次，共两次）机器人起播/停止、停止后采集与 FFmpeg 均回收。
- 验证来源 IP 白名单、投送与点歌互斥、重复开始不产生第二路。

### Known limitations

- 未完成 30 分钟以上连续投送/丢流压力测试。
- 投送仅覆盖默认播放设备的系统混音；本机扬声器默认仍响，“仅机器人出声”的虚拟音频设备切换未实测。
- 不支持外链直链点歌、多用户/多房间、DLNA/AirPlay/蓝牙；Windows 防火墙规则需管理员手动配置。
