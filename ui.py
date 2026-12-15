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


def kb_cancel(job_id: str, can_defer: bool = False):
    row = [_b("❌ Cancelar", f"c:{job_id}")]
    if can_defer:
        row.append(_b("⏳ Aplazar subida", f"df:{job_id}"))
    return [row]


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
        "• 📚 Mándame varios capítulos seguidos y los junto en un lote, con un .txt de enlaces al final\n"
        "• 📋 Cola, historial y ajustes por usuario\n\n"
        "Toca un botón o escribe /ayuda."
    )


def hint_text() -> str:
    return "Envíame un <b>enlace</b>, un <b>archivo</b>, o escribe /ayuda para ver los comandos."


def help_text(is_admin: bool) -> str:
    t = (
        "📖 <b>Ayuda</b>\n\n"
        "<b>Descargar</b>\n"
        "/descargar <code>enlace</code> — descarga y sube (detecta solo si es archivo o plataforma)\n"
        "/video <code>enlace</code> — video de una plataforma (calidad en /ajustes)\n"
        "/audio <code>enlace</code> — solo el audio\n"
        "/info <code>enlace</code> — datos del enlace sin descargar\n"
        "/sitios — qué sitios puedo descargar · /solicitar_sitio — pedir uno nuevo\n"
        "También puedes pegar un enlace sin comando y elegir con botones.\n\n"
        "<b>Archivos de Telegram</b>\n"
        "Reenvía o envía un archivo, video o audio y se sube solo.\n\n"
        "<b>Control</b>\n"
        "/cola — cola de trabajos · /cancelar — cancelar\n"
        "/pendientes — subidas que fallaron · /reintentar — reintentar · /descartar — descartar\n"
        "/pausar — pausar la cola · /reanudar — reanudarla\n"
        "/historial — historial por serie · /enlaces — exportar por serie, todos o sueltos · /stats — tus estadísticas · /ajustes — ajustes\n"
        "/estado — estado del sistema · /ping — latencia · /sugerencia — enviar una idea al administrador\n"
    )
    if is_admin:
        t += (
            "\n<b>Administración</b>\n"
            "/allow <code>id</code> — dar acceso · /deny <code>id</code> — quitar acceso · /users — usuarios\n"
            "/cleanup — limpiar temporales · /speedtest — red · /cpu — CPU · /tgspeed — descarga de Telegram · "
            "/todustest — subida a toDus · /backup — copia de seguridad · "
            "/limpiar_todus — borrar mensajes de toDus que quedaron sin borrar\n"
        )
    t += (
        "\n💡 <i>También funcionan los nombres en inglés (/queue, /cancel, /settings…). Con el disfraz activo, el "
        "archivo se sube como sticker; en un lote, al final te envío un script que devuelve cada archivo a su "
        "nombre original.</i>"
    )
    return t


def sites_text(n_sites: int) -> str:
    plus = f"+{n_sites} sitios" if n_sites else "cientos de sitios"
    return (
        "🌐 <b>Qué puedo descargar</b>\n\n"
        "📨 Archivos que me envías por Telegram\n"
        "🔗 Enlaces directos a un archivo (.mp4, .zip, .apk, .pdf…)\n"
        "📦 MediaFire <i>(pega el enlace de la página del archivo; en prueba)</i>\n"
        "📦 Dropbox y GitHub <i>(los convierto a descarga directa)</i>\n"
        "📦 Google Drive <i>(archivos públicos; en prueba)</i>\n"
        f"▶️ YouTube y {plus} con yt-dlp <i>(YouTube puede pedir cookies según el servidor)</i>\n\n"
        "🚫 Google Play y App Store: no ofrecen descarga del archivo\n\n"
        "¿Falta uno? Escribe <code>/solicitar_sitio nombre o enlace</code>."
    )


