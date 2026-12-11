import os
from pathlib import Path
import shutil
import subprocess

import pytest


pytestmark = pytest.mark.skipif(os.name != "posix" or not shutil.which("tmux"),
                                reason="requires Unix tmux")


@pytest.fixture
def capture(tmp_path):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    script = scripts / "snap.sh"
    shutil.copyfile(Path(__file__).resolve().parents[2] / "scripts/snap.sh", script)
    env = dict(os.environ, TMUX_TMPDIR=str(tmp_path), SNAP_WAIT="0")
    env.pop("OS", None)
    env.pop("TMUX", None)

    def run(command):
        return subprocess.run(["bash", str(script)], cwd=tmp_path, capture_output=True,
                              text=True, timeout=30, env=dict(env, SNAP_COMMAND=command))
    return run


def test_wait_for_visible_prompt_and_status(capture, tmp_path):
    result = capture("printf 'loading\\n'; sleep .3; printf '│ >   │\\n'; "
                     "sleep .3; printf 'default · main · ctx 0%% · $0.00\\n'; sleep 20")
    assert result.returncode == 0, result.stderr
    for width in (40, 60, 100, 160):
        frame = (tmp_path / "docs" / "snapshots" / f"{width}.txt").read_text()
        assert "│ > " in frame and "ctx 0%" in frame


def test_blank_pane_fails_without_replacing_baselines(capture, tmp_path):
    snapshots = tmp_path / "docs" / "snapshots"
    snapshots.mkdir(parents=True)
    for width in (40, 60, 100, 160):
        (snapshots / f"{width}.txt").write_text("original")
    result = capture("if [ \"$(tput cols)\" = 40 ]; then printf '│ >   │\\nctx 0%%\\n'; fi; sleep 20")
    assert result.returncode != 0 and "60 columns" in result.stderr
    assert all(path.read_text() == "original" for path in snapshots.iterdir())
