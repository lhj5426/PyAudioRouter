# -*- coding: utf-8 -*-
"""shengka_zhuanfa.py — 声卡回环转发（纯 ctypes + 标准库，不装额外依赖）

对源声卡做 WASAPI 回环采集（抓的就是它正在输出的声音），实时播到一张或
多张目标声卡（一对多）。不碰游戏、不碰程序路由、不碰系统默认声卡；
源声卡外接的音箱物理静音也不影响采集。
"""
from __future__ import annotations

import ctypes
import struct
import threading
import time
from array import array

ole32 = ctypes.WinDLL("ole32")
ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
ole32.CoInitializeEx.restype = ctypes.c_long
ole32.CoCreateInstance.argtypes = [
    ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
    ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
ole32.CoCreateInstance.restype = ctypes.c_long
ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]

COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 23

IID_MMDEVICE_ENUM = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
CLSID_MMDEVICE_ENUM = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
IID_IAUDIO_CLIENT = "{1CB9AD4C-DBFA-4C32-B178-C2F568A703B2}"
IID_IAUDIO_CAPTURE_CLIENT = "{C8ADBD64-E71E-48A0-A4DE-185C395CD317}"
IID_IAUDIO_RENDER_CLIENT = "{F294ACFC-3146-4483-A7BF-ADDCA7C260E2}"

AUDCLNT_STREAMFLAGS_LOOPBACK = 0x00020000
AUDCLNT_BUFFERFLAGS_SILENT = 0x2


class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


def guid_from_str(s: str) -> GUID:
    s = s.strip("{}")
    p = s.split("-")
    g = GUID()
    g.Data1 = int(p[0], 16)
    g.Data2 = int(p[1], 16)
    g.Data3 = int(p[2], 16)
    raw = bytes.fromhex(p[3] + p[4])
    for i in range(8):
        g.Data4[i] = raw[i]
    return g


def _vcall(obj, index, restype, argtypes):
    """调用 COM 对象虚表第 index 个方法。"""
    if isinstance(obj, ctypes.c_void_p):
        obj = obj.value
    vp = ctypes.cast(ctypes.c_void_p(obj), ctypes.POINTER(ctypes.c_void_p))
    vtbl = vp[0]
    fns = ctypes.cast(ctypes.c_void_p(vtbl), ctypes.POINTER(ctypes.c_void_p))
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    fn = proto(fns[index])
    return lambda *a: fn(ctypes.c_void_p(obj), *a)


def _release(obj):
    if obj:
        try:
            _vcall(obj, 2, ctypes.c_long, [])()
        except Exception:
            pass


def _new_enumerator():
    clsid = guid_from_str(CLSID_MMDEVICE_ENUM)
    iid = guid_from_str(IID_MMDEVICE_ENUM)
    p = ctypes.c_void_p()
    hr = ole32.CoCreateInstance(ctypes.byref(clsid), None, CLSCTX_ALL,
                                ctypes.byref(iid), ctypes.byref(p))
    if hr != 0 or not p.value:
        raise OSError("创建音频设备枚举器失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
    return p.value


def _get_device_by_id(enum_ptr, dev_id):
    dev = ctypes.c_void_p()
    sid = ctypes.create_unicode_buffer(dev_id)
    hr = _vcall(enum_ptr, 5, ctypes.c_long,
                [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)])(
        ctypes.cast(sid, ctypes.c_void_p), ctypes.byref(dev))
    if hr != 0 or not dev.value:
        raise OSError("找不到指定声卡")
    return dev.value


# ============================ 音频格式 ============================
_SUB_FLOAT = bytes.fromhex("0300000000001000800000aa00389b71")
_SUB_PCM = bytes.fromhex("0100000000001000800000aa00389b71")


