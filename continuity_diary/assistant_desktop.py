"""Native Windows conversation workspace with no browser server."""
from __future__ import annotations

import argparse
import json
import os
import queue
import tempfile
import threading
import time
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__
from .assistant_portability import create_backup, export_diagnostics, export_thread, import_threads, restore_backup
from .assistant_store import AssistantStore
from .desktop import App as KnowledgeReader
from .local_files import SUFFIXES, guard
from .local_inference import CompatibleModel, GenerationControl, ManagedOllama
from . import markdown_view
from .offline_voice import transcribe_once
from .personal_assistant import PersonalAssistant
from .profile_security import protect_windows_profile


def default_profile():
    base = Path(os.environ["LOCALAPPDATA"]) if "LOCALAPPDATA" in os.environ else Path.home() / ".local/share"
    return base / "Continuity Diary/Assistant"


def preferences(profile):
    defaults = {"engine": "Off", "model": "qwen2.5-coder:3b",
                "models_path": str(Path(os.environ.get("OLLAMA_MODELS") or Path.home() / ".ollama" / "models")),
                "url": "http://127.0.0.1:1234/v1", "database": "assistant.sqlite3"}
    path = profile / "preferences.json"
    if path.is_file():
        stored = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(stored, dict):
            raise ValueError("The local assistant preferences must contain a JSON object.")
        defaults.update(stored)
    name = defaults["database"]
    if not isinstance(name, str) or Path(name).name != name or not name.endswith(".sqlite3"):
        raise ValueError("The active store must be a SQLite filename inside the local assistant profile.")
    return defaults


def save_prefs(profile, config):
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=profile, delete=False) as file:
        temporary = Path(file.name)
        json.dump(config, file, ensure_ascii=False, indent=2)
    try:
        temporary.replace(profile / "preferences.json")
    finally:
        temporary.unlink(missing_ok=True)


def engine(config):
    if config["engine"] == "Off":
        return None
    if config["engine"] == "Ollama (managed)":
        return ManagedOllama(config["model"], Path(config["models_path"]).expanduser())
    if config["engine"] == "Trusted local API":
        return CompatibleModel(config["url"], config["model"])
    raise ValueError("Choose a supported local inference engine.")


def prepare_profile(profile):
    profile = Path(os.path.abspath(profile))
    exists = profile.exists()
    if exists:
        guard(profile)
    elif profile.parent.exists():
        guard(profile.parent)
    else:
        guard(next(parent for parent in profile.parents if parent.exists()))
    profile.mkdir(parents=True, exist_ok=True, mode=0o700)
    if not exists or profile == default_profile():
        protect_windows_profile(profile)
    return profile


