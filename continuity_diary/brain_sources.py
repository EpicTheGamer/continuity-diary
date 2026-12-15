"""Local Brain Dump files with stable file and row/page provenance."""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import re
import shutil
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from zipfile import BadZipFile

from .brain_dump import TABS, load_snapshot, vendor_path


LEGACY = TABS[-1]
HISTORY = "Brain Dump documents"


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in text if not unicodedata.combining(char))


def tokens(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[^\W_]+", normalize(text)))


def header_key(text: str) -> str:
    return " ".join(tokens(text))


TITLE_FIELDS = ("open loop priority", "topic", "subject", "project", "title", "summary", "section context")
TEXT_FIELDS = ("original text", "page text", "detailed context evidence", "context notes",
               "details", "summary", "entry", "notes")


@dataclass(frozen=True)
class BrainRow:
    source: str
    number: int
    fields: tuple[tuple[str, str], ...]
    title: str
    text: str
    indexed: frozenset[str] = field(repr=False)
    legacy_identity: tuple[str, str, str] | None = field(default=None, repr=False)

    @property
    def location(self) -> str:
        if self.source == HISTORY:
            return f"page {self.number}" if any(key == "Page text" for key, _ in self.fields) else f"CSV row {self.number}"
        return f"{self.source}!{self.number}"

@dataclass(frozen=True)
class BrainFile:
    path: Path
    sha256: str
    rows: tuple[BrainRow, ...]
    snapshot: dict | None = field(default=None, repr=False)
    warnings: tuple[str, ...] = ()

    def find(self, source: str, number: int) -> BrainRow | None:
        return next((row for row in self.rows if row.source == source and row.number == number), None)


def table_rows(source, rows, start=2):
    headers = rows[0]
    for number, row in enumerate(rows[1:], start):
        fields = tuple(
            (str(headers[i]) if i < len(headers) and headers[i] else f"Column {i+1}", str(value))
            for i, value in enumerate(row) if value is not None and str(value).strip()
        )
        if not fields:
            continue
        names = {header_key(key): value for key, value in fields}
        title = next((names[key] for key in TITLE_FIELDS if key in names), fields[0][1])
        text = next((names[key] for key in TEXT_FIELDS if key in names), title)
        indexed = frozenset(tokens(" ".join(value for _, value in fields)))
        identity = None
        if source == LEGACY and {"archive id", "text sha 256", "original text"} <= names.keys():
            identity = names["archive id"], names["text sha 256"], names["original text"]
        yield BrainRow(source, number, fields, title, text, indexed, identity)


def _csv_tab(path, headers):
    label = header_key(path.stem)
    if {"archive id", "original text"} <= {header_key(value) for value in headers}:
        return LEGACY
    return next((tab for tab in TABS if header_key(tab) == label), HISTORY)


def _load_csv(path, raw):
    try:
        rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"), newline=""), strict=True))
    except (UnicodeError, csv.Error) as exc:
        raise ValueError(f"{path.name}: expected a valid UTF-8 CSV export ({exc})") from exc
    if not rows or not any(value.strip() for value in rows[0]):
        raise ValueError(f"{path.name}: CSV header is missing")
    tab = _csv_tab(path, rows[0])
    return BrainFile(path, hashlib.sha256(raw).hexdigest(), tuple(table_rows(tab, rows)))


def _load_pdf(path, raw):
    vendor_path()
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    rows, warnings = [], []
    try:
        book = PdfReader(io.BytesIO(raw))
        for number, page in enumerate(book.pages, 1):
            try:
                text = page.extract_text().strip()
            except (PdfReadError, ValueError, TypeError) as exc:
                warnings.append(f"Page {number} could not be read ({exc})")
                continue
            if not text:
                warnings.append(f"Page {number} has no extractable text")
                continue
            first_line = next(line for line in text.splitlines() if line.strip())
            rows.append(BrainRow(
                HISTORY, number, (("Page text", text),), first_line, text,
                frozenset(tokens(text)),
            ))
    except (PdfReadError, ValueError, TypeError) as exc:
        raise ValueError(f"{path.name}: could not read PDF ({exc})") from exc
    if not rows:
        raise ValueError(f"{path.name}: no extractable text. Use a text export for scanned PDFs.")
    return BrainFile(path, hashlib.sha256(raw).hexdigest(), tuple(rows), warnings=tuple(warnings))


def _read_cache(path, target, digest):
    try:
        with gzip.open(target, "rb") as stream:
            encoded = stream.read(24_000_001)
        if len(encoded) > 24_000_000:
            return None
        record = json.loads(encoded)
        if record["version"] != 1 or record["sha256"] != digest:
            return None
        if "tabs" in record:
            snapshot = {**record["snapshot"], "tabs": record["tabs"]}
            rows = tuple(row for tab, values in snapshot["tabs"].items() for row in table_rows(tab, values))
            return BrainFile(path, digest, rows, snapshot)
        rows = tuple(BrainRow(source, number, tuple(tuple(pair) for pair in fields), title, body,
                              frozenset(tokens(" ".join(value for _, value in fields))),
                              tuple(identity) if identity else None)
                     for source, number, fields, title, body, identity in record["rows"])
        return BrainFile(path, digest, rows, warnings=tuple(record["warnings"]))
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        return None


def _write_cache(file, target):
    temporary = None
    try:
        parent = target.parent
        source_root = next(root for root in (parent, *parent.parents) if root.is_dir())
        if shutil.disk_usage(source_root).free < 3_030_000_000:
            return
        parent.mkdir(parents=True, exist_ok=True)
        existing = sum(item.stat().st_size for item in parent.glob("*.bdi.gz") if item != target)
        payload = {"version": 1, "sha256": file.sha256}
        if file.snapshot:
            payload.update(snapshot={key: value for key, value in file.snapshot.items() if key != "tabs"},
                           tabs=file.snapshot["tabs"])
        else:
            payload.update(rows=[(row.source, row.number, row.fields, row.title, row.text, row.legacy_identity)
                                 for row in file.rows], warnings=file.warnings)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > 24_000_000:
            return
        data = gzip.compress(raw, compresslevel=3)
        if existing + len(data) > 24_000_000:
            return
        with tempfile.NamedTemporaryFile(dir=parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
        temporary.replace(target)
    except (OSError, ValueError):
        # Cache failure never prevents source use.
        pass
    finally:
        if temporary:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def open_brain_file(path: Path, cache: Path | None = None) -> BrainFile:
    path = Path(path).resolve()
    suffix = path.suffix.lower()
    if suffix not in (".xlsx", ".json", ".csv", ".pdf"):
        raise ValueError("Choose a Brain Dump XLSX, JSON, CSV or PDF file.")
    raw = path.read_bytes()
    target = None if cache is None else cache / (hashlib.sha256(str(path).encode()).hexdigest() + ".bdi.gz")
    if target is not None:
        cached = _read_cache(path, target, hashlib.sha256(raw).hexdigest())
        if cached:
            return cached
    if suffix == ".pdf":
        file = _load_pdf(path, raw)
    elif suffix == ".csv":
        file = _load_csv(path, raw)
    else:
        try:
            snapshot = load_snapshot(path, raw)
        except (KeyError, TypeError, BadZipFile, OSError, ValueError) as exc:
            raise ValueError(f"{path.name}: could not open snapshot ({exc})") from exc
        rows = tuple(row for tab, records in snapshot["tabs"].items() for row in table_rows(tab, records))
        file = BrainFile(path, snapshot["source_sha256"], rows, snapshot)
    if target is not None:
        _write_cache(file, target)
    return file


def auto_brain_files(downloads: Path) -> list[Path]:
    """Discover only specifically named Brain Dump exports in Downloads."""
    names = re.compile(r"^(?:chatgpt[_ -])?(?:ongoing[_ -])?brain[_ -]?dump(?:$|[_ .(-])", re.I)
    try:
        files = [path for path in downloads.iterdir()
                 if path.is_file() and path.suffix.lower() in {".csv", ".json", ".xlsx", ".pdf"}
                 and names.match(path.stem)]
    except OSError:
        return []
    return sorted(files, key=lambda path: (path.suffix.lower() == ".pdf", path.name.casefold()))
