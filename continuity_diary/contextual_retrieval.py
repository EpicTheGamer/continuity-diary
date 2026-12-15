"""Question facets, independently ranked sources, and evidence coverage for local chat."""
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime

from .assistant_store import significant
from .brain_sources import header_key, tokens
from .retrieval import excerpt

FILLER = frozenset("""
 actually already around basically balance balancing currently doing else going happened happening
 juggling juggle know land landed last later latest mean mentioned need next other point recently
 recorded related remember right says situation supposed stuff suggests suggested thing things
 pending should consider status update fair really stand standby time times took did going still show list give remind
 outstanding task tasks due today tomorrow upcoming soon go went down handle happen happened
 are action actions current context historical history obligation obligations commitment commitments
 followups followup follow next steps step priorities priority deadlines deadline
""".split())
HOUSING = ("apartment", "housing", "lease", "landlord", "tenancy", "rental", "rent", "tenant")
CONCEPTS = (
    (HOUSING, re.compile(r"\b(?:where (?:i(?:['’]m| am)?|we(?:['’]re| are)?) (?:might |will |going to )?live|"
                          r"place (?:to live|(?:where )?i(?:['’]m| am) (?:going to |planning to )?"
                          r"(?:live|mov(?:e|ing) (?:to|into))))\b", re.I)),
    (("tuition", "semester", "coursework", "classes", "enrollment", "registration"), None),
    (("rehearsal", "rehearse", "practice", "soundcheck"),
     re.compile(r"\b(?:practic(?:ing|e) together|practic(?:ing|e) (?:as a group|before (?:a|the) "
                r"(?:show|performance|concert)))\b", re.I)),
    (("appointment", "checkup", "consultation", "followup"), None),
)
OBLIGATION = re.compile(r"\b(?:obligations?|commitments?|deadlines?|to[ -]do(?: list|s)?|"
                        r"follow[ -]ups?|promises?|open loops?|tasks?|what(?:'s| is) due|"
                        r"what.+(?:do|finish|tackle) next)\b", re.I)
OTHER = re.compile(r"\b(?:what else|anything else|also need to|other|"
                   r"(?:need to|should i) (?:juggle|balance)|competing|across (?:everything|projects))\b", re.I)
NEXT = re.compile(r"\b(?:next|should (?:i|we) do|supposed to|actions?|to[ -]do|balance around|"
                  r"outstanding|pending|left to (?:do|finish)|obligations?)\b", re.I)
INDIRECT = re.compile(r"\b(?:that (?:thing|project|discussion|idea|place|plan)|"
                      r"the (?:one|other|thing|place) (?:where|with|that|we)|"
                      r"earlier|last time|remember|previous(?:ly)?|what did we|we talked)\b", re.I)
HISTORICAL = re.compile(r"\b(?:histor(?:y|ical)|earlier (?:discussion|conversation|notes)|"
                        r"what did we (?:talk|discuss|consider)|what (?:was|were) (?:discussed|considered))\b", re.I)
RECALL = re.compile(r"\b(?:do you (?:know|remember)|(?:my|our|we) .{0,90}"
                    r"(?:status|situation|doing|supposed|next|decide|decision)|"
                    r"did (?:i|we) (?:decide|discuss|say|agree)|according to|"
                    r"my .{0,80}(?:code|number|password|id|deadline)|what (?:else|am i))\b", re.I)
GENERAL_ADVICE = re.compile(r"^\s*(?:how (?:can|do|should) (?:i|we|you)\s+"
                            r"(?:organize|plan|manage|prioritize)|what are some)\b", re.I)
CLOSED = re.compile(r"^(?:closed|complete(?:d)?|done|resolved|cancelled|canceled|superseded|obsolete)\b", re.I)
ACTIVE = re.compile(r"^(?:active|open|in progress|waiting|pending|ongoing|blocked|on hold|paused|unresolved|"
                    r"follow[ -]?up|needs|due|scheduled|outstanding)\b", re.I)
EMPTY = {"", "none", "na", "n a", "not applicable", "none recorded", "tbd", "unknown", "no action"}
CLAUSES = re.compile(r"[;,\n]+|\b(?:and|also)\b\s+(?=(?:what|when|where|which|how|do|is|are|should|anything)\b)"
                     r"|\?\s+|\s+\band\b\s+", re.I)
CURRENT_FIELDS = ("open loop priority", "topic", "status", "next action", "deadline review trigger",
                  "last updated", "context notes")
LEDGER_FIELDS = ("topic", "timestamp", "type", "summary", "status next step", "detailed context evidence")


@dataclass(frozen=True)
class Topic:
    words: tuple[str, ...]
    related: tuple[str, ...] = ()

    @property
    def terms(self):
        return tuple(dict.fromkeys((*self.words, *self.related)))

    @property
    def label(self):
        return " ".join(self.words[:5])


@dataclass(frozen=True)
class Question:
    topics: tuple[Topic, ...]
    next_actions: bool
    other_obligations: bool
    indirect: bool
    personal_recall: bool
    historical: bool


def keywords(value, limit=8):
    return tuple(word for word in significant(value, limit=32)
                 if word not in FILLER and not re.fullmatch(r"(?:19|20)\d{2}", word))[:limit]


def concepts(text, given):
    related = []
    for group, indirect in CONCEPTS:
        direct = any(word in group or (word.endswith("s") and word[:-1] in group) for word in given)
        if direct or (indirect and indirect.search(text)):
            related.extend(group)
    return tuple(dict.fromkeys(related))


