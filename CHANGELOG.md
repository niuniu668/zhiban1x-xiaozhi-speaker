# Changelog

本项目版本按“主版本.次版本”简写，本版本为 `v0.1`。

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
