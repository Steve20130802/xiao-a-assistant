# -*- coding: utf-8 -*-
"""音乐总控：把「放首歌」「下一首」「暂停」这类口语变成动作，并组织要回的话。

分词只做规则匹配，不调模型——响应要快，而且这些说法很固定。
"""
import os
import random
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# 触发词
PLAY_WORDS = ("放首歌", "放首音乐", "来首歌", "来首音乐", "放点音乐", "放音乐", "听歌",
              "播放音乐", "放一首", "来一首", "唱歌", "放个歌", "来点音乐")
STOP_WORDS = ("别放了", "不听了", "关掉音乐", "停止播放", "停了吧", "关了音乐", "静音",
              "停止音乐", "别唱了", "关掉歌", "关了歌", "别播了", "停止", "关了",
              "我不想听", "不想听了", "不用放了", "别放歌")
# 停止说法有两大家：①否定（算了/不/别…）②关闭（关闭/关掉/关/停/切…）。
# 光列几个词补不完——「关闭音乐」就是这么漏掉的，所以两类都用规则匹配。
_STOP_RE = re.compile(
    r"(?:"
    # ① 否定 + 播放动词：算了我不放了 / 不想听 / 不要放了
    r"(?:算了|不要|不用|不想|不想再|不|别|甭|没心情)\s*(?:再|想)?\s*(?:放|听|播|唱|要)"
    # ② 关闭 + 可选宾语：关闭音乐 / 关掉歌 / 停止播放 / 停掉吧
    r"|(?:关闭|关掉|关上|关|停止|停下|停掉|停|切掉|切|干掉|撤掉)\s*(?:掉|了|一下)?"
    r")\s*(?:音乐|歌|歌曲|播放|吧|啦|了|呗)?"
    # ③ 宾语在前：把音乐关掉 / 音乐关了 / 歌停一下
    r"|(?:把|将|给我)?\s*(?:音乐|歌|歌曲|播放)\s*"
    r"(?:关闭|关掉|关了|关|停掉|停下|停|停了|切掉|切了|撤掉|停止)"
)
# 「关灯/关窗户/关门」这些不是关音乐：命中这些就当没说过
_NOT_ABOUT_MUSIC = ("关灯", "关窗户", "关门", "关窗", "关空调", "关电脑", "关机", "关掉灯",
                    "关掉窗", "关掉空调", "关屏", "关屏保", "关掉屏幕")
# 单说一个「关」「停」也算（前提是当时确实在放歌，由 handle 判断）
_BARE_STOP = ("关", "停", "关闭", "停掉")
PAUSE_WORDS = ("暂停", "停一下", "先停")
RESUME_WORDS = ("继续放", "接着放", "继续播", "接着播", "继续", "接着")
NEXT_WORDS = ("下一首", "换一首", "下首", "换一个", "下一个")
PREV_WORDS = ("上一首", "前一首", "上首")
LOUDER_WORDS = ("大声", "大点声", "音量调大", "调大", "响一点")
SOFTER_WORDS = ("小声", "小点声", "音量调小", "调小", "轻一点")

CLIENT_WORDS = ("网易云客户端", "打开网易云", "用网易云放", "网易云音乐放", "客户端放")

# 语音识别经常把「放」听成同音/近音字。日志里真实出现过：
#   「放首歌」->「发首歌」  「放首歌」->「放手歌」  「放啊」->「方啊」
# 只对「放」这一个字做容错（它在"放歌"语境里几乎不会被别的词占用），
# 贪心换字会把「办法」「方法」「方便」之类误伤，所以要求后面紧跟歌/音乐/一首…。
_HOMOPHONE_FA = ("发", "方", "防", "访", "房", "芳")
_SONG_AFTER = ("首歌", "首音乐", "音乐", "一首", "个歌", "点音乐", "首", "点", "个",
               "一下", "我爱听", "我爱", "歌")


