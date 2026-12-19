"""Orbital Command's managed Discord layout."""

ACCENT_COLOR = 0x6C4CFF

# Highest to lowest. Partner and Veteran are intentionally not managed roles.
ROLES = (
    ("OEC Owner", 0xF1C40F, True),
    ("OEC Executive", 0xE67E22, True),
    ("OEC Management", 0xE74C3C, True),
    ("OEC Staff", 0x9B59B6, True),
    ("Team Captain", 0x3498DB, False),
    ("OEC Player", 0x2ECC71, False),
    ("Content Creator", 0xE91E63, False),
    ("Community Member", 0x95A5A6, False),
)

DEFAULT_ROLE = "Community Member"
STAFF_ROLES = frozenset({"OEC Owner", "OEC Executive", "OEC Management", "OEC Staff"})

# Category name, followed by text/voice channels. Existing items are reused.
LAYOUT = (
    ("START HERE", (("welcome", "text"), ("rules", "text"), ("announcements", "text"), ("roles", "text"))),
    ("OEC COMMUNITY", (("general", "text"), ("clips-and-media", "text"), ("looking-for-group", "text"), ("General Voice", "voice"))),
    ("OEC COMPETITIVE", (("team-updates", "text"), ("scrim-scheduling", "text"), ("match-results", "text"), ("Team Lobby", "voice"))),
    ("OEC CONTENT", (("content-drops", "text"), ("going-live", "text"), ("creator-chat", "text"), ("Creator Lounge", "voice"))),
    ("OEC STAFF", (("staff-chat", "text"), ("mod-logs", "text"), ("join-leave-logs", "text"), ("Staff Room", "voice"))),
)

