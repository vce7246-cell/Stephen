"""Read only explicitly selected text; file contents never grant execution authority."""

import hashlib
import json
import os
import re
import stat
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from runtime.database.repositories import transaction
from runtime.memory.service import _SENSITIVE
from runtime.scope.project_context import FIELDS, validate_entry
from runtime.scope.responder import project_model_identity

MAX_BYTES = 65536
MAX_LIST = 50
TEXT_SUFFIXES = frozenset(".md .markdown .txt .rst .py .pyi .js .jsx .ts .tsx .json .yaml .yml .toml .sql .html .htm .css .scss .xml .csv .ini .cfg .c .h .cpp .hpp .cs .java .go .rs .rb .php .vue .svelte .sh .ps1 .bat".split())


def _stamp():
    return datetime.now(timezone.utc).isoformat()


def _no_redirect(path):
    # Reject Windows junctions/reparse points as well as ordinary symlinks.
    for part in (path, *path.parents):
        info = part.lstat()
        if getattr(info, "st_file_attributes", 0) & 0x400 or part.is_symlink():
            raise ValueError("path redirect is not permitted")


def _parts(relative, directory=False):
    if not isinstance(relative, str) or not 1 <= len(relative) <= 240:
        raise ValueError("relative file path required")
    if directory and relative == ".":
        return ()
    parts = relative.replace("\\", "/").split("/")
    for part in parts:
        if (part in ("", ".", "..") or part.endswith((".", " "))
                or any(ord(c) < 32 or c in ':*?"<>|' for c in part)
                or part.lower() in {".git", ".hg", ".svn"} or part.lower().startswith(".env")
                or re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", part)
                or re.search(r"(?i)^(credentials|secrets?|id_rsa|id_ed25519)(?:\.|$)", part)):
            raise ValueError("unsafe relative file path")
    if Path(relative).is_absolute():
        raise ValueError("relative file path required")
    return tuple(parts)


