"""B-split web page (optional).

Every bill gets a private link <web_url>/s/<token> (no login; same trust as the Discord board, where anyone can
already claim for anyone). The page shows the bill, lets you pick who you are, tick what you had, see what you owe,
and pay with the amount filled in (Cash App / Venmo / PayPal links read from the payer's pay info).
Payer tools (edit, split evenly, done, mark others paid) stay in Discord on purpose.

Served by the cog itself on host:port from [p]bsplitset web; put your own reverse proxy / tunnel in front of it.
"""
import json
import logging
import re
import time
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

log = logging.getLogger("red.bsplit.web")

HERE = Path(__file__).parent
TOK_RE = re.compile(r"^[A-Za-z0-9_-]{8,40}$")


def pay_links(text: str, cents: int, note: str) -> dict:
    """Pull Cash App / Venmo / PayPal / Zelle out of free-text pay info. Links carry the amount where the app allows."""
    t = text or ""
    amt = "%.2f" % (max(cents, 0) / 100)
    out, seen = [], set()

    def add(kind, label, url):
        if (kind, label.lower()) not in seen:
            seen.add((kind, label.lower()))
            out.append({"kind": kind, "label": label, "url": url})

    for h in re.findall(r"cash\.app/\$([A-Za-z0-9_-]{1,30})", t, re.I) + \
            re.findall(r"cash\s*app[^$\n]{0,20}\$([A-Za-z][A-Za-z0-9_-]{0,29})", t, re.I):
        add("cashapp", "$" + h, "https://cash.app/$%s/%s" % (h, amt))
    for h in re.findall(r"venmo\.com/(?:u/)?(?!code)([A-Za-z0-9_-]{3,30})", t, re.I) + \
            re.findall(r"venmo[^@\n]{0,20}(?<![\w.])@([A-Za-z0-9_-]{3,30})\b(?!\.\w)", t, re.I):
        add("venmo", "@" + h, "https://venmo.com/%s?txn=pay&amount=%s&note=%s" % (h, amt, quote(note[:60])))
    for m in re.findall(r"https?://(?:www\.)?venmo\.com/code\?[^\s)]+", t, re.I):
        add("venmo", "Venmo", m)
    for h in re.findall(r"paypal\.me/([A-Za-z0-9_-]{2,30})", t, re.I) + \
            re.findall(r"paypal[^@\n]{0,20}(?<![\w.])@([A-Za-z0-9_-]{2,30})\b(?!\.\w)", t, re.I):
        add("paypal", h, "https://paypal.me/%s/%s" % (h, amt))
    zelle = []
    for line in t.splitlines() + [t]:
        if re.search(r"zelle", line, re.I):
            m = re.search(r"(\(?\d{3}\)?[\s.-]*\d{3}[\s.-]*\d{4}|[\w.+-]+@[\w-]+\.[\w.]+)", line)
            if m and m.group(1) not in zelle:
                zelle.append(m.group(1))
    other = [u for u in re.findall(r"https?://[^\s)]+", t)
             if not re.search(r"cash\.app|venmo\.com|paypal\.me", u, re.I)]
    return {"links": out, "zelle": zelle, "other": other[:3]}


