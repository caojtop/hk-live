#!/usr/bin/env python3
"""hk-live —— 只服务凤凰卫视香港三台的极简 FLV 直播网关。

从 ysp-live (old 标签) 裁剪而来：
  保留  hongkong.py 的取流/Token/续期/EPG 逻辑（唯一有价值的业务）
  丢弃  ysp-live-v20261125.py(4810行) / ysp-engine.js / providers/*(华视界·中广视4K·歌华)
        / 央视频 JCE 签名 / TS 中转缓存 / 回看时移 / 设备指纹 RSA+AES / 全部台标

对外接口（与原版保持兼容，播放器/订阅无需改动）：
  GET /all.m3u          三台 M3U 订阅
  GET /all.m3u?group=香港
  GET /<slug>.flv       302 跳 CDN（默认，省流量）；?relay=1 走本地中转
  GET /fs/status[?probe=1]
  GET /epg.xml          三台 XMLTV 节目单（当天+次日）
  GET /health  /diag

环境变量：
  FS_TOKEN              手动指定 token（给了就跳过自动续期）
  FS_PHONE/FS_PASSWORD  凤凰秀账号，自动登录+续期拿 720p
  FS_AREA_CODE          手机号区号，默认 86
  FS_TOKEN_FILE         token 落盘路径，默认 <YSP_DATA_DIR>/fengshows-token.json
  FS_CHECK_INTERVAL     续期间隔秒，默认 1800
  FS_TOKEN_MAX_AGE      主动换新周期秒，默认 21600
  FS_URL_TTL            签名地址缓存秒，默认 20
  FS_RELAY              1=默认走中转，0=默认 302（默认）
  BIND / PORT           监听地址端口，默认 0.0.0.0 / 8767
"""
from __future__ import annotations

import datetime
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import ThreadingMixIn
from urllib.request import urlopen as _urlopen

# ============================================================
# 频道定义（原样保留自 hongkong.py，live_id 不可改动）
# ============================================================
CHANNELS = [
    ("fsinfo", "凤凰资讯", "7c96b084-60e1-40a9-89c5-682b994fb680",
     "https://q1.fengshows.com/a/2021_22/79dcc3a9da358a3.png", "凤凰资讯"),
    ("fschinese", "凤凰中文", "f7f48462-9b13-485b-8101-7b54716411ec",
     "https://q1.fengshows.com/a/2021_22/ede3d9e09be28e5.png", "凤凰中文"),
    ("fshongkong", "凤凰香港", "15e02d92-1698-416c-af2f-3e9a872b4d78",
     "https://q1.fengshows.com/a/2021_23/325d941090bee17.png", "凤凰香港"),
]
META = {c[0]: c for c in CHANNELS}
SLUGS = {c[0] for c in CHANNELS}
GROUP = "香港"

API = "https://api.fengshows.cn"
LOGIN_API = "https://m.fengshows.com/api/v3/mp/user/login"
CLIENT = "app(fs-web,1000000);"
UA = "Mozilla/5.0"

PORT = int(os.environ.get("PORT", "8767"))
BIND = os.environ.get("BIND", "0.0.0.0")
DATA_DIR = os.environ.get("YSP_DATA_DIR", "/app/data")
URL_TTL = float(os.environ.get("FS_URL_TTL", "20") or 20)
CHECK_INTERVAL = float(os.environ.get("FS_CHECK_INTERVAL", "1800") or 1800)
TOKEN_MAX_AGE = float(os.environ.get("FS_TOKEN_MAX_AGE", "21600") or 21600)
TZ = datetime.timezone(datetime.timedelta(hours=8))
DEFAULT_RELAY = os.environ.get("FS_RELAY", "0").lower() in ("1", "true", "yes")

_url_cache: dict = {}
_cache_lock = threading.Lock()
_play_log: dict = {}
_token_status = "unknown"
_token_written_at = 0.0
_renew_lock = threading.Lock()
_renew_last_err = 0.0
_renew_next_try = 0.0
_start_time = time.time()


