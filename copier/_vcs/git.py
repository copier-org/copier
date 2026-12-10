"""Git backend for :mod:`copier._vcs`."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from contextlib import suppress
from hashlib import sha256
from pathlib import Path, PurePosixPath
from shutil import rmtree
from tempfile import TemporaryDirectory, mkdtemp
from typing import final
from urllib.parse import urlsplit, urlunsplit
from warnings import warn

from packaging import version
from packaging.version import Version
from platformdirs import user_cache_dir
from plumbum import TF, CommandNotFound, ProcessExecutionError, colors, local
from plumbum.commands.base import BaseCommand

from .._tools import handle_remove_readonly, split_nul
from .._types import OptBool, OptStrOrPath, StrOrPath
from ..errors import DirtyLocalWarning, ShallowCloneWarning
from .base import VCSBackend, register_backend

__all__ = ["GitBackend"]

GIT_USER_NAME = "Copier"
GIT_USER_EMAIL = "copier@copier"

CLONE_PREFIX = f"{__name__}.clone."

# Environment variable to override the on-disk location of the git mirror cache.
CACHE_DIR_ENV_VAR = "COPIER_CACHE_DIR"


class _PathStr(str):
    """A string that represents a path."""


def get_git(context_dir: OptStrOrPath = None) -> BaseCommand:
    """Gets `git` command, or fails if it's not available."""
    command = local["git"].with_env(
        GIT_AUTHOR_NAME=GIT_USER_NAME,
        GIT_AUTHOR_EMAIL=GIT_USER_EMAIL,
        GIT_COMMITTER_NAME=GIT_USER_NAME,
        GIT_COMMITTER_EMAIL=GIT_USER_EMAIL,
    )
    # Disable automatic maintenance and garbage collection for any of our `git`
    # commands to avoid side effects that may lead to race conditions.
    # https://github.com/copier-org/copier/issues/2900.
    command = command["-c", "maintenance.auto=false", "-c", "gc.auto=0"]
    if context_dir:
        command = command["-C", str(context_dir)]
    return command


def get_git_version() -> Version:
    """Get the installed git version."""
    git = get_git()

    return Version(re.findall(r"\d+\.\d+(?:\.\d+)?", git("version"))[0])


def get_git_object_format(path: StrOrPath) -> str:
    """Get the object format (hash algorithm) of a Git repository.

    Args:
        path: A path inside the Git repository.

    Returns:
        The object format, `sha1` or `sha256`.
    """
    git = get_git(path)
    # Repositories without the `extensions.objectFormat` setting use SHA-1, and
    # reading the setting works with Git versions older than SHA-256 support.
    object_format = git("config", "extensions.objectFormat", retcode=None).strip()
    return object_format.lower() or "sha1"


def is_git_available() -> bool:
    """Indicate if `git` is available in the system."""
    git_path: str | None = None
    for exe in ("git", "git.exe"):
        try:
            git_path = local.which(exe)
        except CommandNotFound:
            continue
        else:
            break
    return git_path is not None


GIT_PREFIX = ("git@", "git://", "git+", "https://github.com/", "https://gitlab.com/")
GIT_POSTFIX = ".git"
ALIASES = {"gh:": "https://github.com", "gl:": "https://gitlab.com"}
REPLACEMENTS = [
    pattern
    for alias, replacement in ALIASES.items()
    for pattern in [
        (re.compile(rf"^{alias}/?(.*\.git)$"), rf"{replacement}/\1"),
        (re.compile(rf"^{alias}/?(.*)$"), rf"{replacement}/\1.git"),
    ]
]


def is_git_repo_root(path: StrOrPath) -> bool:
    """Indicate if a given path is a git repo root directory."""
    try:
        return (
            Path(get_git(path)("rev-parse", "--show-toplevel").strip()).resolve()
            == Path(path).resolve()
        )
    except (OSError, ProcessExecutionError):
        return False


def is_in_git_repo(path: StrOrPath) -> bool:
    """Indicate if a given path is in a git repo directory."""
    try:
        get_git(path)("rev-parse", "--show-toplevel")
        return True
    except (OSError, ProcessExecutionError):
        return False


def get_git_repo_error(path: StrOrPath) -> str:
    """Get the reason why Git does not see a path as inside a Git repository.

    Args:
        path: The path to check.

    Returns:
        The error reported by Git if it fails to detect a repository, or an
        empty string if Git succeeds or cannot run.
    """
    try:
        retcode, _, stderr = get_git(path)["rev-parse", "--show-toplevel"].run(
            retcode=None
        )
    except OSError:
        return ""
    return stderr.strip() if retcode else ""


