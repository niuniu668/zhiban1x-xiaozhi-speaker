# 智伴1X 小智音乐台 / Windows 网络音响

> **v0.2** · 独立开源扩展，不是官方固件。把一台运行小智（xiaozhi）社区固件的智伴1X变成可点播个人曲库、也能实时播放 Windows 电脑声音的局域网音箱；现已支持**无 USB / 无 ADB** 的 `sair_agent` 出站长轮询控制通道。

浏览器打开本机控制页即可：用 Navidrome 搜歌/点歌、上传临时 MP3/WAV、或者点一下“开始投送电脑声音”，把 Windows 默认播放设备的声音送到机器人。

本仓库包含运行在 Windows 上的**小智音乐台服务端与前端**（Python 标准库 + PowerShell 脚本），以及可选的机器人端 **`sair_agent` 源码与构建/守护脚本**（纯 C，静态 ARM musl）。不包含机器人固件、预编译二进制、Navidrome、FFmpeg 或任何素材，也不修改机器人固件。

## 核心功能

- **Navidrome 点歌台**：中文网页搜索/随机点歌、显示歌曲格式与歌手；MP3/WAV 原样流式转发，FLAC/M4A 等由 Navidrome 服务端转成 MP3 320k 后转发。
- **临时网络音响**：网页上传 MP3 或 WAV（≤50 MB）即传即播，2 小时自动清理。
- **Windows 系统声音投送**：通过 Windows WASAPI loopback 捕获默认播放设备正在播放的系统混音（不打开麦克风），经 FFmpeg 实时编码为 160 kbps MP3，以无限长度 HTTP chunked 流推给机器人。听音乐/看视频延迟约 1.5–4 秒，**不适合通话或实时监听**。
- **无 USB 控制通道（v0.2 新增）**：机器人端运行轻量 C 守护进程 `sair_agent`，仅出站向服务端媒体端口发起 HMAC-SHA256 签名的 HTTP 长轮询（`/agent/poll`），拔掉 USB 后也能收发 `play` / `stop` 并回传 ack。`agent` 在线时优先走 `agent` 通道，离线或未配置 `agent_key` 时自动回退到原有的 `ssh → adb` 通道。
- **一键停止与互斥**：点歌与电脑声音投送共用一条机器人播放会话；投送期间普通点播返回 `409`，停止后恢复。
- **零第三方 Python 包**：WASAPI 捕获用标准库 `ctypes` 实现；FFmpeg 只负责音频编码；Windows `pythonw` 下子进程启用 `CREATE_NO_WINDOW`，避免弹窗闪烁。

## 架构

```
浏览器（仅本机）
   │ http://127.0.0.1:<control_port>/
   ▼
Windows 服务端 server.py
   ├─ 控制面：页面 + /api/*（只绑 127.0.0.1；/api/status 含 agent 在线与统计）
   ├─ 媒体面：绑 <media_host>:<media_port>，只接受机器人来源 IP
   │      ├─ GET  /s/<uuid>.<ext>（只读音频流）
   │      │    ├─ Navidrome：搜歌/取流（Subsonic API，仅服务端持有凭据）
   │      │    ├─ 上传：本地 MP3/WAV
   │      │    └─ WASAPI loopback → FFmpeg → MP3 实时流
   │      └─ POST /agent/poll（v0.2：sair_agent HMAC-SHA256 签名长轮询）
   └─ 控制链路（双通道，优先 agent）：
          ├─ 主通道（无 USB）：sair_agent 主动出站长轮询 → 原子写 /tmp/sair_cmd.json + SIGUSR1
          └─ 回退通道（兼容 v0.1）：ssh <ssh_host> → adb shell → 原子写 /tmp/sair_cmd.json + SIGUSR1
```

- 控制面仅绑定 `127.0.0.1`；媒体面与机器人之间走局域网。
- 机器人收到的播放地址只有 `live://http://<media_host>:<media_port>/s/<随机UUID>.<ext>`，**不含** Navidrome 账号、密码或 Subsonic token。
- 下发命令只允许 `play_url` 与 `stop_media`；URL 严格白名单，不拼接用户输入到 shell。
- 机器人端使用现有的 `/tmp/sair_cmd.json` 命令文件：`{"cmd":"play_url","url":"live://http://..."}` 或 `{"cmd":"stop_media"}`，并给 `sair_main` 发 `SIGUSR1`。

## 环境要求

