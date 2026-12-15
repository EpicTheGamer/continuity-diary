"""Answer bounded questions about explicit, dated records in the local archive."""
from __future__ import annotations

import re
import sqlite3
import time
from collections import Counter
from contextlib import closing
from dataclasses import dataclass

from .brain_sources import tokens
from .brief import ARCHIVE, ARCHIVE_HISTORY, CURRENT, QUESTIONS, TASKS, Brief, Citation, Entry, _markdown_text, build_brief, citation_text
from .browser import connect, get_transcript
from .contextual_retrieval import keywords
from .continuity_memory import HEDGES, sentences
from .retrieval import excerpt, format_time

CHOICE = re.compile(r"^(?:(?:I|we) (?:decided|agreed|chose)(?: that)?|decision\s*:)\s*", re.I)
CHANGE = re.compile(r"^(?:actually[, ]|correction\s*:|update\s*:)\s*", re.I)
TASK = re.compile(r"^(?P<actor>I|we) (?:(?P<open>still need to|need to|have to|must)\s+)?"
                  r"(?P<verb>send|sent|collect|collected|submit|submitted|file|filed|ask|asked|"
                  r"email|emailed|call|called|pay|paid|reserve|reserved|print|printed)\s+(?P<body>.+)$", re.I)
VERBS = {"send": "sent", "collect": "collected", "submit": "submitted", "file": "filed",
         "ask": "asked", "email": "emailed", "call": "called", "pay": "paid",
         "reserve": "reserved", "print": "printed"}
REPLACED = re.compile(r"\s+(?:instead of|rather than|replacing)\s+(.+)$", re.I)
FOLLOWUP = re.compile(r"^(?:and\b|what about\b|how many\b|did (?:we|i)\b)|\b(?:it|that|them|this)\b", re.I)
ATTENDANCE = re.compile(r"\b(?:attendance|turnout|how many (?:people|guests|visitors)|how many came)\b", re.I)
ADMISSION = re.compile(r"\b(?:admission|admit|ticket(?:s|ing)?|walk[- ]in|free entry)\b", re.I)
CAPACITY = re.compile(r"\b(\d[\d,]*)\s+(?:seats?|places?)\s+(?:are |were )?available\b|\b(?:capacity|seating)\s+(?:is|was|of)\s+(\d[\d,]*)", re.I)
TURNOUT = re.compile(r"\b(\d[\d,]*)\s+(?:people|guests|visitors|attendees)\s+(?:actually\s+)?(?:attended|came|showed up)\b", re.I)
UNKNOWN = re.compile(r"\b(?:don[’']t|do not|didn[’']t|did not|still don[’']t|no)\b.{0,36}"
                     r"\b(?:know|have|final|confirmed|count)\b|\b(?:open question|unresolved question)\s*:", re.I)
CONDITIONAL = re.compile(r"\b(?:if|unless|whether|assuming|forecast|estimated|expected|maybe|should|might|could)\b", re.I)
NAMED_TITLE = re.compile(r'“([^”\n]{3,180})”|"([^"\n]{3,180})"')
REPORTED_ACTION = re.compile(r"^(?:I|we) (?:still need to|need to|have to|must)\s+", re.I)
PREFERENCE = re.compile(r"^I (?:prefer|would rather)\s+", re.I)
DECISION_INTENT = re.compile(r"\b(?:decide|decided|decision|settle|settled|direction)\b", re.I)
ACTION_INTENT = re.compile(r"\b(?:follow[- ]?up|next|need(?:ed)? to do|still need)\b", re.I)
PREFERENCE_INTENT = re.compile(r"\b(?:prefer|preferred|preference|rather)\b", re.I)
NAMED_FOLLOWUP = re.compile(r"\b(?:there|in that (?:thread|conversation))[.!?]*\s*$", re.I)
VENUE = re.compile(r"\b(?:venue|location|where)\b", re.I)
ACTION_QUERY = re.compile(r"\b(?:still open|outstanding|follow[- ]?up|what remains|next action|what do (?:i|we) need)\b", re.I)
IGNORED = {"did", "decide", "discuss", "signed", "know", "come", "came", "end", "catch", "left", "happen",
           "went", "admission", "attendance", "vendor", "venue", "complete", "how", "many", "people",
           "we", "i", "and", "about", "again", "it", "this", "them", "that", "which", "turnout",
           "ever", "settle", "settled", "resolve", "resolved"}
