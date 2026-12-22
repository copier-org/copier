"""Facade over the registered VCS backends.

This module re-exports the git operations that other modules historically
imported from ``copier._vcs`` and dispatches them through the backend registry,
so callers can stay VCS-agnostic where it matters (template and subproject
inspection). The git backend remains the default whenever no VCS is specified.
"""

from __future__ import annotations

from ._version import git_version
from .base import BACKENDS, VCSBackend, detect_backend_for_path, get_backend
from .git import (
    ALIASES,
    CACHE_DIR_ENV_VAR,
    CLONE_PREFIX,
    GIT_POSTFIX,
    GIT_PREFIX,
    _get_mirror_path,
    _is_remote,
    clone,
    get_git,
    get_git_object_format,
    get_git_repo_error,
    get_git_version,
    get_latest_tag,
    get_repo,
    git_index_modes,
    is_git_available,
    is_git_bundle,
    is_git_repo_root,
    is_git_shallow_repo,
    is_in_git_repo,
    valid_version,
)

__all__ = [
    "ALIASES",
    "BACKENDS",
    "CACHE_DIR_ENV_VAR",
    "CLONE_PREFIX",
    "GIT_POSTFIX",
    "GIT_PREFIX",
    "VCSBackend",
    "_get_mirror_path",
    "_is_remote",
    "backend_for",
    "clone",
    "detect_backend_for_path",
    "get_backend",
    "get_git",
    "get_git_object_format",
    "get_git_repo_error",
    "get_git_version",
    "get_latest_tag",
    "get_repo",
    "git_index_modes",
    "git_version",
    "is_git_available",
    "is_git_bundle",
    "is_git_repo_root",
    "is_git_shallow_repo",
    "is_in_git_repo",
    "valid_version",
]


def backend_for(vcs: str | None) -> VCSBackend:
    """Return a backend instance for `vcs` name.

    Args:
        vcs: A registered VCS name (``"git"``). When `None`, defaults to git.

    Returns:
        A fresh backend instance for that VCS.

    Raises:
        LookupError: If `vcs` is not a registered backend.
    """
    backend_cls = get_backend(vcs or "git")
    if backend_cls is None:
        raise LookupError(f"Unsupported VCS: {vcs!r}")
    return backend_cls()
