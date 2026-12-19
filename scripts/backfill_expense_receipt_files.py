#!/usr/bin/env python
"""Backfill ``dotmac-files`` records for pre-cutover expense receipts.

Legacy receipt entries in ``ExpenseClaimItem.receipt_url`` (single value
or JSON array) point at S3 keys (``expense_receipts/<org>/...``) or
local paths. For each legacy entry this script reads the bytes,
re-uploads through the tenant staging seam, and replaces the entry
with the staged file id -- one transaction per claim item. Within one
line the good entries are converted and anything else (web links,
missing or unsafe files) is left exactly as it was, so a single bad
entry never blocks the rest of the line. Re-running is safe: file-id
entries are skipped. Nothing deletes the old files (or the files left by
an undo); this tool never does.

Legacy entries are only read from inside the receipts folder, and only
from the line's own organisation folder (``expense_receipts/<org>/...``
or ``<receipts base>/<org>/...``). Absolute paths are resolved
(symlinks and ``..`` included) and refused if they leave that folder.

Usage (a plain run only counts; it never writes):
    python scripts/backfill_expense_receipt_files.py
    python scripts/backfill_expense_receipt_files.py --apply --undo-file PATH
    python scripts/backfill_expense_receipt_files.py --undo PATH [--apply]

``--dry-run`` is accepted (it is the default) and is refused together
with ``--apply``. The dry run checks that every file it would convert
exists and is readable; it does NOT run the file-type check, so a file
the real run rejects (``rejected_type``) can still count as
``would_convert``.

A line another transaction has open for more than a few seconds is
skipped (``locked``) and picked up by the next run; the tool never waits
for ever.

A line is changed only if its ``receipt_url`` still equals the value the
tool read (an UPDATE with that condition). If staff changed the line
meanwhile, nothing is written, the line is counted as
``changed_during_run`` (or ``line_gone`` if deleted) and the next run
picks it up.

Undo file: after a line's conditional update succeeds, and before the
commit, its old and new ``receipt_url`` values are appended to PATH (JSON
lines, created mode 600, refused if it already exists) and flushed to
disk. The first failed write stops the whole run. The file holds links
and is private: keep it in a root-only folder outside the code checkout
and the container, off Git and out of logs. Each run needs a new file.
To undo, run ``--undo PATH --apply``: a line is restored only if its
current value still equals the recorded new value (same conditional
update); others are counted as ``drifted``. A damaged LAST line (crash,
full disk) is ignored and reported; damage elsewhere refuses the file.
Without ``--apply``, ``--undo PATH`` only counts. Undo puts back links
that v1 cannot open, so use it only to correct a wrong conversion.

Undo folder: put the undo file in a folder the container's user (10001)
can write and nobody else can read; "root-only" would stop the tool
writing it. With several undo files, undo the newest first. ``--undo``
exits 1 if any line was ``locked``, ``drifted``, ``missing`` or failed.

If the receipts folder itself is not there (not attached to the
container), absolute-path entries are reported ``uploads_folder_absent``,
never ``missing``: attach the old folder and run again.

An unexpected error while saving a line (for example a database error)
rolls back and skips that whole line (``error:<Type>``, the type only);
later lines are unaffected.

Storage trouble: an object is ``missing`` only when storage says it is
not there. Any other storage failure stops the run (``storage_unavailable``)
so a short outage never labels good receipts as lost.

Output is a JSON summary of counts and reason codes. It never prints a
link, file name or person; failures are named by claim item id only.
Exit code 1 when any entry failed or the run stopped early.
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
from pathlib import Path
from uuid import UUID

from dotmac_files import ObjectMissing
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.db.session_context import session_for_org
from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimItem
from app.services.expense.receipt_files import receipt_file_id, stage_receipt
from app.services.expense.web_common import ExpenseWebCommonMixin
from app.services.file_upload import (
    FileStorageError,
    FileUploadError,
    get_expense_receipt_upload,
)
from app.services.storage import get_dotmac_files_provider
from app.tenant_catalog import organization_ids

KEY_PREFIX = "expense_receipts"


class LegacyReceiptError(Exception):
    """A legacy entry that cannot be read; ``code`` is safe to print."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class LineLocked(Exception):
    """Another transaction holds the line; it is left for the next run."""


#: How long the guarded UPDATE may wait for a row someone else is editing.
LOCK_TIMEOUT_MS = 3000


