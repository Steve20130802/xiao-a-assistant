# -*- coding: utf-8 -*-
"""网易云音乐：搜索、取直链、扫码登录。

设计取舍：
- 不逆向、不破解。只用公开的 web 接口，拿不到（版权/VIP 限制）就如实返回原因。
- 凭据只存在本地 memory/netease.json，权限收紧，不会进历史记录、不会打日志。
- 所有网络调用都有超时，失败返回 (None, 原因) 而不是抛异常，调用方好接话。
"""
import base64
import json
import os
import time

import requests

HERE = os.path.dirname(os.path.abspath(__file__))
CRED_PATH = os.path.join(HERE, "memory", "netease.json")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 常见返回码的含义（-110 / 404 是版权限制，不是我们的 bug）
CODE_MEANING = {
    200: "正常",
    -110: "版权限制或需要 VIP",
    404: "资源不存在",
    -447: "请求过于频繁",
    301: "需要登录",
}


def _headers(cookie=""):
    h = {"User-Agent": UA, "Referer": "https://music.163.com/"}
    if cookie:
        h["Cookie"] = cookie
    return h


class Netease:
    """一个网易云会话。cookie 为空就是匿名。"""

    def __init__(self, cookie="", cred_path=CRED_PATH):
        self.cred_path = cred_path
        self.session = requests.Session()
        self.session.headers.update(_headers())
        self.cookie = ""
        self.nickname = ""
        self.uid = ""
        if cookie:
            self.set_cookie(cookie)
        else:
            self.load_credential()

    # ---------- 凭据 ----------
    def load_credential(self):
        try:
            with open(self.cred_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.cookie = data.get("cookie", "")
            self.nickname = data.get("nickname", "")
            self.uid = data.get("uid", "")
            if self.cookie:
                self.session.headers["Cookie"] = self.cookie
            return bool(self.cookie)
        except Exception:
            return False

    def save_credential(self, cookie, nickname="", uid=""):
        self.cookie, self.nickname, self.uid = cookie, nickname, uid
        self.session.headers["Cookie"] = cookie
        try:
            os.makedirs(os.path.dirname(self.cred_path), exist_ok=True)
            with open(self.cred_path, "w", encoding="utf-8") as f:
                json.dump({"cookie": cookie, "nickname": nickname, "uid": uid,
                           "saved": time.time()}, f, ensure_ascii=False, indent=2)
            # 只给当前用户读写
            try:
                os.chmod(self.cred_path, 0o600)
            except Exception:
                pass
        except Exception:
            pass

    def set_cookie(self, cookie):
        self.cookie = cookie
        self.session.headers["Cookie"] = cookie

    @property
    def logged_in(self):
        return bool(self.cookie)

    def whoami(self):
        """返回账号昵称；未登录返回空串。"""
        if not self.cookie:
            return ""
        try:
            r = self.session.get("https://music.163.com/api/nuser/account/get", timeout=8)
            data = r.json()
            prof = data.get("profile") or {}
            self.nickname = prof.get("nickname", "") or self.nickname
            self.uid = str(prof.get("userId", "") or self.uid)
            return self.nickname
        except Exception:
            return self.nickname

    # ---------- 搜索 / 取链接 ----------
    def search(self, keyword, limit=10):
        """返回歌曲列表 [{id,name,artists,album,duration}]；失败返回 []。"""
        kw = (keyword or "").strip()
        if not kw:
            return []
        try:
            r = self.session.post(
                "https://music.163.com/api/search/get/web",
                data={"s": kw, "type": 1, "limit": int(limit), "offset": 0},
                timeout=8)
            songs = (r.json().get("result") or {}).get("songs") or []
        except Exception:
            return []
        out = []
        for s in songs:
            out.append({
                "id": str(s.get("id")),
                "name": s.get("name", ""),
                "artists": "/".join(a.get("name", "") for a in (s.get("artists") or [])),
                "album": (s.get("album") or {}).get("name", ""),
                "duration": int((s.get("duration") or 0) // 1000),
            })
        return out

    def song_url(self, song_id, br=320000):
        """返回 (直链, 说明)。拿不到时直链为 None，说明里是原因。"""
        try:
            r = self.session.get(
                "https://music.163.com/api/song/enhance/player/url",
                params={"ids": "[%s]" % song_id, "br": int(br)}, timeout=8)
            d = (r.json().get("data") or [{}])[0]
        except Exception as e:
            return None, "请求失败：%s" % e
        code = d.get("code")
        url = d.get("url")
        if url:
            return url, ""
        reason = CODE_MEANING.get(code, "拿不到播放地址")
        if code in (-110, 404):
            reason = "这首歌有版权限制" if not self.logged_in else "这首歌需要 VIP 或受版权限制"
        elif code == 301:
            reason = "需要先登录网易云"
        return None, reason

    def pick_playable(self, keyword, limit=10, tries=3, br=320000):
        """搜一首能放的，返回 (song, url, 说明)。

        按顺序试前几首：原唱常因版权拿不到，翻唱/纯音乐往往能放。
        全都不行时返回 (None, None, 说明)。
        """
        songs = self.search(keyword, limit=limit)
        if not songs:
            return None, None, "没搜到"
        last = ""
        for s in songs[:max(1, tries)]:
            url, why = self.song_url(s["id"], br)
            if url:
                return s, url, ""
            last = why
        return None, None, last or "没找到能放的"

    # ---------- 扫码登录 ----------
    def qr_key(self):
        """生成二维码 key，返回 (key, 用于生成二维码的链接)。"""
        r = self.session.post("https://music.163.com/api/login/qrcode/unikey",
                              data={"type": 1}, timeout=8)
        key = r.json().get("unikey")
        return key, ("https://music.163.com/login?codekey=%s" % key if key else "")

    def qr_check(self, key):
        """查询扫码状态，返回 (状态, 说明)。状态：801 等待 / 802 已扫待确认 / 803 成功。"""
        try:
            r = self.session.post("https://music.163.com/api/login/qrcode/client/login",
                                  data={"key": key, "type": 1}, timeout=8)
            data = r.json()
            return data.get("code"), data
        except Exception as e:
            return None, {"error": str(e)}

    def wait_qr_login(self, key, timeout=120, on_tick=None):
        """轮询直到扫码成功/超时。成功返回 (True, 昵称)，否则 (False, 原因)。"""
        t0 = time.time()
        while time.time() - t0 < timeout:
            code, data = self.qr_check(key)
            if code == 803:
                cookie = data.get("cookie") or ""
                # 接口直接给了 cookie 串
                self.save_credential(cookie)
                name = self.whoami()
                return True, name or "已登录"
            if code == 800:
                return False, "二维码已过期"
            if on_tick:
                on_tick(code)
            time.sleep(2)
        return False, "超时"