def _read_fmt(ptr_addr):
    raw = ctypes.string_at(ptr_addr, 40)
    tag, ch, rate, _avg, align, bits, cb = struct.unpack_from("<HHIIHHH", raw, 0)
    kind = None
    if tag == 0xFFFE:
        sub = raw[24:40]
        if sub == _SUB_FLOAT:
            kind = "f32" if bits == 32 else None
        elif sub == _SUB_PCM:
            kind = {8: "i16", 16: "i16", 24: "i24", 32: "i32"}.get(bits)
    elif tag == 3:
        kind = "f32" if bits == 32 else None
    elif tag == 1:
        kind = {8: "i16", 16: "i16", 24: "i24", 32: "i32"}.get(bits)
    if kind is None:
        raise OSError("不支持的声卡输出格式 tag=%d bits=%d" % (tag, bits))
    return {"tag": tag, "ch": ch, "rate": rate, "align": align,
            "bits": bits, "cb": cb, "kind": kind}


def _fmt_same(a, b):
    return (a["rate"] == b["rate"] and a["ch"] == b["ch"]
            and a["kind"] == b["kind"] and a["bits"] == b["bits"])


class _Resampler:
    """跨采样率线性插值（只在源/目标采样率不同时用）。"""
    def __init__(self, sr, dr, ch):
        self.step = float(sr) / float(dr)
        self.ch = ch
        self.pos = 0.0
        self.carry = None

    def process(self, flat, frames):
        buf = list(flat)
        if self.carry is not None:
            buf = self.carry + buf
            total = frames + 1
        else:
            total = frames
        if total < 1:
            return [], 0
        out = []
        p = self.pos
        ch = self.ch
        while p + 1 < total:
            i = int(p)
            f = p - i
            a = i * ch
            b = a + ch
            if f == 0.0:
                out.extend(buf[a:a + ch])
            else:
                for c in range(ch):
                    out.append(buf[a + c] * (1.0 - f) + buf[b + c] * f)
            p += self.step
        self.carry = buf[(total - 1) * ch: total * ch]
        self.pos = p - (total - 1)
        return out, len(out) // ch


def _to_floats(raw, fmt):
    kind = fmt["kind"]
    n = len(raw) // (fmt["bits"] // 8)
    if n <= 0:
        return []
    if kind == "f32":
        a = array("f")
        a.frombytes(raw[:n * 4])
        return list(a)
    if kind == "i16":
        a = array("h")
        a.frombytes(raw[:n * 2])
        return [x / 32768.0 for x in a]
    if kind == "i32":
        a = array("i")
        a.frombytes(raw[:n * 4])
        return [x / 2147483648.0 for x in a]
    if kind == "i24":
        out = []
        for i in range(n):
            v = int.from_bytes(raw[i * 3:i * 3 + 3], "little", signed=True)
            out.append(v / 8388608.0)
        return out
    return []


def _from_floats(vals, fmt):
    kind = fmt["kind"]
    if kind == "f32":
        return array("f", vals).tobytes()
    if kind == "i16":
        return array("h", [max(-32767, min(32767, int(v * 32767))) for v in vals]).tobytes()
    if kind == "i32":
        return array("i", [max(-2147483647, min(2147483647, int(v * 2147483647))) for v in vals]).tobytes()
    if kind == "i24":
        b = bytearray()
        for v in vals:
            x = max(-8388607, min(8388607, int(v * 8388607)))
            b += (x & 0xFFFFFF).to_bytes(3, "little")
        return bytes(b)
    return b""


def _remap_channels(flat, frames, sc, dc):
    if sc == dc:
        return flat, frames
    out = []
    if sc == 1:
        for x in flat:
            out.extend([x] * dc)
    elif dc == 1:
        out = flat[0::sc]
    else:
        for i in range(frames):
            base = i * sc
            if sc > dc:
                out.extend(flat[base:base + dc])
            else:
                seg = list(flat[base:base + sc])
                seg.extend([seg[-1] if seg else 0.0] * (dc - sc))
                out.extend(seg)
    return out, len(out) // dc


