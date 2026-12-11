"""Explicit memory-management Skill boundary for authenticated conversation turns."""

import re
from uuid import uuid4

from runtime.harness.service import TaskResult
from runtime.memory.store import MemoryStore


_SENSITIVE = re.compile(
    r"(?i)(https?://|\b[\w.+-]+@[\w.-]+\.[a-z]{2,}\b|"
    r"\b1[3-9]\d{9}\b|\b\d{17}[\dxX]\b|"
    r"token|password|secret|api.?key|密钥|密码|验证码|身份证|银行卡|护照|家庭住址)")
_AI_TOPICS = re.compile(r"^(?:以后|从现在开始)\s*AI\s*简报优先关注\s*(.+)$", re.I)
_LANGUAGE = re.compile(r"^(?:以后|从现在开始)\s*(?:请)?(?:用|以)(中文|英文)回复$")
_RESPONSE_PREFERENCE = re.compile(
    r"^(?:以后|从现在开始)\s*(?:请)?(?:回答|回复|沟通)(.+)$")
_LIKES = re.compile(r"^记住我喜欢(.+?)(?:的回答|的回复)$")
_FACT = re.compile(r"^记住(?:我的)?(.{1,30}?)(?:是|为|：|:)\s*(.+)$")
_CONCLUSION = re.compile(r"^记住我的可复用结论\s+(.{1,30}?)[：:]\s*(.+)$")
_CORRECT_ID = re.compile(r"^修正记忆\s+([0-9a-f-]{36})[：:]\s*(.+)$", re.I)
_DELETE_ID = re.compile(r"^删除记忆\s+([0-9a-f-]{36})$", re.I)
_WITHDRAW_ID = re.compile(r"^停用记忆\s+([0-9a-f-]{36})$", re.I)
_LIST_REQUEST = re.compile(
    r"^(?:请)?(?P<kind>列出我的记忆|列出我的偏好|你记得我什么)"
    r"(?: 页 (?P<page>[1-9][0-9]{0,3}))?"
    r"(?:\s*[，,]\s*(?:不要|别|无需)\s*(?:新增|添加|修改|删除)"
    r"(?:\s*(?:或|和|、)\s*(?:新增|添加|修改|删除))*)?$")


def previous_memory_correction(text):
    return re.fullmatch(
        r"(?:之前|刚才)(?:记住|记下|记录|说)的(.+?)(?:不对|有误)[，,]?(?:应该|应当|请)?(?:改为|改成|是)(.+)",
        text.strip().rstrip("。"))


def memory_scope_conflict(text, project_mode):
    if project_mode:
        return ("项目" not in text and bool(re.search(
            r"(?:我的|个人|私人).{0,6}(?:偏好|记忆|语言)", text)))
    correction = previous_memory_correction(text)
    return bool((correction and "项目" in correction[1]) or re.search(
        r"项目.{0,30}(?:记忆|决策|知识)|项目里|项目中", text))


def match_memory_target(records, target):
    """Return the unique active memory named in an explicit user edit."""
    target = target.strip(" ：:，,。\"'“”")
    target = re.sub(r"^(?:(?:我(?:的|之前)?|项目(?:里|中的|的)?|关于|有关))+", "", target)
    target = re.sub(r"(?:的)?(?:这条)?(?:记忆|偏好|决策|知识)$", "", target).strip()
    if target in {"", "全部", "所有", "所有的", "全部的", "这个", "那个", "这条", "它"}:
        return None
    matches = []
    for record in records:
        key = record.key if hasattr(record, "key") else record["key"]
        value = record.value if hasattr(record, "value") else record["value"]
        if target in key or key in target or target in value or value in target:
            matches.append(record)
    return matches[0] if len(matches) == 1 else None


