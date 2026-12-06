"""🏗️ Server blueprints for Spidey AI.

A *blueprint* describes a whole server: roles, categories, channels, who can see / write in each one,
and a few dashboard settings to switch on afterwards. This file turns that description into
  1. a normalised plan            -> normalize()
  2. a preview (with a permission matrix that is *simulated*, not guessed)  -> preview()
  3. real Discord objects          -> run_build()   (and undo_build())

Roles use presets (admin, mod, helper, member, bot, muted, cosmetic) and channels use access presets
(public, readonly, lobby, verify, staff, mods, admin, roles). The engine expands those into the exact
Discord permission overwrites, so the AI never has to hand-write a permission and can't get one wrong.

No Discord connection is needed for normalize()/preview(), only run_build() talks to Discord.
"""
from __future__ import annotations

import asyncio
import re

import discord


class BlueprintError(ValueError):
    """The blueprint is not valid. The message is written for the AI (and the admin) to read."""


class BuildError(RuntimeError):
    """The build cannot start or had to stop. The message is written for the admin."""


# ======================================================================== permission names
_FRIENDLY = {
    "admin": "administrator", "manage_server": "manage_guild", "timeout": "moderate_members",
    "kick": "kick_members", "ban": "ban_members", "mute": "mute_members", "deafen": "deafen_members",
    "move": "move_members", "send": "send_messages", "view": "view_channel", "react": "add_reactions",
    "attach": "attach_files", "embed": "embed_links", "history": "read_message_history",
    "nicknames": "manage_nicknames", "audit_log": "view_audit_log", "webhooks": "manage_webhooks",
    "everyone": "mention_everyone", "threads": "manage_threads", "invite": "create_instant_invite",
    "emojis": "manage_expressions", "stickers": "manage_expressions", "speak": "speak", "connect": "connect",
}
# discord.py renamed a few flags over time; use whichever name this install knows
_ALIAS = {
    "view_channel": ("view_channel", "read_messages"),
    "use_external_emojis": ("use_external_emojis", "external_emojis"),
    "use_external_stickers": ("use_external_stickers", "external_stickers"),
    "manage_expressions": ("manage_expressions", "manage_emojis_and_stickers", "manage_emojis"),
}
_LABELS = {
    "administrator": "Administrator", "manage_guild": "Manage server", "moderate_members": "Timeout members",
    "kick_members": "Kick", "ban_members": "Ban", "manage_messages": "Manage messages",
    "manage_roles": "Manage roles", "manage_channels": "Manage channels", "view_audit_log": "View audit log",
    "mention_everyone": "Mention everyone", "manage_nicknames": "Manage nicknames",
    "mute_members": "Mute in voice", "deafen_members": "Deafen in voice", "move_members": "Move in voice",
    "manage_threads": "Manage threads", "manage_webhooks": "Manage webhooks", "view_channel": "View channels",
    "send_messages": "Send messages", "create_instant_invite": "Create invites",
}
# giving these away is a big deal: the AI asks the admin first
DANGEROUS = {
    "administrator", "manage_guild", "manage_roles", "manage_channels", "manage_webhooks", "ban_members",
    "kick_members", "mention_everyone", "moderate_members", "manage_messages", "manage_threads",
    "manage_expressions", "manage_nicknames",
}


def valid_flags() -> dict:
    return getattr(discord.Permissions, "VALID_FLAGS", {}) or {}


def flag(name):
    """'Kick', 'kick members', 'KICK_MEMBERS' -> 'kick_members' (or None if Discord has no such permission)."""
    n = re.sub(r"[\s\-]+", "_", str(name).strip().lower())
    n = _FRIENDLY.get(n, n)
    vf = valid_flags()
    for key, cands in _ALIAS.items():
        if n == key or n in cands:
            for c in cands:
                if c in vf:
                    return c
    return n if n in vf else None


def flags(names) -> list:
    out = []
    for n in names or []:
        f = flag(n)
        if f and f not in out:
            out.append(f)
    return out


def bad_flags(names) -> list:
    return [str(n) for n in (names or []) if flag(n) is None]


def label(f: str) -> str:
    return _LABELS.get(f, f.replace("_", " ").capitalize())


def is_dangerous(f: str) -> bool:
    return f in DANGEROUS


# ======================================================================== presets
MEMBER_PERMS = [
    "view_channel", "send_messages", "send_messages_in_threads", "read_message_history", "add_reactions",
    "embed_links", "attach_files", "use_external_emojis", "use_external_stickers", "connect", "speak", "stream",
    "use_voice_activation", "change_nickname", "create_public_threads", "use_application_commands",
]
HELPER_PERMS = MEMBER_PERMS + ["manage_messages", "moderate_members"]
MOD_PERMS = HELPER_PERMS + ["kick_members", "ban_members", "manage_nicknames", "mute_members", "deafen_members",
                            "move_members", "manage_threads", "view_audit_log"]

PRESETS = {
    "admin":    dict(tier="admin",    perms=["administrator"]),
    "mod":      dict(tier="mod",      perms=MOD_PERMS),
    "helper":   dict(tier="helper",   perms=HELPER_PERMS),
    "member":   dict(tier="member",   perms=MEMBER_PERMS),
    "bot":      dict(tier="bot",      perms=MEMBER_PERMS),
    "muted":    dict(tier="muted",    perms=[]),
    "cosmetic": dict(tier="cosmetic", perms=[]),   # colour / badge roles: no permissions of their own
}
ACCESS = ("public", "readonly", "lobby", "verify", "staff", "mods", "admin", "roles")
EVERYONE = "@everyone"

# what a muted member loses / what a read-only channel takes away (text + voice together, so a category and
# the channels inside it carry identical overwrites and Discord shows them as "synced")
QUIET = {"send_messages", "send_messages_in_threads", "create_public_threads", "create_private_threads", "speak"}
MUTED_DENY = QUIET | {"add_reactions", "stream"}
VIEW = {"view_channel"}

DEFAULT_EVERYONE = set(MEMBER_PERMS) - {"manage_messages"}


# ======================================================================== small helpers
def norm(s) -> str:
    """'💬┃General Chat' -> 'generalchat' (used to match names the way a person would)."""
    return "".join(c for c in str(s).lower() if c.isalnum())


COLOR_NAMES = {
    "red": 0xE74C3C, "blue": 0x3498DB, "green": 0x2ECC71, "gold": 0xF1C40F, "yellow": 0xF1C40F, "orange": 0xE67E22,
    "purple": 0x9B59B6, "pink": 0xFD79A8, "teal": 0x1ABC9C, "grey": 0x95A5A6, "gray": 0x95A5A6, "white": 0xECF0F1,
    "black": 0x2C2F33, "cyan": 0x00CEC9, "brown": 0x8D6E63, "navy": 0x2C3E50,
}


def parse_color(v, default: int = 0) -> int:
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return default
    if isinstance(v, int):
        return max(0, min(0xFFFFFF, v))
    s = str(v).strip().lower()
    if s in COLOR_NAMES:
        return COLOR_NAMES[s]
    s = s.lstrip("#")
    if len(s) == 3 and re.fullmatch(r"[0-9a-f]{3}", s):
        s = "".join(c * 2 for c in s)
    if re.fullmatch(r"[0-9a-f]{6}", s):
        return int(s, 16)
    return default


def hexcolor(n: int) -> str:
    return "#%06x" % n


