"""VCS-agnostic version computation for repository working copies."""

from __future__ import annotations

import re

import dunamai
import packaging.version
from packaging.version import Version
from plumbum.machines import local

from .._types import StrOrPath


def _dunamai_version(version: dunamai.Version) -> Version:
    """Turn a dunamai version into a Copier PEP 440 version tag."""
    distance, version_commit = version.distance, version.commit
    # Dunamai folds the commit distance into the version number
    # (e.g. `.dev<N + distance>`), which doesn't preserve the order
    # of tags. Serialize the tag only and keep the distance in the
    # local version label, which sorts right after the tag's version
    # and before any later tag's.
    version.distance = 0
    tag_version = version.serialize(style=dunamai.Style.Pep440)
    return Version(
        f"{tag_version}+{distance}.g{version_commit}" if distance else tag_version
    )


def _parse_from_commit(commit: str) -> Version | None:
    """Fallback when dunamai cannot derive the version: interpret the commit."""
    # A fully descriptive commit can be easily detected converted into a
    # PEP440 version, because it has the format "<tag>-<count>-g<hash>"
    if re.match(r"^.+-\d+-g\w+$", commit):
        base, count, git_hash = commit.rsplit("-", 2)
        return Version(f"{base}+{count}.{git_hash}")
    # If we get here, the commit string is a tag
    try:
        return Version(commit)
    except packaging.version.InvalidVersion:
        # appears to not be a version
        return None


def git_version(path: StrOrPath, commit: str | None) -> Version | None:
    """Compute the PEP 440 version of the git working copy at `path`.

    Args:
        path: Working directory of the git repository.
        commit: The template's descriptive commit, as returned by
            :meth:`GitBackend.commit`.

    Returns:
        The version, or `None` if `commit` does not describe a version.
    """
    if not commit:
        return None
    try:
        # Leverage dunamai by default; usually it gets best results.
        # `dunamai.Version.from_git` needs `Pattern.DefaultUnprefixed`
        # to be PEP440 compliant on version reading
        with local.cwd(path):
            version = dunamai.Version.from_git(
                pattern=dunamai.Pattern.DefaultUnprefixed
            )
        return _dunamai_version(version)
    except ValueError:
        return _parse_from_commit(commit)


def hg_version(path: StrOrPath, commit: str | None) -> Version | None:
    """Compute the PEP 440 version of the Mercurial working copy at `path`.

    Like :func:`git_version`, but reads Mercurial metadata. This also works on
    an exported archive holding a `.hg_archival.txt` file.

    Args:
        path: Working directory of the Mercurial repository or archive.
        commit: The template's descriptive commit, as returned by
            :meth:`HgBackend.commit`.

    Returns:
        The version, or `None` if no version can be derived.
    """
    if not commit:
        return None
    try:
        with local.cwd(path):
            version = dunamai.Version.from_any_vcs(
                pattern=dunamai.Pattern.DefaultUnprefixed
            )
        return _dunamai_version(version)
    except (ValueError, RuntimeError):
        return _parse_from_commit(commit)
