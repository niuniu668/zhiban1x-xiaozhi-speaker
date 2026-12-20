#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""智伴1X 本机点歌台 / 网络音响服务（仅标准库）。

控制面仅监听 127.0.0.1，媒体面仅监听固定内网地址，且只允许机器人来源 IP。
Navidrome 凭据从用户目录下的受限配置文件读取，不进入网页、源码或日志。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from email import policy
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import wasapi_loopback

# pythonw has no console. On Windows, console-subsystem children (ssh, ffmpeg)
# would otherwise receive a new visible console window for every call.
_NO_WIN = (
    {"creationflags": subprocess.CREATE_NO_WINDOW}
    if sys.platform == "win32"
    else {}
)

BASE_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = BASE_DIR / "uploads"
LOG_DIR = BASE_DIR / "logs"
LOG_FILE = LOG_DIR / "server.log"
STARTUP_ERROR = LOG_DIR / "startup-error.log"
CONFIG_PATH = Path(
    os.environ.get("ZHI_BAN_CONFIG")
    or str(Path.home() / ".zhiban-speaker" / "config.json")
)

MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MEDIA_TTL_SECONDS = 3600
UPLOAD_TTL_SECONDS = 7200
LIVE_BITRATE = "160k"
AGENT_ONLINE_SECONDS = 35.0
AGENT_PENDING_TTL = 10.0
AGENT_ACK_TIMEOUT = 8.0
AGENT_HOLD_SECONDS = 22.0
AGENT_NONCE_TTL = 60.0
ALLOWED_AUDIO_EXT = {"mp3", "wav"}
TRANSCODE_EXT = {"flac", "m4a", "aac", "ogg", "opus", "flv"}
SONG_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
UPLOAD_ID_RE = re.compile(r"^[0-9a-f]{32}$")
MEDIA_PATH_RE = re.compile(r"^/s/([0-9a-f]{32})\.(mp3|wav)$")

_LOG_LOCK = threading.Lock()
_MEDIA_LOCK = threading.Lock()
_MEDIA: dict[str, dict[str, Any]] = {}
_LAST_COMMAND: dict[str, Any] = {"cmd": None, "time": None, "ok": None}
_LIVE_LOCK = threading.Lock()
_LIVE_SESSION: "LiveSession | None" = None
_AGENT_CV = threading.Condition(threading.Lock())
_AGENT_KEY: bytes = b""
_AGENT_STATE: dict[str, Any] = {
    "last_seen": 0.0,
    "last_poll_accepted": 0.0,
    "next_cmd_id": 1,
    "pending": None,
    "nonces": {},
    "stats": {"polls": 0, "acks": 0, "via_agent": 0, "via_adb": 0, "rejected": 0},
}

CFG: dict[str, Any] = {}


def _ensure_dirs() -> None:
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)


_ensure_dirs()


def redact(text: Any) -> str:
    """移除日志中的密码、Subsonic 认证参数及令牌。"""
    s = str(text)
    password = CFG.get("navidrome_password")
    if password:
        s = s.replace(str(password), "[REDACTED]")
    s = re.sub(
        r"(?i)([?&](?:t|s|token|password|p|api_key)=)[^&\s]+",
        r"\1[REDACTED]",
        s,
    )
    s = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+", r"\1[REDACTED]", s)
    return s


def log(message: str) -> None:
    """写入本地日志；绝不记录凭据或完整上游带认证 URL。"""
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {redact(message)}\n"
    with _LOG_LOCK:
        try:
            with LOG_FILE.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except Exception:
            pass
    try:
        sys.stderr.write(line)
    except Exception:
        pass


def load_config() -> dict[str, Any]:
    try:
        data = json.loads(CONFIG_PATH.read_text("utf-8"))
    except Exception as exc:
        STARTUP_ERROR.write_text(
            f"无法读取配置 {CONFIG_PATH}: {redact(exc)}\n", encoding="utf-8"
        )
        raise SystemExit(2)
    required = [
        "navidrome_base_url",
        "navidrome_user",
        "navidrome_password",
        "media_host",
        "media_port",
        "control_host",
        "control_port",
        "robot_source_ip",
        "ssh_host",
        "adb_path",
    ]
    missing = [k for k in required if not data.get(k)]
    if missing:
        STARTUP_ERROR.write_text(f"配置缺少字段: {', '.join(missing)}\n", encoding="utf-8")
        raise SystemExit(2)
    data["media_port"] = int(data["media_port"])
    data["control_port"] = int(data["control_port"])
    return data


CFG = load_config()
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def load_agent_key() -> bytes:
    raw = str(CFG.get("agent_key") or "").strip()
    if not raw:
        log("警告：未配置 agent_key，校园网 agent 通道不可用")
        return b""
    if not re.fullmatch(r"[0-9a-fA-F]{64}", raw):
        log("警告：agent_key 格式无效，校园网 agent 通道不可用")
        return b""
    return bytes.fromhex(raw)


_AGENT_KEY = load_agent_key()


def agent_sign(message: str) -> str:
    return hmac.new(_AGENT_KEY, message.encode("utf-8"), hashlib.sha256).hexdigest()


def agent_ct_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def agent_parse_fields(body: bytes) -> dict[str, str]:
    fields: dict[str, str] = {}
    for line in body.decode("utf-8", "replace").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            fields[key.strip()] = value.strip()
    return fields


def agent_verify_request(fields: dict[str, str]) -> tuple[str, int, int] | None:
    nonce = fields.get("nonce", "")
    last_id = fields.get("last_id", "")
    ack = fields.get("ack", "")
    sig = fields.get("sig", "")
    if not re.fullmatch(r"[0-9a-f]{32}", nonce):
        return None
    if not re.fullmatch(r"\d{1,20}", last_id) or not re.fullmatch(r"\d{1,20}", ack):
        return None
    if not re.fullmatch(r"[0-9a-f]{64}", sig):
        return None
    expected = agent_sign(f"poll|v1|{nonce}|{last_id}|{ack}")
    if not agent_ct_equal(sig, expected):
        return None
    return nonce, int(last_id), int(ack)


