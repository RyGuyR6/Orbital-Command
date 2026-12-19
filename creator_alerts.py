"""OEC creator notifications. Only public Twitch live and YouTube upload metadata."""
import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

import discord
from discord import app_commands
from discord.ext import tasks

log = logging.getLogger("orbital-command.creators")
MAX_CREATORS = 30
ATOM = "{http://www.w3.org/2005/Atom}"
YT = "{http://www.youtube.com/xml/schemas/2015}"
TWITCH_LOGIN = re.compile(r"[a-z0-9_]{1,25}")
YOUTUBE_ID = re.compile(r"UC[A-Za-z0-9_-]{22}")
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_token = None
_token_expiry = 0.0


def db_query(sql, args=()):
    root = Path(os.getenv("RAILWAY_VOLUME_MOUNT_PATH") or "data")
    path = Path(os.getenv("OEC_CREATOR_DB") or str(root / "creators.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS creator_subscriptions (platform TEXT, account TEXT, PRIMARY KEY(platform, account))")
            db.execute("CREATE TABLE IF NOT EXISTS creator_seen (platform TEXT, account TEXT, event_id TEXT, PRIMARY KEY(platform, account, event_id))")
            return db.execute(sql, args).fetchall()
    finally:
        db.close()


def normalize_account(platform, account):
    value = account.strip()
    if "://" in value:
        parsed = urlsplit(value)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
            raise ValueError("Use a public channel URL.")
        path = parsed.path.strip("/").split("/")
        if platform == "twitch" and parsed.hostname in ("twitch.tv", "www.twitch.tv") and len(path) == 1:
            value = path[0]
        elif platform == "youtube" and parsed.hostname in ("youtube.com", "www.youtube.com", "m.youtube.com") and len(path) == 2 and path[0] == "channel":
            value = path[1]
        else:
            raise ValueError("Use a Twitch channel URL or YouTube /channel/UC… URL.")
    if platform == "twitch":
        value = value.lower().removeprefix("@")
        if TWITCH_LOGIN.fullmatch(value):
            return value
        raise ValueError("Enter the Twitch username, not a display name.")
    if platform == "youtube":
        if YOUTUBE_ID.fullmatch(value):
            return value
        raise ValueError("Enter the YouTube channel ID beginning with UC, or its /channel/ URL (not an @handle).")
    raise ValueError("Choose Twitch or YouTube.")


def read_bytes(request):
    with urlopen(request, timeout=15) as response:
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("Creator feed exceeded size limit")
    return raw


def fetch_youtube(account):
    url = "https://www.youtube.com/xml/feeds/videos.xml?" + urlencode({"channel_id": account})
    root = ET.fromstring(read_bytes(Request(url, headers={"User-Agent": "Orbital-Command/1.0"})))
    if root.tag != ATOM + "feed":
        raise ValueError("Unexpected YouTube response")
    if root.findtext(YT + "channelId") not in (None, account):
        raise ValueError("Unexpected YouTube channel")
    entries = []
    for entry in root.findall(ATOM + "entry"):
        video = entry.findtext(YT + "videoId", "")
        if entry.findtext(YT + "channelId") != account or not VIDEO_ID.fullmatch(video):
            continue
        title = entry.findtext(ATOM + "title", "New YouTube video")
        author = entry.findtext(ATOM + "author/" + ATOM + "name", account)
        published = entry.findtext(ATOM + "published", "")
        entries.append((video, title, author, published))
    return sorted(entries, key=lambda item: item[3])


def twitch_credentials():
    client = os.getenv("TWITCH_CLIENT_ID", "").strip()
    secret = os.getenv("TWITCH_CLIENT_SECRET", "").strip()
    if not client or not secret:
        raise ValueError("Twitch credentials are not configured")
    return client, secret


def twitch_token(force=False):
    global _token, _token_expiry
    client, secret = twitch_credentials()
    if not force and _token and time.monotonic() < _token_expiry:
        return client, _token
    body = urlencode({"client_id": client, "client_secret": secret, "grant_type": "client_credentials"}).encode()
    response = json.loads(read_bytes(Request("https://id.twitch.tv/oauth2/token", data=body, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")))
    _token = response["access_token"]
    _token_expiry = time.monotonic() + max(0, int(response["expires_in"]) - 120)
    return client, _token


def twitch_api(endpoint, params):
    url = "https://api.twitch.tv/helix/" + endpoint + "?" + urlencode(params)
    for attempt in range(2):
        client, token = twitch_token(force=bool(attempt))
        try:
            response = json.loads(read_bytes(Request(url, headers={"Client-Id": client, "Authorization": f"Bearer {token}", "Accept": "application/json"})))
            data = response.get("data")
            if not isinstance(data, list):
                raise ValueError("Unexpected Twitch response")
            return data
        except HTTPError as error:
            if error.code != 401 or attempt:
                raise
    raise RuntimeError("Twitch authorization failed")


def verify_twitch(account):
    users = twitch_api("users", [("login", account)])
    return any(str(user.get("login", "")).lower() == account for user in users)


def fetch_twitch_streams(accounts):
    if not accounts:
        return []
    streams = twitch_api("streams", [("first", "100")] + [("user_login", account) for account in accounts])
    allowed = set(accounts)
    return [item for item in streams if str(item.get("user_login", "")).lower() in allowed and item.get("id") and item.get("type") == "live"]


def seen(platform, account, event_id):
    return bool(db_query("SELECT 1 FROM creator_seen WHERE platform=? AND account=? AND event_id=?", (platform, account, event_id)))


def mark_seen(platform, account, event_id):
    db_query("INSERT OR IGNORE INTO creator_seen VALUES (?, ?, ?)", (platform, account, event_id))


def safe_text(value, limit):
    return discord.utils.escape_markdown(str(value or ""))[:limit]


def register_creator_alerts(bot, channel_named, guild_id):
    mutex = asyncio.Lock()
    platform_choices = [app_commands.Choice(name="Twitch", value="twitch"), app_commands.Choice(name="YouTube", value="youtube")]

    def is_admin(interaction):
        return interaction.guild_id == guild_id and interaction.permissions.administrator

    async def post_twitch(guild, channel, item):
        login = str(item["user_login"]).lower()
        event_id = str(item["id"])
        if seen("twitch", login, event_id):
            return False
        url = f"https://www.twitch.tv/{login}"
        embed = discord.Embed(
            title="🔴 LIVE TRANSMISSION • TWITCH",
            description=f"**{safe_text(item.get('user_name') or login, 100)} is live!**\n{safe_text(item.get('title'), 500)}",
            url=url, color=0x00AAFF,
        )
        if item.get("game_name"):
            embed.add_field(name="🎮 Playing", value=safe_text(item["game_name"], 100))
        embed.add_field(name="📡 Watch live", value=f"[Open Twitch]({url})", inline=False)
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.set_footer(text="ORBITAL ESPORTS • Broadcast Station")
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        mark_seen("twitch", login, event_id)
        return True

    async def post_youtube(guild, channel, account, item):
        video, title, author, _ = item
        if seen("youtube", account, video):
            return False
        url = f"https://www.youtube.com/watch?v={video}"
        embed = discord.Embed(
            title="📺 NEW TRANSMISSION • YOUTUBE",
            description=f"**{safe_text(author, 100)}**\n{safe_text(title, 500)}",
            url=url, color=0x00AAFF,
        )
        embed.set_image(url=f"https://i.ytimg.com/vi/{video}/hqdefault.jpg")
        embed.add_field(name="📡 Watch video", value=f"[Open YouTube]({url})", inline=False)
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.set_footer(text="ORBITAL ESPORTS • Broadcast Station")
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        mark_seen("youtube", account, video)
        return True

    async def scan(guild):
        async with mutex:
            subscriptions = db_query("SELECT platform, account FROM creator_subscriptions ORDER BY platform, account")
            twitch = [account for platform, account in subscriptions if platform == "twitch"]
            youtube = [account for platform, account in subscriptions if platform == "youtube"]
            counts = {"twitch": 0, "youtube": 0}
            issues = []
            live_channel = channel_named(guild, "going-live")
            content_channel = channel_named(guild, "content-drops")
            if twitch:
                if live_channel is None:
                    issues.append("Twitch destination going-live not found.")
                elif not (os.getenv("TWITCH_CLIENT_ID") and os.getenv("TWITCH_CLIENT_SECRET")):
                    issues.append("Twitch credentials missing in Railway.")
                else:
                    try:
                        streams = await asyncio.to_thread(fetch_twitch_streams, twitch)
                        for item in streams:
                            counts["twitch"] += int(await post_twitch(guild, live_channel, item))
                    except Exception as error:
                        # Never include authentication response contents or tokens in logs.
                        log.warning("Twitch creator scan failed: %s", type(error).__name__)
                        issues.append("Twitch check failed; will retry.")
            if youtube and content_channel is None:
                issues.append("YouTube destination content-drops not found.")
            elif youtube:
                for account in youtube:
                    try:
                        items = await asyncio.to_thread(fetch_youtube, account)
                        pending = [item for item in items if not seen("youtube", account, item[0])]
                        for item in pending[:5]:
                            counts["youtube"] += int(await post_youtube(guild, content_channel, account, item))
                    except Exception as error:
                        log.warning("YouTube creator scan failed for %s: %s", account, type(error).__name__)
                        issues.append(f"YouTube {account}: check failed; will retry.")
            return f"Tracked {len(twitch)} Twitch and {len(youtube)} YouTube channels. Posted {counts['twitch']} live and {counts['youtube']} video alerts." + ("\n" + "\n".join(issues) if issues else "")

    @tasks.loop(minutes=5)
    async def creator_loop():
        guild = bot.get_guild(guild_id)
        if guild is None or guild.unavailable or not bot.is_ready():
            return
        try:
            await scan(guild)
        except Exception as error:
            log.warning("Creator alert cycle failed: %s", type(error).__name__)

    @bot.listen("on_ready")
    async def start_creator_loop():
        if not creator_loop.is_running():
            creator_loop.start()

    @bot.tree.command(name="creator_add", description="Track a Twitch streamer or YouTube channel")
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(platform=platform_choices)
    @app_commands.describe(account="Twitch username/URL or YouTube UC channel ID/URL")
    async def creator_add(interaction: discord.Interaction, platform: str, account: str):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        try:
            account = normalize_account(platform, account)
        except ValueError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        async with mutex:
            if db_query("SELECT 1 FROM creator_subscriptions WHERE platform=? AND account=?", (platform, account)):
                return await interaction.followup.send("This creator is already tracked.", ephemeral=True)
            if len(db_query("SELECT account FROM creator_subscriptions")) >= MAX_CREATORS:
                return await interaction.followup.send(f"The creator limit is {MAX_CREATORS}. Remove an entry first.", ephemeral=True)
            target = channel_named(interaction.guild, "going-live" if platform == "twitch" else "content-drops")
            if target is None:
                return await interaction.followup.send("The Broadcast Station alert channel is missing. Run /setup first.", ephemeral=True)
            if platform == "twitch" and not (os.getenv("TWITCH_CLIENT_ID") and os.getenv("TWITCH_CLIENT_SECRET")):
                return await interaction.followup.send("Set TWITCH_CLIENT_ID and TWITCH_CLIENT_SECRET in Railway, then retry.", ephemeral=True)
            try:
                if platform == "twitch":
                    if not await asyncio.to_thread(verify_twitch, account):
                        return await interaction.followup.send("Twitch channel not found. Check the username.", ephemeral=True)
                else:
                    entries = await asyncio.to_thread(fetch_youtube, account)
                    # Existing videos are not announcements; only subsequent uploads alert.
                    for video, _, _, _ in entries:
                        mark_seen("youtube", account, video)
            except Exception as error:
                log.warning("Creator verification failed: %s", type(error).__name__)
                return await interaction.followup.send("Could not verify the public channel or credentials. Check the input and retry.", ephemeral=True)
            db_query("INSERT INTO creator_subscriptions VALUES (?, ?)", (platform, account))
        await interaction.followup.send(f"Tracking {platform}: {account}. Alerts will appear in {target.mention}.", ephemeral=True)

    @bot.tree.command(name="creator_remove", description="Stop tracking a Twitch or YouTube creator")
    @app_commands.default_permissions(administrator=True)
    @app_commands.choices(platform=platform_choices)
    async def creator_remove(interaction: discord.Interaction, platform: str, account: str):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        try:
            account = normalize_account(platform, account)
        except ValueError as error:
            return await interaction.response.send_message(str(error), ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        async with mutex:
            if not db_query("SELECT 1 FROM creator_subscriptions WHERE platform=? AND account=?", (platform, account)):
                return await interaction.followup.send("That creator is not tracked.", ephemeral=True)
            db_query("DELETE FROM creator_subscriptions WHERE platform=? AND account=?", (platform, account))
        await interaction.followup.send(f"Stopped tracking {platform}: {account}. Existing alerts remain.", ephemeral=True)

    @bot.tree.command(name="creator_list", description="List tracked OEC creators")
    @app_commands.default_permissions(administrator=True)
    async def creator_list(interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        rows = db_query("SELECT platform, account FROM creator_subscriptions ORDER BY platform, account")
        await interaction.response.send_message("\n".join(f"{platform}: {account}" for platform, account in rows) or "No creators tracked yet.", ephemeral=True)

    @bot.tree.command(name="check_creators", description="Check Twitch and YouTube creator feeds now")
    @app_commands.default_permissions(administrator=True)
    async def check_creators(interaction: discord.Interaction):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        await interaction.followup.send(await scan(interaction.guild), ephemeral=True)

    @bot.tree.command(name="post_creator_help", description="Post the branded OEC creator alert guide in this or another text channel")
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(channel="Optional destination; defaults to the current text channel")
    async def post_creator_help(interaction: discord.Interaction, channel: discord.TextChannel = None):
        if not is_admin(interaction):
            return await interaction.response.send_message("Only OEC administrators can run this.", ephemeral=True)
        target = channel or interaction.channel
        if not isinstance(target, discord.TextChannel):
            return await interaction.response.send_message("Choose a text channel.", ephemeral=True)
        guild = interaction.guild
        if target.guild.id != guild.id:
            return await interaction.response.send_message("Choose a channel in OEC.", ephemeral=True)
        live = channel_named(guild, "going-live")
        videos = channel_named(guild, "content-drops")
        chat = channel_named(guild, "creator-chat")
        live_label = live.mention if live else "the going-live channel"
        videos_label = videos.mention if videos else "the content-drops channel"
        chat_label = chat.mention if chat else "the creator chat"
        embed = discord.Embed(
            title="📡 BROADCAST STATION • CREATOR GUIDE",
            description="**Share your content with the Orbit.**\nWant Orbital Command to automatically announce your content? Here's how to get connected.",
            color=0x00AAFF,
        )
        embed.add_field(name="🟣 Twitch", value=f"Share your public Twitch channel link or username. When you go live, a notification will appear in {live_label}.", inline=False)
        embed.add_field(name="🔴 YouTube", value=f"Share your channel ID (starts with UC) or your channel ID URL. New video announcements appear in {videos_label}.\n[Find your YouTube channel ID](https://support.google.com/youtube/answer/3250431)", inline=False)
        embed.add_field(name="🚀 Get connected", value=f"Post your platform and public channel link in {chat_label}, then ask OEC staff to add you to the alert system.", inline=False)
        embed.add_field(name="🛡️ How it works", value="Alerts check every five minutes. Already-announced streams and videos are remembered to avoid duplicate alerts. Never share passwords, tokens or API keys.", inline=False)
        if guild.icon:
            embed.set_thumbnail(url=guild.icon.url)
        embed.set_footer(text="ORBITAL ESPORTS • Broadcast Station")
        await interaction.response.defer(ephemeral=True)
        await target.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
        await interaction.followup.send(f"Creator guide posted in {target.mention}.", ephemeral=True)

