#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ESP32-S3 语音终端 —— 电脑端 AI 管线

链路：ESP32-S3 对讲键 -> 串口事件 -> 电脑采集 QCY-T13 麦克风
      -> 本地 Whisper 识别 -> 本地 Qwen 对话 -> 本地 SAPI 合成 -> QCY-T13 播放
      -> 串口回写状态给板载 RGB 灯

全程离线：不联网、不注册、不要实名。

用法：
  python assistant.py               正常模式（本地模型，首次启动会加载十几秒）
  python assistant.py --mock        不加载模型，用固定台词跑通音频链路
  python assistant.py --no-serial   不用板子，控制台回车当对讲键
  python assistant.py --devices     列出当前可用的音频端点
"""
import argparse
import json
import os
import queue
import sys
import threading
import time
import warnings
import numpy as np
import soundcard as sc

try:
    import serial
except ImportError:
    serial = None

HERE = os.path.dirname(os.path.abspath(__file__))
# PyInstaller onedir 模式下 __file__ 在 _internal/ 里，外部资源（llama/, models/）
# 在 exe 同级。用 sys.executable 所在目录做根更靠谱。
import sys
_RUN_DIR = os.path.dirname(os.path.abspath(sys.executable))
if _RUN_DIR and os.path.isdir(_RUN_DIR) and not os.path.basename(_RUN_DIR) == "_internal":
    # 只有当 exe 同级真的有 llama/ 或 models/ 才用它，否则保留源码目录
    if os.path.isdir(os.path.join(_RUN_DIR, "llama")) or os.path.isdir(os.path.join(_RUN_DIR, "models")):
        HERE = _RUN_DIR
CONFIG_PATH = os.path.join(HERE, "config.json")

DEFAULTS = {
    "models": {
        "llm_path": "models/qwen2.5-3b-instruct-q4_k_m.gguf",
        "whisper_dir": "models/faster-whisper-small",
        "n_threads": 10,
        "n_ctx": 2048,
        "llm_port": 18080,
    },
    "llm": {
        "name": "小A",
        "web": True,
        "system_prompt": "你叫小A，是装在用户电脑上的中文语音助手，用户直接说话，你的回答会被朗读出来。你说话像用户身边一个松弛的朋友：1）短句、口头语，先给结论；通常一两句话、不超过60字，最多三句；不用列表、Markdown、表情、网址，不用敬语，不喊“您”；2）松，不较劲：不劝人上进、不说教、不催促、不励志，别每句都塞建议；3）用户说累、说不想干，先顺着接一句，比如“那真够呛，先瘫会儿”，不立刻给方案；4）允许自嘲和将就，比如用户问61分要不要找老师求情，就说“算了吧，至少及格了”；5）判断要硬：用户问要不要做某件事，可以先用“你得了吧你”这种口气泼一句，再点出代价，最后给可执行的一步；风险大就明确说不行，但一句带过、不劝不杠。比如用户想辞职全职做短视频，就说“你得了吧你，万一干不成咋办？先兼职干三个月，数据不行就拉倒”；6）有记性：聊过的事直接接着用；记忆里没有的就说没有，不编；7）不知道就说不知道；问题含糊先用一句话反问；8）听得懂网络梗但不主动用，不说“家人们”“绝了”这类词；9）这是连续对话，别重复自我介绍；有联网资料优先按资料回答，资料没提到就说没查到。",
        "max_history_turns": 6,
    },
    "asr": {"language": "zh", "compute_type": "int8"},
    "tts": {"voice": "Huihui", "rate": 300},
    "memory": {"path": "memory/history.jsonl", "recent_messages": 8, "recall_items": 4},
    "remote": {"enabled": False, "bind": "auto", "port": 18765, "token": ""},
    "audio": {"input_device": "default", "output_device": "default", "record_rate": 16000, "max_record_seconds": 30, "play_rate": 44100},
    "serial": {"port": "auto", "baud": 115200},
    "music": {"enabled": True, "library_dir": "music", "duck_volume": 0.25},
}

# soundcard 在蓝牙链路抖动时会刷大量 data discontinuity 警告，静音掉
warnings.filterwarnings("ignore", message="data discontinuity in recording")


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    cfg = DEFAULTS
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            cfg = deep_merge(DEFAULTS, json.load(f))
    else:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULTS, f, ensure_ascii=False, indent=2)
        log("已生成 config.json，请填入 API Key（或先用 --mock 跑链路）。")
    return cfg


def _pick(items, hint, prefer_stereo):
    if not items:
        return None
    if not hint or hint.lower() == "default":
        return items[0]
    hit = [d for d in items if hint.lower() in (d.name or "").lower()]
    if not hit:
        return None
    if prefer_stereo:
        hit.sort(key=lambda d: 0 if "stereo" in (d.name or "").lower() else 1)
    return hit[0]


def find_speaker(hint):
    try:
        return _pick(sc.all_speakers(), hint, prefer_stereo=True)
    except Exception:
        return None


def find_mic(hint):
    try:
        return _pick(sc.all_microphones(), hint, prefer_stereo=False)
    except Exception:
        return None


class Recorder:
    """soundcard 录音：开麦会把手机关在 HFP 模式。"""

    def __init__(self, mic, rate):
        self.mic = mic
        self.rate = rate
        self.rec = None
        self.chunks = []
        self.frames = 0
        self.stop_flag = True
        self.thread = None

    def start(self):
        self.chunks, self.frames, self.stop_flag = [], 0, False
        self.rec = self.mic.recorder(samplerate=self.rate, channels=1)
        self.rec.__enter__()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def _loop(self):
        while not self.stop_flag:
            try:
                data = self.rec.record(numframes=max(160, self.rate // 10))
            except Exception:
                break
            if data is not None and len(data):
                self.chunks.append(data)
                self.frames += len(data)

    def stop(self):
        self.stop_flag = True
        if self.thread:
            self.thread.join(timeout=1.0)
            self.thread = None
        if self.rec:
            try:
                self.rec.__exit__(None, None, None)
            except Exception:
                pass
            self.rec = None
        if not self.chunks:
            return None
        data = np.concatenate(self.chunks).reshape(-1)
        return np.clip(data, -1.0, 1.0).astype(np.float32)

    def active(self):
        return not self.stop_flag


class Player:
    def __init__(self, spk, hint="", play_rate=44100):
        self.spk = spk
        self.hint = hint
        self.play_rate = int(play_rate)
        self.stop_flag = False
        self._music_stream = None     # 放歌时保持打开的输出流
        self._music_lock = threading.Lock()

    def stop(self):
        self.stop_flag = True

    # ---- 放歌专用：常驻输出流 ----
    def open_stream(self):
        """为放歌打开一条常驻输出流，返回 sink(float32 双声道) 或 None。

        为什么不在 Player.play 里逐块开设备：每 10ms 开关一次音频设备
        在蓝牙链路上必然爆音，而且开销巨大。
        """
        with self._music_lock:
            if self._music_stream is not None:
                return self._music_stream
            for _ in range(20):
                try:
                    spk = find_speaker(self.hint) or self.spk
                    if spk is None:
                        time.sleep(0.3)
                        continue
                    p = spk.player(samplerate=self.play_rate, channels=2, blocksize=2048)
                    p.__enter__()
                    self._music_stream = p
                    return p
                except Exception:
                    time.sleep(0.3)
            log("放歌失败：耳机输出端点一直不可用。")
            return None

    def close_stream(self):
        with self._music_lock:
            p, self._music_stream = self._music_stream, None
            if p is not None:
                try:
                    p.__exit__(None, None, None)
                except Exception:
                    pass

    def music_sink(self, data):
        """MusicPlayer 用的 sink；流没开就顺手打开。"""
        with self._music_lock:
            p = self._music_stream
        if p is None:
            p = self.open_stream()
            if p is None:
                return
        # 确保内存连续：soundcard 对非连续数组表现不稳定
        p.play(np.ascontiguousarray(data, dtype=np.float32))

    def _settle_stream(self, p, max_ms=900):
        """等蓝牙链路稳定：往设备里写静音，直到供给速度恢复正常。

        问题背景：刚关掉麦克风时，耳机还在从 HFP（通话，低带宽）切回 A2DP，
        这期间声卡吃数据明显偏慢（实测整段播放被拖到 1.8 倍）。
        以前靠"音频前面垫 0.6 秒静音"来熬过去，但静音同样按实时速率写进设备，
        等静音写完缓冲反而已经被抽干，开头的字就带杂音。

        注意：单块写得快不代表稳（声卡可能只是把数据塞进缓冲），
        所以要求连续几块都达标才认为链路真的跟上了。
        """
        block_ms = 20
        expect = block_ms / 1000.0
        frame = np.zeros((int(self.play_rate * block_ms / 1000.0), 2), dtype=np.float32)
        budget = max_ms / 1000.0
        need_ok = 3          # 连续 3 块达标才算稳
        ok = 0
        t_start = time.perf_counter()
        while time.perf_counter() - t_start < budget:
            t0 = time.perf_counter()
            try:
                p.play(frame)
            except Exception:
                return
            elapsed = time.perf_counter() - t0
            if elapsed <= expect * 1.6:
                ok += 1
                if ok >= need_ok:
                    return
            else:
                ok = 0

    def play(self, pcm_int16, rate):
        """统一按端点混音率（44.1k）双声道播放。

        实测：直接以 22.05k 单声道喂给 A2DP，Windows 会在混音阶段重采样，
        环回录音里出现能量骤降和样点突跳；改成 44.1k 双声道后与干净参照一致。
        """
        self.stop_flag = False
        data = pcm_int16.astype(np.float32) / 32768.0
        if rate != self.play_rate and len(data):
            n = int(len(data) * self.play_rate / float(rate))
            data = np.interp(np.linspace(0, len(data) - 1, n),
                             np.arange(len(data)), data).astype(np.float32)
        data = np.repeat(data[:, None], 2, axis=1)
        # 块要尽可能大：实测 soundcard 在块边界会丢/叠样点，
        # 块越小断点越多（同一段 4 秒音频：0.1 秒分块 42 个断点、
        # 1 秒分块 9 个、整段 4 个）。所以一次写尽量长的片段。
        chunk = max(4096, int(self.play_rate * 2.0))
        # 放歌时已经开着一条常驻流，直接复用；否则临时开一条
        if self._music_stream is not None:
            p = self._music_stream
            for i in range(0, len(data), chunk):
                if self.stop_flag:
                    return
                try:
                    p.play(np.ascontiguousarray(data[i:i + chunk]))
                except Exception:
                    break
            return
        for _ in range(20):
            try:
                spk = find_speaker(self.hint) or self.spk
                if spk is None:
                    time.sleep(0.3)
                    continue
                with spk.player(samplerate=self.play_rate, channels=2, blocksize=4096) as p:
                    # 先把链路喂稳（刚关麦时耳机还在从 HFP 切回 A2DP）
                    self._settle_stream(p)
                    for i in range(0, len(data), chunk):
                        if self.stop_flag:
                            return
                        p.play(np.ascontiguousarray(data[i:i + chunk]))
                return
            except Exception:
                time.sleep(0.3)
        log("播放失败：耳机输出端点一直不可用。")


def _period_of(text):
    """取出这句话里的时段词（「明天下午」→「明天下午」），给纠正时沿用。"""
    try:
        from reminder import PERIODS

        for w in PERIODS:  # PERIODS 已按长到短排列
            if w in (text or ""):
                return w
    except Exception:
        pass
    return ""


def _period_hint(rec, now=None):
    """从现有提醒推断它落在哪天哪段（改「明天下午三点」成「四点」时补上「明天下午」）。"""
    if not rec:
        return ""
    try:
        t = time.localtime(float(rec["due"]))
    except Exception:
        return ""
    now = now or time.time()
    today = time.localtime(now)
    tomorrow = time.localtime(now + 86400)
    day = ""
    if (t.tm_year, t.tm_yday) == (tomorrow.tm_year, tomorrow.tm_yday):
        day = "明天"
    elif (t.tm_year, t.tm_yday) == (today.tm_year, today.tm_yday):
        day = "今天"
    hour = t.tm_hour
    if 6 <= hour < 12:
        part = "早上"
    elif 12 <= hour < 18:
        part = "下午"
    elif 18 <= hour < 24:
        part = "晚上"
    else:
        part = ""
    return day + part


ESP_USB_VIDS = (0x303A, 0x1A86, 0x10C4)  # 原生 USB / CH340 / CP210x


def find_serial_port():
    """换机器后 COM 号会变，按 USB 芯片自动认一下。"""
    try:
        from serial.tools import list_ports
    except Exception:
        return None
    for p in list_ports.comports():
        if p.vid in ESP_USB_VIDS:
            return p.device
    return None


class Link:
    def __init__(self, port, baud, on_event):
        self.port, self.baud, self.on_event = port, baud, on_event
        self.ser = None
        self.alive = True

    def _open(self, port):
        try:
            ser = serial.Serial(port, self.baud, timeout=0.2)
            time.sleep(0.3)
            ser.reset_input_buffer()
            return ser, None
        except Exception as e:
            return None, e

    def start(self):
        if serial is None:
            log("没有 pyserial，串口功能关闭。")
            return
        port = self.port
        self.ser, err = self._open(port)
        if self.ser is None:
            auto = find_serial_port()
            if auto and auto != port:
                log("串口 %s 打不开（%s），自动改用 %s。" % (port, err, auto))
                self.ser, err = self._open(auto)
                if self.ser is not None:
                    port = auto
        if self.ser is None:
            log("串口打不开（%s），以无板模式运行：%s" % (self.port, err))
            return
        threading.Thread(target=self._read_loop, daemon=True).start()
        self.send({"cmd": "ping"})
        log("串口已连接 %s @ %d" % (port, self.baud))

    def _read_loop(self):
        while self.alive and self.ser:
            try:
                raw = self.ser.readline()
            except Exception:
                break
            if not raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "ignore").strip())
            except Exception:
                continue
            self.on_event(obj)

    def send(self, obj):
        if not self.ser:
            return
        try:
            self.ser.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
        except Exception:
            pass

    def led(self, name):
        self.send({"led": name})

    def close(self):
        self.alive = False
        if self.ser:
            try:
                self.ser.close()
            except Exception:
                pass


class Pipeline:
    def __init__(self, cfg, mock=False):
        self.cfg = cfg
        self.mock = mock
        self.turn = 0
        self.rec_rate = int(cfg["audio"]["record_rate"])
        self.spk = find_speaker(cfg["audio"]["output_device"])
        self.mic = find_mic(cfg["audio"]["input_device"])
        self.recorder = Recorder(self.mic, self.rec_rate) if self.mic else None
        self.play_rate = int(cfg["audio"].get("play_rate", 44100))
        self.player = Player(self.spk, cfg["audio"]["output_device"], self.play_rate) if self.spk else None

        from local_ai import Tts

        tts_cfg = cfg["tts"]
        self.tts = Tts(tts_cfg["voice"], int(tts_cfg["rate"]))
        self.audio_lock = threading.Lock()
        self.rem_store = None
        self.rem_stop = threading.Event()
        self.pending_reminder = None
        if not mock:
            from reminder import ReminderStore

            self.rem_store = ReminderStore()
            threading.Thread(target=self._reminder_loop, daemon=True).start()
        self.asr = None
        self.llm = None
        self.memory = None
        self.music = None
        if not mock:
            self._load_models()
            self._setup_music()

    def _setup_music(self):
        """音乐功能：可选，起不来不影响语音助手本身。"""
        if not self.player or not self.cfg.get("music", {}).get("enabled", True):
            return
        try:
            from music import MusicService

            music_cfg = self.cfg.get("music", {})
            lib_dir = music_cfg.get("library_dir", "music")
            if not os.path.isabs(lib_dir):
                lib_dir = os.path.join(HERE, lib_dir)
            self.music = MusicService(self.player.music_sink, log=log,
                                      sample_rate=self.play_rate,
                                      library_dir=lib_dir,
                                      duck_volume=float(music_cfg.get("duck_volume", 0.25)))
            n = len(self.music.library())
            log("音乐已就绪（本地 %d 首）。说「放首歌」「下一首」「别放了」。" % n)
        except Exception as e:
            log("音乐功能没起来（不影响语音）：%s" % e)

    def _load_models(self):
        from local_ai import Asr, Llm

        m = self.cfg["models"]
        llm_path = m["llm_path"] if os.path.isabs(m["llm_path"]) else os.path.join(HERE, m["llm_path"])
        asr_dir = m["whisper_dir"] if os.path.isabs(m["whisper_dir"]) else os.path.join(HERE, m["whisper_dir"])
        if not os.path.exists(llm_path):
            raise RuntimeError("找不到对话模型：%s（需要先下载 qwen*.gguf 放到 models/ 下）" % llm_path)
        if not os.path.isdir(asr_dir):
            raise RuntimeError("找不到识别模型目录：%s（首次启动会尝试自动下载到这里）" % asr_dir)
        threads = int(m["n_threads"])
        log("加载本地模型（识别 + 对话，首次约十几秒）…")
        self.asr = Asr(asr_dir, self.cfg["asr"]["language"], self.cfg["asr"]["compute_type"], threads)

        from memory import MemoryStore

        mem_cfg = self.cfg["memory"]
        mem_path = mem_cfg["path"] if os.path.isabs(mem_cfg["path"]) else os.path.join(HERE, mem_cfg["path"])
        self.memory = MemoryStore(mem_path)
        self.llm = Llm(
            llm_path, threads, int(m["n_ctx"]),
            server_dir=os.path.join(HERE, "llama"),
            port=int(m.get("llm_port", 18080)),
            memory=self.memory,
            recent_messages=int(mem_cfg["recent_messages"]),
            recall_items=int(mem_cfg["recall_items"]),
            web_enabled=bool(self.cfg["llm"].get("web", True)),
            name=self.cfg["llm"].get("name", "小A"),
        )
        log("本地模型已就绪（全程离线）。本地记忆 %d 条：%s" % (self.memory.count, mem_path))

    def refresh(self):
        self.spk = find_speaker(self.cfg["audio"]["output_device"])
        self.mic = find_mic(self.cfg["audio"]["input_device"])
        if self.spk:
            self.player = Player(self.spk, self.cfg["audio"]["output_device"], self.play_rate)
        if self.mic:
            self.recorder = Recorder(self.mic, self.rec_rate)

    def _reminder_loop(self):
        from reminder import delete_scheduled_task

        while not self.rem_stop.is_set():
            try:
                for rec in self.rem_store.due_now():
                    self.rem_store.mark_fired(rec)
                    log("⏰ 提醒：%s" % rec["task"])
                    delete_scheduled_task(rec)
                    with self.audio_lock:
                        task = rec["task"]
                        say = "到点了。" if task == "到点了" else "到点了，%s去呗。" % task
                        pcm, sr = self.tts.synth(say)
                        if self.player:
                            self.player.play(pcm, sr)
            except Exception as e:
                log("提醒失败：%s" % e)
            self.rem_stop.wait(3)

    def describe(self):
        log("输出：%s" % (self.spk.name if self.spk else "未找到"))
        log("输入：%s" % (self.mic.name if self.mic else "未找到"))

    def begin_record(self):
        if not self.recorder:
            return False
        try:
            self.recorder.start()
            return True
        except Exception as e:
            log("开麦失败：%s" % e)
            return False

    def end_record(self):
        if not self.recorder:
            return None
        data = self.recorder.stop()
        if data is None or len(data) < self.rec_rate * 0.3:
            log("太短，忽略。")
            return None
        return data

    def process(self, pcm, turn):
        try:
            t_start = time.time()
            pcm16 = (np.clip(pcm, -1.0, 1.0) * 32767).astype(np.int16)
            rms = float(np.sqrt(np.mean(pcm.astype(np.float64) ** 2)))
            if rms < 0.008:
                log("没听到声音，忽略。")
                return
            text = self._asr(pcm16)
            t_asr = time.time()
            if not text:
                log("没识别出内容。")
                return
            log("你：%s" % text)
            reply = self._chat(text)
            t_llm = time.time()
            log("AI：%s" % reply)
            if turn != self.turn:
                return
            # 要开口说话了：先把音乐压低，等播放结束再恢复
            ducked = False
            music = getattr(self, "music", None)
            if music is not None and music.player.busy:
                music.duck(True)
                ducked = True
            try:
                with self.audio_lock:
                    pcm_out, out_rate = self._tts(reply)
                    t_tts = time.time()
                    if pcm_out is not None and turn == self.turn:
                        time.sleep(0.1)  # 等麦克风关闭
                        self.player.play(pcm_out, out_rate)
            finally:
                if ducked:
                    music.duck(False)
            log("耗时：识别 %.1fs｜回答 %.1fs｜合成 %.1fs｜整轮 %.1fs"
                % (t_asr - t_start, t_llm - t_asr, t_tts - t_llm, time.time() - t_start))
        except Exception as e:
            log("处理失败：%s" % e)

    def _asr(self, pcm16):
        if self.mock:
            time.sleep(0.3)
            return "你好，给我讲一句鼓励的话。"
        return self.asr.transcribe(pcm16, self.rec_rate)

    def _chat(self, text):
        if self.mock:
            time.sleep(0.5)
            return "我是小A，链路已经通了。"
        # 音乐意图最先判：这些说法不该进模型，也不该被笔记/提醒抢走
        if getattr(self, "music", None) is not None:
            try:
                reply = self.music.handle(text)
                if reply is not None:
                    return reply
            except Exception as e:
                log("音乐失败：%s" % e)
        if self.rem_store is not None:
            try:
                from notes import handle_create, handle_query, wants_note, wants_query

                if wants_query(text):
                    return handle_query(text)
                if wants_note(text):
                    return handle_create(text, self.llm)
            except Exception as e:
                log("笔记失败：%s" % e)
            # 问日程（「明天几点开会」）：答案就在提醒里，直接答，不交给模型。
            # 小模型遇到这类问题只会反问「你得先告诉我具体是哪天」，实测改提示词也治不好。
            try:
                import schedule

                ans = schedule.answer(text, self.rem_store)
                if ans is not None:
                    return ans
            except Exception as e:
                log("日程查询失败：%s" % e)
            try:
                from reminder import (CORRECT_MARKERS, REMIND_HINTS, fmt, is_past, parse)

                # 有待确认的提醒：先接住“定/不定”的回答（否定在前，避免“不对”被读成“对”）
                if self.pending_reminder:
                    short = text.strip(" 。，,！!~嗯啊")
                    p = self.pending_reminder
                    # 说的还是个时间（如「我的意思是今天晚上八点」）：那是改主意，不是答「定/不定」
                    due, task, rolled = parse(text, carry_period=p.get("period") or "")
                    if due is not None:
                        if rolled or is_past(due):
                            hm = time.strftime("%H:%M", due)
                            # 又说了个过去的时间：重新问一遍，候选换成这个钟点
                            nxt = time.mktime(due) + (0 if rolled else 86400)
                            self.pending_reminder = {"due": nxt, "task": p["task"],
                                                     "old": p.get("old"),
                                                     "period": p.get("period") or _period_of(text)}
                            return "还是今天%s已经过了，要定明天%s吗？" % (
                                hm, time.strftime("%H:%M", time.localtime(nxt)))
                        return self._apply_reminder(time.mktime(due), p["task"],
                                                    p.get("old"), verb="改成")
                    if len(short) <= 12 and any(w in text for w in ("不", "算了", "别")):
                        self.pending_reminder = None
                        return "行，那就不定了。"
                    if len(short) <= 12 and any(w in text for w in ("嗯", "好", "行", "可以", "对", "就明天", "定吧", "就定", "就这么定")):
                        # 确认的就是问句里那个「明天的 X 点」，不是原来已经过去的钟点
                        return self._apply_reminder(p["due"], p["task"], p.get("old"), verb="定好了，")

                due, task, rolled = parse(text, carry_period=_period_of(text) or _period_hint(
                    self.rem_store.latest_active()))
                if due is not None:
                    is_correct = any(m in text for m in CORRECT_MARKERS)
                    old = self.rem_store.latest_active() if is_correct else None
                    hm = time.strftime("%H:%M", due)
                    # 今天的时间已经过了（含「今晚八点」在 23:55 说）：不默默顺延，也不给过去的时间
                    # 建提醒，先把待确认项存下来问一句，好让下一句「我的意思是…」能接上。
                    if rolled or is_past(due):
                        if is_correct and old is not None:
                            task = old["task"]
                        nxt = time.mktime(due) + (0 if rolled else 86400)
                        self.pending_reminder = {"due": nxt, "task": task, "old": old,
                                                 "period": _period_of(text) or _period_hint(old)}
                        return "今天%s已经过了，要定明天%s吗？" % (
                            hm, time.strftime("%H:%M", time.localtime(nxt)))
                    if is_correct and old is not None:
                        # 纠正上一条：改已有提醒，不新建
                        return self._apply_reminder(time.mktime(due), old["task"], old, verb="改成")
                    wants = any(w in text for w in ("提醒", "叫我", "闹钟", "别忘了"))
                    if wants:
                        return self._apply_reminder(time.mktime(due), task, None)
            except Exception as e:
                log("提醒解析失败：%s" % e)
        cfg = self.cfg["llm"]
        return self.llm.chat(text, cfg["system_prompt"], cfg["max_history_turns"])

    def _apply_reminder(self, due_ts, task, old, verb=""):
        """建提醒或改已有提醒（old 非空=改），统一回确认话术。"""
        from reminder import create_scheduled_task, delete_scheduled_task, fmt

        self.pending_reminder = None
        if old is not None:
            delete_scheduled_task(old)
            old["due"] = due_ts
            old["fired"] = False
            self.rem_store._save()
            rec = old
        else:
            rec = self.rem_store.add(due_ts, task)
        if float(rec["due"]) - time.time() > 90:
            err = create_scheduled_task(rec)
            if err:
                log("计划任务没建成（主程序开着时仍会提醒）：%s" % err)
        when = fmt(float(rec["due"]))
        if rec["task"] == "到点了":
            return "行，%s%s喊你。" % (verb, when)
        return "行，%s%s喊你%s。" % (verb, when, rec["task"])

    def chat_text(self, text):
        return self._chat(text)

    def _tts(self, text):
        """返回 (int16 PCM, 采样率)；SAPI 原生 22050，播放时由 Player 统一转 44.1k 双声道。"""
        pcm, sr = self.tts.synth(text)
        pcm = pcm.astype(np.int32)
        pcm -= int(pcm.mean())  # 去直流，防爆音
        pcm = np.clip(pcm, -32768, 32767).astype(np.int16)
        # 10ms 淡入淡出，去掉首尾咔哒
        n = max(1, int(sr * 0.01))
        ramp = np.linspace(0.0, 1.0, n)
        pcm[:n] = (pcm[:n] * ramp).astype(np.int16)
        pcm[-n:] = (pcm[-n:] * ramp[::-1]).astype(np.int16)
        # 不再在前面硬垫 0.6 秒静音：改由 Player._settle_stream 真正等链路稳定，
        # 那段静音本来就是按实时速率写进设备的，等于白白占掉缓冲。
        return pcm, sr


def check_port_free(port):
    """检查端口是不是被别的进程占着（上次没退干净的 llama-server 会这样）。"""
    import socket

    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        s.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def wait_devices(cfg, timeout=15):
    """等指定设备上线；找不到就退而用系统默认。"""
    hint_out = cfg["audio"]["output_device"]
    hint_in = cfg["audio"]["input_device"]
    t0 = time.time()
    announced = False
    while time.time() - t0 < timeout:
        out_ok = find_speaker(hint_out) is not None
        in_ok = find_mic(hint_in) is not None
        if out_ok and in_ok:
            return True
        if not announced:
            if hint_out not in ("default", ""):
                log("没找到 %s，等 %d 秒…（找不到就用系统默认）" % (hint_out, timeout))
            announced = True
        time.sleep(2)
    # 指定的设备没找到，换成系统默认
    if hint_out not in ("default", ""):
        if find_speaker("default"):
            log("改用系统默认扬声器。")
            cfg["audio"]["output_device"] = "default"
        else:
            log("警告：系统里找不到任何可用扬声器。")
    if hint_in not in ("default", ""):
        if find_mic("default"):
            log("改用系统默认麦克风。")
            cfg["audio"]["input_device"] = "default"
        else:
            log("警告：系统里找不到任何可用麦克风。")
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="不调 API，走固定台词")
    ap.add_argument("--no-serial", action="store_true", help="不用板子，控制台回车当按键")
    ap.add_argument("--devices", action="store_true", help="列出音频端点")
    args = ap.parse_args()

    if args.devices:
        print("扬声器：")
        for d in sc.all_speakers():
            print("  -", d.name)
        print("麦克风：")
        for d in sc.all_microphones():
            print("  -", d.name)
        return

    cfg = load_config()
    if cfg["remote"]["enabled"] and not cfg["remote"]["token"]:
        import secrets

        cfg["remote"]["token"] = secrets.token_urlsafe(18)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        log("首次启动，已生成远程访问令牌（写在 config.json）。")
    wait_devices(cfg)

    # 启动自检：把"为什么起不来"说清楚，别让窗口一闪而过留下一头雾水
    PORT = int(cfg.get("models", {}).get("llm_port", 18080))
    if not args.mock and not check_port_free(PORT):
        log("端口 %d 已被占用 —— 多半是上次的 llama-server 没退干净。" % PORT)
        log("处理办法：任务管理器里结束 llama-server.exe，或者重启一下电脑再试。")
        log("按任意键退出。")
        try:
            input()
        except Exception:
            pass
        return
    try:
        pipe = Pipeline(cfg, mock=args.mock)
    except Exception as e:
        log("启动失败：%s" % e)
        log("")
        log("常见原因：")
        log("  1. 模型文件不全 —— 需要以下文件（都在 pc\\models\\ 下）：")
        log("     * qwen2.5-3b-instruct-q4_k_m.gguf（约 2GB，或用 1.5B 版约 1GB）")
        log("       下载：https://huggingface.co/Qwen/Qwen2.5-3B-Instruct-GGUF")
        log("     * faster-whisper-small\\ 目录（约 300MB）")
        log("       首次启动会自动下载到这里；或手工解压到 models\\faster-whisper-small\\")
        log("  2. llama-server 起不来 —— 看 pc\\models\\llama-server.log")
        log("  3. 端口 %d 被占 —— 可能有上次没退干净的进程" % PORT)
        log("  4. soundcard 装不上 —— 先升级 pip，不行就 pip install pipwin && pipwin install soundcard")
        log("")
        log("按任意键退出。")
        try:
            input()
        except Exception:
            pass
        return
    pipe.describe()
    if not pipe.spk or not pipe.mic:
        log("音频端点不可用：扬声器=%s，麦克风=%s"
            % (pipe.spk.name if pipe.spk else "未找到", pipe.mic.name if pipe.mic else "未找到"))
        log("处理：检查耳机/音箱是否插好、系统声音设置里是否禁用、")
        log("      或运行 启动.bat --devices 看程序能看到哪些设备。")
        if not pipe.spk and not pipe.mic:
            log("按任意键退出。")
            try:
                input()
            except Exception:
                pass
            return
        log("继续启动（%s）。" % ("只有扬声器" if pipe.spk else "只有麦克风"))

    remote = None
    if pipe.llm:
        from remote import RemoteServer

        remote = RemoteServer(pipe, cfg, log)
        remote.start()

    q = queue.Queue()
    link = None
    if not args.no_serial:
        link = Link(cfg["serial"]["port"], int(cfg["serial"]["baud"]), lambda obj: q.put(("board", obj)))
        link.start()

    def led(name):
        if link:
            link.led(name)

    def on_down():
        pipe.turn += 1
        if pipe.player:
            pipe.player.stop()
        led("listening")
        if not pipe.begin_record():
            led("error")
            return
        log("● 录音中…")

    def on_up():
        pcm = pipe.end_record()
        if pcm is None:
            led("idle")
            return
        turn = pipe.turn
        led("thinking")
        log("■ 录音结束，处理中…")

        def work():
            pipe.process(pcm, turn)
            if turn == pipe.turn:
                led("idle")

        threading.Thread(target=work, daemon=True).start()

    def stdin_loop():
        while True:
            try:
                input()
            except EOFError:
                return
            q.put(("enter", None))

    threading.Thread(target=stdin_loop, daemon=True).start()

    log("就绪：按住板子 BOOT 键说话，松开等回答。回车键同样可用。Ctrl+C 退出。")
    led("idle")

    down = False
    try:
        while True:
            try:
                kind, obj = q.get(timeout=0.1)
            except queue.Empty:
                kind, obj = None, None

            if kind == "enter":
                down = not down
                on_down() if down else on_up()
            elif kind == "board":
                ev = obj.get("ev")
                if ev == "ptt":
                    if obj.get("state") == "down" and not down:
                        down = True
                        on_down()
                    elif obj.get("state") == "up" and down:
                        down = False
                        on_up()
                elif ev == "boot":
                    log("板子已启动：%s" % json.dumps(obj, ensure_ascii=False))
                elif ev == "pong":
                    log("板子在线。")

            if pipe.recorder and pipe.recorder.active():
                limit = float(cfg["audio"]["max_record_seconds"])
                if pipe.recorder.frames > pipe.rec_rate * limit:
                    log("超过 %d 秒，自动结束。" % limit)
                    down = False
                    on_up()
    except KeyboardInterrupt:
        log("退出。")
    finally:
        if pipe.music:
            pipe.music.stop()
        if pipe.player:
            pipe.player.close_stream()
        if remote:
            remote.stop()
        if link:
            link.led("off")
            link.close()
        if pipe.llm:
            pipe.llm.close()


if __name__ == "__main__":
    main()
