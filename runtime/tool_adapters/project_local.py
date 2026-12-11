"""Small local file/test adapter behind the existing tool contract and GrantChecker."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from runtime.core.contracts_v1 import ToolResultV1, VERSION
from runtime.scope.files import ProjectFileService, _parts, _no_redirect, MAX_BYTES, TEXT_SUFFIXES
from runtime.tool_adapters.base import AdapterDescriptor, ProviderRequest, ProviderResponse


WRITE = AdapterDescriptor("project.file.write", "project-file-write", ("1.0",), "project-file-v1", "1.0", ("read-local", "write-local"), False)
TEST = AdapterDescriptor("project.test", "project-local-test", ("1.0",), "project-test-v1", "1.0", ("read-local", "execute-local"), False)
WORKER = Path(__file__).with_name("local_test_worker.py")


def test_command(data):
    if not isinstance(data, dict) or set(data) != {"argv", "timeout_seconds"}:
        raise ValueError("explicit unittest argv and timeout_seconds required")
    argv, seconds = data["argv"], data["timeout_seconds"]
    if (not isinstance(argv, list) or not 4 <= len(argv) <= 12 or argv[:3] != ["python", "-m", "unittest"]
            or any(not isinstance(s, str) or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", s, re.ASCII) for s in argv[3:])
            or type(seconds) is not int or not 1 <= seconds <= 30):
        raise ValueError("only explicit python -m unittest selectors; timeout 1..30 seconds")
    return dict(argv=argv, timeout_seconds=seconds)


def target(store, user, project, relative):
    parts = _parts(relative)
    files = ProjectFileService(store)
    root, version = files._root(user, project)
    path = root.joinpath(*parts)
    if path.suffix.lower() not in TEXT_SUFFIXES or path.suffix.lower() in {".sh", ".ps1", ".bat"}:
        raise ValueError("supported text/source target required; no shell scripts")
    try:
        _no_redirect(path.parent)
        if not path.parent.is_dir() or path.parent.resolve(strict=True) != path.parent:
            raise ValueError("existing unredirected parent required")
        if path.exists() or path.is_symlink():
            _no_redirect(path)
            data = files._text(user, project, relative)
            return path, version, {k: data[k] for k in ("sha256", "mtime_ns")}
    except OSError as exc:
        raise ValueError("file target unavailable") from exc
    return path, version, {"sha256": None, "mtime_ns": None}


class ProjectLocalAdapter:
    def __init__(self, store, user, project, check):
        self.store, self.user, self.project, self.check = store, user, project, check

    def prepare(self, call, authorization, binding, idempotency_key):
        return ProviderRequest(binding.binding_id, call.call_id, idempotency_key,
                               tuple(call.scope["resources"]), call.arguments, authorization.credential_ref)

    def normalize(self, call, response):
        return ToolResultV1(VERSION, call.call_id, call.tool_id, response.status, response.payload,
                           list(response.observed_effects), list(response.changed_resources), list(response.provenance),
                           {"provider": "project-local"}, {"code": response.error_code} if response.error_code else None)

    def execute(self, request):
        self.check()
        args = request.arguments
        if request.binding_id == WRITE.binding_id:
            path, version, before = target(self.store, self.user, self.project, args["path"])
            if before != args["before"] or version != args["root_version"]:
                raise ValueError("file changed since confirmed preview")
            flags = os.O_WRONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            flags |= (os.O_CREAT | os.O_EXCL) if before["sha256"] is None else 0
            fd = os.open(path, flags, 0o600)
            with os.fdopen(fd, "wb") as stream:
                current = os.fstat(stream.fileno())
                if current.st_nlink != 1 or current.st_size > MAX_BYTES:
                    raise ValueError("redirected or oversized target")
                if before["sha256"] is not None and (current.st_ino, current.st_dev, current.st_mtime_ns) != (path.stat().st_ino, path.stat().st_dev, before["mtime_ns"]):
                    raise ValueError("file changed while opening")
                stream.truncate(0)
                stream.write(args["content"].encode("utf-8")); stream.flush(); os.fsync(stream.fileno())
            _, _, after = target(self.store, self.user, self.project, args["path"])
            if after["sha256"] != hashlib.sha256(args["content"].encode("utf-8")).hexdigest():
                raise ValueError("written content could not be verified")
            payload = {"path": args["path"], "before": before, "after": after}
            return ProviderResponse("success", payload, WRITE.effects, (args["path"],), (), "observed")
        if request.binding_id != TEST.binding_id:
            raise ValueError("unsupported local tool")
        command = test_command(args["command"])
        root, version = ProjectFileService(self.store)._root(self.user, self.project)
        if version != args["root_version"]:
            raise ValueError("project root changed")
        # Project imports run in a fresh stdlib-only child, with no shell or inherited credentials.
        env = {key: os.environ[key] for key in ("SystemRoot", "WINDIR") if key in os.environ}
        start = time.monotonic()
        stopped = None
        with tempfile.TemporaryFile() as log:
            proc = subprocess.Popen([sys.executable, "-I", "-S", "-B", str(WORKER), str(root), json.dumps(command["argv"][3:])],
                cwd=root, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                while proc.poll() is None:
                    self.check()
                    if time.monotonic() - start >= command["timeout_seconds"]:
                        stopped = "timeout"; break
                    if os.fstat(log.fileno()).st_size > MAX_BYTES:
                        stopped = "output_limit"; break
                    time.sleep(0.02)
            except Exception:
                stopped = "authorization_or_state_changed"
            finally:
                if proc.poll() is None:
                    proc.kill()
                proc.wait()
            try:
                self.check()
            except Exception:
                stopped = stopped or "authorization_or_state_changed"
            log.seek(0); raw = log.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            stopped = stopped or "output_limit"
        output = raw[:MAX_BYTES].decode("utf-8", errors="replace")
        # Exit zero alone is not proof that the unittest runner reached a valid conclusion.
        stats = None
        for line in output.splitlines():
            if line.startswith("STEPHEN_TEST_RESULT="):
                try: stats = json.loads(line.split("=", 1)[1])
                except ValueError: pass
        ok = proc.returncode == 0 and not stopped and isinstance(stats, dict) and stats.get("executed", 0) > 0 and not stats.get("skip")
        payload = {"argv": command["argv"], "exit_code": proc.returncode, "output": output,
                   "elapsed_seconds": round(time.monotonic()-start, 3), "reason": stopped, "counts": stats}
        return ProviderResponse("success" if ok else "error", payload, TEST.effects, (), (), "observed", error_code=None if ok else stopped or "test_failed_or_unverified")
