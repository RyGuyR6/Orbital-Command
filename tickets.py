"""Private OEC support and recruitment tickets with persistent review and transcripts."""
import asyncio
import logging
import os
import sqlite3
import time
from collections import Counter
from contextlib import closing
from io import BytesIO
from pathlib import Path
from typing import Literal

import discord
from discord import app_commands
from discord.ext import tasks
from competitive import parse_start, roster_position

log = logging.getLogger("orbital-command.tickets")
TICKET_TYPES = {"support":"Support", "r6":"R6 application", "cs2":"CS2 application"}
ACTIVE = ("creating","open")
TRANSCRIPT_LIMIT = 500
TRANSCRIPT_BYTES = 256000


def db_path():
    return Path(os.getenv("OEC_TICKET_DB") or str(Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data") / "tickets.sqlite3"))


def connect():
    path=db_path()
    path.parent.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(path,timeout=5)
    conn.row_factory=sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS support_config (
            guild INTEGER PRIMARY KEY, panel_channel INTEGER NOT NULL,
            active_category INTEGER NOT NULL, archive_category INTEGER NOT NULL, panel_message INTEGER);
        CREATE TABLE IF NOT EXISTS tickets (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, kind TEXT NOT NULL,
            opener INTEGER NOT NULL, title TEXT NOT NULL, submission TEXT NOT NULL,
            created INTEGER NOT NULL, channel INTEGER UNIQUE, status TEXT NOT NULL DEFAULT 'creating',
            claimer INTEGER, reviewer INTEGER, reviewed INTEGER, resolution TEXT, transcript TEXT);
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_ticket ON tickets(guild,kind,opener)
            WHERE status IN ('creating','open');
        CREATE INDEX IF NOT EXISTS ticket_status ON tickets(guild,status,id);
        CREATE TABLE IF NOT EXISTS tryouts (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, ticket INTEGER NOT NULL,
            starts INTEGER NOT NULL, details TEXT NOT NULL, scheduler INTEGER NOT NULL, created INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'scheduled', reminded INTEGER NOT NULL DEFAULT 0);
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_tryout ON tryouts(guild,ticket) WHERE status='scheduled';
        CREATE INDEX IF NOT EXISTS tryout_reminders ON tryouts(guild,status,starts);
        CREATE TABLE IF NOT EXISTS tryout_evaluators (
            guild INTEGER NOT NULL, attempt INTEGER NOT NULL, evaluator INTEGER NOT NULL,
            assigned INTEGER NOT NULL, dm_channel INTEGER NOT NULL, dm_message INTEGER NOT NULL,
            PRIMARY KEY(guild,attempt,evaluator));
        CREATE TABLE IF NOT EXISTS tryout_evaluations (
            guild INTEGER NOT NULL, attempt INTEGER NOT NULL, evaluator INTEGER NOT NULL,
            verdict TEXT NOT NULL, notes TEXT NOT NULL, updated INTEGER NOT NULL,
            PRIMARY KEY(guild,attempt,evaluator));
    """)
    return conn


def read(sql,params=()):
    with closing(connect()) as conn:
        return conn.execute(sql,params).fetchall()


def write(sql,params=()):
    with closing(connect()) as conn, conn:
        cursor=conn.execute(sql,params)
        return cursor.lastrowid,cursor.rowcount


def get_config(guild):
    rows=read("SELECT * FROM support_config WHERE guild=?",(guild,))
    return rows[0] if rows else None


def get_ticket(guild,ticket_id):
    if type(ticket_id) is not int or not 1<=ticket_id<=2**63-1:
        return None
    rows=read("SELECT * FROM tickets WHERE guild=? AND id=?",(guild,ticket_id))
    return rows[0] if rows else None


def reserve_ticket(guild,kind,opener,title,submission,now):
    if kind not in TICKET_TYPES:
        raise ValueError("Unknown ticket type")
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        existing=conn.execute("SELECT id,channel FROM tickets WHERE guild=? AND kind=? AND opener=? AND status IN ('creating','open')",(guild,kind,opener)).fetchone()
        if existing:
            return None, f"You already have an active {TICKET_TYPES[kind]} ticket (#{existing['id']})."
        if conn.execute("SELECT COUNT(*) FROM tickets WHERE guild=? AND opener=? AND created>?",(guild,opener,now-86400)).fetchone()[0]>=5:
            return None,"Ticket limit reached (5 per rolling 24 hours)."
        if conn.execute("SELECT COUNT(*) FROM tickets WHERE guild=? AND status IN ('creating','open')",(guild,)).fetchone()[0]>=40:
            return None,"The support queue is full. Please contact OEC staff."
        cursor=conn.execute("INSERT INTO tickets(guild,kind,opener,title,submission,created) VALUES(?,?,?,?,?,?)",
                            (guild,kind,opener,title,submission,now))
        return cursor.lastrowid,None


def open_ticket(guild,ticket_id,channel):
    return write("UPDATE tickets SET status='open',channel=? WHERE guild=? AND id=? AND status='creating'",(channel,guild,ticket_id))[1]==1


def mark_failed(guild,ticket_id):
    write("UPDATE tickets SET status='failed' WHERE guild=? AND id=? AND status='creating'",(guild,ticket_id))


def claim_ticket(guild,ticket_id,claimer):
    return write("UPDATE tickets SET claimer=? WHERE guild=? AND id=? AND status='open' AND (claimer IS NULL OR claimer=?)",
                 (claimer,guild,ticket_id,claimer))[1]==1


def finish_ticket(guild,ticket_id,status,reviewer,reason,transcript):
    if status not in ("closed","accepted","declined"):
        raise ValueError("Invalid ticket status")
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("SELECT kind,status FROM tickets WHERE guild=? AND id=?",(guild,ticket_id)).fetchone()
        if not row or row["status"]!="open" or (status in ("accepted","declined") and row["kind"]=="support"):
            return False
        conn.execute("UPDATE tickets SET status=?,reviewer=?,reviewed=?,resolution=?,transcript=? WHERE guild=? AND id=?",
                     (status,reviewer,int(time.time()),reason,transcript,guild,ticket_id))
        return True


def active_tryout(guild,ticket):
    rows=read("SELECT * FROM tryouts WHERE guild=? AND ticket=? AND status='scheduled'",(guild,ticket))
    return rows[0] if rows else None


def schedule_tryout(guild,ticket,starts,details,actor,now):
    if not now<starts<=now+366*86400:
        raise ValueError("Choose a future date within one year.")
    with closing(connect()) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("SELECT * FROM tickets WHERE guild=? AND id=? AND status='open'",(guild,ticket)).fetchone()
        if not row or row["kind"] not in ("r6","cs2") or row["opener"]==actor:
            return None
        conn.execute("UPDATE tryouts SET status='superseded' WHERE guild=? AND ticket=? AND status='scheduled'",(guild,ticket))
        return conn.execute("INSERT INTO tryouts(guild,ticket,starts,details,scheduler,created) VALUES(?,?,?,?,?,?)",
                            (guild,ticket,starts,details,actor,now)).lastrowid


def tryout_record(guild,attempt):
    rows=read("""SELECT a.*,t.kind,t.opener,t.channel,t.status AS ticket_status FROM tryouts a
                 JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket WHERE a.guild=? AND a.id=?""",(guild,attempt))
    return rows[0] if rows else None


def save_tryout_evaluation(guild,attempt,evaluator,verdict,notes,now,assigned=False):
    if verdict not in ("ready","hold","decline") or not 1<=len(notes)<=1000:
        return False
    with closing(connect()) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        row=conn.execute("""SELECT a.*,t.opener,t.status AS ticket_status FROM tryouts a
            JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket WHERE a.guild=? AND a.id=?""",(guild,attempt)).fetchone()
        if not row or row["status"]!="scheduled" or row["ticket_status"]!="open" or row["starts"]>now or row["opener"]==evaluator:
            return False
        if assigned and not conn.execute("SELECT 1 FROM tryout_evaluators WHERE guild=? AND attempt=? AND evaluator=?",(guild,attempt,evaluator)).fetchone():
            return False
        conn.execute("INSERT OR REPLACE INTO tryout_evaluations VALUES(?,?,?,?,?,?)",(guild,attempt,evaluator,verdict,notes,now))
        return True


def register_tickets(bot,guild_id,staff_names,category_key,channel_key,raw_inventory):
    mentions=discord.AllowedMentions.none()
    lock=asyncio.Lock()
    view_registered=False
    categories={"active":"OEC SUPPORT TICKETS","archive":"OEC SUPPORT ARCHIVE"}
    category_names={"active":"🎫・SUPPORT BAY","archive":"📁・SUPPORT ARCHIVE"}

    def in_guild(interaction):
        return interaction.guild_id==guild_id and isinstance(interaction.user,discord.Member) and not interaction.user.bot

    def staff_roles(guild):
        found=[]
        for name in sorted(staff_names):
            roles=[r for r in guild.roles if r.name==name]
            if len(roles)!=1 or roles[0].managed:
                return None
            found.append(roles[0])
        return found

    def is_staff(member):
        if not isinstance(member,discord.Member) or member.bot or member.guild.id!=guild_id:
            return False
        if member.guild_permissions.administrator:
            return True
        counts=Counter(r.name for r in member.guild.roles)
        return any(r.name in staff_names and counts[r.name]==1 and not r.managed for r in member.roles)

    async def deny(interaction,message):
        if interaction.response.is_done():
            await interaction.followup.send(message,ephemeral=True,allowed_mentions=mentions)
        else:
            await interaction.response.send_message(message,ephemeral=True,allowed_mentions=mentions)

    def staff_overwrites(guild,roles):
        base={guild.default_role:discord.PermissionOverwrite(view_channel=False,connect=False),
              guild.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,
                   attach_files=True,embed_links=True,manage_channels=True,manage_roles=True)}
        for role in roles:
            base[role]=discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,
                                                    attach_files=True,embed_links=True,create_public_threads=False,
                                                    create_private_threads=False,send_messages_in_threads=False)
        return base

    def ticket_overwrites(guild,roles,opener,closed=False):
        base=staff_overwrites(guild,roles)
        if opener is not None:
            base[opener]=discord.PermissionOverwrite(view_channel=True,send_messages=not closed,
                read_message_history=True,attach_files=not closed,embed_links=not closed,
                create_public_threads=False,create_private_threads=False,send_messages_in_threads=False)
        return base

    def allowed_private(channel,opener_id=None):
        guild=channel.guild
        if not guild.me or guild.default_role.permissions.administrator or channel.permissions_for(guild.default_role).view_channel:
            return False
        roles=staff_roles(guild)
        if roles is None:
            return False
        staff_ids={r.id for r in roles}
        for role in guild.roles:
            if role.is_default() or role.id in staff_ids or role.permissions.administrator or role.is_bot_managed():
                continue
            if channel.permissions_for(role).view_channel:
                return False
        for target,ow in channel.overwrites.items():
            if ow.view_channel is not True:
                continue
            if isinstance(target,discord.Member):
                if target.id!=opener_id and target.id!=guild.me.id and not is_staff(target):
                    return False
            elif not isinstance(target,discord.Role):
                return False
        for member in guild.members:
            if not member.bot and member.id!=opener_id and not is_staff(member) and channel.permissions_for(member).view_channel:
                return False
        perms=channel.permissions_for(guild.me)
        return perms.view_channel and perms.send_messages and perms.read_message_history

    async def delivery_category(guild,config,kind):
        try:
            category=await guild.fetch_channel(config["active_category" if kind=="active" else "archive_category"])
        except (discord.HTTPException,discord.InvalidData):
            return None
        if not isinstance(category,discord.CategoryChannel) or category_key(category.name)!=categories[kind] or not allowed_private(category):
            return None
        return category

    def public_panel_embed():
        embed=discord.Embed(title="🛰️ ORBITAL ESPORTS | Support & Recruitment",
            description="Open a private ticket with OEC staff or submit an application to one of our competitive divisions.",color=0x4389EA)
        embed.add_field(name="🎫 General support",value="Questions, server assistance or community concerns.",inline=False)
        embed.add_field(name="🔴 R6 application",value="Apply for the Rainbow Six Siege competitive roster.",inline=False)
        embed.add_field(name="🔵 CS2 application",value="Apply for the Counter-Strike 2 competitive roster.",inline=False)
        embed.add_field(name="🔒 Privacy",value="Only you, designated OEC staff and administrators can access your ticket. Staff review applications; no team role is automatically assigned. Do not submit passwords or sensitive personal information.",inline=False)
        embed.set_footer(text="Orbital Command • Support Bay")
        return embed

    def valid_panel(interaction):
        if not in_guild(interaction):
            return False
        config=get_config(guild_id)
        return bool(config and interaction.channel_id==config["panel_channel"] and interaction.message and interaction.message.id==config["panel_message"])

    class IntakeModal(discord.ui.Modal):
        def __init__(self,kind):
            super().__init__(title=TICKET_TYPES[kind],timeout=300)
            self.kind=kind
            if kind=="support":
                self.title_field=discord.ui.TextInput(label="Subject",max_length=80,placeholder="What do you need help with?")
                self.details=discord.ui.TextInput(label="Describe your request",style=discord.TextStyle.paragraph,max_length=1200)
                self.add_item(self.title_field)
                self.add_item(self.details)
            else:
                self.username=discord.ui.TextInput(label="In-game username",max_length=80)
                self.rank=discord.ui.TextInput(label="Current rank / skill level",max_length=100)
                self.availability=discord.ui.TextInput(label="Availability / timezone",max_length=150)
                self.experience=discord.ui.TextInput(label="Competitive experience and why OEC?",style=discord.TextStyle.paragraph,max_length=1000)
                for item in (self.username,self.rank,self.availability,self.experience):
                    self.add_item(item)

        async def on_submit(self,interaction:discord.Interaction):
            if not in_guild(interaction):
                return await deny(interaction,"OEC only.")
            config=get_config(guild_id)
            if not config or interaction.channel_id!=config["panel_channel"]:
                return await deny(interaction,"Open the current support panel to submit.")
            if self.kind=="support":
                title=self.title_field.value.strip()
                submission=self.details.value.strip()
            else:
                title=self.username.value.strip()
                submission=f"In-game name: {title}\nRank: {self.rank.value.strip()}\nAvailability: {self.availability.value.strip()}\nExperience / interest: {self.experience.value.strip()}"
            if not title or not submission:
                return await deny(interaction,"Please complete the required fields.")
            await interaction.response.defer(ephemeral=True)
            await create_ticket(interaction,self.kind,title,submission)

    class IntakePanel(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        async def open_intake(self,interaction,kind):
            if not valid_panel(interaction):
                return await deny(interaction,"This is not the current OEC support panel.")
            await interaction.response.send_modal(IntakeModal(kind))

        @discord.ui.button(label="Open Support Ticket",emoji="🎫",style=discord.ButtonStyle.primary,custom_id="oec:ticket:open:support")
        async def support(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_intake(interaction,"support")

        @discord.ui.button(label="Apply for R6",emoji="🔴",style=discord.ButtonStyle.secondary,custom_id="oec:ticket:open:r6")
        async def r6(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_intake(interaction,"r6")

        @discord.ui.button(label="Apply for CS2",emoji="🔵",style=discord.ButtonStyle.secondary,custom_id="oec:ticket:open:cs2")
        async def cs2(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.open_intake(interaction,"cs2")

    def current_ticket(interaction):
        if not in_guild(interaction) or not isinstance(interaction.channel,discord.TextChannel):
            return None
        rows=read("SELECT * FROM tickets WHERE guild=? AND channel=?",(guild_id,interaction.channel_id))
        return rows[0] if rows else None

    async def review_access(interaction, *, allow_support_self_close=False):
        ticket=current_ticket(interaction)
        if not ticket:
            await deny(interaction,"Manage a recorded ticket from inside its channel.")
            return None
        own_ticket=interaction.user.id==ticket["opener"]
        self_close=allow_support_self_close and own_ticket and ticket["kind"]=="support"
        if not self_close and not is_staff(interaction.user):
            await deny(interaction,"Only OEC staff can manage this ticket. Members can close their own general support tickets.")
            return None
        if ticket["status"]!="open":
            await deny(interaction,"This ticket is already closed or unavailable.")
            return None
        if own_ticket and not self_close:
            await deny(interaction,"A different staff member must review your own ticket.")
            return None
        if not allowed_private(interaction.channel,ticket["opener"]):
            await deny(interaction,"Ticket permissions are not private. Ask an administrator to review them.")
            return None
        return ticket

    async def tryout_access(interaction,owner=None):
        if owner is not None and interaction.user.id!=owner:
            await deny(interaction,"This private menu belongs to another reviewer.")
            return None
        ticket=await review_access(interaction)
        if not ticket:
            return None
        if ticket["kind"] not in ("r6","cs2"):
            await deny(interaction,"Tryouts are available only in competitive applications.")
            return None
        return ticket

    def eligible_evaluator(member,team):
        if not isinstance(member,discord.Member) or member.bot or member.guild.id!=guild_id:
            return False
        roles=[r for r in member.guild.roles if r.name==f"{team} Team"]
        if len(roles)!=1 or roles[0].managed or roles[0] not in member.roles:
            return False
        position=roster_position(guild_id,team,member.id)
        if position is not None:
            return position in ("captain","coach")
        captains=[r for r in member.guild.roles if r.name=="Team Captain"]
        return len(captains)==1 and not captains[0].managed and captains[0] in member.roles

    def tryout_is_open(attempt):
        return bool(attempt and attempt["status"]=="scheduled" and attempt["ticket_status"]=="open")

    def tryout_embed(attempt,title="🛰️ Tryout Scheduled"):
        embed=discord.Embed(title=f"{title} | {attempt['kind'].upper()}",
            description=f"Application #{attempt['ticket']} • Tryout #{attempt['id']}",color=0x4389EA)
        embed.add_field(name="Time",value=f"<t:{attempt['starts']}:F>\n<t:{attempt['starts']}:R>",inline=False)
        embed.add_field(name="Details",value=attempt["details"],inline=False)
        embed.set_footer(text="Orbital Esports • Recruitment")
        return embed

    async def notify_tryout_evaluators(guild,attempt_id,notice,reminder=False):
        attempt=tryout_record(guild_id,attempt_id)
        if not attempt:
            return
        rows=read("SELECT evaluator FROM tryout_evaluators WHERE guild=? AND attempt=?",(guild_id,attempt_id))
        for row in rows:
            try:
                member=await guild.fetch_member(row["evaluator"])
                if not eligible_evaluator(member,attempt["kind"].upper()):
                    continue
                if reminder:
                    await member.send(embed=tryout_embed(attempt,notice),allowed_mentions=mentions)
                else:
                    await member.send(f"{attempt['kind'].upper()} tryout #{attempt_id}: {notice}",allowed_mentions=mentions)
            except discord.HTTPException:
                log.warning("OEC tryout evaluator notification failed for attempt %s",attempt_id)

    class TryoutScheduleModal(discord.ui.Modal):
        def __init__(self,owner,ticket):
            super().__init__(title=f"{ticket['kind'].upper()} | Schedule tryout",timeout=300)
            self.owner,self.ticket=owner,ticket["id"]
            self.starts=discord.ui.TextInput(label="Date & time (Central)",placeholder="YYYY-MM-DD HH:MM",max_length=50)
            self.details=discord.ui.TextInput(label="Tryout location / instructions",style=discord.TextStyle.paragraph,max_length=700)
            self.add_item(self.starts)
            self.add_item(self.details)
            self.submitted=False

        async def on_submit(self,interaction:discord.Interaction):
            ticket=await tryout_access(interaction,self.owner)
            if not ticket or ticket["id"]!=self.ticket or self.submitted:
                return
            try:
                starts=parse_start(self.starts.value)
                if not int(time.time())<starts<=int(time.time())+366*86400:
                    raise ValueError()
            except (ValueError,OverflowError):
                return await deny(interaction,"Use a future Central date/time within one year (YYYY-MM-DD HH:MM); avoid ambiguous DST times.")
            details=self.details.value.strip()
            if not details:
                return await deny(interaction,"Provide tryout instructions.")
            self.submitted=True
            await interaction.response.defer(ephemeral=True)
            async with lock:
                previous=active_tryout(guild_id,self.ticket)
                try:
                    attempt_id=schedule_tryout(guild_id,self.ticket,starts,details,interaction.user.id,int(time.time()))
                except ValueError:
                    return await deny(interaction,"The selected start is no longer in the future.")
                if not attempt_id:
                    return await deny(interaction,"Application is no longer open.")
                attempt=tryout_record(guild_id,attempt_id)
                if previous:
                    await notify_tryout_evaluators(interaction.guild,previous["id"],"This session was rescheduled. Wait for a new evaluator invitation.")
                if not allowed_private(interaction.channel,ticket["opener"]):
                    return await deny(interaction,"Tryout saved, but the channel is no longer verified private. Staff should notify the applicant.")
                try:
                    await interaction.channel.send(embed=tryout_embed(attempt),allowed_mentions=mentions)
                except discord.HTTPException:
                    return await deny(interaction,"Tryout saved, but announcement failed. Notify the applicant privately.")
            await interaction.followup.send(f"Tryout #{attempt_id} scheduled. Any earlier tryout was superseded; nominate evaluators for this session.",ephemeral=True)

    class TryoutEvaluationModal(discord.ui.Modal):
        def __init__(self,owner,attempt,assigned=False):
            super().__init__(title=f"{attempt['kind'].upper()} | Tryout evaluation",timeout=300)
            self.owner,self.attempt,self.assigned=owner,attempt["id"],assigned
            self.verdict=discord.ui.TextInput(label="Recommendation: ready / hold / decline",max_length=7)
            self.notes=discord.ui.TextInput(label="Private evaluation notes",style=discord.TextStyle.paragraph,max_length=1000)
            self.add_item(self.verdict)
            self.add_item(self.notes)
            self.submitted=False

        async def on_submit(self,interaction:discord.Interaction):
            if interaction.user.id!=self.owner or self.submitted:
                return await deny(interaction,"This evaluation form is unavailable.")
            attempt=tryout_record(guild_id,self.attempt)
            if not tryout_is_open(attempt) or attempt["starts"]>int(time.time()):
                return await deny(interaction,"Tryout must be open and started before an evaluation can be recorded.")
            if self.assigned:
                if interaction.guild_id is not None:
                    return await deny(interaction,"Open the evaluator form from your direct message.")
            else:
                ticket=await tryout_access(interaction,self.owner)
                if not ticket or ticket["id"]!=attempt["ticket"]:
                    return
            verdict=self.verdict.value.strip().lower()
            notes=self.notes.value.strip()
            if verdict not in ("ready","hold","decline") or not notes:
                return await deny(interaction,"Use ready, hold or decline and enter evaluation notes.")
            self.submitted=True
            await interaction.response.defer(ephemeral=True)
            if self.assigned:
                guild=bot.get_guild(guild_id)
                try:
                    member=await guild.fetch_member(self.owner) if guild else None
                except discord.HTTPException:
                    member=None
                if not eligible_evaluator(member,attempt["kind"].upper()):
                    return await deny(interaction,"Your designated captain/coach eligibility could not be verified.")
            async with lock:
                saved=save_tryout_evaluation(guild_id,self.attempt,self.owner,verdict,notes,int(time.time()),self.assigned)
            await interaction.followup.send("Evaluation saved privately for OEC staff. This is not an application decision." if saved else "Tryout is no longer eligible. Evaluation not saved.",ephemeral=True,allowed_mentions=mentions)

    class EvaluatorDMView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="Submit Evaluation",emoji="📋",style=discord.ButtonStyle.primary,custom_id="oec:tryout:evaluate")
        async def evaluate(self,interaction:discord.Interaction,button:discord.ui.Button):
            if interaction.guild_id is not None or not interaction.message:
                return await deny(interaction,"Use the private evaluator invitation.")
            rows=read("SELECT * FROM tryout_evaluators WHERE guild=? AND evaluator=? AND dm_channel=? AND dm_message=?",
                      (guild_id,interaction.user.id,interaction.channel_id,interaction.message.id))
            if len(rows)!=1:
                return await deny(interaction,"This evaluator invitation is invalid or was replaced.")
            attempt=tryout_record(guild_id,rows[0]["attempt"])
            guild=bot.get_guild(guild_id)
            member=guild.get_member(interaction.user.id) if guild else None
            if not tryout_is_open(attempt) or attempt["opener"]==interaction.user.id or not eligible_evaluator(member,attempt["kind"].upper()):
                return await deny(interaction,"This tryout or your evaluator eligibility is no longer active.")
            if attempt["starts"]>int(time.time()):
                return await deny(interaction,"You can submit an evaluation after the tryout starts.")
            await interaction.response.send_modal(TryoutEvaluationModal(interaction.user.id,attempt,assigned=True))

    class EvaluatorSelect(discord.ui.View):
        def __init__(self,ticket,attempt,owner):
            super().__init__(timeout=300)
            self.ticket,self.attempt,self.owner=ticket["id"],attempt["id"],owner
            self.member=None
            self.submitted=False

        async def interaction_check(self,interaction):
            ticket=await tryout_access(interaction,self.owner)
            return bool(ticket and ticket["id"]==self.ticket and not self.submitted)

        @discord.ui.select(cls=discord.ui.UserSelect,placeholder="Select this team's captain or coach",min_values=1,max_values=1,row=0)
        async def pick(self,interaction:discord.Interaction,select:discord.ui.UserSelect):
            member=select.values[0]
            ticket=current_ticket(interaction)
            if member.id==ticket["opener"] or not eligible_evaluator(member,ticket["kind"].upper()):
                return await deny(interaction,"Select a captain or coach of this division, not the applicant.")
            self.member=member.id
            self.confirm.disabled=False
            await interaction.response.edit_message(content=f"Send a private tryout invitation to <@{member.id}>? They receive the tryout time, applicant and instructions, but no ticket access.",view=self,allowed_mentions=mentions)

        @discord.ui.button(label="Send Evaluator Invitation",style=discord.ButtonStyle.primary,disabled=True,row=1)
        async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
            if self.submitted or self.member is None:
                return await deny(interaction,"Choose an evaluator first.")
            self.submitted=True
            await interaction.response.defer(ephemeral=True)
            async with lock:
                attempt=tryout_record(guild_id,self.attempt)
                if not tryout_is_open(attempt) or attempt["ticket"]!=self.ticket or attempt["opener"]==self.member:
                    return await deny(interaction,"Tryout is no longer active.")
                assigned=read("SELECT evaluator FROM tryout_evaluators WHERE guild=? AND attempt=?",(guild_id,self.attempt))
                if any(row["evaluator"]==self.member for row in assigned):
                    return await deny(interaction,"This evaluator already has an invitation for the current tryout.")
                if len(assigned)>=5:
                    return await deny(interaction,"This tryout already has five assigned evaluators.")
                try:
                    member=await interaction.guild.fetch_member(self.member)
                    if not eligible_evaluator(member,attempt["kind"].upper()):
                        return await deny(interaction,"Member is no longer an eligible captain or coach.")
                    embed=tryout_embed(attempt,"📋 Evaluator Invitation")
                    embed.add_field(name="Applicant",value=f"<@{attempt['opener']}>",inline=False)
                    embed.add_field(name="Your assignment",value="Attend the tryout and submit a private evaluation afterward. This does not grant ticket access.",inline=False)
                    message=await member.send(embed=embed,view=EvaluatorDMView(),allowed_mentions=mentions)
                except discord.HTTPException:
                    return await deny(interaction,"The evaluator could not be reached by DM. No assignment recorded; select another or collect a staff evaluation.")
                write("INSERT OR REPLACE INTO tryout_evaluators VALUES(?,?,?,?,?,?)",
                      (guild_id,self.attempt,self.member,int(time.time()),message.channel.id,message.id))
            await interaction.followup.send("Private evaluator invitation sent.",ephemeral=True)

    class CancelTryoutModal(discord.ui.Modal):
        def __init__(self,owner,attempt):
            super().__init__(title="Cancel tryout",timeout=300)
            self.owner,self.attempt=owner,attempt["id"]
            self.reason=discord.ui.TextInput(label="Cancellation reason",max_length=500,style=discord.TextStyle.paragraph)
            self.add_item(self.reason)
            self.submitted=False

        async def on_submit(self,interaction:discord.Interaction):
            ticket=await tryout_access(interaction,self.owner)
            if not ticket or self.submitted:
                return
            reason=self.reason.value.strip()
            if not reason:
                return await deny(interaction,"Provide a cancellation reason.")
            self.submitted=True
            await interaction.response.defer(ephemeral=True)
            async with lock:
                changed=write("UPDATE tryouts SET status='cancelled' WHERE guild=? AND id=? AND ticket=? AND status='scheduled'",
                              (guild_id,self.attempt,ticket["id"]))[1]
                if not changed:
                    return await deny(interaction,"Tryout is no longer active.")
                await notify_tryout_evaluators(interaction.guild,self.attempt,"This tryout was cancelled.")
                try:
                    if not allowed_private(interaction.channel,ticket["opener"]):
                        return await deny(interaction,"Tryout cancelled; channel privacy unavailable. Notify the applicant privately.")
                    await interaction.channel.send(embed=discord.Embed(title="❌ Tryout cancelled",description=reason,color=0xD84A4A),allowed_mentions=mentions)
                except discord.HTTPException:
                    return await deny(interaction,"Tryout cancelled, but announcement failed. Notify the applicant privately.")
            await interaction.followup.send("Tryout cancelled; the application remains open.",ephemeral=True)

    class TryoutMenu(discord.ui.View):
        def __init__(self,ticket,owner):
            super().__init__(timeout=600)
            self.ticket,self.owner=ticket["id"],owner

        async def interaction_check(self,interaction):
            ticket=await tryout_access(interaction,self.owner)
            return bool(ticket and ticket["id"]==self.ticket)

        @discord.ui.button(label="Schedule / Reschedule",emoji="📅",style=discord.ButtonStyle.primary,row=0)
        async def schedule(self,interaction:discord.Interaction,button:discord.ui.Button):
            await interaction.response.send_modal(TryoutScheduleModal(self.owner,current_ticket(interaction)))

        @discord.ui.button(label="Assign Evaluator",emoji="🎧",style=discord.ButtonStyle.secondary,row=0)
        async def assign(self,interaction:discord.Interaction,button:discord.ui.Button):
            attempt=active_tryout(guild_id,self.ticket)
            if not attempt:
                return await deny(interaction,"Schedule the tryout first.")
            await interaction.response.send_message("Select a captain or coach from this division to receive a private evaluation invitation.",
                view=EvaluatorSelect(current_ticket(interaction),attempt,self.owner),ephemeral=True)

        @discord.ui.button(label="Record Evaluation",emoji="⭐",style=discord.ButtonStyle.success,row=1)
        async def evaluate(self,interaction:discord.Interaction,button:discord.ui.Button):
            attempt=active_tryout(guild_id,self.ticket)
            if not attempt or attempt["starts"]>int(time.time()):
                return await deny(interaction,"Schedule the tryout and wait until it starts before recording an evaluation.")
            await interaction.response.send_modal(TryoutEvaluationModal(self.owner,tryout_record(guild_id,attempt["id"])))

        @discord.ui.button(label="View Evaluations",emoji="📋",style=discord.ButtonStyle.secondary,row=1)
        async def history(self,interaction:discord.Interaction,button:discord.ui.Button):
            rows=read("""SELECT e.*,a.status FROM tryout_evaluations e JOIN tryouts a ON a.guild=e.guild AND a.id=e.attempt
                WHERE a.guild=? AND a.ticket=? ORDER BY e.updated DESC LIMIT 5""",(guild_id,self.ticket))
            embed=discord.Embed(title="Private tryout evaluations",description="Recommendations only; a staff member must still decide the application.",color=0x4389EA)
            for row in rows:
                embed.add_field(name=f"Tryout #{row['attempt']} · {row['status']} · {row['verdict'].title()}",
                    value=f"<@{row['evaluator']}> · <t:{row['updated']}:f>\n{row['notes'][:900]}",inline=False)
            if not rows:
                embed.add_field(name="Evaluations",value="None recorded.",inline=False)
            await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=mentions)

        @discord.ui.button(label="Cancel Tryout",emoji="❌",style=discord.ButtonStyle.danger,row=2)
        async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
            attempt=active_tryout(guild_id,self.ticket)
            if not attempt:
                return await deny(interaction,"No active tryout to cancel.")
            await interaction.response.send_modal(CancelTryoutModal(self.owner,attempt))

    async def open_tryout_menu(interaction):
        ticket=await tryout_access(interaction)
        if not ticket:
            return
        attempt=active_tryout(guild_id,ticket["id"])
        description=f"Tryout #{attempt['id']} · <t:{attempt['starts']}:F>" if attempt else "No active tryout scheduled."
        embed=discord.Embed(title=f"🛰️ {ticket['kind'].upper()} | Tryout Management",description=description,color=0x4389EA)
        embed.set_footer(text="Staff-only menu • Evaluations are private")
        await interaction.response.send_message(embed=embed,view=TryoutMenu(ticket,interaction.user.id),ephemeral=True,allowed_mentions=mentions)

    class TryoutEntryView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="Manage Tryout",emoji="🎯",style=discord.ButtonStyle.primary,custom_id="oec:tryout:manage")
        async def manage(self,interaction:discord.Interaction,button:discord.ui.Button):
            await open_tryout_menu(interaction)

    async def accepted_roster_access(interaction,owner=None):
        ticket=current_ticket(interaction)
        if (not ticket or (owner is not None and owner!=interaction.user.id) or
                ticket["kind"] not in ("r6","cs2") or ticket["status"]!="accepted" or
                interaction.user.id==ticket["opener"] or not interaction.user.guild_permissions.administrator or
                not allowed_private(interaction.channel,ticket["opener"])):
            await deny(interaction,"Only another OEC administrator can assign an accepted applicant from their private ticket.")
            return None
        return ticket

    class RosterApprovalConfirm(discord.ui.View):
        def __init__(self,owner,ticket):
            super().__init__(timeout=300)
            self.owner,self.ticket=owner,ticket["id"]
            self.submitted=False

        @discord.ui.button(label="Confirm Add as Player",emoji="✅",style=discord.ButtonStyle.success)
        async def confirm(self,interaction:discord.Interaction,button:discord.ui.Button):
            ticket=await accepted_roster_access(interaction,self.owner)
            if not ticket or ticket["id"]!=self.ticket or self.submitted:
                return
            member=interaction.guild.get_member(ticket["opener"])
            command=bot.tree.get_command("team_roster_add")
            if not member or member.bot or not command:
                return await deny(interaction,"Applicant is not available in the server roster. No role assigned.")
            self.submitted=True
            # Reuse the established roster role safety and administrator checks.
            await command.callback(interaction,ticket["kind"].upper(),member,"player")

        @discord.ui.button(label="Cancel",style=discord.ButtonStyle.secondary)
        async def cancel(self,interaction:discord.Interaction,button:discord.ui.Button):
            if interaction.user.id!=self.owner or self.submitted:
                return await deny(interaction,"This confirmation is unavailable.")
            self.submitted=True
            await interaction.response.edit_message(content="Roster assignment cancelled.",view=None)

    class AcceptedRosterView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="Assign to Roster",emoji="🎖️",style=discord.ButtonStyle.success,custom_id="oec:tryout:roster")
        async def assign(self,interaction:discord.Interaction,button:discord.ui.Button):
            ticket=await accepted_roster_access(interaction)
            if not ticket:
                return
            await interaction.response.send_message(f"Add <@{ticket['opener']}> to the **{ticket['kind'].upper()}** roster as a **Player**? Only that team role will be assigned.",
                view=RosterApprovalConfirm(interaction.user.id,ticket),ephemeral=True,allowed_mentions=mentions)

    class ResolutionModal(discord.ui.Modal):
        def __init__(self,status):
            super().__init__(title=f"Ticket | {status.title()}",timeout=300)
            self.status=status
            self.reason=discord.ui.TextInput(label="Reason / review notes",style=discord.TextStyle.paragraph,max_length=500)
            self.add_item(self.reason)

        async def on_submit(self,interaction:discord.Interaction):
            ticket=await review_access(interaction,allow_support_self_close=self.status=="closed")
            if not ticket:
                return
            await resolve_ticket(interaction,ticket,self.status,self.reason.value.strip())

    class TicketPanel(discord.ui.View):
        def __init__(self,application=True):
            super().__init__(timeout=None)
            if not application:
                self.remove_item(self.accept)
                self.remove_item(self.decline)
                self.remove_item(self.tryout)

        @discord.ui.button(label="Manage Tryout",emoji="🎯",style=discord.ButtonStyle.primary,row=1,custom_id="oec:ticket:tryout")
        async def tryout(self,interaction:discord.Interaction,button:discord.ui.Button):
            await open_tryout_menu(interaction)

        @discord.ui.button(label="Claim",style=discord.ButtonStyle.primary,custom_id="oec:ticket:claim")
        async def claim(self,interaction:discord.Interaction,button:discord.ui.Button):
            await claim_action(interaction)

        @discord.ui.button(label="Accept",style=discord.ButtonStyle.success,custom_id="oec:ticket:accept")
        async def accept(self,interaction:discord.Interaction,button:discord.ui.Button):
            ticket=await review_access(interaction)
            if ticket and ticket["kind"]!="support":
                await interaction.response.send_modal(ResolutionModal("accepted"))
            elif ticket:
                await deny(interaction,"General support tickets cannot be accepted as applications.")

        @discord.ui.button(label="Decline",style=discord.ButtonStyle.danger,custom_id="oec:ticket:decline")
        async def decline(self,interaction:discord.Interaction,button:discord.ui.Button):
            ticket=await review_access(interaction)
            if ticket and ticket["kind"]!="support":
                await interaction.response.send_modal(ResolutionModal("declined"))
            elif ticket:
                await deny(interaction,"General support tickets cannot be declined as applications.")

        @discord.ui.button(label="Close",style=discord.ButtonStyle.secondary,custom_id="oec:ticket:close")
        async def close(self,interaction:discord.Interaction,button:discord.ui.Button):
            if await review_access(interaction,allow_support_self_close=True):
                await interaction.response.send_modal(ResolutionModal("closed"))

    async def create_ticket(interaction,kind,title,submission):
        guild=interaction.guild
        async with lock:
            config=get_config(guild_id)
            roles=staff_roles(guild)
            if not config or roles is None or not guild.me:
                return await deny(interaction,"Support is not configured, or staff roles need review.")
            category=await delivery_category(guild,config,"active")
            if not category or not guild.me.guild_permissions.manage_channels or not guild.me.guild_permissions.manage_roles:
                return await deny(interaction,"The private ticket category or bot permissions need administrator review.")
            ticket_id,error=reserve_ticket(guild_id,kind,interaction.user.id,title,submission,int(time.time()))
            if error:
                return await deny(interaction,error)
            try:
                channel=await guild.create_text_channel(f"{kind}-{ticket_id:04d}",category=category,
                    topic=f"Private OEC {TICKET_TYPES[kind]} ticket #{ticket_id}",overwrites=ticket_overwrites(guild,roles,interaction.user),
                    reason=f"OEC private ticket #{ticket_id}")
            except discord.HTTPException as error:
                mark_failed(guild_id,ticket_id)
                return await deny(interaction,f"Could not create the ticket (Discord code {error.code}). Contact staff.")
            open_ticket(guild_id,ticket_id,channel.id)
            if not allowed_private(channel,interaction.user.id):
                log.warning("OEC ticket %s needs privacy verification; no submission posted",ticket_id)
                return await deny(interaction,f"Ticket #{ticket_id} was created but its privacy check failed. Staff must verify it before details are posted.")
            embed=discord.Embed(title=f"🎫 {TICKET_TYPES[kind]} #{ticket_id}",description="OEC staff will review your request here.",color=0x4389EA)
            embed.add_field(name="Submitted by",value=interaction.user.mention,inline=False)
            embed.add_field(name="Subject",value=discord.utils.escape_markdown(title),inline=False)
            # Discord embed field maximum is 1024; preserve full form in consecutive fields.
            for i in range(0,len(submission),900):
                embed.add_field(name="Submission" if i==0 else "Submission continued",value=submission[i:i+900],inline=False)
            embed.set_footer(text="Private ticket • Staff can claim • You can close your own support ticket" if kind=="support" else "Private ticket • Staff controls below • No team role is automatically assigned")
            try:
                await channel.send(embed=embed,view=TicketPanel(application=kind!="support"),allowed_mentions=mentions)
            except discord.HTTPException:
                return await deny(interaction,f"Created {channel.mention}, but the panel could not be posted. Your submission was saved; contact staff.")
            await interaction.followup.send(f"Your private ticket is ready: {channel.mention}",ephemeral=True,allowed_mentions=mentions)

    async def claim_action(interaction):
        ticket=await review_access(interaction)
        if not ticket:
            return
        if not claim_ticket(guild_id,ticket["id"],interaction.user.id):
            return await deny(interaction,"Already claimed by another reviewer, or closed.")
        if ticket["kind"] in ("r6","cs2"):
            await interaction.response.send_message(f"Ticket #{ticket['id']} claimed by {interaction.user.mention}.",view=TryoutEntryView(),allowed_mentions=mentions)
        else:
            await interaction.response.send_message(f"Ticket #{ticket['id']} claimed by {interaction.user.mention}.",allowed_mentions=mentions)

    async def collect_transcript(channel,ticket,reason,status,reviewer):
        lines=[f"OEC ticket #{ticket['id']} | {ticket['kind']} | {status}",
               f"Applicant/member: {ticket['opener']} | Reviewer: {reviewer} | Created: {ticket['created']}",
               f"Subject: {ticket['title']}","Submission:",ticket["submission"],f"Resolution: {reason}","\nMessage history:"]
        messages=[message async for message in channel.history(limit=TRANSCRIPT_LIMIT+1)]
        if len(messages)>TRANSCRIPT_LIMIT:
            lines.append(f"[Older messages omitted: transcript includes the latest {TRANSCRIPT_LIMIT} messages.]")
            messages=messages[:TRANSCRIPT_LIMIT]
        for message in reversed(messages):
            lines.append(f"{message.created_at.isoformat()} | {message.author} ({message.author.id}) | message {message.id}")
            if message.content:
                lines.append(message.content)
            for embed in message.embeds:
                if embed.title:
                    lines.append(f"[Embed] {embed.title}")
                if embed.description:
                    lines.append(embed.description)
                for field in embed.fields:
                    lines.append(f"{field.name}: {field.value}")
            for attachment in message.attachments:
                lines.append(f"[Attachment: {attachment.filename}, {attachment.size} bytes — original remains in Discord]")
        out="\n".join(lines)
        encoded=out.encode("utf-8")
        if len(encoded)>TRANSCRIPT_BYTES:
            out=encoded[:TRANSCRIPT_BYTES].decode("utf-8",errors="ignore")+"\n[Transcript truncated to 256 KB.]"
        return out

    async def resolve_ticket(interaction,ticket,status,reason):
        if not reason:
            return await deny(interaction,"Provide review or closure notes.")
        if ticket["kind"]=="support" and status!="closed":
            return await deny(interaction,"This is not an application.")
        await interaction.response.defer(ephemeral=True)
        async with lock:
            latest=get_ticket(guild_id,ticket["id"])
            if not latest or latest["status"]!="open":
                return await deny(interaction,"This ticket has already been resolved.")
            guild=interaction.guild
            channel=interaction.channel
            roles=staff_roles(guild)
            if roles is None or not allowed_private(channel,ticket["opener"]):
                return await deny(interaction,"Ticket permissions require administrator review. No changes made.")
            opener=guild.get_member(ticket["opener"])
            if opener is None:
                try:
                    opener=await guild.fetch_member(ticket["opener"])
                except discord.NotFound:
                    opener=None
                except discord.HTTPException:
                    return await deny(interaction,"Could not verify the ticket opener. No changes made.")
            config=get_config(guild_id)
            archive=await delivery_category(guild,config,"archive") if config else None
            # If the archive is full or missing, lock in place; never delete tickets.
            kwargs={"overwrites":ticket_overwrites(guild,roles,opener,closed=True),"reason":f"OEC ticket #{ticket['id']} {status}"}
            if archive and len(archive.channels)<49:
                kwargs.update(category=archive,sync_permissions=False)
            try:
                updated=await channel.edit(**kwargs)
                channel=updated or channel
            except discord.HTTPException as error:
                return await deny(interaction,f"Could not lock ticket (Discord code {error.code}). No resolution recorded.")
            if not allowed_private(channel,ticket["opener"]):
                return await deny(interaction,"Ticket access changed unexpectedly. Staff must review before recording a resolution.")
            transcript=None
            try:
                transcript=await collect_transcript(channel,ticket,reason,status,interaction.user.id)
            except discord.HTTPException:
                log.warning("OEC ticket %s transcript could not be collected",ticket["id"])
            if not finish_ticket(guild_id,ticket["id"],status,interaction.user.id,reason,transcript):
                return await deny(interaction,"Ticket was locked but the record could not be finalized. Check ticket history.")
            embed=discord.Embed(title=f"Ticket #{ticket['id']} · {status.title()}",description=reason,color=0x46A66C if status=="accepted" else 0x64748B)
            if ticket["kind"]!="support":
                embed.set_footer(text="Application decision only. No roster roles were changed.")
            try:
                if status=="accepted" and ticket["kind"] in ("r6","cs2"):
                    await channel.send(embed=embed,view=AcceptedRosterView(),allowed_mentions=mentions)
                else:
                    await channel.send(embed=embed,allowed_mentions=mentions)
            except discord.HTTPException:
                pass
            await interaction.followup.send(f"Ticket #{ticket['id']} {status}. Ticket locked for regular members. "+("Transcript saved." if transcript else "Transcript unavailable; ask staff to retry with /ticket_transcript."),ephemeral=True)

    @bot.tree.command(name="setup_support",description="Create the OEC support panel and private ticket and archive categories")
    @app_commands.default_permissions(administrator=True)
    async def setup_support(interaction:discord.Interaction):
        if not in_guild(interaction) or not interaction.permissions.administrator:
            return await deny(interaction,"Only OEC administrators can set up support.")
        guild=interaction.guild
        roles=staff_roles(guild)
        if roles is None or not guild.me or guild.default_role.permissions.administrator or not (guild.me.guild_permissions.manage_channels and guild.me.guild_permissions.manage_roles):
            return await deny(interaction,"Expected unique OEC staff roles, safe @everyone permissions, and bot Manage Channels/Manage Roles.")
        await interaction.response.defer(ephemeral=True)
        async with lock:
            try:
                inventory=raw_inventory(await guild._state.http.get_all_guild_channels(guild_id))
            except (discord.HTTPException,AttributeError,ValueError,TypeError,KeyError):
                return await deny(interaction,"Unable to verify complete channel inventory. No changes made.")
            missions=[r for r in inventory if r[2]==4 and category_key(r[3])=="START HERE"]
            active=[r for r in inventory if r[2]==4 and category_key(r[3])==categories["active"]]
            archive=[r for r in inventory if r[2]==4 and category_key(r[3])==categories["archive"]]
            if len(missions)!=1 or len(active)>1 or len(archive)>1:
                return await deny(interaction,"Mission Control or support categories are missing/ambiguous. No changes made.")
            panels=[r for r in inventory if r[1]==missions[0][0] and channel_key(r[3])=="support"]
            if len(panels)>1 or (panels and panels[0][2]!=0):
                return await deny(interaction,"Support panel channel is ambiguous. No changes made.")
            try:
                mission=await guild.fetch_channel(missions[0][0])
                active_cat=await guild.fetch_channel(active[0][0]) if active else None
                archive_cat=await guild.fetch_channel(archive[0][0]) if archive else None
                panel=await guild.fetch_channel(panels[0][0]) if panels else None
            except (discord.HTTPException,discord.InvalidData):
                return await deny(interaction,"Could not verify support categories. No changes made.")
            if any(cat and (not isinstance(cat,discord.CategoryChannel) or not allowed_private(cat)) for cat in (active_cat,archive_cat)):
                return await deny(interaction,"Existing support category permissions are unsafe or changed. No changes made.")
            if not isinstance(mission,discord.CategoryChannel) or panel and (not isinstance(panel,discord.TextChannel) or panel.category_id!=mission.id):
                return await deny(interaction,"The support landing channel changed during verification.")
            if panel:
                perms=panel.permissions_for(guild.me)
                everyone=panel.permissions_for(guild.default_role)
                if not (perms.view_channel and perms.send_messages and perms.embed_links and perms.read_message_history and everyone.view_channel and everyone.read_message_history):
                    return await deny(interaction,"Existing support landing channel permissions need review. No changes made.")
            try:
                if active_cat is None:
                    active_cat=await guild.create_category(category_names["active"],overwrites=staff_overwrites(guild,roles),reason="OEC support ticket category")
                if archive_cat is None:
                    archive_cat=await guild.create_category(category_names["archive"],overwrites=staff_overwrites(guild,roles),reason="OEC support archive")
                if panel is None:
                    panel=await guild.create_text_channel("📨・support",category=mission,overwrites={
                        guild.default_role:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=False,create_public_threads=False,create_private_threads=False,send_messages_in_threads=False),
                        guild.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,embed_links=True,manage_channels=True,manage_roles=True)},
                        reason="OEC support and applications landing channel")
                previous=get_config(guild_id)
                previous_id=previous["panel_message"] if previous and previous["panel_channel"]==panel.id else None
                message=None
                if previous_id:
                    try:
                        candidate=await panel.fetch_message(previous_id)
                        if candidate.author.id==bot.user.id:
                            message=await candidate.edit(embed=public_panel_embed(),view=IntakePanel(),allowed_mentions=mentions)
                    except discord.NotFound:
                        pass
                if message is None:
                    message=await panel.send(embed=public_panel_embed(),view=IntakePanel(),allowed_mentions=mentions)
                write("INSERT OR REPLACE INTO support_config VALUES(?,?,?,?,?)",(guild_id,panel.id,active_cat.id,archive_cat.id,message.id))
            except discord.HTTPException as error:
                return await deny(interaction,f"Support setup stopped (Discord code {error.code}). Existing channels were not deleted. Rerun after reviewing permissions.")
            await interaction.followup.send(f"Support panel ready in {panel.mention}. New tickets use the private Support Bay; closed tickets move to the private Support Archive when space allows.",ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="ticket_claim",description="Claim the current private support or application ticket")
    async def ticket_claim(interaction:discord.Interaction):
        await claim_action(interaction)

    @bot.tree.command(name="ticket_close",description="Close and archive the current ticket with a transcript")
    async def ticket_close(interaction:discord.Interaction,reason:str):
        ticket=await review_access(interaction,allow_support_self_close=True)
        if ticket:
            await resolve_ticket(interaction,ticket,"closed",reason.strip()[:500])

    @bot.tree.command(name="application_decide",description="Record the decision on the current R6 or CS2 team application")
    async def application_decide(interaction:discord.Interaction,outcome:Literal["accepted","declined"],reason:str):
        ticket=await review_access(interaction)
        if ticket:
            await resolve_ticket(interaction,ticket,outcome,reason.strip()[:500])

    @bot.tree.command(name="ticket_queue",description="View private OEC support and application ticket history")
    async def ticket_queue(interaction:discord.Interaction,status:Literal["open","closed","accepted","declined","failed","creating"]="open"):
        if not in_guild(interaction) or not is_staff(interaction.user):
            return await deny(interaction,"OEC staff only.")
        rows=read("SELECT id,kind,opener,channel,claimer,status FROM tickets WHERE guild=? AND status=? ORDER BY id DESC LIMIT 25",(guild_id,status))
        lines=[f"#{row['id']} · {TICKET_TYPES[row['kind']]} · "+(f"<#{row['channel']}>" if row["channel"] else "channel unavailable")+
               (f" · claimed by <@{row['claimer']}>" if row["claimer"] else "") for row in rows]
        await interaction.response.send_message("\n".join(lines) or "No matching tickets.",ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="ticket_info",description="Privately view the saved submission and status for an OEC ticket")
    async def ticket_info(interaction:discord.Interaction,ticket_id:int):
        if not in_guild(interaction) or not is_staff(interaction.user):
            return await deny(interaction,"OEC staff only.")
        ticket=get_ticket(guild_id,ticket_id)
        if not ticket:
            return await deny(interaction,"Ticket not found.")
        embed=discord.Embed(title=f"Ticket #{ticket_id} · {TICKET_TYPES[ticket['kind']]} · {ticket['status']}",description=discord.utils.escape_markdown(ticket["title"]),color=0x4389EA)
        embed.add_field(name="Member",value=f"<@{ticket['opener']}>",inline=False)
        for i in range(0,len(ticket["submission"]),900):
            embed.add_field(name="Submission" if i==0 else "Submission continued",value=ticket["submission"][i:i+900],inline=False)
        if ticket["resolution"]:
            embed.add_field(name="Resolution",value=ticket["resolution"],inline=False)
        await interaction.response.send_message(embed=embed,ephemeral=True,allowed_mentions=mentions)

    @bot.tree.command(name="ticket_recover",description="Recover or release an interrupted ticket creation after verification")
    @app_commands.default_permissions(administrator=True)
    async def ticket_recover(interaction:discord.Interaction,ticket_id:int):
        if not in_guild(interaction) or not interaction.permissions.administrator:
            return await deny(interaction,"OEC administrators only.")
        await interaction.response.defer(ephemeral=True)
        async with lock:
            ticket=get_ticket(guild_id,ticket_id)
            if not ticket or ticket["status"]!="creating" or int(time.time())-ticket["created"]<300:
                return await deny(interaction,"Only interrupted creations at least five minutes old can be recovered.")
            config=get_config(guild_id)
            if not config:
                return await deny(interaction,"Support is not configured.")
            try:
                inventory=raw_inventory(await interaction.guild._state.http.get_all_guild_channels(guild_id))
                matches=[row for row in inventory if row[3]==f"{ticket['kind']}-{ticket_id:04d}"]
                if not matches:
                    mark_failed(guild_id,ticket_id)
                    return await deny(interaction,"No matching Discord channel exists. Ticket marked failed; member can submit again.")
                if len(matches)!=1 or matches[0][2]!=0 or matches[0][1]!=config["active_category"]:
                    return await deny(interaction,"Matching channel is ambiguous or outside Support Bay. No changes made.")
                channel=await interaction.guild.fetch_channel(matches[0][0])
            except (discord.HTTPException,discord.InvalidData,AttributeError,ValueError,TypeError,KeyError):
                return await deny(interaction,"Channel inventory unavailable. No changes made.")
            if not isinstance(channel,discord.TextChannel) or not allowed_private(channel,ticket["opener"]):
                return await deny(interaction,"Recovered channel privacy could not be verified. No changes made.")
            if open_ticket(guild_id,ticket_id,channel.id):
                await interaction.followup.send(f"Recovered ticket #{ticket_id}: {channel.mention}. View the original form with /ticket_info.",ephemeral=True,allowed_mentions=mentions)
            else:
                await deny(interaction,"Ticket state changed. No further changes made.")

    @bot.tree.command(name="ticket_transcript",description="Privately download a closed ticket transcript")
    async def ticket_transcript(interaction:discord.Interaction,ticket_id:int):
        if not in_guild(interaction) or not is_staff(interaction.user):
            return await deny(interaction,"OEC staff only.")
        ticket=get_ticket(guild_id,ticket_id)
        if not ticket or ticket["status"] not in ("closed","accepted","declined"):
            return await deny(interaction,"No closed ticket with that ID.")
        if interaction.user.id==ticket["opener"] and not interaction.permissions.administrator:
            return await deny(interaction,"Another staff member must retrieve the transcript of your own ticket.")
        await interaction.response.defer(ephemeral=True)
        transcript=ticket["transcript"]
        if not transcript:
            try:
                channel=await interaction.guild.fetch_channel(ticket["channel"])
                if not isinstance(channel,discord.TextChannel) or not allowed_private(channel,ticket["opener"]):
                    return await deny(interaction,"Original ticket channel is unavailable or no longer private.")
                transcript=await collect_transcript(channel,ticket,ticket["resolution"],ticket["status"],ticket["reviewer"])
                write("UPDATE tickets SET transcript=? WHERE guild=? AND id=? AND transcript IS NULL",(transcript,guild_id,ticket_id))
            except (discord.HTTPException,discord.InvalidData,TypeError):
                return await deny(interaction,"Transcript unavailable; the original channel may be inaccessible.")
        await interaction.followup.send("Private ticket transcript — do not share outside authorized staff.",file=discord.File(BytesIO(transcript.encode("utf-8")),filename=f"oec-ticket-{ticket_id:04d}.txt"),ephemeral=True)

    @tasks.loop(minutes=5)
    async def tryout_reminders():
        guild=bot.get_guild(guild_id)
        if not guild or guild.unavailable or not bot.is_ready():
            return
        try:
            now=int(time.time())
            rows=read("""SELECT a.id FROM tryouts a JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket
                WHERE a.guild=? AND a.status='scheduled' AND a.reminded=0 AND t.status='open'
                AND a.starts>? AND a.starts<=? ORDER BY a.starts LIMIT 20""",(guild_id,now,now+3600))
            for row in rows:
                async with lock:
                    attempt=tryout_record(guild_id,row["id"])
                    if not tryout_is_open(attempt) or attempt["reminded"] or attempt["starts"]<=int(time.time()):
                        continue
                    try:
                        channel=await guild.fetch_channel(attempt["channel"])
                        if not isinstance(channel,discord.TextChannel) or not allowed_private(channel,attempt["opener"]):
                            continue
                        await channel.send(content=f"<@{attempt['opener']}>",embed=tryout_embed(attempt,"⏰ Tryout Reminder"),
                            allowed_mentions=discord.AllowedMentions(users=[discord.Object(id=attempt["opener"])],roles=False,everyone=False,replied_user=False))
                        write("UPDATE tryouts SET reminded=1 WHERE guild=? AND id=?",(guild_id,attempt["id"]))
                        await notify_tryout_evaluators(guild,attempt["id"],"⏰ Tryout Reminder",reminder=True)
                    except (discord.HTTPException,discord.InvalidData):
                        log.warning("OEC tryout reminder failed for %s",attempt["id"])
        except Exception:
            log.exception("OEC tryout reminder check failed")

    @bot.listen("on_ready")
    async def register_views():
        nonlocal view_registered
        if not view_registered:
            bot.add_view(IntakePanel())
            bot.add_view(TicketPanel())
            bot.add_view(TryoutEntryView())
            bot.add_view(EvaluatorDMView())
            bot.add_view(AcceptedRosterView())
            view_registered=True
        if not tryout_reminders.is_running():
            tryout_reminders.start()
