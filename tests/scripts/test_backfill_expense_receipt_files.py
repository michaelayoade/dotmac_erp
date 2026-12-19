"""scripts/backfill_expense_receipt_files.py: per-entry conversion, safety, undo."""

from __future__ import annotations

import json
import os
import stat
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest

from scripts import backfill_expense_receipt_files as tool

ORG = UUID("00000000-0000-0000-0000-000000000001")
OTHER_ORG = UUID("00000000-0000-0000-0000-000000000002")
WEB = "https://cdn.example.com/receipts/r-001.pdf"


class Env:
    def __init__(self, tmp_path, monkeypatch):
        self.base = (tmp_path / "expense_receipts").resolve()
        (self.base / str(ORG)).mkdir(parents=True)
        (self.base / str(OTHER_ORG)).mkdir()
        self.outside = tmp_path / "outside"
        self.outside.mkdir()
        self.staged: list[bytes] = []
        self.keys: dict[str, bytes] = {}
        monkeypatch.setattr(
            tool,
            "get_expense_receipt_upload",
            lambda: SimpleNamespace(base_path=self.base),
        )
        monkeypatch.setattr(tool, "get_dotmac_files_provider", self._provider)
        monkeypatch.setattr(tool, "stage_receipt", self._stage)

    def _provider(self):
        env = self

        class Provider:
            def open(self, key):
                if key not in env.keys:
                    raise FileNotFoundError(key)
                readable = MagicMock()
                readable.__enter__.return_value = readable
                readable.__exit__.return_value = False
                readable.read.return_value = env.keys[key]
                return readable

        return Provider()

    def _stage(self, db, org_id, *, file_data, content_type, original_filename):
        self.staged.append(file_data)
        return SimpleNamespace(id=uuid4())

    def file(self, org, name, data=b"%PDF-1.4"):
        path = self.base / str(org) / name
        path.write_bytes(data)
        return path


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def _db(*items):
    db = MagicMock()
    db.execute.return_value.all.return_value = [(item, ORG) for item in items]
    return db


def _item(value):
    return SimpleNamespace(item_id=uuid4(), receipt_url=value)


def _undo(tmp_path):
    return tool._open_undo_file(str(tmp_path / "undo.jsonl"))


def test_mixed_line_converts_good_entries_and_leaves_web_link(env, tmp_path):
    good = env.file(ORG, "a.pdf", b"%PDF-A")
    item = _item(json.dumps([WEB, str(good)]))
    undo = _undo(tmp_path)

    summary = tool.backfill(_db(item), dry_run=False, undo=undo)
    undo.close()

    assert summary["backfilled"] == 1
    assert summary["web_links_left"] == 1
    assert summary["failures"] == []
    entries = json.loads(item.receipt_url)
    assert entries[0] == WEB
    UUID(entries[1])
    assert env.staged == [b"%PDF-A"]


def test_web_link_only_line_is_untouched(env, tmp_path):
    item = _item(WEB)
    summary = tool.backfill(_db(item), dry_run=False, undo=_undo(tmp_path))
    assert item.receipt_url == WEB
    assert summary["web_links_left"] == 1
    assert summary["backfilled"] == 0


def test_missing_file_is_named_by_code_and_left(env, tmp_path):
    missing = str(env.base / str(ORG) / "gone.pdf")
    good = env.file(ORG, "ok.pdf")
    item = _item(json.dumps([missing, str(good)]))

    summary = tool.backfill(_db(item), dry_run=False, undo=_undo(tmp_path))

    entries = json.loads(item.receipt_url)
    assert entries[0] == missing
    UUID(entries[1])
    assert summary["failures"] == [{"item_id": str(item.item_id), "reason": "missing"}]


def test_legacy_key_is_read_through_provider(env, tmp_path):
    key = f"expense_receipts/{ORG}/k.pdf"
    env.keys[key] = b"%PDF-K"
    item = _item(key)

    summary = tool.backfill(_db(item), dry_run=False, undo=_undo(tmp_path))

    UUID(item.receipt_url)
    assert env.staged == [b"%PDF-K"]
    assert summary["backfilled"] == 1


