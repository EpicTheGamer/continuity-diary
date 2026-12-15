"""Windows desktop entry point for local knowledge search and continuity briefs."""
from __future__ import annotations

import json
import queue
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__
from .brain_sources import auto_brain_files, open_brain_file
from .brief import SECTIONS, build_brief, export_brief, render_brief
from .retrieval import SOURCES, auto_archive, detail, search, validate_archive


class App(tk.Tk):
    SIZE = 40

    def __init__(self, *, autoload=True, config_path=None, source_cache=None, defer_pdfs=False, continuity=None):
        super().__init__()
        self.title(f"Continuity Diary {__version__}")
        self.geometry("1180x760")
        self.minsize(790, 520)
        self.config_path = config_path or Path(__file__).resolve().parent.parent / "local_settings.json"
        self.db = None
        self.archive_pending = False
        self.archive_error = False
        self.files = {}
        self.source_paths = []
        self.source_cache = source_cache
        self.continuity = continuity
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
        self.query = tk.StringVar()
        self.source = tk.StringVar(value="All")
        self.archive_label = tk.StringVar(value="No archive open")
        self.brain_label = tk.StringVar(value="No Brain Dump files open")
        self.status = tk.StringVar(value="Enter a topic to search your local sources.")
        self._build()
        self._poll_id = self.after(60, self._poll)
        self._restore_id = self.after(100, self._restore) if autoload else None

    def _build(self):
        top = ttk.Frame(self, padding=(16, 12))
        top.pack(fill="x")
        ttk.Label(top, text="Continuity Diary", font=("Segoe UI", 20, "bold")).pack(anchor="w")

        sources = ttk.Frame(top)
        sources.pack(fill="x", pady=(8, 10))
        self.open_db = ttk.Button(sources, text="Open archive…", command=self.choose_archive)
        self.open_db.grid(row=0, column=0, sticky="ew", pady=2)
        ttk.Label(sources, textvariable=self.archive_label).grid(row=0, column=1, sticky="w", padx=8)
        ttk.Button(sources, text="Add Brain Dump files…", command=self.choose_sources).grid(
            row=1, column=0, sticky="ew", pady=2)
        ttk.Label(sources, textvariable=self.brain_label).grid(row=1, column=1, sticky="w", padx=8)
        ttk.Button(sources, text="Manage sources…", command=self.manage_sources).grid(row=1, column=2, padx=6)
        sources.columnconfigure(1, weight=1)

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
        self.brief_reader.tag_configure("heading", font=("Segoe UI", 13, "bold"), spacing1=6)
        self._text(self.reader, "Select a result to read the source and its provenance.")
        self._text(self.brief_reader, "Enter a topic and choose Build brief.")

        footer = ttk.Frame(self, padding=(16, 10))
        footer.pack(fill="x")
        self.prev = ttk.Button(footer, text="Previous page", command=lambda: self.move(-1), state="disabled")
        self.prev.pack(side="left")
        self.next = ttk.Button(footer, text="Next page", command=lambda: self.move(1), state="disabled")
        self.next.pack(side="left", padx=6)
        self.save_brief = ttk.Button(footer, text="Export brief…", command=self.save_current_brief, state="disabled")
        self.save_brief.pack(side="right")
        self.copy = ttk.Button(footer, text="Copy source context", command=self.copy_result, state="disabled")
        self.copy.pack(side="right", padx=8)
        ttk.Label(self, textvariable=self.status, wraplength=1050, padding=(16, 0, 16, 10)).pack(fill="x")
        self.entry.focus_set()

    def _brief_shortcut(self, _):
        self.run_brief()
        return "break"

    def add_workspace_button(self, open_workspace):
        menu = tk.Menu(self)
        menu.add_command(label="Continuity workspace", command=open_workspace)
        self.configure(menu=menu)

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
        downloads = Path.home() / "Downloads"
        saved_archive = config.get("archive")
        archive = self.config_path.parent / saved_archive if isinstance(saved_archive, str) else auto_archive(downloads)
        paths = config.get("brain_files")
        if not isinstance(paths, list):
            old_snapshot = config.get("snapshot")
            paths = ([old_snapshot] if isinstance(old_snapshot, str) else []) + auto_brain_files(downloads)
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
        config = {"archive": str(self.db) if self.db else None,
                  "brain_files": [str(path) for path in self.source_paths]}
        try:
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
            tmp.replace(self.config_path)
        except OSError:
            self.status.set("Sources are open for this session. Could not save preferences.")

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
            self.archive_pending = False
            self.db = path
            self.archive_label.set(f"{count:,} conversations · {path.name} · read-only")
            if save:
                self._persist()
            self.run_search()

        def failed(error):
            self.archive_pending = False
            self.archive_error = True
            if not self.db:
                self.archive_label.set(f"Could not open {path.name}. Choose an existing archive to retry.")

        self.submit(lambda: validate_archive(path), done, "Checking the local archive…", on_error=failed)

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

    def submit(self, work, done, message, on_error=None):
        if self.busy:
            return
        self.busy = True
        self.status.set(message)
        self._controls()

        def run():
            try:
                self.jobs.put((done, work(), None, on_error))
            except Exception as exc:
                self.jobs.put((done, None, str(exc), on_error))

        threading.Thread(target=run, daemon=True).start()

    def _poll(self):
        sources_changed = False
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
            done, value, error, on_error = self.jobs.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self._controls()
            if error is not None:
                self.status.set(error)
                if on_error:
                    on_error(error)
            else:
                done(value)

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

    def _controls(self):
        state = "disabled" if self.busy else "normal"
        for widget in (self.open_db, self.find, self.make_brief, self.entry):
            widget.configure(state=state)
        self.filter.configure(state="disabled" if self.busy else "readonly")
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
                if hit.snippet and hit.snippet != title:
                    title += f" · {hit.snippet}"
                self.tree.insert("", "end", iid=key, values=(hit.source, title))
            counts = " · ".join(f"{name} {n:,}" for name, n in self.counts.items())
            messages = [f"Page {page + 1}", counts or "No sources available for this selection"]
            if self.counts and not hits:
                messages.append("No matches")
            messages.extend(f"{key}: {value}" for key, value in errors.items())
            if self.pending:
                messages.append(f"{len(self.pending)} files still loading")
            self.status.set(" · ".join(messages))
            self._controls()

        self.submit(lambda: search(db, brain, query, source, page, self.SIZE), done, "Searching local sources…")

    def move(self, delta):
        if not self.busy:
            self.page = max(0, self.page + delta)
            self.run_search(reset=False)

    def _text(self, widget, text):
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        if widget is self.brief_reader:
            for number, line in enumerate(text.splitlines(), 1):
                if line in SECTIONS or number == 1:
                    widget.tag_add("heading", f"{number}.0", f"{number}.end")
        widget.configure(state="disabled")

    def read_selected(self, _=None):
        selection = self.tree.selection()
        if self.busy or not selection or selection[0] not in self.hits:
            return
        hit = self.hits[selection[0]]
        db, brain = self.result_sources
        self.selected = None
        self.copy.configure(state="disabled")
        self.tabs.select(self.result_tab)
        old_status = self.status.get()

        def done(text):
            if self.tree.selection() != selection:
                self.read_selected()
                return
            self.status.set(old_status)
            self.selected = text
            self._text(self.reader, text)
            self.copy.configure(state="normal")

        self.submit(lambda: detail(hit, db, brain), done, "Reading source context…")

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

        def done(brief):
            self.brief = brief
            if pending:
                brief.notes.append(f"{pending} Brain Dump files were still loading when this brief started.")
            if failed:
                brief.notes.append("Brain Dump files unavailable: " + ", ".join(path.name for path in failed))
            self._text(self.brief_reader, render_brief(brief))
            self.tabs.select(self.brief_tab)
            self.save_brief.configure(state="normal")
            self.status.set(f"Brief ready · {len(brief.entries)} cited entries")

        self.submit(lambda: build_brief(db, brain, topic, continuity=self.continuity),
                    done, "Building a brief from local sources…")

    def save_current_brief(self):
        if not self.brief:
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


def main():
    App().mainloop()


if __name__ == "__main__":
    main()

