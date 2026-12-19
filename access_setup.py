#!/usr/bin/env python3
"""Idempotent access setup for the Workspace Discord server.

* Member role = safe public permissions (no admin/mod powers).
* COMMUNITY / GITHUB / BOT categories and their channels are hidden from
  @everyone; visible to Member, Moderator (and Admin/bot via their roles).
* Accepting the rules in #rules (RulesView button in bot.py) grants Member.
* Adds a second public voice channel ("Public Voice") for members.
"""
from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from pathlib import Path

import discord

import bot as cfg

BASE = "https://discord.com/api/v10"
GUILD_ID = str(cfg.GUILD_ID)
P = discord.Permissions


def load_env(p: Path) -> dict[str, str]:
    d = {}
    for line in p.read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


ENV = load_env(Path(__file__).parent / ".env")
TOKEN = ENV["DISCORD_TOKEN"]
BOT_ID = "1583949523783389337"
EVERYONE = GUILD_ID
OWNER_ID = "455106788245766166"

MEMBER_PERMS = P(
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
    use_voice_activation=True,
    use_application_commands=True,
    change_nickname=True,
)

# per-channel type permission templates
MEMBER_TEXT = P(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True)
MEMBER_READ = P(view_channel=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True)
MEMBER_VOICE = P(view_channel=True, connect=True, speak=True, use_voice_activation=True, read_message_history=True, use_application_commands=True)

MOD_TEXT = P(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True, manage_messages=True, manage_threads=True, create_public_threads=True)
MOD_READ = P(view_channel=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True, manage_messages=True, manage_threads=True)
MOD_VOICE = P(view_channel=True, connect=True, speak=True, use_voice_activation=True, priority_speaker=True, mute_members=True, move_members=True, read_message_history=True, use_application_commands=True)

BOT_TEXT = P(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True, manage_messages=True, manage_threads=True, create_public_threads=True)
BOT_READ = BOT_TEXT
BOT_VOICE = P(view_channel=True, connect=True, speak=True, read_message_history=True)

READONLY_DENY = P(send_messages=True, create_public_threads=True, create_private_threads=True, send_messages_in_threads=True)


def ov(target_id: str, allow=P.none(), deny=P.none(), type_: int = 0) -> dict:
    return {"id": str(target_id), "type": type_, "allow": str(allow.value), "deny": str(deny.value)}


class API:
    def __init__(self):
        self.h = {
            "Authorization": f"Bot {TOKEN}",
            "User-Agent": "DiscordBot (https://github.com/an1ndra/github-pilot, 1.0)",
            "Content-Type": "application/json",
        }

    async def req(self, method, path, body=None, ok=(200, 201, 204)):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(BASE + path, data=data, headers=self.h, method=method)
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    text = r.read().decode()
                    if r.status == 204:
                        return None
                    return json.loads(text) if text else None
            except urllib.error.HTTPError as e:
                t = e.read().decode()
                if e.code == 429:
                    retry = float(json.loads(t).get("retry_after", 2)) + 1
                    print(f"  rate limited, waiting {retry:.1f}s")
                    await asyncio.sleep(retry)
                    continue
                if e.code in ok:
                    return None
                raise RuntimeError(f"{method} {path} -> {e.code}: {t[:400]}")
        raise RuntimeError("rate limited")


