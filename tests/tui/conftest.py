"""Keep CLI and subprocess tests away from the operator's configured session."""

import pytest


@pytest.fixture(autouse=True)
def isolated_stephen_home(tmp_path_factory, monkeypatch):
    home = str(tmp_path_factory.mktemp("stephen-home"))
    monkeypatch.setenv("HOME", home)
    monkeypatch.setenv("USERPROFILE", home)
