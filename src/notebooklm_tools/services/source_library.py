"""Compare a source catalogue and import the selected items in order."""

import hashlib
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal, TypedDict
from urllib.parse import urlsplit, urlunsplit

from ..core.constants import SUPPORTED_FILE_EXTENSIONS
from ..core.exceptions import FileValidationError
from ..core.sources import open_source_file
from .errors import ConflictError, ValidationError
from .source_journal import (
    SourceJournal,
    SourceJournalUnavailable,
    SourceReceipt,
    SourceScope,
    receipt,
    validate_operation_id,
)

_MAX_BATCH_ITEMS = 12
_MAX_PDF_BYTES = 32 * 1024 * 1024
_MAX_BATCH_PDF_BYTES = 64 * 1024 * 1024


class CatalogueMatch(TypedDict):
    item: dict[str, str]
    status: Literal["matched", "missing", "possible_match", "ambiguous"]
    sources: list[dict[str, object]]


class CatalogueComparison(TypedDict):
    matches: list[CatalogueMatch]


class CatalogueImport(TypedDict):
    items: list[SourceReceipt]


def _required_text(item: Mapping[str, object], key: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValidationError(f"Supply {key} for the source.")
    return value


def _url(value: str) -> str:
    """Normalize the host and port without changing query parameter order."""
    value = value.strip()
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        raise ValidationError("Supply a valid HTTP or HTTPS source URL.") from None
    if (
        parsed.scheme not in {"http", "https"}
        or not host
        or parsed.username is not None
        or "\\" in value
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value)
    ):
        raise ValidationError("Supply a valid HTTP or HTTPS source URL.")
    if ":" in host:
        host = f"[{host}]"
    if port is not None and (parsed.scheme, port) not in {("http", 80), ("https", 443)}:
        host = f"{host}:{port}"
    return urlunsplit((parsed.scheme, host, parsed.path or "/", parsed.query, ""))


def _stored_url(value: object) -> str | None:
    if isinstance(value, str):
        try:
            return _url(value)
        except ValidationError:
            pass
    return None


def _filename(value: str) -> str:
    if value in {".", ".."} or not value.isprintable() or "/" in value or "\\" in value:
        raise ValidationError("Supply a file name without a directory path.")
    return value


def compare_catalogue(
    entries: Iterable[Mapping[str, object]], sources: Iterable[Mapping[str, object]]
) -> CatalogueComparison:
    """Compare source IDs, URLs, or local file names with notebook sources."""
    by_id: dict[object, list[dict[str, object]]] = {}
    by_url: dict[str, list[dict[str, object]]] = {}
    by_title: dict[str, list[dict[str, object]]] = {}
    for item in sources:
        source_id = item.get("id")
        if not isinstance(source_id, str) or not source_id:
            continue
        source = dict(item)
        by_id.setdefault(source_id, []).append(source)
        if url := _stored_url(source.get("url")):
            by_url.setdefault(url, []).append(source)
        if isinstance(title := source.get("title"), str):
            by_title.setdefault(title, []).append(source)

    matches: list[CatalogueMatch] = []
    for entry in entries:
        if len(entry) != 1:
            raise ValidationError("Supply one source ID, URL, or file name per catalogue item.")
        key = next(iter(entry))
        value = _required_text(entry, key)
        if key == "source_id":
            found = by_id.get(value, [])
        elif key == "url":
            found = by_url.get(_url(value), [])
        elif key == "filename":
            found = by_title.get(_filename(value), [])
        else:
            raise ValidationError("Supply a source ID, URL, or file name for the catalogue item.")

        status: Literal["matched", "missing", "possible_match", "ambiguous"]
        if not found:
            status = "missing"
        elif len(found) > 1:
            status = "ambiguous"
        else:
            status = "possible_match" if key == "filename" else "matched"
        matches.append({"item": {key: value}, "status": status, "sources": found})
    return {"matches": matches}


