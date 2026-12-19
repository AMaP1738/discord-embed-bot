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

PLATFORM_PROXIES = {
    "twitter": ["https://fxtwitter.com/", "https://vxtwitter.com/", "https://twittpr.com/"],
    "x": ["https://fixupx.com/", "https://fxtwitter.com/", "https://vxtwitter.com/"],
    "instagram": ["https://kkinstagram.com/", "https://vxinstagram.com/", "https://instagramez.com/", "https://eeinstagram.com/"],
    "bsky": ["https://fxbsky.app/", "https://vixbluesky.com/"],
}

PROXY_REPLACEMENTS = [
    (r"https?://(?:www\.|mobile\.)?twitter\.com/", PLATFORM_PROXIES["twitter"][0]),
    (r"https?://(?:www\.|mobile\.)?x\.com/", PLATFORM_PROXIES["x"][0]),
    (r"https?://(?:www\.)?instagram\.com/", PLATFORM_PROXIES["instagram"][0]),
    (r"https?://(?:www\.)?bsky\.app/", PLATFORM_PROXIES["bsky"][0]),
]

ALL_PROXY_DOMAINS = tuple(
    d.replace("https://", "").rstrip("/")
    for domains in PLATFORM_PROXIES.values()
    for d in domains
)


class EmbedBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents)

    async def setup_hook(self):
        self.loop.create_task(self.start_health_server())
        self.add_view(RetryEmbedView())

    async def start_health_server(self):
        app = web.Application()
        app.router.add_get("/", lambda _: web.Response(text="Bot is running"))
        runner = web.AppRunner(app)
        await runner.setup()
        port = int(os.getenv("PORT", 8000))
        await web.TCPSite(runner, "0.0.0.0", port).start()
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


def cycle_proxy_domain(url: str) -> str | None:
    for proxies in PLATFORM_PROXIES.values():
        for idx, domain in enumerate(proxies):
            if url.startswith(domain):
                return url.replace(domain, proxies[(idx + 1) % len(proxies)], 1)
    return None


async def get_channel_webhook(channel: discord.TextChannel) -> discord.Webhook | None:
    try:
        for wh in await channel.webhooks():
            if wh.name == "EmbedFixerProxy" and wh.token:
                return wh
        return await channel.create_webhook(name="EmbedFixerProxy")
    except discord.Forbidden:
        return None


async def update_target_message(msg: discord.Message, new_content: str, view: discord.ui.View | None = None) -> bool:
    if msg.webhook_id and isinstance(msg.channel, discord.TextChannel):
        wh = await get_channel_webhook(msg.channel)
        if not wh:
            return False
        await wh.edit_message(msg.id, content=new_content, view=view)
        return True
    await msg.edit(content=new_content, view=view)
    return True


