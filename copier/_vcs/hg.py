"""Mercurial backend for :mod:`copier._vcs`.

Mercurial is driven through its command-line interface via `subprocess` (through
Plumbum, like the Git backend). Commands that Copier needs to parse are invoked
with `-T json` where possible, which yields structured output instead of text
that would have to be scraped.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory, mkdtemp
from typing import Any, final

from packaging import version
from packaging.version import Version
from plumbum import CommandNotFound, ProcessExecutionError, colors, local
from plumbum.commands.base import BaseCommand

from .._types import OptBool, OptStrOrPath, StrOrPath
from ._version import hg_version
from .base import VCSBackend, register_backend

__all__ = ["HgBackend"]

CLONE_PREFIX = f"{__name__}.clone."


class _PathStr(str):
    """A string that represents a path."""


def get_hg(context_dir: OptStrOrPath = None) -> BaseCommand:
    """Get the `hg` command, or fail if it is not available."""
    command: BaseCommand = local["hg"]
    if context_dir:
        command = command["--cwd", str(context_dir)]
    return command


def is_hg_available() -> bool:
    """Tell whether `hg` is available in the system."""
    for exe in ("hg", "hg.exe"):
        try:
            local.which(exe)
        except CommandNotFound:
            continue
        else:
            return True
    return False


def _run_json(args: list[str], context_dir: OptStrOrPath = None) -> Any:
    """Run `hg` with JSON output and return the decoded result.

    The `-T json` template option must follow the subcommand, hence it is
    inserted right after `args[0]`.
    """
    command, *rest = args
    out = get_hg(context_dir)(command, "-T", "json", *rest)
    if not out.strip():
        return []
    return json.loads(out)


def _strip_hg_prefix(url: str) -> str:
    """Remove the optional `hg+` prefix used to force the Mercurial backend."""
    return url.removeprefix("hg+")


def get_repo(url: str) -> str | None:
    """Return a Mercurial-parseable URL, or `None` if `url` is not one.

    Mercurial repository URLs have no distinctive suffix (unlike Git's
    `.git`), so detection relies on explicit markers: the `hg+` prefix, the
    `ssh://hg@` prefix, or a local directory holding a `.hg` directory.
    """
    if url.startswith("hg+"):
        return url[3:]
    if url.startswith("ssh://hg@"):
        return url
    with suppress(OSError):
        path = Path(url).expanduser()
        if (path / ".hg").is_dir():
            return _PathStr(path.as_posix())
    return None


def valid_version(version_: str) -> bool:
    """Tell if a string is a valid [PEP 440][] version specifier.

    [PEP 440]: https://peps.python.org/pep-0440/
    """
    try:
        version.parse(version_)
    except version.InvalidVersion:
        return False
    return True


def _repository_tags(repo: StrOrPath) -> list[str]:
    """List the tag names of the local Mercurial repository at `repo`."""
    tags = _run_json(["tags"], context_dir=repo)
    return [tag["tag"] for tag in tags if tag.get("tag") != "tip"]


def get_latest_tag(url: str, use_prereleases: OptBool = False) -> str:
    """Get the latest Mercurial tag, sorted by PEP 440.

    Mercurial cannot list a remote repository's tags without a local clone,
    so this performs a lightweight, update-less clone.

    Args:
        url: Mercurial-parseable URL of the repo.
        use_prereleases: If `False`, skip prerelease tags.

    Returns:
        The latest tag, or `HEAD` if no valid tags are found.
    """
    url = _strip_hg_prefix(url)
    with TemporaryDirectory(prefix=CLONE_PREFIX) as tmp:
        repo = Path(tmp) / "repo"
        _clone_repository(url, repo, ref=None)
        all_tags = _repository_tags(repo)
    all_tags = [tag for tag in all_tags if valid_version(tag)]
    if not use_prereleases:
        all_tags = [tag for tag in all_tags if not version.parse(tag).is_prerelease]
    sorted_tags = sorted(all_tags, key=version.parse, reverse=True)
    try:
        return str(sorted_tags[0])
    except IndexError:
        print(
            colors.warn | "No Mercurial tags found in template; using tip as ref",
            file=sys.stderr,
        )
        return "HEAD"


def _clone_repository(url: str, dest: Path, ref: str | None) -> None:
    """Clone `url` into `dest`, optionally updating to `ref`.

    `dest` must not exist yet; `hg clone` creates it.
    """
    args = ["clone"]
    if ref is not None:
        args.extend(["-u", ref])
    else:
        args.append("-U")
    get_hg()(*args, "--", url, str(dest))


def clone(url: str, ref: str = "HEAD", location: str | None = None) -> str:
    """Clone a Mercurial repository into `location`.

    Args:
        url: Mercurial-parseable URL of the repo.
        ref: Reference to check out. `HEAD` means the repository tip.
        location: Pre-allocated empty directory to clone into. When `None`, a
            new temporary directory is created.

    Returns:
        The path to the checked-out working copy.
    """
    url = _strip_hg_prefix(url)
    if location is None:
        location = mkdtemp(prefix=CLONE_PREFIX)
    target = Path(location)
    # `hg clone` refuses to clone into an existing directory, even an empty
    # one, so remove the pre-allocated placeholder and let `hg clone` create it.
    if target.exists():
        target.rmdir()
    _clone_repository(url, target, ref="tip" if ref == "HEAD" else ref)
    return location


@final
@register_backend
class HgBackend(VCSBackend):
    """Mercurial implementation of the backend interface.

    Only the template-fetching and inspection operations are implemented.
    Updating a subproject is not supported for Mercurial yet.
    """

    name = "hg"

    @classmethod
    def is_available(cls) -> bool:
        return is_hg_available()

    @classmethod
    def get_repo(cls, url: str) -> str | None:
        return get_repo(url)

    @classmethod
    def get_latest_tag(cls, url: str, use_prereleases: OptBool = False) -> str:
        return get_latest_tag(url, use_prereleases)

    @classmethod
    def clone(cls, url: str, ref: str = "HEAD", location: str | None = None) -> str:
        return clone(url, ref, location)

    @classmethod
    def is_in_repo(cls, path: StrOrPath) -> bool:
        try:
            get_hg(path)("root")
        except (OSError, ProcessExecutionError):
            return False
        return True

    def commit(self, path: StrOrPath) -> str | None:
        parents = self._identify(path).get("parents") or []
        return parents[0][:12] if parents else None

    def commit_hash(self, path: StrOrPath) -> str | None:
        parents = self._identify(path).get("parents") or []
        return parents[0] if parents else None

    def version(self, path: StrOrPath) -> Version | None:
        return hg_version(path, self.commit(path))

    def index_modes(self, path: StrOrPath) -> Mapping[PurePosixPath, int]:
        try:
            raw = get_hg(path)("manifest", "-v")
        except (OSError, ProcessExecutionError):
            return {}
        modes: dict[PurePosixPath, int] = {}
        for line in raw.splitlines():
            # Format: "<mode><spaces><path>"; with `-v`, an executable file
            # gets an extra `*` flag between the mode and the path. The path
            # may itself contain spaces, so split only on the first run of
            # whitespace and drop the optional flag.
            mode_str, sep, file_path = line.partition(" ")
            if not sep:
                continue
            file_path = file_path.lstrip()
            file_path = file_path.removeprefix("* ")
            with suppress(ValueError):
                modes[PurePosixPath(file_path)] = int(mode_str, 8)
        return modes

    def is_dirty(self, path: StrOrPath) -> bool:
        try:
            return bool(self._identify(path).get("dirty"))
        except (OSError, ProcessExecutionError):
            return False

    def capture_snapshot(self, path: StrOrPath) -> str:
        raise NotImplementedError("Updating Mercurial subprojects is not supported.")

    def is_file_tracked(self, path: StrOrPath, relpath: str) -> bool:
        raise NotImplementedError("Updating Mercurial subprojects is not supported.")

    def sync_executable_bit(
        self, path: StrOrPath, relpath: str, executable: bool
    ) -> None:
        # Mercurial records the executable bit in its own metadata, and the
        # usual `chmod` already makes the change visible to it. Unlike Git's
        # `core.fileMode=false` special case, nothing extra is required, so
        # the arguments are intentionally unused.
        del path, relpath, executable

    def _identify(self, path: StrOrPath) -> dict[str, Any]:
        ident: dict[str, Any] = _run_json(["id"], context_dir=path)[0]
        return ident
