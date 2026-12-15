"""Configuración centralizada del bot (variables de entorno y archivo .env)."""
from __future__ import annotations

import logging
import logging.handlers
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_env() -> None:
    env_path = BASE_DIR / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env()


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "si", "sí", "on")


def _ids(name: str) -> list:
    out: list = []
    for part in os.environ.get(name, "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            n = int(part)
        except ValueError:
            continue
        if n not in out:
            out.append(n)
    return out


# --- Telegram (MTProto) -------------------------------------------------------
API_ID = _int("TELEGRAM_API_ID", 0)
API_HASH = os.environ.get("TELEGRAM_API_HASH", "").strip()
BOT_TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()

# --- Acceso -------------------------------------------------------------------
# Propietario por defecto: si no pones ALLOWED_USER_IDS / ADMIN_IDS en el .env, este ID
# (Lx) tiene acceso y es administrador.
DEFAULT_OWNER_ID = 1582310010
ALLOWED_USER_IDS = _ids("ALLOWED_USER_IDS") or [DEFAULT_OWNER_ID]
ADMIN_IDS = _ids("ADMIN_IDS") or ALLOWED_USER_IDS[:1]

# --- toDus --------------------------------------------------------------------
TODUS_PHONE = os.environ.get("TODUS_PHONE", "").strip()
TODUS_AUTH_TOKEN = os.environ.get("TODUS_AUTH_TOKEN", "").strip()
UPLOAD_MODE = os.environ.get("UPLOAD_MODE", "auto").strip().lower()  # auto|stream|memory
STREAM_THRESHOLD_MB = _int("STREAM_THRESHOLD_MB", 64)
MEMORY_UPLOAD_MAX_MB = _int("MEMORY_UPLOAD_MAX_MB", 150)
UPLOAD_TIMEOUT = _int("UPLOAD_TIMEOUT", 900)
TG_PARALLEL = max(1, min(64, _int("TG_PARALLEL", 1)))  # peticiones a la vez al descargar de Telegram (1 = como siempre)
UPLOAD_RETRIES = _int("UPLOAD_RETRIES", 2)          # reintentos automáticos si falla la subida
UPLOAD_RETRY_WAIT = _float("UPLOAD_RETRY_WAIT", 5.0)  # segundos de espera (se multiplica en cada reintento)
# Vigilante de subida: si toDus baja de esta velocidad durante UPLOAD_STALL_SEC segundos, se corta
# la subida y se reintenta con una conexion nueva (empieza de cero: toDus no admite reanudar).
UPLOAD_MIN_KBPS = _int("UPLOAD_MIN_KBPS", 150)      # KB/s minimos; 0 = apagado
UPLOAD_STALL_SEC = _int("UPLOAD_STALL_SEC", 45)     # segundos seguidos por debajo del minimo
# Descargar y subir A LA VEZ (el total pasa a ser la fase mas lenta, no la suma). Vale para Telegram y enlaces directos.
OVERLAP = _bool("OVERLAP", True)
OVERLAP_MIN_MB = _int("OVERLAP_MIN_MB", 16)         # tamano minimo para hacerlo
OVERLAP_START_MB = _int("OVERLAP_START_MB", 8)      # MB descargados antes de empezar a subir
# Reintento automatico de las subidas fallidas o aplazadas (sin volver a descargar).
AUTO_RETRY_MIN = _int("AUTO_RETRY_MIN", 20)         # minutos entre intentos; 0 = apagado
AUTO_RETRY_MAX = _int("AUTO_RETRY_MAX", 6)          # intentos automaticos por archivo
FLOOD_WAIT_MAX = _int("FLOOD_WAIT_MAX", 120)       # segundos de FloodWait de Telegram que se esperan solo
# Pausa automatica de la cola si la CPU media o el disco se acercan al limite del hosting.
CPU_PAUSE_PERCENT = _int("CPU_PAUSE_PERCENT", 0)   # % de un nucleo; 0 = apagado (pon 14 en Wispbyte)
DISK_PAUSE_MB = _int("DISK_PAUSE_MB", 0)           # pausar si el disco libre baja de esto; 0 = apagado
# Sonda de subida a toDus: pausa la cola si la ruta va mal. Cada sonda deja un archivo de prueba.
TODUS_PROBE_MIN = _int("TODUS_PROBE_MIN", 0)       # minutos entre sondas; 0 = apagado
TODUS_PROBE_MIN_KBPS = _int("TODUS_PROBE_MIN_KBPS", 300)
RESTART_NOTICE = _bool("RESTART_NOTICE", True)     # avisar al admin si el apagado anterior no fue limpio
YTDLP_AUTO_UPDATE = _bool("YTDLP_AUTO_UPDATE", False)  # actualizar yt-dlp al arrancar (gasta red/disco)
REGISTER_ADMIN_COMMANDS = _bool("REGISTER_ADMIN_COMMANDS", True)  # registrar publicos + admin en Telegram
DOWNLOAD_RETRIES = _int("DOWNLOAD_RETRIES", 2)     # reanudar con Range si un enlace directo se corta
RESULT_THUMB = _bool("RESULT_THUMB", True)         # miniatura del video en la tarjeta de resultado

# Destino de subida: s3 = ruta oficial con sesion; stickers = bucket publico (sin sesion).
UPLOAD_DEST = os.environ.get("UPLOAD_DEST", "s3").strip().lower()
STICKERS_BASE = os.environ.get("STICKERS_BASE", "https://stickers.todus.cu").strip().rstrip("/")
# OJO: solo el prefijo 'stickers/...' persiste. 'td/public', 'public' y 'media' se barren en segundos.
STICKERS_PREFIX = os.environ.get("STICKERS_PREFIX", "stickers/public").strip().strip("/")
STICKERS_VERIFY = _bool("STICKERS_VERIFY", True)          # HEAD tras subir: evita dar enlaces muertos
STICKERS_DELETE_HOURS = _float("STICKERS_DELETE_HOURS", 24.0)   # 0 = no borrar nunca
STICKERS_PURGE_EVERY = _int("STICKERS_PURGE_EVERY", 120)   # segundos entre pasadas del vigilante
# Si la subida falla (o el bot se cae subiendo), el archivo ya descargado se conserva este tiempo para
# reintentar sin descargarlo otra vez. 0 = no conservar. Se borra solo al subir bien, al cancelar o al caducar.
RETAIN_HOURS = _float("RETAIN_HOURS", 12.0)
RETAIN_MAX_MB = _int("RETAIN_MAX_MB", 500)           # tope total de disco para archivos conservados
STICKER_AUTO_DELETE = _bool("STICKER_AUTO_DELETE", True)
STICKER_DELETE_HOURS = _float("STICKER_DELETE_HOURS", 0.5)
# Si pones un número de toDus aquí, el bot envía el archivo como mensaje a ese número y lo borra
# pasadas STICKER_DELETE_HOURS horas. Vacío = desactivado.
TODUS_CHAT_PHONE = os.environ.get("TODUS_CHAT_PHONE", "").strip()

# --- Límites y rendimiento ----------------------------------------------------
MAX_FILE_MB = _int("MAX_FILE_MB", 0)            # 0 = sin límite propio
MIN_FREE_MB = _int("MIN_FREE_MB", 200)          # espacio libre que se respeta en disco
PROGRESS_INTERVAL = _float("PROGRESS_INTERVAL", 3.0)
MAX_PENDING_PER_USER = _int("MAX_PENDING_PER_USER", 100)  # series largas: muchos capítulos en cola
MAX_QUEUE = _int("MAX_QUEUE", 300)
MAX_LINKS_PER_MESSAGE = _int("MAX_LINKS_PER_MESSAGE", 100)  # enlaces que se aceptan de una vez

# --- Enlaces ------------------------------------------------------------------
YTDLP_COOKIES = os.environ.get("YTDLP_COOKIES", "").strip()
ALLOW_PRIVATE_URLS = _bool("ALLOW_PRIVATE_URLS", False)
DEFAULT_QUALITY = os.environ.get("DEFAULT_QUALITY", "720").strip()
QUALITIES = ("360", "480", "720", "1080", "best")
BAR_STYLES = ("blocks", "classic", "emoji")  # estilos de la barra de progreso (se eligen en /settings)
DEFAULT_BAR_STYLE = "blocks"
if DEFAULT_QUALITY not in QUALITIES:
    DEFAULT_QUALITY = "720"

# --- Rutas --------------------------------------------------------------------
DATA_DIR = Path(os.environ.get("DATA_DIR") or (BASE_DIR / "data"))
TMP_DIR = DATA_DIR / "tmp"
SESSION_PATH = DATA_DIR / "bot"       # Telethon añade ".session"
STORE_PATH = DATA_DIR / "store.json"


def validate() -> list:
    errs = []
    if not API_ID or not API_HASH:
        errs.append(
            "Faltan TELEGRAM_API_ID y TELEGRAM_API_HASH "
            "(se piden en https://my.telegram.org → API development tools)."
        )
    if not BOT_TOKEN:
        errs.append("Falta TELEGRAM_TOKEN (el token que te da @BotFather).")
    if not TODUS_PHONE or not TODUS_AUTH_TOKEN:
        errs.append("Faltan TODUS_PHONE y TODUS_AUTH_TOKEN.")
    if not ALLOWED_USER_IDS and not ADMIN_IDS:
        errs.append("Falta ALLOWED_USER_IDS (tu ID numérico de Telegram).")
    if UPLOAD_MODE not in ("auto", "stream", "memory"):
        errs.append("UPLOAD_MODE debe ser auto, stream o memory.")
    return errs


class _Redact(logging.Filter):
    """Oculta tokens en los logs, por si alguna librería los imprime."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            return True
        changed = False
        for secret in (BOT_TOKEN, TODUS_AUTH_TOKEN, API_HASH):
            if secret and secret in msg:
                msg = msg.replace(secret, "***")
                changed = True
        if changed:
            record.msg, record.args = msg, ()
        return True


def setup_logging() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)
    redact = _Redact()
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    sh.addFilter(redact)
    root.addHandler(sh)
    try:
        fh = logging.handlers.RotatingFileHandler(
            DATA_DIR / "bot.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        fh.addFilter(redact)
        root.addHandler(fh)
    except OSError:
        pass
    for noisy in ("telethon", "urllib3", "asyncio", "charset_normalizer"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
