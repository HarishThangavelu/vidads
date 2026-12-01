"""Headless-browser renderer for brand-kit reading (last resort, only when plain HTML finds nothing).

Runs in its own container with a hard memory cap (docker-compose: mem_limit, no swap), so Chromium can never
take the main app down. Only reachable from the app over the internal Docker network. One page at a time:
a fresh browser per request, closed right after.

Safety
- SSRF: Chromium sends ALL traffic through a tiny proxy in this process. The proxy resolves every hostname
  itself, refuses any non-public address (localhost, LAN, cloud metadata), and connects to the IP it checked,
  so DNS rebinding can't sneak past. QUIC and WebRTC UDP (which would bypass a proxy) are switched off.
- robots.txt: every request the page makes is checked against the site's robots.txt (cached per origin),
  with the same user agent token as the app.
- Images, media and fonts are not downloaded (saves memory; the app fetches the images it needs itself).

- Single-page apps that open on a login screen: ONLY if the user confirmed it is their own site or they have
  permission ("allow_click": true), and if no shop data arrived, it clicks ONE visible button like
  "Continue as guest" / "Als Gast fortfahren" / "Skip" (never sign in, register, pay or anything with a form),
  like a normal visitor would. Flutter apps draw on a canvas, so their accessibility layer is switched on first
  to read the text and find the buttons.

API: POST /render {"url": "..."} -> {"final_url", "title", "html", "text", "json": [{"url", "body"}],
                                     "clicked", "blocked", "requests", "seconds"}
"""
import asyncio
import ipaddress
import json
import re
import socket
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlsplit

from robots import Robots as RobotRules   # app/robots.py, copied in at build time

USER_AGENT = "AdGenBot/0.1 (+https://ads.nexorg.in)"
ROBOTS_TOKEN = "AdGenBot"
PROXY_PORT = 8899
NAV_TIMEOUT_MS = 25_000
SETTLE_MS = 12_000             # after load: wait until the network is quiet, at most this long
MAX_HTML = 3 * 1024 * 1024
MAX_JSON_EACH = 2 * 1024 * 1024
MAX_JSON_TOTAL = 10 * 1024 * 1024
MAX_JSON_COUNT = 40
MAX_TEXT = 8000
GUEST = re.compile(r"(continue|shop|browse|proceed|weiter|fortfahren|einkaufen|stöbern)\b.*\b(guest|gast)|"
                   r"\b(guest|gast)\b|^(skip|überspringen|enter|betreten|shop now|jetzt einkaufen|start shopping)$", re.I)
NEVER = re.compile(r"sign|log ?in|anmeld|regist|create|account|konto|pay|zahl|checkout|kasse|buy|kauf|order|"
                   r"bestell|subscribe|abonn|password|passwort", re.I)


# ------------------------------------------------------------------ SSRF-safe proxy