def download_video(url: str, output_dir: str, max_bytes: int) -> dict | None:
    max_mb = max(1, max_bytes // (1024 * 1024))
    ydl_opts = {
        "outtmpl": os.path.join(output_dir, "%(id)s.%(ext)s"),
        "format": f"best[ext=mp4][filesize<{max_mb}M]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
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
        mp4_path = f"{os.path.splitext(filepath)[0]}.mp4"
        final_path = mp4_path if os.path.exists(mp4_path) else filepath
        return {
            "path": final_path,
            "caption": (info.get("description") or info.get("title") or "").strip(),
            "author": info.get("uploader") or info.get("uploader_id") or "Original Post",
            "url": url.split("?")[0],
        }
class EditEmbedModal(discord.ui.Modal, title="Edit Embed Link"):
    new_url = discord.ui.TextInput(label="Replacement URL", placeholder="https://vxinstagram.com...", required=True)

    def __init__(self, target_message: discord.Message, current_url: str):
        super().__init__()
        self.target_message = target_message
        self.old_url = current_url
        self.new_url.default = cycle_proxy_domain(current_url) or current_url

    async def on_submit(self, interaction: discord.Interaction):
        updated_url = self.new_url.value.strip()
        clean_lines = [l for l in self.target_message.content.splitlines() if not l.startswith("⚠️ Embed preview failed")]
        base_body = "\n".join(clean_lines).replace(self.old_url, updated_url, 1)

        await interaction.response.defer(ephemeral=True)
        await update_target_message(self.target_message, base_body, view=RetryEmbedView())
        await asyncio.sleep(4)
        refreshed = await self.target_message.channel.fetch_message(self.target_message.id)
        if refreshed.embeds:
            await update_target_message(refreshed, base_body, view=None)
        else:
            warning = f"⚠️ Embed preview failed to load (`{updated_url}`) — click a button below to try another proxy."
            await update_target_message(refreshed, f"{base_body}\n{warning}", view=RetryEmbedView())


class RetryEmbedView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="🔄 Next Proxy", style=discord.ButtonStyle.secondary, custom_id="embed_next_proxy")
    async def next_proxy(self, interaction: discord.Interaction, button: discord.ui.Button):
        msg = interaction.message
        url_match = re.search(r"https?://\S+", msg.content)
        if not url_match:
            await interaction.response.send_message("No URL found in message.", ephemeral=True)
            return

        old_url = url_match.group(0).rstrip("`)")
        new_url = cycle_proxy_domain(old_url) or old_url
        clean_lines = [l for l in msg.content.splitlines() if not l.startswith("⚠️ Embed preview failed")]
        base_body = "\n".join(clean_lines).replace(old_url, new_url, 1)

        await interaction.response.defer()
        await update_target_message(msg, base_body, view=self)
        await asyncio.sleep(4)
        refreshed = await msg.channel.fetch_message(msg.id)
        if refreshed.embeds:
            await update_target_message(refreshed, base_body, view=None)
        else:
            warning = f"⚠️ Embed preview failed to load (`{new_url}`) — click a button below to try another proxy."
            await update_target_message(refreshed, f"{base_body}\n{warning}", view=self)

    @discord.ui.button(label="✏️ Edit Link", style=discord.ButtonStyle.secondary, custom_id="embed_edit_link")
    async def edit_link(self, interaction: discord.Interaction, button: discord.ui.Button):
        url_match = re.search(r"https?://\S+", interaction.message.content)
        if not url_match:
            await interaction.response.send_message("No URL found in message.", ephemeral=True)
            return
        await interaction.response.send_modal(EditEmbedModal(interaction.message, url_match.group(0).rstrip("`)")))


def create_bot() -> EmbedBot:
    bot = EmbedBot()

    @bot.event
    async def on_ready():
        print(f"Logged in as {bot.user} (ID: {bot.user.id})")

    @bot.event
    async def on_message(message: discord.Message):
        if message.author.bot or message.webhook_id is not None:
            return

        match = URL_PATTERN.search(message.content)
        if match:
            url = match.group(0)
            extra_text = message.content.replace(url, "").strip()
            effective_max = min(MAX_BYTES, message.guild.filesize_limit if message.guild else MAX_BYTES)
            platform_name, embed_color = get_platform_style(url)
            webhook = await get_channel_webhook(message.channel) if isinstance(message.channel, discord.TextChannel) else None

            async with message.channel.typing():
                with tempfile.TemporaryDirectory() as tmpdir:
                    try:
                        result = await asyncio.to_thread(download_video, url, tmpdir, effective_max)
                    except yt_dlp.utils.DownloadError:
                        result = None

                    if result and os.path.exists(result["path"]) and os.path.getsize(result["path"]) <= effective_max:
                        embed = discord.Embed(description=result["caption"][:4000] if result["caption"] else None, color=embed_color)
                        embed.set_author(name=result["author"], url=result["url"])
                        embed.set_footer(text=platform_name)

                        if webhook:
                            await webhook.send(content=extra_text or None, username=message.author.display_name, avatar_url=message.author.display_avatar.url, embed=embed, file=discord.File(result["path"]))
                            try:
                                await message.delete()
                            except discord.Forbidden:
                                pass
                        else:
                            await message.edit(suppress=True)
                            await message.reply(embed=embed, file=discord.File(result["path"]), mention_author=False)
                    else:
                        proxy_url = rewrite_to_proxy(url)
                        if proxy_url != url:
                            body = f"{extra_text}\n{proxy_url}".strip() if extra_text else proxy_url
                            if webhook:
                                sent_msg = await webhook.send(content=body, username=message.author.display_name, avatar_url=message.author.display_avatar.url, wait=True)
                                try:
                                    await message.delete()
                                except discord.Forbidden:
                                    pass
                            else:
                                await message.edit(suppress=True)
                                sent_msg = await message.reply(body, mention_author=False)

                            await asyncio.sleep(4)
                            refreshed = await message.channel.fetch_message(sent_msg.id)
                            if not refreshed.embeds:
                                warning = f"⚠️ Embed preview failed to load (`{proxy_url}`) — click a button below to try another proxy."
                                await update_target_message(refreshed, f"{body}\n{warning}", view=RetryEmbedView())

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