def agent_status() -> dict[str, Any]:
    with _AGENT_CV:
        last = float(_AGENT_STATE["last_seen"])
        pending = _AGENT_STATE["pending"]
        return {
            "ok": True,
            "online": bool(_AGENT_KEY) and (time.time() - last <= AGENT_ONLINE_SECONDS),
            "last_seen_seconds": round(time.time() - last, 1) if last else None,
            "pending_cmdid": pending["id"] if pending else None,
            "stats": dict(_AGENT_STATE["stats"]),
        }


def agent_build_response(body: bytes) -> tuple[int, bytes]:
    """校验请求、长轮询等待命令，返回 HTTP 状态与响应体。"""
    if not _AGENT_KEY:
        return 503, b"agent disabled\n"
    fields = agent_parse_fields(body)
    verified = agent_verify_request(fields)
    if verified is None:
        with _AGENT_CV:
            _AGENT_STATE["stats"]["rejected"] += 1
        return 400, b"bad signature\n"
    nonce, last_id, ack = verified
    now = time.time()
    with _AGENT_CV:
        nonces = _AGENT_STATE["nonces"]
        stale = [k for k, ts in nonces.items() if now - ts > AGENT_NONCE_TTL]
        for k in stale:
            nonces.pop(k, None)
        if nonce in nonces:
            _AGENT_STATE["stats"]["rejected"] += 1
            return 400, b"nonce replay\n"
        if now - float(_AGENT_STATE["last_poll_accepted"]) < 0.3:
            _AGENT_STATE["stats"]["rejected"] += 1
            return 429, b"too fast\n"
        nonces[nonce] = now
        _AGENT_STATE["last_poll_accepted"] = now
        _AGENT_STATE["last_seen"] = now
        _AGENT_STATE["stats"]["polls"] += 1
        # 重启后保留命令号单调递增，避免 agent 的 last_id 高于服务端序号
        if last_id >= int(_AGENT_STATE["next_cmd_id"]):
            _AGENT_STATE["next_cmd_id"] = last_id + 1
        pending = _AGENT_STATE["pending"]
        if pending and ack >= int(pending["id"]):
            pending["acked"] = True
            _AGENT_STATE["stats"]["acks"] += 1
            _AGENT_CV.notify_all()

        deadline = now + AGENT_HOLD_SECONDS
        chosen: dict[str, Any] | None = None
        while True:
            pending = _AGENT_STATE["pending"]
            if pending:
                if now > float(pending["created"]) + AGENT_PENDING_TTL:
                    _AGENT_STATE["pending"] = None
                    _AGENT_CV.notify_all()
                elif pending.get("acked"):
                    if now - float(pending["created"]) > 2.0:
                        _AGENT_STATE["pending"] = None
                        _AGENT_CV.notify_all()
                elif int(pending["id"]) > last_id:
                    chosen = pending
                    break
            remaining = deadline - time.time()
            if remaining <= 0:
                break
            _AGENT_CV.wait(timeout=min(0.5, remaining))
            now = time.time()

    if chosen:
        cmdid = int(chosen["id"])
        cmd = str(chosen["cmd"])
        url = str(chosen["url"]) if cmd == "play" else ""
        log(f"agent 长轮询取得命令 cmdid={cmdid} cmd={cmd}")
    else:
        cmdid, cmd, url = 0, "none", ""
    sig = agent_sign(f"resp|v1|{nonce}|{cmdid}|{cmd}|{url}")
    body_out = (
        f"nonce={nonce}\ncmdid={cmdid}\ncmd={cmd}\nurl={url}\nsig={sig}\n"
    ).encode("utf-8")
    return 200, body_out


def subsonic_url(endpoint: str, params: dict[str, Any], json_format: bool = True) -> str:
    """构造 Subsonic 认证 URL；salt/token 仅在内存中存在。"""
    salt = secrets.token_hex(8)
    token = hashlib.md5(
        (str(CFG["navidrome_password"]) + salt).encode("utf-8")
    ).hexdigest()
    query: dict[str, Any] = {
        "u": CFG["navidrome_user"],
        "t": token,
        "s": salt,
        "v": "1.16.1",
        "c": "zhiban-speaker",
    }
    if json_format:
        query["f"] = "json"
    query.update(params)
    base = str(CFG["navidrome_base_url"]).rstrip("/")
    return f"{base}/rest/{endpoint}?{urllib.parse.urlencode(query)}"


def subsonic_json(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    url = subsonic_url(endpoint, params, json_format=True)
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "zhiban-speaker/1.0", "Accept": "application/json"},
    )
    try:
        with _OPENER.open(req, timeout=30) as resp:
            payload = json.load(resp)
    except Exception as exc:
        log(f"Navidrome {endpoint} 请求失败: {redact(exc)}")
        raise RuntimeError("音乐库暂不可用") from exc
    result = payload.get("subsonic-response") or {}
    if result.get("status") != "ok":
        log(f"Navidrome {endpoint} 返回异常: {redact(result.get('message', ''))}")
        raise RuntimeError("音乐库返回异常")
    return result


def normalize_song(raw: dict[str, Any]) -> dict[str, Any]:
    suffix = str(raw.get("suffix") or "").lower()
    return {
        "id": str(raw.get("id") or ""),
        "title": str(raw.get("title") or "未命名"),
        "artist": str(raw.get("artist") or "未知歌手"),
        "album": str(raw.get("album") or ""),
        "duration": int(raw.get("duration") or 0),
        "suffix": suffix,
    }


def search_songs(query: str, size: int = 24) -> list[dict[str, Any]]:
    result = subsonic_json(
        "search3.view",
        {"query": query, "songCount": size, "albumCount": 0, "artistCount": 0},
    )
    songs = ((result.get("searchResult3") or {}).get("song")) or []
    return [normalize_song(s) for s in songs if s.get("id")]


def random_songs(size: int = 24) -> list[dict[str, Any]]:
    result = subsonic_json("getRandomSongs.view", {"size": size})
    songs = (result.get("randomSongs") or {}).get("song") or []
    return [normalize_song(s) for s in songs if s.get("id")]


def get_song(song_id: str) -> dict[str, Any]:
    result = subsonic_json("getSong.view", {"id": song_id})
    return result.get("song") or {}


