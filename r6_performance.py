"""Free, manually verified R6 player performance by official result and Discord roster identity."""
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
BASIC=("rounds","kills","deaths","assists","kost","points","headshots")
ADVANCED=("opening_kills","opening_deaths","trade_kills","traded_deaths","plants","defuses","clutch_wins","clutch_attempts","survived","multikills")
METRICS=BASIC+ADVANCED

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
            PRIMARY KEY(guild,result_id,member));
        CREATE INDEX IF NOT EXISTS r6_performance_member ON r6_player_performance(guild,member,result_id);
        CREATE TABLE IF NOT EXISTS r6_performance_audit (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, result_id INTEGER NOT NULL,
            member INTEGER NOT NULL, editor INTEGER NOT NULL, updated INTEGER NOT NULL,
            before_data TEXT, after_data TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS r6_performance_panels (
            guild INTEGER PRIMARY KEY, channel INTEGER NOT NULL, message INTEGER NOT NULL);
    """)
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
    for key in METRICS:
        val=data.get(key)
        if key in ("rounds","kills","deaths","assists") and (type(val) is not int or val<0):
            raise ValueError("Rounds and K/D/A are required.")
        if key=="kost":
            if val is not None and (not math.isfinite(val) or not 0<=val<=100):
                raise ValueError("KOST must be 0–100%.")
        elif val is not None and (type(val) is not int or not 0<=val<=1000000):
            raise ValueError(f"Invalid {key.replace('_',' ')}.")
    rounds,kills,deaths=data["rounds"],data["kills"],data["deaths"]
    if not 1<=rounds<=999 or deaths>rounds or kills>rounds*5:
        raise ValueError("Check rounds, kills and deaths. Rounds must be 1–999; deaths cannot exceed rounds and kills cannot exceed five per round.")
    caps={"headshots":kills,"opening_kills":min(kills,rounds),"opening_deaths":deaths,
          "trade_kills":kills,"traded_deaths":deaths,"plants":rounds,"defuses":rounds,
          "clutch_wins":rounds,"clutch_attempts":rounds,"survived":rounds-deaths,"multikills":min(rounds,kills//2)}
    for key,cap in caps.items():
        if data.get(key) is not None and data[key]>cap:
            raise ValueError(f"{key.replace('_',' ').title()} exceeds the possible total ({cap}).")
    if data.get("clutch_wins") is not None and data.get("clutch_attempts") is not None and data["clutch_wins"]>data["clutch_attempts"]:
        raise ValueError("Clutch wins cannot exceed attempts.")

def save_stats(connect,guild,result_id,member,editor,changes):
    with closing(prepare(connect)) as conn,conn:
        conn.execute("BEGIN IMMEDIATE")
        result=conn.execute("SELECT id FROM results WHERE guild=? AND team='R6' AND id=?",(guild,result_id)).fetchone()
        if not result:
            raise ValueError("The selected official R6 result no longer exists.")
        row=conn.execute("SELECT * FROM r6_player_performance WHERE guild=? AND result_id=? AND member=?",(guild,result_id,member)).fetchone()
        before={k:row[k] for k in METRICS} if row else None
        data=dict(before) if before is not None else {k:None for k in METRICS}
        if not set(changes)<=set(METRICS):
            raise ValueError("Unknown metrics.")
        data.update(changes)
        validate(data)
        now=int(time.time())
        columns=("guild","result_id","member")+METRICS+("editor","updated")
        values=(guild,result_id,member)+tuple(data[k] for k in METRICS)+(editor,now)
        conn.execute("INSERT OR REPLACE INTO r6_player_performance("+",".join(columns)+") VALUES("+",".join("?" for _ in values)+")",values)
        conn.execute("INSERT INTO r6_performance_audit(guild,result_id,member,editor,updated,before_data,after_data) VALUES(?,?,?,?,?,?,?)",
            (guild,result_id,member,editor,now,json.dumps(before) if before is not None else None,json.dumps(data)))
        return data

def performance_rows(connect,guild,days=None,member=None):
    sql="""SELECT p.*,r.opponent,r.map_name,r.created AS recorded FROM r6_player_performance p
           JOIN results r ON r.id=p.result_id AND r.guild=p.guild AND r.team='R6' WHERE p.guild=?"""
    args=[guild]
    if member is not None:
        sql+=" AND p.member=?"; args.append(member)
    if days is not None:
        sql+=" AND r.created>=?"; args.append(int(time.time())-days*86400)
    return query(connect,sql+" ORDER BY r.created DESC,r.id DESC",args)

def aggregate(rows):
    n=len(rows)
    rounds=sum(r["rounds"] for r in rows)
    totals={k:sum(r[k] for r in rows) for k in ("kills","deaths","assists")}
    def known(key):
        selected=[r for r in rows if r[key] is not None]
        return (sum(r[key] for r in selected),len(selected))
    def ratio(num,den):
        return num/den if den else None
    def paired(num,den):
        selected=[r for r in rows if r[num] is not None and r[den] is not None]
        return (sum(r[num] for r in selected),sum(r[den] for r in selected),len(selected))
    kost=[r for r in rows if r["kost"] is not None]
    kost_rounds=sum(r["rounds"] for r in kost)
    return {"n":n,"rounds":rounds,**totals,"kd":ratio(totals["kills"],totals["deaths"]),
        "kpr":ratio(totals["kills"],rounds),"dpr":ratio(totals["deaths"],rounds),"apr":ratio(totals["assists"],rounds),
        "kost":(ratio(sum(r["kost"]*r["rounds"] for r in kost),kost_rounds),len(kost)),
        "opening":paired("opening_kills","opening_deaths"),"clutch":paired("clutch_wins","clutch_attempts"),
        "hs":paired("headshots","kills"),"survival":paired("survived","rounds"),
        **{key:known(key) for key in ("trade_kills","traded_deaths","plants","defuses","multikills","points")}}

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

    def percent_pair(pair,total):
        a,b,n=pair
        return (f"{a/b*100:.1f}% ({a}/{b})"+coverage(n,total)) if n and b else ("No opportunities"+coverage(n,total) if n else "Not tracked")

    def profile(guild,member,days):
        rows=performance_rows(connect,guild.id,days,member.id)
        stat=aggregate(rows)
        n=stat["n"]
        period="All time" if days is None else f"Last {days} days"
        embed=discord.Embed(title=f"📈 {member.display_name} | R6 Player Performance",description=f"{period} • {n} verified result entries • {stat['rounds']} rounds\nPeriods use the date the official result was recorded.",color=color)
        if not n:
            embed.add_field(name="No verified player stats yet",value="A captain can enter the player's stats from an official R6 result.",inline=False)
            return embed
        embed.add_field(name="Fragging",value=f"K/D/A: **{stat['kills']}/{stat['deaths']}/{stat['assists']}**\nK/D: **{fmt_rate(stat['kd'])}** · Diff: **{stat['kills']-stat['deaths']:+}**\nKPR {fmt_rate(stat['kpr'])} · DPR {fmt_rate(stat['dpr'])} · APR {fmt_rate(stat['apr'])}",inline=False)
        kost,kn=stat["kost"]
        embed.add_field(name="Consistency & aim",value=f"KOST: **{fmt_rate(kost,1)+'%' if kost is not None else 'Not tracked'}**"+(coverage(kn,n) if kn else "")+f"\nSurvival: {percent_pair(stat['survival'],n)}\nHeadshot rate: {percent_pair(stat['hs'],n)}\nMulti-kill rounds: {count_fmt(stat['multikills'],n)}",inline=False)
        ok,od,on=stat["opening"]
        entry=f"{ok}–{od} ({ok-od:+})"+coverage(on,n) if on else "Not tracked"
        embed.add_field(name="Entry & trades",value=f"Opening K/D: {entry}\nOpening success: {percent_pair((ok,ok+od,on),n)}\nTrade kills: {count_fmt(stat['trade_kills'],n)}\nDeaths traded: {count_fmt(stat['traded_deaths'],n)}",inline=False)
        embed.add_field(name="Clutch & objective",value=f"Clutch success: {percent_pair(stat['clutch'],n)}\nPlants: {count_fmt(stat['plants'],n)} · Defuses: {count_fmt(stat['defuses'],n)}\nScoreboard points: {count_fmt(stat['points'],n)}",inline=False)
        recent=[f"#{r['result_id']} · {discord.utils.escape_markdown(r['map_name'][:40])} vs {discord.utils.escape_markdown(r['opponent'][:40])} — {r['kills']}/{r['deaths']}/{r['assists']}" for r in rows[:5]]
        embed.add_field(name="Recent verified entries",value="\n".join(recent)[:1024],inline=False)
        embed.set_footer(text="Manual captain verification • KOST weighted by recorded rounds (rounded input) • Unknown ≠ zero")
        return embed

    def overview(guild,days):
        role=unique_role(guild,"R6 Team")
        roster={m.id:m for m in role.members if not m.bot} if role else {}
        rows=performance_rows(connect,guild.id,days)
        grouped={mid:[] for mid in roster}
        for r in rows:
            if r["member"] in grouped:
                grouped[r["member"]].append(r)
        embed=discord.Embed(title="📊 R6 | Roster performance",description=f"{'All time' if days is None else f'Last {days} days'} • Current roster • Verified manual data\nCompare contribution across roles; no proprietary or invented rating.",color=color)
        lines=[]
        for mid in sorted(roster,key=lambda mid:roster[mid].display_name.casefold()):
            st=aggregate(grouped[mid])
            if not st["n"]:
                lines.append(f"<@{mid}> — No stats")
                continue
            k,kn=st["kost"]
            lines.append(f"<@{mid}> · {st['n']} results · K/D {fmt_rate(st['kd'])} · KPR {fmt_rate(st['kpr'])} · KOST {fmt_rate(k,1)+'%' if k is not None else '—'}"+(f" ({kn}/{st['n']})" if kn and kn<st["n"] else ""))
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

    class StatsModal(discord.ui.Modal):
        def __init__(self,owner,result_id,member_id,advanced=False):
            super().__init__(title="R6 | Advanced stats" if advanced else "R6 | Scoreboard stats",timeout=300)
            self.owner,self.result_id,self.member_id,self.advanced=owner,result_id,member_id,advanced
            row=stats_row(connect,guild_id,result_id,member_id)
            self.version=row["updated"] if row else None
            self.inputs=[]
            if advanced:
                definitions=[("Opening kills / deaths",("opening_kills","opening_deaths")),
                             ("Trade kills / deaths traded",("trade_kills","traded_deaths")),
                             ("Plants / defuses",("plants","defuses")),
                             ("Clutch wins / attempts",("clutch_wins","clutch_attempts")),
                             ("Survived / multi-kill rounds",("survived","multikills"))]
                for name,keys in definitions:
                    item=discord.ui.TextInput(label=name,default=group_text(row,keys),placeholder="e.g. 2/1 or -/- (unknown)",required=False,max_length=30)
                    self.inputs.append((keys,item));self.add_item(item)
            else:
                definitions=[("Rounds played",("rounds",),True,"e.g. 12"),
                             ("Kills / deaths / assists",("kills","deaths","assists"),True,"e.g. 10/5/3"),
                             ("KOST percentage (optional)",("kost",),False,"e.g. 75"),
                             ("Scoreboard points (optional)",("points",),False,"Unknown: blank"),
                             ("Headshot kills (optional)",("headshots",),False,"Unknown: blank")]
                for name,keys,required,placeholder in definitions:
                    item=discord.ui.TextInput(label=name,default=group_text(row,keys) if len(keys)>1 else value_text(row,keys[0]),placeholder=placeholder,required=required,max_length=30)
                    self.inputs.append((keys,item));self.add_item(item)
        async def on_submit(self,interaction):
            if not allowed(interaction,manage=True,owner=self.owner) or not roster_member(interaction.guild,self.member_id):
                return await deny(interaction,"Only R6 captains or administrators may enter current roster statistics.")
            try:
                current=stats_row(connect,guild_id,self.result_id,self.member_id)
                if (current["updated"] if current else None)!=self.version:
                    raise ValueError("Someone changed this entry. Reopen the form to avoid overwriting their changes.")
                if self.advanced and current is None:
                    raise ValueError("Save basic scoreboard stats first.")
                changes={}
                for keys,item in self.inputs:
                    if keys==("kost",):
                        vals=[parse_kost(item.value)]
                    elif len(keys)>1:
                        vals=parse_group(item.value,len(keys),self.advanced)
                    else:
                        vals=[parse_int(item.value,keys[0]!="rounds")]
                    changes.update(zip(keys,vals))
                save_stats(connect,guild_id,self.result_id,self.member_id,interaction.user.id,changes)
            except (ValueError,sqlite3.Error) as error:
                return await deny(interaction,str(error) if isinstance(error,ValueError) else "Database unavailable; no confirmed change.")
            await interaction.response.send_message(f"Verified stats saved for <@{self.member_id}> on R6 result #{self.result_id}. Reopen Player Profile to view updates. Unknown metrics remain unreported.",ephemeral=True,allowed_mentions=mentions)

    class EntryView(discord.ui.View):
        def __init__(self,owner,results,selected_result=None):
            super().__init__(timeout=600)
            self.owner,self.result_id,self.member_id=owner,selected_result,None
            select=discord.ui.Select(placeholder="Select official result (latest 25)",options=[
                discord.SelectOption(label=f"#{r['id']} · {r['map_name']}"[:100],description=f"{r['opponent']} · {r['our_score']}–{r['their_score']}"[:100],value=str(r["id"]),default=r["id"]==selected_result) for r in results],row=0)
            async def result_select(interaction):
                if not allowed(interaction,True,owner):
                    return await deny(interaction)
                self.result_id=int(select.values[0])
                await interaction.response.defer()
            select.callback=result_select
            self.add_item(select)
            users=discord.ui.UserSelect(placeholder="Select R6 roster player",min_values=1,max_values=1,row=1)
            async def user_select(interaction):
                if not allowed(interaction,True,owner):
                    return await deny(interaction)
                member=roster_member(interaction.guild,users.values[0].id)
                if member is None:
                    self.member_id=None
                    return await deny(interaction,"Choose a current R6 roster member.")
                self.member_id=member.id
                await interaction.response.defer()
            users.callback=user_select
            self.add_item(users)
        async def form(self,interaction,advanced):
            if not allowed(interaction,True,self.owner):
                return await deny(interaction)
            if not self.result_id or not self.member_id or not roster_member(interaction.guild,self.member_id) or not result_row(connect,guild_id,self.result_id):
                return await deny(interaction,"Select a valid official R6 result and player first.")
            if advanced and not stats_row(connect,guild_id,self.result_id,self.member_id):
                return await deny(interaction,"Save basic scoreboard stats first.")
            await interaction.response.send_modal(StatsModal(self.owner,self.result_id,self.member_id,advanced))
        @discord.ui.button(label="Scoreboard Stats",style=discord.ButtonStyle.primary,row=2)
        async def basic(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.form(interaction,False)
        @discord.ui.button(label="Advanced Metrics",style=discord.ButtonStyle.secondary,row=2)
        async def advanced(self,interaction:discord.Interaction,button:discord.ui.Button):
            await self.form(interaction,True)

    class OlderMatchModal(discord.ui.Modal):
        def __init__(self,owner):
            super().__init__(title="R6 | Find older official result",timeout=300)
            self.owner=owner
            self.result_id=discord.ui.TextInput(label="Official result number",max_length=19)
            self.add_item(self.result_id)
        async def on_submit(self,interaction):
            if not allowed(interaction,True,self.owner):
                return await deny(interaction)
            try:
                rid=int(self.result_id.value.strip())
                row=result_row(connect,guild_id,rid) if 0<rid<=2**63-1 else None
            except ValueError:
                row=None
            if row is None:
                return await deny(interaction,"That official R6 result was not found. Use Match History for its ID.")
            await interaction.response.send_message(content="Select the player, then choose Scoreboard Stats or Advanced Metrics. Only enter verified values.",view=EntryView(self.owner,[row],rid),ephemeral=True,allowed_mentions=mentions)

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
        @discord.ui.button(label="Enter Player Stats",emoji="📝",style=discord.ButtonStyle.success,custom_id="oec:r6perf:enter",row=1)
        async def enter(self,interaction:discord.Interaction,button:discord.ui.Button):
            if not allowed(interaction,True):
                return await deny(interaction,"Only R6 captains or administrators can enter and edit stats.")
            rows=query(connect,"SELECT * FROM results WHERE guild=? AND team='R6' ORDER BY id DESC LIMIT 25",(guild_id,))
            if not rows:
                return await deny(interaction,"Record or approve a match result first.")
            await interaction.response.send_message("Select the official match result and player, then choose Scoreboard Stats. Once saved, Advanced Metrics is optional. Blank optional metrics mean unknown, not zero.",view=EntryView(interaction.user.id,rows),ephemeral=True,allowed_mentions=mentions)
        @discord.ui.button(label="Find Older Match",style=discord.ButtonStyle.secondary,custom_id="oec:r6perf:older",row=1)
        async def older(self,interaction:discord.Interaction,button:discord.ui.Button):
            if not allowed(interaction,True):
                return await deny(interaction,"Only R6 captains or administrators can edit stats.")
            await interaction.response.send_modal(OlderMatchModal(interaction.user.id))

    @bot.listen("on_ready")
    async def r6_performance_ready():
        nonlocal registered
        if not registered:
            bot.add_view(R6PerformancePanel())
            registered=True
        log.info("R6 player performance controls ready")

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
            embed=discord.Embed(title=title,description="Track verified performance across official R6 results. Select a player for their profile or view the current roster overview. Captains: record basic scoreboard data and optional round-tracked metrics.",color=color)
            embed.add_field(name="Scoreboard",value="Rounds, K/D/A, K/D ratio, kills/deaths/assists per round, KOST (%), points and headshot kills if known.",inline=False)
            embed.add_field(name="Advanced",value="Opening duels, trade kills and traded deaths, plants/defuses, clutch wins/attempts, rounds survived and multi-kill rounds.",inline=False)
            embed.add_field(name="How to track",value="KOST = rounds with a kill, objective action, survival or traded death; count each qualifying round once. Opening K/D = first kill/death of each round. Use scoreboard or reviewed round/VOD data; enter '-' or leave optional values blank when unknown.",inline=False)
            embed.set_footer(text="No AI or paid API • Manual verified player stats • Periods use result recording dates")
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
