"""🧰 Tools for Spidey AI.

Every tool is a small class with:
  check()    validate + normalise the arguments (raises ToolError with a message the AI can act on)
  describe() one human sentence for the approval card
  risk()     'safe' (may run straight away) or 'confirm' (always waits for the admin's button)
  run()      does the work; write tools return (text, undo_record)

Settings go through the *same* functions the dashboard uses (dashboard.read / write / from_ui), so what the
AI changes is exactly what the dashboard shows. Nothing here talks to the AI provider.
"""
from __future__ import annotations

import difflib
import json
import re
import secrets
import sys
from datetime import timedelta

import discord

import ai_blueprints as BP
from ai_blueprints import norm


class ToolError(Exception):
    """Something the AI (or the admin) can read and fix."""


# ======================================================================== argument helpers
def S(a, k, n=200, default=""):
    v = a.get(k)
    return default if v is None else str(v).strip()[:n]


def I(a, k, default=0, lo=0, hi=10 ** 9):
    return BP.as_int(a.get(k), default, lo, hi)


def Bo(a, k, default=False):
    return BP.as_bool(a.get(k), default)


def L(a, k):
    v = a.get(k)
    if v is None or v == "":
        return []
    if isinstance(v, (list, tuple)):
        return [x for x in v if x not in (None, "")]
    return [x.strip() for x in re.split(r"[,\n]", str(v)) if x.strip()]


def need(a, k):
    if a.get(k) in (None, "", []):
        raise ToolError(f"Missing '{k}'.")
    return a[k]


def dumps(o, limit=3600) -> str:
    s = json.dumps(o, ensure_ascii=False, separators=(",", ":"), default=str)
    return s if len(s) <= limit else s[:limit] + f'…(cut, {len(s) - limit} more characters; ask for something narrower)'


def pick(items, ref, name, what):
    """Find one item by id, exact name or a forgiving match ('general' finds '💬┃general')."""
    ref = str(ref).strip()
    m = re.search(r"\d{15,25}", ref)
    if m:
        hit = next((i for i in items if str(i.id) == m.group()), None)
        if hit is not None:
            return hit
    low = ref.lower().lstrip("#@")
    exact = [i for i in items if name(i).lower() == low]
    if len(exact) == 1:
        return exact[0]
    key = norm(ref)
    cands = exact
    if not cands and key:
        cands = [i for i in items if norm(name(i)) == key]
        if not cands:
            cands = [i for i in items if key in norm(name(i))]
    if len(cands) == 1:
        return cands[0]
    if len(cands) > 1:
        raise ToolError(f"'{ref}' matches several {what}s: " + ", ".join(f"{name(i)} ({i.id})" for i in cands[:6]) + ". Use the ID.")
    close = difflib.get_close_matches(key, [norm(name(i)) for i in items], n=3, cutoff=0.5)
    hint = [name(i) for i in items if norm(name(i)) in close][:3]
    raise ToolError(f"No {what} matches '{ref}'." + (f" Did you mean: {', '.join(hint)}?" if hint else ""))


# ======================================================================== context
class Ctx:
    """Who is asking, which server, and helpers to find things in it."""

    def __init__(self, bot, guild, uid, uname, dash, mode="smart", job=None, agent=None):
        self.bot, self.guild, self.uid, self.uname, self.dash = bot, guild, uid, uname, dash
        self.mode, self.job, self.agent = mode, job, agent
        self.planned = {"role": set(), "channel": set(), "category": set()}   # names the same turn will create
        self.known_roles, self.known_channels = {}, {}                        # fresh objects the builder just made
        self.checking = False
        self.opts = {}

    # ---- who is asking
    @property
    def actor(self):
        return self.guild.get_member(self.uid)

    @property
    def is_admin(self) -> bool:
        m = self.actor
        return bool(self.uid in getattr(self.dash, "OWN", set()) or self.guild.owner_id == self.uid
                    or (m and m.guild_permissions.administrator))

    def can(self, perm: str) -> bool:
        m = self.actor
        return self.is_admin or bool(m and getattr(m.guild_permissions, perm, False))

    def require(self, perm: str, what: str):
        if not self.can(perm):
            raise ToolError(f"You need the {BP.label(perm)} permission to {what}.")

    def bot_can(self, perm: str) -> bool:
        me = self.guild.me.guild_permissions
        return bool(me.administrator or getattr(me, perm, False))

    def bot_require(self, perm: str, what: str):
        if not self.bot_can(perm):
            raise ToolError(f"I need the {BP.label(perm)} permission to {what}. Give it to my role in Server Settings.")

    @property
    def reason(self) -> str:
        return f"Spidey AI, requested by {self.uname}"[:480]

    # ---- finding things
    def _pool(self, base, known):
        have = {i.id for i in base}
        return list(base) + [o for o in known.values() if o.id not in have]

    def role(self, ref, allow_default=False, planned_ok=False):
        ref = str(ref)
        if norm(ref) == "everyone" or ref.strip() == "@everyone":
            return self.guild.default_role
        pool = self._pool([r for r in self.guild.roles if allow_default or not r.is_default()], self.known_roles)
        try:
            return pick(pool, ref, lambda r: r.name, "role")
        except ToolError:
            if planned_ok and self.checking and norm(ref) in self.planned["role"]:
                return None
            raise

    def channel(self, ref, kind="any", planned_ok=False):
        g = self.guild
        base = {"category": g.categories, "text": g.text_channels, "voice": list(g.voice_channels) + list(getattr(g, "stage_channels", [])),
                "any": [c for c in g.channels], "chat": list(g.text_channels) + list(g.voice_channels)}[kind]
        ok = {"category": lambda o: isinstance(o, discord.CategoryChannel), "text": lambda o: isinstance(o, discord.TextChannel),
              "voice": lambda o: isinstance(o, discord.VoiceChannel), "chat": lambda o: isinstance(o, (discord.TextChannel, discord.VoiceChannel)),
              "any": lambda o: True}[kind]
        pool = self._pool(base, {k: o for k, o in self.known_channels.items() if ok(o)})
        try:
            return pick(pool, ref, lambda c: c.name, "category" if kind == "category" else "channel")
        except ToolError:
            if planned_ok and self.checking and norm(ref) in (self.planned["channel"] | self.planned["category"]):
                return None
            raise

    def member(self, ref):
        g, ref = self.guild, str(ref).strip()
        m = re.search(r"\d{15,25}", ref)
        if m and g.get_member(int(m.group())):
            return g.get_member(int(m.group()))
        pool = [x for x in g.members]
        for fn, what in ((lambda x: x.name, "name"), (lambda x: x.display_name, "nickname"),
                         (lambda x: getattr(x, "global_name", None) or x.name, "name")):
            low = ref.lower().lstrip("@")
            hit = [x for x in pool if fn(x).lower() == low]
            if len(hit) == 1:
                return hit[0]
        return pick(pool, ref, lambda x: x.display_name, "member")

    # ---- hierarchy
    def role_ok(self, role, action="manage"):
        """The AI may only touch roles below my top role, and below the asker's top role (unless admin/owner)."""
        if role.is_default():
            raise ToolError("That is the @everyone role. Use set_channel_perms for it.")
        if role.managed:
            raise ToolError(f"{role.name} is managed by an integration or bot. Discord doesn't let me {action} it.")
        if role >= self.guild.me.top_role:
            raise ToolError(f"{role.name} is above my highest role, so I can't {action} it. Move my role higher in Server Settings → Roles.")
        m = self.actor
        if not self.is_admin and m and role >= m.top_role:
            raise ToolError(f"{role.name} is at or above your highest role, so you can't {action} it.")

    def member_ok(self, target, action):
        g = self.guild
        if target.id == g.owner_id:
            raise ToolError("Nobody can do that to the server owner.")
        if target.id == g.me.id:
            raise ToolError("I won't do that to myself.")
        if target.id == self.uid:
            raise ToolError("You can't do that to yourself.")
        if target.top_role >= g.me.top_role:
            raise ToolError(f"{target.display_name}'s highest role is above mine, so I can't {action} them.")
        m = self.actor
        if not self.is_admin and m and target.top_role >= m.top_role:
            raise ToolError(f"{target.display_name}'s highest role is at or above yours.")

    def grantable(self, names):
        """A non-admin can only hand out permissions they hold; I can only hand out ones I hold."""
        m = self.actor
        for f in names:
            if not self.is_admin and not (m and getattr(m.guild_permissions, f, False)):
                raise ToolError(f"You can't grant {BP.label(f)} because you don't have it yourself.")
            if not self.bot_can(f):
                raise ToolError(f"I can't grant {BP.label(f)} because I don't have it myself.")


# ======================================================================== dashboard bridge
def section_of(ctx, sid):
    sid = norm(sid)
    alias = {"welcomemessages": "welcome", "joinleave": "welcome", "goodbye": "leave", "automoderation": "automod",
             "xp": "leveling", "levels": "leveling", "modlog": "moderation", "logs": "moderation", "suggest": "utility",
             "suggestions": "utility", "autoroles": "joinroles", "joinrole": "joinroles", "invite": "invites",
             "invitetracker": "invites", "ticket": "tickets"}
    sid = alias.get(sid, sid)
    sec = next((s for s in ctx.dash.SECTIONS if norm(s["id"]) == sid or norm(s["title"]) == sid), None)
    if sec is None:
        raise ToolError("Unknown section '%s'. Sections: %s." % (sid, ", ".join(s["id"] for s in ctx.dash.SECTIONS)))
    cog = ctx.bot.get_cog(sec["cog"])
    if cog is None:
        raise ToolError(f"The {sec['title']} module isn't loaded in this bot.")
    return sec, cog


