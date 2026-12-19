#!/usr/bin/env python3
"""One-off: sync slash commands to the guild via Discord REST API.

discord.py's CommandTree.sync() can hang in this environment, so we build the
same payload and PUT it directly.
"""
import asyncio
import json
import sys

import aiohttp

import bot as b


async def main() -> None:
    app = b.PilotBot()
    app._register_commands()
    payload = [cmd.to_dict(app.tree) for cmd in app.tree.get_commands()]
    app_id = b.ENV.get("APP_ID", "1583949523783389337")
    guild_id = b.GUILD_ID
    url = f"https://discord.com/api/v10/applications/{app_id}/guilds/{guild_id}/commands"
    headers = {"Authorization": f"Bot {b.DISCORD_TOKEN}", "Content-Type": "application/json"}
    async with aiohttp.ClientSession(headers=headers) as s:
        async with s.put(url, data=json.dumps(payload)) as r:
            text = await r.text()
            print(r.status, len(text))
            if r.status >= 300:
                print(text[:1000])
                sys.exit(1)
            data = json.loads(text)
            print(len(data), [c["name"] for c in data])
    await app.gh.close()


if __name__ == "__main__":
    asyncio.run(main())
