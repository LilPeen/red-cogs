"""Birthdays: set with buttons/dropdowns (or a typed date), a card in the birthday channel at the member's local
midnight, an optional role for the day, upcoming list and a monthly post. Works as prefix and slash commands."""
import asyncio
import calendar
import datetime as dt
import logging
from typing import Optional
from zoneinfo import ZoneInfo, available_timezones

import discord
from redbot.core import Config, app_commands, commands
from redbot.core.bot import Red
from redbot.core.utils.menus import menu

log = logging.getLogger("red.birthdays")

DEFAULT_TZ = "America/New_York"
CARD_COLOR = discord.Color.from_rgb(255, 152, 0)
MAX_SLEEP = 6 * 3600  # never sleep longer than this, even if nothing is due
MONTHS = list(calendar.month_name)[1:]
TZ_CHOICES = [
    ("Eastern (New York)", "America/New_York"),
    ("Central (Chicago)", "America/Chicago"),
    ("Mountain (Denver)", "America/Denver"),
    ("Arizona (Phoenix)", "America/Phoenix"),
    ("Pacific (Los Angeles)", "America/Los_Angeles"),
    ("Alaska (Anchorage)", "America/Anchorage"),
    ("Hawaii (Honolulu)", "Pacific/Honolulu"),
    ("Atlantic (Puerto Rico)", "America/Puerto_Rico"),
    ("Mexico City", "America/Mexico_City"),
    ("Brazil (Sao Paulo)", "America/Sao_Paulo"),
    ("UK (London)", "Europe/London"),
    ("Central Europe (Berlin)", "Europe/Berlin"),
    ("Eastern Europe (Athens)", "Europe/Athens"),
    ("India (Kolkata)", "Asia/Kolkata"),
    ("Philippines (Manila)", "Asia/Manila"),
    ("Japan (Tokyo)", "Asia/Tokyo"),
    ("Australia East (Sydney)", "Australia/Sydney"),
    ("UTC", "UTC"),
]
TZ_ALIASES = {
    "EST": "America/New_York", "EDT": "America/New_York", "ET": "America/New_York",
    "CST": "America/Chicago", "CDT": "America/Chicago", "CT": "America/Chicago",
    "MST": "America/Denver", "MDT": "America/Denver", "MT": "America/Denver",
    "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles", "PT": "America/Los_Angeles",
    "AKST": "America/Anchorage", "HST": "Pacific/Honolulu", "GMT": "Europe/London", "BST": "Europe/London",
    "CET": "Europe/Berlin", "IST": "Asia/Kolkata", "JST": "Asia/Tokyo", "AEST": "Australia/Sydney", "UTC": "UTC",
}
DATE_FORMATS = [
    "%m/%d/%Y", "%m/%d/%y", "%m-%d-%Y", "%m-%d-%y", "%Y-%m-%d",
    "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y",
]
DATE_FORMATS_NO_YEAR = ["%m/%d", "%m-%d", "%B %d", "%b %d", "%d %B", "%d %b"]


def resolve_tz(name: Optional[str]) -> Optional[str]:
    """Return a valid IANA zone for a user-typed name, or None."""
    if not name:
        return None
    name = name.strip()
    if name.upper() in TZ_ALIASES:
        return TZ_ALIASES[name.upper()]
    for label, zone in TZ_CHOICES:
        if name.lower() in (label.lower(), zone.lower()):
            return zone
    lowered = {z.lower(): z for z in available_timezones()}
    return lowered.get(name.lower())


def parse_date(text: str):
    """Parse '12/17/1993', 'Dec 17', 'December 17, 1993'... into (month, day, year or None)."""
    text = " ".join(text.replace(",", " ").split())
    today = dt.date.today()
    for fmt in DATE_FORMATS:
        try:
            d = dt.datetime.strptime(text, fmt)
        except ValueError:
            continue
        if not (today.year - 110 <= d.year <= today.year):
            return None
        return d.month, d.day, d.year
    for fmt in DATE_FORMATS_NO_YEAR:
        try:
            d = dt.datetime.strptime(text + " 2000", fmt + " %Y")  # leap year, so Feb 29 parses
        except ValueError:
            continue
        return d.month, d.day, None
    return None


