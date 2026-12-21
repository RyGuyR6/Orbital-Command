import logging
import os
from datetime import timedelta

import discord
from discord import app_commands
from discord.ext import commands

from config import (ACCENT_COLOR, DEFAULT_ROLE, LAYOUT, ROLES, STAFF_ROLES, ZOMBOID_CATEGORY, ZOMBOID_THEME, ZOMBOID_CHANNELS, ZOMBOID_ACCESS_FLAGS)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("orbital-command")

intents = discord.Intents.default()
intents.members = True
intents.message_content = True
intents.moderation = True


def role_named(guild: discord.Guild, name: str):
    return discord.utils.get(guild.roles, name=name)



# Logical names stay stable for bot commands while presentation names can change.
CATEGORY_THEME = {
    ZOMBOID_CATEGORY: ZOMBOID_THEME,
    "START HERE": "🛰️・MISSION CONTROL",
    "OEC COMMUNITY": "🌌・THE ORBIT",
    "OEC R6 TEAM": "🔴・R6 DIVISION",
    "OEC CS2 TEAM": "🔵・CS2 DIVISION",
    "OEC CONTENT": "📺・BROADCAST STATION",
    "OEC STAFF": "🔒・COMMAND DECK",
    "OEC SUPPORT TICKETS": "🎫・SUPPORT BAY",
    "OEC SUPPORT ARCHIVE": "📁・SUPPORT ARCHIVE",
}
CHANNEL_THEME = {
    "notes": "📝・notes",
    "pz-server-info": "📡・pz-server-info",
    "pz-chat": "💬・pz-chat",
    "pz-looking-for-group": "🧭・pz-looking-for-group",
    "pz-screenshots": "📸・pz-screenshots",
    "Survivor Comms": "🎙️・Survivor Comms",
    "Safehouse": "🏕️・Safehouse",
    "welcome": "👋・welcome",
    "support": "📨・support",
    "rules": "📜・rules",
    "announcements": "📡・announcements",
    "roles": "🎖️・roles",
    "general": "💬・general",
    "clips-and-media": "🎬・clips-and-media",
    "looking-for-group": "🎮・looking-for-group",
    "General Voice": "🔊・General Voice",
    "➕ Join to Create": "➕・Launch a Lobby",
    "lobby-controls": "🎛️・lobby-controls",
    "r6-patch-notes": "📡・r6-patch-notes",
    "cs2-patch-notes": "📡・cs2-patch-notes",
    "team-updates": "📡・team-updates",
    "team-chat": "💬・team-chat",
    "scrim-scheduling": "📅・team-schedule",
    "team-roster": "📋・team-roster",
    "weekly-availability": "📆・weekly-availability",
    "scrim-central": "🎯・scrim-central",
    "strategy-room": "🧠・strategy-room",
    "vod-review": "🎥・vod-review",
    "Team Comms": "🎙️・Team Comms",
    "Practice Room": "🎯・Practice Room",
    "match-results": "🏆・match-results",
    "r6-scrims": "🎯・r6-scrims",
    "cs2-scrims": "🎯・cs2-scrims",
    "R6 Team Voice": "🔊・R6 Team Voice",
    "CS2 Team Voice": "🔊・CS2 Team Voice",
    "content-drops": "🎬・content-drops",
    "going-live": "🔴・going-live",
    "creator-chat": "💬・creator-chat",
    "Creator Lounge": "🔊・Creator Lounge",
    "staff-chat": "💬・staff-chat",
    "staff-dashboard": "🎛️・staff-dashboard",
    "audit-log": "🛡️・audit-log",
    "bot-updates": "🚀・bot-updates",
    "inactivity-log": "💤・inactivity-log",
    "mod-logs": "🛡️・mod-logs",
    "join-leave-logs": "📋・join-leave-logs",
    "Staff Room": "🔊・Staff Room",
}


def theme_equal(first, second):
    return first.replace("\ufe0f", "").replace("\ufe0e", "") == second.replace("\ufe0f", "").replace("\ufe0e", "")


def category_key(name):
    if name.casefold() in (ZOMBOID_CATEGORY.casefold(),ZOMBOID_THEME.casefold()):
        return ZOMBOID_CATEGORY
    return next((key for key, value in CATEGORY_THEME.items() if theme_equal(value, name)), name)


def channel_key(name):
    # Legacy and new team operations names resolve to the same logical key.
    if any(theme_equal(name, alias) for alias in ("scrim-scheduling","📅・scrim-scheduling","team-operations","📅・team-operations","team-schedule","📅・team-schedule")):
        return "scrim-scheduling"
    for legacy in ("r6-scrims","cs2-scrims","R6 Team Voice","CS2 Team Voice"):
        if theme_equal(name, legacy) or theme_equal(name, CHANNEL_THEME[legacy]):
            return "scrim-central" if legacy.endswith("-scrims") else "Team Comms"
    return next((key for key, value in CHANNEL_THEME.items() if theme_equal(value, name)), name)


def themed_channel_name(category, name):
    return CHANNEL_THEME.get(name, name) if category_key(category.name) != category.name else ("team-schedule" if name=="scrim-scheduling" else name)


def categories_named(categories, name):
    return [category for category in categories if category_key(category.name) == name]


def channel_named(guild: discord.Guild, name: str):
    for category_name, channels in LAYOUT:
        if (name, "text") in channels:
            categories = categories_named(guild.categories, category_name)
            if len(categories) != 1:
                return None
            matches = [ch for ch in categories[0].text_channels if channel_key(ch.name) == name]
            return matches[0] if len(matches) == 1 else None
    return None


def staff_only(interaction: discord.Interaction) -> bool:
    member = interaction.user
    return isinstance(member, discord.Member) and (
        member.guild_permissions.administrator
        or any(role.name in STAFF_ROLES for role in member.roles)
    )


