"""Capa visual: textos HTML, barras de progreso y teclados de botones."""
from __future__ import annotations

import html
import time
from datetime import datetime
from urllib.parse import quote

from telethon import Button

import config
from fetch import host_of


# ---------------------------------------------------------------------------
# Formato
# ---------------------------------------------------------------------------
def esc(s) -> str:
    return html.escape(str(s), quote=False)


def fmt_size(n) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "0 B"


def fmt_dur(sec) -> str:
    if sec is None:
        return "—"
    sec = int(max(sec, 0))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def fmt_speed(bps) -> str:
    return f"{fmt_size(bps)}/s" if bps and bps > 0 else "—"


# estilo -> (lleno, vacío, ancho, nombre en el menú)
BAR_STYLES = {
    "blocks": ("▰", "▱", 14, "Bloques"),
    "classic": ("█", "░", 14, "Clásica"),
    "emoji": ("🟩", "⬜", 10, "Colores"),
}


def bar(pct, width=None, style: str = "classic") -> str:
    full, empty, default_w, _ = BAR_STYLES.get(style, BAR_STYLES["classic"])
    width = width or default_w
    if pct is None:
        return empty * width
    filled = int(round(width * max(0.0, min(100.0, pct)) / 100))
    return full * filled + empty * (width - filled)


_EXT_EMOJI = {
    "🎬": {"mp4", "mkv", "avi", "mov", "webm", "flv", "wmv", "m4v", "3gp", "ts", "mpg", "mpeg"},
    "🎵": {"mp3", "m4a", "ogg", "oga", "opus", "flac", "wav", "aac", "wma", "amr"},
    "🖼": {"jpg", "jpeg", "png", "gif", "webp", "bmp", "heic", "svg"},
    "📦": {"zip", "rar", "7z", "tar", "gz", "bz2", "xz", "tgz", "z01"},
    "📱": {"apk", "xapk", "apks", "aab"},
    "💿": {"iso", "img", "exe", "msi", "dmg", "bin"},
    "📄": {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "epub", "csv", "json"},
}


def file_emoji(name) -> str:
    """Emoji según el tipo de archivo (por su extensión)."""
    name = str(name or "")
    if name.startswith(("http://", "https://")) and "." not in name.rsplit("/", 1)[-1]:
        return "🔗"
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    for emoji, exts in _EXT_EMOJI.items():
        if ext in exts:
            return emoji
    return "📎"


_SPIN = "🌑🌒🌓🌔🌕🌖🌗🌘"


