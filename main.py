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
import webrtcvad
from discord.ext import commands
from vosk import Model, KaldiRecognizer, SetLogLevel
from discord.sinks import Sink
from discord.voice.client import VoiceClient as DiscordVoiceClient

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
pending_song_confirmations: dict[int, dict] = {}
voice_connect_locks: dict[int, asyncio.Lock] = {}
lost_voice_notices: set[int] = set()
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


class SafeVoiceClient(DiscordVoiceClient):
    """Ignore late speaking-map events while Pycord swaps recording readers."""
    def _add_ssrc(self, user_id: int, ssrc: int) -> None:
        self._ssrc_to_id[ssrc] = user_id
        self._id_to_ssrc[user_id] = ssrc
        reader = self._reader
        if hasattr(reader, "packet_router"):
            reader.packet_router.set_user_id(ssrc, user_id)

    def _remove_ssrc(self, *, user_id: int) -> None:
        ssrc = self._id_to_ssrc.pop(user_id, None)
        if ssrc is None:
            return
        reader = self._reader
        speaking_timer = getattr(reader, "speaking_timer", None)
        if speaking_timer is not None:
            speaking_timer.drop_ssrc(ssrc)
        self._ssrc_to_id.pop(ssrc, None)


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
    """Use WebRTC VAD to retain utterances and discard non-speech audio."""
    def __init__(self, guild_id: int):
        super().__init__()
        self.guild_id = guild_id
        self.audio_buffers: dict[int, bytearray] = {}
        self.users = {}
        self.packet_counts = {}
        self.unknown_packets = 0
        self.vad = webrtcvad.Vad(2)
        self.frame_bytes = 48000 * 2 * 20 // 1000  # mono, 16-bit, 20 ms
        self.pre_roll_frames = 15  # retain 300 ms before VAD activation
        self.frame_buffers: dict[int, bytearray] = {}
        self.pre_roll: dict[int, deque[bytes]] = {}
        self.last_speech_at: dict[int, float] = {}
        self.speech_started_at: dict[int, float] = {}

    @property
    def speech_started(self):
        return bool(self.speech_started_at)

    @property
    def latest_speech_at(self):
        return max(self.last_speech_at.values(), default=None)

    @property
    def latest_speech_started_at(self):
        return min(self.speech_started_at.values(), default=None)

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
            self.users[user.id] = user
            mono_pcm = audioop.tomono(data.pcm, 2, 0.5, 0.5)
            pending = self.frame_buffers.setdefault(user.id, bytearray())
            pending.extend(mono_pcm)
            ring = self.pre_roll.setdefault(user.id, deque(maxlen=self.pre_roll_frames))
            while len(pending) >= self.frame_bytes:
                frame = bytes(pending[:self.frame_bytes])
                del pending[:self.frame_bytes]
                voiced = self.vad.is_speech(frame, 48000)
                now = time.monotonic()
                if not self.speech_started_at.get(user.id):
                    ring.append(frame)
                    if not voiced:
                        continue
                    self.speech_started_at[user.id] = now
                    self.audio_buffers.setdefault(user.id, bytearray()).extend(b"".join(ring))
                    ring.clear()
                else:
                    self.audio_buffers[user.id].extend(frame)
                if voiced:
                    self.last_speech_at[user.id] = now

    def cleanup(self):
        # Keep buffered packets until the cycle task processes them.
        pass

    def transcribe_window(self):
        results = []
        for user_id, raw_pcm in list(self.audio_buffers.items()):
            user = self.users.get(user_id)
            if not raw_pcm or not user or not speech_model:
                continue
            pcm, _ = audioop.ratecv(bytes(raw_pcm), 2, 1, 48000, 16000, None)
            recognizer = KaldiRecognizer(speech_model, 16000)
            recognizer.SetWords(True)
            recognizer.AcceptWaveform(pcm)
            result = json.loads(recognizer.FinalResult())
            text = result.get("text", "").strip()
            if text:
                word_confidences = [word.get("conf", 0.0) for word in result.get("result", [])]
                confidence = sum(word_confidences) / len(word_confidences) if word_confidences else 0.0
                results.append((user_id, text, confidence))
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
    print("Estado voz: VAD esperando voz (hasta 4 s); conservaré hasta 8 s de frase")
    voice.start_recording(sink)
    loop = asyncio.get_running_loop()
    wait_deadline = loop.time() + 4
    utterance_deadline = None
    while loop.time() < (utterance_deadline or wait_deadline):
        await asyncio.sleep(0.05)
        if sink.speech_started and utterance_deadline is None:
            utterance_deadline = sink.latest_speech_started_at + 8
            print("Estado voz: actividad detectada; capturando frase")
        if sink.speech_started:
            last_speech = sink.latest_speech_at
            if last_speech and time.monotonic() - last_speech >= 0.8:
                print("Estado voz: VAD detectó 0.8 s de silencio; procesando frase")
                break
    if voice.is_recording():
        voice.stop_recording()
    captured_bytes = sum(len(buffer) for buffer in sink.audio_buffers.values())
    if not sink.speech_started:
        print("Estado voz: no se detectó voz en 4 s; vuelvo a esperar")
    elif utterance_deadline and loop.time() >= utterance_deadline:
        print("Estado voz: alcanzado el máximo de 8 s; procesando frase")
    print("Estado voz: PROCESANDO; grabación detenida")
    results = await asyncio.to_thread(sink.transcribe_window)
    for user_id, text, confidence in results:
        print(f"Transcripción local ({user_id}, confianza {confidence:.2f}): {text}")
        if confidence < 0.45:
            print("Verificación local: confianza baja; se ignora esta frase para evitar una acción accidental")
            await report_playback(guild_id, "No entendí bien la frase; repítela más claro o usa `!cancion`.")
            continue
        await handle_transcript(guild_id, user_id, text)
    if not results:
        if captured_bytes == 0 and sink.unknown_packets:
            print(f"Estado voz: llegaron {sink.unknown_packets} paquetes sin usuario asociado (SSRC).")
        elif captured_bytes == 0:
            if sink.packet_counts:
                print("Estado voz: llegaron paquetes, pero VAD no detectó voz; vuelvo a esperar")
            else:
                print("Estado voz: no llegó ningún paquete; comprueba que estés hablando en el canal y que Discord no esté en Push-to-Talk sin pulsar.")
        else:
            print(f"Estado voz: Vosk no reconoció palabras (audio capturado: {captured_bytes / (48000 * 2):.1f} s)")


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
    except Exception as exc:
        print(f"Estado voz: falló la comprobación durante la canción: {type(exc).__name__}: {exc}")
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

    # Commands can appear anywhere in the transcript: Vosk often adds a name
    # or a few filler words before the actual request.
    replacement_patterns = (
        r"(?<!\w)(?:reproduce|reproducir)\s+(?:(?:la\s+)?(?:cancion|musica)\s+)?(.+)",
        r"(?<!\w)cambia(?:r)?(?:la|\s+la)(?:\s+cancion)?\s+(?:por|a)\s+(.+)",
        r"(?<!\w)(?:pon(?:me)?\s+)?otra\s+(?:(?:la\s+)?cancion\s+)?(.+)",
        r"(?<!\w)pon(?:me)?\s+(?:(?:la\s+)?cancion\s+)?(.+)",
        r"(?<!\w)cambia\s+(?:(?:la\s+)?cancion\s+)?(?:por|a)\s+(.+)",
    )
    for pattern in replacement_patterns:
        replacement = re.search(pattern, normalized)
        if replacement:
            title = replacement.group(1).strip()
            if title and title not in {"cancion", "la cancion", "musica", "la musica"}:
                return " ".join(title.split()[:8])

    if re.search(
        r"\b(?:reproduce|reproducir)\s+(?:(?:la|el)\s+)?(?:cancion|musica)\s*$",
        normalized,
    ):
        return ""

    if re.search(r"\b(?:musica|cancion)\b", normalized):
        parts = [
            part.strip()
            for part in re.split(r"\b(?:musica|cancion)\b", normalized)
            if part.strip()
        ]
        # Vosk may include the wake phrase twice in one final transcript.
        # Collapse identical title chunks instead of searching the whole sentence.
        title = parts[-1]
        return " ".join(title.split()[:8])
    return ""


