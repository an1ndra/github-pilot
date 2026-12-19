#!/usr/bin/env python3
"""Idempotent setup for the STUDY section + new server icon.

Creates the private STUDY category (visible only to the server owner/Admin + bot):
  * #notes           - private (owner only) study notes channel
  * #study-reminders - private (owner only) daily reminder channel
  * Study Room       - private (owner only) voice channel for studying
Also uploads the new server icon (assets/server-icon.png).
"""
from __future__ import annotations

import asyncio
import base64
import json
import urllib.error
import urllib.request
from pathlib import Path

import discord

import bot as cfg

BASE = "https://discord.com/api/v10"
GUILD_ID = str(cfg.GUILD_ID)
P = discord.Permissions
ICON_PATH = Path(__file__).parent / "assets" / "server-icon.png"


def load_env(p: Path) -> dict[str, str]:
    d = {}
    for line in p.read_text().splitlines():
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.split("=", 1)
            d[k.strip()] = v.strip()
    return d


ENV = load_env(Path(__file__).parent / ".env")
TOKEN = ENV["DISCORD_TOKEN"]
EVERYONE = GUILD_ID
OWNER_ID = "455106788245766166"

MEMBER_PERMS = P(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True, use_external_emojis=True, connect=True, speak=True, stream=True, use_voice_activation=True, use_application_commands=True, change_nickname=True)
MEMBER_TEXT = P(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True)
MEMBER_READ = P(view_channel=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True)
MEMBER_VOICE = P(view_channel=True, connect=True, speak=True, stream=True, use_voice_activation=True, read_message_history=True, use_application_commands=True)
MOD_TEXT = P(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True, manage_messages=True, manage_threads=True, create_public_threads=True)
MOD_READ = P(view_channel=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True, manage_messages=True, manage_threads=True)
MOD_VOICE = P(view_channel=True, connect=True, speak=True, stream=True, use_voice_activation=True, priority_speaker=True, mute_members=True, move_members=True, read_message_history=True, use_application_commands=True)
BOT_TEXT = P(view_channel=True, send_messages=True, send_messages_in_threads=True, embed_links=True, attach_files=True, read_message_history=True, add_reactions=True, use_external_emojis=True, use_application_commands=True, manage_messages=True, manage_threads=True, create_public_threads=True)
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
        for _ in range(5):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    text = r.read().decode()
                    if r.status == 204:
                        return None
                    return json.loads(text) if text else None
            except urllib.error.HTTPError as e:
                t = e.read().decode()
                if e.code == 429:
                    wait = float(json.loads(t).get("retry_after", 2)) + 1
                    print(f"  rate limited, waiting {wait:.1f}s")
                    await asyncio.sleep(wait)
                    continue
                if e.code in ok:
                    return None
                raise RuntimeError(f"{method} {path} -> {e.code}: {t[:400]}")
        raise RuntimeError("rate limited")


