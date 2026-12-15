"""Descarga de enlaces: archivos directos (requests) y plataformas (yt-dlp)."""
from __future__ import annotations

import base64
import html as _html
import importlib.util
import ipaddress
import logging
import mimetypes
import os
import re
import shutil
import socket
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests

import cpu_guard
from models import JobCancelled, Progress, UserError

log = logging.getLogger("fetch")

MB = 1024 * 1024
MAX_REDIRECTS = 6
CHUNK = 256 * 1024
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36"
)
HEADERS = {"User-Agent": UA, "Accept": "*/*", "Accept-Encoding": "identity"}

URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.I)
_TRAIL = ".,;:!?)]}»”’"


class NotDirect(UserError):
    """El enlace no apunta a un archivo, sino a una página web."""


@dataclass
class Downloaded:
    path: str
    name: str
    size: int


# ---------------------------------------------------------------------------
# Utilidades de URL
# ---------------------------------------------------------------------------
def extract_urls(text: str) -> list:
    out: list = []
    for m in URL_RE.finditer(text or ""):
        url = m.group(0).rstrip(_TRAIL)
        if url not in out:
            out.append(url)
    return out


VIDEO_HOSTS = (
    "youtube.com", "youtu.be", "youtube-nocookie.com", "tiktok.com", "instagram.com",
    "facebook.com", "fb.watch", "twitter.com", "x.com", "vimeo.com", "dailymotion.com",
    "dai.ly", "soundcloud.com", "twitch.tv", "reddit.com", "v.redd.it", "bilibili.com",
    "streamable.com", "pinterest.com", "ok.ru", "vk.com",
)
FILE_EXTS = {
    ".apk", ".xapk", ".apks", ".zip", ".rar", ".7z", ".tar", ".gz", ".iso", ".exe", ".msi",
    ".dmg", ".deb", ".rpm", ".pdf", ".epub", ".doc", ".docx", ".xls", ".xlsx", ".ppt",
    ".pptx", ".txt", ".csv", ".bin", ".mp4", ".mkv", ".avi", ".mov", ".webm", ".mp3",
    ".flac", ".wav", ".m4a", ".ogg", ".jpg", ".jpeg", ".png", ".gif", ".webp",
}


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def is_video_platform(url: str) -> bool:
    h = host_of(url)
    return any(h == d or h.endswith("." + d) for d in VIDEO_HOSTS)


def looks_like_file(url: str) -> bool:
    ext = os.path.splitext(unquote(urlparse(url).path))[1].lower()
    return ext in FILE_EXTS


def _is_host(url: str, domain: str) -> bool:
    h = host_of(url)
    return h == domain or h.endswith("." + domain)


def _origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}/"


def store_page_error(url: str):
    """Mensaje si el enlace es una página de tienda de apps (no hay archivo que descargar)."""
    h, path = host_of(url), urlparse(url).path
    if h == "play.google.com" and path.startswith("/store"):
        return ("Ese enlace es una página de Google Play: la tienda no ofrece un enlace de descarga del APK. "
                "Envía el enlace de descarga directa de un archivo .apk de otra fuente, o el archivo por Telegram.")
    if h == "apps.apple.com":
        return "Las apps de la App Store no se pueden descargar desde un enlace."
    return None


def normalize_url(url: str) -> str:
    """Convierte enlaces de «página» de algunos servicios en su enlace de descarga directa."""
    p = urlparse(url)
    h = host_of(url)
    if _is_host(url, "dropbox.com") and not h.startswith("dl."):
        q = [kv for kv in p.query.split("&") if kv and not kv.startswith("dl=")]
        return p._replace(query="&".join(q + ["dl=1"])).geturl()
    if h == "github.com":
        m = re.match(r"^/([^/]+)/([^/]+)/blob/(.+)$", p.path)
        if m:
            return f"https://raw.githubusercontent.com/{m.group(1)}/{m.group(2)}/{m.group(3)}"
    if h == "drive.google.com":
        m = re.match(r"^/file/d/([\w-]+)", p.path)
        fid = m.group(1) if m else (parse_qs(p.query).get("id") or [""])[0]
        if fid and (m or p.path in ("/uc", "/open")):
            return f"https://drive.usercontent.google.com/download?id={fid}&export=download&confirm=t"
    return url


