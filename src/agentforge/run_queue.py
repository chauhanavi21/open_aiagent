"""Background execution for browser-started company runs."""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Lock, Thread
from uuid import uuid4

from .company import Company, normalize_mission
from .run_history import RunHistory, RunTask
from .tools import slugify

log = logging.getLogger("agentforge.runs")
MAX_PENDING = 12


class _RunStopped(Exception):
    pass


class RunQueue:
    def __init__(self, company: Company, history: RunHistory) -> None:
        self.company = company
        self.history = history
        self._tasks = tuple(RunTask(task.key, task.role, company.roster[task.role].title, task.needs, task.document)
                            for task in company.tasks)
        self._pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="company-run")
        self._closed = Event()
        self._lock = Lock()
        self.history.heartbeat()
        self._heartbeat = Thread(target=self._maintain_leases, name="company-run-leases", daemon=True)
        self._heartbeat.start()

    def _maintain_leases(self) -> None:
        while not self._closed.wait(2):
            try:
                self.history.heartbeat()
            except Exception:  # a transient database failure should not stop the queue's recovery loop
                log.exception("company run heartbeat failed")

    def submit(self, mission: str, name: str, request_key: str | None) -> str:
        mission = normalize_mission(mission)
        name = name.strip() or slugify(mission)
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("company run queue is closed")
            run_id, created = self.history.enqueue(uuid4().hex, name, mission, self._tasks, request_key, MAX_PENDING)
            if created:
                self._pool.submit(self._run, run_id, mission, name)
        return run_id

    def _run(self, run_id: str, mission: str, name: str) -> None:
        def observe(event: str, data: dict[str, object]) -> None:
            if self._closed.is_set():
                raise _RunStopped()
            if event == "run_started":
                recorded = self.history.start(run_id, str(data["folder"]))
            elif event in ("task_started", "provider_fallback", "task_completed", "task_failed"):
                status = {"task_started": "running", "provider_fallback": "running",
                          "task_completed": "completed", "task_failed": "failed"}[event]
                recorded = self.history.update_task(
                    run_id, str(data["task"]), status,
                    file=str(data["file"]) if "file" in data else None,
                    brain=str(data["brain"]) if "brain" in data else None,
                    degraded=event == "provider_fallback" or bool(data.get("degraded")),
                )
            else:
                return
            if not recorded:
                raise _RunStopped()

        try:
            run = self.company.run(mission, name, on_progress=observe, separate_folder=True)
            self.history.finish(run_id, f"{run.folder}/REPORT.md", failed=any(outcome.failed for outcome in run.outcomes))
        except _RunStopped:
            pass
        except Exception:
            log.exception("company run failed")
            self.history.finish(run_id)

    def close(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._heartbeat.join()
            self.history.interrupt_owned()
