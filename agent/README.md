# sair_agent（无 USB / 无 ADB 控制通道）

纯 C、仅出站 HTTP 长轮询、静态 ARM（armv7 / musl）小守护进程。让机器人在**拔掉 USB / 没有 ADB 跳板机**时也能接收音乐台的播放与停止命令。

本程序只做两件低权限动作：`play`（原子写 `/tmp/sair_cmd.json` 后给 `sair_main` 发 `SIGUSR1`）和 `stop`。不打开监听端口、不执行 shell、不读麦克风、不记录密钥或完整 URL。

## 构建

需要 **Zig 0.13.0**（已验证目标：`arm-linux-musleabi`、`cortex_a5`、`-Os -static`）。将 `zig` 加入 `PATH`，或设置环境变量 `ZIG` 指向 `zig.exe` 完整路径后运行：

```cmd
set ZIG=C:\path\to\zig-windows-x86_64-0.13.0\zig.exe
agent\build-agent.cmd
```

也可通过 `OUT` 环境变量指定输出文件路径（默认生成 `agent\sair_agent`，该编译产物已列入 `.gitignore`，不要提交到仓库）。

等价命令：

```sh
zig cc -target arm-linux-musleabi -mcpu=cortex_a5 -Os -static -o agent/sair_agent agent/sair_agent.c
```

## 部署到机器人

- 二进制：`/var/upgrade/sair_agent`（`chmod 755`）
- 配置：`/var/upgrade/sair_agent.conf`（模板见 [`sair_agent.conf.example`](sair_agent.conf.example)，`host` 必填，需指向 Windows 的 `media_host`；`port` 对应 `media_port`）
- 密钥：`/var/upgrade/sair_agent.key`（64 位随机 hex，`chmod 600`；必须与 Windows `%USERPROFILE%\.zhiban-speaker\config.json` 中的 `agent_key` 相同，**不要使用全零占位或提交到 Git**）
- 守护脚本：`/var/upgrade/sair_agent_watchdog.sh`（`chmod 755`，退出后 3 秒拉起）
- 开机拉起：在 `/var/upgrade/test.sh` 中后台启动 watchdog（参考示例见 [`test_campus.sh`](test_campus.sh)；注意其中 `xwebd`、`ipgw_boot.sh`、`boot_watchdog.sh` 为可选的设备既有钩子，部署时按自己设备实际情况合并，先备份原 `test.sh`）。日志写在 `/tmp/sair_agent.log`（约 32 KB 轮转）。
- **重要（LF-only）**：`test.sh`、`sair_agent_watchdog.sh` 必须是 LF-only 行尾；用 Windows 编辑器保存成 CRLF 会让 BusyBox `sh` 无法解析，导致重启后 agent 未启动。部署后建议拉回并确认文件不含 `\r`。

## 生成密钥示例

```powershell
python -c "import secrets; print(secrets.token_hex(32))"
```

将输出的 64 位 hex 同时写入 Windows 受限配置（`agent_key`）和机器人 `/var/upgrade/sair_agent.key`。

## 协议

请求（`POST <path>`，默认 `/agent/poll`，由服务端校验来源 IP 等于 `robot_source_ip`）：

- 字段：`nonce=<32hex>`、`last_id=<uint64>`、`ack=<uint64>`、`sig=<hmac64>`
- 签名：`HMAC_SHA256(key, "poll|v1|<nonce>|<last_id>|<ack>")`

响应（长轮询最长等待约 22 秒）：

- 字段：`nonce=<同请求>`、`cmdid=<uint64>`、`cmd=<none|play|stop>`、`url=<仅 play>`、`sig=<hmac64>`
- 签名：`HMAC_SHA256(key, "resp|v1|<nonce>|<cmdid>|<cmd>|<url>")`

C 端与 Python 服务端逐字一致；双方做 nonce 绑定、常量时间比较、重放窗口（60 秒）与 `cmdid` 去重。`play` 的 URL 仅允许 `live://http://<host>:<port>/s/<32位小写hex>.mp3|.wav`。

## 安全边界

- 仅出站访问配置的 `host:port`，不在机器人上开监听端口。
- 不执行任何 shell 命令；`sair_main` PID 经 `/proc/<pid>/comm` 查得且必须 `> 1`。
- `/var/upgrade` 多为 FAT/vfat 分区，`chmod 600` 在部分固件上可能仅具象征意义；请勿在公共设备上存放可复用高权限密钥。
- 当前为 HTTP + HMAC 签名（无 TLS），仅限可信局域网/校园网内受控使用；不要将 `media_port` 暴露到公网。
