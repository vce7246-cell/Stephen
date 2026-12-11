"""Validate the V1 skill registry and required skill files."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path


SKILLS_DIR = Path(__file__).resolve().parent
REGISTRY_PATH = SKILLS_DIR / "registry.json"
REQUIRED_FIELDS = {
    "name",
    "path",
    "description",
    "triggers",
    "excludes",
    "input_types",
    "output_type",
    "capability_requirements",
}
NAME_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
EXPECTED_SKILLS = {
    "memory-management",
    "task-planning",
    "knowledge-analysis",
    "writing",
    "research",
}
ALLOWED_FRONTMATTER_FIELDS = {"name", "description"}


def validate_skill_file(skill_file: Path, expected_name: str) -> list[str]:
    """Validate the intentionally simple two-field SKILL.md frontmatter."""
    errors: list[str] = []
    text = skill_file.read_text(encoding="utf-8")
    match = re.match(r"^---\r?\n(.*?)\r?\n---", text, re.DOTALL)
    if not match:
        return [f"{expected_name}: invalid SKILL.md frontmatter"]

    fields: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            errors.append(f"{expected_name}: invalid frontmatter line: {line!r}")
            continue
        key, value = line.split(":", 1)
        fields[key.strip()] = value.strip()

    unexpected = fields.keys() - ALLOWED_FRONTMATTER_FIELDS
    if unexpected:
        errors.append(
            f"{expected_name}: unexpected frontmatter fields: "
            f"{', '.join(sorted(unexpected))}"
        )
    if fields.get("name") != expected_name:
        errors.append(f"{expected_name}: SKILL.md frontmatter name does not match")
    description = fields.get("description", "")
    if not description or len(description) > 1024:
        errors.append(f"{expected_name}: description must contain 1-1024 characters")
    if "<" in description or ">" in description:
        errors.append(f"{expected_name}: description cannot contain angle brackets")
    if re.search(r"(?m)^[ ]{0,3}\[TODO:[^\n]*\][ \t]*$", text):
        errors.append(f"{expected_name}: unfinished TODO placeholder")
    return errors


def validate() -> list[str]:
    errors: list[str] = []
    try:
        registry = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"Cannot read registry: {exc}"]

    if registry.get("schema_version") != "1.0":
        errors.append("schema_version must be '1.0'")

    skills = registry.get("skills")
    if not isinstance(skills, list):
        return errors + ["skills must be a list"]

    names: set[str] = set()
    for index, skill in enumerate(skills):
        label = f"skills[{index}]"
        if not isinstance(skill, dict):
            errors.append(f"{label} must be an object")
            continue

        missing = REQUIRED_FIELDS - skill.keys()
        if missing:
            errors.append(f"{label} missing fields: {', '.join(sorted(missing))}")
            continue

        name = skill["name"]
        if not isinstance(name, str) or not NAME_PATTERN.fullmatch(name):
            errors.append(f"{label}.name is invalid: {name!r}")
            continue
        if name in names:
            errors.append(f"duplicate skill name: {name}")
        names.add(name)

        if skill["path"] != name:
            errors.append(f"{name}: path must equal name")

        skill_dir = SKILLS_DIR / skill["path"]
        for filename in ("SKILL.md", "instructions.md"):
            if not (skill_dir / filename).is_file():
                errors.append(f"{name}: missing {filename}")

        skill_file = skill_dir / "SKILL.md"
        if skill_file.is_file():
            errors.extend(validate_skill_file(skill_file, name))

        for field in ("triggers", "excludes", "input_types", "capability_requirements"):
            if not isinstance(skill[field], list):
                errors.append(f"{name}: {field} must be a list")

    if names != EXPECTED_SKILLS:
        missing = EXPECTED_SKILLS - names
        extra = names - EXPECTED_SKILLS
        if missing:
            errors.append(f"registry missing V1 skills: {', '.join(sorted(missing))}")
        if extra:
            errors.append(f"registry contains non-V1 skills: {', '.join(sorted(extra))}")

    return errors


if __name__ == "__main__":
    validation_errors = validate()
    if validation_errors:
        for error in validation_errors:
            print(f"ERROR: {error}")
        sys.exit(1)
    print("Skill registry validation passed.")
