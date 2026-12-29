"""Utilities related to VCS."""

from __future__ import annotations

import os
import re
import shlex
import sys
from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import urlsplit, urlunsplit
from warnings import warn

from packaging import version
from packaging.version import InvalidVersion, Version
from platformdirs import user_cache_dir
from plumbum import TF, CommandNotFound, ProcessExecutionError, colors, local
from plumbum.commands.base import BaseCommand

from ._tools import handle_remove_readonly
from ._types import OptBool, OptStrOrPath, StrOrPath
from .errors import DirtyLocalWarning, ShallowCloneWarning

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


def _get_repoless_git() -> BaseCommand:
    """Get a `git` command that doesn't open any repository."""
    # An explicit, invalid `GIT_DIR` keeps Git from discovering a repository.
    return get_git().with_env(GIT_DIR=os.devnull)


def _get_hardened_git_config(hooks_path: str = os.devnull) -> dict[str, str]:
    """Get Git config that disables hooks, fsmonitor, and init templates.

    Args:
        hooks_path: The directory to look up hooks in.

    Returns:
        The config keys and values.
    """
    # Hooks, templates, and fsmonitor are meant for the user's own repositories,
    # not for operations on untrusted template repositories.
    config = {
        "core.hooksPath": hooks_path,
        "core.fsmonitor": "false",
        "init.templateDir": "",
    }
    if os.name == "nt":
        # Git for Windows enforces a 260-character path limit unless opted out.
        config["core.longpaths"] = "true"
    # `core.hooksPath` doesn't cover hooks configured via `hook.<name>.command`
    # (Git 2.54+), so each of them is disabled by name.
    output = _get_repoless_git()(
        "config", "--null", "--get-regexp", r"^hook\..+\.command$", retcode=(0, 1)
    )
    for entry in filter(None, output.split("\0")):
        key = entry.split("\n", 1)[0].removesuffix(".command")
        config[f"{key}.enabled"] = "false"
    return config


def _get_hardened_git(context_dir: OptStrOrPath = None) -> BaseCommand:
    """Get a `git` command with config that disables hooks and the file system monitor.

    The config applies to the commands that the command runs as well.

    Args:
        context_dir: The directory to run the command in.

    Returns:
        The hardened `git` command.
    """
    git = get_git(context_dir)
    for key, value in _get_hardened_git_config().items():
        git = git["-c", f"{key}={value}"]
    return git


def git_init_hardened_repo(path: Path, object_format: str = "sha1") -> None:
    """Initialize a Git repository with hooks and the file system monitor disabled.

    Hooks configured in the user's Git configuration (`core.hooksPath`,
    `init.templateDir`, and `hook.<name>.command`) are disabled by default and can be
    changed via local repository configuration.

    Args:
        path: The directory to initialize the repo in.
        object_format: The object format (hash algorithm) of the repo.
    """
    # Run `git init` hardened because Git may run configured hooks while initializing
    # references, before local config exists.
    git = _get_hardened_git(path)
    git("init", "--template=", f"--object-format={object_format}")
    for key, value in _get_hardened_git_config(str(path / ".git" / "hooks")).items():
        git("config", key, value)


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


def _is_git_work_tree_root(path: Path) -> bool:
    """Indicate if a path is the root of a Git work tree, i.e. a non-bare repo.

    A work tree is the checked-out files of a repo. Its root has a `.git` directory
    that holds the repo, or a `.git` file (a "gitfile") that points to it, as in
    linked worktrees and submodules. Only the presence of `.git` is checked.

    See "working tree" and "gitfile" in https://git-scm.com/docs/gitglossary.

    Args:
        path: The path to check.

    Returns:
        Whether `path` contains `.git`.
    """
    return (path / ".git").exists()