class AssistantWindow(tk.Toplevel):
    def __init__(self, reader, profile, *, service=None, launch_started=None, keep_reader=False):
        profile = prepare_profile(profile)
        config = preferences(profile)
        service = service or PersonalAssistant(profile / config["database"], engine(config))
        super().__init__(reader)
        self.launch_started = launch_started or time.perf_counter()
        self.reader = reader
        self.keep_reader = keep_reader
        self.profile, self.config, self.service = profile, config, service
        self.title(f"Continuity Diary {__version__} · Continuity workspace")
        self.geometry("1120x760")
        self.minsize(780, 560)
        self.current = None
        self.busy = False
        self.results = queue.Queue()
        self.signals = queue.Queue()
        self.control = None
        self.stream_started = False
        self.last_interaction = time.monotonic()
        self.startup = {}
        self.status = tk.StringVar(value=self.mode_status())
        self.due = tk.StringVar()
        self.ids = []
        self._build()
        self.refresh_threads()
        self.startup["window_ready_ms"] = round((time.perf_counter()-self.launch_started)*1000, 1)
        self._poll_id = self.after(80, self.poll)
        self._due_id = self.after(300, self.refresh_due)
        self.protocol("WM_DELETE_WINDOW", self.close)

    def mode_status(self):
        if self.service.model is None:
            return "Local continuity · model off"
        return f"Local model · {self.config['model']}"

    def _build(self):
        menu = tk.Menu(self)
        self.configure(menu=menu)
        files = tk.Menu(menu, tearoff=False)
        menu.add_cascade(label="Files", menu=files)
        files.add_command(label="Authorize files…", command=self.authorize_files)
        files.add_command(label="Authorize folder…", command=self.authorize_folder)
        files.add_command(label="Manage authorized sources…", command=self.source_dialog)
        files.add_separator()
        files.add_command(label="Import conversations…", command=self.import_file)
        files.add_command(label="Export this conversation…", command=self.export_file)
        files.add_command(label="Export latest answer diagnostics…", command=self.save_diagnostic)
        files.add_command(label="Create protected backup…", command=self.backup)
        files.add_command(label="Restore into a new store…", command=self.restore)
        menu.add_command(label="Model settings…", command=self.model_settings)
        menu.add_command(label="Knowledge reader", command=self.open_reader)

        panel = ttk.Panedwindow(self, orient="horizontal")
        panel.pack(fill="both", expand=True, padx=14, pady=(12, 8))
        left = ttk.Frame(panel, padding=(3, 0, 10, 0))
        right = ttk.Frame(panel)
        panel.add(left, weight=1)
        panel.add(right, weight=5)

        ttk.Button(left, text="New conversation", command=self.new_thread).pack(fill="x", pady=(0, 8))
        self.threads = tk.Listbox(left, width=29, exportselection=False, activestyle="none")
        self.threads.pack(fill="both", expand=True)
        self.threads.bind("<<ListboxSelect>>", self.select_thread)
        ttk.Label(left, textvariable=self.due, padding=(0, 10, 0, 4), wraplength=190).pack(fill="x")
        ttk.Button(left, text="Review continuity…", command=self.show_events).pack(fill="x")

        self.chat = self.text_panel(right, height=20)
        self.chat.tag_configure("speaker", foreground="#324D70", font=("Segoe UI", 11, "bold"), spacing1=10)
        self.chat.tag_configure("source", foreground="#3F6556", spacing1=3)
        markdown_view.configure(self.chat)
        self.chat.configure(state="disabled")
        self.input = tk.Text(right, font=("Segoe UI", 11), wrap="word", height=4, padx=8, pady=6)
        self.input.pack(fill="x", pady=(8, 4))
        self.input.bind("<Control-Return>", self.send_shortcut)

        bar = ttk.Frame(right)
        bar.pack(fill="x")
        self.send_button = ttk.Button(bar, text="Send", command=self.send)
        self.send_button.pack(side="right")
        ttk.Label(bar, text="Ctrl+Enter to send").pack(side="right", padx=8)
        self.retry_button = ttk.Button(bar, text="Retry answer", command=self.retry, state="disabled")
        self.retry_button.pack(side="left")
        self.cancel_button = ttk.Button(bar, text="Cancel", command=self.cancel_response, state="disabled")
        self.cancel_button.pack(side="right", padx=6)
        ttk.Button(bar, text="Answer sources…", command=self.sources_for_answer).pack(side="left", padx=6)
        if os.name == "nt":
            ttk.Button(bar, text="Dictate…", command=self.dictate).pack(side="left")
        ttk.Label(self, textvariable=self.status, wraplength=1050, padding=(14, 0, 14, 9)).pack(fill="x")
        self.input.focus_set()

    @staticmethod
    def text_panel(parent, height):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        widget = tk.Text(frame, font=("Segoe UI", 11), wrap="word", height=height, padx=10, pady=8)
        scrollbar = ttk.Scrollbar(frame, command=widget.yview)
        scrollbar.pack(side="right", fill="y")
        widget.configure(yscrollcommand=scrollbar.set)
        widget.pack(side="left", fill="both", expand=True)
        return widget

    def open_reader(self):
        self.reader.start_deferred_sources()
        self.reader.deiconify()
        self.reader.lift()

    def send_shortcut(self, _):
        self.send()
        return "break"

    def dictate(self):
        def done(text):
            if text:
                self.input.insert("insert", text + " ")
                self.status.set("Dictation added to your draft.")
            else:
                self.status.set("No speech was recognized.")
            self.input.focus_set()
        self.submit(transcribe_once, done, "Listening through the offline Windows recognizer…")

    def new_thread(self):
        if self.busy:
            return
        self.current = None
        self.threads.selection_clear(0, "end")
        self.render()
        self.input.focus_set()

    def refresh_threads(self):
        self.threads.delete(0, "end")
        self.ids = []
        for thread in self.service.store.thread_list():
            self.ids.append(thread["id"])
            self.threads.insert("end", thread["title"])
        if self.current in self.ids:
            idx = self.ids.index(self.current)
            self.threads.selection_set(idx)
            self.threads.see(idx)
        self.render()

    def select_thread(self, _=None):
        selected = self.threads.curselection()
        if selected and not self.busy:
            self.current = self.ids[selected[0]]
            self.render()

    def render(self):
        turns = self.service.store.transcript(self.current) if self.current else []
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        if not turns:
            self.chat.insert("end", "Write a message to start a conversation.\n")
        for turn in turns:
            self.chat.insert("end", ("You" if turn["role"] == "user" else "Assistant") + "\n", "speaker")
            if turn["role"] == "assistant":
                markdown_view.insert(self.chat, turn["text"] + "\n")
                sources = json.loads(turn["evidence"])
                if sources:
                    self.chat.insert("end", f"{len(sources)} sources considered · See Answer sources\n", "source")
            else:
                self.chat.insert("end", turn["text"] + "\n")
        self.chat.configure(state="disabled")
        self.chat.see("end")
        self.retry_button.configure(state="normal" if turns and not self.busy else "disabled")

    def active_sources(self):
        notices = []
        if self.reader.archive_pending:
            notices.append("The conversation archive is still opening.")
        if self.reader.archive_error:
            notices.append("The selected conversation archive could not be opened.")
        if self.reader.pending:
            primary = sum(path.suffix.lower() != ".pdf" for path in self.reader.pending)
            if primary:
                notices.append(f"{primary} Brain Dump data files are still loading.")
            if len(self.reader.pending) > primary:
                notices.append("Some historical Brain Dump PDFs are still indexing.")
        if self.reader.source_errors:
            notices.append(f"{len(self.reader.source_errors)} Brain Dump files could not be loaded.")
        if self.reader.deferred:
            notices.append("Historical PDFs are waiting to index.")
        return {"archive": self.reader.db, "brain": self.reader._loaded_sources(),
                "source_notices": notices}

    def primary_pending(self):
        return (self.reader._restore_id is not None or self.reader.archive_pending
                or any(path.suffix.lower() != ".pdf" for path in self.reader.pending))

    def start_response(self, text, thread, saved=None, clear_draft=False):
        started = time.perf_counter()
        self.last_interaction = time.monotonic()
        self.clear_draft = clear_draft
        control = self.control = GenerationControl()
        self.stream_started = False
        self.cancel_button.configure(state="normal")
        waiting = self.service.needs_sources(text, thread) and self.primary_pending()
        if not waiting:
            self.launch_response(text, thread, saved, control, started)
            return
        self.busy = True
        self.send_button.configure(state="disabled")
        self.retry_button.configure(state="disabled")
        self.input.configure(state="disabled")
        self.status.set("Opening the main local sources before searching…")
        deadline = time.monotonic() + 12

        def check():
            if self.control is not control:
                return
            if self.primary_pending() and time.monotonic() < deadline:
                self.after(100, check)
                return
            self.busy = False
            self.launch_response(text, thread, saved, control, started)

        self.after(100, check)

    def launch_response(self, text, thread, saved, control, started):
        if "pdf" in text.casefold():
            self.reader.start_deferred_sources()
        sources = self.active_sources()
        sources.update(control=control, on_chunk=lambda chunk: self.signals.put(("chunk", chunk)),
                       on_stage=lambda stage: self.signals.put(("stage", stage)),
                       source_wait_ms=(time.perf_counter()-started)*1000)
        if not saved:
            self.chat.configure(state="normal")
            if not thread:
                self.chat.delete("1.0", "end")
            self.chat.insert("end", "You\n", "speaker")
            self.chat.insert("end", text + "\n")
            self.chat.configure(state="disabled")
            self.chat.see("end")

        def operation():
            if saved:
                return self.service.retry(saved, **sources)
            return self.service.dispatch(text, thread, **sources)

        self.response_running = True
        self.submit(operation, self.show_answer, "Saving your message…")

    def send(self):
        if self.busy:
            return
        text = self.input.get("1.0", "end-1c")
        if not text.strip():
            return
        self.start_response(text, self.current, clear_draft=True)

    def retry(self):
        if self.busy or not self.current:
            return
        uid = self.service.store.pending_reply(self.current)
        if uid:
            turn = self.service.store.get_turn(uid)
            self.start_response(turn["text"], self.current, saved=uid)
        else:
            self.start_response("Try this again.", self.current)

    def cancel_response(self):
        if self.control is None:
            return
        self.control.cancel()
        self.cancel_button.configure(state="disabled")
        if getattr(self, "response_running", False):
            self.status.set("Cancelling the local response…")
        else:
            self.control = None
            self.busy = False
            self.send_button.configure(state="normal")
            self.input.configure(state="normal")
            self.render()
            self.status.set("Cancelled while waiting for sources. Your draft is still here.")

    def show_answer(self, result):
        self.current = result["thread"]
        if self.clear_draft:
            self.input.delete("1.0", "end")
        self.refresh_threads()
        self.update_due()
        if result.get("cancelled"):
            self.status.set("Response cancelled. The saved message can be retried.")
            return
        if result.get("error"):
            self.status.set(f"Your message was saved. {result['error']}")
            return
        evidence = result.get("evidence", [])
        notices = result.get("notices", [])
        changes = result.get("events", [])
        metrics = result.get("details", {}).get("metrics", {})
        elapsed = f" · {metrics['total_ms']/1000:.1f}s" if "total_ms" in metrics else ""
        self.status.set(" · ".join([f"Local response{elapsed} · {len(evidence)} sources",
                                    *([f"{len(changes)} continuity updates"] if changes else []), *notices[:2]]))

    def submit(self, operation, done, label):
        if self.busy:
            return
        self.busy = True
        self.send_button.configure(state="disabled")
        self.retry_button.configure(state="disabled")
        self.input.configure(state="disabled")
        self.status.set(label)

        def work():
            try:
                self.results.put((done, operation(), None))
            except Exception as exc:
                self.results.put((done, None, str(exc) or type(exc).__name__))

        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        if not self.busy and self.reader.deferred and time.monotonic() - self.last_interaction > 18:
            self.reader.start_deferred_sources()
        if "primary_sources_ms" not in self.startup and not self.primary_pending():
            self.startup["primary_sources_ms"] = round((time.perf_counter()-self.launch_started)*1000, 1)
            self.startup["archive_loaded"] = bool(self.reader.db)
            self.startup["primary_files_loaded"] = sum(
                path.suffix.lower() != ".pdf" for path in self.reader.files)
        buffer = []
        while True:
            try:
                kind, value = self.signals.get_nowait()
            except queue.Empty:
                break
            if kind == "stage":
                self.status.set(value)
            else:
                buffer.append(value)
        if buffer:
            self.chat.configure(state="normal")
            if not self.stream_started:
                self.chat.insert("end", "Assistant\n", "speaker")
                self.stream_started = True
            self.chat.insert("end", "".join(buffer))
            self.chat.configure(state="disabled")
            self.chat.see("end")
        try:
            done, value, error = self.results.get_nowait()
        except queue.Empty:
            pass
        else:
            self.busy = False
            self.control = None
            self.response_running = False
            self.last_interaction = time.monotonic()
            self.cancel_button.configure(state="disabled")
            self.send_button.configure(state="normal")
            self.input.configure(state="normal")
            if error is not None:
                self.status.set(error)
                self.refresh_threads()
            else:
                done(value)
        self._poll_id = self.after(80, self.poll)

    def save_diagnostic(self):
        if self.busy or not self.current or not self.service.store.latest_answer(self.current):
            return
        name = filedialog.asksaveasfilename(parent=self, title="Save private diagnostics as local JSON",
                                            initialdir=self.profile, initialfile="answer-diagnostics.json",
                                            defaultextension=".json", filetypes=[("JSON", "*.json")])
        if name:
            thread, startup = self.current, dict(self.startup)
            self.submit(lambda: export_diagnostics(self.service.store, thread, Path(name), startup),
                        lambda _: self.status.set("Local diagnostics exported."), "Exporting private diagnostics…")

    def refresh_due(self):
        self.update_due()
        self._due_id = self.after(30000, self.refresh_due)

    def update_due(self):
        due = self.service.obligations()
        message = f"{len(due)} commitments due within two days or overdue" if due else "No recorded commitments due soon"
        self.due.set(message)

    def show_text(self, title, text):
        window = tk.Toplevel(self)
        window.title(title)
        window.geometry("790x540")
        widget = self.text_panel(window, height=15)
        widget.insert("1.0", text)
        widget.configure(state="disabled")

    def show_events(self):
        rows = self.service.store.events(include_history=True)
        active = {row["id"] for row in self.service.store.events()}
        window = tk.Toplevel(self)
        window.title("Recorded continuity")
        window.geometry("850x590")
        ids = [row["id"] for row in rows]
        lines = []
        for row in rows:
            status = row["state"] if row["id"] in active else "historical"
            if row["void"]:
                status = "withdrawn"
            due = f" · due {row['deadline']}" if row["deadline"] else ""
            lines.append(f"{status.upper()} · {row['kind']}{due}\n{row['quote']}\nMessage {row['turn']}\n")
        action_row = ttk.Frame(window, padding=8)
        action_row.pack(side="bottom", fill="x")
        candidate = ttk.Combobox(action_row, state="readonly", values=[str(i) for i in ids if i in active], width=10)
        ttk.Label(action_row, text="Record ID").pack(side="left")
        candidate.pack(side="left", padx=5)

        def withdraw():
            if self.busy or not candidate.get():
                return
            number = int(candidate.get())
            self.service.store.withdraw_event(number)
            self.update_due()
            window.destroy()
            self.show_events()

        ttk.Button(action_row, text="Withdraw selected record", command=withdraw).pack(side="left")
        widget = self.text_panel(window, height=15)
        widget.insert("1.0", "\n".join(f"Record {i} · {line}" for i, line in zip(ids, lines))
                      or "Recorded decisions and commitments will appear here.")
        widget.configure(state="disabled")

    def sources_for_answer(self):
        turns = self.service.store.transcript(self.current) if self.current else []
        answer = next((turn for turn in reversed(turns) if turn["role"] == "assistant"), None)
        entries = json.loads(answer["evidence"]) if answer else []
        text = "\n\n".join(f"[{item['label']}] {item.get('facet') or 'Context'} · {item['kind']} · {item['title']}\n{item['locator']}\n"
                           f"{item['text']}" + (f"\nSHA-256 {item['sha256']}" if item.get("sha256") else "")
                           for item in entries)
        self.show_text("Sources for the latest answer", text or "No source excerpts were supplied for this answer.")

    def authorize_files(self):
        if self.busy:
            return
        names = filedialog.askopenfilenames(parent=self, title="Authorize read-only source files",
                                             filetypes=[("Supported files", " ".join("*"+x for x in sorted(SUFFIXES)))])
        if names:
            self.add_grants(names, False)

    def authorize_folder(self):
        if self.busy:
            return
        name = filedialog.askdirectory(parent=self, title="Authorize a read-only folder")
        if name:
            self.add_grants((name,), True)

    def add_grants(self, paths, folder):
        def operation():
            for path in paths:
                self.service.files.authorize(Path(path), folder)
            return self.service.files.refresh()

        self.submit(operation, lambda notes: self.status.set(" · ".join(["Source index updated", *notes[:3]])),
                    "Reading authorized sources…")

    def source_dialog(self):
        if self.busy:
            return
        win = tk.Toplevel(self)
        win.title("Authorized local sources")
        win.geometry("780x300")
        ttk.Label(win, text="Read-only scope for new answers. Existing transcripts retain their recorded evidence.",
                  padding=8).pack(anchor="w")
        view = tk.Listbox(win, exportselection=False)
        view.pack(fill="both", expand=True, padx=10)
        grants = self.service.files.grants()
        for grant in grants:
            scanned = datetime.fromtimestamp(grant["attempted"]).isoformat(timespec="minutes", sep=" ") if grant["attempted"] else "Waiting for scan"
            status = f"Unavailable · {grant['scan_error']}" if grant["scan_error"] else (
                f"{grant['files']} files · {grant['errors']} errors · {scanned}")
            view.insert("end", f"{grant['path']} · {status}")

        def revoke():
            selection = view.curselection()
            if selection:
                selected = grants[selection[0]]
                win.destroy()
                self.submit(lambda: self.service.files.revoke(selected["id"]),
                            lambda _: self.status.set("Source authorization removed."), "Removing source authorization…")

        ttk.Button(win, text="Revoke selected access", command=revoke).pack(pady=8)

    def model_settings(self):
        if self.busy:
            return
        win = tk.Toplevel(self)
        win.title("Local model settings")
        win.geometry("670x320")
        win.transient(self)
        win.grab_set()
        form = ttk.Frame(win, padding=12)
        form.pack(fill="both", expand=True)
        vars = {key: tk.StringVar(value=self.config[key]) for key in ("engine", "model", "models_path", "url")}
        ttk.Label(form, text="Engine").grid(row=0, column=0, sticky="w")
        ttk.Combobox(form, textvariable=vars["engine"], state="readonly",
                     values=("Off", "Ollama (managed)", "Trusted local API")).grid(row=0, column=1, sticky="ew")
        ttk.Label(form, text="Model").grid(row=1, column=0, sticky="w", pady=7)
        ttk.Combobox(form, textvariable=vars["model"],
                     values=("qwen2.5-coder:7b", "qwen2.5-coder:3b")).grid(row=1, column=1, sticky="ew")
        for row, key, label in ((2, "models_path", "Ollama model folder"), (3, "url", "Local API base URL")):
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", pady=7)
            ttk.Entry(form, textvariable=vars[key]).grid(row=row, column=1, sticky="ew", padx=(5, 0))
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="Use a trusted engine configured for local inference. Managed Ollama disables cloud features.",
                  wraplength=620).grid(row=4, column=0, columnspan=2, sticky="w", pady=8)

        def accept():
            config = {**self.config, **{key: value.get().strip() for key, value in vars.items()}}
            try:
                replacement = engine(config)
            except ValueError as exc:
                messagebox.showerror("Model settings", str(exc), parent=win)
                return
            win.destroy()

            def check():
                try:
                    self.service.close()
                    if replacement is not None:
                        replacement.check()
                    save_prefs(self.profile, config)
                except BaseException:
                    if replacement is not None:
                        replacement.close()
                    raise
                return replacement

            def done(model):
                self.service.model = model
                self.config = config
                self.status.set(self.mode_status())

            self.submit(check, done, "Checking the local model…")

        ttk.Button(form, text="Save", command=accept).grid(row=5, column=1, sticky="e")

    def import_file(self):
        if self.busy:
            return
        name = filedialog.askopenfilename(parent=self, filetypes=[("Conversation exchange", "*.json *.cdthread")])
        if name:
            def done(count):
                self.refresh_threads()
                self.status.set(f"{count} new conversations imported.")
            self.submit(lambda: import_threads(self.service.store, Path(name)), done, "Importing local conversations…")

    def export_file(self):
        if self.busy or not self.current:
            return
        name = filedialog.asksaveasfilename(parent=self, defaultextension=".cdthread",
                                            initialdir=self.profile,
                                            filetypes=[("Windows-protected transfer", "*.cdthread"), ("Portable JSON", "*.json")])
        if name:
            thread = self.current
            self.submit(lambda: export_thread(self.service.store, thread, Path(name)),
                        lambda _: self.status.set("Conversation exported."), "Exporting conversation…")

    def backup(self):
        if self.busy:
            return
        name = filedialog.asksaveasfilename(parent=self, defaultextension=".cdbackup",
                                            initialdir=self.profile,
                                            filetypes=[("Windows-protected backup", "*.cdbackup")])
        if name:
            self.submit(lambda: create_backup(self.service.store, Path(name)),
                        lambda _: self.status.set("Protected backup created and verified."), "Verifying protected backup…")

    def restore(self):
        if self.busy:
            return
        name = filedialog.askopenfilename(parent=self, filetypes=[("Windows-protected backup", "*.cdbackup")])
        if not name:
            return
        database = f"restored-{datetime.now():%Y%m%d-%H%M%S}.sqlite3"
        target = self.profile / database
        config = {**self.config, "database": database}

        def operation():
            restore_backup(Path(name), target)
            new_assistant = PersonalAssistant(target, self.service.model)
            save_prefs(self.profile, config)
            return new_assistant

        def done(service):
            self.service = service
            self.config = config
            self.current = None
            self.refresh_threads()
            self.status.set("Verified backup restored into a new active store.")

        self.submit(operation, done, "Restoring into a new local store…")

    def close(self, *, close_reader=False):
        if self.busy:
            self.status.set("A local operation is still running. Close after it finishes.")
            return
        for callback in (self._poll_id, self._due_id):
            self.after_cancel(callback)
        self.service.close()
        self.destroy()
        if close_reader or not self.keep_reader:
            self.reader.destroy()


