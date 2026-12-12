"""Cola de trabajos: un trabajo pesado a la vez (RAM y disco limitados)."""
from __future__ import annotations

import asyncio
import logging
import time

from models import Job, JobCancelled, QueueFull, UserError

log = logging.getLogger("jobs")
FINISHED = ("done", "failed", "cancelled")


class JobManager:
    def __init__(self, pipeline, render, notify, *, max_queue=20, max_per_user=3, interval=3.0, announce=None):
        self._pipeline = pipeline    # async (job) -> None
        self._render = render        # (job, position|None) -> (text, buttons)
        self._notify = notify        # async (job, text, buttons) -> None
        self._announce = announce    # async (job) -> bool: mensaje NUEVO al terminar (suena en el móvil)
        self.max_queue = max_queue
        self.max_per_user = max_per_user
        self.interval = interval
        self.current = None
        self._pending: list = []
        self._jobs: dict = {}
        self._wake = asyncio.Event()
        self._paused: set = set()   # usuarios con la cola en pausa
        self._worker = None

    # --- ciclo de vida ------------------------------------------------------------
    def start(self) -> None:
        self._worker = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self.current is not None:
            self.current.cancel_event.set()
            inner = self.current.inner
            if inner is not None and not inner.done():
                inner.cancel()
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)

    # --- consulta ---------------------------------------------------------------
    def active_jobs(self) -> list:
        # `current` sigue apuntando al trabajo unos instantes tras terminar (aviso final, limpieza): no cuenta como activo
        cur = self.current if self.current is not None and self.current.status not in FINISHED else None
        return ([cur] if cur else []) + list(self._pending)

    def user_jobs(self, uid: int) -> list:
        return [j for j in self.active_jobs() if j.user_id == uid]

    def get(self, job_id: str):
        return self._jobs.get(job_id)

    def position(self, job: Job) -> int:
        if job is self.current:
            return 0
        try:
            idx = self._pending.index(job)
        except ValueError:
            return 0
        return idx + 1 + (1 if self.current else 0)

    # --- acciones ---------------------------------------------------------------
    def submit(self, job: Job) -> int:
        if len(self._pending) >= self.max_queue:
            raise QueueFull("La cola está llena. Inténtalo en unos minutos.")
        mine = self.user_jobs(job.user_id)
        if len(mine) >= self.max_per_user:
            raise QueueFull(
                f"Ya tienes {len(mine)} trabajos activos (máximo {self.max_per_user}). "
                f"Espera a que terminen o cancela alguno con /cola."
            )
        self._pending.append(job)
        self._jobs[job.id] = job
        self._wake.set()
        return self.position(job)

    def cancel(self, job_id: str, user_id: int, is_admin: bool = False) -> str:
        job = self._jobs.get(job_id)
        if job is None:
            return "not_found"
        if job.user_id != user_id and not is_admin:
            return "forbidden"
        if job.status in FINISHED:
            return "finished"
        job.cancel_event.set()
        if job.status == "queued":
            if job in self._pending:
                self._pending.remove(job)
            job.status = "cancelled"
            job.finished = time.time()
            asyncio.get_running_loop().create_task(self._push(job, force=True))
        else:
            inner = job.inner
            if inner is not None and not inner.done():
                inner.cancel()
        return "ok"

    # --- trabajo interno ----------------------------------------------------------
    def _next_job(self):
        """Primer trabajo en espera cuyo usuario no esté en pausa."""
        if getattr(self, "_global", False):
            return None
        ready = [j for j in self._pending if j.user_id not in self._paused]
        if not ready:
            return None
        for j in ready:                      # alterna entre usuarios: un capitulo de cada uno
            if j.user_id != getattr(self, "_last_user", None):
                return j
        return ready[0]

    def pause(self, user_id: int) -> None:
        """Pausa la cola de un usuario: el trabajo en curso termina y no arranca ninguno más hasta reanudar."""
        self._paused.add(user_id)

    def resume(self, user_id: int) -> None:
        self._paused.discard(user_id)
        self._wake.set()

    def is_paused(self, user_id: int) -> bool:
        return user_id in self._paused

    def pause_all(self) -> None:
        # Pausa global (recursos del servidor o ruta de toDus): no arranca ningun trabajo.
        self._global = True

    def resume_all(self) -> None:
        self._global = False
        self._wake.set()

    def is_global_paused(self) -> bool:
        return bool(getattr(self, "_global", False))

    def prioritize(self, job_id: str, user_id: int, is_admin: bool = False) -> str:
        """Sube un trabajo en espera al principio de la cola de su dueño (sin adelantar a otros usuarios)."""
        job = self._jobs.get(job_id)
        if job is None:
            return "notfound"
        if job.user_id != user_id and not is_admin:
            return "forbidden"
        if job not in self._pending:
            return "notqueued"
        self._pending.remove(job)
        first = next((i for i, j in enumerate(self._pending) if j.user_id == job.user_id), 0)
        self._pending.insert(first, job)
        return "ok"

    async def _loop(self) -> None:
        while True:
            job = self._next_job()
            if job is None:
                self._wake.clear()
                await self._wake.wait()
                continue
            self._pending.remove(job)
            if job.cancel_event.is_set():
                continue
            self.current = job
            self._last_user = job.user_id
            try:
                await self._run(job)
            finally:
                self.current = None
                self._prune()
            await self._refresh_queue()

    async def _run(self, job: Job) -> None:
        job.status = "running"
        job.started = time.time()
        await self._push(job, force=True)
        updater = asyncio.get_running_loop().create_task(self._updater(job))
        shutdown = False
        try:
            await self._pipeline(job)
            job.status = "done"
        except JobCancelled:
            job.status = "cancelled"
        except UserError as e:
            job.status, job.error = "failed", str(e)
        except asyncio.CancelledError:
            job.status = "cancelled"
            shutdown = True
            raise
        except Exception as e:  # error inesperado: se registra completo
            log.exception("Error inesperado en el trabajo %s", job.id)
            job.status, job.error = "failed", f"Error inesperado ({type(e).__name__}). Revisa los logs."
        finally:
            job.progress.finish()
            job.finished = time.time()
            updater.cancel()
            await asyncio.gather(updater, return_exceptions=True)
            if not shutdown:
                if self._announce is not None and job.status in ("done", "failed"):
                    try:
                        job.announced = bool(await self._announce(job))
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        log.warning("No se pudo enviar el aviso final del trabajo %s: %s", job.id, e)
                        job.announced = False
                await self._push(job, force=True)

    async def _updater(self, job: Job) -> None:
        while True:
            await asyncio.sleep(self.interval)
            await self._push(job)

    async def _push(self, job: Job, force: bool = False) -> None:
        pos = self.position(job) if job.status == "queued" else None
        text, buttons = self._render(job, pos)
        if text == job.last_text and not force:
            return
        job.last_text = text
        try:
            await self._notify(job, text, buttons)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("No se pudo actualizar el mensaje del trabajo %s: %s", job.id, e)

    async def _refresh_queue(self) -> None:
        for job in list(self._pending):
            await self._push(job)

    def _prune(self) -> None:
        finished = [j for j in self._jobs.values() if j.status in FINISHED]
        for job in sorted(finished, key=lambda j: j.finished or 0)[:-50]:
            self._jobs.pop(job.id, None)
