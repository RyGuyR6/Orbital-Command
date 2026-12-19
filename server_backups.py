"""Private OEC structure and SQLite backups; missing-only channel recovery."""
import asyncio
import json
import logging
import os
import re
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import tasks

log = logging.getLogger("orbital-command.backups")
NAME_PATTERN = re.compile(r"oec-(?:manual|auto)-\d{8}T\d{6}Z-[a-f0-9]{8}\.zip")


def data_root():
    return Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")


def backup_root():
    root = data_root() / "oec-backups"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    return root


def backup_files():
    return sorted((p for p in backup_root().glob("oec-*.zip") if NAME_PATTERN.fullmatch(p.name) and p.is_file() and not p.is_symlink()), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)


def select_backup(filename):
    files = backup_files()
    if filename == "latest":
        return files[0] if files else None
    return next((p for p in files if p.name == filename), None)


def scheduled():
    return (backup_root() / "schedule.enabled").is_file()


def set_schedule(enabled):
    marker = backup_root() / "schedule.enabled"
    if enabled:
        marker.touch(mode=0o600, exist_ok=True)
    else:
        marker.unlink(missing_ok=True)


def source_databases():
    for name, variable in (("lobbies.sqlite3", "OEC_LOBBY_DB"), ("patch_notes.sqlite3", "OEC_PATCH_DB"), ("creators.sqlite3", "OEC_CREATOR_DB"), ("moderation.sqlite3", "OEC_MOD_DB"), ("competitive.sqlite3", "OEC_TEAM_DB"), ("tickets.sqlite3", "OEC_TICKET_DB"), ("monitoring.sqlite3", "OEC_MONITOR_DB")):
        p = Path(os.getenv(variable) or str(data_root() / name))
        if p.is_file():
            yield name, p


def sqlite_copy(source, destination):
    src = sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
        if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise RuntimeError("SQLite backup integrity check failed")
    finally:
        dst.close()
        src.close()


