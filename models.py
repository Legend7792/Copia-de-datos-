"""Modelos compartidos: errores, progreso y trabajos."""
from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from cpu_guard import cpu_seconds, slept_seconds

log = logging.getLogger(__name__)

# Últimas fases terminadas (CPU, velocidad y frenado del limitador); las muestra /cpu
PHASE_STATS: deque = deque(maxlen=12)


class UserError(Exception):
    """Error con un mensaje listo para mostrar al usuario."""


class JobCancelled(Exception):
    """El usuario canceló el trabajo."""


class QueueFull(UserError):
    """La cola no admite más trabajos."""


def new_job_id() -> str:
    return uuid.uuid4().hex[:6]


class Progress:
    """
    Estado de progreso de la fase actual. Lo escriben hilos de descarga/subida
    (solo asignaciones simples) y lo lee el actualizador asíncrono.
    """

    SAMPLE_EVERY = 0.4  # segundos entre muestras para calcular la velocidad

    def __init__(self) -> None:
        self.phase = "queued"
        self.name = ""
        self.title = ""
        self.note = ""
        self.done = 0
        self.total = 0
        self.speed = 0.0
        self._samples: deque = deque(maxlen=10)
        self._last = 0.0
        self.phase_started = time.monotonic()
        self._cpu0 = cpu_seconds()
        self._slept0 = slept_seconds()
        self._logged = False

    def finish(self) -> None:
        """Cierra la fase actual (la última de cada trabajo no la cerraba nadie)."""
        self._log_cpu()

    def _log_cpu(self) -> None:
        wall = time.monotonic() - self.phase_started
        if self._logged or self.phase == "queued" or wall < 3:
            return
        self._logged = True
        cpu = cpu_seconds() - self._cpu0
        slept = slept_seconds() - self._slept0
        log.info("CPU en fase '%s': %.1f s de CPU en %.0f s (%.0f%%); el limitador frenó %.0f s",
                 self.phase, cpu, wall, cpu / wall * 100, slept)
        PHASE_STATS.append({"phase": self.phase, "wall": wall, "cpu": cpu, "slept": slept,
                            "bytes": self.done, "at": time.time()})

    def set_phase(self, phase: str, name: Optional[str] = None, note: str = "") -> None:
        self._log_cpu()
        self.phase = phase
        self.note = note
        self.done = 0
        self.total = 0
        self.speed = 0.0
        self._samples.clear()
        self._last = 0.0
        self.phase_started = time.monotonic()
        self._cpu0 = cpu_seconds()
        self._slept0 = slept_seconds()
        self._logged = False
        if name is not None:
            self.name = name

    def update(self, done, total=None) -> None:
        self.done = int(done or 0)
        if total:
            self.total = int(total)
        now = time.monotonic()
        finished = bool(self.total) and self.done >= self.total
        if now - self._last >= self.SAMPLE_EVERY or finished:
            self._last = now
            self._samples.append((now, self.done))
            if len(self._samples) >= 2:
                t0, d0 = self._samples[0]
                dt = now - t0
                if dt > 0:
                    self.speed = max(0.0, (self.done - d0) / dt)

    @property
    def pct(self) -> Optional[float]:
        if not self.total:
            return None
        return min(100.0, self.done * 100.0 / self.total)

    @property
    def eta(self) -> Optional[float]:
        if self.total and self.speed > 1 and self.done < self.total:
            return (self.total - self.done) / self.speed
        return None


@dataclass
class Job:
    id: str
    user_id: int
    chat_id: int
    kind: str                       # "link" | "tg" | "retry" (reintentar la subida de un archivo conservado)
    url: str = ""
    mode: str = "auto"              # auto | video | audio | direct
    tg_message: Any = None
    orig_name: str = ""
    settings: dict = field(default_factory=dict)
    status: str = "queued"          # queued | running | done | failed | cancelled
    progress: Progress = field(default_factory=Progress)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    inner: Any = None               # tarea asyncio interna cancelable (descarga de Telegram)
    status_msg: Any = None          # mensaje de Telegram que se va editando
    created: float = field(default_factory=time.time)
    started: Optional[float] = None
    finished: Optional[float] = None
    result: Optional[dict] = None
    error: str = ""
    last_text: str = ""
    retain_id: str = ""            # kind="retry": id del archivo conservado que se vuelve a subir
    retained: bool = False          # el trabajo falló pero su archivo se conservó para reintentar
    announced: bool = False         # se envió un mensaje nuevo con el resultado (el de progreso queda resumido)
    quiet: bool = False             # forma parte de un lote: en cola no genera mensajes propios (los resume el panel)
    batch_ref: object = None        # lote al que pertenece (bot.Batch)
    batch_seq: int = 0              # posición dentro del lote (1, 2, 3…): da el orden en el nombre del sticker
    batch_id: str = ""              # id del lote (persistente: sobrevive a reinicios)
    dup_keys: list = field(default_factory=list)  # claves para detectar archivos/enlaces repetidos
    skip_dup: bool = False          # el usuario eligió subirlo aunque estuviera repetido
    defer: bool = False             # el usuario aplazó la subida (toDus iba muy lento): el archivo se conserva

    @property
    def label(self) -> str:
        if self.kind == "link":
            return self.url
        return self.orig_name or "archivo de Telegram"