def as_bool(v, default=False) -> bool:
    if isinstance(v, bool):
        return v
    if v is None or v == "":
        return default
    if isinstance(v, (int, float)):
        return bool(v)
    return str(v).strip().lower() in ("1", "true", "yes", "y", "on")


def as_int(v, default=0, lo=0, hi=10 ** 9) -> int:
    try:
        return max(lo, min(hi, int(float(v))))
    except (TypeError, ValueError):
        return default


def clean_name(s, n=100) -> str:
    return re.sub(r"\s+", " ", str(s or "")).strip()[:n]


_KEEP = re.compile(r"[^\w\-┃・│｜·•\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200d]")


def slug_text(name) -> str:
    """Text channel names: lower-case, spaces -> '-', no odd characters (emoji and ┃ are fine)."""
    s = re.sub(r"\s+", "-", str(name or "").strip().lower())
    s = _KEEP.sub("", s)
    s = re.sub(r"-{2,}", "-", s).strip("-")
    return s[:100] or "channel"


def style_name(kind: str, icon: str, name: str, style: str) -> str:
    """Apply the look the admin picked (emoji or plain) to a template name."""
    icon = (icon or "").strip()
    if kind == "category":
        name = name.upper()
        return f"{icon} {name}" if icon and style == "emoji" else name
    if kind == "text":
        return f"{icon}┃{name}" if icon and style == "emoji" else name
    return f"{icon} {name}" if icon and style == "emoji" else name


# ======================================================================== templates
WELCOME_POST = (
    "We're so happy you're here! 🎉\n\n"
    "**Getting started**\n"
    "• Read the rules in {#rules}\n"
    "• Say hi in {#general}\n"
    "• Grab a seat in a voice channel whenever you like\n\n"
    "Have fun, be kind, and welcome to **{server}**. 🕷️"
)
RULES_POST = (
    "**1. Be respectful.** Treat everyone kindly. No harassment, hate speech or personal attacks.\n"
    "**2. Keep it clean.** No NSFW, gore or illegal content.\n"
    "**3. No spam or self-promo.** That includes unwanted DMs and invite links.\n"
    "**4. Use the right channels.** Keep topics where they belong.\n"
    "**5. Follow Discord's Terms of Service** and Community Guidelines.\n"
    "**6. Listen to staff.** If a moderator asks you to stop, please stop."
)


def R(icon, name, preset, color, **kw):
    return dict(icon=icon, name=name, preset=preset, color=color, **kw)


def C(icon, name, access, *channels):
    return dict(icon=icon, name=name, access=access, channels=list(channels))


def T(icon, name, topic="", access=None, **kw):
    return dict(icon=icon, name=name, type="text", topic=topic, access=access, **kw)


def V(icon, name, limit=0, access=None):
    return dict(icon=icon, name=name, type="voice", limit=limit, access=access)


def _staff_roles(helper="Helper", helper_icon="🧰"):
    return [R("👑", "Owner", "admin", "#f1c40f", hoist=True), R("🛡️", "Admin", "admin", "#e74c3c", hoist=True),
            R("🔨", "Moderator", "mod", "#3498db", hoist=True), R(helper_icon, helper, "helper", "#2ecc71", hoist=True)]


def _base_roles(member="Member", icon="💎"):
    return [R(icon, member, "member", "#95a5a6"), R("🔇", "Muted", "muted", "#636e72"), R("🤖", "Bots", "bot", "#9b59b6")]


def _info(verify, extra=(), rules=RULES_POST, welcome=WELCOME_POST):
    chans = [T("👋", "welcome", "Start here: say hi and find your way around.", "lobby",
               post={"title": "Welcome to {server}!", "description": welcome}),
             T("📜", "rules", "Please read these before you chat.", "lobby",
               post={"title": "Server rules", "description": rules})]
    if verify:
        chans.append(T("✅", "verify", "Press the button to unlock the server.", "verify"))
    chans.append(T("📣", "announcements", "News and updates from the team.", "readonly"))
    chans += list(extra)
    return C("📌", "INFORMATION", "readonly", *chans)


def _staff(extra=()):
    return C("🛡️", "STAFF", "staff",
             T("💬", "staff-chat", "Private chat for the team."),
             T("🔐", "admin-chat", "Admins only.", "admin"),
             T("🧾", "mod-logs", "Moderation logs from Spidey.", "mods"),
             T("🤖", "staff-commands", "Run bot commands here."),
             *extra,
             V("🔊", "Staff Lounge", 0, "staff"))


def _settings(v, member="Member", extra=None, automod=True):
    s = {
        "welcome": {"welcome_enabled": True, "welcome_channel": "welcome", "welcome_title": "New Arrival!",
                    "welcome_message": "Welcome {user} to **{server}**! You're member **#{count}**. 🕷️"},
        "moderation": {"log_channel": "mod-logs"},
        "leveling": {"enabled": True, "announce": True},
        "joinroles": {"verify_role": member} if v else {"auto_roles_enabled": True, "auto_roles": [member]},
    }
    if automod:
        s["automod"] = {"m_spam": True, "m_duplicates": True, "m_invites": True, "m_mentions": True, "ignore_staff": True}
    for k, val in (extra or {}).items():
        s.setdefault(k, {}).update(val)
    return s


def t_chill(o):
    v = o["verification"]
    return dict(
        title="Chill hangout",
        roles=_staff_roles() + [R("🌟", "VIP", "cosmetic", "#e67e22")] + _base_roles(),
        categories=[
            _info(v),
            C("💬", "LOUNGE", "public",
              T("💬", "general", "Hang out and chat about anything."),
              T("🙋", "introductions", "Tell us a bit about yourself."),
              T("😂", "memes", "Memes only, keep it friendly."),
              T("📸", "media", "Pictures, clips and art."),
              T("🎵", "music", "Share what you're listening to."),
              T("🤖", "bot-commands", "Spam the bots here, not in chat.")),
            C("🎲", "FUN", "public",
              T("🎮", "gaming", "What are you playing?"),
              T("🎬", "movies-and-shows", "Recommendations (spoiler-tag the good stuff)."),
              T("🔢", "counting", "Count together. Don't break the chain!"),
              T("💭", "daily-question", "A fresh question to think about each day.")),
            C("🔊", "VOICE", "public", V("🛋️", "Lounge"), V("🌙", "Chill Zone"), V("👥", "Duo", 2),
              V("🎮", "Gaming", 5), V("🎵", "Music Room"), V("💤", "AFK")),
            _staff(),
        ],
        settings=_settings(v))


def t_gaming(o):
    v = o["verification"]
    return dict(
        title="Gaming community",
        roles=_staff_roles() + [R("🏆", "Champion", "cosmetic", "#f39c12"), R("🎯", "Streamer", "cosmetic", "#a29bfe")]
        + _base_roles("Gamer", "🎮"),
        categories=[
            _info(v, extra=[T("🏆", "tournaments", "Brackets, signups and results.", "readonly")]),
            C("💬", "COMMUNITY", "public",
              T("💬", "general", "Chat about anything."),
              T("🙋", "introductions", "Say hi and share what you play."),
              T("😂", "memes", "Gaming memes welcome."),
              T("🤖", "bot-commands", "Bot commands live here.")),
            C("🎮", "GAMES", "public",
              T("🕹️", "game-chat", "Talk about the games you love."),
              T("🔎", "looking-for-group", "Find teammates. Say the game and your rank."),
              T("🎬", "clips-and-highlights", "Your best plays."),
              T("📰", "game-news", "Patch notes, leaks and updates."),
              T("💡", "tips-and-guides", "Share what you've learned.")),
            C("🔊", "VOICE", "public", V("🎧", "Squad 1", 4), V("🎧", "Squad 2", 4), V("🎧", "Squad 3", 4),
              V("🔥", "Ranked", 5), V("🛋️", "Chill"), V("💤", "AFK")),
            _staff(),
        ],
        settings=_settings(v, "Gamer"))


