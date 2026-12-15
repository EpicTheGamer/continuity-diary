"""Deterministic topic briefs built from cited excerpts and explicit record fields."""
from __future__ import annotations

import html
import json
import re
import sqlite3
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from .brain_sources import BrainFile, header_key, tokens
from .browser import clean_display_text, conversation_info, display_turns, get_transcript
from .contextual_retrieval import plan_question, points
from .retrieval import ARCHIVE, excerpt, format_time, search


CURRENT = "Current state and decisions"
QUESTIONS = "Open questions"
TASKS = "Outstanding obligations and next actions"
SUPERSEDED = "Superseded records"
CLOSED = "Closed or completed records"
REVIEW = "Items to review"
LEDGER = "Ledger history"
ARCHIVE_HISTORY = "Other historical evidence"
WORKFLOW = "Workflow references"
LOCAL_CONTINUITY = "Local continuity"
SECTIONS = (CURRENT, QUESTIONS, TASKS, SUPERSEDED, CLOSED, REVIEW, LEDGER, ARCHIVE_HISTORY, WORKFLOW)

QUESTION_FIELDS = {"open question", "open questions", "unresolved question", "unresolved questions",
                   "outstanding question", "blocked on", "blocker", "blockers"}
ACTION_FIELDS = {"next action", "next actions", "next step", "next steps", "obligation",
                 "obligations", "outstanding obligation", "outstanding obligations",
                 "action item", "action items", "follow up", "follow ups", "to do", "todo",
                 "next"}
STATE_FIELDS = {"current state", "current decision", "decision", "decisions", "outcome",
                "current", "summary", "details", "notes", "description", "update",
                "detailed context evidence", "context notes"}
STATUSES = {
    SUPERSEDED: {"superseded", "replaced", "obsolete"},
    CLOSED: {"complete", "completed", "done", "resolved", "closed", "cancelled", "canceled"},
}
OPEN_STATUSES = {"open", "pending", "unresolved", "outstanding", "in progress", "blocked", "to do",
                 "active", "waiting", "ongoing", "on hold", "paused"}
LABEL_LINE = re.compile(r"^[ \t]*(?:[-*•]\s+)?(?:\*\*)?([^:\n]{1,54}?)(?::\*\*|\*\*:|:|\s+[–—-])\s+(.+)$")
EMPTY_MARKERS = {"", "none", "n a", "na", "no", "no outstanding items", "no open questions"}


@dataclass(frozen=True)
class Citation:
    source: str
    file: str
    location: str
    sha256: str | None = None
    date: str | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    role: str | None = None
    archive_file: str | None = None


@dataclass(frozen=True)
class Entry:
    section: str
    label: str
    text: str
    citation: Citation
    record_id: str | None = None
    related_citation: Citation | None = None


@dataclass
class Brief:
    topic: str
    counts: dict[str, int]
    examined: dict[str, int]
    entries: list[Entry]
    notes: list[str]


def _explicit_fields(fields):
    for label, value in fields:
        key = header_key(label)
        if key in QUESTION_FIELDS | ACTION_FIELDS | STATE_FIELDS | {"status", "superseded by", "supersedes"}:
            yield key, value
        if key in STATE_FIELDS | {"original text", "page text", "content", "entry", "text"}:
            yield from _marked_lines(value)
        if key == "status next step":
            yield from _marked_lines(value)


def _marked_lines(text):
    for line in text.splitlines():
        match = LABEL_LINE.match(line)
        if match:
            label, value = match.groups()
            key = header_key(label)
            if key in QUESTION_FIELDS | ACTION_FIELDS | {"decision", "current state", "superseded by", "supersedes"}:
                yield key, value.strip()


def _has_value(value):
    return header_key(value) not in EMPTY_MARKERS and not value.lstrip().startswith("=")


def _status_key(value):
    # Sheets often add a dated or explanatory qualifier after a status label.
    if re.search(r'\b(?:reopened|reopen|still open)\b', value, flags=re.IGNORECASE):
        return header_key(value)
    return header_key(re.split(r"\s+[–—-]\s+|\s*[:(;,]\s*", value, maxsplit=1)[0])