def log(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


class TokenExpired(Exception):
    """官网返回 status=10005，Token 已失效。"""


# ============================================================
# Token：读取 / 登录 / 续期
# ============================================================
def parse_token(raw):
    v = (raw or "").strip()
    if not v:
        return ""
    v = re.sub(r"^\s*Cookie\s*:\s*", "", v, flags=re.I)
    m = re.search(r"(?:^|;)\s*App\.user\.token=([^;]*)", v)
    if m:
        v = m.group(1)
    v = v.strip().strip('"')
    try:
        return urllib.parse.unquote(v)
    except Exception:
        return v


def token_file_path():
    return os.environ.get("FS_TOKEN_FILE") or os.path.join(DATA_DIR, "fengshows-token.json")


def token():
    env = (os.environ.get("FS_TOKEN") or "").strip()
    if env:
        return parse_token(env)
    try:
        with open(token_file_path(), encoding="utf-8") as f:
            body = f.read()
    except OSError:
        return ""
    try:
        d = json.loads(body)
        raw = d.get("token", "") if isinstance(d, dict) else str(d)
    except ValueError:
        raw = body
    return parse_token(raw)


def write_token(value):
    global _token_written_at
    path = token_file_path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"token": value, "updated_at": int(time.time())}, f, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    _token_written_at = time.time()


def login():
    phone = (os.environ.get("FS_PHONE") or "").strip()
    password = os.environ.get("FS_PASSWORD") or ""
    if not phone or not password:
        raise RuntimeError("未配置 FS_PHONE / FS_PASSWORD")
    payload = json.dumps({"phone": phone, "code": (os.environ.get("FS_AREA_CODE") or "86").strip() or "86",
                          "password": password, "keep_alive": True}).encode()
    req = urllib.request.Request(LOGIN_API, data=payload, headers={
        "Content-Type": "application/json", "Accept": "application/json",
        "fengshows-client": CLIENT})
    with _urlopen(req, timeout=15) as r:
        body = json.loads(r.read().decode("utf-8", "replace"))
    d = body.get("data")
    v = (d.get("token", "") if isinstance(d, dict) else "") or body.get("token") or ""
    if not v:
        raise RuntimeError(body.get("message") or f"登录失败 status={body.get('status')}")
    return parse_token(v)


def request_live_url(live_id, tk):
    q = "fhd" if tk else "hd"
    req = urllib.request.Request(f"{API}/hub/live/auth-url?live_qa={q}&live_id={live_id}",
                                 headers={"Accept": "application/json", "fengshows-client": CLIENT,
                                          **({"token": tk} if tk else {})})
    with _urlopen(req, timeout=10) as r:
        body = json.loads(r.read().decode("utf-8", "replace"))
    st = str(body.get("status"))
    if st == "0":
        return body["data"]["live_url"], q
    if st == "10005":
        raise TokenExpired()
    raise RuntimeError(f"凤凰秀接口 status={st} {body.get('message', '')}")


def check_token(tk):
    """True=720p可用；False=过期；None=网络异常（不据此重新登录）。"""
    if not tk:
        return False
    req = urllib.request.Request(f"{API}/hub/live/auth-url?live_qa=fhd&live_id={CHANNELS[0][2]}",
                                 headers={"Accept": "application/json",
                                          "fengshows-client": CLIENT, "token": tk})
    try:
        with _urlopen(req, timeout=12) as r:
            body = json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None
    st = str(body.get("status"))
    return True if st == "0" else (False if st == "10005" else None)


def token_renew_once(force=False):
    with _renew_lock:
        cur = token()
        if cur and not force and (time.time() - _token_written_at) < TOKEN_MAX_AGE:
            if check_token(cur) is not False:
                return False
        elif cur and not force:
            if check_token(cur) is None:
                return False
        new = login()
        if check_token(new) is not True:
            raise RuntimeError("新 Token 未通过 720p 校验")
        write_token(new)
        log(f"[凤凰] 自动续期成功，已写入 {token_file_path()}")
        return True


