import asyncio
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from aiohttp import web
import discord
from discord.ext import commands
from dotenv import load_dotenv
import yt_dlp

load_dotenv(Path(__file__).with_name(".env"))
TOKEN = os.getenv("DISCORD_TOKEN")
if not TOKEN:
    raise RuntimeError("DISCORD_TOKEN not found in environment variables or .env file.")

MAX_BYTES = 10 * 1024 * 1024

URL_PATTERN = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:twitter\.com|x\.com|instagram\.com|bsky\.app)/\S+"
)

PROXY_REPLACEMENTS = [
    (r"https?://(?:www\.|mobile\.)?twitter\.com/", "https://://fxtwitter.com"),
    (r"https?://(?:www\.|mobile\.)?x\.com/", "https://://fixupx.com"),
    (r"https?://(?:www\.)?instagram\.com/", "https://://kkinstagram.com"),
    (r"https?://(?:www\.)?bsky\.app/", "https://fxbsky.app/"),
]


class EmbedBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        self.loop.create_task(self.start_health_server())

    async def start_health_server(self):
        app = web.Application()
        app.router.add_get("/", lambda request: web.Response(text="Bot is running"))
        runner = web.AppRunner(app)
        await runner.setup()
        port = int(os.getenv("PORT", 8000))
        site = web.TCPSite(runner, "0.0.0.0", port)
        await site.start()
        print(f"Health check server listening on port {port}")


def get_platform_style(url: str) -> tuple[str, discord.Color]:
    lower = url.lower()
    if "twitter.com" in lower or "x.com" in lower:
        return "X / Twitter", discord.Color.from_rgb(29, 161, 242)
    if "instagram.com" in lower:
        return "Instagram", discord.Color.from_rgb(225, 48, 108)
    if "bsky.app" in lower:
        return "Bluesky", discord.Color.from_rgb(0, 133, 255)
    return "Social Media", discord.Color.blurple()


def rewrite_to_proxy(url: str) -> str:
    clean_url = url.split("?")[0]
    for pattern, replacement in PROXY_REPLACEMENTS:
        if re.match(pattern, clean_url):
            return re.sub(pattern, replacement, clean_url)
    return clean_url


def download_video(url: str, output_dir: str, max_bytes: int) -> dict | None:
    max_mb = max(1, max_bytes // (1024 * 1024))

    ydl_opts = {
        "outtmpl": os.path.join(output_dir, "%(id)s.%(ext)s"),
        "format": (
            f"best[ext=mp4][filesize<{max_mb}M]/"
            f"bestvideo[ext=mp4]+bestaudio[ext=m4a]/"
            f"best[ext=mp4]/best"
        ),
        "merge_output_format": "mp4",
        "max_filesize": max_bytes,
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
    }

    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if not info:
            return None

        filepath = ydl.prepare_filename(info)
        base, _ = os.path.splitext(filepath)
        mp4_path = f"{base}.mp4"
        final_path = mp4_path if os.path.exists(mp4_path) else filepath

        caption = (info.get("description") or info.get("title") or "").strip()
        author = info.get("uploader") or info.get("uploader_id") or "Original Post"

        return {
            "path": final_path,
            "caption": caption,
            "author": author,
            "url": url.split("?")[0],
        }


def create_bot() -> EmbedBot:
    bot = EmbedBot()

    @bot.event
    async def on_ready():
        print(f"Logged in as {bot.user} (ID: {bot.user.id})")

    @bot.event
    async def on_message(message: discord.Message):
        if message.author.bot:
            return

        match = URL_PATTERN.search(message.content)
        if match:
            url = match.group(0)
            guild_limit = message.guild.filesize_limit if message.guild else MAX_BYTES
            effective_max = min(MAX_BYTES, guild_limit)
            platform_name, embed_color = get_platform_style(url)

            async with message.channel.typing():
                with tempfile.TemporaryDirectory() as tmpdir:
                    result = None
                    try:
                        result = await asyncio.to_thread(
                            download_video, url, tmpdir, effective_max
                        )
                    except yt_dlp.utils.DownloadError:
                        result = None

                    if (
                        result
                        and os.path.exists(result["path"])
                        and os.path.getsize(result["path"]) <= effective_max
                    ):
                        await message.edit(suppress=True)

                        embed = discord.Embed(
                            description=result["caption"][:4000] if result["caption"] else None,
                            color=embed_color,
                        )
                        embed.set_author(name=result["author"], url=result["url"])
                        embed.set_footer(text=platform_name)

                        await message.reply(
                            embed=embed,
                            file=discord.File(result["path"]),
                            mention_author=False,
                        )
                    else:
                        proxy_url = rewrite_to_proxy(url)
                        if proxy_url != url:
                            await message.edit(suppress=True)
                            await message.reply(proxy_url, mention_author=False)

        await bot.process_commands(message)

    return bot


if __name__ == "__main__":
    try:
        create_bot().run(TOKEN)
    except discord.HTTPException as e:
        if e.status == 429:
            print("Rate limited by Discord (429). Sleeping 5 minutes before exit...")
            time.sleep(300)
            sys.exit(1)
        raise