def valid_day(month: int, day: int) -> bool:
    return 1 <= month <= 12 and 1 <= day <= calendar.monthrange(2000, month)[1]


def birthday_this_year(month: int, day: int, year: int) -> dt.date:
    """Feb 29 birthdays are celebrated on Feb 28 in non-leap years."""
    if month == 2 and day == 29 and not calendar.isleap(year):
        return dt.date(year, 2, 28)
    return dt.date(year, month, day)


def next_birthday_midnight(month: int, day: int, tz: ZoneInfo, now_local: dt.datetime) -> dt.datetime:
    for year in (now_local.year, now_local.year + 1):
        d = birthday_this_year(month, day, year)
        when = dt.datetime(d.year, d.month, d.day, tzinfo=tz)
        if when > now_local:
            return when
    return now_local + dt.timedelta(days=366)


def fmt_date(month: Optional[int], day: Optional[int], year: Optional[int] = None) -> str:
    if not month or not day:
        return "not set"
    out = f"{MONTHS[month - 1]} {day}"
    return f"{out}, {year}" if year else out


class YearModal(discord.ui.Modal, title="Birth year"):
    year = discord.ui.TextInput(label="Year (leave empty to remove it)", required=False, max_length=4, placeholder="1993")

    def __init__(self, view: "BirthdayView"):
        super().__init__()
        self.view_ref = view
        if view.year:
            self.year.default = str(view.year)

    async def on_submit(self, interaction: discord.Interaction):
        text = (self.year.value or "").strip()
        if not text:
            self.view_ref.year = None
        elif text.isdigit() and dt.date.today().year - 110 <= int(text) <= dt.date.today().year:
            self.view_ref.year = int(text)
        else:
            await interaction.response.send_message("That doesn't look like a birth year.", ephemeral=True)
            return
        await interaction.response.edit_message(content=self.view_ref.summary(), view=self.view_ref)