def t_minecraft(o):
    v = o["verification"]
    ip = o.get("ip") or "Ask a staff member for the address"
    ver = o.get("version") or "Latest"
    join = ("**Server address:** `" + ip + "`\n**Version:** " + ver + "\n\n"
            "**How to join**\n1. Open Minecraft and choose *Multiplayer*\n2. Press *Add Server* and paste the address\n"
            "3. Join, then say hi in {#general}\n\nNeed access? Ask in {#whitelist-requests}.")
    return dict(
        title="Minecraft server",
        roles=_staff_roles() + [R("🧱", "Builder", "cosmetic", "#16a085"), R("💠", "Donator", "cosmetic", "#1abc9c"),
                                R("🏆", "Veteran", "cosmetic", "#f39c12")] + _base_roles("Player", "⛏️"),
        categories=[
            _info(v, extra=[T("🌍", "server-info", "Address, version and how to join.", "readonly",
                              post={"title": "How to join {server}", "description": join}),
                            T("📈", "server-status", "Maintenance and downtime notices.", "readonly")]),
            C("💬", "COMMUNITY", "public",
              T("💬", "general", "Chat about anything."),
              T("🙋", "introductions", "Tell us your in-game name and what you like to build."),
              T("😂", "memes", "Creeper-sized memes only."),
              T("💡", "suggestions", "Ideas for the server.")),
            C("⛏️", "MINECRAFT", "public",
              T("🌲", "survival-chat", "Talk about the survival world."),
              T("🏗️", "builds", "Show off what you've built."),
              T("⚙️", "redstone-and-farms", "Contraptions, farms and tech."),
              T("📸", "screenshots", "Your best views."),
              T("💰", "trading-market", "Buy, sell and swap."),
              T("🧩", "mods-and-seeds", "Mods, packs and seeds.")),
            C("🆘", "SUPPORT", "public",
              T("❓", "help", "Stuck? Ask here."),
              T("📝", "whitelist-requests", "Request access to the server."),
              T("🚨", "report-a-player", "Report griefing or rule-breaking."),
              T("🐛", "bug-reports", "Found a bug? Tell us.")),
            C("🔊", "VOICE", "public", V("🏠", "Lobby"), V("🌲", "Survival"), V("🏗️", "Creative"),
              V("⛏️", "Mining Party", 6), V("💤", "AFK")),
            _staff(extra=[T("🖥️", "console-logs", "Server console and chat relay."),
                          T("📋", "whitelist-review", "Review whitelist requests.")]),
        ],
        settings=_settings(v, "Player", {"utility": {"suggest_channel": "suggestions"}}))


def t_development(o):
    v = o["verification"]
    langs = [("🐍", "Python", "#3776ab"), ("🟨", "JavaScript", "#f7df1e"), ("🔷", "TypeScript", "#3178c6"),
             ("🦀", "Rust", "#dea584"), ("🐹", "Go", "#00add8"), ("☕", "Java", "#e76f00")]
    return dict(
        title="Development community",
        roles=_staff_roles("Mentor", "🧑‍🏫") + [R(i, n, "cosmetic", c) for i, n, c in langs] + _base_roles("Developer", "💻"),
        categories=[
            _info(v, extra=[T("🏷️", "get-roles", "Pick the languages you use.", "readonly")]),
            C("💬", "GENERAL", "public",
              T("💬", "general", "Talk shop, or anything else."),
              T("🙋", "introductions", "Who are you and what are you building?"),
              T("☕", "off-topic", "Everything that isn't code."),
              T("😂", "dev-memes", "It works on my machine.")),
            C("🆘", "HELP", "public",
              T("🙏", "get-help", "Ask a question. Share code, errors and what you tried."),
              T("🐍", "python-help", "Python questions."),
              T("🟨", "javascript-help", "JavaScript and TypeScript questions."),
              T("🔍", "code-review", "Ask for feedback on your code.")),
            C("🧪", "TOPICS", "public",
              T("🌐", "web-dev", "Frontend, backend and everything between."),
              T("🔌", "apis-and-backend", "Servers, databases and APIs."),
              T("☁️", "devops-and-cloud", "CI, containers and cloud."),
              T("🎮", "game-dev", "Engines, tools and jams."),
              T("🤖", "data-and-ai", "Data, ML and AI."),
              T("🔓", "open-source", "Find projects and contribute."),
              T("🛡️", "security", "Security news and good practice.")),
            C("🚀", "PROJECTS", "public",
              T("🏆", "project-showcase", "Show what you've built."),
              T("🤝", "collab-requests", "Looking for a teammate? Post here."),
              T("💼", "job-board", "Jobs and freelance gigs."),
              T("📚", "learning-resources", "Tutorials, books and courses."),
              T("🐙", "github-feed", "Commits and releases from linked repos.", "readonly")),
            C("🔊", "VOICE", "public", V("🧑‍💻", "Pair Programming 1", 2), V("🧑‍💻", "Pair Programming 2", 2),
              V("📖", "Study Hall"), V("☕", "Hangout"), V("💤", "AFK")),
            _staff(),
        ],
        settings=_settings(v, "Developer"),
        after=[{"tool": "reaction_roles", "args": {
            "channel": "get-roles", "mode": "buttons", "title": "Pick your languages",
            "description": "Press a button to add or remove a language role.",
            "items": [{"role": n, "emoji": i} for i, n, _ in langs]}}])


def t_study(o):
    v = o["verification"]
    return dict(
        title="Study group",
        roles=_staff_roles("Tutor", "📚") + [R("🎓", "Graduate", "cosmetic", "#f1c40f")] + _base_roles("Student", "✏️"),
        categories=[
            _info(v),
            C("💬", "STUDY HALL", "public",
              T("💬", "general", "Take a break and chat."),
              T("🙋", "introductions", "Tell us what you're studying."),
              T("🎯", "goals-and-progress", "Share your goals and celebrate wins."),
              T("💪", "motivation", "Need a push? Give one."),
              T("🤖", "bot-commands", "Bot commands live here.")),
            C("📚", "SUBJECTS", "public",
              T("🧮", "maths", "Algebra, calculus and everything with numbers."),
              T("🔬", "science", "Physics, chemistry and biology."),
              T("🌍", "humanities", "History, geography, literature and more."),
              T("🗣️", "languages", "Practice and ask about any language."),
              T("💻", "computer-science", "Programming and CS theory."),
              T("📝", "exam-prep", "Past papers, schedules and tips.")),
            C("🆘", "HELP", "public",
              T("🙏", "homework-help", "Ask for help. Show your working!"),
              T("📚", "resources", "Notes, guides and useful links.")),
            C("🔊", "STUDY ROOMS", "public", V("🤫", "Silent Study 1", 0, "readonly"), V("🤫", "Silent Study 2", 0, "readonly"),
              V("👥", "Group Study 1", 6), V("👥", "Group Study 2", 6), V("🍅", "Pomodoro"), V("☕", "Break Room")),
            _staff(),
        ],
        settings=_settings(v, "Student"))


