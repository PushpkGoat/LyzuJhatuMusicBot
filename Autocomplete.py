import discord
from discord import app_commands
from discord.ext import commands, tasks
from discord.ui import Button, View, Select
import yt_dlp
import asyncio
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
import os
from dotenv import load_dotenv
from datetime import datetime, timedelta
import random
import json
from collections import deque
import aiohttp
import re

load_dotenv()

# Spotify setup
sp = spotipy.Spotify(auth_manager=SpotifyClientCredentials(
    client_id=os.getenv("SPOTIFY_CLIENT_ID"),
    client_secret=os.getenv("SPOTIFY_CLIENT_SECRET")
))

intents = discord.Intents.all()
bot = commands.Bot(command_prefix="!", intents=intents)

# OPTIMIZED yt-dlp for autocomplete
ytdl_autocomplete = yt_dlp.YoutubeDL({
    'format': 'bestaudio',
    'quiet': True,
    'no_warnings': True,
    'extract_flat': True,
    'skip_download': True,
    'ignoreerrors': True,
})

# yt-dlp for actual playing - FILTER OUT SHORTS
ytdl_format_options = {
    'format': 'bestaudio/best',
    'outtmpl': '%(extractor)s-%(id)s-%(title)s.%(ext)s',
    'restrictfilenames': True,
    'noplaylist': False,
    'nocheckcertificate': True,
    'ignoreerrors': False,
    'logtostderr': False,
    'quiet': True,
    'no_warnings': True,
    'default_search': 'ytsearch',
    'source_address': '0.0.0.0',
}

ffmpeg_options = {
    'before_options': '-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5',
    'options': '-vn'
}

ytdl = yt_dlp.YoutubeDL(ytdl_format_options)

# Cache for autocomplete
autocomplete_cache = {}

class YTDLSource(discord.PCMVolumeTransformer):
    def __init__(self, source, *, data, volume=0.5, bass_boost=False, nightcore=False):
        super().__init__(source, volume)
        self.data = data
        self.title = data.get('title')
        self.url = data.get('url')
        self.webpage_url = data.get('webpage_url')
        self.thumbnail = data.get('thumbnail')
        self.duration = data.get('duration', 0)
        self.author = data.get('uploader', 'Unknown')

    @classmethod
    async def from_url(cls, url, *, loop=None, stream=True, volume=0.5, bass_boost=False, nightcore=False):
        loop = loop or asyncio.get_event_loop()
        data = await loop.run_in_executor(None, lambda: ytdl.extract_info(url, download=not stream))

        if 'entries' in data:
            data = data['entries'][0]

        filename = data['url'] if stream else ytdl.prepare_filename(data)
        
        # Apply audio filters
        audio_filters = []
        if bass_boost:
            audio_filters.append('bass=g=10')
        if nightcore:
            audio_filters.append('asetrate=48000*1.25,aresample=48000')
        
        ffmpeg_opts = ffmpeg_options.copy()
        if audio_filters:
            filter_string = ','.join(audio_filters)
            ffmpeg_opts['options'] = f'-vn -af "{filter_string}"'
        
        return cls(discord.FFmpegPCMAudio(filename, **ffmpeg_opts), data=data, volume=volume, bass_boost=bass_boost, nightcore=nightcore)

# Music queue per guild
music_queues = {}
song_history = {}
user_playlists = {}
vote_data = {}
now_playing_messages = {}
always_playing = {}
user_favorites = {}

class LoopMode:
    OFF = 0
    TRACK = 1
    QUEUE = 2

class MusicQueue:
    def __init__(self):
        self.queue = []
        self.current = None
        self.loop_mode = LoopMode.OFF
        self.volume = 50
        self.autoplay = False
        self.bass_boost = False
        self.nightcore = False
        self.always_on = False
        
    def add(self, item):
        self.queue.append(item)
    
    def get_next(self):
        if self.loop_mode == LoopMode.TRACK and self.current:
            return self.current
        
        if self.queue:
            self.current = self.queue.pop(0)
            
            if self.loop_mode == LoopMode.QUEUE:
                self.queue.append(self.current)
            
            return self.current
        return None
    
    def clear(self):
        self.queue.clear()
        self.current = None

def format_duration(seconds):
    """Fixed to handle both int and float"""
    if not seconds:
        return "Unknown"
    
    # Convert to int to avoid format errors
    seconds = int(seconds)
    
    hours = seconds // 3600
    mins = (seconds % 3600) // 60
    secs = seconds % 60
    
    if hours > 0:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"

def is_short(duration):
    """Check if video is a YouTube Short"""
    if not duration:
        return False
    return int(duration) < 60

def load_data():
    """Load saved data"""
    global user_playlists, always_playing, user_favorites
    try:
        with open("playlists.json", "r") as f:
            user_playlists = json.load(f)
    except FileNotFoundError:
        user_playlists = {}
    
    try:
        with open("settings.json", "r") as f:
            data = json.load(f)
            always_playing = {int(k): v for k, v in data.get("always_playing", {}).items()}
    except FileNotFoundError:
        always_playing = {}
    
    try:
        with open("favorites.json", "r") as f:
            user_favorites = json.load(f)
    except FileNotFoundError:
        user_favorites = {}

def save_data():
    """Save data"""
    with open("playlists.json", "w") as f:
        json.dump(user_playlists, f, indent=4)
    
    with open("settings.json", "w") as f:
        json.dump({"always_playing": always_playing}, f, indent=4)
    
    with open("favorites.json", "w") as f:
        json.dump(user_favorites, f, indent=4)

