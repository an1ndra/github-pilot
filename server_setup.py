#!/usr/bin/env python3
"""One-off idempotent setup for the Projects/Workspace Discord server.

Sets the server name + icon, roles, categories/channels (including a private
staff category), permissions and starter content. Safe to re-run.
"""
from __future__ import annotations

import asyncio
import base64
import json
import sys
from pathlib import Path

import aiohttp
import discord

import bot as cfg

BASE = "https://discord.com/api/v10"
GUILD_ID = str(cfg.GUILD_ID)
OWNER_ID = "455106788245766166"
BOT_ID = "1583949523783389337"
BOT_ROLE_ID = "1583954103640391783"
EVERYONE_ID = GUILD_ID

SERVER_NAME = "Workspace"
ICON_PATH = Path(__file__).parent / "assets" / "server-icon.png"
AVATAR_PATH = Path(__file__).parent / "assets" / "bot-avatar.png"


class API:
    def __init__(self, session: aiohttp.ClientSession):
        self.s = session

    async def req(self, method: str, path: str, *, json_body=None, ok=(200, 201, 204), allow_404=False):
        for attempt in range(6):
            async with self.s.request(method, BASE + path, json=json_body) as r:
                text = await r.text()
                try:
                    data = json.loads(text) if text else None
                except Exception:
                    data = text
                if r.status == 429:
                    wait = float((data or {}).get("retry_after", 5)) + 1.0
                    print(f"  rate limited on {method} {path.split('/')[-1]}, waiting {wait:.1f}s...", flush=True)
                    await asyncio.sleep(wait)
                    continue
                if allow_404 and r.status == 404:
                    return None
                if r.status not in ok:
                    raise RuntimeError(f"{method} {path} -> {r.status}: {str(data)[:500]}")
                return data
        raise RuntimeError(f"{method} {path}: still rate limited")


# --------------------------------------------------------------------------- #
# Permissions
# --------------------------------------------------------------------------- #
P = discord.Permissions

EVERYONE_PERMS = P(
    view_channel=True,
    send_messages=True,
    send_messages_in_threads=True,
    embed_links=True,
    attach_files=True,
    read_message_history=True,
    add_reactions=True,
    use_external_emojis=True,
    connect=True,
    speak=True,
    stream=True,
    use_voice_activation=True,
    use_application_commands=True,
    change_nickname=True,
    create_public_threads=False,
    create_private_threads=False,
    create_instant_invite=False,
    manage_messages=False,
    mention_everyone=False,
)

BOT_PERMS = P(
    view_channel=True,
    send_messages=True,
    send_messages_in_threads=True,
    embed_links=True,
    attach_files=True,
    read_message_history=True,
    add_reactions=True,
    manage_messages=True,
    manage_threads=True,
    manage_channels=True,
    create_public_threads=True,
    use_application_commands=True,
    mention_everyone=False,
)

MOD_PERMS = P(
    view_channel=True,
    send_messages=True,
    send_messages_in_threads=True,
    embed_links=True,
    attach_files=True,
    read_message_history=True,
    add_reactions=True,
    manage_messages=True,
    manage_threads=True,
    moderate_members=True,
    view_audit_log=True,
    create_public_threads=True,
    use_application_commands=True,
)

ADMIN_PERMS = P(administrator=True)

READONLY_DENY = (
    P(send_messages=True, create_public_threads=True, create_private_threads=True, send_messages_in_threads=True)
)
BOT_ALLOW = P(view_channel=True, send_messages=True, read_message_history=True, embed_links=True, attach_files=True, send_messages_in_threads=True)


def overwrite(target_id: str, *, type: int = 0, allow=P.none(), deny=P.none()):
    return {"id": str(target_id), "type": type, "allow": str(allow.value), "deny": str(deny.value)}


