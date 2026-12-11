"""Validate Tool Registry and Skill-Tool mappings without third-party packages."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


TOOLS_DIR = Path(__file__).resolve().parent
ROOT_DIR = TOOLS_DIR.parent
TOOL_REGISTRY = TOOLS_DIR / "registry.json"
SKILL_MAP = TOOLS_DIR / "skill-tool-map.json"
SKILL_REGISTRY = ROOT_DIR / "skills" / "registry.json"
FROZEN_AT = "2026-09-23"

TOOL_FIELDS = {
    "id",
    "version",
    "category",
    "description",
    "capabilities",
    "effects",
    "risk",
    "authorization",
    "input_contract",
    "output_contract",
    "constraints",
    "provider",
}
TOOL_ID_PATTERN = re.compile(r"^(file|browser|terminal|git)\.[a-z][a-z0-9-]*$")
VALID_RISKS = {"low", "medium", "high", "dynamic"}
VALID_AUTH = {
    "auto-in-scope",
    "task-authorized",
    "explicit-task",
    "confirm-before",
    "dynamic-review",
    "forbidden-v1",
}
VALID_EFFECTS = {
    "read-local",
    "read-external",
    "write-local",
    "execute-local",
    "delete-local",
    "persist-history",
}
MEMORY_CATEGORIES = {
    "User",
    "Preference",
    "Project",
    "Decision",
    "Knowledge",
    "Task",
    "Conversation",
}
FROZEN_TOOL_IDS = {
    "file.list",
    "file.read",
    "file.search",
    "file.write",
    "file.move",
    "file.delete",
    "browser.search",
    "browser.open",
    "terminal.run",
    "git.status",
    "git.diff",
    "git.log",
    "git.commit",
}
FROZEN_GOVERNANCE = {
    "memory_access": "memory-gateway-only",
    "sensitive_memory": "deny",
    "important_data_write": "confirm-before",
    "high_impact_decision": "confirm-before",
    "unregistered_tools": "deny",
}


def load_json(path: Path, errors: list[str]) -> dict:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        errors.append(f"Cannot read {path.relative_to(ROOT_DIR)}: {exc}")
        return {}
    if not isinstance(value, dict):
        errors.append(f"{path.relative_to(ROOT_DIR)} must contain an object")
        return {}
    return value


def validate() -> list[str]:
    errors: list[str] = []
    registry = load_json(TOOL_REGISTRY, errors)
    mapping = load_json(SKILL_MAP, errors)
    skill_registry = load_json(SKILL_REGISTRY, errors)
    if errors:
        return errors

    if registry.get("schema_version") != "1.0":
        errors.append("tools/registry.json schema_version must be '1.0'")
    if mapping.get("schema_version") != "1.0":
        errors.append("tools/skill-tool-map.json schema_version must be '1.0'")
    for filename, document in (
        ("tools/registry.json", registry),
        ("tools/skill-tool-map.json", mapping),
    ):
        if document.get("status") != "frozen":
            errors.append(f"{filename} status must be 'frozen'")
        if document.get("frozen_at") != FROZEN_AT:
            errors.append(f"{filename} frozen_at must be {FROZEN_AT!r}")
    if registry.get("default_policy") != "deny-unregistered":
        errors.append("tools/registry.json default_policy must be 'deny-unregistered'")
    if registry.get("governance") != FROZEN_GOVERNANCE:
        errors.append("tools/registry.json governance differs from frozen invariants")

    tools = registry.get("tools")
    if not isinstance(tools, list):
        return errors + ["tools must be a list"]

    tool_ids: set[str] = set()
    capabilities: set[str] = set()
    for index, tool in enumerate(tools):
        label = f"tools[{index}]"
        if not isinstance(tool, dict):
            errors.append(f"{label} must be an object")
            continue
        missing = TOOL_FIELDS - tool.keys()
        if missing:
            errors.append(f"{label} missing fields: {', '.join(sorted(missing))}")
            continue

        tool_id = tool["id"]
        if not isinstance(tool_id, str) or not TOOL_ID_PATTERN.fullmatch(tool_id):
            errors.append(f"{label}.id is invalid: {tool_id!r}")
            continue
        if tool_id in tool_ids:
            errors.append(f"duplicate tool id: {tool_id}")
        tool_ids.add(tool_id)

        if tool["category"] != tool_id.split(".", 1)[0]:
            errors.append(f"{tool_id}: category does not match id")
        if tool["risk"] not in VALID_RISKS:
            errors.append(f"{tool_id}: invalid risk {tool['risk']!r}")
        if tool["authorization"] not in VALID_AUTH:
            errors.append(f"{tool_id}: invalid authorization {tool['authorization']!r}")
        if not isinstance(tool["effects"], list) or not set(tool["effects"]) <= VALID_EFFECTS:
            errors.append(f"{tool_id}: effects must use known values")
        if not isinstance(tool["capabilities"], list) or not tool["capabilities"]:
            errors.append(f"{tool_id}: capabilities must be a non-empty list")
        else:
            capabilities.update(tool["capabilities"])
        provider = tool["provider"]
        if not isinstance(provider, dict) or set(provider) != {"type", "binding"}:
            errors.append(f"{tool_id}: provider must contain type and binding")

        if tool_id == "file.write":
            if tool["risk"] != "dynamic" or tool["authorization"] != "dynamic-review":
                errors.append("file.write must use dynamic risk and dynamic-review")
            required_constraints = {
                "data-classification-required",
                "decision-impact-check",
                "important-data-confirmation",
            }
            if not required_constraints <= set(tool["constraints"]):
                errors.append("file.write is missing frozen importance safeguards")

    if tool_ids != FROZEN_TOOL_IDS:
        missing = FROZEN_TOOL_IDS - tool_ids
        extra = tool_ids - FROZEN_TOOL_IDS
        if missing:
            errors.append(f"frozen registry missing tools: {', '.join(sorted(missing))}")
        if extra:
            errors.append(f"frozen registry has unversioned tools: {', '.join(sorted(extra))}")

    skill_names = {
        skill.get("name")
        for skill in skill_registry.get("skills", [])
        if isinstance(skill, dict)
    }
    skill_required_caps = {
        skill.get("name"): set(skill.get("capability_requirements", []))
        for skill in skill_registry.get("skills", [])
        if isinstance(skill, dict) and isinstance(skill.get("name"), str)
    }
    mappings = mapping.get("mappings")
    if not isinstance(mappings, list):
        return errors + ["mappings must be a list"]

    mapped_skills: set[str] = set()
    for index, item in enumerate(mappings):
        label = f"mappings[{index}]"
        if not isinstance(item, dict):
            errors.append(f"{label} must be an object")
            continue
        required = {
            "skill",
            "required_capabilities",
            "optional_capabilities",
            "tool_candidates",
            "memory_context",
            "constraints",
        }
        missing = required - item.keys()
        if missing:
            errors.append(f"{label} missing fields: {', '.join(sorted(missing))}")
            continue

        skill = item["skill"]
        if skill in mapped_skills:
            errors.append(f"duplicate skill mapping: {skill}")
        mapped_skills.add(skill)
        if skill not in skill_names:
            errors.append(f"mapping references unknown skill: {skill}")

        requested_caps = set(item["required_capabilities"]) | set(
            item["optional_capabilities"]
        )
        unknown_caps = requested_caps - capabilities
        if unknown_caps:
            errors.append(
                f"{skill}: unknown capabilities: {', '.join(sorted(unknown_caps))}"
            )
        unknown_tools = set(item["tool_candidates"]) - tool_ids
        if unknown_tools:
            errors.append(f"{skill}: unknown tools: {', '.join(sorted(unknown_tools))}")
        if set(item["required_capabilities"]) != skill_required_caps.get(skill, set()):
            errors.append(
                f"{skill}: required capabilities differ from skills/registry.json"
            )

        memory_context = item["memory_context"]
        memory_fields = {"required_when_available", "categories", "purpose"}
        if not isinstance(memory_context, dict) or set(memory_context) != memory_fields:
            errors.append(f"{skill}: memory_context must contain {sorted(memory_fields)}")
        else:
            categories = memory_context["categories"]
            if not isinstance(categories, list) or not categories:
                errors.append(f"{skill}: memory_context.categories must be non-empty")
            elif len(categories) != len(set(categories)):
                errors.append(f"{skill}: memory_context.categories contains duplicates")
            elif not set(categories) <= MEMORY_CATEGORIES:
                unknown = set(categories) - MEMORY_CATEGORIES
                errors.append(
                    f"{skill}: unknown Memory categories: {', '.join(sorted(unknown))}"
                )
            if memory_context["required_when_available"] is not True:
                errors.append(f"{skill}: Memory Context must be retrieved when available")
            if not isinstance(memory_context["purpose"], str) or not memory_context["purpose"]:
                errors.append(f"{skill}: memory_context.purpose must be non-empty")

        if skill == "memory-management" and (
            item["optional_capabilities"] or item["tool_candidates"]
        ):
            errors.append(
                "memory-management must use Memory Gateway, not Tool candidates"
            )

    if mapped_skills != skill_names:
        missing = skill_names - mapped_skills
        extra = mapped_skills - skill_names
        if missing:
            errors.append(f"skills missing mappings: {', '.join(sorted(missing))}")
        if extra:
            errors.append(f"mappings for unknown skills: {', '.join(sorted(extra))}")

    return errors


if __name__ == "__main__":
    validation_errors = validate()
    if validation_errors:
        for error in validation_errors:
            print(f"ERROR: {error}")
        sys.exit(1)
    print("Tool registry and Skill-Tool mapping validation passed.")
