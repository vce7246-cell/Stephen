"""Stephen banner 参考实现。去色后的基线输出见同目录 banner_golden.txt。

用法: pip install pyfiglet && python3 gen_banner_reference.py [--preview]
输出: banner_golden.txt（去色的标准答案，用于快照测试比对）
"""
import pathlib, sys
import pyfiglet

ROOT = pathlib.Path(__file__).resolve().parents[2]
NAME = "STEPHEN"
GAP = 3
STOPS = [(0x34, 0xE3, 0xB0), (0x3B, 0xA7, 0xFF), (0x7C, 0x5C, 0xFF)]  # Aurora

HALF = {("X", "X"): "█", ("X", "."): "▀", (".", "X"): "▄", (".", "."): " "}

def load_mark():
    px = [l.strip() for l in (ROOT / "assets/banner/mark.txt").read_text().splitlines() if l.strip()]
    return ["".join(HALF[(t, b)] for t, b in zip(px[r], px[r + 1])) for r in range(0, len(px), 2)]

def wordmark(font):
    return [l for l in pyfiglet.figlet_format(NAME, font=font, width=200).split("\n") if l.strip()]

def join(left, right):
    h = max(len(left), len(right))
    lw, rw = max(map(len, left)), max(map(len, right))
    def pad(block, w):
        off = (h - len(block)) // 2
        return [" " * w] * off + [b.ljust(w) for b in block] + [" " * w] * (h - len(block) - off)
    return [(a + " " * GAP + b).rstrip() for a, b in zip(pad(left, lw), pad(right, rw))]

def gradient(t):
    n = len(STOPS) - 1
    s = min(int(t * n), n - 1)
    lt = t * n - s
    a, b = STOPS[s], STOPS[s + 1]
    return tuple(round(a[i] + (b[i] - a[i]) * lt) for i in range(3))

def colorize(lines):
    w = max(len(l) for l in lines)
    out = []
    for l in lines:
        s = ""
        for i, ch in enumerate(l):
            s += ch if ch == " " else "\x1b[38;2;%d;%d;%dm%s" % (*gradient(i / (w - 1)), ch)
        out.append(s + "\x1b[0m")
    return out

if __name__ == "__main__":
    mark = load_mark()
    variants = {"full": join(mark, wordmark("ansi_shadow")), "compact": join(mark, wordmark("calvin_s"))}
    golden = []
    for k, v in variants.items():
        golden += [f"## {k} ({max(map(len, v))}x{len(v)})", *v, ""]
    golden += ["## minimal", ">_ Stephen v0.1.0", "", "## plain", "Stephen v0.1.0", ""]
    (pathlib.Path(__file__).parent / "banner_golden.txt").write_text("\n".join(golden), encoding="utf-8")
    if "--preview" in sys.argv:
        for k, v in variants.items():
            print(f"--- {k}"); print("\n".join(colorize(v)))
    print("accent (t=0.5) = #%02X%02X%02X" % gradient(0.5))