def to_ui_value(ctx, f, v):
    """What the AI wrote -> what the dashboard stores (names become IDs)."""
    t = f["type"]
    off = (None, "", "none", "off", "null", "unset", "clear")
    if t == "bool":
        if isinstance(v, bool):
            return v
        w = str(v).strip().lower()
        if w in ("true", "yes", "on", "1", "enable", "enabled"):
            return True
        if w in ("false", "no", "off", "0", "disable", "disabled"):
            return False
        raise ToolError(f"{f['key']} must be true or false.")
    if t == "number":
        try:
            return float(v) if f.get("float") else int(float(v))
        except (TypeError, ValueError):
            raise ToolError(f"{f['key']} must be a number between {f['min']} and {f['max']}.")
    if t in ("channel", "category", "role"):
        if v in off or (isinstance(v, str) and v.strip().lower() in off):
            return ""
        obj = ctx.role(v, planned_ok=True) if t == "role" else ctx.channel(v, "category" if t == "category" else "text", planned_ok=True)
        return str(obj.id) if obj is not None else "__planned__"
    if t in ("multichannel", "multirole"):
        items = v if isinstance(v, list) else [x.strip() for x in str(v or "").split(",") if x.strip()]
        out = []
        for x in items:
            obj = ctx.role(x, planned_ok=True) if t == "multirole" else ctx.channel(x, "text", planned_ok=True)
            if obj is not None:
                out.append(str(obj.id))
        return out
    if t == "lines":
        return [str(x) for x in v] if isinstance(v, list) else [x for x in str(v or "").splitlines()]
    if t == "color":
        c = BP.parse_color(v, -1)
        if c < 0:
            raise ToolError(f"{f['key']} must be a colour like #e0222d.")
        return BP.hexcolor(c)
    if t == "select":
        for val, lab in f["options"]:
            if norm(v) in (norm(val), norm(lab)):
                return val
        raise ToolError(f"{f['key']} must be one of: " + ", ".join(o[0] for o in f["options"]))
    if t == "invtpl":
        for o in f["options"]:
            if norm(v) in (norm(o["id"]), norm(o["name"])):
                return o["id"]
        raise ToolError(f"{f['key']} must be one of: " + ", ".join(o["id"] for o in f["options"]))
    return "" if v is None else str(v)


def display_value(ctx, f, v):
    """Dashboard value -> something readable (IDs become names)."""
    g, t = ctx.guild, f["type"]
    if t in ("channel", "category"):
        c = g.get_channel(int(v)) if v else None
        return ("#" + c.name) if c else None
    if t == "role":
        r = g.get_role(int(v)) if v else None
        return r.name if r else None
    if t == "multichannel":
        return ["#" + c.name for c in (g.get_channel(int(x)) for x in v) if c]
    if t == "multirole":
        return [r.name for r in (g.get_role(int(x)) for x in v) if r]
    return v


def field_marker(f) -> str:
    t = f["type"]
    return {"channel": "ch", "category": "cat", "role": "role", "multichannel": "chs", "multirole": "roles",
            "lines": "list", "color": "hex", "number": "n", "area": "", "text": "", "bool": ""}.get(
        t, ("sel:" + "|".join(o[0] for o in f.get("options", []))) if t == "select" else "id" if t == "invtpl" else "")


def settings_doc(dash) -> str:
    out = []
    for s in dash.SECTIONS:
        ks = ", ".join(f["key"] + (f"({field_marker(f)})" if field_marker(f) else "") for f in s["fields"])
        out.append(f"{s['id']}: {ks}")
    return "\n".join(out)


def feature_status(ctx) -> list:
    """One line per dashboard feature: is it on?"""
    g, bot, out = ctx.guild, ctx.bot, []
    try:
        A = bot.get_cog("AutoMod")
        if A:
            c = A.cfg(g.id)
            out.append(["AutoMod", sum(1 for v in c["modules"].values() if v) > 0, f"{sum(1 for v in c['modules'].values() if v)}/{len(c['modules'])} rules on"])
        W = bot.get_cog("Welcome")
        if W:
            c = W.cfg(g.id)
            out.append(["Welcome", bool(c.get("welcome_enabled", True) and c["welcome_channel"]), "channel set" if c["welcome_channel"] else "no channel"])
        L = bot.get_cog("Leveling")
        if L:
            out.append(["Leveling", bool(L.guild(g.id)["config"]["enabled"]), ""])
        Mo = bot.get_cog("Moderation")
        if Mo:
            out.append(["Mod log", bool(Mo.store.guild(g.id)["log_channel"]), ""])
        T = bot.get_cog("Tickets")
        if T:
            out.append(["Tickets", bool(T.cfg(g.id)["category"]), f"{len(T.cfg(g.id)['panels'])} panels"])
        I_ = bot.get_cog("InviteTracker")
        if I_:
            c = I_.cfg(g.id)
            out.append(["Invite tracker", bool(c["enabled"] and c["channel"]), ""])
        R = bot.get_cog("AutoReact")
        if R:
            c = R.cfg(g.id)
            out.append(["Auto react", bool(c["enabled"] and c["rules"]), f"{len(c['rules'])} rules"])
    except Exception as e:                                # a broken cog must never break the AI
        out.append(["error", False, str(e)[:80]])
    return out


# ======================================================================== registry
TOOLS: dict = {}


class Tool:
    name, sig, doc, kind = "", "", "", "read"

    def risk(self, ctx, a):
        return "safe"

    def check(self, ctx, a):
        return a

    def describe(self, ctx, a):
        return self.name

    async def run(self, ctx, a):
        raise NotImplementedError


def register(cls):
    t = cls()
    TOOLS[t.name] = t
    return cls


def tools_doc() -> str:
    reads = [t for t in TOOLS.values() if t.kind == "read"]
    writes = [t for t in TOOLS.values() if t.kind == "write"]
    f = lambda t: f"{t.name}({t.sig}) - {t.doc}"
    return "READ (run immediately):\n" + "\n".join(map(f, reads)) + "\nWRITE (change things):\n" + "\n".join(map(f, writes))


# ======================================================================== read tools
def _dang_labels(perms):
    return [BP.label(n) for n, v in perms if v and n in BP.DANGEROUS]


def _everyone_cell(ch, role) -> str:
    p = ch.permissions_for(role)
    if not p.view_channel:
        return "-"
    if isinstance(ch, discord.VoiceChannel):
        return "w" if p.connect and p.speak else "r" if p.connect else "-"
    return "w" if p.send_messages else "r"


@register
class Overview(Tool):
    name, sig, kind = "overview", "", "read"
    doc = "server stats, my own permissions and which dashboard features are on"

    async def run(self, ctx, a):
        g = ctx.guild
        me = g.me.guild_permissions
        want = ("manage_roles", "manage_channels", "kick_members", "ban_members", "moderate_members", "manage_messages")
        return dumps({
            "name": g.name, "id": str(g.id), "owner_id": str(g.owner_id), "members": g.member_count,
            "text_channels": len(g.text_channels), "voice_channels": len(g.voice_channels), "categories": len(g.categories),
            "roles": len(g.roles) - 1, "boost_level": getattr(g, "premium_tier", 0), "community": "COMMUNITY" in (g.features or []),
            "bot": {"administrator": me.administrator, "top_role": g.me.top_role.name, "top_position": g.me.top_role.position,
                    "missing": [BP.label(n) for n in want if not getattr(me, n)] if not me.administrator else []},
            "features": [{"name": n, "on": on, "note": note} for n, on, note in feature_status(ctx)]})


@register
class Roles(Tool):
    name, sig, kind = "roles", "", "read"
    doc = "every role: position, member count, dangerous permissions (A=admin)"

    async def run(self, ctx, a):
        g, rows = ctx.guild, []
        for r in sorted(g.roles, key=lambda r: -r.position)[:90]:
            p = "ALL(admin)" if r.permissions.administrator else _dang_labels(r.permissions)
            rows.append({"n": r.name, "id": str(r.id), "pos": r.position, "m": len(r.members) if not r.is_default() else g.member_count,
                         "c": BP.hexcolor(r.colour.value) if r.colour.value else None, "p": p or None,
                         "f": ("H" if r.hoist else "") + ("M" if r.mentionable else "") + ("B" if r.managed else "")})
        return dumps({"count": len(g.roles), "bot_top": g.me.top_role.name, "roles": rows}, 5000)


@register
class Channels(Tool):
    name, sig, kind = "channels", "", "read"
    doc = "all categories and channels; ev = what @everyone can do there (w write/speak, r read-only, - hidden)"

    async def run(self, ctx, a):
        g, ev, out, n = ctx.guild, ctx.guild.default_role, [], 0

        def row(c):
            t = "voice" if isinstance(c, discord.VoiceChannel) else "stage" if getattr(c, "type", None) == getattr(discord.ChannelType, "stage_voice", None) \
                else "forum" if getattr(c, "type", None) == getattr(discord.ChannelType, "forum", None) else "text"
            return [c.name, str(c.id), t, _everyone_cell(c, ev)]
        for cat in g.categories:
            ch = [row(c) for c in cat.channels]
            n += len(ch)
            out.append({"cat": cat.name, "id": str(cat.id), "ev": _everyone_cell(cat, ev), "ch": ch})
        loose = [row(c) for c in g.channels if not isinstance(c, discord.CategoryChannel) and c.category is None]
        return dumps({"categories": out, "uncategorized": loose, "total": n + len(loose)}, 6000)


def _names(perm_pair):
    return [n for n, v in perm_pair if v]


@register
class Perms(Tool):
    name, sig, kind = "perms", "target", "read"
    doc = "exact permission overwrites + who can view/write for a channel or category, or the permissions of a role"

    async def run(self, ctx, a):
        ref = need(a, "target")
        g = ctx.guild
        try:
            role = ctx.role(ref, allow_default=True)
        except ToolError:
            role = None
        chan = None
        if role is None or str(a.get("type", "")).lower() in ("channel", "category"):
            chan = ctx.channel(ref, "any")
        if chan is None:
            if role.permissions.administrator:
                return dumps({"role": role.name, "administrator": True, "note": "Administrator bypasses every channel permission."})
            return dumps({"role": role.name, "position": role.position, "members": len(role.members),
                          "permissions": [BP.label(n) for n, v in role.permissions if v]})
        ows = []
        for target, ow in chan.overwrites.items():
            allow, deny = ow.pair()
            ows.append({"who": getattr(target, "name", str(target)), "kind": "role" if isinstance(target, discord.Role) else "member",
                        "allow": _names(allow) or None, "deny": _names(deny) or None})
        who_view, who_write = [], []
        for r in sorted(g.roles, key=lambda r: -r.position)[:60]:
            p = chan.permissions_for(r)
            if p.view_channel:
                who_view.append(r.name)
                if (isinstance(chan, discord.VoiceChannel) and p.connect and p.speak) or (not isinstance(chan, discord.VoiceChannel) and p.send_messages):
                    who_write.append(r.name)
        return dumps({"channel": chan.name, "id": str(chan.id), "type": type(chan).__name__, "category": getattr(chan.category, "name", None),
                      "synced_with_category": getattr(chan, "permissions_synced", None), "overwrites": ows,
                      "roles_that_can_view": who_view[:30], "roles_that_can_write": who_write[:30]}, 5000)


