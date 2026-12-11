"""Windows-only DPAPI-backed local OAuth secret store; never writes token.json."""

import ctypes
import json
import os
import time
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _protect(data: bytes, unprotect: bool = False) -> bytes:
    if os.name != "nt":
        raise OSError("Windows DPAPI is required")
    source = ctypes.create_string_buffer(data)
    input_blob = _Blob(len(data), ctypes.cast(source, ctypes.POINTER(ctypes.c_byte)))
    output_blob = _Blob()
    crypt = ctypes.windll.crypt32.CryptUnprotectData if unprotect else ctypes.windll.crypt32.CryptProtectData
    crypt.argtypes = ([ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
                      if unprotect else
                      [ctypes.POINTER(_Blob), wintypes.LPCWSTR, ctypes.POINTER(_Blob),
                       ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)])
    crypt.restype = wintypes.BOOL
    # CRYPTPROTECT_UI_FORBIDDEN; binds ciphertext to the current Windows user.
    if not crypt(ctypes.byref(input_blob), None, None, None, None, 1,
                 ctypes.byref(output_blob)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [ctypes.c_void_p]
        free.restype = ctypes.c_void_p
        free(output_blob.pbData)


class WindowsDPAPISecretStore:
    """Broker-owned opaque files encrypted for the current Windows account."""

    def __init__(self, directory: Path | None = None):
        if os.name != "nt":
            raise OSError("Windows DPAPI is required")
        base = os.environ.get("LOCALAPPDATA")
        if directory is None and not base:
            raise OSError("LOCALAPPDATA unavailable")
        self.__directory = Path(directory) if directory is not None else Path(base) / "PersonalAssistant" / "oauth-secrets"
        self.__directory.mkdir(parents=True, exist_ok=True)

    def _path(self, credential_ref: str, revision: int) -> Path:
        if not isinstance(credential_ref, str) or not credential_ref or not credential_ref.isascii() or not credential_ref.replace("-", "").replace("_", "").isalnum() or type(revision) is not int or revision < 1:
            raise ValueError("invalid secret reference")
        return self.__directory / f"{credential_ref}.{revision}.dpapi"

    def put(self, credential_ref: str, revision: int, access_token: str,
            refresh_token: str | None):
        if not access_token or refresh_token is not None and not refresh_token:
            raise ValueError("invalid token material")
        target = self._path(credential_ref, revision)
        raw = json.dumps({"access": access_token, "refresh": refresh_token}).encode("utf-8")
        encrypted = _protect(raw)
        created = False
        try:
            with target.open("xb") as handle:
                created = True
                handle.write(encrypted)
                handle.flush()
                os.fsync(handle.fileno())
        except Exception:
            if created:
                target.unlink(missing_ok=True)
            raise

    def has(self, credential_ref: str, revision: int) -> bool:
        try:
            self._path(credential_ref, revision).stat()
        except FileNotFoundError:
            return False
        return bool(self.access_token(credential_ref, revision))

    def access_token(self, credential_ref: str, revision: int) -> str:
        """Broker-only credential use; never return this value to a provider."""
        payload = self._read(credential_ref, revision)
        access = payload.get("access")
        if not isinstance(access, str) or not access:
            raise ValueError("invalid protected credential")
        return access

    def refresh_token(self, credential_ref: str, revision: int) -> str:
        refresh = self._read(credential_ref, revision).get("refresh")
        if not isinstance(refresh, str) or not refresh:
            raise ValueError("refresh_token_unavailable")
        return refresh

    def _read(self, credential_ref: str, revision: int) -> dict:
        payload = json.loads(_protect(self._path(credential_ref, revision).read_bytes(), True))
        if not isinstance(payload, dict):
            raise ValueError("invalid protected credential")
        return payload

    @contextmanager
    def refresh_lock(self, credential_ref: str):
        import msvcrt

        self._path(credential_ref, 1)
        lock_path = self.__directory / f"{credential_ref}.refresh.lock"
        with lock_path.open("a+b") as handle:
            for attempt in range(300):
                try:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if attempt == 299:
                        raise TimeoutError("refresh lock unavailable") from None
                    time.sleep(0.1)
            try:
                yield
            finally:
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

    def remove(self, credential_ref: str):
        self._path(credential_ref, 1)
        for path in self.__directory.glob(f"{credential_ref}.*.dpapi"):
            if path.stem.rpartition(".")[2].isdigit():
                path.unlink(missing_ok=True)

    def contains(self, credential_ref: str) -> bool:
        return self.has(credential_ref, 2)

    def add(self, credential_ref: str):
        raise TypeError("mock binding cannot write real secrets")
