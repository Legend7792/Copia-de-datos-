"""
Limitador de CPU: mantiene el uso medio de CPU del proceso (incluidos los
procesos hijos ya terminados, como ffmpeg) por debajo de un objetivo.

Cómo funciona: un hilo toma una muestra (reloj, CPU usada) cada segundo y
guarda las de los últimos WINDOW segundos. Quien transfiere datos (descarga o
subida) llama a throttle() en cada trozo; si en la ventana se gastó más CPU de
la permitida, duerme lo justo para que el promedio vuelva al objetivo. El coste
es transferir más despacio solo cuando la CPU se pasa; si no se pasa, no hace nada.

Variables de entorno (.env):
  CPU_MAX_PERCENT  objetivo en % de un núcleo (por defecto 12; 0 = desactivado)
  CPU_WINDOW_SEC   ventana de medición en segundos (por defecto 180)
"""
from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from collections import deque
from pathlib import Path

try:  # no existe en Windows
    import resource
except ImportError:  # pragma: no cover
    resource = None

log = logging.getLogger("cpu_guard")


def cpu_seconds() -> float:
    """CPU total consumida por el proceso (hilos) más hijos ya terminados."""
    total = time.process_time()
    if resource is not None:
        r = resource.getrusage(resource.RUSAGE_CHILDREN)
        total += r.ru_utime + r.ru_stime
    return total


class CpuGuard:
    def __init__(self, target_pct: float, window: float = 180.0, min_span: float = 10.0,
                 max_sleep: float = 1.0, sample_every: float = 1.0) -> None:
        self.enabled = target_pct > 0
        self.target = max(target_pct, 0.1) / 100.0  # en núcleos
        self.window = float(window)
        self.min_span = float(min_span)
        self.max_sleep = float(max_sleep)
        self.sample_every = float(sample_every)
        self._samples: deque = deque()
        self._lock = threading.Lock()
        self._next_eval = 0.0
        self._started = False
        self.slept = 0.0  # segundos totales que el limitador ha frenado transferencias

    # --- muestreo -----------------------------------------------------
    def _sample(self) -> None:
        now = time.monotonic()
        cpu = cpu_seconds()
        with self._lock:
            self._samples.append((now, cpu))
            limit = now - self.window - self.sample_every
            while len(self._samples) > 2 and self._samples[1][0] < limit:
                self._samples.popleft()

    def _loop(self) -> None:
        while True:
            time.sleep(self.sample_every)
            self._sample()

    def start(self) -> None:
        if self._started:  # el muestreo corre aunque el limitador esté apagado: sirve para /cpu
            return
        self._started = True
        self._sample()
        threading.Thread(target=self._loop, name="cpu-guard", daemon=True).start()

    # --- consulta -----------------------------------------------------
    def avg_pct(self) -> float | None:
        """Uso medio de CPU (% de un núcleo) en la ventana actual; None si hay menos de 5 s de datos."""
        with self._lock:
            if not self._samples:
                return None
            t0, c0 = self._samples[0]
        span = time.monotonic() - t0
        if span < 5:
            return None
        return (cpu_seconds() - c0) / span * 100.0

    def delay(self) -> float:
        """Segundos que conviene dormir ahora para volver al objetivo (0 si no hace falta)."""
        if not self.enabled:
            return 0.0
        now = time.monotonic()
        if now < self._next_eval:
            return 0.0
        self._next_eval = now + 0.2
        with self._lock:
            if not self._samples:
                return 0.0
            t0, c0 = self._samples[0]
        span = now - t0
        if span < self.min_span:
            return 0.0
        used = cpu_seconds() - c0
        if used <= self.target * span:
            return 0.0
        extra = used / self.target - span  # tiempo extra sin CPU para llegar al objetivo
        return min(max(extra, 0.0), self.max_sleep)

    def throttle(self) -> None:
        d = self.delay()
        if d > 0:
            time.sleep(d)
            self.slept += d

    async def athrottle(self) -> None:
        d = self.delay()
        if d > 0:
            await asyncio.sleep(d)
            self.slept += d


_guard: CpuGuard | None = None
_guard_lock = threading.Lock()


def get() -> CpuGuard:
    global _guard
    if _guard is None:
        with _guard_lock:
            if _guard is None:
                raw = os.environ.get("CPU_MAX_PERCENT")
                try:
                    target = float(raw) if raw not in (None, "") else 12.0
                except ValueError:
                    log.warning("CPU_MAX_PERCENT=%r no es un número; se usa 12", raw)
                    target = 12.0
                try:
                    window = float(os.environ.get("CPU_WINDOW_SEC", "180"))
                except ValueError:
                    window = 180.0
                try:
                    min_span = float(os.environ.get("CPU_MIN_SPAN_SEC", "3"))
                except ValueError:
                    min_span = 3.0
                try:
                    max_sleep = float(os.environ.get("CPU_MAX_SLEEP", "1"))
                except ValueError:
                    max_sleep = 1.0
                _guard = CpuGuard(target, window=max(window, 15.0),
                                  min_span=max(min_span, 1.0), max_sleep=max(max_sleep, 0.1))
                _guard.start()
                origen = f"CPU_MAX_PERCENT={raw!r}" if raw not in (None, "") else "CPU_MAX_PERCENT sin definir, valor por defecto"
                env_file = Path(__file__).resolve().parent / ".env"
                estado = (f"activo, objetivo {target:.0f}%, ventana {window:.0f}s" if _guard.enabled else "APAGADO")
                log.info("Limitador de CPU: %s (%s; archivo .env junto al código: %s)", estado, origen,
                         "sí" if env_file.exists() else "no")
    return _guard


def slept_seconds() -> float:
    """Segundos acumulados que el limitador ha frenado transferencias (0 si está desactivado)."""
    return get().slept


def throttle() -> None:
    get().throttle()


async def athrottle() -> None:
    await get().athrottle()
