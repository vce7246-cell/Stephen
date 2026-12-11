"""Enroll a DeepSeek credential locally without contacting the provider."""
from pathlib import Path
import re

from runtime.credentials.deepseek import CLIENT_BINDING, ENDPOINT, MODEL, MODEL_GRANT
from runtime.credentials.import_local_proxy import (
    _enroll, _enrollment_parser, _read_secret, _run_enrollment,
)
from runtime.credentials.model_transport import model_resource


def main(argv=None):
    parser = _enrollment_parser('Enroll the DeepSeek CLI credential locally')
    parser.add_argument('--deepseek-secret-store', type=Path, required=True, help='dedicated DPAPI directory')
    parser.add_argument('--account-ref', required=True, help='nonsecret local account alias')
    args = parser.parse_args(argv)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,63}', args.account_ref):
        parser.error('--account-ref must be a nonsecret local account alias')
    route = dict(endpoint=ENDPOINT, model=MODEL, provider='deepseek', account_ref=args.account_ref,
                 client_binding_ref=CLIENT_BINDING, provider_binding_ref='openai-chat-completions/v1',
                 binding_revision=1, required_scopes=('model.complete',))
    return _run_enrollment(lambda: dict(
        _enroll(args, route, ref_prefix='cli-deepseek-', secret_directory=args.deepseek_secret_store,
                read_secret=lambda: _read_secret('DeepSeek API credential (hidden): ')),
        grant_workflow=MODEL_GRANT, resource_ref=model_resource(ENDPOINT, MODEL),
        provider_acceptance_verified=False))


if __name__ == '__main__':
    raise SystemExit(main())
