"""Read-only final permission audit using live role, member and raw channel inventory."""
import logging
from collections import Counter
from io import BytesIO

import discord
from discord import app_commands
import tickets
from config import ZOMBOID_CATEGORY,ZOMBOID_ACCESS_FLAGS

log=logging.getLogger("orbital-command.permission-audit")
# Stable Discord permission flag names; resolve bits against the installed library.
FLAGS=("administrator","manage_guild","manage_roles","manage_channels","manage_webhooks",
       "kick_members","ban_members","moderate_members","manage_messages","manage_threads",
       "manage_events","mention_everyone","view_audit_log")
BITS={name:discord.Permissions.VALID_FLAGS[name] for name in (*FLAGS,"view_channel","send_messages",
    "read_message_history","connect","speak","embed_links","attach_files","use_application_commands")}
ADMIN=BITS["administrator"]
VIEW=BITS["view_channel"]
RISK=sum(BITS[n] for n in FLAGS)
ALL=discord.Permissions.all().value


def effective_permissions(guild_id,role_bits,role_ids,overwrites,member_id=None,owner_id=None):
    """Discord's role union and overwrite precedence; implicit access is checked by caller."""
    roles=set(role_ids)-{guild_id}
    base=role_bits[guild_id]
    for role_id in roles:
        base|=role_bits[role_id]
    if (member_id is not None and member_id==owner_id) or base&ADMIN:
        return ALL
    everyone_deny=everyone_allow=role_deny=role_allow=member_deny=member_allow=0
    for target,kind,allow,deny in overwrites:
        if kind==0 and target==guild_id:
            everyone_deny|=deny
            everyone_allow|=allow
        elif kind==0 and target in roles:
            role_deny|=deny
            role_allow|=allow
        elif kind==1 and member_id is not None and target==member_id:
            member_deny|=deny
            member_allow|=allow
    base=(base&~everyone_deny)|everyone_allow
    base=(base&~role_deny)|role_allow
    return (base&~member_deny)|member_allow


def parse_channels(raw):
    if not isinstance(raw,list):
        raise ValueError("Expected channel inventory list")
    channels={}
    for item in raw:
        channel_id=int(item["id"])
        if channel_id in channels or type(item["type"]) is not int or not isinstance(item["name"],str):
            raise ValueError("Malformed/duplicate channel record")
        parent=int(item["parent_id"]) if item.get("parent_id") is not None else None
        overwrites=None
        if isinstance(item.get("permission_overwrites"),list):
            overwrites=[]
            targets=set()
            for ow in item["permission_overwrites"]:
                target=int(ow["id"]);kind=ow["type"]
                if kind not in (0,1) or (kind,target) in targets:
                    raise ValueError("Malformed/duplicate permission overwrite")
                allow,deny=int(ow["allow"]),int(ow["deny"])
                if allow<0 or deny<0:
                    raise ValueError("Negative permission overwrite")
                targets.add((kind,target))
                overwrites.append((target,kind,allow,deny))
        channels[channel_id]={"id":channel_id,"name":item["name"],"type":item["type"],"parent":parent,"overwrites":overwrites}
    return channels


def permission_flags(value,names=FLAGS):
    return ", ".join(n for n in names if value&BITS[n]) or "none"


def missing_flags(value,names):
    return [n for n in names if not value&BITS[n]]


