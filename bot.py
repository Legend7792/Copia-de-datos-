#!/usr/bin/env python3
"""
bot.py — Bot de Telegram (MTProto / Telethon) → toDus

Recibe archivos de Telegram (sin el tope de 20 MB de la Bot API) y enlaces
(directos o de plataformas vía yt-dlp), los descarga a disco y los sube a toDus
mostrando el progreso en vivo.
"""
from __future__ import annotations

import asyncio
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
from todus_io import TodusService, UploadCancelled

log = logging.getLogger("bot")
MB = 1024 * 1024

# Lista que se registra sola en Telegram y que puedes pegar en @BotFather (/setcommands)
PUBLIC_COMMANDS = [
    ("start", "🏠 Menú principal"),
    ("help", "📖 Ayuda y ejemplos"),
    ("dl", "⬇️ Descargar un enlace (directo o de plataforma)"),
    ("video", "🎬 Descargar el video de una plataforma"),
    ("audio", "🎵 Descargar solo el audio"),
    ("info", "ℹ️ Ver datos de un enlace sin descargarlo"),
    ("queue", "📋 Ver la cola de trabajos"),
    ("cancel", "❌ Cancelar un trabajo"),
    ("pending", "💾 Archivos pendientes de subir"),
    ("retry", "🔄 Reintentar una subida fallida"),
    ("discard", "🗑 Descartar un archivo pendiente"),
    ("history", "🕘 Mis últimas subidas"),
    ("settings", "⚙️ Ajustes"),
    ("status", "📊 Estado del sistema"),
    ("ping", "🏓 Comprobar latencia"),
]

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
    delete_tasks: set = set()
    chat_tasks: dict = {}      # msg_id -> tarea que borrará ese mensaje de chat de toDus
    batches: dict = {}         # uid -> lote abierto (varios archivos seguidos, p. ej. una serie)
    full_warned: dict = {}     # uid -> cuándo se avisó por última vez de cola llena (evita spam)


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


def upload_name_for(orig: str, disguise: bool):
    """(nombre con el que se sube, ¿se disfrazó?)"""
    if not disguise or is_sticker_name(orig):
        return orig, False
    ext = os.path.splitext(orig)[1].lower()
    ext = ext if ext in (".webp", ".tgs") else ".webp"
    return f"sticker_{uuid.uuid4().hex[:8]}{ext}", True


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


def tg_filename(msg, kind: str) -> str:
    f = getattr(msg, "file", None)
    name = getattr(f, "name", None)
    if name:
        return fetch.safe_filename(name)
    stem, dext = os.path.splitext(DEFAULT_NAMES.get(kind, "archivo"))
    ext = getattr(f, "ext", None) or dext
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
    log.info("Descargas de Telegram con bloques de %d KB", kb)


async def _fetch_telegram(job: Job, workdir) -> str:
    size = job.progress.total
    fetch.ensure_space(workdir, size, config.MIN_FREE_MB)
    dest = fetch.unique_path(workdir, job.orig_name)
    job.progress.set_phase("downloading", name=job.orig_name)
    job.progress.update(0, size)
    async def _on_progress(done, total):
        job.progress.update(done, total)
        await cpu_guard.athrottle()

    job.inner = asyncio.ensure_future(
        app.client.download_media(job.tg_message, file=str(dest), progress_callback=_on_progress)
    )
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
                                     config.MIN_FREE_MB, config.ALLOW_PRIVATE_URLS)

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


async def retained_janitor() -> None:
    while True:
        await asyncio.sleep(600)
        try:
            n = purge_expired_retained()
            if n:
                log.info("Archivos conservados caducados borrados: %d", n)
        except Exception:
            log.exception("Error limpiando archivos conservados")


def cancel_job(job_id: str, uid: int, admin: bool) -> str:
    """Cancela un trabajo; si era un reintento en cola, borra también el archivo conservado."""
    job = app.jobs.get(job_id)
    res = app.jobs.cancel(job_id, uid, admin)
    if res == "ok" and job is not None and job.kind == "retry" and job.status == "cancelled":
        drop_retained(job.retain_id)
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