@register
class Settings(Tool):
    name, sig, kind = "settings", "section?", "read"
    doc = "current values and valid keys of one dashboard section; omit section for the list"

    async def run(self, ctx, a):
        if not S(a, "section") or norm(S(a, "section")) == "all":
            return dumps({"sections": [{"id": s["id"], "title": s["title"], "loaded": ctx.bot.get_cog(s["cog"]) is not None} for s in ctx.dash.SECTIONS]})
        sec, cog = section_of(ctx, a["section"])
        vals = ctx.dash.read(sec, cog, ctx.guild)
        rows = []
        for f in sec["fields"]:
            r = {"key": f["key"], "label": f["label"], "type": f["type"], "value": display_value(ctx, f, vals[f["key"]])}
            if f["type"] == "number":
                r["range"] = [f["min"], f["max"]]
            if f["type"] == "select":
                r["options"] = [o[0] for o in f["options"]]
            if f["type"] == "invtpl":
                r["options"] = [o["id"] for o in f["options"]]
            rows.append(r)
        return dumps({"section": sec["id"], "fields": rows}, 5000)


@register
class FindMember(Tool):
    name, sig, kind = "find_member", "query", "read"
    doc = "look up members by name, nickname or ID"

    async def run(self, ctx, a):
        q = need(a, "query")
        g, low = ctx.guild, str(q).lower().lstrip("@")
        m = re.search(r"\d{15,25}", str(q))
        hits = [x for x in g.members if (m and str(x.id) == m.group()) or low in x.name.lower() or low in x.display_name.lower()]
        if not hits and not m:
            try:
                hits = await g.query_members(query=str(q), limit=8)
            except Exception:
                hits = []
        rows = [{"id": str(x.id), "name": x.name, "display": x.display_name, "bot": x.bot, "top_role": x.top_role.name,
                 "roles": [r.name for r in x.roles[1:6]], "joined": x.joined_at.strftime("%Y-%m-%d") if x.joined_at else None} for x in hits[:8]]
        return dumps({"matches": rows}) if rows else "No member found."


@register
class DataTool(Tool):
    name, sig, kind = "data", "what", "read"
    doc = "what = autoreact | panels | giveaways | rroles | cases | templates"

    async def run(self, ctx, a):
        what, g, bot = norm(S(a, "what")), ctx.guild, ctx.bot
        if what in ("autoreact", "react"):
            cog = bot.get_cog("AutoReact")
            if not cog:
                raise ToolError("The Auto React module isn't loaded.")
            c = cog.cfg(g.id)
            return dumps({"enabled": c["enabled"], "rules": [{"id": r["id"], "name": r["name"], "on": r["enabled"], "triggers": r["triggers"], "match": r["match"],
                                                               "kind": r["kind"], "emojis": r["emojis"], "reply": r["reply"][:80]} for r in c["rules"]]})
        if what in ("panels", "tickets", "ticketpanels"):
            cog = bot.get_cog("Tickets")
            if not cog:
                raise ToolError("The Tickets module isn't loaded.")
            return dumps([{"id": k, "name": p.get("name"), "channel": (g.get_channel(int(p["channel"])).name if p.get("channel") and g.get_channel(int(p["channel"])) else None),
                           "buttons": [b.get("label") for b in p.get("buttons", [])]} for k, p in cog.cfg(g.id)["panels"].items()])
        if what == "giveaways":
            cog = bot.get_cog("Giveaways")
            if not cog:
                raise ToolError("The giveaway module isn't loaded.")
            return dumps([{"id": k, "prize": d["prize"], "status": d["status"], "entries": len(d["entries"]), "ends": int(d["end"])} for k, d in cog.g(g.id).items()][-15:])
        if what in ("rroles", "reactionroles"):
            cog = bot.get_cog("ReactionRoles")
            if not cog:
                raise ToolError("The reaction roles module isn't loaded.")
            return dumps([{"id": k, "name": p["name"], "mode": p["mode"], "roles": [g.get_role(int(i["role"])).name for i in p["items"] if g.get_role(int(i["role"]))]} for k, p in cog.g(g.id).items()])
        if what == "cases":
            Mo = bot.get_cog("Moderation")
            if not Mo:
                raise ToolError("The Moderation module isn't loaded.")
            return dumps([{"id": c["id"], "type": c["type"], "user": c["user"], "reason": str(c["reason"])[:60], "time": c["time"]} for c in Mo.store.guild(g.id)["cases"][-15:]])
        if what == "templates":
            return dumps([{"id": k, "name": v["name"]} for k, v in ctx.dash._tload().get(str(g.id), {}).items()])
        raise ToolError("what must be one of: autoreact, panels, giveaways, rroles, cases, templates.")


# ======================================================================== audit
_SEV = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}
_PRIVATE = re.compile(r"staff|mod|admin|log|private|internal|team|secret|owner|backend", re.I)
_INFO = re.compile(r"rule|announce|welcome|info|news|faq|role|update|changelog|verify", re.I)


@register
class Audit(Tool):
    name, sig, kind = "audit", "focus?", "read"
    doc = "automatic check of permissions, roles, channels and bot settings. focus = all|permissions|structure|settings"

    async def run(self, ctx, a):
        focus = norm(S(a, "focus", 20, "all")) or "all"
        g, F = ctx.guild, []
        ev = g.default_role
        me = g.me

        def add(sev, area, title, detail="", fix=""):
            F.append({"sev": sev, "area": area, "title": title, "detail": detail, "fix": fix})
        total = max(1, g.member_count or 1)
        want = focus in ("all", "permissions")
        if want:
            dang = _dang_labels(ev.permissions)
            if ev.permissions.administrator:
                add("critical", "permissions", "@everyone has Administrator", "Every member has full control of the server.", "Remove Administrator from @everyone.")
            elif dang:
                add("high", "permissions", "@everyone has powerful permissions", ", ".join(dang), "Remove these from @everyone and give them only to staff roles.")
            admins = [r for r in g.roles if r.permissions.administrator and not r.managed and not r.is_default()]
            for r in admins:
                m = len(r.members)
                if m > 5 or (m / total > 0.1 and total > 20):
                    add("high", "permissions", f"Administrator role '{r.name}' has {m} members", "Too many people with full control.", "Use a Moderator role with specific permissions instead.")
            if admins:
                add("info", "permissions", f"{len(admins)} role(s) have Administrator", ", ".join(f"{r.name} ({len(r.members)})" for r in admins[:8]))
            for r in g.roles:
                if r.is_default() or r.managed or r.permissions.administrator:
                    continue
                dl = _dang_labels(r.permissions)
                if dl and len(r.members) >= max(10, total * 0.2):
                    add("high", "permissions", f"'{r.name}' ({len(r.members)} members) can {', '.join(dl[:4])}", "A large group holds moderation-level permissions.")
            above = [r.name for r in g.roles if r > me.top_role and not r.managed and not r.is_default()]
            if above:
                add("info", "permissions", f"{len(above)} role(s) are above my role", ", ".join(above[:8]) + ". I can't manage them or their members.")
            if not me.guild_permissions.administrator:
                miss = [BP.label(n) for n in ("manage_roles", "manage_channels", "kick_members", "ban_members", "moderate_members", "manage_messages") if not getattr(me.guild_permissions, n)]
                if miss:
                    add("medium", "permissions", "I'm missing permissions", ", ".join(miss), "Give my role these permissions or Administrator.")
            risky_ow = set()
            for c in g.channels:
                for target, ow in c.overwrites.items():
                    allow, _ = ow.pair()
                    bad = [BP.label(n) for n, v in allow if v and n in ("manage_channels", "manage_roles", "manage_webhooks", "manage_messages", "mention_everyone")]
                    if bad and (target == ev or (isinstance(target, discord.Role) and len(target.members) >= total * 0.2 and total > 20)):
                        risky_ow.add(f"#{c.name}: {getattr(target, 'name', '?')} → {', '.join(bad)}")
            if risky_ow:
                add("high", "permissions", f"{len(risky_ow)} channel(s) give powerful permissions to a very large group", "; ".join(sorted(risky_ow)[:5]))
        if focus in ("all", "structure", "permissions"):
            leaks, writable, visible = [], [], 0
            for c in g.channels:
                if isinstance(c, discord.CategoryChannel):
                    continue
                p = c.permissions_for(ev)
                if p.view_channel:
                    visible += 1
                    if _PRIVATE.search(c.name):
                        leaks.append(c.name)
                    if _INFO.search(c.name) and not isinstance(c, discord.VoiceChannel) and p.send_messages:
                        writable.append(c.name)
            if leaks:
                add("high", "permissions", f"{len(leaks)} private-looking channel(s) are visible to everyone", ", ".join("#" + x for x in leaks[:8]), "Hide them from @everyone and allow only staff roles.")
            if writable:
                add("medium", "permissions", f"{len(writable)} info channel(s) let everyone post", ", ".join("#" + x for x in writable[:8]), "Make them read-only for @everyone.")
            for r in [r for r in g.roles if re.search(r"mute", r.name, re.I) and not r.is_default()]:
                gaps = [c.name for c in g.channels if not isinstance(c, discord.CategoryChannel) and c.permissions_for(ev).view_channel
                        and (c.permissions_for(r).send_messages if not isinstance(c, discord.VoiceChannel) else c.permissions_for(r).speak)]
                if gaps:
                    add("medium", "permissions", f"'{r.name}' can still talk in {len(gaps)} channel(s)", ", ".join("#" + x for x in gaps[:6]), "Deny sending/speaking for that role on every category.")
        if focus in ("all", "structure"):
            loose = [c.name for c in g.channels if not isinstance(c, discord.CategoryChannel) and c.category is None]
            if len(loose) > 3:
                add("low", "structure", f"{len(loose)} channels are not in a category", ", ".join("#" + x for x in loose[:8]), "Group them into categories.")
            empty = [c.name for c in g.categories if not c.channels]
            if empty:
                add("low", "structure", f"{len(empty)} empty categor{'y' if len(empty) == 1 else 'ies'}", ", ".join(empty[:8]), "Delete them or add channels.")
            big = [c.name for c in g.categories if len(c.channels) >= 45]
            if big:
                add("info", "structure", "Categories close to Discord's 50 channel limit", ", ".join(big))
            if getattr(g, "chunked", True):
                unused = [r.name for r in g.roles if not r.is_default() and not r.managed and not r.members and not any(r in c.overwrites for c in g.channels)]
                if unused:
                    add("low", "structure", f"{len(unused)} unused role(s)", ", ".join(unused[:10]), "Delete roles nobody has and no channel uses.")
            names = [norm(r.name) for r in g.roles if not r.is_default()]
            dups = {n for n in names if names.count(n) > 1}
            if dups:
                add("low", "structure", "Roles with the same name", ", ".join(sorted(dups)[:6]))
            unsynced = [c for c in g.channels if not isinstance(c, discord.CategoryChannel) and c.category and getattr(c, "permissions_synced", True) is False]
            if len(unsynced) >= 10:
                add("info", "structure", f"{len(unsynced)} channels have permissions different from their category")
        if focus in ("all", "settings"):
            try:
                if g.verification_level == discord.VerificationLevel.none:
                    add("medium", "settings", "Server verification level is None", "Anyone can join and post straight away.", "Raise it in Server Settings → Safety Setup.")
                if g.mfa_level == discord.MFALevel.disabled and any(r.permissions.administrator or r.permissions.ban_members for r in g.roles if not r.managed):
                    add("low", "settings", "2FA isn't required for moderators", "", "Enable 'Require 2FA for moderator actions' in Safety Setup.")
            except Exception:
                pass
            st = {n: (on, note) for n, on, note in feature_status(ctx)}
            if "Mod log" in st and not st["Mod log"][0]:
                add("medium", "settings", "No moderation log channel", "Actions like bans and kicks aren't being logged.", "Set a log channel in the Moderation tab.")
            if "AutoMod" in st and not st["AutoMod"][0]:
                add("medium", "settings", "AutoMod is completely off", "", "Turn on spam, duplicates, invites and mentions.")
            if "Welcome" in st and not st["Welcome"][0]:
                add("low", "settings", "Welcome messages are not active", "", "Pick a welcome channel.")
        F.sort(key=lambda x: _SEV[x["sev"]])
        counts = {s: sum(1 for x in F if x["sev"] == s) for s in _SEV}
        return dumps({"counts": counts, "findings": F[:40], "checked": {"roles": len(g.roles) - 1, "channels": len(g.channels)}}, 6000)