def t_creator(o):
    v = o["verification"]
    return dict(
        title="Creator community",
        roles=_staff_roles() + [R("🎨", "Artist", "cosmetic", "#fd79a8"), R("🎵", "Musician", "cosmetic", "#a29bfe"),
                                R("🎥", "Streamer", "cosmetic", "#e17055"), R("✍️", "Writer", "cosmetic", "#74b9ff")]
        + _base_roles("Creator", "✨"),
        categories=[
            _info(v),
            C("💬", "COMMUNITY", "public",
              T("💬", "general", "Chat about anything."),
              T("🙋", "introductions", "Who are you and what do you make?"),
              T("☕", "off-topic", "Everything else."),
              T("🤖", "bot-commands", "Bot commands live here.")),
            C("🖼️", "SHOWCASE", "public",
              T("🎨", "art-showcase", "Share your art."),
              T("🎵", "music-showcase", "Share your tracks."),
              T("🎬", "video-showcase", "Videos, edits and animation."),
              T("✍️", "writing-showcase", "Stories, poems and scripts."),
              T("🚧", "work-in-progress", "Unfinished work and sneak peeks.")),
            C("🤝", "FEEDBACK & COLLABS", "public",
              T("🔍", "feedback", "Ask for honest, kind feedback."),
              T("🤝", "collabs", "Find people to make things with."),
              T("💼", "commissions", "Offer or request paid work."),
              T("📚", "resources", "Tools, tutorials and inspiration.")),
            C("📡", "LIVE", "public",
              T("📺", "stream-announcements", "Go-live pings and schedules.", "readonly"),
              T("💬", "stream-chat", "Chat while someone streams.")),
            C("🔊", "VOICE", "public", V("🛋️", "Lounge"), V("🎨", "Co-working Studio"), V("🎵", "Listening Room"),
              V("🎥", "Stream Hangout"), V("💤", "AFK")),
            _staff(),
        ],
        settings=_settings(v, "Creator"))


def t_support(o):
    v = o["verification"]
    return dict(
        title="Support & community hub",
        roles=[R("👑", "Owner", "admin", "#f1c40f", hoist=True), R("🛡️", "Admin", "admin", "#e74c3c", hoist=True),
               R("🎧", "Support Lead", "mod", "#3498db", hoist=True), R("💬", "Support Agent", "helper", "#2ecc71", hoist=True)]
        + _base_roles("Customer", "🙂"),
        categories=[
            _info(v, extra=[T("❔", "faq", "Quick answers to common questions.", "readonly")]),
            C("🆘", "SUPPORT", "public",
              T("🎫", "open-a-ticket", "Press the button to talk to our team privately.", "readonly"),
              T("🙋", "community-help", "Ask the community."),
              T("💡", "feature-requests", "Tell us what to build next."),
              T("🐛", "bug-reports", "Report problems.")),
            C("💬", "COMMUNITY", "public",
              T("💬", "general", "Chat with other members."),
              T("🌟", "showcase", "Show what you've made with us."),
              T("🤖", "bot-commands", "Bot commands live here.")),
            C("🔊", "VOICE", "public", V("📞", "Community Call"), V("🛋️", "Lounge")),
            C("🎫", "TICKETS", "staff"),
            C("🛡️", "STAFF", "staff",
              T("💬", "staff-chat", "Private chat for the team."),
              T("🔐", "admin-chat", "Admins only.", "admin"),
              T("🧾", "mod-logs", "Moderation logs from Spidey.", "mods"),
              T("📑", "ticket-logs", "Transcripts and ticket activity."),
              V("🔊", "Staff Lounge", 0, "staff")),
        ],
        settings=_settings(v, "Customer", {"tickets": {"category": "TICKETS", "support_roles": ["Support Lead", "Support Agent"],
                                                       "log_channel": "ticket-logs"}}),
        after=[{"tool": "ticket_panel", "args": {
            "channel": "open-a-ticket", "title": "Need help?",
            "description": "Press the button below and our team will open a private ticket with you.",
            "button": "Open a ticket"}}])


TEMPLATES = {
    "chill": (t_chill, "A relaxed social server: lounge, fun, voice rooms and a private staff area."),
    "gaming": (t_gaming, "Squads, LFG, clips and tournaments."),
    "minecraft": (t_minecraft, "Join info, survival, builds, redstone, support and a staff console."),
    "development": (t_development, "Help channels, topics, projects, language roles and pair-programming voice."),
    "study": (t_study, "Subjects, homework help, silent study rooms and a pomodoro room."),
    "creator": (t_creator, "Showcases, feedback, collabs and a live-streaming area."),
    "support": (t_support, "Ticket-based support hub with FAQ, feature requests and a community area."),
}
TEMPLATE_ALIASES = {
    "chill": "chill", "lounge": "chill", "hangout": "chill", "social": "chill", "friends": "chill", "community": "chill",
    "casual": "chill", "general": "chill", "gaming": "gaming", "game": "gaming", "games": "gaming", "esports": "gaming",
    "clan": "gaming", "minecraft": "minecraft", "mc": "minecraft", "survival": "minecraft", "smp": "minecraft",
    "development": "development", "dev": "development", "developer": "development", "coding": "development",
    "programming": "development", "tech": "development", "code": "development", "study": "study", "school": "study",
    "education": "study", "homework": "study", "class": "study", "creator": "creator", "art": "creator",
    "music": "creator", "content": "creator", "youtube": "creator", "stream": "creator", "support": "support",
    "business": "support", "product": "support", "helpdesk": "support", "company": "support",
}


def template_names() -> list:
    return list(TEMPLATES)


def get_template(name, opts=None) -> dict:
    key = TEMPLATE_ALIASES.get(norm(name))
    if not key:
        raise BlueprintError(f"Unknown template '{name}'. Choose one of: {', '.join(TEMPLATES)} (or send a full blueprint).")
    o = {"verification": False, "ip": "", "version": ""}
    o.update({k: v for k, v in (opts or {}).items() if v is not None})
    o["verification"] = as_bool(o["verification"])
    bp = TEMPLATES[key][0](o)
    bp["verification"] = o["verification"]
    bp["template"] = key
    return bp


def apply_tweaks(bp: dict, tweaks: dict) -> dict:
    """add_roles / add_categories / remove / rename on top of a template."""
    tweaks = tweaks or {}
    for r in tweaks.get("add_roles") or []:
        if isinstance(r, dict) and r.get("name"):
            bp["roles"].insert(max(0, len(bp["roles"]) - 3), r)      # before Member / Muted / Bots
    for c in tweaks.get("add_categories") or []:
        if isinstance(c, dict) and c.get("name"):
            at = next((i for i, x in enumerate(bp["categories"]) if norm(x["name"]) == "staff"), len(bp["categories"]))
            bp["categories"].insert(at, c)                           # before the staff area
    gone = {norm(x) for x in (tweaks.get("remove") or []) if norm(x)}
    if gone:
        bp["roles"] = [r for r in bp["roles"] if norm(r["name"]) not in gone]
        bp["categories"] = [c for c in bp["categories"] if norm(c["name"]) not in gone]
        for c in bp["categories"]:
            c["channels"] = [ch for ch in c["channels"] if norm(ch["name"]) not in gone]
    ren = tweaks.get("rename") or {}
    if isinstance(ren, dict) and ren:
        rn = {norm(k): v for k, v in ren.items() if norm(k)}
        for r in bp["roles"]:
            if norm(r["name"]) in rn:
                r["name"] = str(rn[norm(r["name"])])
        for c in bp["categories"]:
            if norm(c["name"]) in rn:
                c["name"] = str(rn[norm(c["name"])])
            for ch in c["channels"]:
                if norm(ch["name"]) in rn:
                    ch["name"] = str(rn[norm(ch["name"])])
    return bp