- **Windows 10/11**（已在 Windows 上实测；WASAPI loopback 不支持 Linux/macOS）。
- **Python 3.10+**，不需要 `pip install` 任何包。
- **FFmpeg**：需带 `libmp3lame` 编码器；放在 `PATH` 里，或通过环境变量 `ZHI_BAN_FFMPEG` 指向可执行文件。可用 `ffmpeg -encoders | findstr libmp3lame` 自查。
- **机器人**：已刷入社区小智固件的智伴1X（本版本在 `sair 4.2.6` 上验证），其播放接口支持 `live://http://...`、`play_url`/`stop_media` 命令文件路径及 `SIGUSR1`。机器人能访问 Windows 的 `media_host:media_port`。
- **Navidrome**：可访问的 Subsonic API 服务（本版本在 Navidrome 0.64.2 上验证）。
- **可选（仅使用 ADB 回退通道 / 首次部署 agent 时需要）**：
  - Windows 自带 OpenSSH 客户端 `ssh`，可免密登录一台通过 USB 连着机器人并装有 `adb` 的 Linux 主机（`adb_path` 填绝对路径）；也可把 `ssh_host` 指向本机（若本机直接有 `adb` 且 ssh 可回连）。
- **可选（构建 `sair_agent` 时需要）**：
  - **Zig 0.13.0**（交叉编译 `arm-linux-musleabi` / `cortex_a5` 静态二进制；仓库不提交预编译二进制）。
- 如需机器人自动连校园网/热点，这是固件与系统侧配置，本仓库不包含也不负责。

## 安装与启动

1. 下载或 `git clone` 本仓库到任意目录（下文记为仓库目录，脚本按自身目录定位文件）。
2. 在 `%USERPROFILE%\.zhiban-speaker\` 新建 `config.json`（也可放到其它路径并用环境变量 `ZHI_BAN_CONFIG` 指定）。模板见 [`config.example.json`](config.example.json)，**不要把真实配置提交到 Git**。
   - 若要启用无 USB 的 `sair_agent` 通道，请生成随机 64 位 hex 密钥填入 `agent_key`：
     ```powershell
     python -c "import secrets; print(secrets.token_hex(32))"
     ```
     **切勿使用模板中的全零占位值**。
   - **从 v0.1 升级兼容说明**：`agent_key` 为可选字段；保留原 v0.1 `config.json` 仍可正常启动，服务端会打印告警并继续使用 ADB 回退通道。启用 `agent` 通道时再补上 `agent_key` 并在机器人端写入相同的密钥文件即可。
3. 安装依赖：只需确认 Python 和 FFmpeg 可用；`pythonw.exe` 不在 `PATH` 时，可设置 `ZHI_BAN_PYTHONW` 指向完整路径。
4. 启动：

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\start.ps1
   ```

   浏览器打开 **`http://127.0.0.1:<control_port>/`**（默认 `18082`）。

5. 可选：注册当前用户登录后自启（只在启动文件夹放一个快捷方式，不需要管理员权限）：

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\install-startup.ps1
   ```

6. 停止服务：

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\stop.ps1
   ```

运行日志在仓库目录的 `logs\`，PID 写在 `server.pid`，上传缓存位于 `uploads\`；这些均已列入 `.gitignore`，不要提交或分享真实日志。

## 部署无 USB 控制通道（`sair_agent`）

完整协议与说明见 [`agent/README.md`](agent/README.md)。简明步骤：

1. **构建**（需要 Zig 0.13.0，加入 `PATH` 或设置环境变量 `ZIG`）：

   ```cmd
   set ZIG=C:\path\to\zig-windows-x86_64-0.13.0\zig.exe
   agent\build-agent.cmd
   ```

   默认输出 `agent\sair_agent`（已列入 `.gitignore`，不会提交）。

2. **上传并配置机器人端**（首次部署通常通过 USB/ADB 完成）：
   - `/var/upgrade/sair_agent`（`chmod 755`）
   - `/var/upgrade/sair_agent.conf`（参考 [`agent/sair_agent.conf.example`](agent/sair_agent.conf.example)，填写 Windows `media_host` 与 `media_port`，`host` 为必填）
   - `/var/upgrade/sair_agent.key`（64 位随机 hex，`chmod 600`，与 Windows `config.json` 中 `agent_key` 完全一致，**不要提交**）
   - `/var/upgrade/sair_agent_watchdog.sh`（`chmod 755`，退出后 3 秒重启）
3. **配置开机拉起**：在 `/var/upgrade/test.sh` 中后台启动 watchdog（参考示例见 [`agent/test_campus.sh`](agent/test_campus.sh)，操作前务必备份原 `test.sh`，并根据自己设备情况决定是否保留 `xwebd` / `ipgw_boot.sh` 等既有钩子）。
4. **LF-only 行尾警告**：`test.sh` 与 `sair_agent_watchdog.sh` **必须是 LF-only**。在 Windows 下保存为 CRLF 会导致 BusyBox `sh` 解析失败、重启后 agent 无法拉起（实测踩坑）。部署后建议拉回核验不含 `\r`。
5. **验证**：重启或启动 `sair_agent_watchdog.sh` 后，打开本机控制页或请求 `http://127.0.0.1:<control_port>/api/status`，查看 `agent.online` 是否为 `true` 及 `stats.polls` / `stats.acks` 递增。此后可拔掉 USB，直接点歌与投送。

