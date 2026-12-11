"""Plan-only CLI controls backed by the existing session and ControlApproval."""
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import PurePosixPath
from uuid import uuid4

from runtime.conversation.control_approval import ControlApproval, PLAN_APPROVAL_PREFIX
from runtime.database.repositories import transaction
from runtime.harness.service import TaskResult
from runtime.memory.service import _SENSITIVE
from runtime.scope.files import ProjectFileService
from runtime.scope.responder import project_model_identity
from runtime.scope.store import ScopeStore


DEVELOPMENT_PLAN_SECTIONS = ('需求与目标', '项目背景', '分析范围', '拟修改文件', '实施步骤',
                             '测试方案', '风险', '回滚方案', '验收标准', '待确认')


class PlanPreview:
    def __init__(self, db, model, batch_id):
        self.db, self.model_id, self.batch_id = db, project_model_identity(model), batch_id
        self.scope, self.approvals = ScopeStore(db), ControlApproval(db)

    def admitted_project(self, user, project):
        return bool(project and self.scope.model_access_active(user, project.project_id, self.model_id)
                    and self.db.execute('SELECT 1 FROM conversation_canary_batches WHERE batch_id=? '
                                        'AND user_id=? AND project_id=? AND exact_model_identity=?',
                                        (self.batch_id, user, project.project_id, self.model_id)).fetchone())

    def read_context(self, user, project):
        files = ProjectFileService(self.scope)
        try:
            entries = files.listing(user, project.project_id, '.')['entries']
        except ValueError:
            return None
        names = sorted(e['relative_path'] for e in entries if e['type'] == 'file'
                       and not _SENSITIVE.search(e['relative_path']) and e['relative_path'].isprintable())
        result = []
        for name in sorted(names, key=lambda name: (not name.lower().startswith('readme'), name))[:4]:
            try:
                info = files.read(user, project.project_id, name)
            except ValueError:
                continue
            if _SENSITIVE.search(info['content']):
                continue
            result.append(dict(path=name, sha256=info['sha256'], excerpt=' '.join(info['content'].split())[:240]))
        return result

    def list_project_files(self, user, context):
        project = self.scope.current(user)
        snapshot = context.project_context or {}
        if (not self.admitted_project(user, project)
                or snapshot.get('scope', {}).get('project_id') != project.project_id):
            raise PermissionError('project listing authorization changed')
        data = ProjectFileService(self.scope).listing(user, project.project_id, '.')
        names = [row['relative_path'] for row in data['entries']
                 if row['relative_path'].isprintable() and not _SENSITIVE.search(row['relative_path'])]
        return '当前项目只读目录：' + ('、'.join(names) if names else '未发现可列出的项目文件')

    @staticmethod
    def command(plan):
        digest = hashlib.sha256(json.dumps(plan, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        return f'{PLAN_APPROVAL_PREFIX}{plan["plan_id"]}:{plan["version"]}:{digest}'

    @staticmethod
    def result(text, state='completed', payload=None):
        return TaskResult(uuid4().hex, state, text, execution_context=payload)

    def latest(self, session, user, project):
        return self.stored(self.db, session, user, project.project_id)

    @staticmethod
    def stored(db, session, user, project_id):
        rows = db.execute("""SELECT m.response_json FROM conversation_messages m
            JOIN conversation_sessions s USING (channel,conversation_ref,sender_ref)
            WHERE s.harness_session_ref=? AND s.user_ref=? AND m.channel='cli' AND m.status='completed'
              AND json_extract(m.response_json,'$.execution_context.kind')='local_mock_plan'
              AND json_extract(m.response_json,'$.execution_context.plan.project_id')=?
            ORDER BY m.rowid DESC LIMIT 1""", (session, user, project_id))
        row = rows.fetchone()
        return json.loads(row[0])['execution_context'] if row else None

    @staticmethod
    def accepts_request(request):
        return len(request) <= 1500 and not _SENSITIVE.search(request)

    @staticmethod
    def model_sections(raw, files):
        def valid(value):
            return (isinstance(value, str) and 0 < len(value.strip()) <= 600
                    and value.isprintable() and not _SENSITIVE.search(value))

        try:
            sections = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if not isinstance(sections, dict) or set(sections) != set(DEVELOPMENT_PLAN_SECTIONS):
            return None
        for key in DEVELOPMENT_PLAN_SECTIONS:
            value = sections[key]
            if key in ('分析范围', '拟修改文件'):
                allowed = ({f['path'] for f in files} if key == '分析范围' else sections['分析范围'])
                if (not isinstance(value, dict) or not value or not set(value) <= set(allowed)
                        or not all(valid(reason) for reason in value.values())):
                    return None
            elif not valid(value):
                return None
        return {key: sections[key] for key in DEVELOPMENT_PLAN_SECTIONS}

    def create(self, session, user, project, request, files, revision, *, sections=None):
        if not self.accepts_request(request):
            return self.result('计划需要不包含敏感信息的简短需求。', 'waiting_input')
        sources = '; '.join(f'{f["path"]}（{f["excerpt"]}）' for f in files) or '未识别可安全读取的文件'
        candidates = [f['path'] for f in files
                      if PurePosixPath(f['path']).suffix.lower() in {'.py', '.js', '.ts', '.go', '.rs'}
                      and not PurePosixPath(f['path']).name.startswith('test_')]
        if sections is not None:
            candidates = list(sections['拟修改文件'])
            sections = {key: ('；'.join(f'{path}：{reason}' for path, reason in value.items())
                              if isinstance(value, dict) else value) for key, value in sections.items()}
        plan = dict(plan_id=revision['plan_id'] if revision else uuid4().hex[:8],
                    version=revision['version'] + 1 if revision else 1,
                    project_id=project.project_id, request=request, write_files=candidates,
                    sections=sections if sections is not None else {
            '需求与目标': request,
            '项目背景': f'{project.name}；已核对授权目录中的有限文本样本。',
            '分析范围': sources,
            '拟修改文件': ', '.join(candidates) or '待定位；当前不推定文件路径。',
            '实施步骤': '定位现有入口、数据流和测试 → 核实受影响接口 → 实施最小变更 → 检查回归。',
            '测试方案': '增加目标行为、失败输入与权限拒绝用例；运行相关单元和集成测试。',
            '风险': '样本范围有限；需要确认兼容性，以及是否涉及身份、会话或敏感数据。',
            '回滚方案': '仅回退未来获准的补丁；保留已有工作区变更。',
            '验收标准': '需求和边界与 Owner 一致，专项及受影响回归通过，未写入无关文件。',
            '待确认': '请确认功能边界、候选文件及测试范围；本地 Mock 不推定未见代码。',
        })
        command = self.command(plan)
        with transaction(self.db):
            current = self.scope.current(user)
            if current != project or not self.admitted_project(user, current):
                return self.result('项目授权已变化，未记录计划。', 'blocked')
            if revision and not self.approvals.pending(session, user, self.command(revision), project.project_id):
                return self.result('原计划已失效，未替换版本。', 'blocked')
            if not self.approvals.preview(session, user, command, project.project_id, plan_label='仅记录计划'):
                return self.result('计划未能绑定审批。', 'blocked')
        ref = f"{plan['plan_id']} v{plan['version']}"
        return self.result(f'计划 {ref}｜待审批\n' + '\n'.join(f'{k}：{v}' for k, v in plan['sections'].items())
                           + f'\n回复“批准计划 {ref}”“拒绝计划 {ref}”“取消计划 {ref}”或“修订计划 {ref}：补充要求”。'
                           '也可输入“查看当前计划”。批准只记录计划，不启动执行。', 'waiting_input',
                           dict(kind='local_mock_plan', status='pending', plan=plan))

    def control(self, session, user, text, replan):
        reading = text in {'查看当前计划', '查看当前会话'}
        explicit = text.startswith(('批准计划', '拒绝计划', '取消计划', '修订计划'))
        if not (reading or explicit):
            return None
        project = self.scope.current(user)
        if not self.admitted_project(user, project):
            return self.result('当前项目或模型授权不可用，未读取或变更计划。', 'blocked')
        previous = self.latest(session, user, project)
        if previous is None:
            return self.result('当前项目和会话没有计划。')
        plan, status = previous['plan'], previous['status']
        command = self.command(plan)
        ref = f"{plan['plan_id']} v{plan['version']}"
        if reading:
            row = self.db.execute('SELECT command,status FROM natural_control_approvals WHERE session_id=? AND user_ref=?',
                                  (session, user)).fetchone()
            if status == 'pending' and not self.approvals.pending(session, user, command, project.project_id):
                status = 'approved' if row and row['command'] == command and row['status'] == 'consumed' else 'expired'
            label = dict(approved='已批准', pending='待审批', rejected='已拒绝', cancelled='已取消', expired='过期或已失效')[status]
            return self.result(f'计划 {ref}｜{label}\n' + '\n'.join(f'{k}：{v}' for k, v in plan['sections'].items()),
                               payload=dict(kind='local_mock_plan_view', status=status, plan=plan))
        match = re.fullmatch(r'(批准|拒绝|取消|修订)计划 ([0-9a-f]{8}) v([1-9][0-9]*)(?:[：:]\s*(.+))?', text)
        if not match or f'{match[2]} v{match[3]}' != ref or status != 'pending' or (match[1] == '修订') != bool(match[4]):
            return self.result('必须引用当前待审批计划的准确 ID 和版本。', 'blocked')
        action = match[1]
        if action == '修订':
            if not self.approvals.pending(session, user, command, project.project_id):
                return self.result('计划过期或授权已变化，未修订。', 'blocked')
            return replan(session, user, plan['request'] + '\n修订要求：' + match[4], revision=plan)
        with transaction(self.db):
            if not self.admitted_project(user, self.scope.current(user)) or not self.approvals.pending(
                    session, user, command, project.project_id):
                return self.result('计划过期或授权已变化，未变更。', 'blocked')
            if action == '批准':
                _, error = self.approvals.claim(session, user, plan_command=command)
                if error:
                    return self.result(error, 'blocked')
                status = 'approved'
            else:
                self.approvals.cancel(session, user)
                status = 'rejected' if action == '拒绝' else 'cancelled'
        return self.result(f'计划 {ref}｜已{action}。仅记录计划状态。',
                           payload=dict(kind='local_mock_plan', status=status, plan=plan))
