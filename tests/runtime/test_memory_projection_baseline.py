"""Byte baselines for CLI memory previews and approval revisions."""

from contextlib import closing
from shutil import copyfile
from uuid import UUID

import pytest

from runtime.cli.__main__ import preview_control
from runtime.cli.state import control_revision
from runtime.conversation.control_approval import ControlApproval
from runtime.database.connection import connect, init_db
from runtime.database.repositories import transaction
from runtime.memory.store import MemoryStore
from runtime.scope.store import ScopeStore
from tests.runtime.baseline_support import FrozenDateTime, fixed_uuids
from tests.runtime.historical_schema import migrations_through


USER = "alice"
PROJECT = "catalog-a"
STAMP = "2026-09-24T04:00:00+00:00"
ACTIVE_ID = str(UUID(int=106))
WITHDRAWN_ID = str(UUID(int=107))
FOREIGN_ID = str(UUID(int=108))
OTHER_PROJECT_ID = str(UUID(int=109))

# SHA-256 over the original control_revision serialization, before and after
# deleting only the last (already withdrawn) row in the active scope.
REVISIONS = {
    None: ("2458d05b902308cfe3679673aed94ed05bf5e791562c53f6568404e68fc29353", "b4a2ce38a09ec32c58ac6e9fce3fa20f2c64c3b0e0f4e01ce2353b112246ccfb"),
    PROJECT: ("41636066caf95597170c519bbd44467027ac00dac4ad43c9fd1ee79bd846354c", "41959b68676bd63aa36a61ef801f50dff69d30954f128c4cdcb249f8316a9000"),
}


@pytest.fixture(scope="module")
def legacy_file(tmp_path_factory):
    path = tmp_path_factory.mktemp("memory-v0031") / "legacy.sqlite3"
    with closing(connect(path)) as db, migrations_through("0031"):
        init_db(db)
        db.executemany("INSERT INTO projects VALUES (?,?,?,'active',?,?)", [
            (PROJECT, USER, "同名项目", STAMP, STAMP), ("catalog-b", USER, "另一项目", STAMP, STAMP)])
        db.execute("INSERT INTO harness_sessions VALUES ('session',?,?)", (USER, STAMP))
        # Reverse insertion order; identical IDs and keys across both tables,
        # different values. The highest ID is disabled in both scopes.
        for n in range(107, 0, -1):
            memory_id, key = str(UUID(int=n)), f"同名-{n}"
            status = "disabled" if memory_id == WITHDRAWN_ID else "active"
            db.execute("INSERT INTO memories VALUES (?,?, 'Decision',?,?,'user_explicit',?,?,?)",
                       (memory_id, USER, key, f"个人·{n}", STAMP, STAMP, status))
            db.execute("INSERT INTO project_memories VALUES (?,?,?,'Decision',?,?,'user_explicit',?,?,?)",
                       (memory_id, PROJECT, USER, key, f"项目·{n}", STAMP, STAMP, status))
        db.execute("INSERT INTO memories VALUES (?, 'bob','Decision','同名-106','其他人','user_explicit',?,?,'active')",
                   (FOREIGN_ID, STAMP, STAMP))
        db.execute("INSERT INTO project_memories VALUES (?, 'catalog-b',?,'Decision','同名-106','另一个项目',"
                   "'user_explicit',?,?,'active')", (OTHER_PROJECT_ID, USER, STAMP, STAMP))
        db.executemany("INSERT INTO project_memory_revisions VALUES (?,?,?,'user_explicit',?,?)",
                       [(ACTIVE_ID, n, f"旧结论·{n}", STAMP, STAMP) for n in (1, 2)])
    return path


@pytest.fixture
def db(legacy_file, tmp_path, monkeypatch):
    monkeypatch.setattr("runtime.scope.store.datetime", FrozenDateTime)
    monkeypatch.setattr("runtime.conversation.control_approval.datetime", FrozenDateTime)
    monkeypatch.setattr("runtime.conversation.control_approval.uuid4", fixed_uuids())
    path = tmp_path / "upgraded.sqlite3"
    copyfile(legacy_file, path)
    with closing(connect(path)) as conn:
        init_db(conn)
        yield conn


@pytest.mark.parametrize("project", [None, PROJECT], ids=["personal", "project"])
def test_preview_bytes_on_upgraded_copy(db, project):
    ScopeStore(db).select(USER, project)
    if project:
        command = f"撤回项目记忆 {ACTIVE_ID.upper()}"
        expected = ("项目｜同名项目（catalog-a）", PROJECT, REVISIONS[project][0],
                    f"项目记忆：Decision｜同名-106（{ACTIVE_ID}）")
        assert preview_control(db, USER, f"删除项目记忆 {WITHDRAWN_ID}")[-1].encode() == (
            f"项目记忆：Decision｜同名-107（{WITHDRAWN_ID}）".encode())
        for memory_id in (WITHDRAWN_ID, OTHER_PROJECT_ID):
            with pytest.raises(ValueError, match="^project memory unavailable in current project$"):
                preview_control(db, USER, f"撤回项目记忆 {memory_id}")
    else:
        command = f"停用记忆 {ACTIVE_ID.upper()}"
        expected = ("个人", "personal", REVISIONS[project][0], "个人记忆：Decision｜同名-106：个人·106")
        for memory_id in (WITHDRAWN_ID, FOREIGN_ID):
            with pytest.raises(ValueError, match="^personal memory unavailable$"):
                preview_control(db, USER, f"删除记忆 {memory_id}")
    assert tuple(field.encode() for field in preview_control(db, USER, command)) == tuple(
        field.encode() for field in expected)


@pytest.mark.parametrize("project", [None, PROJECT], ids=["personal", "project"])
def test_withdrawn_row_after_first_hundred_invalidates_approval(db, project):
    scope = ScopeStore(db)
    scope.select(USER, project)
    command = ("撤回项目记忆 " if project else "停用记忆 ") + ACTIVE_ID
    approval = ControlApproval(db)
    code, _ = approval.preview("session", USER, command, project, canonical=True)
    before, after = REVISIONS[project]
    assert approval.pending("session", USER, command, project)["state_revision"] == before
    path = db.execute("PRAGMA database_list").fetchone()["file"]
    with closing(connect(path)) as reader, transaction(db):
        if project:
            assert scope.delete_memory(USER, project, WITHDRAWN_ID)
        else:
            assert MemoryStore(db).delete(USER, WITHDRAWN_ID)
        assert control_revision(reader, USER).encode() == before.encode()
        assert preview_control(db, USER, command)[2].encode() == after.encode()
        assert approval.claim("session", USER, code) == (
            None, "模式、对象、授权或状态已变化，或确认已过期；请重新提出操作。")
    assert db.execute("SELECT status FROM natural_control_approvals WHERE session_id='session'").fetchone()[0] == "expired"


def test_historical_versions_are_preserved_but_not_hashed(db):
    scope = ScopeStore(db)
    scope.select(USER, PROJECT)
    _, history = scope.memory_versions(USER, PROJECT, ACTIVE_ID)
    assert [(row["revision"], row["value"]) for row in history] == [(2, "旧结论·2"), (1, "旧结论·1")]
    assert control_revision(db, USER).encode() == REVISIONS[PROJECT][0].encode()
    db.execute("UPDATE project_memory_revisions SET value='历史修订' WHERE memory_id=? AND revision=2", (ACTIVE_ID,))
    assert control_revision(db, USER).encode() == REVISIONS[PROJECT][0].encode()