class OrbitalCommand(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        self.add_view(GamingRolesView())
        self.add_view(LobbyPanel())
        guild_id = os.getenv("DISCORD_GUILD_ID")
        if guild_id:
            guild = discord.Object(id=int(guild_id))
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            log.info("Synced %s commands to guild %s", len(synced), guild_id)
        else:
            synced = await self.tree.sync()
            log.info("Synced %s global commands", len(synced))


bot = OrbitalCommand()


@bot.event
async def on_ready():
    log.info("Orbital Command ready as %s", bot.user)
    await bot.change_presence(activity=discord.Game(name="over OEC"))


@bot.event
async def on_member_join(member: discord.Member):
    default = role_named(member.guild, DEFAULT_ROLE)
    if default:
        try:
            await member.add_roles(default, reason="Orbital Command default role")
        except discord.Forbidden:
            log.warning("Could not assign default role in %s", member.guild.id)
    target = channel_named(member.guild, "welcome")
    if isinstance(target, discord.TextChannel):
        embed = discord.Embed(
            title="Welcome to OEC",
            description=f"Welcome {member.mention}! Read the rules and introduce yourself.",
            color=ACCENT_COLOR,
        )
        embed.set_thumbnail(url=member.display_avatar.url)
        await target.send(embed=embed)
    await send_log(member.guild, "join-leave-logs", f"📥 {member} joined (`{member.id}`).")


@bot.event
async def on_member_remove(member: discord.Member):
    await send_log(member.guild, "join-leave-logs", f"📤 {member} left (`{member.id}`).")


async def send_log(guild: discord.Guild, channel_name: str, message: str):
    target = channel_named(guild, channel_name)
    if isinstance(target, discord.TextChannel):
        await target.send(message, allowed_mentions=discord.AllowedMentions.none())


async def require_staff(interaction: discord.Interaction) -> bool:
    if staff_only(interaction):
        return True
    await interaction.response.send_message("This command is restricted to OEC staff.", ephemeral=True)
    return False


@bot.tree.command(name="setup", description="Create or repair the OEC roles and channel layout")
@app_commands.default_permissions(administrator=True)
async def setup_server(interaction: discord.Interaction):
    if not interaction.guild or not await require_staff(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    guild = interaction.guild
    created_roles = []
    created_channels = []

    legacy_player_role = None
    if role_named(guild, "R6 Team") is None:
        legacy_player_role = role_named(guild, "OEC Player")
        if legacy_player_role is not None:
            await legacy_player_role.edit(name="R6 Team", reason="OEC competitive role rename")

    for name, color, staff in reversed(ROLES):
        if role_named(guild, name) or (name == "R6 Team" and legacy_player_role is not None):
            continue
        permissions = discord.Permissions.none()
        if staff:
            permissions.update(
                view_audit_log=True,
                manage_messages=True,
                moderate_members=True,
                kick_members=True,
            )
        await guild.create_role(
            name=name,
            colour=discord.Colour(color),
            permissions=permissions,
            reason=f"Orbital Command setup by {interaction.user}",
        )
        created_roles.append(name)

    staff_roles = [r for r in guild.roles if r.name in STAFF_ROLES]
    for category_name, channels in LAYOUT:
        matches = categories_named(guild.categories, category_name)
        if len(matches) > 1:
            return await interaction.followup.send(f"Resolve duplicate categories for {category_name}.", ephemeral=True)
        category = matches[0] if matches else None
        if category is None:
            overwrites = {}
            if category_name == "OEC STAFF":
                overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
                for role in staff_roles:
                    overwrites[role] = discord.PermissionOverwrite(view_channel=True)
            category = await guild.create_category(category_name, overwrites=overwrites, reason="Orbital Command setup")
            created_channels.append(category_name)
        for name, kind in channels:
            existing = category.voice_channels if kind == "voice" else category.text_channels
            if any(channel_key(ch.name) == name for ch in existing):
                continue
            if kind == "voice":
                await guild.create_voice_channel(themed_channel_name(category, name), category=category, reason="Orbital Command setup")
            else:
                await guild.create_text_channel(themed_channel_name(category, name), category=category, reason="Orbital Command setup")
            created_channels.append(name)

    await interaction.followup.send(
        f"Setup complete. Created **{len(created_roles)}** roles and **{len(created_channels)}** categories/channels. "
        "Existing items were left in place.",
        ephemeral=True,
    )


@bot.tree.command(name="server_status", description="Show Orbital Command and server health")
async def server_status(interaction: discord.Interaction):
    guild = interaction.guild
    if not guild:
        return await interaction.response.send_message("Use this inside the OEC server.", ephemeral=True)
    latency = round(bot.latency * 1000)
    embed = discord.Embed(title="Orbital Command Status", color=ACCENT_COLOR)
    embed.add_field(name="Latency", value=f"{latency} ms")
    embed.add_field(name="Members", value=str(guild.member_count))
    embed.add_field(name="Managed roles", value=f"{sum(role_named(guild, r[0]) is not None for r in ROLES)}/{len(ROLES)}")
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="permissions_audit", description="Check managed roles and risky permissions")
async def permissions_audit(interaction: discord.Interaction):
    if not interaction.guild or not await require_staff(interaction):
        return
    guild = interaction.guild
    missing = [name for name, _, _ in ROLES if not role_named(guild, name)]
    roles = await guild.fetch_roles()
    expected_names = ("OEC Owner", "OEC Executive")
    expected_ids = set()
    for name in expected_names:
        matches = [role for role in roles if role.name == name]
        if len(matches) == 1 and not matches[0].managed:
            expected_ids.add(matches[0].id)
    approved = [role.name for role in roles if role.id in expected_ids and role.permissions.administrator]
    risky = [
        f"{role.name} ({role.id})" for role in roles
        if role.permissions.administrator and role.id not in expected_ids
    ]
    lines = [
        f"Missing managed roles: {', '.join(missing) if missing else 'none'}",
        f"Approved roles with Administrator: {', '.join(approved) if approved else 'none'}",
        f"Unexpected administrator roles: {', '.join(risky) if risky else 'none'}",
        "Excluded roles Partner/Veteran: not managed by Orbital Command",
    ]
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


OEC_ROLE_MIGRATION = {
    "Owner": "OEC Owner",
    "Admin": "OEC Executive",
    "Community": "Community Member",
    "R6 Comp": "R6 Team",
}


@bot.tree.command(name="migrate_staff", description="Preview or copy legacy OEC member role assignments")
@app_commands.default_permissions(administrator=True)
async def migrate_staff(interaction: discord.Interaction, apply: bool = False):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    roles = await guild.fetch_roles()
    members = [member async for member in guild.fetch_members(limit=None) if not member.bot]
    assignments = []
    problems = []
    for old_name, new_name in OEC_ROLE_MIGRATION.items():
        sources = [role for role in roles if role.name == old_name]
        targets = [role for role in roles if role.name == new_name]
        if len(sources) != 1 or len(targets) != 1 or not targets[0].is_assignable():
            problems.append(f"{old_name} → {new_name}: expected one source and one assignable target.")
            continue
        source, target = sources[0], targets[0]
        assignments.extend((member, target) for member in members if source in member.roles)
    if problems:
        return await interaction.followup.send("\n".join(problems), ephemeral=True)
    if not apply:
        lines = [f"{member.name} → {role.name}" for member, role in assignments]
        from io import BytesIO
        report = "\n".join(lines) or "No eligible members found."
        return await interaction.followup.send(file=discord.File(BytesIO(report.encode()), filename="oec-role-migration.txt"), ephemeral=True)
    added = 0
    for member, role in assignments:
        if role in member.roles:
            continue
        try:
            await member.add_roles(role, reason="OEC staff migration confirmed by a Discord administrator")
        except discord.HTTPException:
            return await interaction.followup.send(
                f"Stopped after adding {added} assignments. Check role permissions, then rerun.",
                ephemeral=True,
            )
        added += 1
    await interaction.followup.send(f"Added {added} role assignments.", ephemeral=True)



@bot.tree.command(name="archive_legacy", description="Preview or archive channels outside the new OEC layout")
@app_commands.default_permissions(administrator=True)
async def archive_legacy(interaction: discord.Interaction, apply: bool = False):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    inventory_note = ""
    try:
        channels = await guild.fetch_channels()
    except discord.InvalidData as error:
        channels = list(guild.channels)
        inventory_note = f" Used the Discord channel cache. Review skipped channels manually (\x60{error}\x60)."
    layout_names = {name for name, _ in LAYOUT}
    categories = [c for c in channels if isinstance(c, discord.CategoryChannel)]
    keep = {c.id for c in categories if category_key(c.name) in layout_names}
    if len(keep) != len(layout_names) or {category_key(c.name) for c in categories if c.id in keep} != layout_names:
        return await interaction.followup.send("Expected exactly one of each new OEC category. Check the layout first.", ephemeral=True)
    # The private team categories are optional until setup_team_channels has run.
    keep.update(c.id for c in categories if category_key(c.name) in TEAM_CATEGORIES.values() or category_key(c.name)==ZOMBOID_CATEGORY or c.name == "OEC COMPETITIVE")
    archives = [c for c in categories if c.name.startswith("OEC LEGACY ARCHIVE ")]
    archived = {c.id for c in archives}
    candidates = [
        c for c in channels if not isinstance(c, discord.CategoryChannel)
        and c.category_id not in keep | archived
    ]
    targets = [c for c in candidates if isinstance(c, (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel, discord.StageChannel))]
    unsupported = [c for c in candidates if c not in targets]
    if not apply:
        from io import BytesIO
        lines = [f"{c.category.name if c.category else '(uncategorized)'} / {c.name} ({c.id})" for c in targets]
        lines.extend(f"Unsupported, review manually: {c.name} ({c.id})" for c in unsupported)
        return await interaction.followup.send(
            f"{len(targets)} channels ready to archive. Discord administrators retain access.{inventory_note}",
            file=discord.File(BytesIO(("\n".join(lines) or "No legacy channels found.").encode()), filename="oec-archive-preview.txt"),
            ephemeral=True,
        )
    permissions = guild.me.guild_permissions
    if not (permissions.manage_channels and permissions.manage_roles):
        return await interaction.followup.send("Orbital Command needs Manage Channels and Manage Roles.", ephemeral=True)
    overwrites = {guild.default_role: discord.PermissionOverwrite(
        view_channel=False, send_messages=False, send_messages_in_threads=False, connect=False,
    )}
    category = None
    moved = 0
    try:
        for channel in targets:
            if moved % 45 == 0:
                used_names = {c.name for c in categories}
                number = 1
                while f"OEC LEGACY ARCHIVE {number}" in used_names:
                    number += 1
                category = await guild.create_category(f"OEC LEGACY ARCHIVE {number}", overwrites=overwrites, reason="OEC legacy archive")
                categories.append(category)
            await channel.edit(category=category, sync_permissions=True, reason="OEC legacy archive")
            moved += 1
    except discord.HTTPException as error:
        log.exception("OEC archive stopped")
        return await interaction.followup.send(f"Archived {moved} channels before Discord stopped the move (code {error.code}). Rerun the preview to see what remains.", ephemeral=True)
    await interaction.followup.send(
        f"Archived {moved} channels. {len(unsupported)} unsupported channels need manual review. Old category containers still exist.{inventory_note}",
        ephemeral=True,
    )


TEAM_CATEGORIES = {"R6": "OEC R6 TEAM", "CS2": "OEC CS2 TEAM"}
TEAM_CHANNEL_SPECS = (("team-updates","text"),("team-roster","text"),("scrim-scheduling","text"),("weekly-availability","text"),
    ("scrim-central","text"),("strategy-room","text"),("vod-review","text"),("match-results","text"),
    ("team-chat","text"),("Team Comms","voice"),("Practice Room","voice"))


@bot.tree.command(name="setup_team_channels", description="Set up complete private team categories and retire shared competitive channels")
@app_commands.default_permissions(administrator=True)
async def setup_team_channels(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    me = guild.me
    if me is None or not (me.guild_permissions.manage_channels and me.guild_permissions.manage_roles):
        return await interaction.followup.send("Orbital Command needs Manage Channels and Manage Roles.", ephemeral=True)

    shared = [c for c in guild.categories if c.name == "OEC COMPETITIVE"]
    if len(shared) > 1:
        return await interaction.followup.send("Resolve duplicate OEC COMPETITIVE categories before migration.", ephemeral=True)
    legacy = shared[0] if shared else None
    roles = await guild.fetch_roles()
    plans = []
    migrating_ids = set()
    for label, category_name in TEAM_CATEGORIES.items():
        matches = [r for r in roles if r.name == f"{label} Team"]
        if len(matches) != 1 or matches[0].managed:
            return await interaction.followup.send(f"Expected exactly one {label} Team role.", ephemeral=True)
        role = matches[0]
        categories = categories_named(guild.categories, category_name)
        if len(categories) > 1:
            return await interaction.followup.send(f"Resolve duplicate categories named {category_name}.", ephemeral=True)
        destination = categories[0] if categories else None
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False, connect=False),
            role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, connect=True, speak=True),
            me: discord.PermissionOverwrite(view_channel=True, manage_channels=True, manage_roles=True),
        }
        # Shared history is never assigned to just one roster. Only already team-specific
        # channels are moved; both rosters get fresh versions of the shared channels.
        team_specific = {"scrim-central":f"{label.lower()}-scrims","Team Comms":f"{label} Team Voice"}
        specs = tuple((name,discord.VoiceChannel if kind=="voice" else discord.TextChannel) for name,kind in TEAM_CHANNEL_SPECS)
        expected = {name for name, _ in specs}
        if destination and any(channel_key(ch.name) not in expected and not ch.permissions_synced for ch in destination.channels):
            return await interaction.followup.send(f"{category_name} has additional channels with custom permissions. Review them before running setup.", ephemeral=True)
        operations = []
        for name, kind in specs:
            candidates = list(destination.channels) if destination else []
            if legacy and name in team_specific:
                old_name=team_specific[name]
                candidates += [ch for ch in legacy.channels if theme_equal(ch.name,old_name) or theme_equal(ch.name,CHANNEL_THEME[old_name])]
            found = [ch for ch in candidates if channel_key(ch.name) == name]
            if len(found) > 1 or (found and not isinstance(found[0], kind)):
                return await interaction.followup.send(f"Resolve duplicate or mismatched channels named {name} in {category_name}.", ephemeral=True)
            if found and legacy and found[0].category_id == legacy.id:
                migrating_ids.add(found[0].id)
            operations.append((name, kind, found[0] if found else None))
        plans.append((category_name, destination, overwrites, operations))

    archive_children = [ch for ch in legacy.channels if ch.id not in migrating_ids] if legacy else []
    if any(not isinstance(ch, (discord.TextChannel, discord.VoiceChannel, discord.ForumChannel, discord.StageChannel)) for ch in archive_children):
        return await interaction.followup.send("The shared category contains unsupported channel types. Review them manually before migration.", ephemeral=True)

    finished = []
    try:
        for category_name, destination, overwrites, operations in plans:
            if destination is None:
                destination = await guild.create_category(category_name, overwrites=overwrites, reason="OEC private team category")
            elif destination.overwrites != overwrites:
                destination = await destination.edit(overwrites=overwrites, reason="OEC private team category")
            for name, kind, channel in operations:
                if channel is not None:
                    if channel.category_id != destination.id or channel.overwrites != overwrites:
                        await channel.edit(category=destination, overwrites=overwrites, reason="Move OEC team channel into private team category")
                elif kind is discord.TextChannel:
                    await guild.create_text_channel(themed_channel_name(destination, name), category=destination, overwrites=overwrites, reason="OEC private team channel")
                else:
                    await guild.create_voice_channel(themed_channel_name(destination, name), category=destination, overwrites=overwrites, reason="OEC private team channel")
                finished.append(f"{category_name}/{name}")

        if legacy is not None:
            archive_overwrites = {
                guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False, send_messages_in_threads=False, connect=False),
                me: discord.PermissionOverwrite(view_channel=True, manage_channels=True, manage_roles=True),
            }
            # Secure all remaining shared channels before renaming their category.
            for channel in archive_children:
                await channel.edit(overwrites=archive_overwrites, reason="Retire shared OEC competitive channel without deleting history")
            archive_name = "OEC LEGACY ARCHIVE COMPETITIVE"
            used = {c.name for c in guild.categories if c.id != legacy.id}
            suffix = 2
            while archive_name in used:
                archive_name = f"OEC LEGACY ARCHIVE COMPETITIVE {suffix}"
                suffix += 1
            await legacy.edit(name=archive_name, overwrites=archive_overwrites, reason="Retire shared OEC competitive category")
    except discord.HTTPException as error:
        return await interaction.followup.send(f"Setup stopped (Discord code {error.code}). Completed {len(finished)} of {sum(len(plan[3]) for plan in plans)} team channels. Rerun after correcting permissions. No channels were deleted.", ephemeral=True)

    await interaction.followup.send(
        f"Both private team categories are ready ({len(finished)} channels). "
        + (f"Retired {len(archive_children)} shared channels to a hidden competitive archive. " if legacy else "No active shared competitive category remains. ")
        + "Existing team and shared message histories were preserved.",
        ephemeral=True,
    )


def raw_team_channel_inventory(raw):
    if not isinstance(raw,list):
        raise ValueError("Channel inventory must be a list")
    inventory=[]
    seen=set()
    for entry in raw:
        channel_id=int(entry["id"])
        parent_id=int(entry["parent_id"]) if entry.get("parent_id") is not None else None
        kind=entry["type"]
        name=entry["name"]
        if type(kind) is not int or not isinstance(name,str) or channel_id in seen:
            raise ValueError("Malformed or duplicate channel record")
        inventory.append((channel_id,parent_id,kind,name))
        seen.add(channel_id)
    return inventory


