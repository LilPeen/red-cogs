"""LinkFix: shows social media posts and videos right in Discord.

Social links (X, Instagram, Threads, Bluesky, Reddit, TikTok, Facebook) are ALWAYS shown as a full post card, because
Discord's own previews for them are unreliable (no video, still images, nothing for text posts). The bot posts one
message per link: who shared it + their text, then a card with the post's author, avatar, text, stats and time, its
photos as a gallery, and its video as a playable file. Then it deletes the original (keeps the channel tidy).
Video sites (YouTube, Vimeo, Twitch, Streamable, Rumble, Kick, Dailymotion, Odysee, 9GAG, Tumblr, Pinterest, Imgur,
Bilibili...) are only touched when Discord's own preview can't play them (YouTube/Vimeo/Streamable/Twitch usually can).

Where the data comes from (all from the bot's own IP):
  X          api.fxtwitter.com (text/photos/stats; text-only posts too) + yt-dlp for videos
  Bluesky    public.api.bsky.app (no key) + yt-dlp for videos
  Instagram  Instagram's own media-info API with a logged-in session (optional cookies.txt, see [p]linkfixset cookies;
             use a throwaway account) + yt-dlp for videos
  Reddit     vxreddit.com page data (Reddit blocks servers);  Threads  fixthreads.seria.moe page data
  TikTok, Facebook, video sites   yt-dlp
  Truth Social: blocked by Cloudflare, nothing works.
If a post can't be read at all, the bot posts a "fixer" link Discord can preview (fxtwitter, eeinstagram, ...).
Videos over the server's upload limit are shrunk with ffmpeg; if that would make them mush, the card links instead.
Skips bot messages and links in <...>; at most 3 links per message, 2 jobs at a time. Keeps the original (and replies)
when it has its own attachments, the bot lacks Manage Messages, or the text is very long. [p]linkfix test never deletes.
Tools: yt-dlp (pip requirement, or a path set with [p]linkfixset ytdlp) and ffmpeg/ffprobe (PATH, or [p]linkfixset ffmpeg).
Commands (server managers): [p]linkfix, [p]linkfix toggle, [p]linkfix ignore #channel, [p]linkfix test <url>.
Bot owner: [p]linkfixset (ytdlp / ffmpeg / cookies / autoupdate).
"""
import asyncio
import datetime as dt
import html
import json
import logging
import mimetypes
import os
import re
import shutil
import sys
import tempfile
import time
from typing import Dict, List, Optional, Tuple

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.data_manager import cog_data_path

log = logging.getLogger("red.linkfix")

BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
DISCORD_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
WAIT_FOR_PREVIEW = 5      # seconds Discord gets to build its own preview first (matters for video sites)
MAX_LINKS = 3
MIN_VIDEO_KBPS = 250      # below this a shrunk video is mush: link instead
MAX_DOWNLOAD = 250 * 1024 * 1024
MAX_IMAGES = 10
VIDEO_SITE_MAX_S = 20 * 60   # video sites: longer videos are left to the link