# ======================================================================== normalise
MAX_ROLES, MAX_CATEGORIES, MAX_PER_CATEGORY, MAX_NEW_CHANNELS = 40, 25, 50, 150
AFTER_TOOLS = {"set_settings", "ticket_panel", "reaction_roles", "autoreact", "post_message", "giveaway"}


def normalize(bp: dict, guild=None) -> tuple:
    """Check a blueprint and turn it into a plan. Returns (plan, warnings). Raises BlueprintError."""
    if not isinstance(bp, dict):
        raise BlueprintError("The blueprint must be a JSON object with roles and categories.")
    warnings = []
    verification = as_bool(bp.get("verification"))
    style = "plain" if str(bp.get("style", "")).lower() == "plain" else "emoji"

    # ---- roles
    roles, seen = [], set()
    for i, r in enumerate(bp.get("roles") or []):
        if not isinstance(r, dict) or not clean_name(r.get("name"), 90):
            raise BlueprintError(f"Role #{i + 1} needs a name.")
        preset = str(r.get("preset") or "cosmetic").lower()
        if preset not in PRESETS:
            raise BlueprintError(f"Role '{r['name']}': unknown preset '{preset}'. Use one of: {', '.join(PRESETS)}.")
        if "perms" in r and r["perms"] is not None:
            names = r["perms"] if isinstance(r["perms"], list) else str(r["perms"]).split(",")
            if bad_flags(names):
                raise BlueprintError(f"Role '{r['name']}': unknown permission(s) {bad_flags(names)}.")
            perms = flags(names)
        else:
            perms = flags(PRESETS[preset]["perms"])
        name = style_name("role", r.get("icon"), clean_name(r["name"], 90), style)
        if norm(name) in seen:
            warnings.append(f"Duplicate role '{name}' skipped.")
            continue
        seen.add(norm(name))
        roles.append(dict(ref=f"r{len(roles)}", name=name[:100], preset=preset, tier=PRESETS[preset]["tier"],
                          color=parse_color(r.get("color")), perm_flags=perms, hoist=as_bool(r.get("hoist")),
                          mentionable=as_bool(r.get("mentionable"))))
    if len(roles) > MAX_ROLES:
        raise BlueprintError(f"Too many roles ({len(roles)}). The limit per build is {MAX_ROLES}.")
    if verification and not any(r["tier"] == "member" for r in roles):
        roles.append(dict(ref=f"r{len(roles)}", name="Member", preset="member", tier="member", color=0x95A5A6,
                          perm_flags=flags(MEMBER_PERMS), hoist=False, mentionable=False))
        warnings.append("Verification needs a member role, so I added one called Member.")

    def role_ref(x):
        k = norm(x)
        hit = [r for r in roles if norm(r["name"]) == k] or [r for r in roles if k and k in norm(r["name"])]
        if not hit:
            raise BlueprintError(f"Access list names the role '{x}', which is not in the blueprint.")
        return hit[0]["ref"]

    # ---- categories + channels
    cats, total = [], 0
    for ci, c in enumerate(bp.get("categories") or []):
        if not isinstance(c, dict) or not clean_name(c.get("name")):
            raise BlueprintError(f"Category #{ci + 1} needs a name.")
        cname = style_name("category", c.get("icon"), clean_name(c["name"], 90), style)
        access = str(c.get("access") or "public").lower()
        if access not in ACCESS:
            raise BlueprintError(f"Category '{cname}': unknown access '{access}'. Use one of: {', '.join(ACCESS)}.")
        crefs = [role_ref(x) for x in (c.get("roles") or [])]
        if access == "roles" and not crefs:
            raise BlueprintError(f"Category '{cname}': access 'roles' needs a 'roles' list.")
        chans = []
        for ch in c.get("channels") or []:
            if not isinstance(ch, dict) or not clean_name(ch.get("name")):
                raise BlueprintError(f"A channel in '{cname}' has no name.")
            ctype = str(ch.get("type") or "text").lower()
            ctype = "voice" if ctype in ("voice", "vc", "stage") else "announcement" if ctype in ("announcement", "news") else "text"
            cacc = str(ch.get("access") or access).lower()
            if cacc not in ACCESS:
                raise BlueprintError(f"Channel '{ch['name']}': unknown access '{cacc}'.")
            if cacc == "verify" and not verification:
                warnings.append(f"Skipped #{ch['name']}: verification is off, so there is nothing to verify.")
                continue
            refs = [role_ref(x) for x in (ch.get("roles") or [])] or (crefs if cacc == access else [])
            if cacc == "roles" and not refs:
                raise BlueprintError(f"Channel '{ch['name']}': access 'roles' needs a 'roles' list.")
            raw = clean_name(ch["name"])
            if ctype == "voice":
                nm = style_name("voice", ch.get("icon"), raw, style)
            else:
                nm = style_name("text", ch.get("icon"), slug_text(raw), style)
                nm = slug_text(nm) if style == "emoji" and ch.get("icon") else nm
            post = ch.get("post") if isinstance(ch.get("post"), dict) else None
            chans.append(dict(
                name=nm[:100], type=ctype, access=cacc, role_refs=refs,
                topic=str(ch.get("topic") or "").strip()[:1000] if ctype != "voice" else "",
                slowmode=as_int(ch.get("slowmode"), 0, 0, 21600), limit=as_int(ch.get("limit"), 0, 0, 99),
                nsfw=as_bool(ch.get("nsfw")),
                post={"title": clean_name(post.get("title"), 250), "description": str(post.get("description") or "")[:3900]}
                if post and (post.get("title") or post.get("description")) else None))
        if len(chans) > MAX_PER_CATEGORY:
            raise BlueprintError(f"Category '{cname}' has {len(chans)} channels. Discord allows {MAX_PER_CATEGORY} per category.")
        total += len(chans)
        cats.append(dict(name=cname[:100], access=access, role_refs=crefs, channels=chans))
    if len(cats) > MAX_CATEGORIES:
        raise BlueprintError(f"Too many categories ({len(cats)}). The limit per build is {MAX_CATEGORIES}.")
    if total > MAX_NEW_CHANNELS:
        raise BlueprintError(f"Too many channels ({total}). The limit per build is {MAX_NEW_CHANNELS}.")
    if not roles and not cats:
        raise BlueprintError("The blueprint is empty: add roles and categories, or use a template.")

    # ---- settings + follow-up tools
    settings = {}
    for sec, vals in (bp.get("settings") or {}).items():
        if isinstance(vals, dict) and vals:
            settings[str(sec)] = dict(vals)
    after = []
    for a in bp.get("after") or []:
        if isinstance(a, dict) and a.get("tool") in AFTER_TOOLS and isinstance(a.get("args"), dict):
            after.append({"tool": a["tool"], "args": a["args"]})
        elif isinstance(a, dict):
            warnings.append(f"Ignored follow-up step '{a.get('tool')}': only {', '.join(sorted(AFTER_TOOLS))} are allowed.")

    plan = dict(title=clean_name(bp.get("title"), 80) or "New server", verification=verification, style=style,
                roles=roles, categories=cats, settings=settings, after=after,
                configure=as_bool(bp.get("configure"), True), template=bp.get("template") or "")
    if not plan["configure"]:
        plan["settings"], plan["after"] = {}, []

    tiers = tiers_of(plan)
    items = [c for c in plan["categories"]] + [ch for c in plan["categories"] for ch in c["channels"]]
    needs_staff = any(i["access"] in ("staff", "mods") for i in items)
    if needs_staff and not (tiers["admin"] or tiers["mod"] or tiers["helper"]):
        warnings.append("There are staff-only channels but no staff roles, so only Administrators will see them.")
    if guild is not None:
        if len(guild.roles) + len(roles) > 250:
            raise BlueprintError(f"This would pass Discord's 250 role limit ({len(guild.roles)} exist + {len(roles)} new).")
        chan_count = len(cats) + total
        if len(guild.channels) + chan_count > 500:
            raise BlueprintError(f"This would pass Discord's 500 channel limit ({len(guild.channels)} exist + {chan_count} new). "
                                 "Choose to clear existing channels or build less.")
    return plan, warnings


