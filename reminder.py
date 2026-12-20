# -*- coding: utf-8 -*-
"""口语时间解析 + 提醒存储 + Windows 计划任务（程序关着也能响）。"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
STORE = os.path.join(HERE, "memory", "reminders.json")

CN = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
      "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}


def cn2int(s):
    if not s:
        return None
    if s.isdigit():
        return int(s)
    if s == "十":
        return 10
    if "十" in s:
        a, b = s.split("十", 1)
        tens = CN.get(a, 1) if a else 1
        ones = CN.get(b, 0) if b else 0
        return tens * 10 + ones
    return CN.get(s[0]) if len(s) == 1 else None


NUM = r"(\d{1,3}|[零〇一二两三四五六七八九十]{1,3})"
CNNUM = "[零〇一二两三四五六七八九十]"
REL_RE = re.compile(r"(?:再)?过?%s\s*分钟(?:后|以后|之后)?" % NUM)
SEC_RE = re.compile(r"%s\s*秒(?:后|以后|之后)" % NUM)
HALF_RE = re.compile(r"(?:再)?过?半\s*个?\s*小时(?:后|以后|之后)?")
HOUR_RE = re.compile(r"半\s*个?\s*小时(?:后|以后|之后)")

# 日期/时段修饰词：按长度降序，保证「明天晚上」先于「明天」「晚上」命中
PERIODS = (
    "明天晚上", "明天下午", "明天中午", "明天上午", "明天早上", "明天凌晨",
    "今天晚上", "今天下午", "今天中午", "今天上午", "今天早上", "今天凌晨",
    "后天晚上", "后天下午", "后天早上",
    "明天", "今天", "后天", "今早", "明早", "明晚", "今晚", "今晨", "明晨",
    "早上", "早晨", "凌晨", "上午", "中午", "下午", "傍晚", "晚上", "夜里", "夜间",
)
_PERIOD_ALT = "|".join(PERIODS)

# 「差十分九点」＝8:50，说法在前、钟点在后，整个当时间短语吃掉
DIFF_RE = re.compile(r"差\s*(?P<d>%s{1,3}|\d{1,2})\s*分\s*(?P<period>%s)?\s*"
                     r"(?P<hour>\d{1,2}|%s{1,3})\s*[点時时:：]\s*钟?"
                     % (CNNUM, _PERIOD_ALT, CNNUM))

# 分钟段：整 / 半 / 一刻(15) / 三刻(45) / 数字。
# 数字段放最后，避免把「一刻」里的「一」当成 1 分。
_MINUTE_ALT = r"(?P<minu>三刻|一刻|半|整|零|\d{1,2}|%s{1,3})"

TIME_RE = re.compile(
    r"(?P<period>%s)?\s*"
    r"(?P<hour>\d{1,2}|%s{1,3})\s*[点時时:：]\s*钟?\s*"
    r"%s?\s*分?\s*钟?\s*(?:的?时候|的?时候提醒|那会儿)?"
    % (_PERIOD_ALT, CNNUM, _MINUTE_ALT)
)

FILLERS = (
    "提醒我一下", "提醒我", "提醒一下", "提醒", "叫我一下", "叫我", "记得",
    "别忘了", "别忘记", "帮我定个闹钟", "定个闹钟", "设个闹钟", "闹钟",
    "帮我", "到时候", "然后", "帮我定", "定个", "设置", "设个",
)

# 时间残词清理：说法里被正则漏掉的尾巴，别混进「要做的事」
JUNK_RE = re.compile(
    r"(?:的?时候|点钟|钟整|整点|的时候提醒|的时候提醒我|那会儿|"
    r"提醒我一下|提醒一下|提醒我|提醒|叫我一下|叫我|"
    r"帮我定|帮我定个|定下|定个闹钟|设个闹钟|闹钟|"
    r"我的意思是|我是说|我不是这个意思|说错了|"
    r"^[的了啊吧呢呀哈嘛嗯]+)"
)

# 纠正上一条提醒的口语标记：出现这些 + 能解析出时间 = 改刚才那条，不算新问题
CORRECT_MARKERS = ("我的意思是", "我是说", "改成", "改到", "纠正", "不对", "不是明天",
                   "刚才那条", "上一条", "算了", "改为")

# 用户明确在「说一个提醒」的说法：这些词出现就直接进提醒分支，不交给联网检索
REMIND_HINTS = ("提醒", "叫我", "闹钟", "别忘了", "别忘记", "改到", "改成", "我的意思是", "我是说")



def parse(text, now=None, carry_period=""):
    """返回 (due_datetime, 任务文本, 是否顺延到明天) 或 (None, None, False)。

    carry_period：纠正上一条提醒时沿用它的时段词（上一条是「下午三点」，
                这一句说「四点」就按 16:00 算）。
    """
    now = now or time.time()
    raw = (text or "").strip()
    original = raw
    if not raw:
        return None, None, False

    m = SEC_RE.search(raw)
    if m:
        n = cn2int(m.group(1)) or 0
        if n > 0:
            return time.localtime(now + n), _task(raw, m, ""), False
    m = REL_RE.search(raw)
    if m:
        n = cn2int(m.group(1)) or 0
        if n > 0:
            return time.localtime(now + n * 60), _task(raw, m, ""), False
    m = HALF_RE.search(raw) or HOUR_RE.search(raw)
    if m:
        return time.localtime(now + 1800), _task(raw, m, ""), False

    # 纠正场景（「我的意思是四点」）：这句话里没写日期/时段，就沿用上一条的，
    # 否则「四点」会被当成凌晨 4 点、还被算成今天。时段直接在钟点上折算，
    # 不要拼进原话（拼进去会隔着「我的意思是」匹配不上）。
    def _with_carry(hour, period):
        if period or not carry_period:
            return _apply_period(hour, period)
        return _apply_period(hour, carry_period)

    def _carry_period(period):
        """这一句没写时段/日期时，补上一条的；写了就用自己的。"""
        return period or (carry_period if carry_period else "")

    m = DIFF_RE.search(raw)
    if m:
        d = cn2int(m.group("d"))
        hh = cn2int(m.group("hour"))
        if d and hh is not None:
            per = _carry_period(m.group("period") or "")
            hh = _with_carry(hh, m.group("period") or "")
            minute = (60 - d) % 60
            hh = (hh - 1) % 24 if d else hh
            return _finish(original, m, per, hh, minute, now)

    m = TIME_RE.search(raw)
    if not m:
        return None, None, False
    period = m.group("period") or ""
    hh = cn2int(m.group("hour"))
    mm = m.group("minu")
    if hh is None:
        return None, None, False
    minute = _minute(mm)
    if hh > 23 or minute is None or minute > 59:
        return None, None, False
    hour = _with_carry(hh, period)
    return _finish(original, m, _carry_period(period), hour, minute, now)


def _apply_period(hour, period):
    """把「下午/晚上/凌晨」等时段词折算成 24 小时制的钟点。"""
    if any(w in period for w in ("下午", "傍晚", "晚上", "晚", "夜")):
        if hour < 12:
            hour += 12
    elif "中午" in period:
        if hour < 11:
            hour += 12
    elif "凌晨" in period:
        if hour == 12:
            hour = 0
    elif "早" in period or "晨" in period:
        if hour == 12:
            hour = 0
    return hour


def _finish(text, match, period, hour, minute, now):
    """算出具体日期 + 是否顺延，返回 parse() 的三元组。"""
    explicit_tomorrow = period.startswith("明天") or period.startswith("明早") \
        or period.startswith("明晚") or period.startswith("明晨")
    explicit_today = period.startswith("今")
    days = 0
    if period.startswith("后天"):
        days = 2
    elif explicit_tomorrow:
        days = 1

    day = time.localtime(now)
    y, mo, d = day.tm_year, day.tm_mon, day.tm_mday
    if days:
        y, mo, d = time.localtime(now + days * 86400)[:3]

    target = time.mktime((y, mo, d, hour, minute, 0, 0, 0, -1))
    rolled = False
    if not days and target <= now:
        # 说了「今晚/今天」的保持当天（roll 后仍是过去，上层据此问一句），
        # 没说日期的（如「八点钟提醒我」）按常理顺延到明天。
        if not explicit_today:
            target += 86400
            rolled = True
    return time.localtime(target), _task(text, match, period), rolled


def is_past(due, now=None):
    """解析出来的时刻是不是已经过去了（「今晚八点」在 23:55 说就是）。"""
    return time.mktime(due) <= (now or time.time())


def _minute(mm):
    """分钟段 → 0..59；解析不了返回 None。"""
    if mm in (None, "", "整", "零", "钟"):
        return 0
    if mm == "半":
        return 30
    if mm == "一刻":
        return 15
    if mm == "三刻":
        return 45
    mm = mm.replace(" ", "")
    if mm.startswith("差"):
        n = cn2int(mm[1:].replace("分", ""))
        return None if n is None else (60 - n) % 60
    return cn2int(mm.replace("分", ""))


def _task(raw, match, period):
    rest = (raw[:match.start()] + " " + raw[match.end():]).strip()
    rest = re.sub(r"[，,。！!？?、\s]+", " ", rest).strip()
    for w in FILLERS:
        rest = rest.replace(w, " ")
    for w in sorted(set(PERIODS) | {"今天", "明天", "后天", "明早", "明晚"},
                    key=len, reverse=True):
        rest = rest.replace(w, " ")
    rest = JUNK_RE.sub("", rest)
    rest = re.sub(r"\s+", " ", rest).strip(" 的")
    return rest or "到点了"


def fmt(due):
    t = time.localtime(due)
    hm = time.strftime("%H:%M", t)
    today = time.strftime("%Y-%m-%d", time.localtime())
    return hm if time.strftime("%Y-%m-%d", t) == today else "%s %s" % ("明天" if _is_tomorrow(t) else time.strftime("%m-%d", t), hm)


def _is_tomorrow(t):
    return time.strftime("%Y-%m-%d", t) == time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))


_ID_SEQ = 0


def _new_id(store=None):
    """提醒 id：8 位数字，全局唯一。

    老实现直接取毫秒时间戳的后 8 位，同一毫秒连建两条会撞车，
    撞车那条第 2 条在 speak_once.py 里被 next() 跳过，永远不响。
    这里用「时间戳后 4 位 + 自增计数」并在已有记录里查重。
    """
    global _ID_SEQ
    used = {str(r.get("id")) for r in (store.items if store else [])}
    stamp = int(time.time() * 10) % 10000  # 100ms 精度，给自增留位置
    for _ in range(10000):
        _ID_SEQ = (_ID_SEQ + 1) % 10000
        rid = "%04d%04d" % (stamp, _ID_SEQ)
        if rid not in used:
            return rid
    return "%08d" % (int(time.time() * 1000) % 100000000)


class ReminderStore:
    def __init__(self, path=STORE):
        self.path = path
        self.items = []
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.items = json.load(f)
        except Exception:
            self.items = []
        self._fix_duplicate_ids()

    def _fix_duplicate_ids(self):
        """历史数据里同一毫秒建的两条会有相同 id，撞车的那条永远不响，这里就地拆开。"""
        if self._renumber_duplicates():
            try:
                self._save()
            except Exception:
                pass

    def _renumber_duplicates(self):
        seen, changed = set(), False
        for rec in self.items:
            rid = str(rec.get("id") or "")
            if rid and rid not in seen:
                seen.add(rid)
                if rec.get("task_name") != "XiaoA_Reminder_" + rid:
                    rec["task_name"] = "XiaoA_Reminder_" + rid
                    changed = True
                continue
            while True:
                rid = _new_id()
                if rid not in seen:
                    break
            seen.add(rid)
            rec["id"] = rid
            rec["task_name"] = "XiaoA_Reminder_" + rid
            changed = True
        return changed

    def _save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._renumber_duplicates()  # 兜底：任何写盘前都保证 id 唯一
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.items, f, ensure_ascii=False, indent=2)

    def add(self, due, task):
        rec = {"id": _new_id(self), "due": due,
               "task": task, "created": time.time(), "fired": False,
               "task_name": ""}
        rec["task_name"] = "XiaoA_Reminder_" + rec["id"]
        self.items.append(rec)
        self.items = self.items[-30:]
        self._save()
        return rec

    def mark_fired(self, rec):
        rec["fired"] = True
        self._save()

    def due_now(self, ts=None):
        ts = ts or time.time()
        return [r for r in self.items if not r.get("fired") and float(r["due"]) <= ts]

    def latest_active(self):
        for r in reversed(self.items):
            if not r.get("fired"):
                return r
        return None


def create_scheduled_task(rec):
    """建一次性 Windows 计划任务；失败返回错误文本。"""
    pythonw = os.path.join(HERE, ".venv", "Scripts", "pythonw.exe")
    if not os.path.exists(pythonw):
        pythonw = sys.executable
    script = os.path.join(HERE, "speak_once.py")
    t = time.localtime(float(rec["due"]))
    args = [
        "schtasks", "/Create", "/F", "/TN", rec["task_name"],
        "/SC", "ONCE", "/SD", time.strftime("%Y/%m/%d", t),
        "/ST", time.strftime("%H:%M", t),
        "/TR", '"%s" "%s" %s' % (pythonw, script, rec["id"]),
    ]
    try:
        p = subprocess.run(args, capture_output=True, timeout=20)
        if p.returncode == 0:
            return ""
        msg = (p.stderr or p.stdout or b"").decode("gbk", "ignore").strip()
        return msg or ("schtasks 退出码 %d" % p.returncode)
    except Exception as e:
        return str(e)


def delete_scheduled_task(rec):
    try:
        subprocess.run(["schtasks", "/Delete", "/F", "/TN", rec["task_name"]],
                       capture_output=True, timeout=10)
    except Exception:
        pass
