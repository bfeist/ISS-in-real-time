"""Render Rich tasks as occasional progress lines for the incremental console."""

import os

from rich.progress import Progress as RichProgress
from rich.text import Text


class LineProgress(RichProgress):
    def __init__(self, *columns, **kwargs):
        super().__init__(*columns, **kwargs, disable=True)
        self._last_report = {}

    def add_task(self, description, **kwargs):
        task_id = super().add_task(description, **kwargs)
        self._report(task_id)
        return task_id

    def update(self, task_id, **kwargs):
        super().update(task_id, **kwargs)
        self._report(task_id)

    def advance(self, task_id, advance=1):
        super().advance(task_id, advance)
        self._report(task_id)

    def _report(self, task_id):
        now = self.get_time()
        task = self.tasks[task_id]
        if task_id in self._last_report and not task.finished and now - self._last_report[task_id] < 5:
            return
        self._last_report[task_id] = now
        description = Text.from_markup(task.description).plain
        counts = f" ({task.completed:g}/{task.total:g}, {task.percentage:.0f}%)" if task.total else ""
        print(description + counts, flush=True)


Progress = LineProgress if os.environ.get("ISSIRT_LINE_PROGRESS") == "1" else RichProgress
