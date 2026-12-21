"""Discord music bot: say `musica <song title>` in a voice channel."""

import asyncio
import gc
import os
import re
import shutil
import tempfile
import time
import unicodedata
import winreg
from collections import deque

import discord
import yt_dlp
import json
import audioop
from discord.ext import commands
from vosk import Model, KaldiRecognizer, SetLogLevel
from discord.sinks import Sink

TOKEN = os.getenv("DISCORD_TOKEN")
PREFIX = "!"
intents = discord.Intents.default()
intents.message_content = True
intents.voice_states = True
bot = commands.Bot(command_prefix=PREFIX, intents=intents)
queues: dict[int, deque[str]] = {}
text_channels: dict[int, int] = {}
recording_tasks: dict[int, asyncio.Task] = {}
monitor_tasks: dict[int, asyncio.Task] = {}
cleanup_task: asyncio.Task | None = None
YDL_OPTIONS = {
    "format": "bestaudio[acodec!=none]/bestaudio/best[acodec!=none]",
    "noplaylist": True,
    "quiet": True,
    "default_search": "ytsearch1",
    "js_runtimes": {"node": {}},
}
FFMPEG_OPTIONS = "-vn -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
MODEL_PATH = os.getenv("VOSK_MODEL_PATH", "model-es")
SetLogLevel(-1)
speech_model = Model(MODEL_PATH) if os.path.isdir(MODEL_PATH) else None


def refresh_windows_path():
    """Include newly installed per-user tools even in an older terminal session."""
    if os.name != "nt":
        return
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            user_path, _ = winreg.QueryValueEx(key, "Path")
        for entry in user_path.split(os.pathsep):
            entry = os.path.expandvars(entry.strip())
            if entry and os.path.isdir(entry) and entry not in os.environ.get("PATH", ""):
                os.environ["PATH"] = os.environ.get("PATH", "") + os.pathsep + entry
    except (OSError, FileNotFoundError):
        pass


class SpeechSink(Sink):
    """Buffer short voice windows; run recognition only after each window ends."""
    def __init__(self, guild_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.audio_buffers: dict[int, bytearray] = {}
        self.users = {}
        self.packet_counts = {}
        self.unknown_packets = 0
        self.last_voice_packet_at = None

    def write(self, data, user):
        if not user:
            self.unknown_packets += 1
            if self.unknown_packets == 1:
                print("Llegó un paquete de voz, pero Discord aún no lo asoció a un usuario (SSRC desconocido).")
            return
        if user.bot:
            return
        self.packet_counts[user.id] = self.packet_counts.get(user.id, 0) + 1
        if self.packet_counts[user.id] == 1:
            print(f"Audio recibido de {user.display_name}")
        if data.pcm:
            self.last_voice_packet_at = time.monotonic()
            self.audio_buffers.setdefault(user.id, bytearray()).extend(data.pcm)
            self.users[user.id] = user

    def cleanup(self):
        # Keep buffered packets until the cycle task processes them.
        pass

    def transcribe_window(self):
        results = []
        for user_id, raw_pcm in list(self.audio_buffers.items()):
            user = self.users.get(user_id)
            if not raw_pcm or not user or not speech_model:
                continue
            mono_pcm = audioop.tomono(bytes(raw_pcm), 2, 0.5, 0.5)
            pcm, _ = audioop.ratecv(mono_pcm, 2, 1, 48000, 16000, None)
            recognizer = KaldiRecognizer(speech_model, 16000)
            recognizer.AcceptWaveform(pcm)
            text = json.loads(recognizer.FinalResult()).get("text", "").strip()
            if text:
                results.append((user_id, text))
        self.audio_buffers.clear()
        self.users.clear()
        self.packet_counts.clear()
        return results


async def recording_cycle(guild_id: int, voice):
    try:
        while voice.is_connected():
            await record_window(guild_id, voice)
            if voice.is_playing():
                print("Estado voz: escucha normal detenida mientras hay canción")
                return
            await asyncio.sleep(2)
    except asyncio.CancelledError:
        if voice.is_connected() and voice.is_recording():
            voice.stop_recording()
        raise
    except Exception as exc:
        print(f"Ciclo de grabación detenido por error: {exc}")


async def record_window(guild_id: int, voice):
    sink = SpeechSink(guild_id)
    print("Estado voz: GRABANDO (máximo 8 s; terminará tras 1.2 s de silencio)")
    voice.start_recording(sink)
    deadline = asyncio.get_running_loop().time() + 8
    while asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.2)
        if sink.last_voice_packet_at and time.monotonic() - sink.last_voice_packet_at >= 1.2:
            print("Estado voz: silencio detectado; cerrando grabación antes del límite")
            break
    if voice.is_recording():
        voice.stop_recording()
    print("Estado voz: PROCESANDO durante 2 s; grabación detenida")
    results = await asyncio.to_thread(sink.transcribe_window)
    for user_id, text in results:
        print(f"Transcripción final ({user_id}): {text}")
        await handle_transcript(guild_id, user_id, text)
    if not results:
        print("Estado voz: no se reconoció voz en esta ventana")
    await asyncio.sleep(2)


