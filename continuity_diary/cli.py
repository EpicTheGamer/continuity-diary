from __future__ import annotations
import argparse
import json
import sys
from pathlib import Path
from .importer import get_active_transcript, import_export, raw_conversation, search


def main() -> None:
    parser = argparse.ArgumentParser(prog="continuity-diary", description="Continuity Diary archive tools")
    sub = parser.add_subparsers(dest="command", required=True)

    p_import = sub.add_parser("import", help="Import a ChatGPT data export")
    p_import.add_argument("source", type=Path, help="Export folder or one conversations JSON file")
    p_import.add_argument("database", type=Path, help="SQLite database to create/update")

    p_search = sub.add_parser("search", help="Search imported messages")
    p_search.add_argument("database", type=Path)
    p_search.add_argument("query")
    p_search.add_argument("--all-branches", action="store_true")
    p_search.add_argument("--limit", type=int, default=20)

    p_show = sub.add_parser("show", help="Print the selected/visible transcript")
    p_show.add_argument("database", type=Path)
    p_show.add_argument("conversation_id")

    p_raw = sub.add_parser("raw", help="Read the SHA-256-verified conversation JSON")
    p_raw.add_argument("database", type=Path)
    p_raw.add_argument("conversation_id")
    p_raw.add_argument("--sha256", help="Choose a preserved historical version")

    args = parser.parse_args()
    if args.command == "import":
        s = import_export(args.source, args.database, print)
        print(f"\nFiles: {s.files:,}\nConversations: {s.conversations:,}\nMessages: {s.messages:,}\n"
              f"Active branch messages: {s.active_messages:,}\nOff-branch messages preserved: {s.off_branch_messages:,}\n"
              f"Unchanged conversations: {s.unchanged:,}\nHistorical or conflicting versions: {s.historical:,}")
    elif args.command == "search":
        rows = search(args.database, args.query, args.limit, not args.all_branches)
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    elif args.command == "show":
        rows = get_active_transcript(args.database, args.conversation_id)
        for row in rows:
            if not row["text"]:
                continue
            print(f"\n--- {row['role'] or 'unknown'} ---\n{row['text']}")
    elif args.command == "raw":
        try:
            sys.stdout.buffer.write(raw_conversation(args.database, args.conversation_id, args.sha256) + b"\n")
        except (OSError, ValueError) as exc:
            parser.error(str(exc))


if __name__ == "__main__":
    main()