def tiers_of(plan: dict) -> dict:
    t = {k: [] for k in ("admin", "mod", "helper", "member", "bot", "muted", "cosmetic")}
    for r in plan["roles"]:
        t[r["tier"]].append(r["ref"])
    return t


# ======================================================================== permissions
def overwrites_for(plan: dict, access: str, role_refs=()) -> dict:
    """The exact overwrites for an access preset: {'@everyone' | role ref: (allow set, deny set)}."""
    t = tiers_of(plan)
    gate = plan["verification"]
    staff = t["admin"] + t["mod"] + t["helper"]
    members = t["member"] + t["bot"]
    ow = {}

    def add(who, allow=(), deny=()):
        a, d = ow.setdefault(who, (set(), set()))
        a.update(allow)
        d.update(deny)

    if access == "public":
        if gate:
            add(EVERYONE, deny=VIEW)
            for r in members + staff:
                add(r, allow=VIEW)
    elif access in ("readonly", "lobby"):
        if access == "lobby":
            add(EVERYONE, allow=VIEW)
        elif gate:
            add(EVERYONE, deny=VIEW)
            for r in members + staff:
                add(r, allow=VIEW)
        add(EVERYONE, deny=QUIET)
        for r in staff:
            add(r, allow=QUIET)
    elif access == "verify":
        add(EVERYONE, allow=VIEW, deny=QUIET)
        for r in t["member"]:
            add(r, deny=VIEW)
        for r in staff:
            add(r, allow=VIEW)
    else:                                            # staff / mods / admin / roles: hidden unless listed
        add(EVERYONE, deny=VIEW)
        viewers = {"staff": staff, "mods": t["admin"] + t["mod"], "admin": t["admin"],
                   "roles": staff + list(role_refs)}[access]
        for r in viewers:
            add(r, allow=VIEW)
    if access in ("public", "readonly", "lobby", "verify", "roles"):
        for r in t["muted"]:
            add(r, deny=MUTED_DENY)
    for a, d in ow.values():                         # one permission is never both allowed and denied
        d.difference_update(a)
    return {k: v for k, v in ow.items() if v[0] or v[1]}


def role_perm_sets(plan: dict) -> dict:
    return {r["ref"]: set(r["perm_flags"]) for r in plan["roles"]}


def effective(role_perms: dict, base_everyone: set, ow: dict, who) -> set:
    """What a member who holds exactly these roles can do in a channel (Discord's own algorithm)."""
    perms = set(base_everyone)
    for r in who:
        perms |= role_perms.get(r, set())
    if "administrator" in perms:
        return {"*"}
    ev = ow.get(EVERYONE)
    if ev:
        perms = (perms - ev[1]) | ev[0]
    allow, deny = set(), set()
    for r in who:
        if r in ow:
            allow |= ow[r][0]
            deny |= ow[r][1]
    return (perms - deny) | allow


def _has(perms: set, p: str) -> bool:
    return "*" in perms or p in perms


def access_cell(perms: set, ctype: str) -> int:
    """0 = hidden, 1 = can look (read / listen), 2 = can take part (write / speak)."""
    if not _has(perms, "view_channel"):
        return 0
    if ctype == "voice":
        if not _has(perms, "connect"):
            return 0
        return 2 if _has(perms, "speak") else 1
    return 2 if _has(perms, "send_messages") else 1


def access_label(access: str, verification: bool) -> str:
    return {"public": "Members" if verification else "Everyone", "readonly": "Read-only",
            "lobby": "Everyone, read-only", "verify": "Unverified", "staff": "Staff", "mods": "Mods and up",
            "admin": "Admins only", "roles": "Chosen roles"}[access]


# ======================================================================== preview
def matrix_columns(plan: dict) -> list:
    """One column per role tier (plus Everyone and Muted) with the roles that share it."""
    t = tiers_of(plan)
    byref = {r["ref"]: r for r in plan["roles"]}
    cols = [dict(key="everyone", label="Everyone", who=[], sub="not verified" if plan["verification"] else "all members", color="#a69a9d")]
    for tier, nm in (("admin", "Admin"), ("mod", "Mod"), ("helper", "Helper"), ("member", "Member")):
        if t[tier]:
            first = byref[t[tier][0]]
            cols.append(dict(key=tier, label=" / ".join(byref[x]["name"] for x in t[tier][:3]), who=[t[tier][0]],
                             sub=nm, color=hexcolor(first["color"] or 0x95A5A6)))
    if t["muted"]:
        m = byref[t["muted"][0]]
        cols.append(dict(key="muted", label=m["name"], who=(t["member"][:1] + [t["muted"][0]]), sub="as a member",
                         color=hexcolor(m["color"] or 0x636E72)))
    return cols