# --------------------------------------------------------------------------- #
# Starter content
# --------------------------------------------------------------------------- #
def welcome_embed():
    e = discord.Embed(
        title="Welcome to Workspace",
        description=(
            "A private home base for projects, GitHub activity and day-to-day notes.\n\n"
            "**What's here**\n"
            "• `#issues` and `#pull-requests` — every GitHub issue/PR becomes a thread. "
            "Reply in a thread to post a GitHub comment; use the buttons to comment, close/reopen, label or assign.\n"
            "• `#bot-commands` — slash commands like `/status`, `/issues`, `/prs`, `/review`, `/merge`, `/watch`.\n"
            "• `#announcements`, `#rules`, `#useful-links` — read-only reference channels.\n"
            "• `#general`, `#ideas`, `#dev-log` — everyday chat and notes.\n\n"
            "**Quick start**\n"
            "1. Open `#issues` or `#pull-requests` and pick a thread.\n"
            "2. Type a reply to comment on GitHub, or use the card buttons.\n"
            "3. Run `/status` in `#bot-commands` to see watched repos and open counts."
        ),
        color=discord.Color.from_rgb(56, 189, 248),
    )
    e.set_footer(text="Workspace · powered by GitHub Pilot")
    return e


def rules_embed():
    e = discord.Embed(
        title="Server Rules",
        description=(
            "1. **Be respectful** — no harassment, hate speech or personal attacks.\n"
            "2. **Stay on topic** — keep general chat in `#general`, bot commands in `#bot-commands` and project talk in the GitHub channels.\n"
            "3. **No spam or unsolicited DMs** — no mass mentions, advertising or repeated messages.\n"
            "4. **Keep secrets out** — never paste tokens, passwords or private keys in any channel.\n"
            "5. **Use threads for detail** — keep long discussions inside the relevant issue or PR thread.\n"
            "6. **Respect staff channels** — private channels are for administration only.\n"
            "7. **Follow Discord's Terms of Service and Community Guidelines** at all times.\n\n"
            "Breaking the rules may result in a warning, mute, kick or ban at moderator discretion."
        ),
        color=discord.Color.from_rgb(239, 68, 68),
    )
    return e


def links_embed():
    e = discord.Embed(
        title="Useful Links",
        description=(
            "**GitHub**\n"
            "• Profile — https://github.com/an1ndra\n"
            "• Repositories — https://github.com/an1ndra?tab=repositories\n"
            "• Issues assigned to me — https://github.com/issues/assigned\n"
            "• Pull requests — https://github.com/pulls\n\n"
            "**Bot**\n"
            "• GitHub Pilot docs — commands, setup and status\n"
            "• Slash commands — `/status` `/issues` `/prs` `/comment` `/close` `/reopen` `/label` `/assign` `/review` `/merge` `/search` `/watch` `/unwatch` `/watched` `/sync`\n\n"
            "**Discord**\n"
            "• Community Guidelines — https://discord.com/guidelines\n"
            "• Terms of Service — https://discord.com/terms"
        ),
        color=discord.Color.from_rgb(139, 92, 246),
    )
    return e


def terms_embed():
    e = discord.Embed(
        title="Terms & Privacy",
        description=(
            "**Terms of Use**\n"
            "This is a private workspace server. Access is by invitation only. "
            "Use the server lawfully and respectfully; do not share confidential material, "
            "credentials or abusive content. The server owner may remove content or members "
            "that violate these terms or Discord's Terms of Service.\n\n"
            "**GitHub Pilot bot**\n"
            "The bot acts with your authorization on the GitHub repositories you connect. "
            "It reads issues, pull requests, comments and reviews to mirror them into Discord, "
            "and writes comments, labels, assignments, reviews and state changes only when you "
            "ask it to through Discord. No GitHub data is sent anywhere else.\n\n"
            "**Privacy**\n"
            "Data stored locally: the IDs needed to link Discord threads to GitHub issues/PRs "
            "and to avoid duplicate messages. Tokens live only in a local `.env` file (mode 600). "
            "Discord messages are processed only to mirror thread replies to GitHub. "
            "No analytics, no advertising, no third-party sharing.\n\n"
            "Full text: TERMS.md and PRIVACY.md in the bot repository."
        ),
        color=discord.Color.from_rgb(148, 163, 184),
    )
    return e


