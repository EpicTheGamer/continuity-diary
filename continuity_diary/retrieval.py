"""Read-only unified retrieval, without model or network dependencies."""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import json
import re
import sqlite3
from .brain_dump import TABS
from .brain_sources import HISTORY, normalize, table_rows, tokens
from .browser import (connect, search_conversations_page, search_snippet_for_display,
                      get_transcript, conversation_info, display_turns, clean_display_text,
                      source_note_text)

ARCHIVE = 'Conversations'
SOURCES = (ARCHIVE, *TABS, HISTORY)
LABELS = {ARCHIVE: 'Historical conversations', 'CURRENT': 'Last-known current state',
          'LEDGER': 'Dated history', 'START HERE': 'Workflow instructions',
          'brain_dump_legacy_archive': 'Legacy history', HISTORY: 'Historical documents'}

@dataclass(frozen=True)
class Hit:
    source: str
    key: str
    title: str
    snippet: str
    path: Path | None = None
    message_id: str | None = None


def validate_archive(path: Path) -> int:
    conn = connect(path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        if not {'conversations', 'messages', 'message_fts'} <= tables:
            raise ValueError('Not a compatible Continuity Diary archive (required tables missing).')
        conn.execute('SELECT conversation_id,title,source_file FROM conversations LIMIT 0')
        conn.execute('SELECT message_id,active_path,text_content FROM messages LIMIT 0')
        return conn.execute('SELECT COUNT(*) FROM conversations').fetchone()[0]
    finally:
        conn.close()


def auto_archive(downloads: Path) -> Path | None:
    """Only inspect known immediate Downloads locations, never recurse or guess."""
    try:
        candidates = [p for p in downloads.glob('*/continuity_diary.sqlite3') if p.is_file()]
        direct = downloads / 'continuity_diary.sqlite3'
        if direct.is_file():
            candidates.append(direct)
        unique = {p.resolve(): p for p in candidates}
        return next(iter(unique.values())) if len(unique) == 1 else None
    except OSError:
        return None


def cell(v):
    return '' if v is None else str(v)


def row_hits(snapshot, tab, query, offset=0, limit=40):
    return brain_hits(snapshot, tab, query, offset, limit)


def brain_hits(brain, tab, query, offset=0, limit=40):
    """Rank exact titles, then title term coverage, then matches anywhere in the row."""
    sources = (
        [(None, table_rows(tab, brain['tabs'][tab]))]
        if isinstance(brain, dict) and tab in brain['tabs']
        else [(file.path, file.rows) for file in brain] if isinstance(brain, (list, tuple)) else []
    )
    terms = frozenset(tokens(query))
    phrase = tokens(query)
    matches = []
    seen_legacy = set()
    for path, rows in sources:
        for row in rows:
            if row.source != tab or not terms <= row.indexed:
                continue
            identity = row.legacy_identity
            if identity:
                if identity in seen_legacy:
                    continue
                seen_legacy.add(identity)
            title_words = tokens(row.title)
            score = (bool(phrase) and phrase == title_words, len(terms.intersection(title_words)))
            matches.append((score, path, row))
    matches.sort(key=lambda match: match[0], reverse=True)
    hits = [
        Hit(tab, str(row.number), row.title[:180], excerpt(row.text, terms), path)
        for _, path, row in matches[offset:offset+limit]
    ]
    return hits, len(matches)


def excerpt(text, terms=(), width=420):
    text = ' '.join(text.split())
    if len(text) <= width:
        return text
    match = next((m for m in re.finditer(r'[^\W_]+', text) if normalize(m[0]) in terms), None)
    start = max(0, match.start() - width // 4) if match else 0
    end = min(len(text), start + width)
    return ('… ' if start else '') + text[start:end] + (' …' if end < len(text) else '')


def search(db, snapshot, query, source='All', page=0, size=40):
    if source not in ('All', *SOURCES) or page < 0 or not 1 <= size <= 100:
        raise ValueError('Invalid search parameters.')
    if query.strip() and not tokens(query):
        raise ValueError('Enter a topic with at least one letter or number.')
    hits, counts, errors = [], {}, {}
    for name in SOURCES:
        if source != 'All' and name != source:
            continue
        try:
            if name == ARCHIVE and db:
                words = ' '.join(re.findall(r'[^\W_]+', query))
                rows, total = search_conversations_page(
                    db, words, offset=page*size, limit=size, strict=True, visible_only=True, prefer_title=True
                )
                hits.extend(Hit(name, r.conversation_id, r.title, search_snippet_for_display(r),
                                message_id=r.message_id) for r in rows)
            elif name != ARCHIVE and snapshot:
                if isinstance(snapshot, dict) and name not in snapshot['tabs']:
                    continue
                if not isinstance(snapshot, dict) and not any(
                    row.source == name for file in snapshot for row in file.rows
                ):
                    continue
                rows, total = brain_hits(snapshot, name, query, page*size, size)
                hits.extend(rows)
            else:
                continue
            counts[name] = total
        except (ValueError, OSError, sqlite3.Error) as exc:
            errors[name] = str(exc)
    return hits, counts, errors


def format_time(ts):
    try:
        return datetime.fromtimestamp(ts).astimezone().isoformat(timespec='minutes') if ts is not None else 'Unknown'
    except (ValueError, TypeError, OverflowError, OSError):
        return 'Unknown'


def conversation_view(hit, db):
    """Return reader metadata and original Markdown for the visible conversation."""
    info = conversation_info(db, hit.key)
    if info is None:
        raise ValueError("Conversation no longer available.")
    rows = get_transcript(db, hit.key)
    raw = {row["message_id"]: row for row in rows}
    visible = []
    for turn in display_turns(rows):
        if turn["kind"] != "message" or turn["role"] not in {"user", "assistant"}:
            continue
        message = raw[turn["message_id"]]
        text = message["text"]
        try:
            content = json.loads(message["content_json"] or "{}")
            parts = content.get("parts") if isinstance(content, dict) else None
            if isinstance(parts, list) and all(isinstance(part, str) for part in parts):
                text = "\n".join(parts)
        except (ValueError, TypeError):
            pass
        visible.append((turn, text))
    return info, visible


def detail(hit, db, snapshot):
    if hit.source == ARCHIVE:
        info = conversation_info(db, hit.key)
        if info is None:
            raise ValueError('Conversation no longer available.')
        lines = [info['title'], 'HISTORICAL CONVERSATION — active branch',
                 f"Conversation ID: {hit.key}", f"Source: {info['source_file']}",
                 f"Archive: {Path(db).name}",
                 f"Updated: {format_time(info['update_time'])}"]
        if hit.message_id:
            lines.append(f"Matching message ID: {hit.message_id}")
        lines.append('')
        for turn in display_turns(get_transcript(db, hit.key)):
            if turn['kind'] != 'message' or turn['role'] not in ('user', 'assistant'):
                continue
            lines.extend([f"{turn['role'].upper()} · {format_time(turn['create_time'])}",
                          f"Message ID: {turn.get('message_id') or 'Unknown'}",
                          clean_display_text(turn['text'])])
            lines.extend(source_note_text(n) for n in turn.get('file_sources', []))
            lines.append('')
        return '\n'.join(lines)
    if isinstance(snapshot, (list, tuple)):
        file = next((file for file in snapshot if file.path == hit.path), None)
        row = file.find(hit.source, int(hit.key)) if file else None
        if row is None:
            raise ValueError('Brain Dump row or page no longer available.')
        lines = [LABELS[row.source], f"{file.path.name} · {row.location}",
                 f"Source SHA-256: {file.sha256}"]
        if file.snapshot:
            origin = file.snapshot.get('declared_origin')
            if origin:
                lines.append(f"Declared earlier origin (unverified): {origin}")
        if row.source == 'CURRENT':
            lines.append('Last-known local copy. The live Sheet remains authoritative.')
        for label, value in row.fields:
            lines.extend(['', label, value])
        return '\n'.join(lines)
    if hit.source not in TABS or snapshot is None:
        raise ValueError('Snapshot not loaded.')
    rows = snapshot['tabs'][hit.source]
    number = int(hit.key)
    if not 2 <= number <= len(rows):
        raise ValueError('Row no longer available.')
    lines = [LABELS[hit.source], f"{snapshot['source_name']} · {hit.source}!{number}",
             f"Loaded: {snapshot['generated_at_utc']} (not a live sync time)",
             f"Source SHA-256: {snapshot['source_sha256']}",
             'The live Brain Dump remains authoritative.', '']
    if snapshot.get('declared_origin'):
        lines.extend([f"Declared earlier origin (unverified): {snapshot['declared_origin']}", ''])
    for i, value in enumerate(rows[number-1]):
        label = cell(rows[0][i]) if i < len(rows[0]) else ''
        lines.extend([label or f'Column {i+1}', cell(value), ''])
    return '\n'.join(lines)
