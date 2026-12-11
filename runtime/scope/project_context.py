"""Explicit project facts: no filesystem discovery or inferred verification."""

import json
import re
from datetime import datetime, timezone

from runtime.memory.service import _SENSITIVE

FIELDS = ("定位", "核心目标", "主要语言", "框架", "数据库", "关键技术", "开发规范",
          "技术限制", "重要决策", "当前阶段", "已完成工作", "待办事项", "主要阻碍")
UPDATE_PREFIX = "更新项目上下文："
WITHDRAW_PREFIX = "撤回项目上下文 "


def validate_entry(data):
    if (not isinstance(data, dict) or not {"field", "value", "source"} <= data.keys()
            or data.keys() - {"field", "value", "source", "valid_until", "replace"}
            or data["field"] not in FIELDS
            or not isinstance(data.get("replace", False), bool)):
        raise ValueError("invalid project context fields")
    result = dict(data)
    for key, limit in (("value", 1000), ("source", 300)):
        value = result[key]
        if (not isinstance(value, str) or not 1 <= len(value.strip()) <= limit
                or _SENSITIVE.search(value) or any(ord(c) < 32 for c in value)):
            raise ValueError("invalid or sensitive project context " + key)
        result[key] = value.strip()
    expiry = result.get("valid_until")
    if expiry is not None:
        if not isinstance(expiry, str):
            raise ValueError("valid_until requires an explicit timezone")
        stamp = datetime.fromisoformat(expiry)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("valid_until requires an explicit timezone")
        result["valid_until"] = stamp.astimezone(timezone.utc).isoformat()
    return result


def parse_command(command):
    if command.startswith(UPDATE_PREFIX):
        return "update", validate_entry(json.loads(command[len(UPDATE_PREFIX):]))
    if command.startswith(WITHDRAW_PREFIX):
        ref = command[len(WITHDRAW_PREFIX):]
        if re.fullmatch(r"[0-9a-f-]{36}", ref):
            return "withdraw", ref
    raise ValueError("invalid project context command")


def profile(project, rows):
    result = {"项目名称": {"status": "available", "entries": [{
        "entry_id": project.project_id, "value": project.name, "source": "projects",
        "verification": "runtime_record", "updated_at": project.updated_at,
        "valid_until": "UNKNOWN", "validity": "available"}]}}
    now = datetime.now(timezone.utc)
    for field in FIELDS:
        entries = []
        for row in rows:
            if row["field"] != field or row["status"] != "active":
                continue
            expiry = row["valid_until"]
            validity = ("expired" if expiry and datetime.fromisoformat(expiry) <= now
                        else "available" if row["verification"] == "user_confirmed" else "UNKNOWN")
            file_source = row.get("file_source")
            if file_source and file_source["status"] != "available":
                validity = file_source["status"]
            entries.append({"entry_id": row["entry_id"], "value": row["value"],
                            "source": row["source"], "verification": row["verification"],
                            "updated_at": row["updated_at"], "valid_until": expiry or "UNKNOWN",
                            "validity": validity,
                            **({"file_source": file_source} if file_source else {})})
        current = [item for item in entries if item["validity"] not in {"expired", "stale", "indeterminate"}]
        conflict = len({item["value"] for item in current}) > 1
        state = ("conflict" if conflict else "available" if any(
            item["validity"] == "available" for item in current) else "UNKNOWN" if current
            or not entries else "stale" if any(item["validity"] == "stale" for item in entries)
            else "indeterminate" if any(item["validity"] == "indeterminate" for item in entries) else "expired")
        if conflict:
            for item in current:
                item["validity"] = "conflict"
        result[field] = {"status": state, "entries": entries}
    return result