class MemoryManagementGateway:
    """Only authenticated user text reaches this deterministic write boundary."""

    def __init__(self, agent, store: MemoryStore):
        self.agent, self.store = agent, store
        self.harness = agent.harness

    def create_session(self, user_ref: str) -> str:
        return self.agent.create_session(user_ref)

    def interactive(self, session_id: str, user_ref: str, text: str) -> TaskResult:
        if not self._is_memory_request(text):
            return self.agent.interactive(session_id, user_ref, text)
        # The existing Harness session remains the authentication binding.
        self.agent.harness.turns(session_id, user_ref)
        reply = self._handle(user_ref, text.strip())
        return TaskResult(str(uuid4()), "completed" if reply[0] else "waiting_input", reply[1])

    @staticmethod
    def _is_memory_request(text: str) -> bool:
        if isinstance(text, str) and "提醒我" in text and text.lstrip().startswith(
                ("以后", "从现在开始")):
            return False
        if isinstance(text, str) and re.match(
                r"^\s*(?:请)?(?:列出我的记忆|列出我的偏好|你记得我什么)", text):
            return True
        if isinstance(text, str) and previous_memory_correction(text):
            return True
        return isinstance(text, str) and bool(re.match(
            r"^\s*(?:记住|以后|从现在开始|把这个偏好改成|修正记忆|不要再记|删除记忆|停用记忆|"
            r"忘掉|忘记|别再记|(?:把|将).*(?:记忆|偏好).*?(?:改成|改为|更正为)|"
            r"列出我的记忆|列出我的偏好|你记得我什么)", text))

    def _handle(self, user_ref: str, text: str) -> tuple[bool, str]:
        clean = text.rstrip("。.!！?？ ")
        listed = _LIST_REQUEST.fullmatch(clean)
        if listed:
            category = "Preference" if listed["kind"] == "列出我的偏好" else None
            records = self.store.list(user_ref, category=category)
            page = int(listed["page"] or 1)
            if not records:
                return (False, "目前没有相关的长期记忆；该页不存在。") if page > 1 else (
                    True, "目前没有相关的长期记忆。")
            selected = records[(page - 1) * 10:page * 10]
            if not selected:
                return False, f"长期记忆共 {len(records)} 条；第 {page} 页不存在。"
            lines = [f"{item.category}｜{item.key}：{item.value}（ID：{item.memory_id}；"
                     f"来源：用户明确保存；可信程度：用户确认，未外部核验；"
                     f"形成：{item.created_at}；更新：{item.updated_at}）"
                     for item in selected]
            return True, f"当前记忆｜第 {page} 页／共 {len(records)} 条：\n" + "\n".join(lines)
        correction = _CORRECT_ID.fullmatch(clean)
        if correction:
            record = self.store.get(user_ref, correction[1].lower())
            if record is None or record.status != "active":
                return False, "没有找到这条有效记忆。"
            if record.category == "Project":
                return False, "旧版项目记忆没有项目归属；请先进入项目，明确保存新的项目知识。"
            return self._save(user_ref, record.category, record.key, correction[2].strip())
        match = _DELETE_ID.fullmatch(clean)
        if match:
            return (True, "已删除长期记忆条目。") if self.store.delete(user_ref, match[1]) else (
                False, "没有找到这条记忆。")
        match = _WITHDRAW_ID.fullmatch(clean)
        if match:
            return (True, "已停用该记忆。") if self.store.disable(user_ref, match[1]) else (
                False, "没有找到这条有效记忆。")
        if clean.startswith("不要再记"):
            target = clean[len("不要再记"):].strip()
            records = self.store.list(user_ref)
            if target in {"这个偏好", "该偏好"}:
                records = tuple(item for item in records if item.category == "Preference")
            else:
                records = tuple(item for item in records
                                if target and (target in item.key or target in item.value))
            if len(records) != 1:
                return False, "请指定要停用的记忆 ID；可先说“列出我的记忆”。"
            self.store.disable(user_ref, records[0].memory_id)
            return True, "已停用该记忆，后续对话不会再读取它。"
        if clean.startswith("把这个偏好改成"):
            value = clean[len("把这个偏好改成"):].strip()
            records = self.store.list(user_ref, category="Preference")
            if len(records) != 1:
                return False, "请指出要修改的偏好；可先说“列出我的偏好”。"
            return self._save(user_ref, records[0].category, records[0].key, value)
        natural_withdraw = re.fullmatch(r"(?:忘掉|忘记|别再记(?:住)?)(.+)", clean)
        natural_correct = re.fullmatch(
            r"(?:把|将)(.+?(?:记忆|偏好))(?:改成|改为|更正为)(.+)", clean) or previous_memory_correction(clean)
        if natural_withdraw or natural_correct:
            record = match_memory_target(self.store.list(user_ref),
                                         (natural_withdraw or natural_correct)[1])
            if record is None:
                return False, "未找到唯一匹配的记忆；可先说“列出我的记忆”。"
            if natural_withdraw:
                self.store.disable(user_ref, record.memory_id)
                return True, "已停用该记忆，后续对话不会再读取它。"
            return self._save(user_ref, record.category, record.key, natural_correct[2].strip())
        if _SENSITIVE.search(clean):
            return True, "这类敏感信息不能写入长期记忆。"
        match = _AI_TOPICS.fullmatch(clean)
        if match:
            return self._save(user_ref, "Preference", "ai_briefing.topics", match[1].strip())
        match = _LANGUAGE.fullmatch(clean)
        if match:
            return self._save(user_ref, "Preference", "response.language", match[1])
        match = _RESPONSE_PREFERENCE.fullmatch(clean)
        if match:
            return self._save(user_ref, "Preference", "response.preference", match[1].strip())
        match = _LIKES.fullmatch(clean)
        if match:
            return self._save(user_ref, "Preference", "response.preference", match[1].strip())
        conclusion = _CONCLUSION.fullmatch(clean)
        if conclusion:
            topic, value = conclusion[1].strip(), conclusion[2].strip()
            if not topic:
                return False, "请给可复用结论指定主题。"
            return self._save(user_ref, "Knowledge", "work.conclusion." + topic, value)
        match = _FACT.fullmatch(clean)
        if match:
            subject, value = match[1].strip(), match[2].strip()
            if subject == "职业":
                return self._save(user_ref, "User", "profile.occupation", value)
            if subject == "工作领域":
                return self._save(user_ref, "User", "profile.work_domain", value)
            if subject == "工作方法":
                return self._save(user_ref, "Knowledge", "work.method", value)
            if subject in {"项目名", "项目名称"}:
                return False, "请先创建并进入具体项目，再保存项目知识或决策。"
            if subject in {"默认语言", "回复语言", "沟通语言"}:
                return self._save(user_ref, "Preference", "response.language", value)
            if subject in {"偏好", "回答偏好"}:
                return self._save(user_ref, "Preference", "response.preference", value)
        return False, "请明确记忆的项目和值，例如“记住我的默认语言是中文”或“以后 AI 简报优先关注 Agent、产品和 Coding”。"

    def _save(self, user_ref: str, category: str, key: str, value: str) -> tuple[bool, str]:
        if not value or len(value) > 300:
            return False, "记忆内容需要非空且不超过 300 字。"
        if _SENSITIVE.search(value):
            return True, "这类敏感信息不能写入长期记忆。"
        record = self.store.save(user_ref, category, key, value)
        return True, f"已记住：{record.value}（{record.category}；ID：{record.memory_id}）。"