def _row_entries(row, citation):
    fields = {header_key(label): value for label, value in row.fields}
    record_id = next((fields[k] for k in ("item id", "record id", "id", "entry id", "archive id") if k in fields), None)
    status = next((fields[k] for k in ("status", "record status", "state", "status next step") if k in fields), "")
    status_key = _status_key(status)
    kind = header_key(next((fields[k] for k in ("type", "record type", "kind", "entry type") if k in fields), ""))
    explicit = list(_explicit_fields(row.fields))
    terminal = next((category for category, flags in STATUSES.items() if status_key in flags), None)
    if any(key == "superseded by" and _has_value(text) for key, text in explicit):
        terminal = SUPERSEDED
    if terminal:
        evidence = "\n".join(f"{label}: {value}" for label, value in row.fields)
        yield Entry(terminal, excerpt(row.title, width=120), evidence, citation, record_id)
        return

    if row.source != "CURRENT":
        category = LEDGER if row.source == "LEDGER" else WORKFLOW if row.source == "START HERE" else ARCHIVE_HISTORY
        # Preserve ledger fields such as status, links, and dates beside the description.
        evidence = ("\n".join(f"{label}: {value}" for label, value in row.fields)
                    if category == LEDGER else excerpt(row.text, width=850))
        yield Entry(category, excerpt(row.title, width=120), evidence, citation, record_id)
        if category == LEDGER:
            for label, text in explicit:
                if label in QUESTION_FIELDS | ACTION_FIELDS and _has_value(text):
                    yield Entry(REVIEW, f"Previously recorded {label.capitalize()}", text, citation, record_id)
        return

    controls = {"id", "record id", "item id", "topic id", "topic", "subject", "project", "title", "open loop priority",
                "status", "record status", "type", "record type", "kind", "entry type"}
    context = "\n".join(f"{label}: {value}" for label, value in row.fields
                        if header_key(label) not in controls and _has_value(value))
    if status:
        context = f"Status: {status}" + (f"\n{context}" if context else "")
    question_kind = kind in {"question", "open question", "unresolved question"} or row.title.rstrip().endswith("?")
    action_kind = kind in {"action", "action item", "task", "obligation", "next step"}
    if question_kind or action_kind:
        category = QUESTIONS if question_kind else TASKS
        if status_key not in OPEN_STATUSES and kind not in {"open question", "unresolved question"}:
            category = REVIEW
        yield Entry(category, row.title, context or row.title, citation, record_id)
    else:
        content = [(label, value) for label, value in row.fields
                   if header_key(label) not in controls | QUESTION_FIELDS | ACTION_FIELDS and _has_value(value)]
        if content or status:
            state = "\n".join(f"{label}: {value}" for label, value in content)
            if status:
                state = f"Status: {status}" + (f"\n{state}" if state else "")
            yield Entry(CURRENT, row.title, state, citation, record_id)
    for label, text in explicit:
        if label in QUESTION_FIELDS and _has_value(text):
            yield Entry(QUESTIONS, label.capitalize(), text, citation, record_id)
        elif label in ACTION_FIELDS and _has_value(text):
            yield Entry(TASKS, label.capitalize(), text, citation, record_id)


def _conversation_entries(db, hit, terms):
    info = conversation_info(db, hit.key)
    if info is None:
        raise ValueError("Conversation disappeared from the archive.")
    turns = [turn for turn in display_turns(get_transcript(db, hit.key))
             if turn["kind"] == "message" and turn["role"] in {"user", "assistant"}]
    related = []
    for turn in turns:
        text = clean_display_text(turn["text"])
        words = frozenset(tokens(text))
        if terms <= words or turn["message_id"] == hit.message_id:
            related.append((turn, text))
    if not related and turns and terms <= frozenset(tokens(hit.title)):
        related.append((turns[0], clean_display_text(turns[0]["text"])))
    ranked = sorted(related, key=lambda pair: (
        terms <= frozenset(tokens(pair[1])),
        pair[0]["message_id"] == hit.message_id,
        pair[0]["role"] == "user",
    ), reverse=True)
    for turn, text in ranked[:4]:
        date = format_time(turn["create_time"])
        citation = Citation(ARCHIVE, Path(info["source_file"]).name, f"message {turn['message_id']}",
                            date=None if date == "Unknown" else date, conversation_id=hit.key,
                            message_id=turn["message_id"], role=turn["role"], archive_file=Path(db).name)
        yield Entry(ARCHIVE_HISTORY, hit.title, excerpt(text, terms, width=620), citation)
        if turn["role"] == "user" and (terms <= frozenset(tokens(text)) or terms == frozenset(tokens(hit.title))):
            for label, value in _marked_lines(text):
                if label in QUESTION_FIELDS | ACTION_FIELDS and _has_value(value):
                    # An archived mention is evidence of a commitment at the time.
                    yield Entry(REVIEW, f"Previously recorded {label.capitalize()}", value, citation)


