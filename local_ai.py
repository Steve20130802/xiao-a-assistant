# -*- coding: utf-8 -*-
"""全本地、免注册、免实名的三件套：Whisper 识别 / Qwen 对话 / SAPI 合成。"""
import os
import tempfile
import threading
import time
import wave

import numpy as np


def resample_i16(pcm, src_rate, dst_rate):
    if src_rate == dst_rate or len(pcm) == 0:
        return pcm
    n = int(len(pcm) * dst_rate / src_rate)
    x = np.linspace(0, len(pcm) - 1, n)
    return np.interp(x, np.arange(len(pcm)), pcm).astype(np.int16)


class Asr:
    def __init__(self, model_dir, language="zh", compute_type="int8", cpu_threads=8):
        from faster_whisper import WhisperModel

        self.language = language
        self.model = WhisperModel(
            model_dir, device="cpu", compute_type=compute_type, cpu_threads=cpu_threads
        )

    def transcribe(self, pcm_i16, rate):
        if pcm_i16 is None or len(pcm_i16) == 0:
            return ""
        audio = resample_i16(pcm_i16, rate, 16000).astype(np.float32) / 32768.0
        segments, _ = self.model.transcribe(
            audio,
            language=self.language,
            beam_size=1,
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 300},
            condition_on_previous_text=False,
            initial_prompt="以下是普通话的句子，请用简体中文输出。",
            without_timestamps=True,
        )
        return "".join(s.text for s in segments).strip()


