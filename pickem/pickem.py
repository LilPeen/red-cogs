"""Pick'em: weekly NFL picks in one channel of your choice.

Only in the channel set with [p]pickem channel: commands elsewhere do nothing and nothing is posted anywhere else.
- Every Tuesday 10:00 (pick'em timezone, default US Eastern; after Monday night) it posts the coming week: a header plus
  messages of up to 5 games, each game a row of two buttons (away / @ home). Tap to pick, tap the other team to change
  your mind; picks lock at kickoff (the buttons turn grey and the pick counts show). Answers are private (ephemeral).
- Scores come from ESPN's public scoreboard (checked every 15 min around game times, every 2 h otherwise). 1 point per
  right pick; ties and postponed/cancelled games give nobody a point and don't break streaks.
- When the week is over: recap with the weekly winner, the season table, streaks and a roast of the worst pick
  (people on the protect list are never roasted).

Commands (pick'em channel only): [p]pickem, [p]pickem board, [p]pickem week [n]
Bot owner: [p]pickem channel #ch, [p]pickem protect @user, [p]pickem timezone <tz>, [p]pickem post, [p]pickem on|off,
[p]pickem recap
Data: <cog data>/pickem.db (SQLite; logic.py has the schema). Buttons survive bot restarts (custom_id = pickem:<game>:<team>).
"""
import asyncio
import logging
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from redbot.core import Config, commands
from redbot.core.data_manager import cog_data_path

from . import logic as L

log = logging.getLogger("red.pickem")
TZ = ZoneInfo("America/New_York")     # replaced by the [p]pickem timezone setting at load
LEAGUE = "nfl"
POST_DAY, POST_HOUR = 1, 10           # Tuesday 10:00 (pick'em timezone)
GREEN = 0x2ECC71
PER_MSG = 5


def kick(t):
    return datetime.fromtimestamp(t, TZ).strftime("%a %-I:%M %p %Z").replace(":00 ", " ")


class PickButton(discord.ui.Button):
    def __init__(self, cog, g, team, row):
        home = team == g["home"]
        label = ("@ " + g["home_name"]) if home else g["away_name"]
        super().__init__(label=label[:80], style=discord.ButtonStyle.primary if home else discord.ButtonStyle.secondary,
                         custom_id="pickem:%s:%s" % (g["game_id"], team), row=row,
                         disabled=bool(g["locked"] or g["winner"] or time.time() >= g["start"]))
        self.cog, self.gid, self.team = cog, g["game_id"], team

    async def callback(self, interaction: discord.Interaction):
        ok, why = self.cog.store.pick(self.gid, interaction.user.id, self.team)
        if not ok:
            await interaction.response.send_message(why, ephemeral=True)
            return
        g = self.cog.store.game(self.gid)
        mine = g["home_name"] if self.team == g["home"] else g["away_name"]
        other = g["away_name"] if self.team == g["home"] else g["home_name"]
        await interaction.response.send_message(
            "Locked in: **%s** over %s. You can switch until kickoff (%s)." % (mine, other, kick(g["start"])), ephemeral=True)


class PickView(discord.ui.View):
    def __init__(self, cog, games):
        super().__init__(timeout=None)
        for i, g in enumerate(games[:PER_MSG]):
            self.add_item(PickButton(cog, g, g["away"], i))
            self.add_item(PickButton(cog, g, g["home"], i))