def _is_bare_git_repo(path: Path) -> bool:
    """Indicate if a path has the layout of a bare Git repo.

    A bare repo has no work tree, so the contents of what would be `.git` are
    directly in its directory. Git requires `HEAD` (file), `objects` (directory),
    and `refs` (directory) to recognize it. Only this layout is checked, not the
    validity of the repo.

    See "bare repository" in https://git-scm.com/docs/gitglossary and
    https://git-scm.com/docs/gitrepository-layout.

    Args:
        path: The path to check.

    Returns:
        Whether `path` has the layout of a bare repo.
    """
    return (
        (path / "HEAD").is_file()
        and (path / "objects").is_dir()
        and (path / "refs").is_dir()
    )


REMOTE_URL_PREFIXES = ("http://", "https://", "git@", "git+", "gh:", "gl:", "bb:")


def is_remote_url(url: str) -> bool:
    return url.startswith(REMOTE_URL_PREFIXES)


def is_git_repo_root(path: StrOrPath) -> bool:
    """Indicate if a given path is a git repo root directory, maybe a bare one."""
    path = Path(path)
    try:
        path = path.resolve()
    except (OSError, RuntimeError):
        return False
    try:
        # Check that `path` itself has the layout of a repository root: a `.git`
        # entry or the layout of a bare repository.
        if not (_is_git_work_tree_root(path) or _is_bare_git_repo(path)):
            return False
        # Reject corrupt repositories, which the layout check can't tell. Unlike
        # other commands, `ls-remote` reads the repository via `git upload-pack`,
        # which is safe for untrusted repositories. It also resolves paths leniently
        # (e.g. a sibling `<path>.git` for `<path>`), hence the layout check above.
        return bool(
            _get_repoless_git()["ls-remote", "--", path.as_posix(), "HEAD"] & TF
        )
    except OSError:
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
    # Git < 2.28 can't verify a bundle without a repository, not even with an
    # invalid `GIT_DIR`, so an empty bare one is used instead of the discovered one.
    git = _get_hardened_git()
    with TemporaryDirectory(prefix=f"{__name__}.is_git_bundle.") as dirname:
        repo = Path(dirname)
        git("init", "--bare", "--", repo)
        git = git.with_env(GIT_DIR=str(repo))
        return bool(git["bundle", "verify", "--", path] & TF)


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
    # Run without a repository so an enclosing repository's `.git/config` settings
    # (such as `http.<url>.extraheader` persisted by `actions/checkout`) cannot
    # interfere with remote authentication.
    #
    # See: https://github.com/copier-org/copier/issues/2559
    ls_remote = _get_repoless_git()("ls-remote", "--tags", "--refs", "--", url)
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
    git = _get_hardened_git()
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
            git("clone", "--mirror", "--no-local", "--", url, str(staging_repo))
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
    git = _get_hardened_git()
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


