"""Explicitly enroll a client credential for the 8317 shared proxy route, offline."""

import argparse
from contextlib import closing
from datetime import datetime
import getpass
import json
from pathlib import Path
import sqlite3
import sys
from uuid import uuid4
import warnings

from runtime.cli.__main__ import binding, windows_sid
from runtime.core.clock import utc_now
from runtime.credentials.contracts import CredentialMetadataV1
from runtime.credentials.local_proxy import PROXY_ENDPOINT
from runtime.credentials.local_secret_store import WindowsDPAPISecretStore
from runtime.credentials.repository import CredentialMetadataRepository
from runtime.database.connection import require_schema
from runtime.database.repositories import transaction


_ROUTE = dict(endpoint=PROXY_ENDPOINT, model='gpt-6-luna', provider='local-proxy',
              account_ref='cliproxyapi-8317-shared-pool', client_binding_ref='stephen-cli-8317-shared',
              provider_binding_ref='openai-chat-completions/v1', binding_revision=1,
              required_scopes=('model.complete',))


class _EnrollmentDenied(ValueError):
    pass


def _read_secret(prompt='8317 local proxy client credential (hidden): '):
    if sys.stdin is not sys.__stdin__ or sys.stdin is None or not sys.stdin.isatty():
        raise _EnrollmentDenied('interactive Windows console required')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _connect_existing(path):
    db = sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=rw', uri=True,
                         isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def _require_unenrolled(db, user, route):
    if db.execute('SELECT 1 FROM credential_metadata WHERE local_user_ref=? AND provider=? AND account_ref=?',
                  (user, route['provider'], route['account_ref'])).fetchone():
        raise _EnrollmentDenied('route already enrolled for this user')


def _enroll(args, route, *, ref_prefix, secret_directory, read_secret):
    user = binding(args.binding, windows_sid())
    expires = datetime.fromisoformat(args.expires_at)
    if expires.utcoffset() is None or expires <= utc_now():
        raise _EnrollmentDenied('a future expiry with a UTC offset is required')
    with closing(_connect_existing(args.db)) as db:
        require_schema(db)
        _require_unenrolled(db, user, route)
        secret = read_secret()
        if not secret or any(not 33 <= ord(char) <= 126 for char in secret):
            raise _EnrollmentDenied('invalid client credential format')
        now = utc_now()
        if expires <= now:
            raise _EnrollmentDenied('enrollment window expired')
        ref = ref_prefix + uuid4().hex
        revision = route['binding_revision']
        repo = CredentialMetadataRepository(db)
        stored = False
        try:
            with transaction(db):
                _require_unenrolled(db, user, route)
                repo.create(CredentialMetadataV1(
                    credential_ref=ref, provider=route['provider'], local_user_ref=user,
                    account_ref=route['account_ref'], client_binding_ref=route['client_binding_ref'],
                    provider_binding_ref=route['provider_binding_ref'], granted_scopes=route['required_scopes'],
                    status='active', access_expires_at=expires, refresh_expires_at=None,
                    binding_revision=revision, created_at=now, updated_at=now))
                store = WindowsDPAPISecretStore(secret_directory)
                store.put(ref, revision, secret, None)
                stored = True
        except BaseException:
            # Never remove a credential that SQLite may already reference.
            if stored and repo.read(ref) is None:
                store.remove(ref)
            raise
    return dict(route, credential_ref=ref, expires_at=expires.isoformat())


def _enrollment_parser(description):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument('--db', type=Path, required=True, help='existing migrated SQLite copy')
    parser.add_argument('--binding', type=Path, required=True, help='Stephen CLI Windows identity binding')
    parser.add_argument('--expires-at', required=True, help='approved local expiry, ISO 8601 with a UTC offset')
    return parser


def _run_enrollment(enroll):
    try:
        result = enroll()
    except _EnrollmentDenied as exc:
        print(f'Local enrollment refused: {exc}', file=sys.stderr)
    except (Exception, KeyboardInterrupt) as exc:
        print(f'Local enrollment failed: {type(exc).__name__}', file=sys.stderr)
    else:
        print(json.dumps(result, separators=(',', ':')))
        return 0
    return 1


def main(argv=None):
    parser = _enrollment_parser('Enroll the 8317 shared proxy client credential locally')
    parser.add_argument('--proxy-secret-store', type=Path, required=True, help='dedicated DPAPI directory')
    args = parser.parse_args(argv)
    return _run_enrollment(lambda: dict(
        _enroll(args, _ROUTE, ref_prefix='cli-proxy-', secret_directory=args.proxy_secret_store,
                read_secret=_read_secret), proxy_acceptance_verified=False))


if __name__ == '__main__':
    raise SystemExit(main())