def preview(plan: dict, guild=None, labeler=None) -> dict:
    base = DEFAULT_EVERYONE
    if guild is not None:
        try:
            base = {n for n, v in guild.default_role.permissions if v}
        except Exception:
            base = DEFAULT_EVERYONE
    rp = role_perm_sets(plan)
    cols = matrix_columns(plan)
    by_name = {norm(r.name): r for r in guild.roles if not r.is_default()} if guild is not None else {}
    existing_roles = set(by_name)
    actual = {}                                   # a reused role keeps the permissions it has today, so show those
    for r in plan["roles"]:
        old = by_name.get(norm(r["name"]))
        if old is not None:
            actual[r["ref"]] = {n for n, v in old.permissions if v}
            rp[r["ref"]] = set(actual[r["ref"]])
    existing_chans = {norm(c.name) for c in guild.channels} if guild is not None else set()

    def cells(ow, ctype):
        return [access_cell(effective(rp, base, ow, c["who"]), ctype) for c in cols]

    out_cats, n_text, n_voice = [], 0, 0
    for c in plan["categories"]:
        cow = overwrites_for(plan, c["access"], c["role_refs"])
        chans = []
        for ch in c["channels"]:
            ow = overwrites_for(plan, ch["access"], ch["role_refs"])
            chans.append(dict(name=ch["name"], type=ch["type"], topic=ch["topic"], access=ch["access"],
                              access_label=access_label(ch["access"], plan["verification"]),
                              cells=cells(ow, ch["type"]), exists=norm(ch["name"]) in existing_chans,
                              posts=bool(ch["post"])))
            n_voice += ch["type"] == "voice"
            n_text += ch["type"] != "voice"
        out_cats.append(dict(name=c["name"], access=c["access"], access_label=access_label(c["access"], plan["verification"]),
                             cells=cells(cow, "text"), exists=norm(c["name"]) in existing_chans, channels=chans))

    roles = []
    for r in plan["roles"]:
        have = sorted(actual.get(r["ref"], r["perm_flags"]))
        old = by_name.get(norm(r["name"]))
        roles.append(dict(name=r["name"], color=hexcolor(old.colour.value if old is not None else r["color"]) if (old.colour.value if old is not None else r["color"]) else "",
                          tier=r["tier"], preset=r["preset"], perms=[label(f) for f in have if f in DANGEROUS or f == "administrator"][:8],
                          perm_count=len(have), hoist=old.hoist if old is not None else r["hoist"], mentionable=r["mentionable"],
                          exists=old is not None))

    lines = []
    for sec, vals in plan["settings"].items():
        for k, v in vals.items():
            lab = labeler(sec, k) if labeler else k
            lines.append(dict(section=sec, text=f"{lab}: {', '.join(map(str, v)) if isinstance(v, list) else v}"))
    for a in plan["after"]:
        lines.append(dict(section="extra", text=_after_text(a)))
    if plan["verification"]:
        lines.append(dict(section="extra", text="Post a Verify button in the verify channel"))

    warnings = []
    if guild is not None:
        me = guild.me.guild_permissions
        if not me.administrator:
            miss = [n for n in ("manage_roles", "manage_channels") if not getattr(me, n)]
            if miss:
                warnings.append("I am missing permissions: " + ", ".join(label(m) for m in miss) + ". Give me Administrator or those permissions first.")
            else:
                warnings.append("I am not an Administrator, so I can only give roles permissions that I have myself. Some may be skipped.")
        reused = [x["name"] for x in roles if x["exists"]]
        if reused:
            warnings.append("Reusing roles that already exist: " + ", ".join(reused[:6]) + (" and more" if len(reused) > 6 else "")
                            + ". Their current permissions are kept, and the matrix below shows those.")
        try:
            risky = [label(n) for n, v in guild.default_role.permissions if v and n in DANGEROUS]
        except Exception:
            risky = []
        if risky:
            warnings.append("@everyone currently has " + ", ".join(risky) + ". That undermines these permissions; choose to clear the server to reset it.")
    return dict(
        kind="build", title=plan["title"], verification=plan["verification"], template=plan.get("template", ""),
        counts=dict(roles=len(roles), categories=len(out_cats), text=n_text, voice=n_voice, channels=n_text + n_voice),
        columns=[dict(label=c["label"], sub=c["sub"], color=c["color"]) for c in cols],
        roles=roles, categories=out_cats, settings=lines, warnings=warnings,
        existing=dict(channels=len(guild.channels) if guild is not None else 0,
                      roles=max(0, len(guild.roles) - 1) if guild is not None else 0))


def _after_text(a: dict) -> str:
    args = a["args"]
    if a["tool"] == "ticket_panel":
        return f"Post a ticket panel in {args.get('channel', 'a channel')}"
    if a["tool"] == "reaction_roles":
        return f"Post a role picker in {args.get('channel', 'a channel')} ({len(args.get('items') or [])} roles)"
    return f"Run {a['tool'].replace('_', ' ')}"


# ======================================================================== building
class _NullJob:
    def log(self, text, kind="step"): pass
    def progress(self, done, total, text=""): pass


def _make_overwrites(guild, spec: dict, role_objs: dict) -> dict:
    out = {}
    for who, (allow, deny) in spec.items():
        target = guild.default_role if who == EVERYONE else role_objs.get(who)
        if target is None:
            continue
        kw = {n: True for n in flags(allow)}
        kw.update({n: False for n in flags(deny)})
        if kw:
            out[target] = discord.PermissionOverwrite(**kw)
    return out


def _fill(text: str, guild, channels: dict) -> str:
    """{server} and {#channel} placeholders in the posts the builder sends."""
    def chan(m):
        c = channels.get(norm(m.group(1)))
        return f"<#{c.id}>" if c else "#" + m.group(1)
    return re.sub(r"\{#([^}]+)\}", chan, text.replace("{server}", guild.name))


async def _first_role_check(guild):
    me = guild.me.guild_permissions
    if me.administrator:
        return
    miss = [label(n) for n in ("manage_roles", "manage_channels") if not getattr(me, n)]
    if miss:
        raise BuildError("I'm missing permissions: " + ", ".join(miss) + ". Give me Administrator (or those permissions) and try again.")


