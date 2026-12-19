"""Read-only staff control panel; all operational data is returned ephemerally."""
import asyncio
import logging
import os
import time
from collections import Counter

import discord
from discord import app_commands

import tickets
import competitive
import security
import server_backups

log=logging.getLogger("orbital-command.staff-dashboard")
TITLE="🛰️ ORBITAL COMMAND | Staff Dashboard"
CHANNEL="staff-dashboard"
THEMED_CHANNEL="🎛️・staff-dashboard"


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
        embed.add_field(name="🛡️ Server Operations",value="Moderation activity and administrator-only backup status.",inline=False)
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
            registered=True
