import fcntl
import logging
from threading import Event, Lock, Thread
from datetime import datetime, timedelta

from app.core.models import utcnow
from app.core.settings import load_settings
from app.scheduler.pipeline import Pipeline

logger = logging.getLogger("tender.scheduler")


class Scheduler:
    def __init__(self, store):
        self.store = store
        self.stop_event = Event()
        self.mutex = Lock()
        self.runner = None
        self.timer = None
        self.lockfile = None

    def start(self):
        self.lockfile = (self.store.base / "scanner.lock").open("a")
        try:
            fcntl.flock(self.lockfile.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lockfile.close()
            self.lockfile = None
            raise RuntimeError("Уже запущен обработчик этого каталога данных") from None
        self.store.recover()
        if load_settings().automatic_supplier_search:
            self.store.enable_automatic_search()
        self.timer = Thread(target=self._schedule, name="tender-schedule", daemon=True)
        self.timer.start()

    def stop(self):
        self.stop_event.set()
        if self.timer:
            self.timer.join(timeout=3)
        if self.runner:
            self.runner.join(timeout=3)
        if self.lockfile and (not self.runner or not self.runner.is_alive()):
            self.lockfile.close()

    def submit(self, number=None, acquire=True, refresh=False):
        with self.mutex:
            if self.runner and self.runner.is_alive():
                return False
            if number:
                self.store.enqueue(number)
            self.runner = Thread(target=self._run, args=(number, acquire, refresh), name="tender-worker", daemon=True)
            self.runner.start()
            return True

    def _run(self, number, acquire, refresh):
        pipeline = None
        try:
            pipeline = Pipeline(self.store, load_settings())
            pipeline.run(number, acquire, refresh)
        except Exception as exc:
            logger.error("Ошибка фоновой обработки: %s", type(exc).__name__)
            last = self.store.last_run()
            if last and last["state"] == "working":
                self.store.progress(last["id"], {**last["progress"], "stage": "Ошибка фоновой обработки"}, "error")
        finally:
            if pipeline:
                pipeline.close()

    def _schedule(self):
        while not self.stop_event.is_set():
            settings = load_settings()
            last = self.store.last_collection()
            due = settings.scan_interval_minutes and (not last or utcnow() >= datetime.fromisoformat(last)
                                                      + timedelta(minutes=settings.scan_interval_minutes))
            if due or self.store.has_queue():
                self.submit(acquire=bool(due))
            self.stop_event.wait(12)
