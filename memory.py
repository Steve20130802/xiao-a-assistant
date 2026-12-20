# -*- coding: utf-8 -*-
"""本地长期记忆：把每轮对话追加到 JSONL，启动时载入，按关键词+字词重合回忆。"""
import json
import os
import re
import time

STOP = set(
    "的 了 是 我 你 他 她 它 们 在 有 和 就 都 也 吗 呢 吧 啊 呀 这 那 什么 怎么 一个 一下 可以 还是 但是 因为 所以 今天 现在 觉得 知道".split()
)

# 用户明显在问“以前/记忆”的问法：召回不到具体内容时，补最近几条记忆兜底
MEMORY_INTENT = ("记得", "之前", "上次", "以前", "刚才", "聊过", "说过", "回忆",
                 "叫什么", "名字", "记不记得", "还记得")

_WORD_RE = re.compile(r"[\u4e00-\u9fffA-Za-z0-9]+")


def tokenize(text):
    try:
        import jieba

        words = jieba.lcut(text)
    except Exception:
        words = [text[i:i + 2] for i in range(max(0, len(text) - 1))]
    return [w for w in words if len(w) >= 2 and w not in STOP]


def bigrams(text):
    """中文字二元组，补足 jieba 分词对短问句的漏召回。"""
    grams = set()
    for chunk in _WORD_RE.findall(text or ""):
        chunk = chunk.lower()
        if len(chunk) == 1:
            continue
        for i in range(len(chunk) - 1):
            grams.add(chunk[i:i + 2])
    return grams



class MemoryStore:
    def __init__(self, path):
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.items = []
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except Exception:
                        continue
                    if rec.get("text"):
                        self.items.append(rec)

    @property
    def count(self):
        return len(self.items)

    def add(self, role, text):
        text = (text or "").strip()
        if not text:
            return
        rec = {"ts": time.time(), "role": role, "text": text}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.items.append(rec)

    def recent_messages(self, n):
        return [{"role": r["role"], "content": r["text"]} for r in self.items[-max(0, n):]]

    def recall(self, query, exclude_last=0, k=3):
        """关键词 + 二元组重合召回；问“记不记得”时补最近记忆兜底。

        命中用户提问时，把紧跟的助手回答一起带上，避免只拿到半句话。
        """
        pool = self.items[:-exclude_last] if exclude_last > 0 else self.items
        if not pool or not (query or "").strip():
            return ""

        q_words = set(tokenize(query))
        q_grams = bigrams(query)
        pool_grams = [bigrams(r["text"]) for r in pool]
        df = {}
        for grams in pool_grams:
            for g in grams:
                df[g] = df.get(g, 0) + 1
        scored = []
        for idx, rec in enumerate(pool):
            text = rec["text"]
            if len(text) < 4:
                continue
            # 稀有二元组权重更高：“什么/可以”这类高频词不该抢走召回位
            gram_score = sum(1.0 / df[g] for g in (q_grams & pool_grams[idx]))
            score = 2 * len(q_words & set(tokenize(text))) + gram_score
            if score > 0:
                scored.append((score, idx))

        picked = set()
        if scored:
            scored.sort(key=lambda x: (-x[0], -x[1]))
            picked = {idx for _, idx in scored[:k]}

        if any(w in query for w in MEMORY_INTENT) and not picked:
            for i in range(max(0, len(pool) - 2 * k), len(pool)):
                picked.add(i)

        if not picked:
            return ""

        expanded = set(picked)
        for i in list(picked):
            if (i + 1 < len(pool) and pool[i]["role"] == "user"
                    and pool[i + 1]["role"] == "assistant"):
                expanded.add(i + 1)

        lines = []
        for i in sorted(expanded)[-(2 * k + 2):]:
            rec = pool[i]
            who = "用户" if rec["role"] == "user" else "助手"
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(rec.get("ts", 0)))
            lines.append("- %s %s：%s" % (stamp, who, rec["text"]))
        return "\n".join(lines)

    def digest(self, n=6):
        """最近 n 条记忆，给“还记得我们聊过什么吗”这类问题兜底。"""
        lines = []
        for rec in self.items[-max(1, n):]:
            who = "用户" if rec["role"] == "user" else "助手"
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(rec.get("ts", 0)))
            lines.append("- %s %s：%s" % (stamp, who, rec["text"]))
        return "\n".join(lines)