def main():
    started = time.perf_counter()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, default=default_profile())
    parser.add_argument("--reader-first", action="store_true", help="Open the Knowledge Reader before the workspace.")
    args = parser.parse_args()
    try:
        profile = prepare_profile(args.profile)
    except (OSError, ValueError) as exc:
        if args.reader_first:
            reader = KnowledgeReader()
            reader.after(1200, lambda problem=str(exc): reader.status.set(
                f"Continuity workspace is unavailable. The Knowledge Reader can still search local sources. {problem}"))
            reader.mainloop()
            return
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Continuity Diary", str(exc), parent=root)
        root.destroy()
        return
    def open_continuity():
        database = profile / preferences(profile)["database"]
        if database.is_file():
            guard(database)
            return AssistantStore.read_existing(database)
        return None

    reader = KnowledgeReader(source_cache=profile / "source-cache", defer_pdfs=True,
                             continuity=open_continuity)
    if args.reader_first:
        workspace = None

        def open_workspace():
            nonlocal workspace
            if workspace is not None and workspace.winfo_exists():
                workspace.deiconify()
                workspace.lift()
                return
            try:
                workspace = AssistantWindow(reader, profile, keep_reader=True)
            except (OSError, ValueError) as exc:
                messagebox.showerror("Continuity workspace", str(exc), parent=reader)

        def close_reader():
            if workspace is not None and workspace.winfo_exists():
                workspace.close(close_reader=True)
            else:
                reader.destroy()

        reader.add_workspace_button(open_workspace)
        reader.protocol("WM_DELETE_WINDOW", close_reader)
        reader.after(700, reader.start_deferred_sources)
        reader.mainloop()
        return
    reader.withdraw()
    reader.protocol("WM_DELETE_WINDOW", reader.withdraw)
    try:
        AssistantWindow(reader, profile, launch_started=started)
    except (OSError, ValueError) as exc:
        messagebox.showerror("Continuity Diary", str(exc), parent=reader)
        reader.destroy()
        return
    reader.mainloop()


if __name__ == "__main__":
    main()
