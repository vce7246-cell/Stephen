"""The owner's reviewed scope for a daily project Task."""

from dataclasses import dataclass
from pathlib import Path
import re
import tomllib

from runtime.router.task_execution import _git, _relative
from runtime.scope.files import _no_redirect


@dataclass(frozen=True)
class TaskScope:
    goal_id: str
    base: str
    files: tuple[str, ...]
    tests: tuple[str, ...]
    timeout: int


def _names(table, key):
    values = table.get(key)
    if (not isinstance(values, list) or not values
            or not all(isinstance(name, str) and name and name.isprintable() for name in values)
            or len(set(values)) != len(values)):
        raise ValueError(f"任务配置 {key} 需要一组明确且不重复的名称。")
    return tuple(values)


def load_task_scope(project_id: str, root: Path) -> TaskScope:
    # Only the user's configuration can authorize host-side test modules.
    path = Path.home() / ".stephen" / "config.toml"
    try:
        _no_redirect(path)
        with path.open("rb") as stream:
            table = tomllib.load(stream)["task"]["scope"]
    except (OSError, KeyError, TypeError, tomllib.TOMLDecodeError) as exc:
        raise ValueError("请先在用户配置中设置当前项目的 [task.scope] 执行范围。") from exc
    if not isinstance(table, dict) or table.get("project_id") != project_id:
        raise ValueError("当前项目与用户配置的执行范围不符。")
    goal, base, timeout = (table.get(key) for key in ("goal_id", "base", "timeout"))
    if not isinstance(goal, str) or not re.fullmatch(r"[0-9a-f]{32}", goal):
        raise ValueError("任务配置缺少有效的所属目标。")
    if (not isinstance(base, str) or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", base)
            or base != _git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()):
        raise ValueError("项目版本与已审核测试的版本不一致，请复核执行范围。")
    if type(timeout) is not int or not 1 <= timeout <= 1800:
        raise ValueError("单次执行时限必须在 1 至 1800 秒之间。")
    files, tests = _names(table, "files"), _names(table, "tests")
    for filename in files:
        _relative(filename)
    # Use committed Python modules as unittest selectors. A test used to judge
    # this change cannot itself be writable in the same execution.
    tracked = set(_git(root, "ls-tree", "-r", "--name-only", "-z", base).decode("utf-8").split("\0"))
    writable = {name.casefold() for name in files}
    for selector in tests:
        if not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", selector, re.ASCII):
            raise ValueError("独立测试必须是已审核的 unittest 模块。")
        filename = selector.replace(".", "/") + ".py"
        if filename not in tracked or filename.casefold() in writable:
            raise ValueError("独立测试必须存在于已审核提交，且位于本次允许修改的文件之外。")
    return TaskScope(goal, base, files, tests, timeout)