def _fix_homophones(text):
    """把「发首歌」「放手歌」「方啊」这类识别错误改回本来的说法。"""
    t = text or ""
    # 「发/方/防…」->「放」，要求后面紧跟歌/音乐/一首…，避免误伤「办法」「方法」「房子」
    for h in _HOMOPHONE_FA:
        if h in t:
            for suf in _SONG_AFTER:
                t = t.replace(h + suf, "放" + suf)
    # 「放手歌」「放手我爱听的歌」：「手/受/守」是「首」的误识别。
    # 在「放/来/听/播」后面、且随后不远处出现「歌」，就认为是「首」。
    t = re.sub(r"(?<=[放来听播])(?:手|受|守)(?=[^。！？]{0,8}歌)", "首", t)
    # 「那你倒是放啊」-> 直接说「放」的祈使句
    t = re.sub(r"(?<![办方])方啊", "放啊", t)
    return t

# 点歌动词：这些字开头、后面跟着一段"歌名"，就算音乐意图。
_PLAY_VERBS = ("放一下", "放一首", "放首", "放点", "放个", "放",
               "来一首", "来首", "来点", "来个", "来",
               "播放", "听一下", "听一首", "听首", "听点", "听")
# 「放手吧」「放手了」是让人放手，不是点歌
_NOT_SONG_WHOLE = ("放手", "放下", "放宽")
# 「放我走」「放过我」「放一下手机」这类不是点歌。
# 但「放首我爱听的歌」是点歌——所以「我」只在后面没有「歌/曲」时才算排除。
_NOT_SONG_AFTER = ("过", "着", "开", "弃", "下手机", "一边", "宽", "假", "学",
                   "工", "风", "炮", "屁", "空", "哨", "飞", "行", "任", "肆", "大")
# 纯口癖，没有实际点歌对象
_EMPTY_TARGETS = ("", "一下", "点", "个", "些", "这", "那", "个歌", "点歌", "歌", "音乐")

# 泛指"我想听的/好听的"，不是具体歌名：遇到这些就随机放，别拿去搜
_VAGUE_TARGETS = ("我爱听的", "我爱听", "我喜欢的", "我喜欢听", "我喜欢的歌", "好听的",
                  "好听的歌", "想听的", "想听", "喜欢的", "喜欢的歌", "随便", "随便放")


def _has(text, words):
    return any(w in text for w in words)


def _strip_leads(t):
    t = re.sub(r"^(?:帮我|给我|我要|我想|你|请|能不能|可以|给我来|给我放)+", "", t)
    return t.strip()


def _song_target(text):
    """从「放一下周杰伦的晴天」里取出「周杰伦的晴天」；不是点歌返回 None。"""
    t = _strip_leads((text or "").strip())
    if t.startswith(_NOT_SONG_WHOLE):
        return None
    for v in _PLAY_VERBS:   # 已按长到短排
        if t.startswith(v):
            rest = _strip_leads(t[len(v):])
            if any(rest.startswith(x) for x in _NOT_SONG_AFTER):
                return None
            # 「放我走」「放过我」不是点歌；但「放首我爱听的歌」是
            if rest.startswith("我") and "歌" not in rest and "曲" not in rest:
                return None
            bare = rest.strip(" ，,。！？?的和")
            if bare in _EMPTY_TARGETS:
                return None
            # 「放首我爱听的歌」是泛指，没有具体歌名 -> 随机放
            if any(v in bare for v in _VAGUE_TARGETS) and len(bare) <= 10:
                return None
            return rest.strip(" ，,。！？?")
    return None


def is_stop(text):
    """是不是在说"别放了／关闭音乐"（含否定和关闭两大家说法）。"""
    t = (text or "").strip()
    if not t:
        return False
    # 「暂停」只暂停不停止，先排掉
    if _has(t, PAUSE_WORDS) and not _has(t, ("停止", "关闭", "关掉", "别放", "不放")):
        return False
    # 「关灯」「关窗户」这类不是关音乐
    if _has(t, _NOT_ABOUT_MUSIC):
        return False
    if _has(t, STOP_WORDS):
        return True
    return bool(_STOP_RE.search(t))


def _is_vague(text):
    """是「放首我爱听的歌」这种泛指吗（没有具体歌名）。"""
    t = (text or "").strip()
    return any(v in t for v in _VAGUE_TARGETS) and len(t) <= 16