def cleanup_media_locked() -> None:
    now = time.time()
    expired = [
        k
        for k, v in _MEDIA.items()
        if not v.get("no_expire") and now - v["created"] > MEDIA_TTL_SECONDS
    ]
    for key in expired:
        _MEDIA.pop(key, None)
    if expired:
        log(f"清理过期媒体映射 {len(expired)} 条")


def cleanup_uploads() -> None:
    now = time.time()
    removed = 0
    for path in UPLOAD_DIR.iterdir():
        try:
            if now - path.stat().st_mtime <= UPLOAD_TTL_SECONDS:
                continue
            if path.is_file():
                path.unlink()
                removed += 1
        except Exception:
            continue
    if removed:
        log(f"清理过期上传文件 {removed} 个")


def register_media(**entry: Any) -> str:
    with _MEDIA_LOCK:
        cleanup_media_locked()
        token = entry.pop("token", None) or secrets.token_hex(16)
        entry["created"] = time.time()
        _MEDIA[token] = entry
    ext = entry["ext"]
    host = CFG["media_host"]
    port = CFG["media_port"]
    return f"http://{host}:{port}/s/{token}.{ext}"


def get_media(token: str) -> dict[str, Any] | None:
    with _MEDIA_LOCK:
        cleanup_media_locked()
        entry = _MEDIA.get(token)
        return dict(entry) if entry else None


def unregister_media(token: str) -> None:
    with _MEDIA_LOCK:
        _MEDIA.pop(token, None)


def _send_robot_command_adb(payload: dict[str, Any]) -> bool:
    """旧通道：ssh <ssh_host> → 固定 adb shell → 原子写命令文件。"""
    cmd = payload.get("cmd")
    if cmd == "play_url":
        url = str(payload.get("url") or "")
        pattern = (
            r"^live://http://"
            + re.escape(str(CFG["media_host"]))
            + r":"
            + str(CFG["media_port"])
            + r"/s/[0-9a-f]{32}\.(mp3|wav)$"
        )
        if not re.fullmatch(pattern, url):
            raise ValueError("媒体地址不符合白名单")
    elif cmd != "stop_media":
        raise ValueError("不支持的机器人命令")

    js = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    inner = (
        "set -eu\n"
        "P=$(pidof sair_main); P=${P%% *}\n"
        "case \"$P\" in ''|*[!0-9]*) echo NO_SAIR_PID >&2; exit 3;; esac\n"
        f"printf '%s' {shlex.quote(js)} > /tmp/sair_cmd.json.tmp\n"
        "mv -f /tmp/sair_cmd.json.tmp /tmp/sair_cmd.json\n"
        "kill -USR1 \"$P\"\n"
        "echo SENT:$P\n"
    )
    remote = f"{CFG['adb_path']} shell {shlex.quote(inner)}"
    argv = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=6",
        "-o",
        "StrictHostKeyChecking=accept-new",
        str(CFG["ssh_host"]),
        remote,
    ]
    try:
        completed = subprocess.run(
            argv,
            capture_output=True,
            timeout=20,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_NO_WIN,
        )
    except Exception as exc:
        log(f"机器人命令下发失败: {redact(exc)}")
        raise RuntimeError("控制链路不可用") from exc
    stdout = (completed.stdout or "").strip()
    stderr = (completed.stderr or "").strip()
    if completed.returncode != 0:
        log(f"机器人命令返回失败 rc={completed.returncode} stderr={redact(stderr)}")
        raise RuntimeError("机器人命令下发失败")
    ok = "SENT:" in stdout
    log(f"机器人命令 {cmd} 经 ADB 下发{'成功' if ok else '未确认'}")
    with _AGENT_CV:
        _AGENT_STATE["stats"]["via_adb"] += 1
    _LAST_COMMAND.update({"cmd": cmd, "time": time.time(), "ok": ok})
    return ok


def send_robot_command(payload: dict[str, Any]) -> bool:
    """优先走校园网 agent；agent 离线才回退 ADB。"""
    cmd = str(payload.get("cmd") or "")
    if cmd not in ("play_url", "stop_media"):
        raise ValueError("不支持的机器人命令")
    url = str(payload.get("url") or "") if cmd == "play_url" else ""
    if cmd == "play_url":
        pattern = (
            r"^live://http://"
            + re.escape(str(CFG["media_host"]))
            + r":"
            + str(CFG["media_port"])
            + r"/s/[0-9a-f]{32}\.(mp3|wav)$"
        )
        if not re.fullmatch(pattern, url):
            raise ValueError("媒体地址不符合白名单")

    with _AGENT_CV:
        online = bool(_AGENT_KEY) and (
            time.time() - float(_AGENT_STATE["last_seen"]) <= AGENT_ONLINE_SECONDS
        )
    if not online:
        with _AGENT_CV:
            _AGENT_STATE["pending"] = None
            _AGENT_CV.notify_all()
        return _send_robot_command_adb(payload)

    agent_cmd = "play" if cmd == "play_url" else "stop"
    with _AGENT_CV:
        cmd_id = int(_AGENT_STATE["next_cmd_id"])
        _AGENT_STATE["next_cmd_id"] = cmd_id + 1
        _AGENT_STATE["pending"] = {
            "id": cmd_id,
            "cmd": agent_cmd,
            "url": url,
            "created": time.time(),
            "acked": False,
        }
        _AGENT_CV.notify_all()
        deadline = time.time() + AGENT_ACK_TIMEOUT
        pending = _AGENT_STATE["pending"]
        while (
            pending
            and pending["id"] == cmd_id
            and not pending["acked"]
            and time.time() < deadline
        ):
            _AGENT_CV.wait(timeout=min(0.25, max(0.01, deadline - time.time())))
            pending = _AGENT_STATE["pending"]
        acked = bool(pending and pending["id"] == cmd_id and pending["acked"])
        if acked:
            _AGENT_STATE["pending"] = None
        _AGENT_STATE["stats"]["via_agent"] += 1
    log(f"机器人命令 {cmd} 经校园网 agent 下发，cmdid={cmd_id}，ack={'成功' if acked else '超时'}")
    _LAST_COMMAND.update({"cmd": cmd, "time": time.time(), "ok": acked})
    return acked


