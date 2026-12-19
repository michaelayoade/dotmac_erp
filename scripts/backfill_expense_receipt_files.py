#!/usr/bin/env python
"""Backfill ``dotmac-files`` records for pre-cutover expense receipts.

Legacy receipt entries in ``ExpenseClaimItem.receipt_url`` (single value
or JSON array) point at S3 keys (``expense_receipts/<org>/...``) or
local paths. For each legacy entry this script reads the bytes,
re-uploads through the tenant staging seam, and replaces the entry
with the staged file id -- one transaction per claim item. Within one
line the good entries are converted and anything else (web links,
missing or unsafe files) is left exactly as it was, so a single bad
entry never blocks the rest of the line. Legacy objects are not
deleted; orphan reconciliation owns that. Re-running is safe: file-id
entries are skipped.

Legacy entries are only read from inside the receipts folder, and only
from the line's own organisation folder (``expense_receipts/<org>/...``
or ``<receipts base>/<org>/...``). Absolute paths are resolved
(symlinks and ``..`` included) and refused if they leave that folder.

Usage:
    python scripts/backfill_expense_receipt_files.py --dry-run
    python scripts/backfill_expense_receipt_files.py --undo-file PATH
    python scripts/backfill_expense_receipt_files.py --undo PATH [--dry-run]

``--dry-run`` performs no writes but checks that every file it would
convert exists and is readable. NOTE: dry run is opt-in (a bare run
writes); a real run additionally needs ``--undo-file``.

Undo file: before a line is changed its old ``receipt_url`` and the new
value are appended to PATH (JSON lines, created mode 600, refused if it
already exists) and flushed to disk. The file holds links and is private:
keep it off Git and out of logs. To undo, run ``--undo PATH``: each line
whose current value still equals the recorded new value is restored to
the old value; lines changed since are left alone and counted as
``drifted``. Undo does not delete the new file records or objects
(orphan reconciliation owns that). Use ``--undo PATH --dry-run`` to
count first.

Output is a JSON summary of counts and reason codes. It never prints a
link, file name or person; failures are named by claim item id only.
Exit code 1 when any entry failed (missing, unsafe or error).
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session_context import session_for_org
from app.models.expense.expense_claim import ExpenseClaim, ExpenseClaimItem
from app.services.expense.receipt_files import receipt_file_id, stage_receipt
from app.services.expense.web_common import ExpenseWebCommonMixin
from app.services.file_upload import get_expense_receipt_upload
from app.services.storage import get_dotmac_files_provider
from app.tenant_catalog import organization_ids

KEY_PREFIX = "expense_receipts"


class LegacyReceiptError(Exception):
    """A legacy entry that cannot be read; ``code`` is safe to print."""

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


def _check_exists(kind: str, target: str | Path) -> None:
    try:
        if kind == "key":
            with get_dotmac_files_provider().open(str(target)):
                return
        elif not Path(target).is_file():
            raise LegacyReceiptError("missing")
    except LegacyReceiptError:
        raise
    except Exception as exc:
        raise LegacyReceiptError("missing") from exc


def _read(kind: str, target: str | Path) -> bytes:
    try:
        if kind == "key":
            with get_dotmac_files_provider().open(str(target)) as readable:
                return readable.read()
        return Path(target).read_bytes()
    except Exception as exc:
        raise LegacyReceiptError("missing") from exc


def _open_undo_file(path: str):
    """Create the undo file exclusively with mode 600."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    return os.fdopen(fd, "w", encoding="utf-8")


def _record_undo(undo, *, org_id: UUID, item_id: UUID, old: str, new: str) -> None:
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


def _empty_summary() -> dict:
    return {
        "items": 0,
        "entries": 0,
        "backfilled": 0,
        "web_links_left": 0,
        "failures": [],
    }