# (site, kind, pattern, fixer). kind "social" = always carded; "video" = only when Discord's preview can't play it.
SITES = [
    ("twitter", "social", r"https?://(?:www\.|mobile\.)?(?:twitter|x)\.com/\w+/status/\d+[^\s<>|]*",
     lambda u: re.sub(r"//(?:www\.|mobile\.)?(?:twitter|x)\.com", "//fxtwitter.com", u, flags=re.I)),
    ("instagram", "social", r"https?://(?:www\.)?(?:kk|dd|ee|uu|vx|g)?instagram(?:ez)?\.com/(?:[\w.]+/)?(?:p|reels?|tv)/[\w-]+[^\s<>|]*",
     lambda u: re.sub(r"//(?:www\.)?(?:kk|dd|ee|uu|vx|g)?instagram(?:ez)?\.com", "//eeinstagram.com", u, flags=re.I)),   # fixer-domain links too
    ("bluesky", "social", r"https?://bsky\.app/profile/[^/\s]+/post/\w+",
     lambda u: u.replace("//bsky.app", "//fxbsky.app")),
    ("reddit", "social", r"https?://(?:(?:www|old|new|m|np)\.)?reddit\.com/r/\w+/(?:comments|s)/\w+[^\s<>|]*|https?://redd\.it/\w+",
     lambda u: re.sub(r"//(?:(?:www|old|new|m|np)\.)?reddit\.com|//redd\.it", "//vxreddit.com", u, flags=re.I)),
    ("tiktok", "social", r"https?://(?:www\.|vm\.|vt\.|m\.)?tiktok\.com/[^\s<>|]+",
     lambda u: re.sub(r"//(?:www\.|vm\.|vt\.|m\.)?tiktok\.com", "//tnktok.com", u, flags=re.I)),
    ("facebook", "social", r"https?://(?:www\.|m\.|web\.)?(?:facebook\.com/(?:[^\s<>|]*/)?(?:videos|reels?|share|watch|posts|story\.php|photo)[^\s<>|]*|fb\.watch/[^\s<>|]+)",
     lambda u: re.sub(r"//(?:www\.|m\.|web\.)?facebook\.com", "//facebed.com", u, flags=re.I)),
    ("threads", "social", r"https?://(?:www\.)?threads\.(?:net|com)/(?:@[\w.]+/post/[\w-]+|share/[\w-]+|t/[\w-]+)[^\s<>|]*",
     lambda u: re.sub(r"//(?:www\.)?threads\.(?:net|com)", "//fixthreads.seria.moe", u.split("?")[0], flags=re.I)),
    ("truthsocial", "social", r"https?://(?:www\.)?truthsocial\.com/@\w+/posts/\d+", None),
    # video sites: only when Discord can't play the preview
    ("youtube", "video", r"https?://(?:www\.|m\.|music\.)?(?:youtube\.com/(?:watch\?[^\s<>|]*v=|shorts/|live/)[\w-]+[^\s<>|]*|youtu\.be/[\w-]+[^\s<>|]*)", None),
    ("vimeo", "video", r"https?://(?:www\.)?vimeo\.com/\d+[^\s<>|]*", None),
    ("twitch", "video", r"https?://(?:clips\.twitch\.tv/[\w-]+|(?:www\.|m\.)?twitch\.tv/(?:\w+/clip/[\w-]+|videos/\d+))[^\s<>|]*", None),
    ("streamable", "video", r"https?://(?:www\.)?streamable\.com/\w+", None),
    ("rumble", "video", r"https?://(?:www\.)?rumble\.com/[\w-]+\.html[^\s<>|]*", None),
    ("kick", "video", r"https?://(?:www\.)?kick\.com/[\w-]+/(?:clips|videos)/[\w-]+[^\s<>|]*|https?://(?:www\.)?kick\.com/[\w-]+\?clip=[\w-]+", None),
    ("dailymotion", "video", r"https?://(?:www\.)?(?:dailymotion\.com/video/|dai\.ly/)\w+", None),
    ("odysee", "video", r"https?://(?:www\.)?odysee\.com/@[^\s<>|]+", None),
    ("9gag", "video", r"https?://(?:www\.)?9gag\.com/gag/\w+", None),
    ("tumblr", "video", r"https?://(?:www\.)?(?:[\w-]+\.tumblr\.com/(?:post/)?\d+|tumblr\.com/[\w-]+/\d+)[^\s<>|]*", None),
    ("pinterest", "video", r"https?://(?:(?:www|\w\w)\.)?pinterest\.\w+(?:\.\w+)?/pin/[\w-]+[^\s<>|]*|https?://pin\.it/\w+", None),
    ("imgur", "video", r"https?://(?:i\.)?imgur\.com/(?:gallery/|a/)?\w+(?:\.gifv)?", None),
    ("bilibili", "video", r"https?://(?:www\.)?bilibili\.com/video/\w+[^\s<>|]*|https?://b23\.tv/\w+", None),
]
SITES = [(s, k, re.compile(rx, re.I), fx) for s, k, rx, fx in SITES]
EXTERNAL_CLIP = re.compile(r"https?://(?:www\.|v3\.)?(?:redgifs\.com/(?:watch|ifr)/\w+|i\.imgur\.com/\w+\.(?:gifv|mp4)|imgur\.com/(?:a/|gallery/)?\w+|"
                           r"streamable\.com/\w+|gfycat\.com/\w+|giphy\.com/gifs/[\w-]+|clips\.twitch\.tv/[\w-]+|v\.redd\.it/\w+)", re.I)
LABEL = {"twitter": "X", "instagram": "Instagram", "bluesky": "Bluesky", "reddit": "Reddit", "tiktok": "TikTok",
         "facebook": "Facebook", "threads": "Threads", "truthsocial": "Truth Social", "youtube": "YouTube", "vimeo": "Vimeo",
         "twitch": "Twitch", "streamable": "Streamable", "rumble": "Rumble", "kick": "Kick", "dailymotion": "Dailymotion",
         "odysee": "Odysee", "9gag": "9GAG", "tumblr": "Tumblr", "pinterest": "Pinterest", "imgur": "Imgur", "bilibili": "Bilibili"}
COLOR = {"twitter": 0x1D9BF0, "instagram": 0xE1306C, "bluesky": 0x1185FE, "reddit": 0xFF4500, "tiktok": 0x25F4EE,
         "facebook": 0x1877F2, "threads": 0x8A8A8A, "youtube": 0xFF0000, "twitch": 0x9146FF, "kick": 0x53FC18,
         "rumble": 0x85C742, "vimeo": 0x1AB7EA}
HOSTS = {"twitter": ("twitter.com", "x.com"), "youtube": ("youtube.com", "youtu.be"), "twitch": ("twitch.tv",),
         "dailymotion": ("dailymotion.com", "dai.ly"), "pinterest": ("pinterest.", "pin.it"), "bilibili": ("bilibili.com", "b23.tv")}


def find_links(text: str) -> List[Tuple[str, str, str]]:
    seen, out = set(), []
    text = re.sub(r"<https?://[^>]+>", " ", text or "")   # <link> = poster asked for no preview: leave it alone
    for site, kind, rx, _ in SITES:
        for m in rx.finditer(text):
            u = m.group(0).rstrip(").,!?*_~`'\"")
            if u not in seen:
                seen.add(u)
                out.append((site, kind, u))
    return out[:MAX_LINKS]


LANGS = {"zh": "Chinese", "ja": "Japanese", "ko": "Korean", "es": "Spanish", "pt": "Portuguese", "fr": "French", "de": "German",
         "it": "Italian", "ru": "Russian", "uk": "Ukrainian", "ar": "Arabic", "tr": "Turkish", "pl": "Polish", "nl": "Dutch",
         "hi": "Hindi", "id": "Indonesian", "th": "Thai", "vi": "Vietnamese", "tl": "Tagalog", "sv": "Swedish"}


def spoiler_urls(text: str) -> set:
    """Links posted inside ||spoiler|| tags; their card, images and videos stay spoilered too."""
    return {m.group(0) for sp in re.findall(r"\|\|(.+?)\|\|", text or "", re.S) for m in re.finditer(r"https?://\S+", sp)}


