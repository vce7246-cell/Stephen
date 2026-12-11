"""Generate the checked-in Stephen banner art at build time."""

from __future__ import annotations

from pathlib import Path

import pyfiglet


ROOT = Path(__file__).resolve().parents[1]
MARK_PATH = ROOT / "assets" / "banner" / "mark.txt"
OUTPUT_PATH = ROOT / "stephen_tui" / "art_generated.py"
HALF = {("X", "X"): "█", ("X", "."): "▀", (".", "X"): "▄", (".", "."): " "}


def load_mark() -> list[str]:
    pixels = [line.strip() for line in MARK_PATH.read_text(encoding="utf-8").splitlines() if line.strip()]
    return ["".join(HALF[(top, bottom)] for top, bottom in zip(pixels[row], pixels[row + 1]))
            for row in range(0, len(pixels), 2)]


def wordmark(font: str) -> list[str]:
    return [line for line in pyfiglet.figlet_format("STEPHEN", font=font, width=200).splitlines()
            if line.strip()]


def join(left: list[str], right: list[str]) -> list[str]:
    height = max(len(left), len(right))
    left_width = max(map(len, left))
    right_width = max(map(len, right))

    def padded(block: list[str], width: int) -> list[str]:
        offset = (height - len(block)) // 2
        return ([" " * width] * offset
                + [line.ljust(width) for line in block]
                + [" " * width] * (height - len(block) - offset))

    return [(left_line + " " * 3 + right_line).rstrip()
            for left_line, right_line in zip(padded(left, left_width), padded(right, right_width))]


def main() -> None:
    variants = {
        "full": join(load_mark(), wordmark("ansi_shadow")),
        "compact": join(load_mark(), wordmark("calvin_s")),
    }
    lines = ["from __future__ import annotations", "", "ART = {"]
    for name, art in variants.items():
        lines.append(f"    {name!r}: {tuple(art)!r},")
    lines.extend(["}", ""])
    OUTPUT_PATH.write_text("\n".join(lines), encoding="utf-8")


if __name__ == "__main__":
    main()

