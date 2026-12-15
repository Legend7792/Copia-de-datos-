#!/usr/bin/env python3
"""
bot.py — Bot de Telegram (MTProto / Telethon) → toDus

Recibe archivos de Telegram (sin el tope de 20 MB de la Bot API) y enlaces
(directos o de plataformas vía yt-dlp), los descarga a disco y los sube a toDus
mostrando el progreso en vivo.
"""
from __future__ import annotations

import asyncio
import difflib
import io
import importlib.metadata as md
import importlib.util
import logging
import os
import re
import shutil
import sys
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

from telethon import TelegramClient, events
from telethon.errors import MessageNotModifiedError
from telethon.tl.functions.bots import SetBotCommandsRequest
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeDefault,
    MessageMediaDocument,
    MessageMediaPhoto,
)

import config

if not hasattr(config, "setup_logging") or not hasattr(config, "TODUS_CHAT_PHONE"):
    raise SystemExit(f"El archivo {getattr(config, '__file__', 'config.py')} está desactualizado: súbelo de nuevo (el que va con este bot.py).")
import cpu_guard
import fetch
import ui
from jobs import FINISHED, JobManager
from models import PHASE_STATS, Job, JobCancelled, QueueFull, UserError, new_job_id
from store import Store
from todus_io import GrowingFile, PipeError, TodusService, UploadCancelled

log = logging.getLogger("bot")
MB = 1024 * 1024

# Lista que se registra sola en Telegram y que puedes pegar en @BotFather (/setcommands)
PUBLIC_COMMANDS = [
    ("start", "🏠 Menú principal"),
    ("ayuda", "📖 Guía de uso y cómo descargar"),
    ("descargar", "⬇️ Descargar un enlace (directo o de plataforma)"),
    ("video", "🎬 Descargar el video de una plataforma"),
    ("audio", "🎵 Descargar solo el audio"),
    ("info", "ℹ️ Ver datos de un enlace sin descargarlo"),
    ("sitios", "🌐 Sitios soportados para descargas"),
    ("solicitar_sitio", "➕ Solicitar un sitio nuevo"),
    ("cola", "📋 Ver el estado de la cola"),
    ("cancelar", "❌ Cancelar un trabajo o toda la cola"),
    ("pendientes", "💾 Archivos pendientes de subir"),
    ("reintentar", "🔄 Reintentar una subida fallida"),
    ("descartar", "🗑 Descartar un archivo pendiente"),
    ("pausar", "⏸ Pausar la cola"),
    ("reanudar", "▶️ Reanudar la cola"),
    ("historial", "🕘 Mis últimas subidas"),
    ("enlaces", "📄 Exportar enlaces: por serie, todos o sueltos"),
    ("stats", "📈 Tus estadísticas de subida"),
    ("ajustes", "⚙️ Ajustes personales"),
    ("sugerencia", "💡 Enviar una idea al administrador"),
    ("estado", "📊 Estado del sistema"),
    ("ping", "🏓 Latencia del bot"),
]

# Nombres en español -> nombre interno (los dos funcionan)
ALIASES = {
    "ayuda": "help", "descargar": "dl", "cola": "queue", "cancelar": "cancel", "pendientes": "pending",
    "reintentar": "retry", "descartar": "discard", "pausar": "pause", "reanudar": "resume",
    "historial": "history", "enlaces": "links", "ajustes": "settings", "config": "settings", "estado": "status", "inicio": "start",
}

DEFAULT_NAMES = {
    "photo": "foto.jpg", "video": "video.mp4", "audio": "audio.mp3", "voice": "nota_de_voz.ogg",
    "video_note": "video_redondo.mp4", "gif": "animacion.mp4", "document": "archivo",
}
CANCEL_REPLY = {
    "ok": "🚫 Cancelando…",
    "not_found": "No encontré ese trabajo.",
    "forbidden": "⛔ Ese trabajo no es tuyo.",
    "finished": "Ese trabajo ya terminó.",
}


class App:
    client = None
    store = None
    todus = None
    jobs = None
    started = time.time()
    url_cache: OrderedDict = OrderedDict()
    export_cache: OrderedDict = OrderedDict()   # token -> (uid, series, sueltos) para exportar
    delete_tasks: set = set()
    chat_tasks: dict = {}      # msg_id -> tarea que borrará ese mensaje de chat de toDus
    batches: dict = {}         # uid -> lote abierto (varios archivos seguidos, p. ej. una serie)
    full_warned: dict = {}     # uid -> cuándo se avisó por última vez de cola llena (evita spam)
    held: dict = {}            # token -> (trabajo, instante): retenidos por estar repetidos, esperando decisión
    last_tg_msg: dict = {}     # uid -> último archivo de Telegram recibido (lo usa /tgspeed)
    dup_groups: dict = {}      # id de grupo -> grupo de repetidos (un solo mensaje por tanda)
    dup_open: dict = {}        # uid -> id del grupo que está recogiendo repetidos


app = App()


# ---------------------------------------------------------------------------
# Utilidades
# ---------------------------------------------------------------------------
def is_admin(uid) -> bool:
    return uid in config.ADMIN_IDS


def is_allowed(uid) -> bool:
    return is_admin(uid) or uid in config.ALLOWED_USER_IDS or uid in app.store.extra_users()


def clean_err(e) -> str:
    text = str(e) or type(e).__name__
    for secret in (config.BOT_TOKEN, config.TODUS_AUTH_TOKEN, config.API_HASH):
        if secret:
            text = text.replace(secret, "***")
    return text[:300]


async def send(chat_id, text, buttons=None):
    return await app.client.send_message(
        chat_id, text, parse_mode="html", buttons=buttons, link_preview=False
    )


async def safe_edit(msg, text, buttons=None):
    try:
        await msg.edit(text, parse_mode="html", buttons=buttons, link_preview=False)
    except MessageNotModifiedError:
        pass


async def notify(job: Job, text: str, buttons) -> None:
    if job.status_msg is None and job.quiet and job.status in ("queued", "cancelled"):
        return  # lo resume el panel del lote; sin esto, 30 capítulos en cola serían decenas de mensajes y ediciones
    if job.status_msg is None:
        job.status_msg = await send(job.chat_id, text, buttons)
    else:
        await safe_edit(job.status_msg, text, buttons)


async def announce(job: Job) -> bool:
    """Mensaje NUEVO con el resultado: Telegram solo avisa con sonido los mensajes nuevos, no las ediciones."""
    if not job.settings.get("notify_done", True):
        return False
    text, buttons = ui.final_message(job)
    thumb = (job.result or {}).get("thumb") if job.status == "done" else None
    if thumb and len(text) <= 1024:      # el pie de una foto admite 1024 caracteres
        try:
            data = io.BytesIO(thumb)
            data.name = "portada.jpg"
            await app.client.send_file(job.chat_id, data, caption=text, parse_mode="html", buttons=buttons)
            return True
        except Exception as e:
            log.warning("No se pudo enviar la miniatura (%s); va la tarjeta normal", clean_err(e))
    await send(job.chat_id, text, buttons)
    return True


def cache_url(urls: list) -> str:
    token = uuid.uuid4().hex[:8]
    app.url_cache[token] = urls
    while len(app.url_cache) > 200:
        app.url_cache.popitem(last=False)
    return token


def is_sticker_name(filename: str) -> bool:
    f = filename.lower()
    if f.endswith((".webp", ".tgs")):
        return True
    return f.endswith(".zip") and bool(re.search(r"(sticker|pack)", f))


def upload_name_for(orig: str, disguise: bool, seq: int = 0):
    """(nombre con el que se sube, ¿se disfrazó?). Con seq>0 (archivo de un lote) el nombre lleva el orden:
    sticker_001_ab12cd34.webp, sticker_002_…, así 1DM y la galería los muestran en orden."""
    if not disguise or is_sticker_name(orig):
        return orig, False
    ext = os.path.splitext(orig)[1].lower()
    ext = ext if ext in (".webp", ".tgs") else ".webp"
    order = f"{seq:03d}_" if seq > 0 else ""
    return f"sticker_{order}{uuid.uuid4().hex[:8]}{ext}", True


def _upload_seq(job: "Job") -> int:
    b = job.batch_ref
    return job.batch_seq if b is not None else 0   # siempre numerado: el 1ro no queda al final


def media_kind(msg):
    """Tipo de adjunto de Telegram, o None si el mensaje no trae archivo (p. ej. vista previa web)."""
    media = getattr(msg, "media", None)
    if isinstance(media, MessageMediaPhoto):
        return "photo"
    if isinstance(media, MessageMediaDocument):
        for attr, kind in (("sticker", "sticker"), ("voice", "voice"), ("video_note", "video_note"),
                           ("gif", "gif"), ("video", "video"), ("audio", "audio")):
            if getattr(msg, attr, None):
                return kind
        return "document"
    return None


# Nombres que Telegram inventa cuando el archivo no trae nombre real: video_1472, IMG_0031...
_AUTO_NAME_RE = re.compile(r"(?:video|img|image|vid|photo|aud|audio|file|document|animation|gif|voice|movie)"
                           r"[ _-]?\d+(?:[ _-]\d+)*", re.I)
_HASHTAG_RE = re.compile(r"(?<!\w)[#@]\w+", re.U)
_CAP_URL_RE = re.compile(r"(?:https?://|t\.me/)\S+", re.I)
_EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\U00002190-\U000021FF"
    "\U00002B00-\U00002BFF\U0000FE0F\U0000200D\U000020E3\U00003030\U0000303D\U000000A9\U000000AE]+")
_TRIM = " .-\u2013\u2014:_,;"


def title_from_caption(text: str) -> str:
    # Titulo escrito en el mensaje: primera linea con texto, sin hashtags, enlaces ni emoji.
    for raw in (text or "").splitlines():
        line = _CAP_URL_RE.sub(" ", raw)
        line = _HASHTAG_RE.sub(" ", line)
        line = _EMOJI_RE.sub(" ", line)
        line = line.replace("//", " - ").replace("|", " - ").replace("/", "-").replace("\\", "-")
        line = re.sub(r"\s+", " ", line).strip(_TRIM)
        if len(re.sub(r"[\W_]+", "", line, flags=re.U)) >= 3:
            return line[:100].strip(_TRIM)
    return ""


def tg_filename(msg, kind: str) -> str:
    # Nombre del archivo: el que trae Telegram; si no trae (o es de los inventados), el titulo del mensaje.
    f = getattr(msg, "file", None)
    name = getattr(f, "name", None)
    stem, dext = os.path.splitext(DEFAULT_NAMES.get(kind, "archivo"))
    ext = getattr(f, "ext", None) or dext
    title = title_from_caption(getattr(msg, "raw_text", "") or getattr(msg, "message", "") or "")
    caption_first = os.environ.get("TG_CAPTION_FIRST", "").strip().lower() in ("1", "true", "yes", "si", "sí", "on")
    auto = bool(name) and bool(_AUTO_NAME_RE.fullmatch(os.path.splitext(name)[0].strip()))
    if name and not (title and (caption_first or auto)):
        return fetch.safe_filename(name)
    if title:
        if not os.path.splitext(title)[1]:
            title += ext
        return fetch.safe_filename(title)
    if name:
        return fetch.safe_filename(name)
    return fetch.safe_filename(f"{stem}_{getattr(msg, 'id', 0)}{ext}")


def _rss_bytes() -> int:
    try:
        with open("/proc/self/status", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError):
        pass
    return 0


def _ver(*names) -> str:
    for n in names:
        try:
            return md.version(n)
        except Exception:
            continue
    return "no instalado"


def collect_status() -> dict:
    du = shutil.disk_usage(config.DATA_DIR if config.DATA_DIR.exists() else ".")
    running = app.jobs.current is not None
    return {
        "uptime": time.time() - app.started,
        "todus_ok": app.todus.logged,
        "rss": _rss_bytes(),
        "disk_free": du.free,
        "disk_total": du.total,
        "pending": len(app.jobs.active_jobs()) - (1 if running else 0),
        "storage": storage_report(),
        "running": running,
        "limit": f"{config.MAX_FILE_MB} MB" if config.MAX_FILE_MB else "sin límite propio",
        "upload_mode": config.UPLOAD_MODE,
        "can_stream": app.todus.can_stream(),
        "ffmpeg": bool(fetch.ffmpeg_path()),
        "js": fetch.js_runtime(),
        "remote_delete": app.todus.remote_delete_supported(),
        "chat_delete": f"{config.TODUS_CHAT_PHONE}" if (config.TODUS_CHAT_PHONE and app.todus.chat_supported()) else "",
        "cryptg": importlib.util.find_spec("cryptg") is not None,
        "py": sys.version.split()[0],
        "v_telethon": _ver("telethon", "Telethon"),
        "v_ytdlp": _ver("yt-dlp", "yt_dlp"),
        "v_todus": _ver("todus-sdk", "toDus-API", "todus"),
    }


# ---------------------------------------------------------------------------
# Tubería de un trabajo (descarga → disfraz → subida)
# ---------------------------------------------------------------------------
def tune_telegram_part_size() -> None:
    """
    Telethon descarga con UNA petición a la vez y bloques de 128 KB (archivos <=100 MB), así que la
    velocidad queda limitada por la latencia. Bloques de 512 KB (el máximo que admite Telethon)
    reducen 4 veces las peticiones. TG_PART_KB=0 desactiva el ajuste. Valores válidos: 64, 128, 256, 512.
    """
    raw = os.environ.get("TG_PART_KB", "512").strip() or "512"
    try:
        kb = int(raw)
    except ValueError:
        kb = 512
    if kb == 0:
        return
    if kb not in (64, 128, 256, 512):
        log.warning("TG_PART_KB=%s no válido (usa 64, 128, 256 o 512); se usa 512", raw)
        kb = 512
    from telethon import utils as tl_utils

    tl_utils.get_appropriated_part_size = lambda file_size, _kb=kb: _kb
    global _TG_PART
    _TG_PART = kb * 1024
    log.info("Descargas de Telegram con bloques de %d KB", kb)


# ---------------------------------------------------------------------------
# Descarga de Telegram: lectura por rangos en paralelo (opcional) y medición de velocidad
# ---------------------------------------------------------------------------
_TG_PART = 512 * 1024  # tamaño de bloque (lo ajusta tune_telegram_part_size)


