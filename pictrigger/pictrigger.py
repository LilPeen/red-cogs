"""PicTrigger: auto-replies when a posted picture shows someone or something on the server's list.

When someone posts a picture, a vision model (Ollama or any OpenAI-compatible server, set with [p]pictriggerset)
describes it in one line. If the description names something on this server's list, the bot replies with that entry's
text. The list and every reply text are set by the server's admins with [p]pictrigger; nothing is built in.
Only runs when the server has at least one trigger, so it costs no GPU time otherwise.
"""
import asyncio
import logging
import random
import re
import time

import aiohttp
import discord
from redbot.core import Config, checks, commands

from . import vision

log = logging.getLogger("red.pictrigger")

CAPTION_PROMPT = ("Write ONE line (max 35 words): what the picture shows. Name the people, characters, celebrities, "
                  "games, shows, movies, animals or memes you recognize, and quote any big text. "
                  "Guessing is fine: say 'probably'. No preamble.")


class PicTrigger(commands.Cog):
    """Auto-replies when a posted picture shows someone or something on the list."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0x9171C7, force_registration=True)
        # triggers: {key: {"names": ["Some Name", ...], "reply": str, "chance": int 1-100, "cooldown": seconds}}
        self.config.register_guild(triggers={}, enabled=True)
        self.config.register_global(vision_url="http://localhost:11434", vision_model="", vision_api="ollama",
                                    prompt=CAPTION_PROMPT)
        self.last = {}  # (guild, key, channel) -> time last fired
        self.sem = asyncio.Semaphore(2)

    # ------------------------------------------------------------ matching
    @staticmethod
    def pattern(name: str) -> re.Pattern:
        words = [re.escape(w) for w in name.split()]
        return re.compile(r"(?<![\w])" + r"[\s_-]*".join(words) + r"(?![\w])", re.I)

    def matches(self, caption: str, triggers: dict) -> list:
        hits = []
        for key, t in triggers.items():
            if any(self.pattern(n).search(caption) for n in t.get("names", [key])):
                hits.append((key, t))
        return hits

    @staticmethod
    def pic_urls(message: discord.Message) -> list:
        pics = [a.url for a in message.attachments
                if (a.content_type or "").startswith("image/") and a.size <= 10 * 1024 * 1024]
        for e in message.embeds:
            if e.type in ("image", "gifv"):
                url = (e.thumbnail and (e.thumbnail.proxy_url or e.thumbnail.url)) or e.url
                if url:
                    pics.append(url)
        return pics[:2]

    async def caption(self, session: aiohttp.ClientSession, url: str, context: str = "") -> str:
        g = await self.config.all()
        async with session.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status != 200 or not (r.content_type or "").startswith("image/"):
                return ""
            data = await r.read()
        prompt = g["prompt"] + (("\nThe message posted with it: %s" % context[:300]) if context else "")
        key = (await self.bot.get_shared_api_tokens("vision")).get("api_key", "")
        text = await vision.ask(session, {"url": g["vision_url"], "model": g["vision_model"], "api": g["vision_api"]},
                                prompt, data, max_tokens=110, api_key=key, timeout=90)
        return " ".join(text.split())[:400]

    async def describe(self, message: discord.Message) -> list:
        if not await self.config.vision_model():
            return []
        out = []
        async with aiohttp.ClientSession() as session:
            for url in self.pic_urls(message):
                try:
                    async with self.sem:
                        cap = await asyncio.wait_for(self.caption(session, url, message.content or ""), 120)
                except Exception as e:
                    log.info("pictrigger: caption failed: %r", e)
                    cap = None
                if cap:
                    out.append(cap)
        return out

    # ------------------------------------------------------------ listener
    @commands.Cog.listener()
    async def on_message_without_command(self, message: discord.Message):
        if not message.guild or message.author.bot:
            return
        if not (message.attachments or message.embeds):
            return
        if await self.bot.cog_disabled_in_guild(self, message.guild):
            return
        conf = self.config.guild(message.guild)
        triggers = await conf.triggers()
        if not triggers or not await conf.enabled():
            return
        if not any((a.content_type or "").startswith("image/") for a in message.attachments) and \
                not any(e.type in ("image", "gifv") for e in message.embeds):
            # embeds can arrive a moment later (link previews)
            await asyncio.sleep(3)
            try:
                message = await message.channel.fetch_message(message.id)
            except Exception:
                return
            if not any(e.type in ("image", "gifv") for e in message.embeds):
                return
        caps = await self.describe(message)
        if not caps:
            return
        caption = " | ".join(caps)
        hits = self.matches(caption, triggers)
        log.info("pictrigger: %s in #%s: %s -> %s", message.author, message.channel, caption[:160], [k for k, _ in hits])
        now = time.time()
        for key, t in hits[:1]:  # one reply per picture
            ck = (message.guild.id, key, message.channel.id)
            if now - self.last.get(ck, 0) < int(t.get("cooldown", 60)):
                continue
            if random.randint(1, 100) > int(t.get("chance", 100)):
                continue
            self.last[ck] = now
            try:
                await message.reply(t["reply"], mention_author=False,
                                    allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException as e:
                log.warning("pictrigger: reply failed: %s", e)

    # ------------------------------------------------------------ commands
    @commands.group(name="pictrigger", aliases=["pt"], invoke_without_command=True)
    @commands.guild_only()
    @checks.admin_or_permissions(manage_guild=True)
    async def pictrigger(self, ctx):
        """Auto-replies when a posted picture shows someone or something.

        `[p]pictrigger add "Name" reply text` (several names for one trigger: "Name|Other name")
        `[p]pictrigger list` / `remove <name>` / `chance <name> <1-100>` / `cooldown <name> <seconds>`
        `[p]pictrigger test` (reply to a picture, paste its link, or right after it) shows what the AI sees and which trigger would fire.
        `[p]pictrigger off` / `on` pauses all of them on this server.
        The bot owner points it at a vision model first: `[p]pictriggerset`."""
        await ctx.send_help()

    @pictrigger.command(name="add")
    async def pt_add(self, ctx, names: str, *, reply: str):
        """Add or replace a trigger: [p]pictrigger add "Some Name" your reply here"""
        nl = [n.strip() for n in names.split("|") if len(n.strip()) >= 2]
        if not nl:
            return await ctx.send("Give a name (2+ letters), in quotes if it has spaces.")
        key = nl[0].lower()
        async with self.config.guild(ctx.guild).triggers() as tr:
            old = tr.get(key, {})
            tr[key] = {"names": nl, "reply": reply[:1500], "chance": old.get("chance", 100), "cooldown": old.get("cooldown", 60)}
        await ctx.send("✅ When a picture shows **%s**, I'll reply: %s" % (" / ".join(nl), reply[:300]),
                       allowed_mentions=discord.AllowedMentions.none())

    @pictrigger.command(name="remove", aliases=["delete", "del"])
    async def pt_remove(self, ctx, *, name: str):
        async with self.config.guild(ctx.guild).triggers() as tr:
            found = tr.pop(name.lower().strip(), None)
        await ctx.send("🗑️ Removed **%s**." % name if found else "No trigger called **%s**. See `%spictrigger list`." % (name, ctx.clean_prefix))

    @pictrigger.command(name="list")
    async def pt_list(self, ctx):
        tr = await self.config.guild(ctx.guild).triggers()
        on = await self.config.guild(ctx.guild).enabled()
        if not tr:
            return await ctx.send("No picture triggers yet. `%spictrigger add \"Name\" reply text`" % ctx.clean_prefix)
        lines = ["**Picture triggers**%s" % ("" if on else " (⏸️ paused)")]
        for key, t in tr.items():
            lines.append("• **%s** → %s  _(%d%%, %ds cooldown)_" % (" / ".join(t["names"]), t["reply"][:120],
                                                                     t.get("chance", 100), t.get("cooldown", 60)))
        await ctx.send("\n".join(lines)[:1900], allowed_mentions=discord.AllowedMentions.none())

    async def _set(self, ctx, name, field, value):
        async with self.config.guild(ctx.guild).triggers() as tr:
            t = tr.get(name.lower().strip())
            if not t:
                return False
            t[field] = value
        return True

    @pictrigger.command(name="chance")
    async def pt_chance(self, ctx, name: str, percent: int):
        """How often it fires (1-100%)."""
        ok = await self._set(ctx, name, "chance", max(1, min(100, percent)))
        await ctx.send("🎲 **%s** fires %d%% of the time." % (name, max(1, min(100, percent))) if ok else "No trigger called **%s**." % name)

    @pictrigger.command(name="cooldown")
    async def pt_cooldown(self, ctx, name: str, seconds: int):
        """Seconds between replies for the same trigger in one channel."""
        s = max(0, min(86400, seconds))
        ok = await self._set(ctx, name, "cooldown", s)
        await ctx.send("⏱️ **%s**: at most once every %ds per channel." % (name, s) if ok else "No trigger called **%s**." % name)

    @pictrigger.command(name="off")
    async def pt_off(self, ctx):
        await self.config.guild(ctx.guild).enabled.set(False)
        await ctx.send("⏸️ Picture triggers paused on this server.")

    @pictrigger.command(name="on")
    async def pt_on(self, ctx):
        await self.config.guild(ctx.guild).enabled.set(True)
        await ctx.send("▶️ Picture triggers on.")

    @staticmethod
    def has_pic(m: discord.Message) -> bool:
        return any((a.content_type or "").startswith("image/") for a in m.attachments) or \
            any(e.type in ("image", "gifv") for e in m.embeds)

    @pictrigger.command(name="test")
    async def pt_test(self, ctx, link: str = ""):
        """Shows what the AI sees in a picture and which trigger would fire.

        Reply to the picture, paste its message link after the command, attach one, or just run it:
        then it uses the newest picture in the last 15 messages of this channel."""
        target = None
        ref = ctx.message.reference
        m = re.search(r"channels/(\d+|@me)/(\d+)/(\d+)", link) or re.fullmatch(r"(\d{15,22})", link.strip())
        try:
            if m and m.re.groups == 3:
                ch = ctx.guild.get_channel_or_thread(int(m.group(2))) if m.group(2).isdigit() else None
                target = await ch.fetch_message(int(m.group(3))) if ch else None
            elif m:
                target = await ctx.channel.fetch_message(int(m.group(1)))
            elif ref and ref.message_id:
                target = ref.resolved if isinstance(ref.resolved, discord.Message) else await ctx.channel.fetch_message(ref.message_id)
            elif self.has_pic(ctx.message):
                target = ctx.message
            else:
                async for old in ctx.channel.history(limit=15, before=ctx.message):
                    if self.has_pic(old):
                        target = old
                        break
        except (discord.HTTPException, ValueError, AttributeError):
            target = None
        if not target or not self.has_pic(target):
            return await ctx.send("Couldn't find a picture. Reply to it, paste its message link after the command, "
                                  "or run it right after the picture is posted.")
        async with ctx.typing():
            caps = await self.describe(target)
        if not caps:
            if not await self.config.vision_model():
                return await ctx.send("No vision model set yet: the bot owner runs `%spictriggerset model <name>`." % ctx.clean_prefix)
            return await ctx.send("The picture AI didn't answer (busy or offline). Try again in a minute.")
        tr = await self.config.guild(ctx.guild).triggers()
        hits = self.matches(" | ".join(caps), tr)
        await ctx.send("👀 **AI sees** (%s's picture): %s\n**Would fire:** %s" % (target.author.display_name, " | ".join(caps)[:900],
                       ", ".join(" / ".join(t["names"]) for _, t in hits) or "nothing"),
                       allowed_mentions=discord.AllowedMentions.none())

    # ------------------------------------------------------------ bot owner: vision model
    @commands.group(name="pictriggerset")
    @commands.is_owner()
    async def pictriggerset(self, ctx):
        """Vision model settings (bot owner). API key, if needed: `[p]set api vision api_key,<key>`."""

    @pictriggerset.command(name="show")
    async def pts_show(self, ctx):
        g = await self.config.all()
        key = (await self.bot.get_shared_api_tokens("vision")).get("api_key")
        await ctx.send("API: `%s`\nURL: `%s`\nModel: `%s`\nAPI key: %s\nPrompt: %s"
                       % (g["vision_api"], g["vision_url"], g["vision_model"] or "not set", "set" if key else "none",
                          g["prompt"][:500]))

    @pictriggerset.command(name="url")
    async def pts_url(self, ctx, url: str):
        """Base URL: Ollama (`http://host:11434`) or OpenAI-compatible (`https://host/v1`)."""
        await self.config.vision_url.set(url.strip())
        await ctx.send("Vision URL set.")

    @pictriggerset.command(name="model")
    async def pts_model(self, ctx, *, model: str):
        """Vision model name (e.g. `qwen2.5vl:7b`, `llava`, `gpt-4o-mini`)."""
        await self.config.vision_model.set(model.strip())
        await ctx.send("Vision model: `%s`" % model.strip())

    @pictriggerset.command(name="api")
    async def pts_api(self, ctx, api: str):
        """`ollama` or `openai` (any OpenAI-compatible server)."""
        api = api.lower().strip()
        if api not in ("ollama", "openai"):
            return await ctx.send("Use `ollama` or `openai`.")
        await self.config.vision_api.set(api)
        await ctx.send("Vision API: `%s`" % api)

    @pictriggerset.command(name="prompt")
    async def pts_prompt(self, ctx, *, prompt: str = ""):
        """Change the caption prompt (empty = default)."""
        await self.config.prompt.set(prompt.strip() or CAPTION_PROMPT)
        await ctx.send("Caption prompt %s." % ("set" if prompt.strip() else "reset"))
