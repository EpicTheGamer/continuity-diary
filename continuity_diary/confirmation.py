"""Match confirmation requests to dated, subject-specific worksheet statements."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import re

from .brain_sources import BrainFile, BrainRow, tokens
from .contextual_retrieval import keywords, row_fields, stated_date

SEGMENT = re.compile(r"(?<=[.!?])\s+|[;\r\n]+")
RESIDENCE = re.compile(r"\b(?:stay(?:ing)?|liv(?:e|ing)|housing|residence|dorm|room|accommodations?)\b", re.I)
CAMPUS_SUBJECT = re.compile(r"\b(?:staying on campus|stay on campus|living on campus|"
                            r"(?:on[ -])?campus (?:housing|stay|room|residence|accommodations?))\b", re.I)
QUALIFIED = re.compile(r"\b(?:not|no|if|unless|until|whether|await(?:ing)?|waiting|"
                       r"pending|unconfirmed|tentative|could|might|may|possible|option|"
                       r"fallback|backup|default|would|need(?:s|ed)? to confirm)\b", re.I)
AFFIRMED = r"\s+(?:(?:is|was|are|were|has been|have been|had been)\s+)?(?:officially\s+)?(?:confirmed|approved|secured|assigned|booked)\b"
FIELDS = {"status": 4, "status next step": 3, "next action": 2, "context notes": 1,
          "summary": 2, "detailed context evidence": 2}


@dataclass(frozen=True)
class DatedStatement:
    source: BrainFile
    row: BrainRow
    when: date
    field: str
    text: str
    affirmed: bool
    qualified: bool
    score: int


def newest_confirmation(files, subject):
    """Return the newest relevant, dated snapshot statements for an exact subject.

    The date is the row timestamp, not a live decision date. Words about another
    item being confirmed and contingency language are insufficient confirmation.
    """
    campus = bool(CAMPUS_SUBJECT.search(subject))
    anchors = set(keywords(subject)) - {"confirm", "confirmed", "confirmation"}
    if not anchors:
        return ()
    subject_pattern = CAMPUS_SUBJECT.pattern if campus else (
        r"\b" + r"[\s-]+".join(re.escape(word) for word in tokens(subject)).removeprefix("the"+r"[\s-]+") + r"\b"
    )
    affirmative = re.compile(subject_pattern + AFFIRMED, re.I)
    matches = []
    for file in files:
        for row in file.rows:
            if row.source not in {"CURRENT", "LEDGER"}:
                continue
            fields = row_fields(row)
            when = stated_date(fields.get("last updated") or fields.get("timestamp") or "")
            if not when:
                continue
            for field, rank in FIELDS.items():
                for clause in SEGMENT.split(fields.get(field, "")):
                    text = clause.strip(" \t-•")
                    if not text or len(text) > 620 or text.endswith("?"):
                        continue
                    if campus:
                        if not (re.search(r"\bcampus\b", text, re.I) and RESIDENCE.search(text)):
                            continue
                    elif not anchors <= set(tokens(text)):
                        continue
                    qualified = bool(QUALIFIED.search(text))
                    affirmed = bool(affirmative.search(text)) and not qualified
                    score = rank + (2 if row.source == "CURRENT" else 0)
                    score += 8 if (campus and CAMPUS_SUBJECT.search(text)) or affirmed else 0
                    score += 3 if qualified else 0
                    matches.append(DatedStatement(file, row, when, field, text, affirmed, qualified, score))
    if not matches:
        return ()
    newest = max(item.when for item in matches)
    candidates = sorted((item for item in matches if item.when == newest),
                        key=lambda item: (item.score, item.row.number), reverse=True)
    # Retain a direct affirmative when present, plus the strongest statement
    # from a different record about the same subject, to surface disagreements.
    selected = [candidates[0]]
    if any(item.affirmed for item in candidates):
        affirmative_item = next(item for item in candidates if item.affirmed)
        if affirmative_item not in selected:
            selected.append(affirmative_item)
        if not any(item.qualified for item in selected):
            other = next((item for item in candidates if item.qualified), None)
            if other:
                selected.append(other)
    return tuple(selected)