class StopRun(Exception):
    """The run cannot safely continue; ``code`` is safe to print."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _locate(entry: str, org_id: UUID) -> tuple[str, str | Path]:
    """Return ("key", key) or ("file", path) for a readable-in-principle entry.

    Raises LegacyReceiptError("unsafe_path") for anything outside the
    organisation's own receipts folder.
    """
    if "\x00" in entry or "\\" in entry:
        raise LegacyReceiptError("unsafe_path")
    org = str(org_id)
    if entry.startswith(f"{KEY_PREFIX}/"):
        parts = entry.split("/")
        if (
            len(parts) < 3
            or parts[1] != org
            or any(part in ("", ".", "..") for part in parts[1:])
        ):
            raise LegacyReceiptError("unsafe_path")
        return "key", entry
    base = get_expense_receipt_upload().base_path.resolve()
    candidate = Path(entry)
    try:
        resolved = (
            candidate.resolve(strict=False)
            if candidate.is_absolute()
            else (base / candidate).resolve(strict=False)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise LegacyReceiptError("unsafe_path") from exc
    try:
        relative = resolved.relative_to(base)
    except ValueError as exc:
        raise LegacyReceiptError("unsafe_path") from exc
    if len(relative.parts) < 2 or relative.parts[0] != org:
        raise LegacyReceiptError("unsafe_path")
    return "file", resolved


def _open_key(key: str):
    """Open a stored object; only an authoritative absence is ``missing``."""
    try:
        return get_dotmac_files_provider().open(key)
    except ObjectMissing as exc:
        raise LegacyReceiptError("missing") from exc
    except Exception as exc:  # outage, timeout, credentials: not "missing"
        raise StopRun("storage_unavailable") from exc


def _require_uploads_folder() -> None:
    """A missing receipts folder means "not attached", not "files lost"."""
    if not get_expense_receipt_upload().base_path.is_dir():
        raise LegacyReceiptError("uploads_folder_absent")


def _check_exists(kind: str, target: str | Path) -> None:
    if kind == "key":
        with _open_key(str(target)):
            return
    _require_uploads_folder()
    path = Path(target)
    if not path.is_file():
        raise LegacyReceiptError("missing")


def _read(kind: str, target: str | Path) -> bytes:
    if kind == "key":
        try:
            with _open_key(str(target)) as readable:
                return readable.read()
        except (LegacyReceiptError, StopRun):
            raise
        except Exception as exc:  # the read broke part-way
            raise StopRun("storage_unavailable") from exc
    _require_uploads_folder()
    try:
        return Path(target).read_bytes()
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError) as exc:
        raise LegacyReceiptError("missing") from exc
    except OSError as exc:
        raise LegacyReceiptError("unreadable") from exc


def _open_undo_file(path: str):
    """Create the undo file exclusively with mode 600."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


def _record_undo(undo, *, org_id: UUID, item_id: UUID, old: str, new: str) -> None:
    """Append and flush one record; any failure stops the run."""
    try:
        undo.write(
            json.dumps(
                {
                    "organization_id": str(org_id),
                    "item_id": str(item_id),
                    "old": old,
                    "new": new,
                }
            )
            + "\n"
        )
        undo.flush()
        os.fsync(undo.fileno())
    except (OSError, ValueError) as exc:
        raise StopRun("undo_write_failed") from exc


def _conditional_update(
    db: Session, org_id: UUID, item_id: UUID, old: str, new: str
) -> bool:
    """Change the line only if ``receipt_url`` still equals ``old``.

    Waits at most ``LOCK_TIMEOUT_MS`` for a row another transaction holds;
    then raises LineLocked (the caller rolls back and carries on).
    """
    db.execute(
        text("SELECT set_config('lock_timeout', :ms, true)"),
        {"ms": f"{LOCK_TIMEOUT_MS}ms"},
    )
    try:
        result = db.execute(
            update(ExpenseClaimItem)
            .where(
                ExpenseClaimItem.organization_id == org_id,
                ExpenseClaimItem.item_id == item_id,
                ExpenseClaimItem.receipt_url == old,
            )
            .values(receipt_url=new)
            .execution_options(synchronize_session=False)
        )
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) == "55P03":  # lock_not_available
            raise LineLocked from None
        raise
    return result.rowcount == 1


def _current_value(db: Session, org_id: UUID, item_id: UUID) -> str | None:
    return db.scalar(
        select(ExpenseClaimItem.receipt_url).where(
            ExpenseClaimItem.organization_id == org_id,
            ExpenseClaimItem.item_id == item_id,
        )
    )