async def monitor_song(guild_id: int, voice):
    try:
        while voice.is_connected() and voice.is_playing():
            await asyncio.sleep(10)
            if not voice.is_connected() or not voice.is_playing():
                return
            print("Estado voz: comprobación durante canción (1 ciclo)")
            await record_window(guild_id, voice)
    except asyncio.CancelledError:
        raise
    finally:
        if monitor_tasks.get(guild_id) is asyncio.current_task():
            monitor_tasks.pop(guild_id, None)


def extract_voice_title(text: str) -> str:
    """Extract one title from wake-word or natural replacement phrasing."""
    normalized = "".join(
        char for char in unicodedata.normalize("NFD", text.casefold())
        if unicodedata.category(char) != "Mn"
    )
    normalized = re.sub(r"[^\w\s'-]", " ", normalized)
    normalized = re.sub(r"\s+", " ", normalized).strip()

    replacement = re.search(
        r"(?<!\w)cambia(?:la|\s+la)(?:\s+cancion)?\s+(?:por|a)\s+(.+)", normalized
    )
    if replacement:
        return " ".join(replacement.group(1).split()[:8])

    parts = [part.strip() for part in re.split(r"\bmusica\b", normalized) if part.strip()]
    if parts:
        # Vosk may include the wake phrase twice in one final transcript.
        # Collapse identical title chunks instead of searching the whole sentence.
        title = parts[-1]
        return " ".join(title.split()[:8])
    return ""


async def handle_transcript(guild_id: int, user_id: int, text: str):
    guild = bot.get_guild(guild_id)
    if not guild:
        return
    text_channel_id = text_channels.get(guild_id)
    text_channel = bot.get_channel(text_channel_id) if text_channel_id else None
    member = guild.get_member(user_id)
    if not member or not member.voice or not member.voice.channel:
        return
    voice = guild.voice_client
    if voice is None or not voice.is_connected():
        voice = await member.voice.channel.connect()
        recording_tasks[guild_id] = asyncio.create_task(recording_cycle(guild_id, voice))
    elif voice.channel != member.voice.channel:
        await voice.move_to(member.voice.channel)

    normalized = "".join(
        char for char in unicodedata.normalize("NFD", text.casefold())
        if unicodedata.category(char) != "Mn"
    )
    if text_channel:
        await text_channel.send(f"🎙️ Escuché: **{discord.utils.escape_markdown(text)}**")

    if re.search(r"\b(pausa|paus[aá])\b", normalized):
        if voice.is_paused():
            await report_playback(guild_id, "La canción ya estaba pausada.")
        elif voice.is_playing():
            voice.pause()
            task = recording_tasks.get(guild_id)
            if not task or task.done():
                recording_tasks[guild_id] = asyncio.create_task(recording_cycle(guild_id, voice))
            await report_playback(guild_id, "⏸️ Pausé la canción por voz.")
        else:
            await report_playback(guild_id, "No hay una canción reproduciéndose para pausar.")
        return

    if re.search(r"\b(continua|reanuda|sigue)\b", normalized):
        if voice.is_paused():
            voice.resume()
            monitor_tasks[guild_id] = asyncio.create_task(monitor_song(guild_id, voice))
            await report_playback(guild_id, "▶️ Continúo reproduciendo.")
        else:
            await report_playback(guild_id, "No hay una canción pausada para continuar.")
        return

    query = extract_voice_title(text)
    if not query:
        return
    queue = queues.setdefault(guild_id, deque())
    replacing_current = voice.is_playing() or voice.is_paused()
    if replacing_current:
        queue.clear()
    queue.append(query)
    print(f"Comando de voz: cambia a {query}")
    if replacing_current:
        await report_playback(guild_id, f"⏭️ Cambio solicitado: pongo **{discord.utils.escape_markdown(query)}**.")
        voice.stop()
    elif len(queue) == 1:
        await play_next(guild_id)