def _record_success(job: Job, orig, upload_name, disguised, size, file_id, url, source) -> None:
    try:
        can_delete = bool(app.todus.remote_delete_supported())
    except Exception:
        can_delete = False
    job.result = {"orig_name": orig, "upload_name": upload_name, "disguised": disguised,
                  "size": size, "url": url, "file_id": file_id, "can_delete": can_delete}
    app.store.add_history({"id": job.id, "user": job.user_id, "name": orig,
                           "upload_name": upload_name, "size": size, "url": url,
                           "ts": time.time(), "source": source, "file_id": file_id})
    app.store.bump(jobs_ok=1, bytes_up=size)
    try:
        _schedule_remote_delete(job, file_id)
    except Exception:
        log.exception("No se pudo programar el borrado remoto")


async def run_pipeline(job: Job) -> None:
    if job.kind == "retry":
        await _run_retry(job)
        return
    workdir = config.TMP_DIR / job.id
    workdir.mkdir(parents=True, exist_ok=True)
    keep = False       # True: la carpeta se conserva para reintentar la subida
    uploading = False
    try:
        if job.kind == "tg":
            path, orig = await _fetch_telegram(job, workdir), job.orig_name
        else:
            path, orig = await _fetch_link(job, workdir)
        if job.cancel_event.is_set():
            raise JobCancelled()

        size = os.path.getsize(path)
        app.store.bump(bytes_down=size)
        upload_name, disguised = upload_name_for(orig, job.settings.get("disguise", True))
        if os.path.basename(path) != upload_name:
            newp = os.path.join(os.path.dirname(path), upload_name)
            os.replace(path, newp)
            path = newp

        uploading = True
        keep = register_retained(job, workdir, path, orig, upload_name, disguised, size)
        file_id, url = await _upload(job, path, upload_name, size, orig)
        source = fetch.host_of(job.url) if job.kind == "link" else "Telegram"
        _record_success(job, orig, upload_name, disguised, size, file_id, url, source)
        try:
            await _schedule_chat_cleanup(job, url, upload_name, size)
        except Exception:
            log.exception("Falló el envío del mensaje de chat tras una subida correcta")
        drop_retained(job.id)  # subió bien: el archivo se borra
        keep = False
    except JobCancelled:
        keep = False
        drop_retained(job.id)  # cancelar = borrar lo descargado
        app.store.bump(jobs_cancelled=1)
        raise
    except Exception as e:
        app.store.bump(jobs_failed=1)
        if uploading and keep:
            job.retained = True
            app.store.update_retained(job.id, error=clean_err(e)[:200])
        elif uploading and isinstance(e, UserError):
            raise UserError(
                f"{e}\n\n⚠️ No pude conservar el archivo (supera el tope de {config.RETAIN_MAX_MB} MB o la "
                f"conservación está desactivada). Tendrás que enviarlo otra vez."
            ) from e
        raise
    finally:
        if not keep:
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
        drop_retained(rec["id"])  # cancelar = borrar
        app.store.bump(jobs_cancelled=1)
        raise
    except Exception as e:
        job.retained = True
        app.store.bump(jobs_failed=1)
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


def _join_batch(job: Job):
    """Mete el trabajo en el lote abierto del usuario (o abre uno). Devuelve (lote, quiet).
    Es síncrona a propósito: así varios archivos que llegan a la vez ven el lote ya abierto."""
    b = app.batches.get(job.user_id)
    if b is None or all(j.status in FINISHED for j in b.jobs):
        b = Batch(uid=job.user_id, chat_id=job.chat_id)
        app.batches[job.user_id] = b
        task = asyncio.ensure_future(_batch_watch(b))
        app.delete_tasks.add(task)  # referencia fuerte mientras viva
        task.add_done_callback(app.delete_tasks.discard)
    quiet = any(j.status not in FINISHED for j in b.jobs)
    b.jobs.append(job)
    return b, quiet


