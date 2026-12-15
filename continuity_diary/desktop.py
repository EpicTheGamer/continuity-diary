"""Windows desktop entry point for local knowledge search and continuity briefs."""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__
from . import markdown_view
from .browser import clean_display_text, source_note_text
from .brain_sources import open_brain_file
from .brief import build_brief, citation_text, export_brief, render_overview
from .importer import create_archive, import_export
from .retrieval import ARCHIVE, SOURCES, Hit, conversation_view, detail, format_time, search, validate_archive
from .reader_diagnostics import ReaderDiagnostics
from .semantic_links import suggest_links
from .topic_answer import answer_topic, export_answer, render_answer


def default_settings():
    data = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return data / "Continuity Diary" / "Continuity Reader" / "settings.json"


class App(tk.Tk):
    SIZE = 40

    def __init__(self, *, autoload=True, config_path=None, source_cache=None, defer_pdfs=False, continuity=None,
                 model_factory=None):
        super().__init__()
        self.title(f"Continuity Diary {__version__}")
        self.geometry("1180x760")
        self.minsize(790, 520)
        self.config_path = config_path or default_settings()
        self.diagnostics = ReaderDiagnostics(self.config_path.with_name("reader-diagnostics.jsonl"))
        self.db = None
        self.saved_db = None
        self.demo = None
        self.progress = queue.SimpleQueue()
        self.importing = False
        self.archive_pending = False
        self.archive_error = False
        self.files = {}
        self.source_paths = []
        self.source_cache = source_cache
        self.continuity = continuity
        self.model_factory = model_factory
        self.defer_pdfs = defer_pdfs
        self.deferred = []
        self.pending = set()
        self.source_errors = {}
        self.jobs = queue.Queue()
        self.source_jobs = queue.Queue()
        self.busy = False
        self.page = 0
        self.counts = {}
        self.hits = {}
        self.selected = None
        self.brief = None
        self.answer_subject = ""
        self.answer_title = ""
        self.current_answer = None
        self.answer_partial = False
        self.evidence_drawn = False
        self.query = tk.StringVar()
        self.source = tk.StringVar(value="All")
        self.archive_label = tk.StringVar(value="No archive open")
        self.brain_label = tk.StringVar(value="No Brain Dump files open")
        self.status = tk.StringVar(value="Enter a topic to search your local sources.")
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.close)
        self._poll_id = self.after(60, self._poll)
        self._restore_id = self.after(100, self._restore) if autoload else None

    def _build(self):
        top = ttk.Frame(self, padding=(16, 12))
        top.pack(fill="x")
        ttk.Label(top, text="Continuity Diary", font=("Segoe UI", 20, "bold")).pack(anchor="w")
        self.intro = tk.StringVar(value="Import a ChatGPT export or open a saved archive to begin.")
        ttk.Label(top, textvariable=self.intro).pack(anchor="w", pady=(3, 0))

        sources = ttk.Frame(top)
        sources.pack(fill="x", pady=(8, 10))
        self.import_button = ttk.Button(sources, text="Import ChatGPT export…", command=self.import_dialog)
        self.import_button.pack(side="left", padx=(0, 6))
        self.open_db = ttk.Button(sources, text="Open archive…", command=self.choose_archive)
        self.open_db.pack(side="left", padx=(0, 6))
        self.open_demo = ttk.Button(sources, text="Try fictional demo", command=self.show_demo)
        self.open_demo.pack(side="left")
        ttk.Label(sources, textvariable=self.archive_label).pack(side="left", padx=12)
        self.menu = tk.Menu(self)
        source_menu = tk.Menu(self.menu, tearoff=False)
        self.menu.add_cascade(label="Sources", menu=source_menu)
        source_menu.add_command(label="Add supplemental files…", command=self.choose_sources)
        source_menu.add_command(label="Manage supplemental files…", command=self.manage_sources)
        help_menu = tk.Menu(self.menu, tearoff=False)
        help_menu.add_command(label="View local diagnostics…", command=self.show_diagnostics)
        self.menu.add_cascade(label="Help", menu=help_menu)
        self.configure(menu=self.menu)

        bar = ttk.Frame(top)
        bar.pack(fill="x")
        ttk.Label(bar, text="Topic").pack(side="left", padx=(0, 8))
        self.entry = ttk.Entry(bar, textvariable=self.query)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda _: self.run_search())
        self.filter = ttk.Combobox(bar, textvariable=self.source, values=("All", *SOURCES),
                                   state="readonly", width=22)
        self.filter.pack(side="left", padx=8)
        self.filter.bind("<<ComboboxSelected>>", lambda _: self.run_search())
        self.find = ttk.Button(bar, text="Search", command=self.run_search)
        self.find.pack(side="left")
        self.make_brief = ttk.Button(bar, text="Build brief", command=self.run_brief)
        self.make_brief.pack(side="left", padx=(8, 0))
        self.ask = ttk.Button(bar, text="Ask archive", command=self.run_answer)
        self.ask.pack(side="left", padx=(8, 0))
        self.bind("<Control-f>", lambda _: self.entry.focus_set())
        self.entry.bind("<Control-Return>", self._brief_shortcut)

        panes = ttk.Panedwindow(self, orient="horizontal")
        panes.pack(fill="both", expand=True, padx=16)
        left = ttk.Frame(panes)
        right = ttk.Frame(panes)
        panes.add(left, weight=2)
        panes.add(right, weight=3)
        self.tree = ttk.Treeview(left, columns=("source", "title"), show="headings", selectmode="browse")
        self.tree.heading("source", text="Source")
        self.tree.heading("title", text="Result")
        self.tree.column("source", width=145, stretch=False)
        self.tree.column("title", width=250)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(left, command=self.tree.yview)
        scroll.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind("<<TreeviewSelect>>", self.read_selected)
        self.tree.bind("<Return>", self.read_selected)

        self.tabs = ttk.Notebook(right)
        self.tabs.pack(fill="both", expand=True)
        self.result_tab, self.reader = self._add_reader("Source context")
        self.brief_tab, self.brief_reader = self._add_reader("Continuity brief")
        self.answer_tab, self.answer_reader = self._add_reader("Continuity answer")
        self.evidence_tab, self.evidence_reader = self._add_reader("Brief evidence")
        self.original_tab, self.original_reader = self._add_reader("Original text")
        self.tabs.tab(self.evidence_tab, state="disabled")
        self.tabs.tab(self.original_tab, state="disabled")
        self.tabs.bind("<<NotebookTabChanged>>", self._tab_changed)
        for reader in (self.reader, self.brief_reader, self.answer_reader, self.evidence_reader):
            markdown_view.configure(reader)
        self._text(self.reader, "Select a result to read the source and its provenance.")
        self._text(self.brief_reader, "Enter a topic and choose Build brief.")
        self._text(self.answer_reader, "Ask a question to reconstruct decisions, next steps and uncertainty from the archive.")

        footer = ttk.Frame(self, padding=(16, 10))
        footer.pack(fill="x")
        self.prev = ttk.Button(footer, text="Previous page", command=lambda: self.move(-1), state="disabled")
        self.prev.pack(side="left")
        self.next = ttk.Button(footer, text="Next page", command=lambda: self.move(1), state="disabled")
        self.next.pack(side="left", padx=6)
        self.save_brief = ttk.Button(footer, text="Export brief…", command=self.save_current_brief, state="disabled")
        self.save_brief.pack(side="right")
        if self.model_factory:
            self.link_button = ttk.Button(footer, text="Suggest evidence links…", command=self.run_semantic_links,
                                          state="disabled")
            self.link_button.pack(side="right", padx=6)
        self.copy = ttk.Button(footer, text="Copy original text", command=self.copy_result, state="disabled")
        self.copy.pack(side="right", padx=8)
        ttk.Label(self, textvariable=self.status, wraplength=1050, padding=(16, 0, 16, 10)).pack(fill="x")
        self.entry.focus_set()

    def _brief_shortcut(self, _):
        self.run_brief()
        return "break"

    def add_workspace_button(self, open_workspace):
        self.menu.add_command(label="Continuity workspace", command=open_workspace)

    def _add_reader(self, label):
        tab = ttk.Frame(self.tabs)
        self.tabs.add(tab, text=label)
        widget = tk.Text(tab, wrap="word", state="disabled", padx=12, pady=12, font=("Segoe UI", 11))
        widget.pack(side="left", fill="both", expand=True)
        scroll = ttk.Scrollbar(tab, command=widget.yview)
        scroll.pack(side="right", fill="y")
        widget.configure(yscrollcommand=scroll.set)
        return tab, widget

    def _restore(self):
        self._restore_id = None
        try:
            config = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
            if not isinstance(config, dict):
                raise ValueError("Expected a settings object")
        except FileNotFoundError:
            config = {}
        except (OSError, ValueError) as exc:
            self.status.set(f"Could not read saved settings · {exc}")
            config = {}
        saved_archive = config.get("archive")
        archive = self.config_path.parent / saved_archive if isinstance(saved_archive, str) else None
        paths = config.get("brain_files")
        if not isinstance(paths, list):
            old_snapshot = config.get("snapshot")
            paths = [old_snapshot] if isinstance(old_snapshot, str) else []
        sources = [self.config_path.parent / p for p in paths if isinstance(p, (Path, str))]
        if archive:
            self.open_archive(archive)
        if self.defer_pdfs:
            self.deferred = list(dict.fromkeys(path.resolve() for path in sources if path.suffix.lower() == ".pdf"))
            self.source_paths.extend(self.deferred)
            sources = [path for path in sources if path.suffix.lower() != ".pdf"]
        self.load_sources(sources)

    def start_deferred_sources(self):
        paths, self.deferred = self.deferred, []
        self.load_sources(paths)

    def _persist(self):
        config = {"archive": str(self.saved_db) if self.saved_db else None,
                  "brain_files": [str(path) for path in self.source_paths]}
        temporary = None
        try:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile("w", dir=self.config_path.parent, delete=False, encoding="utf-8") as out:
                temporary = Path(out.name)
                json.dump(config, out, indent=2)
                out.write("\n")
            temporary.replace(self.config_path)
        except OSError:
            self.settings_notice = "Archive open for this session. Settings could not be saved."
            self.status.set(self.settings_notice)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def choose_archive(self):
        name = filedialog.askopenfilename(parent=self, title="Choose an existing conversation archive",
                                           filetypes=[("SQLite archive", "*.sqlite3 *.sqlite *.db"), ("All files", "*")])
        if name:
            self.open_archive(Path(name), save=True)

    def open_archive(self, path, save=False):
        if self.busy:
            return
        path = path.resolve()
        self.archive_pending = True
        self.archive_error = False

        def done(count):
            self._activate_archive(path, count, save=save)

        def failed(error):
            self.archive_pending = False
            self.archive_error = True
            if not self.db:
                self.archive_label.set("Archive unavailable")
            self.status.set(f"Could not open {path.name}. Choose the archive again or import a new one. {error}")

        self.submit(lambda: validate_archive(path), done, "Checking the local archive…", on_error=failed,
                    operation="open_archive")

    def _activate_archive(self, path, count, *, save=False, demo=None):
        if self.demo is not None and self.demo is not demo:
            self.demo.cleanup()
        self.demo = demo
        self.archive_pending = self.archive_error = False
        self.db = path
        label = "Fictional demo" if demo else path.name
        self.archive_label.set(f"{label} · {count:,} conversations · read-only")
        self.intro.set("Fictional demo · Follow the harbor lantern plans and open the evidence behind each finding."
                       if demo else "Search by topic or select a conversation to read its full context.")
        self._clear_brief()
        if demo is None:
            self.saved_db = path
            if save:
                self._persist()
        self.query.set("harbor lantern" if demo else "")
        self.source.set("All")
        self.open_demo_brief = demo is not None
        self.run_search()

    def import_dialog(self):
        if self.busy:
            return
        dialog = tk.Toplevel(self)
        dialog.title("Import a ChatGPT export")
        dialog.transient(self)
        dialog.resizable(False, False)
        form = ttk.Frame(dialog, padding=18)
        form.pack(fill="both", expand=True)
        ttk.Label(form, text="Select a ChatGPT export ZIP, extracted folder, or conversation JSON.",
                  wraplength=435).pack(anchor="w")
        source = tk.StringVar()
        chosen = ttk.Label(form, textvariable=source, wraplength=435, padding=(0, 10))
        chosen.pack(anchor="w")
        choices = ttk.Frame(form)
        choices.pack(fill="x")

        def choose(folder=False):
            path = (filedialog.askdirectory(parent=dialog, title="Choose the extracted export folder") if folder else
                    filedialog.askopenfilename(parent=dialog, title="Choose the ChatGPT export",
                                               filetypes=[("ChatGPT export", "*.zip *.json")]))
            if path:
                source.set(path)
                create.configure(state="normal")
                if self.db and self.demo is None:
                    update.configure(state="normal")

        def proceed(existing=False):
            if existing:
                target = self.db
                if not messagebox.askyesno("Update local archive", "Import this export into the open archive?",
                                           parent=dialog):
                    return
            else:
                name = filedialog.asksaveasfilename(parent=dialog, title="Save new SQLite archive",
                                                    defaultextension=".sqlite3", initialfile="continuity.sqlite3",
                                                    filetypes=[("Continuity Diary archive", "*.sqlite3")])
                if not name:
                    return
                target = Path(name)
            dialog.destroy()
            self.start_import(Path(source.get()), target, update=existing)

        ttk.Button(choices, text="Choose ZIP or JSON…", command=choose).pack(side="left")
        ttk.Button(choices, text="Choose folder…", command=lambda: choose(True)).pack(side="left", padx=6)
        actions = ttk.Frame(form, padding=(0, 14, 0, 0))
        actions.pack(fill="x")
        create = ttk.Button(actions, text="Create archive…", command=proceed, state="disabled")
        create.pack(side="left")
        update = ttk.Button(actions, text="Update open archive", command=lambda: proceed(True), state="disabled")
        update.pack(side="left", padx=6)
        dialog.grab_set()

    def start_import(self, source, target, *, update=False):
        if self.busy:
            return
        self.importing = True
        operation = import_export if update else create_archive

        def work():
            summary = operation(source, target, self.progress.put)
            return summary, validate_archive(target)

        def done(result):
            self.importing = False
            summary, count = result
            self.archive_receipt = (f"Imported {summary.conversations:,} · unchanged {summary.unchanged:,}"
                                    f" · historical versions {summary.historical:,}")
            self._activate_archive(target.resolve(), count, save=True)

        def failed(error):
            self.importing = False
            suffix = " Earlier successful files remain in the archive. You can retry the export." if update else ""
            self.status.set(f"Import failed. {error}{suffix}")

        self.submit(work, done, "Preparing the local archive…", on_error=failed, operation="import")

    def show_demo(self):
        if self.busy:
            return
        self.importing = True

        def work():
            temporary = tempfile.TemporaryDirectory(prefix="continuity-demo-")
            archive = Path(temporary.name) / "fictional.sqlite3"
            try:
                create_archive(Path(__file__).resolve().parent / "static" / "demo-conversations.json", archive)
                return archive, validate_archive(archive), temporary
            except BaseException:
                temporary.cleanup()
                raise

        def done(result):
            self.importing = False
            archive, count, temporary = result
            self._activate_archive(archive, count, demo=temporary)

        self.submit(work, done, "Opening the fictional demo…", on_error=lambda _: setattr(self, "importing", False))

    def choose_sources(self):
        files = filedialog.askopenfilenames(parent=self, title="Choose local Brain Dump exports",
                                            filetypes=[("Brain Dump files", "*.xlsx *.json *.csv *.pdf"),
                                                       ("All files", "*")])
        if files:
            self.load_sources(map(Path, files), save=True)

    def load_sources(self, paths, save=False):
        batch = []
        for path in paths:
            path = path.resolve()
            if path not in self.source_paths:
                self.source_paths.append(path)
            if path in self.deferred:
                self.deferred.remove(path)
            if path not in self.pending and path not in batch:
                batch.append(path)
        if not batch:
            return
        batch.sort(key=lambda path: path.suffix.lower() == ".pdf")
        self.pending.update(batch)
        for path in batch:
            self.source_errors.pop(path, None)
        self._source_status()
        if save:
            self._persist()

        source_jobs, source_cache = self.source_jobs, self.source_cache

        def load():
            for path in batch:
                try:
                    source_jobs.put((path, open_brain_file(path, source_cache), None))
                except Exception as exc:
                    source_jobs.put((path, None, str(exc)))

        threading.Thread(target=load, daemon=True).start()

    def _source_status(self):
        ready = len(self.files)
        current = sum(any(row.source == "CURRENT" for row in file.rows) for file in self.files.values())
        parts = [f"{ready} Brain Dump files open", f"{current} with CURRENT rows"]
        if self.pending:
            parts.append(f"{len(self.pending)} loading")
        if self.deferred:
            parts.append(f"{len(self.deferred)} PDFs waiting")
        if self.source_errors:
            parts.append(f"{len(self.source_errors)} need attention")
        self.brain_label.set(" · ".join(parts))
        if hasattr(self, "_refresh_source_dialog"):
            self._refresh_source_dialog()

    def _loaded_sources(self):
        if self.demo is not None:
            return ()
        return tuple(self.files[path] for path in self.source_paths if path in self.files)

    def manage_sources(self):
        if getattr(self, "_source_dialog", None):
            self._source_dialog.lift()
            return
        dialog = tk.Toplevel(self)
        dialog.title("Brain Dump files")
        dialog.geometry("760x390")
        dialog.transient(self)
        frame = ttk.Frame(dialog, padding=12)
        frame.pack(fill="both", expand=True)
        listing = tk.Listbox(frame, exportselection=False)
        listing.pack(fill="both", expand=True)
        message = tk.StringVar()
        ttk.Label(frame, wraplength=710, textvariable=message).pack(fill="x", pady=8)

        def selected():
            indices = listing.curselection()
            return self.source_paths[indices[0]] if indices and indices[0] < len(self.source_paths) else None

        def describe(_=None):
            path = selected()
            if not path:
                message.set("Select a file to view its location and status.")
                return
            file = self.files.get(path)
            error = self.source_errors.get(path)
            warnings = " · ".join(file.warnings[:2]) if file and file.warnings else ""
            message.set(" · ".join(str(part) for part in (path, error, warnings) if part))

        def refresh():
            previous = selected()
            listing.delete(0, "end")
            for i, path in enumerate(self.source_paths):
                file = self.files.get(path)
                state = ("Loading" if path in self.pending else "Could not read" if path in self.source_errors
                         else f"{len(file.rows):,} records" if file else "Waiting to index"
                         if path in self.deferred else "Unavailable")
                listing.insert("end", f"{path.name}    ·    {state}")
                if path == previous:
                    listing.selection_set(i)
            describe()

        def remove():
            path = selected()
            if path:
                self.source_paths.remove(path)
                if path in self.deferred:
                    self.deferred.remove(path)
                self.files.pop(path, None)
                self.source_errors.pop(path, None)
                self._persist()
                self._source_status()
                if not self.busy:
                    self.run_search()

        def reload():
            path = selected()
            if path:
                self.load_sources([path])

        def export():
            path = selected()
            file = self.files.get(path)
            if file and file.snapshot:
                self.export_snapshot(file, parent=dialog)
            else:
                message.set("Select an opened XLSX or JSON snapshot to export it.")

        def close():
            del self._refresh_source_dialog
            del self._source_dialog
            dialog.destroy()

        self._source_dialog = dialog
        self._refresh_source_dialog = refresh
        dialog.protocol("WM_DELETE_WINDOW", close)
        listing.bind("<<ListboxSelect>>", describe)
        bar = ttk.Frame(frame)
        bar.pack(fill="x")
        ttk.Button(bar, text="Reload selected", command=reload).pack(side="left")
        ttk.Button(bar, text="Remove selected", command=remove).pack(side="left", padx=6)
        ttk.Button(bar, text="Export snapshot JSON…", command=export).pack(side="right")
        refresh()

    def export_snapshot(self, file, parent=None):
        name = filedialog.asksaveasfilename(parent=parent or self, defaultextension=".json",
                                             initialfile="brain_dump_snapshot.json", filetypes=[("JSON", "*.json")])
        if name:
            try:
                text = json.dumps(file.snapshot, ensure_ascii=False, allow_nan=False, indent=2)
                with Path(name).open("x", encoding="utf-8") as target:
                    target.write(text)
                self.status.set(f"Exported {Path(name).name}")
            except (OSError, ValueError) as exc:
                messagebox.showerror("Export failed", str(exc), parent=parent or self)

    def submit(self, work, done, message, on_error=None, *, operation=None, metrics=None):
        if self.busy:
            return
        self.busy = True
        self.status.set(message)
        self._controls()
        started = time.perf_counter()
        metrics = {} if metrics is None else metrics

        def run():
            try:
                value, error = work(), None
            except Exception as exc:
                value, error = None, str(exc)
            metrics["worker_ms"] = round((time.perf_counter() - started) * 1000, 1)
            self.jobs.put((done, value, error, on_error, operation, started, metrics))

        threading.Thread(target=run, daemon=True).start()

    def _poll(self):
        sources_changed = False
        while not self.progress.empty():
            self.status.set(self.progress.get_nowait())
        while True:
            try:
                path, file, error = self.source_jobs.get_nowait()
            except queue.Empty:
                break
            self.pending.discard(path)
            if path not in self.source_paths:
                continue
            sources_changed = True
            if error:
                self.source_errors[path] = error
            else:
                self.files[path] = file
        if sources_changed:
            self._source_status()

        try:
            done, value, error, on_error, operation, started, metrics = self.jobs.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self._controls()
            render_started = time.perf_counter()
            if error is not None:
                self.status.set(error)
                if on_error:
                    on_error(error)
            else:
                done(value)
                if operation == "search":
                    metrics["results"] = sum(value[1].values())
                elif operation in {"brief", "answer"}:
                    brief = value if operation == "brief" else value.brief
                    metrics["results"] = sum(brief.counts.values())
                    metrics["entries"] = len(brief.entries)
                elif operation in {"open_archive", "import"}:
                    metrics["results"] = value if operation == "open_archive" else value[1]
            metrics["render_ms"] = round((time.perf_counter() - render_started) * 1000, 1)
            metrics["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
            incomplete = operation == "search" and value and value[2]
            outcome = "error" if error is not None else "partial" if incomplete else "ok"
            if operation:
                self.diagnostics.record(operation, outcome, metrics)

        if sources_changed:
            if not self.busy and not self.hits and not self.query.get().strip():
                self.run_search()
            elif self.busy:
                self._sources_updated = True
            else:
                self.status.set("Brain Dump sources updated. Search or build the brief again to include them.")
        elif getattr(self, "_sources_updated", False) and not self.busy:
            self._sources_updated = False
            self.status.set(self.status.get() + " · Brain Dump sources updated")
        self._poll_id = self.after(60, self._poll)

    def destroy(self):
        for callback in (getattr(self, "_poll_id", None), getattr(self, "_restore_id", None)):
            if callback:
                self.after_cancel(callback)
        super().destroy()
        if self.demo is not None:
            self.demo.cleanup()
            self.demo = None

    def close(self):
        if self.importing:
            self.status.set("Wait for the import to finish before closing the app.")
        else:
            self.destroy()

    def _controls(self):
        state = "disabled" if self.busy else "normal"
        for widget in (self.import_button, self.open_db, self.open_demo, self.find, self.make_brief, self.ask, self.entry):
            widget.configure(state=state)
        self.filter.configure(state="disabled" if self.busy else "readonly")
        if self.model_factory:
            self.link_button.configure(state="normal" if not self.busy and self.brief and self.brief.entries
                                       else "disabled")
        self.prev.configure(state="normal" if self.page > 0 and not self.busy else "disabled")
        more = any(n > (self.page + 1) * self.SIZE for n in self.counts.values())
        self.next.configure(state="normal" if more and not self.busy else "disabled")

    def run_search(self, reset=True):
        if self.busy:
            return
        query, source = self.query.get(), self.source.get()
        if reset or (query, source) != getattr(self, "last_search", None):
            self.page = 0
        self.last_search = query, source
        self.tree.delete(*self.tree.get_children())
        self.hits = {}
        self.counts = {}
        self.selected = None
        self.copy.configure(state="disabled")
        self.tabs.select(self.result_tab)
        self.tabs.tab(self.original_tab, state="disabled")
        self._text(self.reader, "Select a result to read the source and its provenance.")
        db, brain, page = self.db, self._loaded_sources(), self.page

        def done(result):
            hits, self.counts, errors = result
            self.result_sources = db, brain
            hits.sort(key=lambda hit: hit.source != "CURRENT")
            for index, hit in enumerate(hits):
                key = str(index)
                self.hits[key] = hit
                title = " ".join(hit.title.split())
                self.tree.insert("", "end", iid=key, values=(hit.source, title))
            counts = " · ".join(f"{name} {n:,}" for name, n in self.counts.items())
            messages = [f"Page {page + 1}", counts or "No sources available for this selection"]
            if self.counts and not hits:
                messages.append("No matches")
            messages.extend(f"{key}: {value}" for key, value in errors.items())
            if self.pending:
                messages.append(f"{len(self.pending)} files still loading")
            if getattr(self, "archive_receipt", None):
                messages.append(self.archive_receipt)
                self.archive_receipt = None
            if getattr(self, "settings_notice", None):
                messages.append(self.settings_notice)
                self.settings_notice = None
            self.status.set(" · ".join(messages))
            self._controls()
            if getattr(self, "open_demo_brief", False):
                self.open_demo_brief = False
                self.after_idle(self.run_brief)

        self.submit(lambda: search(db, brain, query, source, page, self.SIZE), done, "Searching local sources…",
                    operation="search")

    def move(self, delta):
        if not self.busy:
            self.page = max(0, self.page + delta)
            self.run_search(reset=False)

    def _text(self, widget, text, *, markdown=False):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        if markdown:
            markdown_view.insert(widget, text)
        else:
            widget.insert("1.0", text)
        widget.configure(state="disabled")

    def _clear_brief(self):
        self.brief = None
        self.answer_subject = ""
        self.answer_title = ""
        self.current_answer = None
        self.answer_partial = False
        self.evidence_drawn = False
        self.tabs.tab(self.evidence_tab, state="disabled")
        self._text(self.brief_reader, "Enter a topic and choose Build brief.")
        self._text(self.answer_reader, "Ask a question to reconstruct decisions, next steps and uncertainty from the archive.")
        self._text(self.evidence_reader, "")
        self.save_brief.configure(state="disabled")

    def _show_source(self, hit, db, brain, done):
        self.selected = None
        self.copy.configure(state="disabled")
        self.tabs.select(self.result_tab)
        self.tabs.tab(self.original_tab, state="disabled")
        if hit.source == ARCHIVE:
            self.submit(lambda: conversation_view(hit, db), done, "Reading conversation…", operation="open_source")
        else:
            self.submit(lambda: detail(hit, db, brain), done, "Reading source context…", operation="open_source")

    def _draw_source(self, hit, db, view):
        if isinstance(view, str):
            self._text(self.reader, view)
            self.selected = view
        else:
            info, turns = view
            header = f"{info['title']}\n"
            locator = f"{info['source_file']} · {Path(db).name}\nConversation {hit.key}\n"
            if hit.snippet and hit.message_id:
                locator += f"Match · {hit.snippet}\n"
            self.reader.configure(state="normal")
            self.reader.delete("1.0", "end")
            self.reader.insert("end", header, ("md-h1",))
            self.reader.insert("end", locator + "\n")
            original = [header, locator]
            matching_index = None
            for turn, text in turns:
                heading = f"{turn['role'].title()} · {format_time(turn['create_time'])}\n"
                message = f"Message {turn['message_id']}\n"
                if turn['message_id'] == hit.message_id:
                    matching_index = self.reader.index("end-1c")
                self.reader.insert("end", heading, ("md-h3",))
                self.reader.insert("end", message)
                markdown_view.insert(self.reader, clean_display_text(text, preserve_layout=True) + "\n")
                for note in turn["file_sources"]:
                    self.reader.insert("end", source_note_text(note) + "\n")
                self.reader.insert("end", "\n")
                original.extend(("\n", heading, message, text, "\n"))
            self.reader.configure(state="disabled")
            if matching_index is not None:
                self.reader.see(matching_index)
            self.selected = "".join(original)
            self._text(self.original_reader, self.selected)
            self.tabs.tab(self.original_tab, state="normal")
        self.copy.configure(state="normal")

    def read_selected(self, _=None):
        selection = self.tree.selection()
        if self.busy or not selection or selection[0] not in self.hits:
            return
        hit = self.hits[selection[0]]
        db, brain = self.result_sources
        old_status = self.status.get()

        def done(view):
            if self.tree.selection() != selection:
                self.read_selected()
                return
            self.status.set(old_status)
            self._draw_source(hit, db, view)

        self._show_source(hit, db, brain, done)

    def run_brief(self):
        if self.busy:
            return
        topic = self.query.get()
        if not topic.strip():
            self.status.set("Enter a topic to build a continuity brief.")
            self.entry.focus_set()
            return
        db, brain, pending = self.db, self._loaded_sources(), len(self.pending)
        failed = tuple(self.source_errors)
        metrics = {}

        def done(brief):
            if pending:
                brief.notes.append(f"{pending} Brain Dump files were still loading when this brief started.")
            if failed:
                brief.notes.append("Brain Dump files unavailable: " + ", ".join(path.name for path in failed))
            self._present_brief(brief, db)
            self.current_answer = None
            self._text(self.answer_reader, "Select Ask archive to compose an answer for this topic.")
            self.tabs.select(self.brief_tab)
            self.status.set(f"Brief ready · {len(brief.entries)} cited entries")

        self.submit(lambda: build_brief(db, brain, topic, continuity=self.continuity, timings=metrics),
                    done, "Building a brief from local sources…", operation="brief", metrics=metrics)

    def _present_brief(self, brief, db):
        self.brief = brief
        self.brief_archive = db
        self.evidence_drawn = False
        self._text(self.brief_reader, render_overview(brief, markdown=True, native=True), markdown=True)
        self.tabs.tab(self.evidence_tab, state="normal")
        self._link_overview()
        self.save_brief.configure(state="normal")
        self._controls()

    def run_answer(self):
        if self.busy:
            return
        question = self.query.get().strip()
        if not question:
            self.status.set("Enter a question or topic for the archive.")
            self.entry.focus_set()
            return
        db, brain, previous, named = self.db, self._loaded_sources(), self.answer_subject, self.answer_title
        partial = bool(self.archive_error or self.archive_pending or self.pending or self.source_errors)
        metrics = {}

        def work():
            answer = answer_topic(db, brain, question, previous=previous, previous_title=named,
                                  continuity=self.continuity)
            metrics.update(answer.timings)
            return answer

        def done(answer):
            if answer.topic and answer.brief.entries:
                self.answer_subject = answer.topic
                self.answer_title = answer.named_title
            self._present_brief(answer.brief, db)
            self.current_answer = answer
            self.answer_partial = partial
            self._text(self.answer_reader, render_answer(answer, native=True) +
                       ("\nSome selected sources could not be searched yet.\n" if partial else ""), markdown=True)
            self._link_answer()
            self.tabs.select(self.answer_tab)
            self.status.set("Answer ready. Select a numbered source for the supporting evidence.")

        self.submit(work, done, "Checking what the local records establish…", operation="answer", metrics=metrics)

    def _link_answer(self):
        view = self.answer_reader
        for row, line in enumerate(view.get("1.0", "end-1c").splitlines(), 1):
            ending = re.search(r"(?:\s+\[\d+\])+$", line)
            if not ending:
                continue
            for match in re.finditer(r"\[(\d+)\]", ending[0]):
                start = ending.start() + match.start()
                tag = f"answer-ref-{row}-{start}"
                mark = f"evidence-{match[1]}"
                view.tag_configure(tag, foreground="#1c5f9a", underline=True)
                view.tag_add(tag, f"{row}.{start}", f"{row}.{start+len(match[0])}")
                view.tag_bind(tag, "<Button-1>", lambda _, target=mark: self._show_evidence(target))

    def _ensure_evidence(self, _=None):
        if self.brief is None or self.evidence_drawn or self.tabs.select() != str(self.evidence_tab):
            return
        started = time.perf_counter()
        self._draw_evidence(self.brief)
        self.evidence_drawn = True
        self.diagnostics.record("evidence", "ok", {"elapsed_ms": round((time.perf_counter()-started)*1000, 1),
                                                  "entries": len(self.brief.entries)})

    def _tab_changed(self, _=None):
        answer_visible = self.tabs.select() == str(self.answer_tab) and self.current_answer is not None
        self.save_brief.configure(text="Export answer…" if answer_visible else "Export brief…")
        self._ensure_evidence()

    def _draw_evidence(self, brief):
        view = self.evidence_reader
        view.configure(state="normal")
        view.delete("1.0", "end")
        view.insert("end", "Brief evidence\n", ("md-h2",))
        for note in brief.notes:
            view.insert("end", f"• {note}\n")
        for number, entry in enumerate(brief.entries, 1):
            view.mark_set(f"evidence-{number}", "end-1c")
            view.mark_gravity(f"evidence-{number}", "left")
            view.insert("end", f"\n[{number}] {entry.label}\n", ("md-h3",))
            view.insert("end", entry.section + "\n")
            markdown_view.insert(view, entry.text + "\n")
            view.insert("end", citation_text(entry.citation) + "\n")
            if entry.related_citation:
                view.insert("end", "Related record · " + citation_text(entry.related_citation) + "\n")
            if entry.citation.source == ARCHIVE and self.brief_archive:
                tag = f"archive-link-{number}"
                view.tag_configure(tag, foreground="#1c5f9a", underline=True)
                view.insert("end", "Open conversation\n", (tag,))
                view.tag_bind(tag, "<Button-1>", lambda _, record=entry: self.open_brief_source(record))
        view.configure(state="disabled")

    def _link_overview(self):
        view = self.brief_reader
        for line, content in enumerate(view.get("1.0", "end-1c").splitlines(), 1):
            number = re.match(r"^\[(\d+)\]", content)
            if number is None or not 1 <= int(number[1]) <= len(self.brief.entries):
                continue
            mark = f"evidence-{number[1]}"
            tag = f"brief-link-{line}"
            view.tag_configure(tag, foreground="#1c5f9a", underline=True)
            view.tag_add(tag, f"{line}.0", f"{line}.{number.end()}")
            view.tag_bind(tag, "<Button-1>", lambda _, target=mark: self._show_evidence(target))

    def _show_evidence(self, mark):
        self.tabs.select(self.evidence_tab)
        self._ensure_evidence()
        self.evidence_reader.see(mark)

    def open_brief_source(self, entry):
        if self.busy:
            return
        db = self.brief_archive
        citation = entry.citation
        hit = Hit(ARCHIVE, citation.conversation_id, entry.label, "", message_id=citation.message_id)
        def done(view):
            self._draw_source(hit, db, view)
            self.status.set("Showing the cited message in its conversation.")

        self._show_source(hit, db, (), done)

    def run_semantic_links(self):
        if self.busy or self.brief is None:
            return
        brief = self.brief

        def work():
            model = self.model_factory()
            try:
                return suggest_links(brief, model)
            finally:
                model.close()

        def done(links):
            view = self.evidence_reader
            self._draw_evidence(brief)
            self.evidence_drawn = True
            view.configure(state="normal")
            view.insert("end", "\nModel suggestions for review\n", ("md-h2",))
            if not links:
                view.insert("end", "No source-backed links were suggested.\n")
            for first, second, relation in links:
                view.insert("end", f"• Evidence [{first}] and [{second}] · {relation}\n")
            view.configure(state="disabled")
            self.tabs.select(self.evidence_tab)
            view.see("end")
            self.status.set("Model suggestions are for review. Recorded state is unchanged.")

        self.submit(work, done, "Checking evidence relationships with the installed local model…",
                    on_error=lambda error: self.status.set(f"Optional model unavailable. {error}"))

    def save_current_brief(self):
        if not self.brief:
            return
        if self.tabs.select() == str(self.answer_tab) and self.current_answer is not None:
            name = filedialog.asksaveasfilename(parent=self, defaultextension=".md",
                                               initialfile="continuity-answer.md", filetypes=[("Markdown", "*.md")])
            if name:
                try:
                    export_answer(self.current_answer, Path(name), partial=self.answer_partial)
                    self.status.set(f"Exported {Path(name).name}")
                except (OSError, ValueError) as exc:
                    messagebox.showerror("Export failed", str(exc), parent=self)
            return
        name = filedialog.asksaveasfilename(
            parent=self, defaultextension=".md", initialfile="continuity-brief.md",
            filetypes=[("Markdown", "*.md"), ("Structured JSON", "*.json")])
        if name:
            try:
                export_brief(self.brief, Path(name))
                self.status.set(f"Exported {Path(name).name}")
            except (OSError, ValueError) as exc:
                messagebox.showerror("Export failed", str(exc), parent=self)

    def copy_result(self):
        if self.selected is not None:
            self.clipboard_clear()
            self.clipboard_append(self.selected)

    def show_diagnostics(self):
        dialog = tk.Toplevel(self)
        dialog.title("Local Reader diagnostics")
        dialog.geometry("760x380")
        view = tk.Text(dialog, wrap="word", padx=12, pady=12)
        view.pack(fill="both", expand=True)
        try:
            content = self.diagnostics.path.read_text(encoding="utf-8").splitlines()[-30:]
        except OSError:
            content = ["No Reader events have been saved yet."]
        view.insert("1.0", "Recent local events\n\n" + "\n".join(content))
        view.configure(state="disabled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, help="Use a separate local settings file.")
    parser.add_argument("--demo", action="store_true", help="Open the fictional export.")
    parser.add_argument("--ollama-model", help="Enable suggestions from an installed local model.")
    parser.add_argument("--ollama-models", type=Path,
                        default=Path(os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama" / "models"),
                        help="Directory containing already installed Ollama models.")
    args = parser.parse_args()
    factory = None
    if args.ollama_model:
        from .local_inference import ManagedOllama
        factory = lambda: ManagedOllama(args.ollama_model, args.ollama_models)
    app = App(autoload=not args.demo, config_path=args.settings, model_factory=factory)
    if args.demo:
        app.after(100, app.show_demo)
    app.mainloop()


if __name__ == "__main__":
    main()

