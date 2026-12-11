"""Deterministic scope language, shared through ScopeGateway; never authorizes writes."""
import json
import hashlib
import re

from runtime.conversation.intent_routing import discussion_request


def confirmation_intent(text):
    clean = text.strip().rstrip('。！!').replace('，', ',')
    if clean in {'确认', '确认吧', '确认执行', '是的,确认', '好的,确认', '确认切换', '确定切换', '好的,就这样'}:
        return '确认'
    if clean in {'取消', '取消吧', '先取消', '取消本次操作', '先不切了', '先不切换了',
                 '不切了', '先不换了', '算了', '不用了', '算了,取消', '先不启用连续对话'}:
        return '取消'
    return None


def scope_command(text):
    return bool(re.match(r'^(?:进入个人模式$|进入项目)', text.strip().rstrip('。')))


def project_labels(project):
    name = project.name
    path = re.fullmatch(r'(.+?) \([A-Za-z]:\\.+\)', name)
    if path:
        return name, path[1]
    alias = re.fullmatch(r'(.+?)[（(]([^()（）]+)[）)]', name)
    return (name, alias[1].strip(), alias[2].removeprefix('别名：').strip()) if alias else (name,)


def recent_replies(db, session_id, user_ref):
    rows = db.execute('SELECT m.response_json,m.body_hash,m.conversation_ref FROM conversation_messages m JOIN conversation_sessions s '
        'ON s.channel=m.channel AND s.conversation_ref=m.conversation_ref AND s.sender_ref=m.sender_ref '
        "WHERE s.harness_session_ref=? AND s.user_ref=? AND m.status='completed' "
        'ORDER BY m.rowid DESC LIMIT 10', (session_id, user_ref)).fetchall()
    return [{'text': json.loads(row[0])['text'], 'body_hash': row[1], 'conversation_ref': row[2]} for row in rows]


def needs_project_choice(db, session_id, user_ref):
    replies = recent_replies(db, session_id, user_ref)
    for reply in replies:
        if reply['text'].startswith('项目指向尚未确认'):
            return True
        if re.search(r'确认操作 [0-9a-f]{8}', reply['text']) or reply['text'].startswith('已取消本次操作'):
            return False
    return False


def resolve_switch(store, session_id, user_ref, text):
    """Return (canonical command, candidates); None leaves other business routing intact."""
    if discussion_request(text):
        return None
    if text == '进入个人模式' or re.fullmatch(r'进入项目\s*(?:[0-9a-fA-F]{8}|[0-9a-fA-F-]{36})', text):
        return None  # Retain the fixed-command / CLI confirmation protocol.
    clean = text.strip().rstrip('。！!？?')
    for _ in range(3):
        clean = re.sub(r'^(?:请|帮我|我想要|我想|我打算|把我|接下来|现在|我先|先)\s*', '', clean)
    clean = re.sub(r'(?:一下|吧)$', '', clean).strip()
    current = store.current(user_ref)
    available = [p for p in store.projects(user_ref) if p.status == 'active']
    if re.fullmatch(r'(?:返回|回到|回|切回|进入|切到|切换到|切换至|切换成)个人(?:模式)?|退出(?:当前)?项目', clean):
        return '进入个人模式', ()
    if clean in {'切换项目', '换个项目', '换项目', '进入项目', '打开项目', '选个项目', '去另一个项目'}:
        return None, tuple(available)
    switch = r'切到|切换到|切换至|切至|切换成|换到|回到|进入|转到|转去|打开|去|回\s+|到'
    match = re.match(rf'^(?:{switch})\s*(.+)$', clean)
    if match:
        reference = match[1].strip()
    elif clean.startswith('在'):
        if not re.search(r'推进|处理|整理|修复|创建|继续|发布|完成|跟进', clean):
            return None
        reference = clean[1:].strip()
    elif needs_project_choice(store.db, session_id, user_ref):
        from runtime.conversation.control_commands import command_kind
        if command_kind(clean) is not None:
            return None  # A clarification must not swallow existing status/control routes.
        reference = clean
    else:
        return None
    reference = re.sub(r'^项目\s*|\s*项目$', '', reference).strip('「」“”" ')
    if re.fullmatch(r'(?:刚才|之前|上次)?(?:那个|这个|该)', reference):
        from runtime.conversation.control_approval import ControlApproval
        pending = store.db.execute("SELECT command FROM natural_control_approvals WHERE session_id=? "
            "AND user_ref=? AND status='pending'", (session_id, user_ref)).fetchone()
        if pending and ControlApproval(store.db).pending(session_id, user_ref, pending[0],
                                                         current.project_id if current else None):
            ref = re.fullmatch(r'进入项目\s*([0-9a-fA-F-]+)', pending[0])
            if ref:
                matches = [p for p in available if p.project_id.startswith(ref[1])]
                if len(matches) == 1:
                    return '进入项目 ' + matches[0].project_id[:8], ()
        if reference == '这个' and current:
            return '进入项目 ' + current.project_id[:8], ()
        for reply in recent_replies(store.db, session_id, user_ref):
            # Only local mode queries/confirmations can establish this reference;
            # a model's ordinary reply that imitates a mode heading is not authority.
            local_inputs = ['当前模式', '查看技术细节：当前模式', '确认', '确认执行', '好的，就这样', '是的，确认']
            local_inputs += ['进入项目 ' + ref for p in available for ref in (p.project_id, p.project_id[:8])]
            trusted = any(hashlib.sha256(json.dumps([reply['conversation_ref'], value], ensure_ascii=False,
                separators=(',', ':')).encode()).hexdigest() == reply['body_hash'] for value in local_inputs)
            if trusted and reply['text'].startswith('当前模式：项目｜'):
                refs = re.findall(r'（([0-9a-f]{8})；', reply['text'])
                matches = [p for p in available if p.project_id[:8] in refs]
                if len(matches) == 1:
                    return '进入项目 ' + matches[0].project_id[:8], ()
                break
        return None, tuple(available)
    exact = [p for p in available if any(reference.casefold() == label.casefold() for label in project_labels(p))]
    matches = exact or [p for p in available if any(
        (len(reference) >= 2 and reference.casefold() in label.casefold())
        or re.search(re.escape(label) + r'\s*项目(?=$|[里中下的\s，,。:：]|看看|继续|一下|吧)', reference)
        for label in project_labels(p))]
    # Preserve ID compatibility and existing "在X项目继续处理" handoff behavior.
    matches = matches or [p for p in available if reference == p.project_id[:8]]
    if len(matches) != 1:
        if (not matches and '项目' not in clean
                and re.match(r'^(?:打开|去|到|回到|转到|转去)', clean)):
            return None  # "去吃饭" / "打开邮箱" are not project controls.
        return None, tuple(matches or available)
    if current and matches[0].project_id == current.project_id and re.search(r'继续|处理|整理|修复|创建|推进', reference):
        return None
    return '进入项目 ' + matches[0].project_id[:8], ()