def token_keeper():
    if (os.environ.get("FS_TOKEN") or "").strip():
        log("[凤凰] 使用 FS_TOKEN 环境变量，跳过自动续期")
        return
    if not (os.environ.get("FS_PHONE") or "").strip() or not os.environ.get("FS_PASSWORD"):
        log("[凤凰] 未配置账号，跳过自动续期（游客 480p）")
        return
    log(f"[凤凰] 自动续期启用：每 {int(CHECK_INTERVAL)}s 校验，{int(TOKEN_MAX_AGE // 3600)}h 主动换新")
    nxt = 0.0
    last_err = 0.0
    while True:
        wait = nxt - time.time()
        if wait > 0:
            time.sleep(min(CHECK_INTERVAL, wait))
            continue
        try:
            token_renew_once()
            nxt = 0.0
        except Exception as exc:
            now = time.time()
            nxt = now + 3600
            if now - last_err >= 3600:
                log(f"[凤凰] 续期失败: {exc}（1 小时内不再重试）")
                last_err = now
        time.sleep(CHECK_INTERVAL)


# ============================================================
# 取流
# ============================================================
def quality_label(q):
    return "720p" if q == "fhd" else "480p"


def note_for(tag):
    return {"token": "Token 已生效", "expired": "Token 已过期，已降级"}.get(tag, "游客档，未配置 Token")


def token_summary():
    t = token()
    if not t:
        return "未配置，游客 480p"
    if _token_status == "expired":
        return "已配置但已过期（当前 480p）"
    if _token_status == "token":
        return "已配置，720p 生效"
    return "已配置（未校验）"


def live_url(slug):
    """→ (签名FLV地址, 档位, 来源)"""
    global _token_status
    cur = token()
    if cur != getattr(live_url, "_last", ""):
        live_url._last = cur
        with _cache_lock:
            _url_cache.clear()
    key = (slug, bool(cur))
    now = time.time()
    with _cache_lock:
        c = _url_cache.get(key)
    if c and now - c[3] < URL_TTL:
        return c[0], c[1], c[2]
    if slug not in META:
        raise RuntimeError("未知频道")
    tag = "token" if cur else "guest"
    try:
        u, q = request_live_url(META[slug][2], cur)
    except TokenExpired:
        u, q = request_live_url(META[slug][2], "")
        tag = "expired"
    with _cache_lock:
        _url_cache[key] = (u, q, tag, now)
    _token_status = tag
    return u, q, tag


def log_play(slug, q, tag):
    now = time.time()
    p = _play_log.get(slug)
    if p and p[0] == q and p[1] == tag and now - p[2] < 300:
        return
    _play_log[slug] = (q, tag, now)
    logx(f'[凤凰] {META[slug][1]} 画质={quality_label(q)}（{note_for(tag)}）')


_log_seen={}
def logx(msg):
    global _log_seen
    k=msg.strip()
    if time.time()-_log_seen.get(k,0)>300:
        _log_seen[k]=time.time()
        log(msg)

def final_url(u):
    """跟随 301 拿最终 CDN 地址。用 GET：上游对 HEAD 会跳下载页。"""
    req = urllib.request.Request(u, headers={"User-Agent": UA, "Accept": "*/*"})
    with _urlopen(req, timeout=10) as r:
        return r.geturl()


# ============================================================
# EPG（XMLTV）
# ============================================================
def _esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


def epg_day(live_id, day):
    url = f"{API}/live/{live_id}/resources?dir=asc&date={day}&page=1&page_size=200"
    req = urllib.request.Request(url, headers={"Accept": "application/json",
                                               "fengshows-client": CLIENT})
    with _urlopen(req, timeout=10) as r:
        payload = json.loads(r.read().decode("utf-8", "replace"))
    if not isinstance(payload, list):
        return []
    base = datetime.datetime(int(day[:4]), int(day[4:6]), int(day[6:8]), tzinfo=TZ)
    ms = base.timestamp() * 1000
    end = ms + 86400000
    items = []
    for row in payload:
        if not isinstance(row, dict) or row.get("available") == 0:
            continue
        if row.get("type") not in (None, "schedule"):
            continue
        t, et = str(row.get("title") or "").strip(), str(row.get("event_time") or "").strip()
        if not t or not et:
            continue
        try:
            s = datetime.datetime.fromisoformat(et.replace("Z", "+00:00")).timestamp() * 1000
        except ValueError:
            continue
        if ms <= s < end:
            items.append({"title": t, "start": s})
    items.sort(key=lambda i: i["start"])
    uniq = []
    for i in items:
        if not uniq or i["start"] != uniq[-1]["start"]:
            uniq.append(i)
    out = []
    for n, i in enumerate(uniq):
        stop = uniq[n + 1]["start"] if n + 1 < len(uniq) else end
        if stop > i["start"]:
            out.append({"title": i["title"], "start": i["start"], "stop": stop})
    return out