def check_public_url(url: str, allow_private: bool = False) -> None:
    """Rechaza esquemas raros y direcciones internas (protección SSRF)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise UserError("El enlace debe empezar por http:// o https://")
    if allow_private:
        return
    port = p.port or (443 if p.scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(p.hostname, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as e:
        raise UserError(f"No pude resolver el dominio «{p.hostname}».") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if not ip.is_global:
            raise UserError("Por seguridad, no se permiten enlaces a direcciones internas o privadas.")


# --- series -------------------------------------------------------------------
_SER_EP = (
    re.compile(r"\bS(\d{1,2})\s*E(\d{1,3})", re.I),
    re.compile(r"\b(\d{1,2})x(\d{1,3})\b", re.I),
    re.compile(r"\b(?:cap[ií]tulo|cap|episodio|ep)\s*\.?\s*(\d{1,3})", re.I),
    re.compile(r"\s[-–—]\s*(\d{1,3})(?!\d)"),
)


def series_of(name: str) -> tuple:
    """(serie, episodio|None) deducidos del nombre del archivo.
    'Kami no Tou - 01 [X].mp4' -> ('Kami no Tou', 1); 'S02E05' -> ('… T02', 5).
    Si no hay numero reconocible, la serie es el nombre completo y el episodio None."""
    stem = os.path.splitext(os.path.basename(name or ""))[0]
    stem = re.sub(r"\s+", " ", stem.replace("_", " ")).strip()   # los lanzamientos usan '_' de separador
    best = None
    for pat in _SER_EP:
        m = pat.search(stem)
        if not m:
            continue
        if m.lastindex and m.lastindex >= 2:
            season, ep = int(m.group(1)), int(m.group(2))
        else:
            season, ep = None, int(m.group(1))
        if best is None or m.start() < best[0]:
            best = (m.start(), ep, season)
    if best is None:
        return (re.sub(r"\s+", " ", stem).strip() or "sin nombre"), None
    serie = re.sub(r"[\s\-–—_.:]+$", "", stem[:best[0]])
    serie = re.sub(r"\s+", " ", serie).strip()
    if not serie:
        serie = re.sub(r"\s+", " ", stem).strip() or "sin nombre"
    if best[2]:
        serie = f"{serie} T{best[2]:02d}"
    return serie, best[1]


def safe_filename(name: str) -> str:
    name = os.path.basename((name or "").replace("\\", "/"))
    name = re.sub(r"[^\w.\- ()\[\]]", "_", name).strip(" .")
    if len(name) > 120:
        stem, ext = os.path.splitext(name)
        name = stem[: 120 - len(ext)] + ext
    return name or "archivo"


def unique_path(directory, name: str) -> Path:
    d = Path(directory)
    p = d / name
    n = 1
    stem, ext = os.path.splitext(name)
    while p.exists():
        p = d / f"{stem}_{n}{ext}"
        n += 1
    return p


def ensure_space(directory, needed: int, min_free_mb: int) -> None:
    free = shutil.disk_usage(directory).free
    if free < needed + min_free_mb * MB:
        raise UserError(
            f"No hay espacio suficiente en el servidor: se necesitan "
            f"{needed / MB:.0f} MB y quedan {max(free - min_free_mb * MB, 0) / MB:.0f} MB libres."
        )


# ---------------------------------------------------------------------------
# Enlaces directos
# ---------------------------------------------------------------------------
def _open(url: str, sess, allow_private: bool, extra_headers=None):
    cur = url
    hdrs = dict(HEADERS, **(extra_headers or {}))
    for _ in range(MAX_REDIRECTS + 1):
        check_public_url(cur, allow_private)
        try:
            r = sess.get(cur, headers=hdrs, stream=True, allow_redirects=False, timeout=(15, 30))
        except requests.exceptions.RequestException as e:
            raise UserError(f"No pude conectar con el servidor ({type(e).__name__}).") from e
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            cur = urljoin(cur, r.headers["Location"])
            r.close()
            continue
        return r, cur
    raise UserError("El enlace tiene demasiadas redirecciones.")


# ---------------------------------------------------------------------------
# MediaFire: sus enlaces de descarga directa caducan y suelen servir solo a la IP que los pidió.
# Se abre la página del archivo desde el propio servidor y se saca de ahí un enlace nuevo.
# ---------------------------------------------------------------------------
_MF_DIRECT_RE = re.compile(r"https?://download\d*\.mediafire\.com/[^\s\"'<>]+", re.I)
_MF_SCRAMBLED_RE = re.compile(r"data-scrambled-url\s*=\s*[\"']([^\"']+)[\"']", re.I)
_MF_GONE_RE = re.compile(r"invalid or deleted file|file (?:has been|was) (?:removed|deleted)|"
                         r"the key you provided .{0,40}invalid", re.I)


def mediafire_page_url(url: str):
    """Página del archivo a partir de un enlace de MediaFire (página o descarga directa)."""
    h = host_of(url)
    parts = [x for x in urlparse(url).path.split("/") if x]
    if h.startswith("download") and h.endswith(".mediafire.com") and len(parts) >= 3:
        return f"https://www.mediafire.com/file/{parts[1]}/{parts[2]}/file"  # /<token>/<quickkey>/<nombre>
    if _is_host(url, "mediafire.com") and len(parts) >= 2 and parts[0] in ("file", "file_premium", "view", "download"):
        key = parts[1]
        name = parts[2] if len(parts) > 2 and parts[2] != "file" else ""
        return f"https://www.mediafire.com/file/{key}/{name}/file" if name else f"https://www.mediafire.com/file/{key}/file"
    return None


def resolve_mediafire(url: str, sess) -> str:
    page = mediafire_page_url(url)
    if not page:
        raise UserError("No reconozco ese enlace de MediaFire (las carpetas no se pueden descargar).")
    hdrs = dict(HEADERS, Accept="text/html,application/xhtml+xml,*/*;q=0.8", **{"Accept-Language": "en-US,en;q=0.9"})
    try:
        r = sess.get(page, headers=hdrs, timeout=(15, 30), stream=True)
    except requests.exceptions.RequestException as e:
        raise UserError(f"No pude abrir la página de MediaFire ({type(e).__name__}).") from e
    try:
        if r.status_code >= 400:
            raise UserError(f"MediaFire respondió HTTP {r.status_code} al abrir la página del archivo.")
        if not _is_host(r.url, "mediafire.com"):
            raise UserError("MediaFire me redirigió a otro sitio; no continúo.")
        body = b""
        for chunk in r.iter_content(65536):
            body += chunk
            if len(body) > 2 * MB:
                break
    except requests.exceptions.RequestException as e:
        raise UserError(f"No pude leer la página de MediaFire ({type(e).__name__}).") from e
    finally:
        r.close()
    text = body.decode("utf-8", "replace")
    link = ""
    m = _MF_SCRAMBLED_RE.search(text)
    if m:
        raw = m.group(1)
        try:
            link = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace").strip()
        except Exception:
            link = ""
    if not _MF_DIRECT_RE.fullmatch(link or ""):
        m2 = _MF_DIRECT_RE.search(_html.unescape(text))
        link = m2.group(0) if m2 else ""
    if not link:
        if _MF_GONE_RE.search(text):
            raise UserError("MediaFire dice que el archivo no existe o fue eliminado.")
        raise UserError("No encontré el enlace de descarga en la página de MediaFire "
                        "(puede pedir contraseña o verificación, o haber cambiado su formato).")
    return link


def _open_smart(url: str, sess, allow_private: bool):
    """_open + arreglos para enlaces problemáticos (tiendas, MediaFire, 403 por Referer)."""
    msg = store_page_error(url)
    if msg:
        raise UserError(msg)
    url = normalize_url(url)
    mf = _is_host(url, "mediafire.com")
    if mf and not host_of(url).startswith("download"):
        url = resolve_mediafire(url, sess)  # enlace de página -> enlace directo nuevo
    r, final = _open(url, sess, allow_private)
    if r.status_code in (401, 403):
        r.close()
        r, final = _open(url, sess, allow_private, {"Referer": _origin(url)})
        if r.status_code in (401, 403) and mf:
            r.close()
            fresh = resolve_mediafire(url, sess)
            if fresh != url:
                r, final = _open(fresh, sess, allow_private, {"Referer": "https://www.mediafire.com/"})
    return r, final


def _filename_from(cd: str, url: str, ctype: str) -> str:
    name = ""
    m = re.search(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", cd or "", re.I)
    if m:
        name = unquote(m.group(1).strip().strip('"'))
    if not name:
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd or "", re.I)
        if m:
            name = unquote(m.group(1).strip())
    if not name:
        name = unquote(os.path.basename(urlparse(url).path))
    name = safe_filename(name)
    if not os.path.splitext(name)[1] and ctype:
        ext = mimetypes.guess_extension(ctype) or ""
        name += ext
    return name


def _describe(r, final_url: str) -> dict:
    ctype = r.headers.get("Content-Type", "").split(";")[0].strip().lower()
    cd = r.headers.get("Content-Disposition", "")
    code = r.status_code
    if code in (401, 403):
        raise UserError(
            f"El servidor rechazó la descarga (HTTP {code}). Muchos enlaces directos caducan o solo sirven a la IP "
            "que los generó. Envía el enlace de la página del archivo (no el de descarga directa)."
        )
    if code in (404, 410):
        raise UserError(f"El archivo ya no existe o el enlace caducó (HTTP {code}).")
    if code == 429:
        raise UserError("El sitio limitó las peticiones (HTTP 429). Espera unos minutos.")
    if code >= 400:
        raise UserError(f"El servidor respondió con el error HTTP {code}.")
    if ctype in ("text/html", "application/xhtml+xml") and "attachment" not in cd.lower():
        raise NotDirect("Ese enlace lleva a una página web, no a un archivo descargable.")
    try:
        size = int(r.headers.get("Content-Length") or 0)
    except ValueError:
        size = 0
    return {"name": _filename_from(cd, final_url, ctype), "size": size, "ctype": ctype}


def head_direct(url: str, allow_private: bool = False) -> dict:
    sess = requests.Session()
    r, final = _open_smart(url, sess, allow_private)
    try:
        return _describe(r, final)
    finally:
        r.close()


def _reopen_range(url: str, sess, allow_private: bool, offset: int):
    """Pide solo lo que falta (Range). Devuelve (respuesta, url_final, ¿reanudo de verdad?)."""
    r, final = _open(url, sess, allow_private, {"Range": f"bytes={offset}-"})
    if r.status_code == 206:
        return r, final, True
    if r.status_code >= 400:
        code = r.status_code
        r.close()
        raise UserError(f"El servidor respondió HTTP {code} al intentar reanudar la descarga.")
    return r, final, False


def download_direct(url, dest_dir, progress: Progress, cancel, max_bytes=0, min_free_mb=200,
                    allow_private=False, max_retries=0, pipe=None, on_start=None) -> Downloaded:
    # max_retries: si la conexion se corta a mitad, se pide el resto con Range (si el servidor lo admite).
    # pipe/on_start: avisan de lo que ya esta en disco para poder ir subiendolo a la vez.
    sess = requests.Session()
    r, final = _open_smart(url, sess, allow_private)
    try:
        d = _describe(r, final)
        total, name = d["size"], d["name"]
        if max_bytes and total and total > max_bytes:
            raise UserError(
                f"El archivo pesa {total / MB:.0f} MB y el límite configurado es {max_bytes / MB:.0f} MB."
            )
        Path(dest_dir).mkdir(parents=True, exist_ok=True)
        ensure_space(dest_dir, total, min_free_mb)
        path = unique_path(dest_dir, name)
        part = path.with_name(path.name + ".part")
        progress.set_phase("downloading", name=path.name)
        progress.update(0, total)
        if on_start is not None:
            on_start(name, total, str(part))
        done = 0
        last_check = 0
        attempt = 0
        try:
            while True:
                try:
                    with open(part, "ab" if done else "wb") as f:
                        for chunk in r.iter_content(CHUNK):
                            if cancel.is_set():
                                raise JobCancelled()
                            if not chunk:
                                continue
                            f.write(chunk)
                            done += len(chunk)
                            progress.update(done, total)
                            if pipe is not None:
                                f.flush()
                                pipe.mark(0, done)
                            cpu_guard.throttle()
                            if max_bytes and done > max_bytes:
                                raise UserError(f"La descarga superó el límite de {max_bytes / MB:.0f} MB.")
                            if done - last_check >= 16 * MB:  # tamaño desconocido: vigilar el disco
                                last_check = done
                                free = shutil.disk_usage(dest_dir).free
                                if free < min_free_mb * MB:
                                    raise UserError("Se agotó el espacio en disco del servidor.")
                    break
                except requests.exceptions.RequestException:
                    if cancel.is_set():
                        raise JobCancelled()
                    attempt += 1
                    if attempt > max_retries or not total or done == 0 or done >= total:
                        raise
                    log.warning("Descarga directa cortada en %d de %d bytes; reanudando (intento %d de %d)",
                                done, total, attempt, max_retries)
                    try:
                        r.close()
                    except Exception:
                        pass
                    r, final, resumed = _reopen_range(final, sess, allow_private, done)
                    if not resumed:
                        if pipe is not None:      # ya se estaba subiendo: no se puede reescribir el archivo
                            raise UserError("El servidor no admite reanudar la descarga (devolvió el archivo entero).")
                        done, last_check = 0, 0
                    progress.update(done, total)
            if total and done != total:
                raise UserError("La descarga quedó incompleta (el servidor cortó la conexión).")
            os.replace(part, path)
        except BaseException:
            try:
                os.remove(part)
            except OSError:
                pass
            raise
        return Downloaded(str(path), path.name, done)
    except requests.exceptions.RequestException as e:
        raise UserError(f"Se interrumpió la descarga ({type(e).__name__}).") from e
    finally:
        r.close()


# ---------------------------------------------------------------------------
# yt-dlp (YouTube y otras plataformas)
# ---------------------------------------------------------------------------
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_ffmpeg_cache = {}


def _ytdlp():
    try:
        import yt_dlp
    except ImportError as e:
        raise UserError("Falta instalar yt-dlp en el servidor (pip install yt-dlp).") from e
    return yt_dlp


def ffmpeg_path():
    if "p" not in _ffmpeg_cache:
        p = shutil.which("ffmpeg")
        if not p:
            try:
                import imageio_ffmpeg  # binario estático que viene dentro del paquete pip

                p = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                p = None
        _ffmpeg_cache["p"] = p
    return _ffmpeg_cache["p"]


def js_runtimes_opt() -> dict:
    """Runtimes de JavaScript disponibles, en el formato de yt-dlp. yt-dlp solo activa «deno» por defecto,
    así que hay que pasarle explícitamente node/bun si son los que hay."""
    out: dict = {}
    for name in ("deno", "node", "bun"):
        p = shutil.which(name)
        if p:
            out[name] = {"path": p}
    if "node" not in out:
        try:  # pip install nodejs-wheel-binaries (opcional) trae un node propio
            import nodejs_wheel

            p = Path(nodejs_wheel.__file__).resolve().parent / "bin" / "node"
            if p.is_file() and os.access(p, os.X_OK):
                out["node"] = {"path": str(p)}
        except Exception:
            pass
    return out


def js_runtime():
    return next(iter(js_runtimes_opt()), None)


def build_format(mode: str, quality: str, has_ffmpeg: bool) -> str:
    if mode == "audio":
        return "ba[ext=m4a]/ba/b"
    q = "" if quality == "best" else f"[height<={quality}]"
    if has_ffmpeg:
        return f"bv*{q}[ext=mp4]+ba[ext=m4a]/bv*{q}+ba/b{q}/b"
    # sin ffmpeg no se pueden unir pistas: solo formatos que ya vienen completos
    return f"b{q}[ext=mp4]/b{q}/b[ext=mp4]/b"


def map_ytdlp_error(msg: str) -> str:
    m = _ANSI.sub("", msg or "").strip()
    low = m.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return ("YouTube bloqueó la IP del servidor (muy común en hostings). Prueba con cookies "
                "(variable YTDLP_COOKIES) u otro enlace.")
    if "javascript runtime" in low or "js runtime" in low or "no supported javascript" in low:
        return "yt-dlp necesita Deno o Node.js instalado en el servidor para procesar YouTube."
    if "unsupported url" in low:
        return "Ese enlace no es compatible con ninguna plataforma conocida."
    if "private video" in low or "members-only" in low or "members only" in low:
        return "El video es privado o solo para miembros."
    if "video unavailable" in low or "has been removed" in low or "no longer available" in low:
        return "El video no está disponible (borrado o bloqueado en tu región)."
    if "requested format is not available" in low:
        return ("No hay un formato disponible con esa calidad. Prueba otra calidad en /settings "
                "o instala ffmpeg en el servidor.")
    if "larger than max-filesize" in low or "max-filesize" in low:
        return "El archivo supera el límite de tamaño configurado."
    if "http error 403" in low or "403" in low and "forbidden" in low:
        return "La plataforma rechazó la descarga (HTTP 403). Puede ser un bloqueo de IP."
    if "http error 429" in low or "too many requests" in low:
        return "La plataforma limitó las peticiones (HTTP 429). Espera unos minutos."
    short = m.replace("ERROR:", "").strip()
    return "No pude procesar el enlace: " + (short[:200] or "error desconocido")


def _base_opts(cookies: str) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
    }
    if cookies and os.path.exists(cookies):
        opts["cookiefile"] = cookies
    rts = js_runtimes_opt()
    if rts:
        opts["js_runtimes"] = rts
    if importlib.util.find_spec("yt_dlp_ejs") is None:
        opts["remote_components"] = ["ejs:github"]  # sin el paquete yt-dlp-ejs, bajar el solver de GitHub
    return opts


def probe_ytdlp(url: str, cookies: str = "") -> dict:
    msg = store_page_error(url)
    if msg:
        raise UserError(msg)
    yt = _ytdlp()
    opts = _base_opts(cookies)
    opts["skip_download"] = True
    try:
        with yt.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as e:
        raise UserError(map_ytdlp_error(str(e))) from e
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if len(entries) == 1:
            info = entries[0]
        else:
            raise UserError(
                f"Es una lista de reproducción ({len(entries)} elementos). "
                f"Envía el enlace de un video concreto."
            )
    if info.get("is_live"):
        raise UserError("Es una transmisión en vivo; no se puede descargar.")
    return {
        "kind": "platform",
        "title": info.get("title") or "Sin título",
        "duration": info.get("duration"),
        "uploader": info.get("uploader") or info.get("channel") or "",
        "source": info.get("extractor_key") or host_of(url),
        "size": info.get("filesize") or info.get("filesize_approx") or 0,
    }


def inspect_url(url: str, cookies: str = "", allow_private: bool = False) -> dict:
    """Datos del enlace sin descargarlo."""
    if is_video_platform(url):
        return probe_ytdlp(url, cookies)
    try:
        d = head_direct(url, allow_private)
        return {"kind": "direct", "title": d["name"], "size": d["size"], "source": host_of(url),
                "ctype": d["ctype"]}
    except NotDirect:
        return probe_ytdlp(url, cookies)


def download_ytdlp(url, dest_dir, mode, quality, progress: Progress, cancel, max_bytes=0,
                   cookies="", min_free_mb=200) -> Downloaded:
    msg = store_page_error(url)
    if msg:
        raise UserError(msg)
    yt = _ytdlp()
    Path(dest_dir).mkdir(parents=True, exist_ok=True)
    ensure_space(dest_dir, 0, min_free_mb)
    ff = ffmpeg_path()

    class _Cancelled(getattr(yt.utils, "DownloadCancelled", Exception)):
        pass

    def hook(d):
        if cancel.is_set():
            raise _Cancelled()
        status = d.get("status")
        info = d.get("info_dict") or {}
        if info.get("title"):
            progress.title = info["title"]
        if status == "downloading":
            if progress.phase != "downloading":
                progress.set_phase("downloading", name=progress.title or progress.name)
            total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
            progress.update(d.get("downloaded_bytes") or 0, total)
            cpu_guard.throttle()
        elif status == "finished":
            progress.set_phase("processing", name=progress.title or progress.name)

    opts = _base_opts(cookies)
    opts.update({
        "outtmpl": str(Path(dest_dir) / "%(title)s [%(id)s].%(ext)s"),
        "trim_file_name": 120,
        "format": build_format(mode, quality, bool(ff)),
        "progress_hooks": [hook],
        "merge_output_format": "mp4",
        "playlist_items": "1",
    })
    if ff:
        opts["ffmpeg_location"] = ff
    if max_bytes:
        opts["max_filesize"] = max_bytes
    if mode == "audio" and ff:
        opts["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]

    progress.set_phase("analyzing", name=url)
    path = None
    try:
        with yt.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            if info.get("_type") == "playlist":
                entries = [e for e in (info.get("entries") or []) if e]
                if entries:
                    info = entries[0]
            rd = info.get("requested_downloads") or []
            if rd:
                path = rd[0].get("filepath") or rd[0].get("_filename")
            if not path:
                path = ydl.prepare_filename(info)
    except _Cancelled as e:
        raise JobCancelled() from e
    except Exception as e:
        if cancel.is_set():
            raise JobCancelled() from e
        raise UserError(map_ytdlp_error(str(e))) from e

    if not path or not os.path.exists(path):
        files = [p for p in Path(dest_dir).iterdir() if p.is_file() and not p.name.endswith(".part")]
        if not files:
            raise UserError("La descarga terminó pero no encontré el archivo resultante.")
        path = str(max(files, key=lambda p: p.stat().st_mtime))
    return Downloaded(path, os.path.basename(path), os.path.getsize(path))
