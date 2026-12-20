# -*- coding: utf-8 -*-
"""语音速记：把口语内容整理成一条笔记写进 notes\，支持按日期翻出来。

笔记文件：notes/YYYYMMDD_HHMMSS_标题.md
  第一行 # 标题，第二行 时间：…，空行后是整理过的正文。
"""
import os
import re
import time

HERE = os.path.dirname(os.path.abspath(__file__))
NOTES_DIR = os.path.join(HERE, "notes")

# 记笔记触发词（按长优先匹配）
NOTE_TRIGGERS = ("帮我记一下", "记一下", "记一条", "记个备忘", "做个备忘",
                 "帮我记", "记个", "速记", "写个备忘")

MAX_TITLE = 15


def wants_note(text):
    return any(w in text for w in NOTE_TRIGGERS)


def wants_query(text):
    if any(w in text for w in ("记了什么", "记了啥", "记了些", "记过啥", "记过什么")):
        return True
    if "笔记" in text and any(w in text for w in ("看", "翻", "查", "什么", "哪些", "有几")):
        return True
    return False


def extract_content(text):
    """去掉触发词，剩下的就是要记的内容。"""
    for w in NOTE_TRIGGERS:
        i = text.find(w)
        if i >= 0:
            rest = text[i + len(w):]
            if rest.strip(" ，,。啊吧呢呀"):
                return rest.strip(" ，,。啊吧呢呀")
    # 触发词在句尾（"这个你记一下"），内容在前面
    for w in NOTE_TRIGGERS:
        i = text.find(w)
        if i >= 0:
            return text[:i].strip(" ，,。啊吧呢呀")
    return ""


def _safe_name(title):
    name = re.sub(r'[<>:"/\\|?*\r\n\t]', "", title).strip(" .")
    return name[:20] or "无标题"


def save(title, body, ts=None):
    ts = ts or time.time()
    t = time.localtime(ts)
    os.makedirs(NOTES_DIR, exist_ok=True)
    base = time.strftime("%Y%m%d_%H%M%S", t) + "_" + _safe_name(title)
    path = os.path.join(NOTES_DIR, base + ".md")
    n = 1
    while os.path.exists(path):
        n += 1
        path = os.path.join(NOTES_DIR, "%s_%d.md" % (base, n))
    content = "# %s\n时间：%s\n\n%s\n" % (title, time.strftime("%Y-%m-%d %H:%M", t), body)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    return path


def organize(llm, content):
    """让本地模型提炼标题、整理正文；失败就用原文兜底。"""
    title = content[:MAX_TITLE]
    body = content
    if llm is None:
        return title, body
    try:
        sys_prompt = ("你是笔记整理器。把用户的口语内容整理成一条笔记，只输出两行："
                      "第一行是“标题：”加不超过15字的标题，第二行是“正文：”加整理后的正文，"
                      "正文保留时间、地点、人物、数字这些关键信息，语句通顺，不超过80字，"
                      "不要输出别的内容。")
        r = llm.requests.post(
            llm.base + "/v1/chat/completions",
            json={"messages": [{"role": "system", "content": sys_prompt},
                               {"role": "user", "content": content}],
                  "temperature": 0.2, "max_tokens": 128},
            timeout=120,
        )
        r.raise_for_status()
        out = r.json()["choices"][0]["message"]["content"].strip()
        t, b = "", ""
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("标题："):
                t = line[3:].strip()
            elif line.startswith("正文："):
                b = line[3:].strip()
        if not t and not b:
            m = re.search(r"标题[:：](.+)", out)
            t = m.group(1).strip() if m else ""
            m = re.search(r"正文[:：]([\s\S]+)", out)
            b = m.group(1).strip() if b == "" and m else b
        if t:
            title = t[:MAX_TITLE]
        if b:
            body = b
    except Exception:
        pass
    return title, body


def handle_create(text, llm):
    content = extract_content(text)
    if not content:
        return "要记什么？直接说，比如“记一下明天带伞”。"
    title, body = organize(llm, content)
    path = save(title, body)
    print(time.strftime("[%H:%M:%S] ") + "📝 笔记已存：%s" % path, flush=True)
    return "记好了：%s。" % title


def list_notes():
    """[(ts, path)]，新的在前。"""
    out = []
    try:
        for name in os.listdir(NOTES_DIR):
            m = re.match(r"(\d{8})_(\d{6})_", name)
            if not (m and name.endswith(".md")):
                continue
            try:
                ts = time.mktime(time.strptime(m.group(1) + m.group(2), "%Y%m%d%H%M%S"))
            except Exception:
                continue
            out.append((ts, os.path.join(NOTES_DIR, name)))
    except OSError:
        pass
    out.sort(key=lambda x: x[0], reverse=True)
    return out


def read_note(path):
    """返回 (标题, 正文)。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = f.read()
        lines = raw.splitlines()
        title = lines[0].lstrip("# ").strip() if lines else ""
        body_lines = [l for l in lines[1:] if l.strip() and not l.startswith("时间：")]
        return title, " ".join(body_lines).strip()
    except Exception:
        return "", ""


def _day_offset(text):
    if "大前天" in text:
        return 3
    if "前天" in text:
        return 2
    if "昨天" in text:
        return 1
    if "今天" in text:
        return 0
    return None


def handle_query(text):
    notes = list_notes()
    off = _day_offset(text)
    now = time.time()
    if off is not None:
        day = time.localtime(now - off * 86400)
        picked = [(ts, p) for ts, p in notes
                  if time.localtime(ts)[:3] == day[:3]]
        label = ("今天", "昨天", "前天", "大前天")[off]
    elif "这周" in text or "这几天" in text or "这一周" in text:
        picked = [(ts, p) for ts, p in notes if now - ts < 7 * 86400]
        label = "这几天"
    else:
        picked = notes[:3]
        label = "最近"

    if not picked:
        return "%s没记东西。" % label

    when = time.strftime("%m月%d日", time.localtime(picked[0][0]))
    if len(picked) == 1:
        title, body = read_note(picked[0][1])
        if body and body != title:
            return "%s记了一条：%s。%s" % (label, title, body)
        return "%s记了一条：%s。" % (label, title)

    parts = []
    for ts, p in picked[:5]:
        title, _ = read_note(p)
        if title:
            parts.append(title)
    return "%s记了%d条：%s。要听哪条的详细内容就说。" % (
        label, len(picked), "；".join(parts))