def audit_snapshot(guild_id,owner_id,bot_id,roles,members,channels,staff_names,game_names,category_key,channel_key,ticket_rows):
    issues=[];warnings=[];passes=[];details=[]
    roles_by_id={r.id:r for r in roles}
    role_bits={r.id:r.permissions.value for r in roles}
    def problem(text):issues.append(text)
    def warn(text):warnings.append(text)
    def ok(text):passes.append(text)
    if guild_id not in role_bits or bot_id not in members:
        return ["Missing everyone role or bot membership; cannot verify."],[],[],[]
    names=Counter(r.name for r in roles)
    expected=set(staff_names)|{"R6 Team","CS2 Team","Team Captain","Community Member","Content Creator"}
    unique={}
    for name in sorted(expected):
        matches=[r for r in roles if r.name==name]
        if len(matches)!=1 or matches[0].managed:
            problem(f"Expected one non-managed {name} role; found {len(matches)}.")
        else:
            unique[name]=matches[0].id
    if len(unique)==len(expected):
        ok("All expected staff, team and community roles are unique.")
    for name,count in sorted(names.items()):
        if count>1 and name not in expected:
            warn(f"Duplicate role name: {name} ({count}).")
    staff_ids={unique[n] for n in staff_names if n in unique}
    team_ids={team:unique.get(f"{team} Team") for team in ("R6","CS2")}
    bot_roles=members[bot_id]["roles"]
    bot_base=effective_permissions(guild_id,role_bits,bot_roles,[],bot_id,owner_id)
    bot_top=max((roles_by_id[r] for r in bot_roles if r in roles_by_id),default=roles_by_id[guild_id])
    if missing_flags(bot_base,("manage_roles","manage_channels")):
        problem("Bot lacks Manage Roles or Manage Channels.")
    if bot_base&ADMIN:
        warn("Orbital Command has Administrator; review whether full administrator access is necessary.")
    for role in roles:
        flags=role.permissions.value&RISK
        if flags:
            details.append(f"{role.name} ({role.id}){' [managed]' if role.managed else ''}: {permission_flags(flags)}")
        if role.id==guild_id and flags:
            problem(f"@everyone has privileged server permissions: {permission_flags(flags)}.")
        elif role.id not in staff_ids and not role.managed and flags:
            problem(f"Non-staff role {role.name} has privileged server permissions: {permission_flags(flags)}.")
        elif role.id in staff_ids and role.permissions.value&ADMIN and role.name not in ("OEC Owner","OEC Executive"):
            warn(f"{role.name} has Administrator; confirm this broad access is intended.")
        elif role.managed and flags:
            warn(f"Managed role {role.name} has privileged server permissions; review its integration.")
    for mid,member in members.items():
        specs=member["roles"]
        value=effective_permissions(guild_id,role_bits,specs,[],mid,owner_id)
        if member["bot"] and value&ADMIN:
            warn(f"Bot {member['name']} ({mid}) has Administrator.")
        if not member["bot"] and mid!=owner_id and value&ADMIN and not (specs&staff_ids):
            problem(f"Human {member['name']} ({mid}) has Administrator without an approved staff role.")

    def role_assignable(role):
        return not role.managed and role.id!=guild_id and role<bot_top and bool(bot_base&BITS["manage_roles"])
    pz_categories=[c["id"] for c in channels.values() if c["type"]==4 and category_key(c["name"])==ZOMBOID_CATEGORY]
    pz_scope=pz_categories[0] if len(pz_categories)==1 else None
    pz_mask=discord.Permissions(**{flag:True for flag in ZOMBOID_ACCESS_FLAGS}).value
    pz_role_id=None
    for name in game_names:
        matches=[r for r in roles if r.name.casefold()==name.casefold()]
        if len(matches)!=1:
            problem(f"Game role {name}: {len(matches)} matching roles.")
            continue
        role=matches[0]
        reasons=[]
        if not role_assignable(role):
            reasons.append("not assignable by bot")
        if role.permissions.value:
            reasons.append("nonzero server permissions")
        if name.casefold()=="zomboid":
            pz_role_id=role.id
        grants=[ch["name"] for ch in channels.values() if ch["overwrites"] is not None and any(kind==0 and target==role.id and allow and not (name.casefold()=="zomboid" and pz_scope is not None and (ch["id"]==pz_scope or ch["parent"]==pz_scope) and not (allow&~pz_mask)) for target,kind,allow,deny in ch["overwrites"])]
        if grants:
            reasons.append("channel allows: "+", ".join(grants[:10]))
        if reasons:
            problem(f"Game role {name}: "+"; ".join(reasons))
        else:
            ok(f"Game role {name}: no server privileges; dedicated category access only, assignable." if name.casefold()=="zomboid" else f"Game role {name}: no privileges or explicit channel grants, assignable.")
    for name in ("Community Member","R6 Team","CS2 Team"):
        if name in unique and not role_assignable(roles_by_id[unique[name]]):
            problem(f"{name} cannot be assigned by Orbital Command.")
    if "Community Member" in unique and role_bits[unique["Community Member"]]:
        problem("Community Member has server permissions; default-role assignment expects zero server permissions.")

    categories={}
    expected_cats=("START HERE","OEC COMMUNITY","OEC CONTENT","OEC STAFF","OEC R6 TEAM","OEC CS2 TEAM","OEC SUPPORT TICKETS","OEC SUPPORT ARCHIVE")
    expected_cats=(*expected_cats,ZOMBOID_CATEGORY)
    for name in expected_cats:
        found=[c for c in channels.values() if c["type"]==4 and category_key(c["name"])==name]
        if len(found)!=1:
            problem(f"Category {name}: expected one, found {len(found)}.")
        else:
            categories[name]=found[0]["id"]
    for ch in channels.values():
        if ch["overwrites"] is None:
            warn(f"Channel {ch['name']} ({ch['id']}, type {ch['type']}): missing overwrite data; not fully verified.")
    # Review privileged channel-specific grants even when a role is not a member
    # of a protected division. Member-specific grants can bypass ordinary role policy.
    for ch in channels.values():
        if ch["overwrites"] is None:
            continue
        for target,kind,allow,deny in ch["overwrites"]:
            risky=allow&RISK
            if not risky:
                continue
            if kind==0:
                role=roles_by_id.get(target)
                if role is None:
                    warn(f"{ch['name']}: overwrite references unknown role {target}.")
                elif target not in staff_ids and not role.managed and not role.permissions.value&ADMIN:
                    problem(f"{ch['name']}: non-staff role {role.name} gets channel privileges: {permission_flags(risky)}.")
            else:
                member=members.get(target)
                if member is None:
                    warn(f"{ch['name']}: overwrite references unknown member {target}.")
                elif not member["bot"] and target!=owner_id and not member["roles"]&staff_ids and not effective_permissions(guild_id,role_bits,member["roles"],[],target,owner_id)&ADMIN:
                    problem(f"{ch['name']}: non-staff member {member['name']} gets channel privileges: {permission_flags(risky)}.")
    by_category={v:k for k,v in categories.items()}
    tickets_by_channel={r["channel"]:r for r in ticket_rows if r["channel"]}
    checked=0
    missing_bot=0
    for ch in channels.values():
        cat=by_category.get(ch["id"] if ch["type"]==4 else ch["parent"])
        if cat not in ("OEC STAFF","OEC R6 TEAM","OEC CS2 TEAM","OEC SUPPORT TICKETS","OEC SUPPORT ARCHIVE",ZOMBOID_CATEGORY):
            continue
        label=f"{cat} / {ch['name']} ({ch['id']})"
        ow=ch["overwrites"]
        if ow is None:
            problem(f"{label}: protected channel permissions could not be checked.")
            continue
        ticket=tickets_by_channel.get(ch["id"])
        opener=None
        if cat==ZOMBOID_CATEGORY:
            allowed_roles=staff_ids|({pz_role_id}-{None})
        elif cat=="OEC STAFF":
            allowed_roles=staff_ids
        elif cat in ("OEC R6 TEAM","OEC CS2 TEAM"):
            team="R6" if cat=="OEC R6 TEAM" else "CS2"
            allowed_roles={team_ids[team]}-{None}
        else:
            allowed_roles=staff_ids
            if ch["type"]!=4:
                if ticket is None:
                    warn(f"{label}: unrecognized support channel; audit treats it as staff-only.")
                else:
                    opener=ticket["opener"]
                    if (ticket["status"]=="open" and cat=="OEC SUPPORT ARCHIVE") or (ticket["status"] in ("closed","accepted","declined") and cat=="OEC SUPPORT TICKETS"):
                        warn(f"{label}: ticket state and category differ; verify its archive placement.")
        # Administrator/owner bypass is explicitly excluded from private-channel expectations.
        bad_roles=[];bad_members=[];denied_members=[];closed_writers=[]
        if effective_permissions(guild_id,role_bits,[],ow)&VIEW:
            bad_roles.append("@everyone")
        for role in roles:
            if role.id==guild_id or role.id in allowed_roles or role.permissions.value&ADMIN or role.is_bot_managed():
                continue
            if effective_permissions(guild_id,role_bits,[role.id],ow)&VIEW:
                bad_roles.append(role.name)
        for mid,m in members.items():
            specs=m["roles"]
            base=effective_permissions(guild_id,role_bits,specs,[],mid,owner_id)
            permissions=effective_permissions(guild_id,role_bits,specs,ow,mid,owner_id)
            if m["bot"] or base&ADMIN:
                continue
            authorized=bool(specs&allowed_roles) or mid==opener
            if not authorized and permissions&VIEW:
                bad_members.append(f"{m['name']} ({mid})")
            if authorized and not permissions&VIEW:
                denied_members.append(f"{m['name']} ({mid})")
            if ticket and mid==opener and ticket["status"] in ("closed","accepted","declined") and permissions&VIEW and permissions&BITS["send_messages"]:
                closed_writers.append(m["name"])
        if bad_roles:
            problem(f"{label}: unauthorized role visibility: "+", ".join(bad_roles[:15])+ (f" (+{len(bad_roles)-15})" if len(bad_roles)>15 else ""))
        if bad_members:
            problem(f"{label}: {len(bad_members)} unauthorized human(s): "+", ".join(bad_members[:10]))
        if denied_members:
            warn(f"{label}: {len(denied_members)} expected human(s) cannot view: "+", ".join(denied_members[:10]))
        if cat in ("OEC R6 TEAM","OEC CS2 TEAM") and ch["type"] in (0,2) and allowed_roles:
            required_team=("view_channel","connect","speak") if ch["type"]==2 else ("view_channel","send_messages","read_message_history")
            team_permission=effective_permissions(guild_id,role_bits,allowed_roles,ow)
            missing_team=missing_flags(team_permission,required_team)
            if missing_team:
                problem(f"{label}: ordinary team role missing {', '.join(missing_team)}.")
        if cat==ZOMBOID_CATEGORY and ch["type"] in (0,2) and pz_role_id is not None:
            required_pz=("view_channel","connect","speak") if ch["type"]==2 else ("view_channel","send_messages","read_message_history")
            pz_permission=effective_permissions(guild_id,role_bits,{pz_role_id},ow)
            missing_pz=missing_flags(pz_permission,required_pz)
            if missing_pz:
                problem(f"{label}: Zomboid role missing {', '.join(missing_pz)}.")
        if closed_writers:
            problem(f"{label}: closed ticket opener can still send messages.")
        bot_access=effective_permissions(guild_id,role_bits,bot_roles,ow,bot_id,owner_id)
        # Bot must see each protected resource; text management surfaces also need history and send/embed.
        required=("view_channel","send_messages","read_message_history","embed_links") if ch["name"] and (channel_key(ch["name"]) in ("staff-dashboard","mod-logs","scrim-scheduling","match-results") or ticket is not None) else ("view_channel",)
        missing=missing_flags(bot_access,required)
        if missing:
            missing_bot+=1
            warn(f"{label}: bot missing {', '.join(missing)}.")
        checked+=1
    ok(f"Checked {checked} protected categories/channels for effective human and hypothetical role visibility.")
    for row in ticket_rows:
        if row["status"]=="open":
            ch=channels.get(row["channel"])
            if not ch or by_category.get(ch["parent"])!="OEC SUPPORT TICKETS":
                problem(f"Open ticket #{row['id']} is missing or outside Support Bay.")

    if "OEC COMMUNITY" in categories and "Community Member" in unique:
        parent=categories["OEC COMMUNITY"]
        ordinary=[unique["Community Member"]]
        for name,required in (("general",("view_channel","send_messages","read_message_history")),("General Voice",("view_channel","connect","speak"))):
            matches=[ch for ch in channels.values() if ch["parent"]==parent and channel_key(ch["name"])==name]
            if len(matches)!=1 or matches[0]["overwrites"] is None:
                problem(f"Ordinary member {name}: channel missing, duplicate or permissions unavailable.")
                continue
            missing=missing_flags(effective_permissions(guild_id,role_bits,ordinary,matches[0]["overwrites"]),required)
            if missing:
                problem(f"Ordinary Community Member access to {name}: missing {', '.join(missing)}.")
            else:
                ok(f"Ordinary Community Member access to {name}: verified.")
    if "START HERE" in categories and "Community Member" in unique:
        for name in ("welcome","rules","announcements","roles"):
            found=[ch for ch in channels.values() if ch["parent"]==categories["START HERE"] and channel_key(ch["name"])==name and ch["type"]==0]
            if len(found)!=1 or found[0]["overwrites"] is None or not effective_permissions(guild_id,role_bits,[unique["Community Member"]],found[0]["overwrites"])&VIEW:
                problem(f"Ordinary Community Member cannot verify visibility of {name}.")
            else:
                ok(f"Ordinary Community Member can view {name}.")
    for logical,name in (("START HERE","roles"),("OEC STAFF","staff-dashboard"),("OEC STAFF","mod-logs"),
                         ("OEC R6 TEAM","scrim-scheduling"),("OEC CS2 TEAM","scrim-scheduling"),
                         ("OEC R6 TEAM","match-results"),("OEC CS2 TEAM","match-results")):
        if logical in categories:
            count=sum(ch["parent"]==categories[logical] and ch["type"]==0 and channel_key(ch["name"])==name for ch in channels.values())
            if count!=1:
                problem(f"{logical}: expected one {name} text channel, found {count}.")
    return issues,warnings,passes,details


