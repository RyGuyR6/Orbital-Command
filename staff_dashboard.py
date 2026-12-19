"""Read-only staff control panel; all operational data is returned ephemerally."""
import asyncio
import logging
import os
import re
import time
from collections import Counter
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import tasks

import tickets
import competitive
import security
import server_backups
import monitoring
from final_permissions_audit import RISK

log=logging.getLogger("orbital-command.staff-dashboard")
TITLE="🛰️ ORBITAL COMMAND | Staff Dashboard"
CHANNEL="staff-dashboard"
THEMED_CHANNEL="🎛️・staff-dashboard"
CENTRAL=ZoneInfo("America/Chicago")
BRIEF_TITLE="🛰️ ORBITAL COMMAND | Weekly Staff Briefing"


def weekly_anchor(now):
    """Most recent Monday 10 AM Central, respecting daylight saving time."""
    local=datetime.fromtimestamp(now,CENTRAL)
    monday=(local-timedelta(days=local.weekday())).replace(hour=10,minute=0,second=0,microsecond=0)
    if local<monday:
        monday-=timedelta(days=7)
    return int(monday.timestamp())


def shift_week(anchor,weeks):
    return int((datetime.fromtimestamp(anchor,CENTRAL)+timedelta(weeks=weeks)).timestamp())


def briefing_state(guild,now):
    tickets.write("""CREATE TABLE IF NOT EXISTS staff_weekly_briefing (
        guild INTEGER PRIMARY KEY,next_due INTEGER NOT NULL,last_posted INTEGER,last_message INTEGER)""")
    tickets.write("INSERT OR IGNORE INTO staff_weekly_briefing(guild,next_due) VALUES(?,?)",
                  (guild,shift_week(weekly_anchor(now),1)))
    return tickets.read("SELECT * FROM staff_weekly_briefing WHERE guild=?",(guild,))[0]


def mark_briefing(guild,anchor,message):
    tickets.write("UPDATE staff_weekly_briefing SET next_due=?,last_posted=?,last_message=? WHERE guild=? AND next_due<=?",
                  (shift_week(anchor,1),anchor,message,guild,anchor))


def membership_snapshot(guild,now,total):
    """One observed total per Central calendar date, no synthetic history."""
    if total is None:
        return
    day=datetime.fromtimestamp(now,CENTRAL).date().isoformat()
    tickets.write("""CREATE TABLE IF NOT EXISTS staff_member_daily (
        guild INTEGER NOT NULL,day TEXT NOT NULL,observed INTEGER NOT NULL,
        total INTEGER NOT NULL,PRIMARY KEY(guild,day))""")
    tickets.write("INSERT OR IGNORE INTO staff_member_daily VALUES(?,?,?,?)",(guild,day,now,total))
    cutoff=(datetime.fromtimestamp(now,CENTRAL).date()-timedelta(days=90)).isoformat()
    tickets.write("DELETE FROM staff_member_daily WHERE guild=? AND day<?",(guild,cutoff))


def membership_growth(guild,now,total):
    if total is None:
        return None
    membership_snapshot(guild,now,total)
    day=(datetime.fromtimestamp(now,CENTRAL).date()-timedelta(days=7)).isoformat()
    rows=tickets.read("SELECT observed,total FROM staff_member_daily WHERE guild=? AND day=?",(guild,day))
    if not rows:
        return None
    return total-rows[0]["total"],rows[0]["observed"]


def activity_summary(members,activity,started,now):
    eligible=[m for m in members if not m.bot and not m.pending]
    cutoff=now-monitoring.INACTIVE_DAYS*86400
    active=0
    for m in eligible:
        joined=int(m.joined_at.timestamp()) if m.joined_at else started
        last=activity.get(m.id,0)
        if cutoff<=last<=now and last>=max(started,joined):
            active+=1
    # The inactivity system uses <= at its threshold; exclude any last-seen
    # boundary activity from the inactive count so categories cannot overlap.
    inactive=sum(1 for m,last in monitoring.inactive_members(eligible,activity,started,now)
                 if not (cutoff<=activity.get(m.id,0)<=now and
                         activity.get(m.id,0)>=max(started,int(m.joined_at.timestamp()) if m.joined_at else started)))
    return active,inactive,len(eligible)-active-inactive


def role_health(roles,members,bot_member,staff_names):
    names=Counter(r.name for r in roles)
    by_name={r.name:r for r in roles if names[r.name]==1}
    expected=set(staff_names)|{"R6 Team","CS2 Team","Team Captain","Community Member","Content Creator",
        "CS2","R6","HELLDIVERS","Valorant","Zomboid"}
    missing=sum(1 for n in expected if n not in by_name or by_name[n].managed)
    privileged=sum(1 for r in roles if not r.managed and r.name not in staff_names and r.permissions.value&RISK)
    bots_admin=sum(1 for m in members if m.bot and m.guild_permissions.administrator)
    game_names=("CS2","R6","HELLDIVERS","Valorant","Zomboid")
    games=sum(1 for n in game_names if n not in by_name or by_name[n].managed or
              by_name[n].permissions.value or not bot_member or
              not bot_member.guild_permissions.manage_roles or by_name[n]>=bot_member.top_role)
    rosters={}
    for team in ("R6","CS2"):
        role=by_name.get(f"{team} Team")
        rosters[team]=None if role is None or role.managed else sum(
            1 for m in members if not m.bot and any(r.id==role.id for r in m.roles))
    return missing,privileged,bots_admin,games,rosters


