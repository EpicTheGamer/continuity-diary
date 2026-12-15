"""Resolve the turn before spending time on source retrieval."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from .brain_sources import tokens
from .contextual_retrieval import GENERAL_ADVICE, keywords, plan_question

RETRY = re.compile(
    r"^\s*(?:please\s+|(?:can|could|would|will) you\s+)?"
    r"(?:try (?:this |that |it )?again|retry(?: (?:that|this|the last answer|your answer))?"
    r"|redo (?:that|this|it)|give (?:it|that|this) another try|answer (?:that|this|it) again)"
    r"(?:(?:\s*[,;:]\s*|\s+)(?:but\s+)?"
    r"(?P<refinement>(?:just|only|focus|tell|keep|make|give|with|without|in)\b.+))?"
    r"\s*[.!?]*\s*$", re.I
)
SOCIAL = re.compile(r"^\s*(?:hi|hello|hey|good (?:morning|evening|afternoon)|thank(?:s| you)"
                    r"|ok(?:ay)?|got it|great|nice|sounds good|cool)[\s.!?,]*$", re.I)
GENERAL = re.compile(r"^\s*(?:explain|define|write|draft|brainstorm|translate|solve|summarize this text"
                     r"|how (?:does|do|can|should) (?:a|an|people|someone)\b"
                     r"|what (?:is|are) (?:a|an)\b|why (?:is|do|does|are)\b)", re.I)
PERSONAL = re.compile(r"\b(?:my|mine|our|remember|we (?:talked|decided|discussed|left|agreed)|"
                      r"we (?:previously|last)|the (?:file|pdf|spreadsheet|workbook|archive|document))\b", re.I)
LOCAL_STATUS = re.compile(r"\bwhat(?:['’]s| is) (?:going on|happening) with (?:the|my|our)\b", re.I)
CONFIRMATION = re.compile(r"^\s*(?:is|are|was|were)\s+(?P<subject>[^?\n]{2,100}?)\s+"
                          r"(?:(?:actually|really|already|finally|officially|definitely|now)\s+)?"
                          r"confirmed(?:\s+yet)?\s*(?:\?|$)", re.I)
FILE_REFERENCE = re.compile(r"\b(?:according to|in|from|read|check|summarize)\b.{0,110}\b"
                            r"(?:file|pdf|spreadsheet|workbook|document)\b", re.I)
DEICTIC = re.compile(r"\b(?:it|that|these|those|this|they|the same|the other one)\b", re.I)
STATUS = re.compile(r"\b(?:where (?:are we|did we land)|next(?: action| step)?|"
                    r"what(?:'s| is) due|status|deadline|obligations?|follow[ -]?ups?|"
                    r"outstanding|still (?:left|open|due|need)|anything left|"
                    r"who (?:was|did)|what (?:was|were) (?:decided|discussed|recorded)|"
                    r"what (?:actions?|tasks?|steps?|plans?) (?:were|are) recorded|"
                    r"where (?:did|do) (?:i|we))\b", re.I)
FRESH = re.compile(r"\b(?:latest|live|today|yesterday|this (?:week|month|season|year)|"
                   r"right now|current(?:ly)?|recent(?:ly)?|as of now|tonight|tomorrow)\b", re.I)
LIVE_VALUE = re.compile(r"\b(?:stock price|exchange rate|weather forecast|weather today|current standings|"
                        r"flight status|latest score|live score)\b", re.I)
RESULT = re.compile(r"\b(?:who won|who (?:is|was) the champion|who finished first|"
                    r"(?:winner|champion|championship|final) (?:of|result|score)|"
                    r"(?:result|score|outcome) (?:of|for|in))\b", re.I)
YEARS = re.compile(r"\b(?:19|20)\d{2}\b")
RESULT_WORDS = re.compile(r"\b(?:won|defeated|beat|victory|champions?|"
                          r"finished first|final score|winner|clinched|overcame)\b", re.I)
FINAL_WORDS = re.compile(r"\b(?:champions?|championship|grand final|tournament final|the final(?:s| game| match)?"
                         r"|title game)\b", re.I)
NON_FINAL = re.compile(r"\b(?:group[ -]stage|group play|preliminary|quarter[ -]?final|"
                       r"semi[ -]?final|round robin|qualif(?:ier|ying)|regular season|play[ -]?in|"
                       r"(?:first|opening) game|game (?:one|two|three|four|five|six|[1-6])|series lead)\b", re.I)
STAGE_WORDS = {
    "group-stage": re.compile(r"\b(?:group[ -]stage|group play|round robin)\b", re.I),
    "preliminary": re.compile(r"\b(?:preliminary|qualif(?:ier|ying))\b", re.I),
    "quarterfinal": re.compile(r"\bquarter[ -]?finals?\b", re.I),
    "semifinal": re.compile(r"\bsemi[ -]?finals?\b", re.I),
}
UNCERTAIN = re.compile(r"\b(?:could win|might win|would win|if they win|predict(?:ion|ed)?|projected|"
                       r"expected to win|prediction|chance to|who won|have not won)\b", re.I)
FOLLOW_FUELS = {"down", "going", "handle", "doing", "supposed", "happen", "went", "go", "meaning", "say"}
FACT_NOISE = {"win", "won", "winner", "winners", "result", "results", "championship", "champion",
              "final", "score", "scores", "outcome", "down", "happen", "happened", "go", "went",
              "finished", "first", "today", "yesterday", "last", "year", "latest", "currently",
              "current", "live", "this", "season", "reported", "tell", "please",
              "group", "stage", "play", "round", "robin", "preliminary", "qualifier",
              "qualifying", "quarterfinal", "quarterfinals", "quarter", "semifinal", "semifinals",
              "semi", "game", "match"}


@dataclass(frozen=True)
class Route:
    mode: str
    effective: str
    antecedent: str = ""
    reference_turn: str | None = None
    retried: bool = False
    outcome: bool = False
    years: tuple[str, ...] = ()
    anchors: tuple[str, ...] = ()
    stage: str = "final"
    refinement: str = ""
    confirmation_subject: str = ""


def resolve_turn(message, recent=(), current_seq=None, now=None):
    now = now or date.today()
    previous = [row for row in recent if row["role"] == "user"
                and (current_seq is None or row["seq"] < current_seq)
                and not RETRY.fullmatch(row["text"]) and not SOCIAL.fullmatch(row["text"])]
    earlier = previous[-1] if previous else None
    retry_match = RETRY.fullmatch(message)
    retry = bool(retry_match)
    if retry and not earlier:
        return Route("clarify", message)
    effective = earlier["text"] if retry else message
    refinement = (retry_match.group("refinement") or "").strip() if retry_match else ""
    confirmation = CONFIRMATION.match(effective)
    # A previous question anchors short follow-ups such as asking about its deadline.
    antecedent = ""
    context = previous[-2] if retry and len(previous) > 1 else earlier if not retry else None
    if context and context["text"] != effective and DEICTIC.search(effective):
        if len(keywords(effective)) <= 3 or STATUS.search(effective):
            antecedent = context["text"]
    if retry or antecedent:
        reference = earlier["id"]
    else:
        reference = None

    outcome = bool(RESULT.search(effective))
    stage = next((name for name, expression in STAGE_WORDS.items() if expression.search(effective)), "final")
    years = tuple(dict.fromkeys(YEARS.findall(effective)))
    fresh = bool(FRESH.search(effective) or any(int(year) >= now.year for year in years))
    declarations = re.match(r"^\s*(?:i|we)\s+(?:need|decided|agreed|prefer|will|emailed|"
                            r"completed|sent|chose|realized)\b|^\s*correction\s*:", effective, re.I)
    # An explicit file, personal source or subject takes precedence over public recency terms.
    personal = bool(PERSONAL.search(effective) or FILE_REFERENCE.search(effective)
                    or antecedent and (PERSONAL.search(antecedent) or FILE_REFERENCE.search(antecedent)))
    scoped = plan_question(effective, antecedent)
    if SOCIAL.fullmatch(effective) or declarations and "?" not in effective:
        mode = "chat"
    elif GENERAL_ADVICE.search(effective):
        mode = "general"
    elif outcome and not personal:
        mode = "fact"
    elif personal or LOCAL_STATUS.search(effective) or confirmation or (
        STATUS.search(effective) and (scoped.topics or scoped.other_obligations)
    ):
        mode = "personal"
    elif (fresh or LIVE_VALUE.search(effective)) and not GENERAL.search(effective) and (
        "?" in effective or len(keywords(effective)) >= 2
    ):
        mode = "fact"
    elif GENERAL.search(effective):
        mode = "general"
    elif scoped.indirect or scoped.other_obligations or scoped.historical:
        mode = "personal"
    elif antecedent:
        prior = resolve_turn(antecedent, now=now)
        if prior.mode == "fact":
            return Route("fact", effective, antecedent, reference, retry, prior.outcome,
                         prior.years, prior.anchors, prior.stage)
        mode = prior.mode
    else:
        mode = "general"

    anchor_query = re.split(r"[?!;]", effective, maxsplit=1)[0]
    anchors = tuple(word for word in keywords(anchor_query, limit=16)
                    if word not in FACT_NOISE and word not in FOLLOW_FUELS and not word.isdecimal())[:6]
    return Route(mode, effective, antecedent, reference, retry, outcome, years, anchors, stage,
                 refinement, confirmation.group("subject").strip() if confirmation else "")


def established_passage(route, title, text):
    """Require a dated, explicit outcome passage for an edition/result question.

    A title is a topic lead. The decisive words and edition must also be recorded in
    the evidence, beyond a question, forecast, or result for an earlier stage.
    """
    if not route.outcome or not route.anchors:
        return ""
    title_words, body_words = set(tokens(title)), set(tokens(text))
    if not set(route.anchors) <= title_words | body_words:
        return ""
    for sentence in re.split(r"(?<=[.!?])\s+|\n", text):
        sentence_words = set(tokens(sentence))
        if sentence.rstrip().endswith("?") or UNCERTAIN.search(sentence):
            continue
        if route.years and not set(route.years) & (sentence_words | title_words):
            continue
        stage_matches = (bool(FINAL_WORDS.search(sentence) and not NON_FINAL.search(sentence))
                         if route.stage == "final" else bool(STAGE_WORDS[route.stage].search(sentence)))
        if (RESULT_WORDS.search(sentence) and stage_matches
                and (set(route.anchors) & sentence_words or set(route.anchors) <= title_words)):
            return sentence.strip()
    return ""


def answer_established(route, title, text):
    return bool(established_passage(route, title, text))
