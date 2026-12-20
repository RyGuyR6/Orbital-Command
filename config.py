"""Orbital Command's managed Discord layout."""

ACCENT_COLOR = 0x6C4CFF

# Highest to lowest. Partner and Veteran are intentionally not managed roles.
ROLES = (
    ("OEC Owner", 0xF1C40F, True),
    ("OEC Executive", 0xE67E22, True),
    ("OEC Management", 0xE74C3C, True),
    ("OEC Staff", 0x9B59B6, True),
    ("Team Captain", 0x3498DB, False),
    ("R6 Team", 0x2ECC71, False),
    ("Content Creator", 0xE91E63, False),
    ("Community Member", 0x95A5A6, False),
)

DEFAULT_ROLE = "Community Member"
STAFF_ROLES = frozenset({"OEC Owner", "OEC Executive", "OEC Management", "OEC Staff"})

# Category name, followed by text/voice channels. Existing items are reused.
LAYOUT = (
    ("START HERE", (("welcome", "text"), ("rules", "text"), ("announcements", "text"), ("roles", "text"))),
    ("OEC COMMUNITY", (("general", "text"), ("clips-and-media", "text"), ("looking-for-group", "text"), ("General Voice", "voice"))),
    ("OEC CONTENT", (("content-drops", "text"), ("going-live", "text"), ("creator-chat", "text"), ("Creator Lounge", "voice"))),
    ("OEC STAFF", (("staff-chat", "text"), ("mod-logs", "text"), ("join-leave-logs", "text"), ("Staff Room", "voice"))),
)


# Explicitly approved self-service access scope for the Project Zomboid community.
ZOMBOID_CATEGORY = "PROJECT ZOMBOID"
ZOMBOID_THEME = "🧟・PROJECT ZOMBOID"
ZOMBOID_CHANNELS = (
    ("pz-server-info", "text"),
    ("pz-chat", "text"),
    ("pz-looking-for-group", "text"),
    ("pz-screenshots", "text"),
    ("Survivor Comms", "voice"),
    ("Safehouse", "voice"),
)
ZOMBOID_ACCESS_FLAGS = (
    "view_channel", "send_messages", "read_message_history", "add_reactions",
    "embed_links", "attach_files", "connect", "speak", "stream", "use_voice_activation",
)
