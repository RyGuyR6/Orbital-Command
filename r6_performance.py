"""Free R6 player-submitted KDA by recorded result and Discord roster identity."""
import asyncio
import json
import logging
import math
import sqlite3
import time
from contextlib import closing

import discord
from discord import app_commands

log=logging.getLogger("orbital-command.r6-performance")
BASIC=("rounds","kills","deaths","assists","kost","points")
ADVANCED=("opening_kills","opening_deaths","trade_kills","traded_deaths","plants","defuses","clutch_wins","clutch_attempts","survived","multikills")
METRICS=BASIC+("headshots",)+ADVANCED  # Retain historical columns; no longer editable or displayed.

def prepare(connect):
    conn=connect()
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS r6_player_performance (
            guild INTEGER NOT NULL, result_id INTEGER NOT NULL REFERENCES results(id),
            member INTEGER NOT NULL, rounds INTEGER NOT NULL, kills INTEGER NOT NULL,
            deaths INTEGER NOT NULL, assists INTEGER NOT NULL, kost REAL, points INTEGER, headshots INTEGER,
            opening_kills INTEGER, opening_deaths INTEGER, trade_kills INTEGER, traded_deaths INTEGER,
            plants INTEGER, defuses INTEGER, clutch_wins INTEGER, clutch_attempts INTEGER,
            survived INTEGER, multikills INTEGER, editor INTEGER NOT NULL, updated INTEGER NOT NULL,
            pending INTEGER NOT NULL DEFAULT 0 CHECK(pending IN (0,1)),
            PRIMARY KEY(guild,result_id,member));
        CREATE INDEX IF NOT EXISTS r6_performance_member ON r6_player_performance(guild,member,result_id);
        CREATE TABLE IF NOT EXISTS r6_performance_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, result_id INTEGER NOT NULL,
            member INTEGER NOT NULL, editor INTEGER NOT NULL, updated INTEGER NOT NULL,
            before_data TEXT, after_data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS r6_performance_panels (
            guild INTEGER PRIMARY KEY, channel INTEGER NOT NULL, message INTEGER NOT NULL);
    """)
    if "pending" not in {r["name"] for r in conn.execute("PRAGMA table_info(r6_player_performance)")}:
        conn.execute("ALTER TABLE r6_player_performance ADD COLUMN pending INTEGER NOT NULL DEFAULT 0 CHECK(pending IN (0,1))")
        conn.commit()
    conn.execute("CREATE TABLE IF NOT EXISTS r6_stats_dashboard (guild INTEGER PRIMARY KEY, channel INTEGER NOT NULL, message INTEGER NOT NULL)")
    conn.commit()
    return conn

def query(connect,sql,params=()):
    with closing(prepare(connect)) as conn:
        return conn.execute(sql,params).fetchall()

def result_row(connect,guild,result_id):
    rows=query(connect,"SELECT * FROM results WHERE guild=? AND team='R6' AND id=?",(guild,result_id))
    return rows[0] if rows else None

def stats_row(connect,guild,result_id,member):
    rows=query(connect,"SELECT * FROM r6_player_performance WHERE guild=? AND result_id=? AND member=?",(guild,result_id,member))
    return rows[0] if rows else None

def parse_int(raw,optional=False):
    raw=raw.strip()
    if not raw or raw=="-":
        if optional:
            return None
        raise ValueError("Required numbers cannot be blank.")
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError("Use nonnegative whole numbers; '-' means unknown for optional metrics.")
    value=int(raw)
    if value>1000000:
        raise ValueError("Number is too large.")
    return value

def parse_group(raw,count,optional=False):
    parts=raw.strip().split("/")
    if optional and (not raw.strip() or raw.strip()=="-"):
        return [None]*count
    if len(parts)!=count:
        raise ValueError(f"Enter {count} values separated by / (use '-' for unknown optional values).")
    return [parse_int(part,optional) for part in parts]

def parse_kost(raw):
    raw=raw.strip().removesuffix("%").strip()
    if not raw or raw=="-":
        return None
    try:
        value=float(raw)
    except ValueError:
        raise ValueError("KOST must be a percentage from 0 to 100.")
    if not math.isfinite(value) or not 0<=value<=100:
        raise ValueError("KOST must be a percentage from 0 to 100.")
    return value

def validate(data):
    for key in ("kills","deaths","assists"):
        if type(data.get(key)) is not int or not 0<=data[key]<=999:
            raise ValueError("Enter kills, deaths and assists as whole numbers from 0 to 999.")

def save_stats(connect,guild,result_id,member,editor,changes,self_submit=False):
    with closing(prepare(connect)) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        result=conn.execute("SELECT id FROM results WHERE guild=? AND team='R6' AND id=?",(guild,result_id)).fetchone()
        if not result:
            raise ValueError("The selected official R6 result no longer exists.")
        row=conn.execute("SELECT * FROM r6_player_performance WHERE guild=? AND result_id=? AND member=?",(guild,result_id,member)).fetchone()
        if not self_submit:
            raise ValueError("Players must submit their own KDA.")
        if self_submit:
            if member!=editor:
                raise ValueError("Players can submit only their own stats.")
            approved=conn.execute("SELECT 1 FROM manual_scoreboards WHERE guild=? AND team='R6' AND result_id=? AND status='approved'",(guild,result_id)).fetchone()
            if not approved:
                raise ValueError("Only approved screenshot results accept player submissions.")
        before={k:row[k] for k in METRICS} if row else None
        data=dict(before) if before is not None else {k:None for k in METRICS}
        if set(changes)!={"kills","deaths","assists"}:
            raise ValueError("Unknown metrics.")
        if not row:
            data["rounds"]=0  # Unknown; historical rounds retained.
        data.update(changes)
        validate(data)
        now=int(time.time())
        columns=("guild","result_id","member")+METRICS+("editor","updated","pending")
        values=(guild,result_id,member)+tuple(data[k] for k in METRICS)+(editor,now,0)
        conn.execute("INSERT OR REPLACE INTO r6_player_performance("+",".join(columns)+") VALUES("+",".join("?" for _ in values)+")",values)
        conn.execute("INSERT INTO r6_performance_audit(guild,result_id,member,editor,updated,before_data,after_data) VALUES(?,?,?,?,?,?,?)",
            (guild,result_id,member,editor,now,json.dumps({**before,"pending":row["pending"]}) if before is not None else None,json.dumps({**data,"pending":0})))
        return data

def performance_rows(connect,guild,days=None,member=None):
    sql="""SELECT p.*,r.opponent,r.map_name,r.created AS recorded FROM r6_player_performance p
           JOIN results r ON r.id=p.result_id AND r.guild=p.guild AND r.team='R6' WHERE p.guild=? AND p.pending=0"""
    args=[guild]
    if member is not None:
        sql+=" AND p.member=?"; args.append(member)
    if days is not None:
        sql+=" AND r.created>=?"; args.append(int(time.time())-days*86400)
    return query(connect,sql+" ORDER BY r.created DESC,r.id DESC",args)

def aggregate(rows):
    totals={k:sum(r[k] for r in rows) for k in ("kills","deaths","assists")}
    return {"n":len(rows),**totals,"kd":totals["kills"]/totals["deaths"] if totals["deaths"] else None}

def register_r6_performance(bot,guild_id,connect,in_guild,can_view,can_manage,on_roster,private_channel,unique_role):
    mentions=discord.AllowedMentions.none()
    color=0xE84B55
    title="📈 ORBITAL ESPORTS | R6 Player Performance"
    registered=False
    setup_lock=asyncio.Lock()

    def allowed(interaction,manage=False,owner=None):
        if not in_guild(interaction) or (owner is not None and interaction.user.id!=owner):
            return False
        ch=private_channel(interaction.guild,"R6","match-results")
        return bool(ch and ch.id==interaction.channel_id and unique_role(interaction.guild,"R6 Team") and (can_manage(interaction.user,"R6") if manage else can_view(interaction.user,"R6")))

    async def deny(interaction,text="This control is available only to authorized R6 members in their private results channel."):
        await interaction.response.send_message(text,ephemeral=True,allowed_mentions=mentions)

    def roster_member(guild,member_id):
        member=guild.get_member(member_id)
        return member if member and on_roster(member,"R6") else None

    def fmt_rate(value,places=2):
        return "—" if value is None else f"{value:.{places}f}"

    def coverage(n,total):
        return f" ({n}/{total} results)" if n<total else ""

    def count_fmt(pair,total):
        val,n=pair
        return f"{val}"+coverage(n,total) if n else "Not tracked"

    def profile(guild,member,days):
        rows=performance_rows(connect,guild.id,days,member.id)
        stat=aggregate(rows)
        n=stat["n"]
        period="All time" if days is None else f"Last {days} days"
        embed=discord.Embed(title=f"📈 {member.display_name} | R6 Player Performance",description=f"{period} • {n} recorded game entries",color=color)
        if not n:
            embed.add_field(name="No player stats yet",value="Submit your own KDA on a recorded R6 scoreboard.",inline=False)
            return embed
        embed.add_field(name="Performance",value=f"K/D/A: **{stat['kills']}/{stat['deaths']}/{stat['assists']}**\nK/D: **{fmt_rate(stat['kd'])}** · Diff: **{stat['kills']-stat['deaths']:+}**",inline=False)
        recent=[f"#{r['result_id']} · {discord.utils.escape_markdown(r['map_name'][:40])} vs {discord.utils.escape_markdown(r['opponent'][:40])} — {r['kills']}/{r['deaths']}/{r['assists']}" for r in rows[:5]]
        embed.add_field(name="Recent entries",value="\n".join(recent)[:1024],inline=False)
        embed.set_footer(text="Player-submitted KDA • No paid API")
        return embed

    def overview(guild,days):
        role=unique_role(guild,"R6 Team")
        roster={m.id:m for m in role.members if not m.bot} if role else {}
        rows=performance_rows(connect,guild.id,days)
        grouped={mid:[] for mid in roster}
        for r in rows:
            if r["member"] in grouped:
                grouped[r["member"]].append(r)
        embed=discord.Embed(title="📊 R6 | Roster performance",description=f"{'All time' if days is None else f'Last {days} days'} • Current roster • Player-submitted KDA\nCompare contribution across roles; no proprietary or invented rating.",color=color)
        lines=[]
        for mid in sorted(roster,key=lambda mid:roster[mid].display_name.casefold()):
            st=aggregate(grouped[mid])
            if not st["n"]:
                lines.append(f"<@{mid}> — No stats")
                continue
            lines.append(f"<@{mid}> · {st['n']} games · {st['kills']}/{st['deaths']}/{st['assists']} · K/D {fmt_rate(st['kd'])}")
        for i in range(0,min(len(lines),50),5):
            embed.add_field(name="Players" if i==0 else "Continued",value="\n".join(lines[i:i+5])[:1024],inline=False)
        if len(lines)>50:
            embed.add_field(name="More players",value="Use Player Profile to view any additional roster member.",inline=False)
        if not lines:
            embed.add_field(name="Roster",value="No current R6 players.",inline=False)
        return embed

    class ReportPeriod(discord.ui.View):
        def __init__(self,owner,member_id=None):
            super().__init__(timeout=600)
            self.owner,self.member_id=owner,member_id
        async def show(self,interaction,days):
            if not allowed(interaction,owner=self.owner):
                return await deny(interaction)
            member=roster_member(interaction.guild,self.member_id) if self.member_id else None
            if self.member_id and not member:
                return await deny(interaction,"That player is no longer on the R6 roster.")
            await interaction.response.edit_message(embed=profile(interaction.guild,member,days) if member else overview(interaction.guild,days),view=self,allowed_mentions=mentions)
        @discord.ui.button(label="7 days",style=discord.ButtonStyle.secondary)
        async def seven(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,7)
        @discord.ui.button(label="30 days",style=discord.ButtonStyle.primary)
        async def thirty(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,30)
        @discord.ui.button(label="All time",style=discord.ButtonStyle.secondary)
        async def all_time(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.show(interaction,None)

    class ProfileSelect(discord.ui.View):
        def __init__(self,owner):
            super().__init__(timeout=300)
            select=discord.ui.UserSelect(placeholder="Choose an R6 player",min_values=1,max_values=1)
            async def choose(interaction):
                if not allowed(interaction,owner=owner):
                    return await deny(interaction)
                member=roster_member(interaction.guild,select.values[0].id)
                if not member:
                    return await deny(interaction,"Choose a current R6 roster member.")
                await interaction.response.edit_message(content=None,embed=profile(interaction.guild,member,None),view=ReportPeriod(owner,member.id),allowed_mentions=mentions)
            select.callback=choose
            self.add_item(select)

    def value_text(row,key):
        return str(row[key]) if row is not None and row[key] is not None else ""

    def group_text(row,keys):
        if row is None or all(row[k] is None for k in keys):
            return ""
        return "/".join(str(row[k]) if row[k] is not None else "-" for k in keys)

    def eligible_result(result_id):
        return bool(query(connect,"SELECT 1 FROM manual_scoreboards WHERE guild=? AND team='R6' AND result_id=? AND status='approved'",(guild_id,result_id)))

    class StatsModal(discord.ui.Modal):
        def __init__(self,owner,result_id):
            super().__init__(title="R6 | Submit my KDA",timeout=300)
            self.owner,self.result_id=owner,result_id
            row=stats_row(connect,guild_id,result_id,owner)
            self.inputs={}
            for key in ("kills","deaths","assists"):
                item=discord.ui.TextInput(label=key.title(),default=value_text(row,key),required=True,max_length=3)
                self.inputs[key]=item
                self.add_item(item)
        async def on_submit(self,interaction):
            if not allowed(interaction,owner=self.owner) or not roster_member(interaction.guild,self.owner):
                return await deny(interaction,"Only current R6 roster members can submit their own KDA.")
            try:
                changes={key:parse_int(item.value) for key,item in self.inputs.items()}
                save_stats(connect,guild_id,self.result_id,self.owner,interaction.user.id,changes,self_submit=True)
            except (ValueError,sqlite3.Error) as error:
                return await deny(interaction,str(error) if isinstance(error,ValueError) else "Database unavailable; no confirmed change.")
            bot.dispatch("r6_player_stats_saved",guild_id,self.result_id)
            await interaction.response.send_message(f"✅ Your KDA for result #{self.result_id} is saved and counted immediately.",ephemeral=True,allowed_mentions=mentions)

    class EntryView(discord.ui.View):
        def __init__(self,owner,results):
            super().__init__(timeout=600)
            select=discord.ui.Select(placeholder="Select your game (latest 25)",options=[
                discord.SelectOption(label=f"#{r['id']} · {r['map_name']}"[:100],description=f"{r['opponent']} · {r['our_score']}–{r['their_score']}"[:100],value=str(r["id"])) for r in results])
            async def choose(interaction):
                if not allowed(interaction,owner=owner):
                    return await deny(interaction)
                await open_result_entry(interaction,int(select.values[0]),True)
            select.callback=choose
            self.add_item(select)

    class OlderMatchModal(discord.ui.Modal):
        def __init__(self,owner):
            super().__init__(title="R6 | Find older game",timeout=300)
            self.owner=owner
            self.result_id=discord.ui.TextInput(label="Official result number",max_length=19)
            self.add_item(self.result_id)
        async def on_submit(self,interaction):
            if not allowed(interaction,owner=self.owner) or not roster_member(interaction.guild,self.owner):
                return await deny(interaction)
            try:
                rid=int(self.result_id.value.strip())
                row=result_row(connect,guild_id,rid) if 0<rid<=2**63-1 else None
            except ValueError:
                row=None
            if row is None or not eligible_result(rid):
                return await deny(interaction,"Recorded R6 screenshot result not found.")
            await interaction.response.send_message("Select your game to submit your KDA.",view=EntryView(self.owner,[row]),ephemeral=True,allowed_mentions=mentions)

    class R6PerformancePanel(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=None)
        @discord.ui.button(label="Player Profile",emoji="📈",style=discord.ButtonStyle.primary,custom_id="oec:r6perf:profile")
        async def player_profile(self,interaction:discord.Interaction,button:discord.ui.Button):
            if not allowed(interaction):
                return await deny(interaction)
            await interaction.response.send_message("Choose a roster player.",view=ProfileSelect(interaction.user.id),ephemeral=True,allowed_mentions=mentions)
        @discord.ui.button(label="Team Overview",emoji="📊",style=discord.ButtonStyle.secondary,custom_id="oec:r6perf:overview")
        async def roster_overview(self,interaction:discord.Interaction,button:discord.ui.Button):
            if not allowed(interaction):
                return await deny(interaction)
            await interaction.response.send_message(embed=overview(interaction.guild,None),view=ReportPeriod(interaction.user.id),ephemeral=True,allowed_mentions=mentions)
        @discord.ui.button(label="Submit My KDA",emoji="📝",style=discord.ButtonStyle.success,custom_id="oec:r6perf:enter",row=1)
        async def enter(self,interaction:discord.Interaction,button:discord.ui.Button):
            if not allowed(interaction) or not roster_member(interaction.guild,interaction.user.id):
                return await deny(interaction,"Only current R6 roster members can submit KDA.")
            rows=query(connect,"SELECT r.* FROM results r WHERE r.guild=? AND r.team='R6' AND EXISTS(SELECT 1 FROM manual_scoreboards m WHERE m.guild=r.guild AND m.team='R6' AND m.result_id=r.id AND m.status='approved') ORDER BY r.id DESC LIMIT 25",(guild_id,))
            if not rows:
                return await deny(interaction,"A captain must record the game score first.")
            await interaction.response.send_message("Select your game to enter your own KDA.",view=EntryView(interaction.user.id,rows),ephemeral=True,allowed_mentions=mentions)
        @discord.ui.button(label="Find Older Match",style=discord.ButtonStyle.secondary,custom_id="oec:r6perf:older",row=1)
        async def older(self,interaction:discord.Interaction,button:discord.ui.Button):
            if not allowed(interaction) or not roster_member(interaction.guild,interaction.user.id):
                return await deny(interaction,"Only current R6 roster members can submit KDA.")
            await interaction.response.send_modal(OlderMatchModal(interaction.user.id))

    stats_title="📊 R6 | Team Stats"
    stats_lock=asyncio.Lock()
    stats_task=None

    def dashboard_embeds(guild):
        results=query(connect,"SELECT * FROM results WHERE guild=? AND team='R6' ORDER BY id DESC",(guild.id,))
        rows=performance_rows(connect,guild.id)
        wins=sum(r["our_score"]>r["their_score"] for r in results)
        losses=sum(r["our_score"]<r["their_score"] for r in results)
        draws=len(results)-wins-losses
        ours=sum(r["our_score"] for r in results)
        theirs=sum(r["their_score"] for r in results)
        rate=f"{wins/len(results):.1%}" if results else "—"
        embed=discord.Embed(title=stats_title,description="All-time recorded R6 results • Updated automatically",color=color)
        embed.add_field(name="Games",value=str(len(results)),inline=True)
        embed.add_field(name="W / L / D",value=f"{wins} / {losses} / {draws}",inline=True)
        embed.add_field(name="Win rate",value=rate,inline=True)
        embed.add_field(name="Score for / against",value=f"{ours} / {theirs} ({ours-theirs:+})",inline=True)
        total=aggregate(rows)
        embed.add_field(name="Team submitted K/D/A",value=f"{total['kills']} / {total['deaths']} / {total['assists']}\nK/D: {fmt_rate(total['kd'])} • {total['n']} player-game entries",inline=False)
        if results:
            lines=[f"#{r['id']} · {discord.utils.escape_markdown(str(r['map_name'])[:35])} vs {discord.utils.escape_markdown(str(r['opponent'])[:45])} · **{r['our_score']}–{r['their_score']}**" for r in results[:5]]
            embed.add_field(name="Recent games",value="\n".join(lines)[:1024],inline=False)
        maps={}
        for r in results:
            key=str(r["map_name"]).casefold()
            item=maps.setdefault(key,[str(r["map_name"]),0,0,0])
            item[1]+=r["our_score"]>r["their_score"]
            item[2]+=r["our_score"]<r["their_score"]
            item[3]+=r["our_score"]==r["their_score"]
        if maps:
            lines=[f"{discord.utils.escape_markdown(x[0][:40])} · {x[1]}W / {x[2]}L / {x[3]}D" for x in sorted(maps.values(),key=lambda x:(-sum(x[1:]),x[0].casefold()))[:12]]
            embed.add_field(name="Map / series records",value="\n".join(lines)[:1024],inline=False)
        embed.set_footer(text="KDA totals include only submitted entries; missing stats are not treated as zero.")
        players=overview(guild,None)
        players.title="🎮 R6 | Player Stats"
        players.description="Current roster • All-time submitted K/D/A • Games = submitted game entries"
        players.set_footer(text="Submit your game stats using the buttons attached to each scoreboard reply.")
        return [embed,players]

    async def ensure_stats_channel(guild,create=False):
        match=private_channel(guild,"R6","match-results")
        role=unique_role(guild,"R6 Team")
        if not match or not match.category or not role:
            return None
        existing=private_channel(guild,"R6","stats")
        if existing:
            return existing
        # Do not replace or broaden access to an existing channel with an unsafe layout.
        named=[ch for ch in match.category.channels if ch.name.casefold().replace(" ","").split("・")[-1]=="stats" or ch.name.casefold()=="stats"]
        if named or not create or not guild.me.guild_permissions.manage_channels:
            return None
        overwrites={
            guild.default_role:discord.PermissionOverwrite(view_channel=False),
            role:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=False,create_public_threads=False,create_private_threads=False,send_messages_in_threads=False),
            guild.me:discord.PermissionOverwrite(view_channel=True,read_message_history=True,send_messages=True,embed_links=True,manage_messages=True)}
        ch=await guild.create_text_channel("stats",category=match.category,overwrites=overwrites,topic="R6 team and player statistics • Automatically updated from match-results",reason="OEC private R6 stats dashboard")
        return ch if private_channel(guild,"R6","stats")==ch else None

    async def refresh_stats(guild,create=False):
        async with stats_lock:
            ch=await ensure_stats_channel(guild,create)
            if not ch or not ch.permissions_for(guild.me).read_message_history:
                return None
            saved=query(connect,"SELECT * FROM r6_stats_dashboard WHERE guild=? AND channel=?",(guild_id,ch.id))
            msg=None
            if saved:
                try:
                    candidate=await ch.fetch_message(saved[0]["message"])
                    if candidate.author.id==bot.user.id and any(e.title==stats_title for e in candidate.embeds):
                        msg=candidate
                except discord.NotFound:
                    pass
            if not msg:
                async for candidate in ch.history(limit=50):
                    if candidate.author.id==bot.user.id and any(e.title==stats_title for e in candidate.embeds):
                        msg=candidate
                        break
            if private_channel(guild,"R6","stats")!=ch:
                return None
            embeds=dashboard_embeds(guild)
            if msg:
                if [e.to_dict() for e in msg.embeds]!=[e.to_dict() for e in embeds]:
                    msg=await msg.edit(embeds=embeds,allowed_mentions=mentions)
            else:
                msg=await ch.send(embeds=embeds,allowed_mentions=mentions)
            with closing(prepare(connect)) as conn,conn:
                conn.execute("INSERT OR REPLACE INTO r6_stats_dashboard VALUES(?,?,?)",(guild_id,ch.id,msg.id))
            return ch

    async def stats_refresh_loop(guild):
        while not bot.is_closed():
            try:
                ch=await refresh_stats(guild,create=True)
                if ch:
                    log.info("R6 stats dashboard ready in channel %s",ch.id)
                else:
                    log.warning("R6 stats dashboard unavailable: private channel validation failed")
            except (discord.HTTPException,sqlite3.Error,ValueError):
                log.exception("R6 stats dashboard refresh failed")
            await asyncio.sleep(300)

    @bot.listen("on_r6_result_saved")
    async def stats_result_saved(saved_guild):
        if saved_guild==guild_id:
            guild=bot.get_guild(guild_id)
            if guild:
                try:
                    await refresh_stats(guild,create=True)
                except (discord.HTTPException,sqlite3.Error,ValueError):
                    log.exception("R6 result stats refresh failed")

    @bot.listen("on_r6_player_stats_saved")
    async def stats_player_saved(saved_guild,result_id):
        await stats_result_saved(saved_guild)

    @bot.tree.command(name="setup_r6_stats",description="Create or refresh the private R6 stats channel dashboard")
    @app_commands.default_permissions(administrator=True)
    async def setup_r6_stats(interaction:discord.Interaction):
        if not in_guild(interaction) or not interaction.permissions.administrator:
            return await deny(interaction,"Only OEC administrators can set up stats.")
        await interaction.response.defer(ephemeral=True)
        try:
            ch=await refresh_stats(interaction.guild,create=True)
            await interaction.followup.send(f"R6 stats dashboard ready in {ch.mention}." if ch else "Private stats channel validation failed; no stats posted.",ephemeral=True)
        except (discord.HTTPException,sqlite3.Error,ValueError):
            log.exception("R6 stats setup failed")
            await interaction.followup.send("Stats setup failed; check private channel permissions and retry.",ephemeral=True)

    @bot.listen("on_ready")
    async def r6_performance_ready():
        nonlocal registered,stats_task
        if not registered:
            bot.add_view(R6PerformancePanel())
            registered=True
        log.info("R6 player performance controls ready")
        guild=bot.get_guild(guild_id)
        if guild and (stats_task is None or stats_task.done()):
            stats_task=asyncio.create_task(stats_refresh_loop(guild))

    @bot.tree.command(name="setup_r6_player_performance",description="Post or refresh the private R6 player performance dashboard")
    @app_commands.default_permissions(administrator=True)
    async def setup_r6_player_performance(interaction:discord.Interaction):
        if not in_guild(interaction) or not interaction.permissions.administrator:
            return await deny(interaction,"Only OEC administrators can set up this panel.")
        await interaction.response.defer(ephemeral=True)
        async with setup_lock:
            ch=private_channel(interaction.guild,"R6","match-results")
            if not ch or not ch.permissions_for(interaction.guild.me).read_message_history:
                return await interaction.followup.send("Private R6 match-results is missing or inaccessible. No panel posted.",ephemeral=True)
            embed=discord.Embed(title=title,description="Captains record the final game score. Every participating roster player, including the captain, submits their own kills, deaths and assists. Entries count immediately.",color=color)
            embed.add_field(name="Player performance",value="Games recorded, total K/D/A, K/D ratio and kill differential. Use Player Profile or Team Overview to see totals.",inline=False)
            embed.set_footer(text="No AI or paid API • Manual KDA")
            try:
                saved=query(connect,"SELECT message FROM r6_performance_panels WHERE guild=? AND channel=?",(guild_id,ch.id))
                existing=None
                if saved:
                    try:
                        candidate=await ch.fetch_message(saved[0]["message"])
                        if candidate.author.id==bot.user.id and any(e.title==title for e in candidate.embeds):
                            existing=candidate
                    except discord.NotFound:
                        pass
                if existing is None:
                    async for candidate in ch.history(limit=200):
                        if candidate.author.id==bot.user.id and any(e.title==title for e in candidate.embeds):
                            existing=candidate; break
                if private_channel(interaction.guild,"R6","match-results")!=ch:
                    return await interaction.followup.send("Channel access changed. No panel posted.",ephemeral=True)
                message=await existing.edit(embed=embed,view=R6PerformancePanel(),allowed_mentions=mentions) if existing else await ch.send(embed=embed,view=R6PerformancePanel(),allowed_mentions=mentions)
                with closing(prepare(connect)) as conn,conn:
                    conn.execute("INSERT OR REPLACE INTO r6_performance_panels VALUES(?,?,?)",(guild_id,ch.id,message.id))
                try:
                    if not message.pinned:
                        await message.pin(reason="OEC R6 player performance")
                except discord.HTTPException:
                    return await interaction.followup.send(f"Panel posted in {ch.mention}; pin unavailable.",ephemeral=True)
                await interaction.followup.send(f"R6 player performance dashboard ready in {ch.mention}.",ephemeral=True,allowed_mentions=mentions)
            except (discord.HTTPException,sqlite3.Error):
                log.exception("R6 performance setup failed")
                await interaction.followup.send("Setup failed; rerun to retry. No existing matches deleted.",ephemeral=True)

    async def open_result_entry(interaction,result_id,self_submit=False):
        if not allowed(interaction) or not roster_member(interaction.guild,interaction.user.id):
            return await deny(interaction,"Only current R6 roster members can submit their own KDA.")
        if not result_row(connect,guild_id,result_id) or not eligible_result(result_id):
            return await deny(interaction,"A captain must record the screenshot result first.")
        await interaction.response.send_modal(StatsModal(interaction.user.id,result_id))

    return open_result_entry