# ============================ 一路转发 ============================
def _open_client(enum_ptr, dev_id, loopback, iid_service):
    dev = _get_device_by_id(enum_ptr, dev_id)
    try:
        act = ctypes.c_void_p()
        iid = guid_from_str(IID_IAUDIO_CLIENT)
        hr = _vcall(dev, 3, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p,
                     ctypes.POINTER(ctypes.c_void_p)])(
            ctypes.byref(iid), CLSCTX_ALL, None, ctypes.byref(act))
        if hr != 0 or not act.value:
            raise OSError("Activate IAudioClient 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
    finally:
        _release(dev)
    client = act.value
    try:
        pf = ctypes.c_void_p()
        hr = _vcall(client, 8, ctypes.c_long, [ctypes.POINTER(ctypes.c_void_p)])(ctypes.byref(pf))
        if hr != 0 or not pf.value:
            raise OSError("GetMixFormat 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
        fmt = _read_fmt(pf.value)
        flags = AUDCLNT_STREAMFLAGS_LOOPBACK if loopback else 0
        # 缓冲 200ms（单位 100ns）
        hr = _vcall(client, 3, ctypes.c_long, [
            ctypes.c_int, ctypes.c_uint32, ctypes.c_uint64,
            ctypes.c_uint64, ctypes.c_void_p, ctypes.c_void_p])(
            0, flags, 2000000, 0, pf.value, None)
        ole32.CoTaskMemFree(pf.value)
        if hr != 0:
            raise OSError("IAudioClient::Initialize 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
        svc = ctypes.c_void_p()
        siid = guid_from_str(iid_service)
        hr = _vcall(client, 14, ctypes.c_long,
                    [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)])(
            ctypes.byref(siid), ctypes.byref(svc))
        if hr != 0 or not svc.value:
            raise OSError("GetService 失败 hr=0x%08X" % (hr & 0xFFFFFFFF))
        buf_cnt = ctypes.c_uint32()
        hr = _vcall(client, 4, ctypes.c_long, [ctypes.POINTER(ctypes.c_uint32)])(ctypes.byref(buf_cnt))
        if hr != 0:
            raise OSError("GetBufferSize 失败")
        return client, svc.value, fmt, buf_cnt.value
    except Exception:
        _release(client)
        raise


def _zhuanfa_yilu(src_id, dst_id, stop_ev, on_started):
    """单路：回环抓源声卡 → 写到目标声卡；on_started(描述) 在建好链路后调用。"""
    ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
    enum_ptr = _new_enumerator()
    src_client = dst_client = cap = ren = 0
    try:
        src_client, cap, sfmt, _ = _open_client(enum_ptr, src_id, True, IID_IAUDIO_CAPTURE_CLIENT)
        dst_client, ren, dfmt, dbuf = _open_client(enum_ptr, dst_id, False, IID_IAUDIO_RENDER_CLIENT)
        fast = _fmt_same(sfmt, dfmt)
        rs = None
        if (not fast) and sfmt["rate"] != dfmt["rate"]:
            rs = _Resampler(sfmt["rate"], dfmt["rate"], sfmt["ch"])
        block = dfmt["align"]
        pending = bytearray()
        pending_frames = 0
        _vcall(src_client, 10, ctypes.c_long, [])()   # Start
        _vcall(dst_client, 10, ctypes.c_long, [])()   # Start
        on_started("直通" if fast else "转换 %d→%dHz %d→%dch" % (
            sfmt["rate"], dfmt["rate"], sfmt["ch"], dfmt["ch"]))
        while not stop_ev.is_set():
            got_any = False
            for _ in range(32):
                nxt = ctypes.c_uint32()
                _vcall(cap, 5, ctypes.c_long, [ctypes.POINTER(ctypes.c_uint32)])(ctypes.byref(nxt))
                if nxt.value == 0:
                    break
                pdata = ctypes.c_void_p()
                nframes = ctypes.c_uint32()
                flags = ctypes.c_uint32()
                hr = _vcall(cap, 3, ctypes.c_long, [
                    ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_uint32),
                    ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p,
                    ctypes.c_void_p])(
                    ctypes.byref(pdata), ctypes.byref(nframes),
                    ctypes.byref(flags), None, None)
                if hr != 0:
                    break
                n = nframes.value
                if n:
                    if flags.value & AUDCLNT_BUFFERFLAGS_SILENT:
                        raw = b"\x00" * (n * sfmt["align"])
                    else:
                        raw = ctypes.string_at(pdata, n * sfmt["align"])
                    if fast:
                        pending += raw
                        pending_frames += n
                    else:
                        vals = _to_floats(raw, sfmt)
                        vals, fr = _remap_channels(vals, n, sfmt["ch"], dfmt["ch"])
                        if rs is not None:
                            vals, fr = rs.process(vals, fr)
                        pending += _from_floats(vals, dfmt)
                        pending_frames += fr
                    got_any = True
                _vcall(cap, 4, ctypes.c_long, [ctypes.c_uint32])(n)
            if pending_frames > 0:
                pad = ctypes.c_uint32()
                _vcall(dst_client, 6, ctypes.c_long, [ctypes.POINTER(ctypes.c_uint32)])(ctypes.byref(pad))
                avail = int(dbuf) - int(pad.value)
                if avail > 0:
                    take = min(avail, pending_frames)
                    bufptr = ctypes.c_void_p()
                    hr = _vcall(ren, 3, ctypes.c_long,
                                [ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)])(
                        take, ctypes.byref(bufptr))
                    if hr == 0 and bufptr.value:
                        ctypes.memmove(bufptr.value, bytes(pending[:take * block]), take * block)
                        _vcall(ren, 4, ctypes.c_long, [ctypes.c_uint32, ctypes.c_uint32])(take, 0)
                        del pending[:take * block]
                        pending_frames -= take
            if not got_any:
                time.sleep(0.004)
    finally:
        for p in (dst_client, src_client):
            if p:
                try:
                    _vcall(p, 11, ctypes.c_long, [])()   # Stop
                except Exception:
                    pass
        for p in (ren, cap, dst_client, src_client):
            if p:
                _release(p)
        _release(enum_ptr)


