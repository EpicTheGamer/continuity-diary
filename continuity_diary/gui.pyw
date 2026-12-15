from __future__ import annotations

import queue
import threading
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from continuity_diary.browser import (
    clean_display_text,
    conversation_info,
    display_turns,
    get_transcript,
    search_conversations_page,
    search_snippet_for_display,
    sort_hits,
    source_note_text,
)
from continuity_diary.importer import import_export


def fmt_time(value):
    if not value:
        return ""
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %I:%M %p")
    except Exception:
        return ""


class App(tk.Tk):
    PAGE_SIZE = 100

    def __init__(self):
        super().__init__()
        self.title("Continuity Diary v0.9")
        self.geometry("1220x780")
        self.minsize(940, 640)

        self.source = tk.StringVar()
        self.database = tk.StringVar()
        self.search_text = tk.StringVar()
        self.search_all_branches = tk.BooleanVar(value=False)

        # Reader-display settings. Raw data in SQLite is never changed by these.
        self.show_raw_citations = tk.BooleanVar(value=False)
        self.show_source_notes = tk.BooleanVar(value=True)
        self.show_response_activity = tk.BooleanVar(value=True)
        self.show_export_internals = tk.BooleanVar(value=False)

        self.q: queue.Queue = queue.Queue()
        self.hit_by_item = {}
        self.current_hits = []
        self.total_hits = 0
        self.loaded_count = 0
        self.sort_column = None
        self.sort_reverse = False
        self._loading_page = False

        self._build()
        self.after(100, self._drain)

    def _build(self):
        ttk.Label(self, text="Continuity Diary v0.9", font=("Segoe UI", 18, "bold")).pack(pady=(14, 2))
        ttk.Label(self, text="Import your ChatGPT history, then search and read it locally.").pack(pady=(0, 10))

        self.tabs = ttk.Notebook(self)
        self.tabs.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.import_tab = ttk.Frame(self.tabs)
        self.browse_tab = ttk.Frame(self.tabs)
        self.tabs.add(self.import_tab, text="Import / Update")
        self.tabs.add(self.browse_tab, text="Browse Archive")
        self._build_import_tab()
        self._build_browse_tab()

    def _build_import_tab(self):
        frame = ttk.Frame(self.import_tab)
        frame.pack(fill="x", padx=12, pady=14)
        frame.columnconfigure(1, weight=1)

        ttk.Label(frame, text="ChatGPT export folder:").grid(row=0, column=0, sticky="w", pady=6)
        ttk.Entry(frame, textvariable=self.source).grid(row=0, column=1, sticky="ew", padx=8)
        ttk.Button(frame, text="Choose…", command=self.choose_source).grid(row=0, column=2)

        ttk.Label(frame, text="Archive database:").grid(row=1, column=0, sticky="w", pady=6)
        ttk.Entry(frame, textvariable=self.database).grid(row=1, column=1, sticky="ew", padx=8)
        ttk.Button(frame, text="Choose…", command=self.choose_database).grid(row=1, column=2)

        buttons = ttk.Frame(self.import_tab)
        buttons.pack(pady=4)
        self.start = ttk.Button(buttons, text="Import / Update Archive", command=self.run_import)
        self.start.pack(side="left", padx=5)
        ttk.Button(buttons, text="Browse Existing Archive…", command=self.choose_existing_database).pack(side="left", padx=5)

        self.bar = ttk.Progressbar(self.import_tab, mode="indeterminate")
        self.bar.pack(fill="x", padx=24, pady=(4, 8))

        self.log = tk.Text(self.import_tab, height=20, wrap="word", state="disabled", font=("Consolas", 9))
        self.log.pack(fill="both", expand=True, padx=16, pady=(0, 16))

    def _build_browse_tab(self):
        top = ttk.Frame(self.browse_tab)
        top.pack(fill="x", padx=10, pady=10)
        top.columnconfigure(1, weight=1)
        ttk.Label(top, text="Database:").grid(row=0, column=0, sticky="w")
        ttk.Entry(top, textvariable=self.database).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(top, text="Open…", command=self.choose_existing_database).grid(row=0, column=2)

        searchbar = ttk.Frame(self.browse_tab)
        searchbar.pack(fill="x", padx=10, pady=(0, 3))
        searchbar.columnconfigure(0, weight=1)
        entry = ttk.Entry(searchbar, textvariable=self.search_text)
        entry.grid(row=0, column=0, sticky="ew")
        entry.bind("<Return>", lambda _e: self.run_search())
        ttk.Button(searchbar, text="Search", command=self.run_search).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(searchbar, text="Recent", command=self.show_recent).grid(row=0, column=2, padx=(6, 0))
        ttk.Checkbutton(searchbar, text="Search alternate branches", variable=self.search_all_branches).grid(row=0, column=3, padx=(12, 0))
        ttk.Button(searchbar, text="Advanced…", command=self.open_advanced).grid(row=0, column=4, padx=(8, 0))

        self.search_help = ttk.Label(
            self.browse_tab,
            text=("Search uses the local full-text index across conversation titles and message text. "
                  "‘Why it matched’ shows the best matching message or response-activity excerpt; [brackets] mark matching terms. "
                  "Results load in chunks as you scroll. Column sorting applies to the full result set."),
            foreground="#555555",
            wraplength=1160,
        )
        self.search_help.pack(fill="x", padx=12, pady=(0, 4))

        self.result_status = ttk.Label(self.browse_tab, text="", foreground="#666666")
        self.result_status.pack(fill="x", padx=12, pady=(0, 5))

        pane = ttk.Panedwindow(self.browse_tab, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=(0, 10))

        left = ttk.Frame(pane)
        right = ttk.Frame(pane)
        pane.add(left, weight=2)
        pane.add(right, weight=5)

        cols = ("date", "title", "branch", "snippet")
        self.results = ttk.Treeview(left, columns=cols, show="headings", selectmode="browse")
        self._set_heading("date", "Updated")
        self._set_heading("title", "Conversation")
        self._set_heading("branch", "Alt")
        self._set_heading("snippet", "Why it matched")
        self.results.column("date", width=125, stretch=False)
        self.results.column("title", width=270)
        self.results.column("branch", width=45, stretch=False, anchor="center")
        self.results.column("snippet", width=380)

        self.results_scroll = ttk.Scrollbar(left, orient="vertical", command=self.results.yview)
        self.results.configure(yscrollcommand=self._on_results_scroll)
        self.results.pack(side="left", fill="both", expand=True)
        self.results_scroll.pack(side="right", fill="y")
        self.results.bind("<<TreeviewSelect>>", self.open_selected)
        self.results.bind("<Double-1>", self.open_selected)
        self.results.bind("<MouseWheel>", lambda _e: self.after_idle(self._maybe_load_more))
        self.results.bind("<ButtonRelease-1>", lambda _e: self.after_idle(self._maybe_load_more))

        header = ttk.Frame(right)
        header.pack(fill="x")
        self.conv_title = ttk.Label(header, text="Choose a conversation", font=("Segoe UI", 13, "bold"))
        self.conv_title.pack(anchor="w")
        self.conv_meta = ttk.Label(header, text="")
        self.conv_meta.pack(anchor="w", pady=(2, 6))

        text_frame = ttk.Frame(right)
        text_frame.pack(fill="both", expand=True)
        self.transcript = tk.Text(text_frame, wrap="word", font=("Segoe UI", 10), state="disabled")
        ty = ttk.Scrollbar(text_frame, orient="vertical", command=self.transcript.yview)
        self.transcript.configure(yscrollcommand=ty.set)
        self.transcript.pack(side="left", fill="both", expand=True)
        ty.pack(side="right", fill="y")

        self.transcript.tag_configure("speaker", font=("Segoe UI", 10, "bold"), spacing1=12)
        self.transcript.tag_configure("time", font=("Segoe UI", 8), foreground="#666666")
        self.transcript.tag_configure("body", spacing3=7)
        self.transcript.tag_configure(
            "activity",
            font=("Segoe UI", 9),
            foreground="#555555",
            background="#f2f2f2",
            lmargin1=12,
            lmargin2=12,
            rmargin=12,
            spacing1=3,
            spacing3=5,
        )
        self.transcript.tag_configure(
            "internal",
            font=("Consolas", 8),
            foreground="#666666",
            background="#f7f7f7",
            lmargin1=12,
            lmargin2=12,
            rmargin=12,
            spacing1=3,
            spacing3=5,
        )
        self.transcript.tag_configure("source", font=("Segoe UI", 8), foreground="#666666", spacing3=8)

    def _set_heading(self, column, label):
        self.results.heading(column, text=label, command=lambda c=column: self.sort_results(c))

    def _base_heading_label(self, column):
        return {
            "date": "Updated",
            "title": "Conversation",
            "branch": "Alt",
            "snippet": "Why it matched",
        }[column]

    def _on_results_scroll(self, first, last):
        self.results_scroll.set(first, last)
        try:
            if float(last) >= 0.96:
                self.after_idle(self._append_next_page)
        except Exception:
            pass

    def _maybe_load_more(self):
        try:
            _first, last = self.results.yview()
            if last >= 0.96:
                self._append_next_page()
        except Exception:
            pass

    def sort_results(self, column):
        if not self.total_hits:
            return
        if self.sort_column == column:
            self.sort_reverse = not self.sort_reverse
        else:
            self.sort_column = column
            self.sort_reverse = column in {"date", "branch"}

        self._reload_results()
        for c in ("date", "title", "branch", "snippet"):
            label = self._base_heading_label(c)
            if c == self.sort_column:
                label += " ▼" if self.sort_reverse else " ▲"
            self._set_heading(c, label)

    def open_advanced(self):
        win = tk.Toplevel(self)
        win.title("Advanced Browser Settings")
        win.transient(self)
        win.resizable(False, False)
        body = ttk.Frame(win, padding=14)
        body.pack(fill="both", expand=True)

        ttk.Label(body, text="Display", font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(0, 8))

        ttk.Checkbutton(
            body,
            text="Show raw citation / UI markers",
            variable=self.show_raw_citations,
            command=self._refresh_all_display,
        ).pack(anchor="w")
        ttk.Label(
            body,
            text=("Off by default. Citation and rich-UI control tokens are cleaned in both transcripts and ‘Why it matched’. "
                  "The exact source text remains stored in the archive."),
            foreground="#555555",
            wraplength=500,
        ).pack(anchor="w", padx=(22, 0), pady=(2, 9))

        ttk.Checkbutton(
            body,
            text="Show resolved file source notes",
            variable=self.show_source_notes,
            command=self._refresh_open_conversation,
        ).pack(anchor="w")
        ttk.Label(
            body,
            text="When the export preserves file provenance, show a readable filename/page/line note below the message.",
            foreground="#555555",
            wraplength=500,
        ).pack(anchor="w", padx=(22, 0), pady=(2, 9))

        ttk.Checkbutton(
            body,
            text="Show response activity",
            variable=self.show_response_activity,
            command=self._refresh_open_conversation,
        ).pack(anchor="w")
        ttk.Label(
            body,
            text=("Shows compact ChatGPT-like activity such as search/thinking summaries and ‘Worked for …’ above the answer, "
                  "instead of treating them as separate conversation turns."),
            foreground="#555555",
            wraplength=500,
        ).pack(anchor="w", padx=(22, 0), pady=(2, 9))

        ttk.Checkbutton(
            body,
            text="Show export-internal activity records separately",
            variable=self.show_export_internals,
            command=self._refresh_open_conversation,
        ).pack(anchor="w")
        ttk.Label(
            body,
            text=("Diagnostic view. Shows preserved thought-summary/reasoning-recap records as separate blocks. "
                  "It does not expose hidden reasoning text."),
            foreground="#555555",
            wraplength=500,
        ).pack(anchor="w", padx=(22, 0), pady=(2, 10))

        ttk.Button(body, text="Close", command=win.destroy).pack(anchor="e", pady=(4, 0))

    def choose_source(self):
        p = filedialog.askdirectory(title="Choose the unzipped ChatGPT export folder")
        if p:
            self.source.set(p)
            if not self.database.get():
                self.database.set(str(Path(p) / "continuity_diary.sqlite3"))

    def choose_database(self):
        p = filedialog.asksaveasfilename(
            title="Choose or create the Continuity Diary database",
            defaultextension=".sqlite3",
            filetypes=[("SQLite database", "*.sqlite3"), ("All files", "*.*")],
        )
        if p:
            self.database.set(p)

    def choose_existing_database(self):
        p = filedialog.askopenfilename(
            title="Open a Continuity Diary database",
            filetypes=[("SQLite database", "*.sqlite3 *.sqlite *.db"), ("All files", "*.*")],
        )
        if p:
            self.database.set(p)
            self.tabs.select(self.browse_tab)
            self.show_recent()

    def write(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def run_import(self):
        if not self.source.get() or not self.database.get():
            messagebox.showerror("Missing path", "Choose the ChatGPT export folder and archive database first.")
            return
        self.start.configure(state="disabled")
        self.bar.start(10)
        self.write("Starting import…")

        def worker():
            try:
                summary = import_export(Path(self.source.get()), Path(self.database.get()), lambda s: self.q.put(("log", s)))
                self.q.put(("done", summary))
            except Exception as exc:
                self.q.put(("error", exc))
        threading.Thread(target=worker, daemon=True).start()

    def _db_ok(self):
        p = Path(self.database.get()) if self.database.get() else None
        if not p or not p.exists():
            messagebox.showerror("Archive not found", "Open or create a Continuity Diary SQLite database first.")
            return None
        return p

    def show_recent(self):
        self.search_text.set("")
        self.run_search()

    def run_search(self):
        db = self._db_ok()
        if not db:
            return
        self.sort_column = None
        self.sort_reverse = False
        for c in ("date", "title", "branch", "snippet"):
            self._set_heading(c, self._base_heading_label(c))
        self._reload_results()

    def _reload_results(self):
        db = self._db_ok()
        if not db:
            return
        try:
            hits, total = search_conversations_page(
                db,
                self.search_text.get(),
                offset=0,
                limit=self.PAGE_SIZE,
                active_only=not self.search_all_branches.get(),
                sort_column=self.sort_column,
                reverse=self.sort_reverse,
            )
        except Exception as exc:
            messagebox.showerror("Search failed", str(exc))
            return

        self.current_hits = hits
        self.total_hits = total
        self.loaded_count = len(hits)
        self.hit_by_item.clear()
        for item in self.results.get_children():
            self.results.delete(item)
        self._insert_hits(hits)
        self._update_result_status()

        if not total:
            self.conv_title.configure(text="No conversations found")
            self.conv_meta.configure(text="")
            self._set_transcript("Try a different search term.")

    def _insert_hits(self, hits):
        for hit in hits:
            snippet = search_snippet_for_display(hit, self.show_raw_citations.get())
            iid = self.results.insert("", "end", values=(
                fmt_time(hit.update_time or hit.create_time),
                hit.title,
                hit.off_branch_messages,
                snippet[:240],
            ))
            self.hit_by_item[iid] = hit

    def _append_next_page(self, update_status=True):
        if self._loading_page or self.loaded_count >= self.total_hits:
            return
        db = self._db_ok()
        if not db:
            return
        self._loading_page = True
        try:
            hits, total = search_conversations_page(
                db,
                self.search_text.get(),
                offset=self.loaded_count,
                limit=self.PAGE_SIZE,
                active_only=not self.search_all_branches.get(),
                sort_column=self.sort_column,
                reverse=self.sort_reverse,
            )
            self.total_hits = total
            self.current_hits.extend(hits)
            self._insert_hits(hits)
            self.loaded_count += len(hits)
            if update_status:
                self._update_result_status()
        except Exception as exc:
            messagebox.showerror("Could not load more results", str(exc))
        finally:
            self._loading_page = False

    def _update_result_status(self):
        total = self.total_hits
        if not total:
            self.result_status.configure(text="0 conversations")
            return
        if self.loaded_count < total:
            self.result_status.configure(text=f"Showing {self.loaded_count:,} of {total:,} conversations — scroll for more")
        else:
            self.result_status.configure(text=f"Showing all {total:,} conversations")

    def open_selected(self, _event=None):
        selected = self.results.selection()
        if not selected:
            return
        hit = self.hit_by_item.get(selected[0])
        if not hit:
            return
        self._open_conversation(hit.conversation_id)

    def _refresh_all_display(self):
        # Marker visibility affects both transcript text and Why-it-matched snippets.
        # Re-run the current database query so the list stays consistent with the
        # selected full-set sort order.
        if self.total_hits:
            previously_loaded = self.loaded_count
            self._reload_results()
            while self.loaded_count < min(previously_loaded, self.total_hits):
                self._append_next_page(update_status=False)
            self._update_result_status()
        self._refresh_open_conversation()

    def _refresh_open_conversation(self):
        selected = self.results.selection()
        if not selected:
            return
        hit = self.hit_by_item.get(selected[0])
        if hit:
            self._open_conversation(hit.conversation_id)

    def _open_conversation(self, conversation_id):
        db = self._db_ok()
        if not db:
            return
        try:
            info = conversation_info(db, conversation_id)
            rows = get_transcript(db, conversation_id, active_only=True)
        except Exception as exc:
            messagebox.showerror("Could not open conversation", str(exc))
            return
        if not info:
            return

        self.conv_title.configure(text=info["title"])
        meta = f"Created {fmt_time(info['create_time'])}   •   Updated {fmt_time(info['update_time'])}   •   {info['active_count']} preserved active-path records"
        if info["off_branch_count"]:
            meta += f"   •   {info['off_branch_count']} alternate-branch records preserved"
        meta += f"   •   {info['source_file']}"
        self.conv_meta.configure(text=meta)
        self._render_transcript(rows)

    def _set_transcript(self, text):
        self.transcript.configure(state="normal")
        self.transcript.delete("1.0", "end")
        self.transcript.insert("end", text)
        self.transcript.configure(state="disabled")

    def _insert_activity(self, items):
        if not items or not self.show_response_activity.get():
            return
        self.transcript.insert("end", "Activity  " + "  •  ".join(items) + "\n", "activity")

    def _render_transcript(self, rows):
        self.transcript.configure(state="normal")
        self.transcript.delete("1.0", "end")

        turns = display_turns(rows, include_export_internals=self.show_export_internals.get())
        shown = 0
        for turn in turns:
            kind = turn.get("kind")

            if kind == "internal":
                self.transcript.insert("end", "CHATGPT ACTIVITY — export record\n", "speaker")
                if turn.get("create_time"):
                    self.transcript.insert("end", fmt_time(turn["create_time"]) + "\n", "time")
                descriptor = turn.get("content_type") or "internal"
                detail = turn.get("text") or descriptor
                self.transcript.insert("end", f"{descriptor}: {detail}\n", "internal")
                shown += 1
                continue

            if kind == "activity_only":
                self._insert_activity(turn.get("activity") or [])
                continue

            raw_text = (turn.get("text") or "").strip()
            if not raw_text:
                continue
            text = raw_text if self.show_raw_citations.get() else clean_display_text(raw_text)
            if not text and not turn.get("activity"):
                continue

            role = (turn.get("role") or "unknown").lower()
            label = {
                "user": "YOU",
                "assistant": "CHATGPT",
                "system": "SYSTEM",
                "developer": "DEVELOPER",
                "tool": "TOOL",
            }.get(role, role.upper())
            self.transcript.insert("end", label + "\n", "speaker")
            if turn.get("create_time"):
                self.transcript.insert("end", fmt_time(turn["create_time"]) + "\n", "time")

            if role == "assistant":
                self._insert_activity(turn.get("activity") or [])

            if text:
                self.transcript.insert("end", text + "\n", "body")

            if self.show_source_notes.get():
                for note in turn.get("file_sources") or []:
                    self.transcript.insert("end", "Source: " + source_note_text(note) + "\n", "source")
            shown += 1

        if not shown:
            self.transcript.insert("end", "This conversation has no visible text messages.")
        self.transcript.configure(state="disabled")
        self.transcript.yview_moveto(0)

    def _drain(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "log":
                    self.write(payload)
                elif kind == "done":
                    self.bar.stop()
                    self.start.configure(state="normal")
                    self.write(f"Done: {payload.conversations:,} conversations, {payload.messages:,} messages; "
                               f"{payload.off_branch_messages:,} off-branch messages preserved.")
                    messagebox.showinfo("Import complete", "Archive updated. The Browse Archive tab is ready.")
                    self.tabs.select(self.browse_tab)
                    self.show_recent()
                elif kind == "error":
                    self.bar.stop()
                    self.start.configure(state="normal")
                    self.write(f"ERROR: {payload}")
                    messagebox.showerror("Import failed", str(payload))
        except queue.Empty:
            pass
        self.after(100, self._drain)


if __name__ == "__main__":
    App().mainloop()