def weekly_summary(guild,start,end,upcoming_from,upcoming_to):
    tr=tickets.read
    cr=competitive.read
    support_new=tr("SELECT COUNT(*) FROM tickets WHERE guild=? AND kind='support' AND created>=? AND created<? AND status NOT IN ('creating','failed')",(guild,start,end))[0][0]
    support_closed=tr("SELECT COUNT(*) FROM tickets WHERE guild=? AND kind='support' AND status='closed' AND reviewed>=? AND reviewed<?",(guild,start,end))[0][0]
    applications=tr("SELECT kind,COUNT(*) AS n FROM tickets WHERE guild=? AND kind IN ('r6','cs2') AND created>=? AND created<? AND status NOT IN ('creating','failed') GROUP BY kind",(guild,start,end))
    decisions=tr("SELECT kind,status,COUNT(*) AS n FROM tickets WHERE guild=? AND kind IN ('r6','cs2') AND status IN ('accepted','declined') AND reviewed>=? AND reviewed<? GROUP BY kind,status",(guild,start,end))
    open_rows=tr("SELECT kind,COUNT(*) AS n FROM tickets WHERE guild=? AND status='open' GROUP BY kind",(guild,))
    tryouts_created=tr("SELECT t.kind,COUNT(*) AS n FROM tryouts a JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket WHERE a.guild=? AND a.created>=? AND a.created<? GROUP BY t.kind",(guild,start,end))
    tryouts_upcoming=tr("SELECT t.kind,COUNT(*) AS n FROM tryouts a JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket WHERE a.guild=? AND a.status='scheduled' AND t.status='open' AND a.starts>=? AND a.starts<? GROUP BY t.kind",(guild,upcoming_from,upcoming_to))
    evaluations=tr("SELECT t.kind,COUNT(*) AS n FROM tryout_evaluations e JOIN tryouts a ON a.guild=e.guild AND a.id=e.attempt JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket WHERE e.guild=? AND e.updated>=? AND e.updated<? GROUP BY t.kind",(guild,start,end))
    pending=tr("""SELECT t.kind,COUNT(*) AS n FROM tryouts a JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket
        WHERE a.guild=? AND a.status='scheduled' AND t.status='open' AND a.starts<=?
        AND (NOT EXISTS(SELECT 1 FROM tryout_evaluations e WHERE e.guild=a.guild AND e.attempt=a.id)
        OR EXISTS(SELECT 1 FROM tryout_evaluators q WHERE q.guild=a.guild AND q.attempt=a.id
        AND NOT EXISTS(SELECT 1 FROM tryout_evaluations e WHERE e.guild=q.guild AND e.attempt=q.attempt AND e.evaluator=q.evaluator)))
        GROUP BY t.kind""",(guild,upcoming_from))
    results=cr("""SELECT team,COUNT(*) AS n,SUM(our_score>their_score) AS wins,
        SUM(our_score<their_score) AS losses,SUM(our_score=their_score) AS draws FROM results
        WHERE guild=? AND created>=? AND created<? GROUP BY team""",(guild,start,end))
    events=cr("SELECT team,kind,COUNT(*) AS n FROM events WHERE guild=? AND status='scheduled' AND starts>=? AND starts<? GROUP BY team,kind",(guild,upcoming_from,upcoming_to))
    return {"support_new":support_new,"support_closed":support_closed,
        "applications":{r["kind"]:r["n"] for r in applications},"decisions":{(r["kind"],r["status"]):r["n"] for r in decisions},
        "open":{r["kind"]:r["n"] for r in open_rows},"tryouts_created":{r["kind"]:r["n"] for r in tryouts_created},
        "upcoming_tryouts":{r["kind"]:r["n"] for r in tryouts_upcoming},"evaluations":{r["kind"]:r["n"] for r in evaluations},
        "pending":{r["kind"]:r["n"] for r in pending},"results":{r["team"]:(r["wins"],r["losses"],r["draws"]) for r in results},
        "events":{(r["team"],r["kind"]):r["n"] for r in events}}



def count_tickets(guild,viewer,application):
    clause="kind IN ('r6','cs2')" if application else "kind='support'"
    return tickets.read(f"SELECT COUNT(*) FROM tickets WHERE guild=? AND status='open' AND opener<>? AND {clause}",(guild,viewer))[0][0]