def is_git_shallow_repo(path: StrOrPath) -> bool:
    """Indicate if a given path is a git shallow repo directory."""
    try:
        return get_git(path)("rev-parse", "--is-shallow-repository").strip() == "true"
    except (OSError, ProcessExecutionError):
        return False


def is_git_bundle(path: Path) -> bool:
    """Indicate if a path is a valid git bundle."""
    with suppress(OSError):
        path = path.resolve()
    with (
        TemporaryDirectory(prefix=f"{__name__}.is_git_bundle.") as dirname,
        local.cwd(dirname),
    ):
        get_git()("init")
        return bool(get_git()["bundle", "verify", "--", path] & TF)


def get_repo(url: str) -> str | None:
    """Transform `url` into a git-parseable origin URL.

    Args:
        url:
            Valid examples:

            - gh:copier-org/copier
            - gl:copier-org/copier
            - git@github.com:copier-org/copier.git
            - git+https://mywebsiteisagitrepo.example.com/
            - /local/path/to/git/repo
            - /local/path/to/git/bundle/file.bundle
            - ~/path/to/git/repo
            - ~/path/to/git/repo.bundle
    """
    for pattern, replacement in REPLACEMENTS:
        url = re.sub(pattern, replacement, url)

    if url.endswith(GIT_POSTFIX) or url.startswith(GIT_PREFIX):
        if url.startswith("git+"):
            return url[4:]
        if url.startswith("https://") and not url.endswith(GIT_POSTFIX):
            return f"{url}{GIT_POSTFIX}"
        return url

    url_path = Path(url)
    if url.startswith("~"):
        url_path = url_path.expanduser()

    if is_git_repo_root(url_path) or is_git_bundle(url_path):
        return _PathStr(url_path.as_posix())

    return None


def get_latest_tag(url: str, use_prereleases: OptBool = False) -> str:
    """Get latest git tag, sorted by PEP 440.

    Args:
        url:
            Git-parseable URL of the repo. As returned by
            [get_repo][copier.vcs.get_repo].
        use_prereleases:
            If `False`, skip prerelease git tags.

    Returns:
        The latest git tag, or `HEAD` if no valid tags are found.
    """
    # For local Git repos, `git ls-remote` requires an absolute path to work correctly,
    # it behaves unexpectedly with some relative paths, especially with parent path
    # traversal.
    #
    # See:
    # - https://github.com/copier-org/copier/issues/2589
    # - https://stackoverflow.com/q/59981939
    if isinstance(url, _PathStr):
        url = Path(url).resolve().as_posix()
    git = get_git()
    # Point `GIT_DIR` at the null device, which is not a repository, so that no
    # enclosing repository is discovered and its `.git/config` settings (such as
    # `http.<url>.extraheader` persisted by `actions/checkout`) do not interfere
    # with remote authentication.
    #
    # See: https://github.com/copier-org/copier/issues/2559
    ls_remote = git.with_env(GIT_DIR=os.devnull)(
        "ls-remote", "--tags", "--refs", "--", url
    )
    all_tags = (
        tag.split("\t", 1)[1].removeprefix("refs/tags/")
        for tag in ls_remote.splitlines()
    )
    all_tags = (tag for tag in all_tags if valid_version(tag))
    if not use_prereleases:
        all_tags = (tag for tag in all_tags if not version.parse(tag).is_prerelease)
    sorted_tags = sorted(all_tags, key=version.parse, reverse=True)
    try:
        return str(sorted_tags[0])
    except IndexError:
        print(
            colors.warn | "No git tags found in template; using HEAD as ref",
            file=sys.stderr,
        )
        return "HEAD"


def _get_cache_dir() -> Path:
    """Get the directory where cached git mirrors are stored.

    Defaults to a per-user cache directory (via `platformdirs`), but can be
    overridden with the `COPIER_CACHE_DIR` environment variable.
    """
    override = os.environ.get(CACHE_DIR_ENV_VAR)
    if override:
        return Path(override)
    return Path(user_cache_dir("copier", appauthor=False)) / "git"


