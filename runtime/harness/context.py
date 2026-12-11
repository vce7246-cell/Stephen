"""Bounded, structured input for a planning model. No long-term memory."""

import json

from runtime.harness.service import HarnessContext


class ContextBuilder:
    def __init__(self, *, max_input_chars: int = 12000):
        if not 1000 <= max_input_chars <= 100000:
            raise ValueError("invalid context limit")
        self.max_input_chars = max_input_chars

    def build(self, context: HarnessContext) -> dict:
        if not isinstance(context.current_user_message, str) or not context.current_user_message.strip():
            raise ValueError("user message required")
        if len(context.current_user_message) > self.max_input_chars // 2:
            raise ValueError("user message exceeds context limit")
        selected_turns = list(context.session_context[-8:])
        selected_tools = list(context.tool_results[-4:])
        selection = {
            "session_turns_omitted": context.omitted_session_turns +
                                     max(0, len(context.session_context) - len(selected_turns)),
            "tool_results_omitted": max(0, len(context.tool_results) - len(selected_tools)),
            "session_turns_shortened": sum(len(turn.text) > 1000 for turn in
                                           selected_turns),
            "tool_results_shortened": sum(len(item.text) > 1500 for item in
                                          selected_tools),
            "memories_omitted": 0,
        }
        data = {
            "current_user_message": context.current_user_message,
            "task_state": context.task_state,
            "session_context": [{"role": turn.role, "text": turn.text[:1000]}
                                for turn in selected_turns],
            "capability_context": [{"skill": item.skill, "tool_id": item.tool_id}
                                   for item in context.capability_context],
            "previous_tool_summaries": [{"tool_id": item.tool_id,
                                         "status": item.status,
                                         "result_status": item.result_status,
                                         "text": item.text[:1500]}
                                        for item in selected_tools],
            "context_selection": selection,
        }
        if context.agent_decisions:
            if context.project_context is not None:
                data['project_context'] = context.project_context
            data['decision_policy'] = {
                'DIRECT': '自行回答、写作或分析；不执行文件修改',
                'TOOL': '明确要求查看或列出项目文件时，选已列出的对应 tool_id；其他工具也必须匹配实际请求。'
                        '原 Grant 和权限仍须通过',
                'CODEX': '用户要制定项目代码改动计划时，选择此路径，即使只要求计划。'
                         '若 project_context.read_only_files 已有足够的授权源码，无需再次读取。'
                         '信息不足可选 CLARIFY；CODEX 只申请计划预览，不能授权执行',
                'CLARIFY': '信息不足；goal 写需要用户补充的问题',
                'BLOCKED': '权限不足或高风险操作；goal 写阻断原因，不能授权部署、推送或扩权',
                'reason': 'user_intent 说明选择依据；结合目标、上下文、能力、权限和费用，不按关键词选择',
            }
        while len(json.dumps(data, ensure_ascii=False)) > self.max_input_chars:
            if data["session_context"]:
                data["session_context"].pop(0)
                selection["session_turns_shortened"] -= len(selected_turns.pop(0).text) > 1000
                selection["session_turns_omitted"] += 1
            elif data["previous_tool_summaries"]:
                data["previous_tool_summaries"].pop(0)
                selection["tool_results_shortened"] -= len(selected_tools.pop(0).text) > 1500
                selection["tool_results_omitted"] += 1
            else:
                raise ValueError("capability context exceeds limit")
        return data