class ZhuanfaYinqing:
    """转发引擎：按「源声卡 → 目标声卡」逐条路由管理。

    勾一条开一条，取消勾选即停；同一张源声卡可以同时挂多条到不同目标。

    on_event(src_id, dst_id, kind, text)：
        kind == "start"  text 为链路说明（直通 / 转换……）
        kind == "error"  text 为失败原因
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._routes: dict[tuple[str, str], tuple[threading.Event, threading.Thread]] = {}

    def is_running(self, src_id: str, dst_id: str) -> bool:
        with self._lock:
            item = self._routes.get((src_id, dst_id))
            return bool(item and item[1].is_alive())

    def any_running(self) -> bool:
        with self._lock:
            return any(t.is_alive() for _s, t in self._routes.values())

    def add_route(self, src_id: str, dst_id: str, on_event):
        key = (src_id, dst_id)
        with self._lock:
            old = self._routes.get(key)
            if old is not None and old[1].is_alive():
                return
            self._routes.pop(key, None)
            stop = threading.Event()

            def worker():
                try:
                    _zhuanfa_yilu(
                        src_id, dst_id, stop,
                        lambda detail: on_event(src_id, dst_id, "start", detail))
                except Exception as e:
                    try:
                        on_event(src_id, dst_id, "error", str(e))
                    except Exception:
                        pass
                finally:
                    with self._lock:
                        cur = self._routes.get(key)
                        if cur is not None and cur[0] is stop:
                            self._routes.pop(key, None)

            t = threading.Thread(target=worker, daemon=True)
            self._routes[key] = (stop, t)
        t.start()

    def remove_route(self, src_id: str, dst_id: str, wait: float = 0.4):
        key = (src_id, dst_id)
        with self._lock:
            item = self._routes.pop(key, None)
        if item is None:
            return
        stop, t = item
        stop.set()
        if t.is_alive() and t is not threading.current_thread():
            t.join(timeout=wait)

    def stop_all(self, wait: float = 1.0):
        with self._lock:
            items = list(self._routes.values())
            self._routes.clear()
        for stop, _t in items:
            stop.set()
        for _stop, t in items:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=wait)
