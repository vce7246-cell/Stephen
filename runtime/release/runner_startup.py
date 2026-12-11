"""User-bound DPAPI startup configuration for the briefing runner."""

import argparse
import getpass
import json
import os
import tempfile
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from runtime.conversation.wecom import WeComConfig
from runtime.conversation.wecom_api import WeComAPI, WeComDeliveryError, _NoRedirect
from runtime.credentials.local_secret_store import _protect


FIELDS = (
    "WECOM_CORP_ID", "WECOM_AGENT_ID", "WECOM_CORP_SECRET",
    "WECOM_CALLBACK_TOKEN", "WECOM_ENCODING_AES_KEY", "WECOM_SENDER_USERS_JSON",
    "GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET",
    "PLANNER_MODEL", "RESPONSE_MODEL",
)


class StartupConfigError(ValueError):
    pass


def config_path() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    if not base:
        raise StartupConfigError("local_profile_unavailable")
    return Path(base) / "PersonalAssistant" / "runner-startup.dpapi"


def _validate(values: dict) -> dict[str, str]:
    if (not isinstance(values, dict) or set(values) != set(FIELDS)
            or any(not isinstance(values[name], str) or not values[name].strip()
                   for name in FIELDS)):
        raise StartupConfigError("startup_config_incomplete")
    try:
        WeComConfig(values["WECOM_CORP_ID"], int(values["WECOM_AGENT_ID"]),
                    values["WECOM_CALLBACK_TOKEN"], values["WECOM_ENCODING_AES_KEY"],
                    values["WECOM_CORP_SECRET"], json.loads(values["WECOM_SENDER_USERS_JSON"]))
    except (ValueError, TypeError, KeyError):
        raise StartupConfigError("startup_config_invalid") from None
    return values


def load(path: Path | None = None) -> dict[str, str]:
    target = path if path is not None else config_path()
    try:
        return _validate(json.loads(_protect(target.read_bytes(), True)))
    except FileNotFoundError:
        raise StartupConfigError("startup_config_missing") from None
    except StartupConfigError:
        raise
    except (OSError, ValueError, TypeError, UnicodeDecodeError):
        raise StartupConfigError("startup_config_decryption_failed") from None


def save(values: dict, path: Path | None = None, *, replace: bool = False) -> None:
    target = path if path is not None else config_path()
    _validate(values)
    if target.exists() and not replace:
        raise StartupConfigError("startup_config_exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    encrypted = _protect(json.dumps(values).encode("utf-8"))
    descriptor, temporary = tempfile.mkstemp(prefix=".runner-startup-", dir=target.parent)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(encrypted)
            handle.flush()
            os.fsync(handle.fileno())
        if replace:
            os.replace(temporary, target)
        else:
            os.rename(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def load_environment(path: Path | None = None) -> None:
    os.environ.update(load(path))


def check(database: Path, path: Path | None = None) -> dict:
    try:
        load_environment(path)
    except StartupConfigError as exc:
        return {"ready": False, "errors": [str(exc)], "warnings": []}
    from runtime.release.preflight import inspect
    return inspect(database, runner=True)


def _configure(client_file: Path, *, replace: bool) -> None:
    try:
        client = json.loads(client_file.read_text(encoding="utf-8"))["installed"]
        client_id, client_secret = client["client_id"], client["client_secret"]
    except (OSError, ValueError, KeyError, TypeError):
        raise StartupConfigError("google_client_config_unavailable") from None
    sender = getpass.getpass("WeCom sender UserID (hidden): ")
    values = {
        "WECOM_CORP_ID": input("WeCom Corp ID: ").strip(),
        "WECOM_AGENT_ID": input("WeCom Agent ID: ").strip(),
        "WECOM_CORP_SECRET": getpass.getpass("WeCom Corp Secret: "),
        "WECOM_CALLBACK_TOKEN": getpass.getpass("WeCom Callback Token: "),
        "WECOM_ENCODING_AES_KEY": getpass.getpass("WeCom Encoding AES Key: "),
        "WECOM_SENDER_USERS_JSON": json.dumps({sender: "user"}),
        "GOOGLE_OAUTH_CLIENT_ID": client_id,
        "GOOGLE_OAUTH_CLIENT_SECRET": client_secret,
        "PLANNER_MODEL": "gpt-6-luna",
        "RESPONSE_MODEL": "gpt-6-sol",
    }
    save(values, replace=replace)


def _update_wecom_outbound(path: Path | None = None) -> None:
    values = load(path)
    corp_id = input("WeCom Corp ID (Enter to keep existing): ").strip()
    secret = getpass.getpass("Current WeCom application Secret (hidden): ")
    if not secret.strip():
        raise StartupConfigError("wecom_secret_missing")
    updated = {**values, "WECOM_CORP_ID": corp_id or values["WECOM_CORP_ID"],
               "WECOM_CORP_SECRET": secret}
    _validate(updated)
    try:
        wecom_config = WeComConfig(
            updated["WECOM_CORP_ID"], int(updated["WECOM_AGENT_ID"]),
            updated["WECOM_CALLBACK_TOKEN"], updated["WECOM_ENCODING_AES_KEY"],
            updated["WECOM_CORP_SECRET"], json.loads(updated["WECOM_SENDER_USERS_JSON"]))
        outbound_open = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()).open
        WeComAPI(wecom_config, open_request=outbound_open)._access_token()
    except WeComDeliveryError as exc:
        category = exc.category if exc.category in {"rejected", "transport", "invalid_response"} else "other"
        code = exc.code if type(exc.code) is int and 0 <= exc.code <= 999999 else "unavailable"
        raise StartupConfigError(f"wecom_gettoken_{category}_{code}") from None
    except Exception:
        raise StartupConfigError("wecom_gettoken_unavailable") from None
    if input("Type UPDATE WECOM to save validated credentials: ").strip() != "UPDATE WECOM":
        raise StartupConfigError("wecom_update_not_confirmed")
    save(updated, path, replace=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Runner startup configuration; no scheduling")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--configure", action="store_true")
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--update-wecom-outbound", action="store_true")
    parser.add_argument("--client-file", type=Path)
    parser.add_argument("--replace", action="store_true")
    parser.add_argument("--db", type=Path)
    args = parser.parse_args()
    if args.configure and not args.client_file or args.check and not args.db:
        parser.error("--configure requires --client-file; --check requires --db")
    if args.check:
        result = check(args.db)
        diagnostic = {"checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                      **result}
        print(json.dumps(diagnostic, ensure_ascii=False), flush=True)
        record = args.db.parent / ".release" / "runner-startup-diagnostic.json"
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text(json.dumps(diagnostic, ensure_ascii=False), encoding="utf-8")
        if not result["ready"]:
            raise SystemExit(1)
    else:
        try:
            if args.update_wecom_outbound:
                _update_wecom_outbound()
            else:
                _configure(args.client_file, replace=args.replace)
        except StartupConfigError as exc:
            print(json.dumps({"ready": False, "errors": [str(exc)]}), flush=True)
            raise SystemExit(1) from None
        print('{"ready": true, "startup_config": "wecom_outbound_validated_and_saved"}'
              if args.update_wecom_outbound else
              '{"ready": true, "startup_config": "saved"}', flush=True)


if __name__ == "__main__":
    main()
