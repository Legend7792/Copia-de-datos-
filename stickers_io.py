# Subida al bucket publico de toDus (stickers.todus.cu) y borrado por HTTP.
# Verificado en vivo: PUT/GET/DELETE anonimos funcionan. Solo persisten los objetos bajo
# el prefijo 'stickers/'; 'td/public', 'public' y 'media' se barren en segundos.
# No es una API oficial: puede cambiar o cerrarse, y cualquiera con la URL puede leer o borrar.
from __future__ import annotations
import logging
import os
import uuid
import requests
from todus_io import MB, ProgressFile, TodusError, UploadCancelled, UploadStalled

log = logging.getLogger("stickers")


class Stickers:
    def __init__(self, base, prefix, verify=True, timeout=900, min_bps=0, stall_sec=45):
        self.base = (base or "https://stickers.todus.cu").rstrip("/")
        self.prefix = (prefix or "stickers/public").strip("/")
        self.verify = bool(verify)
        self.timeout = int(timeout)
        self.min_bps = max(0, int(min_bps))
        self.stall_sec = max(5, int(stall_sec))

    def is_mine(self, u) -> bool:
        return str(u or "").startswith(self.base + "/")

    def key_for(self, name: str) -> str:
        return self.prefix + "/" + uuid.uuid4().hex + "/" + str(name)

    def exists(self, url: str) -> bool:
        try:
            r = requests.head(url, timeout=(10, 30))
            ok = r.status_code == 200
            r.close()
            return ok
        except Exception:
            return False

    def delete(self, url: str) -> bool:
        try:
            r = requests.delete(url, timeout=(10, 60))
            code = r.status_code
            r.close()
            return code in (200, 202, 204, 404)
        except Exception as e:
            log.warning("No se pudo borrar %s: %s", url, type(e).__name__)
            return False

    def upload(self, path, name, size, progress_cb=None, cancel=None, source=None) -> tuple:
        size = int(size)
        url = self.base + "/" + self.key_for(name)
        headers = {"Content-Type": "application/octet-stream", "Content-Length": str(size)}
        wait = (lambda need: source.wait(need, cancel)) if source is not None else None
        pf = ProgressFile(path, progress_cb, cancel, min_bps=self.min_bps, stall_sec=self.stall_sec,
                          size=size, wait=wait)
        log.info("Subiendo %s (%.1f MB) al bucket publico %s", name, size / MB, self.prefix)
        try:
            r = requests.put(url, data=pf, headers=headers, timeout=(30, self.timeout))
        except UploadCancelled:
            raise
        except UploadStalled as e:
            raise TodusError("El bucket publico se quedo a " + str(e) + "; se reintenta.", retryable=True) from e
        except Exception as e:
            if pf.watch.tripped:
                raise TodusError("El bucket publico se quedo a %.0f KB/s; se reintenta."
                                 % (pf.watch.speed / 1024), retryable=True) from e
            raise TodusError("No se pudo subir al bucket publico (" + type(e).__name__ + ").",
                             retryable=True) from e
        finally:
            pf.close()
        code = r.status_code
        r.close()
        if code not in (200, 201, 204):
            raise TodusError("El bucket publico respondio HTTP %d al subir." % code, retryable=code >= 500)
        if self.verify and not self.exists(url):
            raise TodusError("El bucket acepto la subida pero el objeto no aparece: ese prefijo se borra solo. "
                             "Usa STICKERS_PREFIX=stickers/public.", retryable=False)
        return url, url


class Router:
    # Envuelve TodusService: si el destino es 'stickers', sube al bucket publico.
    # Todo lo demas (login, sesion, chat) se delega tal cual al servicio original.
    def __init__(self, inner, stickers, dest="s3"):
        self.__dict__["_inner"] = inner
        self.__dict__["st"] = stickers
        self.__dict__["dest"] = "stickers" if str(dest).lower() == "stickers" else "s3"

    def __getattr__(self, k):
        if k.startswith("_"):
            raise AttributeError(k)
        return getattr(self.__dict__["_inner"], k)

    def set_dest(self, dest) -> None:
        self.__dict__["dest"] = "stickers" if str(dest).lower() == "stickers" else "s3"

    def can_stream(self) -> bool:
        return True if self.dest == "stickers" else self._inner.can_stream()

    def remote_delete_supported(self) -> bool:
        return True if self.dest == "stickers" else self._inner.remote_delete_supported()

    def upload(self, path, name, progress_cb=None, cancel=None):
        if self.dest == "stickers":
            return self.st.upload(path, name, os.path.getsize(path), progress_cb, cancel)
        return self._inner.upload(path, name, progress_cb, cancel)

    def upload_pipe(self, path, name, size, source, progress_cb=None, cancel=None):
        if self.dest == "stickers":
            return self.st.upload(path, name, size, progress_cb, cancel, source=source)
        return self._inner.upload_pipe(path, name, size, source, progress_cb, cancel)

    def delete_remote(self, file_id) -> bool:
        if self.st.is_mine(file_id):
            return self.st.delete(str(file_id))
        return self._inner.delete_remote(file_id)