class ProjectFileService:
    def __init__(self, store):
        self.store, self.db = store, store.db

    def _root(self, user_ref, project_id):
        self.store._context_project(user_ref, project_id)
        try:
            mapping = json.loads(os.environ.get("STEPHEN_PROJECT_ROOTS", "{}"))
            value = mapping.get(project_id) if isinstance(mapping, dict) else None
            if not isinstance(value, str) or not Path(value).is_absolute():
                raise ValueError("UNKNOWN project root; explicit absolute mapping required")
            root = Path(value)
            _no_redirect(root)
            if not root.is_dir() or root.resolve(strict=True) != root:
                raise ValueError("invalid project root")
            info = root.stat()
            version = hashlib.sha256(f"{root}|{info.st_dev}|{info.st_ino}".encode()).hexdigest()
            return root, version
        except (OSError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("UNKNOWN project root; invalid or unavailable configuration") from exc

    def _path(self, user_ref, project_id, relative, directory=False):
        parts = _parts(relative, directory)
        root, version = self._root(user_ref, project_id)
        path = root.joinpath(*parts)
        try:
            _no_redirect(path)
            resolved = path.resolve(strict=True)
            if resolved != path or not resolved.is_relative_to(root):
                raise ValueError("path redirect or boundary violation")
        except OSError as exc:
            raise ValueError("file unavailable") from exc
        return path, version

    def _text(self, user_ref, project_id, relative):
        path, root_version = self._path(user_ref, project_id, relative)
        if path.suffix.lower() not in TEXT_SUFFIXES and path.name.lower() not in {"readme", "license", "dockerfile", "makefile"}:
            raise ValueError("unsupported file format")
        try:
            before = path.stat()
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > MAX_BYTES:
                raise ValueError("regular text file required; maximum 65536 bytes; hardlinks rejected")
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as stream:
                opened = os.fstat(stream.fileno())
                if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
                    raise ValueError("file changed while opening")
                raw = stream.read(MAX_BYTES + 1)
                after = os.fstat(stream.fileno())
            checked, root_after = self._path(user_ref, project_id, relative)
            final = checked.stat()
            identity = lambda s: (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_nlink)
            if (identity(before) != identity(after) or identity(after) != identity(final)
                    or opened.st_ctime_ns != after.st_ctime_ns or before.st_ctime_ns != final.st_ctime_ns
                    or root_after != root_version):
                raise ValueError("file changed during read")
            if len(raw) > MAX_BYTES or b"\0" in raw:
                raise ValueError("binary or oversized text")
            content = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except (OSError, UnicodeError) as exc:
            raise ValueError("file unavailable or invalid UTF-8") from exc
        return {"relative_path": relative.replace("\\", "/"), "sha256": hashlib.sha256(raw).hexdigest(),
                "mtime_ns": final.st_mtime_ns, "modified_at": datetime.fromtimestamp(final.st_mtime, timezone.utc).isoformat(), "read_at": _stamp(), "root_version": root_version,
                "verification": "unverified", "content": content}

    def listing(self, user_ref, project_id, relative="."):
        path, _ = self._path(user_ref, project_id, relative, directory=True)
        if not path.is_dir():
            raise ValueError("directory required")
        entries, scanned, truncated = [], 0, False
        try:
            with os.scandir(path) as items:
                for item in items:
                    scanned += 1
                    if scanned > 200:
                        truncated = True
                        break
                    name = item.name if relative == "." else relative.rstrip("/\\") + "/" + item.name
                    try:
                        candidate, _ = self._path(user_ref, project_id, name, directory=True)
                        is_dir = candidate.is_dir()
                        if not is_dir and candidate.suffix.lower() not in TEXT_SUFFIXES and candidate.name.lower() not in {"readme", "license", "dockerfile", "makefile"}:
                            continue
                        entries.append({"relative_path": name.replace("\\", "/"), "type": "directory" if is_dir else "file"})
                    except ValueError:
                        continue
                    if len(entries) > MAX_LIST:
                        break
        except OSError as exc:
            raise ValueError("directory unavailable") from exc
        return {"listing": True, "entries": entries[:MAX_LIST], "truncated": truncated or len(entries) > MAX_LIST,
                "note": "仅列直接子项；请选择单个文件，不递归读取。"}

    def read(self, user_ref, project_id, relative):
        path, _ = self._path(user_ref, project_id, relative, directory=True)
        if path.is_dir():
            return self.listing(user_ref, project_id, relative)
        data = self._text(user_ref, project_id, relative)
        data["read_id"] = str(uuid4())
        with transaction(self.db):
            self.db.execute("INSERT INTO project_file_reads "
                "(read_id,project_id,user_ref,relative_path,sha256,mtime_ns,read_at,root_version) VALUES (?,?,?,?,?,?,?,?)",
                (data["read_id"], project_id, user_ref, data["relative_path"], data["sha256"], data["mtime_ns"], data["read_at"], data["root_version"]))
        return {k: v for k, v in data.items() if k != "root_version"}

    def _row(self, user_ref, project_id, read_id):
        self.store._context_project(user_ref, project_id)
        row = self.db.execute("SELECT * FROM project_file_reads WHERE read_id=? AND user_ref=? AND project_id=?",
                              (read_id, user_ref, project_id)).fetchone()
        if row is None:
            raise ValueError("unknown scoped file read")
        return dict(row)

    def source_status(self, user_ref, project_id, read_id):
        row = self._row(user_ref, project_id, read_id)
        try:
            current = self._text(user_ref, project_id, row["relative_path"])
            return "available" if all(current[k] == row[k] for k in ("sha256", "root_version", "mtime_ns")) else "stale"
        except ValueError:
            return "indeterminate"

    def _difference(self, user_ref, project_id, facts):
        profile = self.store.project_profile(user_ref, project_id)
        result = []
        for fact in facts:
            values = {entry["value"] for entry in profile[fact["field"]]["entries"]
                      if entry["validity"] not in {"expired", "stale", "indeterminate"}}
            difference = "existing" if values == {fact["value"]} else "conflict" if values else "new"
            result.append({**fact, "difference": difference})
        return result

    def understand(self, user_ref, project_id, relative, question, model):
        from runtime.cli.state import control_revision
        if model is None or not isinstance(question, str) or not 1 <= len(question.strip()) <= 200 or _SENSITIVE.search(question):
            raise ValueError("authorized project model and bounded question required")
        model_id = project_model_identity(model)
        self.store._context_project(user_ref, project_id)
        if not self.store.model_access_active(user_ref, project_id, model_id):
            raise ValueError("project model access unavailable")
        version = control_revision(self.db, user_ref)
        data = self.read(user_ref, project_id, relative)
        if "listing" in data:
            return data
        if _SENSITIVE.search(data["content"]):
            raise ValueError("sensitive file content cannot be sent to model")
        # Full profile remains local: only this selected file is shared with the model.
        reason = "invalid_output"
        try:
            if (not self.store.model_access_active(user_ref, project_id, model_id)
                    or control_revision(self.db, user_ref) != version):
                reason = "context_changed"
                raise ValueError("project or model authorization changed before model call")
            raw = model.complete_project_file({"question": question.strip(), "file": data,
                                               "allowed_fields": list(FIELDS)})
            result = json.loads(raw)
            if (not isinstance(result, dict) or set(result) != {"response", "source_refs", "facts"}
                    or not isinstance(result["response"], str) or not 1 <= len(result["response"].strip()) <= 2000
                    or _SENSITIVE.search(result["response"]) or result["source_refs"] != [data["read_id"]]
                    or not isinstance(result["facts"], list) or len(result["facts"]) > 10):
                raise ValueError("invalid file model output")
            facts = []
            for fact in result["facts"]:
                if (not isinstance(fact, dict) or set(fact) != {"field", "value", "quote"}
                        or not isinstance(fact["quote"], str) or not 1 <= len(fact["quote"].strip()) <= 1000
                        or fact["quote"] not in data["content"]):
                    raise ValueError("file quotation not supported by selected source")
                entry = validate_entry({"field": fact["field"], "value": fact["value"], "source": "文件提取"})
                clean = {"field": entry["field"], "value": entry["value"], "quote": fact["quote"]}
                if clean not in facts:
                    facts.append(clean)
            if (project_model_identity(model) != model_id or not self.store.model_access_active(user_ref, project_id, model_id)
                    or control_revision(self.db, user_ref) != version
                    or self.source_status(user_ref, project_id, data["read_id"]) != "available"):
                reason = "context_changed"
                raise ValueError("project, file or model authorization changed; reread required")
            draft = {k: v for k, v in data.items() if k != "content"}
            draft.update(response=result["response"].strip(), facts=self._difference(user_ref, project_id, facts), source_refs=result["source_refs"])
            with transaction(self.db):
                self.db.execute("UPDATE project_file_reads SET state_version=?,draft_json=? WHERE read_id=?",
                                (version, json.dumps(draft, ensure_ascii=False), data["read_id"]))
            reason = None
            return draft
        finally:
            # Reuse the existing model route audit, without inventing usage or cost.
            self.db.execute("INSERT INTO project_model_routes "
                "(route_id,user_ref,project_id,provider_id,model_id,status,reason_code,at_utc,purpose) VALUES (?,?,?,?,?,?,?,?,?)",
                (uuid4().hex, user_ref, project_id, getattr(model, "provider_id", "未标明"), model.model_id,
                 "completed" if reason is None else "failed", reason, _stamp(), "answer"))

    def _import(self, user_ref, project_id, read_id):
        from runtime.cli.state import control_revision
        row = self._row(user_ref, project_id, read_id)
        if not row["draft_json"] or row["imported_at"]:
            raise ValueError("unused extraction preview required")
        if (row["state_version"] != control_revision(self.db, user_ref)
                or self.source_status(user_ref, project_id, read_id) != "available"):
            raise ValueError("file or project changed; reread and preview required")
        return json.loads(row["draft_json"])

    def import_impact(self, user_ref, project_id, read_id):
        draft = self._import(user_ref, project_id, read_id)
        return (f"项目 {project_id}｜文件 {draft['relative_path']}｜SHA-256 {draft['sha256']}｜"
                + json.dumps(draft["facts"], ensure_ascii=False)
                + "；仅追加资料，existing 跳过；conflict 保留双方，不覆盖；确认导入不等于事实核验；不修改 Goal/Task 或授权。")

    def apply_import(self, user_ref, project_id, read_id):
        # Called only behind the shared entry's state/session-bound confirmation.
        with transaction(self.db):
            draft = self._import(user_ref, project_id, read_id)
            for fact in draft["facts"]:
                if fact["difference"] == "existing":
                    continue
                ref = self.store.save_context(user_ref, project_id, {"field": fact["field"], "value": fact["value"],
                            "source": "文件提取 " + draft["relative_path"]})
                self.db.execute("INSERT INTO project_file_context_refs VALUES (?,?,?)", (ref, read_id, fact["quote"]))
            self.db.execute("UPDATE project_file_reads SET imported_at=? WHERE read_id=?", (_stamp(), read_id))
        return read_id