class LiveSession:
    """一路电脑声音投送会话：WASAPI loopback → FFmpeg → chunked MP3。"""

    def __init__(self) -> None:
        self.token = secrets.token_hex(16)
        self.url = (
            f"http://{CFG['media_host']}:{CFG['media_port']}/s/{self.token}.mp3"
        )
        self.stop_event = threading.Event()
        self.close_lock = threading.Lock()
        self.write_lock = threading.Lock()
        self.closed = False
        self.state = "starting"
        self.started_at = time.time()
        self.stopped_at: float | None = None
        self.robot_seen = False
        self.ffmpeg: subprocess.Popen[bytes] | None = None
        self.capture_thread: threading.Thread | None = None
        self.stderr_thread: threading.Thread | None = None
        self.stats: dict[str, Any] = {
            "packets": 0,
            "raw_bytes": 0,
            "pcm_bytes": 0,
            "peak_float": 0.0,
            "silent_packets": 0,
            "bytes_sent": 0,
        }

    def start(self) -> None:
        endpoint = wasapi_loopback.describe_default_render()
        self.stats["endpoint"] = endpoint
        ffmpeg = os.environ.get("ZHI_BAN_FFMPEG") or shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("未找到 FFmpeg，无法编码电脑声音")
        rate = int(endpoint["sample_rate"])
        cmd = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "s16le",
            "-ar",
            str(rate),
            "-ac",
            "2",
            "-analyzeduration",
            "0",
            "-probesize",
            "4096",
            "-i",
            "pipe:0",
            "-c:a",
            "libmp3lame",
            "-b:a",
            LIVE_BITRATE,
            "-ar",
            "48000",
            "-ac",
            "2",
            "-write_xing",
            "0",
            "-f",
            "mp3",
            "pipe:1",
        ]
        try:
            self.ffmpeg = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                **_NO_WIN,
            )
            self.stderr_thread = threading.Thread(
                target=self._read_stderr, name="live-stderr", daemon=True
            )
            self.stderr_thread.start()
            self.capture_thread = threading.Thread(
                target=self._capture, name="live-capture", daemon=True
            )
            self.capture_thread.start()
            deadline = time.time() + 2.5
            while time.time() < deadline:
                if self.ffmpeg.poll() is not None:
                    raise RuntimeError(f"FFmpeg 提前退出，代码 {self.ffmpeg.returncode}")
                if self.stats.get("running"):
                    break
                time.sleep(0.05)
            if not self.stats.get("running"):
                raise RuntimeError("默认渲染端点无法启动回环捕获")
            register_media(
                token=self.token,
                kind="live",
                ext="mp3",
                no_expire=True,
                session=self,
            )
            sent = send_robot_command({"cmd": "play_url", "url": "live://" + self.url})
            if not sent:
                log("电脑声音投送命令下发未确认")
            self.state = "waiting"
        except Exception:
            self.stop(notify=False)
            raise

    def _capture(self) -> None:
        try:
            wasapi_loopback.capture_loop(self._sink, self.stop_event, self.stats)
        except Exception as exc:
            log(f"电脑声音捕获异常: {redact(exc)}")
            self.stop_event.set()

    def _sink(self, data: bytes) -> None:
        try:
            with self.write_lock:
                if self.ffmpeg and self.ffmpeg.stdin:
                    self.ffmpeg.stdin.write(data)
        except Exception:
            self.stop_event.set()

    def _read_stderr(self) -> None:
        if not self.ffmpeg or not self.ffmpeg.stderr:
            return
        try:
            for raw in iter(self.ffmpeg.stderr.readline, b""):
                text = raw.decode("utf-8", "replace").strip()
                if text:
                    log(f"FFmpeg: {redact(text)}")
        except Exception:
            pass

    def mark_robot(self) -> None:
        self.robot_seen = True

    def mark_streaming(self) -> None:
        self.state = "streaming"

    def status(self) -> dict[str, Any]:
        if self.closed or self.state == "stopped":
            state = "stopped"
        elif self.state == "streaming" or self.robot_seen:
            state = "streaming"
        else:
            state = "waiting"
        endpoint = self.stats.get("endpoint") or {}
        end = self.stopped_at or time.time()
        return {
            "ok": True,
            "state": state,
            "state_text": {
                "stopped": "已停止",
                "streaming": "投送中",
                "waiting": "等待机器人拉流",
            }[state],
            "elapsed_seconds": round(end - self.started_at, 1),
            "endpoint_id": endpoint.get("device_id", ""),
            "sample_rate": endpoint.get("sample_rate", 0),
            "channels": endpoint.get("channels", 0),
            "bits": endpoint.get("bits", 0),
            "peak": round(float(self.stats.get("peak_float", 0.0)), 4),
            "packets": int(self.stats.get("packets", 0)),
            "pcm_bytes": int(self.stats.get("pcm_bytes", 0)),
            "bytes_sent": int(self.stats.get("bytes_sent", 0)),
            "silent_packets": int(self.stats.get("silent_packets", 0)),
            "capture_alive": bool(
                self.capture_thread and self.capture_thread.is_alive()
            ),
            "ffmpeg_alive": bool(self.ffmpeg and self.ffmpeg.poll() is None),
        }

    def stop(self, notify: bool = True) -> dict[str, Any]:
        with self.close_lock:
            if self.closed:
                return self.status()
            self.closed = True
            self.state = "stopping"
            self.stop_event.set()
        if notify:
            try:
                send_robot_command({"cmd": "stop_media"})
            except Exception as exc:
                log(f"停止电脑声音投送时下发 stop_media 失败: {redact(exc)}")
        ff = self.ffmpeg
        if ff:
            try:
                ff.terminate()
            except Exception:
                pass
            try:
                ff.wait(timeout=1.5)
            except Exception:
                try:
                    ff.kill()
                    ff.wait(timeout=1)
                except Exception:
                    pass
            for pipe in (ff.stdout, ff.stderr):
                try:
                    if pipe:
                        pipe.close()
                except Exception:
                    pass
            try:
                if ff.stdin:
                    ff.stdin.close()
            except Exception:
                pass
        if self.capture_thread and self.capture_thread.is_alive():
            self.capture_thread.join(timeout=2)
        unregister_media(self.token)
        self.state = "stopped"
        self.stopped_at = time.time()
        info = self.status()
        log(
            "电脑声音投送结束 时长={elapsed_seconds}s packets={packets} "
            "pcm_bytes={pcm_bytes} peak={peak} sent={bytes_sent} silent={silent_packets}".format(
                **info
            )
        )
        return info


