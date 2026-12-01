# red-cogs

Cogs for [Red-DiscordBot](https://github.com/Cog-Creators/Red-DiscordBot) (3.5+). From the E-Flix crew.
Built for one loud group chat, sanded down so they run on anyone's bot. If you know, you know.

| Cog | What it does |
| --- | --- |
| **linkfix** | X / Instagram / Bluesky / Reddit / TikTok / Facebook / Threads links get a real post card: author, text, stats, photo gallery, and the video as a playable file. Video-site links (YouTube, Twitch, Rumble, Kick, Imgur...) only when Discord's own preview can't play them. |
| **pictrigger** | Someone posts a picture of *that guy* again? A vision model describes every picture; if it names something on your list, the bot answers with your line. |
| **bsplit** | Scan a receipt, split the bill. A thread with a live board: everyone claims what they had, tax/tip spread by share, pay links, "sent" ticks you off, one reminder for the stragglers. |
| **birthdays** | Birthday cards at each member's local midnight, set with buttons/dropdowns or slash commands. Optional role for the day, upcoming list, monthly post. |
| **pickem** | Weekly NFL pick'em with buttons. Picks lock at kickoff, ESPN scores, season table, streaks, and a roast for the worst pick of the week. |

## Install

```
[p]load downloader
[p]repo add red-cogs https://github.com/LilPeen/red-cogs
[p]cog install red-cogs linkfix pictrigger bsplit birthdays pickem
[p]load linkfix pictrigger bsplit birthdays pickem
```

Install only what you want; each cog stands alone.

## Setup

### linkfix
Needs **ffmpeg + ffprobe** on the bot's PATH (`apt install ffmpeg`, or a static build). **yt-dlp** is installed as a
requirement. It's on in every server once loaded.

```
[p]linkfix                     status, counts, upload limit
[p]linkfix toggle              on/off for this server
[p]linkfix ignore #channel     skip a channel (and its threads)
[p]linkfix test <link>         show the card now, never deletes anything
[p]linkfixset show             (bot owner) tools in use
[p]linkfixset ytdlp <path>     use your own yt-dlp binary (empty = Red's Python / PATH)
[p]linkfixset ffmpeg <path>    ffmpeg path, ffprobe is looked for next to it
[p]linkfixset cookies <path>   Netscape cookies.txt of an Instagram session (throwaway account!) for full IG cards
[p]linkfixset autoupdate true  update yt-dlp once a day (sites break it often)
```

Give the bot **Manage Messages** and it replaces the original message (header says who shared it); without it, it replies.
Links inside `<...>` are left alone, `||spoilered||` links stay spoilered. Data comes from public endpoints
(fxtwitter, the Bluesky public API, vxreddit, fixthreads) and yt-dlp, all from your bot's IP.

### pictrigger
Needs a **vision model**: [Ollama](https://ollama.com) with a vision model (`qwen2.5vl`, `llava`, `gemma3`...) or any
OpenAI-compatible `/v1/chat/completions` server.

```
[p]pictriggerset url http://localhost:11434      Ollama (default)
[p]pictriggerset model qwen2.5vl:7b
[p]pictriggerset api openai                       for OpenAI-compatible servers, then url = https://host/v1
[p]set api vision api_key,<key>                   only if your server wants a key
[p]pictriggerset prompt <text>                    change the caption prompt (empty = default)

[p]pictrigger add "Name|Other name" your reply    add/replace a trigger
[p]pictrigger list | remove <name> | chance <name> <1-100> | cooldown <name> <seconds>
[p]pictrigger test                                reply to a picture: what the AI sees, what would fire
[p]pictrigger off | on
```

Nothing is sent to the model until a server has at least one trigger.

### bsplit
```
[p]bsplit Pizza night @a @b      with a receipt photo attached, or as a reply to one
[p]bsplit pay Cash App: $me, Venmo: @me     your pay info (Cash App / Venmo / PayPal / Zelle become pay links)
[p]bsplit open                   bills where you still owe or are owed
[p]bsplitset url|model|api ...   (bot owner) vision model for reading receipts, same as pictrigger; key: [p]set api vision api_key,<key>
[p]bsplitset web https://split.example.com 8797 127.0.0.1   optional web page per bill (off by default)
```

Without a vision model the payer just types the items (✏️ Edit, `qty | name | price`). The web page is served by the cog
on `host:port`; put your own reverse proxy or tunnel in front of it and give its public URL. Links appear on the boards
once that URL answers.

### birthdays
```
[p]bdayset channel #birthdays    where cards go (required)
[p]bdayset role @Birthday        optional role for the day
[p]bdayset timezone America/Chicago     server default (members can set their own)
[p]bdayset monthly true          list of the month's birthdays on the 1st
[p]birthday set | show | upcoming | list | hideage | timezone | remove
```

Hybrid commands: run `[p]slash enable birthday` / `[p]slash enable bdayset` and `[p]slash sync` for slash versions.

### pickem
```
[p]pickem channel #sports        (bot owner) the one channel it lives in
[p]pickem timezone America/New_York     kickoff times + the Tuesday 10:00 post
[p]pickem protect @user          never picked for the worst-pick roast
[p]pickem post | recap | on | off
[p]pickem | board | week [n]     players (in the pick'em channel)
```

## Requirements
- Red-DiscordBot 3.5+, Python 3.9+
- linkfix: `yt-dlp` (auto), `ffmpeg` + `ffprobe` (system)
- pictrigger / bsplit: a vision endpoint (Ollama or OpenAI-compatible), `Pillow` (auto) to shrink big photos
- birthdays: `tzdata` (auto, for Windows hosts)

## Credits / licence
MIT, see [LICENSE](LICENSE). All cogs are original work. linkfix leans on the free services run by the
[FxEmbed](https://github.com/FxEmbed/FxEmbed), vxreddit and fixthreads folks, plus [yt-dlp](https://github.com/yt-dlp/yt-dlp)
and FFmpeg. Pick'em scores come from ESPN's public scoreboard; not affiliated with the NFL or ESPN.