# Loop Mode Selection View
class LoopModeView(View):
    def __init__(self, guild_id):
        super().__init__(timeout=60)
        self.guild_id = guild_id
    
    @discord.ui.button(label="➡️ Loop Off", style=discord.ButtonStyle.secondary)
    async def loop_off(self, interaction: discord.Interaction, button: Button):
        if self.guild_id in music_queues:
            music_queues[self.guild_id].loop_mode = LoopMode.OFF
        
        embed = discord.Embed(
            title="➡️ Loop: Off",
            description="Loop mode disabled",
            color=0x95A5A6
        )
        await interaction.response.edit_message(embed=embed, view=None)
        self.stop()
    
    @discord.ui.button(label="🔂 Loop Track", style=discord.ButtonStyle.success)
    async def loop_track(self, interaction: discord.Interaction, button: Button):
        if self.guild_id in music_queues:
            music_queues[self.guild_id].loop_mode = LoopMode.TRACK
        
        embed = discord.Embed(
            title="🔂 Loop: Current Track",
            description="Will repeat the current song",
            color=0x2ECC71
        )
        await interaction.response.edit_message(embed=embed, view=None)
        self.stop()
    
    @discord.ui.button(label="🔁 Loop Queue", style=discord.ButtonStyle.primary)
    async def loop_queue(self, interaction: discord.Interaction, button: Button):
        if self.guild_id in music_queues:
            music_queues[self.guild_id].loop_mode = LoopMode.QUEUE
        
        embed = discord.Embed(
            title="🔁 Loop: Queue",
            description="Will repeat the entire queue",
            color=0x3498DB
        )
        await interaction.response.edit_message(embed=embed, view=None)
        self.stop()

# Advanced Music Control Buttons
class MusicControlView(View):
    def __init__(self, guild_id):
        super().__init__(timeout=None)
        self.guild_id = guild_id
    
    @discord.ui.button(label="⏮️", style=discord.ButtonStyle.secondary, custom_id="previous")
    async def previous_button(self, interaction: discord.Interaction, button: Button):
        guild_id = self.guild_id
        
        if guild_id not in song_history or len(song_history[guild_id]) < 2:
            return await interaction.response.send_message("❌ No previous song!", ephemeral=True)
        
        song_history[guild_id].pop()
        prev_song = song_history[guild_id].pop()
        
        if interaction.guild.voice_client and interaction.guild.voice_client.is_playing():
            interaction.guild.voice_client.stop()
        
        if guild_id in music_queues:
            music_queues[guild_id].queue.insert(0, prev_song)
        
        await interaction.response.send_message("⏮️ Playing previous!", ephemeral=True)
    
    @discord.ui.button(label="⏯️", style=discord.ButtonStyle.primary, custom_id="pause_resume")
    async def pause_resume_button(self, interaction: discord.Interaction, button: Button):
        vc = interaction.guild.voice_client
        
        if not vc:
            return await interaction.response.send_message("❌ Not in voice!", ephemeral=True)
        
        if vc.is_playing():
            vc.pause()
            await interaction.response.send_message("⏸️ Paused!", ephemeral=True)
        elif vc.is_paused():
            vc.resume()
            await interaction.response.send_message("▶️ Resumed!", ephemeral=True)
    
    @discord.ui.button(label="⏭️", style=discord.ButtonStyle.primary, custom_id="skip")
    async def skip_button(self, interaction: discord.Interaction, button: Button):
        vc = interaction.guild.voice_client
        
        if not vc or not vc.is_playing():
            return await interaction.response.send_message("❌ Nothing playing!", ephemeral=True)
        
        vc.stop()
        await interaction.response.send_message("⏭️ Skipped!", ephemeral=True)
    
    @discord.ui.button(label="🔀", style=discord.ButtonStyle.secondary, custom_id="shuffle")
    async def shuffle_button(self, interaction: discord.Interaction, button: Button):
        guild_id = self.guild_id
        
        if guild_id not in music_queues or len(music_queues[guild_id].queue) < 2:
            return await interaction.response.send_message("❌ Not enough songs!", ephemeral=True)
        
        random.shuffle(music_queues[guild_id].queue)
        await interaction.response.send_message("🔀 Shuffled!", ephemeral=True)
    
    @discord.ui.button(label="🔁", style=discord.ButtonStyle.secondary, custom_id="loop")
    async def loop_button(self, interaction: discord.Interaction, button: Button):
        guild_id = self.guild_id
        
        if guild_id not in music_queues:
            return await interaction.response.send_message("❌ No queue!", ephemeral=True)
        
        queue = music_queues[guild_id]
        
        current_mode = "Off"
        if queue.loop_mode == LoopMode.TRACK:
            current_mode = "Track"
        elif queue.loop_mode == LoopMode.QUEUE:
            current_mode = "Queue"
        
        embed = discord.Embed(
            title="🔁 Loop Mode",
            description=f"**Current:** {current_mode}\n\nChoose:",
            color=0x3498DB
        )
        
        view = LoopModeView(guild_id)
        await interaction.response.send_message(embed=embed, view=view, ephemeral=True)
    
    @discord.ui.button(label="⏹️", style=discord.ButtonStyle.danger, custom_id="stop", row=1)
    async def stop_button(self, interaction: discord.Interaction, button: Button):
        guild_id = self.guild_id
        
        if guild_id in music_queues:
            music_queues[guild_id].clear()
        
        if interaction.guild.voice_client:
            interaction.guild.voice_client.stop()
            await interaction.guild.voice_client.disconnect()
        
        await interaction.response.send_message("⏹️ Stopped!", ephemeral=True)
    
    @discord.ui.button(label="📋 Queue", style=discord.ButtonStyle.secondary, custom_id="queue_view", row=1)
    async def queue_button(self, interaction: discord.Interaction, button: Button):
        guild_id = self.guild_id
        
        if guild_id not in music_queues:
            return await interaction.response.send_message("❌ Queue empty!", ephemeral=True)
        
        queue = music_queues[guild_id]
        
        embed = discord.Embed(title="📋 Music Queue", color=0x3498DB)
        
        if queue.current:
            embed.add_field(
                name="🎵 Now Playing",
                value=f"**{queue.current['title']}**\n`{format_duration(queue.current.get('duration'))}`",
                inline=False
            )
        
        if queue.queue:
            queue_list = []
            total_duration = 0
            for i, song in enumerate(queue.queue[:10], 1):
                duration = song.get('duration', 0)
                total_duration += duration
                queue_list.append(f"`{i}.` **{song['title'][:40]}** • `{format_duration(duration)}`")
            
            embed.add_field(
                name=f"📝 Up Next ({len(queue.queue)} songs)",
                value="\n".join(queue_list),
                inline=False
            )
            
            embed.set_footer(text=f"Total: {format_duration(total_duration)}")
        else:
            if not queue.current:
                return await interaction.response.send_message("❌ Queue empty!", ephemeral=True)
        
        await interaction.response.send_message(embed=embed, ephemeral=True)
    
    @discord.ui.button(label="🔊 Volume", style=discord.ButtonStyle.secondary, custom_id="volume", row=1)
    async def volume_button(self, interaction: discord.Interaction, button: Button):
        view = VolumeControlView(self.guild_id)
        await interaction.response.send_message("🔊 Volume Control:", view=view, ephemeral=True)
    
    @discord.ui.button(label="❤️ Favorite", style=discord.ButtonStyle.secondary, custom_id="favorite", row=1)
    async def favorite_button(self, interaction: discord.Interaction, button: Button):
        guild_id = self.guild_id
        
        if guild_id not in music_queues or not music_queues[guild_id].current:
            return await interaction.response.send_message("❌ Nothing playing!", ephemeral=True)
        
        user_id = str(interaction.user.id)
        current = music_queues[guild_id].current
        
        if user_id not in user_favorites:
            user_favorites[user_id] = []
        
        if any(fav.get('url') == current.get('url') for fav in user_favorites[user_id]):
            return await interaction.response.send_message("❤️ Already favorited!", ephemeral=True)
        
        user_favorites[user_id].append(current)
        save_data()
        
        await interaction.response.send_message(f"❤️ Favorited!", ephemeral=True)