def _strip_credentials(url: str) -> str:
    """Remove any embedded `user:password@` credentials from `url`.

    Used to build the cache key so that the same repository accessed with
    different credentials maps to a single mirror, and so secrets never
    influence the cache layout.
    """
    parts = urlsplit(url)
    if parts.netloc and "@" in parts.netloc:
        netloc = parts.netloc.rsplit("@", 1)[1]
        return urlunsplit(parts._replace(netloc=netloc))
    return url


def _get_mirror_path(url: str) -> Path:
    """Compute the deterministic on-disk location of the mirror for `url`."""
    digest = sha256(_strip_credentials(url).encode("utf-8")).hexdigest()
    return _get_cache_dir() / f"{digest}.git"


def _is_remote(url: str) -> bool:
    """Tell whether `url` points to a remote repository worth caching.

    Local repositories (existing directories or bundle files, as well as
    paths marked with [_PathStr][]) keep their original clone behavior, which
    preserves features like including dirty changes.
    """
    if isinstance(url, _PathStr):
        return False
    try:
        if Path(url).exists():
            return False
    except OSError:
        pass
    return True


def _force_rmtree(path: Path) -> None:
    """Remove `path`, coping with git's read-only files (e.g. on Windows)."""
    if sys.version_info >= (3, 12):
        rmtree(path, onexc=handle_remove_readonly)
    else:
        rmtree(path, onerror=handle_remove_readonly)


def _is_valid_mirror(mirror: Path) -> bool:
    """Tell whether `mirror` is a usable bare git repository.

    Guards against partial or corrupt cache entries (e.g. left behind by an
    interrupted clone or a failed deletion) that would otherwise be mistaken
    for a healthy mirror.
    """
    if not (mirror / "objects").is_dir():
        return False
    try:
        out = (
            get_git()
            .with_env(GIT_DIR=str(mirror))("rev-parse", "--is-bare-repository")
            .strip()
        )
    except (OSError, ProcessExecutionError):
        return False
    return out == "true"


def _get_or_create_mirror(url: str) -> Path:
    """Get a cached `--mirror` clone of `url`, creating or refreshing it.

    On first use the remote is mirror-cloned into the cache. On subsequent
    uses the existing mirror is refreshed via `git remote update` and stale
    worktree registrations are pruned, so no full re-download is needed. A
    corrupt or partial cache entry is discarded and re-created.
    """
    git = get_git()
    mirror = _get_mirror_path(url)
    if _is_valid_mirror(mirror):
        git_with_mirror = git.with_env(GIT_DIR=str(mirror))
        # Refreshing the existing mirror. Use `--git-dir` explicitly when
        # operating on the bare repository so this works even when Git is
        # configured with `safe.bareRepository=explicit`.
        git_with_mirror("remote", "update", "--prune")
        # Dropping registrations for worktrees whose directories were already
        # removed by the cleanup step (from `Template._cleanup`).
        git_with_mirror("worktree", "prune")
    else:
        # Discarding any corrupt/partial remnant before recreating.
        if mirror.exists():
            _force_rmtree(mirror)

        # Creating the mirror atomically: clone into a staging directory, then
        # move it into place. If a concurrent Copier process created the
        # mirror first, discard ours and reuse theirs. This avoids colliding
        # on a half-written mirror without requiring full inter-process locks.
        # A fresh `--mirror` clone already has every ref, so no fetch is needed.
        mirror.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(
            prefix=CLONE_PREFIX, dir=mirror.parent, ignore_cleanup_errors=True
        ) as staging:
            staging_repo = Path(staging) / "repo.git"
            git("clone", "--mirror", "--", url, str(staging_repo))
            try:
                staging_repo.rename(mirror)
            except OSError:
                if not _is_valid_mirror(mirror):
                    raise
    return mirror


def _clone_via_cache(ref: str, location: str, mirror: Path) -> str:
    """Create a temporary worktree of `mirror` at `ref` in `location`.

    `git worktree add` refuses a path that already exists, so remove the
    pre-allocated (empty) placeholder directory and let git recreate it.
    """
    git = get_git()
    placeholder = Path(location)
    if placeholder.exists():
        placeholder.rmdir()
    git.with_env(GIT_DIR=str(mirror))(
        "worktree", "add", "--detach", "--force", "--", location, ref
    )
    with local.cwd(location):
        # Worktrees share the mirror's config, so `git submodule update
        # --init` from an earlier checkout may have registered
        # `submodule.<name>.url` entries pointing at that checkout's submodule
        # URLs, silently overriding the current `.gitmodules` (e.g. after a
        # submodule moved to a new repository). Synchronizing the submodule URLs
        # ensures that the current `.gitmodules` is used.
        git("submodule", "sync", "--recursive")
        git("submodule", "update", "--checkout", "--init", "--recursive", "--force")
    return location