def public_ip(host, port):
    """First public IP of host, or None if it doesn't resolve or ANY address is non-public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return None
    ips = [ipaddress.ip_address(i[4][0]) for i in infos]
    if not ips or any(not ip.is_global for ip in ips):
        return None
    return str(ips[0])


async def _pipe(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle(client_r, client_w):
    """CONNECT host:port (https/wss) and plain absolute-URL requests (http)."""
    try:
        head = await asyncio.wait_for(client_r.readuntil(b"\r\n\r\n"), 15)
        first = head.split(b"\r\n", 1)[0].decode("latin-1")
        method, target, _ = first.split(" ", 2)
        if method == "CONNECT":
            host, _, port = target.rpartition(":")
            host, port = host.strip("[]"), int(port or 443)
            rest = b""
        else:
            u = urlsplit(target)
            if u.scheme != "http" or not u.hostname:
                raise ValueError("bad request")
            host, port = u.hostname, u.port or 80
            path = (u.path or "/") + (f"?{u.query}" if u.query else "")
            rest = head.replace(target.encode("latin-1"), path.encode("latin-1"), 1)
        if port not in (80, 443, 8080, 8443):
            raise ValueError("port not allowed")
        ip = await asyncio.get_running_loop().run_in_executor(None, public_ip, host, port)
        if ip is None:
            raise ValueError("not a public address")
        up_r, up_w = await asyncio.wait_for(asyncio.open_connection(ip, port), 15)
        if method == "CONNECT":
            client_w.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await client_w.drain()
        else:
            up_w.write(rest)
            await up_w.drain()
        await asyncio.gather(_pipe(client_r, up_w), _pipe(up_r, client_w))
    except Exception:
        try:
            client_w.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            await client_w.drain()
            client_w.close()
        except Exception:
            pass


def start_proxy():
    loop = asyncio.new_event_loop()

    async def main():
        server = await asyncio.start_server(_handle, "127.0.0.1", PROXY_PORT)
        async with server:
            await server.serve_forever()
    threading.Thread(target=lambda: loop.run_until_complete(main()), daemon=True).start()
    time.sleep(0.3)


# ------------------------------------------------------------------ robots.txt

class Robots:
    def __init__(self):
        self.cache = {}

    def allowed(self, url):
        p = urlsplit(url)
        origin = f"{p.scheme}://{p.netloc}"
        if origin not in self.cache:
            try:
                if public_ip(p.hostname, p.port or 443) is None:
                    raise ValueError("not public")
                req = urllib.request.Request(origin + "/robots.txt", headers={"User-Agent": USER_AGENT})
                opener = urllib.request.build_opener(urllib.request.ProxyHandler(
                    {"http": f"http://127.0.0.1:{PROXY_PORT}", "https": f"http://127.0.0.1:{PROXY_PORT}"}))
                with opener.open(req, timeout=10) as r:
                    rp = RobotRules(r.read(512 * 1024).decode("utf-8", "replace"))
            except urllib.error.HTTPError as e:
                if e.code in (401, 403) or e.code >= 500 or e.code == 429:
                    rp = RobotRules(disallow_all=True)
                else:
                    rp = RobotRules(allow_all=True)  # no robots.txt = allowed
            except Exception:
                rp = RobotRules(disallow_all=True)   # unreachable: don't guess
            self.cache[origin] = rp
        return self.cache[origin].can_fetch(ROBOTS_TOKEN, url)


# ------------------------------------------------------------------ rendering

def render(url, allow_click=False):
    from playwright.sync_api import sync_playwright
    robots = Robots()
    if not robots.allowed(url):
        return {"error": "robots"}
    captured, total, blocked, log = [], [0], [0], []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=[
            "--disable-dev-shm-usage", "--disable-gpu", "--disable-extensions", "--no-first-run",
            "--disable-quic", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
            "--renderer-process-limit=1", "--js-flags=--max-old-space-size=256",
        ], proxy={"server": f"http://127.0.0.1:{PROXY_PORT}", "bypass": "<-loopback>"})
        try:
            ctx = browser.new_context(user_agent=USER_AGENT, viewport={"width": 1280, "height": 900},
                                      locale="de-DE", service_workers="block", accept_downloads=False)
            page = ctx.new_page()

            def route(r):
                req = r.request
                u = req.url
                why = None
                if req.resource_type in ("image", "media"):
                    why = "skipped"
                elif not u.startswith(("http://", "https://")):
                    why = "scheme"
                elif not robots.allowed(u):
                    why = "robots"
                if len(log) < 150:
                    log.append(f"{why or 'ok':7s} {req.resource_type:10s} {u[:160]}")
                if why:
                    blocked[0] += 1
                    return r.abort()
                return r.continue_()
            page.route("**/*", route)

            def on_response(resp):
                try:
                    if resp.request.resource_type not in ("xhr", "fetch") or len(captured) >= MAX_JSON_COUNT:
                        return
                    ct = (resp.headers.get("content-type") or "").lower()
                    if any(x in ct for x in ("image", "font", "css", "javascript", "wasm", "octet")):
                        return
                    body = resp.body()
                    if len(body) > MAX_JSON_EACH or total[0] + len(body) > MAX_JSON_TOTAL:
                        return
                    text = body.decode("utf-8", "replace").strip()
                    if not text.startswith(("{", "[")):   # many APIs send JSON as text/html: check the body
                        return
                    json.loads(text)
                    total[0] += len(body)
                    captured.append({"url": resp.url, "body": text})
                except Exception:
                    pass
            page.on("response", on_response)

            page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
            settle(page)
            accessibility_on(page)
            text = visible_text(page)          # before any click: hero, offer, slogan live here
            clicked = guest = None
            if not any(_looks_like_shop_data(c["body"]) for c in captured):
                guest = find_guest(page)
                clicked = click_guest(page, guest) if guest and allow_click else None
                if clicked:
                    settle(page)
                    n = len(captured)
                    for _ in range(8):                 # late API calls after the click
                        page.wait_for_timeout(1000)
                        if len(captured) == n and any(_looks_like_shop_data(c["body"]) for c in captured):
                            break
                        n = len(captured)
                    after = visible_text(page)
                    if after and after not in text:
                        text = (text + "\n" + after)[:MAX_TEXT]
            html = page.content()
            return {"final_url": page.url, "title": page.title(), "html": html[:MAX_HTML], "text": text,
                    "json": captured, "clicked": clicked, "guest_button": guest[1] if guest else None,
                    "blocked": blocked[0], "requests": log}
        finally:
            browser.close()


def visible_text(page):
    try:
        return page.inner_text("body", timeout=3000)[:MAX_TEXT]
    except Exception:
        return ""


def settle(page):
    try:
        page.wait_for_load_state("networkidle", timeout=SETTLE_MS)
    except Exception:
        pass


def accessibility_on(page):
    """Flutter web draws on a canvas; its accessibility layer turns the text and buttons into DOM nodes."""
    try:
        ph = page.locator("flt-semantics-placeholder")
        if ph.count():
            ph.first.dispatch_event("click")
            page.wait_for_timeout(1200)
    except Exception:
        pass


def find_guest(page):
    """(button, label) of ONE visible 'continue as guest'-type button, or None."""
    try:
        buttons = page.get_by_role("button")
        for i in range(min(buttons.count(), 60)):
            b = buttons.nth(i)
            label = " ".join(((b.inner_text(timeout=500) or "") + " " + (b.get_attribute("aria-label") or "")).split())
            if label and len(label) <= 40 and GUEST.search(label) and not NEVER.search(label) and b.is_visible():
                return b, label
    except Exception as e:
        print(f"[renderer] looking for a guest button failed: {e}", flush=True)
    return None


def click_guest(page, guest):
    """Click it (only called when the user gave permission). Returns its label or None."""
    try:
        guest[0].click(timeout=3000)
        return guest[1]
    except Exception as e:
        print(f"[renderer] guest click failed: {e}", flush=True)
    return None


def _looks_like_shop_data(body):
    b = body[:200_000].lower()
    return ("price" in b or "mrp" in b) and ("name" in b or "title" in b)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/render":
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n, 10_000)))
            url, allow_click = body["url"], body.get("allow_click") is True
            p = urlsplit(url)
            if p.scheme not in ("http", "https") or not p.hostname or public_ip(p.hostname, p.port or 443) is None:
                return self._send(400, {"error": "not a public website"})
            t = time.time()
            out = render(url, allow_click)
            out["seconds"] = round(time.time() - t, 1)
            self._send(200, out)
        except Exception as e:
            self._send(502, {"error": f"{type(e).__name__}: {str(e)[:300]}"})

    def do_GET(self):
        self._send(200, {"ok": True}) if self.path == "/healthz" else self._send(404, {})

    def _send(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        print("[renderer]", fmt % args, flush=True)


if __name__ == "__main__":
    start_proxy()
    HTTPServer(("0.0.0.0", 9000), Handler).serve_forever()   # single-threaded = one page at a time
