# Orbital Command

Orbital Command is OEC's Discord operations bot. Phase 1 provides repeatable server setup, managed roles and channels, automatic member onboarding, join/leave logs, moderation commands, and a permissions audit.

## Commands

- `/setup` — creates or repairs the OEC layout without deleting existing items
- `/server_status` — shows bot latency and setup status
- `/permissions_audit` — reports missing managed roles and unexpected administrator roles
- `/warn` — records a warning in `#mod-logs`
- `/timeout` — temporarily times out a member
- `/purge` — removes up to 100 recent messages

## Deploy on Railway

1. Create a Discord application and bot in the Discord Developer Portal.
2. Enable **Server Members Intent** and **Message Content Intent**.
3. Invite the bot with the `bot` and `applications.commands` scopes. Give it Manage Roles, Manage Channels, Manage Messages, Moderate Members, Kick Members, View Audit Log, Send Messages, and Embed Links.
4. Deploy this repository on Railway.
5. Add `DISCORD_TOKEN` and `DISCORD_GUILD_ID` as Railway variables.
6. Put the Orbital Command bot role above every role it needs to manage.
7. Run `/setup` once in the OEC server.

Never commit the Discord token. Partner and Veteran are intentionally excluded from the managed role list.