def after_playback(guild_id: int, audio_file: str):
    def callback(error):
        try:
            if os.path.isfile(audio_file):
                os.remove(audio_file)
        except OSError as cleanup_error:
            print(f"No pude borrar el audio temporal: {cleanup_error}")
        if error:
            print(f"Error de audio: {error}")
            bot.loop.call_soon_threadsafe(
                asyncio.create_task, report_playback(guild_id, f"⚠️ Falló el audio: `{error}`")
            )
        else:
            bot.loop.call_soon_threadsafe(
                asyncio.create_task, report_playback(guild_id, "⏹️ La fuente de audio terminó.")
            )
        bot.loop.call_soon_threadsafe(asyncio.create_task, finish_track(guild_id))
    return callback


async def finish_track(guild_id: int):
    queue = queues.get(guild_id)
    if queue:
        await play_next(guild_id)
        return
    guild = bot.get_guild(guild_id)
    voice = guild.voice_client if guild else None
    if voice and voice.is_connected():
        task = recording_tasks.get(guild_id)
        if not task or task.done():
            print("Estado voz: canción terminó; reactivando escucha continua")
            recording_tasks[guild_id] = asyncio.create_task(recording_cycle(guild_id, voice))


async def report_playback(guild_id: int, text: str):
    channel_id = text_channels.get(guild_id)
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel:
        await channel.send(text)


async def play_next(guild_id: int):
    guild = bot.get_guild(guild_id)
    if not guild or not guild.voice_client:
        return
    queue = queues.get(guild_id, deque())
    if not queue:
        return
    query = queue.popleft()
    audio_file = ""
    try:
        voice = guild.voice_client
        if voice.is_recording():
            voice.stop_recording()
        permissions = voice.channel.permissions_for(guild.me)
        if not permissions.connect or not permissions.speak:
            await report_playback(guild_id, "❌ Necesito los permisos **Conectar** y **Hablar** en ese canal de voz.")
            return
        download_options = {
            **YDL_OPTIONS,
            "outtmpl": os.path.join(tempfile.gettempdir(), "pepinillo_voice_%(id)s.%(ext)s"),
        }
        with yt_dlp.YoutubeDL(download_options) as ydl:
            info = await asyncio.to_thread(ydl.extract_info, query, download=True)
        if "entries" in info:
            info = next((item for item in info["entries"] if item), None)
        if not info:
            raise ValueError("No encontré esa canción.")
        downloads = info.get("requested_downloads") or []
        audio_file = (downloads[0].get("filepath") if downloads else None) or info.get("filepath")
        if not audio_file or not os.path.isfile(audio_file):
            raise RuntimeError("yt-dlp no creó el archivo de audio local.")
        song_url = info.get("webpage_url") or info.get("original_url")
        text_channel_id = text_channels.get(guild_id)
        text_channel = bot.get_channel(text_channel_id) if text_channel_id else None
        if text_channel and song_url:
            await text_channel.send(f"🔎 Encontré **{discord.utils.escape_markdown(info.get('title', query))}**: {song_url}")
        source = discord.FFmpegPCMAudio(audio_file, executable="ffmpeg", options="-vn")
        guild.voice_client.play(source, after=after_playback(guild_id, audio_file))
        old_monitor = monitor_tasks.get(guild_id)
        if old_monitor and not old_monitor.done():
            old_monitor.cancel()
        monitor_tasks[guild_id] = asyncio.create_task(monitor_song(guild_id, guild.voice_client))
        await report_playback(guild_id, "▶️ Reproduciendo el archivo de audio en el canal de voz.")
        print(f"Reproduciendo: {info.get('title', query)}")
    except Exception as exc:
        if audio_file and os.path.isfile(audio_file):
            os.remove(audio_file)
        print(f"No se pudo reproducir {query}: {exc}")
        await play_next(guild_id)