def _line_exists(db: Session, org_id: UUID, item_id: UUID) -> bool:
    return (
        db.scalar(
            select(ExpenseClaimItem.item_id).where(
                ExpenseClaimItem.organization_id == org_id,
                ExpenseClaimItem.item_id == item_id,
            )
        )
        is not None
    )


def _empty_summary() -> dict:
    return {
        "items": 0,
        "entries": 0,
        "backfilled": 0,
        "would_convert": 0,
        "web_links_left": 0,
        "changed_during_run": 0,
        "line_gone": 0,
        "locked": 0,
        "failures": [],
    }


def backfill(db: Session, *, dry_run: bool, undo=None) -> dict:
    """Convert good legacy entries; ``undo`` is required unless dry_run."""
    if not dry_run and undo is None:
        raise ValueError("an undo file is required for a real run")
    summary = _empty_summary()
    count_key = "would_convert" if dry_run else "backfilled"
    rows = db.execute(
        select(
            ExpenseClaimItem.item_id,
            ExpenseClaimItem.receipt_url,
            ExpenseClaim.organization_id,
        )
        .join(ExpenseClaim, ExpenseClaim.claim_id == ExpenseClaimItem.claim_id)
        .where(ExpenseClaimItem.receipt_url.is_not(None))
    ).all()
    # Plain values, not live ORM rows: a line deleted or edited by staff
    # during the run cannot break a later read.
    for item_id, original, org_id in rows:
        entries = ExpenseWebCommonMixin._parse_receipt_urls(original)
        legacy = [entry for entry in entries if receipt_file_id(entry) is None]
        if not legacy:
            continue
        summary["items"] += 1
        try:
            rewritten: list[str] = []
            converted = 0
            line_failed = False
            for entry in entries:
                if receipt_file_id(entry) is not None:
                    rewritten.append(entry)
                    continue
                summary["entries"] += 1
                if ExpenseWebCommonMixin._is_remote_receipt(entry):
                    summary["web_links_left"] += 1
                    rewritten.append(entry)
                    continue
                try:
                    kind, target = _locate(entry, org_id)
                    if dry_run:
                        _check_exists(kind, target)
                        summary[count_key] += 1
                        rewritten.append(entry)
                        continue
                    content = _read(kind, target)
                    prepared = stage_receipt(
                        db,
                        org_id,
                        file_data=content,
                        content_type=mimetypes.guess_type(entry)[0] or "",
                        original_filename=Path(entry).name,
                    )
                except LegacyReceiptError as exc:
                    summary["failures"].append(
                        {"item_id": str(item_id), "reason": exc.code}
                    )
                    rewritten.append(entry)
                    continue
                except StopRun:
                    raise
                except FileStorageError as exc:
                    raise StopRun("storage_unavailable") from exc
                except FileUploadError:
                    summary["failures"].append(
                        {"item_id": str(item_id), "reason": "rejected_type"}
                    )
                    rewritten.append(entry)
                    continue
                except Exception as exc:  # reason names the type only
                    # An unexpected (often database) error can leave the
                    # transaction unusable: roll back and skip the WHOLE
                    # line, so nothing half-done is saved and the next
                    # line starts clean.
                    db.rollback()
                    summary["failures"].append(
                        {
                            "item_id": str(item_id),
                            "reason": f"error:{type(exc).__name__}",
                        }
                    )
                    line_failed = True
                    break
                rewritten.append(str(prepared.id))
                converted += 1
            if line_failed or dry_run or converted == 0:
                continue
            new_value = rewritten[0] if len(rewritten) == 1 else json.dumps(rewritten)
            try:
                won = _conditional_update(db, org_id, item_id, original, new_value)
            except LineLocked:
                # Someone has the line open; nothing written, next run retries.
                db.rollback()
                summary["locked"] += 1
                continue
            if not won:
                # Staff changed (or deleted) the line since it was read.
                # Write nothing; the next run picks it up.
                db.rollback()
                gone = not _line_exists(db, org_id, item_id)
                summary["line_gone" if gone else "changed_during_run"] += 1
                continue
            _record_undo(
                undo, org_id=org_id, item_id=item_id, old=original, new=new_value
            )
            db.commit()
            summary["backfilled"] += converted
        except StopRun as stop:
            db.rollback()
            summary["failures"].append({"item_id": str(item_id), "reason": stop.code})
            summary["stopped"] = stop.code
            return summary
        except Exception as exc:  # named per item; the run continues
            db.rollback()
            summary["failures"].append(
                {"item_id": str(item_id), "reason": f"error:{type(exc).__name__}"}
            )
    return summary