_URGE_RE = re.compile(r"倒?是?你?\s*(?:放|来)\s*(?:啊|呀|吧|呢|嘛|了)\s*[。！？]?$")


def _is_urging(text):
    """「那你倒是放啊」这种催促：在催但没说放什么。"""
    t = _fix_homophones((text or "").strip())
    if not t or "放" not in t:
        return False
    # 说了具体歌名/明确指令的，不算纯催促
    if _song_target(t) is not None:
        return False
    if _has(t, PLAY_WORDS + PAUSE_WORDS + RESUME_WORDS + NEXT_WORDS + STOP_WORDS):
        return False
    return bool(_URGE_RE.search(t))


def wants_music(text):
    """这句话是不是在说音乐。"""
    t = _fix_homophones((text or "").strip())
    if not t:
        return False
    if is_stop(t):
        return True
    if _has(t, PLAY_WORDS + PAUSE_WORDS + RESUME_WORDS
            + NEXT_WORDS + PREV_WORDS + LOUDER_WORDS + SOFTER_WORDS):
        return True
    # 「放首我爱听的歌」这类泛指：算音乐意图，但没有具体歌名（走随机）
    if re.match(r"^\s*(?:[放来听播])", _strip_leads(t)) and _has(t, _VAGUE_TARGETS):
        return True
    # 「那你倒是放啊」这类催促
    if _is_urging(t):
        return True
    return _song_target(t) is not None


# 当成"整词"保护起来的常见歌名词，别被后面的清理拆碎
_KEEP = ("纯音乐", "轻音乐", "背景音乐", "白噪音")
# 可以安全删掉的填充词（按长到短）
_NOISE = ("这首歌", "那首歌", "首音乐", "首曲子", "网易云音乐", "首歌", "音乐",
          "曲子", "曲儿", "一下", "一首", "首", "网易云", "网易",
          "吧", "呗", "啊", "呀", "好吗", "行吗", "的")
_EMPTY = {"", "点", "个", "些", "这", "那", "歌", "一", "下", "首"}


def extract_query(text):
    """从「放一首周杰伦的晴天」里抠出「周杰伦 晴天」。抠不出返回空串。"""
    t = (text or "").strip()
    # 1) 先保护整体词
    for i, w in enumerate(_KEEP):
        t = t.replace(w, "\x00%d\x00" % i)
    # 2) 去掉点歌动词、填充词
    t = re.sub(r"^(?:帮我|给我|我要|我想|你|请|能不能|可以)+", "", t)
    t = re.sub(r"^(?:放|来|播放|听)(?:一下|一首|首|点|个)?", "", t).strip()
    for w in _NOISE:
        t = t.replace(w, " ")
    # 3) 还原受保护的词
    t = re.sub(r"\x00(\d+)\x00", lambda m: _KEEP[int(m.group(1))], t)
    t = re.sub(r"\s+", " ", t).strip(" ，,。！?、")
    return "" if t in _EMPTY else t


def duration_text(seconds):
    seconds = int(max(0, seconds))
    m, s = divmod(seconds, 60)
    return "%d分%d秒" % (m, s) if m else "%d秒" % s


