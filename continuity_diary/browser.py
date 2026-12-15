from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

def connect(db_path: Path) -> sqlite3.Connection:
    """Archive browsing never initializes or migrates the source database."""
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        conn.execute("PRAGMA query_only=ON")
        return conn
    except Exception:
        conn.close()
        raise


# ChatGPT exports render citations and rich UI references using private-use
# delimiters. The archive keeps these bytes verbatim; the browser interprets them.
_EXPORT_MARKER_RE = re.compile(r"\ue200(?P<kind>[^\ue202]+)\ue202(?P<payload>[^\ue201]*)\ue201")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def _marker_replacement(match: re.Match[str]) -> str:
    kind = match.group("kind").strip().lower()
    payload = match.group("payload")

    # Citations/provenance are rendered separately from metadata when available.
    if kind in {"filecite", "cite", "memcite", "url"}:
        return ""

    # Entity/product tokens often contain a useful human-readable label. Preserve
    # that label while removing the serialized UI control itself.
    if kind in {"entity", "product"}:
        try:
            value = json.loads(payload)
            if isinstance(value, list) and len(value) >= 2 and isinstance(value[1], str):
                return value[1]
        except Exception:
            pass
        return ""

    # These are UI surfaces, not prose. Their underlying metadata remains stored.
    if kind in {"products", "explore_more", "image_group", "navlist", "video", "genui"}:
        return ""

    return ""


def clean_display_text(text: str, *, preserve_layout: bool = False) -> str:
    """Interpret export-only markup for the normal human-readable reader view."""
    if not text:
        return ""
    cleaned = _EXPORT_MARKER_RE.sub(_marker_replacement, text)
    # Writing blocks are serialized with UI wrapper syntax. Keep the authored body
    # but remove the wrapper so the reader resembles the original ChatGPT surface.
    cleaned = re.sub(r":::writing\{[^}\n]*\}", "", cleaned)
    cleaned = re.sub(r"(?m)^\s*:::\s*$", "", cleaned)
    if preserve_layout:
        return cleaned.strip("\r\n")
    cleaned = re.sub(r"[ \t]+\n", "\n", cleaned)
    cleaned = re.sub(r" {2,}", " ", cleaned)
    # Removing a standalone UI token can leave blank table cells/paragraphs. Keep
    # the text structurally intact but avoid long runs of empty lines.
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


def strip_citation_markers(text: str) -> str:
    """Backward-compatible alias used by older callers/tests."""
    return clean_display_text(text)

@dataclass
class ConversationHit:
    conversation_id: str
    title: str
    update_time: float | None
    create_time: float | None
    role: str | None
    snippet: str
    off_branch_messages: int
    content_type: str | None = None
    content_json: str | None = None
    message_id: str | None = None