def personal_stats_text(u: dict, week_n: int, week_bytes: int) -> str:
    ok, failed = u.get("jobs_ok", 0), u.get("jobs_failed", 0)
    rate = f" ({100 * ok / (ok + failed):.0f}% sin fallos)" if ok + failed else ""
    since = f"\n📅 Usas el bot desde el <b>{datetime.fromtimestamp(u['since']).strftime('%d/%m/%Y')}</b>" if u.get("since") else ""
    return (
        "📈 <b>Tus estadísticas</b>\n\n"
        f"✅ Subidas correctas: <b>{ok}</b>{rate}\n"
        f"❌ Fallidas: <b>{failed}</b> · 🚫 Canceladas: <b>{u.get('jobs_cancelled', 0)}</b>\n"
        f"⬆️ Subido en total: <b>{fmt_size(u.get('bytes_up', 0))}</b>\n"
        f"⬇️ Descargado en total: <b>{fmt_size(u.get('bytes_down', 0))}</b>\n"
        f"🗓 Últimos 7 días: <b>{week_n}</b> subidas · <b>{fmt_size(week_bytes)}</b>{since}"
    )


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
    "overlap": "⬇️⬆️ Descargando y subiendo a la vez",
}


def _steps_line(phase: str) -> str:
    if phase == "overlap":
        return "▶️ Descarga  ➜  ▶️ Subida"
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
            if upload_is_slow(job):
                lines.append("🐢 <i>toDus va muy lento y falta mucho. Puedes aplazar la subida: el archivo se conserva "
                             "y la reintentas con /reintentar cuando mejore.</i>")
        lines += ["", _steps_line(p.phase), f"<i>Trabajo #{job.id}</i>"]
        return "\n".join(lines), ui_cancel(job)

    if job.status == "cancelled":
        return f"🚫 <b>Cancelado</b>\n{label}", kb_after()
    if job.announced:  # el resultado completo llegó en un mensaje nuevo: aquí solo un resumen
        return _compact_text(job, label), kb_after()
    return final_message(job)


SLOW_UPLOAD_BPS = 100 * 1024  # por debajo de esto, y con más de 20 min por delante, se avisa y se ofrece aplazar
SLOW_UPLOAD_ETA = 20 * 60


def upload_is_slow(job) -> bool:
    p = job.progress
    return bool(job.status == "running" and p.phase == "uploading" and p.speed and p.speed < SLOW_UPLOAD_BPS
                and p.eta and p.eta > SLOW_UPLOAD_ETA)


def ui_cancel(job):
    return kb_cancel(job.id, can_defer=upload_is_slow(job))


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
        _dn = str(r.get("url", "")).split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        lines += ["", f"💡 <i>1DM lo guarda como</i> <code>{esc(_dn)}</code>",
                  f"<i>Renómbralo a</i> <code>{esc(orig)}</code>"]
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


QUEUE_PAGE = 8  # trabajos por página en /cola