def register_final_audit(bot,guild_id,staff_names,game_names,category_key,channel_key):
    @bot.tree.command(name="final_permissions_audit",description="Read-only complete OEC role and protected channel permission review")
    @app_commands.default_permissions(administrator=True)
    async def final_permissions_audit(interaction:discord.Interaction):
        if interaction.guild_id!=guild_id or not isinstance(interaction.user,discord.Member) or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message("OEC administrators only.",ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        guild=interaction.guild
        mentions=discord.AllowedMentions.none()
        try:
            roles=await guild.fetch_roles()
            channels=parse_channels(await guild._state.http.get_all_guild_channels(guild.id))
            role_ids={r.id for r in roles}
            members={}
            async for member in guild.fetch_members(limit=None):
                ids=set(member._roles)
                if not ids<=role_ids or member.id in members:
                    raise ValueError("Member roles changed or duplicate member during audit")
                members[member.id]={"name":member.name,"bot":member.bot,"roles":ids}
            if guild.member_count is not None and len(members)!=guild.member_count:
                raise ValueError(f"Membership count changed or incomplete ({len(members)} fetched, {guild.member_count} expected)")
            if not bot.user:
                raise ValueError("Bot identity unavailable")
            rows=tickets.read("SELECT id,channel,opener,status FROM tickets WHERE guild=? AND channel IS NOT NULL",(guild_id,))
            issues,warnings,passes,details=audit_snapshot(guild_id,guild.owner_id,bot.user.id,roles,members,channels,staff_names,game_names,category_key,channel_key,rows)
        except Exception:
            log.exception("Final permission audit could not verify complete inventory")
            return await interaction.followup.send("Permission audit incomplete: live roles, channels or member inventory could not be fully verified. No changes made. Retry when membership is stable.",ephemeral=True)
        report=["OEC FINAL PERMISSIONS AUDIT — PRIVATE, READ ONLY",f"Inventory: {len(roles)} roles, {len(channels)} channels/categories, {len(members)} members.",
                "Administrator/owner bypasses channel restrictions by design. Managed integrations and bot accounts are listed for review.",
                "Effective permissions calculated from current role union and raw channel overwrites. This is a point-in-time check, not an in-client impersonation test.",
                "\nISSUES",*(issues or ["None"]),"\nWARNINGS / REVIEW",*(warnings or ["None"]),"\nCHECKS",*(passes or ["None"]),
                "\nPRIVILEGED ROLE GRANTS",*(details or ["None"])]
        data="\n".join(report).encode("utf-8")
        # Bound output if the server has an unusually large inventory.
        if len(data)>7500000:
            data=data[:7499900].decode("utf-8","ignore").encode("utf-8")+b"\n[Report truncated; further review required.]"
            warnings.append("Report truncated.")
        await interaction.followup.send(
            f"Final permissions audit: **{len(issues)} issues · {len(warnings)} review items**.\n"
            "No permissions or roles were changed. Review the private report before considering the server launch-ready.",
            file=discord.File(BytesIO(data),filename="oec-final-permissions-audit.txt"),ephemeral=True,allowed_mentions=mentions)