FOLLOWUP_ONLY = set(VERBS) | set(VERBS.values()) | {"attended", "guest", "guests", "seats", "capacity", "finished"}
PHRASE_BOUNDARIES = {"a", "an", "the", "and", "for", "on", "of", "to", "with", "about", "in", "at",
                     "are", "is", "did", "my", "our", "what", "how", "when", "where", "why", "whether"}


@dataclass(frozen=True)
class Line:
    kind: str
    text: str
    refs: tuple[int, ...] = ()


@dataclass(frozen=True)
class Statement:
    text: str
    ref: int
    date: str


@dataclass(frozen=True)
class Choice:
    slot: tuple[str, ...]
    value: str
    previous: str
    statement: Statement


@dataclass
class Answer:
    topic: str
    brief: Brief
    lines: list[Line]
    timings: dict
    named_title: str = ""


def _find_topic(db, question, previous):
    words = tuple(tokens(question))
    meaningful = set(keywords(question, limit=22)) - IGNORED
    if FOLLOWUP.search(question) and meaningful <= FOLLOWUP_ONLY:
        return (previous, False) if previous else ("", True)
    candidates = {words[start:start+width] for width in range(2, 6) for start in range(len(words)-width+1)
                  if words[start] not in PHRASE_BOUNDARIES and words[start+width-1] not in PHRASE_BOUNDARIES
                  and meaningful.intersection(words[start:start+width])}
    matches = Counter()
    title_matches = {}
    if db and candidates:
        with closing(connect(db)) as conn:
            for i, (title,) in enumerate(conn.execute("SELECT COALESCE(title,'') FROM conversations")):
                names = tuple(tokens(title))
                found = {names[start:start+n] for n in range(2, min(5, len(names))+1)
                         for start in range(len(names)-n+1)} & candidates
                matches.update(found)
                for phrase in found:
                    title_matches.setdefault(phrase, set()).add(i)
    if matches:
        ranked = sorted(matches, key=lambda phrase: (matches[phrase] > 1, len(phrase), matches[phrase], phrase), reverse=True)
        chosen = ranked[0]
        if any(not set(phrase).intersection(chosen) and not title_matches[phrase].intersection(title_matches[chosen])
               for phrase in ranked[1:]):
            return "", True
        return " ".join(chosen), False
    if previous and FOLLOWUP.search(question) and meaningful <= FOLLOWUP_ONLY:
        return previous, False
    if len(meaningful) < 2 and FOLLOWUP.search(question):
        return "", True
    return " ".join(word for word in words if word in meaningful), False


def _statements(brief):
    unique = {}
    for index, item in enumerate(brief.entries, 1):
        if item.citation.role != "user" or item.citation.source != ARCHIVE:
            continue
        for quote in sentences(item.text):
            if quote.endswith("…") or quote.startswith(("…", ">", '"', "“", "\x60")):
                continue
            key = tuple(tokens(quote))
            if key:
                unique.setdefault((key, item.citation.date), Statement(quote, index, item.citation.date or ""))
    return list(unique.values())


def _choice(item):
    leading = CHOICE.match(item.text) or CHANGE.match(item.text)
    if not leading or HEDGES.search(item.text) or CONDITIONAL.search(item.text) or item.text.endswith("?"):
        return None
    body = item.text[leading.end():].rstrip(". ")
    prior = ""
    if old := REPLACED.search(body):
        prior, body = old[1], body[:old.start()]
    fields = re.split(r"\s+(?:will use|would use|would start on|will start on|is|will be|would be)\s+", body,
                      maxsplit=1, flags=re.I)
    if len(fields) != 2:
        if CHOICE.match(item.text) and len(tokens(body)) >= 3:
            return Choice(("reported decision", *tokens(body)), body, "", item)
        return None
    subject, value = fields
    if re.search(r"\b(?:free|walk[- ]in|tickets?|admission)\b", value, re.I):
        slot = (*tokens(subject), "admission")
    elif re.search(r"\b(?:will use|would use|would start on|will start on)\b", body, re.I):
        slot = (*tokens(subject), "location")
    else:
        slot = tuple(tokens(subject))
    return Choice(slot, value, prior, item)