def live_is_active() -> bool:
    with _LIVE_LOCK:
        return _LIVE_SESSION is not None and not _LIVE_SESSION.closed


def live_start() -> dict[str, Any]:
    global _LIVE_SESSION
    with _LIVE_LOCK:
        if _LIVE_SESSION is not None and not _LIVE_SESSION.closed:
            return {
                "ok": True,
                "message": "电脑声音投送已在进行中，未启动第二路",
                **_LIVE_SESSION.status(),
            }
        # 清理其他媒体会话，确保机器人只保留一个活跃播放
        try:
            send_robot_command({"cmd": "stop_media"})
        except Exception:
            pass
        with _MEDIA_LOCK:
            stale = [k for k, v in _MEDIA.items() if v.get("kind") != "live"]
            for key in stale:
                _MEDIA.pop(key, None)
        session = LiveSession()
        session.start()
        _LIVE_SESSION = session
        return {
            "ok": True,
            "message": "电脑声音投送已开始，等待机器人拉流",
            **session.status(),
        }


def live_stop(notify: bool = True) -> dict[str, Any]:
    global _LIVE_SESSION
    with _LIVE_LOCK:
        session = _LIVE_SESSION
        if session is None:
            if notify:
                try:
                    send_robot_command({"cmd": "stop_media"})
                except Exception:
                    pass
            return {
                "ok": True,
                "state": "stopped",
                "state_text": "已停止",
                "message": "当前没有电脑声音投送",
            }
        info = session.stop(notify=notify)
        _LIVE_SESSION = None
        info["message"] = "电脑声音投送已停止，采集与编码器已回收"
        return info


def live_status() -> dict[str, Any]:
    with _LIVE_LOCK:
        session = _LIVE_SESSION
        if session is None:
            return {
                "ok": True,
                "state": "idle",
                "state_text": "未投送",
                "message": "当前未投送电脑声音",
            }
        return session.status()


def json_bytes(obj: dict[str, Any], status: int = 200) -> tuple[int, bytes, str]:
    return (
        status,
        json.dumps(obj, ensure_ascii=False).encode("utf-8"),
        "application/json; charset=utf-8",
    )


def validate_upload_name(name: str) -> str:
    name = os.path.basename(name or "")
    name = re.sub(r"[^\w.\-()（） ]+", "_", name, flags=re.UNICODE)
    return name[:120] or "audio"


def sniff_audio(data: bytes, ext: str) -> bool:
    if ext == "wav":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext == "mp3":
        return data[:3] == b"ID3" or (
            len(data) >= 2 and data[0] == 0xFF and (data[1] & 0xE0) == 0xE0
        )
    return False