def ticket_rows(guild,viewer,application):
    clause="kind IN ('r6','cs2')" if application else "kind='support'"
    return tickets.read(f"SELECT id,kind,opener,channel,claimer,created FROM tickets WHERE guild=? AND status='open' AND opener<>? AND {clause} ORDER BY created LIMIT 20",(guild,viewer))


def tryout_rows(guild,viewer,now,pending=False):
    # A pending evaluation is a started open tryout with no assessment or at
    # least one assigned evaluator missing their assessment.
    base="""SELECT a.id,a.ticket,a.starts,t.kind,t.channel,
        (SELECT COUNT(*) FROM tryout_evaluators q WHERE q.guild=a.guild AND q.attempt=a.id) AS assigned,
        (SELECT COUNT(*) FROM tryout_evaluations e WHERE e.guild=a.guild AND e.attempt=a.id) AS evaluated,
        (SELECT COUNT(*) FROM tryout_evaluators q WHERE q.guild=a.guild AND q.attempt=a.id AND NOT EXISTS
          (SELECT 1 FROM tryout_evaluations e WHERE e.guild=q.guild AND e.attempt=q.attempt AND e.evaluator=q.evaluator)) AS missing
        FROM tryouts a JOIN tickets t ON t.guild=a.guild AND t.id=a.ticket
        WHERE a.guild=? AND a.status='scheduled' AND t.status='open' AND t.opener<>?"""
    if pending:
        return tickets.read("SELECT * FROM ("+base+" AND a.starts<=?) WHERE evaluated=0 OR missing>0 ORDER BY starts LIMIT 20",(guild,viewer,now))
    return tickets.read(base+" AND a.starts>? ORDER BY a.starts LIMIT 20",(guild,viewer,now))


def match_rows(guild,teams,now):
    if not teams:
        return []
    placeholders=",".join("?" for _ in teams)
    return competitive.read(f"SELECT id,team,kind,opponent,starts,channel_id,message_id FROM events WHERE guild=? AND team IN ({placeholders}) AND status='scheduled' AND starts>? ORDER BY starts LIMIT 20",(guild,*teams,now))