@bot.tree.command(name="rename_team_operations", description="Rename only the two existing R6 and CS2 scheduling channels")
@app_commands.default_permissions(administrator=True)
async def rename_team_operations(interaction: discord.Interaction):
    guild=interaction.guild
    if guild is None or guild.id!=1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("OEC administrators only.",ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if not guild.me or not guild.me.guild_permissions.manage_channels:
        return await interaction.followup.send("Orbital Command needs Manage Channels. No changes made.",ephemeral=True)
    try:
        # Use the complete raw inventory so unsupported channel types cannot hide duplicates.
        inventory=raw_team_channel_inventory(await guild._state.http.get_all_guild_channels(guild.id))
    except (discord.HTTPException,discord.InvalidData,AttributeError,TypeError,ValueError,KeyError):
        return await interaction.followup.send("Could not verify the complete channel inventory. No names changed.",ephemeral=True)
    plans=[]
    for team,logical in TEAM_CATEGORIES.items():
        categories=[row for row in inventory if row[2]==4 and category_key(row[3])==logical]
        if len(categories)!=1:
            return await interaction.followup.send(f"{team}: expected exactly one team category. No names changed.",ephemeral=True)
        parent=categories[0][0]
        matches=[row for row in inventory if row[1]==parent and channel_key(row[3])=="scrim-scheduling"]
        if len(matches)!=1 or matches[0][2]!=0:
            return await interaction.followup.send(f"{team}: missing, duplicate or mismatched scheduling channel. No names changed.",ephemeral=True)
        try:
            channel=await guild.fetch_channel(matches[0][0])
        except (discord.HTTPException,discord.InvalidData):
            return await interaction.followup.send(f"{team}: channel could not be verified. No names changed.",ephemeral=True)
        if not isinstance(channel,discord.TextChannel) or channel.category_id!=parent or channel_key(channel.name)!="scrim-scheduling":
            return await interaction.followup.send(f"{team}: channel changed during verification. No names changed.",ephemeral=True)
        plans.append((team,channel))
    result=[]
    target=CHANNEL_THEME["scrim-scheduling"]
    for team,channel in plans:
        if theme_equal(channel.name,target):
            result.append(f"{team}: {channel.mention} already named correctly.")
            continue
        try:
            updated=await channel.edit(name=target,reason="OEC team operations channel rename requested by administrator")
            result.append(f"{team}: {(updated or channel).mention} renamed.")
        except discord.HTTPException as error:
            result.append(f"{team}: rename failed (Discord code {error.code}). Retry this command.")
    await interaction.followup.send("\n".join(result)+"\nNo channels created, deleted or moved. Permissions and messages unchanged.",ephemeral=True,allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="setup_team_chat", description="Create missing private R6 and CS2 team text chats without changing existing channels")
@app_commands.default_permissions(administrator=True)
async def setup_team_chat(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can use this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    me = guild.me
    if not me or not (me.guild_permissions.manage_channels and me.guild_permissions.manage_roles):
        return await interaction.followup.send("Orbital Command needs Manage Channels and Manage Roles.", ephemeral=True)
    roles = await guild.fetch_roles()
    fallback = False
    try:
        channels = await guild.fetch_channels()
        inventory = [
            (ch.id, getattr(ch,"category_id",None), ch.type.value, ch.name)
            for ch in channels
        ]
    except discord.InvalidData as error:
        # discord.py aborts conversion of the *entire* payload for an unknown
        # Discord channel type. Inspect the same API's raw records instead,
        # retaining unknown types for duplicate-name checks. Do not rely on cache.
        log.warning("OEC team-chat channel conversion failed: %s; trying raw inventory",error)
        fallback = True
        try:
            raw = await guild._state.http.get_all_guild_channels(guild.id)
            inventory = raw_team_channel_inventory(raw)
        except (discord.HTTPException, AttributeError, TypeError, ValueError, KeyError) as exc:
            log.warning("OEC team-chat raw inventory unavailable: %s",type(exc).__name__)
            return await interaction.followup.send("Could not verify the complete channel inventory, including unsupported types. No channels were created.",ephemeral=True)
    except discord.HTTPException as error:
        return await interaction.followup.send(f"Could not retrieve channels (Discord code {error.code}). No channels were created.",ephemeral=True)
    plans = []
    for team, logical in TEAM_CATEGORIES.items():
        team_roles = [role for role in roles if role.name == f"{team} Team"]
        categories = [row for row in inventory if row[2]==4 and category_key(row[3])==logical]
        if len(team_roles) != 1 or team_roles[0].managed or len(categories) != 1:
            return await interaction.followup.send(f"{team}: expected one team role and one team category. No channels were created.", ephemeral=True)
        role, record = team_roles[0], categories[0]
        found = [row for row in inventory if row[1]==record[0] and channel_key(row[3])=="team-chat"]
        if len(found)>1 or (found and found[0][2]!=0):
            return await interaction.followup.send(f"{team}: duplicate or mismatched team-chat. No channels were created.",ephemeral=True)
        try:
            category = await guild.fetch_channel(record[0])
            existing = await guild.fetch_channel(found[0][0]) if found else None
        except (discord.HTTPException,discord.InvalidData):
            return await interaction.followup.send(f"{team}: could not verify the specific team category or existing chat. No channels were created.",ephemeral=True)
        if not isinstance(category,discord.CategoryChannel) or category_key(category.name)!=logical or (
            existing is not None and (not isinstance(existing,discord.TextChannel) or existing.category_id!=category.id or channel_key(existing.name)!="team-chat")
        ):
            return await interaction.followup.send(f"{team}: category or chat changed during verification. No channels were created.",ephemeral=True)
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False,connect=False),
            role: discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,connect=True,speak=True),
            me: discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,manage_channels=True,manage_roles=True),
        }
        plans.append((team,category,existing,overwrites))
    results=[]
    for team,category,existing,overwrites in plans:
        if existing:
            results.append(f"{team}: {existing.mention} already exists; permissions left unchanged.")
            continue
        try:
            created=await guild.create_text_channel(themed_channel_name(category,"team-chat"),category=category,overwrites=overwrites,reason="OEC private team text chat")
            results.append(f"{team}: created {created.mention}.")
        except discord.HTTPException as error:
            results.append(f"{team}: creation failed (Discord code {error.code}).")
    if fallback:
        results.append("Verified via raw Discord inventory; unsupported channel types were not modified.")
    await interaction.followup.send("\n".join(results),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="setup_archive_access", description="Grant OEC owners and executives read access to archived channels")