## 配置字段

| 字段 | 说明 |
|---|---|
| `navidrome_base_url` | Navidrome 地址（含 `/music` 前缀，例如模板中的占位地址；必须让 Windows 可访问） |
| `navidrome_user` / `navidrome_password` | 专用 Navidrome 账号；只从受限配置读取，不下发前端或机器人 |
| `control_host` | 控制面监听地址，保持 `127.0.0.1`，不要填 `0.0.0.0` |
| `control_port` | 本机网页/API 端口，默认示例 `18082` |
| `media_host` | Windows 的局域网 IP，且机器人能连通；不能填 `127.0.0.1` |
| `media_port` | 只读音频流与 `agent` 长轮询端口，默认示例 `18081` |
| `robot_source_ip` | 机器人访问媒体口时的来源 IP（精确匹配；机器人换 IP 后需更新） |
| `ssh_host` | 本机 OpenSSH `config` 中能免密登录的 Linux ADB 跳板主机别名（ADB 回退通道使用） |
| `adb_path` | ADB 在 `ssh_host` 上的绝对路径（ADB 回退通道使用） |
| `agent_key` | （v0.2 新增，可选）64 位随机 hex 共享密钥，与机器人 `/var/upgrade/sair_agent.key` 一致；留空或缺失则禁用 agent 通道，回退 ADB |

建议给配置文件设置仅当前用户可读的 ACL（例如 `icacls "%USERPROFILE%\.zhiban-speaker\config.json" /inheritance:r /grant:r "%USERNAME%:(R,W)" "SYSTEM:(F)" "Administrators:(F)"`）；并给 Navidrome 建专用低权限账号，定期更换密码与 `agent_key`。`ZHI_BAN_CONFIG` 可覆盖配置路径。

## 使用方式

- **曲库点歌**：在搜索框输入歌名/歌手，点播放；或使用随机推荐；随时可点“停止播放”。
- **上传播放（临时网络音响）**：选一个 MP3/WAV 上传后点播放；可删除已上传文件。
- **把机器人当 Windows 音箱**：在“电脑声音投送”区域点“开始投送电脑声音”，然后在 Windows 正常播放任何声音；点“停止投送”结束并回收采集与编码进程。
  - 默认 **Windows 本机扬声器仍会响**。若只希望机器人出声，可在 Windows 声音设置里把输出切到虚拟音频设备；这项“仅机器人出声”的切换未纳入自动验证范围。
  - 投送是系统播放混音回环捕获，**不会打开麦克风**；不把原始音频落盘，只保留峰值/字节数等诊断计数。
- 页面提示“命令已下发”仅表示命令写入并通知了机器人，**不代表已实际出声**；以声音或机器人日志为准。

## 安全边界

- 控制面只绑 `127.0.0.1`；**不要把控制端口映射到公网或局域网**。需要远程访问时，通过 SSH 本地端口转发到运行服务的 Windows 主机。
- 媒体面仅开放 `GET /s/<uuid>.<ext>`（只读音频流）与 `POST /agent/poll`（长轮询），应用层校验来源 IP 精确等于 `robot_source_ip`，不匹配返回 `403`；随机 UUID 映射仅存内存，普通媒体 1 小时 TTL，投送流停止或客户端断开即回收。
- Navidrome 的 Subsonic token 只在服务端内存生成；前端、机器人命令文件与日志不包含凭据或完整带认证的上游 URL。
- **`sair_agent` 安全边界**：
  - 只做主动出站长轮询，不在机器人上打开任何监听端口，不执行 shell 命令，不读麦克风，不记录密钥或完整 URL。
  - 双向 HMAC-SHA256 签名 + 32-hex nonce 绑定 + 60 秒重放窗口 + 常量时间比较 + `cmdid` 单调去重 + URL 严格白名单。
  - 密钥仅存放在 Windows 用户受限文件 `%USERPROFILE%\.zhiban-speaker\config.json` 与机器人 `/var/upgrade/sair_agent.key`，**切勿提交到仓库或截图分享**。
  - 机器人 `/var/upgrade` 多为 FAT/vfat 分区，`chmod 600` 在部分固件上可能不生效；`agent` 协议当前为 HTTP + HMAC（无 TLS），仅限可信局域网/校园网内受控使用。