def _file_fingerprint(
    path: Path, *, pdf_only: bool, allowed_file_roots: tuple[Path, ...] | None
) -> tuple[str, int]:
    from .sources import _validate_file_path_allowlist

    if allowed_file_roots is None:
        _validate_file_path_allowlist(str(path))
    extension = path.suffix.lower()
    if pdf_only and extension != ".pdf":
        raise ValidationError("Select a PDF file for catalogue import.")
    if extension not in SUPPORTED_FILE_EXTENSIONS:
        raise ValidationError("Select a file type that Notebook supports.")
    try:
        with open_source_file(path, allowed_file_roots) as contents:
            size = os.fstat(contents.fileno()).st_size
            if size == 0:
                raise ValidationError("Select a file that contains data.")
            if pdf_only:
                if size > _MAX_PDF_BYTES or b"%PDF-" not in contents.read(1024):
                    raise ValidationError("Select a PDF file of up to 32 MiB.")
                contents.seek(0)
            digest = hashlib.file_digest(contents, "sha256").hexdigest()
            return digest, size
    except FileValidationError as error:
        raise ValidationError(error.message) from None
    except (OSError, ValueError):
        raise ValidationError("Cannot read the selected file for upload.") from None


def prepare_source(
    item: Mapping[str, object],
    *,
    pdf_only: bool = False,
    allowed_file_roots: tuple[Path, ...] | None = None,
) -> tuple[dict[str, Any], dict[str, object]]:
    """Validate the writable source parameters and prepare their journal input."""
    kind = _required_text(item, "source_type")
    options: dict[str, Any] = {"source_type": kind}
    if item.get("title") is not None:
        options["title"] = _required_text(item, "title")
    if kind == "text":
        options["text"] = _required_text(item, "text")
    elif kind == "url":
        options["url"] = _url(_required_text(item, "url"))
    elif kind == "file":
        try:
            path = Path(_required_text(item, "file_path")).expanduser()
        except RuntimeError:
            raise ValidationError("Enter the path to the selected file.") from None
        digest, size = _file_fingerprint(
            path, pdf_only=pdf_only, allowed_file_roots=allowed_file_roots
        )
        # Guarded paths have no symbolic links. Do not follow a link added after the read.
        path = Path(os.path.abspath(path)) if allowed_file_roots is not None else path.resolve()
        options.update(file_path=str(path), expected_sha256=digest)
        return options, {**options, "file_size": size}
    elif not pdf_only and kind == "drive":
        options["document_id"] = _required_text(item, "document_id")
        document_type = item.get("doc_type", "doc")
        if document_type not in ("doc", "slides", "sheets", "pdf"):
            raise ValidationError("Supply a valid Drive document type.")
        options["doc_type"] = document_type
    else:
        raise ValidationError(
            "Select PDF, text, or URL for catalogue import." if pdf_only else "Invalid source type."
        )
    return options, options.copy()


def import_catalogue(
    journal: SourceJournal,
    scope: SourceScope,
    items: Sequence[Mapping[str, object]],
    run: Callable[[str, dict[str, Any], dict[str, object]], SourceReceipt],
    *,
    pdf_only: bool = True,
    allowed_file_roots: tuple[Path, ...] | None = None,
) -> CatalogueImport:
    """Validate all selections, then stop writing at the first unconfirmed result."""
    if not 1 <= len(items) <= _MAX_BATCH_ITEMS:
        raise ValidationError("Select 1 to 12 catalogue items per import.")
    prepared = []
    identifiers = set()
    total_pdf_bytes = 0
    for item in items:
        identifier = validate_operation_id(_required_text(item, "operation_id"))
        if identifier in identifiers:
            raise ValidationError("Use a different operation ID for each item.")
        identifiers.add(identifier)
        options, parameters = prepare_source(
            item, pdf_only=pdf_only, allowed_file_roots=allowed_file_roots
        )
        if isinstance(size := parameters.get("file_size"), int):
            total_pdf_bytes += size
        if total_pdf_bytes > _MAX_BATCH_PDF_BYTES:
            raise ValidationError("Select up to 64 MiB of PDF files per import.")
        journal.check_request(scope, identifier, parameters)
        prepared.append((identifier, options, parameters))

    results: list[SourceReceipt] = []
    stopped = False
    for identifier, options, parameters in prepared:
        try:
            if stopped:
                outcome = journal.check_request(scope, identifier, parameters) or receipt(
                    identifier, "not_attempted"
                )
            else:
                outcome = run(identifier, options, parameters)
        except ConflictError:
            outcome = receipt(identifier, "conflict")
        except SourceJournalUnavailable:
            outcome = receipt(identifier, "journal_unavailable")
        stopped = stopped or outcome["outcome"] != "ok"
        results.append(outcome)
    return {"items": results}
