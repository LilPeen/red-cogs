"""B-split: scan & split group bills inside Discord.

[p]bsplit [title] [@people]  with a receipt photo (or as a reply to one) -> a thread with a live board.
Everyone taps Claim and picks what they had; shared plates are split between whoever picks them; tax and tip are
spread by each person's share; the cents correction goes on the payer. Payer: Edit / Split rest evenly / Done.
After Done: everyone is pinged with their amount + the payer's pay info, and "I paid" ticks them off.
Pay info: [p]bsplit pay <how to pay you>.
The receipt is read by a vision model (Ollama or any OpenAI-compatible server): [p]bsplitset.
Optional web page per bill (served by the cog itself, put it behind your own reverse proxy): [p]bsplitset web.
"""
import asyncio
import json
import logging
import re
import secrets
import sqlite3
import time
from typing import Optional

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

from . import vision
from .web import WebFront, pay_links

log = logging.getLogger("red.bsplit")

COLOR = 0x2ECC71

PROMPT = (
    "Read this receipt. Reply with JSON only: {\"merchant\":str,\"date\":str|null,\"items\":[{\"qty\":int,\"name\":str,"
    "\"price\":number}],\"subtotal\":number|null,\"tax\":number|null,\"tip\":number|null,\"tip_percent\":number|null,"
    "\"total\":number|null}. price = the line total printed on the right for that line (not per unit). qty = the "
    "leading count (1 if none). Service charge / gratuity / auto-gratuity goes in tip (and tip_percent if printed). "
    "Discounts are items with a negative price. Use null for anything you cannot read clearly; never guess hidden or "
    "cut-off numbers. Skip lines that are not purchased items (modifiers without a price, payment lines, suggested tips).")


# "sent" / "paid" in a split's thread marks people paid
PAID_RE = re.compile(r"\b(sent|paid|payed|zelled|venmoed|cash ?apped|sent it|money sent|transferred)\b|[💸✅]")
UNPAID_RE = re.compile(r"\b(unpaid|not paid|hasn'?t paid|didn'?t pay|didn'?t send|not sent)\b")
AMOUNT_RE = re.compile(r"(?<![\d/.])\$?(\d{1,5}(?:\.\d{1,2})?)(?![\d/%])")
NOPE_RE = re.compile(r"\?|\b(not|never|will|gonna|going to|later|tomorrow|tmrw|soon|when|once|haven'?t|didn'?t|can'?t|won'?t|need to)\b")


def money(c: float) -> str:
    return ("-$%.2f" % (-c / 100)) if c < 0 else ("$%.2f" % (c / 100))


def units_txt(u: float) -> str:
    return str(int(u)) if abs(u - round(u)) < 1e-9 else ("%.2f" % u).rstrip("0").rstrip(".")


def parse_amount(s: str):
    """'7%' -> ('pct', 7.0); '32.33' -> ('amt', 3233); '' -> None; junk -> ValueError."""
    s = (s or "").strip().replace("$", "").replace(",", "")
    if not s or s == "?":
        return None
    if s.endswith("%"):
        return ("pct", float(s[:-1]))
    return ("amt", round(float(s) * 100))


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(str(path))
        self.db.execute("CREATE TABLE IF NOT EXISTS splits(id INTEGER PRIMARY KEY, guild_id INT, channel_id INT, "
                        "board_id INT UNIQUE, payer_id INT, data TEXT, status TEXT, created INT, done_at INT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS pay(user_id INTEGER PRIMARY KEY, text TEXT, updated INT, source TEXT)")
        # private web link per split (own table, so a stale save of the split can't lose it)
        self.db.execute("CREATE TABLE IF NOT EXISTS webtok(split_id INTEGER PRIMARY KEY, token TEXT UNIQUE)")
        self.db.commit()

    def token_for(self, sid):
        r = self.db.execute("SELECT token FROM webtok WHERE split_id=?", (sid,)).fetchone()
        if r:
            return r[0]
        tok = secrets.token_urlsafe(12)
        self.db.execute("INSERT INTO webtok(split_id, token) VALUES (?,?)", (sid, tok))
        self.db.commit()
        return tok

    def sid_for_token(self, tok):
        r = self.db.execute("SELECT split_id FROM webtok WHERE token=?", (tok,)).fetchone()
        return r[0] if r else None

    def get_by_board(self, board_id):
        r = self.db.execute("SELECT id, channel_id, board_id, payer_id, data, status FROM splits WHERE board_id=?",
                            (board_id,)).fetchone()
        return self._row(r)

    def get(self, sid):
        r = self.db.execute("SELECT id, channel_id, board_id, payer_id, data, status FROM splits WHERE id=?",
                            (sid,)).fetchone()
        return self._row(r)

    @staticmethod
    def _row(r):
        if not r:
            return None
        d = json.loads(r[4])
        d.update(id=r[0], channel_id=r[1], board_id=r[2], payer_id=r[3], status=r[5])
        return d

    def save(self, s):
        body = {k: v for k, v in s.items() if k not in ("id", "channel_id", "board_id", "payer_id", "status")}
        self.db.execute("UPDATE splits SET data=?, status=?, board_id=?, done_at=? WHERE id=?",
                        (json.dumps(body), s["status"], s["board_id"], int(time.time()) if s["status"] != "open" else None,
                         s["id"]))
        self.db.commit()

    def create(self, guild_id, channel_id, payer_id, data):
        cur = self.db.execute("INSERT INTO splits(guild_id, channel_id, board_id, payer_id, data, status, created) "
                              "VALUES (?,?,NULL,?,?,'open',?)", (guild_id, channel_id, payer_id, json.dumps(data),
                                                                 int(time.time())))
        self.db.commit()
        return self.get(cur.lastrowid)

    def latest_in_channel(self, channel_id):
        r = self.db.execute("SELECT id FROM splits WHERE channel_id=? AND board_id IS NOT NULL AND created>? "
                            "ORDER BY id DESC LIMIT 1", (channel_id, int(time.time()) - 120 * 86400)).fetchone()
        return self.get(r[0]) if r else None

    def pay_get(self, uid):
        r = self.db.execute("SELECT text FROM pay WHERE user_id=?", (uid,)).fetchone()
        return r[0] if r else None

    def pay_set(self, uid, text, source="self"):
        self.db.execute("INSERT INTO pay(user_id, text, updated, source) VALUES (?,?,?,?) ON CONFLICT(user_id) DO UPDATE "
                        "SET text=excluded.text, updated=excluded.updated, source=excluded.source",
                        (uid, text, int(time.time()), source))
        self.db.commit()


# ---------------------------------------------------------------- math
def compute(s):
    """Per-person totals in cents. Returns dict with people {key: {...}}, unclaimed list, totals."""
    items = s["items"]
    claims = s.get("claims", {})
    items_c = sum(round(it["price"] * 100) for it in items if it["price"] > 0)
    disc_c = -sum(round(it["price"] * 100) for it in items if it["price"] < 0)
    tax_c = (round(items_c * s["tax"][1] / 100) if s["tax"][0] == "pct" else s["tax"][1]) if s.get("tax") else None
    tip_c = (round(items_c * s["tip"][1] / 100) if s["tip"][0] == "pct" else s["tip"][1]) if s.get("tip") else 0
    people, unclaimed, over = {}, [], []
    for k in s.get("people", []):
        people[k] = {"items": [], "sub": 0.0}
    for i, it in enumerate(items):
        if it["price"] <= 0:
            continue
        pc = it["price"] * 100
        q = max(1, it.get("qty", 1))
        cl = {k: u for k, u in claims.get(str(i), {}).items() if u > 0}
        tot_u = sum(cl.values())
        denom = max(q, tot_u)
        for k, u in cl.items():
            p = people.setdefault(k, {"items": [], "sub": 0.0})
            share = pc * u / denom
            p["sub"] += share
            frac = ("%s/%s" % (units_txt(u), q)) if q > 1 else ("1/%d" % len(cl) if len(cl) > 1 else "")
            p["items"].append((it["name"], frac, share))
        if tot_u < q - 1e-9:
            unclaimed.append((i, q - tot_u, pc * (q - tot_u) / q))
        if q > 1 and tot_u > q + 1e-9:
            over.append((i, tot_u, q))
    extra = (tax_c or 0) + tip_c - disc_c
    for k, p in people.items():
        ratio = p["sub"] / items_c if items_c else 0
        p["tax"] = (tax_c or 0) * ratio
        p["tip"] = tip_c * ratio
        p["disc"] = disc_c * ratio
        # each piece rounded on its own (like Scan & Split), so the shown lines add up to the total
        p["total"] = sum(round(v) for _, _, v in p["items"]) + round(p["tax"]) + round(p["tip"]) - round(p["disc"])
        p["corr"] = 0
    unc_c = sum(u[2] for u in unclaimed)
    unc_total = round(unc_c * (1 + extra / items_c)) if items_c else 0
    grand = items_c + (tax_c or 0) + tip_c - disc_c
    if not unclaimed and people:
        diff = grand - sum(p["total"] for p in people.values())
        k = "u%d" % s["payer_id"] if "u%d" % s["payer_id"] in people else max(people, key=lambda x: people[x]["total"])
        people[k]["total"] += diff
        people[k]["corr"] = diff
    return {"people": people, "unclaimed": unclaimed, "unc_total": unc_total, "over": over, "items_c": items_c,
            "tax_c": tax_c, "tip_c": tip_c, "disc_c": disc_c, "grand": grand}


