# Orbital Command

Orbital Command is OEC's Discord operations bot: server setup and member onboarding, community roles and voice rooms, private R6 and CS2 team operations, support tickets, staff tools, security, monitoring and recoverable server layout backups. This is the OEC-specific configuration, not a drop-in bot for an unrelated server.

## Owner and administrator handoff

Use these commands only in the intended OEC server, with the appropriate permission. Preview changes and review existing channel access before applying them.

| Task | Command or panel |
| --- | --- |
| Read-only health and access checks | `/server_status`, `/permissions_audit`, `/final_permissions_audit`, `/security_audit` |
| Layout and managed roles | `/setup`; `/archive_legacy apply:false` before an approved archive; `/setup_division_layout apply:false` before approving a division layout change |
| Member onboarding and game roles | `/post_welcome`, `/post_rules`, `/post_game_roles`; review existing roles with `/audit_game_roles` |
| Voice rooms and support | `/setup_lobbies`, `/setup_support` |
| Private staff operations and logs | `/setup_staff_dashboard`, `/setup_monitoring_logs`; `/security_status` |
| Backup | `/backup_now`, `/backup_list`, `/backup_download`; optionally `/backup_schedule` after mounting persistent storage |

The staff dashboard is read-only; use the individual authorized workflows to change records. Keep OEC owner/admin, staff and roster permissions separate; Discord administrators retain platform access to protected channels. Partner and Veteran are intentionally excluded from managed roles. Do not repeat migration, role or layout commands merely to refresh a panel.

## Staff, captain and player quickstart

- **Roster:** administrators manage team-specific positions with `/team_roster_add`, `/team_roster_set` and `/team_roster_remove`. Roster members can view `/team_roster` for their own team; eligible captains and administrators manage scheduling and results.
- **Schedule:** eligible captains and administrators run `/scrim_schedule` for a scrim or official match (Central time as `YYYY-MM-DD HH:MM`, or ISO timestamps with a UTC offset). Members use the event's attendance buttons or `/scrim_rsvp`; `/scrim_list` and `/scrim_details` show events and attendance. Use `/scrim_cancel` for an authorized cancellation.
- **Results:** R6 match statistics are tracked externally; the built-in `/match_result` rejects R6, and diagnostic R6 stat controls are retired. R6 scheduling still works. CS2 has authorized match recording with `/match_result`, `/match_history`, and the CS2 performance dashboard (`/setup_performance_dashboard` for administrators). `/setup_manual_scoreboards` installs the free CS2 scoreboard submission panel; use the real reporting controls and verify recorded scores before relying on them.
- **Support and recruitment:** members use the relevant support/application panels. Authorized staff can claim or close the private ticket and use `/ticket_queue` and `/ticket_info`. Handle transcripts and team applications privately; never share them in public channels.
- **Moderation:** eligible staff can use `/warn`, `/timeout`, `/purge`, `/mod_history`, and other authorized controls. `/security_status` shows current mode and counts; monitor mode reports rather than automatically timing members out. Do not change enforcement without approval.

## Backups and recovery

An OEC backup contains channel/category metadata, roles, permission overwrites, and consistent copies of the configured bot SQLite databases that exist. ZIP and database integrity are checked. If Discord's unsupported channel response forced cached inventory, the snapshot identifies that limitation. Backups **do not** capture general message history, threads, attachments/media, member-role assignments, integrations or secrets; they are not a server clone.

- Use a persistent Railway volume and keep a private off-host copy. `/backup_download` returns the verified archive privately when it fits Discord's upload limit; otherwise retrieve it from the protected volume.
- `/restore_server filename:latest apply:false` previews recovery. It only recreates missing managed permanent channels/categories whose parent and permission targets can be resolved. It does not restore deleted content, roles, existing permissions, or automatically reinstate database records. Unknown/incomplete channel inventory or missing permissions can stop recovery. Review the preview, then apply only with the owner's authorization.
- After a partial failure, rerun the preview before retrying. After successful missing-channel recovery, repost the appropriate panels and independently verify permissions. Keep original archived channels and their content.

## Deploy on Railway

1. Create a dedicated Discord application and bot in the Discord Developer Portal. Enable **Server Members Intent** and **Message Content Intent**.
2. Invite the bot with `bot` and `applications.commands`. Grant only permissions needed for the approved workflows, including Manage Roles, Manage Channels, Manage Messages, Moderate Members, Kick Members, View Audit Log, Send Messages, Embed Links and needed channel-specific View Channel/Read Message History/Attach Files. Put the bot role above roles it manages; do not assume broad Administrator access is necessary.
3. Deploy this repository on Railway with a single running instance, persistent volume for bot data, `DISCORD_TOKEN` and `DISCORD_GUILD_ID` set privately. Start command: `python bot.py`.
4. Begin with the read-only checks and a reviewed backup. Install or repair only the approved panels and layout. Never commit or share Discord tokens, private backup archives or screenshots with member details.

## Acceptance checklist before client handoff

- Check the current deployed revision, startup logs, `/server_status`, and audit results.
- With approved test accounts, confirm a regular member cannot open staff or team-private channels; verify roster access is team-specific and administrators can perform authorized tasks.
- Verify one controlled scrim and attendance update, a CS2 scoreboard/result entry and correction, and a private support ticket workflow. Do not use real client records for tests.
- Verify moderation monitor/log access without triggering real enforcement; verify permitted temporary voice and member onboarding.
- Create and privately verify a new backup. Review coverage limitations and test the missing-only restore preview (no apply). Confirm data and persistent controls survive a controlled restart.
- Document any failure, current configuration, escalation contact and known limits before accepting delivery. This checklist is a plan, not evidence that live tests were run.

Local config regression check: `python -m pytest tests/test_config.py` after installing dependencies and pytest. No Discord connection is required for those configuration checks; they do not replace live acceptance.