def bot_commands_embed():
    e = discord.Embed(
        title="GitHub Pilot Commands",
        description=(
            "Type `/` to see all commands. `repo` accepts `owner/name` or just the repo name.\n\n"
            "`/status` — bot status, watched repos, open counts\n"
            "`/issues [repo] [state] [limit]` — list issues\n"
            "`/prs [repo] [state] [limit]` — list pull requests\n"
            "`/comment repo number text` — comment on an issue/PR\n"
            "`/close repo number [reason]` — close an issue or PR\n"
            "`/reopen repo number` — reopen\n"
            "`/label repo number [add] [remove]` — manage labels\n"
            "`/assign repo number [users]` — assign users\n"
            "`/review repo number verdict [body]` — review a PR\n"
            "`/merge repo number [method]` — merge a PR\n"
            "`/search query` — search GitHub issues/PRs\n"
            "`/watch repo` · `/unwatch repo` · `/watched` — repo subscriptions\n"
            "`/sync` — refresh now\n\n"
            "**In a thread** — just type to reply on GitHub. Buttons on each card: "
            "💬 Comment · 🔒 Close/Reopen · 🏷️ Labels · 👤 Assign · 🔗 Open on GitHub"
        ),
        color=discord.Color.from_rgb(56, 189, 248),
    )
    return e


def releases_embed():
    return discord.Embed(
        title="Releases",
        description="Published releases and version notes will be collected here.",
        color=discord.Color.from_rgb(34, 197, 94),
    )


def placeholder_embed(title: str, text: str, color=(100, 116, 139)):
    e = discord.Embed(title=title, description=text, color=discord.Color.from_rgb(*color))
    return e


