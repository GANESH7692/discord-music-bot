import discord
from discord.ext import commands
import os
from dotenv import load_dotenv
from collections import deque
import yt_dlp
import re
import shutil
import asyncio
import logging
import traceback
from datetime import datetime

yt_dlp.utils.bug_reports_message = lambda: ''

load_dotenv()

DISCORD_BOT_TOKEN = os.getenv("DISCORD_BOT_TOKEN")
if not DISCORD_BOT_TOKEN:
    print("Error: DISCORD_BOT_TOKEN not found in environment variables.")
    exit(1)

intents = discord.Intents.default()
intents.message_content = True

bot = commands.Bot(command_prefix='/', intents=intents)

song_queue = deque()
current_song = None

ytdl_format_options = {
    'format': 'bestaudio/best',
    'postprocessors': [{
        'key': 'FFmpegExtractAudio',
        'preferredcodec': 'm4a',
        'preferredquality': '320',
    }],
    'outtmpl': 'downloads/%(title)s.%(ext)s',
    'restrictfilenames': True,
    'noplaylist': True,
    'nocheckcertificate': True,
    'quiet': True,
    'no_warnings': True,
    'http_headers': {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
    },
}

ffmpeg_options = {
    'options': '-vn',
}

ytdl = yt_dlp.YoutubeDL(ytdl_format_options)

LOG_FILE = os.path.join(os.path.dirname(__file__), "voice_errors.log")
logging.basicConfig(
    level=logging.DEBUG,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler()
    ],
)
logging.getLogger("discord").setLevel(logging.DEBUG)


@bot.event
async def on_ready():
    global song_queue, current_song
    song_queue.clear()
    current_song = None

    downloads_dir = "downloads"
    if os.path.exists(downloads_dir):
        shutil.rmtree(downloads_dir)
    os.makedirs(downloads_dir, exist_ok=True)

    print(f"We have logged in as {bot.user}")
    print("Song queue cleared and all downloaded songs deleted.")


def generate_unique_file_path(file_path):
    base, ext = os.path.splitext(file_path)
    counter = 1
    unique_file_path = file_path
    while os.path.exists(unique_file_path):
        unique_file_path = f"{base}-{counter}{ext}"
        counter += 1
    return unique_file_path


async def ensure_voice(ctx):
    if ctx.author.voice:
        channel = ctx.author.voice.channel
        if ctx.voice_client is None:
            max_attempts = 2
            for attempt in range(1, max_attempts + 1):
                try:
                    await channel.connect()
                    return True
                except Exception as e:
                    logging.error("Voice connect failed (attempt %s) - ctx=%s\n%s", attempt,
                                  {'guild': getattr(ctx.guild, 'id', None),
                                   'channel': getattr(channel, 'id', None),
                                   'author': getattr(ctx.author, 'id', None)},
                                  traceback.format_exc())
                    if attempt < max_attempts:
                        await asyncio.sleep(1)
                    else:
                        extra = ""
                        # give targeted troubleshooting advice
                        extra = (
                            "\nCommon fixes:\n"
                            "- install/upgrade 'websockets' (pip install -U websockets)\n"
                            "- make sure discord.py and aiohttp versions are compatible\n"
                            "- ensure the bot has CONNECT and SPEAK permissions\n"
                            "- ensure ffmpeg is installed and in PATH (for playback)\n"
                        )
                        try:
                            await ctx.send(f"Failed to connect to voice channel: {e}{extra}")
                        except Exception:
                            pass
                        return False
        elif ctx.voice_client.channel != channel:
            try:
                await ctx.voice_client.move_to(channel)
            except Exception as e:
                logging.error("Failed to move voice client - ctx=%s\n%s",
                              {'guild': getattr(ctx.guild, 'id', None),
                               'channel': getattr(channel, 'id', None),
                               'author': getattr(ctx.author, 'id', None)},
                              traceback.format_exc())
                extra = (
                    "\nThis can be caused by mismatched library versions or missing packages. "
                    "Check your environment and permissions (CONNECT/SPEAK)."
                )
                try:
                    await ctx.send(f"Failed to join your voice channel: {e}{extra}")
                except Exception:
                    pass
                return False
        return True
    else:
        await ctx.send("You need to be connected to a voice channel to use this command.")
        return False


