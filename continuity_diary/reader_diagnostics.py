"""Bounded, content-free Windows Reader diagnostics. Never transmitted."""
import json
from datetime import datetime
from pathlib import Path

from . import __version__

OPERATIONS = frozenset({"open_archive", "import", "search", "brief", "answer", "open_source", "evidence"})
MEASUREMENTS = frozenset({"lookup_ms", "evidence_ms", "routing_ms", "reconcile_ms", "elapsed_ms", "worker_ms",
                          "render_ms", "results", "entries"})
MAX_BYTES = 128 * 1024


class ReaderDiagnostics:
    def __init__(self, path: Path):
        self.path = path

    def record(self, operation, status, measurements):
        if operation not in OPERATIONS:
            return
        event = {"version": __version__, "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                 "operation": operation, "status": status if status in {"ok", "partial"} else "error"}
        event.update((key, value) for key, value in measurements.items()
                     if key in MEASUREMENTS and type(value) in {int, float})
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            if self.path.exists() and self.path.stat().st_size >= MAX_BYTES:
                self.path.replace(self.path.with_suffix(".previous.jsonl"))
            with self.path.open("a", encoding="utf-8") as output:
                output.write(json.dumps(event, separators=(",", ":")) + "\n")
        except OSError:
            pass