class Llm:
    """用 llama.cpp 的 llama-server 跑本地模型，HTTP 调用，常驻内存。"""

    def __init__(self, model_path, n_threads=10, n_ctx=2048, server_dir=None, port=18080,
                 memory=None, recent_messages=12, recall_items=3, max_tokens=96,
                 web_enabled=True, name="小A"):
        import subprocess

        import requests

        self.port = port
        self.proc = None
        self.memory = memory
        self.recall_items = recall_items
        self.max_tokens = int(max_tokens)
        self.web_enabled = bool(web_enabled)
        self.name = name
        self.lock = threading.Lock()
        self.history = memory.recent_messages(recent_messages) if memory else []
        base = "http://127.0.0.1:%d" % port

        def healthy():
            try:
                return requests.get(base + "/health", timeout=1).status_code == 200
            except Exception:
                return False

        if not healthy():
            exe = os.path.join(server_dir or "", "llama-server.exe")
            if not os.path.exists(exe):
                raise RuntimeError("找不到 llama-server.exe：%s" % exe)
            log_path = os.path.join(os.path.dirname(model_path), "llama-server.log")
            logf = open(log_path, "wb")
            self.proc = subprocess.Popen(
                [exe, "-m", model_path, "-c", str(n_ctx), "-t", str(n_threads),
                 "-tb", str(n_threads),
                 "--host", "127.0.0.1", "--port", str(port), "-ngl", "0"],
                cwd=server_dir, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for _ in range(240):
                if healthy():
                    break
                if self.proc.poll() is not None:
                    raise RuntimeError("llama-server 启动失败，看日志：%s" % log_path)
                time.sleep(0.5)
            else:
                raise RuntimeError("llama-server 启动超时，看日志：%s" % log_path)

        self.base = base
        self.requests = requests

    def close(self):
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass

    def chat(self, text, system_prompt, max_turns=6):
        with self.lock:
            return self._chat(text, system_prompt, max_turns)

    def _chat(self, text, system_prompt, max_turns):
        keep = max(1, int(max_turns)) * 2
        system = system_prompt
        system += "\n\n[你的名字] " + self.name
        system += "\n\n[当前时间] " + time.strftime("%Y-%m-%d %H:%M")
        if self.memory:
            block = self.memory.recall(text, exclude_last=len(self.history), k=self.recall_items)
            if block:
                topics = []
                for line in block.splitlines():
                    if "用户：" in line:
                        t = line.split("用户：", 1)[1].strip()
                        if t and t not in topics:
                            topics.append(t)
                system += ("\n\n[长期记忆：以下是用户以前说过的真实内容。用户问以前聊过什么时，"
                           "就用自己的话概括其中一两条具体话题，不要说不知道；"
                           "只在相关时自然引用，别编造]\n" + block)
                if topics:
                    system += "\n[记忆要点] 以前聊过：" + "；".join(topics[:4]) + "。"
            else:
                system += ("\n\n[长期记忆] 这次没有检索到相关回忆。"
                           "如果用户问以前的事，就直接说不记得，不要编。")
        if self.web_enabled:
            try:
                from web import highlight, needs_web, lookup

                if needs_web(text):
                    t_web = time.time()
                    block, sources = lookup(text)
                    if block:
                        system += ("\n\n[联网资料：检索于 %s，来自公开网页，可能不完整]\n%s\n"
                                   "[用法] 从资料里挑一条具体的事件或产品说，带上主体名称，"
                                   "用一两句话回答；不要念网址，也不要泛泛说去关注平台；"
                                   "资料没提到就说没查到最新信息，别编具体数字。"
                                   % (time.strftime("%Y-%m-%d %H:%M"), block))
                        if any(w in text for w in ("新闻", "热点", "热搜", "头条", "大事")):
                            hl = highlight(block)
                            if hl:
                                reply = hl if hl.endswith(("。", "！", "？")) else hl + "。"
                                self.history.append({"role": "user", "content": text})
                                self.history.append({"role": "assistant", "content": reply})
                                self.history = self.history[-keep:]
                                if self.memory:
                                    self.memory.add("user", text)
                                    self.memory.add("assistant", reply)
                                print(time.strftime("[%H:%M:%S] ") + "联网检索 %.2fs（新闻快答）"
                                      % (time.time() - t_web), flush=True)
                                return reply
                    else:
                        system += ("\n\n[联网] 这次没查到有效资料。"
                                   "时效性问题就直接说没查到最新信息，不要编。")
                    print(time.strftime("[%H:%M:%S] ") + "联网检索 %.2fs，%d 个来源"
                          % (time.time() - t_web, len(sources)), flush=True)
            except Exception as e:
                system += "\n\n[联网] 这次联网失败，时效性问题就说没查到，不要编。"
        system += ("\n\n[最后提醒] 别用“是个不错的选择”“很高兴为您服务”这类客套话，"
                   "给建议先说要付的代价。联网资料里如果有具体事件或产品，直接说出来，"
                   "不要说“去关注相关平台”。")
        msgs = [{"role": "system", "content": system}] + self.history[-keep:] + [
            {"role": "user", "content": text}
        ]
        r = self.requests.post(
            self.base + "/v1/chat/completions",
            json={"messages": msgs, "temperature": 0.6, "top_p": 0.9,
                  "max_tokens": self.max_tokens},
            timeout=180,
        )
        r.raise_for_status()
        reply = r.json()["choices"][0]["message"]["content"].strip()
        self.history.append({"role": "user", "content": text})
        self.history.append({"role": "assistant", "content": reply})
        self.history = self.history[-keep:]
        if self.memory:
            self.memory.add("user", text)
            self.memory.add("assistant", reply)
        return reply


class Tts:
    """Windows 自带 SAPI（Huihui 中文音色），离线、免安装、免注册。

    soundcard 会把主线程 COM 初始化成 MTA，而 SAPI 需要 STA，
    所以这里把引擎固定在一个独立线程里，通过队列串行调用。
    """

    def __init__(self, voice_hint="Huihui", rate=170, volume=1.0):
        import queue
        import threading

        self.voice_hint = voice_hint
        self.rate = rate
        self.volume = volume
        self._req = queue.Queue()
        self._ready = threading.Event()
        self._err = None
        threading.Thread(target=self._run, daemon=True).start()
        self._ready.wait(15)
        if self._err:
            raise RuntimeError("语音合成初始化失败：%s" % self._err)

    def _init_engine(self):
        import comtypes.client

        voice = comtypes.client.CreateObject("SAPI.SpVoice")
        voices = voice.GetVoices()
        picked = None
        # 1. 先找用户指定的音色（子串匹配，大小写不敏感）
        for i in range(voices.Count):
            if self.voice_hint.lower() in voices.Item(i).GetDescription().lower():
                picked = voices.Item(i)
                break
        # 2. 找不到指定音色，退而求第一个中文音色（Name 里含 ZH 或 Description 含 中文/Chinese）
        if picked is None:
            for i in range(voices.Count):
                desc = voices.Item(i).GetDescription() or ""
                name = voices.Item(i).GetAttribute("Name") or ""
                lang = voices.Item(i).GetAttribute("Language") or ""
                if ("chinese" in desc.lower()) or ("中文" in desc) or \
                   ("zh" in lang.lower()) or ("zh-" in lang.lower()) or ("zh_cn" in lang.lower()):
                    picked = voices.Item(i)
                    break
        # 3. 再不行就用 SAPI 默认音色
        if picked is None:
            picked = voice.Voice
        if picked is not None:
            voice.Voice = picked
            actual = picked.GetDescription() or picked.GetAttribute("Name") or "(default)"
            if self.voice_hint.lower() not in actual.lower():
                print("[tts] 没找到 '%s'，改用 '%s'" % (self.voice_hint, actual), flush=True)
        # SAPI 语速是 -10..10，把 170 词/分映射成 -1
        sapi_rate = max(-10, min(10, round((float(self.rate) - 200) / 25)))
        voice.Rate = sapi_rate
        voice.Volume = max(0, min(100, int(float(self.volume) * 100)))
        return voice

    def _run(self):
        try:
            import comtypes

            try:
                comtypes.CoInitialize()
            except Exception:
                pass
            voice = self._init_engine()
        except Exception as e:
            self._err = e
            self._ready.set()
            return
        self._ready.set()
        while True:
            item = self._req.get()
            if item is None:
                return
            text, path, done, box = item
            try:
                import comtypes.client

                stream = comtypes.client.CreateObject("SAPI.SpFileStream")
                stream.Open(path, 3, False)  # 3 = SSFMCreateForWrite
                voice.AudioOutputStream = stream
                voice.Speak(text)
                stream.Close()
                box["ok"] = True
            except Exception as e:
                box["err"] = e
                try:
                    voice = self._init_engine()
                except Exception:
                    pass
            finally:
                done.set()

    def synth(self, text):
        """返回 (int16 单声道 PCM, 采样率)。"""
        import threading

        path = os.path.join(
            tempfile.gettempdir(),
            "tts_local_%d_%d.wav" % (os.getpid(), int(time.time() * 1000)),
        )
        done, box = threading.Event(), {}
        self._req.put((text, path, done, box))
        if not done.wait(60):
            raise RuntimeError("语音合成超时")
        if "err" in box:
            raise box["err"]
        with wave.open(path, "rb") as w:
            ch, sw, sr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
            raw = w.readframes(n)
        try:
            os.remove(path)
        except OSError:
            pass

        if sw == 2:
            data = np.frombuffer(raw, dtype=np.int16)
        elif sw == 1:
            data = (np.frombuffer(raw, dtype=np.uint8).astype(np.int16) - 128) << 8
        else:
            raise RuntimeError("不支持的 TTS 采样位宽：%d" % sw)
        if ch == 2:
            data = data.reshape(-1, 2).mean(axis=1).astype(np.int16)
        return data, sr