async def main():
    api = API()
    roles = await api.req("GET", f"/guilds/{GUILD_ID}/roles")
    by_name = {r["name"]: r for r in roles}
    member = by_name["Member"]
    mod = by_name["Moderator"]
    bot_role = next((r for r in roles if r.get("managed") and r["name"] == "GitHub Pilot"), by_name.get("GitHub Pilot"))
    print("roles ok:", member["id"], mod["id"], bot_role["id"] if bot_role else None)

    admin = by_name.get("Admin")
    owner_allow = P(
        view_channel=True, send_messages=True, send_messages_in_threads=True,
        embed_links=True, attach_files=True, read_message_history=True,
        add_reactions=True, use_external_emojis=True, use_application_commands=True,
        connect=True, speak=True, stream=True, use_voice_activation=True,
        manage_channels=True, manage_messages=True, manage_threads=True,
    )

    def owner_only_gate(allow_bot, owner_perms=None):
        """STUDY is visible to the server owner/Admin and the bot only."""
        perms = owner_perms or owner_allow
        ow = [
            ov(EVERYONE, deny=P(view_channel=True)),
            ov(member["id"], deny=P(view_channel=True)),
            ov(mod["id"], deny=P(view_channel=True)),
            ov(bot_role["id"], allow=allow_bot),
            ov(OWNER_ID, type_=1, allow=perms),
        ]
        if admin:
            ow.append(ov(admin["id"], allow=perms))
        return ow

    def owner_text_gate():
        return owner_only_gate(BOT_TEXT, owner_allow)

    def owner_voice_gate():
        return owner_only_gate(BOT_VOICE, owner_allow)

    channels = await api.req("GET", f"/guilds/{GUILD_ID}/channels")
    cats = {c["name"]: c for c in channels if c["type"] == 4}

    # 1) STUDY category
    cat = cats.get("STUDY")
    cat_body = {
        "name": "STUDY",
        "type": 4,
        "position": 5,
        "permission_overwrites": owner_text_gate(),
    }
    if cat:
        cat = await api.req("PATCH", f"/channels/{cat['id']}", cat_body)
        print("updated STUDY category", cat["id"])
    else:
        cat = await api.req("POST", f"/guilds/{GUILD_ID}/channels", cat_body)
        print("created STUDY category", cat["id"])

    channels = await api.req("GET", f"/guilds/{GUILD_ID}/channels")
    by_name_ch = {c["name"]: c for c in channels if c["type"] != 4}

    async def ensure_channel(name, type_, body_extra, overwrites, position):
        cur = by_name_ch.get(name)
        body = {"name": name, "type": type_, "parent_id": cat["id"], "position": position, "permission_overwrites": overwrites, **body_extra}
        if cur:
            r = await api.req("PATCH", f"/channels/{cur['id']}", body)
            print("updated", name, r["id"])
        else:
            r = await api.req("POST", f"/guilds/{GUILD_ID}/channels", body)
            print("created", name, r["id"])
        by_name_ch[name] = r
        await asyncio.sleep(0.5)
        return r

    c_notes = await ensure_channel("notes", 0, {"topic": "Study notes — type here or use /note to save a formatted note"}, owner_text_gate(), 0)
    c_rem = await ensure_channel("study-reminders", 0, {"topic": "Daily study reminders — use /reminder <HH:MM> <message>"}, owner_text_gate(), 1)
    c_voice = await ensure_channel("Study Room", 2, {"user_limit": 10}, owner_voice_gate(), 2)

    # 2) starter messages
    async def post_once(ch, embed: discord.Embed, pin=False):
        msgs = await api.req("GET", f"/channels/{ch['id']}/messages?limit=10")
        for m in msgs or []:
            if m.get("author", {}).get("id") == "1583949523783389337":
                return
        m = await api.req("POST", f"/channels/{ch['id']}/messages", {"embeds": [embed.to_dict()]})
        if pin:
            await api.req("PUT", f"/channels/{ch['id']}/pins/{m['id']}", ok=(200, 204))

    e_notes = discord.Embed(
        title="📝 Study Notes",
        description=(
            "Your notes home.\n\n"
            "• Type here for quick notes, or use **`/note <text>`** anywhere to post a formatted note.\n"
            "• Use **`/reminder HH:MM message`** to set your daily study reminder.\n"
            "• Join the **Study Room** voice channel for a focus session — everyone with Member access can join."
        ),
        color=discord.Color.from_rgb(250, 204, 21),
    )
    e_notes.set_footer(text="Workspace · Study")
    await post_once(c_notes, e_notes, pin=True)

    e_rem = discord.Embed(
        title="⏰ Daily Study Reminders",
        description=(
            "A daily reminder is set for **19:00 IST** and posts here.\n\n"
            "• **`/reminder HH:MM <message>`** — change the time or message (e.g. `/reminder 07:00 Morning revision`)\n"
            "• **`/reminder-status`** — view active reminders\n"
            "• **`/reminder-off`** — turn reminders off\n\n"
            "Use `/reminder 19:00 <message> tz:Asia/Kolkata` to pick another timezone."
        ),
        color=discord.Color.gold(),
    )
    e_rem.set_footer(text="Workspace · Study")
    await post_once(c_rem, e_rem, pin=True)

    # 3) new server icon
    icon = "data:image/png;base64," + base64.b64encode(ICON_PATH.read_bytes()).decode()
    await api.req("PATCH", f"/guilds/{GUILD_ID}", {"icon": icon})
    print("server icon updated")


if __name__ == "__main__":
    asyncio.run(main())