def _local_entries(store, topic):
    plan = plan_question(topic)
    events = [item for item in store.events(include_history=True) if not item["void"]]
    successors = {item["previous"]: item for item in events if item["previous"] is not None}
    sections = {"current": CURRENT, "completed": CLOSED, "review": REVIEW, "recorded": ARCHIVE_HISTORY}
    citations = {item["id"]: Citation(
        LOCAL_CONTINUITY, store.path.name, f"message {item['turn']} · event {item['id']}",
        date=datetime.fromtimestamp(item["created"]).astimezone().isoformat(timespec="minutes"),
        conversation_id=item["thread"], message_id=item["turn"], role="user", archive_file=store.path.name,
    ) for item in events}
    for item in events:
        if not any(points("", frozenset(tokens(item["quote"])), part) for part in plan.topics):
            continue
        linked = successors.get(item["id"])
        if linked:
            section = CLOSED if linked["state"] == "completed" else SUPERSEDED
        elif item["state"] == "open":
            section = QUESTIONS if item["kind"] == "question" else TASKS
        else:
            section = sections.get(item["state"], REVIEW)
        wording = item["quote"]
        if item["deadline"]:
            wording += f"\nRecorded deadline: {item['deadline']}"
        yield Entry(section, f"Recorded {item['kind']}", wording, citations[item["id"]],
                    str(item["id"]), citations[linked["id"]] if linked else None)


def build_brief(db: Path | None, brain: tuple[BrainFile, ...], topic: str, per_source=12,
                *, continuity=None) -> Brief:
    topic = topic.strip()
    terms = frozenset(tokens(topic))
    if not terms:
        raise ValueError("Enter a topic to build a continuity brief.")
    hits, counts, errors = search(db, brain, topic, size=per_source)
    if counts.get("CURRENT", 0) > per_source:
        # The primary brief should cover all matched open-loop rows in normal-sized sheets.
        more, _, current_errors = search(db, brain, topic, source="CURRENT", size=100)
        if not current_errors:
            hits = [hit for hit in hits if hit.source != "CURRENT"] + more
        errors.update(current_errors)
    notes = [f"{name}: {message}" for name, message in errors.items()]
    examined = dict.fromkeys(counts, 0)
    entries = []
    files = {file.path: file for file in brain}
    seen = set()
    references = {}
    for hit in hits:
        try:
            if hit.source == ARCHIVE:
                records = list(_conversation_entries(db, hit, terms))
            else:
                file = files[hit.path]
                row = file.find(hit.source, int(hit.key))
                fields = {header_key(label): value for label, value in row.fields}
                date = next((fields[key] for key in ("date", "entry date", "last updated", "updated", "updated at",
                                                      "timestamp", "effective date") if key in fields), None)
                citation = Citation(row.source, file.path.name, row.location, file.sha256, date)
                records = list(_row_entries(row, citation))
                if row.source in {"CURRENT", "LEDGER"} and all(record.section != SUPERSEDED for record in records):
                    target = fields.get("supersedes", "").strip()
                    if target:
                        references.setdefault((file.sha256, target.casefold()), set()).add(citation)
        except (OSError, ValueError, sqlite3.Error) as exc:
            notes.append(f"{hit.source} {hit.key}: {exc}")
            continue
        examined[hit.source] += 1
        for entry in records:
            if entry not in seen:
                seen.add(entry)
                entries.append(entry)

    entries = _linked_supersessions(entries, references)
    current_files = {entry.citation.sha256 for entry in entries if entry.citation.source == "CURRENT"}
    if len(current_files) > 1:
        notes.append("Multiple local CURRENT sources matched. Review their records or remove earlier copies in Manage sources.")
        entries = [
            replace(entry, section=REVIEW, label=f"Local CURRENT · {entry.label}")
            if entry.section in {CURRENT, QUESTIONS, TASKS} else entry
            for entry in entries
        ]
    if not current_files:
        notes.append("No matching CURRENT records were found in the loaded workbooks.")
    if continuity:
        try:
            store = continuity()
            if store is not None:
                local_entries = list(_local_entries(store, topic))
                entries.extend(local_entries[:per_source])
                counts[LOCAL_CONTINUITY] = len(local_entries)
                examined[LOCAL_CONTINUITY] = min(len(local_entries), per_source)
                if local_entries and current_files:
                    notes.append("Local updates and workbook records have separate provenance. Review any disagreement in the sources.")
        except (OSError, ValueError, sqlite3.Error):
            notes.append("The local continuity store could not be read. Other sources are shown.")
    if not db:
        notes.append("No conversation archive was loaded.")
    if not brain:
        notes.append("No Brain Dump files were loaded.")
    if any(total > examined.get(source, 0) for source, total in counts.items()):
        notes.append("This brief uses a limited set of matches. Search opens the full result list.")
    for file in brain:
        if file.warnings:
            notes.append(f"{file.path.name}: {len(file.warnings)} pages were unavailable as text.")
    return Brief(topic, counts, examined, entries, notes)


