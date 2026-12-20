# -*- coding: utf-8 -*-
"""免 key 的联网检索：Bing / 百度搜索 + 抓正文，结果交给本地模型组织回答。"""
import re
import time
from urllib.parse import urlparse

import requests

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6"}

# 会触发联网的词
WEB_HINTS = (
    "搜索", "搜一下", "搜搜", "查一下", "查查", "上网", "网上", "百度", "谷歌",
    "最新", "今天", "今天", "现在", "最近", "新闻", "天气", "气温", "股价", "汇率",
    "价格", "多少钱", "几点", "日期", "今年", "实时", "比分", "发布会", "版本",
    "更新", "发布了", "新闻", "头条", "热搜", "介绍下", "是谁",
)
# 明显的私人/记忆类问题，不联网
NO_WEB = ("记得", "还记得", "你叫", "我叫", "你的名字", "上次", "之前", "记忆", "聊过")

# 提醒/改正类口语：说这些的时候是在改日程，不是要查资料，一律不联网
REMIND_NO_WEB = ("提醒", "叫我", "闹钟", "别忘了", "别忘记", "我的意思是", "我是说",
                 "改成", "改到", "纠正", "定在", "定到", "到时候")


def needs_web(text):
    t = (text or "").strip()
    if not t:
        return False
    if t.lower().startswith("/web"):
        return True
    if re.search(r"(几点|几号|星期几|周几|日期)", t):
        return False  # 系统提示里已有当前时间，不用联网
    if any(w in t for w in NO_WEB):
        return False
    if any(w in t for w in REMIND_NO_WEB):
        return False  # 纠正提醒时说「今天晚上」不该被当成时效性问题去搜网页
    return any(w in t for w in WEB_HINTS)


def _refine(query):
    """去掉口语填充词，留下检索实体；时效性问题补上当前年月。"""
    q = re.sub(r"^/web\s*", "", (query or "").strip())
    for w in ("请问", "帮我", "帮忙", "查一下", "查查", "搜一下", "搜搜", "搜索",
              "怎么样", "怎么", "有什么", "有哪些", "都有啥",
              "一下", "多少", "吗", "呢", "啊", "呀"):
        q = q.replace(w, " ")
    time_sensitive = any(w in (query or "") for w in
                         ("新闻", "最新", "今天", "最近", "价格", "发布", "天气"))
    if time_sensitive:
        q = q.replace("最近", " ").replace("最新", " ")
    q = re.sub(r"\s+", " ", q).strip()
    if time_sensitive:
        q += " " + time.strftime("%Y年%m月")
    return q.strip() or query



def _clean(text):
    return re.sub(r"\s+", " ", (text or "")).strip()


def _host(url):
    try:
        return urlparse(url).netloc.replace("www.", "")
    except Exception:
        return ""


def _parse_bing(html, limit):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    out = []
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a") or li.select_one("a[href]")
        if not a:
            continue
        href = a.get("href", "")
        if not href.startswith("http"):
            continue
        node = li.select_one("p") or li.select_one(".b_caption")
        snippet = _clean(node.get_text(" ")) if node else ""
        out.append({"title": _clean(a.get_text(" ")), "url": href, "snippet": snippet})
        if len(out) >= limit:
            break
    return out


def _parse_baidu(html, limit):
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    out = []
    for div in soup.select("div.result, div.c-container"):
        a = div.select_one("h3 a") or div.select_one("a[href]")
        if not a:
            continue
        href = a.get("href", "")
        if not href.startswith("http"):
            continue
        node = div.select_one(".c-abstract, .content-right_8Zs40, .c-span-last")
        snippet = _clean(node.get_text(" ")) if node else ""
        out.append({"title": _clean(a.get_text(" ")), "url": href, "snippet": snippet})
        if len(out) >= limit:
            break
    return out


def search(query, limit=3):
    q = _refine(query)
    if not q:
        return []
    tries = (
        ("https://cn.bing.com/search", {"q": q}, _parse_bing),
        ("https://www.baidu.com/s", {"wd": q}, _parse_baidu),
    )
    for url, params, parser in tries:
        try:
            r = requests.get(url, params=params, headers=HEADERS, timeout=6)
            if r.status_code != 200:
                continue
            r.encoding = r.apparent_encoding or "utf-8"
            items = parser(r.text, limit)
            if items:
                return items[:limit]
        except Exception:
            continue
    return []


def fetch(url, limit=1200):
    """抓正文，只留较长段落，够模型组织一两句话即可。"""
    try:
        r = requests.get(url, headers=HEADERS, timeout=7)
        if r.status_code != 200:
            return ""
        r.encoding = r.apparent_encoding or "utf-8"
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(r.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer", "noscript", "aside"]):
            tag.decompose()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        paras = [_clean(p.get_text(" ")) for p in root.find_all(["p", "li"])]
        text = " ".join(p for p in paras if len(p) >= 20)
        return text[:limit]
    except Exception:
        return ""


def highlight(block):
    """从抓到的正文里挑一条具体新闻，防止小模型用“去关注平台”糊弄。"""
    bad = ("淘宝", "外卖", "闪购", "投诉", "投影仪", "广告", "版权", "备案",
           "服务条款", "隐私政策", "推荐先", "旗舰店")
    best, best_score = "", 0
    for line in (block or "").splitlines():
        if line.startswith("正文："):
            body = line[3:]
        elif line.startswith("摘要："):
            body = line[3:]
        else:
            continue
        for seg in re.split(r"[。！!？?\s]+", body):
            seg = seg.strip(" ，,、：:")
            if not (10 <= len(seg) <= 60):
                continue
            if any(b in seg for b in bad):
                continue
            score = 0
            if re.search(r"[A-Za-z]", seg):
                score += 2
            if re.search(r"\d", seg):
                score += 1
            if re.search(r"(发布|推出|宣布|上线|开源|收购|融资|上市|降价|更新|曝光|召回)", seg):
                score += 3
            if score > best_score:
                best, best_score = seg, score
    return best if best_score >= 4 else ""


def lookup(query, max_pages=1, budget=7.0):
    """返回 (资料文本, 来源列表)；失败返回 ("", [])。"""
    t0 = time.time()
    items = search(query)
    if not items:
        return "", []
    blocks, sources = [], []
    for i, it in enumerate(items, 1):
        line = "%d. %s（%s）" % (i, it["title"], _host(it["url"]))
        if it["snippet"]:
            line += "\n摘要：" + it["snippet"][:160]
        if i <= max_pages and time.time() - t0 < budget:
            body = fetch(it["url"], limit=700)
            if body:
                line += "\n正文：" + body
        blocks.append(line)
        sources.append(it["url"])
    return "\n\n".join(blocks), sources
