"""Servicio de subida a toDus (síncrono: se ejecuta siempre en un hilo)."""
from __future__ import annotations

import inspect
import logging
import os
import threading
from pathlib import Path

import requests

import cpu_guard
from models import UserError

try:  # se instala con `pip install todus-sdk` pero se importa como `todus`
    from todus import ToDusClient2
except ImportError:  # pragma: no cover
    try:
        from todus_sdk import ToDusClient2  # type: ignore
    except ImportError:
        ToDusClient2 = None  # type: ignore

try:
    from todus import FileType
except ImportError:  # pragma: no cover
    FileType = None  # type: ignore

log = logging.getLogger("todus")

_PATH_PARAMS = {"file_path", "path", "filepath"}
_DELETE_METHODS = ("delete_file", "remove_file")  # nunca un "delete" genérico
MB = 1024 * 1024
_AUTH_ERRORS = ("TokenExpiredError", "AuthenticationError")  # de todus.errors


def _is_auth_error(e: BaseException) -> bool:
    """¿La sesión de toDus caducó? (se detecta por nombre para no depender de la versión de la librería)"""
    return any(c.__name__ in _AUTH_ERRORS for c in type(e).__mro__)


class UploadCancelled(Exception):
    pass


class TodusError(UserError):
    retryable = True  # False: error de configuración/tamaño; reintentar no sirve

    def __init__(self, msg: str = "", retryable: bool = True) -> None:
        super().__init__(msg)
        self.retryable = retryable


class ProgressFile:
    """
    Objeto tipo archivo para `requests`: se lee del disco por trozos (poca RAM),
    informa del progreso y permite cancelar a mitad de la subida.
    """

    def __init__(self, path, progress_cb=None, cancel=None, chunk=1024 * 1024):
        self._f = open(path, "rb")
        self._size = os.path.getsize(path)
        self._sent = 0
        self._cb = progress_cb
        self._cancel = cancel
        self._chunk = chunk

    def __len__(self):
        return self._size

    def read(self, size=-1):
        if self._cancel is not None and self._cancel.is_set():
            raise UploadCancelled()
        if size is None or size < 0:
            size = self._chunk
        data = self._f.read(size)
        self._sent += len(data)
        if self._cb:
            self._cb(self._sent, self._size)
        cpu_guard.throttle()
        return data

    def __iter__(self):
        while True:
            data = self.read(self._chunk)
            if not data:
                return
            yield data

    def tell(self):
        return self._f.tell()

    def seek(self, *a):
        return self._f.seek(*a)

    def close(self):
        self._f.close()


def _normalize_result(resp) -> tuple:
    """Devuelve (file_id, url) sea cual sea el formato que devuelva la librería."""
    if isinstance(resp, dict):
        url = str(resp.get("url") or resp.get("file_url") or "")
        file_id = str(resp.get("file_id") or resp.get("id") or url)
    elif isinstance(resp, (tuple, list)) and resp:
        url = str(resp[0])
        file_id = url
    else:
        url = str(resp or "")
        file_id = url
    if not url:
        raise TodusError("toDus no devolvió ninguna URL al subir el archivo.")
    return file_id, url