def who(k):
    return ("<@%s>" % k[1:]) if k.startswith("u") else k[2:]


# ---------------------------------------------------------------- views
class BoardView(discord.ui.View):
    """Persistent buttons on every board (looked up by message id), registered once at load."""

    def __init__(self, cog, done=False):
        super().__init__(timeout=None)
        self.cog = cog
        B = discord.ButtonStyle
        # payer actions are the payer's only -> everyone sees just their own buttons, the payer's
        # tools sit behind one ⚙️ Payer button that opens a private panel (only the payer, or the bot owner, can open it).
        if not done:
            rows = [(("Claim", "🙋", "claim", B.primary), ("Pay info", "💳", "payinfo", B.secondary),
                     ("Payer", "⚙️", "payer", B.secondary))]
        else:
            rows = [(("I paid", "💸", "paid", B.success), ("Pay info", "💳", "payinfo", B.secondary),
                     ("Payer", "⚙️", "payer", B.secondary))]
        for r, row in enumerate(rows):
            for label, emoji, cid, style in row:
                self.add_item(Btn(cog, label, emoji, "bsplit:" + cid, style, r))


class LegacyView(discord.ui.View):
    """Old board buttons (before the ⚙️ Payer panel) keep working until those boards refresh."""

    def __init__(self, cog):
        super().__init__(timeout=None)
        for cid in ("edit", "even", "done", "oneeach", "nudge", "markpaid", "reopen"):
            self.add_item(Btn(cog, cid, None, "bsplit:" + cid, discord.ButtonStyle.secondary, 0 if len(self.children) < 5 else 1))


class PayerPanel(discord.ui.View):
    """Private (ephemeral) panel with the payer's tools."""

    def __init__(self, cog, s):
        super().__init__(timeout=900)
        self.cog, self.sid = cog, s["id"]
        B = discord.ButtonStyle
        if s["status"] == "open":
            items = (("Edit bill", "✏️", "edit", B.secondary, 0), ("One each", "🍽️", "oneeach", B.secondary, 0),
                     ("Split rest", "➗", "even", B.secondary, 0), ("Split all evenly", "🟰", "evenall", B.secondary, 1),
                     ("Nudge", "🔔", "nudge", B.secondary, 1), ("Done", "✅", "done", B.success, 1))
        else:
            items = (("Mark paid", "☑️", "markpaid", B.secondary, 0), ("Nudge", "🔔", "nudge", B.secondary, 0),
                     ("Reopen", "↩️", "reopen", B.secondary, 0))
        for label, emoji, what, style, row in items:
            b = discord.ui.Button(label=label, emoji=emoji, style=style, row=row)
            b.callback = self.make_cb(what)
            self.add_item(b)

    def make_cb(self, what):
        async def cb(interaction: discord.Interaction):
            s = self.cog.store.get(self.sid)
            await self.cog.on_button(interaction, what, s)
            if not interaction.response.is_done():
                await interaction.response.send_message("Done ✅", ephemeral=True)
        return cb


class ConfirmView(discord.ui.View):
    def __init__(self, cog, sid, what, label):
        super().__init__(timeout=300)
        self.cog, self.sid, self.what = cog, sid, what
        b = discord.ui.Button(label=label, style=discord.ButtonStyle.danger)
        b.callback = self.go
        self.add_item(b)

    async def go(self, interaction: discord.Interaction):
        await interaction.response.defer()
        msg = await self.cog.split_all_evenly(self.sid)
        await interaction.edit_original_response(content=msg, view=None)


class Btn(discord.ui.Button):
    def __init__(self, cog, label, emoji, cid, style, row=0):
        super().__init__(label=label, emoji=emoji, custom_id=cid, style=style, row=row)  # emoji may be None
        self.cog = cog

    async def callback(self, interaction: discord.Interaction):
        try:
            await self.cog.on_button(interaction, self.custom_id.split(":", 1)[1])
        except Exception:
            log.exception("bsplit button %s", self.custom_id)
            if not interaction.response.is_done():
                await interaction.response.send_message("Something broke, sorry. Try again.", ephemeral=True)


