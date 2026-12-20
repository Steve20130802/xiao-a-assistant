# -*- coding: utf-8 -*-
"""日程问答：问「明天有什么安排」「几点开会」时，直接查提醒，不交给大模型。

为什么单独做这个：
提醒数据本来就在 reminders.json 里，程序自己完全知道答案。
丢给 1.5B/3B 的小模型，它只能反问「你得先告诉我具体是哪天」——
实测怎么改提示词都治不好。这类问题不该让模型猜。
"""
import re
import time

# 问日程的说法
SCHEDULE_HINTS = ("安排", "日程", "计划", "要干嘛", "干点啥", "要干什么", "干什么",
                  "做什么", "有事", "忙不忙", "提醒", "待办", "定的事", "开会", "会")
# 明确在读提醒
ASK_REMINDERS = ("有什么提醒", "啥提醒", "提醒了什么", "哪些提醒", "有几个提醒",
                 "我的提醒", "有哪些安排", "有什么安排", "什么日程", "什么计划")
# 问时间点：「几点开会」「什么时候」
WHEN_RE = re.compile(r"(几[点些号]|什么时候|啥时候|多会儿|多久|哪天|有没有|还有没)")
# 问"有没有事"的说法
HAS_RE = re.compile(r"(有没有|有么|还有|剩下|有啥|有什么|有事|忙不忙|安排|日程|计划)")

# 日期说法
DAY_WORDS = (
    ("大后天", 3), ("后天", 2), ("明天", 1), ("明早", 1), ("明晚", 1),
    ("今天", 0), ("今早", 0), ("今晚", 0), ("现在", 0),
)


def _day_offset(text):
    """这句话问的是哪天（相对今天）；问不出来返回 None（=全部待办）。"""
    for w, off in DAY_WORDS:
        if w in text:
            return off
    return None


def wants_schedule(text):
    """这句话是不是在问日程/提醒。"""
    t = (text or "").strip()
    if not t:
        return False
    if any(w in t for w in ASK_REMINDERS):
        return True
    # 「提醒我明天三点开会」是在设提醒，不是问
    if re.search(r"(提醒我|叫我|帮我定|定个闹钟|别忘)", t):
        return False
    # 问"有没有事"：「我明天有事吗」「明天忙不忙」
    if HAS_RE.search(t) and _day_offset(t) is not None:
        return True
    # 问时间点 + 日程词：「明天几点开会」「什么时候有空」
    if WHEN_RE.search(t) and any(w in t for w in SCHEDULE_HINTS):
        return True
    # 「今天要干嘛」「明天干什么」
    if any(w in t for w in ("要干嘛", "干点啥", "要干什么", "做什么", "干什么", "安排")):
        if _day_offset(t) is not None:
            return True
    return False


def _time_hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def _day_label(ts, now):
    """把时间点说成「明天」「今天」「12月9日」。"""
    d = time.localtime(ts)
    today = time.localtime(now)
    delta = (time.mktime((d.tm_year, d.tm_mon, d.tm_mday, 0, 0, 0, 0, 0, -1))
             - time.mktime((today.tm_year, today.tm_mon, today.tm_mday, 0, 0, 0, 0, 0, -1)))
    days = int(round(delta / 86400))
    if days == 0:
        return "今天"
    if days == 1:
        return "明天"
    if days == 2:
        return "后天"
    if days == 3:
        return "大后天"
    if days == -1:
        return "昨天"
    return "%d月%d日" % (d.tm_mon, d.tm_mday)


def _task_text(task):
    """「到点了」这种没写具体事项的，说成「有个提醒」。"""
    if not task or task == "到点了":
        return "有个提醒"
    return task


def answer(text, store, now=None):
    """回答日程问题；不是日程问题返回 None。

    store：ReminderStore 实例
    """
    if not wants_schedule(text):
        return None
    now = now or time.time()

    pending = [r for r in store.items if not r.get("fired")]
    pending.sort(key=lambda r: float(r["due"]))

    off = _day_offset(text)

    # 问某个具体时间点（「几点开会」）：只答那天的
    if off is not None:
        day0 = time.localtime(now + off * 86400)[:3]
        same = [r for r in pending
                if time.localtime(float(r["due"]))[:3] == day0]
        label = {0: "今天", 1: "明天", 2: "后天", 3: "大后天"}.get(off, "那天")
        if not same:
            return "%s没有安排。" % label
        if len(same) == 1:
            r = same[0]
            return "%s%s有个%s。" % (label, _time_hm(float(r["due"])), _task_text(r["task"]))
        parts = ["%s%s" % (_time_hm(float(r["due"])), _task_text(r["task"])) for r in same]
        return "%s有%d件事：%s。" % (label, len(same), "，".join(parts))

    # 没指定哪天的问法（「有什么安排」）：报最近几条
    if not pending:
        return "没定什么事。"
    parts = []
    for r in pending[:4]:
        parts.append("%s%s%s" % (_day_label(float(r["due"]), now),
                                 _time_hm(float(r["due"])),
                                 _task_text(r["task"])))
    if len(pending) > 4:
        return "有%d件事，就近的说：%s。" % (len(pending), "，".join(parts))
    if len(parts) == 1:
        return "就一件：%s。" % parts[0]
    return "有%d件事：%s。" % (len(parts), "，".join(parts))