def spinner() -> str:
    """Un emoji que cambia con el tiempo: indica que el bot sigue trabajando."""
    return _SPIN[int(time.time() // max(config.PROGRESS_INTERVAL, 1.0)) % len(_SPIN)]


def fmt_date(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%d/%m %H:%M")
    except (TypeError, ValueError, OSError):
        return "—"


# ---------------------------------------------------------------------------
# Teclados
# ---------------------------------------------------------------------------
def _b(text: str, data: str):
    return Button.inline(text, data.encode())


def kb_main():
    return [
        [_b("🔗 Cómo pegar un enlace", "menu:help"), _b("📋 Cola", "menu:queue")],
        [_b("🕘 Historial", "menu:history"), _b("⚙️ Ajustes", "menu:settings")],
        [_b("💾 Pendientes", "menu:pending"), _b("📊 Estado", "menu:status")],
        [_b("📖 Ayuda", "menu:help")],
    ]


def kb_after():
    return [[_b("📋 Historial", "menu:history"), _b("🏠 Menú", "menu:start")]]


def kb_cancel(job_id: str):
    return [[_b("❌ Cancelar", f"c:{job_id}")]]


def kb_retry(rid: str):
    return [
        [_b("🔄 Reintentar subida", f"rt:{rid}"), _b("🗑 Descartar", f"dc:{rid}")],
        [_b("💾 Pendientes", "menu:pending"), _b("🏠 Menú", "menu:start")],
    ]


def kb_pending(recs: list):
    rows = []
    for r in recs[:5]:
        rid = r.get("id", "")
        rows.append([_b(f"🔄 {rid}", f"rt:{rid}"), _b(f"🗑 {rid}", f"dc:{rid}")])
    rows.append([_b("🏠 Menú", "menu:start")])
    return rows


def kb_link(token: str):
    return [
        [_b("⬇️ Descargar", f"u:dl:{token}"), _b("ℹ️ Info", f"u:info:{token}")],
        [_b("🎬 Video", f"u:video:{token}"), _b("🎵 Audio", f"u:audio:{token}")],
    ]


def kb_link_all(token: str, n: int):
    return [[_b(f"⬇️ Descargar los {n} enlaces", f"u:all:{token}")]]


def kb_info(token: str):
    return [
        [_b("⬇️ Descargar", f"u:dl:{token}")],
        [_b("🎬 Video", f"u:video:{token}"), _b("🎵 Audio", f"u:audio:{token}")],
    ]


def kb_settings(s: dict):
    on = s.get("disguise", True)
    row_q = []
    for q in config.QUALITIES:
        label = "Mejor" if q == "best" else f"{q}p"
        mark = "✅ " if s.get("quality") == q else ""
        row_q.append(_b(f"{mark}{label}", f"set:q:{q}"))
    row_bar = []
    for key in config.BAR_STYLES:
        full, empty, _, name = BAR_STYLES[key]
        mark = "✅ " if s.get("bar_style") == key else ""
        row_bar.append(_b(f"{mark}{full * 2}{empty} {name}", f"set:bar:{key}"))
    notify = s.get("notify_done", True)
    return [
        [_b(f"🎭 Disfraz de sticker: {'ON ✅' if on else 'OFF ⛔'}", "set:disguise")],
        [_b(f"🔔 Aviso al terminar: {'ON ✅' if notify else 'OFF ⛔'}", "set:notify")],
        row_bar,
        row_q[:3],
        row_q[3:],
        [_b("🏠 Menú", "menu:start")],
    ]


# ---------------------------------------------------------------------------
# Mensajes
# ---------------------------------------------------------------------------
def welcome() -> str:
    return (
        "👋 <b>Bienvenido al bot de subidas a toDus</b>\n\n"
        "Convierto archivos y enlaces en subidas a toDus, con seguimiento en vivo.\n\n"
        "<b>Qué puedo hacer</b>\n"
        "• 📨 Reenvíame cualquier archivo, video o audio\n"
        "• 🔗 Pega un enlace: YouTube y otras plataformas, o descargas directas (APK, ZIP, PDF…)\n"
        "• 📋 Cola, historial y ajustes por usuario\n\n"
        "Toca un botón o escribe /help."
    )


def hint_text() -> str:
    return "Envíame un <b>enlace</b>, un <b>archivo</b>, o escribe /help para ver los comandos."


def help_text(is_admin: bool) -> str:
    t = (
        "📖 <b>Ayuda</b>\n\n"
        "<b>Descargar</b>\n"
        "/dl <code>enlace</code> — descarga y sube (detecta solo si es archivo o plataforma)\n"
        "/video <code>enlace</code> — video de una plataforma (calidad en /settings)\n"
        "/audio <code>enlace</code> — solo el audio\n"
        "/info <code>enlace</code> — datos del enlace sin descargar\n"
        "También puedes pegar un enlace sin comando y elegir con botones.\n\n"
        "<b>Archivos de Telegram</b>\n"
        "Reenvía o envía un archivo, video o audio y se sube solo.\n\n"
        "<b>Control</b>\n"
        "/queue — cola de trabajos · /cancel — cancelar\n"
        "/pending — archivos cuya subida falló · /retry — reintentar · /discard — descartar\n"
        "/history — tus últimas subidas · /settings — ajustes\n"
        "/status — estado del sistema · /ping — latencia\n"
    )
    if is_admin:
        t += (
            "\n<b>Administración</b>\n"
            "/allow <code>id</code> — dar acceso · /deny <code>id</code> — quitar acceso\n"
            "/users — usuarios · /stats — estadísticas · /cleanup — limpiar temporales · /speedtest — velocidad de red · /cpu — uso de CPU\n"
        )
    t += (
        "\n💡 <i>Con el disfraz activo, el archivo se sube como sticker. Al descargarlo con 1DM, "
        "renómbralo a su nombre original (el bot te lo indica).</i>"
    )
    return t


def link_prompt(url: str) -> str:
    return f"🔗 <b>Enlace detectado</b>\n<code>{esc(url[:300])}</code>\n\n¿Qué quieres hacer?"


def info_text(info: dict) -> str:
    kind = "Video / audio de plataforma" if info.get("kind") == "platform" else "Archivo directo"
    lines = ["ℹ️ <b>Información del enlace</b>", ""]
    lines.append(f"🏷 <b>Título:</b> {esc(info.get('title') or '—')}")
    lines.append(f"🧩 <b>Tipo:</b> {kind}")
    if info.get("source"):
        lines.append(f"🌐 <b>Fuente:</b> {esc(info['source'])}")
    if info.get("uploader"):
        lines.append(f"👤 <b>Canal:</b> {esc(info['uploader'])}")
    if info.get("duration"):
        lines.append(f"⏱ <b>Duración:</b> {fmt_dur(info['duration'])}")
    if info.get("size"):
        lines.append(f"📦 <b>Tamaño:</b> ~{fmt_size(info['size'])}")
    return "\n".join(lines)


_STEPS = [("Descarga", ("analyzing", "downloading", "processing")), ("Subida", ("uploading",))]
_PHASE_TITLE = {
    "analyzing": "🔎 Analizando enlace",
    "downloading": "⬇️ Descargando",
    "processing": "⚙️ Procesando",
    "uploading": "⬆️ Subiendo a toDus",
}


def _steps_line(phase: str) -> str:
    out = []
    order = [p for _, ps in _STEPS for p in ps]
    cur = order.index(phase) if phase in order else -1
    for label, phases in _STEPS:
        last = order.index(phases[-1])
        first = order.index(phases[0])
        if cur > last:
            out.append(f"✅ {label}")
        elif first <= cur <= last:
            out.append(f"▶️ {label}")
        else:
            out.append(f"⏳ {label}")
    return "  ➜  ".join(out)


def _source_line(job) -> str:
    if job.kind == "retry":
        return "🔄 Reintento de subida (sin volver a descargar)"
    if job.kind == "link":
        return f"🔗 {esc(host_of(job.url) or job.url[:60])}"
    return "📨 Archivo de Telegram"


def render_job(job, position=None):
    """Devuelve (texto_html, botones) para el estado actual del trabajo."""
    p = job.progress
    raw = (p.title or p.name or job.orig_name or job.url or "…")[:90]
    name = esc(raw)
    label = f"{file_emoji(raw)} <code>{name}</code>"

    if job.status == "queued":
        where = f"Posición en la cola: <b>{position}</b>" if position else "Empezando enseguida…"
        return (f"⏳ <b>En cola</b>\n{_source_line(job)}\n{label}\n\n{where}", ui_cancel(job))

    if job.status == "running":
        title = _PHASE_TITLE.get(p.phase, "⚙️ Trabajando")
        lines = [f"<b>{title}</b> {spinner()}", _source_line(job), label, ""]
        pct = p.pct
        if p.phase == "analyzing":
            lines.append("Consultando el enlace…")
        else:
            txt = f"{pct:.0f}%" if pct is not None else "…"
            style = (job.settings or {}).get("bar_style", config.DEFAULT_BAR_STYLE)
            lines.append(f"{bar(pct, style=style)} <b>{txt}</b>")
            size = f"{fmt_size(p.done)} / {fmt_size(p.total)}" if p.total else fmt_size(p.done)
            lines.append(f"{size}  ·  ⚡ {fmt_speed(p.speed)}  ·  ⏱ {fmt_dur(p.eta)}")
            if p.note:
                lines.append(f"⚠️ <i>{esc(p.note)}</i>")
        lines += ["", _steps_line(p.phase), f"<i>Trabajo #{job.id}</i>"]
        return "\n".join(lines), ui_cancel(job)

    if job.status == "cancelled":
        return f"🚫 <b>Cancelado</b>\n{label}", kb_after()
    if job.announced:  # el resultado completo llegó en un mensaje nuevo: aquí solo un resumen
        return _compact_text(job, label), kb_after()
    return final_message(job)


def ui_cancel(job):
    return kb_cancel(job.id)


def _elapsed(job) -> float:
    return (job.finished or time.time()) - (job.started or job.created)


def _compact_text(job, label: str) -> str:
    if job.status == "done" and job.quiet:  # en un lote: una sola línea (no llenar el chat)
        r = job.result or {}
        return (f"✅ {file_emoji(r.get('orig_name', ''))} <code>{esc(str(r.get('orig_name', ''))[:50])}</code> · "
                f"{fmt_size(r.get('size'))} · ⏱ {fmt_dur(_elapsed(job))}")
    if job.status == "done":
        r = job.result or {}
        return (f"✅ <b>Listo</b> · {file_emoji(r.get('orig_name', ''))} <code>{esc(str(r.get('orig_name', ''))[:60])}</code>\n"
                f"📦 {fmt_size(r.get('size'))}  ·  ⏱ {fmt_dur(_elapsed(job))}\n"
                f"<i>Te envié el enlace en un mensaje nuevo 🔔</i>")
    return f"❌ <b>No se pudo completar</b>\n{label}\n<i>Los detalles están en el mensaje nuevo 🔔</i>"


def final_message(job):
    """Mensaje completo del resultado (tarjeta con botones, o el error con opción de reintentar)."""
    if job.status == "done":
        return done_text(job), kb_result(job)
    raw = (job.progress.title or job.progress.name or job.orig_name or job.url or "…")[:90]
    text = f"❌ <b>No se pudo completar</b>\n{file_emoji(raw)} <code>{esc(raw)}</code>\n\n{esc(job.error)}"
    if job.retained:
        text += (f"\n\n💾 <b>El archivo se conserva {config.RETAIN_HOURS:g} h</b> en el servidor: puedes "
                 f"reintentar la subida sin volver a descargarlo.")
        return text, kb_retry(job.retain_id or job.id)
    return text, kb_after()


def done_text(job) -> str:
    r = job.result or {}
    elapsed = _elapsed(job)
    size = r.get("size") or 0
    avg = size / elapsed if elapsed > 0 else 0
    orig = str(r.get("orig_name", ""))
    lines = [
        f"✅ <b>¡Listo!</b>  {file_emoji(orig)} <code>{esc(orig)}</code>",
        "",
        f"📦 {fmt_size(size)}  ·  ⏱ {fmt_dur(elapsed)}  ·  ⚡ {fmt_speed(avg)} <i>(media)</i>",
    ]
    if r.get("disguised"):
        lines.append(f"🎭 <b>Subido como:</b> <code>{esc(r.get('upload_name', ''))}</code>")
    lines += ["", "🔗 <b>Enlace</b> <i>(toca para copiar)</i>", f"<code>{esc(r.get('url', ''))}</code>"]
    if r.get("disguised"):
        lines += ["", f"💡 <i>Tras bajarlo con 1DM, renómbralo a</i> <code>{esc(orig)}</code>"]
    if r.get("delete_note"):
        lines += ["", esc(r["delete_note"])]
    return "\n".join(lines)


def kb_result(job):
    """Botones de la tarjeta de resultado."""
    r = job.result or {}
    url = str(r.get("url", ""))
    rows = []
    first = []
    share = f"https://t.me/share/url?url={quote(url, safe='')}&text={quote(str(r.get('orig_name', '')), safe='')}"
    if url.startswith("http") and len(share) <= 1800:
        first.append(Button.url("📤 Compartir", share))
    if r.get("can_delete"):
        first.append(_b("🗑 Borrar de toDus", f"rm:{job.id}"))
    if first:
        rows.append(first)
    rows.append([_b("➕ Subir otro", "menu:hint"), _b("📋 Historial", "menu:history")])
    return rows


QUEUE_PAGE = 8  # trabajos por página en /queue


def queue_pages(jobs: list) -> int:
    return max(1, -(-len(jobs) // QUEUE_PAGE))


def queue_text(jobs: list, show_owner: bool, page: int = 0) -> str:
    if not jobs:
        return "📋 <b>Cola vacía</b>\nNo hay trabajos en curso."
    pages = queue_pages(jobs)
    page = max(0, min(page, pages - 1))
    waiting = sum(1 for j in jobs if j.status == "queued")
    head = f"📋 <b>Cola de trabajos</b> · {len(jobs)} ({waiting} esperando)"
    if pages > 1:
        head += f"\n<i>Página {page + 1} de {pages}</i>"
    lines = [head, ""]
    for i in range(page * QUEUE_PAGE, min(len(jobs), (page + 1) * QUEUE_PAGE)):
        j = jobs[i]
        state = "▶️ en curso" if j.status == "running" else f"⏳ {i + 1}"
        owner = f" · 👤 {j.user_id}" if show_owner else ""
        lines.append(f"{state}{owner}\n    {file_emoji(j.label)} {esc(j.label[:70])}")
    return "\n".join(lines)


def kb_queue(jobs: list, page: int = 0):
    pages = queue_pages(jobs)
    page = max(0, min(page, pages - 1))
    rows, row = [], []
    for i in range(page * QUEUE_PAGE, min(len(jobs), (page + 1) * QUEUE_PAGE)):
        row.append(_b(f"❌ {i + 1}", f"qc:{jobs[i].id}:{page}"))  # cancela ese trabajo y refresca la lista
        if len(row) == 4:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(_b("◀️", f"qp:{page - 1}"))
        nav.append(_b(f"{page + 1}/{pages}", "qp:%d" % page))
        if page < pages - 1:
            nav.append(_b("▶️", f"qp:{page + 1}"))
        rows.append(nav)
    if any(j.status == "queued" for j in jobs):
        rows.append([_b("🧹 Cancelar toda la cola", "cq")])
    rows.append([_b("🏠 Menú", "menu:start")])
    return rows


def kb_batch_failed(kept: bool):
    if kept:
        return [[_b("💾 Pendientes", "menu:pending"), _b("🏠 Menú", "menu:start")]]
    return kb_after()


def batch_panel(jobs: list, final: bool = False):
    """Panel único de un lote (serie): resume todos los trabajos sin un mensaje por cada uno."""
    n = len(jobs)
    ok = sum(1 for j in jobs if j.status == "done")
    failed = sum(1 for j in jobs if j.status == "failed")
    cancelled = sum(1 for j in jobs if j.status == "cancelled")
    queued = sum(1 for j in jobs if j.status == "queued")
    finished = ok + failed + cancelled
    style = (jobs[0].settings or {}).get("bar_style", config.DEFAULT_BAR_STYLE)
    head = "📚 <b>Lote terminado</b>" if final else "📚 <b>Lote en marcha</b>"
    lines = [f"{head} · {n} archivos", "",
             f"{bar(100 * finished / n, style=style)} <b>{finished}/{n}</b>",
             f"✅ {ok} listos  ·  ⏳ {queued} en cola  ·  ❌ {failed} fallaron  ·  🚫 {cancelled} cancelados"]
    running = next((j for j in jobs if j.status == "running"), None)
    if running is not None and not final:
        raw = (running.progress.title or running.progress.name or running.orig_name or running.url or "…")[:60]
        lines += ["", f"▶️ <b>Ahora:</b> {file_emoji(raw)} <code>{esc(raw)}</code>"]
    if final and ok >= 2:
        lines += ["", "📄 Te envío abajo un archivo .txt con todos los enlaces."]
    if final:
        return "\n".join(lines), kb_after()
    rows = [[_b("📋 Ver cola", "menu:queue")]]
    if queued:
        rows[0].append(_b("🧹 Cancelar la cola", "cq"))
    return "\n".join(lines), rows


def pending_text(recs: list) -> str:
    if not recs:
        return ("💾 <b>Sin archivos pendientes</b>\nNo hay subidas fallidas que reintentar. Cuando una subida "
                f"falle, el archivo se conserva {config.RETAIN_HOURS:g} h aquí.")
    lines = ["💾 <b>Archivos pendientes de subir</b>", ""]
    now = time.time()
    for r in recs:
        left = max(0.0, float(r.get("until") or 0) - now)
        lines.append(f"<code>{esc(r.get('id', ''))}</code> · {esc(str(r.get('orig', ''))[:60])}\n"
                     f"    📦 {fmt_size(r.get('size'))}  ·  ⏳ caduca en {fmt_dur(left)}")
        if r.get("error"):
            lines.append(f"    ❗ <i>{esc(str(r['error'])[:120])}</i>")
        else:
            lines.append("    ❗ <i>La subida se interrumpió</i>")
    lines += ["", "Toca 🔄 para subirlo otra vez o 🗑 para borrarlo."]
    return "\n".join(lines)


def history_text(entries: list) -> str:
    if not entries:
        return "🕘 <b>Historial</b>\nAún no has subido nada."
    lines = ["🕘 <b>Tus últimas subidas</b>", ""]
    for e in entries:
        lines.append(
            f"📄 <code>{esc(e.get('name', ''))}</code>\n"
            f"    {fmt_size(e.get('size'))} · {fmt_date(e.get('ts'))} · {esc(e.get('source', ''))}\n"
            f"    <code>{esc(e.get('url', ''))}</code>"
        )
    return "\n".join(lines)[:3900]


def settings_text(s: dict) -> str:
    q = "la mejor disponible" if s.get("quality") == "best" else f"hasta {s.get('quality')}p"
    full, empty, _, name = BAR_STYLES.get(s.get("bar_style"), BAR_STYLES["classic"])
    return (
        "⚙️ <b>Ajustes</b>\n\n"
        f"🎭 <b>Disfraz de sticker:</b> {'activado' if s.get('disguise', True) else 'desactivado'}\n"
        f"🔔 <b>Aviso al terminar:</b> {'activado' if s.get('notify_done', True) else 'desactivado'}\n"
        f"🎨 <b>Barra de progreso:</b> {full * 3}{empty * 2} {name}\n"
        f"🎬 <b>Calidad de video:</b> {q}\n\n"
        "<i>El disfraz renombra el archivo como sticker al subirlo. El aviso envía un mensaje nuevo con el "
        "resultado (Telegram solo avisa con sonido los mensajes nuevos, no las ediciones). La calidad se "
        "aplica a /video y /dl con plataformas.</i>"
    )


def status_text(i: dict) -> str:
    lines = [
        "📊 <b>Estado del sistema</b>",
        "",
        f"🟢 <b>En línea desde hace</b> {fmt_dur(i['uptime'])}",
        f"🔐 <b>Sesión toDus:</b> {'OK' if i['todus_ok'] else '⚠️ sin login'}",
        f"🧠 <b>RAM del bot:</b> {fmt_size(i['rss']) if i['rss'] else 'n/d'}",
        f"💽 <b>Disco libre:</b> {fmt_size(i['disk_free'])} de {fmt_size(i['disk_total'])}",
        f"📋 <b>Cola:</b> {i['pending']} en espera · {'1 en curso' if i['running'] else 'libre'}",
        "",
        f"📦 <b>Límite por archivo:</b> {i['limit']}",
        f"⬆️ <b>Modo de subida:</b> {i['upload_mode']}"
        f"{' (streaming disponible)' if i['can_stream'] else ''}",
        f"🎞 <b>ffmpeg:</b> {'sí' if i['ffmpeg'] else 'no'}  ·  "
        f"<b>JS (Deno/Node):</b> {esc(i['js'] or 'no')}",
        f"🗑 <b>Borrado remoto en toDus:</b> {'sí' if i['remote_delete'] else 'no disponible'}",
        f"💬 <b>Borrado del mensaje de chat:</b> {('→ ' + esc(i['chat_delete'])) if i['chat_delete'] else 'desactivado (TODUS_CHAT_PHONE)'}",
        f"⚡ <b>cryptg (descargas rápidas):</b> {'sí' if i['cryptg'] else 'NO — Telegram irá lento; instala cryptg'}",
        "",
        f"<b>Versiones:</b> Python {esc(i['py'])} · Telethon {esc(i['v_telethon'])} · "
        f"yt-dlp {esc(i['v_ytdlp'])} · todus-sdk {esc(i['v_todus'])}",
    ]
    return "\n".join(lines)


def stats_text(s: dict, users: int) -> str:
    return (
        "📈 <b>Estadísticas</b>\n\n"
        f"✅ Subidas correctas: <b>{s.get('jobs_ok', 0)}</b>\n"
        f"❌ Fallidas: <b>{s.get('jobs_failed', 0)}</b>\n"
        f"🚫 Canceladas: <b>{s.get('jobs_cancelled', 0)}</b>\n"
        f"⬇️ Descargado: <b>{fmt_size(s.get('bytes_down', 0))}</b>\n"
        f"⬆️ Subido: <b>{fmt_size(s.get('bytes_up', 0))}</b>\n"
        f"👥 Usuarios extra autorizados: <b>{users}</b>"
    )