async def tg_parallel_read(client, msg, total: int, workers: int, part: int, on_chunk) -> None:
    """Lee `total` bytes del archivo con `workers` peticiones a la vez (cada una toma bloques alternos:
    offset=i*part, stride=workers*part). Llama on_chunk(offset, datos) por cada bloque."""
    chunks = -(-total // part)

    async def worker(i: int) -> None:
        n = -(-(chunks - i) // workers) if chunks > i else 0
        if n <= 0:
            return
        k = 0
        async for chunk in client.iter_download(msg, offset=i * part, stride=workers * part, request_size=part,
                                                chunk_size=part, limit=n):
            await on_chunk((i + k * workers) * part, chunk)
            k += 1

    tasks = [asyncio.ensure_future(worker(i)) for i in range(workers)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:            # sin esto los hermanos siguen escribiendo en el archivo ya cerrado
            if not t.done():
                t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def tg_download_parallel(client, msg, dest: str, size: int, workers: int, part: int, progress,
                               pipe=None) -> str:
    done = 0
    with open(dest, "wb") as f:
        f.truncate(size)

        async def on_chunk(offset: int, chunk) -> None:
            nonlocal done
            f.seek(offset)
            f.write(chunk)
            f.flush()                      # que el que sube vea el bloque ya en disco
            if pipe is not None:
                pipe.mark(offset, len(chunk))
            done += len(chunk)
            await progress(done, size)

        await tg_parallel_read(client, msg, size, workers, part, on_chunk)
    if done != size:
        raise UserError(f"La descarga paralela quedó incompleta ({done} de {size} bytes).")
    return dest


async def tg_bench(client, msg, total: int, workers: int, part: int = _TG_PART) -> tuple:
    """(bytes leídos, segundos) leyendo `total` bytes con `workers` peticiones a la vez, sin escribir a disco."""
    got = 0

    async def on_chunk(offset: int, chunk) -> None:
        nonlocal got
        got += len(chunk)
        await cpu_guard.athrottle()   # sin esto /tgspeed descarga sin freno y puede tumbar el hosting

    t0 = time.monotonic()
    await tg_parallel_read(client, msg, total, workers, part, on_chunk)
    return got, max(time.monotonic() - t0, 0.001)


def tg_verdict(speeds: dict) -> str:
    """speeds: {peticiones_a_la_vez: MiB/s o None si falló}."""
    base = speeds.get(1)
    ok = {k: v for k, v in speeds.items() if v}
    if not base or len(ok) < 2:
        return "No pude comparar (alguna medición falló)."
    k, best = max(((k, v) for k, v in ok.items() if k > 1), key=lambda kv: kv[1], default=(1, base))
    if best >= 1.6 * base:
        return (f"✅ Pedir varios bloques a la vez <b>sí acelera</b> (×{best / base:.1f} con {k}). "
                f"Pon <code>TG_PARALLEL={k}</code> en el .env y reinicia.")
    return ("⚠️ Pedir más bloques a la vez <b>no ayuda</b>: el límite lo pone Telegram (por conexión o por ser cuenta de bot), "
            "no el servidor ni la configuración del bot.")


async def cmd_tgspeed(chat_id, uid, args):
    """Mide la descarga desde Telegram con el último archivo que enviaste: latencia y velocidad con 1 a 32 peticiones."""
    msg = app.last_tg_msg.get(uid)
    doc = getattr(msg, "document", None)
    size = getattr(getattr(msg, "file", None), "size", 0) or 0
    if msg is None or doc is None or size < 4 * MB:
        await send(chat_id, "Envíame primero un archivo o video de al menos 4 MB (puedes cancelar su subida después) "
                            "y vuelve a escribir /tgspeed.")
        return
    total = min(size, 32 * MB)
    await send(chat_id, f"⏱ Midiendo la descarga de Telegram ({ui.fmt_size(total)} por prueba)…")
    part = _TG_PART
    lines = ["📡 <b>Telegram → servidor</b>", f"Archivo: {ui.fmt_size(size)} · DC {getattr(doc, 'dc_id', '?')}"]
    rtts = []
    for _ in range(4):  # la primera incluye abrir la conexión: se descarta
        t0 = time.monotonic()
        try:
            async for _c in app.client.iter_download(msg, offset=0, limit=1, request_size=4096, chunk_size=4096):
                break
        except Exception as e:
            lines.append(f"⚠️ Latencia: {ui.esc(clean_err(e)[:80])}")
            rtts = []
            break
        rtts.append((time.monotonic() - t0) * 1000)
    if len(rtts) > 1:
        lat = min(rtts[1:])
        lines.append(f"⏳ Latencia por petición: <b>{lat:.0f} ms</b> → con 1 petición de {part // 1024} KB, "
                     f"tope teórico ≈ {part / MB / (lat / 1000):.1f} MiB/s")
    speeds: dict = {}
    for k in (1, 4, 8, 16, 24, 32):
        c0 = cpu_guard.cpu_seconds()
        try:
            got, dt = await tg_bench(app.client, msg, total, k, part)
            speeds[k] = got / dt / MB
            used = cpu_guard.cpu_seconds() - c0
            lines.append(f"{'1 petición a la vez' if k == 1 else f'{k} a la vez'}: <b>{speeds[k]:.2f} MiB/s</b> "
                         f"· CPU {used:.1f} s ({used / max(got / MB, 0.001):.3f} s/MiB)")
        except Exception as e:
            speeds[k] = None
            lines.append(f"{k} a la vez: ❌ {ui.esc(clean_err(e)[:90])}")
    lines += ["", tg_verdict(speeds)]
    await send(chat_id, "\n".join(lines))


def _todus_orphans() -> list:
    # Mensajes que el bot envio al chat de toDus y todavia no constan como borrados.
    # Cubre los que quedaron tras un corte, un cambio, o un reintento que se rindio.
    out, seen = [], set()
    for h in app.store.history_all():
        mid, phone = h.get("chat_msg"), h.get("chat_phone")
        if mid and phone and not h.get("deleted") and not h.get("chat_gone") and mid not in seen:
            seen.add(mid)
            out.append(h)
    for r in app.store.pending():
        mid = r.get("msg_id")
        if mid and mid not in seen:
            seen.add(mid)
            out.append({"name": "(registro pendiente)", "chat_msg": mid, "chat_phone": r.get("phone")})
    return out


async def _todus_purge(chat_id, targets: list) -> None:
    wait = await send(chat_id, f"🗑 Borrando <b>{len(targets)}</b> mensajes de toDus…")
    ok = fail = 0
    for h in targets:
        mid, phone = h.get("chat_msg"), h.get("chat_phone")
        task = app.chat_tasks.pop(mid, None)
        if task is not None:
            task.cancel()          # el borrado programado ya no hace falta
        try:
            await asyncio.to_thread(app.todus.delete_chat, phone, mid)
            ok += 1
            app.store.remove_pending(mid)
            app.store.mark_chat_deleted(mid)
        except Exception as e:
            fail += 1
            log.warning("No se pudo borrar el mensaje %s: %s", mid, clean_err(e))
    txt = f"🗑 <b>Limpieza terminada</b>\n✅ Borrados: <b>{ok}</b>"
    if fail:
        txt += (f"\n❌ No se pudieron borrar: <b>{fail}</b>\n"
                f"<i>Siguen en el chat. Vuelve a intentarlo más tarde.</i>")
    await safe_edit(wait, txt, ui.kb_after())


async def cmd_limpiar_todus(chat_id, uid, args):
    # Borra del chat de toDus los mensajes que el bot registro y no llego a borrar.
    if not app.todus.chat_supported():
        await send(chat_id, "⚠️ Esta versión de la librería de toDus no permite borrar mensajes de chat. "
                            "No puedo limpiar nada desde el bot.")
        return
    targets = _todus_orphans()
    if not targets:
        await send(chat_id, "✅ <b>Nada que limpiar.</b> Todo lo que el bot registró ya consta como borrado.")
        return
    if (args or "").strip().lower() in ("all", "todo", "ya", "si", "sí"):
        await _todus_purge(chat_id, targets)
        return
    lines = [f"🗑 <b>Mensajes de toDus sin borrar: {len(targets)}</b>", "",
             "Enviados al chat y no borrados (por un corte, un cambio, o porque el reintento se rindió).", ""]
    for h in targets[:8]:
        lines.append(f"• {ui.file_emoji(h.get('name', ''))} <code>{ui.esc(str(h.get('name', ''))[:45])}</code>")
    if len(targets) > 8:
        lines.append(f"… y {len(targets) - 8} más")
    lines += ["", "<i>Se borran del chat de toDus. Lo que ya bajaste a tu móvil no se toca.</i>"]
    await send(chat_id, "\n".join(lines),
               [[ui._b(f"🗑 Borrar los {len(targets)}", "ltd:go")], [ui._b("🏠 Menú", "menu:start")]])


async def cmd_todustest(chat_id, uid, args):
    """Sube 6 MiB de datos aleatorios a toDus (por el camino real) y mide velocidad y latencia de conexión."""
    await send(chat_id, "⏱ Probando la subida real a toDus (6 MiB; deja un archivo de prueba en toDus)…")
    workdir = config.TMP_DIR / f"todustest_{new_job_id()}"

    def run() -> dict:
        import socket
        from urllib.parse import urlparse

        workdir.mkdir(parents=True, exist_ok=True)
        path = workdir / f"sticker_test_{new_job_id()}.webp"
        path.write_bytes(os.urandom(6 * MB))
        c0, t0 = cpu_guard.cpu_seconds(), time.monotonic()
        _, url = app.todus.upload(str(path), path.name, None, None)
        dt = max(time.monotonic() - t0, 0.001)
        out = {"speed": 6 / dt, "cpu": cpu_guard.cpu_seconds() - c0, "host": urlparse(url).hostname or "", "lat": None}
        if out["host"]:
            best = None
            for _ in range(3):
                try:
                    t1 = time.monotonic()
                    socket.create_connection((out["host"], 443), timeout=10).close()
                    ms = (time.monotonic() - t1) * 1000
                    best = ms if best is None else min(best, ms)
                except OSError:
                    pass
            out["lat"] = best
        return out

    try:
        res = await asyncio.to_thread(run)
    except Exception as e:
        log.exception("todustest falló")
        await send(chat_id, f"❌ No se pudo medir: {ui.esc(clean_err(e))}")
        return
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    lat = f"{res['lat']:.0f} ms" if res["lat"] is not None else "no medible"
    await send(chat_id, "📤 <b>Subida a toDus</b>\n"
                        f"⬆️ <b>{res['speed']:.2f} MiB/s</b> · CPU {res['cpu']:.1f} s\n"
                        f"🌐 Conexión a <code>{ui.esc(res['host'])}</code>: {lat}\n\n"
                        "<i>Si esto es lento pero /speedtest va rápido, el límite es la ruta de este servidor hacia toDus: "
                        "prueba en otro hosting y quédate con el que dé más.</i>")


async def _fetch_telegram(job: Job, workdir) -> str:
    size = job.progress.total
    fetch.ensure_space(workdir, size, config.MIN_FREE_MB)
    dest = fetch.unique_path(workdir, job.orig_name)
    job.progress.set_phase("downloading", name=job.orig_name)
    job.progress.update(0, size)
    async def _on_progress(done, total):
        job.progress.update(done, total)
        await cpu_guard.athrottle()

    workers = config.TG_PARALLEL

    async def _download():
        if workers > 1 and getattr(job.tg_message, "document", None) is not None and size >= 8 * MB:
            try:
                return await tg_download_parallel(app.client, job.tg_message, str(dest), size, workers, _TG_PART,
                                                  _on_progress)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # cualquier fallo (FloodWait, etc.): se repite como siempre, sin paralelo
                log.warning("La descarga paralela falló (%s); se repite de forma normal", clean_err(e))
                try:
                    os.remove(dest)
                except OSError:
                    pass
                job.progress.update(0, size)
        return await app.client.download_media(job.tg_message, file=str(dest), progress_callback=_on_progress)

    job.inner = asyncio.ensure_future(_download())
    try:
        path = await job.inner
    except asyncio.CancelledError:
        if job.cancel_event.is_set():
            raise JobCancelled()
        raise
    except Exception as e:
        log.exception("Falló la descarga desde Telegram")
        raise UserError(f"Telegram no permitió descargar el archivo: {clean_err(e)}") from e
    finally:
        job.inner = None
    if not path:
        raise UserError("Telegram no devolvió el archivo.")
    return str(path)


async def _fetch_link(job: Job, workdir):
    url, mode = job.url, job.mode
    prog = job.progress
    maxb = config.MAX_FILE_MB * MB
    quality = job.settings.get("quality", config.DEFAULT_QUALITY)
    prog.set_phase("analyzing", name=url)

    def direct():
        return fetch.download_direct(url, workdir, prog, job.cancel_event, maxb,
                                     config.MIN_FREE_MB, config.ALLOW_PRIVATE_URLS,
                                     max_retries=config.DOWNLOAD_RETRIES)

    def ytdlp(m):
        return fetch.download_ytdlp(url, workdir, m, quality, prog, job.cancel_event, maxb,
                                    config.YTDLP_COOKIES, config.MIN_FREE_MB)

    if mode in ("video", "audio"):
        res = await asyncio.to_thread(ytdlp, mode)
    elif mode == "direct":
        res = await asyncio.to_thread(direct)
    elif fetch.is_video_platform(url):
        res = await asyncio.to_thread(ytdlp, "video")
    elif fetch.looks_like_file(url):
        res = await asyncio.to_thread(direct)
    else:
        try:
            res = await asyncio.to_thread(direct)
        except fetch.NotDirect:
            prog.set_phase("analyzing", name=url)
            res = await asyncio.to_thread(ytdlp, "video")
    return res.path, res.name


def _schedule_remote_delete(job: Job, file_id: str) -> None:
    if not config.STICKER_AUTO_DELETE or not app.todus.remote_delete_supported():
        return
    if str(file_id).startswith(config.STICKERS_BASE + "/"):
        return   # el bucket publico lo borra el vigilante persistente, con su propio TTL
    hours = config.STICKER_DELETE_HOURS

    async def _job():
        await asyncio.sleep(hours * 3600)
        await asyncio.to_thread(app.todus.delete_remote, file_id)

    task = asyncio.ensure_future(_job())
    app.delete_tasks.add(task)
    task.add_done_callback(app.delete_tasks.discard)
    job.result["delete_note"] = f"⏳ Se borrará de toDus en {hours:g} h."


_DELETE_BACKOFF = (60, 300, 900, 3600)   # esperas entre reintentos de borrado (después, cada 6 h)
_DELETE_LONG_WAIT = 6 * 3600
_DELETE_GIVE_UP = 3 * 86400              # se deja de insistir 3 días después de la hora prevista


async def _chat_delete_later(phone: str, msg_id: str, due_at: float) -> None:
    """Borra el mensaje de chat de toDus a la hora prevista. NO se rinde si falla: el registro pendiente
    solo se elimina al borrarlo de verdad (o tras 3 días de intentos), y sobrevive a los reinicios."""
    await asyncio.sleep(max(0.0, due_at - time.time()))
    n = 0
    while True:
        try:
            await asyncio.to_thread(app.todus.delete_chat, phone, msg_id)
        except Exception as e:  # CancelledError no es Exception: al apagar el bot el registro se conserva
            n += 1
            if time.time() > due_at + _DELETE_GIVE_UP:
                log.error("Desisto de borrar el mensaje %s tras %d intentos: %s", msg_id, n, clean_err(e))
                app.store.remove_pending(msg_id)
                return
            wait = _DELETE_BACKOFF[n - 1] if n <= len(_DELETE_BACKOFF) else _DELETE_LONG_WAIT
            log.warning("No se pudo borrar el mensaje %s (intento %d): %s. Reintento en %s s",
                        msg_id, n, clean_err(e), wait)
            await asyncio.sleep(wait)
            continue
        log.info("Mensaje %s borrado del chat de toDus", msg_id)
        app.store.remove_pending(msg_id)
        app.store.mark_chat_deleted(msg_id)
        return


def _track_chat_delete(phone: str, msg_id: str, due_at: float) -> None:
    task = asyncio.ensure_future(_chat_delete_later(phone, msg_id, due_at))
    app.chat_tasks[msg_id] = task
    app.delete_tasks.add(task)
    task.add_done_callback(app.delete_tasks.discard)
    # el registro se limpia al terminar la tarea (también si se cancela antes de empezar), sin pisar una tarea nueva
    task.add_done_callback(lambda t, m=msg_id: app.chat_tasks.pop(m, None) if app.chat_tasks.get(m) is t else None)


async def _schedule_chat_cleanup(job: Job, url: str, name: str, size: int) -> None:
    """Opcional: envía el archivo como mensaje de toDus y lo borra pasadas N horas."""
    phone = config.TODUS_CHAT_PHONE
    if not phone or not config.STICKER_AUTO_DELETE:
        return
    if not app.todus.chat_supported():
        job.result["delete_note"] = "⚠️ La librería de toDus no permite enviar/borrar mensajes."
        return
    try:
        msg_id = await asyncio.to_thread(app.todus.send_chat, phone, url, name, size)
    except Exception as e:
        log.warning("No se pudo enviar el mensaje a toDus: %s", clean_err(e))
        job.result["delete_note"] = "⚠️ No se pudo enviar el mensaje de chat (revisa el log)."
        return
    hours = config.STICKER_DELETE_HOURS
    due = time.time() + hours * 3600
    app.store.add_pending({"msg_id": msg_id, "phone": phone, "at": due})
    app.store.update_history(job.id, chat_msg=msg_id, chat_phone=phone)
    _track_chat_delete(phone, msg_id, due)
    job.result.update({"chat_msg": msg_id, "chat_phone": phone, "can_delete": True})
    job.result["delete_note"] = f"💬 Enviado a {phone}. El mensaje se borrará en {hours:g} h."


def restore_pending_deletes() -> None:
    for rec in app.store.pending():
        _track_chat_delete(rec["phone"], rec["msg_id"], rec["at"])


# ---------------------------------------------------------------------------
# Archivos conservados: si la subida falla o el bot se cae, se reintenta sin descargar de nuevo.
# Regla: se borran al subir bien, al cancelar (descarga o subida) y al caducar (RETAIN_HOURS).
# ---------------------------------------------------------------------------
def _rm_tmp_dir(path) -> None:
    """Borra una carpeta de trabajo, y solo si cuelga directamente de TMP_DIR."""
    try:
        p = Path(path).resolve()
        if p.parent == config.TMP_DIR.resolve():
            shutil.rmtree(p, ignore_errors=True)
    except (OSError, ValueError):
        pass


def _active_retain_ids() -> set:
    return {(j.retain_id or j.id) for j in app.jobs.active_jobs()}


def drop_retained(rid: str, delete_files: bool = True) -> bool:
    rec = app.store.get_retained(rid)
    if rec is None:
        return False
    if delete_files:
        _rm_tmp_dir(rec.get("dir", ""))
    app.store.remove_retained(rid)
    return True


def register_retained(job: Job, workdir, path, orig, upload_name, disguised, size) -> bool:
    """Anota el archivo ya descargado ANTES de subirlo, así sobrevive a un fallo o a un reinicio."""
    cap = config.RETAIN_MAX_MB * MB
    if config.RETAIN_HOURS <= 0 or size > cap:
        return False
    active = _active_retain_ids()
    others = sorted((r for r in app.store.retained() if r.get("id") != job.id), key=lambda r: r.get("at", 0))
    total = sum(int(r.get("size") or 0) for r in others)
    for r in others:  # hacer sitio: se borra primero lo más antiguo
        if total + size <= cap:
            break
        if r.get("id") in active:
            continue
        total -= int(r.get("size") or 0)
        drop_retained(r["id"])
        log.info("Archivo conservado %s borrado para hacer sitio", r.get("id"))
    if total + size > cap:
        return False
    now = time.time()
    app.store.add_retained({
        "id": job.id, "user": job.user_id, "chat": job.chat_id, "dir": str(workdir), "path": str(path),
        "orig": orig, "upload_name": upload_name, "disguised": bool(disguised), "size": size,
        "source": fetch.host_of(job.url) if job.kind == "link" else "Telegram",
        "error": "", "at": now, "until": now + config.RETAIN_HOURS * 3600,
    })
    return True


def purge_expired_retained() -> int:
    now, n = time.time(), 0
    active = _active_retain_ids()
    for r in app.store.retained():
        if r.get("id") in active:
            continue
        if float(r.get("until") or 0) <= now or not os.path.exists(r.get("path", "")):
            drop_retained(r["id"])
            n += 1
    return n


def cleanup_tmp_on_start() -> None:
    """Al arrancar: borra restos de ejecuciones anteriores, salvo los archivos conservados vigentes."""
    purge_expired_retained()
    keep = {Path(r.get("dir", "")).name for r in app.store.retained()}
    if config.TMP_DIR.exists():
        for child in config.TMP_DIR.iterdir():
            if child.name not in keep:
                shutil.rmtree(child, ignore_errors=True)


_JANITOR_EVERY = 600
_ORPHAN_AGE = 2 * 3600


def _dir_size(path) -> int:
    total = 0
    try:
        if os.path.isfile(path):
            return os.path.getsize(path)
        for root, _, files in os.walk(path):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(root, f))
                except OSError:
                    pass
    except OSError:
        pass
    return total


def storage_report() -> dict:
    """Lo que ocupa el bot: temporales de trabajos, archivos conservados para reintentar, y datos + log."""
    retained_dirs = {Path(r.get("dir", "")).name for r in app.store.retained()}
    tmp = retained = data = 0
    if config.TMP_DIR.exists():
        for child in config.TMP_DIR.iterdir():
            size = _dir_size(child)
            if child.name in retained_dirs:
                retained += size
            else:
                tmp += size
    if config.DATA_DIR.exists():
        for child in config.DATA_DIR.iterdir():
            if child.resolve() != config.TMP_DIR.resolve():
                data += _dir_size(child)
    return {"tmp": tmp, "retained": retained, "data": data}


def _sweep_orphans(max_age: float = _ORPHAN_AGE) -> int:
    """Red de seguridad: borra carpetas de trabajo huérfanas (ni activas ni conservadas) con más de 2 h."""
    if not config.TMP_DIR.exists():
        return 0
    keep = {j.id for j in app.jobs.active_jobs()} | {Path(r.get("dir", "")).name for r in app.store.retained()}
    now, n = time.time(), 0
    for child in config.TMP_DIR.iterdir():
        try:
            if child.name not in keep and now - child.stat().st_mtime > max_age:
                shutil.rmtree(child, ignore_errors=True)
                n += 1
        except OSError:
            pass
    return n


async def retained_janitor() -> None:
    while True:
        await asyncio.sleep(_JANITOR_EVERY)
        try:
            n, o, h = purge_expired_retained(), _sweep_orphans(), _prune_held()
            if n or o or h:
                log.info("Limpieza: %d conservados caducados, %d carpetas huérfanas, %d repetidos olvidados", n, o, h)
        except Exception:
            log.exception("Error en la limpieza periódica")


def cancel_job(job_id: str, uid: int, admin: bool) -> str:
    """Cancela un trabajo; si era un reintento en cola, borra también el archivo conservado."""
    job = app.jobs.get(job_id)
    res = app.jobs.cancel(job_id, uid, admin)
    if res == "ok" and job is not None and job.kind == "retry" and job.status == "cancelled":
        drop_retained(job.retain_id)
    save_queue()
    return res


# ---------------------------------------------------------------------------
# Subida
# ---------------------------------------------------------------------------
async def _upload(job: Job, path, upload_name, size, orig):
    """Sube a toDus con reintentos automáticos. Devuelve (file_id, url)."""
    prog = job.progress
    attempts = 1 + max(0, config.UPLOAD_RETRIES)
    last = None
    for n in range(1, attempts + 1):
        prog.set_phase("uploading", name=orig, note="" if n == 1 else f"Reintento {n - 1} de {attempts - 1}")
        prog.update(0, size)
        try:
            return await asyncio.to_thread(app.todus.upload, path, upload_name, prog.update, job.cancel_event)
        except UploadCancelled:
            raise JobCancelled()
        except Exception as e:
            if job.cancel_event.is_set():
                raise JobCancelled()
            last = e
            if not getattr(e, "retryable", not isinstance(e, UserError)) or n == attempts:
                break
            log.warning("La subida a toDus falló (intento %d de %d): %s", n, attempts, clean_err(e))
            prog.note = f"Falló: {clean_err(e)[:70]}. Reintentando…"
            end = time.monotonic() + config.UPLOAD_RETRY_WAIT * n
            while time.monotonic() < end:
                if job.cancel_event.is_set():
                    raise JobCancelled()
                await asyncio.sleep(0.5)
    if isinstance(last, UserError):
        raise last
    log.error("Falló la subida a toDus", exc_info=last)
    raise UserError(f"Falló la subida a toDus: {clean_err(last)}") from last


def _bump(job: Job, **kw) -> None:
    """Suma a las estadísticas globales y a las del usuario."""
    app.store.bump(**kw)
    app.store.bump_user(job.user_id, **kw)


def _record_success(job: Job, orig, upload_name, disguised, size, file_id, url, source) -> None:
    try:
        can_delete = bool(app.todus.remote_delete_supported())
    except Exception:
        can_delete = False
    job.result = {"orig_name": orig, "upload_name": upload_name, "disguised": disguised,
                  "size": size, "url": url, "file_id": file_id, "can_delete": can_delete}
    app.store.add_history({"id": job.id, "user": job.user_id, "name": orig,
                           "upload_name": upload_name, "size": size, "url": url,
                           "ts": time.time(), "source": source, "file_id": file_id,
                           "keys": list(job.dup_keys), "disguised": bool(disguised),
                           "batch": job.batch_id, "seq": job.batch_seq,
                           "series": fetch.series_of(orig)[0], "ep": fetch.series_of(orig)[1]})
    if str(url).startswith(config.STICKERS_BASE + "/") and config.STICKERS_DELETE_HOURS > 0:
        app.store.add_purge({"url": str(url),
                             "at": time.time() + config.STICKERS_DELETE_HOURS * 3600})
    _bump(job, jobs_ok=1, bytes_up=size)
    try:
        _schedule_remote_delete(job, file_id)
    except Exception:
        log.exception("No se pudo programar el borrado remoto")


def _overlap_ok(job: Job) -> bool:
    # Descargar y subir a la vez: solo con tamano conocido de antemano y subida desde disco.
    size = int(job.progress.total or 0)
    return (config.OVERLAP and job.kind == "tg" and size >= config.OVERLAP_MIN_MB * MB
            and getattr(job.tg_message, "document", None) is not None
            and app.todus.can_stream())


async def _overlap(job: Job, workdir) -> dict:
    # Descarga de Telegram y subida a toDus A LA VEZ: el que sube lee del archivo segun se va escribiendo.
    # El total pasa a ser lo que tarde la fase mas lenta, en vez de la suma de las dos.
    size = int(job.progress.total)
    orig = job.orig_name
    upload_name, disguised = upload_name_for(orig, job.settings.get("disguise", True), _upload_seq(job))
    fetch.ensure_space(workdir, size, config.MIN_FREE_MB)
    dest = fetch.unique_path(workdir, upload_name)
    pipe = GrowingFile(str(dest), size)
    up = {"done": 0}
    job.progress.set_phase("overlap", name=orig)
    job.progress.update(0, size)

    def _note():
        job.progress.note = f"⬆️ Subido a la vez: {up['done'] * 100 // max(size, 1)}%"

    async def _on_chunk(done, total):
        job.progress.update(done, total)
        _note()
        await cpu_guard.athrottle()

    async def _seq_progress(done, total):
        pipe.mark(0, done)
        await _on_chunk(done, total)

    async def _download():
        if config.TG_PARALLEL > 1 and size >= 8 * MB:
            try:
                return await tg_download_parallel(app.client, job.tg_message, str(dest), size,
                                                  config.TG_PARALLEL, _TG_PART, _on_chunk, pipe)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                if up["done"]:
                    raise                  # ya se estaba subiendo: no se puede reescribir el archivo
                log.warning("Descarga paralela falló (%s); se repite de forma normal", clean_err(e))
                pipe.reset()
                try:
                    os.remove(dest)
                except OSError:
                    pass
                job.progress.update(0, size)
        return await app.client.download_media(job.tg_message, file=str(dest), progress_callback=_seq_progress)

    def _up_progress(done, total):
        up["done"] = int(done or 0)
        _note()

    async def _upload_when_ready():
        start = min(max(config.OVERLAP_START_MB * MB, 1), size)
        while pipe.written < start:
            if pipe.failed is not None:
                raise PipeError(str(pipe.failed))
            if job.cancel_event.is_set():
                raise JobCancelled()
            await asyncio.sleep(0.05)
        return await asyncio.to_thread(app.todus.upload_pipe, str(dest), upload_name, size, pipe,
                                       _up_progress, job.cancel_event)

    dl = asyncio.ensure_future(_download())
    job.inner = dl
    up_task = asyncio.ensure_future(_upload_when_ready())
    try:
        try:
            await dl
        except asyncio.CancelledError:
            pipe.fail(JobCancelled())
            raise
        except Exception as e:
            pipe.fail(e)
            log.warning("La descarga solapada falló: %s", clean_err(e))
            raise UserError(f"Telegram no permitió descargar el archivo: {clean_err(e)}") from e
        if os.path.getsize(str(dest)) != size:
            pipe.fail(UserError("archivo incompleto"))
            raise UserError("La descarga quedó incompleta.")
        pipe.finish()
        _bump(job, bytes_down=size)
        kept = register_retained(job, workdir, str(dest), orig, upload_name, disguised, size)
        try:
            file_id, url = await up_task
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if job.cancel_event.is_set():
                raise JobCancelled()
            log.warning("La subida a la vez falló (%s); se reintenta por el camino normal", clean_err(e))
            job.progress.note = ""
            try:
                file_id, url = await _upload(job, str(dest), upload_name, size, orig)
            except Exception:
                job.retained = bool(kept)
                raise
        return {"path": str(dest), "orig": orig, "size": size, "upload_name": upload_name,
                "disguised": disguised, "file_id": file_id, "url": url}
    finally:
        if not up_task.done():
            up_task.cancel()
        job.inner = None


def _link_overlap_ok(job: Job) -> bool:
    # Solape para enlaces directos: no para plataformas (yt-dlp reescribe el archivo al unir pistas).
    if not (config.OVERLAP and job.kind == "link" and app.todus.can_stream()):
        return False
    if job.mode not in ("auto", "direct"):
        return False
    return not fetch.is_video_platform(job.url)


async def _link_plain_finish(job: Job, workdir, res) -> dict:
    # La descarga directa termino sin solape: disfraz, conservar y subir por el camino normal.
    orig, path = res.name, res.path
    size = os.path.getsize(path)
    _bump(job, bytes_down=size)
    upload_name, disguised = upload_name_for(orig, job.settings.get("disguise", True), _upload_seq(job))
    if os.path.basename(path) != upload_name:
        newp = os.path.join(os.path.dirname(path), upload_name)
        os.replace(path, newp)
        path = newp
    kept = register_retained(job, workdir, path, orig, upload_name, disguised, size)
    try:
        file_id, url = await _upload(job, path, upload_name, size, orig)
    except Exception:
        job.retained = bool(kept)
        raise
    return {"path": path, "orig": orig, "size": size, "upload_name": upload_name,
            "disguised": disguised, "file_id": file_id, "url": url}


async def _overlap_link(job: Job, workdir) -> dict:
    # Descarga directa y subida a toDus A LA VEZ. Si el tamano no se sabe o es pequeno,
    # termina la descarga y sube normal (mismo resultado, sin solape).
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()
    info: dict = {}
    pipe = GrowingFile("", 0)
    up = {"done": 0}
    up_task = None

    def on_start(name, total, part_path):
        info["name"], info["total"], info["part"] = name, int(total or 0), str(part_path)
        pipe.path, pipe.size = str(part_path), int(total or 0)
        loop.call_soon_threadsafe(ready.set)

    def direct():
        return fetch.download_direct(job.url, workdir, job.progress, job.cancel_event,
                                     config.MAX_FILE_MB * MB, config.MIN_FREE_MB,
                                     config.ALLOW_PRIVATE_URLS,
                                     max_retries=config.DOWNLOAD_RETRIES,
                                     pipe=pipe, on_start=on_start)

    job.progress.set_phase("analyzing", name=job.url)
    dl = asyncio.ensure_future(asyncio.to_thread(direct))
    job.inner = dl
    try:
        waiter = asyncio.ensure_future(ready.wait())
        await asyncio.wait({waiter, dl}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if dl.done():
            # termino o fallo antes de poder solapar (NotDirect lo maneja run_pipeline)
            res = dl.result()
            pipe.finish()
            return await _link_plain_finish(job, workdir, res)
        total = int(info.get("total") or 0)
        orig = info.get("name") or "archivo"
        if total < max(config.OVERLAP_MIN_MB * MB, 1):
            res = await dl
            pipe.finish()
            return await _link_plain_finish(job, workdir, res)
        upload_name, disguised = upload_name_for(orig, job.settings.get("disguise", True), _upload_seq(job))
        job.progress.set_phase("overlap", name=orig)
        job.progress.update(job.progress.done, total)

        def _up_progress(done, t):
            up["done"] = int(done or 0)
            job.progress.note = f"⬆️ Subido a la vez: {up['done'] * 100 // max(total, 1)}%"

        async def _upload_when_ready():
            start = min(max(config.OVERLAP_START_MB * MB, 1), total)
            while pipe.written < start:
                if pipe.failed is not None:
                    raise PipeError(str(pipe.failed))
                if job.cancel_event.is_set():
                    raise JobCancelled()
                await asyncio.sleep(0.05)
            return await asyncio.to_thread(app.todus.upload_pipe, info["part"], upload_name, total, pipe,
                                           _up_progress, job.cancel_event)

        up_task = asyncio.ensure_future(_upload_when_ready())
        try:
            res = await dl
        except asyncio.CancelledError:
            pipe.fail(JobCancelled())
            raise
        except Exception as e:
            pipe.fail(e)
            raise
        pipe.finish()
        _bump(job, bytes_down=res.size)
        kept = register_retained(job, workdir, res.path, orig, upload_name, disguised, res.size)
        try:
            file_id, url = await up_task
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if job.cancel_event.is_set():
                raise JobCancelled()
            log.warning("La subida a la vez falló (%s); se reintenta por el camino normal", clean_err(e))
            job.progress.note = ""
            try:
                file_id, url = await _upload(job, res.path, upload_name, res.size, orig)
            except Exception:
                job.retained = bool(kept)
                raise
        return {"path": res.path, "orig": orig, "size": res.size, "upload_name": upload_name,
                "disguised": disguised, "file_id": file_id, "url": url}
    finally:
        if up_task is not None and not up_task.done():
            up_task.cancel()
        if not dl.done():
            dl.cancel()
        job.inner = None


async def _attach_thumb(job: Job) -> None:
    # Miniatura del video para la tarjeta de resultado. Si falla, la tarjeta va igual que siempre.
    if not getattr(config, "RESULT_THUMB", True) or job.kind != "tg" or job.result is None:
        return
    doc = getattr(job.tg_message, "document", None)
    if not getattr(doc, "thumbs", None):
        return
    try:
        buf = io.BytesIO()
        await asyncio.wait_for(app.client.download_media(job.tg_message, file=buf, thumb=-1), timeout=20)
        data = buf.getvalue()
        if 0 < len(data) <= 400 * 1024:
            job.result["thumb"] = data
    except Exception as e:
        log.debug("Sin miniatura para %s: %s", job.id, clean_err(e))


async def run_pipeline(job: Job) -> None:
    if job.kind == "retry":
        await _run_retry(job)
        return
    workdir = config.TMP_DIR / job.id
    workdir.mkdir(parents=True, exist_ok=True)
    keep = False       # True: la carpeta se conserva para reintentar la subida
    uploading = False
    try:
        r = None
        if job.kind == "tg" and _overlap_ok(job):
            r = await _overlap(job, workdir)          # descarga y subida a la vez
        elif job.kind == "link" and _link_overlap_ok(job):
            try:
                r = await _overlap_link(job, workdir)
            except fetch.NotDirect:
                r = None                              # era una pagina web: lo intenta yt-dlp
        if r is not None:
            uploading = True
            keep = app.store.get_retained(job.id) is not None
            size, orig, path = r["size"], r["orig"], r["path"]
            upload_name, disguised = r["upload_name"], r["disguised"]
            _record_success(job, orig, upload_name, disguised, size, r["file_id"], r["url"],
                            fetch.host_of(job.url) if job.kind == "link" else "Telegram")
            await _attach_thumb(job)
            try:
                await _schedule_chat_cleanup(job, r["url"], upload_name, size)
            except Exception:
                log.exception("Falló el envío del mensaje de chat tras una subida correcta")
            drop_retained(job.id)
            keep = False
            return
        if job.kind == "tg":
            path, orig = await _fetch_telegram(job, workdir), job.orig_name
        else:
            path, orig = await _fetch_link(job, workdir)
        if job.cancel_event.is_set():
            raise JobCancelled()

        size = os.path.getsize(path)
        _bump(job, bytes_down=size)
        upload_name, disguised = upload_name_for(orig, job.settings.get("disguise", True), _upload_seq(job))
        if os.path.basename(path) != upload_name:
            newp = os.path.join(os.path.dirname(path), upload_name)
            os.replace(path, newp)
            path = newp

        uploading = True
        keep = register_retained(job, workdir, path, orig, upload_name, disguised, size)
        file_id, url = await _upload(job, path, upload_name, size, orig)
        source = fetch.host_of(job.url) if job.kind == "link" else "Telegram"
        _record_success(job, orig, upload_name, disguised, size, file_id, url, source)
        await _attach_thumb(job)
        try:
            await _schedule_chat_cleanup(job, url, upload_name, size)
        except Exception:
            log.exception("Falló el envío del mensaje de chat tras una subida correcta")
        drop_retained(job.id)  # subió bien: el archivo se borra
        keep = False
    except JobCancelled:
        if job.defer and keep:  # aplazada por el usuario: se conserva para reintentar luego
            msg = "⏳ Subida aplazada porque toDus iba muy lento. El archivo se conserva: usa /reintentar cuando mejore."
            job.retained = True
            app.store.update_retained(job.id, error="Aplazada: toDus iba muy lento")
            _bump(job, jobs_failed=1)
            raise UserError(msg)
        keep = False
        drop_retained(job.id)  # cancelar = borrar lo descargado
        _bump(job, jobs_cancelled=1)
        raise
    except Exception as e:
        _bump(job, jobs_failed=1)
        if (uploading and keep) or job.retained:
            job.retained = True
            app.store.update_retained(job.id, error=clean_err(e)[:200])
        elif uploading and isinstance(e, UserError):
            raise UserError(
                f"{e}\n\n⚠️ No pude conservar el archivo (supera el tope de {config.RETAIN_MAX_MB} MB o la "
                f"conservación está desactivada). Tendrás que enviarlo otra vez."
            ) from e
        raise
    finally:
        if not keep and not job.retained:
            _rm_tmp_dir(workdir)


async def _run_retry(job: Job) -> None:
    """Vuelve a subir un archivo conservado, sin descargarlo otra vez."""
    rec = app.store.get_retained(job.retain_id)
    path = (rec or {}).get("path", "")
    if not rec or not path or not os.path.exists(path):
        if rec:
            drop_retained(rec["id"])
        raise UserError("El archivo conservado ya no existe (caducó o se borró). Envíalo de nuevo.")
    orig, upload_name = rec["orig"], rec["upload_name"]
    job.orig_name = orig
    size = os.path.getsize(path)
    try:
        file_id, url = await _upload(job, path, upload_name, size, orig)
        _record_success(job, orig, upload_name, bool(rec.get("disguised")), size, file_id, url,
                        rec.get("source", "Telegram"))
        try:
            await _schedule_chat_cleanup(job, url, upload_name, size)
        except Exception:
            log.exception("Falló el envío del mensaje de chat tras una subida correcta")
        drop_retained(rec["id"])  # subió bien: se borra
    except JobCancelled:
        if job.defer:  # aplazada otra vez: el archivo sigue conservado
            job.retained = True
            app.store.update_retained(rec["id"], error="Aplazada: toDus iba muy lento",
                                      until=time.time() + config.RETAIN_HOURS * 3600)
            _bump(job, jobs_failed=1)
            raise UserError("⏳ Subida aplazada porque toDus iba muy lento. El archivo sigue conservado: usa /reintentar cuando mejore.")
        drop_retained(rec["id"])  # cancelar = borrar
        _bump(job, jobs_cancelled=1)
        raise
    except Exception as e:
        job.retained = True
        _bump(job, jobs_failed=1)
        app.store.update_retained(rec["id"], error=clean_err(e)[:200],
                                  until=time.time() + config.RETAIN_HOURS * 3600)
        raise


# ---------------------------------------------------------------------------
# Encolar trabajos
# ---------------------------------------------------------------------------
_BATCH_TICK_MIN = 2.0  # segundos mínimos entre actualizaciones del panel del lote


@dataclass
class Batch:
    """Varios archivos seguidos del mismo usuario (p. ej. una serie). Un solo panel y un .txt final."""
    uid: int
    chat_id: int
    jobs: list = field(default_factory=list)
    panel: object = None
    last_text: str = ""
    id: str = ""                  # id persistente del lote: el .txt se arma con el historial
    offset: int = 0               # capitulos ya subidos en ejecuciones anteriores


def _join_batch(job: Job):
    """Mete el trabajo en el lote abierto del usuario (o abre uno). Devuelve (lote, quiet).
    El lote tiene id persistente: si el bot se reinicia, el .txt final se arma con el historial
    y sigue incluyendo los capitulos que ya habian subido antes del corte."""
    b = app.batches.get(job.user_id)
    if (b is None or all(j.status in FINISHED for j in b.jobs)
            or (job.batch_id and b.id != job.batch_id)):
        bid = job.batch_id or new_job_id()
        prev = app.store.history_by_batch(bid)
        b = Batch(uid=job.user_id, chat_id=job.chat_id, id=bid, offset=len(prev))
        app.batches[job.user_id] = b
        app.store.set_batch(bid, uid=job.user_id, chat=job.chat_id, at=time.time(), sent=False)
        task = asyncio.ensure_future(_batch_watch(b))
        app.delete_tasks.add(task)  # referencia fuerte mientras viva
        task.add_done_callback(app.delete_tasks.discard)
    quiet = any(j.status not in FINISHED for j in b.jobs) or b.offset > 0
    b.jobs.append(job)
    job.batch_ref, job.batch_id = b, b.id
    if not job.batch_seq:
        job.batch_seq = b.offset + len(b.jobs)
    return b, quiet


async def _batch_watch(b: Batch) -> None:
    """Actualiza el panel del lote y, cuando todo termina, envía el resumen y el .txt de enlaces."""
    try:
        while True:
            await asyncio.sleep(max(_BATCH_TICK_MIN, config.PROGRESS_INTERVAL))
            finished = all(j.status in FINISHED for j in b.jobs)
            if b.offset + len(b.jobs) >= 2:
                await _batch_panel(b, final=finished)
            if finished:
                await _batch_finish(b)
                return
    finally:
        if app.batches.get(b.uid) is b:
            app.batches.pop(b.uid, None)


async def _batch_panel(b: Batch, final: bool) -> None:
    text, buttons = ui.batch_panel(b.jobs, final, app.jobs.is_paused(b.uid), extra_ok=b.offset)
    if text == b.last_text:
        return
    b.last_text = text
    try:
        if b.panel is None:
            b.panel = await send(b.chat_id, text, buttons)
        else:
            await safe_edit(b.panel, text, buttons)
    except Exception as e:
        log.warning("No se pudo actualizar el panel del lote: %s", clean_err(e))


def _sh_quote(text: str) -> str:
    return "'" + text.replace("'", "'\\''") + "'"


def _disk_name(url: str) -> str:
    # Nombre con el que 1DM guarda el archivo: el ultimo trozo de la ruta del enlace.
    # toDus devuelve URLs tipo .../92c/<hash> y 1DM usa ese <hash> como nombre;
    # el nombre con el que se subio (sticker_001_....webp) no aparece por ningun lado.
    u = str(url or "").split("?", 1)[0].split("#", 1)[0].rstrip("/")
    return u.rsplit("/", 1)[-1]


def rename_script(pairs: list, script_name: str) -> str:
    """Script de shell que devuelve a cada archivo descargado su nombre original. pairs: [(subido, original)]."""
    lines = [
        "#!/bin/sh",
        "# Renombra los archivos descargados de toDus a sus nombres originales.",
        "# Guárdalo en la carpeta donde 1DM los descargó y ejecútalo allí (en Termux):",
        f"#   sh {script_name}",
        "ren() {",
        '  if [ -e "$2" ]; then echo "• Ya existe, no lo toco: $2"; return; fi',
        '  for cand in "$1" "$1".*; do',
        '    if [ -f "$cand" ]; then mv -- "$cand" "$2" && echo "✔ $2"; return; fi',
        '  done',
        '  echo "✘ No encontré: $1"',
        "}",
        "",
    ]
    seen: dict = {}
    for uploaded, orig in pairs:
        dest = re.sub(r"[\x00-\x1f/\\]", "_", str(orig)).strip() or "archivo"
        n = seen.get(dest.lower(), 0) + 1
        seen[dest.lower()] = n
        if n > 1:  # dos capítulos con el mismo nombre original: no se pisan
            stem, ext = os.path.splitext(dest)
            dest = f"{stem} ({n}){ext}"
        lines.append(f"ren {_sh_quote(uploaded)} {_sh_quote(dest)}")
    lines += ["", 'echo "Listo."', ""]
    return "\n".join(lines)


async def _send_text_file(chat_id, name: str, text: str, caption: str, what: str) -> None:
    data = io.BytesIO(text.encode("utf-8"))
    data.name = name
    try:
        await app.client.send_file(chat_id, data, force_document=True, parse_mode="html", caption=caption)
    except Exception as e:
        log.warning("No se pudo enviar %s: %s", what, clean_err(e))


def _batch_rows(b: Batch) -> list:
    """(seq, url, subido, original, disfraz) de TODO el lote, incluidos los capitulos que subieron
    antes de un reinicio: se leen del historial, no de la memoria."""
    seen, rows = set(), []
    for h in app.store.history_by_batch(b.id):
        url, hid = str(h.get("url") or ""), h.get("id")
        if url and hid not in seen:
            seen.add(hid)
            rows.append((int(h.get("seq") or 0), url, str(h.get("upload_name") or ""),
                         str(h.get("name") or ""), bool(h.get("disguised"))))
    for j in b.jobs:
        r = j.result or {}
        if j.status == "done" and r.get("url") and j.id not in seen:
            seen.add(j.id)
            rows.append((j.batch_seq, str(r["url"]), str(r.get("upload_name") or ""),
                         str(r.get("orig_name") or ""), bool(r.get("disguised"))))
    rows.sort(key=lambda t: t[0])
    return rows


async def _batch_finish(b: Batch) -> None:
    rows = _batch_rows(b)
    total = b.offset + len(b.jobs)
    if total < 2:
        return
    stamp = time.strftime("%Y%m%d_%H%M")
    if rows:
        extra = f" (incluye {b.offset} de antes del reinicio)" if b.offset else ""
        await _send_text_file(
            b.chat_id, f"enlaces_{stamp}.txt", "\n".join(r[1] for r in rows) + "\n",
            f"📄 <b>Enlaces del lote</b> · {len(rows)}{extra}\n"
            f"Impórtalo en 1DM con su opción de importar desde un archivo de texto.",
            "el .txt de enlaces")
    pairs = [(_disk_name(r[1]), r[3]) for r in rows if r[1]]
    if len(pairs) >= 2:
        script = f"renombrar_{stamp}.sh"
        await _send_text_file(
            b.chat_id, script, rename_script(pairs, script),
            f"🪄 <b>Renombrado automático</b> · {len(pairs)}\nGuárdalo en la carpeta donde 1DM descargó los archivos "
            f"y ejecútalo ahí (Termux): <code>sh {script}</code>",
            "el script de renombrado")
    app.store.set_batch(b.id, sent=True)
    failed = [j for j in b.jobs if j.status == "failed"]
    if failed:
        lines = [f"⚠️ <b>{len(failed)} no se pudieron subir</b>"]
        for j in failed[:10]:
            lines.append(f"• {ui.file_emoji(j.label)} <code>{ui.esc(j.label[:50])}</code>\n    <i>{ui.esc(str(j.error)[:90])}</i>")
        if len(failed) > 10:
            lines.append(f"… y {len(failed) - 10} más")
        kept = any(j.retained for j in failed)
        if kept:
            lines.append("\n💾 Los que se pudieron conservar están en /pendientes para reintentar sin descargar.")
        try:
            await send(b.chat_id, "\n".join(lines), ui.kb_batch_failed(kept))
        except Exception as e:
            log.warning("No se pudo enviar el resumen de fallos: %s", clean_err(e))


async def _warn_queue_full(chat_id, uid, text: str) -> None:
    """Avisa de cola llena como mucho una vez cada 15 s (si llegan 30 archivos de golpe, no 30 avisos)."""
    now = time.time()
    if now - app.full_warned.get(uid, 0) < 15:
        return
    app.full_warned[uid] = now
    await send(chat_id, f"⚠️ {ui.esc(text)}", ui.kb_after())


# ---------------------------------------------------------------------------
# Cola guardada: lo que espera se recupera si el servidor se reinicia
# ---------------------------------------------------------------------------
_QUEUE_SAVE_EVERY = 5.0


def _queue_records() -> list:
    # Retrato de lo que espera y de lo que esta en curso, para recuperarlo tras un reinicio.
    out = []
    for j in app.jobs.active_jobs():
        if j.status not in ("queued", "running"):
            continue
        rec = {"id": j.id, "user": j.user_id, "chat": j.chat_id, "kind": j.kind, "url": j.url,
               "mode": j.mode, "orig": j.orig_name, "settings": dict(j.settings or {}),
               "retain_id": j.retain_id, "size": int(j.progress.total or 0), "at": j.created,
               "batch_id": j.batch_id, "batch_seq": j.batch_seq}
        msg = j.tg_message
        if msg is not None:
            rec["tg_chat"] = getattr(msg, "chat_id", None) or j.chat_id
            rec["tg_msg"] = getattr(msg, "id", None)
        out.append(rec)
    return out


def save_queue() -> None:
    try:
        app.store.set_queue(_queue_records())
    except Exception:
        log.exception("No se pudo guardar la cola")


async def queue_watcher() -> None:
    while True:
        await asyncio.sleep(_QUEUE_SAVE_EVERY)
        save_queue()


async def _submit(job: Job):
    batch, quiet = _join_batch(job)  # antes de cualquier await
    job.quiet = quiet
    if not quiet:  # el primero del lote tiene su propio mensaje; el resto los resume el panel
        job.status_msg = await send(job.chat_id, "⏳ <b>Preparando…</b>", ui.kb_cancel(job.id))
    try:
        pos = app.jobs.submit(job)
    except QueueFull as e:
        batch.jobs.remove(job)
        if job.status_msg is not None:
            await safe_edit(job.status_msg, f"⚠️ {ui.esc(e)}", ui.kb_after())
        else:
            await _warn_queue_full(job.chat_id, job.user_id, str(e))
        return None
    if not quiet:
        text, buttons = ui.render_job(job, pos)
        job.last_text = text
        await safe_edit(job.status_msg, text, buttons)
    save_queue()
    return job


# ---------------------------------------------------------------------------
# Archivos o enlaces repetidos: se avisa antes de gastar descarga y subida otra vez
# ---------------------------------------------------------------------------
_DUP_FLUSH_DELAY = 1.5     # segundos: agrupa varios repetidos seguidos en UN mensaje
_HELD_TTL = 1800           # un repetido sin decidir se olvida a los 30 min
_HELD_MAX = 300


def tg_dup_keys(msg, name: str, size: int) -> list:
    keys = []
    media = getattr(msg, "document", None) or getattr(msg, "photo", None)
    mid = getattr(media, "id", None)
    if mid:
        keys.append(f"tg:{mid}")  # el mismo documento reenviado conserva su id
    if size and name:
        keys.append(f"ns:{name.lower()}|{size}")
    return keys


def url_dup_key(url: str) -> str:
    return "url:" + url.split("#", 1)[0].rstrip("/")


def _find_dup(job: Job):
    if job.skip_dup or job.kind == "retry" or not job.dup_keys:
        return None
    keys = set(job.dup_keys)
    for j in app.jobs.user_jobs(job.user_id):  # ya está en la cola o en curso
        if j is not job and keys & set(j.dup_keys):
            return {"where": "queue", "name": j.label}
    rec = app.store.find_dup(job.user_id, keys)
    if rec:
        return {"where": "done", "name": rec.get("name", ""), "ts": rec.get("ts"), "url": rec.get("url", "")}
    return None


async def _dup_flush(g: dict) -> None:
    """Envía (o edita) el aviso del grupo a lo sumo una vez cada _DUP_FLUSH_DELAY s, aunque lleguen 30 repetidos."""
    try:
        while True:
            await asyncio.sleep(_DUP_FLUSH_DELAY)
            if not g["dirty"]:
                return
            g["dirty"] = False
            text, kb = ui.dup_text(g["entries"]), ui.kb_dup(g["id"], len(g["tokens"]))
            try:
                if g["msg"] is None:
                    g["msg"] = await send(g["chat"], text, kb)
                else:
                    await safe_edit(g["msg"], text, kb)
            except Exception as e:
                log.warning("No se pudo enviar el aviso de repetidos: %s", clean_err(e))
    finally:
        g["flusher"] = None


async def _hold_duplicate(job: Job, dup: dict) -> None:
    uid = job.user_id
    if len(app.held) >= _HELD_MAX:  # tope de memoria: se descarta el más antiguo
        app.held.pop(min(app.held, key=lambda t: app.held[t][1]), None)
    token = new_job_id()
    app.held[token] = (job, time.time())
    g = app.dup_groups.get(app.dup_open.get(uid, ""))
    if g is None or time.time() - g["at"] > 20:  # (todo síncrono: varios archivos a la vez comparten grupo)
        g = {"id": new_job_id(), "uid": uid, "chat": job.chat_id, "tokens": [], "entries": [], "msg": None,
             "at": time.time(), "dirty": False, "flusher": None}
        app.dup_groups[g["id"]] = g
        app.dup_open[uid] = g["id"]
    g["tokens"].append(token)
    g["entries"].append((job.label, dup))
    g["dirty"] = True
    if g["flusher"] is None:
        g["flusher"] = asyncio.ensure_future(_dup_flush(g))


async def _cb_dup(event, uid, parts: list) -> None:
    g = app.dup_groups.get(parts[1]) if len(parts) > 1 else None
    if g is None or (g["uid"] != uid and not is_admin(uid)):
        await event.answer("Esta lista ya caducó. Vuelve a enviar el archivo.", alert=True)
        return
    app.dup_groups.pop(g["id"], None)
    if app.dup_open.get(g["uid"]) == g["id"]:
        app.dup_open.pop(g["uid"], None)
    if g["flusher"] is not None:
        g["flusher"].cancel()
    jobs = [app.held.pop(t)[0] for t in g["tokens"] if t in app.held]
    if len(parts) > 2 and parts[2] == "up":
        n = 0
        for job in jobs:
            job.skip_dup = True
            if await _submit(job):
                n += 1
        await event.answer(f"⬆️ Subiendo {n}")
        text = f"⬆️ Subiendo otra vez <b>{n}</b>"
    else:
        await event.answer("👌 Ignorados")
        text = f"🙅 Ignorados <b>{len(jobs)}</b> repetidos"
    if g["msg"] is not None:
        await safe_edit(g["msg"], text, ui.kb_after())


def _prune_held() -> int:
    now = time.time()
    old = [t for t, (_, ts) in app.held.items() if now - ts > _HELD_TTL]
    for t in old:
        app.held.pop(t, None)
    for gid, g in list(app.dup_groups.items()):
        if not any(t in app.held for t in g["tokens"]):
            app.dup_groups.pop(gid, None)
            if app.dup_open.get(g["uid"]) == gid:
                app.dup_open.pop(g["uid"], None)
    return len(old)


async def enqueue_link(chat_id, uid, url: str, mode: str):
    job = Job(id=new_job_id(), user_id=uid, chat_id=chat_id, kind="link", url=url, mode=mode,
              settings=app.store.get_settings(uid))
    job.progress.name = url
    job.dup_keys = [url_dup_key(url)]
    dup = _find_dup(job)
    if dup:
        await _hold_duplicate(job, dup)
        return None
    return await _submit(job)


# ---------------------------------------------------------------------------
# Comandos  (firma: chat_id, uid, args)
# ---------------------------------------------------------------------------
async def cmd_start(chat_id, uid, args):
    await send(chat_id, ui.welcome(), ui.kb_main())


async def cmd_help(chat_id, uid, args):
    await send(chat_id, ui.help_text(is_admin(uid)), ui.kb_after())


async def _link_command(chat_id, uid, args, mode, usage):
    urls = fetch.extract_urls(args)[:config.MAX_LINKS_PER_MESSAGE]
    if not urls:
        await send(chat_id, usage)
        return
    for u in urls:
        await enqueue_link(chat_id, uid, u, mode)


async def cmd_dl(chat_id, uid, args):
    await _link_command(chat_id, uid, args, "auto",
                        "Uso: <code>/descargar https://…</code>\nAcepta enlaces directos (APK, ZIP, PDF…) y de plataformas.")


async def cmd_video(chat_id, uid, args):
    await _link_command(chat_id, uid, args, "video", "Uso: <code>/video https://…</code>")


async def cmd_audio(chat_id, uid, args):
    await _link_command(chat_id, uid, args, "audio", "Uso: <code>/audio https://…</code>")


async def do_info(chat_id, uid, url):
    wait = await send(chat_id, "🔎 <b>Analizando…</b>")
    try:
        info = await asyncio.to_thread(fetch.inspect_url, url, config.YTDLP_COOKIES,
                                       config.ALLOW_PRIVATE_URLS)
    except UserError as e:
        await safe_edit(wait, f"❌ {ui.esc(e)}", ui.kb_after())
        return
    except Exception as e:
        log.exception("Falló /info")
        await safe_edit(wait, f"❌ Error inesperado: {ui.esc(clean_err(e))}", ui.kb_after())
        return
    await safe_edit(wait, ui.info_text(info), ui.kb_info(cache_url([url])))


async def cmd_info(chat_id, uid, args):
    urls = fetch.extract_urls(args)
    if not urls:
        await send(chat_id, "Uso: <code>/info https://…</code>")
        return
    await do_info(chat_id, uid, urls[0])


def _queue_jobs(uid) -> list:
    jobs = app.jobs.active_jobs()
    return jobs if is_admin(uid) else [j for j in jobs if j.user_id == uid]


async def cmd_queue(chat_id, uid, args):
    jobs = _queue_jobs(uid)
    paused = app.jobs.is_paused(uid)
    await send(chat_id, ui.queue_text(jobs, is_admin(uid), 0, paused) + pause_reason_text(),
               ui.kb_queue(jobs, 0, paused) if jobs else ui.kb_after())


async def cmd_pause(chat_id, uid, args):
    app.jobs.pause(uid)
    await send(chat_id, "⏸ <b>Cola en pausa.</b>\nEl trabajo en curso termina y después no arranca ninguno "
                        "hasta que escribas /reanudar.", ui.kb_resume())


async def cmd_resume(chat_id, uid, args):
    app.jobs.resume(uid)
    await send(chat_id, "▶️ <b>Cola reanudada.</b>", ui.kb_after())


def cancel_queued(uid) -> int:
    """Cancela todo lo que ESPERA en la cola del usuario (no toca lo que está en curso)."""
    return sum(1 for j in app.jobs.user_jobs(uid) if j.status == "queued" and cancel_job(j.id, uid, False) == "ok")


async def cmd_cancel(chat_id, uid, args):
    arg = args.strip().lstrip("#")
    if not arg:
        await cmd_queue(chat_id, uid, "")
        return
    if arg.lower() in ("cola", "queue"):
        await send(chat_id, f"🧹 Cancelados los que esperaban en la cola: <b>{cancel_queued(uid)}</b>")
        return
    if arg.lower() == "all":
        n = sum(1 for j in app.jobs.user_jobs(uid) if cancel_job(j.id, uid, False) == "ok")
        await send(chat_id, f"🚫 Trabajos cancelados: <b>{n}</b> (en cola y en curso)")
        return
    await send(chat_id, CANCEL_REPLY[cancel_job(arg, uid, is_admin(uid))])


async def cmd_history(chat_id, uid, args):
    if (args or "").strip().lower() in ("todo", "todos", "all", "plano"):
        await send(chat_id, ui.history_text(app.store.user_history(uid)), ui.kb_after())
        return
    series, solo = _export_groups(uid)
    await send(chat_id, ui.history_grouped_text(series, solo),
               ui.kb_export(_export_token(uid, series, solo), series, solo))


async def cmd_settings(chat_id, uid, args):
    s = app.store.get_settings(uid)
    await send(chat_id, ui.settings_text(s), ui.kb_settings(s))


async def cmd_status(chat_id, uid, args):
    info = await asyncio.to_thread(collect_status)
    await send(chat_id, ui.status_text(info), ui.kb_after())


async def cmd_ping(chat_id, uid, args):
    t0 = time.monotonic()
    msg = await send(chat_id, "🏓 Pong…")
    ms = (time.monotonic() - t0) * 1000
    await safe_edit(msg, f"🏓 <b>Pong</b> · {ms:.0f} ms")


# --- administración ------------------------------------------------------------
async def cmd_allow(chat_id, uid, args):
    try:
        target = int(args.strip())
    except ValueError:
        await send(chat_id, "Uso: <code>/allow 123456789</code> (ID numérico del usuario)")
        return
    if is_allowed(target):
        await send(chat_id, "Ese usuario ya tenía acceso.")
    else:
        app.store.add_user(target)
        await send(chat_id, f"✅ Acceso concedido a <code>{target}</code>.")


async def cmd_deny(chat_id, uid, args):
    try:
        target = int(args.strip())
    except ValueError:
        await send(chat_id, "Uso: <code>/deny 123456789</code>")
        return
    if target in config.ALLOWED_USER_IDS or target in config.ADMIN_IDS:
        await send(chat_id, "Ese usuario viene del archivo .env; quítalo de allí.")
    elif app.store.remove_user(target):
        await send(chat_id, f"🚫 Acceso retirado a <code>{target}</code>.")
    else:
        await send(chat_id, "Ese usuario no estaba en la lista.")


async def cmd_users(chat_id, uid, args):
    lines = ["👥 <b>Usuarios</b>", "", "<b>Administradores:</b> " + (", ".join(f"<code>{i}</code>" for i in config.ADMIN_IDS) or "—"),
             "<b>Del .env:</b> " + (", ".join(f"<code>{i}</code>" for i in config.ALLOWED_USER_IDS) or "—"),
             "<b>Añadidos con /allow:</b> " + (", ".join(f"<code>{i}</code>" for i in app.store.extra_users()) or "—")]
    await send(chat_id, "\n".join(lines))


async def cmd_stats(chat_id, uid, args):
    n, size = app.store.week_stats(uid)
    text = ui.personal_stats_text(app.store.user_stats(uid), n, size)
    if is_admin(uid):  # el administrador ve además las estadísticas globales
        text = ui.stats_text(app.store.stats(), len(app.store.extra_users())) + "\n\n" + text
    await send(chat_id, text, ui.kb_after())


_extractor_count: list = []


def site_count() -> int:
    """Cuántos sitios conoce yt-dlp (se calcula una vez)."""
    if not _extractor_count:
        try:
            import yt_dlp.extractor as ex

            names = {c.IE_NAME.split(":")[0] for c in ex.gen_extractor_classes() if getattr(c, "IE_NAME", "") != "generic"}
            _extractor_count.append(len(names))
        except Exception:
            _extractor_count.append(0)
    return _extractor_count[0]


async def cmd_sitios(chat_id, uid, args):
    n = await asyncio.to_thread(site_count)
    await send(chat_id, ui.sites_text(n), ui.kb_after())


app.last_suggestion = {}


async def _to_admins(uid, header: str, text: str) -> int:
    body = f"{header} · <code>{uid}</code>\n{ui.esc(text[:1000])}"
    sent = 0
    for admin in config.ADMIN_IDS:
        try:
            await send(admin, body)
            sent += 1
        except Exception as e:
            log.warning("No se pudo avisar al administrador %s: %s", admin, clean_err(e))
    return sent


async def _suggestion(chat_id, uid, args: str, header: str, usage: str, thanks: str) -> None:
    if not args.strip():
        await send(chat_id, usage)
        return
    if time.time() - app.last_suggestion.get(uid, 0) < 30:
        await send(chat_id, "⏳ Espera unos segundos antes de enviar otra.")
        return
    app.last_suggestion[uid] = time.time()
    n = await _to_admins(uid, header, args.strip())
    await send(chat_id, thanks if n else "⚠️ No pude avisar al administrador ahora. Inténtalo más tarde.")


async def cmd_sugerencia(chat_id, uid, args):
    await _suggestion(chat_id, uid, args, "💡 <b>Idea</b>",
                      "💡 Escribe tu idea después del comando:\n<code>/sugerencia me gustaría que…</code>",
                      "✅ ¡Gracias! Se la envié al administrador.")


async def cmd_solicitar_sitio(chat_id, uid, args):
    await _suggestion(chat_id, uid, args, "🌐 <b>Sitio solicitado</b>",
                      "🌐 Dime qué sitio falta:\n<code>/solicitar_sitio nombre o enlace</code>",
                      "✅ Anotado. Se lo envié al administrador.")


async def cmd_cleanup(chat_id, uid, args):
    """Borra temporales. Respeta los archivos conservados para reintentar, salvo con /cleanup all."""
    everything = args.strip().lower() == "all"
    protected = {j.id for j in app.jobs.active_jobs()}
    if not everything:
        protected |= {Path(r.get("dir", "")).name for r in app.store.retained()}
    freed = 0
    if config.TMP_DIR.exists():
        for child in config.TMP_DIR.iterdir():
            if child.name in protected:
                continue
            for root, _, files in os.walk(child):
                for f in files:
                    try:
                        freed += os.path.getsize(os.path.join(root, f))
                    except OSError:
                        pass
            shutil.rmtree(child, ignore_errors=True)
    if everything:
        for r in app.store.retained():
            if r.get("id") not in _active_retain_ids():
                app.store.remove_retained(r["id"])
    kept = len(app.store.retained())
    note = f"\n💾 Conservados para reintentar: {kept} (usa <code>/cleanup all</code> para borrarlos también)" \
        if kept and not everything else ""
    await send(chat_id, f"🧹 Temporales eliminados: <b>{ui.fmt_size(freed)}</b>{note}")


def _visible_retained(uid) -> list:
    active = _active_retain_ids()
    recs = [r for r in app.store.retained() if r.get("id") not in active]
    return recs if is_admin(uid) else [r for r in recs if r.get("user") == uid]


async def cmd_pending(chat_id, uid, args):
    recs = _visible_retained(uid)
    await send(chat_id, ui.pending_text(recs), ui.kb_pending(recs) if recs else ui.kb_after())


async def start_retry(chat_id, uid, rid: str) -> str:
    """Encola la subida de un archivo conservado. Devuelve un mensaje de error o '' si salió bien."""
    rec = app.store.get_retained(rid)
    if rec is None:
        return "No encontré ese archivo (ya se subió, se descartó o caducó)."
    if rec.get("user") != uid and not is_admin(uid):
        return "⛔ Ese archivo no es tuyo."
    if rid in _active_retain_ids():
        return "Ese archivo ya está en la cola."
    if not os.path.exists(rec.get("path", "")):
        drop_retained(rid)
        return "El archivo ya no existe en el servidor. Envíalo de nuevo."
    job = Job(id=new_job_id(), user_id=uid, chat_id=chat_id, kind="retry", orig_name=rec["orig"],
              retain_id=rid, settings=app.store.get_settings(uid))
    job.progress.name = rec["orig"]
    job.progress.total = int(rec.get("size") or 0)
    await _submit(job)
    return ""


async def cmd_retry(chat_id, uid, args):
    arg = args.strip().lstrip("#")
    recs = _visible_retained(uid)
    if arg.lower() == "all":
        targets = [r["id"] for r in recs]
    elif arg:
        targets = [arg]
    elif len(recs) == 1:
        targets = [recs[0]["id"]]
    else:
        await cmd_pending(chat_id, uid, "")
        return
    if not targets:
        await send(chat_id, ui.pending_text([]), ui.kb_after())
        return
    for rid in targets:
        err = await start_retry(chat_id, uid, rid)
        if err:
            await send(chat_id, err)


async def cmd_discard(chat_id, uid, args):
    arg = args.strip().lstrip("#")
    recs = _visible_retained(uid)
    if arg.lower() == "all":
        targets = recs
    elif arg:
        targets = [r for r in recs if r.get("id") == arg]
    else:
        await cmd_pending(chat_id, uid, "")
        return
    freed = 0
    for r in targets:
        freed += int(r.get("size") or 0)
        drop_retained(r["id"])
    if not targets:
        await send(chat_id, "No encontré ese archivo pendiente.")
        return
    await send(chat_id, f"🗑 Archivos descartados: <b>{len(targets)}</b> ({ui.fmt_size(freed)} liberados)")


async def cmd_speedtest(chat_id, uid, args):
    """Mide la red del servidor contra un servidor neutral (Cloudflare) para saber si el techo es del hosting."""
    await send(chat_id, "⏱ Midiendo la red del servidor (puede tardar hasta un minuto)…")

    def run() -> dict:
        import requests

        out: dict = {}
        c0 = cpu_guard.cpu_seconds()
        t0, n = time.monotonic(), 0
        with requests.get("https://speed.cloudflare.com/__down?bytes=25000000", stream=True, timeout=(10, 30)) as r:
            r.raise_for_status()
            for chunk in r.iter_content(256 * 1024):
                n += len(chunk)
        out["down"] = n / max(time.monotonic() - t0, 0.001) / MB
        data = bytes(10 * MB)
        t0 = time.monotonic()
        r = requests.post("https://speed.cloudflare.com/__up", data=data, timeout=(10, 60))
        r.raise_for_status()
        out["up"] = len(data) / max(time.monotonic() - t0, 0.001) / MB
        out["cpu"] = cpu_guard.cpu_seconds() - c0
        return out

    try:
        res = await asyncio.to_thread(run)
    except Exception as e:
        log.exception("speedtest falló")
        await send(chat_id, f"❌ No se pudo medir: {ui.esc(clean_err(e))}")
        return
    await send(
        chat_id,
        "📶 <b>Red del servidor → Cloudflare</b>\n"
        f"⬇️ Bajada: <b>{res['down']:.2f} MiB/s</b> ({res['down'] * 8.39:.0f} Mbit/s)\n"
        f"⬆️ Subida: <b>{res['up']:.2f} MiB/s</b> ({res['up'] * 8.39:.0f} Mbit/s)\n"
        f"🧠 CPU usada en la prueba: {res['cpu']:.1f} s",
    )


async def cmd_cpu(chat_id, uid, args):
    """Muestra el uso de CPU, el frenado del limitador y la velocidad de las últimas fases."""
    g = cpu_guard.get()
    objetivo = f"{g.target * 100:.0f}%" if g.enabled else "apagado"
    avg = g.avg_pct()
    avg_txt = f"{avg:.1f}%" if avg is not None else "n/d (acaba de arrancar)"
    lines = [
        "🧠 <b>CPU</b>",
        f"Media últimos {g.window:.0f} s: <b>{avg_txt}</b> · limitador: {objetivo}",
        f"El limitador ha frenado {g.slept:.0f} s desde el arranque",
        "",
        "<b>Últimas fases</b> (más reciente primero)",
    ]
    if not PHASE_STATS:
        lines.append("Aún no hay fases registradas. Procesa un archivo y vuelve a escribir /cpu.")
    for s in list(PHASE_STATS)[::-1][:8]:
        speed = f" · {s['bytes'] / MB / s['wall']:.1f} MiB/s" if s["bytes"] else ""
        lines.append(f"• {s['phase']}: {s['wall']:.0f} s{speed} · CPU {s['cpu'] / s['wall'] * 100:.0f}% · frenado {s['slept']:.0f} s")
    await send(chat_id, "\n".join(lines))


async def auto_retry_once() -> int:
    # Una pasada: reintenta las subidas fallidas o aplazadas a las que ya les toca. Devuelve cuantas encendio.
    n = 0
    if config.AUTO_RETRY_MIN > 0:
        try:
            now = time.time()
            for rec in app.store.retained():
                rid = rec.get("id")
                uid = int(rec.get("user") or 0)
                if not rid or rid in _active_retain_ids() or app.jobs.is_paused(uid) or app.jobs.is_global_paused():
                    continue
                if int(rec.get("tries") or 0) >= config.AUTO_RETRY_MAX:
                    continue
                if float(rec.get("next_try") or 0) > now or not os.path.exists(rec.get("path", "")):
                    continue
                app.store.update_retained(rid, tries=int(rec.get("tries") or 0) + 1,
                                          next_try=now + max(60.0, config.AUTO_RETRY_MIN * 60))
                err = await start_retry(int(rec.get("chat") or 0), uid, rid)
                if err:
                    log.info("Reintento automático de %s: %s", rid, err)
                else:
                    n += 1
                    log.info("Reintento automático de la subida %s (intento %d de %d)",
                             rid, int(rec.get("tries") or 0) + 1, config.AUTO_RETRY_MAX)
        except Exception:
            log.exception("Error en el reintento automático")
    return n


async def auto_retry_loop() -> None:
    # Reintenta solo las subidas que fallaron o que aplazaste, sin que tengas que acordarte de /reintentar.
    if config.AUTO_RETRY_MIN <= 0:
        return
    while True:
        await asyncio.sleep(max(60.0, config.AUTO_RETRY_MIN * 60))
        await auto_retry_once()


def _stickers_live() -> list:
    # URLs del bucket publico que el bot conoce y no constan como borradas.
    base = config.STICKERS_BASE + "/"
    out, seen = [], set()
    for h in app.store.history_all():
        u = str(h.get("url") or "")
        if u.startswith(base) and not h.get("deleted") and u not in seen:
            seen.add(u)
            out.append((u, str(h.get("name") or "")))
    for r in app.store.purge():
        u = str(r.get("url") or "")
        if u.startswith(base) and u not in seen:
            seen.add(u)
            out.append((u, "(pendiente de borrado)"))
    return out


def _destino_view():
    dest = getattr(app.todus, "dest", "s3")
    ttl = config.STICKERS_DELETE_HOURS
    live = _stickers_live()
    pref = config.STICKERS_PREFIX
    warn = ""
    if pref.split("/")[0] != "stickers":
        warn = ("\n⚠️ <b>Prefijo peligroso:</b> <code>" + ui.esc(pref) + "</code> se borra solo en segundos. "
                "Usa <code>stickers/public</code>.")
    txt = "\n".join([
        "🎯 <b>Destino de subida</b>", "",
        "Ahora: <b>" + ("🎭 Stickers (bucket público)" if dest == "stickers" else "📦 S3 (oficial, con sesión)") + "</b>",
        "Prefijo: <code>" + ui.esc(pref) + "</code>" + warn,
        "Borrado automático: <b>" + ("nunca" if ttl <= 0 else "%g h" % ttl) + "</b>",
        "Objetos del bucket en el historial: <b>%d</b>" % len(live), "",
        "<i>El bucket público no pide cuenta, pero cualquiera con el enlace puede leer o borrar el archivo. "
        "No es una API oficial: puede dejar de funcionar sin aviso.</i>",
    ])
    def mk(c):
        return "✅ " if c else ""
    rows = [[ui._b(mk(dest == "s3") + "📦 S3", "dst:s3"),
             ui._b(mk(dest == "stickers") + "🎭 Stickers", "dst:stickers")]]
    ttls = [(0, "∞"), (1, "1 h"), (6, "6 h"), (24, "24 h"), (72, "72 h")]
    btn = [ui._b(mk(abs(ttl - h) < 1e-9) + lab, "dst:ttl:%g" % h) for h, lab in ttls]
    rows += [btn[:3], btn[3:]]
    if live:
        rows.append([ui._b("🗑 Borrar todo (%d)" % len(live), "dst:all")])
    rows.append([ui._b("🏠 Menú", "menu:start")])
    return txt, rows


async def _stickers_delete_all(chat_id) -> None:
    live = _stickers_live()
    if not live:
        await send(chat_id, "No hay objetos del bucket público que borrar.")
        return
    wait = await send(chat_id, "🗑 Borrando <b>%d</b> objetos del bucket público…" % len(live))
    st = getattr(app.todus, "st", None)
    ok = fail = 0
    hist = app.store.history_all()
    for u, _name in live:
        done = await asyncio.to_thread(st.delete, u) if st is not None else False
        if done:
            ok += 1
            app.store.remove_purge(u)
            for h in hist:
                if str(h.get("url") or "") == u:
                    app.store.update_history(h.get("id"), deleted=True)
        else:
            fail += 1
    txt = "🗑 <b>Listo.</b> Borrados: <b>%d</b>" % ok
    if fail:
        txt += " · ❌ No se pudieron borrar: <b>%d</b>" % fail
    await safe_edit(wait, txt, ui.kb_after())


async def stickers_purge_once() -> int:
    n, now = 0, time.time()
    st = getattr(app.todus, "st", None)
    if st is None:
        return 0
    for r in app.store.purge():
        if float(r.get("at") or 0) > now:
            continue
        u = str(r.get("url") or "")
        if await asyncio.to_thread(st.delete, u):
            app.store.remove_purge(u)
            for h in app.store.history_all():
                if str(h.get("url") or "") == u:
                    app.store.update_history(h.get("id"), deleted=True)
            n += 1
        else:
            app.store.update_purge(u, at=now + 600)   # si falla, se reintenta en 10 min
    return n


async def stickers_purge_loop() -> None:
    while True:
        await asyncio.sleep(max(30, config.STICKERS_PURGE_EVERY))
        try:
            n = await stickers_purge_once()
            if n:
                log.info("Borrados %d objetos del bucket publico", n)
        except Exception:
            log.exception("Error en el vigilante de borrado del bucket publico")


async def cmd_destino(chat_id, uid, args):
    # Destino de subida (S3 o bucket publico) y borrado automatico, con botones.
    arg = (args or "").strip().lower()
    if arg in ("s3", "stickers"):
        app.todus.set_dest(arg)
        app.store.set_meta("upload_dest", arg)
    elif arg in ("borrar", "delete", "all", "todo"):
        await _stickers_delete_all(chat_id)
        return
    txt, rows = _destino_view()
    await send(chat_id, txt, rows)


async def cmd_backup(chat_id, uid, args):
    # Copia de seguridad por Telegram: datos del bot y sesion, para no perderlos si el hosting borra el disco.
    paths = [config.STORE_PATH, Path(str(config.SESSION_PATH) + ".session")]
    sent = 0
    for p in paths:
        try:
            if not p.exists():
                continue
            data = io.BytesIO(p.read_bytes())
            data.name = p.name
            await app.client.send_file(
                chat_id, data, force_document=True, parse_mode="html",
                caption=f"🗄 <b>Copia de seguridad</b> · {ui.esc(p.name)} · {ui.fmt_size(p.stat().st_size)}\n"
                        f"<i>Guárdala en privado: la sesión permite usar tu bot.</i>")
            sent += 1
        except Exception as e:
            log.warning("No se pudo enviar %s: %s", p, clean_err(e))
    await send(chat_id, f"🗄 Copia enviada: <b>{sent}</b> archivo(s).\n"
                        f"Para restaurar en otro hosting: coloca esos archivos en "
                        f"<code>{ui.esc(str(config.DATA_DIR))}</code> antes de arrancar.")


def _export_groups(uid: int):
    """(series, sueltos). series = [(nombre, [entradas por orden de capitulo])]; sueltos = [entradas].
    Sirve tambien con el historial antiguo: si la entrada no trae serie/episodio, se deduce del nombre."""
    recs = [h for h in app.store.user_history(uid, limit=200) if h.get("url")]
    recs.reverse()                                   # del mas antiguo al mas reciente
    series, solo = {}, []
    for h in recs:
        # se recalcula siempre: asi el historial antiguo se agrupa con el detector actual
        serie, ep = fetch.series_of(str(h.get("name") or ""))
        h = dict(h)
        h["series"], h["ep"] = serie, ep
        if ep is None:
            solo.append(h)
        else:
            series.setdefault(serie, {})[int(ep)] = h   # la subida mas reciente de cada capitulo
    out = [(k, [v[e] for e in sorted(v)]) for k, v in series.items()]
    out.sort(key=lambda t: t[0].lower())
    return out, solo


def _export_token(uid: int, series: list, solo: list) -> str:
    token = uuid.uuid4().hex[:8]
    app.export_cache[token] = (uid, series, solo)
    while len(app.export_cache) > 50:
        app.export_cache.popitem(last=False)
    return token


async def _export_entries(chat_id, uid, entries, label: str, script: bool = True) -> None:
    urls = [str(h.get("url")) for h in entries if h.get("url")]
    if not urls:
        await send(chat_id, "No hay enlaces que exportar ahí.")
        return
    stamp = time.strftime("%Y%m%d_%H%M")
    safe = re.sub(r"[^\w\-. ()]", "_", label)[:60].strip() or "enlaces"
    await _send_text_file(chat_id, f"{safe}_{stamp}.txt", "\n".join(urls) + "\n",
                          f"📄 <b>{ui.esc(label)}</b> · {len(urls)} enlace(s)\n"
                          f"Impórtalo en 1DM (importar desde archivo de texto).",
                          "el .txt de enlaces")
    if not script:
        return
    pairs = [(_disk_name(h.get("url")), str(h.get("name") or ""))
             for h in entries if h.get("url")]
    if pairs:
        name = f"renombrar_{safe}_{stamp}.sh"
        await _send_text_file(chat_id, name, rename_script(pairs, name),
                              f"🪄 <b>Renombrado</b> · {len(pairs)}\nEjecútalo donde 1DM bajó los archivos: "
                              f"<code>sh {name}</code>", "el script de renombrado")


async def cmd_enlaces(chat_id, uid, args):
    """Exportar enlaces: por serie, todos, o los archivos sueltos (con su nombre para identificarlos)."""
    series, solo = _export_groups(uid)
    if not series and not solo:
        await send(chat_id, "🕘 Aún no tienes subidas con enlace. Sube algo y vuelve a escribir /enlaces.")
        return
    arg = (args or "").strip()
    low = arg.lower()
    if low in ("todo", "todos", "all"):
        await _export_entries(chat_id, uid, [h for _, es in series for h in es] + solo, "Todos los enlaces")
        return
    if low in ("sueltos", "suelto", "solos", "solo"):
        if not solo:
            await send(chat_id, "No tienes archivos sueltos: todos parecen capítulos de una serie.")
            return
        await send(chat_id, ui.solo_text(solo), ui.kb_after())
        await _export_entries(chat_id, uid, solo, "Archivos sueltos")
        return
    if arg:
        wanted = arg.lower()
        hit = next((t for t in series if t[0].lower() == wanted), None)
        if hit is None:
            hits = [t for t in series if wanted in t[0].lower()]
            if len(hits) == 1:
                hit = hits[0]
            elif hits:
                await send(chat_id, "Hay varias series que coinciden:\n" +
                           "\n".join(f"• <code>{ui.esc(t[0])}</code>" for t in hits[:10]))
                return
        if hit is None:
            await send(chat_id, f"No encontré la serie <code>{ui.esc(arg[:60])}</code>. "
                                f"Escribe /enlaces para ver la lista.")
            return
        await _export_entries(chat_id, uid, hit[1], hit[0])
        return
    await send(chat_id, ui.export_text(series, solo), ui.kb_export(_export_token(uid, series, solo), series, solo))


# ---------------------------------------------------------------------------
# Pausa global de la cola: recursos del servidor o ruta de toDus mala
# ---------------------------------------------------------------------------
_pause_reasons: set = set()


def _set_pause(reason: str, on: bool) -> bool:
    # Enciende/apaga un motivo de pausa global. Devuelve True si el estado global cambio.
    had = bool(_pause_reasons)
    if on:
        _pause_reasons.add(reason)
    else:
        _pause_reasons.discard(reason)
    if _pause_reasons:
        app.jobs.pause_all()
    else:
        app.jobs.resume_all()
    return had != bool(_pause_reasons)


def pause_reason_text() -> str:
    # Linea que explica por que la cola esta parada (vacia si no lo esta).
    if not _pause_reasons:
        return ""
    motivos = []
    if "cpu" in _pause_reasons:
        motivos.append("CPU media alta")
    if "disk" in _pause_reasons:
        motivos.append("disco libre bajo")
    if "todus" in _pause_reasons:
        motivos.append("toDus va muy lento")
    return "\n⏸ <b>Cola en pausa automática</b>: " + " y ".join(motivos) + ". Se reanuda sola al mejorar."


async def _pause_notify(text: str) -> None:
    for admin in config.ADMIN_IDS:
        try:
            await send(admin, text)
        except Exception as e:
            log.warning("No se pudo avisar al admin %s: %s", admin, clean_err(e))


async def resource_watch() -> None:
    # Pausa la cola si la CPU media o el disco libre se acercan al limite; reanuda al recuperarse.
    if config.CPU_PAUSE_PERCENT <= 0 and config.DISK_PAUSE_MB <= 0:
        return
    while True:
        await asyncio.sleep(15)
        try:
            avg = cpu_guard.get().avg_pct()
            cpu_on = "cpu" in _pause_reasons
            if config.CPU_PAUSE_PERCENT > 0 and avg is not None:
                lim = config.CPU_PAUSE_PERCENT
                cpu_on = avg >= (lim * 0.8 if cpu_on else lim)   # histéresis: no oscilar
            disk_on = "disk" in _pause_reasons
            if config.DISK_PAUSE_MB > 0:
                free = shutil.disk_usage(config.DATA_DIR if config.DATA_DIR.exists() else ".").free
                lim = config.DISK_PAUSE_MB * MB
                disk_on = free < (lim * 1.2 if disk_on else lim)
            c1 = _set_pause("cpu", cpu_on)
            c2 = _set_pause("disk", disk_on)
            if c1 or c2:
                if _pause_reasons:
                    await _pause_notify("⏸ <b>Cola en pausa automática</b>:" + pause_reason_text().split(":", 1)[-1])
                else:
                    await _pause_notify("▶️ <b>Cola reanudada</b>: los recursos volvieron a la normalidad.")
        except Exception:
            log.exception("Error en el vigilante de recursos")


async def todus_probe_once():
    # Sube 1 MiB de prueba y devuelve KB/s. None si hay un trabajo en curso (no se mide encima).
    if app.jobs.current is not None:
        return None

    def run() -> float:
        d = config.TMP_DIR / f"probe_{new_job_id()}"
        d.mkdir(parents=True, exist_ok=True)
        p = d / f"sticker_probe_{new_job_id()}.webp"
        p.write_bytes(os.urandom(MB))
        t0 = time.monotonic()
        try:
            app.todus.upload(str(p), p.name, None, None)
            return 1024.0 / max(time.monotonic() - t0, 0.001)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    return await asyncio.to_thread(run)


async def todus_probe() -> None:
    # Sonda periodica de la ruta a toDus. OJO: cada sonda deja un archivo de prueba en toDus.
    if config.TODUS_PROBE_MIN <= 0:
        return
    while True:
        await asyncio.sleep(max(60, config.TODUS_PROBE_MIN * 60))
        try:
            kbps = await todus_probe_once()
            if kbps is None:
                continue
            slow = kbps < config.TODUS_PROBE_MIN_KBPS
            if _set_pause("todus", slow):
                if slow:
                    await _pause_notify(f"🐢 <b>toDus va a {kbps:.0f} KB/s</b>: la cola espera a que mejore "
                                        f"(sonda cada {config.TODUS_PROBE_MIN} min).")
                else:
                    await _pause_notify(f"▶️ <b>toDus mejoró</b> ({kbps:.0f} KB/s): cola reanudada.")
        except Exception as e:
            log.warning("Sonda de toDus falló: %s", clean_err(e))


def _log_tail(n: int = 12) -> str:
    try:
        p = config.DATA_DIR / "bot.log"
        return "\n".join(p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:])[:1500]
    except OSError:
        return ""


async def restart_notice() -> None:
    # Si el apagado anterior no fue limpio (el hosting mato el proceso), avisa al admin con el final del log.
    if not config.RESTART_NOTICE or app.store.meta("clean_shutdown", True) is not False:
        return
    tail = _log_tail()
    body = ("⚠️ <b>El bot se reinició solo</b>: el apagado anterior no fue limpio "
            "(probable corte del hosting).\n"
            + (f"<pre>{ui.esc(tail)}</pre>" if tail else "Sin log disponible."))
    for admin in config.ADMIN_IDS:
        try:
            await send(admin, body)
        except Exception as e:
            log.warning("No se pudo avisar del reinicio a %s: %s", admin, clean_err(e))


COMMANDS = {
    "start": cmd_start, "help": cmd_help, "dl": cmd_dl, "video": cmd_video, "audio": cmd_audio,
    "info": cmd_info, "queue": cmd_queue, "cancel": cmd_cancel, "history": cmd_history,
    "settings": cmd_settings, "status": cmd_status, "ping": cmd_ping,
    "allow": cmd_allow, "deny": cmd_deny, "users": cmd_users, "stats": cmd_stats,
    "cleanup": cmd_cleanup, "speedtest": cmd_speedtest, "cpu": cmd_cpu,
    "pending": cmd_pending, "retry": cmd_retry, "discard": cmd_discard,
    "pause": cmd_pause, "resume": cmd_resume,
    "tgspeed": cmd_tgspeed, "todustest": cmd_todustest, "limpiar_todus": cmd_limpiar_todus, "destino": cmd_destino, "backup": cmd_backup, "links": cmd_enlaces,
    "sitios": cmd_sitios, "solicitar_sitio": cmd_solicitar_sitio, "sugerencia": cmd_sugerencia,
}
ADMIN_COMMANDS = {"allow", "deny", "users", "cleanup", "speedtest", "cpu", "tgspeed", "todustest", "backup", "limpiar_todus", "destino"}
async def cmd_hint(chat_id, uid, args):
    await send(chat_id, ui.hint_text())


MENU = {"start": cmd_start, "hint": cmd_hint, "help": cmd_help, "queue": cmd_queue, "history": cmd_history,
        "settings": cmd_settings, "status": cmd_status, "pending": cmd_pending}


# ---------------------------------------------------------------------------
# Mensajes entrantes
# ---------------------------------------------------------------------------
def unknown_command_text(raw: str, uid) -> str:
    names = [n for n, _ in PUBLIC_COMMANDS] + list(ALIASES) + (sorted(ADMIN_COMMANDS) if is_admin(uid) else [])
    close = list(dict.fromkeys(difflib.get_close_matches(raw, names, n=3, cutoff=0.6)))
    text = f"🤔 No conozco <code>/{ui.esc(raw[:30])}</code>."
    if close:
        text += "\n¿Quisiste decir " + " o ".join(f"/{c}" for c in close) + "?"
    return text + "\nEscribe /ayuda para ver todos los comandos."


async def handle_command(event, text: str):
    uid, chat = event.sender_id, event.chat_id
    parts = re.split(r"\s+", text, maxsplit=1)
    raw = parts[0][1:].split("@", 1)[0].lower()
    cmd = ALIASES.get(raw, raw)
    args = parts[1].strip() if len(parts) > 1 else ""
    fn = COMMANDS.get(cmd)
    if fn is None:
        await send(chat, unknown_command_text(raw, uid))
        return
    if cmd in ADMIN_COMMANDS and not is_admin(uid):
        await send(chat, "⛔ Ese comando es solo para administradores.")
        return
    await fn(chat, uid, args)


async def handle_media(event, kind: str):
    chat, uid, msg = event.chat_id, event.sender_id, event.message
    if kind == "sticker":
        await send(chat, "Los stickers nativos de Telegram no se soportan. Envíame un archivo, video o audio normal.")
        return
    size = getattr(getattr(msg, "file", None), "size", 0) or 0
    name = tg_filename(msg, kind)
    limit = config.MAX_FILE_MB * MB
    if limit and size > limit:
        await send(chat, f"❌ El archivo pesa {ui.fmt_size(size)} y el límite configurado es {ui.fmt_size(limit)}.")
        return
    job = Job(id=new_job_id(), user_id=uid, chat_id=chat, kind="tg", tg_message=msg, orig_name=name,
              settings=app.store.get_settings(uid))
    job.progress.name = name
    job.progress.total = size
    app.last_tg_msg[uid] = msg
    job.dup_keys = tg_dup_keys(msg, name, size)
    dup = _find_dup(job)
    if dup:
        await _hold_duplicate(job, dup)
        return
    await _submit(job)


async def prompt_links(event, urls: list):
    urls = urls[:config.MAX_LINKS_PER_MESSAGE]
    token = cache_url(urls)
    if len(urls) == 1:
        await send(event.chat_id, ui.link_prompt(urls[0]), ui.kb_link(token))
    else:
        body = "\n".join(f"• <code>{ui.esc(u[:80])}</code>" for u in urls[:6])
        if len(urls) > 6:
            body += f"\n… y {len(urls) - 6} más"
        await send(event.chat_id, f"🔗 <b>Detecté {len(urls)} enlaces</b>\n{body}", ui.kb_link_all(token, len(urls)))


async def on_message(event):
    try:
        if not event.is_private:
            return
        uid = event.sender_id
        if uid is None:
            return
        if not is_allowed(uid):
            log.info("Acceso denegado a %s", uid)
            await send(event.chat_id, f"⛔ <b>Acceso restringido</b>\nTu ID es <code>{uid}</code>. "
                                      f"Envíaselo al administrador para que te dé acceso.")
            return
        kind = media_kind(event.message)
        if kind:
            await handle_media(event, kind)
            return
        text = (event.raw_text or "").strip()
        if text.startswith("/"):
            await handle_command(event, text)
            return
        urls = fetch.extract_urls(text)
        if urls:
            await prompt_links(event, urls)
        else:
            await send(event.chat_id, ui.hint_text())
    except Exception:
        log.exception("Error procesando un mensaje")
        try:
            await send(event.chat_id, "⚠️ Ocurrió un error interno. Inténtalo de nuevo.")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Botones
# ---------------------------------------------------------------------------
async def _cb_url(event, uid, parts):
    chat = event.chat_id
    if len(parts) < 3:
        await event.answer()
        return
    action, token = parts[1], parts[2]
    urls = app.url_cache.get(token)
    if not urls:
        await event.answer("⌛ Ese enlace caducó. Envíalo de nuevo.", alert=True)
        return
    if action == "info":
        await event.answer()
        await do_info(chat, uid, urls[0])
    elif action == "all":
        await event.answer("Añadidos a la cola")
        for u in urls[:config.MAX_LINKS_PER_MESSAGE]:
            await enqueue_link(chat, uid, u, "auto")
    elif action in ("dl", "video", "audio"):
        await event.answer("Añadido a la cola")
        await enqueue_link(chat, uid, urls[0], {"dl": "auto"}.get(action, action))
    else:
        await event.answer()


async def _cb_settings(event, uid, parts):
    s = app.store.get_settings(uid)
    if parts[1] == "disguise":
        app.store.set_setting(uid, "disguise", not s["disguise"])
    elif parts[1] == "q" and len(parts) > 2 and parts[2] in config.QUALITIES:
        app.store.set_setting(uid, "quality", parts[2])
    elif parts[1] == "bar" and len(parts) > 2 and parts[2] in config.BAR_STYLES:
        app.store.set_setting(uid, "bar_style", parts[2])
    elif parts[1] == "notify":
        app.store.set_setting(uid, "notify_done", not s.get("notify_done", True))
    s = app.store.get_settings(uid)
    await event.answer("Guardado ✅")
    try:
        await event.edit(ui.settings_text(s), buttons=ui.kb_settings(s), parse_mode="html")
    except MessageNotModifiedError:
        pass


async def _refresh_queue_view(event, uid, page: int) -> None:
    jobs = _queue_jobs(uid)
    page = max(0, min(page, ui.queue_pages(jobs) - 1))
    try:
        if jobs:
            paused = app.jobs.is_paused(uid)
            await event.edit(ui.queue_text(jobs, is_admin(uid), page, paused) + pause_reason_text(), buttons=ui.kb_queue(jobs, page, paused),
                             parse_mode="html")
        else:
            await event.edit(ui.queue_text([], False), buttons=ui.kb_after(), parse_mode="html")
    except Exception as e:  # p. ej. «mensaje no modificado»
        log.debug("No se pudo refrescar la cola: %s", clean_err(e))


async def _cb_remote_delete(event, uid, jid: str):
    """Botón «🗑 Borrar de toDus» de la tarjeta de resultado."""
    rec = app.store.find_history(jid)
    if rec is None:
        await event.answer("No encuentro esa subida en el historial.", alert=True)
        return
    if rec.get("user") != uid and not is_admin(uid):
        await event.answer("⛔ Esa subida no es tuya.", alert=True)
        return
    if rec.get("deleted") or rec.get("chat_gone"):
        await event.answer("Ya lo pedí borrar antes.")
        return
    msg_id, phone = rec.get("chat_msg"), rec.get("chat_phone")
    if msg_id and phone:
        await event.answer("Borrando de toDus…")
        task = app.chat_tasks.pop(msg_id, None)
        if task is not None:
            task.cancel()  # el borrado programado ya no hace falta
        try:
            await asyncio.to_thread(app.todus.delete_chat, phone, msg_id)
        except Exception as e:
            log.warning("No se pudo borrar el mensaje %s al pulsar el botón: %s", msg_id, clean_err(e))
            _track_chat_delete(phone, msg_id, time.time() + 60)  # que el bot lo siga intentando solo
            await send(event.chat_id, f"⚠️ No pude borrarlo ahora ({ui.esc(clean_err(e)[:120])}). "
                                      f"Lo seguiré intentando solo.")
            return
        app.store.remove_pending(msg_id)
    elif rec.get("file_id") and app.todus.remote_delete_supported():
        await event.answer("Borrando de toDus…")
        if not await asyncio.to_thread(app.todus.delete_remote, rec["file_id"]):
            await send(event.chat_id, "⚠️ No pude borrarlo de toDus (revisa el log del bot).")
            return
    else:
        await event.answer("No hay nada que borrar: este archivo no se envió como mensaje de chat.", alert=True)
        return
    app.store.update_history(jid, deleted=True)
    try:  # quita el botón de la tarjeta para no pulsarlo dos veces
        await app.client.edit_message(event.chat_id, event.message_id, buttons=ui.kb_after())
    except Exception as e:
        log.info("No se pudo quitar el botón de borrado: %s", clean_err(e))
    await send(event.chat_id, "🗑 Pedí a toDus que borrara el mensaje.")


async def on_callback(event):
    try:
        uid = event.sender_id
        if not is_allowed(uid):
            await event.answer("⛔ Sin acceso", alert=True)
            return
        data = (event.data or b"").decode("utf-8", "ignore")
        parts = data.split(":")
        kind = parts[0]
        if kind == "menu" and len(parts) > 1:
            await event.answer()
            fn = MENU.get(parts[1])
            if fn:
                await fn(event.chat_id, uid, "")
        elif kind == "u":
            await _cb_url(event, uid, parts)
        elif kind == "c" and len(parts) > 1:
            await event.answer(CANCEL_REPLY[cancel_job(parts[1], uid, is_admin(uid))])
        elif kind == "set" and len(parts) > 1:
            await _cb_settings(event, uid, parts)
        elif kind == "qp" and len(parts) > 1 and parts[1].isdigit():
            await event.answer()
            await _refresh_queue_view(event, uid, int(parts[1]))
        elif kind == "qc" and len(parts) > 2:
            await event.answer(CANCEL_REPLY[cancel_job(parts[1], uid, is_admin(uid))])
            await _refresh_queue_view(event, uid, int(parts[2]) if parts[2].isdigit() else 0)
        elif kind == "df" and len(parts) > 1:
            job = app.jobs.get(parts[1])
            if job is None or job.status != "running" or job.progress.phase != "uploading":
                await event.answer("Ya no se está subiendo.", alert=True)
            elif job.user_id != uid and not is_admin(uid):
                await event.answer("⛔ Ese trabajo no es tuyo.", alert=True)
            elif app.store.get_retained(job.retain_id or job.id) is None:
                await event.answer("Este archivo no se puede conservar (supera el tope de almacenamiento): "
                                   "cancélalo o espera.", alert=True)
            else:
                job.defer = True
                job.cancel_event.set()  # corta solo la subida; el archivo se conserva
                await event.answer("⏳ Aplazando la subida…")
        elif kind == "dp":
            await _cb_dup(event, uid, parts)
        elif kind == "pz":
            now_paused = not app.jobs.is_paused(uid)
            app.jobs.pause(uid) if now_paused else app.jobs.resume(uid)
            await event.answer("⏸ Cola en pausa" if now_paused else "▶️ Cola reanudada")
        elif kind == "pq":
            now_paused = not app.jobs.is_paused(uid)
            app.jobs.pause(uid) if now_paused else app.jobs.resume(uid)
            await event.answer("⏸ Cola en pausa" if now_paused else "▶️ Cola reanudada")
            await _refresh_queue_view(event, uid, int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0)
        elif kind == "qu" and len(parts) > 2:
            res = app.jobs.prioritize(parts[1], uid, is_admin(uid))
            await event.answer({"ok": "⏫ Subido al principio de tu cola", "notfound": "Ya no existe.",
                                "forbidden": "⛔ Ese trabajo no es tuyo.",
                                "notqueued": "Ya está en curso o terminó."}[res], alert=res != "ok")
            await _refresh_queue_view(event, uid, int(parts[2]) if parts[2].isdigit() else 0)
        elif kind == "cq":
            n = cancel_queued(uid)
            await event.answer(f"🧹 Cancelados {n}" if n else "No había nada esperando en la cola.", alert=not n)
            if n:
                await _refresh_queue_view(event, uid, 0)
        elif kind == "rm" and len(parts) > 1:
            await _cb_remote_delete(event, uid, parts[1])
        elif kind == "ex" and len(parts) > 2:
            cached = app.export_cache.get(parts[1])
            if cached is None or (cached[0] != uid and not is_admin(uid)):
                await event.answer("Esa lista caducó. Escribe /enlaces otra vez.", alert=True)
            else:
                _, series, solo = cached
                what = parts[2]
                if what == "all":
                    await event.answer("Exportando todo…")
                    await _export_entries(event.chat_id, uid,
                                          [h for _, es in series for h in es] + solo, "Todos los enlaces")
                elif what == "solo":
                    if not solo:
                        await event.answer("No hay archivos sueltos.", alert=True)
                    else:
                        await event.answer("Exportando sueltos…")
                        await send(event.chat_id, ui.solo_text(solo), ui.kb_after())
                        await _export_entries(event.chat_id, uid, solo, "Archivos sueltos")
                elif what.isdigit() and int(what) < len(series):
                    name, es = series[int(what)]
                    await event.answer(f"Exportando {name[:40]}…")
                    await _export_entries(event.chat_id, uid, es, name)
                else:
                    await event.answer("Esa opción ya no existe.", alert=True)
        elif kind == "dst" and len(parts) > 1:
            if not is_admin(uid):
                await event.answer("⛔ Solo administradores.", alert=True)
            else:
                what = parts[1]
                if what in ("s3", "stickers"):
                    app.todus.set_dest(what)
                    app.store.set_meta("upload_dest", what)
                    await event.answer("Destino: " + what)
                elif what == "ttl" and len(parts) > 2:
                    try:
                        h = float(parts[2])
                    except ValueError:
                        h = config.STICKERS_DELETE_HOURS
                    config.STICKERS_DELETE_HOURS = h
                    app.store.set_meta("stickers_ttl", h)
                    await event.answer("Borrado: " + ("nunca" if h <= 0 else "%g h" % h))
                elif what == "all":
                    await event.answer("Confirma abajo", alert=True)
                    await send(event.chat_id,
                               "⚠️ Esto borra del bucket público <b>todos</b> los objetos que el bot conoce. "
                               "Los enlaces dejarán de funcionar.",
                               [[ui._b("🗑 Sí, borrar todo", "dst:all2")], [ui._b("Cancelar", "menu:start")]])
                    return
                elif what == "all2":
                    await event.answer("Borrando…")
                    await _stickers_delete_all(event.chat_id)
                    return
                else:
                    await event.answer("Opción no válida.", alert=True)
                    return
                txt, rows = _destino_view()
                try:
                    await event.edit(txt, buttons=rows, parse_mode="html")
                except Exception:
                    await send(event.chat_id, txt, rows)
        elif kind == "ltd":
            if not is_admin(uid):
                await event.answer("⛔ Solo administradores.", alert=True)
            else:
                await event.answer("Borrando…")
                await _todus_purge(event.chat_id, _todus_orphans())
        elif kind == "rt" and len(parts) > 1:
            err = await start_retry(event.chat_id, uid, parts[1])
            await event.answer(err or "Reintentando la subida…", alert=bool(err))
        elif kind == "dc" and len(parts) > 1:
            rec = app.store.get_retained(parts[1])
            if rec is None:
                await event.answer("Ya no existe.", alert=True)
            elif rec.get("user") != uid and not is_admin(uid):
                await event.answer("⛔ Ese archivo no es tuyo.", alert=True)
            elif parts[1] in _active_retain_ids():
                await event.answer("Se está subiendo ahora; cancélalo desde la cola.", alert=True)
            else:
                drop_retained(parts[1])
                await event.answer("🗑 Archivo descartado")
        else:
            await event.answer()
    except Exception:
        log.exception("Error en un botón")
        try:
            await event.answer("⚠️ Error interno")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Arranque
# ---------------------------------------------------------------------------
def init_services(client) -> None:
    """Crea los servicios (sin red). Lo usa amain() y también las pruebas."""
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    app.client = client
    app.store = Store(config.STORE_PATH)
    app.todus = TodusService(
        config.TODUS_PHONE, config.TODUS_AUTH_TOKEN, config.UPLOAD_MODE, config.STREAM_THRESHOLD_MB,
        config.MEMORY_UPLOAD_MAX_MB, config.UPLOAD_TIMEOUT,
        min_kbps=getattr(config, "UPLOAD_MIN_KBPS", 0), stall_sec=getattr(config, "UPLOAD_STALL_SEC", 45),
    )
    from stickers_io import Router, Stickers
    app.todus = Router(app.todus,
                       Stickers(config.STICKERS_BASE, config.STICKERS_PREFIX, config.STICKERS_VERIFY,
                                config.UPLOAD_TIMEOUT, config.UPLOAD_MIN_KBPS * 1024, config.UPLOAD_STALL_SEC),
                       dest=app.store.meta("upload_dest", config.UPLOAD_DEST))
    _ttl = app.store.meta("stickers_ttl", None)
    if _ttl is not None:
        try:
            config.STICKERS_DELETE_HOURS = float(_ttl)
        except (TypeError, ValueError):
            pass
    app.jobs = JobManager(run_pipeline, ui.render_job, notify, max_queue=config.MAX_QUEUE,
                          max_per_user=config.MAX_PENDING_PER_USER, interval=config.PROGRESS_INTERVAL,
                          announce=announce)


ADMIN_COMMAND_LIST = [
    ("allow", "👤 Dar acceso a un usuario (admin)"),
    ("deny", "⛔ Quitar acceso a un usuario (admin)"),
    ("users", "👥 Ver usuarios con acceso (admin)"),
    ("cleanup", "🧹 Limpiar archivos temporales (admin)"),
    ("speedtest", "📶 Probar la red del servidor (admin)"),
    ("cpu", "🧠 Ver uso de CPU y fases (admin)"),
    ("tgspeed", "📡 Medir la descarga de Telegram (admin)"),
    ("todustest", "📤 Medir la subida a toDus (admin)"),
    ("backup", "🗄 Copia de seguridad del bot (admin)"),
    ("limpiar_todus", "🧹 Borrar mensajes pendientes de toDus (admin)"),
    ("destino", "🎯 Destino de subida y borrado automático (admin)"),
]


def _all_commands() -> list:
    # Lista que se registra en Telegram: publicos + admin (los de admin solo los puede usar el administrador).
    if getattr(config, "REGISTER_ADMIN_COMMANDS", True):
        return list(PUBLIC_COMMANDS) + ADMIN_COMMAND_LIST
    return list(PUBLIC_COMMANDS)


async def set_bot_commands() -> None:
    try:
        await app.client(SetBotCommandsRequest(
            scope=BotCommandScopeDefault(), lang_code="",
            commands=[BotCommand(command=c, description=d) for c, d in _all_commands()],
        ))
        log.info("Comandos del bot registrados en Telegram")
    except Exception as e:
        log.warning("No se pudieron registrar los comandos automáticamente: %s", clean_err(e))


async def restore_queue() -> int:
    # Vuelve a poner en cola lo que quedo esperando (o a medias) cuando el bot se apago.
    recs = app.store.queue()
    if not recs:
        return 0
    app.store.set_queue([])
    n = 0
    for rec in sorted(recs, key=lambda r: r.get("at") or 0):
        jid = rec.get("id") or new_job_id()
        uid, chat = int(rec.get("user") or 0), int(rec.get("chat") or 0)
        if not uid or not chat or app.store.find_history(jid):
            continue
        settings = app.store.get_settings(uid)
        settings.update(rec.get("settings") or {})
        job = Job(id=jid, user_id=uid, chat_id=chat, kind=rec.get("kind") or "link",
                  url=rec.get("url") or "", mode=rec.get("mode") or "auto",
                  orig_name=rec.get("orig") or "", settings=settings)
        job.progress.name = job.orig_name or job.url
        job.progress.total = int(rec.get("size") or 0)
        keep = app.store.get_retained(rec.get("retain_id") or jid)
        if keep and os.path.exists(keep.get("path", "")):
            job.kind, job.retain_id = "retry", keep["id"]
            job.orig_name = keep.get("orig") or job.orig_name
            job.progress.name = job.orig_name
            job.progress.total = int(keep.get("size") or 0)
        elif job.kind == "tg":
            try:
                msg = await app.client.get_messages(rec.get("tg_chat") or chat, ids=int(rec.get("tg_msg") or 0))
            except Exception as e:
                log.warning("No pude recuperar el mensaje %s: %s", rec.get("tg_msg"), clean_err(e))
                msg = None
            kind = media_kind(msg) if msg is not None else None
            if not kind:
                try:
                    await send(chat, "⚠️ Tenías un archivo en cola y no pude recuperarlo tras el reinicio "
                                     "(el mensaje ya no existe). Envíamelo otra vez.")
                except Exception:
                    pass
                continue
            job.tg_message = msg
            job.orig_name = job.orig_name or tg_filename(msg, kind)
            job.progress.name = job.orig_name
            job.progress.total = getattr(getattr(msg, "file", None), "size", 0) or 0
            job.dup_keys = tg_dup_keys(msg, job.orig_name, job.progress.total)
        elif job.kind == "link" and job.url:
            job.dup_keys = [url_dup_key(job.url)]
        if job.kind == "retry" and not job.retain_id:
            continue
        if job.kind == "link" and not job.url:
            continue
        job.skip_dup = True
        job.batch_id = rec.get("batch_id") or ""
        job.batch_seq = int(rec.get("batch_seq") or 0)
        if await _submit(job):
            n += 1
    if n:
        log.info("Recuperados %d trabajos de la cola tras el reinicio", n)
    return n


async def resume_batches() -> int:
    """Lotes que quedaron sin .txt (el bot se cayo justo al terminar): se envia ahora.
    Asi el .txt de la serie llega completo aunque el corte fuera en el ultimo capitulo."""
    n = 0
    activos = {j.batch_id for j in app.jobs.active_jobs() if j.batch_id}
    for bid, meta in app.store.batches().items():
        if meta.get("sent") or bid in activos:
            continue
        rows = app.store.history_by_batch(bid)
        chat = int(meta.get("chat") or 0)
        if len(rows) < 2 or not chat:
            continue
        b = Batch(uid=int(meta.get("uid") or 0), chat_id=chat, id=bid, offset=len(rows))
        try:
            await _batch_finish(b)
            n += 1
        except Exception:
            log.exception("No se pudo enviar el .txt del lote %s", bid)
    if n:
        log.info("Enviados %d .txt de lotes que quedaron pendientes", n)
    return n


async def amain() -> None:
    config.setup_logging()
    errors = config.validate()
    if errors:
        for e in errors:
            log.error("Configuración: %s", e)
        raise SystemExit(1)
    tune_telegram_part_size()
    _g = cpu_guard.get()
    if getattr(config, "OVERLAP", False) and _g.enabled and _g.target * 100 <= 15:
        log.warning("Solape activo con objetivo de CPU %.0f%%: descarga y subida suman CPU. "
                    "Si el hosting mata el proceso, pon OVERLAP=false o CPU_WINDOW_SEC=30.",
                    _g.target * 100)
    client = TelegramClient(str(config.SESSION_PATH), config.API_ID, config.API_HASH, connection_retries=5,
                            flood_sleep_threshold=max(0, config.FLOOD_WAIT_MAX))
    init_services(client)
    app.store.set_meta("clean_shutdown", False)
    cleanup_tmp_on_start()  # borra restos, salvo los archivos conservados vigentes
    await client.start(bot_token=config.BOT_TOKEN)
    me = await client.get_me()
    await restart_notice()
    client.add_event_handler(on_message, events.NewMessage(incoming=True))
    client.add_event_handler(on_callback, events.CallbackQuery())
    await asyncio.to_thread(app.todus.login)
    if config.STICKER_AUTO_DELETE and not config.TODUS_CHAT_PHONE and not app.todus.remote_delete_supported():
        log.warning("STICKER_AUTO_DELETE está activado pero no hay nada que borrar: TODUS_CHAT_PHONE está vacío y "
                    "la librería de toDus no puede borrar archivos subidos. Para que se borren, pon en "
                    "TODUS_CHAT_PHONE el número al que el bot enviará el archivo como mensaje.")
    restore_pending_deletes()
    await restore_queue()
    await resume_batches()
    for _coro in (queue_watcher(), auto_retry_loop(), resource_watch(), todus_probe(),
                  stickers_purge_loop()):
        _t = asyncio.ensure_future(_coro)
        app.delete_tasks.add(_t)
        _t.add_done_callback(app.delete_tasks.discard)
    janitor = asyncio.ensure_future(retained_janitor())
    app.delete_tasks.add(janitor)
    janitor.add_done_callback(app.delete_tasks.discard)
    app.jobs.start()
    await set_bot_commands()
    if getattr(config, "YTDLP_AUTO_UPDATE", False):
        async def _upd_ytdlp():
            try:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "pip", "install", "-U", "yt-dlp[default]",
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                rc = await proc.wait()
                log.info("Actualizacion de yt-dlp al arrancar: %s", "ok" if rc == 0 else f"codigo {rc}")
            except Exception as e:
                log.warning("No se pudo actualizar yt-dlp: %s", clean_err(e))
        _t = asyncio.ensure_future(_upd_ytdlp())
        app.delete_tasks.add(_t)
        _t.add_done_callback(app.delete_tasks.discard)
    log.info("Bot @%s listo. Admins=%s · límite=%s", getattr(me, "username", "?"), config.ADMIN_IDS,
             f"{config.MAX_FILE_MB} MB" if config.MAX_FILE_MB else "sin límite propio")
    try:
        await client.run_until_disconnected()
    finally:
        await app.jobs.stop()
        save_queue()
        app.store.set_meta("clean_shutdown", True)
        for t in list(app.delete_tasks):
            t.cancel()
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass

# __mejoras_bot_2026_12__ (parche aplicado)

# __series_bot_2026_12__ (parche 2 aplicado)

# __tg64_todus_clean__ (parche 3 aplicado)

# __rename1dm_fix__ (parche 4 aplicado)

# __orden_dedup_workers__ (parche 5 aplicado)

# __series_guionbajo__ (parche 6 aplicado)

# __destino_stickers__ (parche 7 aplicado)