# ======================================================================== write tools
class W(Tool):
    kind = "write"


def _pair(ow):
    a, d = ow.pair()
    return [a.value, d.value]


def _from_pair(pair):
    return discord.PermissionOverwrite.from_pair(discord.Permissions(pair[0]), discord.Permissions(pair[1]))


def _mass_ping(*texts) -> bool:
    return bool(re.search(r"@everyone|@here|<@&\d+>", " ".join(str(t) for t in texts)))


async def run_checked(ctx, name, args):
    """Run another tool the way the agent would (used by server builds and follow-up steps)."""
    t = TOOLS[name]
    ctx.checking = False
    return await t.run(ctx, t.check(ctx, dict(args)))


@register
class SetSettings(W):
    name, sig = "set_settings", "section, values{key:value}"
    doc = "change dashboard settings (welcome, automod, leveling, tickets...). Channels/roles by name. Keys are listed under SETTINGS"

    def check(self, ctx, a):
        sec, _ = section_of(ctx, need(a, "section"))
        vals = a.get("values")
        if not isinstance(vals, dict) or not vals:
            raise ToolError("'values' must be an object such as {\"welcome_channel\": \"welcome\"}.")
        fields = {f["key"]: f for f in sec["fields"]}
        out = {}
        for k, v in vals.items():
            f = fields.get(k) or next((x for kk, x in fields.items() if norm(kk) == norm(k)), None)
            if f is None:
                raise ToolError(f"'{k}' is not a key of {sec['id']}. Valid keys: {', '.join(fields)}.")
            out[f["key"]] = v
        for k, v in out.items():
            ui = to_ui_value(ctx, fields[k], v)
            if ui == "__planned__":
                continue
            try:
                ctx.dash.from_ui(fields[k], ui, ctx.guild)
            except (ValueError, TypeError) as e:
                raise ToolError(str(e) or f"Invalid value for {k}.")
        return {"section": sec["id"], "values": out}

    def describe(self, ctx, a):
        sec, _ = section_of(ctx, a["section"])
        lab = {f["key"]: f["label"] for f in sec["fields"]}
        bits = [f"{lab[k]} → {', '.join(map(str, v)) if isinstance(v, list) else v}" for k, v in a["values"].items()]
        return f"Change {sec['title']} settings: " + "; ".join(bits)[:300]

    async def run(self, ctx, a):
        sec, cog = section_of(ctx, a["section"])
        fields = {f["key"]: f for f in sec["fields"]}
        ui = {k: to_ui_value(ctx, fields[k], v) for k, v in a["values"].items()}
        try:
            for k, v in ui.items():
                ctx.dash.from_ui(fields[k], v, ctx.guild)        # dry run, so a bad value can't leave half a change behind
            old = ctx.dash.read(sec, cog, ctx.guild)
            ctx.dash.write(sec, cog, ctx.guild, ui)
        except (ValueError, TypeError) as e:
            raise ToolError(str(e) or "That value isn't valid.")
        except KeyError:
            raise ToolError(f"The {sec['title']} settings aren't available in this version of the bot.")
        names = ", ".join(fields[k]["label"] for k in ui)
        return f"Updated {sec['title']}: {names}", {"op": "settings", "section": sec["id"], "values": {k: old[k] for k in ui}}


@register
class AutoReact(W):
    name = "autoreact"
    sig = "action, name?, triggers?[], kind?, emojis?[], reply?, match?, channels?[], cooldown?, enabled?"
    doc = ("Auto React rules. action: add | remove | enable | disable | module (enabled=true/false for the whole feature). "
           "kind: emoji|reply|both. match: word|contains|exact|starts")

    def _cog(self, ctx):
        cog = ctx.bot.get_cog("AutoReact")
        if not cog:
            raise ToolError("The Auto React module isn't loaded.")
        return cog

    def _find(self, cfg, ref):
        ref = str(ref)
        hits = [r for r in cfg["rules"] if r["id"] == ref or norm(r["name"]) == norm(ref) or any(norm(t) == norm(ref) for t in r["triggers"])]
        if len(hits) != 1:
            raise ToolError(f"{'No' if not hits else 'Several'} auto react rules match '{ref}'. Use the rule ID from data(autoreact).")
        return hits[0]

    def _payload(self, ctx, a):
        cog, act = self._cog(ctx), norm(S(a, "action"))
        cfg = cog.cfg(ctx.guild.id)
        rules = [dict(r) for r in cfg["rules"]]
        enabled = cfg["enabled"]
        if act == "module":
            enabled = Bo(a, "enabled", True)
        elif act == "add":
            trig = [str(x) for x in L(a, "triggers")]
            if not trig:
                raise ToolError("Give at least one trigger word or sentence in 'triggers'.")
            emojis = [str(x) for x in L(a, "emojis")]
            kind = S(a, "kind").lower() or ("both" if emojis and a.get("reply") else "emoji" if emojis else "reply")
            chans = []
            for c in L(a, "channels"):
                ch = ctx.channel(c, "text", planned_ok=True)
                if ch is not None:
                    chans.append(str(ch.id))
            rules.append({"id": "", "name": S(a, "name", 60) or trig[0][:40], "enabled": True, "triggers": trig, "match": S(a, "match").lower() or "word",
                          "kind": kind, "emojis": emojis, "reply": S(a, "reply", 2000), "reply_to": True, "channels": chans, "cooldown": I(a, "cooldown", 5, 0, 3600)})
        elif act in ("remove", "enable", "disable"):
            r = self._find(cfg, need(a, "name"))
            if act == "remove":
                rules = [x for x in rules if x["id"] != r["id"]]
            else:
                for x in rules:
                    if x["id"] == r["id"]:
                        x["enabled"] = act == "enable"
        else:
            raise ToolError("action must be add, remove, enable, disable or module.")
        return {"enabled": enabled, "rules": rules}

    def check(self, ctx, a):
        try:
            self._cog(ctx).sanitize(ctx.guild, self._payload(ctx, a))
        except (ValueError, TypeError, KeyError) as e:
            raise ToolError(str(e) or "Invalid rule.")
        return a

    def describe(self, ctx, a):
        act = norm(S(a, "action"))
        return {"add": f"Add an auto react rule for: {', '.join(map(str, L(a, 'triggers')))[:80]}", "module": f"Turn Auto React {'on' if Bo(a, 'enabled', True) else 'off'}"}.get(
            act, f"{act.capitalize()} auto react rule '{S(a, 'name')}'")

    async def run(self, ctx, a):
        import copy
        cog = self._cog(ctx)
        try:
            new = cog.sanitize(ctx.guild, self._payload(ctx, a))
        except (ValueError, TypeError, KeyError) as e:
            raise ToolError(str(e) or "Invalid rule.")
        old = copy.deepcopy(cog.cfg(ctx.guild.id))
        cog.data[str(ctx.guild.id)] = new
        cog.save()
        return self.describe(ctx, a) + " ✓", {"op": "autoreact", "old": old}


@register
class PostMessage(W):
    name = "post_message"
    sig = "channel, content?, title?, description?, color?, image?, footer?, embeds?[], buttons?[{label,url}], name?"
    doc = "send a message or embed as the bot (also saved in the dashboard's Messages tab so it can be edited later)"

    def _embeds(self, a):
        em = a.get("embeds") or ([a["embed"]] if isinstance(a.get("embed"), dict) else [])
        if not em and (a.get("title") or a.get("description")):
            em = [{k: a[k] for k in ("title", "description", "color", "image", "thumbnail", "footer", "author", "fields") if a.get(k) is not None}]
        out = []
        for e in em[:3]:
            e = dict(e)
            e["color"] = BP.hexcolor(BP.parse_color(e.get("color"), 0xE0222D))
            out.append(e)
        return out

    def check(self, ctx, a):
        ch = ctx.channel(need(a, "channel"), "text", planned_ok=True)
        em, content = self._embeds(a), S(a, "content", 2000)
        if not content and not em:
            raise ToolError("Give some 'content' or a 'title'/'description' for an embed.")
        if ch is not None and not ch.permissions_for(ctx.guild.me).send_messages:
            raise ToolError(f"I can't send messages in #{ch.name}. Check my permissions there.")
        try:
            ctx.dash.HELPERS["clean_tpl"]({"name": "x", "content": content, "embeds": em, "buttons": a.get("buttons") or []}, {})
        except (ValueError, TypeError, AttributeError) as e:
            raise ToolError(str(e))
        return a

    def risk(self, ctx, a):
        return "confirm" if _mass_ping(a.get("content"), json.dumps(self._embeds(a))) else "safe"

    def describe(self, ctx, a):
        txt = S(a, "title") or S(a, "content") or S(a, "description")
        return f"Post in #{S(a, 'channel').lstrip('#')}: “{txt[:70]}”" + (" (pings a group)" if self.risk(ctx, a) == "confirm" else "")

    async def run(self, ctx, a):
        H, g = ctx.dash.HELPERS, ctx.guild
        ch = ctx.channel(a["channel"], "text")
        em, content = self._embeds(a), S(a, "content", 2000)
        try:
            data = H["clean_tpl"]({"name": S(a, "name", 60) or (S(a, "title") or content or "Message")[:40], "content": content, "embeds": em, "buttons": a.get("buttons") or []}, {})
        except (ValueError, TypeError, AttributeError) as e:
            raise ToolError(str(e))
        c, embeds, view = H["tpl_msg"](data)
        mentions = discord.AllowedMentions.all() if _mass_ping(content, json.dumps(em)) else discord.AllowedMentions(everyone=False, roles=False, users=True)
        try:
            msg = await ch.send(content=c, embeds=embeds, allowed_mentions=mentions, **({"view": view} if data["buttons"] else {}))
        except discord.HTTPException:
            raise ToolError("Discord rejected the message. Check the links, emoji and my permissions in that channel.")
        data["channel"], data["message_id"] = ch.id, msg.id
        store = ctx.dash._tload()
        tid = "t" + secrets.token_hex(3)
        store.setdefault(str(g.id), {})[tid] = data
        ctx.dash._tsave(store)
        return f"Posted in #{ch.name}", {"op": "message", "channel": ch.id, "message": msg.id, "tpl": tid, "gid": str(g.id)}