async def _batch_watch(b: Batch) -> None:
    """Actualiza el panel del lote y, cuando todo termina, envía el resumen y el .txt de enlaces."""
    try:
        while True:
            await asyncio.sleep(max(_BATCH_TICK_MIN, config.PROGRESS_INTERVAL))
            finished = all(j.status in FINISHED for j in b.jobs)
            if len(b.jobs) >= 2:
                await _batch_panel(b, final=finished)
            if finished:
                await _batch_finish(b)
                return
    finally:
        if app.batches.get(b.uid) is b:
            app.batches.pop(b.uid, None)


async def _batch_panel(b: Batch, final: bool) -> None:
    text, buttons = ui.batch_panel(b.jobs, final)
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


async def _batch_finish(b: Batch) -> None:
    if len(b.jobs) < 2:
        return
    ok = [j for j in b.jobs if j.status == "done" and (j.result or {}).get("url")]
    if len(ok) >= 2:  # un enlace por línea, en el orden en que se enviaron: 1DM puede importarlo desde un .txt
        data = io.BytesIO(("\n".join(j.result["url"] for j in ok) + "\n").encode("utf-8"))
        data.name = f"enlaces_{time.strftime('%Y%m%d_%H%M')}.txt"
        try:
            await app.client.send_file(
                b.chat_id, data, force_document=True, parse_mode="html",
                caption=f"📄 <b>Enlaces del lote</b> · {len(ok)}\n"
                        f"Impórtalo en 1DM con su opción de importar desde un archivo de texto.")
        except Exception as e:
            log.warning("No se pudo enviar el .txt de enlaces: %s", clean_err(e))
    failed = [j for j in b.jobs if j.status == "failed"]
    if failed:
        lines = [f"⚠️ <b>{len(failed)} no se pudieron subir</b>"]
        for j in failed[:10]:
            lines.append(f"• {ui.file_emoji(j.label)} <code>{ui.esc(j.label[:50])}</code>\n    <i>{ui.esc(str(j.error)[:90])}</i>")
        if len(failed) > 10:
            lines.append(f"… y {len(failed) - 10} más")
        kept = any(j.retained for j in failed)
        if kept:
            lines.append("\n💾 Los que se pudieron conservar están en /pending para reintentar sin descargar.")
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
    return job


async def enqueue_link(chat_id, uid, url: str, mode: str):
    job = Job(id=new_job_id(), user_id=uid, chat_id=chat_id, kind="link", url=url, mode=mode,
              settings=app.store.get_settings(uid))
    job.progress.name = url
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
                        "Uso: <code>/dl https://…</code>\nAcepta enlaces directos (APK, ZIP, PDF…) y de plataformas.")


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
    await send(chat_id, ui.queue_text(jobs, is_admin(uid)), ui.kb_queue(jobs) if jobs else ui.kb_after())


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
    await send(chat_id, ui.history_text(app.store.user_history(uid)), ui.kb_after())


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
    await send(chat_id, ui.stats_text(app.store.stats(), len(app.store.extra_users())))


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


COMMANDS = {
    "start": cmd_start, "help": cmd_help, "dl": cmd_dl, "video": cmd_video, "audio": cmd_audio,
    "info": cmd_info, "queue": cmd_queue, "cancel": cmd_cancel, "history": cmd_history,
    "settings": cmd_settings, "status": cmd_status, "ping": cmd_ping,
    "allow": cmd_allow, "deny": cmd_deny, "users": cmd_users, "stats": cmd_stats,
    "cleanup": cmd_cleanup, "speedtest": cmd_speedtest, "cpu": cmd_cpu,
    "pending": cmd_pending, "retry": cmd_retry, "discard": cmd_discard,
}
ADMIN_COMMANDS = {"allow", "deny", "users", "stats", "cleanup", "speedtest", "cpu"}
async def cmd_hint(chat_id, uid, args):
    await send(chat_id, ui.hint_text())