@bot.event
async def on_ready():
    global cleanup_task
    print(f"Conectado como {bot.user}. Di 'música' y el título dentro de un canal de voz.")
    if cleanup_task is None or cleanup_task.done():
        cleanup_task = asyncio.create_task(periodic_memory_cleanup())


async def periodic_memory_cleanup():
    while not bot.is_closed():
        await asyncio.sleep(78)
        reclaimed = await asyncio.to_thread(gc.collect)
        print(f"Limpieza de memoria: recolectados {reclaimed} objetos; bot sigue activo.")


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    match = re.search(r"\bm[uú]sica\b\s+(.+)", message.content, re.IGNORECASE)
    if match and message.guild:
        member = message.author
        if not isinstance(member, discord.Member) or not member.voice or not member.voice.channel:
            await message.reply("Entra primero a un canal de voz y vuelve a escribir `música` seguido del nombre.")
        else:
            voice = message.guild.voice_client
            if voice is None:
                voice = await member.voice.channel.connect()
            elif voice.channel != member.voice.channel:
                await voice.move_to(member.voice.channel)
            queue = queues.setdefault(message.guild.id, deque())
            queue.append(match.group(1).strip())
            if not voice.is_playing() and not voice.is_paused() and len(queue) == 1:
                await play_next(message.guild.id)
            await message.add_reaction("🎵")
    await bot.process_commands(message)


@bot.command()
async def entrar(ctx: commands.Context):
    """Join the caller's voice channel and start speech recognition."""
    if not ctx.guild or not isinstance(ctx.author, discord.Member) or not ctx.author.voice:
        await ctx.reply("Entra a un canal de voz y ejecuta `!entrar` desde un canal de texto.")
        return
    voice = ctx.guild.voice_client
    if voice is None:
        voice = await ctx.author.voice.channel.connect()
    elif voice.channel != ctx.author.voice.channel:
        await voice.move_to(ctx.author.voice.channel)
    text_channels[ctx.guild.id] = ctx.channel.id
    old_task = recording_tasks.get(ctx.guild.id)
    if old_task and not old_task.done():
        old_task.cancel()
    recording_tasks[ctx.guild.id] = asyncio.create_task(recording_cycle(ctx.guild.id, voice))
    await ctx.reply("Escucha por ciclos: 8 s grabando y 2 s procesando. Di ‘música’ y el título dentro de una ventana de grabación.")


@bot.command()
async def salir(ctx: commands.Context):
    """Desconecta el bot del canal de voz."""
    voice = ctx.voice_client
    if voice is None or not voice.is_connected():
        await ctx.reply("No estoy conectado a un canal de voz.")
        return
    queues.pop(ctx.guild.id, None)
    text_channels.pop(ctx.guild.id, None)
    task = recording_tasks.pop(ctx.guild.id, None)
    monitor = monitor_tasks.pop(ctx.guild.id, None)
    if task and not task.done():
        task.cancel()
    if monitor and not monitor.done():
        monitor.cancel()
    try:
        if voice.is_recording():
            voice.stop_recording()
    except discord.DiscordException as exc:
        print(f"No pude detener la grabación limpiamente: {exc}")
    if voice.is_playing() or voice.is_paused():
        voice.stop()
    await voice.disconnect(force=True)
    await ctx.reply("Me desconecté del canal de voz y detuve la grabación.")