def extract_uncertain_song_title(normalized: str) -> str:
    """Get a possible title after common near-miss song wake words."""
    match = re.search(
        r"\b(?:reproducen|reproduzcan|reproduzca|reproduciendo|reproduceme|"
        r"musical|musicales|musicalmente)\b\s*(.*)",
        normalized,
    )
    if not match:
        return ""
    candidate = match.group(1).strip(" -'")
    candidate = re.sub(r"^(?:(?:la|el)\s+)?(?:cancion|musica)\s+", "", candidate)
    candidate = re.sub(r"^(?:por favor|porfa|de|a)\s+", "", candidate)
    words = candidate.split()
    return " ".join(words[:8]) if words else ""


def confirmation_answer(normalized: str) -> bool | None:
    """Return True for affirmative, False for rejection, or None otherwise."""
    if re.search(r"\b(?:no|abortar|cancela|cancelar)\b", normalized):
        return False
    if re.search(r"\b(?:si|cambiar|cambiala|cambiarla)\b", normalized):
        return True
    return None


async def handle_transcript(guild_id: int, user_id: int, text: str):
    guild = bot.get_guild(guild_id)
    if not guild:
        return
    member = guild.get_member(user_id)
    if not member or not member.voice or not member.voice.channel:
        return
    normalized = "".join(
        char for char in unicodedata.normalize("NFD", text.casefold())
        if unicodedata.category(char) != "Mn"
    )
    confirmation = pending_song_confirmations.get(guild_id)
    confirmed_title = ""
    if confirmation:
        if time.monotonic() >= confirmation["expires_at"]:
            pending_song_confirmations.pop(guild_id, None)
            await report_playback(guild_id, "⌛ Caducó la confirmación; no cambié la canción.")
        elif confirmation["user_id"] == user_id:
            answer = confirmation_answer(normalized)
            if answer is False:
                pending_song_confirmations.pop(guild_id, None)
                await report_playback(guild_id, "👌 Entendido; mantengo la canción actual.")
                return
            if answer is True:
                confirmed_title = confirmation["title"]
                pending_song_confirmations.pop(guild_id, None)

    pause_command = re.search(
        r"\b(?:pausa|pausar|pausala|pausarla|para|parar|deten|detener|detenla|stop)\b"
        r".*\b(?:cancion|musica)\b",
        normalized,
    )
    disconnect_command = re.search(
        r"\b(?:desconecta|desconectar)\s+(?:el\s+)?bot\b|\b(?:sal|salte)\s+del\s+canal\b",
        normalized,
    )
    resume_command = re.search(
        r"\b(?:continua|continuar|reanuda|reanudar|sigue|seguir|retoma|retomar|play|reproduce|reproducir)\b"
        r".*\b(?:cancion|musica)\b",
        normalized,
    )
    query = confirmed_title or extract_voice_title(text)
    if query and re.search(r"\b(?:reproduce|reproducir)\b", normalized):
        # A named title after "reproduce/reproducir" is a new song request,
        # even if Vosk also included the word "canción" in the phrase.
        resume_command = None
    uncertain_title = extract_uncertain_song_title(normalized) if not query else ""
    if not disconnect_command and not pause_command and not resume_command and not query and not uncertain_title:
        return

    voice = guild.voice_client
    if voice is None or not voice.is_connected():
        if disconnect_command:
            await report_playback(guild_id, "Ya estaba desconectado del canal de voz.")
            return
        if guild_id not in lost_voice_notices:
            lost_voice_notices.add(guild_id)
            print("Estado voz: recibí una orden válida, pero el bot ya no está conectado; no intentaré reconectar desde el monitor.")
            await report_playback(guild_id, "⚠️ Perdí la conexión de voz. Usa `!entrar` para volver a conectar el bot.")
        return
    if voice.channel != member.voice.channel:
        await report_playback(guild_id, "Estás en otro canal de voz; muévete al canal donde está el bot para darle órdenes.")
        return

    if disconnect_command:
        await report_playback(guild_id, "👋 Desconectando del canal de voz por orden de voz.")
        queues.pop(guild_id, None)
        for task_map in (recording_tasks, monitor_tasks):
            task = task_map.pop(guild_id, None)
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()
        try:
            if voice.is_recording():
                voice.stop_recording()
        except discord.DiscordException as exc:
            print(f"No pude detener la grabación limpiamente antes de salir: {exc}")
        if voice.is_playing() or voice.is_paused():
            voice.stop()
        try:
            await voice.disconnect(force=True)
        except (asyncio.TimeoutError, discord.DiscordException) as exc:
            print(f"Error al desconectar por voz: {type(exc).__name__}: {exc}")
        return

    if pause_command:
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

    if resume_command:
        if voice.is_paused():
            voice.resume()
            monitor_tasks[guild_id] = asyncio.create_task(monitor_song(guild_id, voice))
            await report_playback(guild_id, "▶️ Continúo reproduciendo.")
        else:
            await report_playback(guild_id, "No hay una canción pausada para continuar.")
        return

    if uncertain_title:
        pending_song_confirmations[guild_id] = {
            "user_id": user_id,
            "title": uncertain_title,
            "expires_at": time.monotonic() + 25,
        }
        await report_playback(
            guild_id,
            f"🤔 ¿Quieres cambiar la canción por **{discord.utils.escape_markdown(uncertain_title)}**? "
            "Responde por voz **sí** o **cámbiala** para cambiarla; di **no** o **abortar** para ignorarlo. "
            "Tienes 25 segundos.",
        )
        print(f"Confirmación de canción pendiente por voz: {uncertain_title}")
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


