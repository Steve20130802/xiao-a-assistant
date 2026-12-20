# -*- coding: utf-8 -*-
"""音乐播放：本地曲库扫描 + 解码 + 在后台线程里推给蓝牙耳机。

为什么自己解码而不是用系统播放器：
- 要走和 TTS 同一条输出链路（QCY-T13），才能做「说话时自动降音量」；
- 不依赖任何外部 exe，miniaudio 自带 mp3/flac/wav/ogg 解码。
"""
import io
import os
import random
import threading
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
LIBRARY_DIR = os.path.join(HERE, "music")
AUDIO_EXT = (".mp3", ".flac", ".wav", ".ogg", ".m4a", ".aac", ".opus", ".wma")


def _decode(data, sample_rate=44100, stereo=True):
    """把音频字节解码成 int16 ndarray 和采样率。

    stereo=True 时返回 (n,2) 的立体声数组——左右声道要各自保留，
    混成单声道会把声场压平（实测这首歌左右相关系数只有 0.70，差异是真的）。
    """
    import miniaudio

    dec = miniaudio.decode(
        data,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=2 if stereo else 1,
        sample_rate=sample_rate,
    )
    pcm = np.frombuffer(bytes(dec.samples), dtype=np.int16).copy()
    if stereo and len(pcm) % 2:
        pcm = pcm[:-1]
    if stereo:
        pcm = pcm.reshape(-1, 2)
    return pcm, dec.sample_rate


def decode_bytes(data, sample_rate=44100, stereo=True):
    return _decode(data, sample_rate, stereo)


def decode_file(path, sample_rate=44100, stereo=True):
    with open(path, "rb") as f:
        return _decode(f.read(), sample_rate, stereo)


# ---------------- 本地曲库 ----------------

def _read_tags(path):
    """尽量读标题/歌手；读不到就用文件名。"""
    name = os.path.splitext(os.path.basename(path))[0]
    title, artist = name, ""
    try:
        import miniaudio

        info = miniaudio.mp3_get_file_info(path) if path.lower().endswith(".mp3") else None
        if info and getattr(info, "title", None):
            title = info.title
            artist = getattr(info, "artist", "") or ""
    except Exception:
        pass
    if not artist and " - " in name:
        a, b = name.split(" - ", 1)
        title, artist = b.strip(), a.strip()
    return title, artist


def scan_library(folder=LIBRARY_DIR):
    """返回本地曲目列表 [{path,title,artist}]。目录不存在返回空。"""
    out = []
    if not os.path.isdir(folder):
        return out
    for root, _dirs, files in os.walk(folder):
        for fn in files:
            if not fn.lower().endswith(AUDIO_EXT):
                continue
            p = os.path.join(root, fn)
            title, artist = _read_tags(p)
            out.append({"path": p, "title": title, "artist": artist})
    out.sort(key=lambda x: (x["artist"], x["title"]))
    return out


# ---------------- 播放器 ----------------