def undo_backfill(db: Session, org_id: UUID, records: list[dict], *, dry_run: bool):
    """Restore old values for this organisation's records still at ``new``."""
    summary: dict = {
        "restored": 0,
        "drifted": 0,
        "missing": 0,
        "locked": 0,
        "failures": [],
    }
    for record in records:
        if record.get("organization_id") != str(org_id):
            continue
        item_id = UUID(record["item_id"])
        try:
            _undo_one(db, org_id, item_id, record, dry_run, summary)
        except LineLocked:
            db.rollback()
            summary["locked"] += 1
        except Exception as exc:  # type only: the text can hold the links
            db.rollback()
            summary["failures"].append(
                {"item_id": str(item_id), "reason": f"error:{type(exc).__name__}"}
            )
    return summary


def _undo_one(db, org_id, item_id, record, dry_run, summary) -> None:
    if dry_run:
        current = _current_value(db, org_id, item_id)
        if current == record["new"]:
            summary["restored"] += 1
        elif _line_exists(db, org_id, item_id):
            summary["drifted"] += 1
        else:
            summary["missing"] += 1
        return
    if _conditional_update(db, org_id, item_id, record["new"], record["old"]):
        db.commit()
        summary["restored"] += 1
    else:
        db.rollback()
        gone = not _line_exists(db, org_id, item_id)
        summary["missing" if gone else "drifted"] += 1


def _load_undo_records(path: str) -> tuple[list[dict], int]:
    """Return (records, ignored_last_lines). Only a broken LAST line is ignored."""
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise SystemExit("undo file must be mode 600; refusing to read it")
    with open(path, encoding="utf-8") as handle:
        lines = [line for line in handle.read().split("\n") if line.strip()]
    records: list[dict] = []
    ignored = 0
    for index, line in enumerate(lines):
        try:
            record = json.loads(line)
            for key in ("organization_id", "item_id", "old", "new"):
                if not isinstance(record[key], str):
                    raise ValueError(key)
            UUID(record["item_id"])
        except (ValueError, KeyError, TypeError):
            if index == len(lines) - 1:
                ignored = 1
                break
            raise SystemExit("undo file is damaged before its last line; refusing it")
        records.append(record)
    return records, ignored


def _merge(total: dict, part: dict) -> None:
    for key, value in part.items():
        if isinstance(value, list):
            total.setdefault(key, []).extend(value)
        elif isinstance(value, int):
            total[key] = total.get(key, 0) + value
        else:
            total[key] = value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dry-run", action="store_true", help="count only (the default)"
    )
    parser.add_argument("--apply", action="store_true", help="write changes")
    parser.add_argument("--undo-file", help="new private file for old values")
    parser.add_argument(
        "--undo",
        help="restore old values from this undo file (several files: newest first)",
    )
    args = parser.parse_args(argv)
    if args.apply and args.dry_run:
        parser.error("--apply and --dry-run cannot be combined")
    if args.undo and args.undo_file:
        parser.error("--undo and --undo-file cannot be combined")
    if args.undo_file and not args.apply:
        parser.error("--undo-file is only used with --apply")
    if args.apply and not args.undo and not args.undo_file:
        parser.error("--apply needs --undo-file")
    dry_run = not args.apply
    summary: dict = {}
    # Cross-tenant authority is limited to discovering organizations.
    # Each organization's reads and writes use a fresh tenant session so
    # the ORM org filter and both RLS GUCs are primed (session_for_org).
    if args.undo:
        records, ignored = _load_undo_records(args.undo)
        if ignored:
            summary["undo_file_last_line_ignored"] = ignored
        for org_id in organization_ids(include_inactive=True):
            with session_for_org(org_id) as db:
                _merge(summary, undo_backfill(db, org_id, records, dry_run=dry_run))
        json.dump(summary, sys.stdout, indent=2)
        sys.stdout.write("\n")
        # Anything not restored cleanly is not a success.
        unclean = ("locked", "drifted", "missing", "failures")
        return 1 if any(summary.get(key) for key in unclean) else 0
    undo = None if dry_run else _open_undo_file(args.undo_file)
    try:
        for org_id in organization_ids(include_inactive=True):
            with session_for_org(org_id) as db:
                if undo is None:
                    part = backfill(db, dry_run=True)
                else:
                    part = backfill(db, dry_run=False, undo=undo)
                _merge(summary, part)
            if summary.get("stopped"):
                break
    finally:
        if undo is not None:
            undo.close()
    json.dump(summary, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if summary.get("failures") or summary.get("stopped") else 0


if __name__ == "__main__":
    raise SystemExit(main())
