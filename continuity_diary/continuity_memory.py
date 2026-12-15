"""Evidence-bound durable events and conservative state transitions."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

from .assistant_store import ACTIVE_EVENT, significant
from .brain_sources import tokens

KINDS = {
    "complete": r"(?:I|we)\s+(?:already\s+)?(?:finished|completed|sent|submitted|paid|booked|called|ordered|emailed|attended|collected|picked up|cancelled|canceled)\b|(?:done|completed|resolved|cancelled)\s*:",
    "correction": r"(?:correction|update)\s*:|actually[,\s]|we changed (?:the|our)\b|I changed my mind\b|.+\binstead of\b",
    "decision": r"(?:I|we)\s+(?:(?:have|just)\s+)?(?:decided|agreed|chose|settled on)\b|decision\s*:|(?:our|the agreed) plan is\b",
    "question": r"(?:open question|unresolved question|still need to decide|(?:I|we)\s+still (?:don't|do not) know)\b",
    "commitment": (r"(?:I|we)\s+(?:need to|have to|must|promised to|will|still need to|owe)\b"
                   r"|(?:I|we)['’]ll\s+(?:follow up|call|email|send|submit|pay|schedule|confirm|renew|return)\b"
                   r"|I['’]m\s+supposed to\b"
                   r"|(?:action item|next action|to[ -]?do|remind me to|obligation)\b"),
    "preference": r"I\s+(?:always|prefer|never)\b|(?:standing rule|preference)\s*:",
    "insight": r"(?:I|we)\s+(?:realized|figured out|learned)\s+that\b|reasoning\s*:",
}
PATTERNS = [(kind, re.compile(r"^\s*(?:[-*•]\s*)?(?:" + pattern + ")", re.IGNORECASE))
            for kind, pattern in KINDS.items()]
HEDGES = re.compile(r"\b(?:might|maybe|probably|possibly|hypothetically|pretend|for example|could hypothetically|if we|if I)\b", re.I)
SPECIFICS = re.compile(r"\b(?:\d{4}-\d{2}-\d{2}|tomorrow|today|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b", re.I)
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
APPOINTMENT = re.compile(r"^\s*(?:(?:I|we)\s+(?:have|scheduled)\s+(?:a|an)\s+"
                         r"(?:[\w-]+\s+){0,3}(?:appointment|meeting|interview)\b|appointment\s*:)", re.I)


def deadline(quote, today=None):
    today = today or date.today()
    connectors = r"by|before|due(?:\s+(?:on|by))?|deadline\s*:|no later than"
    if APPOINTMENT.search(quote):
        connectors += r"|on|for"
    match = re.search(r"\b(" + connectors + r")\s+"
                      r"(?:this\s+)?(\d{4}-\d{2}-\d{2}|today|tomorrow|" + "|".join(DAYS) + r")\b", quote, re.I)
    if not match:
        return None
    raw = match[2].lower()
    try:
        if raw in {"today", "tomorrow"}:
            target = today + timedelta(days=raw == "tomorrow")
        elif raw in DAYS:
            target = today + timedelta(days=(DAYS.index(raw) - today.weekday()) % 7)
        else:
            target = date.fromisoformat(raw)
        return (target - timedelta(days=match[1].casefold() == "before")).isoformat()
    except ValueError:
        return None


def classify(quote):
    if HEDGES.search(quote) or quote.lstrip().startswith((">", '"', "“", "\x60")):
        return None
    for kind, expression in PATTERNS:
        if expression.search(quote) and (kind == "question" or not quote.endswith("?")):
            return kind
    if not quote.endswith("?") and APPOINTMENT.search(quote):
        return "commitment"
    return None


def sentences(text):
    for line in re.split(r"(?<=[.!?])\s+(?=[A-Z])|\r?\n", text):
        line = line.strip()
        if 8 <= len(line) <= 1000:
            yield line


def anchors(value):
    administrative = set(DAYS) | {
        "today", "tomorrow", "already", "actually", "instead", "correction", "update", "completed",
        "finished", "decided", "chose", "need", "decision", "open", "question", "send", "sent",
        "booked", "called", "paid", "resolved", "done", "must", "still", "cancelled", "submitted",
        "ordered", "emailed", "attended", "next", "action", "owe", "changed", "only", "just", "rather", "planned",
    }
    return {word for word in significant(SPECIFICS.sub(" ", value), limit=40) if word not in administrative}


def overlap(a, b):
    common = len(a & b)
    fraction = common / max(1, min(len(a), len(b)))
    return common, fraction


def apply_events(conn, uid, text):
    collected = []
    candidates = [(classify(quote), quote) for quote in sentences(text)]
    created = conn.execute("SELECT created FROM turns WHERE id=?", (uid,)).fetchone()[0]
    stated_date = datetime.fromtimestamp(created).date()
    for kind, quote in dict.fromkeys(candidates):
        if not kind:
            continue
        existing = conn.execute("SELECT id FROM events WHERE turn=? AND kind=? AND quote=?",
                                (uid, kind, quote)).fetchone()
        if existing:
            continue
        status = {"commitment": "open", "question": "open", "decision": "current", "preference": "current",
                  "insight": "recorded"}.get(kind, "review")
        due = deadline(quote, stated_date)
        if kind == "commitment" and re.search(r"\b(?:if|unless|assuming|depending)\b", quote, re.I):
            status = "review"
        previous = None
        contenders = conn.execute(f"""
            SELECT e.id,e.kind,e.quote,e.state,e.deadline FROM events e
            WHERE {ACTIVE_EVENT} AND e.state IN ('open','current','completed','review','recorded')
            ORDER BY e.id DESC LIMIT 500
        """).fetchall()
        if any(tokens(quote) == tokens(row["quote"]) for row in contenders):
            continue
        if kind in {"complete", "correction"}:
            eligible = {"commitment", "question"} if kind == "complete" else {"decision", "preference", "commitment"}
            scored = sorted([(overlap(anchors(quote), anchors(row["quote"])), row["id"], row["kind"])
                             for row in contenders if row["kind"] in eligible and row["state"] in {"open", "current"}],
                            reverse=True)
            if scored:
                (count, fraction), target, prior_kind = scored[0]
                unique = len(scored) == 1 or (count, fraction) > scored[1][0]
                if count >= 2 and fraction >= 0.6 and unique:
                    status = "completed" if kind == "complete" else "open" if prior_kind == "commitment" else "current"
                    previous = target
                    if kind == "correction":
                        # Keep the type of the corrected record for subsequent updates.
                        kind = prior_kind
        elif kind in {"commitment", "decision", "preference"}:
            for row in contenders:
                if row["kind"] == kind and overlap(anchors(quote), anchors(row["quote"])) == (len(anchors(quote)), 1):
                    if len(anchors(quote)) >= 2 and (due != row["deadline"]
                                                     or re.search(r"\bnot\b", quote, re.I)):
                        status = "review"
                        break
        title = " ".join(quote.split())[:115]
        cursor = conn.execute("""
            INSERT OR IGNORE INTO events(turn,kind,title,quote,state,deadline,previous) VALUES(?,?,?,?,?,?,?)
        """, (uid, kind, title, quote, status, due, previous))
        if cursor.rowcount:
            collected.append({"id": cursor.lastrowid, "state": status, "kind": kind, "title": title,
                              "deadline": due, "previous": previous})
    return collected


def due_items(events, today=None):
    today = today or date.today()
    horizon = (today + timedelta(days=2)).isoformat()
    return [event for event in events if event["kind"] == "commitment" and event["state"] == "open"
            and event["deadline"] and event["deadline"] <= horizon]