class MusicPlayer:
    """后台线程播放；支持暂停/继续/停止/下一首/音量。

    播放线程按 10ms 一块往外推，块之间检查控制信号，
    所以暂停和降音量的响应都在 10ms 量级。
    """

    def __init__(self, sink, sample_rate=44100, duck_volume=0.25, fade_ms=60):
        """sink(pcm_float32_stereo) 由调用方提供，负责真正写进音频设备。"""
        self.sink = sink
        self.sample_rate = int(sample_rate)
        self.volume = 1.0
        self.duck_volume = float(duck_volume)
        self._ducked = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._thread = None
        self.current = None          # 正在播的曲目信息
        self.queue = []              # 待播列表
        self._on_end = None          # 一首放完时的回调
        self._finished = threading.Event()
        self._finished.set()
        # 音量渐变：压低/恢复时不要一步跳变，否则听感像卡了一下
        self._fade_ms = max(5, int(fade_ms))
        self._cur_gain = None        # 当前实际增益（播放线程内用）
        self._gen = 0                # 播放代号：每换一首/停止都递增

    # ---- 状态 ----
    @property
    def is_playing(self):
        return self._thread is not None and self._thread.is_alive() and not self._paused.is_set()

    @property
    def is_paused(self):
        return self._thread is not None and self._thread.is_alive() and self._paused.is_set()

    @property
    def busy(self):
        return self._thread is not None and self._thread.is_alive()

    def _eff_volume(self):
        base = self.duck_volume if self._ducked else self.volume
        return max(0.0, min(1.0, base))

    def _apply_gain(self, audio, target):
        """把这一块音频从当前增益平滑过渡到 target，避免音量突变。

        audio: float32 数组，(n,) 或 (n,2)。
        渐变状态跨块保持：10ms 一块、60ms 渐变 = 要连续跨 6 块才走完。
        """
        n = len(audio)
        if n == 0:
            return audio
        if self._cur_gain is None:
            self._cur_gain = float(target)
            return audio * target
        start = float(self._cur_gain)
        if abs(start - target) < 1e-4:
            self._cur_gain = float(target)
            return audio * target
        # 每帧允许的增益变化量，按 fade_ms 算
        fade_frames = max(1, int(self.sample_rate * self._fade_ms / 1000.0))
        delta = (target - start) / fade_frames
        ramp = start + delta * np.arange(1, n + 1, dtype=np.float32)
        # 不能越过目标
        if delta > 0:
            ramp = np.minimum(ramp, target)
        else:
            ramp = np.maximum(ramp, target)
        self._cur_gain = float(ramp[-1])
        if audio.ndim == 2:
            return audio * ramp[:, None]
        return audio * ramp

    # ---- 控制 ----
    def duck(self, on=True):
        """说话时把音乐压低。不打断播放。"""
        with self._lock:
            self._ducked = bool(on)

    def set_volume(self, v):
        with self._lock:
            self.volume = max(0.0, min(1.0, float(v)))

    def set_queue(self, items, on_end=None):
        """items: [{pcm, title, artist}] 已解码好的音频块。"""
        with self._lock:
            self.queue = list(items)
            self._on_end = on_end
        return self.queue

    def play_next(self):
        """取下一首开始播；返回曲目信息，没有下一首返回 None。"""
        with self._lock:
            if not self.queue:
                return None
            item = self.queue.pop(0)
        return self.play_item(item)

    def play(self, item, rest=None):
        """播 item。rest 给了就替换待播队列，不给就保留现有队列。"""
        if rest is not None:
            with self._lock:
                self.queue = list(rest)
        return self.play_item(item)

    def play_item(self, item):
        """停掉当前曲目并开始播 item。"""
        self._halt_thread()
        self.current = item
        self._stop.clear()
        self._paused.clear()
        self._finished.clear()
        self._cur_gain = None       # 新的一首从目标音量起步
        self._gen += 1              # 代号递增：旧线程看到代号变了就会自行退出
        gen = self._gen
        self._thread = threading.Thread(target=self._run, args=(item, gen), daemon=True)
        self._thread.start()
        return item

    def _halt_thread(self):
        """让正在播的线程停下来退出（不触发 on_end 自动下一首）。

        播放线程大部分时间阻塞在 sink 里，join 不必等它跑完：
        代号一变它就会在下一个块边界自行退出，所以这里只等很短一下。
        """
        self._stop.set()
        self._gen += 1
        th = self._thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=0.35)
        self._thread = None

    def pause(self):
        if self.busy:
            self._paused.set()
            return True
        return False

    def resume(self):
        if self.busy and self._paused.is_set():
            self._paused.clear()
            return True
        return False

    def stop(self):
        self._halt_thread()
        with self._lock:
            self.queue = []
        self.current = None
        self._paused.clear()
        self._finished.set()

    def wait(self, timeout=None):
        return self._finished.wait(timeout)

    # ---- 播放线程 ----
    def _run(self, item, gen):
        pcm = item["pcm"]
        stereo = pcm.ndim == 2          # (n,2) 立体声；(n,) 单声道
        n = len(pcm)
        sr = float(self.sample_rate)
        # 块大小的取舍（都是实测出来的，别凭直觉改）：
        # - 太小：每次 p.play 都要额外开销，而且 soundcard 在块边界会丢/叠样点，
        #   实测同一段音频 0.1 秒分块 42 个断点、1 秒 9 个、2 秒 4 个
        #   —— 这就是"咋咋声"的直接来源
        # - 停/切歌的及时性不靠小块保证（用 _gen 代号，旧线程在块边界自杀）
        # 所以尽量用 2 秒一块。
        block = max(1024, int(sr * 2.0))

        def cancelled():
            """旧的一首被切掉了吗（按代号判断，避免新歌清掉 _stop 后旧线程又活过来）"""
            return gen != self._gen or self._stop.is_set()

        i = 0
        next_at = time.perf_counter()
        try:
            while i < n:
                if cancelled():
                    return
                if self._paused.is_set():
                    time.sleep(0.02)
                    next_at = time.perf_counter()   # 恢复时别补播积压的块
                    continue
                chunk = pcm[i:i + block]
                i += len(chunk)
                if cancelled():
                    return
                vol = self._eff_volume()
                if vol > 0.0001:
                    audio = chunk.astype(np.float32) / 32768.0
                    audio = self._apply_gain(audio, vol)
                    if not stereo:
                        audio = np.repeat(audio[:, None], 2, axis=1)
                    try:
                        self.sink(audio)
                    except Exception:
                        pass
                # sink 本身已按实时速率阻塞，正常情况下这里不该再睡。
                # 只有在明显超前（sink 是立即返回的假实现）时才补睡，
                # 否则会变成双重控速，把供给拖慢、抽干缓冲。
                next_at += len(chunk) / sr
                delay = next_at - time.perf_counter()
                if delay > 0.02:
                    time.sleep(delay - 0.01)
                elif delay < -0.5:
                    next_at = time.perf_counter()
        finally:
            if self._stop.is_set():
                return
            self._finished.set()
            cb = self._on_end
            if cb:
                # 自然播完：回调里通常会接着放下一首
                try:
                    cb()
                except Exception:
                    pass