- 回退通道中 `ssh` 目标、`adb_path` 和远程命令结构固定；远程只写白名单化的两种 JSON。`sair_main` PID 校验为纯数字且 `> 1` 后才发信号。
- 上传限单文件 50 MB，校验扩展名与文件头；token 目录随机命名，不执行上传内容。
- 电脑声音投送与普通点播互斥；重复开始不产生第二路；机器人断开或写流失败时自动清理捕获线程和 FFmpeg。
- Windows 防火墙窄入站规则通常需要管理员权限，脚本不会自动改防火墙。若防火墙拦截机器人访问 `media_port`，请手动只为 `robot_source_ip` 放行对应 TCP 端口；**不要**为控制端口开放入站。

## 已验证范围

在“Windows 主机 + Linux ADB 跳板机（初始部署与回退）+ 智伴1X（`sair 4.2.6`）+ Navidrome 0.64.2”上实测通过：

- **v0.1**：Navidrome 搜索/点播、FLAC→MP3 320k 与原生 MP3 播放/停止、上传 MP3/WAV 播放/停止、电脑声音投送短时验收（约 7–8 秒/次，两次）、来源 IP 白名单、互斥与回收。
- **v0.2**：
  - `sair_agent`（Zig 0.13.0 静态 ARMv7 构建，参考二进制体积 42,032 B）出站长轮询 + 双通道 ack + 离线自动回退 ADB。
  - `agent` 签名校验、nonce 绑定、URL 白名单与 `cmdid` 去重逻辑。
  - Windows `pythonw` 下子进程启用 `CREATE_NO_WINDOW`，不再弹出控制台窗口。

## 已知限制

- 原生 FLAC 不直接下发给机器人，统一由 Navidrome 转成 MP3 320k；暂不支持外链直链点歌（避免 SSRF 与凭据泄露）。
- 电脑声音投送只做了短时真机验收，**未完成 30 分钟以上长时稳定性/丢流压力测试**；延迟约 1.5–4 秒，不适合通话、低延迟返听或实时监听。
- 投送时 Windows 本机扬声器默认仍响；“切到虚拟音频设备后仅机器人出声”未做自动验证。
- `sair_agent` 与媒体面目前走 HTTP（无 TLS），依赖可信局域网/校园网环境与 HMAC 签名；`/var/upgrade` 在 vfat 分区上对 `chmod 600` 支持有限。
- Windows 与机器人若经 DHCP 更换 IP，需同步更新 `config.json`（`media_host` / `robot_source_ip`）与机器人 `/var/upgrade/sair_agent.conf`（`host`）。
- Windows 防火墙窄规则需管理员手动配置；`test.sh` 等机器人端脚本必须保持 LF-only。
- 仅支持单用户/单会话；不提供多房间同步、DLNA/AirPlay/蓝牙、麦克风采集或移动端 App。
- 依赖特定社区小智固件命令接口；不同固件版本/其它机器人型号需自行适配，本仓库不提供固件、刷机或第三方闭源库。
- 这是个人设备爱好项目，未做系统性安全审计或多平台兼容性测试。

## 故障排查

- 页面打不开：检查 `server.pid` 与 `logs\stderr.log`、`logs\startup-error.log`；确认控制端口没有被其它进程占用（脚本不会杀未知进程）。
- `agent.online` 始终为 `false`：核对 Windows `config.json` 的 `agent_key` 与机器人 `/var/upgrade/sair_agent.key` 是否完全一致（64 位 hex，不能是全零）、`sair_agent.conf` 的 `host`/`port` 是否指向 Windows、防火墙是否放行 `robot_source_ip` 访问 `media_port`、机器人 `/tmp/sair_agent.log` 报错内容，以及 `test.sh`/`sair_agent_watchdog.sh` 是否误存为 CRLF。
- 搜不到歌：核对 Navidrome 地址、账号、防火墙与是否开启了 Subsonic API；查看 `logs\server.log`（日志已脱敏）。
- 媒体请求 `403`：请求来源 IP 与 `robot_source_ip` 不一致，或机器人获取了新的 DHCP 地址。
- ADB 回退通道不响应：确认 `ssh <ssh_host>` 免密可用、跳板机 `adb devices` 能看到设备、机器人固件版本符合前置要求。`python probe_robot.py` 可只读查看机器人命令文件/日志/进程状态。
- 电脑声音投送没有声音：确认服务端运行在 **Windows**、默认存在可用的播放渲染端点、FFmpeg 支持 `libmp3lame`，且投送期间 Windows 确实有音频在播放；查看资源管理器是否有残留 `ffmpeg.exe`（正常停止后应为 0）。

## 致谢、免责声明与许可

- 感谢小智（xiaozhi）社区固件生态、[Navidrome](https://www.navidrome.org/) 与 [FFmpeg](https://ffmpeg.org/)。
- 本项目与智伴、小智官方及上述第三方项目无隶属关系；不包含也不分发其固件、二进制或音频资源。请仅用于自己有权使用的账号、设备和网络，并遵守所在学校/单位的网络使用规定。
- 本仓库原创代码与文档采用 [MIT License](LICENSE)。