def backfill(db: Session, *, dry_run: bool, undo=None) -> dict:
    """Convert good legacy entries; ``undo`` is required unless dry_run."""
    if not dry_run and undo is None:
        raise ValueError("an undo file is required for a real run")
    summary = _empty_summary()
    rows = db.execute(
        select(ExpenseClaimItem, ExpenseClaim.organization_id)
        .join(ExpenseClaim, ExpenseClaim.claim_id == ExpenseClaimItem.claim_id)
        .where(ExpenseClaimItem.receipt_url.is_not(None))
    ).all()
    for item, org_id in rows:
        original = item.receipt_url
        entries = ExpenseWebCommonMixin._parse_receipt_urls(original)
        legacy = [entry for entry in entries if receipt_file_id(entry) is None]
        if not legacy:
            continue
        summary["items"] += 1
        try:
            rewritten: list[str] = []
            converted = 0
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
                        summary["backfilled"] += 1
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
                        {"item_id": str(item.item_id), "reason": exc.code}
                    )
                    rewritten.append(entry)
                    continue
                except Exception as exc:  # reason names the type only
                    summary["failures"].append(
                        {
                            "item_id": str(item.item_id),
                            "reason": f"error:{type(exc).__name__}",
                        }
                    )
                    rewritten.append(entry)
                    continue
                rewritten.append(str(prepared.id))
                converted += 1
            if dry_run or converted == 0:
                continue
            new_value = rewritten[0] if len(rewritten) == 1 else json.dumps(rewritten)
            _record_undo(
                undo,
                org_id=org_id,
                item_id=item.item_id,
                old=original,
                new=new_value,
            )
            item.receipt_url = new_value
            db.commit()
            summary["backfilled"] += converted
        except Exception as exc:  # named per item; the run continues
            db.rollback()
            summary["failures"].append(
                {
                    "item_id": str(item.item_id),
                    "reason": f"error:{type(exc).__name__}",
                }
            )
    return summary


def undo_backfill(db: Session, org_id: UUID, records: list[dict], *, dry_run: bool):
    """Restore old values for this organisation's records still at ``new``."""
    summary = {"restored": 0, "drifted": 0, "missing": 0}
    for record in records:
        if record.get("organization_id") != str(org_id):
            continue
        item = db.scalar(
            select(ExpenseClaimItem)
            .join(ExpenseClaim, ExpenseClaim.claim_id == ExpenseClaimItem.claim_id)
            .where(
                ExpenseClaim.organization_id == org_id,
                ExpenseClaimItem.item_id == UUID(record["item_id"]),
            )
        )
        if item is None:
            summary["missing"] += 1
        elif item.receipt_url != record["new"]:
            summary["drifted"] += 1
        else:
            summary["restored"] += 1
            if not dry_run:
                item.receipt_url = record["old"]
                db.commit()
    return summary


def _load_undo_records(path: str) -> list[dict]:
    mode = os.stat(path).st_mode & 0o777
    if mode & 0o077:
        raise SystemExit("undo file must be mode 600; refusing to read it")
    with open(path, encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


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
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--undo-file", help="new private file for old values")
    parser.add_argument("--undo", help="restore old values from this undo file")
    args = parser.parse_args(argv)
    if args.undo and args.undo_file:
        parser.error("--undo and --undo-file cannot be combined")
    if not args.undo and not args.dry_run and not args.undo_file:
        parser.error("a real run needs --undo-file (or use --dry-run)")
    summary: dict = {}
    # Cross-tenant authority is limited to discovering organizations.
    # Each organization's reads and writes use a fresh tenant session so
    # the ORM org filter and both RLS GUCs are primed (session_for_org).
    if args.undo:
        records = _load_undo_records(args.undo)
        for org_id in organization_ids(include_inactive=True):
            with session_for_org(org_id) as db:
                _merge(
                    summary,
                    undo_backfill(db, org_id, records, dry_run=args.dry_run),
                )
        json.dump(summary, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0
    undo = None if args.dry_run else _open_undo_file(args.undo_file)
    try:
        for org_id in organization_ids(include_inactive=True):
            with session_for_org(org_id) as db:
                _merge(summary, backfill(db, dry_run=args.dry_run, undo=undo))
    finally:
        if undo is not None:
            undo.close()
    json.dump(summary, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 1 if summary.get("failures") else 0


if __name__ == "__main__":
    raise SystemExit(main())
