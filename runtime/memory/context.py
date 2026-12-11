"""Bounded, separately labelled memory context for an authenticated user."""

import json
from dataclasses import replace

from runtime.harness.context import ContextBuilder
from runtime.memory.store import MemoryStore


class MemoryContextBuilder(ContextBuilder):
    def __init__(self, store: MemoryStore, user_ref: str, *, private_gmail: bool = False,
                 max_input_chars: int = 12000):
        super().__init__(max_input_chars=max_input_chars)
        self.store, self.user_ref, self.private_gmail = store, user_ref, private_gmail

    def build(self, context):
        if self.private_gmail:
            private_turns = sum(turn.private for turn in context.session_context)
            context = replace(
                context,
                session_context=tuple(turn for turn in context.session_context
                                      if not turn.private),
                omitted_session_turns=context.omitted_session_turns + private_turns)
        data = super().build(context)
        if self.private_gmail:
            for summary in data["previous_tool_summaries"]:
                summary["text"] = ("Gmail metadata read completed."
                                   if summary["tool_id"] == "gmail.read" else "")
        query = context.current_user_message.casefold()
        candidates = []
        for memory in self.store.list(self.user_ref):
            if memory.category == "Project":
                continue  # Legacy unscoped project facts are not safe to reuse.
            key = memory.key.casefold()
            value = memory.value.casefold()
            score = (4 if memory.category == "Preference" and
                     key in {"response.preference", "response.language"} and
                     memory.source == "user_explicit" else 0)
            score += (3 if key == "ai_briefing.topics" and
                     ("ai" in query or "人工智能" in query) else 0)
            if memory.category == "User":
                score += (4 if (key == "profile.occupation" and "职业" in query)
                          or (key == "profile.work_domain" and "工作领域" in query) else 0)
            elif memory.category == "Knowledge":
                score += (4 if (key == "work.method" and "工作方法" in query)
                          or (key.startswith("work.conclusion.") and key.split(".", 2)[2] in query)
                          else 0)
            else:
                score += sum(1 for word in ("简报", "偏好", "项目", "默认", "语言", "回复")
                             if word in query and (word in key or word in value))
            if score:
                candidates.append((score, memory))
        candidates.sort(key=lambda item: (-item[0], item[1].memory_id))
        data["retrieved_memory"] = []
        for _, memory in candidates[:3]:
            entry = {"memory_id": memory.memory_id, "category": memory.category,
                     "key": memory.key, "value": memory.value, "source": memory.source,
                     "updated_at": memory.updated_at, "scope": "personal"}
            data["retrieved_memory"].append(entry)
            if len(json.dumps(data, ensure_ascii=False)) > self.max_input_chars:
                data["retrieved_memory"].pop()
                break
        data["context_selection"]["memories_omitted"] = (len(candidates) -
                                                        len(data["retrieved_memory"]))
        return data