# --------------------------------------------------------------------------- #
# Main setup
# --------------------------------------------------------------------------- #
async def main() -> None:
    headers = {"Authorization": f"Bot {cfg.DISCORD_TOKEN}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession(headers=headers) as s:
        api = API(s)

        # 1) Guild name + icon -------------------------------------------------
        icon_b64 = base64.b64encode(ICON_PATH.read_bytes()).decode()
        await api.req(
            "PATCH",
            f"/guilds/{GUILD_ID}",
            json_body={"name": SERVER_NAME, "icon": f"data:image/png;base64,{icon_b64}"},
        )
        print("guild renamed to", SERVER_NAME, "and icon set")

        # 2) Roles -------------------------------------------------------------
        roles = await api.req("GET", f"/guilds/{GUILD_ID}/roles")
        by_name = {r["name"]: r for r in roles}

        await api.req(
            "PATCH",
            f"/guilds/{GUILD_ID}/roles/{EVERYONE_ID}",
            json_body={"permissions": str(EVERYONE_PERMS.value)},
        )

        # managed bot role cannot be edited by the bot itself (role hierarchy);
        # it keeps Administrator in this private server. Least-privilege defaults
        # are configured in the Developer Portal Installation tab instead.
        try:
            await api.req(
                "PATCH",
                f"/guilds/{GUILD_ID}/roles/{BOT_ROLE_ID}",
                json_body={
                    "permissions": str(BOT_PERMS.value),
                    "color": 0x38BDF8,
                    "hoist": True,
                    "mentionable": False,
                },
            )
        except RuntimeError as e:
            print("note: could not edit managed bot role (expected):", e)

        async def ensure_role(name: str, permissions: discord.Permissions, color: int, hoist: bool = True, position: int = 1) -> dict:
            nonlocal roles, by_name
            if name in by_name:
                r = await api.req(
                    "PATCH",
                    f"/guilds/{GUILD_ID}/roles/{by_name[name]['id']}",
                    json_body={"permissions": str(permissions.value), "color": color, "hoist": hoist, "position": position},
                )
                by_name[name] = r
                return r
            r = await api.req(
                "POST",
                f"/guilds/{GUILD_ID}/roles",
                json_body={"name": name, "permissions": str(permissions.value), "color": color, "hoist": hoist, "mentionable": False},
            )
            by_name[name] = r
            return r

        admin_role = await ensure_role("Admin", ADMIN_PERMS, 0xEF4444, True, 3)
        mod_role = await ensure_role("Moderator", MOD_PERMS, 0x3B82F6, True, 2)
        member_role = await ensure_role("Member", P.none(), 0x64748B, False, 1)
        print("roles ready:", list(by_name))

        # assign Admin to owner
        await api.req("PUT", f"/guilds/{GUILD_ID}/members/{OWNER_ID}/roles/{admin_role['id']}", ok=(200, 204))

        # 3) Categories and channels ------------------------------------------
        existing = await api.req("GET", f"/guilds/{GUILD_ID}/channels")
        ch_by_name = {c["name"]: c for c in existing}

        STAFF_OVERWRITES = [
            overwrite(EVERYONE_ID, allow=P.none(), deny=P(view_channel=True)),
            overwrite(admin_role["id"], allow=P(view_channel=True, send_messages=True, read_message_history=True)),
            overwrite(mod_role["id"], allow=P(view_channel=True, send_messages=True, read_message_history=True)),
            overwrite(BOT_ROLE_ID, allow=P(view_channel=True, send_messages=True, read_message_history=True, embed_links=True, attach_files=True)),
            overwrite(OWNER_ID, type=1, allow=P(view_channel=True, send_messages=True, read_message_history=True)),
        ]

        async def ensure_category(name: str, position: int, overwrites=None) -> dict:
            nonlocal existing, ch_by_name
            cur = ch_by_name.get(name)
            body = {"name": name, "type": 4, "position": position}
            if overwrites is not None:
                body["permission_overwrites"] = overwrites
            if cur and cur["type"] == 4:
                r = await api.req("PATCH", f"/channels/{cur['id']}", json_body=body)
            else:
                r = await api.req("POST", f"/guilds/{GUILD_ID}/channels", json_body=body)
            ch_by_name[name] = r
            await asyncio.sleep(0.8)
            return r

        cat_start = await ensure_category("START HERE", 0)
        cat_comm = await ensure_category("COMMUNITY", 1)
        cat_gh = await ensure_category("GITHUB", 2)
        cat_bot = await ensure_category("BOT", 3)
        cat_staff = await ensure_category("STAFF", 4, STAFF_OVERWRITES)
        print("categories ready")

        async def ensure_channel(
            name: str,
            type_: int,
            parent_id: str,
            *,
            topic: str | None = None,
            position: int = 0,
            overwrites=None,
        ) -> dict:
            nonlocal existing, ch_by_name
            cur = ch_by_name.get(name)
            body = {"name": name, "type": type_, "parent_id": parent_id, "position": position}
            if topic is not None:
                body["topic"] = topic
            if overwrites is not None:
                body["permission_overwrites"] = overwrites
            if cur:
                if cur["type"] != type_:
                    await api.req("DELETE", f"/channels/{cur['id']}")
                    r = await api.req("POST", f"/guilds/{GUILD_ID}/channels", json_body=body)
                else:
                    r = await api.req("PATCH", f"/channels/{cur['id']}", json_body=body)
            else:
                r = await api.req("POST", f"/guilds/{GUILD_ID}/channels", json_body=body)
            ch_by_name[name] = r
            await asyncio.sleep(0.8)
            return r

        readonly = [
            overwrite(EVERYONE_ID, deny=READONLY_DENY),
            overwrite(BOT_ROLE_ID, allow=BOT_ALLOW),
        ]

        # START HERE
        c_welcome = await ensure_channel("welcome", 0, cat_start["id"], position=0, topic="Start here — what this server is and how to use it")
        c_rules = await ensure_channel("rules", 0, cat_start["id"], position=1, topic="Server rules", overwrites=readonly)
        c_announce = await ensure_channel("announcements", 0, cat_start["id"], position=2, topic="Server announcements", overwrites=readonly)
        c_links = await ensure_channel("useful-links", 0, cat_start["id"], position=3, topic="Useful GitHub and Discord links", overwrites=readonly)
        c_terms = await ensure_channel("terms-and-privacy", 0, cat_start["id"], position=4, topic="Terms of use and privacy", overwrites=readonly)

        # COMMUNITY
        c_general = await ensure_channel("general", 0, cat_comm["id"], position=0, topic="General chat")
        c_ideas = await ensure_channel("ideas", 0, cat_comm["id"], position=1, topic="Ideas, suggestions and feedback")
        c_offtopic = await ensure_channel("off-topic", 0, cat_comm["id"], position=2, topic="Anything not project-related")
        c_voice = await ensure_channel("Lounge", 2, cat_comm["id"], position=3)

        # GITHUB
        c_issues = await ensure_channel("issues", 15, cat_gh["id"], position=0, topic="GitHub issues — one thread per issue")
        c_prs = await ensure_channel("pull-requests", 15, cat_gh["id"], position=1, topic="GitHub pull requests — one thread per PR")
        c_releases = await ensure_channel("releases", 0, cat_gh["id"], position=2, topic="Release notes and version notes", overwrites=readonly)
        c_devlog = await ensure_channel("dev-log", 0, cat_gh["id"], position=3, topic="Work log — what was done, what's next")

        # BOT
        c_botcmd = await ensure_channel("bot-commands", 0, cat_bot["id"], position=0, topic="Use slash commands here")
        c_activity = await ensure_channel("bot-activity", 0, cat_bot["id"], position=1, topic="GitHub Pilot status and logs")

        # STAFF (private)
        c_staff = await ensure_channel("staff-chat", 0, cat_staff["id"], position=0, topic="Private staff discussion")
        c_audit = await ensure_channel("audit-log", 0, cat_staff["id"], position=1, topic="Moderation and admin decisions")
        c_adminnotes = await ensure_channel("admin-notes", 0, cat_staff["id"], position=2, topic="Owner / admin notes")

        print("channels ready")

        # 4) Remove old default categories/channels that are now empty ---------
        existing = await api.req("GET", f"/guilds/{GUILD_ID}/channels")
        keep_cat_ids = {cat_start["id"], cat_comm["id"], cat_gh["id"], cat_bot["id"], cat_staff["id"]}
        for c in existing:
            if c["type"] == 4 and c["id"] not in keep_cat_ids:
                children = [x for x in existing if x.get("parent_id") == c["id"]]
                if not children:
                    await api.req("DELETE", f"/channels/{c['id']}")
            elif c["type"] == 2 and c["name"] == "General" and c["id"] != c_voice["id"]:
                await api.req("DELETE", f"/channels/{c['id']}")

        # 5) Starter messages --------------------------------------------------
        async def post_once(channel: dict, *, content: str | None = None, embed: discord.Embed | None = None, pin: bool = False):
            msgs = await api.req("GET", f"/channels/{channel['id']}/messages?limit=5")
            for m in msgs or []:
                if m.get("author", {}).get("id") == BOT_ID:
                    return m
            body = {}
            if content:
                body["content"] = content
            if embed:
                body["embeds"] = [embed.to_dict()]
            m = await api.req("POST", f"/channels/{channel['id']}/messages", json_body=body)
            if pin:
                await api.req("PUT", f"/channels/{channel['id']}/pins/{m['id']}", ok=(200, 204))
            return m

        await post_once(c_welcome, embed=welcome_embed(), pin=True)
        await post_once(c_rules, embed=rules_embed(), pin=True)
        await post_once(c_announce, embed=placeholder_embed("Announcements", "Server updates and important notices will be posted here.", (56, 189, 248)))
        await post_once(c_links, embed=links_embed(), pin=True)
        await post_once(c_terms, embed=terms_embed(), pin=True)
        await post_once(c_botcmd, embed=bot_commands_embed(), pin=True)
        await post_once(c_releases, embed=releases_embed(), pin=True)
        await post_once(c_ideas, embed=placeholder_embed("Ideas", "Share ideas, feature requests and feedback here."))
        await post_once(c_devlog, embed=placeholder_embed("Dev Log", "Track daily progress, decisions and next steps."))
        await post_once(c_staff, embed=placeholder_embed("Staff Chat", "Private channel — visible to owner, Admin, Moderator and the bot only.", (239, 68, 68)))
        await post_once(c_audit, embed=placeholder_embed("Audit Log", "Record moderation actions and admin decisions here.", (148, 163, 184)))
        await post_once(c_adminnotes, embed=placeholder_embed("Admin Notes", "Owner notes and to-dos.", (250, 204, 21)))
        await post_once(c_activity, embed=placeholder_embed("Bot Activity", "GitHub Pilot logs and status notices.", (56, 189, 248)))
        print("starter messages ready")

        # summary
        final_channels = await api.req("GET", f"/guilds/{GUILD_ID}/channels")
        for c in sorted(final_channels, key=lambda x: (["START HERE", "COMMUNITY", "GITHUB", "BOT", "STAFF"].index(x["name"]) if x["name"] in ["START HERE", "COMMUNITY", "GITHUB", "BOT", "STAFF"] else 99, x.get("position", 0))):
            kind = {0: "text", 2: "voice", 4: "category", 15: "forum"}.get(c["type"], str(c["type"]))
            print(f"  {kind:8} {c['name']} ({c['id']}) parent={c.get('parent_id')}")


if __name__ == "__main__":
    asyncio.run(main())
