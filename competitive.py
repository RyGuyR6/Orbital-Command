"""Private competitive team schedules, attendance, match results and reminders."""
import asyncio
import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks

log = logging.getLogger("orbital-command.competitive")
CENTRAL = ZoneInfo("America/Chicago")
TEAM = Literal["R6", "CS2"]
ATTENDANCE = Literal["going", "maybe", "unavailable"]
POSITION = Literal["player", "captain", "coach", "substitute"]
POSITIONS = ("captain", "coach", "player", "substitute")


def db_path():
    return Path(os.getenv("OEC_TEAM_DB") or str(Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data") / "competitive.sqlite3"))


def connect():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, team TEXT NOT NULL,
            kind TEXT NOT NULL, opponent TEXT NOT NULL, starts INTEGER NOT NULL,
            creator INTEGER NOT NULL, created INTEGER NOT NULL, notes TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'scheduled', message_id INTEGER, channel_id INTEGER,
            reminded INTEGER NOT NULL DEFAULT 0, cancel_reason TEXT);
        CREATE TABLE IF NOT EXISTS attendance (
            event_id INTEGER NOT NULL REFERENCES events(id), member INTEGER NOT NULL,
            status TEXT NOT NULL, updated INTEGER NOT NULL, PRIMARY KEY(event_id, member));
        CREATE TABLE IF NOT EXISTS results (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, team TEXT NOT NULL,
            opponent TEXT NOT NULL, our_score INTEGER NOT NULL, their_score INTEGER NOT NULL,
            map_name TEXT NOT NULL, creator INTEGER NOT NULL, created INTEGER NOT NULL,
            event_id INTEGER UNIQUE REFERENCES events(id));
        CREATE TABLE IF NOT EXISTS roster_positions (
            guild INTEGER NOT NULL, team TEXT NOT NULL, member INTEGER NOT NULL,
            position TEXT NOT NULL CHECK(position IN ('captain','coach','player','substitute')),
            actor INTEGER NOT NULL, updated INTEGER NOT NULL, PRIMARY KEY(guild,team,member));
        CREATE TABLE IF NOT EXISTS roster_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, team TEXT NOT NULL,
            member INTEGER NOT NULL, actor INTEGER NOT NULL, action TEXT NOT NULL, created INTEGER NOT NULL);
        CREATE INDEX IF NOT EXISTS roster_audit_team ON roster_audit(guild,team,id);
        CREATE INDEX IF NOT EXISTS events_schedule ON events(guild,team,status,starts);
        CREATE INDEX IF NOT EXISTS results_team ON results(guild,team,id);
    """)
    return conn


def read(sql, params=()):
    with closing(connect()) as conn:
        return conn.execute(sql, params).fetchall()


def write(sql, params=()):
    with closing(connect()) as conn, conn:
        cursor = conn.execute(sql, params)
        return cursor.lastrowid, cursor.rowcount


def roster_position(guild,team,member):
    rows=read("SELECT position FROM roster_positions WHERE guild=? AND team=? AND member=?",(guild,team,member))
    return rows[0]["position"] if rows else None


def set_roster_position(guild,team,member,position,actor,now,action="set"):
    if team not in ("R6","CS2") or position not in POSITIONS:
        raise ValueError("Invalid roster team or position.")
    with closing(connect()) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO roster_positions VALUES(?,?,?,?,?,?)",(guild,team,member,position,actor,now))
        conn.execute("INSERT INTO roster_audit(guild,team,member,actor,action,created) VALUES(?,?,?,?,?,?)",
                     (guild,team,member,actor,f"{action}: {position}",now))


def clear_roster_position(guild,team,member,actor,now,action="removed",always=False):
    with closing(connect()) as conn, conn:
        changed=conn.execute("DELETE FROM roster_positions WHERE guild=? AND team=? AND member=?",(guild,team,member)).rowcount
        if changed or always:
            conn.execute("INSERT INTO roster_audit(guild,team,member,actor,action,created) VALUES(?,?,?,?,?,?)",
                         (guild,team,member,actor,action,now))


def parse_start(value):
    """Accept Central local date/time or ISO date/time with an explicit UTC offset."""
    raw = value.strip()
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if "T" not in raw and " " not in raw:
        raise ValueError("Include both date and time.")
    if dt.tzinfo is None:
        first = dt.replace(tzinfo=CENTRAL, fold=0)
        second = dt.replace(tzinfo=CENTRAL, fold=1)
        if first.utcoffset() != second.utcoffset():
            raise ValueError("This Central time is ambiguous or falls in a DST transition. Supply an explicit UTC offset.")
        dt = first
    return int(dt.timestamp())


def event_by_id(guild, event_id):
    if not 1 <= event_id <= 2**63 - 1:
        return None
    rows = read("SELECT * FROM events WHERE guild=? AND id=?", (guild, event_id))
    return rows[0] if rows else None


def add_event(guild, team, kind, opponent, starts, creator, notes, now):
    event_id, _ = write("""INSERT INTO events(guild,team,kind,opponent,starts,creator,created,notes,reminded)
        VALUES(?,?,?,?,?,?,?,?,?)""", (guild, team, kind, opponent, starts, creator, now, notes, int(starts-now < 3600)))
    return event_id


def save_rsvp(guild, event_id, member, status, now):
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        event = conn.execute("SELECT status,starts FROM events WHERE guild=? AND id=?", (guild,event_id)).fetchone()
        if not event or event["status"] != "scheduled" or event["starts"] <= now:
            return False
        conn.execute("INSERT OR REPLACE INTO attendance VALUES(?,?,?,?)", (event_id,member,status,now))
        return True


def attendance_rows(event_id):
    return read("SELECT member,status FROM attendance WHERE event_id=? ORDER BY status,member", (event_id,))


def attendance_groups(roster_ids,rows):
    groups={"going":[],"maybe":[],"unavailable":[],"awaiting":[]}
    responses={r["member"]:r["status"] for r in rows if r["status"] in ("going","maybe","unavailable")}
    for member_id in sorted(set(roster_ids)):
        groups[responses.get(member_id,"awaiting")].append(member_id)
    return groups


def cancel_event(guild, event_id, reason):
    _, changed = write("UPDATE events SET status='cancelled',cancel_reason=? WHERE guild=? AND id=? AND status='scheduled'", (reason,guild,event_id))
    return changed == 1


def save_result(guild, team, opponent, ours, theirs, map_name, creator, now, event_id=None):
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        if event_id is not None:
            event = conn.execute("SELECT * FROM events WHERE guild=? AND id=?", (guild,event_id)).fetchone()
            if not event or event["team"] != team or event["status"] != "scheduled" or event["starts"] > now:
                raise ValueError("Linked event must belong to this team, be started and not be closed.")
            if event["opponent"].casefold() != opponent.casefold():
                raise ValueError("Opponent must match the linked event.")
        cursor = conn.execute("""INSERT INTO results(guild,team,opponent,our_score,their_score,map_name,creator,created,event_id)
            VALUES (?,?,?,?,?,?,?,?,?)""", (guild,team,opponent,ours,theirs,map_name,creator,now,event_id))
        if event_id is not None:
            conn.execute("UPDATE events SET status='completed' WHERE id=?", (event_id,))
        return cursor.lastrowid


def register_competitive(bot, guild_id, team_categories, category_key, channel_key):
    mentions = discord.AllowedMentions.none()
    colors = {"R6": 0xE84B55, "CS2": 0x4389EA}
    view_registered = False
    publish_lock = asyncio.Lock()
    roster_lock = asyncio.Lock()
    attendance_fingerprints = {}

    def unique_role(guild, name):
        found = [role for role in guild.roles if role.name == name and not role.managed]
        # A managed role with the same name is also ambiguous.
        return found[0] if len(found) == 1 and sum(role.name == name for role in guild.roles) == 1 else None

    def in_guild(interaction):
        return interaction.guild_id == guild_id and isinstance(interaction.user, discord.Member) and not interaction.user.bot

    def on_roster(member, team):
        role = unique_role(member.guild, f"{team} Team")
        return role is not None and role in member.roles and not member.bot

    def can_view(member, team):
        return member.guild_permissions.administrator or on_roster(member, team)

    def effective_position(member,team):
        position=roster_position(guild_id,team,member.id)
        captain=unique_role(member.guild,"Team Captain")
        return position or ("captain" if captain is not None and captain in member.roles else "player")

    def can_manage(member, team):
        return member.guild_permissions.administrator or (on_roster(member,team) and effective_position(member,team)=="captain")

    async def deny(interaction, message):
        await interaction.response.send_message(message, ephemeral=True, allowed_mentions=mentions)
        return False

    async def access(interaction, team, manage=False):
        if not in_guild(interaction):
            return await deny(interaction, "This command is available only in OEC.")
        if not unique_role(interaction.guild, f"{team} Team"):
            return await deny(interaction, f"Expected one unambiguous {team} Team role. Ask an administrator to check roles.")
        allowed = can_manage(interaction.user, team) if manage else can_view(interaction.user, team)
        if not allowed:
            return await deny(interaction, "Only roster members can view this team; only its captains and administrators can manage it.")
        return True

    def private_channel(guild, team, logical):
        role = unique_role(guild, f"{team} Team")
        categories = [cat for cat in guild.categories if category_key(cat.name) == team_categories[team]]
        if role is None or len(categories) != 1 or not guild.me:
            return None
        found = [ch for ch in categories[0].text_channels if channel_key(ch.name) == logical]
        if len(found) != 1:
            return None
        channel = found[0]
        permissions = channel.permissions_for(guild.me)
        if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
            return None
        if channel.permissions_for(guild.default_role).view_channel or not channel.permissions_for(role).view_channel:
            return None
        for other in guild.roles:
            if other == role or other.is_default() or other.permissions.administrator or other.is_bot_managed():
                continue
            if channel.permissions_for(other).view_channel:
                return None
        for member in guild.members:
            if not member.bot and not can_view(member, team) and channel.permissions_for(member).view_channel:
                return None
        for target, overwrite in channel.overwrites.items():
            if overwrite.view_channel is not True:
                continue
            if isinstance(target, discord.Member):
                if not target.bot and not can_view(target, team):
                    return None
            elif not isinstance(target, discord.Role):
                return None
        return channel

    def current_attendance(guild,event):
        role=unique_role(guild,f"{event['team']} Team")
        if role is None:
            return None
        roster_ids=[member.id for member in role.members if not member.bot]
        return attendance_groups(roster_ids,attendance_rows(event["id"]))

    def add_attendance_fields(embed,groups):
        if groups is None:
            embed.add_field(name="Attendance",value="Roster unavailable; ask an administrator to review team roles.",inline=False)
            return
        labels={"going":"🟢 Available","maybe":"🟡 Tentative","unavailable":"🔴 Unavailable","awaiting":"⚪ Awaiting response"}
        for status,members in groups.items():
            preview=", ".join(f"<@{member_id}>" for member_id in members[:30])
            if len(members)>30:
                preview+=f" + {len(members)-30} more"
            embed.add_field(name=f"{labels[status]} · {len(members)}",value=preview or "None",inline=False)

    def attendance_fingerprint(event,groups,now):
        return (event["message_id"],event["starts"]<=now,tuple((status,tuple(members)) for status,members in groups.items()))

    def event_embed(event, reminder=False,groups=None):
        embed = discord.Embed(title=f"{'⏰ Upcoming' if reminder else '🛰️ Scheduled'} {event['team']} {event['kind'].title()}",
            description=f"**OEC vs {discord.utils.escape_markdown(event['opponent'])}**", color=colors[event["team"]])
        embed.add_field(name="Start", value=f"<t:{event['starts']}:F>\n<t:{event['starts']}:R>", inline=False)
        if event["notes"]:
            embed.add_field(name="Details", value=event["notes"], inline=False)
        if reminder:
            embed.add_field(name="Attendance",value="Use the buttons on the original event announcement to RSVP.",inline=False)
        else:
            add_attendance_fields(embed,groups)
            if event["status"]=="scheduled":
                embed.add_field(name="RSVP",value="Attendance is closed; event has started." if event["starts"]<=int(time.time()) else "Select Going, Maybe or Unavailable below. You can change your response until the event starts.",inline=False)
        embed.set_footer(text=f"Orbital Esports • Event #{event['id']}"+(" • Current roster (cached)" if not reminder else ""))
        return embed

    async def refresh_event_attendance(guild,event_id):
        async with publish_lock:
            event=event_by_id(guild_id,event_id)
            if not event or event["status"]!="scheduled" or not event["message_id"] or not event["channel_id"]:
                return False
            channel=private_channel(guild,event["team"],"scrim-scheduling")
            if not channel or channel.id!=event["channel_id"]:
                return False
            groups=current_attendance(guild,event)
            if groups is None:
                return False
            fingerprint=attendance_fingerprint(event,groups,int(time.time()))
            if attendance_fingerprints.get(event_id)==fingerprint:
                return True
            try:
                message=await channel.fetch_message(event["message_id"])
                if not bot.user or message.author.id!=bot.user.id or message.channel.id!=channel.id:
                    return False
                # Revalidate after the REST fetch and rebuild from current RSVP data.
                event=event_by_id(guild_id,event_id)
                if not event or event["status"]!="scheduled" or event["message_id"]!=message.id or private_channel(guild,event["team"],"scrim-scheduling")!=channel:
                    return False
                groups=current_attendance(guild,event)
                if groups is None:
                    return False
                fingerprint=attendance_fingerprint(event,groups,int(time.time()))
                embed=event_embed(event,groups=groups)
                if not message.embeds or message.embeds[0].to_dict()!=embed.to_dict():
                    await message.edit(embed=embed,allowed_mentions=mentions)
                attendance_fingerprints[event_id]=fingerprint
                return True
            except discord.HTTPException as error:
                log.warning("Could not refresh attendance for event %s (Discord code %s)",event_id,error.code)
                return False

    async def handle_rsvp(interaction, event, status):
        if not in_guild(interaction) or not event or not on_roster(interaction.user, event["team"]):
            return await deny(interaction, "Only members of the scheduled team can RSVP.")
        await interaction.response.defer(ephemeral=True)
        if not save_rsvp(guild_id, event["id"], interaction.user.id, status, int(time.time())):
            return await interaction.followup.send("RSVPs are closed for this event.",ephemeral=True)
        try:
            updated=await refresh_event_attendance(interaction.guild,event["id"])
        except Exception:
            log.exception("RSVP saved but attendance refresh failed for event %s",event["id"])
            updated=False
        label={"going":"Available","maybe":"Tentative","unavailable":"Unavailable"}[status]
        await interaction.followup.send(f"Event #{event['id']} attendance updated to **{label}**."+
            ("" if updated else " Your response was saved; the event embed could not be refreshed yet."),ephemeral=True,allowed_mentions=mentions)

    class RSVPView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        async def submit(self, interaction, status):
            if not in_guild(interaction) or not interaction.message:
                return await deny(interaction, "This RSVP panel is only for OEC.")
            rows = read("SELECT * FROM events WHERE guild=? AND message_id=? AND channel_id=?",
                        (guild_id, interaction.message.id, interaction.channel_id))
            await handle_rsvp(interaction, rows[0] if len(rows) == 1 else None, status)

        @discord.ui.button(label="Going", style=discord.ButtonStyle.success, custom_id="oec:competitive:going")
        async def going(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self.submit(interaction, "going")

        @discord.ui.button(label="Maybe", style=discord.ButtonStyle.secondary, custom_id="oec:competitive:maybe")
        async def maybe(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self.submit(interaction, "maybe")

        @discord.ui.button(label="Unavailable", style=discord.ButtonStyle.danger, custom_id="oec:competitive:unavailable")
        async def unavailable(self, interaction: discord.Interaction, button: discord.ui.Button):
            await self.submit(interaction, "unavailable")

    async def publish_event(channel, event):
        async with publish_lock:
            current = event_by_id(guild_id,event["id"])
            if not current or current["message_id"] or current["status"] != "scheduled" or current["starts"] <= int(time.time()):
                return False
            if private_channel(channel.guild,current["team"],"scrim-scheduling") != channel:
                return False
            groups=current_attendance(channel.guild,current)
            if groups is None:
                return False
            message = await channel.send(embed=event_embed(current,groups=groups), view=RSVPView(), allowed_mentions=mentions)
            write("UPDATE events SET message_id=?,channel_id=? WHERE id=? AND guild=?", (message.id,channel.id,current["id"],guild_id))
            stored=event_by_id(guild_id,current["id"])
            if stored:
                attendance_fingerprints[current["id"]]=attendance_fingerprint(stored,groups,int(time.time()))
            return True

    def panel_team(interaction):
        if not in_guild(interaction):
            return None
        for team in team_categories:
            channel=private_channel(interaction.guild,team,"scrim-scheduling")
            if channel and channel.id==interaction.channel_id and can_view(interaction.user,team):
                return team
        return None

    class ScheduleModal(discord.ui.Modal):
        def __init__(self,team,kind):
            super().__init__(title=f"{team} | Schedule {kind.title()}",timeout=300)
            self.team=team
            self.kind=kind
            self.opponent=discord.ui.TextInput(label="Opponent",max_length=100,placeholder="Team name")
            self.start=discord.ui.TextInput(label="Start date & time (Central)",max_length=50,placeholder="YYYY-MM-DD HH:MM")
            self.notes=discord.ui.TextInput(label="Details / maps / server",style=discord.TextStyle.paragraph,max_length=500,required=False)
            self.add_item(self.opponent)
            self.add_item(self.start)
            self.add_item(self.notes)

        async def on_submit(self,interaction:discord.Interaction):
            if panel_team(interaction)!=self.team:
                return await deny(interaction,"This scheduling panel is no longer available to you.")
            await scrim_schedule.callback(interaction,self.team,str(self.opponent.value),str(self.start.value),self.kind,str(self.notes.value or ""))

        async def on_error(self,interaction:discord.Interaction,error:Exception):
            log.error("Scheduling form failed",exc_info=(type(error),error,error.__traceback__))
            if interaction.response.is_done():
                await interaction.followup.send("Scheduling failed. Check /scrim_list before retrying so you do not create a duplicate.",ephemeral=True)
            else:
                await interaction.response.send_message("Scheduling failed. Try /scrim_schedule or ask an administrator.",ephemeral=True)

    class SchedulePanel(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        async def open_form(self,interaction,kind):
            team=panel_team(interaction)
            if not team or not await access(interaction,team,manage=True):
                if not interaction.response.is_done():
                    await deny(interaction,"Only the team's captains and administrators can schedule events.")
                return
            await interaction.response.send_modal(ScheduleModal(team,kind))

        async def show(self,interaction,command):
            team=panel_team(interaction)
            if team is None:
                return await deny(interaction,"This private team panel is not available to you.")
            await command.callback(interaction,team)

        @discord.ui.button(label="Schedule Scrim",emoji="🎯",style=discord.ButtonStyle.primary,row=0,custom_id="oec:schedule:scrim")
        async def scrim(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_form(interaction,"scrim")

        @discord.ui.button(label="Schedule Match",emoji="🏆",style=discord.ButtonStyle.primary,row=0,custom_id="oec:schedule:match")
        async def match(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_form(interaction,"match")

        @discord.ui.button(label="Upcoming Events",emoji="📅",style=discord.ButtonStyle.secondary,row=1,custom_id="oec:schedule:upcoming")
        async def upcoming(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,scrim_list)

        @discord.ui.button(label="Team Roster",emoji="👥",style=discord.ButtonStyle.secondary,row=1,custom_id="oec:schedule:roster")
        async def roster(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,team_roster)

        @discord.ui.button(label="Results",emoji="📊",style=discord.ButtonStyle.secondary,row=1,custom_id="oec:schedule:results")
        async def results(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,match_history)

        async def on_error(self,interaction:discord.Interaction,error:Exception,item:discord.ui.Item):
            log.error("Scheduling panel failed",exc_info=(type(error),error,error.__traceback__))
            if interaction.response.is_done():
                await interaction.followup.send("Scheduling panel failed. Try the corresponding slash command.",ephemeral=True)
            else:
                await interaction.response.send_message("Scheduling panel failed. Try the corresponding slash command.",ephemeral=True)

    @bot.tree.command(name="post_schedule_help", description="Post the scheduling and attendance guide in the selected team's private channel")
    async def post_schedule_help(interaction: discord.Interaction, team: TEAM):
        if not await access(interaction,team,manage=True):
            return
        channel = private_channel(interaction.guild,team,"scrim-scheduling")
        if not channel:
            return await deny(interaction,"Team scheduling channel is missing, ambiguous, or not private.")
        await interaction.response.defer(ephemeral=True)
        embed = discord.Embed(
            title=f"🛰️ ORBITAL ESPORTS | {team} Scheduling",
            description="Coordinate scrims and competitive matches, confirm attendance, and keep your roster mission-ready.",
            color=colors[team],
        )
        embed.add_field(
            name="📅 Schedule a scrim or match",
            value="Team captains and administrators: select **Schedule Scrim** or **Schedule Match** below, then enter opponent, date/time and optional details. Slash command fallback: `/scrim_schedule`.\nExample start: `2027-01-15 19:00` (Central Time). Discord displays the event in each player's local time.",
            inline=False,
        )
        embed.add_field(
            name="🎮 Confirm availability",
            value="Use **Going**, **Maybe**, or **Unavailable** on the event's RSVP panel, or run `/scrim_rsvp` with the event ID. You can update your response until the event starts.",
            inline=False,
        )
        embed.add_field(
            name="📡 Team operations",
            value="Use **Upcoming Events**, **Team Roster**, or **Results** below. Use `/scrim_details` for event-specific attendance.",
            inline=False,
        )
        embed.add_field(
            name="🏆 Captain controls",
            value="**Upcoming Events** → select an event to view attendance or cancel it.\n**Results** → record a score or link a started event.\n`/scrim_publish` — retry a failed announcement.",
            inline=False,
        )
        embed.set_footer(text="Orbital Command • Team Operations • Reminders approximately one hour before eligible events")
        try:
            existing=None
            if channel.permissions_for(interaction.guild.me).read_message_history:
                try:
                    async for message in channel.history(limit=100):
                        if message.author.id==bot.user.id and any(item.title==embed.title for item in message.embeds):
                            existing=message
                            break
                except discord.HTTPException:
                    pass
            if existing:
                await existing.edit(embed=embed,view=SchedulePanel(),allowed_mentions=mentions)
            else:
                await channel.send(embed=embed,view=SchedulePanel(),allowed_mentions=mentions)
        except discord.HTTPException as error:
            return await interaction.followup.send(f"Could not publish the guide (Discord code {error.code}).",ephemeral=True)
        await interaction.followup.send(f"{team} scheduling panel ready in {channel.mention}.",ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="scrim_schedule", description="Schedule an R6 or CS2 scrim or official match")
    @app_commands.describe(start="Central time YYYY-MM-DD HH:MM, or ISO date/time with an explicit UTC offset")
    async def scrim_schedule(interaction: discord.Interaction, team: TEAM, opponent: str, start: str,
                             kind: Literal["scrim", "match"] = "scrim", notes: str = ""):
        if not await access(interaction, team, manage=True):
            return
        opponent, notes = opponent.strip(), notes.strip()
        if not 1 <= len(opponent) <= 100 or len(notes) > 500:
            return await deny(interaction, "Opponent must be 1–100 characters; notes can be up to 500 characters.")
        now = int(time.time())
        try:
            starts = parse_start(start)
        except (ValueError, OverflowError):
            return await deny(interaction, "Use Central time YYYY-MM-DD HH:MM (e.g. 2027-01-15 19:00), or ISO time with a UTC offset. Avoid ambiguous DST times.")
        if not now < starts <= now + 366*86400:
            return await deny(interaction, "Choose a future date within one year.")
        channel = private_channel(interaction.guild, team, "scrim-scheduling")
        if not channel:
            return await deny(interaction, "The team's scrim-scheduling channel is missing, ambiguous, or not private. Ask an administrator to review it.")
        await interaction.response.defer(ephemeral=True)
        event_id = add_event(guild_id,team,kind,opponent,starts,interaction.user.id,notes,now)
        event = event_by_id(guild_id,event_id)
        try:
            if not await publish_event(channel,event):
                return await interaction.followup.send(f"Event #{event_id} saved but announcement could not be verified. Check /scrim_list and /scrim_publish.", ephemeral=True)
        except discord.HTTPException as error:
            return await interaction.followup.send(f"Event #{event_id} saved, but posting failed (Discord code {error.code}). Use /scrim_publish to retry.", ephemeral=True)
        await interaction.followup.send(f"Event #{event_id} scheduled in {channel.mention} for <t:{starts}:F>.", ephemeral=True, allowed_mentions=mentions)

    @bot.tree.command(name="scrim_publish", description="Retry posting an event whose initial team-channel announcement failed")
    async def scrim_publish(interaction: discord.Interaction, event_id: int):
        if not in_guild(interaction):
            return await deny(interaction, "OEC only.")
        event = event_by_id(guild_id,event_id)
        if not event or not can_manage(interaction.user,event["team"]):
            return await deny(interaction, "Event not available to you.")
        if event["status"] != "scheduled" or event["starts"] <= int(time.time()) or event["message_id"]:
            return await deny(interaction, "Only unpublished future events can be retried.")
        channel = private_channel(interaction.guild,event["team"],"scrim-scheduling")
        if not channel:
            return await deny(interaction,"Team scheduling channel is unavailable or not private.")
        await interaction.response.defer(ephemeral=True)
        try:
            posted = await publish_event(channel,event)
        except discord.HTTPException:
            posted = False
        await interaction.followup.send(f"Event #{event_id} posted." if posted else "Event was already posted, closed, or the announcement failed. Check the schedule.",ephemeral=True)

    @bot.tree.command(name="scrim_rsvp", description="Set your attendance for a scheduled team event")
    async def scrim_rsvp(interaction: discord.Interaction, event_id: int, status: ATTENDANCE):
        if not in_guild(interaction):
            return await deny(interaction, "OEC only.")
        await handle_rsvp(interaction,event_by_id(guild_id,event_id),status)

    async def operations_access(interaction,team,owner,manage=False):
        if not in_guild(interaction) or interaction.user.id!=owner:
            return await deny(interaction,"This private team menu belongs to another member.")
        return await access(interaction,team,manage=manage)

    def selected_event(team,event_id):
        event=event_by_id(guild_id,event_id)
        return event if event and event["team"]==team and event["status"]=="scheduled" else None

    class CancelEventModal(discord.ui.Modal):
        def __init__(self,team,owner,event):
            super().__init__(title=f"{team} | Cancel event #{event['id']}",timeout=300)
            self.team,self.owner,self.event_id=team,owner,event["id"]
            self.submitted=False
            self.reason=discord.ui.TextInput(label="Reason for cancellation",style=discord.TextStyle.paragraph,max_length=500,
                placeholder="Submitting cancels this event and announces the reason.")
            self.add_item(self.reason)

        async def on_submit(self,interaction:discord.Interaction):
            if not await operations_access(interaction,self.team,self.owner,manage=True):
                return
            if self.submitted or not selected_event(self.team,self.event_id):
                return await deny(interaction,"This event is no longer available to cancel.")
            if not self.reason.value.strip():
                return await deny(interaction,"Provide a cancellation reason. No change made.")
            self.submitted=True
            await scrim_cancel.callback(interaction,self.event_id,self.reason.value)

    class ResultConfirm(discord.ui.View):
        def __init__(self,team,owner,opponent,ours,theirs,map_name,event_id):
            super().__init__(timeout=300)
            self.team,self.owner=team,owner
            self.opponent,self.ours,self.theirs,self.map_name,self.event_id=opponent,ours,theirs,map_name,event_id
            self.submitted=False

        async def interaction_check(self,interaction):
            if not await operations_access(interaction,self.team,self.owner,manage=True):
                return False
            if self.submitted:
                return await deny(interaction,"This result form has already been submitted or cancelled.")
            return True

        @discord.ui.button(label="Confirm Result",emoji="✅",style=discord.ButtonStyle.success)
        async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
            if self.submitted:
                return await deny(interaction,"This result has already been submitted.")
            if self.event_id is not None:
                event=selected_event(self.team,self.event_id)
                if not event or event["starts"]>int(time.time()) or event["opponent"]!=self.opponent:
                    return await deny(interaction,"The event is no longer eligible for a result. Reopen the event list.")
            self.submitted=True
            await match_result.callback(interaction,self.team,self.opponent,self.ours,self.theirs,self.map_name,self.event_id)

        @discord.ui.button(label="Discard",style=discord.ButtonStyle.secondary)
        async def discard(self,interaction:discord.Interaction,button:discord.ui.Button):
            self.submitted=True
            await interaction.response.edit_message(content="Result discarded. No record saved.",embed=None,view=None)
            self.stop()

    class ResultModal(discord.ui.Modal):
        def __init__(self,team,owner,event=None):
            super().__init__(title=f"{team} | Record match result",timeout=300)
            self.team,self.owner=team,owner
            self.event_id=event["id"] if event else None
            self.linked_opponent=event["opponent"] if event else None
            self.submitted=False
            self.opponent=discord.ui.TextInput(label="Opponent",max_length=100)
            self.ours=discord.ui.TextInput(label="OEC score",max_length=3,placeholder="0–999")
            self.theirs=discord.ui.TextInput(label="Opponent score",max_length=3,placeholder="0–999")
            self.map_name=discord.ui.TextInput(label="Map or series",max_length=100,default="Series")
            if not event:
                self.add_item(self.opponent)
            for item in (self.ours,self.theirs,self.map_name):
                self.add_item(item)

        async def on_submit(self,interaction:discord.Interaction):
            if not await operations_access(interaction,self.team,self.owner,manage=True):
                return
            if self.submitted:
                return await deny(interaction,"This form has already been submitted.")
            if self.event_id is not None:
                event=selected_event(self.team,self.event_id)
                if not event or event["starts"]>int(time.time()) or event["opponent"]!=self.linked_opponent:
                    return await deny(interaction,"The linked event is no longer eligible for a result.")
            opponent=(self.linked_opponent if self.event_id is not None else self.opponent.value).strip()
            map_name=self.map_name.value.strip()
            try:
                ours,theirs=int(self.ours.value.strip()),int(self.theirs.value.strip())
            except ValueError:
                return await deny(interaction,"Scores must be whole numbers from 0 to 999. Nothing saved.")
            if not (0<=ours<=999 and 0<=theirs<=999 and opponent and map_name):
                return await deny(interaction,"Enter valid scores, opponent and map or series. Nothing saved.")
            self.submitted=True
            embed=discord.Embed(title=f"{self.team} | Confirm result",
                description=f"OEC **{ours} – {theirs}** {discord.utils.escape_markdown(opponent)}",
                color=colors[self.team])
            embed.add_field(name="Map / series",value=map_name,inline=False)
            embed.add_field(name="Linked event",value=f"#{self.event_id} (will be completed)" if self.event_id else "None — standalone result",inline=False)
            embed.set_footer(text="Manual entry • Nothing saved until confirmed")
            await interaction.response.send_message(embed=embed,view=ResultConfirm(self.team,self.owner,opponent,ours,theirs,map_name,self.event_id),
                ephemeral=True,allowed_mentions=mentions)

    class EventActions(discord.ui.View):
        def __init__(self,team,owner,event):
            super().__init__(timeout=300)
            self.team,self.owner,self.event_id=team,owner,event["id"]
            self.record.disabled=event["starts"]>int(time.time())

        async def interaction_check(self,interaction):
            return await operations_access(interaction,self.team,self.owner,manage=True)

        @discord.ui.button(label="Cancel Event",emoji="❌",style=discord.ButtonStyle.danger)
        async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
            event=selected_event(self.team,self.event_id)
            if not event:
                return await deny(interaction,"Event is no longer open.")
            await interaction.response.send_modal(CancelEventModal(self.team,self.owner,event))

        @discord.ui.button(label="Record Result",emoji="🏆",style=discord.ButtonStyle.success)
        async def record(self,interaction:discord.Interaction,button:discord.ui.Button):
            event=selected_event(self.team,self.event_id)
            if not event or event["starts"]>int(time.time()):
                return await deny(interaction,"Only events that have started can receive a linked result.")
            await interaction.response.send_modal(ResultModal(self.team,self.owner,event))

    class EventPicker(discord.ui.View):
        def __init__(self,team,owner,rows,results_only=False):
            super().__init__(timeout=300)
            self.team,self.owner,self.results_only=team,owner,results_only
            self.event_ids={r["id"] for r in rows}
            options=[discord.SelectOption(label=f"#{r['id']} · {r['opponent']}"[:100],
                description=f"{r['kind'].title()} · {datetime.fromtimestamp(r['starts'],CENTRAL):%b %d %Y %H:%M} CT"[:100],
                value=str(r["id"])) for r in rows[:25]]
            self.picker=discord.ui.Select(placeholder="Choose an event",min_values=1,max_values=1,options=options)
            self.picker.callback=self.choose
            self.add_item(self.picker)

        async def interaction_check(self,interaction):
            return await operations_access(interaction,self.team,self.owner,manage=self.results_only)

        async def choose(self,interaction):
            event_id=int(self.picker.values[0])
            if event_id not in self.event_ids:
                return await deny(interaction,"Invalid event selection.")
            event=selected_event(self.team,event_id)
            if not event:
                return await deny(interaction,"Event is no longer open. Refresh the schedule.")
            if self.results_only:
                if event["starts"]>int(time.time()):
                    return await deny(interaction,"The event has not started.")
                await interaction.response.send_modal(ResultModal(self.team,self.owner,event))
            else:
                await scrim_details.callback(interaction,event_id)

    class ResultActions(discord.ui.View):
        def __init__(self,team,owner):
            super().__init__(timeout=300)
            self.team,self.owner=team,owner

        async def interaction_check(self,interaction):
            return await operations_access(interaction,self.team,self.owner,manage=True)

        @discord.ui.button(label="Record Match Result",emoji="🏆",style=discord.ButtonStyle.success)
        async def record(self,interaction:discord.Interaction,button:discord.ui.Button):
            await interaction.response.send_modal(ResultModal(self.team,self.owner))

        @discord.ui.button(label="Link Scheduled Event",emoji="📅",style=discord.ButtonStyle.primary)
        async def link(self,interaction:discord.Interaction,button:discord.ui.Button):
            rows=read("SELECT * FROM events WHERE guild=? AND team=? AND status='scheduled' AND starts<=? ORDER BY starts DESC LIMIT 25",
                      (guild_id,self.team,int(time.time())))
            if not rows:
                return await deny(interaction,"No started, open events are available to link. You can record a standalone result.")
            await interaction.response.send_message("Choose a started event to complete with a result.",
                view=EventPicker(self.team,self.owner,rows,results_only=True),ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="scrim_list", description="View upcoming or recently started events for your team")
    async def scrim_list(interaction: discord.Interaction, team: TEAM):
        if not await access(interaction,team):
            return
        rows = read("SELECT * FROM events WHERE guild=? AND team=? AND status='scheduled' AND starts>=? ORDER BY starts LIMIT 20",
                    (guild_id,team,int(time.time())-86400))
        lines = [f"#{r['id']} · {r['kind'].title()} · {discord.utils.escape_markdown(r['opponent'])} · <t:{r['starts']}:f>" for r in rows]
        body = "\n".join(lines)
        if len(body)>3700:
            body = body[:3700]+"…"
        embed = discord.Embed(title=f"{team} schedule",description=body or "No upcoming or recently started events.",color=colors[team])
        if rows:
            await interaction.response.send_message(embed=embed,view=EventPicker(team,interaction.user.id,rows),ephemeral=True,allowed_mentions=mentions)
        else:
            await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="scrim_details", description="See event information and roster attendance")
    async def scrim_details(interaction: discord.Interaction, event_id: int):
        if not in_guild(interaction):
            return await deny(interaction,"OEC only.")
        event = event_by_id(guild_id,event_id)
        if not event or not can_view(interaction.user,event["team"]):
            return await deny(interaction,"Event not available to you.")
        groups=current_attendance(interaction.guild,event)
        embed=event_embed(event,groups=groups)
        embed.title=f"{event['team']} event #{event_id} — {event['status']}"
        if event["status"]=="scheduled" and can_manage(interaction.user,event["team"]):
            await interaction.response.send_message(embed=embed,view=EventActions(event["team"],interaction.user.id,event),ephemeral=True,allowed_mentions=mentions)
        else:
            await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="scrim_cancel", description="Cancel a scheduled scrim or match and retain its history")
    async def scrim_cancel(interaction: discord.Interaction, event_id: int, reason: str):
        if not in_guild(interaction):
            return await deny(interaction,"OEC only.")
        event = event_by_id(guild_id,event_id)
        if not event or not can_manage(interaction.user,event["team"]):
            return await deny(interaction,"Event not available to you.")
        reason = reason.strip()[:500]
        if not reason:
            return await deny(interaction,"Provide a cancellation reason.")
        await interaction.response.defer(ephemeral=True)
        async with publish_lock:
            if not cancel_event(guild_id,event_id,reason):
                return await interaction.followup.send("Only an open event can be cancelled.",ephemeral=True)
            event = event_by_id(guild_id,event_id)
        channel = private_channel(interaction.guild,event["team"],"scrim-scheduling")
        posted = False
        if channel:
            try:
                await channel.send(embed=discord.Embed(title=f"Cancelled · Event #{event_id}",description=f"{discord.utils.escape_markdown(event['opponent'])}\n{reason}",color=0xD84A4A),allowed_mentions=mentions)
                posted = True
                if event["channel_id"] == channel.id and event["message_id"]:
                    try:
                        message = await channel.fetch_message(event["message_id"])
                        await message.edit(view=None)
                    except discord.HTTPException:
                        pass
            except discord.HTTPException:
                pass
        await interaction.followup.send(f"Event #{event_id} cancelled. " + ("Team notified." if posted else "Team announcement unavailable; notify the roster manually."),ephemeral=True)

    async def roster_admin(interaction,team):
        if not in_guild(interaction) or not interaction.user.guild_permissions.administrator:
            return await deny(interaction,"Only OEC administrators may change roster membership or positions.")
        return await access(interaction,team,manage=True)

    def safe_team_role(guild,role):
        # Never grant a team role carrying moderation or management permissions.
        ordinary={"view_channel","read_messages","send_messages","read_message_history","add_reactions","embed_links",
                  "attach_files","external_emojis","external_stickers","use_application_commands","connect",
                  "speak","stream","use_voice_activation","use_soundboard","use_external_sounds",
                  "send_voice_messages","send_polls","create_public_threads","create_private_threads",
                  "send_messages_in_threads","use_embedded_activities"}
        if any(enabled and name not in ordinary for name,enabled in role.permissions):
            return False
        for channel in guild.channels:
            allow,_=channel.overwrites_for(role).pair()
            if any(enabled and name not in ordinary for name,enabled in allow):
                return False
        return bool(guild.me and guild.me.guild_permissions.manage_roles and role.is_assignable())

    @bot.tree.command(name="team_roster_add",description="Administrator: grant a team role and set a competitive roster position")
    @app_commands.default_permissions(administrator=True)
    async def team_roster_add(interaction:discord.Interaction,team:TEAM,member:discord.Member,position:POSITION="player"):
        if not await roster_admin(interaction,team):
            return
        if member.bot:
            return await deny(interaction,"Bots cannot join a roster.")
        await interaction.response.defer(ephemeral=True)
        async with roster_lock:
            guild=interaction.guild
            role=unique_role(guild,f"{team} Team")
            try:
                target=await guild.fetch_member(member.id)
            except discord.HTTPException:
                return await interaction.followup.send("Could not verify the member. No changes made.",ephemeral=True)
            if not role or not safe_team_role(guild,role):
                return await interaction.followup.send("Team role is privileged or not assignable. Review role permissions and hierarchy first.",ephemeral=True)
            if role in target.roles:
                return await interaction.followup.send("Already on this roster. Open Team Roster → Change Position.",ephemeral=True)
            try:
                await target.add_roles(role,reason=f"OEC {team} roster addition by {interaction.user.id}")
            except discord.HTTPException:
                return await interaction.followup.send("Discord refused the team role assignment. No roster position recorded.",ephemeral=True)
            set_roster_position(guild_id,team,target.id,position,interaction.user.id,int(time.time()),"added")
        await interaction.followup.send(f"Added <@{member.id}> to {team} as **{position.title()}**. No other Discord roles changed.",ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="team_roster_set",description="Administrator: change a current roster member's team-specific position")
    @app_commands.default_permissions(administrator=True)
    async def team_roster_set(interaction:discord.Interaction,team:TEAM,member:discord.Member,position:POSITION):
        if not await roster_admin(interaction,team):
            return
        await interaction.response.defer(ephemeral=True)
        async with roster_lock:
            try:
                target=await interaction.guild.fetch_member(member.id)
            except discord.HTTPException:
                return await interaction.followup.send("Could not verify the member. No changes made.",ephemeral=True)
            if not on_roster(target,team):
                return await interaction.followup.send("Member does not have this team role. Open Team Roster → Add Member first.",ephemeral=True)
            previous=effective_position(target,team)
            set_roster_position(guild_id,team,target.id,position,interaction.user.id,int(time.time()),f"changed from {previous}")
        await interaction.followup.send(f"<@{member.id}>: {team} **{previous.title()} → {position.title()}**. Captain authority applies only to this team in Orbital Command.",ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="team_roster_remove",description="Administrator: remove a member from a competitive team, retaining history")
    @app_commands.default_permissions(administrator=True)
    async def team_roster_remove(interaction:discord.Interaction,team:TEAM,member:discord.Member,reason:str):
        if not await roster_admin(interaction,team):
            return
        reason=reason.strip()[:300]
        if not reason:
            return await deny(interaction,"Provide a removal reason.")
        await interaction.response.defer(ephemeral=True)
        async with roster_lock:
            guild=interaction.guild
            role=unique_role(guild,f"{team} Team")
            try:
                target=await guild.fetch_member(member.id)
            except discord.HTTPException:
                return await interaction.followup.send("Could not verify the member. No changes made.",ephemeral=True)
            if not role or role not in target.roles or not role.is_assignable():
                return await interaction.followup.send("Member is not on the roster, or the team role is not assignable.",ephemeral=True)
            try:
                await target.remove_roles(role,reason=f"OEC roster removal by {interaction.user.id}: {reason}")
            except discord.HTTPException:
                return await interaction.followup.send("Discord refused the role removal. No changes recorded.",ephemeral=True)
            clear_roster_position(guild_id,team,target.id,interaction.user.id,int(time.time()),f"removed: {reason}",always=True)
        await interaction.followup.send(f"Removed <@{member.id}> from the {team} roster. Other roles and match history were retained.",ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="team_roster_history",description="Administrator: review the latest roster additions, position changes and removals")
    @app_commands.default_permissions(administrator=True)
    async def team_roster_history(interaction:discord.Interaction,team:TEAM):
        if not await roster_admin(interaction,team):
            return
        rows=read("SELECT * FROM roster_audit WHERE guild=? AND team=? ORDER BY id DESC LIMIT 15",(guild_id,team))
        lines=[f"<t:{r['created']}:d> · <@{r['member']}> · {discord.utils.escape_markdown(r['action'])} · by "+(f"<@{r['actor']}>" if r['actor'] else "Discord role change") for r in rows]
        await interaction.response.send_message(embed=discord.Embed(title=f"{team} roster audit",description="\n".join(lines)[:3900] or "No recorded changes.",color=colors[team]),ephemeral=True,allowed_mentions=mentions)

    @bot.listen("on_member_update")
    async def roster_role_changed(before,after):
        if after.guild.id!=guild_id:
            return
        for team in team_categories:
            role=unique_role(after.guild,f"{team} Team")
            if role and role in before.roles and role not in after.roles:
                async with roster_lock:
                    clear_roster_position(guild_id,team,after.id,0,int(time.time()),"team role removed")

    @bot.listen("on_member_remove")
    async def roster_member_left(member):
        if member.guild.id!=guild_id:
            return
        async with roster_lock:
            for team in team_categories:
                clear_roster_position(guild_id,team,member.id,0,int(time.time()),"member left server")

    async def roster_button_access(interaction,team,owner):
        if not in_guild(interaction) or interaction.user.id!=owner:
            return await deny(interaction,"This private roster menu belongs to another administrator.")
        return await roster_admin(interaction,team)

    class RemoveRosterModal(discord.ui.Modal):
        def __init__(self,menu,member):
            name=str(getattr(member,"display_name",member.name))
            super().__init__(title=f"{menu.team} | Remove {name}"[:45],timeout=300)
            self.menu=menu
            self.member=member
            self.reason=discord.ui.TextInput(label="Reason for removal",style=discord.TextStyle.paragraph,max_length=300,
                placeholder="This removes the selected team's Discord role.")
            self.add_item(self.reason)

        async def on_submit(self,interaction:discord.Interaction):
            if not await roster_button_access(interaction,self.menu.team,self.menu.owner):
                return
            if self.menu.committed:
                return await deny(interaction,"This roster action was already submitted. Open Team Roster to start another.")
            if not self.reason.value.strip():
                return await deny(interaction,"Provide a removal reason. No changes made.")
            self.menu.committed=True
            await team_roster_remove.callback(interaction,self.menu.team,self.member,self.reason.value)

    class RosterActionView(discord.ui.View):
        def __init__(self,team,owner,action,guild):
            super().__init__(timeout=300)
            self.team=team
            self.owner=owner
            self.action=action
            self.member=None
            self.position=None
            self.committed=False
            self.roster=[]
            self.page=0
            if action!="add":
                role=unique_role(guild,f"{team} Team")
                self.roster=sorted((m for m in role.members if not m.bot),key=lambda m:(m.display_name.casefold(),m.id)) if role else []
                self.remove_item(self.pick_member)
                self.member_select=discord.ui.Select(placeholder="Choose an existing roster member",row=0,min_values=1,max_values=1,
                    options=[discord.SelectOption(label="Loading roster",value="0")])
                self.member_select.callback=self.pick_existing
                self.add_item(self.member_select)
                self.load_roster_page()
                if len(self.roster)<=25:
                    self.remove_item(self.previous_page)
                    self.remove_item(self.next_page)
            else:
                self.remove_item(self.previous_page)
                self.remove_item(self.next_page)
            if action=="remove":
                self.remove_item(self.pick_position)
                self.confirm.label="Confirm removal"
                self.confirm.style=discord.ButtonStyle.danger
            else:
                self.confirm.label="Confirm addition" if action=="add" else "Confirm change"

        async def interaction_check(self,interaction):
            if not await roster_button_access(interaction,self.team,self.owner):
                return False
            if self.committed:
                return await deny(interaction,"This roster action was already submitted. Open Team Roster to start another.")
            return True

        def load_roster_page(self):
            members=self.roster[self.page*25:(self.page+1)*25]
            self.member_select.options=[discord.SelectOption(label=(m.display_name or m.name)[:100],value=str(m.id),
                description=f"Current: {effective_position(m,self.team).title()}",default=self.member is not None and m.id==self.member.id) for m in members]
            self.previous_page.disabled=self.page==0
            self.next_page.disabled=(self.page+1)*25>=len(self.roster)

        async def pick_existing(self,interaction):
            member_id=int(self.member_select.values[0])
            candidate=next((m for m in self.roster[self.page*25:(self.page+1)*25] if m.id==member_id),None)
            member=interaction.guild.get_member(member_id)
            if not candidate or not member or not on_roster(member,self.team):
                return await deny(interaction,"That member is no longer on this roster. Open Team Roster again.")
            self.member=member
            self.position=None
            if self.action!="remove":
                for option in self.pick_position.options:
                    option.default=False
            self.load_roster_page()
            await interaction.response.edit_message(content=self.summary(),view=self,allowed_mentions=mentions)

        @discord.ui.button(label="Previous",style=discord.ButtonStyle.secondary,disabled=True,row=3)
        async def previous_page(self,interaction:discord.Interaction,button:discord.ui.Button):
            if self.page>0:
                self.page-=1
                self.load_roster_page()
            await interaction.response.edit_message(content=self.summary(),view=self,allowed_mentions=mentions)

        @discord.ui.button(label="Next",style=discord.ButtonStyle.secondary,row=3)
        async def next_page(self,interaction:discord.Interaction,button:discord.ui.Button):
            if (self.page+1)*25<len(self.roster):
                self.page+=1
                self.load_roster_page()
            await interaction.response.edit_message(content=self.summary(),view=self,allowed_mentions=mentions)

        def summary(self):
            action={"add":"Add member","set":"Change position","remove":"Remove member"}[self.action]
            member=f"<@{self.member.id}>" if self.member else "Not selected"
            details=f"**{self.team} | {action}**\nMember: {member}"
            if self.action!="add":
                if self.member:
                    details+=f"\nCurrent position: **{effective_position(self.member,self.team).title()}**"
                if len(self.roster)>25:
                    details+=f"\nRoster page {self.page+1} of {(len(self.roster)+24)//25}"
            if self.action!="remove":
                details+=f"\n{'New position' if self.action=='set' else 'Position'}: {self.position.title() if self.position else 'Not selected'}"
            else:
                details+="\nOnly this team's Discord role is removed. Other roles and match history stay intact."
            if self.action=="add":
                details+="\nThe selected team's Discord role will be assigned."
            if self.position=="captain":
                details+="\nCaptain can manage this team's scheduling and results."
            self.confirm.disabled=self.member is None or (self.action!="remove" and self.position is None)
            return details

        @discord.ui.select(cls=discord.ui.UserSelect,placeholder="Select a server member",min_values=1,max_values=1,row=0)
        async def pick_member(self,interaction:discord.Interaction,select:discord.ui.UserSelect):
            chosen=select.values[0]
            if chosen.bot:
                return await deny(interaction,"Bots cannot be selected for competitive rosters.")
            self.member=chosen
            await interaction.response.edit_message(content=self.summary(),view=self,allowed_mentions=mentions)

        @discord.ui.select(placeholder="Select roster position",min_values=1,max_values=1,row=1,options=[
            discord.SelectOption(label="Player",value="player",emoji="🎮"),
            discord.SelectOption(label="Captain",value="captain",emoji="⭐"),
            discord.SelectOption(label="Coach",value="coach",emoji="🎧"),
            discord.SelectOption(label="Substitute",value="substitute",emoji="🔄")])
        async def pick_position(self,interaction:discord.Interaction,select:discord.ui.Select):
            self.position=select.values[0]
            for option in select.options:
                option.default=option.value==self.position
            await interaction.response.edit_message(content=self.summary(),view=self,allowed_mentions=mentions)

        @discord.ui.button(label="Confirm",style=discord.ButtonStyle.success,disabled=True,row=2)
        async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
            if not await roster_button_access(interaction,self.team,self.owner):
                return
            if self.committed or self.member is None or (self.action!="remove" and self.position not in POSITIONS):
                return await deny(interaction,"Choose a member and required position, or start a new roster action.")
            if self.action=="remove":
                return await interaction.response.send_modal(RemoveRosterModal(self,self.member))
            self.committed=True
            if self.action=="add":
                await team_roster_add.callback(interaction,self.team,self.member,self.position)
            else:
                await team_roster_set.callback(interaction,self.team,self.member,self.position)

        @discord.ui.button(label="Cancel",style=discord.ButtonStyle.secondary,row=2)
        async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
            self.committed=True
            await interaction.response.edit_message(content="Roster action cancelled. No changes made.",view=None)
            self.stop()

        async def on_error(self,interaction:discord.Interaction,error:Exception,item:discord.ui.Item):
            log.error("Roster action failed: team=%s action=%s",self.team,self.action,exc_info=(type(error),error,error.__traceback__))
            message="Roster action could not be completed. Open Team Roster and refresh before trying again."
            if interaction.response.is_done():
                await interaction.followup.send(message,ephemeral=True)
            else:
                await interaction.response.send_message(message,ephemeral=True)

    class RosterManagementView(discord.ui.View):
        def __init__(self,team,owner):
            super().__init__(timeout=600)
            self.team=team
            self.owner=owner

        async def interaction_check(self,interaction):
            return await roster_button_access(interaction,self.team,self.owner)

        async def open_action(self,interaction,action):
            if action!="add":
                role=unique_role(interaction.guild,f"{self.team} Team")
                if not role or not any(not m.bot for m in role.members):
                    return await deny(interaction,"No existing members found on this team roster.")
            menu=RosterActionView(self.team,self.owner,action,interaction.guild)
            await interaction.response.send_message(menu.summary(),view=menu,ephemeral=True,allowed_mentions=mentions)

        @discord.ui.button(label="Add Member",emoji="➕",style=discord.ButtonStyle.success,row=0)
        async def add_member(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_action(interaction,"add")

        @discord.ui.button(label="Change Position",emoji="⭐",style=discord.ButtonStyle.primary,row=0)
        async def change_position(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_action(interaction,"set")

        @discord.ui.button(label="Remove Member",emoji="➖",style=discord.ButtonStyle.danger,row=1)
        async def remove_member(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_action(interaction,"remove")

        @discord.ui.button(label="Roster History",emoji="📋",style=discord.ButtonStyle.secondary,row=1)
        async def history(self,interaction:discord.Interaction,button:discord.ui.Button):
            await team_roster_history.callback(interaction,self.team)

        @discord.ui.button(label="Refresh Roster",emoji="🔄",style=discord.ButtonStyle.secondary,row=2)
        async def refresh(self,interaction:discord.Interaction,button:discord.ui.Button):
            await team_roster.callback(interaction,self.team)

    @bot.tree.command(name="team_roster", description="View current members and positions of the selected roster")
    async def team_roster(interaction: discord.Interaction, team: TEAM):
        if not await access(interaction,team):
            return
        role = unique_role(interaction.guild,f"{team} Team")
        members = [member for member in role.members if not member.bot]
        groups={p:[] for p in POSITIONS}
        for member in members:
            groups[effective_position(member,team)].append(f"<@{member.id}>")
        labels={"captain":"⭐ Captains","coach":"🎧 Coaches","player":"🎮 Players","substitute":"🔄 Substitutes"}
        embed=discord.Embed(title=f"🛰️ {team} DIVISION | Roster",description=f"{len(members)} roster members (cached)",color=colors[team])
        for position,people in groups.items():
            preview=", ".join(people[:30])
            if len(people)>30:
                preview+=f" and {len(people)-30} more"
            embed.add_field(name=f"{labels[position]} · {len(people)}",value=preview or "None assigned",inline=False)
        embed.set_footer(text="Positions are team-specific • Captains can manage scheduling and recorded results")
        if interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(embed=embed,view=RosterManagementView(team,interaction.user.id),ephemeral=True,allowed_mentions=mentions)
        else:
            await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="match_result", description="Record a team match result and optionally complete a linked event")
    async def match_result(interaction: discord.Interaction, team: TEAM, opponent: str,
                           our_score: app_commands.Range[int,0,999], their_score: app_commands.Range[int,0,999],
                           map_name: str = "Series", event_id: int = None):
        if not await access(interaction,team,manage=True):
            return
        opponent, map_name = opponent.strip(), map_name.strip()
        if not 1 <= len(opponent) <= 100 or not 1 <= len(map_name) <= 100 or (event_id is not None and not 1 <= event_id <= 2**63-1):
            return await deny(interaction,"Provide a valid opponent, map/series name and optional event ID.")
        if not (0<=our_score<=999 and 0<=their_score<=999):
            return await deny(interaction,"Scores must be whole numbers from 0 to 999.")
        channel = private_channel(interaction.guild,team,"match-results")
        if not channel:
            return await deny(interaction,"Match-results channel is unavailable or not private.")
        await interaction.response.defer(ephemeral=True)
        try:
            result = save_result(guild_id,team,opponent,our_score,their_score,map_name,interaction.user.id,int(time.time()),event_id)
        except (ValueError,sqlite3.IntegrityError) as error:
            return await interaction.followup.send(str(error) if isinstance(error,ValueError) else "A result already exists for this linked event.",ephemeral=True)
        outcome = "Victory" if our_score>their_score else "Defeat" if our_score<their_score else "Draw"
        embed = discord.Embed(title=f"{team} · {outcome}",description=f"OEC **{our_score} – {their_score}** {discord.utils.escape_markdown(opponent)}",color=colors[team])
        embed.add_field(name="Map / series",value=map_name)
        embed.set_footer(text=f"Orbital Esports • Result #{result}")
        try:
            await channel.send(embed=embed,allowed_mentions=mentions)
        except discord.HTTPException:
            return await interaction.followup.send(f"Result #{result} saved, but the announcement failed. It is available in /match_history.",ephemeral=True)
        await interaction.followup.send(f"Result #{result} saved and posted.",ephemeral=True)

    @bot.tree.command(name="match_history", description="View the latest recorded results and overall record")
    async def match_history(interaction: discord.Interaction, team: TEAM):
        if not await access(interaction,team):
            return
        rows = read("SELECT * FROM results WHERE guild=? AND team=? ORDER BY id DESC LIMIT 15",(guild_id,team))
        totals = read("SELECT COUNT(*),SUM(our_score>their_score),SUM(our_score<their_score),SUM(our_score=their_score) FROM results WHERE guild=? AND team=?",(guild_id,team))[0]
        lines = [f"#{r['id']} · **{r['our_score']}–{r['their_score']}** vs {discord.utils.escape_markdown(r['opponent'])} ({discord.utils.escape_markdown(r['map_name'])})" for r in rows]
        embed = discord.Embed(title=f"{team} results · {totals[1] or 0}W / {totals[2] or 0}L / {totals[3] or 0}D",description="\n".join(lines)[:3900] or "No results recorded.",color=colors[team])
        if can_manage(interaction.user,team):
            await interaction.response.send_message(embed=embed,view=ResultActions(team,interaction.user.id),ephemeral=True,allowed_mentions=mentions)
        else:
            await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=mentions)

    @tasks.loop(minutes=5)
    async def attendance_refresh():
        guild=bot.get_guild(guild_id)
        if not guild or guild.unavailable or not bot.is_ready():
            return
        try:
            now=int(time.time())
            rows=read("SELECT * FROM events WHERE guild=? AND status='scheduled' AND message_id IS NOT NULL AND starts>=? ORDER BY starts",
                      (guild_id,now-86400))
            active={r["id"] for r in rows}
            for old_id in list(attendance_fingerprints):
                if old_id not in active:
                    attendance_fingerprints.pop(old_id,None)
            # No Discord reads/writes for unchanged rosters or responses.
            # Bound REST edits per pass; unchanged messages do not consume the budget.
            attempts=0
            for event in rows:
                groups=current_attendance(guild,event)
                if groups is None or attendance_fingerprints.get(event["id"])==attendance_fingerprint(event,groups,now):
                    continue
                await refresh_event_attendance(guild,event["id"])
                attempts+=1
                if attempts>=20:
                    break
        except Exception:
            log.exception("Competitive attendance refresh failed")

    @tasks.loop(minutes=5)
    async def reminders():
        guild = bot.get_guild(guild_id)
        if not guild or guild.unavailable or not bot.is_ready():
            return
        try:
            now = int(time.time())
            rows = read("SELECT * FROM events WHERE guild=? AND status='scheduled' AND message_id IS NOT NULL AND reminded=0 AND starts>? AND starts<=? ORDER BY starts LIMIT 20",(guild_id,now,now+3600))
            for event in rows:
                channel = private_channel(guild,event["team"],"scrim-scheduling")
                if not channel:
                    continue
                try:
                    await channel.send(embed=event_embed(event,reminder=True),allowed_mentions=mentions)
                    write("UPDATE events SET reminded=1 WHERE id=? AND guild=?",(event["id"],guild_id))
                except discord.HTTPException:
                    log.warning("Could not send competitive reminder for event %s",event["id"])
        except Exception:
            log.exception("Competitive reminder check failed")

    @bot.listen("on_ready")
    async def competitive_ready():
        nonlocal view_registered
        if not view_registered:
            bot.add_view(RSVPView())
            bot.add_view(SchedulePanel())
            view_registered = True
        if not reminders.is_running():
            reminders.start()
        if not attendance_refresh.is_running():
            attendance_refresh.start()

    from scoreboards import register_scoreboards
    register_scoreboards(bot,guild_id,connect,in_guild,access,can_manage,on_roster,private_channel,category_key,channel_key,team_categories)
