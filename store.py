"""Persistencia en JSON: usuarios extra, ajustes, historial y estadísticas."""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

import config

log = logging.getLogger("store")

HISTORY_MAX = 200
_DEFAULT_STATS = {"jobs_ok": 0, "jobs_failed": 0, "jobs_cancelled": 0, "bytes_up": 0, "bytes_down": 0}


class Store:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self.data = {"users": [], "settings": {}, "history": [], "stats": dict(_DEFAULT_STATS), "pending": [],
                     "retained": [], "user_stats": {}, "queue": [], "meta": {}, "batches": {}, "purge": []}
        self._load()

    # --- disco ----------------------------------------------------------------
    def _load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, ValueError):
            log.warning("store.json ilegible; se empieza vacío (copia en .bad)")
            try:
                os.replace(self.path, self.path.with_suffix(".bad"))
            except OSError:
                pass
            return
        if isinstance(raw, dict):
            for key in self.data:
                if key in raw and isinstance(raw[key], type(self.data[key])):
                    self.data[key] = raw[key]
            for k, v in _DEFAULT_STATS.items():
                self.data["stats"].setdefault(k, v)

    def _save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("No se pudo guardar store.json: %s", e)

    # --- borrados pendientes (sobreviven a reinicios) -----------------------------
    def pending(self) -> list:
        with self._lock:
            return [dict(x) for x in self.data["pending"]]

    # --- cola en espera (sobrevive a reinicios) ---------------------------------
    def queue(self) -> list:
        with self._lock:
            return [dict(x) for x in self.data["queue"]]

    def set_queue(self, recs: list) -> None:
        with self._lock:
            if recs == self.data["queue"]:
                return
            self.data["queue"] = [dict(x) for x in recs]
            self._save()

    def add_pending(self, rec: dict) -> None:
        with self._lock:
            self.data["pending"].append(dict(rec))
            self._save()

    def remove_pending(self, msg_id: str) -> None:
        with self._lock:
            self.data["pending"] = [x for x in self.data["pending"] if x.get("msg_id") != msg_id]
            self._save()

    # --- archivos conservados para reintentar la subida (sobreviven a reinicios) ----
    def retained(self) -> list:
        with self._lock:
            return [dict(x) for x in self.data["retained"]]

    def get_retained(self, rid: str):
        with self._lock:
            for x in self.data["retained"]:
                if x.get("id") == rid:
                    return dict(x)
        return None

    def add_retained(self, rec: dict) -> None:
        with self._lock:
            self.data["retained"] = [x for x in self.data["retained"] if x.get("id") != rec.get("id")]
            self.data["retained"].append(dict(rec))
            self._save()

    def update_retained(self, rid: str, **kw) -> None:
        with self._lock:
            for x in self.data["retained"]:
                if x.get("id") == rid:
                    x.update(kw)
            self._save()

    def remove_retained(self, rid: str) -> None:
        with self._lock:
            self.data["retained"] = [x for x in self.data["retained"] if x.get("id") != rid]
            self._save()

    # --- meta (arranque/apagado) ------------------------------------------------
    def meta(self, key: str, default=None):
        with self._lock:
            return self.data["meta"].get(key, default)

    def set_meta(self, key: str, value) -> None:
        with self._lock:
            self.data["meta"][key] = value
            self._save()

    # --- lotes (series): el .txt se arma con el historial y sobrevive a reinicios --
    def batch_meta(self, bid: str):
        with self._lock:
            m = self.data["batches"].get(bid)
            return dict(m) if m else None

    def batches(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self.data["batches"].items()}

    def set_batch(self, bid: str, **kw) -> None:
        with self._lock:
            self.data["batches"].setdefault(bid, {}).update(kw)
            if len(self.data["batches"]) > 200:
                viejos = sorted(self.data["batches"], key=lambda k: self.data["batches"][k].get("at", 0))
                for k in viejos[:-200]:
                    self.data["batches"].pop(k, None)
            self._save()

    def history_by_batch(self, bid: str) -> list:
        with self._lock:
            return [dict(h) for h in self.data["history"] if h.get("batch") == bid]

    def history_all(self) -> list:
        # Todo el historial (para tareas de administracion como limpiar toDus).
        with self._lock:
            return [dict(h) for h in self.data["history"]]

    # --- borrado programado del bucket publico (sobrevive a reinicios) ------------
    def purge(self) -> list:
        with self._lock:
            return [dict(x) for x in self.data["purge"]]

    def add_purge(self, rec: dict) -> None:
        with self._lock:
            self.data["purge"] = [x for x in self.data["purge"] if x.get("url") != rec.get("url")]
            self.data["purge"].append(dict(rec))
            self._save()

    def update_purge(self, url: str, **kw) -> None:
        with self._lock:
            for x in self.data["purge"]:
                if x.get("url") == url:
                    x.update(kw)
            self._save()

    def remove_purge(self, url: str) -> None:
        with self._lock:
            self.data["purge"] = [x for x in self.data["purge"] if x.get("url") != url]
            self._save()

    # --- usuarios ---------------------------------------------------------------
    def extra_users(self) -> list:
        with self._lock:
            return list(self.data["users"])

    def add_user(self, uid: int) -> bool:
        with self._lock:
            if uid in self.data["users"]:
                return False
            self.data["users"].append(int(uid))
            self._save()
            return True

    def remove_user(self, uid: int) -> bool:
        with self._lock:
            if uid not in self.data["users"]:
                return False
            self.data["users"].remove(uid)
            self._save()
            return True

    # --- ajustes ----------------------------------------------------------------
    def get_settings(self, uid: int) -> dict:
        with self._lock:
            s = {"disguise": True, "quality": config.DEFAULT_QUALITY, "bar_style": config.DEFAULT_BAR_STYLE,
                 "notify_done": True}
            s.update(self.data["settings"].get(str(uid), {}))
            if s["quality"] not in config.QUALITIES:
                s["quality"] = config.DEFAULT_QUALITY
            if s["bar_style"] not in config.BAR_STYLES:
                s["bar_style"] = config.DEFAULT_BAR_STYLE
            return s

    def set_setting(self, uid: int, key: str, value) -> None:
        with self._lock:
            self.data["settings"].setdefault(str(uid), {})[key] = value
            self._save()

    # --- historial --------------------------------------------------------------
    def add_history(self, entry: dict) -> None:
        with self._lock:
            self.data["history"].append(entry)
            del self.data["history"][:-HISTORY_MAX]
            self._save()

    def find_history(self, entry_id: str):
        with self._lock:
            for h in reversed(self.data["history"]):
                if h.get("id") == entry_id:
                    return dict(h)
        return None

    def update_history(self, entry_id: str, **kw) -> None:
        with self._lock:
            for h in self.data["history"]:
                if h.get("id") == entry_id:
                    h.update(kw)
            self._save()

    def find_dup(self, uid: int, keys, max_age: float = 7 * 86400):
        """Última subida correcta del usuario que comparte alguna clave (no borrada por él, de los últimos días)."""
        keys = set(keys)
        now = time.time()
        with self._lock:
            for h in reversed(self.data["history"]):
                if h.get("user") != uid or h.get("deleted"):
                    continue
                if now - float(h.get("ts") or 0) > max_age:
                    continue
                if keys & set(h.get("keys") or []):
                    return dict(h)
        return None

    def mark_chat_deleted(self, chat_msg: str) -> None:
        # El mensaje del chat se borro solo (STICKER_DELETE_HOURS). Eso NO significa que el
        # usuario quiera olvidar la subida: se marca aparte para que /repetidos siga funcionando.
        with self._lock:
            for h in self.data["history"]:
                if h.get("chat_msg") == chat_msg:
                    h["chat_gone"] = True
            self._save()

    def user_history(self, uid: int, limit: int = 6) -> list:
        with self._lock:
            mine = [h for h in self.data["history"] if h.get("user") == uid]
            return list(reversed(mine[-limit:]))

    # --- estadísticas -------------------------------------------------------------
    def bump(self, **kw) -> None:
        with self._lock:
            for k, v in kw.items():
                self.data["stats"][k] = self.data["stats"].get(k, 0) + v
            self._save()

    def stats(self) -> dict:
        with self._lock:
            return dict(self.data["stats"])

    def bump_user(self, uid: int, **kw) -> None:
        with self._lock:
            u = self.data["user_stats"].setdefault(str(uid), {"since": time.time()})
            for k, v in kw.items():
                u[k] = u.get(k, 0) + v
            self._save()

    def user_stats(self, uid: int) -> dict:
        with self._lock:
            return dict(self.data["user_stats"].get(str(uid), {}))

    def week_stats(self, uid: int, days: float = 7) -> tuple:
        """(subidas, bytes) del usuario en los últimos días, según el historial."""
        now, n, total = time.time(), 0, 0
        with self._lock:
            for h in self.data["history"]:
                if h.get("user") == uid and now - float(h.get("ts") or 0) <= days * 86400:
                    n += 1
                    total += int(h.get("size") or 0)
        return n, total