def _clone_local(url: str, ref: str, location: str) -> None:
    """Clone a local repository, including the dirty changes of a local `HEAD`.

    Args:
        url: Path of the repository.
        ref: Reference to check out.
        location: Pre-allocated empty directory to clone into.
    """
    git = _get_hardened_git()
    url_abspath = Path(url).absolute()
    # `--no-local` makes Git read the repository via `git upload-pack`, which uses
    # only a safe subset of its config and hooks, instead of copying its files. See
    # the "SECURITY" section of `git help git`.
    #
    # `--no-checkout` skips checking out `HEAD`, since the final `checkout` below writes
    # the files once, after dirty changes have been committed. It leaves the clone's
    # index empty.
    git("clone", "--no-checkout", "--no-local", "--", url_abspath.as_posix(), location)
    if is_git_shallow_repo(location):
        warn(
            f"The repository '{url}' is a shallow clone, this might lead to unexpected "
            "failure or unusually high resource consumption.",
            ShallowCloneWarning,
        )
    with local.cwd(location):
        # Include dirty changes of the source's work tree, which only exists for a
        # non-bare repository.
        if ref == "HEAD" and _is_git_work_tree_root(url_abspath):
            # The clone's repository (`GIT_DIR`) is used with the source's work
            # tree (`GIT_WORK_TREE`) as a read-only file source. Only the clone's
            # config is read, never the source's. The commit is created in the
            # clone, and the final `checkout` writes the clone's work tree.
            git_wt = git.with_env(GIT_DIR=".git", GIT_WORK_TREE=str(url_abspath))
            # Seed the empty index with `HEAD`, so that tracked files keep their
            # committed modes where the file system can't tell them (see
            # `core.fileMode`). Fails if `HEAD` is unborn, which leaves it empty.
            git_wt("read-tree", "HEAD", retcode=None)
            # Stage additions, modifications, and deletions of the source's work
            # tree, honoring its ignore rules.
            #
            # Submodules are left out, because `git add` runs `git status` in them,
            # which uses the config of the submodule's repository, and that may define
            # commands (e.g. `filter.<name>.clean`). `git update-index` stages the
            # commit that is checked out there without running a command.
            submodules = [
                entry.split("\t", 1)[1]
                for entry in git_wt("ls-files", "--stage", "-z").split("\0")
                if entry.startswith("160000 ")
            ]
            pathspecs = "".join(
                [
                    ":/\0",
                    *(f":(exclude,top,literal){path}\0" for path in submodules),
                ]
            )
            (git_wt["add"] << pathspecs)(
                "-A", "--pathspec-from-file=-", "--pathspec-file-nul"
            )
            if submodules:
                (git_wt["update-index"] << "".join(f"{path}\0" for path in submodules))(
                    "--add", "--remove", "-z", "--stdin"
                )
            # Commit only if the staged files differ from `HEAD`. This advances
            # the clone's `HEAD`, which `ref == "HEAD"` is then resolved to below.
            if not git_wt["diff", "--cached", "--quiet"] & TF:
                git_wt(
                    "commit",
                    "--no-gpg-sign",
                    "-m",
                    "Copier automated commit for draft changes",
                )
                warn(
                    "Dirty template changes included automatically.", DirtyLocalWarning
                )
        # `ref` may come from an untrusted source (e.g. a subproject's answers
        # file). Resolving it to a commit ID using `_resolve_ref` stops it from
        # being parsed as an option (unlike `--`, which would make `checkout`
        # treat it as a pathspec instead of a revision). `--end-of-options`
        # would work too, but it is only available for `git checkout` as in Git
        # v2.43.1+.
        git("checkout", "-f", _resolve_ref(ref))
        git("submodule", "update", "--checkout", "--init", "--recursive", "--force")


def clone(url: str, ref: str = "HEAD", location: str | None = None) -> str:
    """Clone repo into some temporary destination.

    Remote repositories are cached as a local git mirror and checked out into
    a temporary worktree, so repeated use of the same template avoids a full
    re-download.

    Includes dirty changes for local templates by committing a snapshot of the
    template's work tree in the clone. The template repository is only read as a
    remote, and its work tree as data.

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
    if location is None:
        location = mkdtemp(prefix=CLONE_PREFIX)
    if _is_remote(url):
        _clone_via_cache(ref, location, _get_or_create_mirror(url))
    else:
        _clone_local(url, ref, location)
    # Saved so that Git commands run in the clone later use it as well. Submodules
    # are separate repositories with their own config, which `-c` doesn't reach in
    # later commands (e.g. `git status` refreshes their index).
    git = get_git(location)
    for key, value in _get_hardened_git_config().items():
        git("config", key, value)
        git(
            "submodule",
            "foreach",
            "--quiet",
            "--recursive",
            f"git config {shlex.quote(key)} {shlex.quote(value)}",
        )
    return location


def valid_version(version_: str) -> bool:
    """Tell if a string is a valid [PEP 440][] version specifier.

    [PEP 440]: https://peps.python.org/pep-0440/
    """
    try:
        version.parse(version_)
    except InvalidVersion:
        return False
    return True