_epg_cache={}
_EPG_TTL=1800
def epg_xml(days=2):
    now=datetime.datetime.now(TZ)
    key=(days,now.strftime("%Y%m%d%H"))
    c=_epg_cache.get(key)
    if c and time.time()-c[1]<_EPG_TTL:
        return c[0]
    xml=_epg_build(days,now)
    if xml.count("<programme")>3:
        _epg_cache[key]=(xml,time.time())
    return xml

def _epg_build(days,now):
    now = datetime.datetime.now(TZ)
    out = ['<?xml version="1.0" encoding="UTF-8"?>', '<tv>']
    for slug, name, live_id, logo, tvg in CHANNELS:
        out.append(f'  <channel id="{_esc(tvg)}"><display-name>{_esc(name)}</display-name>'
                   f'<icon src="{_esc(logo)}"/></channel>')
        for d in range(days):
            day = (now + datetime.timedelta(days=d)).strftime("%Y%m%d")
            try:
                rows = epg_day(live_id, day)
            except Exception:
                continue
            for r in rows:
                f = lambda ms: datetime.datetime.fromtimestamp(ms / 1000, TZ).strftime("%Y%m%d%H%M%S %z")
                out.append(f'  <programme start="{f(r["start"])}" stop="{f(r["stop"])}" '
                           f'channel="{_esc(tvg)}"><title>{_esc(r["title"])}</title></programme>')
    out.append('</tv>')
    return "\n".join(out)


# ============================================================
# HTTP
# ============================================================
def build_m3u(proto, host):
    L = ['#EXTM3U', '#EXT-X-APTV-PREVIEW: FALSE', '#EXT-X-APTV-LOGO: FALSE']
    for slug, name, live_id, logo, tvg in CHANNELS:
        L.append(f'#EXTINF:-1 tvg-id="{tvg}" tvg-name="{name}" tvg-logo="{logo}" '
                 f'group-title="{GROUP}",{name}')
        L.append(f'{proto}://{host}/{slug}.flv')
    return "\n".join(L) + "\n"


def status_rows(probe=False):
    rows = []
    for slug, name, live_id, logo, tvg in CHANNELS:
        r = {"slug": slug, "name": name, "group": GROUP,
             "token_configured": bool(token()), "token_status": token_summary()}
        rec = _play_log.get(slug)
        if rec:
            r.update(quality=rec[0], quality_label=quality_label(rec[0]),
                     source=rec[1], checked_ago_sec=int(time.time() - rec[2]))
        if probe:
            try:
                _, q, t = live_url(slug)
                r.update(quality=q, quality_label=quality_label(q), source=t, checked_ago_sec=0)
            except Exception as exc:
                r["error"] = str(exc)
        rows.append(r)
    return rows


