# -*- coding: utf-8 -*-
"""远程访问：只绑定 Tailscale 内网地址的小型 HTTP 服务，全程令牌鉴权。

设计要点：
- 不开公网端口，不做端口映射；只监听 Tailscale 分配的 100.x 地址（没有就退回 127.0.0.1）。
- 传输层由 Tailscale 的 WireGuard 加密，应用层再加一道随机令牌。
- 连续鉴权失败会短时封禁来源 IP。
"""
import io
import json
import secrets
import socket
import subprocess
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = """<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>本地助手</title><style>
body{margin:0;background:#111;color:#eee;font:16px/1.6 system-ui,sans-serif}
header{padding:10px 14px;background:#1b1b1b;display:flex;gap:8px;align-items:center;position:sticky;top:0}
header input{flex:1;background:#222;border:1px solid #333;color:#eee;padding:8px;border-radius:8px}
#log{padding:14px;display:flex;flex-direction:column;gap:10px;padding-bottom:90px}
.msg{max-width:85%;padding:10px 12px;border-radius:12px;white-space:pre-wrap}
.me{align-self:flex-end;background:#2b5cff}
.ai{align-self:flex-start;background:#242424}
form{position:fixed;bottom:0;left:0;right:0;display:flex;gap:8px;padding:10px;background:#1b1b1b}
form input{flex:1;background:#222;border:1px solid #333;color:#eee;padding:12px;border-radius:10px}
button{background:#2b5cff;border:0;color:#fff;padding:12px 16px;border-radius:10px}
</style></head><body>
<header><span>令牌</span><input id="tk" type="password" placeholder="粘贴访问令牌">
<button onclick="saveToken()">保存</button></header>
<div id="log"></div>
<form onsubmit="send(event)"><input id="q" placeholder="说点什么…" autocomplete="off"><button>发送</button></form>
<script>
const tk=document.getElementById('tk');
tk.value=localStorage.getItem('tk')||'';
function saveToken(){localStorage.setItem('tk',tk.value.trim());add('令牌已保存','ai')}
function add(text,cls){const d=document.createElement('div');d.className='msg '+cls;d.textContent=text;
document.getElementById('log').appendChild(d);window.scrollTo(0,document.body.scrollHeight);return d}
async function send(e){e.preventDefault();const q=document.getElementById('q');const text=q.value.trim();
if(!text)return;q.value='';add(text,'me');const wait=add('…','ai');
try{const r=await fetch('/api/chat',{method:'POST',headers:{'Content-Type':'application/json','X-Token':tk.value.trim()},
body:JSON.stringify({text})});
if(r.status===401){wait.textContent='令牌不对';return}
const j=await r.json();wait.textContent=j.reply||('错误：'+(j.error||r.status))}
catch(err){wait.textContent='连接失败：'+err}}
</script></body></html>"""


def _tailscale_ip():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    try:
        out = subprocess.check_output(["tailscale", "ip", "-4"], timeout=3).decode()
        ips.update(out.split())
    except Exception:
        pass
    for ip in ips:
        try:
            a, b = (int(x) for x in ip.split(".")[:2])
        except ValueError:
            continue
        if a == 100 and 64 <= b <= 127:
            return ip
    return None


def resolve_bind(configured):
    if configured and configured not in ("auto", "tailscale"):
        return configured
    return _tailscale_ip() or "127.0.0.1"


def pack_wav(pcm_i16, rate):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm_i16.tobytes())
    return buf.getvalue()


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, addr, pipeline, token, log_fn):
        super().__init__(addr, Handler)
        self.pipeline = pipeline
        self.token = token
        self.log = log_fn
        self.fails = {}
        self.lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = "LocalAI"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, dict):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _blocked(self):
        ip = self.client_address[0]
        with self.server.lock:
            until, fails = self.server.fails.get(ip, (0, 0))
            return time.time() < until

    def _note_fail(self):
        ip = self.client_address[0]
        with self.server.lock:
            until, fails = self.server.fails.get(ip, (0, 0))
            fails += 1
            if fails >= 8:
                until = time.time() + 60
                fails = 0
            self.server.fails[ip] = (until, fails)

    def _auth(self):
        token = self.headers.get("X-Token") or ""
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            token = auth[7:]
        return bool(token) and secrets.compare_digest(token, self.server.token)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
            return
        if self.path == "/api/ping":
            if not self._auth():
                self._note_fail()
                self._send(401, {"error": "unauthorized"})
                return
            self._send(200, {"ok": True, "memory": self.server.pipeline.memory.count})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        if self._blocked():
            self._send(429, {"error": "too many failures"})
            return
        if not self._auth():
            self._note_fail()
            self._send(401, {"error": "unauthorized"})
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 65536:
                raise ValueError("bad length")
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            self._send(400, {"error": "bad json"})
            return

        text = (payload.get("text") or "").strip()
        if not text:
            self._send(400, {"error": "empty text"})
            return

        if self.path == "/api/chat":
            try:
                reply = self.server.pipeline.chat_text(text)
                self._send(200, {"reply": reply})
            except Exception as e:
                self._send(500, {"error": str(e)})
            return

        if self.path == "/api/tts":
            try:
                pcm, sr = self.server.pipeline.tts.synth(text)
                self._send(200, pack_wav(pcm, sr), "audio/wav")
            except Exception as e:
                self._send(500, {"error": str(e)})
            return

        self._send(404, {"error": "not found"})


class RemoteServer:
    def __init__(self, pipeline, cfg, log_fn):
        self.pipeline = pipeline
        self.cfg = cfg
        self.log = log_fn
        self.httpd = None
        self.thread = None

    def start(self):
        rc = self.cfg["remote"]
        if not rc.get("enabled"):
            return
        bind = resolve_bind(rc.get("bind", "auto"))
        port = int(rc.get("port", 8765))
        try:
            self.httpd = Server((bind, port), self.pipeline, rc["token"], self.log)
        except OSError as e:
            if getattr(e, "winerror", None) == 10013:
                self.log("远程服务没起来（%s:%d）：端口被系统保留或占用。" % (bind, port))
                self.log("  用 netsh int ipv4 show excludedportrange protocol=tcp 看保留段，"
                         "换一个不冲突的端口，改 config.json 的 remote.port。")
            else:
                self.log("远程服务没起来（%s:%d）：%s" % (bind, port, e))
            return
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        if bind == "127.0.0.1":
            self.log("远程服务只监听本机（没检测到 Tailscale）：http://127.0.0.1:%d" % port)
        else:
            self.log("远程服务已开：http://%s:%d（Tailscale 内网，需令牌）" % (bind, port))
        self.log("  访问方式：浏览器打开上面的地址，粘贴 config.json 里 remote.token 的值。")

    def stop(self):
        if self.httpd:
            self.httpd.shutdown()
            self.httpd.server_close()