async def play_next_song(ctx):
    global current_song
    try:
        if song_queue:
            current_song = song_queue.popleft()
            audio_file_path = current_song['file_path']
            if not os.path.exists(audio_file_path):
                await ctx.send("File missing, skipping to next song.")
                current_song = None
                await play_next_song(ctx)
                return
            source = discord.FFmpegPCMAudio(audio_file_path, **ffmpeg_options)
            def _after(err):
                asyncio.run_coroutine_threadsafe(after_play(ctx, audio_file_path), bot.loop)
                if err:
                    logging.error("Error during playback after callback: %s", err)
            ctx.voice_client.play(source, after=_after)
            await ctx.send(f'Now playing: **{current_song["title"]}**')
        else:
            current_song = None
            await ctx.send("No more songs in the queue. Staying in the voice channel.")
    except Exception as e:
        logging.exception("Error in play_next_song")
        try:
            await ctx.send(f"An error occurred while trying to play the next song: {e}")
        except Exception:
            pass


async def after_play(ctx, audio_file_path):
    try:
        await asyncio.sleep(1)
        try:
            if os.path.exists(audio_file_path):
                os.remove(audio_file_path)
        except Exception:
            logging.exception("Failed to remove audio file %s", audio_file_path)
        if song_queue:
            await play_next_song(ctx)
        else:
            await ctx.send("No more songs in the queue. Staying in the voice channel.")
    except Exception:
        logging.exception("Error in after_play")


@bot.command(name='play', aliases=['asd', 'p'], help='Plays a song from YouTube based on a search query or URL')
async def play(ctx, *, query: str):
    global current_song
    connected = await ensure_voice(ctx)
    if not connected:
        return

    async with ctx.typing():
        try:
            info = None
            if "youtube.com" in query or "youtu.be" in query:
                try:
                    info = ytdl.extract_info(query, download=True)
                except yt_dlp.utils.DownloadError as e:
                    await ctx.send(f"Failed to download the video: {str(e)}. It might be restricted or unavailable.")
                    return
            else:
                # search
                search_results = ytdl.extract_info(f"ytsearch:{query}", download=False)
                if 'entries' in search_results and len(search_results['entries']) > 0:
                    first = search_results['entries'][0]
                    try:
                        info = ytdl.extract_info(first['webpage_url'], download=True)
                    except yt_dlp.utils.DownloadError as e:
                        await ctx.send(f"Failed to download the video: {str(e)}.")
                        return
                else:
                    await ctx.send("Could not find any tracks matching your query.")
                    return

            # determine file path in a robust way
            try:
                # best method: ytdl.prepare_filename(info) -> returns expected filename
                audio_file_path = ytdl.prepare_filename(info)
            except Exception:
                # fallback: try to get requested_downloads entry
                audio_file_path = None
                if info and isinstance(info, dict):
                    rd = info.get('requested_downloads')
                    if rd and isinstance(rd, list) and len(rd) > 0:
                        audio_file_path = rd[0].get('filepath')
                if not audio_file_path:
                    await ctx.send("Could not determine downloaded file path.")
                    return

            unique_file_path = generate_unique_file_path(audio_file_path)
            if unique_file_path != audio_file_path:
                os.rename(audio_file_path, unique_file_path)

            title = info.get('title') if info else "Unknown title"
            song = {'title': title, 'file_path': unique_file_path}
            song_queue.append(song)
            await ctx.send(f'Added to queue: **{song["title"]}**')

            if ctx.voice_client and not ctx.voice_client.is_playing():
                await play_next_song(ctx)

        except Exception as e:
            logging.exception("Error in play command")
            await ctx.send(f'An error occurred: {str(e)}')


@bot.command(name='pause', aliases=['dsa', 'pp'], help='Pauses the song')
async def pause(ctx):
    if ctx.voice_client and ctx.voice_client.is_playing():
        ctx.voice_client.pause()
        await ctx.send("Paused ⏸")
    else:
        await ctx.send("Nothing is playing.")


@bot.command(name='resume', aliases=['r'], help='Resumes the paused song')
async def resume(ctx):
    if ctx.voice_client and ctx.voice_client.is_paused():
        ctx.voice_client.resume()
        await ctx.send("Resumed ▶️")
    else:
        await ctx.send("Nothing is paused.")


