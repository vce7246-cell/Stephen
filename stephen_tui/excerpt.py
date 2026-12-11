"""Session-local source ranges for the ordinary reply history."""

import re


class HistoryExcerpt:
    budget = 1000

    def __init__(self):
        self.ranges: dict[str, tuple[int, int]] = {}

    def select(self, messages: list[tuple[str, str]], keyword: str) -> tuple[int, int]:
        if not messages:
            raise ValueError("没有可摘录的近期问答。")
        keyword = keyword.strip()
        if len(keyword) > self.budget:
            raise ValueError("检索词超过摘录预算。")
        pattern = re.compile(re.escape(keyword), re.IGNORECASE) if keyword else None
        ranges = {key: (0, 0) for key, _ in messages}
        remaining = self.budget
        # Reserve a literal match in each matching message before adding context.
        if pattern:
            for key, text in reversed(messages):
                match = pattern.search(text)
                if match and len(keyword) <= remaining:
                    ranges[key] = match.span()
                    remaining -= len(keyword)
            if remaining == self.budget:
                raise ValueError("近期问答中没有匹配的原文，保留当前上下文。")

        for key, text in reversed(messages):
            start, end = ranges[key]
            after = min(remaining, len(text) - end)
            before = min(remaining - after, start)
            ranges[key] = (start - before, end + after)
            remaining -= before + after
        self.ranges = ranges
        return sum(len(text) for _, text in messages), self.budget - remaining

    def text(self, key: str, original: str) -> str:
        if key not in self.ranges:
            return original
        start, end = self.ranges[key]
        return original[start:end]