class TodusService:
    def __init__(self, phone, token, upload_mode="auto", stream_threshold_mb=64,
                 memory_max_mb=150, upload_timeout=900):
        self.phone = phone
        self.token = token
        self.upload_mode = upload_mode
        self.stream_threshold = stream_threshold_mb * MB
        self.memory_max = memory_max_mb * MB
        self.upload_timeout = upload_timeout
        self.client = None
        self.logged = False
        self.lock = threading.RLock()  # el cliente no se documenta como thread-safe

    # --- sesión -----------------------------------------------------------------
    def login(self) -> bool:
        if ToDusClient2 is None:
            log.error("Falta la librería de toDus: pip install todus-sdk")
            return False
        try:
            with self.lock:
                self.client = ToDusClient2(self.phone, self.token)
                res = self.client.login()
                logged = getattr(self.client, "logged", None)
                self.logged = bool(logged) if logged is not None else (res is not False)
        except Exception:
            log.exception("Falló el login en toDus")
            self.logged = False
            return False
        if self.logged:
            log.info("Conectado a toDus (phone=%s)", self.phone)
        else:
            log.warning("Login en toDus no confirmado. Regenera el token con get_token.py")
        return self.logged

    def _session_token(self):
        c = self.client
        return getattr(c, "_token", None) or getattr(c, "token", None)

    def can_stream(self) -> bool:
        return (
            self.client is not None
            and hasattr(self.client, "reserve_upload_url")
            and bool(self._session_token())
        )

    # --- borrado remoto -----------------------------------------------------------
    def _find_delete(self):
        if self.client is None:
            return None
        for meth in _DELETE_METHODS:
            fn = getattr(self.client, meth, None)
            if callable(fn):
                return meth, fn
        return None

    def remote_delete_supported(self) -> bool:
        return self._find_delete() is not None

    def delete_remote(self, file_id: str) -> bool:
        """Borra el archivo en toDus. Devuelve True si la llamada no dio error."""
        with self.lock:
            found = self._find_delete()
            if not found:
                log.warning("La librería de toDus no expone borrado remoto.")
                return False
            meth, fn = found
            try:
                fn(file_id)
                log.info("Borrado remoto vía %s", meth)
                return True
            except Exception as e:
                log.warning("%s falló: %s", meth, e)
                return False

    # --- subida ---------------------------------------------------------------
    def pick_mode(self, size: int) -> str:
        mode = self.upload_mode
        if mode == "stream":
            if not self.can_stream():
                raise TodusError(
                    "UPLOAD_MODE=stream, pero esta versión de la librería de toDus "
                    "no ofrece reserve_upload_url.",
                    retryable=False,
                )
            return "stream"
        if mode == "memory":
            mode = "memory"
        elif size <= self.stream_threshold:  # auto: archivos pequeños → ruta oficial
            mode = "memory"
        elif self.can_stream():
            return "stream"
        else:
            mode = "memory"
        if size > self.memory_max:
            raise TodusError(
                f"Este archivo ({size / MB:.0f} MB) no cabe en la RAM para subirlo con la "
                f"librería de toDus (límite configurado: {self.memory_max // MB} MB) y la "
                f"subida desde disco no está disponible en esta versión.",
                retryable=False,
            )
        return "memory"

    def upload(self, path: str, name: str, progress_cb=None, cancel=None) -> tuple:
        """Sube un archivo y devuelve (file_id, url). Bloqueante."""
        size = os.path.getsize(path)

        def attempt():
            if cancel is not None and cancel.is_set():
                raise UploadCancelled()
            mode = self.pick_mode(size)
            log.info("Subiendo %s (%.1f MB) en modo %s", name, size / MB, mode)
            if progress_cb:
                progress_cb(0, size)
            if mode == "stream":
                return self._upload_stream(path, name, size, progress_cb, cancel)
            return self._upload_memory(path, name, size, progress_cb, cancel)

        return self._with_relogin(attempt)

    def _with_relogin(self, fn):
        """Ejecuta fn con la sesión de toDus. Si la sesión caducó (TokenExpiredError…), vuelve a entrar
        y repite UNA vez. Sin esto, tras unas horas de inactividad todo falla hasta reiniciar el bot."""
        with self.lock:
            if self.client is None and not self.login():
                raise TodusError("No hay sesión en toDus (el login falló). Revisa TODUS_AUTH_TOKEN.")
            try:
                return fn()
            except Exception as e:
                if not _is_auth_error(e):
                    raise
                log.warning("La sesión de toDus caducó (%s); reconectando y repitiendo…", type(e).__name__)
                if not self.login():
                    raise TodusError("La sesión de toDus caducó y no se pudo reconectar. "
                                     "Revisa TODUS_AUTH_TOKEN.") from e
                return fn()

    def _upload_memory(self, path, name, size, progress_cb, cancel):
        fn = self.client.upload_file
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        first = next(iter(params), "")
        kwargs = {}
        for key in ("file_name", "filename"):
            if key in params and key != first:
                kwargs[key] = name
                break
        if "progress_callback" in params and progress_cb:
            def _lib_progress(sent, total=size):
                progress_cb(sent, total or size)
                cpu_guard.throttle()

            kwargs["progress_callback"] = _lib_progress
        if "timeout" in params and first != "timeout":
            kwargs["timeout"] = self.upload_timeout
        if first in _PATH_PARAMS:
            resp = fn(path, **kwargs)
        else:
            data = Path(path).read_bytes()
            args = [data] + ([FileType.FILE] if FileType is not None else [])
            resp = fn(*args, **kwargs)
        if cancel is not None and cancel.is_set():
            raise UploadCancelled()
        if progress_cb:
            progress_cb(size, size)
        return _normalize_result(resp)

    def _reserve(self, size, file_type, name):
        """Reserva la URL de subida. La firma cambia según la clase:
        ToDusClient2 -> (size, file_type, file_name) ; mixin base -> (token, size, file_type, file_name)."""
        fn = self.client.reserve_upload_url
        try:
            first = next(iter(inspect.signature(fn).parameters), "")
        except (TypeError, ValueError):
            first = ""
        if first == "token":
            return fn(self._session_token(), size, file_type, name)
        return fn(size, file_type, file_name=name)

    def _upload_stream(self, path, name, size, progress_cb, cancel):
        file_type = FileType.FILE if FileType is not None else 0
        up_url, down_url = self._reserve(size, file_type, name)
        # Mismas cabeceras que usa upload_file de la librería (sin Authorization: la URL ya viene firmada)
        headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(size),
        }
        sess = getattr(self.client, "session", None) or requests
        pf = ProgressFile(path, progress_cb, cancel)
        try:
            r = sess.put(up_url, data=pf, headers=headers, timeout=(30, self.upload_timeout))
        finally:
            pf.close()
        r.raise_for_status()
        return _normalize_result(down_url)

    # --- mensaje de chat (opcional) ---------------------------------------------
    def chat_supported(self) -> bool:
        c = self.client
        return c is not None and callable(getattr(c, "send_file_message", None)) \
            and callable(getattr(c, "delete_message", None))

    def send_chat(self, phone: str, url: str, name: str, size: int) -> str:
        """Envía el archivo como mensaje a `phone` y devuelve el id del mensaje."""
        ft = FileType.FILE if FileType is not None else 0
        return self._with_relogin(lambda: self.client.send_file_message(phone, url, ft, "", name, size))

    def delete_chat(self, phone: str, msg_id: str) -> None:
        self._with_relogin(lambda: self.client.delete_message(phone, msg_id))