@bot.command(name='stop', aliases=['asdasd'], help='Stops the current song and clears the queue')
async def stop(ctx):
    if ctx.voice_client and (ctx.voice_client.is_playing() or ctx.voice_client.is_paused()):
        ctx.voice_client.stop()
        song_queue.clear()
        await ctx.send("Stopped the music and cleared the queue.")
    else:
        await ctx.send("Nothing is playing to stop.")


@bot.command(name='skip', aliases=['s'], help='Skips the current song')
async def skip(ctx):
    if ctx.voice_client and ctx.voice_client.is_connected():
        if ctx.voice_client.is_playing() or ctx.voice_client.is_paused():
            if song_queue:
                ctx.voice_client.stop()
                await ctx.send("Skipped the current song. Playing the next one...")
                await play_next_song(ctx)
            else:
                ctx.voice_client.stop()
                await ctx.send("Skipped current song. No more songs in the queue.")
        else:
            await ctx.send("Nothing is playing to skip.")
    else:
        await ctx.send("The bot is not connected to a voice channel.")


@bot.command(name='ts', help='Seeks to a specific timestamp in the current song')
async def time_seek(ctx, *, timestamp: str):
    global current_song
    if not current_song:
        await ctx.send("No song is currently playing.")
        return

    if ctx.voice_client and (ctx.voice_client.is_playing() or ctx.voice_client.is_paused()):
        total_seconds = parse_timestamp(timestamp)
        if total_seconds is None:
            await ctx.send("Invalid timestamp format. Use mm:ss, hh:mm:ss or 1h2m3s.")
            return
        try:
            ctx.voice_client.stop()
            ffmpeg_options_with_seek = {
                'before_options': f'-ss {total_seconds}',
                'options': '-vn'
            }
            source = discord.FFmpegPCMAudio(current_song['file_path'], **ffmpeg_options_with_seek)
            ctx.voice_client.play(source)
            await ctx.send(f"Seeked to {total_seconds // 60}m {total_seconds % 60}s.")
        except Exception as e:
            logging.exception("Error while seeking")
            await ctx.send(f"An error occurred while seeking: {e}")
    else:
        await ctx.send("No song is currently playing.")


@bot.command(name='qq', help='Displays the current song queue')
async def queue(ctx):
    if song_queue:
        queue_list = "\n".join([f"{i+1}. {song['title']}" for i, song in enumerate(song_queue)])
        await ctx.send(f"Current queue:\n{queue_list}")
    else:
        await ctx.send("The queue is empty.")


@bot.command(name='leave', help='Disconnects the bot from the voice channel')
async def leave(ctx):
    if ctx.voice_client and ctx.voice_client.is_connected():
        await ctx.voice_client.disconnect()
        await ctx.send("Disconnected from the voice channel.")
    else:
        await ctx.send("I'm not in a voice channel.")


def parse_timestamp(timestamp):
    timestamp = timestamp.strip()
    hms_match = re.fullmatch(r'(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?', timestamp)
    if hms_match and (hms_match.group(1) or hms_match.group(2) or hms_match.group(3)):
        hours = int(hms_match.group(1)) if hms_match.group(1) else 0
        minutes = int(hms_match.group(2)) if hms_match.group(2) else 0
        seconds = int(hms_match.group(3)) if hms_match.group(3) else 0
        return hours * 3600 + minutes * 60 + seconds

    # colon formats like mm:ss or hh:mm:ss
    try:
        parts = list(map(int, timestamp.split(':')))
        if len(parts) == 2:
            minutes, seconds = parts
            return minutes * 60 + seconds
        elif len(parts) == 3:
            hours, minutes, seconds = parts
            return hours * 3600 + minutes * 60 + seconds
    except Exception:
        return None

    return None


@bot.command(name='tarajuvva', help='Displays all available commands')
async def tarajuvva(ctx):
    commands_list = [
        "/play [query or URL] - Plays a song from YouTube",
        "/pause - Pauses the current song",
        "/resume - Resumes the paused song",
        "/stop - Stops the current song and clears the queue",
        "/skip - Skips the current song and plays the next one",
        "/qq - Displays the current song queue",
        "/ts [timestamp] - Seeks to a specific timestamp in the current song (e.g., 1m2s or 1:23)",
        "/leave - Disconnects the bot from the voice channel",
        "/tarajuvva - Displays all available commands"
    ]
    await ctx.send("Available Commands:\n" + "\n".join(commands_list))


bot.run(DISCORD_BOT_TOKEN)