def _linked_supersessions(entries, references):
    """Resolve only exact, unambiguous IDs within the same workbook."""
    locations = {}
    for entry in entries:
        if entry.record_id and entry.citation.source in {"CURRENT", "LEDGER"}:
            key = entry.citation.sha256, entry.record_id.strip().casefold()
            locations.setdefault(key, set()).add(entry.citation)
    result = []
    for entry in entries:
        key = entry.citation.sha256, (entry.record_id or "").strip().casefold()
        links = references.get(key, set()) - {entry.citation}
        if len(links) == 1 and len(locations.get(key, ())) == 1:
            result.append(replace(entry, section=SUPERSEDED, related_citation=next(iter(links))))
        else:
            result.append(entry)
    return result


def citation_text(citation):
    reference = f"{citation.file} · {citation.location}"
    if citation.date:
        reference += f" · {citation.date}"
    if citation.conversation_id:
        reference += f" · {citation.role} · conversation {citation.conversation_id} · archive {citation.archive_file}"
    if citation.sha256:
        reference += f" · SHA-256 {citation.sha256}"
    return reference


def _markdown_text(text):
    # Source content is inert in normal Markdown viewers, including links and HTML.
    return re.sub(r'([\\*\x60_{}\[\]()#+.!|~\-$])', r'\\\1', html.escape(text, quote=False))


def render_brief(brief: Brief, markdown=False) -> str:
    escape = _markdown_text if markdown else str
    prefix = "## " if markdown else ""
    text = [("# " if markdown else "") + f"Continuity brief · {escape(brief.topic)}", "",
            "CURRENT reflects the local copy. Verify present-day status in the live Sheet.",
            "Items to review may include past commitments whose present status is unknown.",
            "Sources may contain stale records or conflicting claims.", ""]
    text.extend(f"- {escape(source)} · {brief.examined.get(source, 0)} of {n} matches examined"
                for source, n in brief.counts.items())
    for note in brief.notes:
        text.append(f"- {escape(note)}")
    for category in SECTIONS:
        records = [entry for entry in brief.entries if entry.section == category]
        if not records and category not in {CURRENT, QUESTIONS, TASKS}:
            continue
        text.extend(["", prefix + category, ""])
        if not records:
            text.append("No explicit matching records found.")
        for entry in records:
            label = escape(entry.label)
            text.append(f"**{label}**" if markdown else label)
            for line in entry.text.splitlines():
                text.append(("> " if markdown else "  ") + escape(line))
            reference = escape(citation_text(entry.citation))
            text.append(f"Source · {reference}")
            if entry.related_citation:
                relation = "Completion record" if entry.section == CLOSED else "Superseding record"
                text.append(f"{relation} · {escape(citation_text(entry.related_citation))}")
            text.append("")
    return "\n".join(text).rstrip() + "\n"


def export_brief(brief: Brief, path: Path) -> None:
    if path.suffix.lower() == ".json":
        text = json.dumps({"schema_version": 1, **asdict(brief)}, ensure_ascii=False, indent=2) + "\n"
    elif path.suffix.lower() == ".md":
        text = render_brief(brief, markdown=True)
    else:
        raise ValueError("Choose a .md or .json brief export.")
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(text)