def diag():
    up = int(time.time() - _start_time)
    L = [f"运行 {up // 3600}h{(up % 3600) // 60}m", f"Token：{token_summary()}",
         f"缓存签名 {len(_url_cache)} 条 / TTL {int(URL_TTL)}s", "--- 香港（FLV）---"]
    for slug, name, *_ in CHANNELS:
        rec = _play_log.get(slug)
        L.append(f"{name}：{quality_label(rec[0])}（{note_for(rec[1])}，{int(time.time()-rec[2])}s前）"
                 if rec else f"{name}：尚未播放")
    return "\n".join(L)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "hk-live"

    def log_message(self, *a):
        pass

    # ---- 基础响应 ----
    def _send(self, status, body="", ctype="text/plain; charset=utf-8", headers=None, head=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

    def do_HEAD(self):
        self.do_GET(head=True)

    def do_GET(self, head=False):
        try:
            self._route(head)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            self._send(500, f"internal error: {exc}\n", head=head)

    def _route(self, head):
        p = urllib.parse.urlsplit(self.path)
        path, qs = p.path, urllib.parse.parse_qs(p.query)
        host = self.headers.get("Host", f"127.0.0.1:{PORT}")
        proto = (self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip() or "http")

        if path in ("/", "/all.m3u", "/all.m3u8"):
            g = qs.get("group", [None])[0]
            txt = build_m3u(proto, host)
            if g:
                keep = [l for i, l in enumerate(txt.splitlines(keepends=True))
                        if l.startswith("#EXTM3U") or f'group-title="{g}"' in l
                        or (l.startswith(proto) and i and f'group-title="{g}"' in txt.splitlines()[i - 1])]
                txt = "#EXTM3U\n" + "".join(keep[1:])
            self._send(200, txt or "#EXTM3U\n", "application/vnd.apple.mpegurl", head=head)
            return

        if path == "/health":
            self._send(200, json.dumps({"ok": True, "channels": len(CHANNELS),
                                        "token": token_summary()}, ensure_ascii=False),
                       "application/json", head=head)
            return

        if path == "/diag":
            self._send(200, diag(), head=head)
            return

        if path == "/fs/status":
            probe = qs.get("probe", ["0"])[0].lower() in ("1", "true", "yes")
            self._send(200, json.dumps({"channels": status_rows(probe)}, ensure_ascii=False, indent=2),
                       "application/json; charset=utf-8", head=head)
            return

        if path == "/epg.xml":
            self._send(200, epg_xml(), "application/xml; charset=utf-8", head=head)
            return

        m = re.match(r"^/([\w-]+)\.flv$", path)
        if m:
            self._flv(m.group(1).lower(), qs.get("relay", ["1" if DEFAULT_RELAY else "0"])[0], head)
            return

        self._send(404, "not found\n", head=head)

    def _flv(self, slug, relay, head):
        if slug not in SLUGS:
            self._send(404, "unknown channel\n", head=head)
            return
        relay = relay.lower() in ("1", "true", "yes")
        if head and relay:
            self._send(200, "", head=True)
            return
        try:
            up, q, tag = live_url(slug)
            if not head:
                log_play(slug, q, tag)
            if not relay:
                self._send(302, "", head=head, headers={"Location": final_url(up),
                                                        "Cache-Control": "no-store"})
                return
            self._relay(up, head)
        except Exception as exc:
            logx(f"[凤凰] {META.get(slug,('',slug))[1]} 取流失败: {exc}")
            self._send(502, f"取流失败: {exc}\n", head=head)

    def _relay(self, url, head):
        """透传 FLV；客户端断开即停止，不占额外上游连接。"""
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
            r = _urlopen(req, timeout=20)
        except Exception as exc:
            self._send(502, f"上游连接失败: {exc}\n", head=head)
            return
        self.send_response(200)
        self.send_header("Content-Type", "video/x-flv")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-cache, no-store, max-age=0")
        self.send_header("Connection", "close")
        self.end_headers()
        if head:
            r.close()
            return
        try:
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            try:
                r.close()
            except Exception:
                pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main():
    os.makedirs(DATA_DIR, exist_ok=True)
    for slug, name, *_ in CHANNELS:
        log(f"[凤凰] {name} /{slug}.flv")
    if not token():
        log("[凤凰] 无 Token → 游客 480p（配 FS_PHONE/FS_PASSWORD 或 FS_TOKEN 可上 720p）")
    threading.Thread(target=lambda: (time.sleep(1), token_keeper()), daemon=True).start()
    srv = Server((BIND, PORT), Handler)
    log(f"hk3-live 监听 :{PORT}  订阅 http://<IP>:{PORT}/all.m3u")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        srv.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