@register
class TicketPanel(W):
    name = "ticket_panel"
    sig = "channel, title?, description?, button?, color?, category?, support_roles?[], log_channel?, max_open?, questions?[{label}]"
    doc = "post a ticket panel (a button members press to open a private ticket)"

    def _data(self, ctx, a, soft):
        g = ctx.guild
        res = lambda ref, kind: ctx.channel(ref, kind, planned_ok=soft)
        d = {"name": S(a, "name", 60) or S(a, "title", 60) or "Support", "embed_title": S(a, "title", 200) or "Need help?",
             "embed_description": S(a, "description", 2000) or "Press the button below to open a ticket.",
             "embed_color": BP.hexcolor(BP.parse_color(a.get("color"), 0xE0222D)), "max_open": I(a, "max_open", 1, 1, 10), "ticket_message": "",
             "buttons": [{"label": S(a, "button", 80) or "Open Ticket", "emoji": S(a, "emoji", 32) or "🎫", "style": "primary",
                          "form_enabled": bool(a.get("questions")), "form_title": "Open a ticket",
                          "questions": [{"label": S(q.get("label") if isinstance(q, dict) else q, 45), "style": "paragraph", "required": True, "placeholder": "", "max_length": 500}
                                        for q in (a.get("questions") or [])[:5]]}]}
        if a.get("category"):
            c = res(a["category"], "category")
            if c is not None:
                d["category"] = str(c.id)
        if a.get("log_channel"):
            c = res(a["log_channel"], "text")
            if c is not None:
                d["log_channel"] = str(c.id)
        roles = [ctx.role(x, planned_ok=soft) for x in L(a, "support_roles")]
        if any(roles):
            d["support_roles"] = [str(r.id) for r in roles if r]
        return d

    def check(self, ctx, a):
        if ctx.bot.get_cog("Tickets") is None:
            raise ToolError("The Tickets module isn't loaded.")
        ch = ctx.channel(need(a, "channel"), "text", planned_ok=True)
        try:
            ctx.dash.HELPERS["clean_panel"](ctx.guild, self._data(ctx, a, True), {})
        except (ValueError, TypeError, AttributeError) as e:
            raise ToolError(str(e))
        return a

    def describe(self, ctx, a):
        return f"Post a ticket panel ‘{S(a, 'title') or 'Need help?'}’ in #{S(a, 'channel').lstrip('#')}"

    async def run(self, ctx, a):
        H, g = ctx.dash.HELPERS, ctx.guild
        T, ch = ctx.bot.get_cog("Tickets"), ctx.channel(a["channel"], "text")
        try:
            data = H["clean_panel"](g, self._data(ctx, a, False), {})
        except (ValueError, TypeError, AttributeError) as e:
            raise ToolError(str(e))
        pid = "p" + secrets.token_hex(3)
        emb, view = H["panel_msg"](pid, data)
        try:
            msg = await ch.send(embed=emb, view=view)
        except discord.HTTPException:
            raise ToolError(f"I can't post in #{ch.name}. Check my permissions there.")
        data["channel"], data["message_id"] = ch.id, msg.id
        T.cfg(g.id)["panels"][pid] = data
        T.save()
        return f"Posted a ticket panel in #{ch.name}", {"op": "panel", "kind": "ticket", "pid": pid, "channel": ch.id, "message": msg.id}


@register
class ReactionRoles(W):
    name = "reaction_roles"
    sig = "channel, items[{role,emoji?,label?}], mode?(buttons|dropdown|reactions), title?, description?, unique?, color?"
    doc = "post a role picker members use to give themselves roles"

    def _data(self, ctx, a, soft):
        items = a.get("items")
        if not isinstance(items, list) or not items:
            raise ToolError("'items' needs at least one {role, emoji, label}.")
        out = []
        for it in items[:25]:
            it = it if isinstance(it, dict) else {"role": it}
            r = ctx.role(need(it, "role"), planned_ok=soft)
            if r is None:
                continue
            ctx.role_ok(r, "hand out")
            out.append({"role": str(r.id), "emoji": S(it, "emoji", 64), "label": S(it, "label", 80), "description": S(it, "description", 100)})
        mode = S(a, "mode").lower() if S(a, "mode").lower() in ("buttons", "dropdown", "reactions") else "buttons"
        return {"name": S(a, "name", 60) or S(a, "title", 60) or "Roles", "mode": mode, "title": S(a, "title", 200) or "Pick your roles",
                "description": S(a, "description", 2000) or "Choose the roles you want.", "color": BP.hexcolor(BP.parse_color(a.get("color"), 0xE0222D)),
                "unique": Bo(a, "unique"), "items": out}

    def check(self, ctx, a):
        if ctx.bot.get_cog("ReactionRoles") is None:
            raise ToolError("The reaction roles module isn't loaded.")
        ctx.channel(need(a, "channel"), "text", planned_ok=True)
        d = self._data(ctx, a, True)
        if d["items"]:
            try:
                ctx.dash.HELPERS["clean_rr"](ctx.guild, d, {}, ctx.uid)
            except (ValueError, TypeError, AttributeError) as e:
                raise ToolError(str(e))
        return a

    def risk(self, ctx, a):
        for it in a.get("items") or []:
            try:
                r = ctx.role((it if isinstance(it, dict) else {"role": it}).get("role"))
                if any(n in BP.DANGEROUS for n, v in r.permissions if v):
                    return "confirm"
            except ToolError:
                pass
        return "safe"

    def describe(self, ctx, a):
        return f"Post a role picker with {len(a.get('items') or [])} role(s) in #{S(a, 'channel').lstrip('#')}"

    async def run(self, ctx, a):
        H, g = ctx.dash.HELPERS, ctx.guild
        cog, ch = ctx.bot.get_cog("ReactionRoles"), ctx.channel(a["channel"], "text")
        try:
            data = H["clean_rr"](g, self._data(ctx, a, False), {}, ctx.uid)
        except (ValueError, TypeError, AttributeError) as e:
            raise ToolError(str(e))
        pid = "r" + secrets.token_hex(3)
        cog.g(g.id)[pid] = data
        cog.save()
        try:
            await cog.publish(g, pid, data, ch)
        except discord.HTTPException:
            cog.g(g.id).pop(pid, None)
            cog.save()
            raise ToolError("Discord rejected the message. Check the emoji and my permissions in that channel.")
        return f"Posted a role picker in #{ch.name}", {"op": "panel", "kind": "rr", "pid": pid, "channel": ch.id, "message": data.get("message_id")}


def parse_duration(v) -> int:
    """'2h', '30 min', '1d', 90 -> seconds (a bare number means minutes)."""
    s = str(v or "").strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*([a-z]*)", s)
    if not m:
        raise ToolError("Duration like 30m, 2h or 1d, please.")
    n, u = float(m.group(1)), m.group(2)
    mult = 86400 if u.startswith("d") else 3600 if u.startswith("h") else 60
    return int(n * mult)


@register
class Giveaway(W):
    name, sig = "giveaway", "channel, prize, duration (30m / 2h / 1d), winners?, role?, description?"
    doc = "start a giveaway members enter with a button"

    def check(self, ctx, a):
        if ctx.bot.get_cog("Giveaways") is None:
            raise ToolError("The giveaway module isn't loaded.")
        ctx.channel(need(a, "channel"), "text", planned_ok=True)
        need(a, "prize")
        secs = parse_duration(a.get("duration") or a.get("minutes"))
        if not 60 <= secs <= 30 * 86400:
            raise ToolError("A giveaway must last between 1 minute and 30 days.")
        if a.get("role"):
            ctx.role(a["role"], planned_ok=True)
        return a

    def describe(self, ctx, a):
        return f"Start a giveaway for ‘{S(a, 'prize', 80)}’ in #{S(a, 'channel').lstrip('#')} ({S(a, 'duration')})"

    async def run(self, ctx, a):
        cog, ch = ctx.bot.get_cog("Giveaways"), ctx.channel(a["channel"], "text")
        role = ctx.role(a["role"]).id if a.get("role") else None
        try:
            k = await cog.start(ctx.guild, ch, ctx.uid, S(a, "prize", 200), S(a, "description", 1000), I(a, "winners", 1, 1, 20), parse_duration(a.get("duration") or a.get("minutes")), role)
        except discord.HTTPException:
            raise ToolError(f"I can't post in #{ch.name}. Check my permissions there.")
        return f"Started the giveaway for {S(a, 'prize', 80)} in #{ch.name}", {"op": "giveaway", "id": k}


# ---------------------------------------------------------------- channels
def _view_overwrites(ctx, roles, readonly):
    ow = {}
    if roles:
        ow[ctx.guild.default_role] = discord.PermissionOverwrite(view_channel=False)
        for r in roles:
            ow[r] = discord.PermissionOverwrite(view_channel=True)
    if readonly:
        cur = ow.get(ctx.guild.default_role) or discord.PermissionOverwrite()
        cur.update(send_messages=False)
        ow[ctx.guild.default_role] = cur
    return ow


