"""Private competitive team schedules, attendance, match results and reminders."""
import asyncio
import logging
import os
import sqlite3
import time
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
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
        CREATE TABLE IF NOT EXISTS weekly_availability (
            guild INTEGER NOT NULL, team TEXT NOT NULL, member INTEGER NOT NULL,
            day TEXT NOT NULL, hours INTEGER NOT NULL CHECK(hours BETWEEN 0 AND 16777215),
            updated INTEGER NOT NULL, PRIMARY KEY(guild,team,member,day));
        CREATE INDEX IF NOT EXISTS weekly_availability_team ON weekly_availability(guild,team,day);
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



def performance_snapshot(guild,team,now,days=None):
    """Recorded rows, not necessarily distinct matches; timestamps are entry dates."""
    from scoreboards import prepare_db
    if team not in ("R6","CS2") or days not in (None,7,30):
        raise ValueError("Invalid team or report period")
    since=0 if days is None else now-days*86400
    params=(guild,team,since,now)
    scope="guild=? AND team=? AND created>=? AND created<=?"
    with closing(prepare_db(connect)) as conn:
        totals=conn.execute(f"""SELECT COUNT(*) AS n,COALESCE(SUM(our_score>their_score),0) AS wins,
          COALESCE(SUM(our_score<their_score),0) AS losses,COALESCE(SUM(our_score=their_score),0) AS draws
          FROM results WHERE {scope}""",params).fetchone()
        recent=conn.execute(f"SELECT id,opponent,map_name,our_score,their_score,created FROM results WHERE {scope} ORDER BY created DESC,id DESC LIMIT 5",params).fetchall()
        approved=conn.execute("""SELECT COUNT(DISTINCT r.id) FROM results r JOIN scoreboard_drafts d ON d.result_id=r.id
          AND d.guild=r.guild AND d.team=r.team AND d.status='approved'
          WHERE r.guild=? AND r.team=? AND r.created>=? AND r.created<=?""",params).fetchone()[0]
        players=conn.execute("""SELECT MAX(p.name) AS name,COUNT(*) AS games, SUM(p.kills) AS kills,
          SUM(p.deaths) AS deaths,SUM(p.assists) AS assists, COUNT(p.kills) AS known_k,
          COUNT(p.deaths) AS known_d,COUNT(p.assists) AS known_a
          FROM scoreboard_player_stats p JOIN results r ON r.id=p.result_id AND r.guild=p.guild AND r.team=p.team
          JOIN scoreboard_drafts d ON d.result_id=r.id AND d.guild=r.guild AND d.team=r.team AND d.status='approved'
          WHERE r.guild=? AND r.team=? AND r.created>=? AND r.created<=?
          GROUP BY p.name_key ORDER BY games DESC,LOWER(MAX(p.name)),p.name_key LIMIT 8""",params).fetchall()
        upcoming=conn.execute("SELECT kind,COUNT(*) AS n FROM events WHERE guild=? AND team=? AND status='scheduled' AND starts>? AND starts<=? GROUP BY kind",
            (guild,team,now,now+7*86400)).fetchall()
    return {"totals":dict(totals),"recent":recent,"approved":approved,"players":players,
            "upcoming":{r["kind"]:r["n"] for r in upcoming}}



def availability_week(offset=0, today=None):
    if offset not in (0,1):
        raise ValueError("Invalid week")
    today=today or datetime.now(CENTRAL).date()
    monday=today-timedelta(days=today.weekday())+timedelta(weeks=offset)
    return [monday+timedelta(days=i) for i in range(7)]

def availability_label(hour):
    if hour==24:
        return "midnight"
    return f"{hour%12 or 12}{'am' if hour<12 else 'pm'}"

def availability_ranges(mask):
    ranges=[]
    start=None
    for hour in range(25):
        selected=hour<24 and bool(mask&(1<<hour))
        if selected and start is None:
            start=hour
        elif not selected and start is not None:
            ranges.append(f"{availability_label(start)}–{availability_label(hour)}")
            start=None
    return ", ".join(ranges) or "Unavailable"

def availability_mask(values):
    if values==["none"]:
        return 0
    if not values or any(v not in tuple(str(i) for i in range(24)) for v in values):
        raise ValueError("Select hours or Unavailable, not both.")
    return sum(1<<int(v) for v in set(values))

def availability_rows(guild,team,days):
    return read("SELECT member,day,hours FROM weekly_availability WHERE guild=? AND team=? AND day BETWEEN ? AND ?",
                (guild,team,days[0].isoformat(),days[-1].isoformat()))