def plan_question(text, previous=""):
    topics = []
    wants_obligations = bool(OBLIGATION.search(text))
    other = bool(OTHER.search(text))
    chunks = CLAUSES.split(text)
    for chunk in chunks:
        words = keywords(chunk)
        if not words and not concepts(chunk, ()):
            continue
        related = concepts(chunk, words)
        if related == HOUSING and not set(words).intersection(HOUSING) and set(words) <= {
            "live", "place", "might", "move", "moving", "into", "planning", "land"
        }:
            words = ("housing",)
        if related and related[0] == "rehearsal" and "practicing" in words and "rehearsal" not in words:
            words = ("rehearsal", *(word for word in words if word not in {"practicing", "together", "earlier"}))
        if not words and related:
            words = (related[0],)
        family = next((i for i, topic in enumerate(topics) if related and related == topic.related), None)
        if family is not None:
            earlier = topics[family]
            topics[family] = Topic(tuple(dict.fromkeys((*earlier.words, *words)))[:8], related)
        elif words and all(set(words) != set(t.words) for t in topics):
            topics.append(Topic(words, related))
        if len(topics) == 3:
            break
    if not topics and previous and re.search(r"\b(?:it|that|this|same)\b", text, re.I) and not other:
        words = keywords(previous)
        if words:
            topics.append(Topic(words, concepts(previous, words)))
    personal_recall = bool(RECALL.search(text) or wants_obligations) and not GENERAL_ADVICE.search(text)
    return Question(tuple(topics), bool(NEXT.search(text)), other and wants_obligations
                    or (wants_obligations and not topics),
                    bool(INDIRECT.search(text) or (previous and not topics)), personal_recall,
                    bool(HISTORICAL.search(text)))


def add_expansions(question, expansions):
    if not expansions:
        return question
    if not question.topics:
        return replace(question, topics=(Topic(expansions),))
    # Local inference may add search aliases. The explicit query terms keep priority.
    topic = question.topics[0]
    related = tuple(dict.fromkeys((*topic.related, *expansions)))
    return replace(question, topics=(Topic(topic.words, related), *question.topics[1:]))


def row_fields(row):
    return {header_key(key): value for key, value in row.fields}


def record_state(status):
    status = status.strip()
    if CLOSED.search(status) and not re.search(r"\b(?:reopen(?:ed)?|still open)\b", status, re.I):
        return "closed"
    if ACTIVE.search(status):
        return "active"
    return "recorded"


def points(title, indexed, topic):
    exact = set(topic.words)
    related = set(topic.related) - exact
    subject = set(tokens(title))
    direct = exact & indexed
    direct_title = direct & subject
    alternates = related & indexed
    alternate_title = alternates & subject
    if not direct and not alternates:
        return 0
    if len(exact) >= 3 and len(direct) == 1 and not direct_title and len(alternates) < 2:
        return 0
    score = len(direct) * 3 + len(direct_title) * 8 + min(5, len(alternates)) * 0.8 + len(alternate_title) * 1.8
    if len(exact) > 1 and exact <= subject:
        score += 7
    return score


def worksheet_excerpt(row, topic_terms=()):
    fields = row_fields(row)
    if row.source == "CURRENT":
        preferred = CURRENT_FIELDS
        widths = (110, 100, 115, 255, 90, 65, 160)
    elif row.source == "LEDGER":
        preferred = LEDGER_FIELDS
        widths = (100, 60, 60, 175, 155, 245)
    else:
        return excerpt(row.text, topic_terms, 440)
    limits = dict(zip(preferred, widths))
    labels = {header_key(key): key for key, _ in row.fields}
    body = [f"{labels[key]}: {excerpt(fields[key], topic_terms, limits[key])}"
            for key in preferred if key in fields]
    return "\n".join(body) if body else excerpt(row.text, topic_terms, 520)


def ranked_rows(files, topic, source, limit=4):
    ranked, seen = [], set()
    for file in files:
        for row in file.rows:
            if row.source != source:
                continue
            score = points(row.title, row.indexed, topic)
            if not score:
                continue
            key = row.legacy_identity or (file.sha256, row.location)
            if key in seen:
                continue
            seen.add(key)
            fields = row_fields(row) if source in ("CURRENT", "LEDGER") else {}
            date_order = fields.get("last updated") or fields.get("timestamp") or ""
            ranked.append((score, date_order, row.number, file, row))
    ranked.sort(key=lambda x: x[:3], reverse=True)
    return [(file, row) for _, _, _, file, row in ranked[:limit]]


def stated_date(value):
    # Only interpret unambiguous explicitly written dates.
    match = re.search(r"\b\d{4}-\d{2}-\d{2}\b", value or "")
    if match:
        try:
            return date.fromisoformat(match[0])
        except ValueError:
            pass
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%m/%d/%Y"):
        try:
            return datetime.strptime((value or "").strip(), fmt).date()
        except ValueError:
            continue
    return None


def open_workbook_actions(files, topics, limit=3):
    candidates = []
    seen = set()
    today = date.today()
    for file in files:
        for row in file.rows:
            if row.source != "CURRENT":
                continue
            fields = row_fields(row)
            action = fields.get("next action", "")
            state = record_state(fields.get("status", ""))
            if header_key(action) in EMPTY or state == "closed":
                continue
            title_words = set(tokens(row.title))
            if any(title_words.intersection(topic.terms) for topic in topics):
                continue
            due = stated_date(fields.get("deadline review trigger"))
            future = (due - today).days if due is not None else 100000
            priority = (state == "active", 0 <= future <= 30, -abs(future), fields.get("last updated", ""))
            candidates.append((priority, file, row, fields))
    candidates.sort(key=lambda item: item[0], reverse=True)
    selected = []
    for _, file, row, fields in candidates:
        identifier = (header_key(row.title), header_key(fields.get("area", "")))
        if identifier not in seen:
            seen.add(identifier)
            selected.append((file, row))
        if len(selected) >= limit:
            break
    return selected