class MusicService:
    """音乐功能的对外门面。

    sink(pcm_float32_stereo)：写到音频设备。
    这个类不依赖 assistant，方便单独测。
    """

    def __init__(self, sink, log=print, sample_rate=44100, library_dir=None,
                 duck_volume=0.25):
        from music_player import LIBRARY_DIR, MusicPlayer, decode_bytes, decode_file, scan_library

        self.log = log
        self._decode_bytes = decode_bytes
        self._decode_file = decode_file
        self._scan = scan_library
        self.library_dir = library_dir or LIBRARY_DIR
        self.player = MusicPlayer(sink, sample_rate=sample_rate, duck_volume=duck_volume)
        self.netease = None
        self._local = []
        self._local_loaded = 0.0
        self._src = "local"      # 当前轮播来源 local / netease
        self._nt_query = ""

    # ---------- 本地曲库 ----------
    def library(self, refresh=False):
        if refresh or not self._local or time.time() - self._local_loaded > 60:
            self._local = self._scan(self.library_dir)
            self._local_loaded = time.time()
        return self._local

    def _load_local(self, track):
        pcm, sr = self._decode_file(track["path"], self.player.sample_rate, stereo=True)
        return {"pcm": pcm, "title": track["title"], "artist": track["artist"],
                "source": "local", "duration": len(pcm) / float(sr)}

    # ---------- 网易云 ----------
    def _netease(self):
        if self.netease is None:
            try:
                import music_netease

                self.netease = music_netease.Netease()
            except Exception as e:
                self.log("网易云不可用：%s" % e)
                return None
        return self.netease

    def _fetch_netease(self, song, url):
        import requests

        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0",
                                           "Referer": "https://music.163.com/"},
                             timeout=20)
            r.raise_for_status()
            pcm, sr = self._decode_bytes(r.content, self.player.sample_rate, stereo=True)
        except Exception as e:
            return None, "下载或解码失败：%s" % e
        return {"pcm": pcm, "title": song["name"], "artist": song["artists"],
                "source": "netease", "duration": len(pcm) / float(sr)}, ""

    # ---------- 动作 ----------
    def handle(self, text):
        """处理一句音乐相关的话，返回要念出来的回答；不是音乐话题返回 None。"""
        t = _fix_homophones((text or "").strip())
        if not wants_music(t):
            return None

        # 停止优先判断（「别放了」里也有「放」）
        if is_stop(t):
            if self.player.busy:
                self.player.stop()
                return "行，停了。"
            return "现在也没放歌。"

        if _has(t, LOUDER_WORDS):
            self.player.set_volume(min(1.0, self.player.volume + 0.25))
            return "行，大声点。" if self.player.busy else "现在没在放歌，说了也听不见。"

        if _has(t, SOFTER_WORDS):
            self.player.set_volume(max(0.1, self.player.volume - 0.25))
            return "行，小声点。" if self.player.busy else "现在没在放歌。"

        if _has(t, PAUSE_WORDS):
            if self.player.pause():
                return "行，先停这儿。"
            return "现在没在放歌。"

        if _has(t, RESUME_WORDS):
            if self.player.resume():
                return "接着放。"
            if not self.player.busy and self.player.current is None:
                return "没在放了，要重来就再说一遍放首歌。"
            return "已经在放了。"

        if _has(t, NEXT_WORDS):
            return self._next()
        if _has(t, PREV_WORDS):
            return "暂时只能往后跳，说下一首吧。"

        # 正在放歌时，用户在催（「那你倒是放啊」）：说清楚已经在放了
        if self.player.busy and _is_urging(t):
            cur = self.player.current
            return "在放着呢，%s。" % self._title(cur) if cur else "已经在放了。"

        # 明确说"用网易云客户端放"：走客户端，能放 VIP 歌
        if _has(t, CLIENT_WORDS):
            q = extract_query(t)
            return self._play_by_client(q)

        # 「放首我爱听的歌」「放点好听的」这类是泛指，没有具体歌名 -> 随机放
        if _is_vague(t):
            return self._play_random()

        # 指定歌名：优先网易云（曲库大），失败再退本地
        query = extract_query(t)
        if query:
            return self._play_named(query, prefer_netease=_has(t, ("网易云", "网易")))

        return self._play_random()

    def _play_by_client(self, query):
        """交给网易云客户端放：能放 VIP，但音乐不走耳机这条链路。"""
        try:
            import music_client
        except Exception as e:
            return "网易云客户端控制模块没加载：%s" % e
        if not music_client.find_exe():
            return "没找到网易云客户端，装好再试。"
        # 本地播放先停，免得两路声音打架
        if self.player.busy:
            self.player.stop()
        if not music_client.ensure_started():
            return "网易云客户端没起来。"
        if query:
            n = self._netease()
            song = None
            if n is not None:
                hits = n.search(query, limit=1)
                song = hits[0] if hits else None
            if song:
                ok, why = music_client.play_song(song["id"])
                if ok:
                    return "行，用网易云客户端放%s。" % song["name"]
                return "客户端没接住：%s" % why
            ok, why = music_client.play_keyword(query)
            if ok:
                return "行，在网易云客户端里搜%s。" % query
            return "客户端没接住：%s" % why
        ok, why = music_client.play_pause()
        return "行，让网易云客户端接着放。" if ok else "客户端没接住：%s" % why

    def _next(self):
        if not self.player.queue and not self.player.busy:
            return "没歌可切了，说放首歌吧。"
        nxt = self.player.play_next()
        if not nxt:
            return "没了，就这些。"
        return "好，下一首：%s。" % self._title(nxt)

    def _title(self, item):
        a = item.get("artist") or ""
        return "%s - %s" % (a, item["title"]) if a else item["title"]

    def _play_named(self, query, prefer_netease=False):
        # 1) 本地有就先放本地
        lib = self.library()
        q = query.replace(" ", "")
        hit = [x for x in lib if q and (q in x["title"].replace(" ", "")
                                        or q in x["artist"].replace(" ", ""))]
        if hit and not prefer_netease:
            item = self._load_local(random.choice(hit))
            self.player.play(item)
            return "行，放%s。" % self._title(item)

        # 2) 网易云搜
        n = self._netease()
        if n is not None:
            song, url, why = n.pick_playable(query)
            if song and url:
                item, err = self._fetch_netease(song, url)
                if item:
                    self.player.play(item)
                    return "行，放网易云上的%s。" % self._title(item)
                if err:
                    self.log("网易云播放失败：%s" % err)
            else:
                self.log("网易云没拿到《%s》：%s" % (query, why))
                if not hit:
                    return "网易云上这首歌%s，换一首试试？" % (why or "放不了")

        if hit:
            item = self._load_local(random.choice(hit))
            self.player.play(item)
            return "行，放本地的%s。" % self._title(item)
        return "没找到「%s」这首歌。" % query

    def _play_lazy_local(self, picks):
        """按需解码：队列里只存"待解码的曲目信息"，播到哪首才解哪首。

        立体声后一首 5 分钟的歌就是 55MB，一次预解码 20 首会吃掉 1GB 以上，
        所以不能像以前那样全解好再排进队列。
        """
        import threading

        pool = list(picks)
        self._lazy_pool = pool

        def fetch_next():
            """从池子里取下一首并解码；解不出来的跳过。"""
            while pool:
                track = pool.pop(0)
                try:
                    return self._load_local(track)
                except Exception as e:
                    self.log("跳过一首解码失败的：%s（%s）" % (
                        track.get("title", "?"), e))
            return None

        first = fetch_next()
        if first is None:
            return None

        def on_end():
            # 注意：这里跑在播放线程里，解码会阻塞它。
            # 解码好的下一首通过 player.play 接上，代价是一次短暂的停顿，
            # 换来的是内存只驻留一首歌。
            nxt = fetch_next()
            if nxt is None:
                return
            self.player.play(nxt)
            self.log("🎵 下一首：%s - %s" % (nxt["title"], nxt.get("artist") or ""))

        self.player.set_queue([], on_end=on_end)
        return self.player.play(first)

    def _play_random(self):
        lib = self.library()
        if lib:
            picks = random.sample(lib, min(20, len(lib)))
            item = self._play_lazy_local(picks)
            if item is not None:
                return "行，放%s，一共%d首。" % (self._title(item), len(picks))

        n = self._netease()
        if n is not None:
            song, url, why = n.pick_playable("纯音乐 钢琴")
            if song and url:
                item, err = self._fetch_netease(song, url)
                if item:
                    self.player.play(item)
                    return "本地没歌，先放网易云的%s。" % self._title(item)
        return "本地曲库是空的，说「放一下某某的歌」我从网易云找找。"

    # ---------- 给 assistant 用 ----------
    def duck(self, on=True):
        self.player.duck(on)

    def stop(self):
        try:
            self.player.stop()
        except Exception:
            pass