class Pickem(commands.Cog):
    """Weekly NFL pick'em for the sports chat."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x91C4E3, force_registration=True)
        self.config.register_global(enabled=True, last_fetch=0, channel=0, protect=[], tz="America/New_York")
        self.store = None
        self.task = None
        self.lock = asyncio.Lock()
        self.next_target = 0
        self.channel_id = 0

    async def cog_load(self):
        global TZ
        try:
            TZ = ZoneInfo(await self.config.tz())
        except Exception:  # noqa: BLE001
            TZ = ZoneInfo("America/New_York")
        self.channel_id = await self.config.channel()
        self.store = L.Store(str(cog_data_path(self) / "pickem.db"))
        for mid, games in self.messages(only_open=True).items():
            self.bot.add_view(PickView(self, games), message_id=mid)
        self.task = asyncio.create_task(self.loop())

    def cog_unload(self):
        if self.task:
            self.task.cancel()
        if self.store:
            self.store.close()

    async def cog_check(self, ctx):
        if ctx.command.name in ("channel", "protect", "timezone"):   # setup works anywhere (owner-only)
            return True
        return ctx.guild is not None and bool(self.channel_id) and ctx.channel.id == self.channel_id

    # ---------- helpers ----------
    def messages(self, only_open=False):
        out = {}
        for r in self.store.open_rounds() if only_open else []:
            for g in self.store.round_games(r["league"], r["season"], r["seasontype"], r["week"]):
                if g["message_id"]:
                    out.setdefault(g["message_id"], []).append(g)
        return out

    async def board(self, **kw):
        return await asyncio.to_thread(L.fetch, LEAGUE, **kw)

    async def target_round(self):
        """The week to post: ESPN's current week, or the next one once every game of it has started."""
        info, games = L.parse(await self.board(), LEAGUE)
        if games and all(g["state"] != "pre" or g["winner"] for g in games):
            nxt = await self.board(week=info["week"] + 1, seasontype=info["seasontype"], year=info["season"])
            i2, g2 = L.parse(nxt, LEAGUE)
            if not g2 and info["seasontype"] == 2:          # regular season over -> playoffs week 1
                i2, g2 = L.parse(await self.board(week=1, seasontype=3, year=info["season"]), LEAGUE)
            if g2:
                info, games = i2, g2
        return info, games

    def line(self, g):
        a, h = g["away_name"], g["home_name"]
        if g["winner"] == "VOID":
            return "~~%s @ %s~~ postponed/cancelled, no points" % (a, h)
        counts = ""
        if g["locked"] or g["winner"] or g["state"] != "pre":
            picks = self.store.picks_for(g["game_id"])
            na = sum(1 for p in picks if p["team"] == g["away"])
            counts = " · picks %s %d, %s %d" % (g["away"], na, g["home"], len(picks) - na)
        if g["winner"]:
            if g["winner"] == "TIE":
                return "🤝 %s %d @ %s %d (tie, no points)%s" % (a, g["away_score"], h, g["home_score"], counts)
            aw = g["winner"] == g["away"]
            return "✅ %s%s %d%s @ %s%s %d%s%s" % ("**" if aw else "", a, g["away_score"], "**" if aw else "",
                                                 "" if aw else "**", h, g["home_score"], "" if aw else "**", counts)
        if g["state"] == "in":
            return "🔴 %s %d @ %s %d · %s%s" % (a, g["away_score"], h, g["home_score"], g["detail"], counts)
        if g["locked"] or time.time() >= g["start"]:
            return "🔒 **%s @ %s**%s" % (a, h, counts)
        return "**%s @ %s** · %s%s" % (a, h, kick(g["start"]), (" · " + g["odds"]) if g["odds"] else "")

    def embed(self, games, title=None):
        e = discord.Embed(color=GREEN, description="\n".join(self.line(g) for g in games))
        if title:
            e.title = title
        return e

    async def channel(self):
        if not self.channel_id:
            raise RuntimeError("pick'em channel not set ([p]pickem channel #ch)")
        return self.bot.get_channel(self.channel_id) or await self.bot.fetch_channel(self.channel_id)

    # ---------- posting ----------
    async def post_round(self, info, games):
        ch = await self.channel()
        now = time.time()
        self.store.upsert_games(info, games)
        open_games = [self.store.game(g["game_id"]) for g in games]
        open_games = [g for g in open_games if not g["winner"] and g["start"] > now and not g["message_id"]]
        if not open_games:
            return 0
        bye = (" Bye: " + ", ".join(info["bye"]) + ".") if info.get("bye") else ""
        px = next(iter(await self.bot.get_valid_prefixes(ch.guild)), "!")
        label = "Week %d" % info["week"] if info["seasontype"] == 2 else "Playoffs round %d" % info["week"]
        await ch.send("🏈 **NFL %s Pick'em**: tap the team you think wins. Switch as often as you like until kickoff; "
                      "picks lock when the game starts. 1 point per right pick, ties and postponed games don't count.%s\n"
                      "`%spickem` shows your picks, `%spickem board` the season." % (label, bye, px, px))
        for i in range(0, len(open_games), PER_MSG):
            chunk = open_games[i:i + PER_MSG]
            view = PickView(self, chunk)
            msg = await ch.send(embed=self.embed(chunk), view=view)
            self.store.set_message([g["game_id"] for g in chunk], msg.id)
            await asyncio.sleep(1)
        self.store.mark_round(LEAGUE, info["season"], info["seasontype"], info["week"], posted=int(now))
        return len(open_games)

    async def refresh_message(self, mid):
        games = [g for r in self.store.open_rounds() for g in self.store.round_games(r["league"], r["season"], r["seasontype"], r["week"])
                 if g["message_id"] == mid]
        if not games:
            return
        try:
            ch = await self.channel()
            msg = ch.get_partial_message(mid)
            await msg.edit(embed=self.embed(games), view=PickView(self, games))
        except discord.HTTPException as ex:
            log.warning("pickem: edit %s failed: %s", mid, ex)

    async def lock_started(self):
        now = time.time()
        touched = set()
        for r in self.store.open_rounds():
            for g in self.store.round_games(r["league"], r["season"], r["seasontype"], r["week"]):
                if not g["locked"] and (g["start"] <= now or g["winner"]):
                    self.store.set_locked(g["game_id"])
                    if g["message_id"]:
                        touched.add(g["message_id"])
        for mid in touched:
            await self.refresh_message(mid)

    async def update_scores(self, force=False):
        now = time.time()
        rounds = self.store.open_rounds()
        if not rounds:
            return
        busy = False
        for r in rounds:
            for g in self.store.round_games(r["league"], r["season"], r["seasontype"], r["week"]):
                if not g["winner"] and g["start"] - 3600 <= now:
                    busy = True
        last = await self.config.last_fetch()
        if not force and now - last < (900 if busy else 7200):
            return
        await self.config.last_fetch.set(int(now))
        for r in rounds:
            try:
                info, games = L.parse(await self.board(week=r["week"], seasontype=r["seasontype"], year=r["season"]), LEAGUE)
            except Exception as ex:
                log.warning("pickem: ESPN fetch failed: %s", ex)
                return
            if info["week"] != r["week"]:
                continue
            known = {g["game_id"]: g for g in self.store.round_games(r["league"], r["season"], r["seasontype"], r["week"])}
            before = {gid: (g["state"], g["home_score"], g["away_score"], g["winner"]) for gid, g in known.items()}
            self.store.upsert_games(info, [g for g in games if g["game_id"] in known])
            touched = set()
            for gid, g in known.items():
                n = self.store.game(gid)
                if (n["state"], n["home_score"], n["away_score"], n["winner"]) != before[gid] and n["message_id"]:
                    touched.add(n["message_id"])
            for mid in touched:
                await self.refresh_message(mid)
            await self.maybe_recap(r)

    async def maybe_recap(self, r, force=False):
        games = self.store.round_games(r["league"], r["season"], r["seasontype"], r["week"])
        if not games:
            return False
        stale = time.time() > max(g["start"] for g in games) + 3 * 86400
        if not force and not stale and any(not g["winner"] for g in games):
            return False
        if stale or force:
            self.store.void_unfinished(r["league"], r["season"], r["seasontype"], r["week"])
        await self.post_recap(r)
        self.store.mark_round(r["league"], r["season"], r["seasontype"], r["week"], recap=int(time.time()))
        for mid in {g["message_id"] for g in games if g["message_id"]}:
            await self.refresh_message_final(mid, games)
        return True

    async def refresh_message_final(self, mid, games):
        mine = [self.store.game(g["game_id"]) for g in games if g["message_id"] == mid]
        try:
            ch = await self.channel()
            await ch.get_partial_message(mid).edit(embed=self.embed(mine), view=None)
        except discord.HTTPException:
            pass

    def name(self, guild, uid):
        m = guild.get_member(uid) if guild else None
        return m.display_name if m else "<@%d>" % uid

    async def post_recap(self, r):
        ch = await self.channel()
        guild = ch.guild
        rows = self.store.graded(r["league"], r["season"], "AND g.seasontype=? AND g.week=?", (r["seasontype"], r["week"]))
        label = "Week %d" % r["week"] if r["seasontype"] == 2 else "Playoffs round %d" % r["week"]
        if not rows:
            await ch.send("🏈 NFL %s is in the books. Nobody picked anything, cowards." % label)
            return
        ws = L.week_scores(rows)
        order = sorted(ws.items(), key=lambda kv: (-kv[1]["pts"], kv[1]["decided"]))
        top = order[0][1]["pts"]
        winners = [uid for uid, v in order if v["pts"] == top]
        e = discord.Embed(color=GREEN, title="🏈 NFL %s Pick'em results" % label)
        e.description = "🏆 **%s** with %d right" % (" & ".join(self.name(guild, u) for u in winners), top)
        e.add_field(name="This week", value="\n".join(
            "%d. %s: %d/%d" % (i + 1, self.name(guild, uid), v["pts"], v["decided"]) for i, (uid, v) in enumerate(order[:10])),
            inline=False)
        table = L.season_table(self.store.graded(r["league"], r["season"]))
        e.add_field(name="Season", value="\n".join(self.table_line(guild, i, t) for i, t in enumerate(table[:10])), inline=False)
        w = L.worst_pick(rows, protect=set(await self.config.protect()))
        if w:
            e.add_field(name="Worst pick of the week", value=L.roast_line(w, self.name(guild, w["user_id"]), r["week"]), inline=False)
        await ch.send(embed=e)

    def table_line(self, guild, i, t):
        streak = ""
        if t["streak"] >= 3:
            streak = " 🔥%d" % t["streak"]
        elif t["streak"] <= -3:
            streak = " 🧊%d" % -t["streak"]
        wk = " · %d week win%s" % (t["weeks_won"], "" if t["weeks_won"] == 1 else "s") if t["weeks_won"] else ""
        return "%d. %s: %d-%d%s%s" % (i + 1, self.name(guild, t["user_id"]), t["pts"], t["wrong"], streak, wk)

    # ---------- loop ----------
    async def loop(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                async with self.lock:
                    await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("pickem tick failed")
            await asyncio.sleep(60)

    async def tick(self):
        if not self.channel_id:
            return
        await self.lock_started()
        await self.update_scores()
        if not await self.config.enabled():
            return
        now = datetime.now(TZ)
        if now.weekday() == POST_DAY and now.hour >= POST_HOUR and time.time() >= self.next_target:
            self.next_target = time.time() + 900
            info, games = await self.target_round()
            if info["week"] and not self.store.round(LEAGUE, info["season"], info["seasontype"], info["week"])["posted"]:
                # only post a week whose first game is still ahead and starts within 8 days
                first = min((g["start"] for g in games if g["state"] == "pre"), default=0)
                if first and first - time.time() < 8 * 86400:
                    n = await self.post_round(info, games)
                    log.info("pickem: posted week %s (%d games)", info["week"], n)

    # ---------- commands ----------
    @commands.group(name="pickem", invoke_without_command=True)
    async def pickem(self, ctx):
        """This week's games and your picks."""
        rounds = sorted(self.store.open_rounds(), key=lambda r: (r["season"], r["seasontype"], r["week"]))
        if not rounds:
            await ctx.send("No pick'em week is open right now. A new week goes up Tuesday morning.")
            return
        r = rounds[-1]
        games = self.store.round_games(r["league"], r["season"], r["seasontype"], r["week"])
        mine = self.store.user_picks(ctx.author.id, [g["game_id"] for g in games])
        lines = []
        for g in games:
            p = mine.get(g["game_id"])
            if p:
                nm = g["home_name"] if p == g["home"] else g["away_name"]
                mark = ""
                if g["winner"] and g["winner"] not in ("TIE", "VOID"):
                    mark = " ✅" if p == g["winner"] else " ❌"
                lines.append("%s · you: **%s**%s" % (self.line(g), nm, mark))
            else:
                lines.append("%s · you: no pick" % self.line(g))
        label = "Week %d" % r["week"] if r["seasontype"] == 2 else "Playoffs round %d" % r["week"]
        e = discord.Embed(color=GREEN, title="🏈 NFL %s: %s's picks" % (label, ctx.author.display_name), description="\n".join(lines)[:4000])
        open_left = sum(1 for g in games if not g["locked"] and not g["winner"] and g["start"] > time.time())
        e.set_footer(text="%d game(s) still open: tap the buttons on the week's posts to pick or switch." % open_left)
        await ctx.send(embed=e)

    @pickem.command(name="board")
    async def pk_board(self, ctx):
        """Season leaderboard."""
        seasons = self.store.db.execute("SELECT MAX(season) FROM games WHERE league=?", (LEAGUE,)).fetchone()[0]
        table = L.season_table(self.store.graded(LEAGUE, seasons)) if seasons else []
        if not table:
            await ctx.send("No finished games with picks yet.")
            return
        e = discord.Embed(color=GREEN, title="🏈 NFL %s Pick'em standings" % seasons,
                          description="\n".join(self.table_line(ctx.guild, i, t) for i, t in enumerate(table[:25])))
        e.set_footer(text="right-wrong · 🔥 = 3+ right in a row · 🧊 = 3+ wrong in a row")
        await ctx.send(embed=e)

    @pickem.command(name="week")
    async def pk_week(self, ctx, week: int = None):
        """Results and picks for a week (default: the latest)."""
        q = "SELECT season, seasontype, week FROM rounds WHERE league=? AND posted>0"
        rounds = [tuple(x) for x in self.store.db.execute(q + " ORDER BY season, seasontype, week", (LEAGUE,))]
        if week is not None:
            rounds = [x for x in rounds if x[2] == week]
        if not rounds:
            await ctx.send("No pick'em for that week.")
            return
        season, st, wk = rounds[-1]
        games = self.store.round_games(LEAGUE, season, st, wk)
        rows = self.store.graded(LEAGUE, season, "AND g.seasontype=? AND g.week=?", (st, wk))
        ws = L.week_scores(rows)
        e = self.embed(games, "🏈 NFL %s week %d" % (season, wk) if st == 2 else "🏈 NFL %s playoffs round %d" % (season, wk))
        if ws:
            order = sorted(ws.items(), key=lambda kv: -kv[1]["pts"])
            e.add_field(name="Scores so far", value="\n".join(
                "%s: %d/%d" % (self.name(ctx.guild, u), v["pts"], v["decided"]) for u, v in order[:15]), inline=False)
        await ctx.send(embed=e)

    @pickem.command(name="post")
    @commands.is_owner()
    async def pk_post(self, ctx):
        """Post the current/next week now (only games that haven't started)."""
        async with self.lock:
            info, games = await self.target_round()
            n = await self.post_round(info, games)
        if not n:
            await ctx.send("Nothing to post: every game of week %s has started or was already posted." % info["week"])

    @pickem.command(name="recap")
    @commands.is_owner()
    async def pk_recap(self, ctx):
        """Post the recap for the open week now (unfinished games count as void)."""
        async with self.lock:
            await self.update_scores(force=True)
            rounds = self.store.open_rounds()
            if not rounds:
                await ctx.send("No open week.")
                return
            await self.maybe_recap(rounds[0], force=True)

    @pickem.command(name="on")
    @commands.is_owner()
    async def pk_on(self, ctx):
        await self.config.enabled.set(True)
        await ctx.send("Pick'em weekly posts are on (Tuesdays 10 AM, %s)." % TZ.key)

    @pickem.command(name="off")
    @commands.is_owner()
    async def pk_off(self, ctx):
        await self.config.enabled.set(False)
        await ctx.send("Pick'em weekly posts are off. Open games still lock and score.")

    # ---------- setup (bot owner) ----------
    @pickem.command(name="channel")
    @commands.is_owner()
    async def pk_channel(self, ctx, channel: discord.TextChannel):
        """Set the one channel pick'em lives in."""
        await self.config.channel.set(channel.id)
        self.channel_id = channel.id
        await ctx.send("Pick'em lives in %s now." % channel.mention)

    @pickem.command(name="protect")
    @commands.is_owner()
    async def pk_protect(self, ctx, user: discord.User):
        """Add/remove someone from the never-roasted list."""
        async with self.config.protect() as pr:
            if user.id in pr:
                pr.remove(user.id)
                msg = "%s can be roasted again." % user.display_name
            else:
                pr.append(user.id)
                msg = "%s will never be picked for the worst-pick roast." % user.display_name
        await ctx.send(msg, allowed_mentions=discord.AllowedMentions.none())

    @pickem.command(name="timezone")
    @commands.is_owner()
    async def pk_timezone(self, ctx, tz: str):
        """Timezone for kickoff times and the Tuesday post (e.g. America/Chicago)."""
        global TZ
        try:
            TZ = ZoneInfo(tz)
        except Exception:  # noqa: BLE001
            return await ctx.send("Unknown timezone. Use a name like `America/New_York`.")
        await self.config.tz.set(tz)
        await ctx.send("Pick'em timezone: %s" % tz)
