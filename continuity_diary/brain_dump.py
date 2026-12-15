"""Create a portable, offline viewer of a four-tab Brain Dump snapshot."""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import sys
import webbrowser

TABS = ("CURRENT", "LEDGER", "START HERE", "brain_dump_legacy_archive")


def vendor_path() -> None:
    bundled = str(Path(__file__).resolve().parent.parent / "vendor")
    if bundled not in sys.path:
        sys.path.insert(0, bundled)


def load_snapshot(source: Path, raw: bytes | None = None) -> dict:
    raw = source.read_bytes() if raw is None else raw
    suffix = source.suffix.lower()
    if suffix == ".json":
        document = json.loads(raw, parse_constant=_reject_nonfinite)
        tabs = document["tabs"]
    elif suffix == ".xlsx":
        vendor_path()
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise ValueError("XLSX support is missing. Restore the vendor folder.") from exc
        import io
        book = load_workbook(io.BytesIO(raw), read_only=True, data_only=False)
        try:
            tabs = {}
            for name in TABS:
                if name not in book.sheetnames:
                    raise ValueError(f"Missing required tab: {name}")
                rows = []
                for row in book[name].iter_rows(values_only=True):
                    cells = [v.isoformat() if isinstance(v, (dt.datetime, dt.date, dt.time)) else v for v in row]
                    while cells and cells[-1] is None:
                        cells.pop()
                    rows.append(cells)
                while rows and not rows[-1]:
                    rows.pop()
                tabs[name] = rows
        finally:
            book.close()
    else:
        raise ValueError("Choose a .json or .xlsx snapshot")
    if not isinstance(tabs, dict):
        raise ValueError("Snapshot must contain a tabs object")
    for name in TABS:
        rows = tabs.get(name)
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], list) or not any(v not in (None, "") for v in rows[0]):
            raise ValueError(f"Missing or invalid tab/header: {name}")
        if any(not isinstance(row, list) or any(not isinstance(v, (str, int, float, bool, type(None))) for v in row) for row in rows):
            raise ValueError(f"Invalid cells in tab: {name}")
    result = {"schema_version": 1, "source_name": source.name,
            "source_sha256": hashlib.sha256(raw).hexdigest(),
            "generated_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
            "tabs": {name: tabs[name] for name in TABS}}
    if suffix == ".json" and isinstance(document, dict):
        # Carry forward the earliest declared origin without treating it as verified.
        origin = document.get("declared_origin") or {k: document.get(k) for k in
                 ("source_name", "source_sha256", "generated_at_utc")}
        if isinstance(origin, dict) and any(isinstance(origin.get(k), str) for k in
                ("source_name", "source_sha256", "generated_at_utc")):
            result["declared_origin"] = {k: origin[k] for k in
                ("source_name", "source_sha256", "generated_at_utc") if isinstance(origin.get(k), str)}
    return result


def _reject_nonfinite(token: str):
    raise ValueError(f"Invalid non-finite JSON number: {token}")


def build_viewer(source: Path, output: Path) -> dict:
    if source.resolve() == output.resolve():
        raise ValueError("Output must not overwrite the original snapshot")
    snapshot = load_snapshot(source)
    # The payload is script data, not markup. Prevent source text closing the script.
    payload = json.dumps(snapshot, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    template = Path(__file__).with_name("static").joinpath("brain_dump.html").read_text(encoding="utf-8")
    html = template.replace("__SNAPSHOT_DATA__", payload, 1)
    with output.open("x", encoding="utf-8") as f:
        f.write(html)
    return snapshot


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--open", action="store_true", dest="open_browser")
    args = parser.parse_args()
    output = args.output or args.source.with_suffix(".viewer.html")
    try:
        snapshot = build_viewer(args.source, output)
    except (ValueError, OSError, KeyError, TypeError) as exc:
        parser.exit(1, f"Could not create viewer: {exc}\n")
    print(f"Created {output.resolve()}")
    for tab, rows in snapshot["tabs"].items():
        print(f"{tab}: {len(rows)-1} data rows")
    if args.open_browser:
        webbrowser.open(output.resolve().as_uri())


if __name__ == "__main__":
    main()