async def run_build(plan: dict, guild, *, actor_name: str = "an admin", wipe: bool = False, job=None, hooks=None) -> dict:
    """Create everything in the plan. Returns {'created': [[kind, id, name]...], 'errors': [...], 'summary': str, ...}."""
    job = job or _NullJob()
    await _first_role_check(guild)
    reason = f"Spidey AI server build, requested by {actor_name}"[:480]
    created, errors, reused, notes = [], [], [], []
    settings_undo = []
    n_posts = sum(1 for c in plan["categories"] for ch in c["channels"] if ch["post"])
    total = (len(guild.channels) + len(guild.roles) if wipe else 0) + len(plan["roles"]) + len(plan["categories"]) \
        + sum(len(c["channels"]) for c in plan["categories"]) + n_posts + len(plan["settings"]) + len(plan["after"]) + 3
    done = 0

    def tick(text, kind="step"):
        nonlocal done
        done += 1
        job.progress(done, total, text)
        job.log(text, kind)

    # ---- 1. clear the old server (only when the admin asked for it)
    if wipe:
        me_top = guild.me.top_role
        for ch in list(guild.channels):
            try:
                await ch.delete(reason=reason)
                tick(f"Deleted channel {ch.name}", "delete")
            except discord.HTTPException as e:
                errors.append(f"Couldn't delete #{ch.name}: {getattr(e, 'text', e)}")
                tick(f"Kept channel {ch.name} (Discord refused)", "warn")
            await asyncio.sleep(0.15)
        for r in list(guild.roles):
            if r.is_default() or r.managed or r >= me_top:
                continue
            try:
                await r.delete(reason=reason)
                tick(f"Deleted role {r.name}", "delete")
            except discord.HTTPException as e:
                errors.append(f"Couldn't delete role {r.name}: {getattr(e, 'text', e)}")
            await asyncio.sleep(0.15)
        try:                                              # a clean, safe baseline for @everyone
            await guild.default_role.edit(permissions=discord.Permissions(**{n: True for n in flags(DEFAULT_EVERYONE)}), reason=reason)
            tick("Reset @everyone permissions to a safe baseline")
        except discord.HTTPException:
            tick("Couldn't reset @everyone (left as is)", "warn")
    else:
        tick("Checked permissions")

    # ---- 2. roles
    role_objs, new_roles = {}, []
    by_name = {norm(r.name): r for r in guild.roles if not r.is_default()}
    for r in plan["roles"]:
        existing = None if wipe else by_name.get(norm(r["name"]))
        if existing is not None:
            role_objs[r["ref"]] = existing
            reused.append(["role", existing.id, existing.name])
            tick(f"Reusing role {existing.name}", "reuse")
            continue
        try:
            obj = await guild.create_role(
                name=r["name"], permissions=discord.Permissions(**{n: True for n in r["perm_flags"]}),
                colour=discord.Colour(r["color"]), hoist=r["hoist"], mentionable=r["mentionable"], reason=reason)
        except discord.Forbidden as e:
            if not role_objs and not created:
                raise BuildError("Discord won't let me create roles here. Give me Manage Roles (or Administrator) and make sure my role is high enough.") from e
            errors.append(f"Couldn't create role {r['name']}: {getattr(e, 'text', e)}")
            tick(f"Failed: role {r['name']}", "warn")
            continue
        except discord.HTTPException as e:
            errors.append(f"Couldn't create role {r['name']}: {getattr(e, 'text', e)}")
            tick(f"Failed: role {r['name']}", "warn")
            continue
        role_objs[r["ref"]] = obj
        new_roles.append(obj)
        created.append(["role", obj.id, obj.name])
        tick(f"Created role {obj.name}", "create")
        await asyncio.sleep(0.2)

    # ---- 3. put the new roles in order, directly under my own top role
    if len(new_roles) > 1 or (new_roles and wipe is False):
        try:
            fresh = await guild.fetch_roles()
            mine = {x.id for x in guild.me.roles}
            top = max(x.position for x in fresh if x.id in mine)
            positions = {role: max(1, top - 1 - i) for i, role in enumerate(new_roles)}
            if hasattr(guild, "edit_role_positions"):
                await guild.edit_role_positions(positions, reason=reason)
            else:
                for role, p in positions.items():
                    await role.edit(position=p, reason=reason)
            tick("Ordered the roles (top to bottom as listed)")
        except (discord.HTTPException, ValueError) as e:
            notes.append("I created the roles but couldn't put them in order. Drag them in Server Settings → Roles.")
            tick("Couldn't reorder roles", "warn")
    else:
        tick("Roles in place")

    # ---- 4. categories and channels
    chan_objs, cat_objs = {}, []
    cat_existing = {} if wipe else {norm(c.name): c for c in guild.categories}
    chan_existing = {} if wipe else {(norm(c.name), c.category_id): c for c in guild.channels if not isinstance(c, discord.CategoryChannel)}
    posts = []
    can_news = "COMMUNITY" in (getattr(guild, "features", None) or [])
    for c in plan["categories"]:
        cow = _make_overwrites(guild, overwrites_for(plan, c["access"], c["role_refs"]), role_objs)
        cat = cat_existing.get(norm(c["name"]))
        try:
            if cat is None:
                cat = await guild.create_category(name=c["name"], overwrites=cow, reason=reason)
                created.append(["channel", cat.id, cat.name])
                tick(f"Created category {cat.name}", "create")
                await asyncio.sleep(0.25)
            else:
                for target, ow in cow.items():
                    await cat.set_permissions(target, overwrite=ow, reason=reason)
                reused.append(["channel", cat.id, cat.name])
                tick(f"Reusing category {cat.name} (permissions updated)", "reuse")
        except discord.HTTPException as e:
            errors.append(f"Couldn't create category {c['name']}: {getattr(e, 'text', e)}")
            tick(f"Failed: category {c['name']}", "warn")
            for _ch in c["channels"]:
                tick(f"Skipped {_ch['name']}", "warn")
            continue
        cat_objs.append(cat)
        for ch in c["channels"]:
            ow = _make_overwrites(guild, overwrites_for(plan, ch["access"], ch["role_refs"]), role_objs)
            obj = chan_existing.get((norm(ch["name"]), cat.id))
            try:
                if obj is None:
                    if ch["type"] == "voice":
                        obj = await guild.create_voice_channel(name=ch["name"], category=cat, overwrites=ow,
                                                               user_limit=ch["limit"], reason=reason)
                    else:
                        kw = dict(name=ch["name"], category=cat, overwrites=ow, topic=ch["topic"] or None,
                                  slowmode_delay=ch["slowmode"], nsfw=ch["nsfw"], reason=reason)
                        if ch["type"] == "announcement" and can_news:
                            kw["news"] = True
                        obj = await guild.create_text_channel(**kw)
                    created.append(["channel", obj.id, obj.name])
                    tick(f"Created {'voice' if ch['type'] == 'voice' else 'text'} channel {obj.name}", "create")
                    await asyncio.sleep(0.25)
                else:
                    for target, o in ow.items():
                        await obj.set_permissions(target, overwrite=o, reason=reason)
                    reused.append(["channel", obj.id, obj.name])
                    tick(f"Reusing channel {obj.name} (permissions updated)", "reuse")
            except discord.HTTPException as e:
                errors.append(f"Couldn't create {ch['name']}: {getattr(e, 'text', e)}")
                tick(f"Failed: {ch['name']}", "warn")
                continue
            chan_objs[norm(ch["name"])] = obj
            if ch["post"] and ch["type"] != "voice":
                posts.append((obj, ch["post"]))
            if plan["verification"] and ch["access"] == "verify":
                posts.append((obj, "VERIFY"))

    # ---- 5. posts (welcome, rules, verify button ...)
    from theme import web_embed, RED
    for obj, post in posts:
        try:
            if post == "VERIFY":
                from welcome import VerifyView
                await obj.send(embed=web_embed("Verification", "Press the button below to verify and unlock the server. 🕸️", RED), view=VerifyView())
                tick(f"Posted the Verify button in {obj.name}", "post")
            else:
                await obj.send(embed=web_embed(_fill(post["title"], guild, chan_objs) or "Info", _fill(post["description"], guild, chan_objs), RED))
                tick(f"Posted a message in {obj.name}", "post")
        except discord.HTTPException as e:
            errors.append(f"Couldn't post in {obj.name}: {getattr(e, 'text', e)}")
            tick(f"Couldn't post in {obj.name}", "warn")
        except ImportError:
            tick(f"Skipped post in {obj.name}", "warn")
        await asyncio.sleep(0.3)

    if hooks is not None and hasattr(hooks, "learn"):      # Discord's cache lags a moment behind, so hand over what we just made
        hooks.learn(list(role_objs.values()), list(chan_objs.values()) + cat_objs)

    # ---- 6. dashboard settings + follow-up tools (welcome channel, mod log, auto roles ...)
    for sec, vals in plan["settings"].items():
        try:
            text, undo = await hooks.settings(sec, vals)
            if undo:
                settings_undo.append(undo)
            tick(text, "setting")
        except Exception as e:                            # a setting that fails must never stop the build
            errors.append(f"Setting '{sec}' wasn't applied: {e}")
            tick(f"Setting '{sec}' failed", "warn")
    for a in plan["after"]:
        try:
            text, undo = await hooks.tool(a["tool"], a["args"])
            if undo:
                settings_undo.append(undo)
            tick(text, "setting")
        except Exception as e:
            errors.append(f"Step '{a['tool']}' failed: {e}")
            tick(f"Step '{a['tool']}' failed", "warn")

    n_roles = sum(1 for x in created if x[0] == "role")
    summary = (f"Created {n_roles} roles and {len(created) - n_roles} channels/categories"
               + (f", reused {len(reused)} that already existed" if reused else "") + ".")
    job.progress(total, total, "Done")
    return dict(created=created, reused=reused, errors=errors, notes=notes, summary=summary, settings_undo=settings_undo)


async def undo_build(guild, created: list, job=None, reason="Spidey AI undo") -> dict:
    """Delete what a build created (newest first). Reused objects and wiped objects are not touched."""
    job = job or _NullJob()
    removed, failed = 0, []
    items = list(reversed(created))
    for i, (kind, oid, name) in enumerate(items, 1):
        obj = guild.get_role(oid) if kind == "role" else guild.get_channel(oid)
        if obj is None:
            continue
        try:
            await obj.delete(reason=reason)
            removed += 1
            job.log(f"Deleted {name}", "delete")
        except discord.HTTPException as e:
            failed.append(f"{name}: {getattr(e, 'text', e)}")
        job.progress(i, len(items), f"Removing {name}")
        await asyncio.sleep(0.15)
    return dict(removed=removed, failed=failed)
