"""OEC moderation cases, conservative spam protection, and read-only security audit."""
import hashlib
import logging
import os
import sqlite3
import time
from collections import Counter, deque
from contextlib import closing
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from typing import Literal

import discord
from discord import app_commands

log = logging.getLogger("orbital-command.security")
RISKY = ("administrator", "manage_guild", "manage_roles", "manage_channels", "manage_webhooks",
         "ban_members", "kick_members", "moderate_members", "manage_messages", "mention_everyone")


def db_path():
    return Path(os.getenv("OEC_MOD_DB") or str(Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data") / "moderation.sqlite3"))


def query(sql, params=()):
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=3)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS security_settings (guild INTEGER PRIMARY KEY, mode TEXT NOT NULL)")
        conn.execute("""CREATE TABLE IF NOT EXISTS moderation_cases (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, target INTEGER NOT NULL,
            actor INTEGER NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL, created INTEGER NOT NULL,
            channel INTEGER, resolved_by INTEGER, resolved_at INTEGER, resolution TEXT)""")
        conn.execute("CREATE INDEX IF NOT EXISTS cases_target ON moderation_cases(guild, target, id)")
        conn.execute("""CREATE TABLE IF NOT EXISTS member_reports (
            id INTEGER PRIMARY KEY AUTOINCREMENT, guild INTEGER NOT NULL, reporter INTEGER NOT NULL,
            target INTEGER NOT NULL, reason TEXT NOT NULL, created INTEGER NOT NULL,
            channel INTEGER, status TEXT NOT NULL DEFAULT 'open',
            reviewer INTEGER, reviewed INTEGER, resolution TEXT)""")
        conn.execute("CREATE INDEX IF NOT EXISTS reports_reporter ON member_reports(guild, reporter, created)")
        conn.execute("CREATE INDEX IF NOT EXISTS reports_queue ON member_reports(guild, status, id)")
        cursor = conn.execute(sql, params)
        return cursor.fetchall() if cursor.description else cursor.lastrowid


def mode_for(guild):
    rows = query("SELECT mode FROM security_settings WHERE guild=?", (guild,))
    return rows[0][0] if rows else "monitor"


def set_mode(guild, mode):
    query("INSERT OR REPLACE INTO security_settings VALUES (?, ?)", (guild, mode))


def create_case(guild, target, actor, action, reason, channel=None):
    return query("INSERT INTO moderation_cases(guild,target,actor,action,reason,created,channel) VALUES (?,?,?,?,?,?,?)",
                 (guild, target, actor, action, reason[:500], int(time.time()), channel))


def clean_reason(reason):
    return reason.strip()[:500]


def submit_report(guild, reporter, target, reason, channel, now=None):
    """Limit each member to three reports per ten minutes, atomically."""
    now = int(time.time()) if now is None else now
    rows = query("""INSERT INTO member_reports(guild,reporter,target,reason,created,channel)
        SELECT ?,?,?,?,?,? WHERE (SELECT COUNT(*) FROM member_reports
        WHERE guild=? AND reporter=? AND created>?) < 3 RETURNING id""",
        (guild, reporter, target, reason[:1000], now, channel, guild, reporter, now - 600))
    return rows[0][0] if rows else None


def review_report(guild, report_id, reviewer, status, reason):
    if status not in ("resolved", "dismissed"):
        raise ValueError("Invalid report status")
    rows = query("""UPDATE member_reports SET status=?,reviewer=?,reviewed=?,resolution=?
        WHERE guild=? AND id=? AND status='open' AND reporter<>? AND target<>? RETURNING id""",
        (status, reviewer, int(time.time()), reason[:500], guild, report_id, reviewer, reviewer))
    return bool(rows)


class SpamTracker:
    """Short-lived hashes/counts only; no raw message text is retained."""
    def __init__(self):
        self.messages = {}
        self.alerted = {}
        self.joins = deque()
        self.last_raid = None
        self.last_cleanup = None

    def cleanup(self, now):
        if self.last_cleanup is not None and now - self.last_cleanup < 30:
            return
        self.last_cleanup = now
        self.messages = {key: value for key, value in self.messages.items()
                         if value and now - value[-1][0] <= 15}
        self.alerted = {key: value for key, value in self.alerted.items() if now - value < 600}

    def message(self, key, now, body, mentions):
        self.cleanup(now)
        if key not in self.messages and len(self.messages) >= 10000:
            return None
        queue = self.messages.setdefault(key, deque(maxlen=20))
        normalized = " ".join(body.casefold().split())
        digest = hashlib.sha256(normalized.encode()).digest() if len(normalized) >= 15 else None
        while queue and now - queue[0][0] > 12:
            queue.popleft()
        queue.append((now, digest))
        if mentions >= 8:
            reason = "Mass mentions (8+ distinct users in one message)"
        elif sum(now - item[0] <= 10 for item in queue) >= 12:
            reason = "Message flood (12+ messages in 10 seconds)"
        elif digest is not None and sum(item[1] == digest for item in queue) >= 5:
            reason = "Repeated message (5+ copies in 12 seconds)"
        else:
            return None
        if key in self.alerted and now - self.alerted[key] < 600:
            return None
        self.alerted[key] = now
        return reason

    def join(self, now):
        while self.joins and now - self.joins[0] > 30:
            self.joins.popleft()
        self.joins.append(now)
        if len(self.joins) >= 8 and (self.last_raid is None or now - self.last_raid >= 300):
            self.last_raid = now
            return len(self.joins)
        return None

    def reset(self):
        self.messages.clear()
        self.alerted.clear()
        self.joins.clear()
        self.last_raid = None


def register_security(bot, guild_id, staff_names, channel_named):
    tracker = SpamTracker()
    active_mode = None
    allowed_mentions = discord.AllowedMentions.none()

    def staff(member):
        if not isinstance(member, discord.Member) or member.guild.id != guild_id:
            return False
        if member.guild_permissions.administrator:
            return True
        counts = Counter(role.name for role in member.guild.roles)
        return any(role.name in staff_names and counts[role.name] == 1 and not role.managed for role in member.roles)

    def current_mode():
        nonlocal active_mode
        if active_mode is None:
            active_mode = mode_for(guild_id)
        return active_mode

    def protected(member):
        return member.bot or staff(member) or member.guild_permissions.administrator or member.guild_permissions.moderate_members or member.guild_permissions.manage_guild or member.guild_permissions.manage_roles or member.guild_permissions.manage_messages

    def mod_channel(guild):
        channel = channel_named(guild, "mod-logs")
        if not isinstance(channel, discord.TextChannel) or not guild.me:
            return None
        perms = channel.permissions_for(guild.me)
        if not (perms.view_channel and perms.send_messages):
            return None
        if channel.permissions_for(guild.default_role).view_channel:
            return None
        # Fail closed if the cached membership or an ordinary role can see the log.
        for member in guild.members:
            if not member.bot and not staff(member) and channel.permissions_for(member).view_channel:
                return None
        counts = Counter(role.name for role in guild.roles)
        for role in guild.roles:
            trusted_staff_role = role.name in staff_names and counts[role.name] == 1 and not role.managed
            if role.is_default() or role.is_bot_managed() or role.permissions.administrator or trusted_staff_role:
                continue
            if channel.permissions_for(role).view_channel:
                return None
        for target, overwrite in channel.overwrites.items():
            if overwrite.view_channel is not True:
                continue
            if isinstance(target, discord.Member):
                if not target.bot and not staff(target):
                    return None
            elif not isinstance(target, discord.Role):
                return None
        return channel

    async def log_event(guild, message):
        try:
            channel = mod_channel(guild)
            if channel:
                await channel.send(message[:1900], allowed_mentions=allowed_mentions)
                return True
        except (discord.HTTPException, AttributeError):
            pass
        log.warning("Private OEC mod-log unavailable; case retained in database")
        return False

    async def deny(interaction, text):
        await interaction.response.send_message(text, ephemeral=True)
        return False

    async def require(interaction, permission=None, admin=False):
        if interaction.guild_id != guild_id or not staff(interaction.user):
            return await deny(interaction, "This command is restricted to OEC staff.")
        if admin and not interaction.permissions.administrator:
            return await deny(interaction, "Only OEC administrators can run this command.")
        if permission and not getattr(interaction.permissions, permission):
            return await deny(interaction, "You need the Discord permission: " + permission.replace("_", " ") + ".")
        return True

    def target_error(actor, target, bot_check=False):
        if target.id == actor.id or target.id == target.guild.owner_id or target.bot or target.guild_permissions.administrator:
            return "That member is protected from this action."
        if actor.id != target.guild.owner_id and target.top_role >= actor.top_role:
            return "You cannot moderate a member with an equal or higher role."
        me = target.guild.me
        if bot_check and (not me or not me.guild_permissions.moderate_members or target.top_role >= me.top_role):
            return "Orbital Command needs Moderate Members and a higher role than the target."
        return None

    async def record(interaction, target, action, reason):
        case = create_case(guild_id, target, interaction.user.id, action, reason, interaction.channel_id)
        posted = await log_event(interaction.guild, f"🛡️ Case #{case} · {action} · member `{target}` · staff `{interaction.user.id}`\nReason: {reason}")
        suffix = "" if posted else " Private log unavailable; saved in case history."
        return case, suffix

    @bot.tree.command(name="warn", description="Record a persistent warning for a member")
    @app_commands.default_permissions(moderate_members=True)
    async def warn(interaction: discord.Interaction, member: discord.Member, reason: str):
        if not await require(interaction, "moderate_members"):
            return
        reason = clean_reason(reason)
        error = target_error(interaction.user, member)
        if error or not reason:
            return await deny(interaction, error or "Provide a warning reason.")
        await interaction.response.defer(ephemeral=True)
        case, suffix = await record(interaction, member.id, "warning", reason)
        await interaction.followup.send(f"Warning #{case} saved for {member.mention}.{suffix}", ephemeral=True, allowed_mentions=allowed_mentions)

    @bot.tree.command(name="timeout", description="Temporarily timeout a member and save a moderation case")
    @app_commands.default_permissions(moderate_members=True)
    async def timeout_member(interaction: discord.Interaction, member: discord.Member, minutes: app_commands.Range[int, 1, 10080], reason: str):
        if not await require(interaction, "moderate_members"):
            return
        reason = clean_reason(reason)
        error = target_error(interaction.user, member, True)
        if error or not reason:
            return await deny(interaction, error or "Provide a timeout reason.")
        await interaction.response.defer(ephemeral=True)
        try:
            await member.timeout(timedelta(minutes=minutes), reason=f"OEC staff {interaction.user.id}: {reason[:400]}")
        except discord.HTTPException as error:
            return await interaction.followup.send(f"Timeout failed (Discord code {error.code}).", ephemeral=True)
        case, suffix = await record(interaction, member.id, "timeout", f"{minutes} min — {reason}")
        await interaction.followup.send(f"Timeout applied. Case #{case}.{suffix}", ephemeral=True)

    @bot.tree.command(name="untimeout", description="Remove an active timeout and record the action")
    @app_commands.default_permissions(moderate_members=True)
    async def untimeout(interaction: discord.Interaction, member: discord.Member, reason: str):
        if not await require(interaction, "moderate_members"):
            return
        reason = clean_reason(reason)
        error = target_error(interaction.user, member, True)
        if error or not reason:
            return await deny(interaction, error or "Provide a reason.")
        if not member.is_timed_out():
            return await deny(interaction, "This member is not currently timed out.")
        await interaction.response.defer(ephemeral=True)
        try:
            await member.timeout(None, reason=f"OEC staff {interaction.user.id}: {reason[:400]}")
        except discord.HTTPException as error:
            return await interaction.followup.send(f"Could not remove timeout (Discord code {error.code}).", ephemeral=True)
        case, suffix = await record(interaction, member.id, "untimeout", reason)
        await interaction.followup.send(f"Timeout removed. Case #{case}.{suffix}", ephemeral=True)

    @bot.tree.command(name="purge", description="Delete recent unpinned messages and log the action")
    @app_commands.default_permissions(manage_messages=True)
    async def purge(interaction: discord.Interaction, amount: app_commands.Range[int, 1, 100]):
        if not await require(interaction, "manage_messages"):
            return
        if not isinstance(interaction.channel, discord.TextChannel):
            return await deny(interaction, "Use this in a text channel.")
        if not interaction.app_permissions.manage_messages or not interaction.app_permissions.read_message_history:
            return await deny(interaction, "Orbital Command needs Manage Messages and Read Message History here.")
        await interaction.response.defer(ephemeral=True)
        try:
            deleted = await interaction.channel.purge(limit=amount, check=lambda message: not message.pinned, reason=f"OEC purge by {interaction.user.id}")
        except discord.HTTPException as error:
            return await interaction.followup.send(f"Purge stopped (Discord code {error.code}); some messages may have been deleted.", ephemeral=True)
        case, suffix = await record(interaction, 0, "purge", f"Deleted {len(deleted)} unpinned messages in channel {interaction.channel_id}")
        await interaction.followup.send(f"Deleted {len(deleted)} messages. Case #{case}.{suffix}", ephemeral=True)

    @bot.tree.command(name="mod_history", description="View recent moderation cases for a member or the server")
    @app_commands.default_permissions(moderate_members=True)
    async def mod_history(interaction: discord.Interaction, member: discord.Member = None):
        if not await require(interaction, "moderate_members"):
            return
        sql = "SELECT id,target,actor,action,reason,created,resolved_by,resolution FROM moderation_cases WHERE guild=?"
        params = (guild_id,)
        if member:
            sql += " AND target=?"
            params += (member.id,)
        rows = query(sql + " ORDER BY id DESC LIMIT 50", params)
        if not rows:
            return await interaction.response.send_message("No recorded cases.", ephemeral=True)
        lines = []
        for cid, target, actor, action, reason, created, resolver, resolution in rows:
            stamp = datetime.fromtimestamp(created, timezone.utc).isoformat()
            lines.append(f"#{cid} | {stamp} | {action} | target {target} | actor {actor}\n{reason}" +
                         (f"\nResolved by {resolver}: {resolution}" if resolver else ""))
        await interaction.response.send_message(f"{len(rows)} recent cases (private).", file=discord.File(BytesIO("\n\n".join(lines).encode()), filename="oec-moderation-history.txt"), ephemeral=True)

    @bot.tree.command(name="resolve_warning", description="Mark a warning resolved while preserving its history")
    @app_commands.default_permissions(administrator=True)
    async def resolve_warning(interaction: discord.Interaction, case_id: int, reason: str):
        if not await require(interaction, admin=True):
            return
        reason = clean_reason(reason)
        if not reason or case_id < 1 or case_id > 2**63 - 1:
            return await deny(interaction, "Provide a valid case ID and reason.")
        rows = query("SELECT id FROM moderation_cases WHERE guild=? AND id=? AND action='warning' AND resolved_at IS NULL", (guild_id, case_id))
        if not rows:
            return await deny(interaction, "No unresolved warning with that ID.")
        query("UPDATE moderation_cases SET resolved_by=?,resolved_at=?,resolution=? WHERE guild=? AND id=? AND resolved_at IS NULL",
              (interaction.user.id, int(time.time()), reason, guild_id, case_id))
        await interaction.response.defer(ephemeral=True)
        posted = await log_event(interaction.guild, f"🛡️ Warning #{case_id} resolved by `{interaction.user.id}`: {reason}")
        await interaction.followup.send(f"Warning #{case_id} resolved; original record retained." + ("" if posted else " Private log unavailable."), ephemeral=True)

    @bot.tree.command(name="report_member", description="Privately report a member or community safety concern to OEC admins")
    async def report_member(interaction: discord.Interaction, member: discord.Member, reason: str):
        if interaction.guild_id != guild_id or not isinstance(interaction.user, discord.Member) or interaction.user.bot:
            return await deny(interaction, "This command is for members of OEC.")
        reason = reason.strip()
        if member.id == interaction.user.id or member.bot:
            return await deny(interaction, "Choose another human member.")
        if not 10 <= len(reason) <= 1000:
            return await deny(interaction, "Describe the concern in 10–1000 characters. Include relevant context or a Discord message link if available.")
        await interaction.response.defer(ephemeral=True)
        report_id = submit_report(guild_id, interaction.user.id, member.id, reason, interaction.channel_id)
        if report_id is None:
            return await interaction.followup.send("Report limit reached (3 per 10 minutes). Please wait before submitting another.", ephemeral=True)
        await interaction.followup.send(f"Your report #{report_id} was saved for administrator review. No automatic punishment was applied. Use /my_reports to check its status. Administrators with database or backup access may also access submitted reports.", ephemeral=True)
        await log_event(interaction.guild, "📬 A new private member report is waiting for administrator review. Admins can use /reports.")

    @bot.tree.command(name="my_reports", description="Privately check the status of your submitted reports")
    async def my_reports(interaction: discord.Interaction):
        if interaction.guild_id != guild_id or not isinstance(interaction.user, discord.Member):
            return await deny(interaction, "This command is for OEC members.")
        rows = query("SELECT id,status,created FROM member_reports WHERE guild=? AND reporter=? ORDER BY id DESC LIMIT 20",
                     (guild_id, interaction.user.id))
        lines = [f"Report #{rid} — {status} · <t:{created}:d>" for rid, status, created in rows]
        await interaction.response.send_message("\n".join(lines) or "You have not submitted any reports.", ephemeral=True, allowed_mentions=allowed_mentions)

    @bot.tree.command(name="reports", description="Review private open or closed member reports as an administrator")
    @app_commands.default_permissions(administrator=True)
    async def reports(interaction: discord.Interaction, status: Literal["open", "resolved", "dismissed"] = "open"):
        if not await require(interaction, admin=True):
            return
        rows = query("""SELECT id,reporter,target,reason,created,channel,status,reviewer,resolution
            FROM member_reports WHERE guild=? AND status=? AND reporter<>? AND target<>?
            ORDER BY id DESC LIMIT 30""", (guild_id, status, interaction.user.id, interaction.user.id))
        if not rows:
            return await interaction.response.send_message("No matching reports available for your review.", ephemeral=True)
        lines = []
        for rid, reporter, target, reason, created, channel, state, reviewer, resolution in rows:
            stamp = datetime.fromtimestamp(created, timezone.utc).isoformat()
            lines.append(f"Report #{rid} | {state} | {stamp}\nReporter ID: {reporter} | Target ID: {target} | Channel ID: {channel}\n{reason}" +
                         (f"\nReviewed by {reviewer}: {resolution}" if reviewer else ""))
        await interaction.response.send_message(f"{len(rows)} reports. Confidential — do not share this file. Reports involving you are excluded.", file=discord.File(BytesIO("\n\n".join(lines).encode()), filename="oec-private-reports.txt"), ephemeral=True)

    @bot.tree.command(name="resolve_report", description="Close a report with an administrator review note")
    @app_commands.default_permissions(administrator=True)
    async def resolve_report(interaction: discord.Interaction, report_id: int, outcome: Literal["resolved", "dismissed"], reason: str):
        if not await require(interaction, admin=True):
            return
        reason = clean_reason(reason)
        if not reason or not 1 <= report_id <= 2**63 - 1:
            return await deny(interaction, "Provide a valid report ID and review note.")
        if not review_report(guild_id, report_id, interaction.user.id, outcome, reason):
            return await deny(interaction, "No eligible open report. You cannot review reports you filed or that concern you.")
        await interaction.response.send_message(f"Report #{report_id} marked {outcome}. The review note is private. No punishment was applied by this command.", ephemeral=True)

    @bot.tree.command(name="security_config", description="Choose off, report-only monitor, or automatic spam timeouts")
    @app_commands.default_permissions(administrator=True)
    async def security_config(interaction: discord.Interaction, mode: Literal["off", "monitor", "enforce"]):
        nonlocal active_mode
        if not await require(interaction, admin=True):
            return
        if mode == "enforce" and (not interaction.guild.me or not interaction.guild.me.guild_permissions.moderate_members or not mod_channel(interaction.guild)):
            return await deny(interaction, "Enforce mode requires Moderate Members and a private, writable mod-logs channel.")
        set_mode(guild_id, mode)
        active_mode = mode
        tracker.reset()
        await interaction.response.send_message({
            "off": "Automatic incident detection disabled. Manual moderation remains available.",
            "monitor": "Report-only detection enabled. No automatic actions are taken.",
            "enforce": "Spam timeouts enabled (5 minutes for detected mass mentions, flooding or repeated messages). Raid bursts are alerts only. Staff and privileged members are exempt."
        }[mode], ephemeral=True)

    @bot.tree.command(name="security_status", description="Check security mode, incident counts and private logging")
    @app_commands.default_permissions(moderate_members=True)
    async def security_status(interaction: discord.Interaction):
        if not await require(interaction, "moderate_members"):
            return
        total = query("SELECT COUNT(*) FROM moderation_cases WHERE guild=?", (guild_id,))[0][0]
        warnings = query("SELECT COUNT(*) FROM moderation_cases WHERE guild=? AND action='warning' AND resolved_at IS NULL", (guild_id,))[0][0]
        open_reports = query("SELECT COUNT(*) FROM member_reports WHERE guild=? AND status='open'", (guild_id,))[0][0]
        storage = "persistent volume configured" if os.getenv("RAILWAY_VOLUME_MOUNT_PATH") else "no Railway volume detected; verify storage before redeploy"
        await interaction.response.send_message(
            f"🛰️ Security: **{current_mode()}**\nCases: {total} | Open warnings: {warnings} | Open reports: {open_reports}\nPrivate mod-log: {'ready' if mod_channel(interaction.guild) else 'unavailable — check permissions'}\nStorage: {storage}\nTriggers: 8 distinct user mentions; 12 messages/10s; 5 identical messages/12s; 8 joins/30s (alert only).",
            ephemeral=True)

    @bot.tree.command(name="security_audit", description="Read-only review of privileged roles and sensitive logging access")
    @app_commands.default_permissions(administrator=True)
    async def security_audit(interaction: discord.Interaction):
        if not await require(interaction, admin=True):
            return
        await interaction.response.defer(ephemeral=True)
        roles = await interaction.guild.fetch_roles()
        counts = Counter(role.name for role in roles)
        lines = ["OEC privileged server roles (review all grants; no changes made)"]
        for role in roles:
            flags = [name for name in RISKY if getattr(role.permissions, name)]
            if flags:
                lines.append(f"{role.name} ({role.id}) {'[managed] ' if role.managed else ''}: {', '.join(flags)}")
        lines.append("\nDuplicate role names: " + (", ".join(name for name, count in counts.items() if count > 1) or "none"))
        lines.append("Staff roles: " + ", ".join(f"{name} ({counts[name]})" for name in sorted(staff_names)))
        lines.append("Private mod-log: " + ("ready" if mod_channel(interaction.guild) else "unavailable or potentially exposed"))
        lines.append("Note: role grants are server-wide. This is not an exhaustive channel-overwrite audit.")
        await interaction.followup.send("Security audit complete. No permissions changed.", file=discord.File(BytesIO("\n".join(lines).encode()), filename="oec-security-audit.txt"), ephemeral=True)

    @bot.listen("on_message")
    async def monitor_message(message):
        if not message.guild or message.guild.id != guild_id or message.webhook_id or not isinstance(message.author, discord.Member) or protected(message.author):
            return
        try:
            mode = current_mode()
            if mode == "off":
                return
            reason = tracker.message(message.author.id, time.monotonic(), message.content, len({member.id for member in message.mentions if member.id != message.author.id and not member.bot}))
            if not reason:
                return
            case = create_case(guild_id, message.author.id, bot.user.id, "spam_alert", reason, message.channel.id)
            applied = False
            member = message.author
            # Do not enforce if staff logging is unsafe or the timeout would shorten an existing one.
            if mode == "enforce" and mod_channel(message.guild) and not member.is_timed_out() and message.guild.me and message.guild.me.guild_permissions.moderate_members and member.top_role < message.guild.me.top_role:
                try:
                    await member.timeout(timedelta(minutes=5), reason=f"OEC automated protection, case #{case}: {reason}")
                    applied = True
                    create_case(guild_id, member.id, bot.user.id, "auto_timeout", f"5 min — {reason} (alert #{case})", message.channel.id)
                except discord.HTTPException:
                    log.warning("OEC automatic timeout failed for case %s", case)
            await log_event(message.guild, f"🚨 Spam alert #{case} · member `{member.id}` · channel `{message.channel.id}`\n{reason}. {'5-minute timeout applied.' if applied else 'No timeout applied.'}")
        except Exception:
            log.exception("OEC spam detection failed")

    @bot.listen("on_member_join")
    async def monitor_join(member):
        if member.guild.id != guild_id or member.bot:
            return
        try:
            if current_mode() == "off":
                return
            count = tracker.join(time.monotonic())
            if count:
                reason = f"{count} human joins in 30 seconds; possible raid. Alert only."
                case = create_case(guild_id, 0, bot.user.id, "join_burst", reason)
                await log_event(member.guild, f"🚨 Raid alert #{case} · {reason} Review server activity and Discord native raid protections.")
        except Exception:
            log.exception("OEC join monitoring failed")
