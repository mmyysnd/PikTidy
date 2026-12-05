from __future__ import annotations

import logging
import threading


class Worker:
    def __init__(self, downloads, interval=2):
        self.downloads = downloads
        self.interval = interval
        self.stopping = threading.Event()
        self.thread = None

    def tick(self):
        now = self.downloads.clock()
        tasks = [task for task in self.downloads.store.all("tasks") if task.get("next_run_at") is not None and task["next_run_at"] <= now]
        if not tasks:
            return False
        task = min(tasks, key=lambda task: (task.get("next_run_at", 0), task.get("created_at", 0)))
        return self.downloads.process(task["id"])

    def _run(self):
        while not self.stopping.is_set():
            try:
                worked = self.tick()
            except Exception as error:
                logging.getLogger("piktidy_v2.worker").error("Background queue paused: %s", type(error).__name__)
                worked = False
            if not worked:
                self.stopping.wait(self.interval)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stopping.clear()
        self.thread = threading.Thread(target=self._run, name="piktidy-downloads", daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=15)
