"""Deterministic topic briefs built from cited excerpts and explicit record fields."""
from __future__ import annotations

import html
import json
import re
import sqlite3
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from .brain_sources import BrainFile, header_key, tokens
from .browser import clean_display_text, conversation_info, display_turns, get_transcript
from .contextual_retrieval import keywords, plan_question, points
from .continuity_memory import classify, sentences
from .markdown_view import runs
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
PAST_DECISIONS = "Decisions recorded in conversation"
PAST_CHANGES = "Changes recorded in conversation"
PAST_ACTIONS = "Actions mentioned in conversation"
PAST_QUESTIONS = "Questions recorded in conversation"
PAST_COMPLETIONS = "Completion statements in conversation"
KEY_EXCERPTS = "Relevant historical excerpts"
SECTIONS = (CURRENT, TASKS, QUESTIONS, PAST_CHANGES, PAST_DECISIONS, PAST_COMPLETIONS, PAST_ACTIONS, PAST_QUESTIONS,
            SUPERSEDED, CLOSED, REVIEW, LEDGER, ARCHIVE_HISTORY, WORKFLOW, KEY_EXCERPTS)
RECORDED_CLAIMS = {"decision": PAST_DECISIONS, "commitment": PAST_ACTIONS, "question": PAST_QUESTIONS,
                   "complete": PAST_COMPLETIONS, "correction": PAST_CHANGES}
BRIEF_REQUEST = re.compile(
    r"^\s*(?:catch me up (?:on|about)|(?:tell|remind) me about"
    r"|what did (?:we|i) (?:discuss|decide|say|plan) (?:about|for|on)"
    r"|what (?:do you know|can you find) about"
    r"|what(?:['’]s| is) (?:the (?:latest|current) (?:status|state) (?:of|on)|going on with))\s+", re.I)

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
        text = clean_display_text(turn["text"], preserve_layout=True)
        words = frozenset(tokens(text))
        if terms <= words or turn["message_id"] == hit.message_id:
            related.append((turn, text))
    if not related and turns and terms <= frozenset(tokens(hit.title)):
        related.append((turns[0], clean_display_text(turns[0]["text"], preserve_layout=True)))
    ranked = sorted(related, key=lambda pair: (
        terms <= frozenset(tokens(pair[1])),
        pair[0]["message_id"] == hit.message_id,
        pair[0]["role"] == "user",
    ), reverse=True)
    selected = ranked[:4]
    if terms <= frozenset(tokens(hit.title)):
        featured = {turn["message_id"] for turn, _ in selected}
        adjacent = next((reply for current, reply in zip(turns, turns[1:])
                         if current["message_id"] in featured and current["role"] == "user"
                         and reply["role"] == "assistant" and reply["message_id"] not in featured), None)
        if adjacent:
            selected.append((adjacent, clean_display_text(adjacent["text"], preserve_layout=True)))
    for turn, text in selected:
        date = format_time(turn["create_time"])
        citation = Citation(ARCHIVE, Path(info["source_file"]).name, f"message {turn['message_id']}",
                            date=None if date == "Unknown" else date, conversation_id=hit.key,
                            message_id=turn["message_id"], role=turn["role"], archive_file=Path(db).name)
        yield Entry(ARCHIVE_HISTORY, hit.title, _markdown_passage(text, terms), citation)
        if turn["role"] == "user" and (terms <= frozenset(tokens(text)) or terms == frozenset(tokens(hit.title))):
            for quote in sentences(text):
                section = RECORDED_CLAIMS.get(classify(quote))
                if section and terms.intersection(tokens(quote)):
                    yield Entry(section, hit.title, quote, citation)
            for label, value in _marked_lines(text):
                if label in QUESTION_FIELDS | ACTION_FIELDS and _has_value(value):
                    # An archived mention is evidence of a commitment at the time.
                    yield Entry(REVIEW, f"Previously recorded {label.capitalize()}", value, citation)


def _markdown_passage(text, terms, width=840):
    if len(text) <= width:
        return text
    parts = text.splitlines(keepends=True)
    match = next((i for i, part in enumerate(parts) if terms.intersection(tokens(part))), 0)
    start = max(0, match - 2)
    passage = "".join(parts[start:])
    if len(passage) > width:
        boundary = passage.rfind("\n", 0, width)
        end = boundary if boundary > width // 2 else width
        passage = passage[:end] + "\n…"
    return ("…\n\n" if start else "") + passage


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


def _brief_query(topic):
    subject = BRIEF_REQUEST.sub("", topic, count=1)
    if subject != topic:
        subject = re.split(r"[,;?]|\band (?:what|who|where|when|how)\b", subject, maxsplit=1, flags=re.I)[0]
    return (" ".join(keywords(subject)) or subject) if subject != topic or "?" in topic else topic