def availability_counts(roster,rows,day):
    roster=set(roster)
    submitted={r["member"]:r["hours"] for r in rows if r["member"] in roster and r["day"]==day.isoformat()}
    counts=[sum(bool(mask&(1<<h)) for mask in submitted.values()) for h in range(24)]
    return submitted,counts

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
        found = [ch for ch in categories[0].text_channels if channel_key(ch.name) == logical or (logical=='weekly-availability' and ch.name.replace('\ufe0f','').split('・',1)[-1]=='weekly-availability')]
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
        def __init__(self,team=None):
            super().__init__(timeout=None)
            if team=="R6":
                self.remove_item(self.results)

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
                await existing.edit(embed=embed,view=SchedulePanel(team),allowed_mentions=mentions)
            else:
                await channel.send(embed=embed,view=SchedulePanel(team),allowed_mentions=mentions)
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
            if team=="R6":
                self.remove_item(self.record)
            else:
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
        if team=="R6":
            return await deny(interaction,"R6 match statistics are tracked externally.")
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
        if team=="R6":
            return await deny(interaction,"R6 match statistics are tracked externally.")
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


    # Division expansion is deliberately separate from the legacy migration command:
    # never overwrite permissions, recreate existing channels, or delete history.
    division_lock=asyncio.Lock()
    division_specs=(
        ("team-updates","📡・team-updates",0,"Team Updates","Official captain and management announcements. Check for roster changes, practice priorities, availability requirements and important team notices."),
        ("team-roster","📋・team-roster",0,"Team Roster","View the live competitive roster, captains, coaches, players and substitutes. Administrators can add, remove or change roster positions from the button menu. Contact a captain about corrections."),
        ("scrim-scheduling","📅・team-schedule",0,"Scheduling","Captains and administrators: use Schedule Scrim or Schedule Match to publish an event. Enter the opponent, Central date/time and optional details. Players: RSVP Going, Maybe or Unavailable on the event post; responses can change until start. Use Upcoming Events for attendance and cancellation controls."),
        ("weekly-availability","📆・weekly-availability",0,"Weekly Availability","Players: select this week or next week, then a day and all available one-hour blocks in Central Time. Select Unavailable if you cannot play that day. Captains: open the roster overview to identify overlapping hours and missing responses. Weekly availability does not RSVP you to an event."),
        ("scrim-central","🎯・scrim-central",0,"Scrim Central","Coordinate practice opponents, availability, maps and server details. Once an opponent and time are confirmed, publish the official event in team-schedule. Keep scheduling discussion here and RSVPs on the event itself."),
        ("strategy-room","🧠・strategy-room",0,"Strategy Room","Share map plans, defaults, setups, utility, operator/role assignments, counters and practice objectives. Use threads for individual maps or tactics; keep opponent scouting and playbooks private."),
        ("vod-review","🎥・vod-review",0,"VOD Review","Post gameplay recordings or clips with match/map and timestamps. Explain the decision or mistake you want reviewed. Coaches and teammates: provide actionable, respectful feedback; keep clips and scrim recordings within the team."),
        ("match-results","🏆・match-results",0,"Results","Upload a clear game-end scoreboard screenshot for each map or match, with opponent, map, date and outcome. Captains can record or link a verified result using the button below. AI scoreboard transcription requires separate owner approval and configuration; do not assume screenshots automatically become official records."),
        ("team-chat","💬・team-chat",0,"Team Chat","Everyday private team conversation, questions, coordination and check-ins. Use strategy-room for tactics, scrim-central for opponent coordination and team-schedule for official events."),
        ("Team Comms","🎙️・Team Comms",2,"Team Comms","Official scrim and match voice communications. Join before the scheduled start, follow the captain's calls, keep comms clear during rounds and avoid interruptions. Use voice chat for relevant lobby links or match details."),
        ("Practice Room","🎯・Practice Room",2,"Practice Room","Training, drills, warm-ups and team walk-throughs. Use this room for coaching, reviewing strategies and casual team practice without interrupting official match comms."),
    )
    new_division_keys={"team-roster","strategy-room","vod-review","Practice Room","weekly-availability"}

    def division_key(name):
        # Independent aliases also work during a rolling deployment.
        normalized=name.replace("\ufe0f","").replace("\ufe0e","").casefold()
        tail=normalized.split("・",1)[-1]
        if tail in ("r6-scrims","cs2-scrims","scrim-central"):
            return "scrim-central"
        if tail in ("r6 team voice","cs2 team voice","team comms"):
            return "Team Comms"
        if tail in ("scrim-scheduling","team-operations","team-schedule"):
            return "scrim-scheduling"
        if tail=="weekly-availability":
            return "weekly-availability"
        if tail=="practice room":
            return "Practice Room"
        return channel_key(name)

    def division_panel_team(interaction,logical):
        if not in_guild(interaction):
            return None
        for team in team_categories:
            channel=private_channel(interaction.guild,team,logical)
            if channel and channel.id==interaction.channel_id and can_view(interaction.user,team):
                return team
        return None

    class DivisionRosterView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="View Team Roster",emoji="📋",style=discord.ButtonStyle.primary,custom_id="oec:division:roster")
        async def roster(self,interaction:discord.Interaction,button:discord.ui.Button):
            team=division_panel_team(interaction,"team-roster")
            if not team:
                return await deny(interaction,"Only authorized members can use this team roster panel.")
            await team_roster.callback(interaction,team)

    class DivisionResultsView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="Results & Record Match",emoji="🏆",style=discord.ButtonStyle.primary,custom_id="oec:division:results")
        async def results(self,interaction:discord.Interaction,button:discord.ui.Button):
            team=division_panel_team(interaction,"match-results")
            if not team:
                return await deny(interaction,"Only authorized members can use this team results panel.")
            await match_history.callback(interaction,team)


    # All availability edits are per-member, per-date; no carry-over into another week.
    def availability_context(interaction,team,member,week,manage=False):
        if interaction.user.id!=member or division_panel_team(interaction,"weekly-availability")!=team:
            return False
        if week not in (availability_week(0)[0],availability_week(1)[0]):
            return False
        return can_manage(interaction.user,team) if manage else on_roster(interaction.user,team)

    def availability_days(week):
        return [week+timedelta(days=i) for i in range(7)]

    def my_availability_embed(guild,team,member,week):
        days=availability_days(week)
        records={r["day"]:r["hours"] for r in availability_rows(guild,team,days) if r["member"]==member}
        embed=discord.Embed(title=f"📆 {team} | My availability",description=f"Week of {week:%b %d, %Y} · Central Time\nChoose a day to set or replace your available hours.",color=colors[team])
        for day in days:
            key=day.isoformat()
            value=availability_ranges(records[key]) if key in records else "Not submitted"
            embed.add_field(name=f"{day:%a %b %d}",value=value,inline=False)
        return embed

    class AvailabilityDayView(discord.ui.View):
        def __init__(self,team,member,week):
            super().__init__(timeout=600)
            self.team,self.member,self.week=team,member,week
            options=[discord.SelectOption(label=f"{d:%A %b %d}",value=d.isoformat()) for d in availability_days(week) if d>=datetime.now(CENTRAL).date()]
            select=discord.ui.Select(placeholder="Choose a day",options=options,min_values=1,max_values=1)
            async def choose(interaction):
                if not availability_context(interaction,team,member,week):
                    return await deny(interaction,"Availability session expired or your team access changed. Reopen the panel.")
                day=date.fromisoformat(select.values[0])
                if day<datetime.now(CENTRAL).date() or day not in availability_days(week):
                    return await deny(interaction,"Choose a current or future day.")
                rows=availability_rows(interaction.guild_id,team,[day])
                saved=next((r["hours"] for r in rows if r["member"]==member),None)
                embed=discord.Embed(title=f"{day:%A, %b %d} | Available hours",description="Select all one-hour blocks you can play, or select Unavailable by itself. Your selection replaces your saved hours for this day. Times are Central; midnight ends the day.",color=colors[team])
                return await interaction.response.edit_message(embed=embed,view=AvailabilityHoursView(team,member,week,day,saved))
            select.callback=choose
            self.add_item(select)

    class AvailabilityHoursView(discord.ui.View):
        def __init__(self,team,member,week,day,saved):
            super().__init__(timeout=600)
            options=[discord.SelectOption(label=f"{availability_label(h)} – {availability_label(h+1)}",value=str(h),default=saved is not None and bool(saved&(1<<h))) for h in range(24)]
            options.append(discord.SelectOption(label="Unavailable all day",value="none",default=saved==0))
            select=discord.ui.Select(placeholder="Select available hours or Unavailable",options=options,min_values=1,max_values=24)
            async def save(interaction):
                if not availability_context(interaction,team,member,week) or day<datetime.now(CENTRAL).date():
                    return await deny(interaction,"Availability session expired or your team access changed. Reopen the panel.")
                try:
                    mask=availability_mask(select.values)
                except ValueError as error:
                    return await deny(interaction,str(error))
                write("INSERT INTO weekly_availability VALUES(?,?,?,?,?,?) ON CONFLICT(guild,team,member,day) DO UPDATE SET hours=excluded.hours,updated=excluded.updated",
                      (interaction.guild_id,team,member,day.isoformat(),mask,int(time.time())))
                await interaction.response.edit_message(embed=my_availability_embed(interaction.guild_id,team,member,week),view=AvailabilityDayView(team,member,week))
            select.callback=save
            self.add_item(select)
            back=discord.ui.Button(label="Back to days",style=discord.ButtonStyle.secondary,row=1)
            async def go_back(interaction):
                if not availability_context(interaction,team,member,week):
                    return await deny(interaction,"Availability session expired. Reopen the panel.")
                await interaction.response.edit_message(embed=my_availability_embed(interaction.guild_id,team,member,week),view=AvailabilityDayView(team,member,week))
            back.callback=go_back
            self.add_item(back)

    def availability_report(guild,team,week,day=None):
        role=unique_role(guild,f"{team} Team")
        if role is None:
            raise ValueError("Team role unavailable.")
        roster={m.id for m in role.members if not m.bot}
        days=availability_days(week)
        rows=availability_rows(guild.id,team,days)
        embed=discord.Embed(title=f"📊 {team} | Availability overview",description=f"Week of {week:%b %d, %Y} · Central Time\nCurrent roster: {len(roster)} (cached). Submitted unavailable counts as a response; missing responses are not assumed available.",color=colors[team])
        if day is None:
            for d in days:
                submitted,counts=availability_counts(roster,rows,d)
                best=max(counts)
                peak=availability_ranges(sum(1<<h for h,n in enumerate(counts) if n==best)) if best else "No available hours reported"
                embed.add_field(name=f"{d:%a %b %d} · {len(submitted)}/{len(roster)} responded",value=f"Peak: **{best}** available\n{peak}",inline=False)
        else:
            submitted,counts=availability_counts(roster,rows,day)
            embed.title=f"📊 {team} | {day:%A %b %d}"
            lines=[f"<@{mid}>: {availability_ranges(submitted[mid]) if mid in submitted else 'Awaiting response'}" for mid in sorted(roster)]
            # Keep the detailed day report within Discord limits; larger rosters
            # receive a complete text attachment from the view below.
            for index in range(0,min(len(lines),20),5):
                embed.add_field(name="Player availability" if index==0 else "Continued",value="\n".join(lines[index:index+5])[:1024],inline=False)
            if len(lines)>20:
                embed.add_field(name="More players",value="See the attached complete day report.",inline=False)
            return embed,"\n".join(lines) if len(lines)>20 else None
        return embed

    class AvailabilityReportView(discord.ui.View):
        def __init__(self,team,member,week):
            super().__init__(timeout=600)
            select=discord.ui.Select(placeholder="View individual player availability",options=[discord.SelectOption(label=f"{d:%A %b %d}",value=d.isoformat()) for d in availability_days(week)])
            async def inspect(interaction):
                if not availability_context(interaction,team,member,week,manage=True):
                    return await deny(interaction,"Only team captains or administrators can view the roster report.")
                day=date.fromisoformat(select.values[0])
                if day not in availability_days(week):
                    return await deny(interaction,"Invalid day.")
                embed,extra=availability_report(interaction.guild,team,week,day)
                if extra:
                    from io import BytesIO
                    await interaction.response.send_message(embed=embed,file=discord.File(BytesIO(extra.encode()),filename="availability.txt"),ephemeral=True,allowed_mentions=mentions)
                else:
                    await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=mentions)
            select.callback=inspect
            self.add_item(select)

    class WeeklyAvailabilityPanel(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        async def open_week(self,interaction,offset,report=False):
            team=division_panel_team(interaction,"weekly-availability")
            if not team or not (can_manage(interaction.user,team) if report else on_roster(interaction.user,team)):
                return await deny(interaction,"Only roster members can submit availability; captains and administrators can view the roster overview.")
            week=availability_week(offset)[0]
            if report:
                await interaction.response.send_message(embed=availability_report(interaction.guild,team,week),view=AvailabilityReportView(team,interaction.user.id,week),ephemeral=True,allowed_mentions=mentions)
            else:
                await interaction.response.send_message(embed=my_availability_embed(interaction.guild_id,team,interaction.user.id,week),view=AvailabilityDayView(team,interaction.user.id,week),ephemeral=True,allowed_mentions=mentions)

        @discord.ui.button(label="Set This Week",emoji="📆",style=discord.ButtonStyle.success,custom_id="oec:availability:this")
        async def this_week(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_week(interaction,0)

        @discord.ui.button(label="Set Next Week",emoji="🗓️",style=discord.ButtonStyle.primary,custom_id="oec:availability:next")
        async def next_week(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_week(interaction,1)

        @discord.ui.button(label="This Week Overview",style=discord.ButtonStyle.secondary,custom_id="oec:availability:report:this",row=1)
        async def report_this(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_week(interaction,0,True)

        @discord.ui.button(label="Next Week Overview",style=discord.ButtonStyle.secondary,custom_id="oec:availability:report:next",row=1)
        async def report_next(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_week(interaction,1,True)

    def division_guide(team,logical,heading,body,channels):
        # Keep the legacy scheduling and scoreboard guide titles for upsert.
        title=(f"🛰️ ORBITAL ESPORTS | {team} Scheduling" if logical=="scrim-scheduling" else
               f"📸 ORBITAL ESPORTS | {team} Results" if logical=="match-results" else
               f"🛰️ {team} DIVISION | {heading}")
        if team=="R6" and logical=="match-results":
            body="Share scoreboard screenshots or match recaps here if useful. The R6 team uses its external stat tracker; Orbital Command no longer records or processes R6 stats."
        embed=discord.Embed(title=title,description=body,color=colors[team])
        if logical=="scrim-scheduling":
            embed.add_field(name="Mission controls",value="Schedule Scrim • Schedule Match • Upcoming Events • Team Roster"+(" • Results" if team!="R6" else "")+". Start example: `2027-01-15 19:00` Central. Events display in your local time.",inline=False)
        elif logical=="match-results" and team!="R6":
            embed.add_field(name="Scoreboard submission",value="Post one PNG/JPEG/WebP screenshot with the full scoreboard visible. Crop unrelated private information. A captain must verify the result before it is official.",inline=False)
        if logical in ("team-chat","team-updates","scrim-central","strategy-room","vod-review","Team Comms","Practice Room"):
            links=" · ".join(channels[k].mention for k in ("scrim-scheduling","team-roster","match-results"))
            embed.add_field(name="Team operations",value=links,inline=False)
        embed.set_footer(text=f"Orbital Command • Division guide • {team}/{logical}")
        return embed

    async def upsert_division_guide(guild,team,logical,channel,embed):
        view=SchedulePanel(team) if logical=="scrim-scheduling" else DivisionRosterView() if logical=="team-roster" else DivisionResultsView() if logical=="match-results" and team!="R6" else WeeklyAvailabilityPanel() if logical=="weekly-availability" else None
        rows=read("SELECT message FROM division_guides WHERE guild=? AND channel=?",(guild.id,channel.id))
        existing=None
        if rows:
            try:
                candidate=await channel.fetch_message(rows[0]["message"])
                if candidate.author.id==bot.user.id and any(e.title==embed.title for e in candidate.embeds):
                    existing=candidate
            except discord.NotFound:
                pass
        if existing is None:
            async for candidate in channel.history(limit=200):
                if candidate.author.id==bot.user.id and any(e.title==embed.title for e in candidate.embeds):
                    existing=candidate
                    break
        if existing:
            if view is not None:
                message=await existing.edit(embed=embed,view=view,allowed_mentions=mentions)
            else:
                message=await existing.edit(embed=embed,view=None,allowed_mentions=mentions)
        else:
            message=await channel.send(embed=embed,view=view,allowed_mentions=mentions)
        write("INSERT OR REPLACE INTO division_guides VALUES(?,?,?)",(guild.id,channel.id,message.id))
        try:
            if not message.pinned:
                await message.pin(reason="OEC channel purpose guide")
        except discord.HTTPException:
            return False
        return True

    @bot.tree.command(name="setup_division_layout",description="Preview or apply mirrored competitive channels and pinned purpose guides")
    @app_commands.default_permissions(administrator=True)
    async def setup_division_layout(interaction:discord.Interaction,apply:bool=False):
        if not in_guild(interaction) or not interaction.permissions.administrator:
            return await deny(interaction,"Only OEC administrators can set up team divisions.")
        await interaction.response.defer(ephemeral=True)
        guild=interaction.guild
        if not guild.me or not guild.me.guild_permissions.manage_channels or not guild.me.guild_permissions.manage_roles:
            return await interaction.followup.send("Orbital Command needs Manage Channels and Manage Roles. Nothing changed.",ephemeral=True)
        async with division_lock:
            progress=[]
            try:
                from final_permissions_audit import parse_channels,effective_permissions,BITS,ADMIN
                raw=await guild._state.http.get_all_guild_channels(guild.id)
                inventory=parse_channels(raw)
                roles=await guild.fetch_roles()
                members=[m async for m in guild.fetch_members(limit=None)]
                if guild.member_count is None or guild.member_count!=len(members) or len({m.id for m in members})!=len(members):
                    raise ValueError("Incomplete live member inventory")
                role_bits={r.id:r.permissions.value for r in roles}
                if guild.id not in role_bits or bot.user.id not in {m.id for m in members}:
                    raise ValueError("Incomplete role or bot inventory")
                # Verify raw overwrites for all planned objects before any mutations.
                def verify(record,role,kind):
                    ow=record["overwrites"]
                    if ow is None:
                        raise ValueError("Missing channel permission overwrites")
                    def base(ids,member_id=None):
                        return effective_permissions(guild.id,role_bits,ids,ow,member_id,guild.owner_id)
                    view=BITS["view_channel"]
                    if base({guild.id})&view or not base({role.id})&view:
                        raise ValueError(f"Privacy check failed: {record['name']}")
                    for other in roles:
                        if other.id in (role.id,guild.id) or other.permissions.administrator or other.is_bot_managed():
                            continue
                        if base({other.id})&view:
                            raise ValueError(f"Unrelated role can view {record['name']}")
                    for m in members:
                        ids={r.id for r in m.roles}
                        if not ids<=role_bits.keys():
                            raise ValueError("Role inventory changed")
                        if role.id not in ids and not m.bot and m.id!=guild.owner_id and not any(role_bits[r]&ADMIN for r in ids) and base(ids,m.id)&view:
                            raise ValueError(f"Unrelated member can view {record['name']}")
                    me=next(m for m in members if m.id==bot.user.id)
                    bot_perms=base({r.id for r in me.roles},me.id)
                    required=view if kind==4 else view|BITS["send_messages"]|BITS["embed_links"]|BITS["read_message_history"]
                    if bot_perms&required!=required:
                        raise ValueError(f"Bot cannot post/read guides in {record['name']}")
                    if kind==2 and not base({role.id})&BITS["connect"]:
                        raise ValueError(f"Team cannot connect to {record['name']}")

                plans=[]
                for team,category_name in team_categories.items():
                    matching=[r for r in roles if r.name==f"{team} Team"]
                    categories=[r for r in inventory.values() if r["type"]==4 and category_key(r["name"])==category_name]
                    if len(matching)!=1 or matching[0].managed or len(categories)!=1:
                        raise ValueError(f"{team}: expected one team role and one category")
                    role,cat=matching[0],categories[0]
                    verify(cat,role,4)
                    category=await guild.fetch_channel(cat["id"])
                    if not isinstance(category,discord.CategoryChannel):
                        raise ValueError("Category changed")
                    entries=[]
                    for logical,name,kind,heading,body in division_specs:
                        found=[r for r in inventory.values() if r["parent"]==category.id and division_key(r["name"])==logical]
                        if len(found)>1 or (found and found[0]["type"]!=kind):
                            raise ValueError(f"{team}: duplicate or mismatched {logical}")
                        if not found and logical not in new_division_keys:
                            raise ValueError(f"{team}: required existing {logical} is missing; will not recreate it")
                        channel=None
                        if found:
                            verify(found[0],role,kind)
                            channel=await guild.fetch_channel(found[0]["id"])
                            cls=discord.TextChannel if kind==0 else discord.VoiceChannel
                            if not isinstance(channel,cls) or channel.category_id!=category.id or division_key(channel.name)!=logical:
                                raise ValueError("Channel changed during verification")
                        entries.append((logical,name,kind,heading,body,channel))
                    plans.append((team,role,category,entries))
                if not apply:
                    report=[]
                    for team,role,category,entries in plans:
                        report.append(f"**{team} Division**")
                        for logical,name,kind,heading,body,ch in entries:
                            action="Create" if not ch else "Keep" if ch.name.replace("\ufe0f","")==name.replace("\ufe0f","") else "Rename (same ID)"
                            report.append(f"{action}: {name}")
                    return await interaction.followup.send("Preview — no changes made. Existing channel permissions and messages will be preserved. Guides will be posted and pinned where permitted.\n"+"\n".join(report),ephemeral=True,allowed_mentions=mentions)
                write("""CREATE TABLE IF NOT EXISTS division_guides(guild INTEGER NOT NULL,channel INTEGER NOT NULL,message INTEGER NOT NULL,PRIMARY KEY(guild,channel))""")
                for team,role,category,entries in plans:
                    mapped={}
                    for logical,name,kind,heading,body,channel in entries:
                        if channel is None:
                            overwrites={guild.default_role:discord.PermissionOverwrite(view_channel=False,connect=False),
                                role:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,connect=True,speak=True,attach_files=True,embed_links=True),
                                guild.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,embed_links=True,manage_channels=True,manage_roles=True)}
                            create=guild.create_text_channel if kind==0 else guild.create_voice_channel
                            channel=await create(name,category=category,overwrites=overwrites,reason="OEC mirrored competitive division")
                            progress.append(f"{team}: created {name}")
                        elif channel.name.replace("\ufe0f","")!=name.replace("\ufe0f",""):
                            channel=await channel.edit(name=name,reason="OEC competitive division channel rename")
                            progress.append(f"{team}: renamed {name}")
                        mapped[logical]=channel
                    # Re-read raw inventory to verify identities, type, privacy and calculate
                    # the requested ordering without moving channels between categories.
                    current_raw=await guild._state.http.get_all_guild_channels(guild.id)
                    current=parse_channels(current_raw)
                    by_id={int(r["id"]):r for r in current_raw}
                    payload=[]
                    for kind in (0,2):
                        ordered=[mapped[k] for k,_,t,_,_ in division_specs if t==kind]
                        positions=sorted(int(by_id[ch.id]["position"]) for ch in ordered)
                        if len(set(positions))!=len(positions):
                            positions=list(range(positions[0],positions[0]+len(ordered)))
                        for ch,position in zip(ordered,positions):
                            rec=current[ch.id]
                            if rec["parent"]!=category.id or rec["type"]!=kind:
                                raise ValueError("Channel moved during setup")
                            verify(rec,role,kind)
                            payload.append({"id":ch.id,"position":position})
                    await guild._state.http.bulk_channel_update(guild.id,payload,reason="OEC matched division channel order")
                    for logical,name,kind,heading,body,_ in entries:
                        ch=mapped[logical]
                        fresh=await guild.fetch_channel(ch.id)
                        if fresh.category_id!=category.id or division_key(fresh.name)!=logical:
                            raise ValueError("Channel changed before guide publication")
                        # The raw verification above and this current permission check protect
                        # against sending guides into an unintended channel.
                        if fresh.permissions_for(guild.default_role).view_channel or not fresh.permissions_for(role).view_channel:
                            raise ValueError("Channel privacy changed before guide publication")
                        embed=division_guide(team,logical,heading,body,mapped)
                        pinned=await upsert_division_guide(guild,team,logical,fresh,embed)
                        progress.append(f"{team}: guide {name}"+("" if pinned else " (pin unavailable)"))
                    # Verify display order; Discord may normalize position ties.
                    latest=await guild._state.http.get_all_guild_channels(guild.id)
                    for kind in (0,2):
                        expected=[mapped[k].id for k,_,t,_,_ in division_specs if t==kind]
                        actual=[int(r["id"]) for r in sorted((r for r in latest if int(r["id"]) in expected),key=lambda r:(r["position"],int(r["id"])))]
                        if actual!=expected:
                            progress.append(f"{team}: Discord returned a different display order; review visually.")
                await interaction.followup.send("Division layout applied. Existing channel IDs, messages and overwrites retained.\n"+"\n".join(progress)[:1500],ephemeral=True,allowed_mentions=mentions)
            except (ValueError,KeyError,TypeError,AttributeError,sqlite3.Error,discord.HTTPException,discord.InvalidData) as error:
                log.exception("Division layout stopped")
                await interaction.followup.send(f"Setup stopped: {str(error)[:300]}. "+("No changes made." if not progress else "Some steps completed; rerun preview before trying again. No channels were deleted.")+"\n"+"\n".join(progress)[:1100],ephemeral=True,allowed_mentions=mentions)


    performance_lock=asyncio.Lock()
    PERFORMANCE_TITLE="📊 ORBITAL ESPORTS | Competitive Performance"

    def performance_embed(guild,team,days=None):
        now=int(time.time())
        data=performance_snapshot(guild.id,team,now,days)
        totals=data["totals"]
        n,w,l,d=(totals[k] for k in ("n","wins","losses","draws"))
        rate=f"{w/n*100:.1f}%" if n else "Not available"
        period="All time" if days is None else f"Last {days} days"
        embed=discord.Embed(title=f"📊 {team} DIVISION | Performance",description=f"**{period}** · refreshed <t:{now}:R>\nRecorded map or series results; not necessarily unique matches.",color=colors[team])
        embed.add_field(name="Win rate",value=f"**{rate}**",inline=True)
        embed.add_field(name="Record",value=f"**{w}W / {l}L / {d}D**",inline=True)
        embed.add_field(name="Recorded results",value=str(n),inline=True)
        recent=[]
        for row in data["recent"]:
            icon="🟢" if row["our_score"]>row["their_score"] else "🔴" if row["our_score"]<row["their_score"] else "⚪"
            opponent=discord.utils.escape_markdown(row["opponent"][:80])
            map_name=discord.utils.escape_markdown(row["map_name"][:60])
            recent.append(f"{icon} **{row['our_score']}–{row['their_score']}** vs {opponent} · {map_name} · <t:{row['created']}:d>")
        embed.add_field(name="Latest five recorded results",value=("\n".join(recent) or "No results recorded in this period.")[:1024],inline=False)
        role=unique_role(guild,f"{team} Team")
        if role:
            groups={k:0 for k in POSITIONS}
            for member in role.members:
                if not member.bot:
                    groups[effective_position(member,team)]+=1
            roster=" · ".join(f"{k.title()}: **{v}**" for k,v in groups.items())
            embed.add_field(name=f"Current roster ({sum(groups.values())}, cached)",value=roster,inline=False)
        else:
            embed.add_field(name="Current roster",value="Role unavailable or ambiguous.",inline=False)
        upcoming=data["upcoming"]
        embed.add_field(name="Next 7 days",value=f"Matches: **{upcoming.get('match',0)}** · Scrims: **{upcoming.get('scrim',0)}**",inline=False)
        coverage=f"**{data['approved']} of {n}** recorded results have approved scoreboard evidence."
        lines=[]
        for row in data["players"]:
            def stat(key,known):
                return "?" if row[key] is None else f"{row[key]} ({row[known]}/{row['games']})"
            lines.append(f"**{discord.utils.escape_markdown(row['name'][:60])}** · {row['games']} result(s)\nK {stat('kills','known_k')} · D {stat('deaths','known_d')} · A {stat('assists','known_a')}")
        if lines:
            player_text=coverage+"\nMost recorded appearances (up to 8):\n"+"\n".join(lines)
        else:
            player_text=coverage+"\nNo approved player data in this period. Recognition must be configured separately; this dashboard never scans images."
        embed.add_field(name="Approved player stats",value=player_text[:1024],inline=False)
        embed.set_footer(text="Win rate = wins / recorded results; draws included. Filters use record dates. K/D/A coverage = known / recorded. Unknown is not zero.")
        return embed

    class PerformanceDetail(discord.ui.View):
        def __init__(self,team,owner,days=None):
            super().__init__(timeout=300)
            self.team,self.owner,self.days=team,owner,days

        async def interaction_check(self,interaction):
            if interaction.user.id!=self.owner or division_panel_team(interaction,"match-results")!=self.team:
                return await deny(interaction,"This private report is not available to you.")
            return True

        async def show(self,interaction,days):
            try:
                embed=performance_embed(interaction.guild,self.team,days)
            except (sqlite3.Error,ValueError):
                log.exception("Competitive performance query failed")
                return await deny(interaction,"Performance data could not be loaded.")
            self.days=days
            await interaction.response.edit_message(embed=embed,view=self,allowed_mentions=mentions)

        @discord.ui.button(label="7 Days",style=discord.ButtonStyle.secondary,row=0)
        async def week(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,7)

        @discord.ui.button(label="30 Days",style=discord.ButtonStyle.secondary,row=0)
        async def month(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,30)

        @discord.ui.button(label="All Time",style=discord.ButtonStyle.secondary,row=0)
        async def total(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,None)

        @discord.ui.button(label="Refresh",emoji="🔄",style=discord.ButtonStyle.primary,row=0)
        async def refresh(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,self.days)

        @discord.ui.button(label="Match History",emoji="🏆",style=discord.ButtonStyle.secondary,row=1)
        async def history(self,interaction:discord.Interaction,button:discord.ui.Button):
            await match_history.callback(interaction,self.team)

        @discord.ui.button(label="Team Roster",emoji="📋",style=discord.ButtonStyle.secondary,row=1)
        async def roster(self,interaction:discord.Interaction,button:discord.ui.Button):
            await team_roster.callback(interaction,self.team)

        @discord.ui.button(label="Player Stats",emoji="🎯",style=discord.ButtonStyle.secondary,row=1)
        async def players(self,interaction:discord.Interaction,button:discord.ui.Button):
            command=bot.tree.get_command("player_stats")
            if command is None:
                return await deny(interaction,"Player statistics are unavailable.")
            await command.callback(interaction,self.team,"")

    class PerformancePanel(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="View Performance",emoji="📊",style=discord.ButtonStyle.primary,custom_id="oec:performance:open")
        async def open_report(self,interaction:discord.Interaction,button:discord.ui.Button):
            team=division_panel_team(interaction,"match-results")
            if not team:
                return await deny(interaction,"Only authorized members can open this division's performance dashboard.")
            if team=="R6":
                return await deny(interaction,"R6 performance is tracked externally.")
            await interaction.response.defer(ephemeral=True)
            try:
                embed=performance_embed(interaction.guild,team)
            except (sqlite3.Error,ValueError):
                log.exception("Competitive performance query failed")
                return await interaction.followup.send("Performance data could not be loaded.",ephemeral=True)
            if division_panel_team(interaction,"match-results")!=team:
                return await interaction.followup.send("Team access changed; report not sent.",ephemeral=True)
            await interaction.followup.send(embed=embed,view=PerformanceDetail(team,interaction.user.id),ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="setup_performance_dashboard",description="Post or refresh the private CS2 performance panel")
    @app_commands.default_permissions(administrator=True)
    async def setup_performance_dashboard(interaction:discord.Interaction):
        if not in_guild(interaction) or not interaction.permissions.administrator:
            return await deny(interaction,"Only OEC administrators can set up both performance dashboards.")
        await interaction.response.defer(ephemeral=True)
        guild=interaction.guild
        async with performance_lock:
            channels={"CS2":private_channel(guild,"CS2","match-results")}
            if any(ch is None or not ch.permissions_for(guild.me).read_message_history for ch in channels.values()):
                return await interaction.followup.send("CS2 match-results must be verified private with bot history access. No panels posted.",ephemeral=True)
            results=[]
            try:
                write("""CREATE TABLE IF NOT EXISTS performance_panels(guild INTEGER NOT NULL,channel INTEGER NOT NULL,message INTEGER NOT NULL,PRIMARY KEY(guild,channel))""")
                for team,ch in channels.items():
                    if private_channel(guild,team,"match-results")!=ch:
                        raise ValueError("Division channel access changed.")
                    title=f"{PERFORMANCE_TITLE} | {team}"
                    embed=discord.Embed(title=title,description="Open the live performance dashboard to review recorded results, win rate, current roster, scheduled events and approved player statistics. Choose 7 days, 30 days or all time. Reports are visible only to you.",color=colors[team])
                    embed.set_footer(text="Orbital Command • Read-only • No screenshot processing or additional API calls")
                    old=None
                    saved=read("SELECT message FROM performance_panels WHERE guild=? AND channel=?",(guild.id,ch.id))
                    if saved:
                        try:
                            candidate=await ch.fetch_message(saved[0]["message"])
                            if candidate.author.id==bot.user.id and any(e.title==title for e in candidate.embeds):
                                old=candidate
                        except discord.NotFound:
                            pass
                    if old is None:
                        async for candidate in ch.history(limit=200):
                            if candidate.author.id==bot.user.id and any(e.title==title for e in candidate.embeds):
                                old=candidate
                                break
                    if private_channel(guild,team,"match-results")!=ch:
                        raise ValueError("Division channel access changed.")
                    message=await old.edit(embed=embed,view=PerformancePanel(),allowed_mentions=mentions) if old else await ch.send(embed=embed,view=PerformancePanel(),allowed_mentions=mentions)
                    write("INSERT OR REPLACE INTO performance_panels VALUES(?,?,?)",(guild.id,ch.id,message.id))
                    pinned=True
                    try:
                        if not message.pinned:
                            await message.pin(reason="OEC competitive performance dashboard")
                    except discord.HTTPException:
                        pinned=False
                    results.append(f"{team}: {ch.mention}"+("" if pinned else " (pin unavailable)"))
            except (sqlite3.Error,discord.HTTPException,ValueError):
                log.exception("Performance panel setup stopped")
                return await interaction.followup.send("Setup stopped. No channels or existing records deleted. Rerun to retry. "+", ".join(results),ephemeral=True,allowed_mentions=mentions)
            await interaction.followup.send("Performance dashboards ready:\n"+"\n".join(results),ephemeral=True,allowed_mentions=mentions)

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
            bot.add_view(DivisionRosterView())
            bot.add_view(DivisionResultsView())
            bot.add_view(PerformancePanel())
            bot.add_view(WeeklyAvailabilityPanel())
            view_registered = True
        if not reminders.is_running():
            reminders.start()
        if not attendance_refresh.is_running():
            attendance_refresh.start()

    # R6 uses its external tracker; preserve database but do not register R6 tracking jobs or controls.
    from scoreboards import register_scoreboards
    register_scoreboards(bot,guild_id,connect,in_guild,access,can_manage,on_roster,private_channel,category_key,channel_key,team_categories,None)
    for retired in ("import_r6_scoreboards","backfill_r6_scoreboard_prompts"):
        bot.tree.remove_command(retired)

    r6_retirement_running=False
    r6_retirement_lock=asyncio.Lock()

    async def retire_r6_tracking(guild):
        async with r6_retirement_lock:
            channel=private_channel(guild,"R6","match-results")
            if not channel or not channel.permissions_for(guild.me).read_message_history:
                raise ValueError("Private R6 match-results not available; no screenshot messages changed.")
            from scoreboards import prepare_db
            with closing(prepare_db(connect)) as conn:
                prompt_ids={r[0] for r in conn.execute("SELECT prompt_message FROM r6_scoreboard_prompts WHERE guild=? AND channel=? AND prompt_message IS NOT NULL",(guild_id,channel.id))}
                manual_ids={r[0] for r in conn.execute("SELECT message_id FROM manual_scoreboards WHERE guild=? AND team='R6' AND channel_id=? AND message_id IS NOT NULL",(guild_id,channel.id))}
                tables={r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                dashboard_row=conn.execute("SELECT channel,message FROM r6_stats_dashboard WHERE guild=?",(guild_id,)).fetchone() if "r6_stats_dashboard" in tables else None
            # Only remove the tracked dashboard channel if it contains nothing but our own
            # generated stats embeds; otherwise hide the retired channel, preserving its content.
            stats_status="not present"
            if dashboard_row:
                try:
                    stats=await guild.fetch_channel(dashboard_row["channel"])
                except discord.NotFound:
                    stats=None
                if stats is not None:
                    if not isinstance(stats,discord.TextChannel) or stats.category_id!=channel.category_id or stats.name not in ("stats","r6-stats-retired"):
                        raise ValueError("Tracked stats channel identities changed; review manually.")
                    safe=True
                    async for msg in stats.history(limit=None):
                        if msg.author.id!=bot.user.id or msg.attachments or not msg.embeds or any(e.title not in ("📊 R6 | Team Stats","🎮 R6 | Player Stats") for e in msg.embeds):
                            safe=False
                            break
                    if safe:
                        await stats.delete(reason="OEC R6 external stat tracker; retired bot-only stats channel")
                        stats_status="removed"
                    elif stats.name!="r6-stats-retired":
                        role=unique_role(guild,"R6 Team")
                        if not role:
                            raise ValueError("Cannot verify R6 role for privacy-preserving retirement.")
                        ow=stats.overwrites_for(role)
                        ow.view_channel=False
                        await stats.set_permissions(role,overwrite=ow,reason="Retire R6 stats while preserving non-dashboard messages")
                        await stats.edit(name="r6-stats-retired",reason="Preserve existing non-dashboard content")
                        stats_status="hidden; content preserved"
            removed=edited=0
            known_titles={"📈 ORBITAL ESPORTS | R6 Player Performance","📸 ORBITAL ESPORTS | Submit Scoreboard | R6",
                          "📊 ORBITAL ESPORTS | Competitive Performance | R6"}
            async for msg in channel.history(limit=None):
                if msg.author.id!=bot.user.id:
                    continue
                ids={getattr(b,"custom_id","") or "" for row in msg.components for b in row.children}
                tracking=msg.id in prompt_ids|manual_ids or any(x.startswith(("oec:r6score:","oec:r6perf:","oec:manual-score:","oec:performance:")) for x in ids) or any(e.title in known_titles for e in msg.embeds)
                if tracking:
                    if private_channel(guild,"R6","match-results")!=channel:
                        raise ValueError("R6 privacy changed; stopped retirement.")
                    if msg.attachments:
                        await msg.edit(content="Historical scoreboard evidence — R6 statistics are now tracked externally.",embeds=[],view=None,allowed_mentions=mentions)
                        edited+=1
                    else:
                        await msg.delete()
                        removed+=1
                    continue
                guide=any(e.title=="📸 ORBITAL ESPORTS | R6 Results" for e in msg.embeds)
                if guide or "oec:division:results" in ids:
                    embed=discord.Embed(title="📸 ORBITAL ESPORTS | R6 Results",description="Share scoreboard screenshots or match recaps here if useful. R6 statistics are handled by the team's external tracker. Orbital Command does not collect R6 scores or KDA.",color=colors["R6"])
                    await msg.edit(embed=embed,view=None,allowed_mentions=mentions)
                    edited+=1
            schedule=private_channel(guild,"R6","scrim-scheduling")
            if schedule:
                async for msg in schedule.history(limit=200):
                    if msg.author.id!=bot.user.id:
                        continue
                    ids={getattr(b,"custom_id","") or "" for row in msg.components for b in row.children}
                    if "oec:schedule:results" in ids:
                        embeds=[discord.Embed.from_dict(e.to_dict()) for e in msg.embeds]
                        for e in embeds:
                            for i,f in enumerate(e.fields):
                                if f.name=="Mission controls":
                                    e.set_field_at(i,name=f.name,value="Schedule Scrim • Schedule Match • Upcoming Events • Team Roster. R6 stats are tracked externally.",inline=f.inline)
                        await msg.edit(embeds=embeds,view=SchedulePanel("R6"),allowed_mentions=mentions)
            log.info("R6 tracking retired: stats channel %s, %s bot-only tracking replies removed, %s evidence/guides updated; database preserved",stats_status,removed,edited)
            return stats_status,removed,edited

    @bot.listen("on_ready")
    async def retire_r6_once():
        nonlocal r6_retirement_running
        if r6_retirement_running:
            return
        r6_retirement_running=True
        guild=bot.get_guild(guild_id)
        if not guild:
            return
        marker=db_path().parent/"r6-external-stats-retired"
        if marker.exists():
            return
        try:
            await retire_r6_tracking(guild)
            marker.write_text("Retired by OEC request; historical result data preserved.",encoding="utf-8")
        except (discord.HTTPException,ValueError,sqlite3.Error,OSError):
            log.exception("R6 stats retirement incomplete; existing screenshots and database preserved")

    @bot.tree.command(name="retire_r6_tracking",description="Retry removing retired R6 stat controls without deleting scoreboard screenshots")
    @app_commands.default_permissions(administrator=True)
    async def retire_r6_command(interaction:discord.Interaction):
        if not in_guild(interaction) or not interaction.permissions.administrator:
            return await deny(interaction,"Only OEC administrators can retire tracking.")
        await interaction.response.defer(ephemeral=True,thinking=True)
        try:
            status,removed,edited=await retire_r6_tracking(interaction.guild)
            (db_path().parent/"r6-external-stats-retired").write_text("Retired by OEC request.",encoding="utf-8")
            await interaction.followup.send(f"R6 tracking retired: stats channel {status}; {removed} bot-only replies removed; {edited} evidence/guides updated. Original screenshots and saved data preserved.",ephemeral=True)
        except (discord.HTTPException,ValueError,sqlite3.Error,OSError):
            log.exception("R6 tracking retirement retry failed")
            await interaction.followup.send("Retirement incomplete. Original screenshots and saved data were not deleted.",ephemeral=True)