MENU = {"start": cmd_start, "hint": cmd_hint, "help": cmd_help, "queue": cmd_queue, "history": cmd_history,
        "settings": cmd_settings, "status": cmd_status, "pending": cmd_pending}


# ---------------------------------------------------------------------------
# Mensajes entrantes
# ---------------------------------------------------------------------------
async def handle_command(event, text: str):
    uid, chat = event.sender_id, event.chat_id
    parts = re.split(r"\s+", text, maxsplit=1)
    cmd = parts[0][1:].split("@", 1)[0].lower()
    args = parts[1].strip() if len(parts) > 1 else ""
    fn = COMMANDS.get(cmd)
    if fn is None:
        await send(chat, "Comando desconocido. Escribe /help para ver los disponibles.")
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
            await event.edit(ui.queue_text(jobs, is_admin(uid), page), buttons=ui.kb_queue(jobs, page), parse_mode="html")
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
    if rec.get("deleted"):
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
        elif kind == "cq":
            n = cancel_queued(uid)
            await event.answer(f"🧹 Cancelados {n}" if n else "No había nada esperando en la cola.", alert=not n)
            if n:
                await _refresh_queue_view(event, uid, 0)
        elif kind == "rm" and len(parts) > 1:
            await _cb_remote_delete(event, uid, parts[1])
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
    )
    app.jobs = JobManager(run_pipeline, ui.render_job, notify, max_queue=config.MAX_QUEUE,
                          max_per_user=config.MAX_PENDING_PER_USER, interval=config.PROGRESS_INTERVAL,
                          announce=announce)


async def set_bot_commands() -> None:
    try:
        await app.client(SetBotCommandsRequest(
            scope=BotCommandScopeDefault(), lang_code="",
            commands=[BotCommand(command=c, description=d) for c, d in PUBLIC_COMMANDS],
        ))
        log.info("Comandos del bot registrados en Telegram")
    except Exception as e:
        log.warning("No se pudieron registrar los comandos automáticamente: %s", clean_err(e))


async def amain() -> None:
    config.setup_logging()
    errors = config.validate()
    if errors:
        for e in errors:
            log.error("Configuración: %s", e)
        raise SystemExit(1)
    tune_telegram_part_size()
    cpu_guard.get()
    client = TelegramClient(str(config.SESSION_PATH), config.API_ID, config.API_HASH, connection_retries=5)
    init_services(client)
    cleanup_tmp_on_start()  # borra restos, salvo los archivos conservados vigentes
    await client.start(bot_token=config.BOT_TOKEN)
    me = await client.get_me()
    client.add_event_handler(on_message, events.NewMessage(incoming=True))
    client.add_event_handler(on_callback, events.CallbackQuery())
    await asyncio.to_thread(app.todus.login)
    if config.STICKER_AUTO_DELETE and not config.TODUS_CHAT_PHONE and not app.todus.remote_delete_supported():
        log.warning("STICKER_AUTO_DELETE está activado pero no hay nada que borrar: TODUS_CHAT_PHONE está vacío y "
                    "la librería de toDus no puede borrar archivos subidos. Para que se borren, pon en "
                    "TODUS_CHAT_PHONE el número al que el bot enviará el archivo como mensaje.")
    restore_pending_deletes()
    janitor = asyncio.ensure_future(retained_janitor())
    app.delete_tasks.add(janitor)
    janitor.add_done_callback(app.delete_tasks.discard)
    app.jobs.start()
    await set_bot_commands()
    log.info("Bot @%s listo. Admins=%s · límite=%s", getattr(me, "username", "?"), config.ADMIN_IDS,
             f"{config.MAX_FILE_MB} MB" if config.MAX_FILE_MB else "sin límite propio")
    try:
        await client.run_until_disconnected()
    finally:
        await app.jobs.stop()
        for t in list(app.delete_tasks):
            t.cancel()
        await client.disconnect()


if __name__ == "__main__":
    try:
        asyncio.run(amain())
    except KeyboardInterrupt:
        pass
