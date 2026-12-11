"""Abstract interface for the version control systems (VCS) Copier supports.

Copier relies on a VCS to fetch templates and to track subprojects. This module
defines the :class:`VCSBackend` protocol that every VCS integration must
implement, plus a lightweight registry used to discover the backend that
matches a given URL (for templates) or directory (for subprojects).

The concrete git implementation lives in :mod:`copier._vcs.git`. This module is
intentionally free of any VCS-specific logic so that other backends can be
plugged in without touching the rest of Copier.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import PurePosixPath
from typing import ClassVar, final

from packaging.version import Version

from .._types import OptBool, StrOrPath

__all__ = [
    "BACKENDS",
    "VCSBackend",
    "detect_backend_for_path",
    "get_backend",
    "register_backend",
]


class VCSBackend(ABC):
    """Interface that a version control system backend must implement.

    Every operation Copier needs from a VCS is expressed here in VCS-agnostic
    terms. Implementations (subclasses) provide the actual behavior. Methods
    that need to know *which* VCS is in use (e.g. to pick a backend that can
    check out a given ``ref``) call the class methods.

    Attributes:
        name:
            Short, stable identifier of the VCS (``"git"``). Must match the
            values allowed by :data:`copier._types.VCSTypes`.
    """

    name: ClassVar[str]

    @classmethod
    @final
    def registry_names(cls) -> tuple[str, ...]:
        """Return the names of all registered backends, in registration order."""
        return tuple(BACKENDS)

    # Availability -------------------------------------------------------

    @classmethod
    @abstractmethod
    def is_available(cls) -> bool:
        """Tell whether the underlying VCS command-line tool is installed."""

    # URL handling (template sources) ------------------------------------

    @classmethod
    @abstractmethod
    def get_repo(cls, url: str) -> str | None:
        """Normalize `url` into a VCS-parseable repository URL.

        Args:
            url: User-provided template location, possibly a shortcut.

        Returns:
            The normalized URL, or `None` if `url` is not a repository this
            backend can handle.
        """

    @classmethod
    @abstractmethod
    def get_latest_tag(cls, url: str, use_prereleases: OptBool = False) -> str:
        """Return the latest PEP 440 version tag of the repo at `url`.

        Args:
            url: VCS-parseable repository URL, as returned by :meth:`get_repo`.
            use_prereleases: Whether prerelease tags are eligible.

        Returns:
            The latest tag, or `"HEAD"` if none is found.
        """

    @classmethod
    @abstractmethod
    def clone(cls, url: str, ref: str = "HEAD", location: str | None = None) -> str:
        """Check out the repository at `url` into a local directory.

        Args:
            url: VCS-parseable repository URL, as returned by :meth:`get_repo`.
            ref: The reference to check out.
            location: Pre-allocated empty directory to clone into. When `None`,
                a new temporary directory is created.

        Returns:
            The path to the checked-out working copy.
        """

    # Local repository inspection ---------------------------------------

    @classmethod
    @abstractmethod
    def is_in_repo(cls, path: StrOrPath) -> bool:
        """Tell whether `path` lies inside a repository of this VCS."""

    @abstractmethod
    def commit(self, path: StrOrPath) -> str | None:
        """Return a descriptive commit identifier of the repo at `path`."""

    @abstractmethod
    def commit_hash(self, path: StrOrPath) -> str | None:
        """Return the full commit hash of the repo at `path`."""

    @abstractmethod
    def version(self, path: StrOrPath) -> Version | None:
        """Return the PEP 440 version of the repo at `path`."""

    @abstractmethod
    def index_modes(self, path: StrOrPath) -> Mapping[PurePosixPath, int]:
        """Return tracked file modes, keyed by POSIX path relative to `path`."""

    @abstractmethod
    def is_dirty(self, path: StrOrPath) -> bool:
        """Tell whether the repository at `path` has uncommitted changes."""

    # Update support (durable) ------------------------------------------

    @abstractmethod
    def capture_snapshot(self, path: StrOrPath) -> str:
        """Capture the current state of the working tree of the repo at `path`.

        The snapshot is an opaque identifier understood by this backend only.

        Args:
            path: Working directory of the repository.

        Returns:
            An opaque snapshot identifier.
        """

    @abstractmethod
    def is_file_tracked(self, path: StrOrPath, relpath: str) -> bool:
        """Tell whether `relpath` is tracked by the repo at `path`."""

    @abstractmethod
    def sync_executable_bit(
        self, path: StrOrPath, relpath: str, executable: bool
    ) -> None:
        """Record an executable-bit change for `relpath` in the repo at `path`.

        Args:
            path: Working directory of the repository.
            relpath: Path of the file, relative to `path`.
            executable: Whether the file should be executable.
        """


# Registry -----------------------------------------------------------------

BACKENDS: dict[str, type[VCSBackend]] = {}
"""Mapping of VCS name to backend class, populated via :func:`register_backend`."""


def register_backend(backend: type[VCSBackend]) -> type[VCSBackend]:
    """Register `backend` so it can be discovered by name or detection.

    Returns:
        `backend`, so this can be used as a class decorator.
    """
    BACKENDS[backend.name] = backend
    return backend


def get_backend(name: str) -> type[VCSBackend] | None:
    """Return the backend registered under `name`, or `None`."""
    return BACKENDS.get(name)


def detect_backend_for_path(path: StrOrPath) -> type[VCSBackend] | None:
    """Return the backend whose repository contains `path`, if any.

    Backends are probed in registration order; the first one that reports
    `path` as being inside one of its repositories wins.
    """
    for backend in BACKENDS.values():
        if backend.is_available() and backend.is_in_repo(path):
            return backend
    return None


# Register the built-in backends. Native subclasses are imported here, at the
# bottom, because they import this module.
# isort: off
from . import git as _git  # noqa: E402,F401  (registers the git backend)
from . import hg as _hg  # noqa: E402,F401  (registers the Mercurial backend)

# isort: on