def _choices(statements, question):
    groups = {}
    for item in statements:
        if result := _choice(item):
            groups.setdefault(result.slot, []).append(result)
    output = []
    ask_venue = bool(VENUE.search(question))
    ask_admission = bool(ADMISSION.search(question))
    for slot, choices in groups.items():
        if ask_venue and not set(slot).intersection({"venue", "location"}):
            continue
        if ask_admission and "admission" not in slot:
            continue
        values = {tuple(tokens(item.value)): item for item in sorted(choices, key=lambda item: item.statement.date)}
        superseded = {}
        for item in values.values():
            prior = values.get(tuple(tokens(item.previous)))
            if prior and prior.statement.date and prior.statement.date < item.statement.date:
                superseded[tuple(tokens(prior.value))] = prior
        active = [item for key, item in values.items() if key not in superseded]
        if not active:
            continue
        if len(active) > 1:
            output.append(Line("Conflict", "The records name " + " and ".join(item.value for item in active[:3])
                               + "; they do not establish which choice stands.",
                               tuple(item.statement.ref for item in active[:3])))
        else:
            chosen = active[0]
            label = "Recorded decision" if not chosen.previous or superseded else "Recorded correction"
            output.append(Line(label, chosen.value + ".", (chosen.statement.ref,)))
            if superseded:
                output.append(Line("Superseded", "The earlier choice of "
                                   + " and ".join(item.value for item in superseded.values())
                                   + " was replaced by " + chosen.value + ".",
                                   tuple(item.statement.ref for item in superseded.values()) + (chosen.statement.ref,)))
    return output[:4]


def _actions(statements, question, topic):
    plans, done = {}, {}
    focus = set(keywords(question, limit=22)) - set(tokens(topic)) - IGNORED - set(VERBS) - set(VERBS.values())
    for item in sorted(statements, key=lambda item: item.date):
        match = TASK.match(item.text)
        if not match or HEDGES.search(item.text) or item.text.endswith("?") or re.search(r"\b(?:if|unless)\b", item.text, re.I):
            continue
        verb = match["verb"].casefold()
        body = re.split(r"\s+(?:by\s+\d{4}-\d\d-\d\d|this (?:morning|afternoon|evening)|today|yesterday|tomorrow)\b",
                        match["body"], maxsplit=1, flags=re.I)[0].rstrip(". ")
        words = tuple(word for word in tokens(body) if word not in {"a", "an", "the"})
        if not words:
            continue
        overlap = focus.intersection(words)
        if focus and not overlap:
            continue
        if match["open"] and verb in VERBS:
            plans[(VERBS[verb], words)] = (verb, body, item)
        elif not match["open"] and verb in VERBS.values():
            done[(verb, words)] = (verb, body, item)
    complete = []
    open_items = []
    for key, (verb, body, item) in done.items():
        plan = plans.get(key)
        if plan and (not item.date or not plan[2].date or item.date <= plan[2].date):
            continue
        links = (plan[2].ref, item.ref) if plan else (item.ref,)
        complete.append(Line("Completed", f"{verb.capitalize()} {body}.", links))
    for key, (verb, body, item) in plans.items():
        closure = done.get(key)
        if closure and item.date and closure[2].date and closure[2].date > item.date:
            continue
        wording = item.text.rstrip(". ") if re.search(r"\s+by\s+\d", item.text) else f"{verb.capitalize()} {body}"
        open_items.append(Line("Recorded follow-up", wording + ". No later completion was found.", (item.ref,)))
    return (complete + open_items)[:4]


def _attendance(statements):
    present = [(TURNOUT.search(item.text), item) for item in statements if not UNKNOWN.search(item.text)
               and not HEDGES.search(item.text) and not CONDITIONAL.search(item.text) and not item.text.endswith("?")]
    counts = {match[1]: item for match, item in present if match}
    if len(counts) == 1:
        value, item = next(iter(counts.items()))
        return [Line("Recorded attendance", f"{value} people attended.", (item.ref,))]
    if len(counts) > 1:
        return [Line("Conflict", "Recorded attendance counts disagree; final turnout is unknown.",
                     tuple(item.ref for item in list(counts.values())[:3]))]
    capacities = {match[1] or match[2]: item for item in statements
                  if not item.text.endswith("?") and not HEDGES.search(item.text)
                  and not CONDITIONAL.search(item.text) and not UNKNOWN.search(item.text)
                  and (match := CAPACITY.search(item.text))}
    uncertainty = next((item for item in reversed(statements)
                        if ATTENDANCE.search(item.text) and UNKNOWN.search(item.text)), None)
    if len(capacities) == 1:
        count, item = next(iter(capacities.items()))
        refs = (item.ref, uncertainty.ref) if uncertainty else (item.ref,)
        return [Line("Attendance unknown", f"The record gives {count} seats, but no confirmed turnout.", refs)]
    if len(capacities) > 1:
        return [Line("Attendance unknown", "Recorded seat counts disagree, and turnout is unconfirmed.",
                     tuple(item.ref for item in list(capacities.values())[:3]))]
    return [Line("Attendance unknown", "I found no confirmed turnout in the retrieved records.",
                 (uncertainty.ref,) if uncertainty else ())]


