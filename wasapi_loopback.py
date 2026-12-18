#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows WASAPI loopback（默认渲染端点）捕获，仅用 ctypes/标准库。

只捕获系统正在播放的混音（回环），不打开麦克风输入。捕获数据统一转换为
16-bit stereo PCM（保留端点采样率）后写入调用方提供的 sink（如 ffmpeg.stdin）。
"""

from __future__ import annotations

import array
import ctypes
import struct
import threading
import time
import uuid
from ctypes import wintypes
from typing import Any, Callable

CLR = None
ole32 = ctypes.windll.ole32

HRESULT = ctypes.c_long
DWORD = wintypes.DWORD
REFERENCE_TIME = ctypes.c_longlong
CLSCTX_ALL = 23
COINIT_MULTITHREADED = 0
AUDCLNT_SHAREMODE_SHARED = 0
AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x00000002


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_uuid(cls, value: str) -> "GUID":
        fields = struct.unpack("<IHH8B", uuid.UUID(value).bytes_le)
        return cls(fields[0], fields[1], fields[2], (ctypes.c_ubyte * 8)(*fields[3:]))


CLSID_MMDeviceEnumerator = GUID.from_uuid("BCDE0395-E52F-467C-8E3D-C4579291692E")
IID_IMMDeviceEnumerator = GUID.from_uuid("A95664D2-9614-4F35-A746-DE8DB63617E6")
IID_IMMDevice = GUID.from_uuid("D666063F-1587-4E43-81F1-B948E807363F")
IID_IAudioClient = GUID.from_uuid("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
IID_IAudioCaptureClient = GUID.from_uuid("C8ADBD64-E71E-48A0-A4DE-185C395CD317")


class WAVEFORMATEX(ctypes.Structure):
    _fields_ = [
        ("wFormatTag", wintypes.WORD),
        ("nChannels", wintypes.WORD),
        ("nSamplesPerSec", wintypes.DWORD),
        ("nAvgBytesPerSec", wintypes.DWORD),
        ("nBlockAlign", wintypes.WORD),
        ("wBitsPerSample", wintypes.WORD),
        ("cbSize", wintypes.WORD),
    ]


def _com_call(obj: ctypes.c_void_p, index: int, restype: Any, argtypes: list[Any], *args: Any) -> Any:
    if not obj.value:
        raise RuntimeError("COM 对象为空")
    # COM 对象首字段是指向 vtable 数组的指针，需要解引用两次
    vtable_addr = ctypes.cast(obj.value, ctypes.POINTER(ctypes.c_void_p))[0]
    vtable = ctypes.cast(vtable_addr, ctypes.POINTER(ctypes.c_void_p))
    fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(vtable[index])
    return fn(obj, *args)


def _release(obj: ctypes.c_void_p) -> None:
    if obj.value:
        try:
            _com_call(obj, 2, HRESULT, [])
        except Exception:
            pass
        obj.value = None


def _format_tag(fmt_ptr: ctypes.POINTER(WAVEFORMATEX)) -> int:
    fmt = fmt_ptr.contents
    tag = int(fmt.wFormatTag)
    if tag == 0xFFFE and fmt.cbSize >= 22:
        # WAVEFORMATEXTENSIBLE.SubFormat 的前 4 字节即基础格式标签
        head = ctypes.string_at(fmt_ptr, 40)
        tag = struct.unpack_from("<I", head, 24)[0]
    return tag


def _to_s16_stereo(raw: bytes, channels: int, bits: int, tag: int) -> bytes:
    """把捕获帧转成 s16le stereo；输入率保持不变，由 ffmpeg 负责重采样。"""
    if channels <= 0:
        return b""
    if tag == 3 and bits == 32:
        count = len(raw) // 4
        floats = array.array("f")
        floats.frombytes(raw[: count * 4])
        if sys_byteorder_big():
            floats.byteswap()
        if channels == 2:
            return array.array(
                "h", (max(-32768, min(32767, int(v * 32767))) for v in floats)
            ).tobytes()
        out = array.array("h")
        for i in range(0, count, channels):
            group = floats[i : i + channels]
            left = group[0] if group else 0.0
            right = group[1] if len(group) > 1 else left
            out.append(max(-32768, min(32767, int(left * 32767))))
            out.append(max(-32768, min(32767, int(right * 32767))))
        return out.tobytes()
    if tag == 1 and bits == 16:
        if channels == 2:
            return raw
        frame = 2 * channels
        out = bytearray()
        for i in range(0, len(raw) - frame + 1, frame):
            vals = struct.unpack_from("<" + "h" * channels, raw, i)
            out += struct.pack("<hh", vals[0], vals[1] if channels > 1 else vals[0])
        return bytes(out)
    if tag == 1 and bits == 24:
        out = bytearray()
        frame = 3 * channels
        for i in range(0, len(raw) - frame + 1, frame):
            vals = []
            for c in range(min(channels, 2)):
                b = raw[i + 3 * c : i + 3 * c + 3]
                v = int.from_bytes(b, "little", signed=True) >> 8
                vals.append(v)
            if len(vals) == 1:
                vals.append(vals[0])
            out += struct.pack("<hh", *vals)
        return bytes(out)
    raise RuntimeError(f"不支持的 WASAPI 混音格式 tag={tag} bits={bits} channels={channels}")


def sys_byteorder_big() -> bool:
    import sys

    return sys.byteorder == "big"


def describe_default_render() -> dict[str, Any]:
    """只读打开默认渲染端点，返回格式与端点标识，随后立即释放。"""
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, DWORD]
    ole32.CoInitializeEx.restype = HRESULT
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    hr = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    if hr < 0 and hr != -2147417850:  # RPC_E_CHANGED_MODE
        raise RuntimeError(f"CoInitializeEx 失败 hr={hr}")
    enum = ctypes.c_void_p()
    dev = ctypes.c_void_p()
    client = ctypes.c_void_p()
    fmt_ptr = ctypes.POINTER(WAVEFORMATEX)()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum),
        )
        if hr < 0:
            raise RuntimeError(f"创建设备枚举器失败 hr={hr}")
        # IMMDeviceEnumerator::GetDefaultAudioEndpoint(eRender, eConsole, ...)
        hr = _com_call(
            enum,
            4,
            HRESULT,
            [DWORD, DWORD, ctypes.POINTER(ctypes.c_void_p)],
            0,
            0,
            ctypes.byref(dev),
        )
        if hr < 0:
            raise RuntimeError(f"没有可用的默认渲染端点 hr={hr}")
        id_ptr = ctypes.c_void_p()
        hr = _com_call(dev, 5, HRESULT, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(id_ptr))
        device_id = ctypes.wstring_at(id_ptr.value) if id_ptr.value else ""
        if id_ptr.value:
            ole32.CoTaskMemFree(id_ptr)
        # IMMDevice::Activate(IAudioClient)
        hr = _com_call(
            dev,
            3,
            HRESULT,
            [ctypes.POINTER(GUID), DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioClient),
            CLSCTX_ALL,
            None,
            ctypes.byref(client),
        )
        if hr < 0:
            raise RuntimeError(f"激活 IAudioClient 失败 hr={hr}")
        # IAudioClient::GetMixFormat
        hr = _com_call(
            client,
            8,
            HRESULT,
            [ctypes.POINTER(ctypes.POINTER(WAVEFORMATEX))],
            ctypes.byref(fmt_ptr),
        )
        if hr < 0 or not fmt_ptr:
            raise RuntimeError(f"获取混音格式失败 hr={hr}")
        fmt = fmt_ptr.contents
        return {
            "device_id": device_id,
            "format_tag": _format_tag(fmt_ptr),
            "channels": int(fmt.nChannels),
            "sample_rate": int(fmt.nSamplesPerSec),
            "bits": int(fmt.wBitsPerSample),
        }
    finally:
        if fmt_ptr:
            ole32.CoTaskMemFree(ctypes.cast(fmt_ptr, ctypes.c_void_p))
        _release(client)
        _release(dev)
        _release(enum)
        ole32.CoUninitialize()


def capture_loop(sink: Callable[[bytes], Any], stop_event: threading.Event, stats: dict[str, Any]) -> None:
    """线程入口：持续把默认渲染端点的回环混音写入 sink。"""
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, DWORD]
    ole32.CoInitializeEx.restype = HRESULT
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        DWORD,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = HRESULT
    ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole32.CoTaskMemFree.restype = None
    hr = ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    if hr < 0 and hr != -2147417850:
        raise RuntimeError(f"CoInitializeEx 失败 hr={hr}")
    enum = ctypes.c_void_p()
    dev = ctypes.c_void_p()
    client = ctypes.c_void_p()
    cap = ctypes.c_void_p()
    fmt_ptr = ctypes.POINTER(WAVEFORMATEX)()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_MMDeviceEnumerator),
            None,
            CLSCTX_ALL,
            ctypes.byref(IID_IMMDeviceEnumerator),
            ctypes.byref(enum),
        )
        if hr < 0:
            raise RuntimeError(f"创建设备枚举器失败 hr={hr}")
        hr = _com_call(
            enum,
            4,
            HRESULT,
            [DWORD, DWORD, ctypes.POINTER(ctypes.c_void_p)],
            0,
            0,
            ctypes.byref(dev),
        )
        if hr < 0:
            raise RuntimeError(f"没有可用的默认渲染端点 hr={hr}")
        id_ptr = ctypes.c_void_p()
        hr = _com_call(dev, 5, HRESULT, [ctypes.POINTER(ctypes.c_void_p)], ctypes.byref(id_ptr))
        device_id = ctypes.wstring_at(id_ptr.value) if id_ptr.value else ""
        if id_ptr.value:
            ole32.CoTaskMemFree(id_ptr)
        hr = _com_call(
            dev,
            3,
            HRESULT,
            [ctypes.POINTER(GUID), DWORD, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioClient),
            CLSCTX_ALL,
            None,
            ctypes.byref(client),
        )
        if hr < 0:
            raise RuntimeError(f"激活 IAudioClient 失败 hr={hr}")
        hr = _com_call(
            client,
            8,
            HRESULT,
            [ctypes.POINTER(ctypes.POINTER(WAVEFORMATEX))],
            ctypes.byref(fmt_ptr),
        )
        if hr < 0 or not fmt_ptr:
            raise RuntimeError(f"获取混音格式失败 hr={hr}")
        fmt = fmt_ptr.contents
        tag = _format_tag(fmt_ptr)
        channels = int(fmt.nChannels)
        rate = int(fmt.nSamplesPerSec)
        bits = int(fmt.wBitsPerSample)
        block_align = max(1, int(fmt.nBlockAlign))
        stats["device_id"] = device_id
        stats.update({"format_tag": tag, "channels": channels, "sample_rate": rate, "bits": bits})
        # IAudioClient::Initialize(shared, loopback, 200ms buffer, no periodicity)
        hr = _com_call(
            client,
            3,
            HRESULT,
            [DWORD, DWORD, REFERENCE_TIME, REFERENCE_TIME, ctypes.POINTER(WAVEFORMATEX), ctypes.c_void_p],
            AUDCLNT_SHAREMODE_SHARED,
            AUDCLNT_STREAMFLAGS_LOOPBACK,
            2_000_000,
            0,
            ctypes.byref(fmt_ptr.contents),
            None,
        )
        if hr < 0:
            raise RuntimeError(f"初始化 loopback 失败 hr={hr}")
        hr = _com_call(
            client,
            14,
            HRESULT,
            [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
            ctypes.byref(IID_IAudioCaptureClient),
            ctypes.byref(cap),
        )
        if hr < 0:
            raise RuntimeError(f"获取 CaptureClient 失败 hr={hr}")
        hr = _com_call(client, 10, HRESULT, [])
        if hr < 0:
            raise RuntimeError(f"启动捕获失败 hr={hr}")
        stats["running"] = True
        while not stop_event.is_set():
            packet = DWORD()
            hr = _com_call(cap, 5, HRESULT, [ctypes.POINTER(DWORD)], ctypes.byref(packet))
            if hr < 0:
                raise RuntimeError(f"GetNextPacketSize 失败 hr={hr}")
            if packet.value == 0:
                time.sleep(0.02)
                continue
            data = ctypes.c_void_p()
            frames = DWORD()
            flags = DWORD()
            dev_pos = ctypes.c_ulonglong()
            qpc_pos = ctypes.c_ulonglong()
            hr = _com_call(
                cap,
                3,
                HRESULT,
                [
                    ctypes.POINTER(ctypes.c_void_p),
                    ctypes.POINTER(DWORD),
                    ctypes.POINTER(DWORD),
                    ctypes.POINTER(ctypes.c_ulonglong),
                    ctypes.POINTER(ctypes.c_ulonglong),
                ],
                ctypes.byref(data),
                ctypes.byref(frames),
                ctypes.byref(flags),
                ctypes.byref(dev_pos),
                ctypes.byref(qpc_pos),
            )
            if hr < 0:
                raise RuntimeError(f"GetBuffer 失败 hr={hr}")
            nbytes = frames.value * block_align
            raw = ctypes.string_at(data.value, nbytes) if data.value and nbytes else b""
            _com_call(cap, 4, HRESULT, [DWORD], frames.value)
            if not raw:
                continue
            stats["packets"] = int(stats.get("packets", 0)) + 1
            stats["raw_bytes"] = int(stats.get("raw_bytes", 0)) + len(raw)
            silent = bool(flags.value & AUDCLNT_BUFFERFLAGS_SILENT)
            if not silent:
                if tag == 3 and bits == 32:
                    arr = array.array("f")
                    arr.frombytes(raw[: (len(raw) // 4) * 4])
                    if sys_byteorder_big():
                        arr.byteswap()
                    peak = max((abs(v) for v in arr), default=0.0)
                    stats["peak_float"] = max(float(stats.get("peak_float", 0.0)), peak)
                elif tag == 1 and bits == 16:
                    arr = array.array("h")
                    arr.frombytes(raw[: (len(raw) // 2) * 2])
                    peak = max((abs(v) for v in arr), default=0) / 32768.0
                    stats["peak_float"] = max(float(stats.get("peak_float", 0.0)), peak)
            else:
                stats["silent_packets"] = int(stats.get("silent_packets", 0)) + 1
            pcm = _to_s16_stereo(raw, channels, bits, tag)
            if pcm:
                sink(pcm)
                stats["pcm_bytes"] = int(stats.get("pcm_bytes", 0)) + len(pcm)
    finally:
        stats["running"] = False
        try:
            _com_call(client, 11, HRESULT, [])  # Stop
        except Exception:
            pass
        _release(cap)
        _release(client)
        _release(dev)
        _release(enum)
        ole32.CoUninitialize()