@register
class CreateChannel(W):
    name = "create_channel"
    sig = "name, type?(text|voice|announcement), category?, topic?, private_to?[roles], readonly?, slowmode?, limit?, nsfw?"
    doc = "create one channel (private_to = only those roles + admins can see it)"

    def check(self, ctx, a):
        ctx.require("manage_channels", "create channels")
        ctx.bot_require("manage_channels", "create channels")
        ctx.checking = True
        if a.get("category"):
            ctx.channel(a["category"], "category", planned_ok=True)
        for r in L(a, "private_to"):
            ctx.role(r, planned_ok=True)
        ctx.planned["channel"].add(norm(need(a, "name")))
        if len(ctx.guild.channels) >= 500:
            raise ToolError("This server is at Discord's 500 channel limit.")
        return a

    def describe(self, ctx, a):
        return f"Create {S(a, 'type') or 'text'} channel {S(a, 'name')}" + (f" in {S(a, 'category')}" if a.get("category") else "") + (" (private)" if a.get("private_to") else "")

    async def run(self, ctx, a):
        g = ctx.guild
        cat = ctx.channel(a["category"], "category") if a.get("category") else None
        roles = [ctx.role(r) for r in L(a, "private_to")]
        kind = norm(S(a, "type")) or "text"
        ow = dict(cat.overwrites) if cat else {}
        ow.update(_view_overwrites(ctx, roles, Bo(a, "readonly")))
        kw = {"category": cat, "reason": ctx.reason}
        if ow:
            kw["overwrites"] = ow
        try:
            if kind in ("voice", "vc"):
                ch = await g.create_voice_channel(BP.clean_name(a["name"]), user_limit=I(a, "limit", 0, 0, 99), **kw)
            else:
                extra = {"news": True} if kind in ("announcement", "news") and "COMMUNITY" in (g.features or []) else {}
                ch = await g.create_text_channel(BP.slug_text(a["name"]), topic=S(a, "topic", 1000) or None, slowmode_delay=I(a, "slowmode", 0, 0, 21600), nsfw=Bo(a, "nsfw"), **extra, **kw)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        ctx.known_channels[norm(ch.name)] = ch
        return f"Created #{ch.name}", {"op": "delete", "items": [["channel", ch.id, ch.name]]}