def search_music_result(query: str):
    """Prefer music-category results and reject obvious tutorials/reviews."""
    options = {**YDL_OPTIONS, "default_search": None}
    with yt_dlp.YoutubeDL(options) as ydl:
        result = ydl.extract_info(f"ytsearch5:{query}", download=False)
    entries = result.get("entries", []) if result else []
    rejected = re.compile(r"\b(tutorial|how to|lesson|review|reaction|analysis|explicacion|tutoriales|reseña|resena)\b", re.I)
    title_tokens = set(re.findall(r"\w+", query.casefold()))
    scored = []
    for item in entries:
        if not item:
            continue
        title = item.get("title", "")
        if rejected.search(title):
            continue
        categories = {str(category).casefold() for category in (item.get("categories") or [])}
        searchable = f"{title} {item.get('channel','')} {item.get('uploader','')} {item.get('channel_id','')}".casefold()
        music_signal = "music" in categories or bool(re.search(
            r"\b(official audio|official video|lyrics|lyric video|music video|vevo|topic)\b", searchable
        ))
        if not music_signal:
            continue
        overlap = sum(1 for token in title_tokens if len(token) > 2 and token in title.casefold())
        scored.append((overlap, item))
    if not scored:
        raise ValueError("No encontré un resultado claramente musical. Prueba con artista y título, o usa !cancion.")
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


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


