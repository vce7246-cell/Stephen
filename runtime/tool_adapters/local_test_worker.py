"""Restricted stdlib unittest child. Audit guards are not an OS sandbox."""
import json
import os
import pathlib
import re
import sys
import unittest

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")
root = pathlib.Path(sys.argv[1]).resolve(strict=True)
selectors = json.loads(sys.argv[2])
stdlib = pathlib.Path(os.__file__).resolve().parent
base = pathlib.Path(sys.base_prefix).resolve()
sys.dont_write_bytecode = True
sys.path[:] = [str(root)] + [p for p in sys.path if p and pathlib.Path(p).resolve().is_relative_to(base)]


def denied(message):
    raise PermissionError("local test denied: " + message)


def guard(event, args):
    if (event.startswith(("socket.", "ctypes.", "winreg.")) or event in
            {"subprocess.Popen", "os.system", "os.startfile", "os.exec", "os.posix_spawn", "os.spawn", "os.fork", "os.kill"}):
        denied(event)
    if event == "import" and len(args) > 1 and isinstance(args[1], str):
        imported = pathlib.Path(args[1]).resolve()
        if imported.is_relative_to(root) and imported.suffix.lower() in {".pyd", ".dll", ".exe", ".so", ".dylib"}:
            denied("project native code")
    if event == "import" and args[0].split(".")[0] in {"ctypes", "_ctypes", "winreg", "_winapi"}:
        denied(event)
    if event in {"os.chdir", "os.remove", "os.rmdir", "os.mkdir", "os.rename", "os.link", "os.symlink", "os.chmod", "os.truncate"}:
        denied("test filesystem mutation")
    if event == "open" and isinstance(args[0], (str, bytes, os.PathLike)):
        path = pathlib.Path(os.fsdecode(args[0])).resolve()
        flags = args[2]
        if isinstance(flags, int) and flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND):
            denied("test filesystem writes")
        if not path.is_relative_to(root) and not path.is_relative_to(stdlib) and not path.is_relative_to(base / "DLLs"):
            denied("read outside project or stdlib")
        if path.is_relative_to(root):
            if path.suffix.lower() in {".pyd", ".dll", ".exe", ".so", ".dylib"}:
                denied("project native code")
            parts = path.relative_to(root).parts
            if any(p.lower() in {".git", ".release"} or p.lower().startswith(".env") or
                   re.match(r"(?i)^(credentials|secrets?|id_rsa|id_ed25519)(?:\.|$)", p) for p in parts):
                denied("sensitive file")
            if path.suffix.lower() in {".sqlite", ".sqlite3", ".db", ".dpapi", ".pem", ".p12"}:
                denied("database or credential file")


sys.addaudithook(guard)
suite = unittest.defaultTestLoader.loadTestsFromNames(selectors)
result = unittest.TextTestRunner(verbosity=2).run(suite)
print("STEPHEN_TEST_RESULT=" + json.dumps({"executed": result.testsRun, "fail": len(result.failures),
    "error": len(result.errors), "skip": len(result.skipped)}), flush=True)
sys.exit(0 if result.wasSuccessful() else 1)