@register
class CreateCategory(W):
    name, sig = "create_category", "name, private_to?[roles]"
    doc = "create a category (private_to = only those roles + admins can see it)"

    def check(self, ctx, a):
        ctx.require("manage_channels", "create categories")
        ctx.bot_require("manage_channels", "create categories")
        ctx.checking = True
        for r in L(a, "private_to"):
            ctx.role(r, planned_ok=True)
        ctx.planned["category"].add(norm(need(a, "name")))
        return a

    def describe(self, ctx, a):
        return f"Create category {S(a, 'name')}" + (" (private)" if a.get("private_to") else "")

    async def run(self, ctx, a):
        ow = _view_overwrites(ctx, [ctx.role(r) for r in L(a, "private_to")], False)
        try:
            c = await ctx.guild.create_category(BP.clean_name(a["name"]), **({"overwrites": ow} if ow else {}), reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        ctx.known_channels[norm(c.name)] = c
        return f"Created category {c.name}", {"op": "delete", "items": [["channel", c.id, c.name]]}


@register
class EditChannel(W):
    name = "edit_channel"
    sig = "channel, name?, topic?, category?, slowmode?, nsfw?, limit?"
    doc = "rename or change a channel/category (category: a name, or 'none' to remove it from its category)"

    def check(self, ctx, a):
        ctx.require("manage_channels", "edit channels")
        ctx.bot_require("manage_channels", "edit channels")
        ctx.checking = True
        ctx.channel(need(a, "channel"), "any", planned_ok=True)
        if a.get("category") and norm(a["category"]) not in ("none", "nocategory"):
            ctx.channel(a["category"], "category", planned_ok=True)
        if not any(k in a for k in ("name", "topic", "category", "slowmode", "nsfw", "limit")):
            raise ToolError("Say what to change: name, topic, category, slowmode, nsfw or limit.")
        return a

    def describe(self, ctx, a):
        ch = [f"{k} → {a[k]}" for k in ("name", "topic", "category", "slowmode", "nsfw", "limit") if k in a]
        return f"Edit {S(a, 'channel')}: " + ", ".join(ch)[:200]

    async def run(self, ctx, a):
        ch = ctx.channel(a["channel"], "any")
        kw, old = {}, {}
        isvoice, iscat = isinstance(ch, discord.VoiceChannel), isinstance(ch, discord.CategoryChannel)
        if "name" in a:
            kw["name"] = BP.clean_name(a["name"]) if (isvoice or iscat) else BP.slug_text(a["name"])
            old["name"] = ch.name
        if "topic" in a and hasattr(ch, "topic"):
            kw["topic"] = S(a, "topic", 1000) or None
            old["topic"] = ch.topic
        if "slowmode" in a and hasattr(ch, "slowmode_delay"):
            kw["slowmode_delay"] = I(a, "slowmode", 0, 0, 21600)
            old["slowmode_delay"] = ch.slowmode_delay
        if "nsfw" in a and hasattr(ch, "nsfw"):
            kw["nsfw"] = Bo(a, "nsfw")
            old["nsfw"] = ch.nsfw
        if "limit" in a and isvoice:
            kw["user_limit"] = I(a, "limit", 0, 0, 99)
            old["user_limit"] = ch.user_limit
        if "category" in a and not iscat:
            old["category"] = ch.category_id
            kw["category"] = None if norm(a["category"]) in ("none", "nocategory") else ctx.channel(a["category"], "category")
        if not kw:
            raise ToolError("Nothing to change for that kind of channel.")
        try:
            await ch.edit(reason=ctx.reason, **kw)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"Edited {ch.name}", {"op": "edit_channel", "channel": ch.id, "old": old}


@register
class DeleteChannel(W):
    name, sig = "delete_channel", "channel, with_channels? (for a category: also delete everything inside)"
    doc = "delete a channel or category (cannot be undone)"

    def check(self, ctx, a):
        ctx.require("manage_channels", "delete channels")
        ctx.bot_require("manage_channels", "delete channels")
        ctx.checking = True
        ctx.channel(need(a, "channel"), "any", planned_ok=True)
        return a

    def risk(self, ctx, a):
        return "confirm"

    def describe(self, ctx, a):
        try:
            ch = ctx.channel(a["channel"], "any")
            extra = f" and its {len(ch.channels)} channel(s)" if isinstance(ch, discord.CategoryChannel) and Bo(a, "with_channels") else ""
            return f"Delete {'category' if isinstance(ch, discord.CategoryChannel) else 'channel'} {ch.name}{extra} (cannot be undone)"
        except ToolError:
            return f"Delete {S(a, 'channel')}"

    async def run(self, ctx, a):
        ch = ctx.channel(a["channel"], "any")
        n = 0
        try:
            if isinstance(ch, discord.CategoryChannel) and Bo(a, "with_channels"):
                for c in list(ch.channels):
                    await c.delete(reason=ctx.reason)
                    n += 1
            await ch.delete(reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"Deleted {ch.name}" + (f" and {n} channel(s)" if n else ""), None


def _flag_list(a, k):
    names = L(a, k)
    if BP.bad_flags(names):
        raise ToolError(f"Unknown permission(s): {', '.join(BP.bad_flags(names))}. Examples: view_channel, send_messages, add_reactions, connect, speak, manage_messages.")
    return BP.flags(names)


@register
class ChannelPerms(W):
    name = "channel_perms"
    sig = "channel, who (role, member or 'everyone'), allow?[], deny?[], reset_perms?[], clear?"
    doc = "change who can do what in a channel/category (permission overwrite). clear=true removes that overwrite"

    def _who(self, ctx, ref):
        try:
            return ctx.role(ref, allow_default=True)
        except ToolError:
            try:
                return ctx.member(ref)
            except ToolError:
                raise ToolError(f"'{ref}' is neither a role nor a member.")

    def check(self, ctx, a):
        ctx.require("manage_roles", "change permissions")
        ctx.bot_require("manage_roles", "change permissions")
        ctx.checking = True
        ctx.channel(need(a, "channel"), "any", planned_ok=True)
        need(a, "who")
        allow = _flag_list(a, "allow")
        _flag_list(a, "deny")
        _flag_list(a, "reset_perms")
        if not (allow or L(a, "deny") or L(a, "reset_perms") or Bo(a, "clear")):
            raise ToolError("Give allow, deny, reset_perms or clear=true.")
        ctx.grantable(allow)
        return a

    def risk(self, ctx, a):
        return "confirm"

    def describe(self, ctx, a):
        bits = []
        if Bo(a, "clear"):
            bits.append("remove its overwrite")
        if L(a, "allow"):
            bits.append("allow " + ", ".join(L(a, "allow")))
        if L(a, "deny"):
            bits.append("deny " + ", ".join(L(a, "deny")))
        if L(a, "reset_perms"):
            bits.append("reset " + ", ".join(L(a, "reset_perms")))
        return f"In {S(a, 'channel')}, for {S(a, 'who')}: " + "; ".join(bits)

    async def run(self, ctx, a):
        ch, who = ctx.channel(a["channel"], "any"), self._who(ctx, a["who"])
        cur = ch.overwrites_for(who)
        old = _pair(cur)
        if Bo(a, "clear"):
            new = None
        else:
            new = _from_pair(old)
            new.update(**{f: True for f in _flag_list(a, "allow")}, **{f: False for f in _flag_list(a, "deny")}, **{f: None for f in _flag_list(a, "reset_perms")})
            if new.is_empty():
                new = None
        try:
            await ch.set_permissions(who, overwrite=new, reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"Updated permissions for {getattr(who, 'name', who)} in {ch.name}", {"op": "overwrite", "channel": ch.id, "who": who.id, "old": old}


@register
class LockChannel(W):
    name, sig = "lock_channel", "channel, locked? (default true)"
    doc = "stop @everyone from writing (or joining voice) in a channel, or unlock it again"

    def check(self, ctx, a):
        ctx.require("manage_channels", "lock channels")
        ctx.bot_require("manage_roles", "lock channels")
        ctx.checking = True
        ctx.channel(need(a, "channel"), "chat", planned_ok=True)
        return a

    def describe(self, ctx, a):
        return f"{'Lock' if Bo(a, 'locked', True) else 'Unlock'} {S(a, 'channel')}"

    async def run(self, ctx, a):
        ch, ev = ctx.channel(a["channel"], "chat"), ctx.guild.default_role
        lock = Bo(a, "locked", True)
        old = _pair(ch.overwrites_for(ev))
        new = _from_pair(old)
        keys = ("connect",) if isinstance(ch, discord.VoiceChannel) else ("send_messages", "send_messages_in_threads", "create_public_threads")
        new.update(**{k: (False if lock else None) for k in keys})
        try:
            await ch.set_permissions(ev, overwrite=None if new.is_empty() else new, reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"{'Locked' if lock else 'Unlocked'} {ch.name}", {"op": "overwrite", "channel": ch.id, "who": ev.id, "old": old}


# ---------------------------------------------------------------- roles & members
@register
class CreateRole(W):
    name, sig = "create_role", "name, color?, perms?[], hoist?, mentionable?"
    doc = "create a role (perms like kick_members, manage_messages; none = no special permissions)"

    def check(self, ctx, a):
        ctx.require("manage_roles", "create roles")
        ctx.bot_require("manage_roles", "create roles")
        perms = _flag_list(a, "perms")
        ctx.grantable(perms)
        ctx.planned["role"].add(norm(need(a, "name")))
        if len(ctx.guild.roles) >= 250:
            raise ToolError("This server is at Discord's 250 role limit.")
        return a

    def risk(self, ctx, a):
        return "confirm" if any(BP.is_dangerous(f) for f in _flag_list(a, "perms")) else "safe"

    def describe(self, ctx, a):
        p = _flag_list(a, "perms")
        return f"Create role {S(a, 'name')}" + (f" with {', '.join(BP.label(f) for f in p[:6])}" if p else "")

    async def run(self, ctx, a):
        try:
            r = await ctx.guild.create_role(name=BP.clean_name(a["name"], 100), permissions=discord.Permissions(**{f: True for f in _flag_list(a, "perms")}),
                                            colour=discord.Colour(BP.parse_color(a.get("color"))), hoist=Bo(a, "hoist"), mentionable=Bo(a, "mentionable"), reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        ctx.known_roles[norm(r.name)] = r
        return f"Created role {r.name}", {"op": "delete", "items": [["role", r.id, r.name]]}


@register
class EditRole(W):
    name, sig = "edit_role", "role, name?, color?, add_perms?[], remove_perms?[], hoist?, mentionable?"
    doc = "rename/recolour a role or change its permissions"

    def check(self, ctx, a):
        ctx.require("manage_roles", "edit roles")
        ctx.bot_require("manage_roles", "edit roles")
        ctx.checking = True
        r = ctx.role(need(a, "role"), planned_ok=True)
        if r is not None:
            ctx.role_ok(r, "edit")
        add = _flag_list(a, "add_perms")
        _flag_list(a, "remove_perms")
        ctx.grantable(add)
        if not any(k in a for k in ("name", "color", "add_perms", "remove_perms", "hoist", "mentionable")):
            raise ToolError("Say what to change.")
        return a

    def risk(self, ctx, a):
        return "confirm" if (L(a, "add_perms") or L(a, "remove_perms")) else "safe"

    def describe(self, ctx, a):
        bits = [f"{k} → {a[k]}" for k in ("name", "color", "hoist", "mentionable") if k in a]
        if L(a, "add_perms"):
            bits.append("add " + ", ".join(L(a, "add_perms")))
        if L(a, "remove_perms"):
            bits.append("remove " + ", ".join(L(a, "remove_perms")))
        return f"Edit role {S(a, 'role')}: " + ", ".join(bits)

    async def run(self, ctx, a):
        r = ctx.role(a["role"])
        ctx.role_ok(r, "edit")
        kw = {}
        old = {"name": r.name, "colour": r.colour.value, "hoist": r.hoist, "mentionable": r.mentionable, "permissions": r.permissions.value}
        if "name" in a:
            kw["name"] = BP.clean_name(a["name"], 100)
        if "color" in a:
            kw["colour"] = discord.Colour(BP.parse_color(a["color"]))
        if "hoist" in a:
            kw["hoist"] = Bo(a, "hoist")
        if "mentionable" in a:
            kw["mentionable"] = Bo(a, "mentionable")
        if L(a, "add_perms") or L(a, "remove_perms"):
            p = discord.Permissions(r.permissions.value)
            p.update(**{f: True for f in _flag_list(a, "add_perms")}, **{f: False for f in _flag_list(a, "remove_perms")})
            kw["permissions"] = p
        try:
            await r.edit(reason=ctx.reason, **kw)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"Edited role {r.name}", {"op": "edit_role", "role": r.id, "old": old}


@register
class DeleteRole(W):
    name, sig = "delete_role", "role"
    doc = "delete a role (cannot be undone)"

    def check(self, ctx, a):
        ctx.require("manage_roles", "delete roles")
        ctx.bot_require("manage_roles", "delete roles")
        ctx.checking = True
        r = ctx.role(need(a, "role"), planned_ok=True)
        if r is not None:
            ctx.role_ok(r, "delete")
        return a

    def risk(self, ctx, a):
        return "confirm"

    def describe(self, ctx, a):
        return f"Delete role {S(a, 'role')} (cannot be undone)"

    async def run(self, ctx, a):
        r = ctx.role(a["role"])
        ctx.role_ok(r, "delete")
        try:
            await r.delete(reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"Deleted role {r.name}", None


@register
class MemberRole(W):
    name, sig = "member_role", "member, role, action (add|remove)"
    doc = "give a role to a member or take it away"

    def check(self, ctx, a):
        ctx.require("manage_roles", "give or remove roles")
        ctx.bot_require("manage_roles", "give or remove roles")
        if norm(S(a, "action")) not in ("add", "remove", "give", "take"):
            raise ToolError("action must be add or remove.")
        ctx.member(need(a, "member"))
        ctx.checking = True
        r = ctx.role(need(a, "role"), planned_ok=True)
        if r is not None:
            ctx.role_ok(r, "give or remove")
        return a

    def risk(self, ctx, a):
        try:
            r = ctx.role(a["role"])
            return "confirm" if any(n in BP.DANGEROUS for n, v in r.permissions if v) else "safe"
        except ToolError:
            return "safe"

    def describe(self, ctx, a):
        add = norm(S(a, "action")) in ("add", "give")
        return f"{'Give' if add else 'Remove'} role {S(a, 'role')} {'to' if add else 'from'} {S(a, 'member')}"

    async def run(self, ctx, a):
        m, r = ctx.member(a["member"]), ctx.role(a["role"])
        ctx.role_ok(r, "give or remove")
        add = norm(S(a, "action")) in ("add", "give")
        if (r in m.roles) == add:
            return f"{m.display_name} {'already has' if add else 'doesn’t have'} {r.name}", None
        try:
            await (m.add_roles(r, reason=ctx.reason) if add else m.remove_roles(r, reason=ctx.reason))
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"{'Gave' if add else 'Removed'} {r.name} {'to' if add else 'from'} {m.display_name}", {"op": "member_role", "member": m.id, "role": r.id, "added": add}


@register
class Nickname(W):
    name, sig = "nickname", "member, nick (empty to reset)"
    doc = "change a member's nickname"

    def check(self, ctx, a):
        ctx.require("manage_nicknames", "change nicknames")
        ctx.bot_require("manage_nicknames", "change nicknames")
        ctx.member(need(a, "member"))
        return a

    def describe(self, ctx, a):
        return f"Set {S(a, 'member')}'s nickname to “{S(a, 'nick', 32) or 'default'}”"

    async def run(self, ctx, a):
        m = ctx.member(a["member"])
        ctx.member_ok(m, "rename") if m.id != ctx.uid else None
        old = m.nick
        try:
            await m.edit(nick=S(a, "nick", 32) or None, reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        return f"Changed {m.name}'s nickname", {"op": "nick", "member": m.id, "old": old}


@register
class Moderate(W):
    name = "moderate"
    sig = "action (kick|ban|unban|timeout|untimeout), member (name or ID), reason?, minutes? (timeout), delete_days? (ban)"
    doc = "moderation actions. They are logged as cases in the dashboard"

    PERM = {"kick": "kick_members", "ban": "ban_members", "unban": "ban_members", "timeout": "moderate_members", "untimeout": "moderate_members"}

    def check(self, ctx, a):
        act = norm(S(a, "action"))
        if act not in self.PERM:
            raise ToolError("action must be kick, ban, unban, timeout or untimeout.")
        ctx.require(self.PERM[act], f"{act} members")
        ctx.bot_require(self.PERM[act], f"{act} members")
        ref = need(a, "member")
        if act == "unban":
            if not re.search(r"\d{15,25}", str(ref)):
                raise ToolError("To unban, give the user's ID.")
        elif act == "ban" and re.fullmatch(r"\d{15,25}", str(ref).strip()) and not ctx.guild.get_member(int(ref)):
            pass                                                       # banning someone who already left, by ID
        else:
            ctx.member_ok(ctx.member(ref), act)
        if act == "timeout" and not 1 <= I(a, "minutes", 0, 0, 10 ** 6) <= 40320:
            raise ToolError("timeout needs 'minutes' between 1 and 40320 (28 days).")
        return a

    def risk(self, ctx, a):
        return "confirm"

    def describe(self, ctx, a):
        act = norm(S(a, "action"))
        extra = f" for {S(a, 'minutes')} minutes" if act == "timeout" else ""
        return f"{act.capitalize()} {S(a, 'member')}{extra}" + (f" — {S(a, 'reason', 80)}" if a.get("reason") else "")

    async def run(self, ctx, a):
        g, act = ctx.guild, norm(S(a, "action"))
        reason = S(a, "reason", 300) or "No reason provided"
        full = f"{ctx.uname} (via Spidey AI): {reason}"[:480]
        Mo = ctx.bot.get_cog("Moderation")
        ref = str(a["member"]).strip()
        try:
            if act == "unban":
                uid = int(re.search(r"\d{15,25}", ref).group())
                await g.unban(discord.Object(id=uid), reason=full)
                await self._case(Mo, g, "unban", uid, ctx, reason)
                return f"Unbanned {uid}", None
            if act == "ban" and re.fullmatch(r"\d{15,25}", ref) and not g.get_member(int(ref)):
                uid = int(ref)
                await g.ban(discord.Object(id=uid), reason=full, delete_message_seconds=0)
                await self._case(Mo, g, "ban", uid, ctx, reason)
                return f"Banned {uid}", {"op": "unban", "user": uid}
            m = ctx.member(ref)
            ctx.member_ok(m, act)
            if act == "kick":
                if Mo:
                    await Mo.dm(m, "You were kicked 🥾", g, reason)
                await m.kick(reason=full)
                await self._case(Mo, g, "kick", m.id, ctx, reason)
                return f"Kicked {m.display_name}", None
            if act == "ban":
                if Mo:
                    await Mo.dm(m, "You were banned 🔨", g, reason)
                await g.ban(m, reason=full, delete_message_seconds=I(a, "delete_days", 0, 0, 7) * 86400)
                await self._case(Mo, g, "ban", m.id, ctx, reason)
                return f"Banned {m.display_name}", {"op": "unban", "user": m.id}
            if act == "timeout":
                mins = I(a, "minutes", 0, 1, 40320)
                await m.timeout(timedelta(minutes=mins), reason=full)
                await self._case(Mo, g, "mute", m.id, ctx, reason, active=True)
                return f"Timed out {m.display_name} for {mins} min", {"op": "untimeout", "member": m.id}
            await m.timeout(None, reason=full)
            await self._case(Mo, g, "unmute", m.id, ctx, reason)
            return f"Removed the timeout from {m.display_name}", None
        except discord.NotFound:
            raise ToolError("That user wasn't found (or isn't banned).")
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")

    async def _case(self, Mo, g, kind, uid, ctx, reason, active=False):
        if Mo:
            try:
                await Mo.record(g, kind, uid, ctx.uid, reason, active=active)
            except Exception:
                pass


@register
class Purge(W):
    name, sig = "purge", "channel, count (1-100), member?"
    doc = "bulk-delete recent messages (optionally only one member's)"

    def check(self, ctx, a):
        ctx.require("manage_messages", "delete messages")
        ctx.bot_require("manage_messages", "delete messages")
        ctx.channel(need(a, "channel"), "text")
        if a.get("member"):
            ctx.member(a["member"])
        return a

    def risk(self, ctx, a):
        return "confirm"

    def describe(self, ctx, a):
        return f"Delete the last {I(a, 'count', 10, 1, 100)} message(s) in #{S(a, 'channel').lstrip('#')}" + (f" from {S(a, 'member')}" if a.get("member") else "")

    async def run(self, ctx, a):
        ch = ctx.channel(a["channel"], "text")
        m = ctx.member(a["member"]) if a.get("member") else None
        try:
            gone = await ch.purge(limit=I(a, "count", 10, 1, 100), check=(lambda x: x.author.id == m.id) if m else None, reason=ctx.reason)
        except discord.HTTPException as e:
            raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
        Mo = ctx.bot.get_cog("Moderation")
        if Mo:
            try:
                await Mo.record(ctx.guild, "purge", m.id if m else ctx.uid, ctx.uid, f"Purged {len(gone)} message(s) in #{ch.name} (Spidey AI)")
            except Exception:
                pass
        return f"Deleted {len(gone)} message(s) in #{ch.name}", None


# ---------------------------------------------------------------- whole servers
class BuildHooks:
    """Lets the builder reuse the normal tools for settings and follow-up steps."""

    def __init__(self, ctx):
        self.ctx = ctx

    def learn(self, roles, channels):
        for r in roles:
            self.ctx.known_roles[norm(r.name)] = r
        for c in channels:
            self.ctx.known_channels[norm(c.name)] = c

    async def settings(self, sec, vals):
        return await run_checked(self.ctx, "set_settings", {"section": sec, "values": vals})

    async def tool(self, name, args):
        return await run_checked(self.ctx, name, args)


@register
class BuildServer(W):
    name = "build_server"
    sig = "template?, blueprint?, verification?, style?, ip?, version?, title?, add_roles?[], add_categories?[], remove?[], rename?{}, configure?"
    doc = ("design a whole server (roles, categories, channels, permissions, welcome/rules posts, dashboard settings). "
           "ALWAYS shown as a preview the admin must confirm. Templates: " + ", ".join(BP.template_names()) + ". "
           "Or send a full blueprint (format below)")

    def check(self, ctx, a):
        import copy
        if not ctx.is_admin:
            raise ToolError("Only a server Administrator (or the owner) can build a whole server.")
        if "plan" in a and not a.get("template") and not a.get("blueprint"):
            return a                                          # already normalised (re-check when the admin presses Apply)
        try:
            if isinstance(a.get("blueprint"), dict):
                bp = copy.deepcopy(a["blueprint"])
            elif a.get("template"):
                bp = BP.get_template(a["template"], {"verification": a.get("verification"), "ip": a.get("ip"), "version": a.get("version")})
                BP.apply_tweaks(bp, a)
            else:
                raise ToolError("Give a 'template' (" + ", ".join(BP.template_names()) + ") or a full 'blueprint'.")
            for k in ("verification", "style", "title", "configure"):
                if a.get(k) is not None:
                    bp[k] = a[k]
            plan, warnings = BP.normalize(bp)
        except BP.BlueprintError as e:
            raise ToolError(str(e))
        g = ctx.guild
        n_ch = len(plan["categories"]) + sum(len(c["channels"]) for c in plan["categories"])
        if len(g.channels) + n_ch > 500 or len(g.roles) + len(plan["roles"]) > 250:
            warnings.append("Together with what already exists this passes Discord's limits, so clear the existing channels and roles when you build.")
        return {"plan": plan, "warnings": warnings}

    def risk(self, ctx, a):
        return "confirm"

    def describe(self, ctx, a):
        p = a["plan"]
        n = sum(len(c["channels"]) for c in p["categories"])
        return f"Build “{p['title']}”: {len(p['roles'])} roles, {len(p['categories'])} categories, {n} channels"

    def preview(self, ctx, a):
        lab = {(s["id"], f["key"]): f["label"] for s in ctx.dash.SECTIONS for f in s["fields"]}
        pv = BP.preview(a["plan"], ctx.guild, lambda sec, key: lab.get((sec, key), key))
        pv["warnings"] = list(a.get("warnings", [])) + pv["warnings"]
        return pv

    async def run(self, ctx, a):
        try:
            res = await BP.run_build(a["plan"], ctx.guild, actor_name=ctx.uname, wipe=bool(ctx.opts.get("wipe")), job=ctx.job, hooks=BuildHooks(ctx))
        except BP.BuildError as e:
            raise ToolError(str(e))
        text = res["summary"]
        if res["errors"]:
            text += f" {len(res['errors'])} problem(s): " + "; ".join(res["errors"][:3])
        if res["notes"]:
            text += " " + " ".join(res["notes"])
        return text, {"op": "build", "created": res["created"], "settings_undo": res["settings_undo"]}


@register
class Undo(W):
    name, sig = "undo", ""
    doc = "undo the most recent batch of changes you applied for this admin"

    def describe(self, ctx, a):
        return "Undo the last batch of changes"

    async def run(self, ctx, a):
        if not ctx.agent:
            raise ToolError("Undo isn't available here.")
        return await ctx.agent.undo_last(ctx), None


# ======================================================================== undo
async def do_undo(ctx, rec) -> str:
    """Reverse one undo record. Returns a short sentence."""
    g, op = ctx.guild, rec.get("op")
    try:
        if op == "settings":
            sec, cog = section_of(ctx, rec["section"])
            ctx.dash.write(sec, cog, g, rec["values"])
            return f"Restored {sec['title']} settings"
        if op == "delete":
            n = 0
            for kind, oid, _ in reversed(rec["items"]):
                obj = g.get_role(oid) if kind == "role" else g.get_channel(oid)
                if obj:
                    await obj.delete(reason=ctx.reason)
                    n += 1
            return f"Deleted {n} item(s) I had created"
        if op == "message":
            ch = g.get_channel(rec["channel"])
            if ch:
                try:
                    await (await ch.fetch_message(rec["message"])).delete()
                except discord.NotFound:
                    pass
            store = ctx.dash._tload()
            if store.get(rec["gid"], {}).pop(rec["tpl"], None) is not None:
                ctx.dash._tsave(store)
            return "Deleted the message"
        if op == "panel":
            ch = g.get_channel(rec["channel"])
            if ch and rec.get("message"):
                try:
                    await (await ch.fetch_message(int(rec["message"]))).delete()
                except discord.HTTPException:
                    pass
            cog = ctx.bot.get_cog("Tickets" if rec["kind"] == "ticket" else "ReactionRoles")
            if cog:
                (cog.cfg(g.id)["panels"] if rec["kind"] == "ticket" else cog.g(g.id)).pop(rec["pid"], None)
                cog.save()
            return "Removed the panel"
        if op == "giveaway":
            cog = ctx.bot.get_cog("Giveaways")
            d = cog.g(g.id).pop(rec["id"], None) if cog else None
            if d:
                cog.save()
                try:
                    await (await g.get_channel(int(d["channel"])).fetch_message(int(d["message_id"]))).delete()
                except Exception:
                    pass
            return "Cancelled the giveaway"
        if op == "autoreact":
            cog = ctx.bot.get_cog("AutoReact")
            cog.data[str(g.id)] = rec["old"]
            cog.save()
            return "Restored the auto react rules"
        if op == "member_role":
            m, r = g.get_member(rec["member"]), g.get_role(rec["role"])
            if m and r:
                await (m.remove_roles(r, reason=ctx.reason) if rec["added"] else m.add_roles(r, reason=ctx.reason))
            return "Reverted the role change"
        if op == "nick":
            m = g.get_member(rec["member"])
            if m:
                await m.edit(nick=rec["old"], reason=ctx.reason)
            return "Restored the nickname"
        if op == "overwrite":
            ch = g.get_channel(rec["channel"])
            who = g.get_role(rec["who"]) or g.get_member(rec["who"])
            if ch and who:
                ow = _from_pair(rec["old"])
                await ch.set_permissions(who, overwrite=None if ow.is_empty() else ow, reason=ctx.reason)
            return "Restored the permissions"
        if op == "edit_channel":
            ch = g.get_channel(rec["channel"])
            old = dict(rec["old"])
            if "category" in old:
                old["category"] = g.get_channel(old["category"]) if old["category"] else None
            if ch:
                await ch.edit(reason=ctx.reason, **old)
            return "Restored the channel"
        if op == "edit_role":
            r = g.get_role(rec["role"])
            if r:
                o = rec["old"]
                await r.edit(name=o["name"], colour=discord.Colour(o["colour"]), hoist=o["hoist"], mentionable=o["mentionable"],
                             permissions=discord.Permissions(o["permissions"]), reason=ctx.reason)
            return "Restored the role"
        if op == "untimeout":
            m = g.get_member(rec["member"])
            if m:
                await m.timeout(None, reason=ctx.reason)
            return "Removed the timeout"
        if op == "unban":
            await g.unban(discord.Object(id=rec["user"]), reason=ctx.reason)
            return "Unbanned"
        if op == "build":
            import ai_blueprints
            notes = []
            for s in reversed(rec.get("settings_undo") or []):
                try:
                    notes.append(await do_undo(ctx, s))
                except Exception:
                    pass
            r = await ai_blueprints.undo_build(g, rec["created"], job=ctx.job, reason=ctx.reason)
            return f"Removed {r['removed']} created item(s)" + (f" ({len(r['failed'])} couldn't be removed)" if r["failed"] else "")
    except ToolError:
        raise
    except discord.HTTPException as e:
        raise ToolError(f"Discord refused: {getattr(e, 'text', e)}")
    return "Nothing to undo"