async def ensure_voice_connection(channel):
    """Serialize voice joins/moves and replace stale clients before reconnecting."""
    guild = channel.guild
    lock = voice_connect_locks.setdefault(guild.id, asyncio.Lock())
    async with lock:
        voice = guild.voice_client
        if voice is not None and voice.is_connected():
            if voice.channel != channel:
                await voice.move_to(channel, timeout=60)
            lost_voice_notices.discard(guild.id)
            return voice
        if voice is not None:
            try:
                await voice.disconnect(force=True)
            except (asyncio.TimeoutError, discord.DiscordException):
                pass
        voice = await channel.connect(cls=SafeVoiceClient, timeout=60, reconnect=True)
        lost_voice_notices.discard(guild.id)
        return voice


async def play_next(guild_id: int):
    guild = bot.get_guild(guild_id)
    if not guild or not guild.voice_client or not guild.voice_client.is_connected():
        print("No empiezo la reproducción: el bot no tiene una conexión de voz activa.")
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
        selected = await asyncio.to_thread(search_music_result, query)
        song_url = selected.get("webpage_url") or selected.get("url")
        if not song_url:
            raise ValueError("El resultado musical no tiene URL reproducible.")
        download_options = {
            **YDL_OPTIONS,
            "outtmpl": os.path.join(tempfile.gettempdir(), f"pepinillo_voice_{guild_id}_%(id)s.%(ext)s"),
        }
        with yt_dlp.YoutubeDL(download_options) as ydl:
            info = await asyncio.to_thread(ydl.extract_info, song_url, download=True)
        if not info:
            raise ValueError("No encontré esa canción.")
        downloads = info.get("requested_downloads") or []
        audio_file = (downloads[0].get("filepath") if downloads else None) or info.get("filepath")
        if not audio_file or not os.path.isfile(audio_file):
            raise RuntimeError("yt-dlp no creó el archivo de audio local.")
        song_url = info.get("webpage_url") or info.get("original_url") or song_url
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
        await report_playback(guild_id, f"▶️ Reproduciendo **{discord.utils.escape_markdown(info.get('title', query))}** desde audio preparado.")
        print(f"Reproducción local iniciada: {info.get('title', query)}")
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
            try:
                voice = await ensure_voice_connection(member.voice.channel)
            except (asyncio.TimeoutError, discord.DiscordException) as exc:
                await message.reply(f"No pude conectarme al canal de voz ({type(exc).__name__}). Espera unos segundos y prueba `!entrar`.")
                return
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
    try:
        voice = await ensure_voice_connection(ctx.author.voice.channel)
    except (asyncio.TimeoutError, discord.DiscordException) as exc:
        await ctx.reply(f"No pude conectarme al canal de voz ({type(exc).__name__}). Espera unos segundos y prueba `!entrar` otra vez.")
        return
    for task_map in (recording_tasks, monitor_tasks):
        old_task = task_map.pop(ctx.guild.id, None)
        if old_task and not old_task.done() and old_task is not asyncio.current_task():
            old_task.cancel()
    text_channels[ctx.guild.id] = ctx.channel.id
    old_task = recording_tasks.get(ctx.guild.id)
    if old_task and not old_task.done():
        old_task.cancel()
    recording_tasks[ctx.guild.id] = asyncio.create_task(recording_cycle(ctx.guild.id, voice))
    await ctx.reply("Escucha activada con detección de voz. Di ‘música’ o ‘canción’ y el título cuando quieras pedir una canción.")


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
    try:
        voice = await ensure_voice_connection(ctx.author.voice.channel)
    except (asyncio.TimeoutError, discord.DiscordException) as exc:
        await ctx.reply(f"No pude conectarme al canal de voz ({type(exc).__name__}). Espera unos segundos y prueba `!entrar`.")
        return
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