class MonthSelect(discord.ui.Select):
    def __init__(self, current: Optional[int]):
        options = [discord.SelectOption(label=m, value=str(i + 1), default=current == i + 1) for i, m in enumerate(MONTHS)]
        super().__init__(placeholder="Month", options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        self.view.month = int(self.values[0])
        await self.view.refresh(interaction)


class DaySelect(discord.ui.Select):
    def __init__(self, first: int, last: int, current: Optional[int], row: int):
        options = [discord.SelectOption(label=str(d), value=str(d), default=current == d) for d in range(first, last + 1)]
        super().__init__(placeholder=f"Day {first}-{last}", options=options, row=row)

    async def callback(self, interaction: discord.Interaction):
        self.view.day = int(self.values[0])
        await self.view.refresh(interaction)


class TimezoneSelect(discord.ui.Select):
    def __init__(self, current: Optional[str], row: int):
        options = [discord.SelectOption(label="Server default", value="default", default=not current)]
        options += [discord.SelectOption(label=label, value=zone, default=current == zone) for label, zone in TZ_CHOICES]
        super().__init__(placeholder="Your timezone (the card posts at your midnight)", options=options[:25], row=row)

    async def callback(self, interaction: discord.Interaction):
        value = self.values[0]
        self.view.tz = None if value == "default" else value
        await self.view.refresh(interaction)


class BirthdayView(discord.ui.View):
    """Dropdowns for month/day/timezone plus Year, Hide age, Save and Remove buttons."""

    def __init__(self, cog: "Birthdays", editor: discord.abc.User, target: discord.Member, current: dict, server_tz: str):
        super().__init__(timeout=600)
        self.cog, self.editor, self.target, self.server_tz = cog, editor, target, server_tz
        self.month, self.day = current.get("month"), current.get("day")
        self.year, self.tz = current.get("year"), current.get("tz")
        self.hide_age = current.get("hide_age", False)
        self.add_item(MonthSelect(self.month))
        self.add_item(DaySelect(1, 16, self.day, row=1))
        self.add_item(DaySelect(17, 31, self.day, row=2))
        self.add_item(TimezoneSelect(self.tz, row=3))
        self.age_button.label = "Show my age" if self.hide_age else "Hide my age"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.editor.id:
            await interaction.response.send_message("This menu isn't yours. Use `/birthday set` to open your own.", ephemeral=True)
            return False
        return True

    def summary(self) -> str:
        who = "your" if self.editor.id == self.target.id else f"**{self.target.display_name}**'s"
        lines = [
            f"🎂 Setting {who} birthday",
            f"**Date:** {fmt_date(self.month, self.day)}",
            f"**Year:** {self.year or 'not set (no age on the card)'}",
            f"**Age on the card:** {'hidden' if self.hide_age else 'shown' if self.year else 'n/a'}",
            f"**Timezone:** {self.tz or f'server default ({self.server_tz})'}",
            "",
            "Pick the month and the day, then press **Save**.",
        ]
        return "\n".join(lines)

    async def refresh(self, interaction: discord.Interaction):
        await interaction.response.edit_message(content=self.summary(), view=self)

    @discord.ui.button(label="Birth year", style=discord.ButtonStyle.secondary, row=4)
    async def year_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(YearModal(self))

    @discord.ui.button(label="Hide my age", style=discord.ButtonStyle.secondary, row=4)
    async def age_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.hide_age = not self.hide_age
        button.label = "Show my age" if self.hide_age else "Hide my age"
        await self.refresh(interaction)

    @discord.ui.button(label="Save", style=discord.ButtonStyle.success, row=4)
    async def save_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not self.month or not self.day:
            await interaction.response.send_message("Pick a month and a day first.", ephemeral=True)
            return
        if not valid_day(self.month, self.day):
            await interaction.response.send_message(f"{MONTHS[self.month - 1]} doesn't have {self.day} days.", ephemeral=True)
            return
        await self.cog.save_birthday(self.target, self.month, self.day, self.year, self.tz, self.hide_age)
        self.stop()
        await interaction.response.edit_message(content=f"✅ Saved: {fmt_date(self.month, self.day)}. The card goes up in the birthday channel at midnight.", view=None)

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger, row=4)
    async def remove_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog.config.member(self.target).clear()
        self.cog.wake()
        self.stop()
        await interaction.response.edit_message(content="🗑️ Birthday removed.", view=None)


