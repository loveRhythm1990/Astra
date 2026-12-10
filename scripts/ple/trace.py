"""Structured, levelled JSONL tracing for local Astra PLE runs."""

from collections import Counter
from datetime import datetime
import json
import os
from pathlib import Path
import re
import secrets
import threading
import time


LEVELS = {"DEBUG": 10, "INFO": 20, "WARN": 30, "ERROR": 40}
SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(value, fallback="task"):
    name = SAFE_NAME.sub("-", str(value or "")).strip(".-")
    return name[:160] or fallback


class RunTrace:
    """One timestamped run directory shared by all tasks in a serve process."""

    def __init__(self, directory, level):
        self.directory = directory
        self.level = level
        self.run_id = f"run-{secrets.token_hex(8)}"
        self.started = datetime.now().astimezone()
        self._lock = threading.Lock()

    @classmethod
    def create(cls, root, level=None):
        root = Path(root).expanduser().resolve()
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        selected = (level or os.environ.get("ASTRA_PLE_TRACE_LEVEL", "INFO")).upper()
        if selected not in LEVELS:
            raise ValueError(f"invalid trace level: {selected}")
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d_%H-%M-%S")
        for index in range(1, 1000):
            suffix = "" if index == 1 else f"_{index:02d}"
            directory = root / f"{stamp}{suffix}"
            try:
                directory.mkdir(mode=0o700)
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError("could not allocate a unique trace run directory")
        return cls(directory, selected)

    def task(self, task_id):
        name = safe_name(task_id)
        with self._lock:
            for index in range(1, 1000):
                suffix = "" if index == 1 else f"_{index:02d}"
                directory = self.directory / f"{name}{suffix}"
                try:
                    directory.mkdir(mode=0o700)
                except FileExistsError:
                    continue
                return TaskTrace(self, name, directory)
        raise FileExistsError("could not allocate a unique task trace directory")


class TaskTrace:
    def __init__(self, run, task_id, directory):
        self.run = run
        self.task_id = task_id
        self.directory = directory
        self.phases = self.directory / "phases"
        self.phases.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.events = self.directory / "events.jsonl"
        self.events.touch(mode=0o600, exist_ok=True)
        self._started_clock = time.monotonic()
        self._sequence = 0
        self._phase_sequence = 0
        self._counts = Counter()
        self._lock = threading.Lock()

    def phase_file(self, phase):
        with self._lock:
            self._phase_sequence += 1
            sequence = self._phase_sequence
        # The Astra host opens this path with create_new to prevent overwriting
        # an earlier phase. Reserve only the name; the host creates the file.
        return self.phases / f"{sequence:03d}-{safe_name(phase, 'phase')}.jsonl"

    def event(self, level, event, message, *, phase=None, iteration=None, data=None, action=None):
        level = level.upper()
        if level not in LEVELS:
            raise ValueError(f"invalid event level: {level}")
        if LEVELS[level] < LEVELS[self.run.level]:
            return
        with self._lock:
            self._sequence += 1
            sequence = self._sequence
            self._counts[level] += 1
            record = {
                "schema_version": "astra-ple-trace/v1",
                "ts": datetime.now().astimezone().isoformat(timespec="milliseconds"),
                "run_id": self.run.run_id,
                "task_id": self.task_id,
                "seq": sequence,
                "elapsed_ms": round((time.monotonic() - self._started_clock) * 1000),
                "level": level,
                "event": str(event),
                "message": " ".join(str(message).split()),
            }
            if phase is not None:
                record["phase"] = phase
            if iteration is not None:
                record["iteration"] = iteration
            if data is not None:
                record["data"] = data
            if action is not None:
                record["action"] = action
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
            with self.events.open("a", encoding="utf-8") as stream:
                stream.write(line)

    def finish(self, status, **data):
        payload = {
            "schema_version": "astra-ple-trace/v1",
            "run_id": self.run.run_id,
            "task_id": self.task_id,
            "run_started": self.run.started.isoformat(timespec="milliseconds"),
            "finished": datetime.now().astimezone().isoformat(timespec="milliseconds"),
            "elapsed_seconds": round(time.monotonic() - self._started_clock, 3),
            "status": status,
            "events_by_level": dict(sorted(self._counts.items())),
            "phase_files": sorted(path.name for path in self.phases.glob("*.jsonl")),
            **data,
        }
        destination = self.directory / "summary.json"
        temporary = self.directory / ".summary.json.tmp"
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(destination)