def sp(text: str, on: bool) -> str:
    return ("||%s||" % text) if (on and text) else text


def fixer_for(site: str, url: str) -> Optional[str]:
    for s, _, _, fx in SITES:
        if s == site and fx:
            return fx(url)
    return None


def num(n) -> str:
    try:
        n = int(n)
    except (TypeError, ValueError):
        return ""
    return "%.1fM" % (n / 1e6) if n >= 1e6 else "%.1fK" % (n / 1e3) if n >= 1e4 else str(n)


def stats(*pairs) -> str:
    return "  ".join("%s %s" % (icon, num(v)) for icon, v in pairs if num(v) not in ("", "0"))


async def run(cmd: List[str], timeout: int) -> Tuple[int, str, str]:
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except asyncio.TimeoutError:
        p.kill()
        await p.wait()
        return 124, "", "timeout"
    return p.returncode, out.decode(errors="replace"), err.decode(errors="replace")


def ig_cookie_header(path: str) -> str:
    if not path:
        return ""
    try:
        rows = [ln.rstrip("\n").split("\t") for ln in open(path) if ln.strip() and not ln.startswith("#")]
    except OSError:
        return ""
    return "; ".join("%s=%s" % (r[5], r[6]) for r in rows if len(r) >= 7 and "instagram.com" in r[0])


def ig_media_id(shortcode: str) -> int:
    a = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    n = 0
    for ch in shortcode[:11]:
        n = n * 64 + a.index(ch)
    return n


def new_post(site: str, url: str) -> Dict:
    return {"site": site, "url": url, "author": "", "handle": "", "avatar": None, "title": "", "text": "", "stats": "",
            "ts": None, "images": [], "videos": [], "video_url": None, "note": ""}


