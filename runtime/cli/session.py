"""Foreground CLI lifetime over the shared conversation gateways."""
from contextlib import ExitStack
from datetime import datetime, timezone
from uuid import uuid4

from runtime.cli.model_switch import requested_model, turn_usage
from runtime.conversation.adapter import LocalMockAdapter


def run_session(runtime, db, user_ref, sender_ref, *, read_line=None, write=None, report=None,
                model_routes=None, select_model=None, show_reply=None):
    """Keep workers alive while input is open; EOF/interrupt stops and joins them."""
    read_line,write=read_line or input,write or print
    adapter = LocalMockAdapter({sender_ref:user_ref},channel='cli')
    selected = 'CLIProxyAPI' if model_routes else None
    routes = model_routes or {None: (None, runtime)}
    with ExitStack() as lifetime:
        gateways = {}
        for _, route in routes.values():
            if route is not None:
                lifetime.callback(route.close)
        for key, (_, route) in routes.items():
            if route is not None:
                gateways[key] = route.gateway(db,(adapter,),user_ref=user_ref)
                route.register_channel('cli',lambda recipient,text:write(text))
        while True:
            try:
                text = read_line()
            except (EOFError,StopIteration):
                break
            if not text or not text.strip():
                continue
            target = requested_model(text) if model_routes else None
            if target is not None:
                selected = target
                label, _ = routes[selected]
                available = selected in gateways
                write(f'当前渠道：{label}' if available else f'当前渠道：{label}。该渠道不可用，未派发请求。')
                if select_model is not None:
                    select_model(label, 'completed' if available else 'blocked')
                continue
            if selected not in gateways:
                write('所选渠道未配置，未派发请求。可明确切回 CLIProxyAPI。')
                if report is not None:
                    report('blocked')
                continue
            gateway = gateways[selected]
            payload = dict(message_id=uuid4().hex,sender_ref=sender_ref,conversation_ref=sender_ref,
                           text=text,received_at=datetime.now(timezone.utc).isoformat())
            response = gateway.receive('cli',payload)
            usage = turn_usage(db, user_ref, sender_ref, payload['message_id']) if model_routes else ''
            if show_reply is None:
                write(f'{response.text}\n{usage}' if usage else response.text)
            else:
                show_reply(response, usage)
            if report is not None:
                report(response.status)
            gateway.after_reply('cli',payload,response)