def _resolve_ref(ref: str) -> str:
    """Resolve `ref` to a commit ID in the current repository.

    Args:
        ref: Branch, tag, commit, or other revision to resolve.

    Returns:
        The full hexadecimal object ID of the commit.

    Raises:
        ValueError: If `ref` doesn't resolve to a commit.
    """
    git = get_git()
    # `ref` is passed via stdin, never argv, so it can't be parsed as an option.
    # A newline would split it into multiple revisions.
    if not re.search(r"[\r\n]", ref):
        # The `origin` fallback mirrors `git checkout`'s DWIM for remote branches.
        for candidate in (ref, f"refs/remotes/origin/{ref}"):
            output = (
                git["cat-file", "--batch-check=%(objectname)"]
                << f"{candidate}^{{commit}}\n"
            )().strip()
            # Unresolved input is echoed back (e.g. `<ref> missing`), so only a
            # bare object ID (SHA-1 or SHA-256) is safe to hand to `checkout`.
            if re.fullmatch(r"[0-9a-f]{40,64}", output):
                return output
    raise ValueError(f"Unknown revision: {ref!r}")


def clone(url: str, ref: str = "HEAD", location: str | None = None) -> str:
    """Clone repo into some temporary destination.

    Remote repositories are cached as a local git mirror and checked out into
    a temporary worktree, so repeated use of the same template avoids a full
    re-download.

    Includes dirty changes for local templates by copying into a temp
    directory and applying a wip commit there.

    Args:
        url:
            Git-parseable URL of the repo. As returned by
            [get_repo][copier.vcs.get_repo].
        ref:
            Reference to checkout. For Git repos, defaults to `HEAD`.
        location:
            Pre-allocated empty directory to clone into. When `None`, a new
            temporary directory is created.
    """
    git = get_git()
    git_version = get_git_version()
    if location is None:
        location = mkdtemp(prefix=CLONE_PREFIX)
    # Remote templates: use a cached mirror + temporary worktree.
    if _is_remote(url):
        mirror = _get_or_create_mirror(url)
        return _clone_via_cache(ref, location, mirror)
    # Local templates: keep the original clone behavior.
    _clone = git["clone", "--no-checkout"]
    # Faster clones if possible
    if git_version >= Version("2.27"):
        if url_match := re.match("(file://)?(.*)", url):
            file_url = url_match.groups()[-1]
        else:
            file_url = url
        if is_git_shallow_repo(file_url):
            warn(
                f"The repository '{url}' is a shallow clone, this might lead to unexpected "
                "failure or unusually high resource consumption.",
                ShallowCloneWarning,
            )
        else:
            _clone = _clone["--filter=blob:none"]
    _clone("--", url, location)
    # Include dirty changes if checking out a local HEAD
    url_abspath = Path(url).absolute()
    if ref == "HEAD" and url_abspath.is_dir():
        is_dirty = False
        with local.cwd(url):
            is_dirty = bool(git("status", "--porcelain").strip())
        if is_dirty:
            with local.cwd(location):
                git.with_env(GIT_WORK_TREE=str(url_abspath))(
                    "--git-dir=.git", "add", "-A"
                )
                git.with_env(GIT_WORK_TREE=str(url_abspath))(
                    "--git-dir=.git",
                    "commit",
                    "-m",
                    "Copier automated commit for draft changes",
                    "--no-verify",
                    "--no-gpg-sign",
                )
                warn(
                    "Dirty template changes included automatically.",
                    DirtyLocalWarning,
                )

    with local.cwd(location):
        ## The `git checkout -f <ref>` command doesn't works when repo is local, dirty
        ## and core.fsmonitor is enabled
        ## ref: https://github.com/copier-org/copier/issues/1887
        # `ref` may come from an untrusted source (e.g. a subproject's answers
        # file). Resolving it to a commit ID using `_resolve_ref` stops it from
        # being parsed as an option (unlike `--`, which would make `checkout`
        # treat it as a pathspec instead of a revision). `--end-of-options`
        # would work too, but it is only available for `git checkout` as in Git
        # v2.43.1+.
        git("-c", "core.fsmonitor=false", "checkout", "-f", _resolve_ref(ref))
        git("submodule", "update", "--checkout", "--init", "--recursive", "--force")

    return location