class LinkFix(commands.Cog):
    """Shows social media posts and videos right in Discord."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0xE7F1A5, force_registration=True)
        self.config.register_guild(enabled=True, ignored=[], fixed=0)
        # bot-owner settings: empty = auto (yt-dlp from Red's Python / PATH, ffmpeg from PATH, no Instagram session)
        self.config.register_global(ytdlp="", ffmpeg="", cookies="", autoupdate=False)
        self.sem = asyncio.Semaphore(2)
        self.recent = {}
        self.ytdlp, self.ffmpeg, self.ffprobe, self.cookies = [sys.executable, "-m", "yt_dlp"], "ffmpeg", "ffprobe", ""
        self.updater = None

    async def cog_load(self):
        await self.load_tools()
        self.updater = asyncio.create_task(self._update_loop())

    def cog_unload(self):
        if self.updater:
            self.updater.cancel()

    async def red_delete_data_for_user(self, **kwargs):
        return

    async def load_tools(self):
        g = await self.config.all()
        if g["ytdlp"]:
            self.ytdlp = [g["ytdlp"]]
        elif shutil.which("yt-dlp"):
            self.ytdlp = [shutil.which("yt-dlp")]
        else:
            self.ytdlp = [sys.executable, "-m", "yt_dlp"]
        ff = g["ffmpeg"] or shutil.which("ffmpeg") or "ffmpeg"
        self.ffmpeg = ff
        probe = os.path.join(os.path.dirname(ff), "ffprobe") if os.path.dirname(ff) else ""
        self.ffprobe = probe if probe and os.path.exists(probe) else (shutil.which("ffprobe") or "ffprobe")
        self.cookies = g["cookies"] if g["cookies"] and os.path.exists(g["cookies"]) else ""

    async def _update_loop(self):   # optional: keep yt-dlp current (sites change their pages often)
        await asyncio.sleep(60)
        while True:
            try:
                if await self.config.autoupdate():
                    own_pip = os.path.join(os.path.dirname(self.ytdlp[0]), "pip") if len(self.ytdlp) == 1 else ""
                    if own_pip and os.path.exists(own_pip):     # yt-dlp in its own venv: update it there
                        cmd = [own_pip, "install", "-q", "-U", "yt-dlp"]
                    else:                                       # same place Red's [p]pipinstall uses
                        lib = cog_data_path(raw_name="Downloader") / "lib"
                        cmd = [sys.executable, "-m", "pip", "install", "-q", "-U", "--target", str(lib), "yt-dlp"]
                    rc, out, err = await run(cmd, 300)
                    if rc:
                        log.warning("yt-dlp update failed: %s", err[-300:])
            except Exception:  # noqa: BLE001
                log.exception("yt-dlp update")
            await asyncio.sleep(86400)

    # ---------- listener ----------
    @commands.Cog.listener()
    async def on_message_without_command(self, message: discord.Message):
        if message.author.bot or not message.guild or "http" not in (message.content or ""):
            return
        links = find_links(message.content)
        if not links:
            return
        conf = await self.config.guild(message.guild).all()
        parent = getattr(message.channel, "parent_id", None)   # Discord threads follow their channel's ignore setting
        if not conf["enabled"] or message.channel.id in conf["ignored"] or parent in conf["ignored"]:
            return
        if await self.bot.cog_disabled_in_guild(self, message.guild):
            return
        perms = message.channel.permissions_for(message.guild.me)
        can_send = perms.send_messages_in_threads if isinstance(message.channel, discord.Thread) else perms.send_messages
        if not (can_send and perms.attach_files and perms.embed_links and perms.read_message_history):
            return
        if message.id in self.recent:
            return
        self.recent[message.id] = time.time()
        for k in [k for k, t in self.recent.items() if time.time() - t > 3600]:
            self.recent.pop(k, None)
        await asyncio.sleep(WAIT_FOR_PREVIEW)
        try:
            message = await message.channel.fetch_message(message.id)   # now with Discord's preview, if any
        except discord.HTTPException:
            return
        try:
            await self.process(message, links, force=False, replace=True)
        except Exception:  # noqa: BLE001
            log.exception("linkfix %s", links)

    def preview_plays(self, message: discord.Message, site: str) -> bool:
        """Video sites: does Discord's own preview already play it?"""
        hosts = HOSTS.get(site, (site,))
        mine = [e for e in message.embeds if e.url and any(h in e.url.lower() for h in hosts)]
        return any((e.video and e.video.url) or e.type in ("video", "gifv") for e in mine)

    # ---------- one message ----------
    async def process(self, message: discord.Message, links, force: bool, replace: bool) -> str:
        limit = (message.guild.filesize_limit if message.guild else 10 * 1024 * 1024) - 256 * 1024
        max_h = 1080 if limit >= 45 * 1048576 else 720
        async with self.sem:
            with tempfile.TemporaryDirectory(prefix="linkfix-") as tmp:
                posts = []
                hidden = spoiler_urls(message.content)
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
                    for site, kind, url in links:
                        if kind == "video" and not force and self.preview_plays(message, site):
                            posts.append(dict(new_post(site, url), skip="Discord's own preview plays it"))
                            continue
                        d = os.path.join(tmp, "%d" % len(posts))
                        os.makedirs(d, exist_ok=True)
                        try:
                            p = await self.read_post(http, site, kind, url, d, max_h)
                        except Exception as e:  # noqa: BLE001
                            log.info("linkfix read %s failed: %r", url, e)
                            p = dict(new_post(site, url), note="read failed: %s" % str(e)[:120])
                        await self.fit_videos(p, limit)
                        p["spoiler"] = any(url in h or h.startswith(url) for h in hidden)
                        p["fixer"] = None
                        if not (p["text"] or p["title"] or p["images"] or p["videos"]):
                            if kind == "video":
                                p["skip"] = p["note"] or "no video found"
                            else:
                                p["fixer"] = fixer_for(site, url)
                        posts.append(p)
                todo = [p for p in posts if not p.get("skip") and (p["fixer"] or p["text"] or p["title"] or p["images"] or p["videos"])]
                summary = "; ".join("%s: %s" % (LABEL[p["site"]], p.get("skip") or p["note"] or
                                                ("fixer link" if p["fixer"] else "%d img %d vid" % (len(p["images"]), len(p["videos"]))))
                                    for p in posts)
                if not todo:
                    log.info("linkfix %s in #%s: nothing posted | %s", message.id, message.channel, summary)
                    return "nothing posted (%s)" % summary
                perms = message.channel.permissions_for(message.guild.me)
                can_replace = (replace and perms.manage_messages and not message.attachments and not message.stickers
                               and len(message.content) < 1700)
                head = self.header(message, links) if can_replace else None
                ref = message.reference if (can_replace and message.reference and message.reference.message_id) else None
                for i, p in enumerate(todo):
                    await self.send_post(message, p, limit, head if i == 0 else None, ref if i == 0 else None,
                                         reply=not can_replace and i == 0)
                if can_replace:
                    try:
                        await message.delete()
                    except discord.HTTPException as e:
                        log.info("could not delete original %s: %s", message.id, e)
                await self.config.guild(message.guild).fixed.set(await self.config.guild(message.guild).fixed() + 1)
                out = "%s %d post(s)" % ("replaced the original with" if can_replace else "replied with", len(todo))
                log.info("linkfix %s in #%s: %s | %s", message.id, message.channel, out, summary)
                return "%s | %s" % (out, summary)

    def header(self, message: discord.Message, links) -> str:
        text = message.content
        for site, _, url in links:
            text = text.replace(url, "[%s post](<%s>)" % (LABEL[site], url))
        name = discord.utils.escape_markdown(message.author.display_name)
        only_links = not re.sub(r"\[[^\]]+ post\]\(<[^>]+>\)", "", text).strip()
        return (("📎 **%s** shared: %s" % (name, text.strip())) if only_links else ("**%s:** %s" % (name, text.strip())))[:1990]

    async def send_post(self, message, p, limit, head, ref, reply):
        none = discord.AllowedMentions.none()
        kw = {"allowed_mentions": none}
        if ref is not None:
            kw["reference"] = discord.MessageReference(message_id=ref.message_id, channel_id=ref.channel_id,
                                                       guild_id=ref.guild_id, fail_if_not_exists=False)
        send = (lambda **k: message.reply(mention_author=False, **k)) if reply else (lambda **k: message.channel.send(**k))
        if p["fixer"]:   # couldn't read the post: a link Discord can preview
            await send(content=((head + "\n") if head else "") + sp(p["fixer"], p.get("spoiler")), **kw)
            return
        embeds, files, size = self.card(p)
        videos = list(p["videos"])
        # one message when it fits (Discord: 10 files, upload limit per message); else card first, videos after
        first_videos = []
        while videos and len(files) + len(first_videos) < 10 and size + os.path.getsize(videos[0]) <= limit:
            size += os.path.getsize(videos[0])
            first_videos.append(videos.pop(0))
        if p.get("extlink"):   # the page a Reddit post links to: Discord previews it under the card
            head = ((head + "\n") if head else "") + "🔗 " + sp(p["extlink"], p.get("spoiler"))
        hide = bool(p.get("spoiler"))
        await send(content=head, embeds=embeds, files=[discord.File(f, spoiler=hide) for f in first_videos] + files, **kw)
        for v in videos:
            await message.channel.send(files=[discord.File(v, spoiler=hide)], allowed_mentions=none)

    def card(self, p) -> Tuple[List[discord.Embed], List[discord.File], int]:
        site = p["site"]
        e = discord.Embed(url=p["url"], color=COLOR.get(site, 0x5865F2))
        hide = bool(p.get("spoiler"))
        desc = p["text"].strip()
        if hide:   # spoilered link: title + text go in the description behind ||..||, images as spoiler attachments
            desc = "\n\n".join(x for x in (p["title"].strip() and "**%s**" % p["title"].strip()[:256], desc[:3900]) if x)
            e.description = sp(desc, True) or "||(spoiler)||"
        else:
            if p["title"]:
                e.title = p["title"][:256]
            if desc:
                e.description = desc[:4000] + ("…" if len(desc) > 4000 else "")
        if not e.title and not desc and not hide:
            e.title = "%s post" % LABEL[site]
        if p["author"] or p["handle"]:
            name = p["author"] or p["handle"]
            if p["handle"] and p["handle"].lstrip("@").lower() != name.lower():
                name += " (@%s)" % p["handle"].lstrip("@")
            e.set_author(name=name[:256], url=p["url"], icon_url=p["avatar"] or None)
        e.set_footer(text=("%s%s" % (LABEL[site], ("  ·  " + p["stats"]) if p["stats"] else ""))[:2048])
        if p["ts"]:
            e.timestamp = p["ts"]
        embeds, files, size = [e], [], 0
        imgs = p["images"][:MAX_IMAGES]
        for i, path in enumerate(imgs):
            name = "img%d%s" % (i, os.path.splitext(path)[1] or ".jpg")
            files.append(discord.File(path, filename=name, spoiler=hide))
            size += os.path.getsize(path)
            if hide:
                continue
            if i == 0:
                e.set_image(url="attachment://" + name)
            elif i < 4:   # same url = Discord shows up to 4 images as one gallery
                embeds.append(discord.Embed(url=p["url"]).set_image(url="attachment://" + name))
        return embeds, files, size

    # ---------- reading a post ----------
    async def read_post(self, http, site, kind, url, d, max_h) -> Dict:
        p = new_post(site, url)
        if site == "twitter":
            await self.read_x(http, p, d, max_h)
        elif site == "bluesky":
            await self.read_bsky(http, p, d, max_h)
        elif site == "instagram":
            await self.read_ig(http, p, d, max_h)
        elif site in ("reddit", "threads"):
            await self.read_fixer_page(http, p, d, max_h)
        elif site == "truthsocial":
            p["note"] = "Truth Social blocks the server"
        else:
            await self.read_ytdlp(p, d, max_h, kind)
        return p

    async def download(self, http, src, path_noext, cap=MAX_DOWNLOAD, headers=None) -> Optional[str]:
        async with http.get(src, headers=headers or {"User-Agent": BROWSER_UA}, allow_redirects=True) as r:
            if r.status != 200:
                return None
            ext = mimetypes.guess_extension((r.headers.get("Content-Type") or "").split(";")[0].strip()) or \
                os.path.splitext(src.split("?")[0])[1][:5] or ".jpg"
            ext = {".jpe": ".jpg", ".jpeg": ".jpg"}.get(ext, ext)
            path, size = path_noext + ext, 0
            with open(path, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 16):
                    size += len(chunk)
                    if size > cap:
                        return None
                    f.write(chunk)
        return path

    async def get_images(self, http, p, urls, d, headers=None):
        for i, u in enumerate(urls[:MAX_IMAGES]):
            try:
                f = await self.download(http, u, os.path.join(d, "i%02d" % i), 30 * 1024 * 1024, headers)
                if f:
                    p["images"].append(f)
            except Exception as e:  # noqa: BLE001
                log.info("image %s: %r", u[:80], e)

    async def read_x(self, http, p, d, max_h):
        sid = re.search(r"/status/(\d+)", p["url"]).group(1)
        async with http.get("https://api.fxtwitter.com/status/%s/en" % sid, headers={"User-Agent": "Red-linkfix/1.0"}) as r:
            j = await r.json(content_type=None)
        t = j.get("tweet") or {}
        if not t:
            p["note"] = "fxtwitter: %s" % (j.get("message") or j.get("code"))
            return
        a = t.get("author") or {}
        p.update(author=a.get("name") or "", handle=a.get("screen_name") or "", avatar=a.get("avatar_url"),
                 text=t.get("text") or "", stats=stats(("💬", t.get("replies")), ("🔁", t.get("retweets")),
                                                       ("❤️", t.get("likes")), ("👁", t.get("views"))))
        tr = t.get("translation") or {}
        if tr.get("text") and (tr.get("source_lang") or t.get("lang") or "en")[:2] != "en":   # like X's auto-translate
            src = tr.get("source_lang_en") or LANGS.get((tr.get("source_lang") or t.get("lang") or "")[:2]) or tr.get("source_lang") or "another language"
            p["text"] = tr["text"] + "\n\n*🌐 Translated from %s*" % src
        if t.get("created_timestamp"):
            p["ts"] = dt.datetime.fromtimestamp(t["created_timestamp"], dt.timezone.utc)
        q = t.get("quote")
        if q:
            p["text"] += "\n\n> **↪ %s (@%s):** %s" % ((q.get("author") or {}).get("name", ""), (q.get("author") or {}).get("screen_name", ""),
                                                     (q.get("text") or "").replace("\n", "\n> ")[:900])
        m = t.get("media") or {}
        vurl = p["url"]
        qm = (q or {}).get("media") or {}
        if not (m.get("photos") or m.get("videos")) and (qm.get("photos") or qm.get("videos")):
            m, vurl = qm, (q.get("url") or vurl)   # quote tweet whose only media is in the quoted tweet
        await self.get_images(http, p, [ph["url"] for ph in m.get("photos") or []], d)
        if m.get("videos"):
            p["videos"] = await self.ytdlp_video(vurl, d, "twitter", max_h, items="1:4")
            if not p["videos"]:   # age-restricted tweets need a login for yt-dlp; the direct mp4 still works
                for i, v in enumerate((m.get("videos") or [])[:4]):
                    try:
                        f = await self.download(http, v.get("url") or "", os.path.join(d, "xv%d" % i))
                        if f:
                            p["videos"].append(f)
                    except Exception as e:  # noqa: BLE001
                        log.info("x video %s: %r", (v.get("url") or "")[:80], e)

    async def read_bsky(self, http, p, d, max_h):
        m = re.search(r"/profile/([^/]+)/post/(\w+)", p["url"])
        api = "https://public.api.bsky.app/xrpc/app.bsky.feed.getPostThread?depth=0&uri=" + \
            "at://%s/app.bsky.feed.post/%s" % (m.group(1), m.group(2))
        async with http.get(api) as r:
            j = await r.json(content_type=None)
        post = (j.get("thread") or {}).get("post") or {}
        if not post:
            p["note"] = "bluesky: %s" % (j.get("message") or "not found")
            return
        a = post.get("author") or {}
        rec = post.get("record") or {}
        p.update(author=a.get("displayName") or "", handle=a.get("handle") or "", avatar=a.get("avatar"),
                 text=rec.get("text") or "", stats=stats(("💬", post.get("replyCount")), ("🔁", post.get("repostCount")),
                                                         ("❤️", post.get("likeCount"))))
        try:
            p["ts"] = dt.datetime.fromisoformat(rec["createdAt"].replace("Z", "+00:00"))
        except (KeyError, ValueError):
            pass
        e = post.get("embed") or {}
        media = e.get("media") or e   # recordWithMedia keeps the media one level down
        await self.get_images(http, p, [i.get("fullsize") for i in media.get("images") or [] if i.get("fullsize")], d)
        if "video" in (media.get("$type") or ""):
            p["videos"] = await self.ytdlp_video(p["url"], d, "bluesky", max_h)

    async def read_ig(self, http, p, d, max_h):
        sc = re.search(r"/(?:p|reels?|tv)/([\w-]+)", p["url"]).group(1)
        p["url"] = "https://www.instagram.com/%s/%s/" % ("reel" if "/reel" in p["url"] else "p", sc)   # kkinstagram & co
        cookie = ig_cookie_header(self.cookies)
        it = None
        if cookie:
            csrf = (re.search(r"csrftoken=([^;]+)", cookie) or [None, ""])[1]
            h = {"User-Agent": BROWSER_UA, "X-IG-App-ID": "936619743392459", "X-CSRFToken": csrf,
                 "Referer": "https://www.instagram.com/", "Cookie": cookie}
            async with http.get("https://i.instagram.com/api/v1/media/%d/info/" % ig_media_id(sc), headers=h) as r:
                if r.status == 200:
                    it = ((await r.json(content_type=None)).get("items") or [None])[0]
                else:
                    p["note"] = "instagram api %d (session expired?)" % r.status
        if not it:   # no session (or it failed): yt-dlp for the video, the card stays plain
            vids = await self.ytdlp_video(p["url"], d, "instagram", max_h)
            p["videos"] = vids
            if not vids:
                p["note"] = p["note"] or "instagram refused the server"
            return
        u = it.get("user") or {}
        p.update(author=u.get("full_name") or u.get("username") or "", handle=u.get("username") or "", avatar=u.get("profile_pic_url"),
                 text=((it.get("caption") or {}).get("text") or ""), stats=stats(("❤️", it.get("like_count")), ("💬", it.get("comment_count")),
                                                                                   ("▶️", it.get("play_count") or it.get("view_count"))))
        if it.get("taken_at"):
            p["ts"] = dt.datetime.fromtimestamp(it["taken_at"], dt.timezone.utc)
        items = it.get("carousel_media") or [it]
        imgs = [((c.get("image_versions2") or {}).get("candidates") or [{}])[0].get("url") for c in items if c.get("media_type") == 1]
        await self.get_images(http, p, [x for x in imgs if x], d)
        if any(c.get("media_type") == 2 for c in items):
            p["videos"] = await self.ytdlp_video(p["url"], d, "instagram", max_h, items="1:%d" % min(len(items), 10))

    async def read_fixer_page(self, http, p, d, max_h=720):
        """Reddit blocks servers (vxreddit); Threads has no yt-dlp support and hides videos (fixthreads). Both serve the
        post's text/media to link previewers."""
        url = p["url"]
        h = {"User-Agent": DISCORD_UA}
        if p["site"] == "threads" and re.search(r"/(share|t)/", url):
            loc = url
            for _ in range(3):   # share links only redirect for crawlers, and only to HEAD; GET bounces .net -> .com first
                async with http.head(loc, headers=h, allow_redirects=False) as r:
                    loc = r.headers.get("Location") or ""
                if not loc or "/post/" in loc:
                    break
            if "/post/" not in loc:
                p["note"] = "share link did not resolve"
                return
            url = loc
        async with http.get(fixer_for(p["site"], url), headers=h, allow_redirects=True) as r:
            page = await r.text(errors="replace")
        meta = {}
        for m in re.finditer(r'<meta\s+(?:property|name)="([^"]+)"\s+content="([^"]*)"', page):
            meta.setdefault(m.group(1).lower(), html.unescape(m.group(2)))
        title, desc = meta.get("og:title", ""), meta.get("og:description", "")
        if p["site"] == "reddit":
            site_name = meta.get("og:site_name", "")   # "u/x on r/y - ⬆️ 123 | 💬 45"
            who, _, st = site_name.partition(" - ")
            p.update(title=title, text=desc if desc != title else "", author=who, stats=st.replace("|", " "))
        else:
            p.update(author=title, text=desc)
        video = meta.get("twitter:player:stream") or meta.get("og:video") or meta.get("og:video:url")
        if video:
            f = await self.download(http, video, os.path.join(d, "v0"), headers=h)
            if f:
                p["videos"].append(f)
        # Reddit LINK posts to a clip host (RedGIFs, Imgur, Streamable...) only carry the link + a thumbnail,
        # so fetch the clip itself with yt-dlp.
        ext = None if video or p["site"] != "reddit" else EXTERNAL_CLIP.search(" ".join((desc, meta.get("og:url", ""), page[:20000])))
        if ext:
            p["videos"] = await self.ytdlp_video(html.unescape(ext.group(0)), d, "reddit", max_h)
            if p["text"].strip() == ext.group(0):
                p["text"] = ""
            p["clip"] = ext.group(0)
        if p["site"] == "reddit" and not ext and not video:
            lk = re.match(r"\s*(https?://\S+)", desc or "")
            if lk and not re.search(r"(?:reddit\.com|redd\.it|redditmedia)", lk.group(1), re.I):
                p["extlink"] = lk.group(1).rstrip(").,")   # e.g. patch notes / news articles linked from Reddit
                if p["text"].strip() == lk.group(1):
                    p["text"] = ""
        if video or p["videos"]:
            pass
        else:
            img = meta.get("og:image") or meta.get("twitter:image")
            if img and "redditstatic" not in img and "default" not in img:
                await self.get_images(http, p, [img], d, headers=h)

    async def read_ytdlp(self, p, d, max_h, kind):
        rc, out, err = await run(self.ytdlp + ["--no-warnings", "--no-playlist", "-J", "--user-agent", BROWSER_UA, p["url"]], 60)
        try:
            info = json.loads(out) if rc == 0 else None
        except ValueError:
            info = None
        if not info:
            p["note"] = ((err.strip().splitlines() or ["?"])[-1])[:150]
            return
        dur = info.get("duration") or 0
        p.update(title=info.get("title") or "", author=info.get("uploader") or info.get("channel") or "",
                 handle=info.get("uploader_id") or "", text=(info.get("description") or "")[:1500],
                 stats=stats(("👁", info.get("view_count")), ("❤️", info.get("like_count")), ("💬", info.get("comment_count"))))
        if p["title"] and p["text"].startswith(p["title"]):
            p["text"] = p["text"][len(p["title"]):].strip()
        if info.get("timestamp"):
            p["ts"] = dt.datetime.fromtimestamp(info["timestamp"], dt.timezone.utc)
        if dur:
            p["stats"] = ("⏱ %d:%02d  " % divmod(int(dur), 60)) + p["stats"]
        if kind == "video" and dur > VIDEO_SITE_MAX_S:
            p["note"] = "longer than %d min: link only" % (VIDEO_SITE_MAX_S // 60)
            p["title"] = p["text"] = ""   # leave long videos to the link itself
            return
        if (info.get("vcodec") not in (None, "none")) or dur or info.get("formats"):
            p["videos"] = await self.ytdlp_video(p["url"], d, p["site"], max_h)

    async def ytdlp_video(self, url, d, site, max_h, items="1") -> List[str]:
        auth = ["--cookies", self.cookies] if site == "instagram" and self.cookies else []
        vd = os.path.join(d, "vid")
        os.makedirs(vd, exist_ok=True)
        ff_loc = ["--ffmpeg-location", self.ffmpeg] if os.path.dirname(self.ffmpeg) else []
        # res = yt-dlp's SHORTER side, so vertical phone videos count right; prefer mp4
        rc, out, err = await run(self.ytdlp + ["--no-warnings", "--yes-playlist", "--playlist-items", items, "-f", "bv*+ba/b",
                                  "-S", "res:%d,ext:mp4:m4a" % max_h, "--merge-output-format", "mp4",
                                  "--max-filesize", str(MAX_DOWNLOAD),
                                  "--user-agent", BROWSER_UA] + auth + ff_loc + ["-o", os.path.join(vd, "%(autonumber)s-%(id)s.%(ext)s"), url], 300)
        files = sorted(os.path.join(vd, f) for f in os.listdir(vd) if not f.endswith((".part", ".ytdl", ".json")))
        if not files:
            log.info("yt-dlp %s: %s", url[:80], (err.strip().splitlines() or ["no file"])[-1][:200])
        return [f for f in files if f.endswith((".mp4", ".webm", ".mov", ".mkv", ".m4v"))]

    async def fit_videos(self, p, limit):
        kept = []
        for f in p["videos"]:
            if os.path.getsize(f) > limit:
                f = await self.shrink(f, limit)
                if not f:
                    p["note"] = "video too long for the upload limit: link only"
                    continue
            kept.append(f)
        p["videos"] = kept

    async def shrink(self, path: str, limit: int) -> Optional[str]:
        rc, out, _ = await run([self.ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path], 30)
        try:
            dur = float(out.strip())
        except ValueError:
            return None
        for factor in (0.9, 0.72):
            kbps = int(limit * 8 * factor / dur / 1000) - 96
            if kbps < MIN_VIDEO_KBPS:
                return None
            outp = path.rsplit(".", 1)[0] + "-small.mp4"
            height = 1080 if kbps > 4000 else 720 if kbps > 1500 else 480 if kbps > 600 else 360
            rc, _, err = await run([self.ffmpeg, "-y", "-v", "error", "-i", path, "-vf", "scale=-2:'min(%d,ih)'" % height,
                                    "-c:v", "libx264", "-preset", "veryfast", "-b:v", "%dk" % kbps, "-maxrate", "%dk" % int(kbps * 1.3),
                                    "-bufsize", "%dk" % (kbps * 2), "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", outp], 600)
            if rc == 0 and os.path.exists(outp) and os.path.getsize(outp) <= limit:
                return outp
            log.info("shrink pass %.2f: rc=%s %s", factor, rc, err[-200:])
        return None

    # ---------- commands ----------
    @commands.group(invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def linkfix(self, ctx: commands.Context):
        """Social media posts and videos shown right in Discord."""
        c = await self.config.guild(ctx.guild).all()
        rc, out, _ = await run(self.ytdlp + ["--version"], 20)
        ign = ", ".join("<#%d>" % i for i in c["ignored"]) or "none"
        ig = "signed in" if ig_cookie_header(self.cookies) else "not signed in"
        await ctx.send("Link fixer is **%s** here. Handled %d messages. Ignored channels: %s. Upload limit here: %d MB. "
                       "yt-dlp %s. Instagram: %s.\n`%slinkfix toggle` · `%slinkfix ignore #channel` · `%slinkfix test <link>`"
                       % ("on" if c["enabled"] else "off", c["fixed"], ign, ctx.guild.filesize_limit // 1048576, out.strip() or "?",
                          ig, ctx.clean_prefix, ctx.clean_prefix, ctx.clean_prefix))

    @linkfix.command()
    async def toggle(self, ctx: commands.Context):
        """Turn the link fixer on/off for this server."""
        v = not await self.config.guild(ctx.guild).enabled()
        await self.config.guild(ctx.guild).enabled.set(v)
        await ctx.send("Link fixer is now **%s**." % ("on" if v else "off"))

    @linkfix.command()
    async def ignore(self, ctx: commands.Context, channel: discord.TextChannel):
        """Skip (or stop skipping) a channel and its threads."""
        async with self.config.guild(ctx.guild).ignored() as ign:
            if channel.id in ign:
                ign.remove(channel.id)
                msg = "No longer ignoring %s." % channel.mention
            else:
                ign.append(channel.id)
                msg = "Ignoring %s." % channel.mention
        await ctx.send(msg)

    @linkfix.command()
    async def test(self, ctx: commands.Context, url: str):
        """Show a link's post card now (even if Discord's preview works). Never deletes anything."""
        links = find_links(url)
        if not links:
            return await ctx.send("That isn't a link I know.")
        async with ctx.typing():
            res = await self.process(ctx.message, links[:1], force=True, replace=False)
        await ctx.send("-# linkfix test: %s" % res[:1900])

    # ---------- bot owner settings ----------
    @commands.group()
    @commands.is_owner()
    async def linkfixset(self, ctx: commands.Context):
        """LinkFix tools (bot owner)."""

    @linkfixset.command(name="show")
    async def lfs_show(self, ctx: commands.Context):
        """Show the tools LinkFix uses."""
        g = await self.config.all()
        await ctx.send("yt-dlp: `%s`\nffmpeg: `%s` / ffprobe: `%s`\nInstagram cookies: %s\nDaily yt-dlp update: %s"
                       % (" ".join(self.ytdlp), self.ffmpeg, self.ffprobe, "set" if self.cookies else "not set",
                          "on" if g["autoupdate"] else "off"))

    @linkfixset.command(name="ytdlp")
    async def lfs_ytdlp(self, ctx: commands.Context, path: str = ""):
        """Path to a yt-dlp executable (empty = Red's Python module / PATH)."""
        await self.config.ytdlp.set(path)
        await self.load_tools()
        await ctx.send("yt-dlp: `%s`" % " ".join(self.ytdlp))

    @linkfixset.command(name="ffmpeg")
    async def lfs_ffmpeg(self, ctx: commands.Context, path: str = ""):
        """Path to ffmpeg (ffprobe is looked for next to it; empty = PATH)."""
        await self.config.ffmpeg.set(path)
        await self.load_tools()
        await ctx.send("ffmpeg: `%s`, ffprobe: `%s`" % (self.ffmpeg, self.ffprobe))

    @linkfixset.command(name="cookies")
    async def lfs_cookies(self, ctx: commands.Context, path: str = ""):
        """Netscape cookies.txt of an Instagram session (use a throwaway account; empty = none)."""
        await self.config.cookies.set(path)
        await self.load_tools()
        await ctx.send("Instagram cookies: %s" % ("loaded" if self.cookies else "not set (or file missing)"))

    @linkfixset.command(name="autoupdate")
    async def lfs_autoupdate(self, ctx: commands.Context, on: bool):
        """Update yt-dlp once a day."""
        await self.config.autoupdate.set(on)
        await ctx.send("Daily yt-dlp update is **%s**." % ("on" if on else "off"))