class ClaimView(discord.ui.View):
    """Ephemeral: pick the items `target` had."""

    def __init__(self, cog, sid, target, chooser):
        super().__init__(timeout=900)
        self.cog, self.sid, self.target, self.chooser = cog, sid, target, chooser
        s = cog.store.get(sid)
        mine = {int(i) for i, c in s.get("claims", {}).items() if c.get(target, 0) > 0}
        idx = [i for i, it in enumerate(s["items"]) if it["price"] > 0][:100]
        for n in range(0, len(idx), 25):
            chunk = idx[n:n + 25]
            sel = discord.ui.Select(placeholder="What did %s have?%s" % ("you" if target == "u%d" % chooser else "they",
                                                                        " (%d-%d)" % (n + 1, n + len(chunk)) if len(idx) > 25 else ""),
                                    min_values=0, max_values=len(chunk), row=n // 25)
            for i in chunk:
                it = s["items"][i]
                q = it.get("qty", 1)
                sel.add_option(label=("%s× %s" % (q, it["name"]) if q > 1 else it["name"])[:100], value=str(i),
                               description=money(round(it["price"] * 100)) + (" total, pick how many next" if q > 1 else ""),
                               default=i in mine)
            sel.callback = self.make_cb(sel, chunk)
            self.add_item(sel)
        b = discord.ui.Button(label="Claim for someone else", emoji="👤", style=discord.ButtonStyle.secondary, row=4)
        b.callback = self.other
        self.add_item(b)

    def make_cb(self, sel, chunk):
        async def cb(interaction: discord.Interaction):
            # answer Discord first (3 s limit); saving + redrawing the board can take longer
            await interaction.response.defer()
            picked = {int(v) for v in sel.values}
            multi = await self.cog.set_claims(self.sid, self.target, chunk, picked)
            s = self.cog.store.get(self.sid)
            txt = self.cog.claim_summary(s, self.target)
            if multi:
                await interaction.edit_original_response(content=txt, view=self)
                await interaction.followup.send("How many of these did %s have?" % (
                    "you" if self.target == "u%d" % self.chooser else who(self.target)),
                    view=QtyView(self.cog, self.sid, self.target, multi), ephemeral=True)
            else:
                await interaction.edit_original_response(content=txt, view=self)
        return cb

    async def other(self, interaction: discord.Interaction):
        await interaction.response.send_message("Who are you claiming for?", view=OtherView(self.cog, self.sid),
                                                ephemeral=True)


class QtyView(discord.ui.View):
    def __init__(self, cog, sid, target, idxs):
        super().__init__(timeout=900)
        self.cog, self.sid, self.target = cog, sid, target
        s = cog.store.get(sid)
        for row, i in enumerate(idxs[:5]):
            it = s["items"][i]
            q = int(it.get("qty", 1))
            cur = s["claims"].get(str(i), {}).get(target, 1)
            sel = discord.ui.Select(placeholder="%s: how many?" % it["name"][:80], min_values=1, max_values=1, row=row)
            for n in range(1, min(q, 25) + 1):
                sel.add_option(label="%d of %d × %s" % (n, q, it["name"])[:100], value=str(n), default=abs(n - cur) < 1e-9)
            sel.callback = self.make_cb(sel, i)
            self.add_item(sel)

    def make_cb(self, sel, i):
        async def cb(interaction: discord.Interaction):
            await interaction.response.defer()
            await self.cog.set_units(self.sid, self.target, i, float(sel.values[0]))
            s = self.cog.store.get(self.sid)
            await interaction.edit_original_response(content=self.cog.claim_summary(s, self.target), view=self)
        return cb


class OtherView(discord.ui.View):
    def __init__(self, cog, sid):
        super().__init__(timeout=900)
        self.cog, self.sid = cog, sid
        us = discord.ui.UserSelect(placeholder="Someone on Discord", min_values=1, max_values=1)
        us.callback = self.picked_user
        self.us = us
        self.add_item(us)
        b = discord.ui.Button(label="Not on Discord: type a name", emoji="✍️", style=discord.ButtonStyle.secondary)
        b.callback = self.name
        self.add_item(b)

    async def picked_user(self, interaction: discord.Interaction):
        u = self.us.values[0]
        await self.cog.add_person(self.sid, "u%d" % u.id)
        await interaction.response.edit_message(content="Claiming for %s:" % u.mention,
                                                view=ClaimView(self.cog, self.sid, "u%d" % u.id, interaction.user.id))

    async def name(self, interaction: discord.Interaction):
        await interaction.response.send_modal(NameModal(self.cog, self.sid))


class NameModal(discord.ui.Modal, title="Someone not on Discord"):
    nm = discord.ui.TextInput(label="Their name", max_length=40, placeholder="e.g. Mom, a coworker, a plus-one")

    def __init__(self, cog, sid):
        super().__init__()
        self.cog, self.sid = cog, sid

    async def on_submit(self, interaction: discord.Interaction):
        key = "n:" + re.sub(r"\s+", " ", str(self.nm.value)).strip()[:40]
        await interaction.response.defer(ephemeral=True)
        await self.cog.add_person(self.sid, key)
        await interaction.followup.send("Claiming for **%s**:" % key[2:], ephemeral=True,
                                                view=ClaimView(self.cog, self.sid, key, interaction.user.id))


class EditModal(discord.ui.Modal, title="Edit the bill"):
    def __init__(self, cog, s):
        super().__init__()
        self.cog, self.sid = cog, s["id"]
        lines = "\n".join("%s | %s | %.2f" % (it.get("qty", 1), it["name"], it["price"]) for it in s["items"])
        self.title_in = discord.ui.TextInput(label="Title", default=s.get("title", "")[:100], max_length=100, required=False)
        self.items_in = discord.ui.TextInput(label="Items (qty | name | line total)",
                                             style=discord.TextStyle.paragraph, default=lines[:4000], max_length=4000,
                                             required=False, placeholder="1 | Zero Pepsi | 4.00\n11 | HP + BBQ Dinner | 439.89")
        self.tax_in = discord.ui.TextInput(label="Tax (7% or 32.33, 0 if none)", required=False, max_length=12,
                                           default=self.fmt(s.get("tax")))
        self.tip_in = discord.ui.TextInput(label="Tip (18% or 83.14, blank if none)", required=False, max_length=12,
                                           default=self.fmt(s.get("tip")))
        for x in (self.title_in, self.items_in, self.tax_in, self.tip_in):
            self.add_item(x)

    @staticmethod
    def fmt(v):
        if not v:
            return ""
        return ("%g%%" % v[1]) if v[0] == "pct" else ("%.2f" % (v[1] / 100))

    async def on_submit(self, interaction: discord.Interaction):
        try:
            items = []
            for ln in str(self.items_in.value).splitlines():
                if not ln.strip():
                    continue
                parts = [p.strip() for p in ln.split("|")]
                if len(parts) == 2:
                    parts = ["1"] + parts
                if len(parts) != 3:
                    raise ValueError("line '%s' needs qty | name | price" % ln[:50])
                items.append({"qty": max(1, int(float(parts[0]))), "name": parts[1][:80],
                              "price": float(parts[2].replace("$", "").replace(",", ""))})
            tax, tip = parse_amount(self.tax_in.value), parse_amount(self.tip_in.value)
        except ValueError as e:
            await interaction.response.send_message("Couldn't read that: %s. Nothing changed." % e, ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        await self.cog.apply_edit(self.sid, str(self.title_in.value).strip(), items, tax, tip)
        await interaction.followup.send("Updated ✅", ephemeral=True)


class PayModal(discord.ui.Modal, title="How people pay you"):
    txt = discord.ui.TextInput(label="Cash App / Venmo / Zelle / PayPal", style=discord.TextStyle.paragraph,
                               max_length=600, placeholder="Cash App: $name\nVenmo: @name\nZelle: phone or email")

    def __init__(self, cog, current):
        super().__init__()
        self.cog = cog
        if current:
            self.txt.default = current[:600]

    async def on_submit(self, interaction: discord.Interaction):
        self.cog.store.pay_set(interaction.user.id, str(self.txt.value).strip())
        await interaction.response.send_message("Saved. B-split shows this when you pay for a bill. ✅", ephemeral=True)


class OneEachView(discord.ui.View):
    def __init__(self, cog, s, idxs):
        super().__init__(timeout=600)
        self.cog, self.sid = cog, s["id"]
        sel = discord.ui.Select(placeholder="Give everyone 1 of...", min_values=1, max_values=1)
        for i in idxs[:25]:
            it = s["items"][i]
            sel.add_option(label=("%s× %s" % (it["qty"], it["name"]))[:100], value=str(i))
        sel.callback = self.cb
        self.sel = sel
        self.add_item(sel)

    async def cb(self, interaction: discord.Interaction):
        await interaction.response.defer()
        msg = await self.cog.one_each(self.sid, int(self.sel.values[0]))
        await interaction.edit_original_response(content=msg, view=None)


class MarkPaidView(discord.ui.View):
    def __init__(self, cog, s):
        super().__init__(timeout=600)
        self.cog, self.sid = cog, s["id"]
        payer = "u%d" % s["payer_id"]
        keys = [k for k in compute(s)["people"] if k != payer][:25]
        sel = discord.ui.Select(placeholder="Who has paid you?", min_values=0, max_values=max(1, len(keys)))
        for k in keys:
            label = cog.name_of(k, s)
            sel.add_option(label=label[:100], value=k, default=k in s.get("paid", []))
        sel.callback = self.cb
        self.sel = sel
        self.add_item(sel)

    async def cb(self, interaction: discord.Interaction):
        await interaction.response.defer()
        await self.cog.set_paid(self.sid, set(self.sel.values), replace=True)
        await interaction.edit_original_response(content="Updated ✅", view=None)


# ---------------------------------------------------------------- cog
class BSplit(commands.Cog):
    """B-split: scan a receipt and split the bill in a thread."""

    def __init__(self, bot):
        self.bot = bot
        self.store = Store(cog_data_path(self) / "bsplit.db")
        self.config = Config.get_conf(self, identifier=0xB5B117, force_registration=True)
        # web_url empty = no web page; vision_model empty = no receipt reading (people type the items)
        self.config.register_global(vision_url="http://localhost:11434", vision_model="", vision_api="ollama",
                                    web_url="", web_host="127.0.0.1", web_port=8797)
        self.web_base = ""
        self.locks = {}
        self.session = None
        self.web = None
        self.web_live = False   # links only show once the public web URL really answers (see web_watch)
        self._soon = set()

    async def cog_load(self):
        self.session = aiohttp.ClientSession()
        self.bot.add_view(BoardView(self, done=False))
        self.bot.add_view(BoardView(self, done=True))
        self.bot.add_view(LegacyView(self))
        asyncio.create_task(self.refresh_all())
        self.reminder_task = asyncio.create_task(self.reminder_loop())
        self.web_task = None
        await self.start_web()

    async def start_web(self):
        """(Re)start the optional web page from the settings."""
        if getattr(self, "web_task", None):
            self.web_task.cancel()
            self.web_task = None
        if self.web:
            await self.web.stop()
            self.web = None
        g = await self.config.all()
        self.web_base = (g["web_url"] or "").rstrip("/")
        self.web_live = False
        if not self.web_base:
            return
        try:
            self.web = WebFront(self, g["web_host"], g["web_port"])
            await self.web.start()
        except Exception:
            log.exception("bsplit web page didn't start (Discord side still works)")
            self.web = None
            return
        self.web_task = asyncio.create_task(self.web_watch())

    async def cog_unload(self):
        if getattr(self, "reminder_task", None):
            self.reminder_task.cancel()
        if getattr(self, "web_task", None):
            self.web_task.cancel()
        if self.web:
            await self.web.stop()
        if self.session:
            await self.session.close()

    async def channel(self, cid):
        ch = self.bot.get_channel(cid)
        if ch is None:
            try:
                ch = await self.bot.fetch_channel(cid)
            except discord.HTTPException:
                return None
        return ch

    def unpaid(self, s):
        c = compute(s)
        payer = "u%d" % s["payer_id"]
        return {k: p["total"] - s.get("paid_amt", {}).get(k, 0) for k, p in c["people"].items()
                if k != payer and k not in s.get("paid", [])}

    async def refresh_all(self):
        """Redraw recent boards so they pick up layout/button changes."""
        await self.bot.wait_until_red_ready()
        for (sid,) in self.store.db.execute("SELECT id FROM splits WHERE board_id IS NOT NULL AND created>?",
                                            (int(time.time()) - 30 * 86400,)).fetchall():
            try:
                await self.refresh(self.store.get(sid))
            except Exception as e:
                log.info("bsplit: board %s not refreshed: %s", sid, e)

    async def split_all_evenly(self, sid):
        async with self.lock(sid):
            s = self.store.get(sid)
            ppl = list(dict.fromkeys(s["people"] + ["u%d" % s["payer_id"]]))
            s["claims"] = {str(i): {k: it.get("qty", 1) / len(ppl) for k in ppl}
                           for i, it in enumerate(s["items"]) if it["price"] > 0}
            self.store.save(s)
        s = self.store.get(sid)
        await self.refresh(s)
        return "Split everything evenly between %d people (%s each before rounding)." % (
            len(ppl), money(compute(s)["grand"] / len(ppl)))

    async def reminder_loop(self):
        """One thread ping, 3 days after Done, to whoever still owes."""
        await self.bot.wait_until_red_ready()
        while True:
            try:
                rows = self.store.db.execute("SELECT id FROM splits WHERE status='done' AND created>?",
                                             (int(time.time()) - 60 * 86400,)).fetchall()
                for (sid,) in rows:
                    s = self.store.get(sid)
                    if s.get("reminded") or time.time() - s.get("done_ts", time.time()) < 3 * 86400:
                        continue
                    owe = self.unpaid(s)
                    s["reminded"] = True
                    self.store.save(s)
                    if not owe:
                        continue
                    ch = await self.channel(s["channel_id"])
                    if ch is None:
                        continue
                    lines = ["%s %s" % (who(k), money(v)) for k, v in owe.items()]
                    await ch.send(("⏰ Friendly reminder: still owed to <@%d> for **%s**:\n%s\nSent it? Say **sent** here "
                                   "or tap 💸 I paid on the bill." % (s["payer_id"], s.get("title") or "the bill",
                                                                     "\n".join(lines)))[:2000],
                                  allowed_mentions=discord.AllowedMentions(users=[discord.Object(int(k[1:])) for k in owe
                                                                                  if k.startswith("u")]))
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("bsplit reminder loop")
            await asyncio.sleep(1800)

    async def red_delete_data_for_user(self, *, requester, user_id):
        self.store.db.execute("DELETE FROM pay WHERE user_id=?", (user_id,))
        self.store.db.commit()

    def lock(self, sid):
        return self.locks.setdefault(sid, asyncio.Lock())

    def name_of(self, k, s=None):
        if k.startswith("n:"):
            return k[2:]
        uid = int(k[1:])
        for g in self.bot.guilds:
            m = g.get_member(uid)
            if m:
                return m.display_name
        u = self.bot.get_user(uid)
        return u.display_name if u else "someone"

    async def is_boss(self, s, user):
        return user.id == s["payer_id"] or await self.bot.is_owner(user)   # payer only (+ bot owner)

    # ---------------- receipt reading
    async def read_receipt(self, data: bytes) -> dict:
        g = await self.config.all()
        key = (await self.bot.get_shared_api_tokens("vision")).get("api_key", "")
        raw = await vision.ask(self.session, {"url": g["vision_url"], "model": g["vision_model"], "api": g["vision_api"]},
                               PROMPT, data, json_mode=True, max_tokens=1500, temperature=0, api_key=key, timeout=240)
        return vision.first_json(raw) or {}

    @staticmethod
    def clean(r: dict) -> dict:
        """The model reads items well but invents hidden totals: only keep numbers that add up."""
        items, warn = [], []
        for it in r.get("items") or []:
            try:
                p = float(it.get("price"))
                q = max(1, int(float(it.get("qty") or 1)))
                nm = str(it.get("name") or "").strip()
            except (TypeError, ValueError):
                continue
            if nm and abs(p) < 100000:
                items.append({"qty": q, "name": nm[:80], "price": round(p, 2)})
        items_c = sum(round(i["price"] * 100) for i in items if i["price"] > 0)

        def num(x):
            try:
                return round(float(x) * 100) if x is not None else None
            except (TypeError, ValueError):
                return None
        sub, tax, tip, total = num(r.get("subtotal")), num(r.get("tax")), num(r.get("tip")), num(r.get("total"))
        try:
            pct = float(r.get("tip_percent")) if r.get("tip_percent") is not None else None
        except (TypeError, ValueError):
            pct = None
        if sub is not None and items_c and abs(sub - items_c) > 2:
            warn.append("items add up to %s but the receipt subtotal says %s" % (money(items_c), money(sub)))
        tip_v = ("pct", pct) if pct and 0 < pct <= 40 else (("amt", tip) if tip and items_c and tip <= items_c * 0.4 else None)
        tip_c = (round(items_c * tip_v[1] / 100) if tip_v and tip_v[0] == "pct" else (tip_v[1] if tip_v else 0))
        tax_v = None
        if tax is not None and items_c and 0 <= tax <= items_c * 0.15:
            if total is None or abs(items_c + tax + tip_c - total) <= 5 or abs(items_c + tax - total) <= 5:
                tax_v = ("amt", tax)
        if tax_v is None and total is not None and items_c:
            t = total - items_c - tip_c
            if 0 <= t <= items_c * 0.15:
                tax_v = ("amt", t)
                warn.append("tax worked out from the total")
        if tax_v is None:
            warn.append("couldn't read the tax: payer, tap ✏️ Edit (e.g. 7% or 32.33, or 0)")
        return {"items": items, "tax": tax_v, "tip": tip_v, "warn": warn,
                "title": str(r.get("merchant") or "").strip()[:80], "date": str(r.get("date") or "")[:20]}

    # ---------------- board
    def board_embed(self, s):
        c = compute(s)
        done = s["status"] != "open"
        settled = done and all(k in s.get("paid", []) or k == "u%d" % s["payer_id"] for k in c["people"])
        title = "🧾 B-split: %s" % (s.get("title") or "bill")
        if settled:
            title = "✅ Settled: " + (s.get("title") or "bill")
        claims = s.get("claims", {})
        lines = ["Paid by <@%d>%s" % (s["payer_id"], (" · " + s["date"]) if s.get("date") else "")]
        if self.web_live:
            lines.append("🌐 [Open on the web](%s): bigger view, claim, pay links" % self.web_url(s))
        lines.append("")
        for i, it in enumerate(s["items"]):
            q = it.get("qty", 1)
            cl = {k: u for k, u in claims.get(str(i), {}).items() if u > 0}
            if it["price"] < 0:
                lines.append("**%d. %s** %s\n ↳ discount, shared by everyone" % (i + 1, it["name"], money(round(it["price"] * 100))))
                continue
            # phone layout: item + price on one line, who had it on the next
            who_txt = ", ".join((who(k) + (" ×%s" % units_txt(u) if q > 1 and abs(u - 1) > 1e-9 else "")) for k, u in cl.items())
            left = q - sum(cl.values())
            tag = ("**%s left**" % units_txt(left)) if left > 1e-9 and q > 1 else ("" if cl else "**unclaimed**")
            lines.append("**%d. %s%s** · %s" % (i + 1, ("%s× " % q) if q > 1 else "", it["name"], money(round(it["price"] * 100))))
            lines.append(" ↳ " + " · ".join(x for x in (who_txt, tag) if x))
        lines.append("")
        tax_txt = ("Tax " + money(c["tax_c"]) + (" (%g%%)" % s["tax"][1] if s["tax"][0] == "pct" else "")) if s.get("tax") \
            else "Tax ❓"
        tip_txt = ("Tip " + money(c["tip_c"]) + (" (%g%%)" % s["tip"][1] if s["tip"][0] == "pct" else "")) if s.get("tip") \
            else "No tip"
        lines.append("Items %s · %s\n%s · **Total %s**" % (money(c["items_c"]), tax_txt, tip_txt, money(c["grand"])))
        for w in s.get("warn", []):
            lines.append("⚠️ " + w)
        for i, tu, q in c["over"]:
            lines.append("⚠️ %s: %s claimed but only %d on the bill (split between them)" % (s["items"][i]["name"], units_txt(tu), q))
        e = discord.Embed(title=title[:256], description="\n".join(lines)[:4000], color=COLOR if not done else 0x95A5A6,
                          url=self.web_url(s) if self.web_live else None)
        owes, waiting = [], []
        payer = "u%d" % s["payer_id"]
        for k, p in sorted(c["people"].items(), key=lambda x: -x[1]["total"]):
            if not p["items"] and k != payer:
                waiting.append(who(k) + (" ✅" if k in s.get("paid", []) else ""))
                continue
            if k == payer:
                mark = " (paid the bill)"
            elif k in s.get("paid", []):
                amt = s.get("paid_amt", {}).get(k)
                mark = " ✅ paid" + ((" (%s extra)" % money(amt - p["total"])) if amt and amt - p["total"] >= 1 else "")
            elif s.get("paid_amt", {}).get(k):
                amt = s["paid_amt"][k]
                mark = " 💰 sent %s, **%s left**" % (money(amt), money(p["total"] - amt))
            else:
                mark = " ⏳" if done else ""
            owes.append("%s **%s**%s" % (who(k), money(p["total"]), mark))
        if waiting:
            owes.append("Nothing claimed yet: " + ", ".join(waiting))
        if c["unclaimed"]:
            owes.append("Unclaimed: **%s**" % money(c["unc_total"]))
        if owes:
            e.add_field(name="Who owes what", value="\n".join(owes)[:1024], inline=False)
        if not done:
            e.set_footer(text="Tap 🙋 Claim and pick what you had. Shared plates get split. Payer: ⚙️")
        elif not settled:
            e.set_footer(text="Paid? Tap 💸 I paid or say \"sent\" here.")
        return e

    async def refresh(self, s, interaction: Optional[discord.Interaction] = None):
        emb, view = self.board_embed(s), BoardView(self, done=s["status"] != "open")
        if interaction is not None and interaction.message and interaction.message.id == s["board_id"] \
                and not interaction.response.is_done():
            await interaction.response.edit_message(embed=emb, view=view)
            return
        if interaction is not None and not interaction.response.is_done():
            await interaction.response.defer()   # answer within Discord's 3 s before the slower board edit
        ch = self.bot.get_channel(s["channel_id"])
        if ch is None:
            ch = await self.bot.fetch_channel(s["channel_id"])
        await ch.get_partial_message(s["board_id"]).edit(embed=emb, view=view)

    # ---------------- web page
    def web_url(self, s):
        return "%s/s/%s" % (self.web_base, self.store.token_for(s["id"]))

    def split_by_token(self, tok):
        sid = self.store.sid_for_token(tok)
        return self.store.get(sid) if sid else None

    def avatar_of(self, k):
        if not k.startswith("u"):
            return None
        uid = int(k[1:])
        for g in self.bot.guilds:
            m = g.get_member(uid)
            if m:
                return m.display_avatar.replace(size=64).url
        u = self.bot.get_user(uid)
        return u.display_avatar.replace(size=64).url if u else None

    def web_state(self, s):
        c = compute(s)
        payer = "u%d" % s["payer_id"]
        paid, sent = set(s.get("paid", [])), s.get("paid_amt", {})
        title = s.get("title") or "bill"
        pay_text = self.store.pay_get(s["payer_id"]) or ""
        keys = list(dict.fromkeys([payer] + s.get("people", []) + list(c["people"])))
        people = []
        for k in keys:
            p = c["people"].get(k) or {"items": [], "total": 0, "tax": 0, "tip": 0, "disc": 0, "corr": 0}
            left = max(0, p["total"] - sent.get(k, 0))
            people.append({
                "key": k, "name": self.name_of(k, s), "avatar": self.avatar_of(k), "discord": k.startswith("u"),
                "payer": k == payer, "total": p["total"], "paid": k in paid, "sent": sent.get(k, 0), "left": left,
                "items": [[n, f, round(v)] for n, f, v in p["items"]],
                "tax": round(p["tax"]), "tip": round(p["tip"]), "disc": round(p["disc"]), "corr": p["corr"],
                "pay": pay_links(pay_text, left, "B-split: " + title) if k != payer else None})
        items = []
        for i, it in enumerate(s["items"]):
            q = it.get("qty", 1)
            cl = {k: u for k, u in s.get("claims", {}).get(str(i), {}).items() if u > 0}
            items.append({"i": i, "qty": q, "name": it["name"], "price": round(it["price"] * 100),
                          "claims": [{"key": k, "units": u} for k, u in cl.items()],
                          "left": max(0, q - sum(cl.values())) if it["price"] > 0 else 0})
        ch = self.bot.get_channel(s["channel_id"])
        link = ("https://discord.com/channels/%d/%d/%d" % (ch.guild.id, s["channel_id"], s["board_id"])
                if ch is not None and getattr(ch, "guild", None) and s.get("board_id") else None)
        settled = s["status"] != "open" and all(k in paid or k == payer for k in c["people"])
        return {"title": title, "date": s.get("date") or "", "status": s["status"], "settled": settled, "payer": payer,
                "people": people, "items": items, "warn": s.get("warn", []), "tax_set": bool(s.get("tax")),
                "totals": {"items": c["items_c"], "tax": c["tax_c"] or 0, "tip": c["tip_c"], "disc": c["disc_c"],
                           "grand": c["grand"], "unclaimed": c["unc_total"]},
                "pay_text": pay_text[:600], "discord": link}

    async def web_watch(self):
        """Turn the web links on (and redraw recent boards) once the public web URL answers from outside;
        off again if it stops answering for a while. Checks every 5 min."""
        await self.bot.wait_until_red_ready()
        fails = 0
        while True:
            ok = False
            try:
                async with self.session.get(self.web_base + "/", timeout=aiohttp.ClientTimeout(total=20)) as r:
                    ok = r.status == 200 and "B-split" in await r.text()
            except Exception:
                ok = False
            fails = 0 if ok else fails + 1
            if ok and not self.web_live:
                self.web_live = True
                log.info("bsplit: %s answers, web links on", self.web_base)
                await self.refresh_all()
            elif self.web_live and fails >= 6:
                self.web_live = False
                log.warning("bsplit: %s stopped answering, web links hidden", self.web_base)
                await self.refresh_all()
            await asyncio.sleep(300)

    def refresh_soon(self, sid, delay=2.5):
        """Web clicks come fast; redraw the Discord board once they settle (Discord limits message edits)."""
        if sid in self._soon:
            return

        async def go():
            await asyncio.sleep(delay)
            self._soon.discard(sid)
            try:
                await self.refresh(self.store.get(sid))
            except Exception as e:
                log.info("bsplit: board %s not refreshed after web change: %s", sid, e)
        self._soon.add(sid)
        asyncio.create_task(go())

    async def web_claim(self, sid, who_k, i, units):
        async with self.lock(sid):
            s = self.store.get(sid)
            payer = "u%d" % s["payer_id"]
            if s["status"] != "open":
                return "This bill is closed. Ask the payer to reopen it in Discord."
            if who_k != payer and who_k not in s["people"]:
                return "Pick who you are first."
            if not (0 <= i < len(s["items"])) or s["items"][i]["price"] <= 0:
                return "That item isn't on the bill."
            q = max(1, int(s["items"][i].get("qty", 1)))
            n = max(0, min(q, int(round(units))))
            cl = s["claims"].setdefault(str(i), {})
            if n:
                cl[who_k] = n
            else:
                cl.pop(who_k, None)
            if who_k not in s["people"]:
                s["people"].append(who_k)
            self.store.save(s)
        self.refresh_soon(sid)
        return None

    async def web_paid(self, sid, who_k):
        s = self.store.get(sid)
        payer = "u%d" % s["payer_id"]
        if s["status"] == "open":
            return "The payer hasn't closed the bill yet, so amounts can still change. Pay once it says Done."
        if who_k == payer or who_k not in compute(s)["people"]:
            return "Pick who you are first."
        if who_k in s.get("paid", []):
            return None
        await self.set_paid(sid, {who_k})
        ch = self.bot.get_channel(s["channel_id"])
        if ch is not None:
            try:
                await ch.send("🌐 **%s** marked paid on the web page. <@%d>, it's on the board; ☑️ Mark paid fixes mistakes."
                              % (discord.utils.escape_markdown(self.name_of(who_k, s)), s["payer_id"]),
                              allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass
        return None

    def claim_summary(self, s, target):
        c = compute(s)
        p = c["people"].get(target)
        if not p or not p["items"]:
            return "Nothing picked yet for %s." % who(target)
        bits = ["%s%s %s" % (n, (" (%s)" % f) if f else "", money(round(v))) for n, f, v in p["items"]]
        return "%s so far: **%s** (%s, + tax/tip). Change the picks anytime." % (
            who(target), money(p["total"]), "; ".join(bits)[:1500])

    # ---------------- state changes
    async def add_person(self, sid, key):
        async with self.lock(sid):
            s = self.store.get(sid)
            if key not in s["people"]:
                s["people"].append(key)
                self.store.save(s)
        await self.refresh(self.store.get(sid))

    async def set_claims(self, sid, target, chunk, picked):
        async with self.lock(sid):
            s = self.store.get(sid)
            if target not in s["people"]:
                s["people"].append(target)
            multi = []
            for i in chunk:
                c = s["claims"].setdefault(str(i), {})
                if i in picked:
                    if target not in c:
                        c[target] = 1
                        if s["items"][i].get("qty", 1) > 1:
                            multi.append(i)
                else:
                    c.pop(target, None)
            self.store.save(s)
        await self.refresh(self.store.get(sid))
        return multi

    async def set_units(self, sid, target, i, n):
        async with self.lock(sid):
            s = self.store.get(sid)
            s["claims"].setdefault(str(i), {})[target] = n
            self.store.save(s)
        await self.refresh(self.store.get(sid))

    async def apply_edit(self, sid, title, items, tax, tip):
        async with self.lock(sid):
            s = self.store.get(sid)
            old = s["items"]
            remap = {}
            for i, it in enumerate(items):  # keep claims for items that kept their name
                j = next((j for j, o in enumerate(old) if o["name"].lower() == it["name"].lower() and j not in remap.values()), None)
                if j is not None:
                    remap[i] = j
            s["claims"] = {str(i): s["claims"].get(str(j), {}) for i, j in remap.items()}
            s["items"], s["tax"], s["tip"] = items, tax, tip
            if title:
                s["title"] = title
            s["warn"] = [] if tax else ["no tax set: payer, tap ✏️ Edit (0 if none)"]
            self.store.save(s)
        await self.refresh(self.store.get(sid))

    async def record_payment(self, sid, key, cents):
        """Someone sent part (or all) of their share; fully paid once within 5 cents."""
        async with self.lock(sid):
            s = self.store.get(sid)
            amt = s.setdefault("paid_amt", {})
            amt[key] = amt.get(key, 0) + cents
            owed = compute(s)["people"].get(key, {}).get("total", 0)
            full = amt[key] >= owed - 5
            if full and key not in s.get("paid", []):
                s["paid"] = sorted(set(s.get("paid", [])) | {key})
            self.store.save(s)
        await self.set_paid(sid, set())
        return full

    async def set_paid(self, sid, keys, replace=False):
        async with self.lock(sid):
            s = self.store.get(sid)
            s["paid"] = sorted(keys if replace else set(s.get("paid", [])) | keys)
            if replace:
                s["paid_amt"] = {k: v for k, v in s.get("paid_amt", {}).items() if k in s["paid"]}
            self.store.save(s)
        s = self.store.get(sid)
        await self.refresh(s)
        c = compute(s)
        payer = "u%d" % s["payer_id"]
        if all(k in s["paid"] or k == payer for k in c["people"]) and not s.get("settled_note"):
            s["settled_note"] = True
            self.store.save(s)
            ch = self.bot.get_channel(s["channel_id"])
            if ch:
                await ch.send("🎉 Everyone paid <@%d> back for **%s**. Settled." % (s["payer_id"], s.get("title") or "the bill"),
                              allowed_mentions=discord.AllowedMentions(users=False))

    async def one_each(self, sid, i):
        async with self.lock(sid):
            s = self.store.get(sid)
            ppl = list(dict.fromkeys(s["people"] + ["u%d" % s["payer_id"]]))
            cl = s["claims"].setdefault(str(i), {})
            n = 0
            for k in ppl:
                if cl.get(k, 0) <= 0:
                    cl[k] = 1
                    n += 1
            self.store.save(s)
        s = self.store.get(sid)
        await self.refresh(s)
        it = s["items"][i]
        left = it["qty"] - sum(s["claims"][str(i)].values())
        return ("Gave 1 × %s to %d people. Anyone who had more taps 🙋 Claim and changes how many.%s" % (
            it["name"], n, (" **%s still left.**" % units_txt(left)) if left > 1e-9 else
            (" ⚠️ That's more than %d: someone needs to drop theirs." % it["qty"] if left < -1e-9 else "")))

    async def nudge(self, s, interaction):
        if time.time() - s.get("nudged", 0) < 600:
            await interaction.response.send_message("Already nudged %d min ago." % ((time.time() - s["nudged"]) // 60),
                                                    ephemeral=True)
            return
        payer = "u%d" % s["payer_id"]
        if s["status"] == "open":
            c = compute(s)
            targets = [k for k, p in c["people"].items() if k != payer and not p["items"]]
            text = "🔔 %s: tap **🙋 Claim** on the bill above and pick what you had." % ", ".join(who(k) for k in targets)
            if c["unclaimed"] and not targets:
                text = "🔔 Still **%s** unclaimed on the bill above. Whose is it? Tap 🙋 Claim." % money(c["unc_total"])
        else:
            owe = self.unpaid(s)
            targets = list(owe)
            text = "🔔 Still owed to <@%d> for **%s**:\n%s\nSay **sent** here or tap 💸 I paid." % (
                s["payer_id"], s.get("title") or "the bill", "\n".join("%s %s" % (who(k), money(v)) for k, v in owe.items()))
        if not targets and "unclaimed" not in text:
            await interaction.response.send_message("Nobody to nudge. 🎉", ephemeral=True)
            return
        s["nudged"] = time.time()
        self.store.save(s)
        await interaction.response.send_message("Nudged ✅", ephemeral=True)
        await interaction.channel.send(text[:2000], allowed_mentions=discord.AllowedMentions(
            users=[discord.Object(int(k[1:])) for k in targets if k.startswith("u")]))

    # ---------------- buttons
    async def on_button(self, interaction: discord.Interaction, what: str, s=None):
        s = s or self.store.get_by_board(interaction.message.id)
        if not s:
            await interaction.response.send_message("I can't find this split anymore.", ephemeral=True)
            return
        me = "u%d" % interaction.user.id
        boss = await self.is_boss(s, interaction.user)
        if what == "claim":
            if s["status"] != "open":
                await interaction.response.send_message("This split is closed. The payer can reopen it from ⚙️ Payer.", ephemeral=True)
                return
            await interaction.response.send_message(self.claim_summary(s, me) if me in compute(s)["people"] else
                                                    "Pick everything you had (shared plates too):",
                                                    view=ClaimView(self, s["id"], me, interaction.user.id), ephemeral=True)
        elif what == "payinfo":
            txt = self.store.pay_get(s["payer_id"])
            v = discord.ui.View(timeout=600)
            b = discord.ui.Button(label="Set / change MY pay info", emoji="✍️")

            async def setmine(i2: discord.Interaction):
                await i2.response.send_modal(PayModal(self, self.store.pay_get(i2.user.id)))
            b.callback = setmine
            v.add_item(b)
            msg = ("**How to pay <@%d>:**\n%s" % (s["payer_id"], txt)) if txt else \
                "<@%d> hasn't set pay info yet. (`bsplit pay <your info>` or the button below if that's you.)" % s["payer_id"]
            await interaction.response.send_message(msg[:2000], view=v, ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())
        elif what in ("edit", "even", "evenall", "done", "reopen", "markpaid", "oneeach", "nudge", "payer") and not boss:
            await interaction.response.send_message("Only <@%d> (who paid) can do that." % s["payer_id"], ephemeral=True,
                                                    allowed_mentions=discord.AllowedMentions.none())
        elif what == "payer":
            await interaction.response.send_message("Payer tools for **%s**:" % (s.get("title") or "this bill"),
                                                    view=PayerPanel(self, s), ephemeral=True)
        elif what == "evenall":
            await interaction.response.send_message(
                "This replaces everyone's picks and splits the whole bill evenly between %d people. Sure?"
                % len(set(s["people"] + ["u%d" % s["payer_id"]])), view=ConfirmView(self, s["id"], "evenall", "Split all evenly"),
                ephemeral=True)
        elif what == "edit":
            await interaction.response.send_modal(EditModal(self, s))
        elif what == "nudge":
            await self.nudge(s, interaction)
        elif what == "oneeach":
            idxs = [i for i, it in enumerate(s["items"]) if it.get("qty", 1) > 1 and it["price"] > 0]
            if not idxs:
                await interaction.response.send_message("No item on this bill has more than 1.", ephemeral=True)
            elif len(idxs) == 1:
                await interaction.response.defer(ephemeral=True)
                await interaction.followup.send(await self.one_each(s["id"], idxs[0]), ephemeral=True)
            else:
                await interaction.response.send_message("Which item?", view=OneEachView(self, s, idxs), ephemeral=True)
        elif what == "even":
            async with self.lock(s["id"]):
                s = self.store.get(s["id"])
                ppl = list(dict.fromkeys(s["people"] + ["u%d" % s["payer_id"]]))
                c = compute(s)
                for i, left, _ in c["unclaimed"]:
                    cl = s["claims"].setdefault(str(i), {})
                    for k in ppl:
                        cl[k] = cl.get(k, 0) + left / len(ppl)
                self.store.save(s)
            await self.refresh(self.store.get(s["id"]), interaction)
        elif what == "done":
            c = compute(s)
            problems = []
            if c["unclaimed"]:
                problems.append("**%s** still unclaimed: claim it or tap ➗ Split rest evenly." % money(c["unc_total"]))
            if not s.get("tax"):
                problems.append("Tax isn't set: ✏️ Edit and put the tax (or 0).")
            if len(c["people"]) < 2:
                problems.append("Only one person in this split so far.")
            if problems:
                await interaction.response.send_message("\n".join(problems), ephemeral=True)
                return
            async with self.lock(s["id"]):
                s = self.store.get(s["id"])
                s["status"] = "done"
                s.setdefault("done_ts", time.time())
                self.store.save(s)
            await self.refresh(s, interaction)
            await self.post_final(s)
        elif what == "reopen":
            async with self.lock(s["id"]):
                s = self.store.get(s["id"])
                s["status"] = "open"
                self.store.save(s)
            await self.refresh(s, interaction)
        elif what == "paid":
            payer = "u%d" % s["payer_id"]
            if me == payer:
                await interaction.response.send_message("You paid the bill. Use ⚙️ Payer → ☑️ Mark paid (or type @name paid) to tick people off.", ephemeral=True)
            elif me not in compute(s)["people"]:
                await interaction.response.send_message("You're not in this split.", ephemeral=True)
            else:
                await interaction.response.send_message("Marked you as paid ✅", ephemeral=True)
                await self.set_paid(s["id"], {me})
        elif what == "markpaid":
            if len(compute(s)["people"]) < 2:
                await interaction.response.send_message("Nobody to mark yet.", ephemeral=True)
                return
            await interaction.response.send_message("Tick everyone who has paid you:", view=MarkPaidView(self, s), ephemeral=True)

    async def post_final(self, s):
        c = compute(s)
        payer = "u%d" % s["payer_id"]
        rows = []
        for k, p in sorted(c["people"].items(), key=lambda x: -x[1]["total"]):
            if k == payer:
                continue
            bits = ", ".join("%s%s %s" % (n, (" (%s)" % f) if f else "", money(round(v))) for n, f, v in p["items"])
            extra = " + tax %s" % money(round(p["tax"])) if p["tax"] else ""
            extra += " + tip %s" % money(round(p["tip"])) if p["tip"] else ""
            extra += " − discount %s" % money(round(p["disc"])) if p["disc"] else ""
            corr = " (rounding %s)" % money(p["corr"]) if p["corr"] else ""
            rows.append("%s **%s**\n ↳ %s%s%s" % (who(k), money(p["total"]), bits, extra.replace(" + ", " · ", 1) if not bits else extra, corr))
        pay = self.store.pay_get(s["payer_id"])
        if self.web_live:
            rows.append("\n🌐 **[Pay from the web page](%s)**: tap your name, the pay buttons have your amount filled in." % self.web_url(s))
        e = discord.Embed(title="💸 Pay up: %s" % (s.get("title") or "the bill"), description="\n".join(rows)[:4000], color=COLOR,
                          url=self.web_url(s) if self.web_live else None)
        e.add_field(name="How to pay %s" % self.name_of(payer), value=(pay or "Not set yet: %s, tap 💳 Pay info → Set my pay info."
                                                                   % self.name_of(payer))[:1024], inline=False)
        e.set_footer(text="Paid? Tap 💸 I paid on the board.")
        pings = " ".join("<@%s>" % k[1:] for k in c["people"] if k != payer and k.startswith("u"))
        ch = self.bot.get_channel(s["channel_id"])
        await ch.send(content=("%s, your share of **%s** (paid by <@%d>):" % (pings, s.get("title") or "the bill", s["payer_id"]))[:2000],
                      embed=e, allowed_mentions=discord.AllowedMentions(users=True))

    # ---------------- "sent" / "paid" messages in the thread
    @commands.Cog.listener()
    async def on_message(self, m: discord.Message):
        if m.author.bot or not m.guild or not isinstance(m.channel, discord.Thread):
            return
        if any(m.content.startswith(px) for px in await self.bot.get_valid_prefixes(m.guild)):
            return
        text = m.content.lower()
        unpaid = bool(UNPAID_RE.search(text))
        if not unpaid and (not PAID_RE.search(text) or NOPE_RE.search(text)):
            return
        s = self.store.latest_in_channel(m.channel.id)
        if not s:
            return
        payer = "u%d" % s["payer_id"]
        people = set(compute(s)["people"])
        others = {"u%d" % u.id for u in m.mentions if not u.bot and u.id != s["payer_id"]} & people
        boss = await self.is_boss(s, m.author)
        if boss and others:          # payer: "@A paid" / "@A @B sent" / "@A unpaid"
            keys = others
        elif unpaid:
            return                   # only the payer can un-mark someone
        else:                        # someone saying "sent" / "@payer money sent" about themselves
            me = "u%d" % m.author.id
            if me == payer or me not in people:
                return
            keys = {me}
        if unpaid:
            await self.set_paid(s["id"], set(s.get("paid", [])) - keys, replace=True)
            await m.add_reaction("↩️")
            return
        if keys <= set(s.get("paid", [])):
            return
        amt = None
        if len(keys) == 1:   # "sent 50" / "@A paid 49.99": record the amount (partial payments show what's left)
            bare = re.sub(r"<a?:\w+:\d+>|<[@#][!&]?\d+>", " ", m.content)
            mm = AMOUNT_RE.search(bare)
            owed = compute(s)["people"][next(iter(keys))]["total"] - s.get("paid_amt", {}).get(next(iter(keys)), 0)
            if mm:
                v = round(float(mm.group(1)) * 100)
                if max(100, owed // 10) <= v <= max(owed * 3, 100):   # ignore "sent 2 of them"
                    amt = v
        if amt is not None:
            full = await self.record_payment(s["id"], next(iter(keys)), amt)
            await m.add_reaction("✅" if full else "💰")
        else:
            await self.set_paid(s["id"], keys)
            await m.add_reaction("✅")

    @staticmethod
    def nice_date(raw):
        """'11/14/26' -> '14-Nov-26' (thread name style); today if the receipt had no readable date."""
        import datetime
        for f in ("%m/%d/%y", "%m/%d/%Y", "%Y-%m-%d", "%m-%d-%y", "%m-%d-%Y", "%b %d, %Y", "%d %b %Y"):
            try:
                return datetime.datetime.strptime((raw or "").strip(), f).strftime("%d-%b-%y")
            except ValueError:
                pass
        return time.strftime("%d-%b-%y")

    # ---------------- commands
    @commands.group(name="bsplit", invoke_without_command=True)
    @commands.guild_only()
    async def bsplit(self, ctx: commands.Context, *, rest: str = ""):
        """Split a bill: attach (or reply to) a receipt photo. `[p]bsplit Pizza night @friend1 @friend2`"""
        img = None
        msgs = [ctx.message]
        if ctx.message.reference and ctx.message.reference.message_id:
            try:
                msgs.append(await ctx.channel.fetch_message(ctx.message.reference.message_id))
            except discord.HTTPException:
                pass
        for m in msgs:
            img = next((a for a in m.attachments if (a.content_type or "").startswith("image/")), None)
            if img:
                break
        title = re.sub(r"<@!?\d+>", "", rest).strip()[:80]
        people = list(dict.fromkeys("u%d" % u.id for u in ctx.message.mentions if not u.bot))
        data = {"title": title, "date": "", "items": [], "tax": None, "tip": None, "warn": [], "claims": {},
                "people": people, "paid": []}
        if img:
            async with ctx.typing():
                try:
                    r = self.clean(await self.read_receipt(await img.read()))
                except Exception as e:
                    log.warning("bsplit receipt read failed: %s", e)
                    r = {"items": [], "tax": None, "tip": None, "warn": ["couldn't read the photo: payer, tap ✏️ Edit and type the items"],
                         "title": "", "date": ""}
            data.update(items=r["items"], tax=r["tax"], tip=r["tip"], warn=r["warn"], date=r["date"])
            data["title"] = title or r["title"]
            if not r["items"]:
                data["warn"].append("no items found: payer, tap ✏️ Edit and type them")
        else:
            data["warn"] = ["no photo: payer, tap ✏️ Edit and type the items (qty | name | price)"]
        ch = ctx.channel
        if not isinstance(ch, discord.Thread):
            try:
                ch = await ctx.message.create_thread(name=("%s %s" % (data["title"] or "B-split", self.nice_date(data.get("date"))))[:90])
            except discord.HTTPException:
                ch = ctx.channel
        s = self.store.create(ctx.guild.id, ch.id, ctx.author.id, data)
        msg = await ch.send(embed=discord.Embed(title="🧾 B-split", description="Setting up..."))
        s["board_id"] = msg.id
        self.store.save(s)
        await self.refresh(s)
        if not self.store.pay_get(ctx.author.id):
            await ch.send("%s you haven't set how people pay you yet: `%sbsplit pay Cash App: $you, Venmo: @you` "
                          "(or 💳 Pay info on the board)." % (ctx.author.mention, ctx.clean_prefix))

    @bsplit.command(name="pay")
    async def bsplit_pay(self, ctx: commands.Context, *, text: str = ""):
        """Set how people pay you (`[p]bsplit pay Cash App: $me`), or show someone's (`[p]bsplit pay @them`)."""
        if ctx.message.mentions and len(text) < 40:
            u = ctx.message.mentions[0]
            t = self.store.pay_get(u.id)
            await ctx.send(("**How to pay %s:**\n%s" % (u.display_name, t)) if t else "%s hasn't set pay info." % u.display_name,
                           allowed_mentions=discord.AllowedMentions.none())
        elif text:
            self.store.pay_set(ctx.author.id, text[:600])
            await ctx.send("Saved your pay info ✅")
        else:
            t = self.store.pay_get(ctx.author.id)
            await ctx.send(("Your pay info:\n%s" % t) if t else "Not set. `%sbsplit pay Cash App: $you, Venmo: @you`" % ctx.clean_prefix,
                           allowed_mentions=discord.AllowedMentions.none())

    @bsplit.command(name="setpay")
    @commands.is_owner()
    async def bsplit_setpay(self, ctx: commands.Context, user: discord.User, *, text: str):
        """(bot owner) Set someone else's pay info."""
        self.store.pay_set(user.id, text[:600], source="owner")
        await ctx.send("Saved pay info for %s ✅" % user.display_name, allowed_mentions=discord.AllowedMentions.none())

    @bsplit.command(name="open")
    async def bsplit_open(self, ctx: commands.Context):
        """Splits where you still owe money (or are owed)."""
        me = "u%d" % ctx.author.id
        out = []
        for sid, cid, bid, payer, data, status in self.store.db.execute(
                "SELECT id, channel_id, board_id, payer_id, data, status FROM splits WHERE created>? AND board_id IS NOT NULL "
                "ORDER BY id DESC", (time.time() - 120 * 86400,)).fetchall():
            s = self.store.get(sid)
            c = compute(s)
            link = "https://discord.com/channels/%d/%d/%d" % (ctx.guild.id, cid, bid)
            if payer == ctx.author.id:
                owing = [k for k in c["people"] if k != me and k not in s.get("paid", [])]
                if owing:
                    out.append("**%s**: %d still owe you (%s) %s" % (s.get("title") or "bill", len(owing),
                                                                     money(sum(c["people"][k]["total"] for k in owing)), link))
            elif me in c["people"] and me not in s.get("paid", []):
                out.append("**%s**: you owe <@%d> %s %s" % (s.get("title") or "bill", payer, money(c["people"][me]["total"]), link))
        await ctx.send("\n".join(out)[:2000] if out else "Nothing open. 🎉", allowed_mentions=discord.AllowedMentions.none())

    # ---------------- bot owner settings
    @commands.group(name="bsplitset")
    @commands.is_owner()
    async def bsplitset(self, ctx: commands.Context):
        """B-split settings (bot owner). Vision API key, if needed: `[p]set api vision api_key,<key>`."""

    @bsplitset.command(name="show")
    async def bss_show(self, ctx: commands.Context):
        g = await self.config.all()
        key = (await self.bot.get_shared_api_tokens("vision")).get("api_key")
        await ctx.send("Vision: `%s` `%s` model `%s` (API key %s)\nWeb page: %s (listening on %s:%d, %s)"
                       % (g["vision_api"], g["vision_url"], g["vision_model"] or "not set", "set" if key else "none",
                          g["web_url"] or "off", g["web_host"], g["web_port"],
                          "reachable" if self.web_live else "not reachable yet"))

    @bsplitset.command(name="url")
    async def bss_url(self, ctx: commands.Context, url: str):
        """Vision server base URL: Ollama (`http://host:11434`) or OpenAI-compatible (`https://host/v1`)."""
        await self.config.vision_url.set(url.strip())
        await ctx.send("Vision URL set.")

    @bsplitset.command(name="model")
    async def bss_model(self, ctx: commands.Context, *, model: str):
        """Vision model that reads receipts (e.g. `qwen2.5vl:7b`, `gpt-4o-mini`)."""
        await self.config.vision_model.set(model.strip())
        await ctx.send("Vision model: `%s`" % model.strip())

    @bsplitset.command(name="api")
    async def bss_api(self, ctx: commands.Context, api: str):
        """`ollama` or `openai` (any OpenAI-compatible server)."""
        api = api.lower().strip()
        if api not in ("ollama", "openai"):
            return await ctx.send("Use `ollama` or `openai`.")
        await self.config.vision_api.set(api)
        await ctx.send("Vision API: `%s`" % api)

    @bsplitset.command(name="web")
    async def bss_web(self, ctx: commands.Context, public_url: str = "", port: int = 8797, host: str = "127.0.0.1"):
        """Turn on the web page: `[p]bsplitset web https://split.example.com 8797 127.0.0.1` (no URL = off).

        The cog listens on host:port; point your reverse proxy's public URL at it. Links show once the URL answers."""
        await self.config.web_url.set(public_url.strip())
        await self.config.web_port.set(port)
        await self.config.web_host.set(host)
        await self.start_web()
        await ctx.send("Web page %s." % (("on: %s (listening on %s:%d)" % (public_url, host, port)) if public_url else "off"))