def write_backup(snapshot, automatic=False):
    root = backup_root()
    now = datetime.now(timezone.utc)
    name = f"oec-{'auto' if automatic else 'manual'}-{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}.zip"
    target = root / name
    with tempfile.TemporaryDirectory(prefix=".backup-", dir=root) as temp:
        directory = Path(temp)
        pending = directory / "pending.zip"
        with zipfile.ZipFile(pending, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("server-layout.json", json.dumps(snapshot, ensure_ascii=False, indent=2))
            for db_name, source in source_databases():
                copy = directory / db_name
                sqlite_copy(source, copy)
                archive.write(copy, f"bot-data/{db_name}")
        with zipfile.ZipFile(pending) as archive:
            if archive.testzip() is not None:
                raise RuntimeError("Archive integrity check failed")
            json.loads(archive.read("server-layout.json"))
        os.chmod(pending, 0o600)
        os.replace(pending, target)
    if automatic:
        cutoff = now.timestamp() - 30 * 86400
        for p in backup_files():
            if p.name.startswith("oec-auto-") and p != target and p.stat().st_mtime < cutoff:
                p.unlink()
    return target


def read_snapshot(path, guild_id):
    with zipfile.ZipFile(path) as archive:
        if archive.testzip() is not None:
            raise ValueError("Archive integrity failure")
        info = archive.getinfo("server-layout.json")
        if info.file_size > 10_000_000:
            raise ValueError("Inventory exceeds size limit")
        data = json.loads(archive.read(info))
    if data.get("schema") != 1 or data.get("guild_id") != guild_id or not isinstance(data.get("channels"), list):
        raise ValueError("Not a compatible backup for this server")
    return data


async def snapshot_guild(guild, category_key, channel_key, allowed):
    roles = await guild.fetch_roles()
    role_ids = {r.id for r in roles}
    cached = False
    try:
        channels = await guild.fetch_channels()
    except discord.InvalidData:
        channels = list(guild.channels)
        cached = True
    categories = {c.id: c for c in channels if isinstance(c, discord.CategoryChannel)}
    records = []
    for ch in channels:
        category = categories.get(getattr(ch, "category_id", None))
        kind = "category" if isinstance(ch, discord.CategoryChannel) else "text" if isinstance(ch, discord.TextChannel) else "voice" if isinstance(ch, discord.VoiceChannel) else str(ch.type)
        logical = category_key(ch.name) if kind == "category" else channel_key(ch.name)
        category_logical = category_key(category.name) if category else None
        managed = logical in allowed if kind == "category" else (logical, kind) in allowed.get(category_logical, ())
        overwrites = []
        for target, permission in ch.overwrites.items():
            allow, deny = permission.pair()
            target_kind = "role" if target.id in role_ids else "member" if isinstance(target, discord.Member) else "unknown"
            overwrites.append({"id": target.id, "kind": target_kind, "allow": allow.value, "deny": deny.value})
        record = {"id": ch.id, "name": ch.name, "logical": logical, "kind": kind, "category_id": getattr(ch, "category_id", None), "position": ch.position, "managed": managed, "overwrites": overwrites}
        if kind == "text":
            record.update(topic=ch.topic, nsfw=ch.nsfw, slowmode_delay=ch.slowmode_delay)
        elif kind == "voice":
            record.update(user_limit=ch.user_limit, bitrate=ch.bitrate)
        records.append(record)
    return {
        "schema": 1, "guild_id": guild.id, "guild_name": guild.name,
        "created_at": datetime.now(timezone.utc).isoformat(), "cached_channel_inventory": cached,
        "roles": [{"id": r.id, "name": r.name, "position": r.position, "permissions": r.permissions.value, "color": r.color.value, "hoist": r.hoist, "mentionable": r.mentionable, "managed": r.managed} for r in roles],
        "channels": records,
        "limitations": "No messages, threads, role assignments, integrations, secrets or media. Only designated permanent OEC channels are eligible for missing-only recovery.",
    }


def resolve_overwrites(guild, roles, record):
    result = {}
    for entry in record["overwrites"]:
        if entry["kind"] == "role":
            target = roles.get(entry["id"])
        elif entry["kind"] == "member":
            target = guild.get_member(entry["id"])
        else:
            target = None
        if target is None:
            raise ValueError(f"Missing or unknown overwrite target {entry['id']}")
        result[target] = discord.PermissionOverwrite.from_pair(discord.Permissions(entry["allow"]), discord.Permissions(entry["deny"]))
    return result


def register_backups(bot, guild_id, category_key, channel_key, allowed):
    mutex = asyncio.Lock()

    def is_admin(interaction):
        return interaction.guild_id == guild_id and interaction.permissions.administrator

    async def create_backup(guild, automatic=False):
        inventory = await snapshot_guild(guild, category_key, channel_key, allowed)
        return await asyncio.to_thread(write_backup, inventory, automatic)

    @tasks.loop(hours=1)
    async def daily_backup():
        guild = bot.get_guild(guild_id)
        if not guild or guild.unavailable or not bot.is_ready():
            return
        try:
            async with mutex:
                if not scheduled():
                    return
                recent = next((p for p in backup_files() if p.name.startswith("oec-auto-")), None)
                if not recent or datetime.now(timezone.utc).timestamp() - recent.stat().st_mtime >= 86400:
                    path = await create_backup(guild, True)
                    log.info("Verified OEC automatic backup %s", path.name)
        except Exception:
            log.exception("OEC automatic backup failed")

    @bot.listen("on_ready")
    async def start_backup_loop():
        if not daily_backup.is_running():
            daily_backup.start()

    @bot.tree.command(name="backup_schedule", description="Enable or disable daily private server backups")
    @app_commands.default_permissions(administrator=True)
    async def backup_schedule(interaction: discord.Interaction, enabled: bool):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        if enabled and not os.getenv("RAILWAY_VOLUME_MOUNT_PATH"):
            return await interaction.response.send_message("Mount a persistent Railway volume before enabling daily backups.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        async with mutex:
            set_schedule(enabled)
            if enabled:
                path = await create_backup(interaction.guild, True)
                return await interaction.followup.send(f"Daily backups enabled. First verified backup: {path.name}. Automatic copies retained for 30 days; manual copies retained.", ephemeral=True)
        await interaction.followup.send("Daily backups disabled. Existing copies retained.", ephemeral=True)

    @bot.tree.command(name="backup_now", description="Save and verify a private on-demand OEC server backup")
    @app_commands.default_permissions(administrator=True)
    async def backup_now(interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        async with mutex:
            path = await create_backup(interaction.guild)
        warning = "" if os.getenv("RAILWAY_VOLUME_MOUNT_PATH") else " No persistent volume detected; download the backup before redeploying."
        await interaction.followup.send(f"Verified backup: {path.name} ({path.stat().st_size:,} bytes). Use /backup_download to save a private copy.{warning}", ephemeral=True)

    @bot.tree.command(name="backup_list", description="List saved OEC backups and schedule state")
    @app_commands.default_permissions(administrator=True)
    async def backup_list(interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        files = backup_files()
        report = "\n".join(f"{p.name} — {p.stat().st_size:,} bytes" for p in files[:20]) or "No backups."
        await interaction.response.send_message(f"Schedule: {'enabled' if scheduled() else 'disabled'} | {len(files)} copies\n{report}", ephemeral=True)

    @bot.tree.command(name="backup_download", description="Download a private verified OEC backup archive")
    @app_commands.default_permissions(administrator=True)
    async def backup_download(interaction: discord.Interaction, filename: str = "latest"):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        async with mutex:
            path = select_backup(filename)
            if path is None:
                return await interaction.followup.send("Backup not found. Use /backup_list.", ephemeral=True)
            await asyncio.to_thread(read_snapshot, path, guild_id)
            if path.stat().st_size > interaction.guild.filesize_limit:
                return await interaction.followup.send("Backup exceeds the Discord upload limit. Retrieve it from the private Railway volume.", ephemeral=True)
            await interaction.followup.send("Private server configuration and bot data. Store this securely; do not share it publicly.", file=discord.File(path), ephemeral=True)

    @bot.tree.command(name="restore_server", description="Preview or recreate missing permanent channels from a local backup")
    @app_commands.default_permissions(administrator=True)
    async def restore_server(interaction: discord.Interaction, filename: str = "latest", apply: bool = False):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        guild = interaction.guild
        async with mutex:
            path = select_backup(filename)
            if path is None:
                return await interaction.followup.send("Backup not found. Use /backup_list.", ephemeral=True)
            snapshot = await asyncio.to_thread(read_snapshot, path, guild_id)
            if not guild.me or not (guild.me.guild_permissions.manage_channels and guild.me.guild_permissions.manage_roles):
                return await interaction.followup.send("Orbital Command needs Manage Channels and Manage Roles.", ephemeral=True)
            try:
                current = await guild.fetch_channels()
            except discord.InvalidData:
                return await interaction.followup.send("Discord returned unsupported channels; restore paused rather than relying on an incomplete inventory.", ephemeral=True)
            roles = {role.id: role for role in await guild.fetch_roles()}
            by_id = {ch.id: ch for ch in current}
            categories = [ch for ch in current if isinstance(ch, discord.CategoryChannel)]
            records = [r for r in snapshot["channels"] if r.get("managed")]
            category_map = {}
            category_jobs = []
            channel_jobs = []
            skipped = []
            present = 0

            for record in (r for r in records if r["kind"] == "category"):
                key = category_key(record["name"])
                if key not in allowed:
                    continue
                matches = [c for c in categories if c.id == record["id"] or category_key(c.name) == key]
                duplicates = [r for r in records if r["kind"] == "category" and category_key(r["name"]) == key]
                if len(matches) > 1 or len(duplicates) > 1:
                    skipped.append(f"{record['name']}: duplicate category")
                    continue
                if matches:
                    category_map[record["id"]] = matches[0]
                    present += 1
                    continue
                try:
                    overwrites = resolve_overwrites(guild, roles, record)
                except ValueError as error:
                    skipped.append(f"{record['name']}: {error}")
                    continue
                category_map[record["id"]] = None
                category_jobs.append((record, overwrites))

            for record in (r for r in records if r["kind"] in ("text", "voice")):
                parent_id = record["category_id"]
                if parent_id not in category_map:
                    skipped.append(f"{record['name']}: parent unavailable")
                    continue
                parent_record = next(r for r in records if r["id"] == parent_id)
                logical = channel_key(record["name"])
                if (logical, record["kind"]) not in allowed.get(category_key(parent_record["name"]), ()):
                    continue
                if record["id"] in by_id:
                    present += 1
                    continue
                parent = category_map[parent_id]
                matches = [ch for ch in current if parent and getattr(ch, "category_id", None) == parent.id and channel_key(ch.name) == logical]
                duplicates = [r for r in records if r["category_id"] == parent_id and channel_key(r["name"]) == logical]
                expected = discord.TextChannel if record["kind"] == "text" else discord.VoiceChannel
                if len(matches) > 1 or len(duplicates) > 1 or (matches and not isinstance(matches[0], expected)):
                    skipped.append(f"{record['name']}: duplicate or mismatched channel")
                    continue
                if matches:
                    present += 1
                    continue
                try:
                    overwrites = resolve_overwrites(guild, roles, record)
                except ValueError as error:
                    skipped.append(f"{record['name']}: {error}")
                    continue
                channel_jobs.append((record, overwrites))

            report = [f"Backup: {path.name}", f"Existing items untouched: {present}", "Missing categories:"]
            report.extend(r["name"] for r, _ in category_jobs)
            report.append("Missing channels:")
            report.extend(r["name"] for r, _ in channel_jobs)
            report.append("Skipped:")
            report.extend(skipped)
            report.append("New items use backed-up permission overwrites. Existing items, roles and bot databases are never edited.")
            if not apply:
                return await interaction.followup.send(
                    f"Preview: {len(category_jobs)} categories and {len(channel_jobs)} channels would be created. {len(skipped)} skipped. No changes made.",
                    file=discord.File(BytesIO("\n".join(report).encode()), filename="oec-restore-preview.txt"), ephemeral=True,
                )
            completed = 0
            try:
                for record, overwrites in category_jobs:
                    created = await guild.create_category(record["name"], overwrites=overwrites, reason="Administrator-approved OEC missing-only restore")
                    category_map[record["id"]] = created
                    completed += 1
                for record, overwrites in channel_jobs:
                    parent = category_map[record["category_id"]]
                    kwargs = {"category": parent, "overwrites": overwrites, "reason": "Administrator-approved OEC missing-only restore"}
                    if record["kind"] == "text":
                        await guild.create_text_channel(record["name"], topic=record.get("topic"), nsfw=record.get("nsfw", False), slowmode_delay=record.get("slowmode_delay", 0), **kwargs)
                    else:
                        await guild.create_voice_channel(record["name"], user_limit=record.get("user_limit", 0), **kwargs)
                    completed += 1
            except discord.HTTPException as error:
                return await interaction.followup.send(f"Restore stopped after {completed} creations (Discord code {error.code}). Rerun preview before retrying. Nothing was deleted or overwritten.", ephemeral=True)
            await interaction.followup.send(f"Restored {completed} missing items. {len(skipped)} skipped. Existing resources were untouched. Repost any missing panels and rerun feature setup commands for recreated channels.", ephemeral=True)