class VolumeControlView(View):
    def __init__(self, guild_id):
        super().__init__(timeout=60)
        self.guild_id = guild_id
    
    @discord.ui.button(label="🔇 0%", style=discord.ButtonStyle.danger)
    async def mute(self, interaction: discord.Interaction, button: Button):
        await self.set_volume(interaction, 0)
    
    @discord.ui.button(label="🔉 25%", style=discord.ButtonStyle.secondary)
    async def vol_25(self, interaction: discord.Interaction, button: Button):
        await self.set_volume(interaction, 25)
    
    @discord.ui.button(label="🔉 50%", style=discord.ButtonStyle.primary)
    async def vol_50(self, interaction: discord.Interaction, button: Button):
        await self.set_volume(interaction, 50)
    
    @discord.ui.button(label="🔊 75%", style=discord.ButtonStyle.primary)
    async def vol_75(self, interaction: discord.Interaction, button: Button):
        await self.set_volume(interaction, 75)
    
    @discord.ui.button(label="🔊 100%", style=discord.ButtonStyle.success)
    async def vol_100(self, interaction: discord.Interaction, button: Button):
        await self.set_volume(interaction, 100)
    
    @discord.ui.button(label="🔊 150%", style=discord.ButtonStyle.success, row=1)
    async def vol_150(self, interaction: discord.Interaction, button: Button):
        await self.set_volume(interaction, 150)
    
    @discord.ui.button(label="🔊 200%", style=discord.ButtonStyle.success, row=1)
    async def vol_200(self, interaction: discord.Interaction, button: Button):
        await self.set_volume(interaction, 200)
    
    async def set_volume(self, interaction: discord.Interaction, volume: int):
        vc = interaction.guild.voice_client
        
        if not vc or not vc.source:
            return await interaction.response.send_message("❌ Nothing playing!", ephemeral=True)
        
        vc.source.volume = volume / 100
        
        if self.guild_id in music_queues:
            music_queues[self.guild_id].volume = volume
        
        embed = discord.Embed(
            title="🔊 Volume",
            description=f"Set to **{volume}%**",
            color=0x3498DB
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

async def play_next(guild, channel):
    """Play next song"""
    guild_id = guild.id
    
    if guild_id not in music_queues:
        return
    
    queue = music_queues[guild_id]
    next_song = queue.get_next()
    
    if next_song:
        try:
            volume = queue.volume / 100
            player = await YTDLSource.from_url(
                next_song['url'],
                loop=bot.loop,
                stream=True,
                volume=volume,
                bass_boost=queue.bass_boost,
                nightcore=queue.nightcore
            )
            
            if guild_id not in song_history:
                song_history[guild_id] = deque(maxlen=50)
            song_history[guild_id].append(next_song)
            
            def after_playing(error):
                if error:
                    print(f'Player error: {error}')
                coro = play_next(guild, channel)
                fut = asyncio.run_coroutine_threadsafe(coro, bot.loop)
                try:
                    fut.result()
                except Exception as e:
                    print(f'Error: {e}')
            
            guild.voice_client.play(player, after=after_playing)
            
            embed = discord.Embed(
                title="🎵 Now Playing",
                description=f"**{player.title}**\n*{player.author}*",
                color=0x9B59B6
            )
            
            embed.add_field(name="⏱️ Duration", value=f"`{format_duration(player.duration)}`", inline=True)
            embed.add_field(name="🔊 Volume", value=f"`{queue.volume}%`", inline=True)
            
            loop_status = "Off"
            if queue.loop_mode == LoopMode.TRACK:
                loop_status = "🔂 Track"
            elif queue.loop_mode == LoopMode.QUEUE:
                loop_status = "🔁 Queue"
            embed.add_field(name="Loop", value=f"`{loop_status}`", inline=True)
            
            effects = []
            if queue.bass_boost:
                effects.append("🎸 Bass")
            if queue.nightcore:
                effects.append("⚡ Nightcore")
            if queue.autoplay:
                effects.append("🤖 Auto")
            
            if effects:
                embed.add_field(name="🎛️ Effects", value=" • ".join(effects), inline=False)
            
            if not queue.queue:
                embed.add_field(name="📋 Queue", value="`Empty`", inline=True)
            else:
                embed.add_field(name="📋 Next", value=f"`{len(queue.queue)} songs`", inline=True)
            
            if player.thumbnail:
                embed.set_thumbnail(url=player.thumbnail)
            
            embed.set_footer(text="🎶 No YouTube Shorts!")
            embed.timestamp = datetime.now()
            
            if guild_id in now_playing_messages:
                try:
                    await now_playing_messages[guild_id].delete()
                except:
                    pass
            
            view = MusicControlView(guild_id)
            msg = await channel.send(embed=embed, view=view)
            now_playing_messages[guild_id] = msg
            
        except Exception as e:
            print(f"Play error: {e}")
            await channel.send(f"❌ Error, skipping...")
            await play_next(guild, channel)
    else:
        if queue.autoplay or queue.always_on or (guild_id in always_playing and always_playing[guild_id]):
            asyncio.create_task(autoplay_similar(guild, channel))
        else:
            await asyncio.sleep(180)
            if guild.voice_client and not guild.voice_client.is_playing():
                if not (queue.always_on or (guild_id in always_playing and always_playing[guild_id])):
                    await guild.voice_client.disconnect()
                    await channel.send("👋 Disconnected")

async def autoplay_similar(guild, channel):
    """Fast autoplay"""
    guild_id = guild.id
    
    if guild_id not in song_history or not song_history[guild_id]:
        await autoplay_random(guild, channel)
        return
    
    last_song = song_history[guild_id][-1]
    
    try:
        title_parts = last_song['title'].split('-')
        if len(title_parts) >= 2:
            artist = title_parts[0].strip()
            search_query = f"{artist} official audio -short"
        else:
            search_query = f"{last_song['title'][:50]} official -short"
        
        data = await bot.loop.run_in_executor(
            None,
            lambda: ytdl.extract_info(f"ytsearch3:{search_query}", download=False)
        )
        
        if 'entries' in data and data['entries']:
            played_urls = {song['url'] for song in song_history[guild_id]}
            
            available = [
                e for e in data['entries']
                if e.get('webpage_url') not in played_urls
                and not is_short(e.get('duration'))
                and e.get('duration', 0) > 60
            ]
            
            similar_song = available[0] if available else data['entries'][0]
            
            song_info = {
                'url': similar_song['webpage_url'],
                'title': similar_song['title'],
                'thumbnail': similar_song.get('thumbnail'),
                'duration': similar_song.get('duration')
            }
            
            if guild_id in music_queues:
                music_queues[guild_id].add(song_info)
                await channel.send(f"🤖 **Autoplay:** {song_info['title'][:60]}")
                await play_next(guild, channel)
    except Exception as e:
        print(f"Autoplay error: {e}")
        await autoplay_random(guild, channel)

async def autoplay_random(guild, channel):
    """Random popular song"""
    try:
        queries = [
            "top hits 2024 official -short",
            "popular music official -short",
            "trending songs official -short"
        ]
        
        query = random.choice(queries)
        data = await bot.loop.run_in_executor(
            None,
            lambda: ytdl.extract_info(f"ytsearch2:{query}", download=False)
        )
        
        if 'entries' in data and data['entries']:
            valid = [e for e in data['entries'] if not is_short(e.get('duration')) and e.get('duration', 0) > 60]
            random_song = valid[0] if valid else data['entries'][0]
            
            song_info = {
                'url': random_song['webpage_url'],
                'title': random_song['title'],
                'thumbnail': random_song.get('thumbnail'),
                'duration': random_song.get('duration')
            }
            
            guild_id = guild.id
            if guild_id in music_queues:
                music_queues[guild_id].add(song_info)
                await channel.send(f"🤖 **Autoplay:** {song_info['title'][:60]}")
                await play_next(guild, channel)
    except Exception as e:
        print(f"Random autoplay error: {e}")

# FIXED AUTOCOMPLETE
async def song_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """Ultra-fast autocomplete"""
    if len(current) < 2:
        return [app_commands.Choice(name="Type at least 2 characters...", value="search")]
    
    cache_key = current.lower().strip()
    if cache_key in autocomplete_cache:
        return autocomplete_cache[cache_key]
    
    try:
        def search():
            try:
                return ytdl_autocomplete.extract_info(f"ytsearch5:{current} official", download=False)
            except:
                return None
        
        data = await asyncio.wait_for(bot.loop.run_in_executor(None, search), timeout=1.5)
        
        if not data or 'entries' not in data:
            return [app_commands.Choice(name=f"🔍 Search: {current}", value=current)]
        
        choices = []
        for video in data['entries'][:5]:
            if not video:
                continue
            
            title = video.get('title', 'Unknown')
            uploader = video.get('uploader', '')
            duration = video.get('duration', 0)
            
            if duration and duration < 60:
                continue
            
            duration_str = format_duration(duration) if duration else "Live"
            
            if uploader:
                display = f"{title[:45]} - {uploader[:20]} [{duration_str}]"
            else:
                display = f"{title[:60]} [{duration_str}]"
            
            if len(display) > 100:
                display = display[:97] + "..."
            
            value = title[:100]
            choices.append(app_commands.Choice(name=display, value=value))
        
        if choices:
            autocomplete_cache[cache_key] = choices
        
        return choices if choices else [app_commands.Choice(name=f"🔍 Search: {current}", value=current)]
    
    except asyncio.TimeoutError:
        return [app_commands.Choice(name=f"🔍 Search: {current}", value=current)]
    except Exception as e:
        print(f"Autocomplete error: {e}")
        return [app_commands.Choice(name=f"🔍 Search: {current}", value=current)]

@tasks.loop(minutes=10)
async def clear_autocomplete_cache():
    global autocomplete_cache
    autocomplete_cache.clear()
    print("🧹 Cache cleared")

async def playlist_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    user_id = str(interaction.user.id)
    
    if user_id not in user_playlists:
        return []
    
    choices = []
    for name in user_playlists[user_id].keys():
        if current.lower() in name.lower():
            choices.append(app_commands.Choice(name=name, value=name))
    
    return choices[:25]

@bot.tree.command(name="play", description="🎵 Play music")
@app_commands.describe(query="Song name or URL")
@app_commands.autocomplete(query=song_autocomplete)
async def play(interaction: discord.Interaction, query: str):
    await interaction.response.defer()
    
    if not interaction.user.voice:
        return await interaction.followup.send("❌ Join VC first!")
    
    if not interaction.guild.voice_client:
        try:
            await interaction.user.voice.channel.connect()
        except Exception as e:
            return await interaction.followup.send(f"❌ Connection failed: {e}")
    
    guild_id = interaction.guild.id
    if guild_id not in music_queues:
        music_queues[guild_id] = MusicQueue()
    
    # Spotify handling
    if "spotify.com" in query:
        if "/track/" in query:
            track_id = query.split("/track/")[1].split("?")[0]
            track_info = sp.track(track_id)
            query = f"{track_info['name']} {track_info['artists'][0]['name']} official"
        
        elif "/playlist/" in query:
            playlist_id = query.split("/playlist/")[1].split("?")[0]
            results = sp.playlist_tracks(playlist_id, limit=50)
            
            added = 0
            for item in results['items']:
                if item and item.get('track'):
                    track = item['track']
                    sq = f"{track['name']} {track['artists'][0]['name']} official"
                    
                    try:
                        data = await bot.loop.run_in_executor(None, lambda q=sq: ytdl.extract_info(f"ytsearch:{q}", download=False))
                        
                        if 'entries' in data and data['entries']:
                            vid = None
                            for e in data['entries']:
                                if not is_short(e.get('duration')):
                                    vid = e
                                    break
                            
                            if vid:
                                si = {
                                    'url': vid['webpage_url'],
                                    'title': vid['title'],
                                    'thumbnail': vid.get('thumbnail'),
                                    'duration': vid.get('duration')
                                }
                                music_queues[guild_id].add(si)
                                added += 1
                    except:
                        continue
            
            embed = discord.Embed(title="✅ Spotify Playlist", description=f"Added **{added}** tracks", color=0x1DB954)
            await interaction.followup.send(embed=embed)
            
            if not interaction.guild.voice_client.is_playing():
                await play_next(interaction.guild, interaction.channel)
            return
    
    # YouTube search
    try:
        sq = query if query.startswith('http') else f"ytsearch:{query} official -short"
        data = await bot.loop.run_in_executor(None, lambda: ytdl.extract_info(sq, download=False))
        
        if 'entries' in data:
            vid = None
            for e in data['entries']:
                if not is_short(e.get('duration')):
                    vid = e
                    break
            
            if not vid:
                return await interaction.followup.send("❌ Only YouTube Shorts found!")
            
            data = vid
        
        if is_short(data.get('duration')):
            return await interaction.followup.send("❌ This is a YouTube Short!")
        
        si = {
            'url': data['webpage_url'],
            'title': data['title'],
            'thumbnail': data.get('thumbnail'),
            'duration': data.get('duration')
        }
        
        music_queues[guild_id].add(si)
        
        if not interaction.guild.voice_client.is_playing():
            await play_next(interaction.guild, interaction.channel)
            await interaction.followup.send("✅ Playing!")
        else:
            embed = discord.Embed(title="➕ Added", description=f"**{si['title']}**", color=0x3498DB)
            
            if si['thumbnail']:
                embed.set_thumbnail(url=si['thumbnail'])
            
            embed.add_field(name="Position", value=f"`#{len(music_queues[guild_id].queue)}`", inline=True)
            embed.add_field(name="Duration", value=f"`{format_duration(si['duration'])}`", inline=True)
            
            await interaction.followup.send(embed=embed)
    
    except Exception as e:
        print(f"Play error: {e}")
        await interaction.followup.send(f"❌ Error: {str(e)[:200]}")

# [ALL OTHER COMMANDS - pause, resume, skip, stop, queue, etc.]
# Including them all below:

@bot.tree.command(name="pause", description="⏸️ Pause")
async def pause(interaction: discord.Interaction):
    if interaction.guild.voice_client and interaction.guild.voice_client.is_playing():
        interaction.guild.voice_client.pause()
        await interaction.response.send_message("⏸️ Paused")
    else:
        await interaction.response.send_message("❌ Nothing playing!")

@bot.tree.command(name="resume", description="▶️ Resume")
async def resume(interaction: discord.Interaction):
    if interaction.guild.voice_client and interaction.guild.voice_client.is_paused():
        interaction.guild.voice_client.resume()
        await interaction.response.send_message("▶️ Resumed")
    else:
        await interaction.response.send_message("❌ Not paused!")

@bot.tree.command(name="skip", description="⏭️ Skip")
async def skip(interaction: discord.Interaction):
    if interaction.guild.voice_client and interaction.guild.voice_client.is_playing():
        interaction.guild.voice_client.stop()
        await interaction.response.send_message("⏭️ Skipped")
    else:
        await interaction.response.send_message("❌ Nothing playing!")

@bot.tree.command(name="stop", description="⏹️ Stop")
async def stop(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    if guild_id in music_queues:
        music_queues[guild_id].clear()
    
    if interaction.guild.voice_client:
        interaction.guild.voice_client.stop()
        await interaction.guild.voice_client.disconnect()
    
    await interaction.response.send_message("⏹️ Stopped")

@bot.tree.command(name="queue", description="📋 Queue")
async def queue_cmd(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues:
        return await interaction.response.send_message("❌ Queue empty!")
    
    queue = music_queues[guild_id]
    embed = discord.Embed(title="📋 Queue", color=0x3498DB)
    
    if queue.current:
        embed.add_field(name="🎵 Now", value=f"**{queue.current['title']}**\n`{format_duration(queue.current.get('duration'))}`", inline=False)
    
    if queue.queue:
        ql = []
        total = 0
        for i, s in enumerate(queue.queue[:10], 1):
            d = s.get('duration', 0)
            total += d
            ql.append(f"`{i}.` **{s['title'][:40]}** • `{format_duration(d)}`")
        
        embed.add_field(name=f"📝 Next ({len(queue.queue)})", value="\n".join(ql), inline=False)
        embed.set_footer(text=f"Total: {format_duration(total)}")
    else:
        if not queue.current:
            return await interaction.response.send_message("❌ Empty!")
    
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="nowplaying", description="🎵 Now playing")
async def nowplaying(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues or not music_queues[guild_id].current:
        return await interaction.response.send_message("❌ Nothing playing!")
    
    cur = music_queues[guild_id].current
    queue = music_queues[guild_id]
    
    embed = discord.Embed(title="🎵 Now Playing", description=f"**{cur['title']}**", color=0x9B59B6)
    
    if cur.get('thumbnail'):
        embed.set_image(url=cur['thumbnail'])
    
    embed.add_field(name="⏱️ Duration", value=f"`{format_duration(cur.get('duration'))}`", inline=True)
    embed.add_field(name="🔊 Volume", value=f"`{queue.volume}%`", inline=True)
    
    loop_s = "Off"
    if queue.loop_mode == LoopMode.TRACK:
        loop_s = "🔂 Track"
    elif queue.loop_mode == LoopMode.QUEUE:
        loop_s = "🔁 Queue"
    embed.add_field(name="Loop", value=f"`{loop_s}`", inline=True)
    
    effects = []
    if queue.bass_boost:
        effects.append("🎸 Bass")
    if queue.nightcore:
        effects.append("⚡ Nightcore")
    if queue.autoplay:
        effects.append("🤖 Auto")
    
    if effects:
        embed.add_field(name="🎛️ Active", value=" • ".join(effects), inline=False)
    
    embed.set_footer(text="No Shorts!")
    embed.timestamp = datetime.now()
    
    view = MusicControlView(guild_id)
    await interaction.response.send_message(embed=embed, view=view)

@bot.tree.command(name="loop", description="🔁 Loop mode")
async def loop_cmd(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues:
        return await interaction.response.send_message("❌ Nothing playing!")
    
    queue = music_queues[guild_id]
    
    cur = "Off"
    if queue.loop_mode == LoopMode.TRACK:
        cur = "Track"
    elif queue.loop_mode == LoopMode.QUEUE:
        cur = "Queue"
    
    embed = discord.Embed(title="🔁 Loop", description=f"**Current:** {cur}\n\nChoose:", color=0x3498DB)
    
    view = LoopModeView(guild_id)
    await interaction.response.send_message(embed=embed, view=view)

@bot.tree.command(name="shuffle", description="🔀 Shuffle")
async def shuffle(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues or len(music_queues[guild_id].queue) < 2:
        return await interaction.response.send_message("❌ Not enough songs!")
    
    random.shuffle(music_queues[guild_id].queue)
    await interaction.response.send_message(f"🔀 Shuffled **{len(music_queues[guild_id].queue)}** songs")

@bot.tree.command(name="clear", description="🗑️ Clear")
async def clear(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues or not music_queues[guild_id].queue:
        return await interaction.response.send_message("❌ Already empty!")
    
    count = len(music_queues[guild_id].queue)
    music_queues[guild_id].queue.clear()
    
    await interaction.response.send_message(f"🗑️ Cleared **{count}** songs")

@bot.tree.command(name="volume", description="🔊 Volume")
@app_commands.describe(level="0-200")
async def volume(interaction: discord.Interaction, level: int):
    if level < 0 or level > 200:
        return await interaction.response.send_message("❌ 0-200 only!")
    
    vc = interaction.guild.voice_client
    
    if not vc or not vc.source:
        return await interaction.response.send_message("❌ Nothing playing!")
    
    vc.source.volume = level / 100
    
    guild_id = interaction.guild.id
    if guild_id in music_queues:
        music_queues[guild_id].volume = level
    
    await interaction.response.send_message(f"🔊 Volume: **{level}%**")

@bot.tree.command(name="history", description="📜 History")
async def history(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in song_history or not song_history[guild_id]:
        return await interaction.response.send_message("❌ No history!")
    
    embed = discord.Embed(title="📜 History", color=0x9B59B6)
    
    hl = []
    for i, s in enumerate(list(song_history[guild_id])[-15:][::-1], 1):
        d = format_duration(s.get('duration', 0))
        hl.append(f"`{i}.` **{s['title'][:45]}** • `{d}`")
    
    embed.description = "\n".join(hl)
    embed.set_footer(text="Last 15")
    
    await interaction.response.send_message(embed=embed)

# Playlists
playlist_group = app_commands.Group(name="playlist", description="Playlists")

@playlist_group.command(name="save", description="💾 Save")
@app_commands.describe(name="Name")
async def playlist_save(interaction: discord.Interaction, name: str):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues or (not music_queues[guild_id].queue and not music_queues[guild_id].current):
        return await interaction.response.send_message("❌ Nothing to save!", ephemeral=True)
    
    user_id = str(interaction.user.id)
    
    if user_id not in user_playlists:
        user_playlists[user_id] = {}
    
    tracks = []
    queue = music_queues[guild_id]
    
    if queue.current:
        tracks.append(queue.current)
    
    tracks.extend(queue.queue)
    
    user_playlists[user_id][name] = tracks
    save_data()
    
    await interaction.response.send_message(f"✅ Saved **{name}** ({len(tracks)} songs)")

@playlist_group.command(name="load", description="📂 Load")
@app_commands.describe(name="Name")
@app_commands.autocomplete(name=playlist_autocomplete)
async def playlist_load(interaction: discord.Interaction, name: str):
    await interaction.response.defer()
    
    if not interaction.user.voice:
        return await interaction.followup.send("❌ Join VC!")
    
    user_id = str(interaction.user.id)
    
    if user_id not in user_playlists or name not in user_playlists[user_id]:
        return await interaction.followup.send(f"❌ Not found!")
    
    if not interaction.guild.voice_client:
        try:
            await interaction.user.voice.channel.connect()
        except Exception as e:
            return await interaction.followup.send(f"❌ Failed: {e}")
    
    guild_id = interaction.guild.id
    if guild_id not in music_queues:
        music_queues[guild_id] = MusicQueue()
    
    tracks = user_playlists[user_id][name]
    
    for t in tracks:
        music_queues[guild_id].add(t)
    
    await interaction.followup.send(f"✅ Loaded **{name}** ({len(tracks)} songs)")
    
    if not interaction.guild.voice_client.is_playing():
        await play_next(interaction.guild, interaction.channel)

@playlist_group.command(name="list", description="📋 List")
async def playlist_list(interaction: discord.Interaction):
    user_id = str(interaction.user.id)
    
    if user_id not in user_playlists or not user_playlists[user_id]:
        return await interaction.response.send_message("❌ No playlists!", ephemeral=True)
    
    embed = discord.Embed(title="📋 Your Playlists", color=0x3498DB)
    
    for n, t in user_playlists[user_id].items():
        total = sum(tr.get('duration', 0) for tr in t)
        embed.add_field(name=f"🎵 {n}", value=f"{len(t)} songs • {format_duration(total)}", inline=True)
    
    embed.set_footer(text=f"Total: {len(user_playlists[user_id])}")
    
    await interaction.response.send_message(embed=embed)

@playlist_group.command(name="delete", description="🗑️ Delete")
@app_commands.describe(name="Name")
@app_commands.autocomplete(name=playlist_autocomplete)
async def playlist_delete(interaction: discord.Interaction, name: str):
    user_id = str(interaction.user.id)
    
    if user_id not in user_playlists or name not in user_playlists[user_id]:
        return await interaction.response.send_message(f"❌ Not found!", ephemeral=True)
    
    del user_playlists[user_id][name]
    save_data()
    
    await interaction.response.send_message(f"🗑️ Deleted **{name}**")

bot.tree.add_command(playlist_group)

# Premium features
@bot.tree.command(name="autoplay", description="🤖 Autoplay")
async def autoplay(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues:
        music_queues[guild_id] = MusicQueue()
    
    queue = music_queues[guild_id]
    queue.autoplay = not queue.autoplay
    
    status = "ON ✅" if queue.autoplay else "OFF ❌"
    await interaction.response.send_message(f"🤖 Autoplay: {status}")

@bot.tree.command(name="bassboost", description="🎸 Bass boost")
async def bassboost(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues:
        return await interaction.response.send_message("❌ Nothing playing!")
    
    queue = music_queues[guild_id]
    queue.bass_boost = not queue.bass_boost
    
    status = "ON ✅" if queue.bass_boost else "OFF ❌"
    await interaction.response.send_message(f"🎸 Bass Boost: {status}\n(Skip to hear effect)")

@bot.tree.command(name="nightcore", description="⚡ Nightcore")
async def nightcore(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues:
        return await interaction.response.send_message("❌ Nothing playing!")
    
    queue = music_queues[guild_id]
    queue.nightcore = not queue.nightcore
    
    status = "ON ✅" if queue.nightcore else "OFF ❌"
    await interaction.response.send_message(f"⚡ Nightcore: {status}\n(Skip to hear effect)")

@bot.tree.command(name="247", description="24/7 mode")
async def always_on(interaction: discord.Interaction):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues:
        music_queues[guild_id] = MusicQueue()
    
    if guild_id not in always_playing:
        always_playing[guild_id] = False
    
    always_playing[guild_id] = not always_playing[guild_id]
    music_queues[guild_id].always_on = always_playing[guild_id]
    
    save_data()
    
    status = "ON ✅" if always_playing[guild_id] else "OFF ❌"
    await interaction.response.send_message(f"24/7 Mode: {status}")

@bot.tree.command(name="voteskip", description="🗳️ Vote skip")
async def voteskip(interaction: discord.Interaction):
    if not interaction.user.voice:
        return await interaction.response.send_message("❌ Join VC!", ephemeral=True)
    
    vc = interaction.guild.voice_client
    
    if not vc or not vc.is_playing():
        return await interaction.response.send_message("❌ Nothing playing!", ephemeral=True)
    
    guild_id = interaction.guild.id
    
    if guild_id not in vote_data:
        vote_data[guild_id] = set()
    
    user_id = interaction.user.id
    
    if user_id in vote_data[guild_id]:
        return await interaction.response.send_message("❌ Already voted!", ephemeral=True)
    
    vote_data[guild_id].add(user_id)
    
    members = [m for m in vc.channel.members if not m.bot]
    required = max(1, len(members) // 2)
    
    current = len(vote_data[guild_id])
    
    if current >= required:
        vote_data[guild_id].clear()
        vc.stop()
        await interaction.response.send_message(f"⏭️ Vote passed ({current}/{required})")
    else:
        await interaction.response.send_message(f"🗳️ **{current}/{required}** votes")

@bot.tree.command(name="jump", description="⏭️ Jump")
@app_commands.describe(position="Position")
async def jump(interaction: discord.Interaction, position: int):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues or not music_queues[guild_id].queue:
        return await interaction.response.send_message("❌ Queue empty!")
    
    queue = music_queues[guild_id]
    
    if position < 1 or position > len(queue.queue):
        return await interaction.response.send_message(f"❌ Invalid! Queue has {len(queue.queue)} songs.")
    
    for _ in range(position - 1):
        queue.queue.pop(0)
    
    if interaction.guild.voice_client and interaction.guild.voice_client.is_playing():
        interaction.guild.voice_client.stop()
    
    await interaction.response.send_message(f"⏭️ Jumped to **#{position}**")

@bot.tree.command(name="remove", description="🗑️ Remove")
@app_commands.describe(position="Position")
async def remove(interaction: discord.Interaction, position: int):
    guild_id = interaction.guild.id
    
    if guild_id not in music_queues or not music_queues[guild_id].queue:
        return await interaction.response.send_message("❌ Queue empty!")
    
    queue = music_queues[guild_id]
    
    if position < 1 or position > len(queue.queue):
        return await interaction.response.send_message(f"❌ Invalid!")
    
    removed = queue.queue.pop(position - 1)
    await interaction.response.send_message(f"🗑️ Removed **{removed['title']}**")

@bot.tree.command(name="favorites", description="❤️ Favorites")
async def favorites(interaction: discord.Interaction):
    user_id = str(interaction.user.id)
    
    if user_id not in user_favorites or not user_favorites[user_id]:
        return await interaction.response.send_message("❤️ No favorites! Use ❤️ button.", ephemeral=True)
    
    embed = discord.Embed(title="❤️ Favorites", color=0xE91E63)
    
    fl = []
    for i, s in enumerate(user_favorites[user_id][:15], 1):
        d = format_duration(s.get('duration', 0))
        fl.append(f"`{i}.` **{s['title'][:45]}** • `{d}`")
    
    embed.description = "\n".join(fl)
    embed.set_footer(text=f"Total: {len(user_favorites[user_id])}")
    
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="playfavorites", description="❤️ Play favorites")
async def playfavorites(interaction: discord.Interaction):
    await interaction.response.defer()
    
    if not interaction.user.voice:
        return await interaction.followup.send("❌ Join VC!")
    
    user_id = str(interaction.user.id)
    
    if user_id not in user_favorites or not user_favorites[user_id]:
        return await interaction.followup.send("❤️ No favorites!")
    
    if not interaction.guild.voice_client:
        try:
            await interaction.user.voice.channel.connect()
        except Exception as e:
            return await interaction.followup.send(f"❌ Failed: {e}")
    
    guild_id = interaction.guild.id
    if guild_id not in music_queues:
        music_queues[guild_id] = MusicQueue()
    
    for fav in user_favorites[user_id]:
        music_queues[guild_id].add(fav)
    
    await interaction.followup.send(f"❤️ Playing {len(user_favorites[user_id])} favorites")
    
    if not interaction.guild.voice_client.is_playing():
        await play_next(interaction.guild, interaction.channel)

@bot.tree.command(name="stats", description="📊 Stats")
async def stats(interaction: discord.Interaction):
    embed = discord.Embed(title="📊 Stats", color=0xF1C40F)
    
    total = sum(len(h) for h in song_history.values())
    
    embed.add_field(name="🎵 Played", value=f"{total:,}", inline=True)
    embed.add_field(name="🌐 Servers", value=len(bot.guilds), inline=True)
    embed.add_field(name="👥 Users", value=sum(g.member_count for g in bot.guilds), inline=True)
    
    active = sum(1 for vc in bot.voice_clients if vc.is_playing())
    embed.add_field(name="🎧 Active", value=active, inline=True)
    
    queued = sum(len(q.queue) for q in music_queues.values())
    embed.add_field(name="📋 Queued", value=queued, inline=True)
    
    ao = sum(1 for v in always_playing.values() if v)
    embed.add_field(name="24/7", value=ao, inline=True)
    
    embed.set_footer(text=f"{interaction.user.name} • No Shorts ✅")
    embed.timestamp = datetime.now()
    
    await interaction.response.send_message(embed=embed)

@bot.tree.command(name="help", description="❓ Help")
async def help_cmd(interaction: discord.Interaction):
    embed = discord.Embed(title="🎵 Music Bot", description="**All FREE!**", color=0x3498DB)
    
    embed.add_field(name="🎵 Music", value="`/play` `/pause` `/resume` `/skip` `/stop` `/queue` `/loop` `/shuffle` `/volume`", inline=False)
    embed.add_field(name="✨ Premium", value="`/autoplay` `/bassboost` `/nightcore` `/247` `/favorites`", inline=False)
    embed.add_field(name="📋 Playlists", value="`/playlist save/load/list/delete`", inline=False)
    embed.add_field(name="🔧 Other", value="`/history` `/voteskip` `/jump` `/remove` `/stats`", inline=False)
    
    embed.set_footer(text="Type /play to see autocomplete!")
    
    await interaction.response.send_message(embed=embed, ephemeral=True)

@tasks.loop(minutes=5)
async def auto_save():
    save_data()

@bot.event
async def on_ready():
    load_data()
    await bot.tree.sync()
    auto_save.start()
    clear_autocomplete_cache.start()
    
    print(f"✅ {bot.user} ready!")
    print(f"🎵 Autocomplete: WORKING")
    print(f"📡 {len(bot.guilds)} servers")
    print(f"✨ All features FREE!")

bot.run(os.getenv("TOKEN"))