def queue_pages(jobs: list) -> int:
    return max(1, -(-len(jobs) // QUEUE_PAGE))


def queue_text(jobs: list, show_owner: bool, page: int = 0, paused: bool = False) -> str:
    if not jobs:
        return "📋 <b>Cola vacía</b>\nNo hay trabajos en curso."
    pages = queue_pages(jobs)
    page = max(0, min(page, pages - 1))
    waiting = sum(1 for j in jobs if j.status == "queued")
    head = f"📋 <b>Cola de trabajos</b> · {len(jobs)} ({waiting} esperando)"
    if paused:
        head += "\n⏸ <b>En pausa:</b> el trabajo en curso termina y no arranca otro hasta que reanudes."
    if pages > 1:
        head += f"\n<i>Página {page + 1} de {pages}</i>"
    lines = [head, ""]
    for i in range(page * QUEUE_PAGE, min(len(jobs), (page + 1) * QUEUE_PAGE)):
        j = jobs[i]
        state = "▶️ en curso" if j.status == "running" else f"⏳ {i + 1}"
        owner = f" · 👤 {j.user_id}" if show_owner else ""
        lines.append(f"{state}{owner}\n    {file_emoji(j.label)} {esc(j.label[:70])}")
    return "\n".join(lines)


def kb_queue(jobs: list, page: int = 0, paused: bool = False):
    pages = queue_pages(jobs)
    page = max(0, min(page, pages - 1))
    first_queued, seen = set(), set()
    for j in jobs:  # el primero en espera de cada usuario no puede subir más
        if j.status == "queued" and j.user_id not in seen:
            seen.add(j.user_id)
            first_queued.add(j.id)
    cancel_btns, up_btns = [], []
    for i in range(page * QUEUE_PAGE, min(len(jobs), (page + 1) * QUEUE_PAGE)):
        j = jobs[i]
        cancel_btns.append(_b(f"❌ {i + 1}", f"qc:{j.id}:{page}"))  # cancela ese trabajo y refresca la lista
        if j.status == "queued" and j.id not in first_queued:
            up_btns.append(_b(f"⏫ {i + 1}", f"qu:{j.id}:{page}"))  # lo sube al principio de la cola
    rows = [cancel_btns[k:k + 4] for k in range(0, len(cancel_btns), 4)]
    rows += [up_btns[k:k + 4] for k in range(0, len(up_btns), 4)]
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(_b("◀️", f"qp:{page - 1}"))
        nav.append(_b(f"{page + 1}/{pages}", "qp:%d" % page))
        if page < pages - 1:
            nav.append(_b("▶️", f"qp:{page + 1}"))
        rows.append(nav)
    bulk = []
    if any(j.status == "queued" for j in jobs):
        bulk.append(_b("🧹 Cancelar la cola", "cq"))
    bulk.append(_b("▶️ Reanudar" if paused else "⏸ Pausar", f"pq:{page}"))
    rows.append(bulk)
    rows.append([_b("🏠 Menú", "menu:start")])
    return rows


def dup_text(entries: list) -> str:
    """entries: [(nombre, {'where': 'queue'|'done', 'ts': ..., 'url': ...})]"""
    n = len(entries)
    title = "Este archivo ya está subido" if n == 1 else f"{n} archivos ya estaban subidos"
    lines = [f"♻️ <b>{title}</b>", ""]
    for name, d in entries[:8]:
        when = "ya está en la cola" if d.get("where") == "queue" else f"subido hace {fmt_dur(time.time() - float(d.get('ts') or 0))}"
        lines.append(f"• {file_emoji(name)} <code>{esc(str(name)[:50])}</code>\n    <i>{when}</i>")
    if n > 8:
        lines.append(f"… y {n - 8} más")
    if n == 1 and entries[0][1].get("url"):
        lines += ["", "🔗 <b>Enlace anterior</b>", f"<code>{esc(entries[0][1]['url'])}</code>",
                  "<i>(si toDus ya lo borró, súbelo otra vez)</i>"]
    lines += ["", "¿Lo subo otra vez?"]
    return "\n".join(lines)


def kb_dup(gid: str, n: int):
    return [[_b(f"⬆️ Subir otra vez ({n})", f"dp:{gid}:up"), _b("🙅 Ignorar", f"dp:{gid}:ig")]]


def kb_resume():
    return [[_b("▶️ Reanudar", "pz"), _b("📋 Ver cola", "menu:queue")]]


def kb_batch_failed(kept: bool):
    if kept:
        return [[_b("💾 Pendientes", "menu:pending"), _b("🏠 Menú", "menu:start")]]
    return kb_after()


def batch_panel(jobs: list, final: bool = False, paused: bool = False, extra_ok: int = 0):
    """Panel único de un lote (serie): resume todos los trabajos sin un mensaje por cada uno."""
    n = len(jobs) + extra_ok
    ok = sum(1 for j in jobs if j.status == "done") + extra_ok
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
    if paused and not final:
        lines += ["", "⏸ <b>En pausa:</b> el actual termina y no arranca otro hasta que reanudes."]
    if final and ok >= 2:
        lines += ["", "📄 Te envío abajo un .txt con todos los enlaces y un script para renombrar."]
    if final:
        return "\n".join(lines), kb_after()
    rows = [[_b("📋 Ver cola", "menu:queue")]]
    if queued:
        rows[0].append(_b("🧹 Cancelar la cola", "cq"))
    rows.append([_b("▶️ Reanudar la cola" if paused else "⏸ Pausar la cola", "pz")])
    return "\n".join(lines), rows


def history_grouped_text(series: list, solo: list) -> str:
    """Historial agrupado por serie, con los capitulos que faltan, y los archivos sueltos aparte."""
    if not series and not solo:
        return "🕘 <b>Historial</b>\nAún no has subido nada."
    lines = ["🕘 <b>Tu historial, por serie</b>", ""]
    for name, es in series[:15]:
        eps = sorted(int(h.get("ep") or 0) for h in es)
        rng = f"{eps[0]}–{eps[-1]}" if len(eps) > 1 else str(eps[0])
        lines.append(f"📚 <b>{esc(name[:55])}</b> · {len(es)} cap. ({rng})")
        faltan = [n for n in range(eps[0], eps[-1] + 1) if n not in set(eps)]
        if faltan:
            lines.append(f"     ⚠️ faltan: {', '.join(str(m) for m in faltan[:12])}")
    if len(series) > 15:
        lines.append(f"… y {len(series) - 15} series más")
    if solo:
        lines += ["", f"📄 <b>Archivos sueltos: {len(solo)}</b>"]
        for h in solo[:6]:
            lines.append(f"• {file_emoji(h.get('name', ''))} <code>{esc(str(h.get('name', ''))[:52])}</code>")
        if len(solo) > 6:
            lines.append(f"… y {len(solo) - 6} más")
    lines += ["", "<i>Elige abajo qué exportar. /historial todo muestra la lista plana.</i>"]
    return "\n".join(lines)[:3900]


def export_text(series: list, solo: list) -> str:
    lines = ["📄 <b>Exportar enlaces</b>", "",
             f"📚 Series: <b>{len(series)}</b> · 📄 Sueltos: <b>{len(solo)}</b>", ""]
    for i, (name, es) in enumerate(series[:20], 1):
        lines.append(f"{i}. <b>{esc(name[:52])}</b> — {len(es)} cap.")
    if len(series) > 20:
        lines.append(f"… y {len(series) - 20} más (usa <code>/enlaces nombre</code>)")
    lines += ["", "<i>Por serie te envío el .txt y el script de renombrado. «Sueltos» muestra el nombre "
              "de cada archivo para que sepas qué es.</i>"]
    return "\n".join(lines)[:3900]


def kb_export(token: str, series: list, solo: list):
    rows, row = [], []
    for i, (name, es) in enumerate(series[:12]):
        row.append(_b(f"📚 {name[:14]} ({len(es)})", f"ex:{token}:{i}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    last = []
    if solo:
        last.append(_b(f"📄 Sueltos ({len(solo)})", f"ex:{token}:solo"))
    last.append(_b("📦 Todos", f"ex:{token}:all"))
    rows.append(last)
    rows.append([_b("🏠 Menú", "menu:start")])
    return rows


def solo_text(solo: list) -> str:
    """Archivos sueltos: nombre arriba y enlace debajo, para saber qué es cada uno."""
    if not solo:
        return "📄 No tienes archivos sueltos."
    lines = ["📄 <b>Archivos sueltos</b> (nombre y enlace)", ""]
    for h in solo[:12]:
        lines.append(f"{file_emoji(h.get('name', ''))} <code>{esc(str(h.get('name', ''))[:60])}</code>")
        lines.append(f"     <code>{esc(str(h.get('url', '')))}</code>")
    if len(solo) > 12:
        lines.append(f"… y {len(solo) - 12} más (van todos en el .txt)")
    return "\n".join(lines)[:3900]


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
        "aplica a /video y /descargar con plataformas.</i>"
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
        f"🗂 <b>Almacenamiento del bot:</b> temporales {fmt_size(i['storage']['tmp'])} · "
        f"conservados {fmt_size(i['storage']['retained'])} · datos y log {fmt_size(i['storage']['data'])}",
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