class WebFront:
    def __init__(self, cog, host="127.0.0.1", port=8797):
        self.cog = cog
        self.host, self.port = host, int(port)
        self.runner = None
        self.hits = {}
        self.page_html = (HERE / "web.html").read_text()

    async def start(self):
        app = web.Application(client_max_size=32 * 1024, middlewares=[self.headers_mw])
        app.add_routes([
            web.get("/", self.home),
            web.get("/s/{tok}", self.page),
            web.get("/api/s/{tok}", self.api_get),
            web.post("/api/s/{tok}/claim", self.api_claim),
            web.post("/api/s/{tok}/person", self.api_person),
            web.post("/api/s/{tok}/paid", self.api_paid),
        ])
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        await web.TCPSite(self.runner, self.host, self.port).start()
        log.info("bsplit web page on %s:%d", self.host, self.port)

    async def stop(self):
        if self.runner:
            await self.runner.cleanup()
            self.runner = None

    @web.middleware
    async def headers_mw(self, request, handler):
        extra = {"X-Robots-Tag": "noindex, nofollow", "X-Content-Type-Options": "nosniff",
                 "Referrer-Policy": "no-referrer"}   # the token is in the URL: don't leak it to pay apps
        try:
            resp = await handler(request)
        except web.HTTPException as e:
            e.headers.update(extra)
            raise
        resp.headers.update(extra)
        return resp

    # ---------------- helpers
    def ip(self, request):
        return request.headers.get("CF-Connecting-IP") or request.headers.get("X-Real-IP") or request.remote or "?"

    def limited(self, request, n=90):
        """Max n writes a minute per visitor."""
        now, key = time.time(), self.ip(request)
        q = [t for t in self.hits.get(key, []) if now - t < 60]
        q.append(now)
        self.hits[key] = q
        if len(self.hits) > 2000:
            self.hits = {k: v for k, v in self.hits.items() if v and now - v[-1] < 60}
        return len(q) > n

    def split_for(self, tok):
        if not TOK_RE.match(tok or ""):
            raise web.HTTPNotFound(text="This split link doesn't exist.")
        s = self.cog.split_by_token(tok)
        if not s:
            raise web.HTTPNotFound(text="This split link doesn't exist (or the bill was deleted).")
        return s

    async def body(self, request):
        try:
            d = await request.json()
            return d if isinstance(d, dict) else {}
        except Exception:
            raise web.HTTPBadRequest(text="bad request")

    # ---------------- pages
    async def home(self, request):
        return web.Response(text="B-split: open the link from your bill's Discord thread.", content_type="text/plain")

    async def page(self, request):
        self.split_for(request.match_info["tok"])
        return web.Response(text=self.page_html, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    async def api_get(self, request):
        s = self.split_for(request.match_info["tok"])
        return web.json_response(self.cog.web_state(s), headers={"Cache-Control": "no-store"})

    async def api_claim(self, request):
        if self.limited(request):
            raise web.HTTPTooManyRequests(text="slow down a little")
        s = self.split_for(request.match_info["tok"])
        d = await self.body(request)
        try:
            i, units = int(d.get("i")), float(d.get("units"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="bad item")
        err = await self.cog.web_claim(s["id"], str(d.get("who") or ""), i, units)
        if err:
            return web.json_response({"ok": False, "error": err}, status=400)
        return web.json_response({"ok": True, "state": self.cog.web_state(self.cog.store.get(s["id"]))})

    async def api_person(self, request):
        if self.limited(request, 20):
            raise web.HTTPTooManyRequests(text="slow down a little")
        s = self.split_for(request.match_info["tok"])
        d = await self.body(request)
        name = re.sub(r"[<>@*_`~|\\]", "", re.sub(r"\s+", " ", str(d.get("name") or ""))).strip()[:30]
        if len(name) < 2:
            return web.json_response({"ok": False, "error": "type a name (2+ letters)"}, status=400)
        if s["status"] != "open":
            return web.json_response({"ok": False, "error": "this bill is closed"}, status=400)
        key = "n:" + name
        await self.cog.add_person(s["id"], key)
        return web.json_response({"ok": True, "key": key, "state": self.cog.web_state(self.cog.store.get(s["id"]))})

    async def api_paid(self, request):
        if self.limited(request, 20):
            raise web.HTTPTooManyRequests(text="slow down a little")
        s = self.split_for(request.match_info["tok"])
        d = await self.body(request)
        err = await self.cog.web_paid(s["id"], str(d.get("who") or ""))
        if err:
            return web.json_response({"ok": False, "error": err}, status=400)
        return web.json_response({"ok": True, "state": self.cog.web_state(self.cog.store.get(s["id"]))})