async def main():
    api = API()
    roles = await api.req("GET", f"/guilds/{GUILD_ID}/roles")
    by_name = {r["name"]: r for r in roles}
    member = by_name.get("Member")
    mod = by_name.get("Moderator")
    admin = by_name.get("Admin")
    bot_role = next((r for r in roles if r.get("managed") and r["name"] == "GitHub Pilot"), by_name.get("GitHub Pilot"))
    if not member or not mod:
        raise SystemExit(f"missing roles: have {list(by_name)}")
    print("roles:", {n: r["id"] for n, r in by_name.items()})
    print("bot role:", bot_role["id"] if bot_role else None)

    # 1) Member role: safe permissions only
    await api.req("PATCH", f"/guilds/{GUILD_ID}/roles/{member['id']}", {"permissions": str(MEMBER_PERMS.value), "hoist": True, "mentionable": False, "color": 0x64748B})
    print("Member role permissions set:", MEMBER_PERMS.value)

    # 2) channels/categories
    channels = await api.req("GET", f"/guilds/{GUILD_ID}/channels")
    cats = {c["name"]: c for c in channels if c["type"] == 4}
    print("categories:", {k: v["id"] for k, v in cats.items()})
    bot_ov = or_ = None

    NO_CAMERA = P(stream=True)

    def gate(allow_member: discord.Permissions, allow_mod: discord.Permissions, allow_bot: discord.Permissions, *, extra_deny_member=P.none()):
        return [
            ov(EVERYONE, deny=P(view_channel=True) | NO_CAMERA),
            ov(member["id"], allow=allow_member, deny=extra_deny_member | NO_CAMERA),
            ov(mod["id"], allow=allow_mod, deny=NO_CAMERA),
            ov(bot_role["id"], allow=allow_bot, deny=NO_CAMERA),
            ov(OWNER_ID, type_=1, allow=allow_member),
        ]

    def readonly_gate():
        return [
            ov(EVERYONE, deny=P(view_channel=True) | READONLY_DENY),
            ov(member["id"], allow=MEMBER_READ),
            ov(mod["id"], allow=MOD_READ),
            ov(bot_role["id"], allow=BOT_READ | P(send_messages=True, send_messages_in_threads=True)),
            ov(OWNER_ID, type_=1, allow=MEMBER_READ),
        ]

    def voice_gate():
        return gate(MEMBER_VOICE, MOD_VOICE, BOT_VOICE)

    # Category default overwrites (Member gets text+voice basic access, no admin)
    cat_member = MEMBER_PERMS
    for cname, cat in cats.items():
        if cname in ("COMMUNITY", "GITHUB", "BOT"):
            await api.req("PATCH", f"/channels/{cat['id']}", {"permission_overwrites": gate(cat_member, MOD_TEXT | P(connect=True, speak=True), BOT_TEXT)})
            print("category gated:", cname)

    # 3) Create / update Public Voice under COMMUNITY
    community_cat = cats.get("COMMUNITY")
    if community_cat:
        public_voice = next((c for c in channels if c["name"] == "Public Voice"), None)
        body = {
            "name": "Public Voice",
            "type": 2,
            "parent_id": community_cat["id"],
            "position": 4,
            "permission_overwrites": voice_gate(),
        }
        if public_voice:
            await api.req("PATCH", f"/channels/{public_voice['id']}", body)
            pv = public_voice
            print("updated Public Voice", pv["id"])
        else:
            pv = await api.req("POST", f"/guilds/{GUILD_ID}/channels", body)
            print("created Public Voice", pv["id"])
        channels = await api.req("GET", f"/guilds/{GUILD_ID}/channels")
        cats = {c["name"]: c for c in channels if c["type"] == 4}

        # 4) Parent category per channel
        def parent_name(c):
            return next((n for n, cat in cats.items() if cat["id"] == c.get("parent_id")), None)

        READONLY_NAMES = {"releases", "ci-status", "bot-activity", "study-reminders"}
        for c in channels:
            if c["type"] == 4:
                continue
            pn = parent_name(c)
            if pn == "START HERE":
                if c["name"] == "welcome":
                    # make welcome read-only like rules
                    await api.req("PATCH", f"/channels/{c['id']}", {"permission_overwrites": readonly_gate()})
                    print("welcome set read-only")
                continue
            if pn not in ("COMMUNITY", "GITHUB", "BOT"):
                continue
            if c["type"] == 2:
                await api.req("PATCH", f"/channels/{c['id']}", {"permission_overwrites": voice_gate()})
                print("voice gated:", c["name"])
            elif c["name"] in READONLY_NAMES:
                await api.req("PATCH", f"/channels/{c['id']}", {"permission_overwrites": readonly_gate()})
                print("readonly gated:", c["name"])
            else:
                await api.req("PATCH", f"/channels/{c['id']}", {"permission_overwrites": gate(MEMBER_TEXT, MOD_TEXT, BOT_TEXT)})
                print("channel gated:", c["name"])
            await asyncio.sleep(0.35)

    print("done")


if __name__ == "__main__":
    asyncio.run(main())