def _named_answer(db, question, titles, started):
    brief = Brief(question, {}, {}, [], [])
    lines = []
    with closing(connect(db)) as conn:
        named = [conn.execute("""SELECT conversation_id,title,source_file FROM conversations
                                 WHERE title=? COLLATE NOCASE LIMIT 2""", (title,)).fetchall() for title in titles]
    timings = {"routing_ms": round((time.perf_counter() - started) * 1000, 1)}
    if any(len(matches) != 1 for matches in named):
        return Answer("", brief, [Line("Clarification", "I could not identify one archive conversation per quoted title. "
                                       "Which exact conversation should I check?")], timings)
    started = time.perf_counter()
    intents = {kind for kind, pattern in (("decision", DECISION_INTENT), ("action", ACTION_INTENT),
                                         ("preference", PREFERENCE_INTENT)) if pattern.search(question)}
    ordered = len(titles) == 2 and bool(re.search(r"\bfirst\b.*\bsecond\b", question, re.I))
    for index, matches in enumerate(named):
        cid, title, filename = matches[0]
        wanted = ({"decision"} if index == 0 else {"action"}) if ordered and intents == {"decision", "action"} else intents
        stated = []
        for turn in get_transcript(db, cid):
            if turn["role"] != "user":
                continue
            for quote in sentences(turn["text"]):
                if quote.endswith("?") or HEDGES.search(quote) or CONDITIONAL.search(quote) or quote.startswith((">", '"', "“")):
                    continue
                found = [(kind, m) for kind, r in (("decision", CHOICE), ("action", REPORTED_ACTION),
                        ("preference", PREFERENCE)) if kind in wanted and (m := r.match(quote))]
                for kind, match in found:
                    detail = quote[match.end():].strip()
                    if detail:
                        stated.append((kind, detail, quote, turn))
        if not stated:
            lines.append(Line("Unknown", f"“{title}” did not supply an explicit user statement for that part."))
            continue
        for kind in ("decision", "action", "preference"):
            options = [item for item in stated if item[0] == kind]
            if not options:
                continue
            # Keep both incompatible reported choices visible rather than preferring one by recency alone.
            distinct = {}
            for item in options:
                distinct[tuple(tokens(item[1]))] = item
            picked = list(distinct.values())[-2:] if kind == "decision" else list(distinct.values())[-1:]
            for _, detail, quote, turn in picked:
                citation = Citation(ARCHIVE, filename, f"message {turn['message_id']}",
                                    date=format_time(turn["create_time"]), conversation_id=cid,
                                    message_id=turn["message_id"], role="user", archive_file=db.name)
                brief.entries.append(Entry(ARCHIVE_HISTORY, title, quote, citation))
                label = {"decision": "Recorded decision", "action": "Recorded follow-up",
                         "preference": "Recorded preference"}[kind]
                lines.append(Line(label, detail, (len(brief.entries),)))
            if kind == "decision" and len(picked) > 1:
                lines.append(Line("Uncertainty", "These are separate recorded decisions. Their order alone does not establish a replacement."))
    brief.counts[ARCHIVE] = brief.examined[ARCHIVE] = len(named)
    timings["evidence_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return Answer(titles[-1], brief, lines, timings, titles[0] if len(titles) == 1 else "")


def _topic_choices(brief):
    several = []
    seen = set()
    for i, entry in enumerate(brief.entries, 1):
        if entry.section != ARCHIVE_HISTORY or not entry.citation.conversation_id:
            continue
        key = entry.citation.conversation_id
        if key not in seen:
            seen.add(key)
            several.append(Line("Archived thread", entry.label, (i,)))
    if len(several) > 1:
        return [Line("Clarification", "Several conversations match this topic. Which thread should I recover?")
                ] + several[:3]
    return []


def answer_topic(db, brain, question, *, previous="", previous_title="", continuity=None):
    timings = {}
    if db is None and not brain and continuity is None:
        return Answer("", Brief(question, {}, {}, [], []),
                      [Line("No source open", "Open or import an archive before asking about earlier conversations.")],
                      timings)
    started = time.perf_counter()
    try:
        titles = [left or right for left, right in NAMED_TITLE.findall(question)]
        if not titles and previous_title and NAMED_FOLLOWUP.search(question):
            titles = [previous_title]
        if db and 1 <= len(titles) <= 2 and any(pattern.search(question)
                                               for pattern in (DECISION_INTENT, ACTION_INTENT, PREFERENCE_INTENT)):
            return _named_answer(db, question, titles, started)
        topic, ambiguous = _find_topic(db, question, previous)
    except (OSError, sqlite3.Error):
        return Answer("", Brief(question, {}, {}, [], ["The archive could not be searched."]),
                      [Line("Source unavailable", "I could not read the archive to verify an answer.")], timings)
    timings["routing_ms"] = round((time.perf_counter() - started) * 1000, 1)
    if ambiguous or not topic:
        return Answer("", Brief(question, {}, {}, [], []),
                      [Line("Clarification", "Which topic or conversation should I check?")], timings)
    brief = build_brief(db, brain, topic, timings=timings, continuity=continuity)
    if tokens(question) == tokens(topic) and len(tokens(topic)) <= 3 and (choices := _topic_choices(brief)):
        return Answer(topic, brief, choices, timings)
    started = time.perf_counter()
    statements = _statements(brief)
    actions = bool(TASK.search(question) or ACTION_QUERY.search(question)
                   or re.search(r"\b(?:form|submit|sent|send|collect|filed)\b", question, re.I))
    decision_only = bool(VENUE.search(question) or ADMISSION.search(question) or "vendor" in tokens(question))
    lines = []
    if not actions and (not ATTENDANCE.search(question) or ADMISSION.search(question)):
        lines.extend(_choices(statements, question))
    if ATTENDANCE.search(question):
        lines.extend(_attendance(statements))
    if actions:
        lines.extend(_actions(statements, question, topic))
        focus = set(keywords(question, limit=22)) - set(tokens(topic)) - IGNORED
        unresolved = next((item for item in reversed(statements)
                           if UNKNOWN.search(item.text) and focus.intersection(tokens(item.text))), None)
        if unresolved:
            lines.append(Line("Unconfirmed", unresolved.text, (unresolved.ref,)))
    for i, entry in enumerate(brief.entries, 1):
        if entry.section in ({TASKS, QUESTIONS} if actions else {CURRENT} if not decision_only else set()):
            label = "Snapshot record" if entry.citation.source == "CURRENT" else "Recorded update"
            lines.append(Line(label, excerpt(entry.text, tokens(topic), width=160), (i,)))
    if not lines:
        reason = "Related records exist, but they do not establish the requested answer." if brief.entries else (
            "The archive search failed; I cannot verify this from the available sources." if brief.notes and not brief.counts
            else "I found no matching records that establish the answer.")
        lines.append(Line("Unknown", reason))
    timings["reconcile_ms"] = round((time.perf_counter() - started) * 1000, 1)
    limited = []
    used = 0
    for line in lines:
        cost = len(line.kind.split()) + len(line.text.split()) + len(line.refs)
        if used + cost > 132:
            break
        limited.append(line)
        used += cost
    if not limited:
        limited = [Line("Unknown", "I found related material but could not establish a concise answer.")]
    return Answer(topic, brief, limited, timings)


def render_answer(answer, markdown=True, *, native=False):
    lines = []
    for line in answer.lines:
        title = f"**{line.kind}**" if markdown else line.kind
        wording = (re.sub(r'([\\*\x60_#\[\]~])', r'\\\1', line.text) if native
                   else _markdown_text(line.text) if markdown else line.text)
        refs = " ".join(f"[{index}]" for index in dict.fromkeys(line.refs))
        lines.append(f"{title} · {wording}" + (f" {refs}" if refs else ""))
    return "\n\n".join(lines) + "\n"


def export_answer(answer, path, *, partial=False):
    if path.suffix.lower() != ".md":
        raise ValueError("Choose a .md answer export.")
    text = "# Continuity answer\n\n" + render_answer(answer)
    if partial:
        text += "\nSome selected sources could not be searched yet.\n"
    refs = dict.fromkeys(ref for line in answer.lines for ref in line.refs)
    if refs:
        text += "\n## Source references\n\n"
        text += "".join(f"- [{ref}] {_markdown_text(citation_text(answer.brief.entries[ref-1].citation))}\n" for ref in refs)
    with path.open("x", encoding="utf-8", newline="\n") as output:
        output.write(text)