def register_dashboard(bot,guild_id,staff_names,category_key,channel_key,raw_inventory):
    mentions=discord.AllowedMentions.none()
    setup_lock=asyncio.Lock()
    briefing_lock=asyncio.Lock()
    registered=False

    def is_staff(member):
        if not isinstance(member,discord.Member) or member.bot or member.guild.id!=guild_id:
            return False
        if member.guild_permissions.administrator:
            return True
        counts=Counter(r.name for r in member.guild.roles)
        return any(r.name in staff_names and counts[r.name]==1 and not r.managed for r in member.roles)

    def staff_roles(guild):
        roles=[]
        for name in sorted(staff_names):
            match=[r for r in guild.roles if r.name==name]
            if len(match)!=1 or match[0].managed:
                return None
            roles.append(match[0])
        return roles

    def authorized_teams(member):
        if member.guild_permissions.administrator:
            return ("R6","CS2")
        result=[]
        for team in ("R6","CS2"):
            roles=[r for r in member.guild.roles if r.name==f"{team} Team"]
            if len(roles)==1 and not roles[0].managed and roles[0] in member.roles:
                result.append(team)
        return tuple(result)

    def private_channel(channel):
        if not isinstance(channel,discord.TextChannel) or not channel.guild.me:
            return False
        guild=channel.guild
        roles=staff_roles(guild)
        if roles is None or guild.default_role.permissions.administrator or channel.permissions_for(guild.default_role).view_channel:
            return False
        permitted={r.id for r in roles}
        for role in guild.roles:
            if role.is_default() or role.permissions.administrator or role.id in permitted or role.is_bot_managed():
                continue
            if channel.permissions_for(role).view_channel:
                return False
        for member in guild.members:
            if not member.bot and not is_staff(member) and channel.permissions_for(member).view_channel:
                return False
        for target,ow in channel.overwrites.items():
            if ow.view_channel is True:
                if isinstance(target,discord.Member):
                    if target.id!=guild.me.id and not is_staff(target):
                        return False
                elif not isinstance(target,discord.Role):
                    return False
        perms=channel.permissions_for(guild.me)
        return perms.view_channel and perms.send_messages and perms.read_message_history and perms.embed_links

    def dashboard_channel(interaction):
        channel=interaction.channel
        return (interaction.guild_id==guild_id and isinstance(channel,discord.TextChannel)
            and channel_key(channel.name)==CHANNEL and channel.category is not None
            and category_key(channel.category.name)=="OEC STAFF" and private_channel(channel))

    async def deny(interaction,message):
        if interaction.response.is_done():
            await interaction.followup.send(message,ephemeral=True,allowed_mentions=mentions)
        else:
            await interaction.response.send_message(message,ephemeral=True,allowed_mentions=mentions)
        return False

    async def access(interaction):
        if not is_staff(interaction.user) or not dashboard_channel(interaction):
            return await deny(interaction,"Only authorized OEC staff can use this panel inside the verified private staff dashboard channel.")
        return True

    def public_embed():
        embed=discord.Embed(title=TITLE,description="Select a department below to view its current queue or status. All responses are private to you.",color=0x4389EA)
        embed.add_field(name="🎫 Support & Recruitment",value="Support tickets, applications, upcoming tryouts and pending evaluations.",inline=False)
        embed.add_field(name="🏆 Competitive",value="Upcoming matches and scrims for divisions you are authorized to view.",inline=False)
        embed.add_field(name="🛡️ Server Operations",value="Server health, moderation activity and administrator-only backup status.",inline=False)
        embed.set_footer(text="Orbital Command • Staff only • Read-only dashboard")
        return embed

    def results_embed(title,lines,empty="Nothing currently in this queue."):
        description="\n".join(lines)[:3900] or empty
        embed=discord.Embed(title=title,description=description,color=0x4389EA)
        embed.set_footer(text="Private staff response • Refreshed on each click • Up to 20 records")
        return embed

    def channel_link(channel):
        return f"<#{channel}>" if channel else "Channel unavailable"

    def tickets_embed(interaction,application):
        rows=ticket_rows(guild_id,interaction.user.id,application)
        total=count_tickets(guild_id,interaction.user.id,application)
        lines=[]
        for row in rows:
            kind=row["kind"].upper() if application else "Support"
            claim=f"Claimed by <@{row['claimer']}>" if row["claimer"] else "Unclaimed"
            lines.append(f"**#{row['id']} · {kind}** · {channel_link(row['channel'])}\n{claim} · <t:{row['created']}:R>")
        return results_embed(f"{'📋 Applications' if application else '🎫 Support tickets'} · {total} open",lines)

    def tryouts_embed(interaction,pending):
        rows=tryout_rows(guild_id,interaction.user.id,int(time.time()),pending)
        lines=[]
        for row in rows:
            counts=f"{row['evaluated']} evaluation(s) recorded · {row['missing']}/{row['assigned']} invited evaluators pending"
            lines.append(f"**{row['kind'].upper()} · Tryout #{row['id']}** · <t:{row['starts']}:f>\n{channel_link(row['channel'])} · {counts}")
        return results_embed("⭐ Evaluations awaiting review" if pending else "🎯 Upcoming tryouts",lines)

    def matches_embed(interaction):
        teams=authorized_teams(interaction.user)
        if not teams:
            return results_embed("📅 Upcoming matches & scrims",[],"You do not have a competitive roster role. Only administrators see both divisions.")
        rows=match_rows(guild_id,teams,int(time.time()))
        lines=[f"**{r['team']} · {r['kind'].title()} #{r['id']}** — {discord.utils.escape_markdown(r['opponent'])}\n<t:{r['starts']}:F> · {channel_link(r['channel_id'])}" for r in rows]
        return results_embed("📅 Upcoming matches & scrims · "+"/".join(teams),lines)

    def moderation_embed(interaction):
        rows=security.query("SELECT id,target,action,created,resolved_at FROM moderation_cases WHERE guild=? ORDER BY id DESC LIMIT 15",(guild_id,))
        total=security.query("SELECT COUNT(*) FROM moderation_cases WHERE guild=?",(guild_id,))[0][0]
        warnings=security.query("SELECT COUNT(*) FROM moderation_cases WHERE guild=? AND action='warning' AND resolved_at IS NULL",(guild_id,))[0][0]
        lines=[f"**#{cid} · {discord.utils.escape_markdown(action.title())}** · <@{target}> · <t:{created}:R>"+(" · Resolved" if resolved else "") for cid,target,action,created,resolved in rows]
        embed=results_embed("🛡️ Moderation activity",lines,"No moderation cases recorded.")
        embed.add_field(name="Security",value=f"Mode: **{security.mode_for(guild_id)}**\nCases: {total} · Open warnings: {warnings}",inline=False)
        if interaction.user.guild_permissions.administrator:
            reports=security.query("SELECT COUNT(*) FROM member_reports WHERE guild=? AND status='open' AND reporter<>? AND target<>?",(guild_id,interaction.user.id,interaction.user.id))[0][0]
            embed.add_field(name="Open reports",value=str(reports)+" (reports involving you excluded)",inline=False)
        return embed

    def backups_embed():
        files=server_backups.backup_files()
        scheduled=server_backups.scheduled()
        latest=files[0] if files else None
        auto=next((p for p in files if p.name.startswith("oec-auto-")),None)
        embed=discord.Embed(title="💾 Backup status",color=0x4389EA)
        embed.add_field(name="Daily schedule",value="Enabled" if scheduled else "Disabled",inline=True)
        embed.add_field(name="Saved copies",value=str(len(files)),inline=True)
        embed.add_field(name="Persistent storage",value="Railway volume configured" if os.getenv("RAILWAY_VOLUME_MOUNT_PATH") else "No Railway volume detected",inline=False)
        embed.add_field(name="Latest backup",value=f"<t:{int(latest.stat().st_mtime)}:F> · {latest.stat().st_size:,} bytes" if latest else "No backup files found.",inline=False)
        if auto:
            stamp=int(auto.stat().st_mtime)
            embed.add_field(name="Latest automatic backup",value=f"<t:{stamp}:R>"+(" · Over 26 hours old" if time.time()-stamp>26*3600 else ""),inline=False)
        elif scheduled:
            embed.add_field(name="Latest automatic backup",value="None found — inspect backup service logs.",inline=False)
        embed.set_footer(text="Saved-file status only • No backup was created, downloaded or restored.")
        return embed

    def overview_embed(interaction):
        viewer=interaction.user.id
        teams=authorized_teams(interaction.user)
        now=int(time.time())
        embed=discord.Embed(title="🛰️ Staff overview",description="Live queues for the departments you are authorized to view.",color=0x4389EA)
        embed.add_field(name="🎫 Support",value=str(count_tickets(guild_id,viewer,False)),inline=True)
        embed.add_field(name="📋 Applications",value=str(count_tickets(guild_id,viewer,True)),inline=True)
        upcoming=len(tryout_rows(guild_id,viewer,now))
        embed.add_field(name="🎯 Upcoming tryouts",value=str(upcoming)+("+" if upcoming==20 else ""),inline=True)
        pending=len(tryout_rows(guild_id,viewer,now,True))
        embed.add_field(name="⭐ Pending evaluations",value=str(pending)+("+" if pending==20 else ""),inline=True)
        matches=len(match_rows(guild_id,teams,now))
        embed.add_field(name="📅 Upcoming events",value=(str(matches)+("+" if matches==20 else "")+" · "+"/".join(teams)) if teams else "Not authorized",inline=True)
        if interaction.permissions.moderate_members:
            warnings=security.query("SELECT COUNT(*) FROM moderation_cases WHERE guild=? AND action='warning' AND resolved_at IS NULL",(guild_id,))[0][0]
            embed.add_field(name="🛡️ Open warnings",value=str(warnings),inline=True)
        if interaction.user.guild_permissions.administrator:
            embed.add_field(name="💾 Daily backups",value="Enabled" if server_backups.scheduled() else "Disabled",inline=True)
        embed.set_footer(text="Private response • Queues exclude your own applications/tickets")
        return embed

    def weekly_embed(guild,start,end,upcoming_from,upcoming_to,preview=False):
        stats=weekly_summary(guild_id,start,end,upcoming_from,upcoming_to)
        title=BRIEF_TITLE+(" (Preview)" if preview else "")
        embed=discord.Embed(title=title,description=f"Activity: <t:{start}:d> – <t:{end}:d>\nUpcoming: <t:{upcoming_from}:d> – <t:{upcoming_to}:d>",color=0x4389EA)
        embed.add_field(name="🎫 Support",value=f"New: **{stats['support_new']}** · Closed: **{stats['support_closed']}**\nCurrently open: **{stats['open'].get('support',0)}**",inline=False)
        for team in ("R6","CS2"):
            k=team.lower()
            w,l,d=stats["results"].get(team,(0,0,0))
            lines=[
                f"Applications: **{stats['applications'].get(k,0)}** new · **{stats['decisions'].get((k,'accepted'),0)}** accepted · **{stats['decisions'].get((k,'declined'),0)}** declined",
                f"Open applications: **{stats['open'].get(k,0)}**",
                f"Tryout sessions scheduled: **{stats['tryouts_created'].get(k,0)}** · Evaluations recorded/updated: **{stats['evaluations'].get(k,0)}**",
                f"Upcoming tryouts: **{stats['upcoming_tryouts'].get(k,0)}** · Started tryouts awaiting evaluation: **{stats['pending'].get(k,0)}**",
                f"Results recorded: **{w}W / {l}L / {d}D**",
                f"Upcoming: **{stats['events'].get((team,'match'),0)}** matches · **{stats['events'].get((team,'scrim'),0)}** scrims"]
            embed.add_field(name=("🔴 " if team=="R6" else "🔵 ")+team+" Division",value="\n".join(lines),inline=False)
        roles=staff_roles(guild)
        # Shared staff report never bypasses the individually restricted moderation view.
        if roles and all(r.permissions.administrator or r.permissions.moderate_members for r in roles):
            cases=security.query("SELECT COUNT(*) FROM moderation_cases WHERE guild=? AND created>=? AND created<?",(guild_id,start,end))[0][0]
            embed.add_field(name="🛡️ Moderation",value=f"**{cases}** cases recorded. Individual details remain available only through the dashboard.",inline=False)
        else:
            embed.add_field(name="🛡️ Moderation",value="Restricted; authorized moderators can use the dashboard.",inline=False)
        embed.add_field(name="Community",value=f"Current server members: **{guild.member_count if guild.member_count is not None else 'Unavailable'}**",inline=False)
        embed.set_footer(text="Preview only • No message scheduled or posted" if preview else f"Orbital Command • Monday 10 AM Central • Weekly period {end}")
        return embed


    async def append_health_fields(embed,guild,now):
        # Snapshot metrics remain aggregate-only, including in the shared weekly report.
        total=guild.member_count
        growth=membership_growth(guild.id,now,total)
        growth_text=f"**{growth[0]:+d}** since <t:{growth[1]}:d> (7 calendar days ago)" if growth else "Collecting daily totals; no seven-day comparison yet."
        embed.add_field(name="📈 Community growth",value=growth_text,inline=False)
        try:
            members=[m async for m in guild.fetch_members(limit=None)]
            if total is None or len(members)!=total or len({m.id for m in members})!=len(members):
                raise ValueError("Incomplete membership inventory")
            roles=await guild.fetch_roles()
            if not roles or not guild.me:
                raise ValueError("Incomplete role inventory")
            missing,privileged,bots_admin,games,rosters=role_health(roles,members,guild.me,staff_names)
            embed.add_field(name="👥 Membership & rosters",value=f"Human members: **{sum(not m.bot for m in members)}** · Bots: **{sum(m.bot for m in members)}**\n"
                +" · ".join(f"{team}: **{count if count is not None else 'Unavailable'}**" for team,count in rosters.items()),inline=False)
            started=monitoring.state(guild.id,"activity_started")
            if monitoring.state(guild.id,"enabled")=="1" and started:
                started=int(started)
                activity={r["member"]:r["last_seen"] for r in monitoring.read("SELECT member,last_seen FROM observed_activity WHERE guild=?",(guild.id,))}
                active,inactive,unknown=activity_summary(members,activity,started,now)
                embed.add_field(name="💤 Observed activity · 30 days",value=f"Observed active: **{active}** · Inactive threshold met: **{inactive}**\n"
                   f"Insufficient observation: **{unknown}**\nTracking began <t:{started}:d>; messages or non-AFK voice presence only. No historical backfill or proof of inactivity.",inline=False)
            else:
                embed.add_field(name="💤 Observed activity",value="Monitoring has not been activated.",inline=False)
            embed.add_field(name="🛡️ Permission checks",value=f"Roles missing/duplicate/managed: **{missing}** · Privileged non-staff roles: **{privileged}**\n"
                f"Game-role concerns: **{games}** · Bots with Administrator: **{bots_admin}**\nQuick server-role checks only; administrators can run /final_permissions_audit for channel-level checks.",inline=False)
        except Exception:
            log.exception("Report member/role health unavailable")
            embed.add_field(name="Membership and permission checks",value="Live inventory or monitoring data unavailable; not verified.",inline=False)
        sha=os.getenv("RAILWAY_GIT_COMMIT_SHA","").lower()
        commit=f"[{sha[:8]}](https://github.com/RyGuyR6/Orbital-Command/commit/{sha})" if re.fullmatch(r"[0-9a-f]{40}",sha) else "Unavailable"
        latency=bot.latency
        ping=f"{round(latency*1000)} ms" if 0<=latency<60 else "Unavailable"
        embed.add_field(name="🚀 Bot health",value=f"Gateway: **{'Connected' if bot.is_ready() else 'Not ready'}** · Latency: **{ping}**\nRunning commit: {commit}\nSnapshot: <t:{now}:R>",inline=False)

    async def refreshed_health(interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            now=int(time.time())
            local=datetime.fromtimestamp(now,CENTRAL)
            start=int((local-timedelta(days=7)).timestamp())
            end=int((local+timedelta(days=7)).timestamp())
            embed=weekly_embed(interaction.guild,start,now,now,end)
            embed.title="🛰️ ORBITAL COMMAND | Server Health Report"
            embed.set_footer(text="Private live report • Rolling seven-day operations • No server changes")
            await append_health_fields(embed,interaction.guild,now)
        except Exception:
            log.exception("Health report refresh failed")
            return await deny(interaction,"Health report could not be loaded. Try again later.")
        if not await access(interaction):
            return
        await interaction.followup.send(embed=embed,view=HealthReportView(),ephemeral=True,allowed_mentions=mentions)

    class HealthReportView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        @discord.ui.button(label="Refresh Report",emoji="🔄",style=discord.ButtonStyle.primary,custom_id="oec:dashboard:health_refresh")
        async def refresh(self,interaction:discord.Interaction,button:discord.ui.Button):
            if await access(interaction):
                await refreshed_health(interaction)

    class BriefingPreviewView(discord.ui.View):
        def __init__(self,owner):
            super().__init__(timeout=300)
            self.owner=owner

        @discord.ui.button(label="Preview Weekly Briefing",emoji="📊",style=discord.ButtonStyle.primary)
        async def preview(self,interaction:discord.Interaction,button:discord.ui.Button):
            if interaction.user.id!=self.owner or not await access(interaction):
                return
            if not interaction.user.guild_permissions.administrator:
                return await deny(interaction,"Only administrators can preview the weekly staff briefing.")
            await interaction.response.defer(ephemeral=True)
            try:
                now=int(time.time())
                local=datetime.fromtimestamp(now,CENTRAL)
                start=int((local-timedelta(days=7)).timestamp())
                end=int((local+timedelta(days=7)).timestamp())
                embed=weekly_embed(interaction.guild,start,now,now,end,preview=True)
                await append_health_fields(embed,interaction.guild,now)
                state=briefing_state(guild_id,now)
                embed.add_field(name="Next automatic briefing",value=f"<t:{state['next_due']}:F>",inline=False)
            except Exception:
                log.exception("Weekly briefing preview failed")
                return await deny(interaction,"Briefing preview could not be loaded.")
            await interaction.followup.send(embed=embed,ephemeral=True,allowed_mentions=mentions)

    @tasks.loop(minutes=10)
    async def weekly_briefing():
        guild=bot.get_guild(guild_id)
        if not guild or guild.unavailable or not bot.is_ready():
            return
        try:
            async with briefing_lock:
                now=int(time.time())
                membership_snapshot(guild_id,now,guild.member_count)
                state=briefing_state(guild_id,now)
                if state["next_due"]>now:
                    return
                # Catch up the latest due Monday only, not an entire backlog.
                anchor=weekly_anchor(now)
                if state["last_posted"] is not None and state["last_posted"]>=anchor:
                    return
                inventory=raw_inventory(await guild._state.http.get_all_guild_channels(guild.id))
                categories=[r for r in inventory if r[2]==4 and category_key(r[3])=="OEC STAFF"]
                found=[r for r in inventory if channel_key(r[3])==CHANNEL]
                if len(categories)!=1 or len(found)!=1 or found[0][1]!=categories[0][0] or found[0][2]!=0:
                    return
                channel=await guild.fetch_channel(found[0][0])
                if not isinstance(channel,discord.TextChannel) or channel.category_id!=categories[0][0] or not private_channel(channel):
                    return
                # Recover after a restart between posting the message and recording it.
                marker=f"Orbital Command • Monday 10 AM Central • Weekly period {anchor}"
                async for message in channel.history(limit=100):
                    if bot.user and message.author.id==bot.user.id and any(e.title==BRIEF_TITLE and e.footer.text==marker for e in message.embeds):
                        mark_briefing(guild_id,anchor,message.id)
                        return
                embed=weekly_embed(guild,shift_week(anchor,-1),anchor,now,shift_week(anchor,1))
                await append_health_fields(embed,guild,now)
                if not private_channel(channel):
                    return
                message=await channel.send(embed=embed,view=HealthReportView(),allowed_mentions=mentions)
                mark_briefing(guild_id,anchor,message.id)
                log.info("OEC weekly staff briefing posted for %s",anchor)
        except Exception:
            log.exception("OEC weekly staff briefing failed; retry on next check")

    class DashboardView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)

        async def interaction_check(self,interaction):
            return await access(interaction)

        async def display(self,interaction,kind):
            if kind=="moderation" and not interaction.permissions.moderate_members:
                return await deny(interaction,"You need the Moderate Members permission to view moderation activity.")
            if kind=="backups" and not interaction.user.guild_permissions.administrator:
                return await deny(interaction,"Only OEC administrators can view backup status.")
            await interaction.response.defer(ephemeral=True)
            try:
                builders={"overview":lambda:overview_embed(interaction),"support":lambda:tickets_embed(interaction,False),
                    "applications":lambda:tickets_embed(interaction,True),"tryouts":lambda:tryouts_embed(interaction,False),
                    "evaluations":lambda:tryouts_embed(interaction,True),"matches":lambda:matches_embed(interaction),
                    "moderation":lambda:moderation_embed(interaction),"backups":backups_embed}
                embed=builders[kind]()
            except Exception:
                log.exception("Dashboard query failed: %s",kind)
                return await deny(interaction,"The requested data could not be loaded. Try again later; no changes were made.")
            if kind=="overview" and interaction.user.guild_permissions.administrator:
                await interaction.followup.send(embed=embed,view=BriefingPreviewView(interaction.user.id),ephemeral=True,allowed_mentions=mentions)
            else:
                await interaction.followup.send(embed=embed,ephemeral=True,allowed_mentions=mentions)

        @discord.ui.button(label="Overview",emoji="🛰️",style=discord.ButtonStyle.primary,row=0,custom_id="oec:dashboard:overview")
        async def overview(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"overview")

        @discord.ui.button(label="Support Tickets",emoji="🎫",style=discord.ButtonStyle.secondary,row=0,custom_id="oec:dashboard:support")
        async def support(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"support")

        @discord.ui.button(label="Applications",emoji="📋",style=discord.ButtonStyle.secondary,row=0,custom_id="oec:dashboard:applications")
        async def applications(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"applications")

        @discord.ui.button(label="Upcoming Tryouts",emoji="🎯",style=discord.ButtonStyle.secondary,row=1,custom_id="oec:dashboard:tryouts")
        async def tryouts(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"tryouts")

        @discord.ui.button(label="Pending Evaluations",emoji="⭐",style=discord.ButtonStyle.secondary,row=1,custom_id="oec:dashboard:evaluations")
        async def evaluations(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"evaluations")

        @discord.ui.button(label="Upcoming Matches",emoji="📅",style=discord.ButtonStyle.secondary,row=1,custom_id="oec:dashboard:matches")
        async def matches(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"matches")

        @discord.ui.button(label="Moderation",emoji="🛡️",style=discord.ButtonStyle.danger,row=2,custom_id="oec:dashboard:moderation")
        async def moderation(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"moderation")

        @discord.ui.button(label="Backup Status",emoji="💾",style=discord.ButtonStyle.secondary,row=2,custom_id="oec:dashboard:backups")
        async def backups(self,i:discord.Interaction,b:discord.ui.Button):
            await self.display(i,"backups")

        @discord.ui.button(label="Server Health",emoji="📊",style=discord.ButtonStyle.primary,row=2,custom_id="oec:dashboard:health")
        async def health(self,i:discord.Interaction,b:discord.ui.Button):
            await refreshed_health(i)

    @bot.tree.command(name="setup_staff_dashboard",description="Create or refresh the private read-only OEC staff dashboard")
    @app_commands.default_permissions(administrator=True)
    async def setup_staff_dashboard(interaction:discord.Interaction):
        if interaction.guild_id!=guild_id or not is_staff(interaction.user) or not interaction.user.guild_permissions.administrator:
            return await deny(interaction,"Only OEC administrators can set up the staff dashboard.")
        await interaction.response.defer(ephemeral=True)
        async with setup_lock:
            guild=interaction.guild
            roles=staff_roles(guild)
            if roles is None or not guild.me or not guild.me.guild_permissions.manage_channels or not guild.me.guild_permissions.manage_roles:
                return await deny(interaction,"Verify the staff roles and the bot's Manage Channels/Manage Roles permissions first.")
            try:
                inventory=raw_inventory(await guild._state.http.get_all_guild_channels(guild.id))
                categories=[r for r in inventory if r[2]==4 and category_key(r[3])=="OEC STAFF"]
                if len(categories)!=1:
                    return await deny(interaction,"Expected exactly one Command Deck category. No changes made.")
                parent=categories[0][0]
                found=[r for r in inventory if channel_key(r[3])==CHANNEL]
                if len(found)>1 or (found and (found[0][1]!=parent or found[0][2]!=0)):
                    return await deny(interaction,"Dashboard channel is duplicated, misplaced or not text. No changes made.")
                category=await guild.fetch_channel(parent)
                if not isinstance(category,discord.CategoryChannel) or category_key(category.name)!="OEC STAFF":
                    return await deny(interaction,"Could not verify the Command Deck category.")
                if found:
                    channel=await guild.fetch_channel(found[0][0])
                    if not isinstance(channel,discord.TextChannel) or channel.category_id!=parent or not private_channel(channel):
                        return await deny(interaction,"Existing dashboard permissions are not verified private. No changes made.")
                else:
                    overwrites={guild.default_role:discord.PermissionOverwrite(view_channel=False),
                        guild.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,embed_links=True,read_message_history=True)}
                    for role in roles:
                        overwrites[role]=discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=False,
                            create_public_threads=False,create_private_threads=False,send_messages_in_threads=False)
                    channel=await guild.create_text_channel(THEMED_CHANNEL,category=category,overwrites=overwrites,
                        reason="OEC private staff dashboard")
                    if not private_channel(channel):
                        return await deny(interaction,"Dashboard channel created, but privacy could not be verified. No panel posted.")
                existing=None
                async for message in channel.history(limit=100):
                    if bot.user and message.author.id==bot.user.id and any(e.title==TITLE for e in message.embeds):
                        existing=message
                        break
                if existing:
                    await existing.edit(embed=public_embed(),view=DashboardView(),allowed_mentions=mentions)
                else:
                    await channel.send(embed=public_embed(),view=DashboardView(),allowed_mentions=mentions)
            except (discord.HTTPException,discord.InvalidData,AttributeError,TypeError,ValueError,KeyError):
                log.exception("Staff dashboard setup failed")
                return await deny(interaction,"Dashboard setup could not verify the channel inventory or post the panel. No existing channels were deleted.")
        await interaction.followup.send(f"Staff dashboard ready in {channel.mention}. All button responses are private.",ephemeral=True,allowed_mentions=mentions)

    @bot.listen("on_ready")
    async def dashboard_ready():
        nonlocal registered
        if not registered:
            bot.add_view(DashboardView())
            bot.add_view(HealthReportView())
            registered=True
        if not weekly_briefing.is_running():
            weekly_briefing.start()
