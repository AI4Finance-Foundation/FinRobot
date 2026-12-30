"""Filesystem boundary checks for the LLM-facing coding tools."""

import importlib.util
from pathlib import Path

import pytest


CODING_PATH = Path(__file__).resolve().parents[1] / "finrobot" / "functional" / "coding.py"
_spec = importlib.util.spec_from_file_location("finrobot_coding_under_test", CODING_PATH)
coding = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(coding)


def test_create_and_read_file_inside_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(coding, "default_path", str(tmp_path / "coding"))

    result = coding.CodingUtils.create_file_with_code("nested/example.py", "x = 1")

    assert result == "File created successfully"
    assert coding.CodingUtils.see_file("nested/example.py") == "1:x = 1"


@pytest.mark.parametrize("filename", ["../escape.py", "/tmp/escape.py"])
def test_create_rejects_paths_outside_workspace(tmp_path, monkeypatch, filename):
    workspace = tmp_path / "coding"
    monkeypatch.setattr(coding, "default_path", str(workspace))

    with pytest.raises(ValueError, match="relative|escapes"):
        coding.CodingUtils.create_file_with_code(filename, "pwned = True")

    assert not (tmp_path / "escape.py").exists()


def test_existing_symlink_cannot_escape_workspace(tmp_path, monkeypatch):
    workspace = tmp_path / "coding"
    workspace.mkdir()
    outside = tmp_path / "outside.py"
    outside.write_text("original\n", encoding="utf-8")
    (workspace / "link.py").symlink_to(outside)
    monkeypatch.setattr(coding, "default_path", str(workspace))

    with pytest.raises(ValueError, match="escapes"):
        coding.CodingUtils.modify_code("link.py", 1, 1, "changed")

    assert outside.read_text(encoding="utf-8") == "original\n"