@pytest.mark.parametrize(
    "build",
    [
        lambda env: str(env.outside / "x.pdf"),
        lambda env: str(env.base / str(ORG) / ".." / ".." / "outside" / "x.pdf"),
        lambda env: "../outside/x.pdf",
        lambda env: str(env.base / str(OTHER_ORG) / "x.pdf"),
        lambda env: f"expense_receipts/{OTHER_ORG}/x.pdf",
        lambda env: f"expense_receipts/{ORG}/../{OTHER_ORG}/x.pdf",
        lambda env: "/etc/passwd",
    ],
)
def test_paths_outside_the_receipts_folder_are_refused(env, tmp_path, build):
    (env.outside / "x.pdf").write_bytes(b"%PDF-secret")
    env.file(OTHER_ORG, "x.pdf", b"%PDF-secret")
    env.keys[f"expense_receipts/{OTHER_ORG}/x.pdf"] = b"%PDF-secret"
    entry = build(env)
    item = _item(entry)

    summary = tool.backfill(_db(item), dry_run=False, undo=_undo(tmp_path))

    assert item.receipt_url == entry
    assert env.staged == []
    assert summary["failures"] == [
        {"item_id": str(item.item_id), "reason": "unsafe_path"}
    ]


def test_symlink_escaping_the_folder_is_refused(env, tmp_path):
    (env.outside / "x.pdf").write_bytes(b"%PDF-secret")
    link = env.base / str(ORG) / "link.pdf"
    link.symlink_to(env.outside / "x.pdf")
    item = _item(str(link))

    summary = tool.backfill(_db(item), dry_run=False, undo=_undo(tmp_path))

    assert env.staged == []
    assert summary["failures"][0]["reason"] == "unsafe_path"


def test_dry_run_checks_existence_and_writes_nothing(env):
    good = env.file(ORG, "a.pdf")
    missing = str(env.base / str(ORG) / "gone.pdf")
    ok_item, bad_item = _item(str(good)), _item(missing)
    db = _db(ok_item, bad_item)

    summary = tool.backfill(db, dry_run=True)

    assert summary["backfilled"] == 1  # would convert
    assert summary["failures"] == [
        {"item_id": str(bad_item.item_id), "reason": "missing"}
    ]
    assert ok_item.receipt_url == str(good)
    assert env.staged == []
    db.commit.assert_not_called()


def test_real_run_without_undo_file_is_refused(env):
    with pytest.raises(ValueError):
        tool.backfill(_db(_item(WEB)), dry_run=False)
    with pytest.raises(SystemExit):
        tool.main([])


def test_rerun_is_a_no_op(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    item = _item(str(good))
    tool.backfill(_db(item), dry_run=False, undo=_undo(tmp_path))
    converted = item.receipt_url
    staged = list(env.staged)

    again = tool.backfill(
        _db(item), dry_run=False, undo=tool._open_undo_file(str(tmp_path / "u2"))
    )

    assert again["items"] == 0 and again["backfilled"] == 0
    assert item.receipt_url == converted
    assert env.staged == staged


def test_undo_file_is_private_and_restores_old_values(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    old = json.dumps([WEB, str(good)])
    item = _item(old)
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))

    tool.backfill(_db(item), dry_run=False, undo=undo)
    undo.close()

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    records = tool._load_undo_records(str(path))
    assert records[0]["old"] == old
    assert records[0]["new"] == item.receipt_url
    assert records[0]["item_id"] == str(item.item_id)

    db = MagicMock()
    db.scalar.return_value = item
    result = tool.undo_backfill(db, ORG, records, dry_run=False)
    assert result == {"restored": 1, "drifted": 0, "missing": 0}
    assert item.receipt_url == old


def test_undo_leaves_lines_changed_since_and_dry_run_writes_nothing(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    item = _item(str(good))
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))
    tool.backfill(_db(item), dry_run=False, undo=undo)
    undo.close()
    records = tool._load_undo_records(str(path))
    db = MagicMock()
    db.scalar.return_value = item

    counted = tool.undo_backfill(db, ORG, records, dry_run=True)
    assert counted["restored"] == 1
    assert item.receipt_url != str(good)

    item.receipt_url = "edited-since"
    drifted = tool.undo_backfill(db, ORG, records, dry_run=False)
    assert drifted["drifted"] == 1
    assert item.receipt_url == "edited-since"


def test_undo_file_cannot_be_overwritten_or_read_when_world_readable(tmp_path):
    path = tmp_path / "undo.jsonl"
    tool._open_undo_file(str(path)).close()
    with pytest.raises(FileExistsError):
        tool._open_undo_file(str(path))
    os.chmod(path, 0o644)
    with pytest.raises(SystemExit):
        tool._load_undo_records(str(path))


def test_summary_never_contains_links_names_or_paths(env, tmp_path):
    good = env.file(ORG, "secret-name.pdf")
    missing = str(env.base / str(ORG) / "private-person.pdf")
    item = _item(json.dumps([WEB, str(good), missing, "../outside/x.pdf"]))

    summary = tool.backfill(_db(item), dry_run=False, undo=_undo(tmp_path))

    text = json.dumps(summary)
    for needle in ("secret-name", "private-person", "cdn.example.com", "outside", "/"):
        assert needle not in text
