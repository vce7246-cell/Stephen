"""Explicit, read-only capability guide for an authenticated conversation."""

from uuid import uuid4

from runtime.harness.service import TaskResult


_HELP_REQUESTS = frozenset({"帮助", "你能做什么", "我能问什么", "我现在能请求什么",
                            "我现在可以问什么", "支持哪些功能", "有哪些功能"})


class CapabilityHelpGateway:
    def __init__(self, agent, enabled: frozenset[str]):
        self.agent = agent
        self.enabled = enabled
        self.harness = agent.harness
        self.store = agent.store

    def create_session(self, user_ref: str) -> str:
        return self.agent.create_session(user_ref)

    def interactive(self, session_id: str, user_ref: str, text: str) -> TaskResult:
        if text.strip().rstrip("？?。") not in _HELP_REQUESTS:
            return self.agent.interactive(session_id, user_ref, text)
        self.agent.harness.turns(session_id, user_ref)
        lines = ["我能协助的请求（以当前授权和连接可用为准）："]
        if "calendar" in self.enabled:
            lines.append("日程：查询今天或指定日期的安排。")
        if "calendar_write" in self.enabled:
            lines.append("日程创建：说明标题、起始时间和时长；企业微信提醒需说明提前多久。写入前会逐次请求确认。")
        if "gmail" in self.enabled:
            lines.append("邮件：按日期、未读或发件人查列表；选定后逐次确认读取正文或单个附件。")
        if "research" in self.enabled:
            lines.append("研究：查询已接入来源的 AI 研究动态。")
        if "tasks" in self.enabled:
            lines.append("待办：创建、查看、完成或取消提醒。")
        lines.append("目标：创建草稿、设置完成标准/期限/复查节奏，并确认、查询、暂停、恢复或终止；目前不自动推进。")
        lines.append("记忆：明确要求记住偏好，或查询、删除记忆。")
        lines.append("隐私：不会因查询列表自动读取邮件正文或附件；目前不支持发送邮件。")
        return TaskResult(str(uuid4()), "completed", "\n".join(lines))