def valid_version(version_: str) -> bool:
    """Tell if a string is a valid [PEP 440][] version specifier.

    [PEP 440]: https://peps.python.org/pep-0440/
    """
    try:
        version.parse(version_)
    except version.InvalidVersion:
        return False
    return True


@final
@register_backend
class GitBackend(VCSBackend):
    """Git implementation of the :class:`copier._vcs.base.VCSBackend` interface."""

    name = "git"

    @classmethod
    def is_available(cls) -> bool:
        return is_git_available()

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
        return is_in_git_repo(path)

    def commit(self, path: StrOrPath) -> str | None:
        return get_git(path)("describe", "--tags", "--always").strip()

    def commit_hash(self, path: StrOrPath) -> str | None:
        return get_git(path)("rev-parse", "HEAD").strip()

    def version(self, path: StrOrPath) -> Version | None:
        from ._version import git_version

        return git_version(path, self.commit(path))

    def index_modes(self, path: StrOrPath) -> Mapping[PurePosixPath, int]:
        return git_index_modes(path)

    def is_dirty(self, path: StrOrPath) -> bool:
        return bool(get_git(path)("status", "--porcelain", "--", str(path)).strip())

    def capture_snapshot(self, path: StrOrPath) -> str:
        with local.cwd(path):
            return get_git()("write-tree").strip()

    def is_file_tracked(self, path: StrOrPath, relpath: str) -> bool:
        return bool(get_git(path)("ls-files", "--stage", "--", relpath).strip())

    def sync_executable_bit(
        self, path: StrOrPath, relpath: str, executable: bool
    ) -> None:
        if not is_git_available():
            return
        if not git_ignores_file_mode(path):
            # git will pick up the plain on-disk ``chmod`` from
            # :meth:`_render_file`; no index manipulation needed.
            return
        git = get_git(context_dir=path)
        try:
            # TODO: simplify with ``--format %(objectmode)`` once the
            # minimum git version is raised to 2.38+ (--format cannot be
            # combined with --stage; see git-ls-files(1)).
            result = git("ls-files", "--stage", "--", relpath).strip()
        except ProcessExecutionError:
            # git can't read the index — fall back to a silent no-op.
            return
        if not result:
            # File is not tracked yet; nothing to update.
            return
        # Format: "<mode> <sha> <stage>\t<path>"
        meta = result.split("\t", 1)[0].split()
        current_index_mode = int(meta[0], 8)
        current_index_sha = meta[1]
        current_executable = bool(current_index_mode & 0o111)
        if executable == current_executable:
            return
        new_mode = "100755" if executable else "100644"
        try:
            # ``--cacheinfo`` rewrites the entry's mode on the *existing*
            # blob SHA. Unlike ``--chmod``, it does NOT re-read the
            # working tree or restage its content.
            git(
                "update-index",
                "--cacheinfo",
                f"{new_mode},{current_index_sha},{relpath}",
            )
        except (OSError, ProcessExecutionError):
            # git not installed, or some other unrelated git failure
            # — silently fall back so we never break the render path.
            pass


def git_ignores_file_mode(path: StrOrPath) -> bool:
    """Tell whether `core.fileMode` is `false` for the repository at `path`."""
    git = get_git(context_dir=path)
    try:
        # ``--type=bool`` normalizes truthy/falsy spellings to `true`/`false`.
        # Exits 1 if the key is unset, where the unix default is `true`.
        setting = git("config", "--type=bool", "--get", "core.fileMode")
    except ProcessExecutionError:
        return False
    return setting.strip() == "false"


def git_index_modes(path: StrOrPath) -> Mapping[PurePosixPath, int]:
    """Read file modes from a git index, keyed by POSIX path."""
    try:
        git = get_git(context_dir=path)
        # TODO: simplify with ``--format`` once the minimum git
        # version is raised to 2.38+ (--format cannot be combined
        # with --stage; see git-ls-files(1)).
        raw = git("ls-files", "-z", "--stage")
    except (OSError, ProcessExecutionError):
        return {}
    modes: dict[PurePosixPath, int] = {}
    for line in split_nul(raw):
        # Format: "<mode> <sha> <stage>\t<path>"
        if "\t" not in line:
            continue
        meta, path_ = line.split("\t", 1)
        mode_str = meta.split(" ", 1)[0]
        modes[PurePosixPath(path_)] = int(mode_str, 8)
    return modes