def file_source_notes(metadata_json: str | None) -> list[dict[str, Any]]:
    """Extract human-readable file provenance from message metadata.

    This does not replace the raw metadata. It is only a display-friendly view.
    """
    if not metadata_json:
        return []
    try:
        metadata = json.loads(metadata_json)
    except (TypeError, json.JSONDecodeError):
        return []

    refs = metadata.get("content_references") or []
    out: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    for ref in refs:
        if not isinstance(ref, dict):
            continue
        is_file = ref.get("type") == "file" or ref.get("source") == "my_files"
        if not is_file:
            continue

        pointer = ref.get("input_pointer") or {}
        note = {
            "name": ref.get("name") or ref.get("id") or "Referenced file",
            "file_id": ref.get("id"),
            "library_file_id": ref.get("library_file_id"),
            "page_start": ref.get("page_range_start"),
            "page_end": ref.get("page_range_end"),
            "line_start": pointer.get("line_range_start"),
            "line_end": pointer.get("line_range_end"),
            "snippet": ref.get("snippet"),
        }
        key = (
            note["name"], note["file_id"], note["page_start"], note["page_end"],
            note["line_start"], note["line_end"],
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(note)
    return out


def source_note_text(note: dict[str, Any]) -> str:
    pieces = [str(note.get("name") or "Referenced file")]
    ps, pe = note.get("page_start"), note.get("page_end")
    ls, le = note.get("line_start"), note.get("line_end")
    if ps:
        pieces.append(f"page {ps}" if not pe or pe == ps else f"pages {ps}-{pe}")
    if ls is not None:
        pieces.append(f"lines {ls}-{le}" if le is not None and le != ls else f"line {ls}")
    return " — ".join(pieces)


def activity_from_content(content_type: str | None, content_json: str | None) -> list[str]:
    """Extract only user-visible activity summaries from assistant internals.

    The raw JSON stays preserved in SQLite. This intentionally does not surface
    hidden reasoning text; only summary/status fields already represented in the UI
    are used.
    """
    if not content_type or not content_json:
        return []
    try:
        content = json.loads(content_json)
    except (TypeError, json.JSONDecodeError):
        return []

    if content_type == "reasoning_recap":
        value = content.get("content")
        return [value.strip()] if isinstance(value, str) and value.strip() else []

    if content_type == "thoughts":
        thoughts = content.get("thoughts") or []
        summaries: list[str] = []
        for item in thoughts:
            if isinstance(item, dict):
                summary = item.get("summary")
                if isinstance(summary, str) and summary.strip():
                    summaries.append(summary.strip())
        # A thought record often contains progressive summaries ("Comparing…",
        # "Compared…"). The final summary is the closest analogue to ChatGPT's
        # compact activity/status line.
        return [summaries[-1]] if summaries else []

    return []


def display_turns(rows: list[dict[str, Any]], include_export_internals: bool = False) -> list[dict[str, Any]]:
    """Convert message-graph rows into reader-friendly conversational turns."""
    turns: list[dict[str, Any]] = []
    pending_activity: list[str] = []

    def flush_pending() -> None:
        nonlocal pending_activity
        if pending_activity:
            turns.append({
                "kind": "activity_only",
                "role": "assistant",
                "create_time": None,
                "text": "",
                "activity": pending_activity[:],
                "file_sources": [],
            })
            pending_activity = []

    for row in rows:
        role = (row.get("role") or "unknown").lower()
        ctype = row.get("content_type")

        if role == "assistant" and ctype in {"thoughts", "reasoning_recap"}:
            activity = activity_from_content(ctype, row.get("content_json"))
            if include_export_internals:
                turns.append({
                    "kind": "internal",
                    "role": role,
                    "create_time": row.get("create_time"),
                    "text": " · ".join(activity) if activity else ctype,
                    "activity": [],
                    "content_type": ctype,
                    "message_id": row.get("message_id"),
                    "file_sources": [],
                })
            else:
                pending_activity.extend(x for x in activity if x and x not in pending_activity)
            continue

        raw_text = (row.get("text") or "").strip()
        if not raw_text:
            continue

        if role != "assistant" and pending_activity:
            flush_pending()

        turns.append({
            "kind": "message",
            "role": role,
            "create_time": row.get("create_time"),
            "text": raw_text,
            "activity": pending_activity[:] if role == "assistant" else [],
            "content_type": ctype,
            "message_id": row.get("message_id"),
            "file_sources": row.get("file_sources") or [],
        })
        if role == "assistant":
            pending_activity = []

    flush_pending()
    return turns


def page_hits(hits: list[ConversationHit], loaded: int, page_size: int = 100) -> tuple[list[ConversationHit], int]:
    """Return the next UI page without discarding the full result set."""
    end = min(len(hits), loaded + page_size)
    return hits[loaded:end], end


def conversation_info(db_path: Path, conversation_id: str) -> dict[str, Any] | None:
    conn = connect(db_path)
    try:
        row = conn.execute(
            """SELECT c.conversation_id, c.title, c.create_time, c.update_time, c.source_file,
                      c.is_archived, c.is_starred, c.memory_scope,
                      SUM(CASE WHEN m.active_path=1 THEN 1 ELSE 0 END) AS active_count,
                      SUM(CASE WHEN m.active_path=0 THEN 1 ELSE 0 END) AS off_count
               FROM conversations c
               LEFT JOIN messages m ON m.conversation_id=c.conversation_id
               WHERE c.conversation_id=?
               GROUP BY c.conversation_id""",
            (conversation_id,),
        ).fetchone()
        if not row:
            return None
        return {
            "conversation_id": row[0],
            "title": row[1] or "Untitled conversation",
            "create_time": row[2],
            "update_time": row[3],
            "source_file": row[4],
            "is_archived": row[5],
            "is_starred": row[6],
            "memory_scope": row[7],
            "active_count": row[8] or 0,
            "off_branch_count": row[9] or 0,
        }
    finally:
        conn.close()


def recent_conversations(db_path: Path, limit: int | None = 200) -> list[ConversationHit]:
    conn = connect(db_path)
    try:
        rows = conn.execute(
            """SELECT c.conversation_id, COALESCE(c.title,'Untitled conversation'),
                      c.update_time, c.create_time,
                      (SELECT COUNT(*) FROM messages om
                       WHERE om.conversation_id=c.conversation_id AND om.active_path=0) AS off_count
               FROM conversations c
               ORDER BY COALESCE(c.update_time,c.create_time,0) DESC
               LIMIT ?""",
            (-1 if limit is None else limit,),
        ).fetchall()
        return [
            ConversationHit(r[0], r[1], r[2], r[3], None, "", r[4] or 0, None, None)
            for r in rows
        ]
    finally:
        conn.close()


def _fts_query(raw: str, match_any: bool = False) -> str:
    # Treat ordinary text as literal tokens joined with AND. This prevents punctuation
    # from accidentally becoming FTS5 syntax while still allowing useful phrase-ish search.
    tokens = [t.strip() for t in raw.replace("\n", " ").split() if t.strip()]
    if not tokens:
        return ""
    escaped = [f'"{t.replace(chr(34), chr(34) * 2)}"' for t in tokens]
    return (" OR " if match_any else " AND ").join(escaped)


def search_conversations_page(
    db_path: Path,
    query: str,
    offset: int = 0,
    limit: int = 100,
    active_only: bool = True,
    sort_column: str | None = None,
    reverse: bool = False,
    strict: bool = False,
    visible_only: bool = False,
    match_any: bool = False,
    count_matches: bool = True,
    prefer_title: bool = False,
) -> tuple[list[ConversationHit], int]:
    """Return one page of conversation hits plus the full matching count.

    Sorting is performed by SQLite across the complete matching set before LIMIT /
    OFFSET are applied. Only lightweight hit summaries are loaded; transcripts stay
    lazy until selected in the reader. Chat skips the extra count pass and ignores the zero count it returns.
    """
    query = query.strip()
    offset = max(0, int(offset))
    limit = max(1, int(limit))
    conn = connect(db_path)
    try:
        if not query:
            order_map = {
                "date": "COALESCE(c.update_time,c.create_time,0)",
                "title": "COALESCE(c.title,'Untitled conversation') COLLATE NOCASE",
                "branch": "off_count",
                "snippet": "COALESCE(c.title,'Untitled conversation') COLLATE NOCASE",
            }
            expr = order_map.get(sort_column or "date", "COALESCE(c.update_time,c.create_time,0)")
            direction = "DESC" if (reverse or sort_column is None) else "ASC"
            total = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
            rows = conn.execute(
                f"""SELECT c.conversation_id, COALESCE(c.title,'Untitled conversation'),
                           c.update_time, c.create_time,
                           (SELECT COUNT(*) FROM messages om
                            WHERE om.conversation_id=c.conversation_id AND om.active_path=0) AS off_count
                    FROM conversations c
                    ORDER BY {expr} {direction}, c.conversation_id
                    LIMIT ? OFFSET ?""",
                (limit, offset),
            ).fetchall()
            return [
                ConversationHit(r[0], r[1], r[2], r[3], None, "", r[4] or 0, None, None)
                for r in rows
            ], total

        active_clause = "AND m.active_path=1" if active_only else ""
        if visible_only:
            active_clause += """
                AND m.role IN ('user','assistant')
                AND NOT (m.role='assistant' AND COALESCE(m.content_type,'') IN ('thoughts','reasoning_recap'))
            """
        fts_query = _fts_query(query, match_any)
        total = conn.execute(
            f"""SELECT COUNT(DISTINCT f.conversation_id)
                 FROM message_fts f
                 JOIN messages m ON m.conversation_id=f.conversation_id AND m.message_id=f.message_id
                 WHERE message_fts MATCH ? {active_clause}""",
            (fts_query,),
        ).fetchone()[0] if count_matches else 0

        order_map = {
            None: "rank",
            "date": "COALESCE(conversation_updated,conversation_created,0)",
            "title": "display_title COLLATE NOCASE",
            "branch": "off_count",
            "snippet": "snippet COLLATE NOCASE",
        }
        expr = order_map.get(sort_column, "rank")
        if sort_column is None:
            direction = "ASC"  # FTS rank: lower is better.
        else:
            direction = "DESC" if reverse else "ASC"

        title_order = bool(prefer_title and sort_column is None)
        title_cte = ""
        title_rank = ""
        bindings = (fts_query,)
        if title_order:
            title_cte = """title_matches AS MATERIALIZED (
                SELECT DISTINCT conversation_id FROM message_fts WHERE message_fts MATCH ?
            ), """
            title_rank = """, EXISTS (SELECT 1 FROM title_matches t
                                      WHERE t.conversation_id=r.conversation_id) AS title_match"""
            bindings += (f"title : ({_fts_query(query)})",)
        order = ("title_match DESC, " if title_order else "") + f"{expr} {direction}, result_id"
        snippet = "snippet(message_fts,0,'[',']',' … ',30)"
        if sort_column == "snippet":
            early_snippet = f", {snippet} AS snippet"
            page_snippet = "snippet"
            parameters = (*bindings, limit, offset)
        else:
            early_snippet = ""
            page_snippet = f"""(SELECT {snippet} FROM message_fts
                              WHERE message_fts MATCH ? AND rowid=selected.fts_rowid)"""
            parameters = (*bindings, limit, offset, fts_query)

        rows = conn.execute(
            f"""WITH matches AS MATERIALIZED (
                    SELECT f.rowid AS fts_rowid, f.conversation_id, f.message_id, f.role, rank
                           {early_snippet}
                    FROM message_fts f
                    JOIN messages m ON m.conversation_id=f.conversation_id AND m.message_id=f.message_id
                    WHERE message_fts MATCH ? {active_clause}
                 ), ranked AS (
                    SELECT *,
                           ROW_NUMBER() OVER (
                               PARTITION BY conversation_id ORDER BY rank, fts_rowid
                           ) AS rn
                    FROM matches
                 ), {title_cte}selected AS MATERIALIZED (
                    SELECT r.*, r.conversation_id AS result_id,
                           COALESCE(c.title,'Untitled conversation') AS display_title,
                           c.update_time AS conversation_updated, c.create_time AS conversation_created,
                           (SELECT COUNT(*) FROM messages om
                            WHERE om.conversation_id=r.conversation_id AND om.active_path=0) AS off_count,
                           m.content_type, m.content_json {title_rank}
                    FROM ranked r
                    JOIN conversations c ON c.conversation_id=r.conversation_id
                    JOIN messages m ON m.conversation_id=r.conversation_id AND m.message_id=r.message_id
                    WHERE r.rn=1
                    ORDER BY {order}
                    LIMIT ? OFFSET ?
                 )
                 SELECT result_id, display_title, conversation_updated, conversation_created, role,
                        {page_snippet}, off_count, content_type, content_json, message_id
                 FROM selected
                 ORDER BY {order}""",
            parameters,
        ).fetchall()
        return [
            ConversationHit(r[0], r[1], r[2], r[3], r[4], r[5] or "", r[6] or 0, r[7], r[8], r[9])
            for r in rows
        ], total
    except sqlite3.OperationalError:
        if strict:
            raise
        # A database without usable FTS5 can still support title browsing/search.
        like = f"%{query}%"
        total = conn.execute("SELECT COUNT(*) FROM conversations WHERE title LIKE ?", (like,)).fetchone()[0]
        direction = "DESC" if reverse else "ASC"
        if sort_column == "date":
            expr = "COALESCE(c.update_time,c.create_time,0)"
        elif sort_column == "branch":
            expr = "off_count"
        else:
            expr = "COALESCE(c.title,'Untitled conversation') COLLATE NOCASE"
        rows = conn.execute(
            f"""SELECT c.conversation_id, COALESCE(c.title,'Untitled conversation'),
                       c.update_time, c.create_time,
                       (SELECT COUNT(*) FROM messages om
                        WHERE om.conversation_id=c.conversation_id AND om.active_path=0) AS off_count
                FROM conversations c
                WHERE c.title LIKE ?
                ORDER BY {expr} {direction}
                LIMIT ? OFFSET ?""",
            (like, limit, offset),
        ).fetchall()
        return [
            ConversationHit(r[0], r[1], r[2], r[3], None, "Title match", r[4] or 0, None, None)
            for r in rows
        ], total
    finally:
        conn.close()


def search_conversations(
    db_path: Path,
    query: str,
    limit: int | None = 100,
    active_only: bool = True,
) -> list[ConversationHit]:
    """Search the full archive and return one best hit per conversation.

    When limit is None, all matching conversation summaries are returned. This is
    still lightweight compared with loading transcripts: only one short snippet and
    a few metadata fields are kept per matching conversation.
    """
    query = query.strip()
    if not query:
        return recent_conversations(db_path, limit)

    conn = connect(db_path)
    try:
        active_clause = "AND m.active_path=1" if active_only else ""
        hits: list[ConversationHit] = []
        seen: set[str] = set()
        fts_query = _fts_query(query)

        try:
            # FTS returns matching messages in relevance order. Reading all matching
            # message summaries lets us dedupe to the globally best message for each
            # conversation before any browser-side sorting/pagination.
            rows = conn.execute(
                f"""SELECT f.conversation_id,
                            COALESCE(c.title,'Untitled conversation'),
                            c.update_time, c.create_time,
                            f.role,
                            snippet(message_fts,0,'[',']',' … ',30) AS snippet,
                            (SELECT COUNT(*) FROM messages om
                             WHERE om.conversation_id=f.conversation_id AND om.active_path=0) AS off_count,
                            m.content_type,
                            m.content_json,
                            bm25(message_fts) AS rank
                     FROM message_fts f
                     JOIN conversations c ON c.conversation_id=f.conversation_id
                     JOIN messages m ON m.conversation_id=f.conversation_id AND m.message_id=f.message_id
                     WHERE message_fts MATCH ? {active_clause}
                     ORDER BY rank""",
                (fts_query,),
            ).fetchall()
        except sqlite3.OperationalError:
            rows = []

        for r in rows:
            cid = r[0]
            if cid in seen:
                continue
            seen.add(cid)
            hits.append(ConversationHit(r[0], r[1], r[2], r[3], r[4], r[5] or "", r[6] or 0, r[7], r[8]))
            if limit is not None and len(hits) >= limit:
                return hits

        # Title fallback catches title-only matches and works even if a database lacks FTS5.
        like = f"%{query}%"
        rows2 = conn.execute(
            """SELECT c.conversation_id, COALESCE(c.title,'Untitled conversation'),
                      c.update_time, c.create_time,
                      (SELECT COUNT(*) FROM messages om
                       WHERE om.conversation_id=c.conversation_id AND om.active_path=0)
               FROM conversations c
               WHERE c.title LIKE ?
               ORDER BY COALESCE(c.update_time,c.create_time,0) DESC""",
            (like,),
        ).fetchall()
        for r in rows2:
            if r[0] in seen:
                continue
            seen.add(r[0])
            hits.append(ConversationHit(r[0], r[1], r[2], r[3], None, "Title match", r[4] or 0, None, None))
            if limit is not None and len(hits) >= limit:
                break
        return hits
    finally:
        conn.close()


def search_snippet_for_display(hit: ConversationHit, show_raw_markers: bool = False) -> str:
    """Return a clean explanation of why a conversation matched."""
    if show_raw_markers:
        return (hit.snippet or "").replace("\n", " ").strip()

    # Execution records are useful machine evidence but ugly search-result prose.
    # Convert them into the same compact activity language used by the reader.
    if hit.content_type in {"thoughts", "reasoning_recap"}:
        activity = activity_from_content(hit.content_type, hit.content_json)
        if activity:
            return "Response activity: " + " · ".join(activity)

    return clean_display_text(hit.snippet or "").replace("\n", " ").strip()


def sort_hits(hits: list[ConversationHit], column: str, reverse: bool = False) -> list[ConversationHit]:
    """Sort browser hits by a user-clickable visible column."""
    def key(hit: ConversationHit):
        if column == "date":
            return hit.update_time or hit.create_time or 0.0
        if column == "title":
            return (hit.title or "").casefold()
        if column == "branch":
            return hit.off_branch_messages
        if column == "snippet":
            return (hit.snippet or "").casefold()
        return 0

    return sorted(hits, key=key, reverse=reverse)


def get_transcript(db_path: Path, conversation_id: str, active_only: bool = True) -> list[dict[str, Any]]:
    conn = connect(db_path)
    try:
        clause = "AND active_path=1" if active_only else ""
        if active_only:
            order = "ORDER BY depth, source_order"
        else:
            order = "ORDER BY COALESCE(create_time,0), source_order"
        rows = conn.execute(
            f"""SELECT message_id,parent_id,role,author_name,create_time,content_type,
                       text_content,content_json,depth,active_path,metadata_json
                FROM messages
                WHERE conversation_id=? {clause}
                {order}""",
            (conversation_id,),
        ).fetchall()
        return [
            {
                "message_id": r[0],
                "parent_id": r[1],
                "role": r[2],
                "author_name": r[3],
                "create_time": r[4],
                "content_type": r[5],
                "text": r[6] or "",
                "content_json": r[7],
                "depth": r[8],
                "active_path": bool(r[9]),
                "metadata_json": r[10],
                "file_sources": file_source_notes(r[10]),
            }
            for r in rows
        ]
    finally:
        conn.close()


def matching_context(db_path: Path, conversation_id: str, message_id: str):
    """Return the matched active message and its immediate visible context."""
    conn = connect(db_path)
    try:
        row = conn.execute("""SELECT m.depth,c.source_file FROM messages m
            JOIN conversations c ON c.conversation_id=m.conversation_id
            WHERE m.message_id=? AND m.conversation_id=? AND m.active_path=1""",
                           (message_id, conversation_id)).fetchone()
        if not row:
            return "", ()
        depth, source_file = row
        rows = conn.execute("""SELECT message_id,role,create_time,substr(text_content,1,28000)
            FROM messages WHERE conversation_id=? AND active_path=1
            AND (message_id=? OR depth BETWEEN ? AND ?)
            AND role IN ('user','assistant')
            AND COALESCE(content_type,'') NOT IN ('thoughts','reasoning_recap')
            ORDER BY depth,source_order LIMIT 9""",
                            (conversation_id, message_id, (depth or 0)-3, (depth or 0)+4))
        return source_file, tuple({"message_id": value[0], "role": value[1], "create_time": value[2],
                                   "text": clean_display_text(value[3] or "")} for value in rows)
    finally:
        conn.close()
