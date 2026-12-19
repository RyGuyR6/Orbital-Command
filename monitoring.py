"""Staff-only operational logs: Discord audit events, GitHub commits, and inactivity."""
import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime,timedelta,timezone
from io import BytesIO
from pathlib import Path
from urllib.request import Request,urlopen
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks

log=logging.getLogger("orbital-command.monitoring")
CENTRAL=ZoneInfo("America/Chicago")
REPO="RyGuyR6/Orbital-Command"
SHA_RE=re.compile(r"^[0-9a-f]{40}$")
NAMES={"audit-log":"🛡️・audit-log","bot-updates":"🚀・bot-updates","inactivity-log":"💤・inactivity-log"}
INACTIVE_DAYS=30
AUDIT_SKIP=frozenset()


def db_path():
    return Path(os.getenv("OEC_MONITOR_DB") or str(Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")/"monitoring.sqlite3"))


def connect():
    p=db_path();p.parent.mkdir(parents=True,exist_ok=True)
    conn=sqlite3.connect(p,timeout=5)
    conn.row_factory=sqlite3.Row
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS monitor_state(guild INTEGER NOT NULL,key TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(guild,key));
        CREATE TABLE IF NOT EXISTS observed_activity(guild INTEGER NOT NULL,member INTEGER NOT NULL,last_seen INTEGER NOT NULL,PRIMARY KEY(guild,member));
        CREATE TABLE IF NOT EXISTS audit_seen(guild INTEGER NOT NULL,entry INTEGER NOT NULL,posted INTEGER NOT NULL,PRIMARY KEY(guild,entry));
    """)
    return conn


def read(sql,params=()):
    with closing(connect()) as conn:
        return conn.execute(sql,params).fetchall()


def write(sql,params=()):
    with closing(connect()) as conn,conn:
        return conn.execute(sql,params).rowcount


def state(guild,key,default=None):
    rows=read("SELECT value FROM monitor_state WHERE guild=? AND key=?",(guild,key))
    return rows[0]["value"] if rows else default


def put(guild,key,value):
    write("INSERT OR REPLACE INTO monitor_state VALUES(?,?,?)",(guild,key,str(value)))


def next_monday(now):
    local=datetime.fromtimestamp(now,CENTRAL)
    monday=(local-timedelta(days=local.weekday())).replace(hour=10,minute=10,second=0,microsecond=0)
    if monday<=local:
        monday+=timedelta(days=7)
    return int(monday.timestamp())


def recent_monday(now):
    return int((datetime.fromtimestamp(next_monday(now),CENTRAL)-timedelta(days=7)).timestamp())


def enable_monitor(guild,now):
    with closing(connect()) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        defaults={"enabled":"1","activity_started":str(now),"audit_cursor":str(discord.utils.time_snowflake(datetime.fromtimestamp(now,timezone.utc),high=True)),
                  "next_inactivity":str(next_monday(now))}
        for key,value in defaults.items():
            conn.execute("INSERT OR IGNORE INTO monitor_state VALUES(?,?,?)",(guild,key,value))


def observe(guild,member,now):
    write("""INSERT INTO observed_activity VALUES(?,?,?)
        ON CONFLICT(guild,member) DO UPDATE SET last_seen=MAX(last_seen,excluded.last_seen)""",(guild,member,now))


def inactive_members(members,activity,started,now,days=INACTIVE_DAYS):
    cutoff=now-days*86400
    result=[]
    for member in members:
        if member.bot or member.pending:
            continue
        joined=int(member.joined_at.timestamp()) if member.joined_at else started
        last=max(started,joined,activity.get(member.id,0))
        if last<=cutoff:
            result.append((member,last))
    return sorted(result,key=lambda pair:(pair[1],pair[0].id))


def fetch_commits():
    req=Request(f"https://api.github.com/repos/{REPO}/commits?sha=main&per_page=30",
        headers={"Accept":"application/vnd.github+json","User-Agent":"OEC-Orbital-Command","X-GitHub-Api-Version":"2022-11-28"})
    with urlopen(req,timeout=10) as response:
        raw=json.loads(response.read(2_000_000))
    if not isinstance(raw,list) or not raw:
        raise ValueError("Invalid GitHub response")
    rows=[]
    for item in raw:
        sha=item.get("sha","")
        if not SHA_RE.fullmatch(sha):
            raise ValueError("Invalid GitHub commit SHA")
        message=str(item.get("commit",{}).get("message","No message")).splitlines()
        rows.append((sha,(message[0] if message else "No message")[:220]))
    return rows


def new_commits(rows,previous):
    if not previous:
        return [],False
    for i,(sha,_) in enumerate(rows):
        if sha==previous:
            return rows[:i],False
    return rows,True


def register_monitoring(bot,guild_id,staff_names,category_key,channel_key,raw_inventory):
    mentions=discord.AllowedMentions.none()
    setup_lock=asyncio.Lock()
    update_lock=asyncio.Lock()
    audit_lock=asyncio.Lock()
    report_lock=asyncio.Lock()
    enabled=False
    recent_activity={}

    def staff_roles(guild):
        roles=[]
        for name in sorted(staff_names):
            matches=[r for r in guild.roles if r.name==name]
            if len(matches)!=1 or matches[0].managed:
                return None
            roles.append(matches[0])
        return roles

    def is_staff(member):
        if not isinstance(member,discord.Member) or member.bot or member.guild.id!=guild_id:
            return False
        if member.guild_permissions.administrator:
            return True
        counts=Counter(r.name for r in member.guild.roles)
        return any(r.name in staff_names and counts[r.name]==1 and not r.managed for r in member.roles)

    def private_channel(channel):
        if not isinstance(channel,discord.TextChannel) or not channel.guild.me:
            return False
        guild=channel.guild
        roles=staff_roles(guild)
        if roles is None or guild.default_role.permissions.administrator or channel.permissions_for(guild.default_role).view_channel:
            return False
        allowed={r.id for r in roles}
        for role in guild.roles:
            if role.is_default() or role.permissions.administrator or role.id in allowed or role.is_bot_managed():
                continue
            if channel.permissions_for(role).view_channel:
                return False
        for member in guild.members:
            if not member.bot and not is_staff(member) and channel.permissions_for(member).view_channel:
                return False
        for target,ow in channel.overwrites.items():
            if ow.view_channel is not True:
                continue
            if isinstance(target,discord.Member):
                if target.id!=guild.me.id and not is_staff(target):
                    return False
            elif not isinstance(target,discord.Role):
                return False
        p=channel.permissions_for(guild.me)
        return p.view_channel and p.send_messages and p.embed_links and p.read_message_history

    def log_channel(guild,logical):
        cats=[c for c in guild.categories if category_key(c.name)=="OEC STAFF"]
        if len(cats)!=1:
            return None
        found=[c for c in guild.channels if channel_key(c.name)==logical]
        if len(found)!=1 or not isinstance(found[0],discord.TextChannel) or found[0].category_id!=cats[0].id:
            return None
        return found[0] if private_channel(found[0]) else None

    async def deny(interaction,message):
        if interaction.response.is_done():
            await interaction.followup.send(message,ephemeral=True,allowed_mentions=mentions)
        else:
            await interaction.response.send_message(message,ephemeral=True,allowed_mentions=mentions)

    async def send_unique(channel,embed,marker,attachment=None):
        if not private_channel(channel):
            return False
        async for message in channel.history(limit=100):
            if bot.user and message.author.id==bot.user.id and any(e.footer.text==marker for e in message.embeds):
                return True
        if not private_channel(channel):
            return False
        if attachment:
            await channel.send(embed=embed,file=attachment,allowed_mentions=mentions)
        else:
            await channel.send(embed=embed,allowed_mentions=mentions)
        return True

    async def record_audit(guild,entry):
        if entry.action.name in AUDIT_SKIP:
            return True
        if read("SELECT 1 FROM audit_seen WHERE guild=? AND entry=?",(guild_id,entry.id)):
            return True
        channel=log_channel(guild,"audit-log")
        if not channel:
            return False
        actor=getattr(entry,"user_id",None)
        # Some Discord audit entries omit target_id; discord.py may raise while resolving target.
        # Preserve the entry itself and its raw ID (if available), so backfill can advance.
        try:
            target=getattr(entry,"target",None)
        except (TypeError,AttributeError,ValueError,KeyError):
            target=None
        target_id=getattr(target,"id",None) or getattr(entry,"_target_id",None)
        target_label=getattr(target,"name",None)
        embed=discord.Embed(title="🛡️ "+entry.action.name.replace("_"," ").title(),color=0x4389EA,timestamp=entry.created_at)
        embed.add_field(name="Actor",value=f"<@{actor}> · {actor}" if actor else "Unavailable",inline=False)
        if target_id:
            label=discord.utils.escape_markdown(str(target_label)[:120])+" · " if target_label else ""
            embed.add_field(name="Target",value=label+str(target_id),inline=False)
        else:
            embed.add_field(name="Target",value="Unavailable",inline=False)
        # Do not copy arbitrary audit reasons, message text, or raw changed values.
        if entry.action.name in ("role_update","channel_update","overwrite_update","member_role_update","guild_update","member_update"):
            try:
                fields=[str(key) for key,value in entry.after]
                if fields:
                    embed.add_field(name="Changed fields",value=", ".join(fields)[:800],inline=False)
            except (TypeError,AttributeError,ValueError,KeyError):
                pass
        embed.set_footer(text=f"Discord audit entry · {entry.id}")
        if not private_channel(channel):
            return False
        await channel.send(embed=embed,allowed_mentions=mentions)
        write("INSERT OR IGNORE INTO audit_seen VALUES(?,?,?)",(guild_id,entry.id,int(time.time())))
        return True

    @bot.listen("on_audit_log_entry_create")
    async def live_audit(entry):
        if not enabled or entry.guild.id!=guild_id:
            return
        try:
            async with audit_lock:
                if entry.id<=int(state(guild_id,"audit_cursor","0")):
                    return
                await record_audit(entry.guild,entry)
        except Exception:
            log.exception("OEC audit event delivery failed; backfill will retry")

    @tasks.loop(minutes=5)
    async def audit_backfill():
        if not enabled or not bot.is_ready():
            return
        guild=bot.get_guild(guild_id)
        if not guild or guild.unavailable or not guild.me or not guild.me.guild_permissions.view_audit_log or not log_channel(guild,"audit-log"):
            return
        try:
            async with audit_lock:
                cursor=int(state(guild_id,"audit_cursor","0"))
                async for entry in guild.audit_logs(limit=100,after=discord.Object(id=cursor),oldest_first=True):
                    if not await record_audit(guild,entry):
                        break
                    put(guild_id,"audit_cursor",entry.id)
        except (discord.HTTPException,discord.InvalidData):
            log.warning("OEC audit backfill could not access Discord audit entries")
        except Exception:
            log.exception("OEC audit backfill failed")

    def record_activity(member,now=None):
        if not enabled or member.guild.id!=guild_id or member.bot or member.pending:
            return
        now=int(time.time()) if now is None else now
        if now-recent_activity.get(member.id,0)<60:
            return
        observe(guild_id,member.id,now)
        recent_activity[member.id]=now

    @bot.listen("on_message")
    async def observe_message(message):
        if enabled and message.guild and message.guild.id==guild_id and isinstance(message.author,discord.Member):
            try:
                record_activity(message.author)
            except Exception:
                log.exception("OEC activity timestamp could not be saved")

    @bot.listen("on_voice_state_update")
    async def observe_voice(member,before,after):
        if not enabled or member.guild.id!=guild_id or before.channel==after.channel:
            return
        afk=member.guild.afk_channel
        if (before.channel and before.channel!=afk) or (after.channel and after.channel!=afk):
            try:
                record_activity(member)
            except Exception:
                log.exception("OEC voice activity could not be saved")

    def sample_voice(guild):
        now=int(time.time())
        for member in guild.members:
            if member.voice and member.voice.channel and member.voice.channel!=guild.afk_channel:
                record_activity(member,now)

    @tasks.loop(minutes=5)
    async def activity_tick():
        guild=bot.get_guild(guild_id)
        if not enabled or not guild or guild.unavailable or not bot.is_ready():
            return
        try:
            sample_voice(guild)
            due=int(state(guild_id,"next_inactivity","0"))
            now=int(time.time())
            if due>now:
                return
            async with report_lock:
                channel=log_channel(guild,"inactivity-log")
                if not channel:
                    return
                due=int(state(guild_id,"next_inactivity","0"))
                if due>now:
                    return
                anchor=recent_monday(now)
                started=int(state(guild_id,"activity_started",str(now)))
                members=[m async for m in guild.fetch_members(limit=None)]
                if guild.member_count is not None and len(members)!=guild.member_count:
                    log.warning("OEC inactivity report skipped: incomplete live membership")
                    return
                activity={r["member"]:r["last_seen"] for r in read("SELECT member,last_seen FROM observed_activity WHERE guild=?",(guild_id,))}
                inactive=inactive_members(members,activity,started,now)
                marker=f"Orbital Command • Inactivity period {anchor}"
                embed=discord.Embed(title="💤 Weekly Inactivity Review",description=f"**{len(inactive)}** members with no observed activity for at least **{INACTIVE_DAYS} days**.",color=0x64748B)
                if now-started<INACTIVE_DAYS*86400:
                    embed.add_field(name="Monitoring baseline",value=f"Tracking began <t:{started}:d>. No existing member can qualify before <t:{started+INACTIVE_DAYS*86400}:d>.",inline=False)
                if inactive:
                    lines=[f"<@{m.id}> · <t:{last}:R>" for m,last in inactive[:20]]
                    embed.add_field(name="Members to review",value="\n".join(lines)[:1000],inline=False)
                else:
                    embed.add_field(name="Members to review",value="None qualify from observed data.",inline=False)
                embed.add_field(name="What counts",value="Server messages or non-AFK voice connection activity. Offline periods and pre-setup history are not observable. This is a review list, not proof of inactivity.",inline=False)
                embed.set_footer(text=marker)
                attachment=None
                if len(inactive)>20:
                    report="\n".join(f"{m.name} ({m.id}) — last observed/baseline {datetime.fromtimestamp(last,timezone.utc).isoformat()}" for m,last in inactive)
                    attachment=discord.File(BytesIO(report.encode()),filename="oec-inactivity-review.txt")
                if await send_unique(channel,embed,marker,attachment):
                    put(guild_id,"next_inactivity",next_monday(now))
        except Exception:
            log.exception("OEC inactivity report failed; retry next check")

    async def publish_deployment(guild,channel):
        sha=os.getenv("RAILWAY_GIT_COMMIT_SHA","").lower()
        if not SHA_RE.fullmatch(sha) or state(guild_id,"deployment_sha")==sha:
            return
        message=os.getenv("RAILWAY_GIT_COMMIT_MESSAGE","").splitlines()
        marker=f"Orbital Command • Deployed commit {sha}"
        embed=discord.Embed(title="🚀 Orbital Command Online",description=discord.utils.escape_markdown((message[0] if message else "GitHub deployment")[:500]),color=0x46A66C)
        embed.add_field(name="Commit",value=f"[{sha[:8]}](https://github.com/{REPO}/commit/{sha})",inline=True)
        embed.add_field(name="Branch",value=discord.utils.escape_markdown(os.getenv("RAILWAY_GIT_BRANCH","main")[:80]),inline=True)
        embed.add_field(name="Status",value="Bot connected and ready",inline=False)
        embed.set_footer(text=marker)
        if await send_unique(channel,embed,marker):
            put(guild_id,"deployment_sha",sha)

    async def publish_commits(guild,channel):
        rows=await asyncio.to_thread(fetch_commits)
        head=rows[0][0]
        previous=state(guild_id,"github_head")
        if previous is None:
            # Start following new commits instead of dumping historical updates.
            put(guild_id,"github_head",head)
            return
        changes,gap=new_commits(rows,previous)
        if not changes:
            return
        embed=discord.Embed(title=f"📡 GitHub Update | {len(changes)} new commit(s)"+(" (latest window)" if gap else ""),color=0x4389EA)
        lines=[f"[{sha[:8]}](https://github.com/{REPO}/commit/{sha}) · {discord.utils.escape_markdown(message)}" for sha,message in changes[:12]]
        embed.description="\n".join(lines)[:3600]
        if len(changes)>12 or gap:
            embed.add_field(name="More commits",value=f"Showing up to 12 from the latest window. [View full history](https://github.com/{REPO}/commits/main/).",inline=False)
        embed.add_field(name="Status",value="GitHub activity; deployment success is reported separately.",inline=False)
        marker=f"Orbital Command • GitHub head {head}"
        embed.set_footer(text=marker)
        if await send_unique(channel,embed,marker):
            put(guild_id,"github_head",head)

    async def sync_updates(guild):
        channel=log_channel(guild,"bot-updates")
        if not enabled or not channel:
            return
        async with update_lock:
            try:
                await publish_deployment(guild,channel)
            except Exception:
                log.exception("OEC deployment announcement failed")
            try:
                await publish_commits(guild,channel)
            except Exception:
                log.warning("OEC public GitHub commit check failed; will retry",exc_info=True)

    @tasks.loop(minutes=15)
    async def update_tick():
        guild=bot.get_guild(guild_id)
        if not guild or guild.unavailable or not bot.is_ready():
            return
        await sync_updates(guild)

    @bot.tree.command(name="setup_monitoring_logs",description="Create private audit, bot update and weekly inactivity log channels")
    @app_commands.default_permissions(administrator=True)
    async def setup_monitoring_logs(interaction:discord.Interaction):
        nonlocal enabled
        if interaction.guild_id!=guild_id or not is_staff(interaction.user) or not interaction.user.guild_permissions.administrator:
            return await deny(interaction,"OEC administrators only.")
        await interaction.response.defer(ephemeral=True)
        guild=interaction.guild
        async with setup_lock:
            roles=staff_roles(guild)
            if roles is None or not guild.me or not guild.me.guild_permissions.manage_channels or not guild.me.guild_permissions.manage_roles:
                return await deny(interaction,"Verify staff roles and the bot's Manage Channels and Manage Roles permissions.")
            if not guild.me.guild_permissions.view_audit_log:
                return await deny(interaction,"Orbital Command requires View Audit Log to enable monitoring.")
            try:
                inventory=raw_inventory(await guild._state.http.get_all_guild_channels(guild.id))
                categories=[row for row in inventory if row[2]==4 and category_key(row[3])=="OEC STAFF"]
                if len(categories)!=1:
                    return await deny(interaction,"Expected one Command Deck category. No channels changed.")
                parent=categories[0][0]
                category=await guild.fetch_channel(parent)
                if not isinstance(category,discord.CategoryChannel):
                    return await deny(interaction,"Could not verify Command Deck.")
                plans=[]
                for logical,name in NAMES.items():
                    found=[r for r in inventory if channel_key(r[3])==logical]
                    if len(found)>1 or (found and (found[0][1]!=parent or found[0][2]!=0)):
                        return await deny(interaction,f"{logical} is duplicated, misplaced, or not text. No channels changed.")
                    channel=await guild.fetch_channel(found[0][0]) if found else None
                    if channel and (channel.category_id!=parent or not private_channel(channel)):
                        return await deny(interaction,f"{logical} is not verified private. No channels changed.")
                    plans.append((logical,name,channel))
                overwrites={guild.default_role:discord.PermissionOverwrite(view_channel=False),
                    guild.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,embed_links=True,attach_files=True,read_message_history=True)}
                for role in roles:
                    overwrites[role]=discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=False,
                        create_public_threads=False,create_private_threads=False,send_messages_in_threads=False)
                destinations={}
                for logical,name,channel in plans:
                    if channel is None:
                        channel=await guild.create_text_channel(name,category=category,overwrites=overwrites,reason="OEC private operational monitoring")
                    if not private_channel(channel):
                        return await deny(interaction,"A channel was created but privacy verification failed. Monitoring not enabled.")
                    destinations[logical]=channel
                enable_monitor(guild_id,int(time.time()))
                enabled=True
                # The notice makes the scope and baseline clear without collecting content.
                channel=destinations["inactivity-log"]
                marker="Orbital Command • Inactivity monitoring notice"
                embed=discord.Embed(title="💤 Inactivity monitoring enabled",description="Weekly review: members with no observed server messages or non-AFK voice connection activity for 30 days.",color=0x64748B)
                embed.add_field(name="Privacy",value="Only last-observed timestamps and member IDs are stored. No message content, DMs, audio or automatic punishments. Pre-setup and offline history are not known.",inline=False)
                embed.add_field(name="Started",value=f"<t:{int(state(guild_id,'activity_started'))}:F>",inline=False)
                embed.set_footer(text=marker)
                await send_unique(channel,embed,marker)
                for key,title,description in (
                    ("audit-log","🛡️ Audit logging enabled","Records new Discord audit actions from setup onward: actor, target, action and changed field names. No message content or arbitrary audit reasons are copied."),
                    ("bot-updates","🚀 Bot update monitoring enabled","Checks new commits on the public main branch approximately every 15 minutes. Successful GitHub-triggered bot startups are announced separately; earlier commit history is not replayed.")):
                    marker=f"Orbital Command • {key} monitoring notice"
                    notice=discord.Embed(title=title,description=description,color=0x4389EA)
                    notice.set_footer(text=marker)
                    await send_unique(destinations[key],notice,marker)
            except (discord.HTTPException,discord.InvalidData,AttributeError,KeyError,TypeError,ValueError):
                log.exception("OEC monitoring setup could not verify channels")
                return await deny(interaction,"Monitoring setup failed or stopped. Existing channels were not deleted; retry after reviewing channel permissions.")
        await interaction.followup.send("Monitoring ready: "+", ".join(c.mention for c in destinations.values())+". No historical activity was inferred.",ephemeral=True,allowed_mentions=mentions)
        await sync_updates(guild)

    @bot.listen("on_ready")
    async def monitoring_ready():
        nonlocal enabled
        enabled=state(guild_id,"enabled")=="1"
        for task in (audit_backfill,activity_tick,update_tick):
            if not task.is_running():
                task.start()