class ControlHandler(BaseHTTPRequestHandler):
    server_version = "ZhibanSpeaker/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        log("control " + (fmt % args))

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj: dict[str, Any], status: int = 200) -> None:
        st, body, ctype = json_bytes(obj, status)
        self._send(st, body, ctype)

    def _read_body(self) -> bytes:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_UPLOAD_BYTES + 1024 * 1024:
            raise ValueError("请求长度无效")
        return self.rfile.read(length)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if path == "/":
                self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/api/search":
                q = (query.get("q") or [""])[0].strip()
                if not q:
                    self._json({"ok": False, "error": "请输入关键词"}, 400)
                    return
                songs = search_songs(q)
                self._json({"ok": True, "songs": songs, "query": q})
                return
            if path == "/api/random":
                self._json({"ok": True, "songs": random_songs()})
                return
            if path == "/api/uploads":
                self._json({"ok": True, "uploads": list_uploads()})
                return
            if path == "/api/status":
                self._json(
                    {
                        "ok": True,
                        "control": f"{CFG['control_host']}:{CFG['control_port']}",
                        "media_host": CFG["media_host"],
                        "media_port": CFG["media_port"],
                        "robot_source_ip": CFG["robot_source_ip"],
                        "last_command": _LAST_COMMAND["cmd"],
                        "agent": agent_status(),
                    }
                )
                return
            if path == "/api/live/status":
                self._json(live_status())
                return
            self._json({"ok": False, "error": "未找到"}, 404)
        except RuntimeError as exc:
            self._json({"ok": False, "error": str(exc)}, 502)
        except Exception as exc:
            log(f"控制接口异常: {redact(exc)}")
            self._json({"ok": False, "error": "服务内部错误"}, 500)

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/live/start":
                self._json(live_start())
                return
            if path == "/api/live/stop":
                self._json(live_stop())
                return
            if path == "/api/stop":
                if live_is_active():
                    info = live_stop()
                    self._json(
                        {
                            "ok": True,
                            "command_sent": True,
                            "message": info.get(
                                "message", "电脑声音投送已停止"
                            ),
                        }
                    )
                    return
                sent = send_robot_command({"cmd": "stop_media"})
                self._json(
                    {
                        "ok": True,
                        "command_sent": sent,
                        "message": "停止命令已下发（仅表示命令已写入）",
                    }
                )
                return
            if path == "/api/play":
                if live_is_active():
                    self._json(
                        {
                            "ok": False,
                            "error": "电脑声音投送进行中，请先停止投送再点播",
                        },
                        409,
                    )
                    return
                body = json.loads(self._read_body().decode("utf-8"))
                kind = body.get("kind")
                if kind == "navidrome":
                    song_id = str(body.get("id") or "")
                    if not SONG_ID_RE.fullmatch(song_id):
                        raise ValueError("歌曲 ID 无效")
                    song = get_song(song_id)
                    suffix = str(song.get("suffix") or "").lower()
                    if suffix in TRANSCODE_EXT:
                        ext = "mp3"
                        upstream = subsonic_url(
                            "stream.view",
                            {"id": song_id, "format": "mp3", "maxBitRate": 320},
                            json_format=False,
                        )
                    elif suffix in ALLOWED_AUDIO_EXT:
                        ext = suffix
                        upstream = subsonic_url(
                            "stream.view", {"id": song_id}, json_format=False
                        )
                    else:
                        raise ValueError(f"不支持的音频格式: {suffix or '未知'}")
                    media_url = register_media(
                        kind="navidrome",
                        ext=ext,
                        upstream_url=upstream,
                        song_id=song_id,
                    )
                    title = str(song.get("title") or "")
                elif kind == "upload":
                    upload_id = str(body.get("upload_id") or "")
                    if not UPLOAD_ID_RE.fullmatch(upload_id):
                        raise ValueError("上传编号无效")
                    sidecar = UPLOAD_DIR / f"{upload_id}.json"
                    if not sidecar.is_file():
                        raise ValueError("上传文件不存在或已过期")
                    info = json.loads(sidecar.read_text("utf-8"))
                    ext = str(info.get("ext") or "").lower()
                    if ext not in ALLOWED_AUDIO_EXT:
                        raise ValueError("上传格式不受支持")
                    media_path = UPLOAD_DIR / f"{upload_id}.{ext}"
                    if not media_path.is_file():
                        raise ValueError("上传文件不存在或已过期")
                    media_url = register_media(
                        kind="upload", ext=ext, file_path=str(media_path)
                    )
                    title = str(info.get("name") or "")
                else:
                    raise ValueError("播放来源无效")
                sent = send_robot_command({"cmd": "play_url", "url": "live://" + media_url})
                self._json(
                    {
                        "ok": True,
                        "command_sent": sent,
                        "media_url": media_url,
                        "title": title,
                        "message": "命令已下发（仅表示命令已写入，请确认机器人实际出声）",
                    }
                )
                return
            if path == "/api/upload":
                self._handle_upload()
                return
            self._json({"ok": False, "error": "未找到"}, 404)
        except json.JSONDecodeError:
            self._json({"ok": False, "error": "请求格式错误"}, 400)
        except ValueError as exc:
            self._json({"ok": False, "error": str(exc)}, 400)
        except RuntimeError as exc:
            self._json({"ok": False, "error": str(exc)}, 502)
        except Exception as exc:
            log(f"控制接口异常: {redact(exc)}")
            self._json({"ok": False, "error": "服务内部错误"}, 500)

    def do_DELETE(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/api/upload":
            self._json({"ok": False, "error": "未找到"}, 404)
            return
        query = urllib.parse.parse_qs(parsed.query)
        upload_id = (query.get("id") or [""])[0]
        if not UPLOAD_ID_RE.fullmatch(upload_id):
            self._json({"ok": False, "error": "上传编号无效"}, 400)
            return
        removed = 0
        for path in UPLOAD_DIR.glob(f"{upload_id}.*"):
            try:
                path.unlink()
                removed += 1
            except Exception:
                pass
        self._json({"ok": True, "removed": removed})

    def _handle_upload(self) -> None:
        ctype = self.headers.get("Content-Type", "")
        if not ctype.lower().startswith("multipart/form-data"):
            raise ValueError("请使用 multipart 上传")
        message = email_message_from_headers(ctype)
        boundary = message.get_param("boundary")
        if not boundary:
            raise ValueError("缺少上传边界")
        body = self._read_body()
        wrapped = (
            b"Content-Type: multipart/form-data; boundary="
            + str(boundary).encode("ascii")
            + b"\r\nMIME-Version: 1.0\r\n\r\n"
            + body
        )
        msg = BytesParser(policy=policy.default).parsebytes(wrapped)
        file_part = None
        for part in msg.iter_parts():
            if part.get_param("name", header="content-disposition") == "file":
                file_part = part
                break
        if file_part is None:
            raise ValueError("未找到上传文件")
        data = file_part.get_payload(decode=True) or b""
        if not data or len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("文件为空或超过 50MB")
        filename = validate_upload_name(file_part.get_filename() or "")
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_AUDIO_EXT:
            raise ValueError("只允许 MP3 或 WAV")
        if not sniff_audio(data, ext):
            raise ValueError("文件头不是有效的 MP3/WAV")
        upload_id = secrets.token_hex(16)
        target = UPLOAD_DIR / f"{upload_id}.{ext}"
        with target.open("xb") as fh:
            fh.write(data)
        (UPLOAD_DIR / f"{upload_id}.json").write_text(
            json.dumps(
                {"name": filename, "ext": ext, "size": len(data), "created": time.time()},
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        log(f"接收上传 {ext} {len(data)} bytes")
        self._json(
            {
                "ok": True,
                "upload_id": upload_id,
                "name": filename,
                "size": len(data),
                "message": "上传成功，可点击播放",
            }
        )


def email_message_from_headers(content_type: str):
    from email.message import Message

    msg = Message()
    msg["Content-Type"] = content_type
    return msg


def list_uploads() -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for sidecar in sorted(
        UPLOAD_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
    ):
        try:
            info = json.loads(sidecar.read_text("utf-8"))
            upload_id = sidecar.stem
            ext = str(info.get("ext") or "").lower()
            if ext not in ALLOWED_AUDIO_EXT:
                continue
            if not (UPLOAD_DIR / f"{upload_id}.{ext}").is_file():
                continue
            items.append(
                {
                    "id": upload_id,
                    "name": str(info.get("name") or ""),
                    "ext": ext,
                    "size": int(info.get("size") or 0),
                }
            )
        except Exception:
            continue
    return items[:30]


class MediaHandler(BaseHTTPRequestHandler):
    server_version = "ZhibanSpeakerMedia/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        log("media " + (fmt % args))

    def _deny(self, status: int, message: str) -> None:
        body = message.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self) -> None:
        source_ip = self.client_address[0]
        parsed = urllib.parse.urlparse(self.path)
        match = MEDIA_PATH_RE.fullmatch(parsed.path)
        log(f"媒体请求来源={source_ip} path={redact(parsed.path)}")
        if source_ip != CFG["robot_source_ip"]:
            self._deny(403, "Forbidden")
            return
        if not match:
            self._deny(404, "Not Found")
            return
        token, ext = match.groups()
        entry = get_media(token)
        if not entry or entry.get("ext") != ext:
            self._deny(404, "Not Found")
            return
        if entry.get("kind") == "upload":
            self._serve_file(str(entry["file_path"]), ext)
        elif entry.get("kind") == "navidrome":
            self._proxy_stream(str(entry["upstream_url"]), ext)
        elif entry.get("kind") == "live":
            session = entry["session"]
            session.mark_robot()
            self._serve_live(session)
        else:
            self._deny(404, "Not Found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != "/agent/poll":
            self._deny(404, "Not Found")
            return
        if self.client_address[0] != CFG["robot_source_ip"]:
            log(f"agent poll 非机器人来源拒绝 source={self.client_address[0]}")
            self._deny(403, "Forbidden")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > 1024:
            self._deny(400, "Bad Request")
            return
        body = self.rfile.read(length)
        status, response = agent_build_response(body)
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(response)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(response)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _serve_file(self, file_path: str, ext: str) -> None:
        try:
            stat = Path(file_path).stat()
        except Exception:
            self._deny(404, "Not Found")
            return
        ctype = "audio/mpeg" if ext == "mp3" else "audio/wav"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(stat.st_size))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            with open(file_path, "rb") as fh:
                while True:
                    chunk = fh.read(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log(f"上传文件读取失败: {redact(exc)}")

    def _serve_live(self, session: LiveSession) -> None:
        """无限长度 chunked MP3 流；客户端断开即回收采集与 FFmpeg。"""
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        session.mark_streaming()
        log("电脑声音投送：机器人已开始拉流")
        try:
            while not session.stop_event.is_set():
                chunk = session.ffmpeg.stdout.read(4096) if session.ffmpeg else b""
                if not chunk:
                    break
                session.stats["bytes_sent"] = (
                    int(session.stats.get("bytes_sent", 0)) + len(chunk)
                )
                self.wfile.write(f"{len(chunk):X}\r\n".encode("ascii") + chunk + b"\r\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            log("电脑声音投送：机器人连接中断")
        except Exception as exc:
            log(f"电脑声音投送流异常: {redact(exc)}")
        finally:
            try:
                if not session.stop_event.is_set():
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            except Exception:
                pass
            if not session.stop_event.is_set():
                session.stop(notify=True)

    def _proxy_stream(self, upstream_url: str, ext: str) -> None:
        req = urllib.request.Request(
            upstream_url, headers={"User-Agent": "zhiban-speaker/1.0"}
        )
        try:
            upstream = _OPENER.open(req, timeout=30)
        except Exception as exc:
            log(f"上游音频打开失败: {redact(exc)}")
            self._deny(502, "Bad Gateway")
            return
        ctype = upstream.headers.get("Content-Type")
        if not ctype or "json" in ctype.lower():
            ctype = "audio/mpeg" if ext == "mp3" else "audio/wav"
        length = upstream.headers.get("Content-Length")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        if length:
            self.send_header("Content-Length", length)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while True:
                chunk = upstream.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log(f"音频转发中断: {redact(exc)}")
        finally:
            try:
                upstream.close()
            except Exception:
                pass


INDEX_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>智伴1X 点歌台</title>
<style>
:root{color-scheme:light}body{font-family:"Microsoft YaHei",system-ui,sans-serif;margin:0;background:#f5f7fb;color:#1f2937}
header{background:#1d4ed8;color:#fff;padding:18px 24px}header h1{margin:0;font-size:22px}
main{max-width:960px;margin:20px auto;padding:0 16px}section{background:#fff;border-radius:12px;padding:18px 20px;margin-bottom:16px;box-shadow:0 2px 10px #1e3a8a12}
h2{font-size:17px;margin:0 0 12px}.note{color:#b45309;background:#fffbeb;border-left:4px solid #f59e0b;padding:8px 12px;border-radius:4px;font-size:13px}
input[type=text],input[type=file]{padding:8px 10px;border:1px solid #cbd5e1;border-radius:6px;font-size:14px}
button{border:0;border-radius:6px;background:#2563eb;color:#fff;padding:8px 14px;font-size:14px;cursor:pointer;margin-left:6px}
button:hover{background:#1d4ed8}button.play{background:#059669}button.stop{background:#dc2626;font-size:16px;padding:10px 22px}
button.del{background:#64748b;padding:5px 10px}.row{display:flex;align-items:center;gap:8px;padding:8px 0;border-bottom:1px solid #e2e8f0}
.row:last-child{border-bottom:0}.title{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.meta{color:#64748b;font-size:12px;margin-left:6px}pre{background:#0f172a;color:#e2e8f0;padding:12px;border-radius:8px;min-height:44px;white-space:pre-wrap;font-size:12px}
.livebox{background:#eff6ff;border:1px solid #bfdbfe;border-radius:8px;padding:10px 12px;margin-top:10px}
.livebox b{color:#1d4ed8}.livehint{color:#475569;font-size:12px;line-height:1.6;margin-top:8px}
</style>
</head>
<body>
<header><h1>智伴1X 点歌台 · 本机可用</h1></header>
<main>
<section>
<h2>搜索 / 随机</h2>
<div class="note">命令下发成功仅代表已写入机器人，不等于实际出声；请听声音确认，必要时点“停止播放”。</div>
<div style="margin-top:12px">
<input type="text" id="q" placeholder="输入歌名或歌手，如 许巍 / 周杰伦" style="width:320px">
<button id="searchBtn">搜索</button><button id="randomBtn">随机 20 首</button>
</div>
<div id="results" style="margin-top:12px"></div>
</section>
<section>
<h2>网络音响（上传 MP3/WAV，≤50MB）</h2>
<input type="file" id="file" accept=".mp3,.wav,audio/mpeg,audio/wav">
<button id="uploadBtn">上传</button>
<div id="uploads" style="margin-top:12px"></div>
</section>
<section>
<h2>电脑声音投送（把机器人当 Windows 音箱）</h2>
<div class="livebox">
<div>当前状态：<b id="liveState">未投送</b> <span id="liveDetail" class="meta"></span></div>
<div style="margin-top:10px">
<button id="liveStartBtn" class="play">开始投送电脑声音</button>
<button id="liveStopBtn" class="stop" style="font-size:14px;padding:8px 16px">停止投送</button>
</div>
<div class="livehint">捕获这台 Windows 电脑默认播放设备的系统声音，经媒体口实时推给机器人，约 1.5–4 秒延迟；本机扬声器默认仍会响，可把 Windows 输出切到系统虚拟音频设备以只让机器人响。不适合通话或实时监听。投送期间请不要点播曲库/上传歌曲；停止后方可点播。</div>
</div>
</section>
<section>
<button id="stopBtn" class="stop">停止播放</button>
<pre id="status">就绪。</pre>
</section>
</main>
<script>
const $=id=>document.getElementById(id);
function status(t){$('status').textContent=new Date().toLocaleTimeString()+' '+t}
function clear(node){while(node.firstChild)node.removeChild(node.firstChild)}
function renderSongs(songs){const box=$('results');clear(box);if(!songs.length){box.textContent='没有找到歌曲';return}
 for(const s of songs){const row=document.createElement('div');row.className='row';
  const info=document.createElement('div');info.className='title';
  info.textContent=s.title+(s.artist?' — '+s.artist:'')+' ['+s.suffix.toUpperCase()+']';
  const meta=document.createElement('span');meta.className='meta';meta.textContent=s.duration?Math.round(s.duration)+'s':'';
  const btn=document.createElement('button');btn.className='play';btn.textContent='点播';
  btn.onclick=()=>play({kind:'navidrome',id:s.id},info.textContent);
  row.appendChild(info);row.appendChild(meta);row.appendChild(btn);box.appendChild(row)}}
function renderUploads(items){const box=$('uploads');clear(box);if(!items.length){box.textContent='暂无上传';return}
 for(const f of items){const row=document.createElement('div');row.className='row';
  const info=document.createElement('div');info.className='title';info.textContent=f.name+' ['+f.ext.toUpperCase()+'] '+(f.size/1048576).toFixed(1)+'MB';
  const play=document.createElement('button');play.className='play';play.textContent='播放';
  play.onclick=()=>play({kind:'upload',upload_id:f.id},f.name);
  const del=document.createElement('button');del.className='del';del.textContent='删除';
  del.onclick=()=>removeUpload(f.id);
  row.appendChild(info);row.appendChild(play);row.appendChild(del);box.appendChild(row)}}
async function play(payload,label){status('正在下发：'+label)
 try{const r=await fetch('/api/play',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
  const d=await r.json();status((d.ok?'命令已下发：':'失败：')+(d.message||d.error||'')+'\n'+label)}
 catch(e){status('请求失败：'+e)}}
$('searchBtn').onclick=async()=>{const q=$('q').value.trim();if(!q){status('请输入关键词');return}
 status('搜索中…');try{const r=await fetch('/api/search?q='+encodeURIComponent(q));const d=await r.json();
 if(d.ok){renderSongs(d.songs);status('找到 '+d.songs.length+' 首')}else status(d.error||'搜索失败')}catch(e){status('请求失败：'+e)}};
$('q').addEventListener('keydown',e=>{if(e.key==='Enter')$('searchBtn').click()});
$('randomBtn').onclick=async()=>{status('加载随机歌曲…');try{const r=await fetch('/api/random');const d=await r.json();
 if(d.ok){renderSongs(d.songs);status('随机 '+d.songs.length+' 首')}else status(d.error||'加载失败')}catch(e){status('请求失败：'+e)}};
$('uploadBtn').onclick=async()=>{const f=$('file').files[0];if(!f){status('请选择文件');return}
 status('上传中：'+f.name);const fd=new FormData();fd.append('file',f);
 try{const r=await fetch('/api/upload',{method:'POST',body:fd});const d=await r.json();
  if(d.ok){status('上传成功：'+d.name);$('file').value='';loadUploads()}else status(d.error||'上传失败')}catch(e){status('请求失败：'+e)}};
async function loadUploads(){try{const r=await fetch('/api/uploads');const d=await r.json();if(d.ok)renderUploads(d.uploads)}catch(e){}}
async function removeUpload(id){try{const r=await fetch('/api/upload?id='+encodeURIComponent(id),{method:'DELETE'});const d=await r.json();status(d.ok?'已删除':'删除失败');loadUploads()}catch(e){status('请求失败：'+e)}}
$('stopBtn').onclick=async()=>{status('下发停止命令…');try{const r=await fetch('/api/stop',{method:'POST'});const d=await r.json();status(d.message||d.error||'')}catch(e){status('请求失败：'+e)}};
async function refreshLive(){try{const r=await fetch('/api/live/status');const d=await r.json();
 $('liveState').textContent=d.state_text||'未投送';
 $('liveDetail').textContent=d.elapsed_seconds?('已运行 '+d.elapsed_seconds+'s，端点 '+d.sample_rate+'Hz/'+d.channels+'ch'):'';
 $('liveStartBtn').disabled=(d.state==='waiting'||d.state==='streaming');
 }catch(e){}}
$('liveStartBtn').onclick=async()=>{status('正在开启电脑声音投送…');try{const r=await fetch('/api/live/start',{method:'POST'});const d=await r.json();
 status((d.ok?'电脑声音投送已开启：':'失败：')+(d.message||d.error||''));refreshLive()}catch(e){status('请求失败：'+e)}};
$('liveStopBtn').onclick=async()=>{status('正在停止电脑声音投送…');try{const r=await fetch('/api/live/stop',{method:'POST'});const d=await r.json();
 status(d.message||d.error||'');refreshLive()}catch(e){status('请求失败：'+e)}};
setInterval(refreshLive,1500);
loadUploads();
refreshLive();
</script>
</body>
</html>
"""


def run() -> None:
    cleanup_uploads()
    control = ThreadingHTTPServer(
        (CFG["control_host"], CFG["control_port"]), ControlHandler
    )
    media = ThreadingHTTPServer((CFG["media_host"], CFG["media_port"]), MediaHandler)
    control.daemon_threads = True
    media.daemon_threads = True
    log(
        f"服务启动 控制={CFG['control_host']}:{CFG['control_port']} "
        f"媒体={CFG['media_host']}:{CFG['media_port']} 机器人来源={CFG['robot_source_ip']}"
    )
    t = threading.Thread(target=media.serve_forever, name="media", daemon=True)
    t.start()
    try:
        control.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            live_stop(notify=False)
        except Exception:
            pass
        control.shutdown()
        media.shutdown()
        log("服务退出")


if __name__ == "__main__":
    run()