class Birthdays(commands.Cog):
    """Birthday cards in the birthday channel, set with buttons and dropdowns."""

    def __init__(self, bot: Red):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=0xEF1BDA7, force_registration=True)
        self.config.register_guild(channel=None, role=None, tz=DEFAULT_TZ, monthly=True, last_monthly="")
        self.config.register_member(month=None, day=None, year=None, tz=None, hide_age=False, last_year=0, role_date=None)
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    async def cog_load(self):
        self._task = asyncio.create_task(self._scheduler())

    async def cog_unload(self):
        if self._task:
            self._task.cancel()

    async def red_delete_data_for_user(self, *, requester, user_id: int):
        for guild_id in (await self.config.all_members()).keys():
            await self.config.member_from_ids(guild_id, user_id).clear()

    def wake(self):
        self._wake.set()

    async def save_birthday(self, member: discord.Member, month: int, day: int, year: Optional[int], tz: Optional[str], hide_age: bool):
        async with self.config.member(member).all() as d:
            changed = (d["month"], d["day"]) != (month, day)
            d.update(month=month, day=day, year=year, tz=tz, hide_age=hide_age)
            if changed:
                d["last_year"] = 0
        self.wake()

    # ---------- scheduler ----------
    async def _scheduler(self):
        await self.bot.wait_until_red_ready()
        while True:
            try:
                delay = await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Birthday check failed; retrying in 5 minutes")
                delay = 300
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=max(1.0, delay))
            except asyncio.TimeoutError:
                pass

    async def _tick(self) -> float:
        """Announce anything due, then return seconds until the next midnight that matters (capped at 6 h)."""
        now = discord.utils.utcnow()
        next_due = now + dt.timedelta(seconds=MAX_SLEEP)
        for guild in self.bot.guilds:
            if await self.bot.cog_disabled_in_guild(self, guild):
                continue
            g = await self.config.guild(guild).all()
            server_tz = ZoneInfo(g["tz"])
            for member_id, d in (await self.config.all_members(guild)).items():
                if not d.get("month"):
                    continue
                member = guild.get_member(member_id)
                if member is None:
                    continue
                tz = ZoneInfo(d["tz"]) if d.get("tz") else server_tz
                local_now = now.astimezone(tz)
                today = birthday_this_year(d["month"], d["day"], local_now.year)
                if d.get("role_date") and d["role_date"] != local_now.date().isoformat():
                    await self._remove_role(guild, member, g)
                if today == local_now.date() and d.get("last_year") != local_now.year and g["channel"]:
                    await self._announce(guild, member, d, local_now, g)
                    d["role_date"] = local_now.date().isoformat() if g["role"] else None
                next_due = min(next_due, next_birthday_midnight(d["month"], d["day"], tz, local_now))
                if d.get("role_date"):  # take the role back right at the member's next midnight
                    tomorrow = (local_now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    next_due = min(next_due, tomorrow)
            local_server = now.astimezone(server_tz)
            stamp = f"{local_server.year}-{local_server.month:02d}"
            if g["monthly"] and g["channel"] and local_server.day == 1 and g["last_monthly"] != stamp:
                await self._monthly_post(guild, g, local_server)
            first_next = (local_server.replace(day=1) + dt.timedelta(days=32)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            next_due = min(next_due, first_next)
        return (next_due - discord.utils.utcnow()).total_seconds() + 1

    async def _announce(self, guild: discord.Guild, member: discord.Member, d: dict, local_now: dt.datetime, g: dict):
        channel = guild.get_channel(g["channel"])
        if channel is None or not channel.permissions_for(guild.me).send_messages:
            log.warning("Birthday channel missing or not writable in %s", guild.name)
            return
        age = local_now.year - d["year"] if d.get("year") else None
        embed = discord.Embed(title=f"🎂 Happy Birthday, {member.display_name}!", color=CARD_COLOR)
        if age and not d.get("hide_age"):
            embed.description = f"{member.mention} is turning **{age}** today! 🎉\nDrop some love below."
        else:
            embed.description = f"It's {member.mention}'s birthday today! 🎉\nDrop some love below."
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text="Add yours with /birthday set")
        msg = await channel.send(content=member.mention, embed=embed, allowed_mentions=discord.AllowedMentions(users=[member], roles=False, everyone=False))
        for emoji in ("🎉", "🎂"):
            try:
                await msg.add_reaction(emoji)
            except discord.HTTPException:
                pass
        await self.config.member(member).last_year.set(local_now.year)
        role = guild.get_role(g["role"]) if g["role"] else None
        if role and guild.me.guild_permissions.manage_roles and role < guild.me.top_role:
            try:
                await member.add_roles(role, reason="Birthday")
                await self.config.member(member).role_date.set(local_now.date().isoformat())
            except discord.HTTPException:
                log.warning("Could not give the birthday role in %s", guild.name)

    async def _remove_role(self, guild: discord.Guild, member: discord.Member, g: dict):
        role = guild.get_role(g["role"]) if g["role"] else None
        if role and role in member.roles:
            try:
                await member.remove_roles(role, reason="Birthday over")
            except discord.HTTPException:
                return
        await self.config.member(member).role_date.set(None)

    async def _monthly_post(self, guild: discord.Guild, g: dict, local_server: dt.datetime):
        channel = guild.get_channel(g["channel"])
        await self.config.guild(guild).last_monthly.set(f"{local_server.year}-{local_server.month:02d}")
        if channel is None:
            return
        rows = []
        for member_id, d in (await self.config.all_members(guild)).items():
            member = guild.get_member(member_id)
            if member and d.get("month") == local_server.month:
                when = birthday_this_year(d["month"], d["day"], local_server.year)
                rows.append((when.day, self._line(member, d, when)))
        if not rows:
            return
        embed = discord.Embed(title=f"🎉 {MONTHS[local_server.month - 1]} birthdays", color=CARD_COLOR,
                              description="\n".join(line for _, line in sorted(rows)))
        embed.set_footer(text="Not on the list? /birthday set")
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @staticmethod
    def _line(member: discord.Member, d: dict, when: dt.date) -> str:
        line = f"**{MONTHS[when.month - 1][:3]} {when.day}** — {member.mention}"
        if d.get("year") and not d.get("hide_age"):
            line += f" (turns {when.year - d['year']})"
        return line

    # ---------- helpers for commands ----------
    async def _open_view(self, ctx: commands.Context, target: discord.Member):
        current = await self.config.member(target).all()
        server_tz = await self.config.guild(ctx.guild).tz()
        view = BirthdayView(self, ctx.author, target, current, server_tz)
        await ctx.send(view.summary(), view=view, ephemeral=True)

    async def _sorted_upcoming(self, guild: discord.Guild, days: Optional[int] = None):
        server_tz = ZoneInfo(await self.config.guild(guild).tz())
        today = discord.utils.utcnow().astimezone(server_tz).date()
        rows = []
        for member_id, d in (await self.config.all_members(guild)).items():
            member = guild.get_member(member_id)
            if not member or not d.get("month"):
                continue
            when = birthday_this_year(d["month"], d["day"], today.year)
            if when < today:
                when = birthday_this_year(d["month"], d["day"], today.year + 1)
            if days is not None and (when - today).days > days:
                continue
            rows.append((when, self._line(member, d, when)))
        return [line for _, line in sorted(rows, key=lambda r: r[0])]

    async def _send_list(self, ctx: commands.Context, title: str, lines: list):
        if not lines:
            await ctx.send("No birthdays to show yet. Add yours with `/birthday set`.")
            return
        pages = []
        for i in range(0, len(lines), 15):
            e = discord.Embed(title=title, color=CARD_COLOR, description="\n".join(lines[i:i + 15]))
            e.set_footer(text=f"Page {i // 15 + 1}/{(len(lines) - 1) // 15 + 1} · Add yours with /birthday set")
            pages.append(e)
        if len(pages) == 1:
            await ctx.send(embed=pages[0], allowed_mentions=discord.AllowedMentions.none())
        else:
            await menu(ctx, pages)

    # ---------- member commands ----------
    @commands.hybrid_group(name="birthday", aliases=["bday"])
    @commands.guild_only()
    async def birthday(self, ctx: commands.Context):
        """Set and see birthdays."""

    @birthday.command(name="set")
    @app_commands.describe(date="Optional: type it instead, e.g. 12/17/1993 or Dec 17")
    async def bday_set(self, ctx: commands.Context, *, date: Optional[str] = None):
        """Set your birthday (opens dropdowns, or type the date)."""
        if not date:
            await self._open_view(ctx, ctx.author)
            return
        parsed = parse_date(date)
        if not parsed:
            await ctx.send("I couldn't read that date. Try `12/17/1993`, `Dec 17` or just `/birthday set` for the menu.", ephemeral=True)
            return
        cur = await self.config.member(ctx.author).all()
        await self.save_birthday(ctx.author, parsed[0], parsed[1], parsed[2] or cur["year"], cur["tz"], cur["hide_age"])
        await ctx.send(f"✅ Saved: {fmt_date(*parsed)}.", ephemeral=True)

    @birthday.command(name="show")
    @app_commands.describe(member="Whose birthday (default: yours)")
    async def bday_show(self, ctx: commands.Context, member: Optional[discord.Member] = None):
        """Show a birthday."""
        member = member or ctx.author
        d = await self.config.member(member).all()
        if not d["month"]:
            await ctx.send(f"{member.display_name} hasn't set a birthday.", ephemeral=True)
            return
        year = d["year"] if (d["year"] and (not d["hide_age"] or member == ctx.author)) else None
        await ctx.send(f"🎂 {member.display_name}: {fmt_date(d['month'], d['day'], year)}", ephemeral=True)

    @birthday.command(name="upcoming")
    @app_commands.describe(days="How many days ahead (default 30)")
    async def bday_upcoming(self, ctx: commands.Context, days: int = 30):
        """Birthdays coming up soon."""
        days = max(1, min(days, 366))
        await self._send_list(ctx, f"🎈 Birthdays in the next {days} days", await self._sorted_upcoming(ctx.guild, days))

    @birthday.command(name="list")
    async def bday_list(self, ctx: commands.Context):
        """Every birthday, starting from today."""
        await self._send_list(ctx, "🎂 Birthdays", await self._sorted_upcoming(ctx.guild))

    @birthday.command(name="hideage")
    @app_commands.describe(hide="True hides your age on the card, False shows it")
    async def bday_hideage(self, ctx: commands.Context, hide: Optional[bool] = None):
        """Hide or show your age on the birthday card."""
        cur = await self.config.member(ctx.author).hide_age()
        new = (not cur) if hide is None else hide
        await self.config.member(ctx.author).hide_age.set(new)
        await ctx.send("Your age is now **hidden** on the card." if new else "Your age is now **shown** on the card.", ephemeral=True)

    @birthday.command(name="timezone")
    @app_commands.describe(timezone="e.g. EST, PST, America/Chicago, Europe/London (empty = server default)")
    async def bday_timezone(self, ctx: commands.Context, *, timezone: Optional[str] = None):
        """Set your timezone so the card posts at your midnight."""
        if not timezone:
            await self.config.member(ctx.author).tz.set(None)
            self.wake()
            await ctx.send(f"Using the server timezone ({await self.config.guild(ctx.guild).tz()}).", ephemeral=True)
            return
        zone = resolve_tz(timezone)
        if not zone:
            await ctx.send("Unknown timezone. Try EST, PST, America/Chicago or Europe/London.", ephemeral=True)
            return
        await self.config.member(ctx.author).tz.set(zone)
        self.wake()
        await ctx.send(f"Timezone set to **{zone}**.", ephemeral=True)

    @birthday.command(name="remove")
    async def bday_remove(self, ctx: commands.Context):
        """Remove your birthday."""
        await self.config.member(ctx.author).clear()
        self.wake()
        await ctx.send("🗑️ Your birthday was removed.", ephemeral=True)

    # ---------- admin commands ----------
    @commands.hybrid_group(name="bdayset")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def bdayset(self, ctx: commands.Context):
        """Birthday settings (admins)."""

    @bdayset.command(name="for")
    @app_commands.describe(member="Who", date="Optional: e.g. 12/17/1993 or Dec 17 (empty opens the menu)")
    async def bdayset_for(self, ctx: commands.Context, member: discord.Member, *, date: Optional[str] = None):
        """Set someone's birthday for them."""
        if not date:
            await self._open_view(ctx, member)
            return
        parsed = parse_date(date)
        if not parsed:
            await ctx.send("I couldn't read that date. Try `12/17/1993` or `Dec 17`.", ephemeral=True)
            return
        cur = await self.config.member(member).all()
        await self.save_birthday(member, parsed[0], parsed[1], parsed[2] or cur["year"], cur["tz"], cur["hide_age"])
        await ctx.send(f"✅ {member.display_name}: {fmt_date(*parsed)}.", ephemeral=True)

    @bdayset.command(name="remove")
    @app_commands.describe(member="Whose birthday to remove")
    async def bdayset_remove(self, ctx: commands.Context, member: discord.Member):
        """Remove someone's birthday."""
        await self.config.member(member).clear()
        self.wake()
        await ctx.send(f"🗑️ Removed {member.display_name}'s birthday.", ephemeral=True)

    @bdayset.command(name="channel")
    @app_commands.describe(channel="Where birthday cards and the monthly list go")
    async def bdayset_channel(self, ctx: commands.Context, channel: discord.TextChannel):
        """Set the channel for birthday cards."""
        await self.config.guild(ctx.guild).channel.set(channel.id)
        self.wake()
        await ctx.send(f"Birthday cards will go to {channel.mention}.")

    @bdayset.command(name="role")
    @app_commands.describe(role="Role given for the day (leave empty to turn it off)")
    async def bdayset_role(self, ctx: commands.Context, role: Optional[discord.Role] = None):
        """Set or clear the birthday role."""
        await self.config.guild(ctx.guild).role.set(role.id if role else None)
        await ctx.send(f"Birthday role: {role.mention if role else 'off'}.", allowed_mentions=discord.AllowedMentions.none())

    @bdayset.command(name="timezone")
    @app_commands.describe(timezone="Server default timezone, e.g. America/New_York")
    async def bdayset_timezone(self, ctx: commands.Context, *, timezone: str):
        """Set the server's default timezone."""
        zone = resolve_tz(timezone)
        if not zone:
            await ctx.send("Unknown timezone.")
            return
        await self.config.guild(ctx.guild).tz.set(zone)
        self.wake()
        await ctx.send(f"Server timezone: **{zone}**.")

    @bdayset.command(name="monthly")
    @app_commands.describe(enabled="Post the month's birthdays on the 1st")
    async def bdayset_monthly(self, ctx: commands.Context, enabled: bool):
        """Turn the monthly birthday post on or off."""
        await self.config.guild(ctx.guild).monthly.set(enabled)
        await ctx.send(f"Monthly post: {'on' if enabled else 'off'}.")

    @bdayset.command(name="test")
    async def bdayset_test(self, ctx: commands.Context):
        """Post a sample birthday card here."""
        d = {"year": discord.utils.utcnow().year - 30, "hide_age": False}
        g = await self.config.guild(ctx.guild).all()
        g = dict(g, channel=ctx.channel.id, role=None)
        local_now = discord.utils.utcnow()
        # sample only: don't record it as this year's announcement
        age = local_now.year - d["year"]
        embed = discord.Embed(title=f"🎂 Happy Birthday, {ctx.author.display_name}!", color=CARD_COLOR,
                              description=f"{ctx.author.mention} is turning **{age}** today! 🎉\nDrop some love below.")
        embed.set_thumbnail(url=ctx.author.display_avatar.url)
        embed.set_footer(text="Sample card · Add yours with /birthday set")
        await ctx.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @bdayset.command(name="settings")
    async def bdayset_settings(self, ctx: commands.Context):
        """Show the birthday settings."""
        g = await self.config.guild(ctx.guild).all()
        count = sum(1 for d in (await self.config.all_members(ctx.guild)).values() if d.get("month"))
        ch = ctx.guild.get_channel(g["channel"]) if g["channel"] else None
        role = ctx.guild.get_role(g["role"]) if g["role"] else None
        await ctx.send(
            f"**Channel:** {ch.mention if ch else 'not set (no cards will post)'}\n"
            f"**Role:** {role.mention if role else 'off'}\n**Server timezone:** {g['tz']}\n"
            f"**Monthly post:** {'on' if g['monthly'] else 'off'}\n**Birthdays saved:** {count}",
            allowed_mentions=discord.AllowedMentions.none(),
        )
