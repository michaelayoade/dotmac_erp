"""scripts/backfill_expense_receipt_files.py: per-entry conversion, safety, undo.

The conditional UPDATE itself is proved on PostgreSQL in
tests/integration/test_expense_receipt_backfill_pg.py; here the line store is
a dict and ``_conditional_update`` / ``_line_exists`` / ``_current_value`` act
on it.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from dotmac_files import ObjectMissing, StorageUnavailable

from app.services.file_upload import FileStorageError, InvalidContentTypeError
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
        self.provider_error: Exception | None = None
        self.stage_error: Exception | None = None
        self.lines: dict[UUID, str] = {}
        self.before_stage = None  # hook: simulate staff editing mid-run
        monkeypatch.setattr(
            tool,
            "get_expense_receipt_upload",
            lambda: SimpleNamespace(base_path=self.base),
        )
        monkeypatch.setattr(tool, "get_dotmac_files_provider", self._provider)
        monkeypatch.setattr(tool, "stage_receipt", self._stage)
        monkeypatch.setattr(tool, "_conditional_update", self._cond)
        monkeypatch.setattr(tool, "_line_exists", lambda db, o, i: i in self.lines)
        monkeypatch.setattr(tool, "_current_value", lambda db, o, i: self.lines.get(i))

    def _cond(self, db, org_id, item_id, old, new):
        if self.lines.get(item_id) == old:
            self.lines[item_id] = new
            return True
        return False

    def _provider(self):
        env = self

        class Provider:
            def open(self, key):
                if env.provider_error is not None:
                    raise env.provider_error
                if key not in env.keys:
                    raise ObjectMissing("gone")
                readable = MagicMock()
                readable.__enter__.return_value = readable
                readable.__exit__.return_value = False
                readable.read.return_value = env.keys[key]
                return readable

        return Provider()

    def _stage(self, db, org_id, *, file_data, content_type, original_filename):
        if self.before_stage:
            self.before_stage()
        if self.stage_error is not None:
            raise self.stage_error
        self.staged.append(file_data)
        return SimpleNamespace(id=uuid4())

    def file(self, org, name, data=b"%PDF-1.4"):
        path = self.base / str(org) / name
        path.write_bytes(data)
        return path

    def line(self, value):
        item_id = uuid4()
        self.lines[item_id] = value
        return item_id

    def db(self):
        db = MagicMock()
        db.execute.return_value.all.return_value = [
            (item_id, value, ORG) for item_id, value in list(self.lines.items())
        ]
        return db


@pytest.fixture
def env(tmp_path, monkeypatch):
    return Env(tmp_path, monkeypatch)


def _undo(tmp_path, name="undo.jsonl"):
    return tool._open_undo_file(str(tmp_path / name))


def test_mixed_line_converts_good_entries_and_leaves_web_link(env, tmp_path):
    good = env.file(ORG, "a.pdf", b"%PDF-A")
    item = env.line(json.dumps([WEB, str(good)]))
    undo = _undo(tmp_path)

    summary = tool.backfill(env.db(), dry_run=False, undo=undo)
    undo.close()

    assert summary["backfilled"] == 1
    assert summary["web_links_left"] == 1
    assert summary["failures"] == []
    entries = json.loads(env.lines[item])
    assert entries[0] == WEB
    UUID(entries[1])
    assert env.staged == [b"%PDF-A"]


def test_web_link_only_line_is_untouched(env, tmp_path):
    item = env.line(WEB)
    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))
    assert env.lines[item] == WEB
    assert summary["web_links_left"] == 1
    assert summary["backfilled"] == 0


def test_missing_file_is_named_by_code_and_left(env, tmp_path):
    missing = str(env.base / str(ORG) / "gone.pdf")
    good = env.file(ORG, "ok.pdf")
    item = env.line(json.dumps([missing, str(good)]))

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    entries = json.loads(env.lines[item])
    assert entries[0] == missing
    UUID(entries[1])
    assert summary["failures"] == [{"item_id": str(item), "reason": "missing"}]


def test_legacy_key_is_read_through_provider(env, tmp_path):
    key = f"expense_receipts/{ORG}/k.pdf"
    env.keys[key] = b"%PDF-K"
    item = env.line(key)

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    UUID(env.lines[item])
    assert env.staged == [b"%PDF-K"]
    assert summary["backfilled"] == 1


def test_object_absent_in_storage_is_missing_and_run_continues(env, tmp_path):
    first = env.line(f"expense_receipts/{ORG}/absent.pdf")
    key = f"expense_receipts/{ORG}/k.pdf"
    env.keys[key] = b"%PDF-K"
    second = env.line(key)

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert summary["failures"] == [{"item_id": str(first), "reason": "missing"}]
    assert env.lines[first] == f"expense_receipts/{ORG}/absent.pdf"
    UUID(env.lines[second])
    assert "stopped" not in summary


def test_storage_outage_stops_the_run_and_labels_nothing_missing(env, tmp_path):
    env.provider_error = StorageUnavailable("down")
    first = env.line(f"expense_receipts/{ORG}/a.pdf")
    second = env.line(f"expense_receipts/{ORG}/b.pdf")

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert summary["stopped"] == "storage_unavailable"
    assert [f["reason"] for f in summary["failures"]] == ["storage_unavailable"]
    assert "missing" not in json.dumps(summary)
    assert env.lines[first].startswith("expense_receipts/")
    assert env.lines[second].startswith("expense_receipts/")
    assert env.staged == []


def test_unknown_provider_error_is_an_outage_not_missing(env, tmp_path):
    env.provider_error = RuntimeError("connection reset")
    env.line(f"expense_receipts/{ORG}/a.pdf")

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert summary["stopped"] == "storage_unavailable"


def test_storage_error_while_saving_stops_the_run(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    env.stage_error = FileStorageError("down")
    env.line(str(good))

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert summary["stopped"] == "storage_unavailable"


def test_rejected_file_type_is_named_and_left(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    env.stage_error = InvalidContentTypeError("nope")
    item = env.line(str(good))

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert summary["failures"] == [{"item_id": str(item), "reason": "rejected_type"}]
    assert env.lines[item] == str(good)
    assert "stopped" not in summary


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
    item = env.line(entry)

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert env.lines[item] == entry
    assert env.staged == []
    assert summary["failures"] == [{"item_id": str(item), "reason": "unsafe_path"}]


def test_symlink_escaping_the_folder_is_refused(env, tmp_path):
    (env.outside / "x.pdf").write_bytes(b"%PDF-secret")
    link = env.base / str(ORG) / "link.pdf"
    link.symlink_to(env.outside / "x.pdf")
    env.line(str(link))

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert env.staged == []
    assert summary["failures"][0]["reason"] == "unsafe_path"


def test_dry_run_checks_existence_counts_would_convert_and_writes_nothing(env):
    good = env.file(ORG, "a.pdf")
    missing = str(env.base / str(ORG) / "gone.pdf")
    ok_item = env.line(str(good))
    bad_item = env.line(missing)
    db = env.db()

    summary = tool.backfill(db, dry_run=True)

    assert summary["would_convert"] == 1
    assert summary["backfilled"] == 0
    assert summary["failures"] == [{"item_id": str(bad_item), "reason": "missing"}]
    assert env.lines[ok_item] == str(good)
    assert env.staged == []
    db.commit.assert_not_called()


def test_dry_run_with_storage_outage_stops_without_calling_files_missing(env):
    env.provider_error = StorageUnavailable("down")
    env.line(f"expense_receipts/{ORG}/a.pdf")

    summary = tool.backfill(env.db(), dry_run=True)

    assert summary["stopped"] == "storage_unavailable"


def test_real_run_without_undo_file_is_refused(env):
    with pytest.raises(ValueError):
        tool.backfill(env.db(), dry_run=False)


def test_line_changed_during_run_is_not_overwritten(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    item = env.line(str(good))
    staff_value = json.dumps([str(good), WEB])
    env.before_stage = lambda: env.lines.__setitem__(item, staff_value)
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))

    summary = tool.backfill(env.db(), dry_run=False, undo=undo)
    undo.close()

    assert env.lines[item] == staff_value
    assert summary["changed_during_run"] == 1
    assert summary["backfilled"] == 0
    assert summary["line_gone"] == 0
    assert path.read_text() == ""  # no undo record for a write that never happened


def test_locked_line_is_skipped_counted_and_run_continues(env, tmp_path, monkeypatch):
    first = env.line(str(env.file(ORG, "a.pdf")))
    second = env.line(str(env.file(ORG, "b.pdf")))
    original = env._cond

    def cond(db, org_id, item_id, old, new):
        if item_id == first:
            raise tool.LineLocked
        return original(db, org_id, item_id, old, new)

    monkeypatch.setattr(tool, "_conditional_update", cond)
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))
    db = env.db()

    summary = tool.backfill(db, dry_run=False, undo=undo)
    undo.close()

    assert summary["locked"] == 1
    assert summary["backfilled"] == 1
    assert summary["failures"] == []
    db.rollback.assert_called()
    assert path.read_text().count("\n") == 1  # only the second line recorded
    UUID(env.lines[second])


def test_undo_skips_a_locked_line(env, monkeypatch):
    def locked(*args):
        raise tool.LineLocked

    monkeypatch.setattr(tool, "_conditional_update", locked)
    records = [
        {
            "organization_id": str(ORG),
            "item_id": str(uuid4()),
            "old": "o",
            "new": "n",
        }
    ]

    result = tool.undo_backfill(MagicMock(), ORG, records, dry_run=False)

    assert result["locked"] == 1 and result["restored"] == 0


def test_line_deleted_during_run_is_counted_and_run_continues(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    other = env.file(ORG, "b.pdf")
    first = env.line(str(good))
    second = env.line(str(other))
    env.before_stage = lambda: env.lines.pop(first, None)

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert summary["line_gone"] == 1
    assert summary["backfilled"] == 1
    UUID(env.lines[second])


def test_undo_record_is_written_after_the_update_and_before_the_commit(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    env.line(str(good))
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))
    db = env.db()
    seen = {}
    db.commit.side_effect = lambda: seen.update(at_commit=path.read_text())

    tool.backfill(db, dry_run=False, undo=undo)
    undo.close()

    assert seen["at_commit"].count("\n") == 1


def test_undo_write_failure_stops_the_run_and_rolls_back(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    env.line(str(good))
    env.line(str(env.file(ORG, "b.pdf")))
    undo = MagicMock()
    undo.write.side_effect = OSError("disk full")
    db = env.db()

    summary = tool.backfill(db, dry_run=False, undo=undo)

    assert summary["stopped"] == "undo_write_failed"
    db.rollback.assert_called()
    db.commit.assert_not_called()
    assert len(summary["failures"]) == 1  # the run stopped at the first line


def test_rerun_is_a_no_op(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    item = env.line(str(good))
    tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))
    converted = env.lines[item]
    staged = list(env.staged)

    again = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path, "u2"))

    assert again["items"] == 0 and again["backfilled"] == 0
    assert env.lines[item] == converted
    assert env.staged == staged


def test_undo_file_is_private_and_restores_old_values(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    old = json.dumps([WEB, str(good)])
    item = env.line(old)
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))

    tool.backfill(env.db(), dry_run=False, undo=undo)
    undo.close()

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    records, ignored = tool._load_undo_records(str(path))
    assert ignored == 0
    assert records[0]["old"] == old
    assert records[0]["new"] == env.lines[item]
    assert records[0]["item_id"] == str(item)

    result = tool.undo_backfill(MagicMock(), ORG, records, dry_run=False)
    assert result == {
        "restored": 1,
        "drifted": 0,
        "missing": 0,
        "locked": 0,
        "failures": [],
    }
    assert env.lines[item] == old


def test_undo_leaves_lines_changed_since_and_dry_run_writes_nothing(env, tmp_path):
    good = env.file(ORG, "a.pdf")
    item = env.line(str(good))
    path = tmp_path / "undo.jsonl"
    undo = tool._open_undo_file(str(path))
    tool.backfill(env.db(), dry_run=False, undo=undo)
    undo.close()
    records, _ = tool._load_undo_records(str(path))
    converted = env.lines[item]

    counted = tool.undo_backfill(MagicMock(), ORG, records, dry_run=True)
    assert counted["restored"] == 1
    assert env.lines[item] == converted

    env.lines[item] = "edited-since"
    drifted = tool.undo_backfill(MagicMock(), ORG, records, dry_run=False)
    assert drifted["drifted"] == 1
    assert env.lines[item] == "edited-since"

    del env.lines[item]
    gone = tool.undo_backfill(MagicMock(), ORG, records, dry_run=False)
    assert gone["missing"] == 1


def test_undo_file_cannot_be_overwritten_or_read_when_world_readable(tmp_path):
    path = tmp_path / "undo.jsonl"
    tool._open_undo_file(str(path)).close()
    with pytest.raises(FileExistsError):
        tool._open_undo_file(str(path))
    os.chmod(path, 0o644)
    with pytest.raises(SystemExit):
        tool._load_undo_records(str(path))


def _record(n):
    return json.dumps(
        {"organization_id": str(ORG), "item_id": str(uuid4()), "old": "o", "new": n}
    )


def test_half_written_last_undo_line_is_ignored_and_reported(tmp_path):
    path = tmp_path / "undo.jsonl"
    path.write_text(
        _record("a") + "\n" + _record("b") + "\n" + '{"organization_id": "x", "ite'
    )
    os.chmod(path, 0o600)

    records, ignored = tool._load_undo_records(str(path))

    assert len(records) == 2
    assert ignored == 1


def test_damage_before_the_last_line_refuses_the_file(tmp_path):
    path = tmp_path / "undo.jsonl"
    path.write_text(_record("a") + "\n" + "garbage\n" + _record("b") + "\n")
    os.chmod(path, 0o600)

    with pytest.raises(SystemExit):
        tool._load_undo_records(str(path))


def test_summary_never_contains_links_names_or_paths(env, tmp_path):
    good = env.file(ORG, "secret-name.pdf")
    missing = str(env.base / str(ORG) / "private-person.pdf")
    env.line(json.dumps([WEB, str(good), missing, "../outside/x.pdf"]))

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    text = json.dumps(summary)
    for needle in ("secret-name", "private-person", "cdn.example.com", "outside", "/"):
        assert needle not in text


# ---- command line -----------------------------------------------------------


def _main_env(monkeypatch):
    monkeypatch.setattr(tool, "organization_ids", lambda **_: [ORG])

    class _Session:
        def __enter__(self):
            return MagicMock()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tool, "session_for_org", lambda org_id: _Session())
    calls = []

    def fake_backfill(db, *, dry_run, undo=None):
        calls.append((dry_run, undo))
        return {"items": 0, "failures": []}

    monkeypatch.setattr(tool, "backfill", fake_backfill)
    return calls


def test_plain_run_is_a_dry_run(monkeypatch, capsys):
    calls = _main_env(monkeypatch)
    assert tool.main([]) == 0
    assert calls == [(True, None)]


def test_dry_run_flag_is_accepted(monkeypatch):
    calls = _main_env(monkeypatch)
    assert tool.main(["--dry-run"]) == 0
    assert calls == [(True, None)]


def test_apply_needs_an_undo_file(monkeypatch):
    calls = _main_env(monkeypatch)
    with pytest.raises(SystemExit):
        tool.main(["--apply"])
    assert calls == []


def test_apply_and_dry_run_together_are_refused(monkeypatch, tmp_path):
    calls = _main_env(monkeypatch)
    with pytest.raises(SystemExit):
        tool.main(["--apply", "--dry-run", "--undo-file", str(tmp_path / "u")])
    assert calls == []


def test_undo_file_without_apply_is_refused(monkeypatch, tmp_path):
    calls = _main_env(monkeypatch)
    with pytest.raises(SystemExit):
        tool.main(["--undo-file", str(tmp_path / "u")])
    assert calls == []
    assert not (tmp_path / "u").exists()


def test_apply_with_undo_file_runs_for_real_with_a_private_file(monkeypatch, tmp_path):
    calls = _main_env(monkeypatch)
    path = tmp_path / "u.jsonl"

    assert tool.main(["--apply", "--undo-file", str(path)]) == 0

    assert calls[0][0] is False and calls[0][1] is not None
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_undo_without_apply_only_counts(monkeypatch, tmp_path, capsys):
    _main_env(monkeypatch)
    path = tmp_path / "u.jsonl"
    path.write_text(_record("n") + "\n")
    os.chmod(path, 0o600)
    seen = []
    monkeypatch.setattr(
        tool,
        "undo_backfill",
        lambda db, org, records, *, dry_run: (
            seen.append(dry_run) or {"restored": 0, "drifted": 0, "missing": 0}
        ),
    )

    tool.main(["--undo", str(path)])
    tool.main(["--undo", str(path), "--apply"])

    assert seen == [True, False]


def test_stop_halts_remaining_organisations_and_exits_nonzero(monkeypatch):
    monkeypatch.setattr(tool, "organization_ids", lambda **_: [ORG, OTHER_ORG])
    seen = []

    class _Session:
        def __enter__(self):
            return MagicMock()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tool, "session_for_org", lambda org_id: _Session())
    monkeypatch.setattr(
        tool,
        "backfill",
        lambda db, *, dry_run, undo=None: (
            seen.append(1) or {"failures": [], "stopped": "storage_unavailable"}
        ),
    )

    assert tool.main([]) == 1
    assert seen == [1]


# ---- T1: the old uploads folder is not attached --------------------------------


def test_absent_uploads_folder_is_not_reported_as_missing_files(env, tmp_path):
    entry = str(env.base / str(ORG) / "a.pdf")
    item = env.line(entry)
    shutil.rmtree(env.base)

    real = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))
    dry = tool.backfill(env.db(), dry_run=True)

    for summary in (real, dry):
        assert summary["failures"] == [
            {"item_id": str(item), "reason": "uploads_folder_absent"}
        ]
        assert "missing" not in json.dumps(summary)
    assert env.lines[item] == entry


def test_file_gone_from_an_attached_folder_is_still_missing(env, tmp_path):
    entry = str(env.base / str(ORG) / "gone.pdf")
    item = env.line(entry)

    summary = tool.backfill(env.db(), dry_run=False, undo=_undo(tmp_path))

    assert summary["failures"] == [{"item_id": str(item), "reason": "missing"}]


# ---- T2: an unexpected error skips the whole line and rolls back ------------------


def test_unexpected_error_rolls_back_and_skips_the_whole_line(
    env, tmp_path, monkeypatch
):
    good = env.file(ORG, "a.pdf")
    bad = env.file(ORG, "bad.pdf")
    other = env.file(ORG, "c.pdf")
    first = env.line(json.dumps([str(good), str(bad)]))
    second = env.line(str(other))
    original_stage = env._stage

    def stage(db, org_id, *, file_data, content_type, original_filename):
        if original_filename == "bad.pdf":
            raise RuntimeError("secret-link-text")
        return original_stage(
            db,
            org_id,
            file_data=file_data,
            content_type=content_type,
            original_filename=original_filename,
        )

    monkeypatch.setattr(tool, "stage_receipt", stage)
    db = env.db()
    summary = tool.backfill(db, dry_run=False, undo=_undo(tmp_path))

    db.rollback.assert_called()
    assert summary["failures"] == [
        {"item_id": str(first), "reason": "error:RuntimeError"}
    ]
    assert "secret-link-text" not in json.dumps(summary)
    assert json.loads(env.lines[first]) == [str(good), str(bad)]  # untouched
    UUID(env.lines[second])  # the next line converted
    assert summary["backfilled"] == 1


# ---- T3: --undo never prints links ------------------------------------------------


def test_undo_database_error_names_the_line_and_type_only(env, monkeypatch):
    def broken(*args):
        raise RuntimeError("UPDATE ... old=https://cdn.example.com/secret new=abc")

    records = [
        {
            "organization_id": str(ORG),
            "item_id": str(uuid4()),
            "old": "o",
            "new": "n",
        }
    ]
    db = MagicMock()
    monkeypatch.setattr(tool, "_conditional_update", broken)
    result = tool.undo_backfill(db, ORG, records, dry_run=False)

    db.rollback.assert_called()
    assert result["failures"] == [
        {"item_id": records[0]["item_id"], "reason": "error:RuntimeError"}
    ]
    assert "cdn.example.com" not in json.dumps(result)


def _undo_main(monkeypatch, tmp_path, outcome):
    monkeypatch.setattr(tool, "organization_ids", lambda **_: [ORG])

    class _Session:
        def __enter__(self):
            return MagicMock()

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(tool, "session_for_org", lambda org_id: _Session())
    monkeypatch.setattr(tool, "undo_backfill", lambda *a, **k: dict(outcome))
    path = tmp_path / "u.jsonl"
    path.write_text(_record("n") + "\n")
    os.chmod(path, 0o600)
    return tool.main(["--undo", str(path), "--apply"])


@pytest.mark.parametrize("key", ["locked", "drifted", "missing"])
def test_undo_exits_1_when_a_line_was_not_restored(monkeypatch, tmp_path, key):
    outcome = {"restored": 1, "drifted": 0, "missing": 0, "locked": 0, "failures": []}
    outcome[key] = 1
    assert _undo_main(monkeypatch, tmp_path, outcome) == 1


def test_undo_exits_1_on_a_failure_and_0_when_clean(monkeypatch, tmp_path):
    clean = {"restored": 2, "drifted": 0, "missing": 0, "locked": 0, "failures": []}
    assert _undo_main(monkeypatch, tmp_path, clean) == 0
    failed = {**clean, "failures": [{"item_id": "x", "reason": "error:X"}]}
    assert _undo_main(monkeypatch, tmp_path, failed) == 1