@bot.command()
async def pausa(ctx: commands.Context):
    voice = ctx.voice_client
    if not voice or not voice.is_connected() or not voice.is_playing():
        if voice and voice.is_paused():
            await ctx.reply("La canción ya estaba pausada.")
        else:
            await ctx.reply("No hay una canción reproduciéndose para pausar.")
        return
    voice.pause()
    monitor = monitor_tasks.pop(ctx.guild.id, None)
    if monitor and not monitor.done() and monitor is not asyncio.current_task():
        monitor.cancel()
    task = recording_tasks.get(ctx.guild.id)
    if not task or task.done():
        recording_tasks[ctx.guild.id] = asyncio.create_task(recording_cycle(ctx.guild.id, voice))
    await ctx.reply("⏸️ Canción pausada.")


@bot.command(name="continuar")
async def continuar(ctx: commands.Context):
    voice = ctx.voice_client
    if not voice or not voice.is_connected() or not voice.is_paused():
        await ctx.reply("No hay una canción pausada para continuar.")
        return
    voice.resume()
    monitor_tasks[ctx.guild.id] = asyncio.create_task(monitor_song(ctx.guild.id, voice))
    await ctx.reply("▶️ Continúa la canción.")


@bot.command(name="play")
async def play(ctx: commands.Context):
    voice = ctx.voice_client
    if not voice or not voice.is_connected() or not voice.is_paused():
        await ctx.reply("`!play` solo es válido cuando una canción está pausada. Usa `!pausa` y `!continuar` para controlarla.")
        return
    voice.resume()
    monitor_tasks[ctx.guild.id] = asyncio.create_task(monitor_song(ctx.guild.id, voice))
    await ctx.reply("▶️ Continúa la canción.")


@bot.command(name="otra")
async def otra(ctx: commands.Context):
    voice = ctx.voice_client
    if not voice or not voice.is_connected():
        await ctx.reply("No estoy conectado a voz. Entra al canal y usa `!entrar`.")
        return
    monitor = monitor_tasks.pop(ctx.guild.id, None)
    if monitor and not monitor.done():
        monitor.cancel()
    if voice.is_recording():
        voice.stop_recording()
    if voice.is_playing() or voice.is_paused():
        voice.stop()
    queues[ctx.guild.id] = deque()
    task = recording_tasks.get(ctx.guild.id)
    if task and not task.done():
        task.cancel()
    recording_tasks[ctx.guild.id] = asyncio.create_task(recording_cycle(ctx.guild.id, voice))
    await ctx.reply("⏭️ Canción detenida. Reactivé la escucha; di ‘música’ y el nuevo título.")


@bot.command(name="cancion")
async def cancion(ctx: commands.Context, *, titulo: str = ""):
    """Replace the current song with a title typed in chat."""
    if not titulo.strip():
        await ctx.reply("Uso: `!cancion nombre de la canción`.")
        return
    if not ctx.guild or not isinstance(ctx.author, discord.Member) or not ctx.author.voice:
        await ctx.reply("Entra primero a un canal de voz para que pueda reproducirla.")
        return
    voice = ctx.guild.voice_client
    if voice is None:
        voice = await ctx.author.voice.channel.connect()
    elif voice.channel != ctx.author.voice.channel:
        await voice.move_to(ctx.author.voice.channel)
    text_channels[ctx.guild.id] = ctx.channel.id
    query = titulo.strip()
    queue = queues.setdefault(ctx.guild.id, deque())
    queue.clear()
    queue.append(query)
    if voice.is_playing() or voice.is_paused():
        await ctx.reply(f"⏭️ Cambio solicitado: buscaré **{discord.utils.escape_markdown(query)}** y reemplazaré la canción actual.")
        voice.stop()
    else:
        await ctx.reply(f"🔎 Buscando **{discord.utils.escape_markdown(query)}** para reproducirla.")
        await play_next(ctx.guild.id)


if __name__ == "__main__":
    refresh_windows_path()
    if not TOKEN:
        raise SystemExit("Configura DISCORD_TOKEN en el entorno antes de iniciar el bot.")
    if not speech_model:
        raise SystemExit(f"No encuentro el modelo español de Vosk en '{MODEL_PATH}'. Sigue README.md.")
    if not shutil.which("ffmpeg"):
        raise SystemExit("FFmpeg no está instalado o no está disponible en PATH.")
    bot.run(TOKEN)