@app_commands.default_permissions(administrator=True)
async def setup_archive_access(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    roles = await guild.fetch_roles()
    staff = []
    for name in ("OEC Owner", "OEC Executive"):
        matches = [role for role in roles if role.name == name]
        if len(matches) != 1:
            return await interaction.followup.send(f"Expected exactly one {name} role.", ephemeral=True)
        staff.append(matches[0])
    archives = [category for category in guild.categories if category.name.startswith("OEC LEGACY ARCHIVE ")]
    if not archives:
        return await interaction.followup.send("No OEC legacy archive categories found.", ephemeral=True)
    targets = [target for category in archives for target in (
        category, *(channel for channel in category.channels if not channel.permissions_synced)
    )]
    updated = 0
    for target in targets:
        overwrites = target.overwrites
        everyone = target.overwrites_for(guild.default_role)
        everyone.view_channel = False
        overwrites[guild.default_role] = everyone
        for role in staff:
            overwrite = target.overwrites_for(role)
            overwrite.update(
                view_channel=True, read_message_history=True, send_messages=False,
                send_messages_in_threads=False, create_public_threads=False,
                create_private_threads=False, add_reactions=False, connect=False,
            )
            overwrites[role] = overwrite
        try:
            await target.edit(overwrites=overwrites, reason="OEC archive read access")
        except discord.HTTPException as error:
            return await interaction.followup.send(
                f"Updated {updated} archive entries before stopping at {target.name} (Discord code {error.code}).",
                ephemeral=True,
            )
        updated += 1
    await interaction.followup.send(
        f"Updated {updated} archive entries. OEC Owner and OEC Executive have read access through their role. "
        "Use View Server As Role to check effective access.",
        ephemeral=True,
    )


@bot.tree.command(name="setup_oec_admins", description="Grant Administrator to OEC Owner and OEC Executive")
@app_commands.default_permissions(administrator=True)
async def setup_oec_admins(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator or not isinstance(interaction.user, discord.Member):
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    me = guild.me
    if me is None or not me.guild_permissions.administrator:
        return await interaction.followup.send("Orbital Command needs Administrator to grant it to another role.", ephemeral=True)
    roles = await guild.fetch_roles()
    targets = []
    for name in ("OEC Owner", "OEC Executive"):
        matches = [role for role in roles if role.name == name]
        if len(matches) != 1 or matches[0].managed or matches[0] >= me.top_role:
            return await interaction.followup.send(f"Expected one editable {name} role below Orbital Command.", ephemeral=True)
        if interaction.user.id != guild.owner_id and matches[0] >= interaction.user.top_role:
            return await interaction.followup.send(f"{name} must be below your highest role.", ephemeral=True)
        targets.append(matches[0])
    for role in targets:
        permissions = role.permissions
        if permissions.administrator:
            continue
        permissions.administrator = True
        try:
            await role.edit(permissions=permissions, reason=f"OEC Administrator transfer requested by administrator {interaction.user.id}")
        except discord.HTTPException as error:
            return await interaction.followup.send(
                f"Stopped at {role.name} (Discord code {error.code}). The command can be rerun after correction.",
                ephemeral=True,
            )
    await interaction.followup.send("Administrator is enabled for OEC Owner and OEC Executive.", ephemeral=True)


# OEC role ordering: preview first, explicit confirmation, positions only.
OEC_ROLE_ORDER = (
    "OEC Owner", "OEC Executive", "OEC Management", "OEC Staff",
    "Team Captain", "R6 Team", "CS2 Team", "Content Creator",
    "CS2", "R6", "HELLDIVERS", "Valorant", "Zomboid",
    "Bots", "Community Member",
)


async def oec_role_order_plan(interaction, roles=None):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        raise ValueError("Only OEC administrators can preview role ordering.")
    roles = sorted(await guild.fetch_roles() if roles is None else roles, reverse=True)
    by_name = {}
    for role in roles:
        by_name.setdefault(role.name, []).append(role)
    # Legacy roles may have been deliberately retired. Missing optional roles are
    # never recreated, while duplicate names still stop the plan.
    optional = {"Bots", "Owner"}
    for name in (*OEC_ROLE_ORDER, "Owner", "Orbital Command"):
        count = len(by_name.get(name, []))
        if count != 1 and not (name in optional and count == 0):
            raise ValueError(f"Expected one {name} role; found {count}. No changes made.")
    top = by_name["Orbital Command"][0]
    legacy = by_name.get("Owner", [None])[0]
    if guild.me is None or not guild.me.guild_permissions.manage_roles or guild.me.top_role.id != top.id or (legacy is not None and not legacy > top):
        raise ValueError("Orbital Command must have Manage Roles, below legacy Owner if present and above all roles to reorder.")
    selected = [by_name[name][0] for name in OEC_ROLE_ORDER if name in by_name]
    if any(role.managed or role.is_default() or role >= top for role in selected):
        raise ValueError("A planned role is managed or above Orbital Command. No changes made.")
    selected_ids = {role.id for role in selected}
    slots = [i for i, role in enumerate(roles) if role.id in selected_ids]
    proposed = list(roles)
    for slot, role in zip(slots, selected):
        proposed[slot] = role
    # Use the current positions of the selected slots; refuse ambiguous positions.
    target_positions = [roles[i].position for i in slots]
    if len(set(target_positions)) != len(target_positions) or any(
        role.position in target_positions for role in roles if role.id not in selected_ids
    ):
        raise ValueError("Discord reports overlapping role positions. No changes made; an owner must reorder manually.")
    changes = {role: pos for role, pos in zip(selected, target_positions) if role.position != pos}
    # A fresh snapshot catches role changes, including permissions, before confirmation.
    signature = tuple((r.id, r.position, r.name, r.permissions.value, r.managed) for r in roles)
    return roles, proposed, selected, changes, signature


class OECOrderConfirmation(discord.ui.View):
    def __init__(self, author_id, signature):
        super().__init__(timeout=180)
        self.author_id = author_id
        self.signature = signature

    @discord.ui.button(label="Apply role order", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message("Open your own preview to confirm.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        if self.is_finished():
            return await interaction.followup.send("Preview expired. Run the command again.", ephemeral=True)
        self.stop()
        try:
            roles, proposed, selected, changes, signature = await oec_role_order_plan(interaction)
            if signature != self.signature:
                raise ValueError("Roles changed since the preview. Run the command again.")
            guild = interaction.guild
            actor = await guild.fetch_member(interaction.user.id)
            actor_ids = {r.id for r in actor.roles}
            actor_top = next((r for r in roles if r.id in actor_ids), guild.default_role)
            if actor.id != guild.owner_id and (not actor.guild_permissions.administrator or any(r >= actor_top for r in selected)):
                raise ValueError("The server owner or an administrator above every planned role must approve this change.")
            if not changes:
                return await interaction.edit_original_response(content="Roles are already in the requested order.", view=None)
            await guild.edit_role_positions(positions=changes, reason=f"OEC role order approved by {actor.id}")
            after = sorted(await guild.fetch_roles(), reverse=True)
            desired_ids = [r.id for r in selected]
            actual_ids = [r.id for r in after if r.id in set(desired_ids)]
            old_ids = [r.id for r in roles if r.id not in set(desired_ids)]
            actual_other = [r.id for r in after if r.id not in set(desired_ids)]
            same_perms = {r.id: r.permissions.value for r in roles} == {r.id: r.permissions.value for r in after}
            if actual_ids != desired_ids or actual_other != old_ids or not same_perms:
                result = "Discord accepted the update, but verification found a difference. Review the current role list before retrying."
            else:
                result = "Role order verified. No roles, permission bits, or member assignments were edited."
            await interaction.edit_original_response(content=result, view=None)
        except ValueError as error:
            await interaction.edit_original_response(content=str(error), view=None)
        except discord.HTTPException as error:
            await interaction.edit_original_response(content=f"Discord returned error {error.code}. Review the live role list before retrying.", view=None)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.author_id:
            return await interaction.response.send_message("Only the preview author can cancel.", ephemeral=True)
        self.stop()
        await interaction.response.edit_message(content="Cancelled. No roles changed.", view=None)


@bot.tree.command(name="reorder_oec_roles", description="Preview and confirm the recommended OEC role hierarchy")
@app_commands.default_permissions(administrator=True)
async def reorder_oec_roles(interaction: discord.Interaction):
    from io import BytesIO
    guild=interaction.guild
    if guild is None or guild.id!=1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can review the role hierarchy.",ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    try:
        roles=sorted(await guild.fetch_roles(),reverse=True)
        if not roles or len({r.id for r in roles})!=len(roles) or not any(r.id==guild.id for r in roles):
            raise ValueError("Discord returned an incomplete role inventory.")
    except (discord.HTTPException,ValueError) as error:
        return await interaction.followup.send(f"Live role inventory unavailable: {error}. No changes made.",ephemeral=True)
    # Report the real current order regardless of whether it is safe to reorder.
    report=["OEC ROLE HIERARCHY — PRIVATE READ ONLY","Current order (highest to lowest):"]
    bot_top=next((r for r in roles if guild.me and r.id==guild.me.top_role.id),None)
    for i,r in enumerate(roles,1):
        flags=[]
        if r.permissions.administrator: flags.append("Administrator")
        if r.permissions.manage_roles: flags.append("Manage Roles")
        if r.managed: flags.append("managed integration")
        if r.is_default(): flags.append("default")
        elif bot_top and r.id==bot_top.id: flags.append("bot top role")
        elif bot_top and r>bot_top: flags.append("above bot")
        report.append(f"{i}. {r.name} (position {r.position}, ID {r.id})"+(" ["+", ".join(flags)+"]" if flags else ""))
    absent=[n for n in ("Owner","Bots") if not any(r.name==n for r in roles)]
    if absent:
        report.extend(["","Optional legacy roles not present: "+", ".join(absent)+". They will not be created."])
    view=None
    try:
        _,proposed,selected,changes,signature=await oec_role_order_plan(interaction,roles)
        if changes:
            report.extend(["","Proposed order (preview only):",*(f"{i}. {r.name}" for i,r in enumerate(proposed,1))])
            result=f"Current hierarchy checked. {len(changes)} role positions would change. No changes made."
            view=OECOrderConfirmation(interaction.user.id,signature)
        else:
            result="Current hierarchy checked. The editable OEC roles are already in the recommended order."
    except ValueError as error:
        result="Current hierarchy checked; automatic reordering blocked. "+str(error)
        report.extend(["","REORDER CHECK: "+str(error)])
    except discord.HTTPException:
        result="Current hierarchy checked; reorder preview unavailable. No changes made."
    report.extend(["","Administrator grants and Manage Roles flags are server-level only. Use /final_permissions_audit for effective channel permissions."])
    await interaction.followup.send(
        result+"\nSee the attached live role hierarchy. No roles were created or edited.",
        file=discord.File(BytesIO("\n".join(report).encode("utf-8")),filename="oec-role-hierarchy.txt"),
        view=view,ephemeral=True,allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="audit_bot_access", description="Review which Discord roles grant administrator access to bots")
@app_commands.default_permissions(administrator=True)
async def audit_bot_access(interaction: discord.Interaction):
    from io import BytesIO

    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    roles = await guild.fetch_roles()
    admin_ids = {role.id for role in roles if role.permissions.administrator}
    shared_ids = {role.id for role in roles if role.name == "Bots"}
    report = ["OEC bot access audit", "", "Bots role holders and bot accounts with Administrator:"]
    count = 0
    async for member in guild.fetch_members(limit=None):
        sources = [role for role in member.roles if role.id in admin_ids]
        shared = any(role.id in shared_ids for role in member.roles)
        if not shared and not (member.bot and sources) and member.id != bot.user.id:
            continue
        admin_roles = ", ".join(f"{role.name} ({role.id})" for role in sources) or "none"
        report.append(f"{member.name} ({member.id}) | {'bot' if member.bot else 'human'} | Bots role: {shared} | Administrator roles: {admin_roles}")
        count += 1
    await interaction.followup.send(
        f"Reviewed {count} relevant accounts.",
        file=discord.File(BytesIO("\\n".join(report).encode()), filename="oec-bot-access-audit.txt"),
        ephemeral=True,
    )


@bot.tree.command(name="post_welcome", description="Publish the official OEC welcome alert")
@app_commands.default_permissions(administrator=True)
async def post_welcome(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    target = channel_named(guild, "welcome")
    if not isinstance(target, discord.TextChannel):
        return await interaction.followup.send("Live welcome channel not found. Run /setup first.", ephemeral=True)
    def mention(name):
        channel = channel_named(guild, name)
        return channel.mention if channel else f"#{name}"
    embed = discord.Embed(
        title="🌐 WELCOME TO ORBITAL ESPORTS",
        description="**Enter the Orbit.**\nWelcome to OEC — a community built for competitive gaming, content creators, and players who share a passion for esports.",
        color=0x00AAFF,
    )
    embed.add_field(name="🚀 Your First Steps", value=f"Read {mention('rules')} • Explore {mention('roles')} • Introduce yourself in {mention('general')}.", inline=False)
    embed.add_field(name="🎮 Find Your Squad", value=f"Connect with teammates in {mention('looking-for-group')} and share highlights in {mention('clips-and-media')}.", inline=False)
    embed.add_field(name="🏆 Competitive Esports", value="Represent Orbital in Rainbow Six Siege or Counter-Strike 2. Contact staff for competitive roster opportunities.", inline=False)
    embed.add_field(name="📡 Stay Connected", value=f"Follow {mention('announcements')}, team updates, and creator content.", inline=False)
    embed.set_footer(text="ORBITAL ESPORTS • Community | Competition | Excellence")
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    await target.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    await interaction.followup.send(f"Welcome alert posted in {target.mention}.", ephemeral=True)


async def post_oec_notice(interaction, channel_name, title, description, fields):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    target = channel_named(guild, channel_name)
    if not isinstance(target, discord.TextChannel):
        return await interaction.followup.send("Live channel not found. Run /setup first.", ephemeral=True)
    embed = discord.Embed(title=title, description=description, color=0x00AAFF)
    for name, value in fields:
        embed.add_field(name=name, value=value, inline=False)
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    embed.set_footer(text="ORBITAL ESPORTS • Community | Competition | Excellence")
    await target.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    await interaction.followup.send(f"Alert posted in {target.mention}.", ephemeral=True)


@bot.tree.command(name="post_rules", description="Publish the OEC community rules")
@app_commands.default_permissions(administrator=True)
async def post_rules(interaction: discord.Interaction):
    await post_oec_notice(interaction, "rules", "🛡️ OEC COMMUNITY RULES", "**Respect the community. Respect the competition.**", [
        ("01 • Respect Everyone", "No harassment, discrimination, threats, or targeted abuse."),
        ("02 • Play Fair", "No cheating, exploits, or match manipulation. Practice good sportsmanship."),
        ("03 • Keep Channels Clean", "No spam, scams, malicious links, or inappropriate content. Use the appropriate channels."),
        ("04 • Protect Privacy", "Do not share private information without permission."),
        ("05 • Represent OEC", "Follow Discord and game platform rules. Respect staff decisions and contact staff privately with concerns."),
        ("⚠️ Enforcement", "Staff may issue warnings, timeouts, kicks, or bans depending on severity."),
    ])


@bot.tree.command(name="post_roles", description="Publish the OEC role guide")
@app_commands.default_permissions(administrator=True)
async def post_roles(interaction: discord.Interaction):
    await post_oec_notice(interaction, "roles", "🎖️ OEC ROLE DIRECTORY", "**Find your place in the Orbit.**", [
        ("🌐 Community", "**Community Member** — general community membership."),
        ("🎮 Game Roles", "CS2, R6, HELLDIVERS, Valorant and Zomboid identify gaming interests. Contact staff for role requests."),
        ("🏆 Competitive Rosters", "**R6 Team / CS2 Team** — competitive roster members. **Team Captain** — designated team leadership."),
        ("🎬 Content Creator", "OEC creators and community content contributors."),
        ("🛡️ Leadership", "**OEC Staff / Management / Executive / Owner** — community operations and leadership."),
        ("📡 Request Access", "Contact OEC staff for role requests or roster inquiries. Competitive and staff roles require approval."),
    ])


@bot.tree.command(name="post_relaunch", description="Publish the OEC server relaunch announcement")
@app_commands.default_permissions(administrator=True)
async def post_relaunch(interaction: discord.Interaction):
    await post_oec_notice(interaction, "announcements", "🚀 ORBITAL ESPORTS • A NEW ERA", "**Welcome to the rebuilt OEC Discord.**\nOur community has a refreshed home for gaming, competition, and content.", [
        ("🌐 Community", "Find teammates, chat, and share your best moments."),
        ("🏆 Competitive", "Dedicated R6 and CS2 team spaces, scrim coordination, and match updates."),
        ("🎬 Content", "Creator discussions, content drops, and going-live updates."),
        ("📡 Get Started", "Visit #welcome, #rules and #roles. Contact staff if you need help with your access."),
        ("💙 Thank You", "Thank you for being part of Orbital Esports. See you in the Orbit."),
    ])


GAME_ROLE_NAMES = ("CS2", "R6", "HELLDIVERS", "Valorant", "Zomboid")

def safe_game_channel_grant(guild,role,ch):
    allow,_=ch.overwrites_for(role).pair()
    if not allow.value:
        return True
    if role.name.casefold()!="zomboid":
        return False
    cats=categories_named(guild.categories,ZOMBOID_CATEGORY)
    if len(cats)!=1 or (ch.id!=cats[0].id and getattr(ch,"category_id",None)!=cats[0].id):
        return False
    allowed=discord.Permissions(**{flag:True for flag in ZOMBOID_ACCESS_FLAGS}).value
    return not bool(allow.value & ~allowed)


def safe_game_role(guild, name):
    matches = [r for r in guild.roles if r.name.casefold() == name.casefold()]
    if len(matches) != 1:
        return None
    role = matches[0]
    if not role.is_assignable() or role.permissions.value != 0:
        return None
    # Only the dedicated Zomboid community may have narrowly scoped game-role access.
    if any(not safe_game_channel_grant(guild, role, ch) for ch in guild.channels):
        return None
    return role


class GamingRolesView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        for name in GAME_ROLE_NAMES:
            button = discord.ui.Button(label=name, style=discord.ButtonStyle.primary, custom_id=f"oec:game:{name.lower()}")
            async def toggle(interaction, name=name):
                guild = interaction.guild
                if guild is None or guild.id != 1067377543629508618 or not isinstance(interaction.user, discord.Member):
                    return await interaction.response.send_message("Use this in OEC.", ephemeral=True)
                role = safe_game_role(guild, name)
                if role is None:
                    return await interaction.response.send_message("This game role is unavailable. Contact staff.", ephemeral=True)
                await interaction.response.defer(ephemeral=True)
                try:
                    if role in interaction.user.roles:
                        await interaction.user.remove_roles(role, reason="OEC self-service game role")
                        message = f"Removed {role.name}."
                    else:
                        await interaction.user.add_roles(role, reason="OEC self-service game role")
                        message = f"Added {role.name}."
                except discord.HTTPException:
                    message = "Could not update your role. Contact staff."
                await interaction.followup.send(message, ephemeral=True)
            button.callback = toggle
            self.add_item(button)


@bot.tree.command(name="sync_community", description="Preview or assign Community Member to existing human members")
@app_commands.default_permissions(administrator=True)
async def sync_community(interaction: discord.Interaction, apply: bool = False):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    roles = [r for r in await guild.fetch_roles() if r.name == DEFAULT_ROLE]
    if len(roles) != 1 or not roles[0].is_assignable() or roles[0].permissions.value != 0:
        return await interaction.followup.send("Community Member must be a unique assignable role with no server-wide permissions.", ephemeral=True)
    role = roles[0]
    members = [m async for m in guild.fetch_members(limit=None) if not m.bot and not m.pending and role not in m.roles]
    if not apply:
        return await interaction.followup.send(f"{len(members)} existing human members are missing Community Member. Run /sync_community with apply True to assign it.", ephemeral=True)
    added = failed = 0
    for member in members:
        try:
            await member.add_roles(role, reason="OEC community membership sync")
            added += 1
        except discord.HTTPException:
            failed += 1
    await interaction.followup.send(f"Community Member added to {added} members; {failed} failed.", ephemeral=True)


@bot.tree.command(name="post_game_roles", description="Publish self-service gaming role buttons")
@app_commands.default_permissions(administrator=True)
async def post_game_roles(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC Discord administrators can run this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    target = channel_named(guild, "roles")
    if not isinstance(target, discord.TextChannel):
        return await interaction.followup.send("Live roles channel not found. Run /setup first.", ephemeral=True)
    unavailable = []
    for name in GAME_ROLE_NAMES:
        if not any(r.name.casefold() == name.casefold() for r in guild.roles):
            await guild.create_role(name=name, permissions=discord.Permissions.none(), reason="OEC gaming interest role")
        if safe_game_role(guild, name) is None:
            unavailable.append(name)
    if unavailable:
        return await interaction.followup.send("Review missing, duplicate, privileged or unassignable game roles before posting: " + ", ".join(unavailable), ephemeral=True)
    embed = discord.Embed(title="🎮 CHOOSE YOUR GAMES", description="Select a game below to add or remove its interest role. Competitive roster and staff roles remain staff-controlled.", color=0x00AAFF)
    if guild.icon:
        embed.set_thumbnail(url=guild.icon.url)
    embed.set_footer(text="ORBITAL ESPORTS • Community | Competition | Excellence")
    await target.send(embed=embed, view=GamingRolesView())
    await interaction.followup.send(f"Gaming role panel posted in {target.mention}.", ephemeral=True)


@bot.tree.command(name="audit_game_roles", description="Diagnose gaming role eligibility without changing permissions")
@app_commands.default_permissions(administrator=True)
async def audit_game_roles(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    embed = discord.Embed(title="Gaming role eligibility audit", color=0x00AAFF)
    for name in GAME_ROLE_NAMES:
        matches = [r for r in guild.roles if r.name.casefold() == name.casefold()]
        reasons = []
        if len(matches) != 1:
            reasons.append(f"Matching roles: {len(matches)}")
        for role in matches:
            if not role.is_assignable():
                reasons.append(f"Not assignable: managed={role.managed}, position={role.position}, bot position={guild.me.top_role.position}")
            perms = [p for p, enabled in role.permissions if enabled]
            if perms:
                reasons.append("Server permissions: " + ", ".join(perms))
            grants = [f"{ch.name}: " + ", ".join(p for p, v in ch.overwrites_for(role) if v is True) for ch in guild.channels if not safe_game_channel_grant(guild,role,ch)]
            if grants:
                reasons.append("Unexpected channel grants: " + "; ".join(grants))
        embed.add_field(name=name, value=("\n".join(reasons) or "Eligible")[:1024], inline=False)
    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="normalize_game_roles", description="Preview or clear server permissions from gaming interest roles")
@app_commands.default_permissions(administrator=True)
async def normalize_game_roles(interaction: discord.Interaction, apply: bool = False):
    guild = interaction.guild
    if guild is None or guild.id != 1067377543629508618 or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    results = []
    for name in GAME_ROLE_NAMES:
        matches = [r for r in guild.roles if r.name.casefold() == name.casefold()]
        if len(matches) != 1 or not matches[0].is_assignable():
            results.append(f"{name}: skipped (missing, duplicate or unassignable)")
            continue
        role = matches[0]
        if any(not safe_game_channel_grant(guild,role,ch) for ch in guild.channels):
            results.append(f"{name}: skipped (channel access grants require review)")
            continue
        count = sum(1 for _, enabled in role.permissions if enabled)
        if not count:
            results.append(f"{name}: already clean")
            continue
        if not apply:
            results.append(f"{name}: would clear {count} server permissions")
            continue
        try:
            await role.edit(permissions=discord.Permissions.none(), reason="Administrator-approved OEC interest role normalization")
            results.append(f"{name}: cleared {count} server permissions")
        except discord.HTTPException:
            results.append(f"{name}: failed to update")
    note = "Preview only. Verify ordinary member text and voice access before applying." if not apply else "Memberships and channel overrides were not edited. Verify ordinary member access."
    await interaction.followup.send(note + "\n" + "\n".join(results), ephemeral=True)



# Temporary voice rooms: only IDs recorded at creation are eligible for cleanup.
import asyncio
import sqlite3
from pathlib import Path
from discord.ext import tasks

LOBBY_GUILD = 1067377543629508618
LOBBY_TRIGGER = "➕ Join to Create"
LOBBY_CONTROLS = "lobby-controls"
LOBBY_CATEGORY = "OEC COMMUNITY"
lobby_mutex = asyncio.Lock()


def lobby_db():
    root = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")
    path = Path(os.getenv("OEC_LOBBY_DB") or str(root / "lobbies.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE IF NOT EXISTS lobby_setup (guild INTEGER PRIMARY KEY, trigger_id INTEGER, panel_id INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS lobby_rooms (channel_id INTEGER PRIMARY KEY, guild INTEGER, category_id INTEGER, owner_id INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS lobby_locks (channel_id INTEGER PRIMARY KEY, previous_connect INTEGER)")
    return db


def lobby_query(sql, args=()):
    db = lobby_db()
    try:
        with db:
            return db.execute(sql, args).fetchall()
    finally:
        db.close()


def lobby_record(channel):
    if not isinstance(channel, discord.VoiceChannel) or channel.guild.id != LOBBY_GUILD:
        return None
    rows = lobby_query("SELECT owner_id, category_id FROM lobby_rooms WHERE channel_id=? AND guild=?", (channel.id, channel.guild.id))
    if rows and rows[0][1] == channel.category_id:
        return rows[0][0]
    return None


async def reconcile_lobby(channel):
    owner_id = lobby_record(channel)
    if owner_id is None:
        return
    if not channel.members:
        try:
            await channel.delete(reason="OEC temporary lobby empty")
        except discord.NotFound:
            pass
        except discord.HTTPException:
            log.warning("Could not delete empty lobby %s; will retry", channel.id)
            return
        lobby_query("DELETE FROM lobby_locks WHERE channel_id=?", (channel.id,))
        lobby_query("DELETE FROM lobby_rooms WHERE channel_id=?", (channel.id,))
    elif not any(m.id == owner_id for m in channel.members):
        candidates = [m for m in channel.members if not m.bot]
        if candidates:
            lobby_query("UPDATE lobby_rooms SET owner_id=? WHERE channel_id=?", (candidates[0].id, channel.id))


@tasks.loop(minutes=1)
async def lobby_housekeeping():
    guild = bot.get_guild(LOBBY_GUILD)
    if guild is None or guild.unavailable or not bot.is_ready():
        return
    try:
        async with lobby_mutex:
            for (channel_id,) in lobby_query("SELECT channel_id FROM lobby_rooms WHERE guild=?", (guild.id,)):
                channel = guild.get_channel(channel_id)
                if channel is not None:
                    await reconcile_lobby(channel)
    except Exception:
        log.exception("Temporary lobby housekeeping failed")


@bot.listen("on_ready")
async def start_lobby_housekeeping():
    if not lobby_housekeeping.is_running():
        lobby_housekeeping.start()


@bot.event
async def on_voice_state_update(member, before, after):
    if member.guild.id != LOBBY_GUILD or before.channel == after.channel:
        return
    try:
        async with lobby_mutex:
            if before.channel:
                await reconcile_lobby(before.channel)
            rows = lobby_query("SELECT trigger_id FROM lobby_setup WHERE guild=?", (member.guild.id,))
            if not rows or after.channel is None or after.channel.id != rows[0][0] or member.bot:
                return
            trigger = after.channel
            if not isinstance(trigger, discord.VoiceChannel) or trigger.category is None:
                return
            if category_key(trigger.category.name) != LOBBY_CATEGORY or not member.voice or member.voice.channel != trigger:
                return
            # Retain the category's existing permissions; do not grant extra user access.
            channel = await member.guild.create_voice_channel(
                name=(f"🛸・{member.display_name[:80]}'s Pod" if category_key(trigger.category.name) != trigger.category.name else f"{member.display_name[:80]}'s Lobby"),
                category=trigger.category,
                reason="OEC temporary voice room",
            )
            try:
                lobby_query("INSERT INTO lobby_rooms VALUES (?, ?, ?, ?)", (channel.id, member.guild.id, channel.category_id, member.id))
            except Exception:
                await channel.delete(reason="OEC lobby registry write failed")
                raise
            try:
                if member.voice and member.voice.channel == trigger:
                    await member.move_to(channel, reason="OEC join to create")
                else:
                    await reconcile_lobby(channel)
            except discord.HTTPException:
                await reconcile_lobby(channel)
                log.warning("Could not move member to temporary lobby")
    except Exception:
        log.exception("Temporary lobby voice state error")


def owned_lobby(interaction, expected_id=None):
    member = interaction.user
    if interaction.guild_id != LOBBY_GUILD or not isinstance(member, discord.Member) or not member.voice:
        return None
    channel = member.voice.channel
    if not channel or (expected_id is not None and channel.id != expected_id):
        return None
    return channel if lobby_record(channel) == member.id else None


async def lobby_denied(interaction):
    await interaction.response.send_message("Join a temporary OEC lobby you own to use these controls.", ephemeral=True)


class LobbyEditModal(discord.ui.Modal):
    def __init__(self, channel_id, action):
        super().__init__(title="Rename lobby" if action == "rename" else "Set player limit")
        self.channel_id = channel_id
        self.action = action
        self.value_input = discord.ui.TextInput(
            label="Lobby name" if action == "rename" else "Player limit (0–99, 0 = unlimited)",
            max_length=100 if action == "rename" else 2,
        )
        self.add_item(self.value_input)

    async def on_submit(self, interaction):
        async with lobby_mutex:
            channel = owned_lobby(interaction, self.channel_id)
            if channel is None:
                return await lobby_denied(interaction)
            value = self.value_input.value.strip()
            if self.action == "rename":
                if not value:
                    return await interaction.response.send_message("Enter a valid name.", ephemeral=True)
                changes = {"name": value}
            else:
                if not value.isascii() or not value.isdecimal() or not 0 <= int(value) <= 99:
                    return await interaction.response.send_message("Enter a number from 0 to 99.", ephemeral=True)
                changes = {"user_limit": int(value)}
            await interaction.response.defer(ephemeral=True)
            try:
                await channel.edit(reason="OEC lobby owner control", **changes)
            except discord.HTTPException:
                return await interaction.followup.send("Discord rejected the change. Try again shortly.", ephemeral=True)
            await interaction.followup.send("Lobby updated.", ephemeral=True)


class LobbyTransfer(discord.ui.View):
    def __init__(self, channel_id):
        super().__init__(timeout=60)
        self.channel_id = channel_id

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="Choose a member in your lobby", min_values=1, max_values=1)
    async def select_owner(self, interaction, select):
        async with lobby_mutex:
            channel = owned_lobby(interaction, self.channel_id)
            if channel is None:
                return await lobby_denied(interaction)
            target = select.values[0]
            if target.bot or target.id == interaction.user.id or not any(m.id == target.id for m in channel.members):
                return await interaction.response.send_message("Choose another human member currently in your lobby.", ephemeral=True)
            lobby_query("UPDATE lobby_rooms SET owner_id=? WHERE channel_id=?", (target.id, channel.id))
            await interaction.response.edit_message(content=f"Lobby ownership transferred to {target.mention}.", view=None)
            self.stop()


class LobbyPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def set_locked(self, interaction, locked):
        async with lobby_mutex:
            channel = owned_lobby(interaction)
            if channel is None:
                return await lobby_denied(interaction)
            # Refuse a lock that would be bypassed by existing explicit grants.
            everyone = channel.guild.default_role
            if locked and any(target != everyone and overwrite.connect is True for target, overwrite in channel.overwrites.items()):
                return await interaction.response.send_message("This lobby has explicit connect grants; staff must review them before locking.", ephemeral=True)
            overwrite = channel.overwrites_for(everyone)
            saved = lobby_query("SELECT previous_connect FROM lobby_locks WHERE channel_id=?", (channel.id,))
            if locked and saved and overwrite.connect is False:
                return await interaction.response.send_message("Lobby is already locked.", ephemeral=True)
            if not locked and not saved:
                return await interaction.response.send_message("This lobby has no owner-applied lock to remove.", ephemeral=True)
            if locked and not saved:
                if overwrite.connect is False:
                    return await interaction.response.send_message("Existing staff permissions prevent locking this lobby.", ephemeral=True)
                lobby_query("INSERT INTO lobby_locks VALUES (?, ?)", (channel.id, overwrite.connect))
            prior = saved[0][0] if saved else None
            if not locked and overwrite.connect is not False:
                lobby_query("DELETE FROM lobby_locks WHERE channel_id=?", (channel.id,))
                return await interaction.response.send_message("The lobby's permissions were changed separately. No permissions were edited.", ephemeral=True)
            overwrite.connect = False if locked else (None if prior is None else bool(prior))
            await interaction.response.defer(ephemeral=True)
            try:
                await channel.set_permissions(everyone, overwrite=None if overwrite.is_empty() else overwrite, reason="OEC lobby owner control")
            except discord.HTTPException:
                if locked and not saved:
                    lobby_query("DELETE FROM lobby_locks WHERE channel_id=?", (channel.id,))
                return await interaction.followup.send("Could not change lobby access. Contact staff.", ephemeral=True)
            if not locked:
                lobby_query("DELETE FROM lobby_locks WHERE channel_id=?", (channel.id,))
            await interaction.followup.send("Lobby locked to new joins (administrators can bypass)." if locked else "Lobby unlocked.", ephemeral=True)

    @discord.ui.button(label="Lock", emoji="🔒", style=discord.ButtonStyle.secondary, custom_id="oec:lobby:lock")
    async def lock_room(self, interaction, button):
        await self.set_locked(interaction, True)

    @discord.ui.button(label="Unlock", emoji="🔓", style=discord.ButtonStyle.success, custom_id="oec:lobby:unlock")
    async def unlock_room(self, interaction, button):
        await self.set_locked(interaction, False)

    @discord.ui.button(label="Rename", emoji="✏️", style=discord.ButtonStyle.primary, custom_id="oec:lobby:rename")
    async def rename_room(self, interaction, button):
        channel = owned_lobby(interaction)
        if channel is None:
            return await lobby_denied(interaction)
        await interaction.response.send_modal(LobbyEditModal(channel.id, "rename"))

    @discord.ui.button(label="Player limit", emoji="👥", style=discord.ButtonStyle.primary, custom_id="oec:lobby:limit")
    async def limit_room(self, interaction, button):
        channel = owned_lobby(interaction)
        if channel is None:
            return await lobby_denied(interaction)
        await interaction.response.send_modal(LobbyEditModal(channel.id, "limit"))

    @discord.ui.button(label="Transfer owner", emoji="👑", style=discord.ButtonStyle.secondary, custom_id="oec:lobby:transfer")
    async def transfer_room(self, interaction, button):
        channel = owned_lobby(interaction)
        if channel is None:
            return await lobby_denied(interaction)
        await interaction.response.send_message("Choose the new owner.", view=LobbyTransfer(channel.id), ephemeral=True)


@bot.tree.command(name="setup_lobbies", description="Create or refresh OEC join-to-create voice and control panel")
@app_commands.default_permissions(administrator=True)
async def setup_lobbies(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != LOBBY_GUILD or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    async with lobby_mutex:
        categories = categories_named(guild.categories, LOBBY_CATEGORY)
        if len(categories) != 1:
            return await interaction.followup.send("Expected one OEC COMMUNITY category.", ephemeral=True)
        category = categories[0]
        me = guild.me
        if not me or not all(getattr(me.guild_permissions, p) for p in ("manage_channels", "manage_roles", "move_members")):
            return await interaction.followup.send("Orbital Command needs Manage Channels, Manage Roles and Move Members.", ephemeral=True)
        old = lobby_query("SELECT trigger_id, panel_id FROM lobby_setup WHERE guild=?", (guild.id,))
        triggers = [c for c in category.channels if channel_key(c.name) == LOBBY_TRIGGER]
        controls = [c for c in category.channels if channel_key(c.name) == LOBBY_CONTROLS]
        if len(triggers) > 1 or len(controls) > 1 or (triggers and not isinstance(triggers[0], discord.VoiceChannel)) or (controls and not isinstance(controls[0], discord.TextChannel)):
            return await interaction.followup.send("Resolve duplicate or mismatched lobby channels first.", ephemeral=True)
        trigger = triggers[0] if triggers else await category.create_voice_channel(themed_channel_name(category, LOBBY_TRIGGER), reason="OEC join-to-create setup")
        control = controls[0] if controls else await category.create_text_channel(themed_channel_name(category, LOBBY_CONTROLS), reason="OEC lobby controls setup")
        lobby_query("INSERT OR REPLACE INTO lobby_setup VALUES (?, ?, ?)", (guild.id, trigger.id, old[0][1] if old else None))
        embed = discord.Embed(title="🎙️ ORBITAL LOBBY CONTROL", description=f"Join {trigger.mention} to launch your own voice lobby. Use the buttons below while inside a lobby you own. Empty rooms are removed automatically.", color=0x00AAFF)
        embed.add_field(name="🔒 Access", value="Lock new joins or unlock your room.", inline=False)
        embed.add_field(name="🎛️ Customize", value="Rename your lobby, set a player limit, or transfer ownership to a member in your room.", inline=False)
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.set_footer(text="ORBITAL ESPORTS • Community | Competition | Excellence")
        message = None
        if old and old[0][1]:
            try:
                candidate = await control.fetch_message(old[0][1])
                if candidate.author.id == bot.user.id:
                    message = await candidate.edit(embed=embed, view=LobbyPanel())
            except discord.NotFound:
                pass
        if message is None:
            message = await control.send(embed=embed, view=LobbyPanel())
        lobby_query("UPDATE lobby_setup SET panel_id=? WHERE guild=?", (message.id, guild.id))
        warning = "" if os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or os.getenv("OEC_LOBBY_DB") else " Note: mount persistent storage for the lobby registry to survive Railway redeploys."
        await interaction.followup.send(f"Lobby system ready: {trigger.mention} and {control.mention}.{warning}", ephemeral=True)



@bot.tree.command(name="orbital_theme", description="Preview, apply or reverse the OEC space-themed channel names")
@app_commands.default_permissions(administrator=True)
async def orbital_theme(interaction: discord.Interaction, apply: bool = False, themed: bool = True):
    guild = interaction.guild
    if guild is None or guild.id != LOBBY_GUILD or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    if not guild.me or not guild.me.guild_permissions.manage_channels:
        return await interaction.followup.send("Orbital Command needs Manage Channels.", ephemeral=True)

    specs_by_category = dict(LAYOUT)
    specs_by_category["OEC STAFF"] += (("staff-dashboard", "text"), ("audit-log", "text"), ("bot-updates", "text"), ("inactivity-log", "text"))
    specs_by_category[LOBBY_CATEGORY] += ((LOBBY_TRIGGER, "voice"), (LOBBY_CONTROLS, "text"))
    specs_by_category[LOBBY_CATEGORY] += tuple((game["channel"], "text") for game in PATCH_GAMES.values())
    for label, category_name in TEAM_CATEGORIES.items():
        specs_by_category[category_name] = TEAM_CHANNEL_SPECS
    specs_by_category[TEAM_CATEGORIES["R6"]] += (("notes","text"),)
    specs_by_category[ZOMBOID_CATEGORY] = ZOMBOID_CHANNELS
    changes = []
    missing = []
    problems = []
    for category_name, specs in specs_by_category.items():
        categories = categories_named(guild.categories, category_name)
        if len(categories) > 1:
            problems.append(f"Duplicate categories: {category_name}")
            continue
        if not categories:
            missing.append(category_name)
            continue
        category = categories[0]
        target_category = CATEGORY_THEME.get(category_name, category_name) if themed else category_name
        if not theme_equal(category.name, target_category):
            changes.append((category, target_category))
        for name, kind in specs:
            matches = [ch for ch in category.channels if channel_key(ch.name) == name]
            cls = discord.VoiceChannel if kind == "voice" else discord.TextChannel
            if len(matches) > 1 or (matches and not isinstance(matches[0], cls)):
                problems.append(f"{category.name}: duplicate or mismatched {name}")
                continue
            if not matches:
                missing.append(f"{category_name}/{name}")
                continue
            channel = matches[0]
            target = CHANNEL_THEME.get(name, name) if themed else ("team-schedule" if name=="scrim-scheduling" else name)
            if not theme_equal(channel.name, target):
                changes.append((channel, target))
    if problems:
        return await interaction.followup.send("No changes made. Resolve these first:\n" + "\n".join(problems)[:1700], ephemeral=True)
    if not apply:
        from io import BytesIO
        report = "\n".join(f"{channel.name} → {target}" for channel, target in changes) or "No renames required."
        if missing:
            report += "\n\nNot found (skipped):\n" + "\n".join(missing)
        return await interaction.followup.send(
            f"Preview: {len(changes)} renames; {len(missing)} missing items. No permissions or messages will be changed.",
            file=discord.File(BytesIO(report.encode("utf-8")), filename="orbital-theme-preview.txt"), ephemeral=True,
        )

    completed = 0
    for channel, target in changes:
        try:
            await channel.edit(name=target, reason="OEC channel appearance update requested by administrator")
        except discord.HTTPException as error:
            return await interaction.followup.send(
                f"Renamed {completed} of {len(changes)} items before Discord stopped at {channel.name} (code {error.code}). Rerun the command to continue.", ephemeral=True,
            )
        completed += 1
    await interaction.followup.send(
        f"{'Orbital theme applied' if themed else 'Original names restored'}: {completed} items renamed; {len(missing)} missing items skipped. "
        "No channels were created or deleted. Permissions and messages were left intact.", ephemeral=True,
    )



# Official publisher announcements via Steam's public ISteamNews endpoint.
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

PATCH_GAMES = {
    "R6": {"appid": 359550, "title": "RAINBOW SIX SIEGE", "channel": "r6-patch-notes", "emoji": "🔴"},
    "CS2": {"appid": 730, "title": "COUNTER-STRIKE 2", "channel": "cs2-patch-notes", "emoji": "🔵"},
}
patch_mutex = asyncio.Lock()


def patch_query(sql, args=()):
    root = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")
    path = Path(os.getenv("OEC_PATCH_DB") or str(root / "patch_notes.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS patch_config (game TEXT PRIMARY KEY, channel_id INTEGER NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS patch_seen (game TEXT, gid TEXT, PRIMARY KEY (game, gid))")
            db.execute("CREATE TABLE IF NOT EXISTS patch_initialized (game TEXT PRIMARY KEY)")
            return db.execute(sql, args).fetchall()
    finally:
        db.close()


def is_patch_title(game, title):
    text = title.casefold()
    if any(word in text for word in ("test server", "maintenance", "known issues", "preview", "retrospective")):
        return False
    if re.search(r"\b(?:patch|release)\s+notes\b", text):
        return True
    return game == "CS2" and bool(re.search(r"\b(?:counter-strike 2|cs2)\s+update\b", text))


def fetch_patch_items(game):
    appid = PATCH_GAMES[game]["appid"]
    params = urlencode({"appid": appid, "count": 50, "maxlength": 1, "feeds": "steam_community_announcements"})
    url = "https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/?" + params
    request = Request(url, headers={"User-Agent": "Orbital-Command/1.0", "Accept": "application/json"})
    with urlopen(request, timeout=15) as response:
        data = json.loads(response.read(2_000_001))
    appnews = data.get("appnews", {})
    if int(appnews.get("appid", 0)) != appid or not isinstance(appnews.get("newsitems"), list):
        raise ValueError("Unexpected Steam news response")
    items = {}
    for item in appnews["newsitems"]:
        if not isinstance(item, dict) or item.get("feedname") != "steam_community_announcements":
            continue
        gid = str(item.get("gid", ""))
        title = str(item.get("title", "")).strip()
        if not gid.isdecimal() or not title or not is_patch_title(game, title):
            continue
        try:
            published = datetime.fromtimestamp(int(item["date"]), tz=timezone.utc)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            continue
        link = str(item.get("url", ""))
        parsed = urlsplit(link)
        if parsed.scheme == "http" and parsed.hostname in ("store.steampowered.com", "steamcommunity.com", "www.ubisoft.com", "www.counter-strike.net", "counter-strike.net"):
            link = "https://" + link.split("://", 1)[1]
            parsed = urlsplit(link)
        if parsed.scheme != "https" or parsed.hostname not in ("store.steampowered.com", "steamcommunity.com", "www.ubisoft.com", "www.counter-strike.net", "counter-strike.net") or len(link) > 900 or any(ch in link for ch in "()\n\r"):
            link = f"https://store.steampowered.com/news/app/{appid}"
        items[gid] = (gid, title[:240], published, link)
    return sorted(items.values(), key=lambda item: (item[2], item[0]))


async def scan_patch_game(guild, game, channel_id):
    info = PATCH_GAMES[game]
    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel) or channel.category is None or category_key(channel.category.name) != LOBBY_CATEGORY or channel_key(channel.name) != info["channel"]:
        return "channel missing or renamed unexpectedly; run /setup_patch_notes"
    items = await asyncio.to_thread(fetch_patch_items, game)
    if not items:
        return "no matching official patch posts in the latest feed"
    initialized = bool(patch_query("SELECT game FROM patch_initialized WHERE game=?", (game,)))
    seen = {gid for (gid,) in patch_query("SELECT gid FROM patch_seen WHERE game=?", (game,))}
    if not initialized:
        # First run: seed older history so members only receive the latest patch.
        for gid, _, _, _ in items[:-1]:
            patch_query("INSERT OR IGNORE INTO patch_seen VALUES (?, ?)", (game, gid))
            seen.add(gid)
        patch_query("INSERT OR IGNORE INTO patch_initialized VALUES (?)", (game,))
    pending = [item for item in items if item[0] not in seen]
    count = 0
    for gid, title, published, link in pending[:5]:
        embed = discord.Embed(
            title=f"{info['emoji']} {info['title']} • PATCH TRANSMISSION",
            description=f"**{discord.utils.escape_markdown(title)}**\nA new official update is available. Open the publisher's announcement for the full patch notes.",
            color=0x00AAFF, url=link, timestamp=published,
        )
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.add_field(name="📡 Official update", value=f"[Read the patch notes]({link})", inline=False)
        embed.set_footer(text=f"ORBITAL ESPORTS • Patch intelligence | {game}")
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        patch_query("INSERT OR IGNORE INTO patch_seen VALUES (?, ?)", (game, gid))
        count += 1
    patch_query("INSERT OR IGNORE INTO patch_initialized VALUES (?)", (game,))
    return f"{count} new patch alert(s)" if count else "up to date"


async def run_patch_scan(guild):
    results = []
    async with patch_mutex:
        configured = dict(patch_query("SELECT game, channel_id FROM patch_config"))
        for game in PATCH_GAMES:
            if game not in configured:
                results.append(f"{game}: not configured")
                continue
            try:
                status = await scan_patch_game(guild, game, configured[game])
                results.append(f"{game}: {status}")
            except Exception as error:
                log.exception("Official patch scan failed for %s", game)
                results.append(f"{game}: check failed ({type(error).__name__}); will retry")
    return results


@tasks.loop(hours=1)
async def patch_notes_loop():
    guild = bot.get_guild(LOBBY_GUILD)
    if guild is None or guild.unavailable or not bot.is_ready():
        return
    try:
        await run_patch_scan(guild)
    except Exception:
        log.exception("OEC patch scan failed")


@bot.listen("on_ready")
async def start_patch_notes():
    if not patch_notes_loop.is_running():
        patch_notes_loop.start()


@bot.tree.command(name="setup_patch_notes", description="Create official R6 and CS2 patch alert channels")
@app_commands.default_permissions(administrator=True)
async def setup_patch_notes(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None or guild.id != LOBBY_GUILD or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    categories = categories_named(guild.categories, LOBBY_CATEGORY)
    if len(categories) != 1:
        return await interaction.followup.send("Expected one OEC community category.", ephemeral=True)
    category = categories[0]
    if not guild.me or not guild.me.guild_permissions.manage_channels:
        return await interaction.followup.send("Orbital Command needs Manage Channels.", ephemeral=True)
    async with patch_mutex:
        plans = []
        for game, info in PATCH_GAMES.items():
            name = info["channel"]
            matches = [ch for ch in category.channels if channel_key(ch.name) == name]
            if len(matches) > 1 or (matches and not isinstance(matches[0], discord.TextChannel)):
                return await interaction.followup.send(f"Resolve duplicate or mismatched channels for {name}.", ephemeral=True)
            plans.append((game, name, matches[0] if matches else None))
        for game, name, channel in plans:
            if channel is None:
                channel = await category.create_text_channel(themed_channel_name(category, name), reason="OEC official patch alerts")
            permissions = channel.permissions_for(guild.me)
            if not (permissions.view_channel and permissions.send_messages and permissions.embed_links):
                return await interaction.followup.send(f"Orbital Command needs View Channel, Send Messages and Embed Links in {channel.mention}.", ephemeral=True)
            patch_query("INSERT OR REPLACE INTO patch_config VALUES (?, ?)", (game, channel.id))
    results = await run_patch_scan(guild)
    warning = "" if os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or os.getenv("OEC_PATCH_DB") else "\nUse persistent Railway storage to retain posted IDs across redeploys."
    await interaction.followup.send("Patch alerts configured. Checking hourly.\n" + "\n".join(results) + warning, ephemeral=True)


@bot.tree.command(name="check_patch_notes", description="Check official R6 and CS2 patch feeds now")
@app_commands.default_permissions(administrator=True)
async def check_patch_notes(interaction: discord.Interaction):
    if interaction.guild_id != LOBBY_GUILD or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    await interaction.followup.send("\n".join(await run_patch_scan(interaction.guild)), ephemeral=True)


@bot.tree.error
async def command_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
    log.exception("Application command failed", exc_info=error)
    message = "That command failed. Check Orbital Command's role position and permissions."
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


from creator_alerts import register_creator_alerts
register_creator_alerts(bot, channel_named, LOBBY_GUILD)


# Private Zomboid community setup. No other game roles or channels are modified.
zomboid_setup_lock=asyncio.Lock()
zomboid_startup_attempted=False

async def provision_zomboid(guild):
    async with zomboid_setup_lock:
        if not guild.me or not guild.me.guild_permissions.manage_channels or not guild.me.guild_permissions.manage_roles:
            raise ValueError("Orbital Command needs Manage Channels and Manage Roles.")
        roles=[role for role in guild.roles if role.name.casefold()=="zomboid"]
        if len(roles)!=1 or not roles[0].is_assignable() or roles[0].permissions.value:
            raise ValueError("Expected one assignable Zomboid role with no server-wide permissions.")
        role=roles[0]
        # Fetch the authoritative inventory to avoid duplicates during setup.
        inventory=raw_team_channel_inventory(await guild._state.http.get_all_guild_channels(guild.id))
        cats=[row for row in inventory if row[2]==4 and category_key(row[3])==ZOMBOID_CATEGORY]
        if len(cats)>1:
            raise ValueError("Multiple Project Zomboid categories found; not changing either.")
        staff=[r for r in guild.roles if r.name in STAFF_ROLES]
        overwrites={guild.default_role:discord.PermissionOverwrite(view_channel=False,connect=False),
                    role:discord.PermissionOverwrite(**{flag:True for flag in ZOMBOID_ACCESS_FLAGS}),
                    guild.me:discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,embed_links=True,attach_files=True,connect=True,speak=True)}
        for staff_role in staff:
            overwrites[staff_role]=discord.PermissionOverwrite(view_channel=True,send_messages=True,read_message_history=True,embed_links=True,attach_files=True,connect=True,speak=True)
        category=await guild.fetch_channel(cats[0][0]) if cats else None
        planned=[]
        if category:
            child_rows=[row for row in inventory if row[1]==category.id]
            if any(row[2] not in (0,2,5,13,15,16) for row in child_rows):
                raise ValueError("Existing Zomboid category contains an unsupported channel type; review manually.")
            children=[await guild.fetch_channel(row[0]) for row in child_rows]
            # Never overwrite custom access for an existing channel or grant outsiders access.
            approved_ids={x.id for x in overwrites}
            for ch in [category,*children]:
                if any(target.id not in approved_ids for target in ch.overwrites):
                    raise ValueError(f"Existing {ch.name} has custom permissions; manual review required.")
            for logical,kind in ZOMBOID_CHANNELS:
                matches=[ch for ch in children if channel_key(ch.name)==logical]
                expected=discord.TextChannel if kind=="text" else discord.VoiceChannel
                if len(matches)>1 or (matches and not isinstance(matches[0],expected)):
                    raise ValueError(f"Duplicate or mismatched channel: {logical}.")
                planned.append((logical,kind,matches[0] if matches else None))
            await category.edit(overwrites=overwrites,reason="OEC Project Zomboid role access")
            # Preserve existing channels and messages, while explicitly granting the requested access.
            for ch in children:
                if isinstance(ch,(discord.TextChannel,discord.VoiceChannel,discord.ForumChannel,discord.StageChannel)):
                    await ch.edit(overwrites=overwrites,reason="OEC Project Zomboid private community")
        else:
            category=await guild.create_category(ZOMBOID_THEME,overwrites=overwrites,reason="OEC Project Zomboid community")
            planned=[(logical,kind,None) for logical,kind in ZOMBOID_CHANNELS]
        created=[]
        for logical,kind,existing in planned:
            if existing:
                continue
            name=themed_channel_name(category,logical)
            if kind=="text":
                ch=await guild.create_text_channel(name,category=category,overwrites=overwrites,reason="OEC Project Zomboid community")
            else:
                ch=await guild.create_voice_channel(name,category=category,overwrites=overwrites,reason="OEC Project Zomboid community")
            created.append(ch)
        # Confirm actual permissions against Discord's fresh inventory before reporting success.
        updated=raw_team_channel_inventory(await guild._state.http.get_all_guild_channels(guild.id))
        resources=[await guild.fetch_channel(row[0]) for row in updated if row[0]==category.id or row[1]==category.id]
        for ch in resources:
            if ch.permissions_for(guild.default_role).view_channel or not ch.permissions_for(role).view_channel:
                raise ValueError(f"Privacy validation failed for {ch.name}.")
            if isinstance(ch,discord.TextChannel) and not (ch.permissions_for(role).send_messages and ch.permissions_for(role).read_message_history):
                raise ValueError(f"Text access validation failed for {ch.name}.")
            if isinstance(ch,discord.VoiceChannel) and not (ch.permissions_for(role).connect and ch.permissions_for(role).speak):
                raise ValueError(f"Voice access validation failed for {ch.name}.")
            for other in guild.roles:
                if other.id in {x.id for x in overwrites} or other.permissions.administrator or other.is_bot_managed():
                    continue
                if ch.permissions_for(other).view_channel:
                    raise ValueError(f"Unexpected role visibility on {ch.name}: {other.name}.")
        return category,created,len(resources)-1

@bot.tree.command(name="setup_project_zomboid",description="Create or repair the private Project Zomboid community category")
@app_commands.default_permissions(administrator=True)
async def setup_project_zomboid(interaction:discord.Interaction):
    if not interaction.guild or interaction.guild.id!=LOBBY_GUILD or not interaction.permissions.administrator:
        return await interaction.response.send_message("Only OEC administrators can run this.",ephemeral=True)
    await interaction.response.defer(ephemeral=True,thinking=True)
    try:
        cat,created,count=await provision_zomboid(interaction.guild)
        await interaction.followup.send(f"Project Zomboid ready: {count} channels, {len(created)} newly created. Zomboid role text/voice access verified.",ephemeral=True)
    except (discord.HTTPException,discord.InvalidData,ValueError,AttributeError,TypeError,KeyError) as error:
        log.warning("Project Zomboid setup stopped: %s",error)
        await interaction.followup.send(f"Setup stopped: {error}. Existing messages were not deleted.",ephemeral=True)

@bot.listen("on_ready")
async def provision_zomboid_on_ready():
    global zomboid_startup_attempted
    if zomboid_startup_attempted:
        return
    zomboid_startup_attempted=True
    guild=bot.get_guild(LOBBY_GUILD)
    if not guild:
        return
    marker=Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")/"oec-zomboid-provisioned"
    if marker.exists():
        return
    try:
        cat,created,count=await provision_zomboid(guild)
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.write_text(str(cat.id),encoding="utf-8")
        log.info("Project Zomboid ready: category %s, %s channels, %s created; role access verified",cat.id,count,len(created))
    except (discord.HTTPException,discord.InvalidData,ValueError,OSError,AttributeError,TypeError,KeyError):
        log.exception("Project Zomboid setup stopped; use /setup_project_zomboid after reviewing the inventory")


# One-time requested ordering change: keep Zomboid separate, immediately below CS2.
async def position_zomboid_after_cs2(guild):
    inventory=await guild._state.http.get_all_guild_channels(guild.id)
    raw_team_channel_inventory(inventory)
    categories=sorted((row for row in inventory if row["type"]==4),key=lambda row:(row["position"],int(row["id"])))
    pz=[row for row in categories if category_key(row["name"])==ZOMBOID_CATEGORY]
    cs2=[row for row in categories if category_key(row["name"])==TEAM_CATEGORIES["CS2"]]
    if len(pz)!=1 or len(cs2)!=1:
        raise ValueError("Expected exactly one Project Zomboid and CS2 category.")
    if categories.index(pz[0])==categories.index(cs2[0])+1:
        return int(pz[0]["id"])
    pz_cat=await guild.fetch_channel(int(pz[0]["id"]))
    cs2_cat=await guild.fetch_channel(int(cs2[0]["id"]))
    if not isinstance(pz_cat,discord.CategoryChannel) or not isinstance(cs2_cat,discord.CategoryChannel):
        raise ValueError("Category type changed.")
    await pz_cat.move(after=cs2_cat,reason="OEC requested category order: Project Zomboid below CS2")
    current=await guild._state.http.get_all_guild_channels(guild.id)
    ordered=[int(row["id"]) for row in sorted((row for row in current if row["type"]==4),key=lambda row:(row["position"],int(row["id"])))]
    if ordered.index(pz_cat.id)!=ordered.index(cs2_cat.id)+1:
        raise ValueError("Discord did not confirm the requested category order.")
    return pz_cat.id

@bot.listen("on_ready")
async def apply_zomboid_order_once():
    guild=bot.get_guild(LOBBY_GUILD)
    if not guild:
        return
    marker=Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")/"oec-zomboid-below-cs2"
    if marker.exists():
        return
    try:
        category_id=await position_zomboid_after_cs2(guild)
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.write_text(str(category_id),encoding="utf-8")
        log.info("Project Zomboid category %s confirmed directly below CS2 Division",category_id)
    except (discord.HTTPException,discord.InvalidData,ValueError,OSError,AttributeError,TypeError,KeyError):
        log.exception("Project Zomboid category move failed; no channel permissions changed")

# Restore the original archived R6 notes channel, retaining its ID and history.
r6_notes_restore_lock=asyncio.Lock()
r6_notes_restore_attempted=False

def notes_name_key(name):
    return re.sub(r"[^a-z0-9]+","-",name.casefold()).strip("-")

async def restore_r6_notes_channel(guild):
    async with r6_notes_restore_lock:
        if not guild.me or not guild.me.guild_permissions.manage_channels:
            raise ValueError("Bot needs Manage Channels.")
        raw=await guild._state.http.get_all_guild_channels(guild.id)
        inventory=raw_team_channel_inventory(raw)
        cats=[row for row in inventory if row[2]==4 and category_key(row[3])==TEAM_CATEGORIES["R6"]]
        if len(cats)!=1:
            raise ValueError("Expected exactly one R6 Division category.")
        destination=cats[0]
        archive_ids={row[0] for row in inventory if row[2]==4 and "archive" in row[3].casefold() and "support" not in row[3].casefold() and "ticket" not in row[3].casefold()}
        aliases={"r6-notes","r6-team-notes","siege-notes","rainbow-six-notes","rainbow-six-siege-notes","notes","team-notes"}
        # Administrator specifically confirmed archived notes channel 1.
        confirmed_id=1514379717015371836
        candidates=[row for row in inventory if row[0]==confirmed_id and row[2]==0 and row[1] in archive_ids and notes_name_key(row[3]) in aliases]
        active=[row for row in inventory if row[0]==confirmed_id and row[2]==0 and row[1]==destination[0]]
        if active and not candidates and len(active)==1:
            return active[0][0],active[0][3],"already present"
        if len(candidates)!=1:
            raise ValueError("Confirmed notes channel 1 is no longer in a legacy archive.")
        record=candidates[0]
        role_matches=[r for r in guild.roles if r.name=="R6 Team"]
        if len(role_matches)!=1:
            raise ValueError("Expected one R6 Team role.")
        role=role_matches[0]
        category=await guild.fetch_channel(destination[0])
        channel=await guild.fetch_channel(record[0])
        if not isinstance(category,discord.CategoryChannel) or not isinstance(channel,discord.TextChannel) or channel.category_id!=record[1]:
            raise ValueError("Channel or category changed during verification.")
        if category.permissions_for(guild.default_role).view_channel or not category.permissions_for(role).view_channel:
            raise ValueError("R6 category permissions are not private to the R6 team.")
        for other in guild.roles:
            if other==role or other.is_default() or other.permissions.administrator or other.is_bot_managed():
                continue
            if category.permissions_for(other).view_channel:
                raise ValueError("Unexpected role visibility on the R6 category: "+other.name)
        for member in guild.members:
            if member.bot or member.guild_permissions.administrator or role in member.roles:
                continue
            if category.permissions_for(member).view_channel:
                raise ValueError("Unexpected member visibility on the R6 category.")
        # Move in place and synchronize with the verified R6 category overwrites.
        await channel.edit(category=category,sync_permissions=True,reason="Restore original R6 notes channel with message history")
        updated=await guild.fetch_channel(record[0])
        if updated.category_id!=category.id or not updated.permissions_synced or updated.permissions_for(guild.default_role).view_channel or not updated.permissions_for(role).view_channel:
            raise ValueError("Discord did not verify the move and access; review the original channel manually.")
        return updated.id,updated.name,"moved"

@bot.listen("on_ready")
async def restore_r6_notes_once():
    global r6_notes_restore_attempted
    if r6_notes_restore_attempted:
        return
    r6_notes_restore_attempted=True
    guild=bot.get_guild(LOBBY_GUILD)
    if not guild:
        return
    marker=Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")/"oec-r6-notes-restored"
    if marker.exists():
        return
    try:
        channel_id,name,status=await restore_r6_notes_channel(guild)
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.write_text(str(channel_id),encoding="utf-8")
        log.info("R6 notes restoration verified: %s (%s) %s; original history retained",name,channel_id,status)
    except (discord.HTTPException,discord.InvalidData,ValueError,OSError,AttributeError,TypeError,KeyError) as error:
        log.warning("R6 notes restoration stopped: %s",error)

# Apply the requested themed name to the restored channel only.
@bot.listen("on_ready")
async def theme_restored_r6_notes():
    guild=bot.get_guild(LOBBY_GUILD)
    if not guild:
        return
    marker=Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")/"oec-r6-notes-themed"
    if marker.exists():
        return
    try:
        channel=await guild.fetch_channel(1514379717015371836)
        if not isinstance(channel,discord.TextChannel) or channel.guild.id!=LOBBY_GUILD or not channel.category or category_key(channel.category.name)!=TEAM_CATEGORIES["R6"] or channel_key(channel.name)!="notes":
            raise ValueError("Restored notes channel identity or category changed.")
        if channel.name!=CHANNEL_THEME["notes"]:
            await channel.edit(name=CHANNEL_THEME["notes"],reason="OEC channel appearance update")
        verified=await guild.fetch_channel(channel.id)
        if verified.name!=CHANNEL_THEME["notes"] or verified.category_id!=channel.category_id:
            raise ValueError("Discord did not confirm notes channel rename.")
        marker.parent.mkdir(parents=True,exist_ok=True)
        marker.write_text(str(channel.id),encoding="utf-8")
        log.info("R6 notes themed name verified: %s (%s)",verified.name,verified.id)
    except (discord.HTTPException,discord.InvalidData,ValueError,OSError,AttributeError,TypeError,KeyError) as error:
        log.warning("R6 notes appearance update stopped: %s",error)

from server_backups import register_backups

backup_layout = dict(LAYOUT)
backup_layout.pop("OEC COMPETITIVE", None)
backup_layout["START HERE"] += (("support", "text"),)
backup_layout["OEC STAFF"] += (("staff-dashboard", "text"), ("audit-log", "text"), ("bot-updates", "text"), ("inactivity-log", "text"))
backup_layout["OEC SUPPORT TICKETS"] = ()
backup_layout["OEC SUPPORT ARCHIVE"] = ()
backup_layout[LOBBY_CATEGORY] += ((LOBBY_TRIGGER, "voice"), (LOBBY_CONTROLS, "text"))
backup_layout[LOBBY_CATEGORY] += tuple((game["channel"], "text") for game in PATCH_GAMES.values())
for label, category_name in TEAM_CATEGORIES.items():
    backup_layout[category_name] = TEAM_CHANNEL_SPECS
backup_layout[TEAM_CATEGORIES["R6"]] += (("notes","text"),)
backup_layout[ZOMBOID_CATEGORY] = ZOMBOID_CHANNELS
register_backups(bot, LOBBY_GUILD, category_key, channel_key, backup_layout)


from security import register_security
register_security(bot, LOBBY_GUILD, STAFF_ROLES, channel_named)


from competitive import register_competitive
register_competitive(bot, LOBBY_GUILD, TEAM_CATEGORIES, category_key, channel_key)


from tickets import register_tickets
register_tickets(bot, LOBBY_GUILD, STAFF_ROLES, category_key, channel_key, raw_team_channel_inventory)


from staff_dashboard import register_dashboard
register_dashboard(bot, LOBBY_GUILD, STAFF_ROLES, category_key, channel_key, raw_team_channel_inventory)


from final_permissions_audit import register_final_audit
register_final_audit(bot, LOBBY_GUILD, STAFF_ROLES, GAME_ROLE_NAMES, category_key, channel_key)


from monitoring import register_monitoring
register_monitoring(bot, LOBBY_GUILD, STAFF_ROLES, category_key, channel_key, raw_team_channel_inventory)


token = os.getenv("DISCORD_TOKEN")
if not token:
    raise RuntimeError("DISCORD_TOKEN is required")
bot.run(token)

