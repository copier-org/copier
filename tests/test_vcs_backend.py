"""Tests for the VCS backend abstraction and registry."""

from __future__ import annotations

from pathlib import Path

import pytest

from copier._subproject import Subproject
from copier._template import Template
from copier._vcs import BACKENDS, backend_for, detect_backend_for_path
from copier._vcs.base import VCSBackend
from copier._vcs.git import GitBackend

from .helpers import build_file_tree, git_save


def test_git_backend_is_registered() -> None:
    assert BACKENDS["git"] is GitBackend


def test_backend_for_returns_instance() -> None:
    assert isinstance(backend_for("git"), GitBackend)


def test_backend_for_defaults_to_git() -> None:
    assert isinstance(backend_for(None), GitBackend)


def test_backend_for_rejects_unknown_vcs() -> None:
    with pytest.raises(LookupError):
        backend_for("nonexistent")


def test_template_vcs_detects_git(tmp_path: Path) -> None:
    build_file_tree({tmp_path / "copier.yml": "a: 1\n"})
    git_save(tmp_path)
    assert Template(url=str(tmp_path)).vcs == "git"


def test_template_vcs_is_none_for_plain_directory(tmp_path: Path) -> None:
    build_file_tree({tmp_path / "copier.yml": "a: 1\n"})
    assert Template(url=str(tmp_path)).vcs is None


def test_subproject_vcs_detects_git(tmp_path: Path) -> None:
    build_file_tree({tmp_path / "file.txt": "content\n"})
    git_save(tmp_path)
    assert Subproject(local_abspath=tmp_path).vcs == "git"


def test_subproject_vcs_is_none_for_plain_directory(tmp_path: Path) -> None:
    build_file_tree({tmp_path / "file.txt": "content\n"})
    assert Subproject(local_abspath=tmp_path).vcs is None


def test_detect_backend_for_path_in_git_repo(tmp_path: Path) -> None:
    build_file_tree({tmp_path / "file.txt": "content\n"})
    git_save(tmp_path)
    assert detect_backend_for_path(tmp_path) is GitBackend


def test_detect_backend_for_path_outside_any_repo(tmp_path: Path) -> None:
    build_file_tree({tmp_path / "file.txt": "content\n"})
    assert detect_backend_for_path(tmp_path) is None


def test_registry_names_lists_registered_backends() -> None:
    assert "git" in VCSBackend.registry_names()