def build_brief(db: Path | None, brain: tuple[BrainFile, ...], topic: str, per_source=12,
                *, continuity=None, timings=None) -> Brief:
    topic = topic.strip()
    query = _brief_query(topic)
    terms = frozenset(tokens(query))
    if not terms:
        raise ValueError("Enter a topic to build a continuity brief.")
    started = time.perf_counter()
    hits, counts, errors = search(db, brain, query, size=per_source)
    if counts.get("CURRENT", 0) > per_source:
        # The primary brief should cover all matched open-loop rows in normal-sized sheets.
        more, _, current_errors = search(db, brain, query, source="CURRENT", size=100)
        if not current_errors:
            hits = [hit for hit in hits if hit.source != "CURRENT"] + more
        errors.update(current_errors)
    if timings is not None:
        timings["lookup_ms"] = round((time.perf_counter() - started) * 1000, 1)
    started = time.perf_counter()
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
    if timings is not None:
        timings["evidence_ms"] = round((time.perf_counter() - started) * 1000, 1)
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


def brief_highlights(brief):
    """Choose a small set of traceable excerpts, leaving every entry in the evidence view."""
    groups = {}
    used_text, used_messages = set(), set()
    historical = {LEDGER, ARCHIVE_HISTORY}
    topic = frozenset(tokens(_brief_query(brief.topic)))
    coverage = Counter(entry.citation.conversation_id for entry in brief.entries
                       if entry.section == ARCHIVE_HISTORY and entry.citation.role == "user"
                       and topic <= frozenset(tokens(entry.text)))
    shown_threads = set()
    for section in SECTIONS:
        if section == WORKFLOW:
            continue
        limit = 3 if section in {CURRENT, TASKS, QUESTIONS, ARCHIVE_HISTORY} else 2
        matching = [(index, entry) for index, entry in enumerate(brief.entries, 1) if entry.section == section]
        if section in RECORDED_CLAIMS.values():
            matching.sort(key=lambda item: item[1].citation.date or "", reverse=True)
        elif section == ARCHIVE_HISTORY:
            matching.sort(key=lambda item: (
                item[1].citation.role == "user" and topic <= frozenset(tokens(item[1].text)),
                min(coverage[item[1].citation.conversation_id], 3),
                item[1].citation.role == "user",
            ), reverse=True)
        for index, entry in matching:
            if len(groups.get(section, ())) >= limit:
                continue
            body = " ".join(entry.text.casefold().split())
            message = entry.citation.message_id
            thread = entry.citation.conversation_id
            if section == ARCHIVE_HISTORY and thread and thread in shown_threads:
                continue
            if not body or body in used_text or (section in historical and message in used_messages):
                continue
            used_text.add(body)
            if message:
                used_messages.add(message)
            if thread:
                shown_threads.add(thread)
            groups.setdefault(section, []).append((index, entry))
        if sum(map(len, groups.values())) >= 8:
            break
    highlights = []
    for section, entries in groups.items():
        heading = KEY_EXCERPTS if section in historical else section
        highlights.extend((heading, i, entry) for i, entry in entries)
    return highlights[:8]


def render_overview(brief, markdown=False, *, native=False):
    escape = _markdown_text if markdown and not native else str
    if native:
        escape = lambda text: re.sub(r'([\\*\x60_#\[\]~])', r'\\\1', text)
    prefix = "## " if markdown else ""
    lines = [("# " if markdown else "") + f"Continuity brief · {escape(brief.topic)}", ""]
    if not any(item.section in {CURRENT, TASKS, QUESTIONS, CLOSED} for item in brief.entries):
        lines.extend([prefix + "Current state and uncertainty",
                      "These records do not establish current status or what is still outstanding.", ""])
    if any("could not" in note.casefold() or "unavailable" in note.casefold() for note in brief.notes):
        lines.extend(["Some sources could not be read. Check the evidence notes.", ""])
    previous = None
    for heading, number, entry in brief_highlights(brief):
        if heading != previous:
            lines.extend([prefix + heading, ""])
            previous = heading
        plaintext = "".join(piece for piece, _ in runs(entry.text))
        quote = excerpt(plaintext, tokens(brief.topic), width=195)
        detail = ", ".join(part for part in (entry.citation.date[:10] if entry.citation.date else "",
                                             entry.citation.role.title() if entry.citation.role else "") if part)
        date = f" ({detail})" if detail else ""
        title = escape(entry.label[:88])
        lines.extend([f"[{number}] " + (f"**{title}**" if markdown else title) + date, escape(quote), ""])
    if previous is None:
        lines.extend(["No matching evidence surfaced. Try a more specific name or a phrase from the conversation.", ""])
    lines.append(f"Evidence collected · {len(brief.entries)} entries")
    return "\n".join(lines) + "\n"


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
        refs = [f"- [{number}] {_markdown_text(citation_text(entry.citation))}"
                for _, number, entry in brief_highlights(brief)]
        text = render_overview(brief, markdown=True)
        if refs:
            text += "\n## Source references\n\n" + "\n".join(refs) + "\n"
    else:
        raise ValueError("Choose a .md or .json brief export.")
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(text)
