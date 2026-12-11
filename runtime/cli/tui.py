"""Full-screen presentation of the existing authenticated CLI session."""
import asyncio
from collections import deque
from queue import Queue
from threading import Event, Thread


_REPLY_STATES = {'completed': '已回复', 'waiting_input': '等你补充或确认', 'blocked': '暂未执行'}
_COMMANDS = {'/status': '查看当前会话状态', '/model': '查看当前渠道和模型', '/help': '查看快捷键'}
_KEYS = 'Enter 发送 · Ctrl+J 换行 · / 命令 · Tab 切换区 · F10 退出'
_PLAN_STATUS = {'pending': '待审批', 'approved': '已批准', 'cancelled': '已取消',
                'rejected': '已拒绝', 'expired': '过期或已失效'}


def run_tui(foreground, *, input=None, output=None):
    """Run the CLI on one worker; its DB and gateway stay on that worker."""
    try:
        from prompt_toolkit.application import Application
        from prompt_toolkit.filters import has_focus
        from prompt_toolkit.key_binding import KeyBindings
        from prompt_toolkit.layout import FormattedTextControl, HSplit, Layout, Window
        from prompt_toolkit.styles import Style
        from prompt_toolkit.widgets import TextArea
    except ImportError:
        raise ValueError('TUI 依赖未安装：请安装 runtime/cli/requirements-tui.txt。') from None

    pending = Queue()
    closing = Event()
    transcript = deque(maxlen=160)
    scope = '正在加载会话'
    model_label = '加载中'
    activity = '请稍候'
    last_result = ''
    pending_plan = None
    ready = False
    failed = False
    loop = None
    history = TextArea(read_only=True, scrollbar=True, wrap_lines=True)
    editor = TextArea(height=4, multiline=True, wrap_lines=True, prompt='› ')
    keys = KeyBindings()

    def clean(text):
        return ''.join(c for c in str(text) if c.isprintable() or c in '\t\n')

    def append(who, text):
        transcript.append(f'{who}\n{clean(text)}')
        history.text = '\n\n'.join(transcript)
        history.buffer.cursor_position = len(history.text)
        app.invalidate()

    def show_reply(response, usage):
        nonlocal pending_plan
        context = response.execution_context or {}
        kind, state = context.get('kind'), context.get('status')
        text = response.text
        if kind in ('local_mock_plan', 'local_mock_plan_view') and state in _PLAN_STATUS:
            plan = context['plan']
            text = f'开发计划 · {_PLAN_STATUS[state]}'
            if state == 'pending' or kind == 'local_mock_plan_view':
                text += '\n' + '\n'.join(f'{key}：{value}' for key, value in plan['sections'].items())
            if state == 'pending':
                pending_plan = f"{plan['plan_id']} v{plan['version']}"
                text += '\n回复「批准计划」或「取消计划」。批准只记录计划，执行需要单独确认。'
        append('Stephen', f'{text}\n{usage}' if usage else text)

    def set_ready():
        nonlocal activity, ready
        activity, ready = '可以输入', True
        app.invalidate()

    def set_status(project, model, state):
        nonlocal scope, model_label, last_result
        scope = ' '.join(clean(f'项目模式 / {project}').splitlines()) if project else '个人模式'
        model_label = ' '.join(clean(model).splitlines())
        if state is not None:
            last_result = _REPLY_STATES.get(state, state)
        app.invalidate()

    def set_failed(message):
        nonlocal activity, ready, failed
        failed, ready, activity = True, False, '会话已停止'
        append('Stephen', message)

    def post(fn, *args):
        if not closing.is_set():
            loop.call_soon_threadsafe(fn, *args)

    def read():
        post(set_ready)
        text = pending.get()
        if text is None or closing.is_set():
            raise EOFError
        return text

    def worker_main():
        try:
            foreground(read, lambda text: post(append, 'Stephen', text),
                       lambda *args: post(set_status, *args),
                       lambda response, usage: post(show_reply, response, usage))
        except (ValueError, RuntimeError, OSError) as exc:
            post(set_failed, str(exc))
        except Exception:
            post(set_failed, '会话未能继续。请关闭 TUI 后使用文本 CLI 核对。')

    def command_matches(text):
        prefix = text.strip() if '\n' not in text else ''
        return [name for name in _COMMANDS if prefix.startswith('/') and name.startswith(prefix)]

    @keys.add('c-m', filter=has_focus(editor))
    @keys.add('f5', filter=has_focus(editor))
    def send(event):
        nonlocal activity, ready, pending_plan
        text = editor.text
        matches = command_matches(text)
        if matches:
            command = matches[0] if len(matches) == 1 else '/help'
            editor.buffer.reset()
            if command == '/status':
                reply = f'会话状态：{scope}\n模型：{model_label}\n{status()}'
            elif command == '/model':
                reply = f'当前渠道和模型：{model_label}'
            else:
                reply = _KEYS + '\n' + '\n'.join(f'{name}  {label}' for name, label in _COMMANDS.items())
            append('Stephen', reply)
        elif ready and text.strip():
            action = text.strip()
            command = text
            if action in ('批准计划', '取消计划'):
                if pending_plan is None:
                    editor.buffer.reset()
                    append('Stephen', '没有打开待审批计划。可输入「查看当前计划」。')
                    return
                command = f'{action} {pending_plan}'
            pending_plan = None
            activity, ready = '正在处理', False
            editor.buffer.reset()
            append('你', text)
            pending.put(command)

    @keys.add('c-j', filter=has_focus(editor))
    @keys.add('escape', 'c-j', filter=has_focus(editor))  # Also emitted by legacy Windows input.
    def newline(event):
        editor.buffer.insert_text('\n')

    @keys.add('tab')
    @keys.add('s-tab')
    def focus(event):
        event.app.layout.focus(history if event.app.layout.current_control == editor.control else editor)

    @keys.add('f10')
    def quit_app(event):
        event.app.exit()

    def line(get_text, style):
        return Window(FormattedTextControl(lambda: get_text()), height=1, style=style)

    def status():
        if ready and pending_plan:
            return '待审批  │  批准计划 / 取消计划'
        return activity + (f'  │  {last_result}' if ready and last_result else '')

    def hint():
        matches = command_matches(editor.text)
        if matches:
            action = 'Enter 执行命令' if len(matches) == 1 else 'Enter 查看帮助'
            return '  '.join(matches) + '  ·  ' + action
        return _KEYS

    layout = Layout(HSplit([
        line(lambda: ' STEPHEN  │  ' + scope, 'class:header'),
        line(lambda: ' 模型  │  ' + model_label, 'class:status'),
        history,
        line(lambda: ' ' + status(), 'class:status'),
        editor,
        line(lambda: ' ' + hint(), 'class:header'),
    ]), focused_element=editor)
    app = Application(layout=layout, key_bindings=keys, full_screen=True, mouse_support=False,
                      style=Style.from_dict({'header': 'bg:#18334b #ffffff bold', 'status': 'bg:#dbeafe #102a43'}),
                      input=input, output=output)
    worker = Thread(target=worker_main, name='stephen-cli-session')

    def start():
        nonlocal loop
        loop = asyncio.get_running_loop()
        worker.start()

    try:
        app.run(pre_run=start)
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        closing.set()
        pending.put(None)
        if worker.ident is not None:
            worker.join()
    return 2 if failed else 0
