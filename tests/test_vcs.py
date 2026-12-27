import base64
import http.server
import os
import shutil
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from packaging.version import Version
from plumbum import local
from pytest_gitconfig.plugin import GitConfig

from copier import run_copy, run_update
from copier._main import Worker
from copier._user_data import load_answersfile_data
from copier._vcs import (
    _get_mirror_path,
    _is_remote,
    clone,
    get_git,
    get_git_version,
    get_latest_tag,
    get_repo,
    is_git_repo_root,
)
from copier.errors import DirtyLocalWarning, ForbiddenPathError, ShallowCloneWarning

from .helpers import COPIER_ANSWERS_FILE, build_file_tree, git, git_save


def test_get_repo() -> None:
    get = get_repo

    assert get("git@git.myproject.org:MyProject") == "git@git.myproject.org:MyProject"
    assert (
        get("git://git.myproject.org/MyProject") == "git://git.myproject.org/MyProject"
    )
    assert (
        get("https://github.com/jpscaletti/copier.git")
        == "https://github.com/jpscaletti/copier.git"
    )

    assert (
        get("https://github.com/jpscaletti/copier")
        == "https://github.com/jpscaletti/copier.git"
    )
    assert (
        get("https://gitlab.com/gitlab-org/gitlab")
        == "https://gitlab.com/gitlab-org/gitlab.git"
    )

    assert (
        get("gh:/jpscaletti/copier.git") == "https://github.com/jpscaletti/copier.git"
    )
    assert get("gh:jpscaletti/copier.git") == "https://github.com/jpscaletti/copier.git"
    assert get("gl:jpscaletti/copier.git") == "https://gitlab.com/jpscaletti/copier.git"
    assert get("gh:jpscaletti/copier") == "https://github.com/jpscaletti/copier.git"
    assert get("gl:jpscaletti/copier") == "https://gitlab.com/jpscaletti/copier.git"

    assert (
        get("git+https://git.myproject.org/MyProject")
        == "https://git.myproject.org/MyProject"
    )
    assert (
        get("git+ssh://git.myproject.org/MyProject")
        == "ssh://git.myproject.org/MyProject"
    )

    assert get("git://git.myproject.org/MyProject.git@master")
    assert get("git://git.myproject.org/MyProject.git@v1.0")
    assert get("git://git.myproject.org/MyProject.git@da39a3ee5e6b4b0d3255bfef956018")

    assert get("http://google.com") is None
    assert get("git.myproject.org/MyProject") is None
    assert get("https://google.com") is None

    assert (
        get("tests/demo_updatediff_repo.bundle") == "tests/demo_updatediff_repo.bundle"
    )


@pytest.mark.impure
def test_clone() -> None:
    tmp = clone("https://github.com/copier-org/copier.git")
    assert tmp
    assert Path(tmp, "README.md").exists()
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.impure
def test_local_clone() -> None:
    tmp = clone("https://github.com/copier-org/copier.git")
    assert tmp
    assert Path(tmp, "README.md").exists()

    local_tmp = clone(tmp)
    assert local_tmp
    assert Path(local_tmp, "README.md").exists()
    shutil.rmtree(local_tmp, ignore_errors=True)


@pytest.fixture
def remote_repo(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A small local git repo exposed via a ``file://`` URL (treated as remote).

    A ``file://`` URL is treated as remote by ``clone()``, so this exercises
    the mirror-cache code path without requiring network access.
    """
    path = tmp_path_factory.mktemp("remote_repo")
    with local.cwd(path):
        git("init")
        Path("README.md").write_text("hello world")
        git("add", "-A")
        git("commit", "-m", "init")
        git("tag", "v1.0.0")
    return path.as_uri()


def test_is_remote() -> None:
    assert _is_remote("https://github.com/copier-org/copier.git")
    assert _is_remote("git@github.com:copier-org/copier.git")
    assert _is_remote("file:///some/where/repo.git")
    # Local, on-disk paths are not remote.
    assert not _is_remote(str(Path.cwd()))
    # `get_repo` marks resolved local repos so they keep the old behavior.
    assert not _is_remote(get_repo(str(Path.cwd())) or "")


def test_mirror_path_ignores_credentials() -> None:
    # Embedded credentials must not affect the cache key, so the same repo
    # accessed with or without a token maps to a single mirror.
    base = "https://github.com/org/repo.git"
    with_token = "https://x-access-token:github_pat_secret@github.com/org/repo.git"
    assert _get_mirror_path(with_token) == _get_mirror_path(base)


def test_remote_clone_creates_and_reuses_mirror(
    remote_repo: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    # First use creates the mirror and checks out a worktree. Passing an
    # explicit, test-managed location keeps the worktree from leaking. Distinct
    # subpaths under one base dir avoids `mktemp` reusing a deleted name.
    clones = tmp_path_factory.mktemp("clones")
    dst1 = clone(remote_repo, location=str(clones / "first"))
    mirror = _get_mirror_path(remote_repo)
    assert (mirror / "objects").is_dir()
    assert Path(dst1, "README.md").read_text() == "hello world"

    # Drop a sentinel inside the mirror; if the second use re-clones from
    # scratch the mirror directory (and the sentinel) would be recreated.
    sentinel = mirror / "copier-cache-sentinel"
    sentinel.write_text("kept")

    dst2 = clone(remote_repo, location=str(clones / "second"))
    assert sentinel.exists(), "mirror was re-created instead of reused"
    assert Path(dst2, "README.md").exists()
    assert dst2 != dst1  # a fresh worktree per use


def test_remote_clone_checks_out_ref(
    remote_repo: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    dst = clone(remote_repo, "v1.0.0", location=str(tmp_path_factory.mktemp("clone")))
    assert Path(dst, "README.md").read_text() == "hello world"


@pytest.mark.parametrize("ref", ["v1.0.0", "HEAD", "branch"])
def test_local_clone_checks_out_ref(
    tmp_path_factory: pytest.TempPathFactory, ref: str
) -> None:
    src = tmp_path_factory.mktemp("src")
    with local.cwd(src):
        git("init")
        main_branch = git("branch", "--show-current").strip()
        Path("README.md").write_text("main")
        git("add", "-A")
        git("commit", "-m", "init")
        git("tag", "v1.0.0")
        git("checkout", "-b", "branch")
        Path("README.md").write_text("branch")
        git("commit", "-am", "branch")
        git("checkout", main_branch)
    dst = clone(str(src), ref, location=str(tmp_path_factory.mktemp("clone")))
    assert Path(dst, "README.md").read_text() == (
        "branch" if ref == "branch" else "main"
    )


@pytest.mark.parametrize(
    "ref", ["--orphan=pwned", "--detach", "-b", "--", "HEAD\n--orphan=pwned", "missing"]
)
def test_local_clone_rejects_invalid_ref(
    tmp_path_factory: pytest.TempPathFactory, ref: str
) -> None:
    src = tmp_path_factory.mktemp("src")
    with local.cwd(src):
        git("init")
        Path("README.md").write_text("main")
        git("add", "-A")
        git("commit", "-m", "init")
    with pytest.raises(ValueError, match="Unknown revision"):
        clone(str(src), ref, location=str(tmp_path_factory.mktemp("clone")))


def test_remote_clone_prunes_stale_worktree(
    remote_repo: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    mirror = _get_mirror_path(remote_repo)
    clones = tmp_path_factory.mktemp("clones")

    # Simulate Copier's cleanup: the worktree directory is removed, leaving a
    # stale registration behind in the mirror.
    dst1 = clone(remote_repo, location=str(clones / "stale"))
    shutil.rmtree(dst1, ignore_errors=True)
    assert not Path(dst1).exists()

    # The next use must prune the stale registration and succeed.
    dst2 = clone(remote_repo, location=str(clones / "fresh"))
    assert Path(dst2, "README.md").exists()
    worktrees = get_git()("-C", str(mirror), "worktree", "list", "--porcelain")
    assert Path(dst1).as_posix() not in worktrees.replace("\\", "/")


def test_remote_clone_recovers_from_corrupt_mirror(
    remote_repo: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    clones = tmp_path_factory.mktemp("clones")
    dst1 = clone(remote_repo, location=str(clones / "orig"))
    shutil.rmtree(dst1, ignore_errors=True)
    mirror = _get_mirror_path(remote_repo)

    # Simulate a partial/corrupt cache entry: the `objects` directory survives
    # but the rest of the repository is gone (e.g. an interrupted deletion).
    for child in mirror.iterdir():
        if child.name != "objects":
            if child.is_dir():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()
    assert (mirror / "objects").is_dir()

    # The next use must discard the corrupt mirror and rebuild it.
    dst2 = clone(remote_repo, location=str(clones / "rebuilt"))
    assert Path(dst2, "README.md").read_text() == "hello world"


def test_remote_clone_submodule_with_moved_url(
    tmp_path_factory: pytest.TempPathFactory, gitconfig: GitConfig
) -> None:
    """Submodules are resolved from each checkout's own ``.gitmodules``.

    A previous worktree's `git submodule update --init` registers the
    submodule URL in the mirror's shared config, so a submodule that moved
    between template revisions would be fetched from the stale URL, failing
    when the pinned commit no longer exists there.
    """
    # Since Git 2.38.1 the file protocol is blocked for submodules by default
    # (see GHSA-3wp6-j8xr-qw85), so local submodules require this setting. Set
    # it via the environment so it also applies to Copier's own subprocesses.
    gitconfig.set({'protocol "file"': {"allow": "always"}})
    # The submodule, initially hosted in one place...
    sub1 = tmp_path_factory.mktemp("sub1")
    with local.cwd(sub1):
        git("init")
        Path("sub.txt").write_text("v1")
        git("add", "-A")
        git("commit", "-m", "submodule v1")

    # ...and later moved to a new location, with a new commit.
    sub2 = tmp_path_factory.mktemp("sub2")
    with local.cwd(sub2):
        git("init")
        Path("sub.txt").write_text("v2")
        git("add", "-A")
        git("commit", "-m", "submodule v2")

    # The template's submodule points at the first location...
    template = tmp_path_factory.mktemp("template")
    with local.cwd(template):
        git("init")
        Path("README.md").write_text("template")
        git("add", "-A")
        git("commit", "-m", "init")
        git("submodule", "add", sub1.as_posix(), "sub")
        git("commit", "-m", "add submodule at its original location")
        git("tag", "v1")

        # ...and moves to the second location, pinning a commit that only
        # exists there.
        Path(".gitmodules").write_text(
            Path(".gitmodules").read_text().replace(sub1.as_posix(), sub2.as_posix())
        )
        with local.cwd("sub"):
            git("fetch", sub2.as_posix())
            git("checkout", "FETCH_HEAD")
        git("add", "-A")
        git("commit", "-m", "move submodule to its new location")
        git("tag", "v2")

    clones = tmp_path_factory.mktemp("clones")
    # Checking out the first revision registers the original submodule URL
    # in the mirror's shared config.
    dst1 = clone(template.as_uri(), "v1", location=str(clones / "first"))
    assert Path(dst1, "sub", "sub.txt").read_text() == "v1"

    # The second checkout must follow v2's `.gitmodules` instead of using
    # the stale URL registered by the first checkout.
    dst2 = clone(template.as_uri(), "v2", location=str(clones / "second"))
    assert Path(dst2, "sub", "sub.txt").read_text() == "v2"


def test_local_dirty_clone(
    tmp_path_factory: pytest.TempPathFactory, gitconfig: GitConfig
) -> None:
    """
    When core.fsmonitor is enabled, normal `git checkout` command won't works.
    """

    gitconfig.set({"core.fsmonitor": "true"})
    src = tmp_path_factory.mktemp("src")
    print(src)

    build_file_tree({src / "version.txt": "0.1.0"})
    git_save(src)

    build_file_tree({src / "version.txt": "0.2.0", src / "README.md": "hello world"})

    with pytest.warns(DirtyLocalWarning):
        local_tmp = clone(str(src))

    assert local_tmp
    assert Path(local_tmp, "version.txt").exists()
    assert Path(local_tmp, "version.txt").read_text() == "0.2.0"
    assert Path(local_tmp, "README.md").exists()
    assert Path(local_tmp, "README.md").read_text() == "hello world"
    shutil.rmtree(local_tmp, ignore_errors=True)


@pytest.mark.impure
def test_shallow_clone(tmp_path: Path) -> None:
    src_path = str(tmp_path / "autopretty")
    git("clone", "--depth=2", "https://github.com/copier-org/autopretty.git", src_path)
    assert Path(src_path, "README.md").exists()

    with pytest.warns(ShallowCloneWarning):
        local_tmp = clone(str(src_path))
    assert local_tmp
    assert Path(local_tmp, "README.md").exists()
    shutil.rmtree(local_tmp, ignore_errors=True)


@pytest.mark.impure
def test_removes_temporary_clone(tmp_path: Path) -> None:
    src_path = "https://github.com/copier-org/autopretty.git"
    with Worker(
        src_path=src_path, dst_path=tmp_path, defaults=True, unsafe=True
    ) as worker:
        worker.run_copy()
        temp_clone = worker.template.local_abspath
    assert not temp_clone.exists()


@pytest.mark.impure
def test_dont_remove_local_clone(tmp_path: Path) -> None:
    src_path = str(tmp_path / "autopretty")
    git("clone", "https://github.com/copier-org/autopretty.git", src_path)
    with Worker(
        src_path=src_path, dst_path=tmp_path, defaults=True, unsafe=True
    ) as worker:
        worker.run_copy()
    assert Path(src_path).exists()


@pytest.mark.impure
def test_update_using_local_source_path_with_tilde(tmp_path: Path) -> None:
    # first, get a local repository clone
    src_path = str(tmp_path / "autopretty")
    git("clone", "https://github.com/copier-org/autopretty.git", src_path)

    # then prepare the user path to this clone (starting with ~)
    if os.name == "nt":
        # in GitHub CI, the user in the temporary path is not the same as the current
        # user:
        # ["C:\\", "Users", "RUNNER~X"] vs. runneradmin
        user = Path(src_path).parts[2]
        user_src_path = str(Path("~", "..", user, *Path(src_path).parts[3:]))
    else:
        # temporary path is in /tmp, so climb back up from ~ using ../
        user_src_path = f"~/{'/'.join(['..'] * len(Path.home().parts))}{src_path}"

    # generate project and assert correct path in answers
    worker = run_copy(
        src_path=user_src_path, dst_path=tmp_path, defaults=True, unsafe=True
    )
    assert worker.answers.combined["_src_path"] == user_src_path

    # assert project update works and correct path again
    with local.cwd(tmp_path):
        git("init")
        git("add", "-A")
        git("commit", "-m", "init")
    worker = run_update(
        dst_path=tmp_path,
        defaults=True,
        overwrite=True,
        answers_file=".copier-answers.autopretty.yml",
        unsafe=True,
    )
    assert worker.answers.combined["_src_path"] == user_src_path


def test_invalid_version(tmp_path: Path) -> None:
    sample = tmp_path / "sample.txt"
    with local.cwd(tmp_path):
        git("init")
        sample.write_text("1")
        git("add", sample)
        git("commit", "-m1")
        git("tag", "not-a-version")
        sample.write_text("2")
        git("commit", "-am2")
        git("tag", "v2")
        sample.write_text("3")
        git("commit", "-am3")
        assert git("describe", "--tags").strip() != "v2"
        assert get_latest_tag(str(tmp_path)) == "v2"


@pytest.mark.parametrize("sorter", [iter, reversed])
def test_select_latest_version_tag(
    tmp_path_factory: pytest.TempPathFactory,
    sorter: Callable[[Sequence[str]], Iterator[str]],
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    filename = "version.txt"

    with local.cwd(src):
        git("init")
        Path("{{ _copier_conf.answers_file }}.jinja").write_text(
            "{{ _copier_answers|to_nice_yaml }}"
        )
        for version in sorter(["v1", "v1.0", "v1.0.0", "v1.0.1"]):
            Path(filename).write_text(version)
            git("add", ".")
            git("commit", "-m", version)
            git("tag", version)

    run_copy(str(src), dst)

    assert (dst / filename).is_file()
    assert (dst / filename).read_text() == "v1.0.1"
    answers = load_answersfile_data(dst)
    assert answers["_commit"] == "v1.0.1"


def test_is_git_repo_root_worktree(tmp_path: Path) -> None:
    """is_git_repo_root should return True for git worktrees where .git is a file."""
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    with local.cwd(main_repo):
        git("init")
        git("commit", "--allow-empty", "-m", "init")
        git("branch", "wt-branch")
    worktree = tmp_path / "worktree"
    with local.cwd(main_repo):
        git("worktree", "add", str(worktree), "wt-branch")

    # Sanity: .git in worktree is a file, not a directory
    assert (worktree / ".git").is_file()
    assert not (worktree / ".git").is_dir()

    assert is_git_repo_root(worktree)


def test_get_repo_worktree(tmp_path: Path) -> None:
    """get_repo should recognise a git worktree as a valid local repo."""
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    with local.cwd(main_repo):
        git("init")
        git("commit", "--allow-empty", "-m", "init")
        git("branch", "wt-branch")
    worktree = tmp_path / "worktree"
    with local.cwd(main_repo):
        git("worktree", "add", str(worktree), "wt-branch")

    assert get_repo(str(worktree)) == worktree.as_posix()


@pytest.mark.parametrize(
    ("git_version_output", "expected_version"),
    [
        ("git version 2.53.0\n", Version("2.53.0")),
        ("git version 2.53.GIT\n", Version("2.53.0")),
    ],
)
def test_get_git_version(git_version_output: str, expected_version: Version) -> None:
    def _mock_git(*args: str) -> str:
        assert args == ("version",)
        return git_version_output

    with mock.patch(
        "copier._vcs.get_git", return_value=mock.MagicMock(side_effect=_mock_git)
    ):
        assert get_git_version() == expected_version


def test_get_latest_tag_ignores_enclosing_repo_extraheader(tmp_path: Path) -> None:
    """`get_latest_tag` must not inherit enclosing `.git/config` HTTP auth headers.

    Regression test for https://github.com/copier-org/copier/issues/2559:
    when invoked from inside a repository checked out with `actions/checkout`
    (which persists `http.<url>.extraheader` in `.git/config`), `git ls-remote`
    previously sent the enclosing repo's `Authorization` header instead of the
    credentials embedded in the remote template URL.
    """
    expected_auth = "Basic " + base64.b64encode(b"x-access-token:right-token").decode(
        "ascii"
    )
    poisoned_header = "basic V1JPTkc="
    seen_auth: list[str | None] = []

    def _pkt_line(payload: bytes) -> bytes:
        return f"{len(payload) + 4:04x}".encode("ascii") + payload

    oid = b"1" * 40
    refs_advertisement = (
        _pkt_line(b"# service=git-upload-pack\n")
        + b"0000"
        + _pkt_line(oid + b" HEAD\x00\n")
        + _pkt_line(oid + b" refs/tags/v1.2.3\n")
        + b"0000"
    )

    class _GitSmartHTTPHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: ARG002
            return

        def do_GET(self) -> None:
            auth = self.headers.get("Authorization")
            seen_auth.append(auth)
            if auth is None:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="test"')
                self.end_headers()
                return
            if auth != expected_auth:
                self.send_response(403)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header(
                "Content-Type", "application/x-git-upload-pack-advertisement"
            )
            self.send_header("Content-Length", str(len(refs_advertisement)))
            self.end_headers()
            self.wfile.write(refs_advertisement)

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GitSmartHTTPHandler)
    port = server.server_port
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        with (
            local.env(
                http_proxy=None,
                HTTP_PROXY=None,
                https_proxy=None,
                HTTPS_PROXY=None,
                all_proxy=None,
                ALL_PROXY=None,
                NO_PROXY="127.0.0.1,localhost",
                GIT_TERMINAL_PROMPT="0",
            ),
            local.cwd(workspace),
        ):
            git("init")
            git(
                "config",
                f"http.http://127.0.0.1:{port}/.extraheader",
                f"AUTHORIZATION: {poisoned_header}",
            )
            url = f"http://x-access-token:right-token@127.0.0.1:{port}/org/template.git"
            assert get_latest_tag(url) == "v1.2.3"
    finally:
        server.shutdown()
        server.server_close()

    assert poisoned_header not in seen_auth
    assert expected_auth in seen_auth


def _pwn_command(sentinel: Path) -> str:
    return f"echo pwned > '{sentinel.as_posix()}'"


def _touch_all(root: Path) -> None:
    """Change file timestamps so that Git must re-read the file contents."""
    for path in root.rglob("*"):
        if ".git" not in path.relative_to(root).parts and path.is_file():
            os.utime(path, (0, 0))


def _fsmonitor(repo: Path, sentinel: Path) -> None:
    git("-C", repo, "config", "core.fsmonitor", _pwn_command(sentinel))


def _clean_filter(repo: Path, sentinel: Path) -> None:
    git("-C", repo, "config", "filter.pwn.clean", f"{_pwn_command(sentinel)}; cat")


def _ssh_command(repo: Path, sentinel: Path) -> None:
    # Rewriting the template URL makes `git ls-remote` connect via SSH.
    git("-C", repo, "config", "core.sshCommand", _pwn_command(sentinel))
    git(
        "-C",
        repo,
        "config",
        "url.ssh://pwned.invalid/.insteadOf",
        repo.resolve().as_posix(),
    )


@pytest.mark.parametrize("bare", [False, True])
@pytest.mark.parametrize("cwd_in_template", [False, True])
@pytest.mark.parametrize("vcs_ref", ["HEAD", None])
@pytest.mark.parametrize("configure", [_fsmonitor, _clean_filter, _ssh_command])
def test_local_template_repo_config_is_not_executed(
    tmp_path_factory: pytest.TempPathFactory,
    configure: Callable[[Path, Path], None],
    vcs_ref: str | None,
    cwd_in_template: bool,
    bare: bool,
) -> None:
    """Copying from a local repo never runs commands from its Git config."""
    root, dst = map(tmp_path_factory.mktemp, ("root", "dst"))
    sentinel = root / "pwned"
    src = root / "src"
    build_file_tree(
        {
            src / "copier.yml": "",
            src / ".gitattributes": "* filter=pwn",
            src / "README.md": "hello",
        }
    )
    git_save(src, tag="v1")
    if bare:
        git("clone", "--bare", src, root / "bare")
        src = root / "bare"
    else:
        _touch_all(src)
    configure(src, sentinel)

    with local.cwd(src if cwd_in_template else root):
        run_copy("." if cwd_in_template else str(src), dst, vcs_ref=vcs_ref)

    assert (dst / "README.md").read_text() == "hello"
    assert not sentinel.exists()


@pytest.mark.parametrize("configure", [_fsmonitor, _clean_filter])
def test_local_template_submodule_config_is_not_executed(
    tmp_path_factory: pytest.TempPathFactory,
    gitconfig: GitConfig,
    configure: Callable[[Path, Path], None],
) -> None:
    """Copying a dirty template ignores Git config in its submodules."""
    # Since Git 2.38.1 the file protocol is blocked for submodules by default.
    gitconfig.set({'protocol "file"': {"allow": "always"}})
    root, dst = map(tmp_path_factory.mktemp, ("root", "dst"))
    sentinel = root / "pwned"
    sub, src = root / "sub", root / "src"
    build_file_tree(
        {
            sub / ".gitattributes": "* filter=pwn",
            sub / "file.txt": "sub",
            src / "README.md": "hello",
        }
    )
    git_save(sub)
    git_save(src)
    with local.cwd(src):
        git("submodule", "add", sub.as_posix(), "sub")
        git("commit", "-m", "add submodule")
    configure(src / "sub", sentinel)
    # Make the template dirty to include the dirty changes, and make Git re-read
    # the submodule's files.
    (src / "README.md").write_text("dirty")
    _touch_all(src / "sub")

    with pytest.warns(DirtyLocalWarning):
        run_copy(str(src), dst, vcs_ref="HEAD")

    assert (dst / "README.md").read_text() == "dirty"
    assert (dst / "sub" / "file.txt").read_text() == "sub"
    assert not sentinel.exists()


def test_local_dirty_clone_uses_checked_out_submodule_commit(
    tmp_path_factory: pytest.TempPathFactory, gitconfig: GitConfig
) -> None:
    """Copying a dirty template includes the submodule commit checked out in it."""
    gitconfig.set({'protocol "file"': {"allow": "always"}})
    root, dst = map(tmp_path_factory.mktemp, ("root", "dst"))
    sub, src = root / "sub", root / "src"
    build_file_tree(
        {
            sub / "file.txt": "old",
            src / "README.md": "hello",
        }
    )
    git_save(sub)
    git_save(src)
    with local.cwd(src):
        git("submodule", "add", sub.as_posix(), "sub")
        git("commit", "-m", "add submodule")
    with local.cwd(sub):
        Path("file.txt").write_text("new")
        git("add", "file.txt")
        git("commit", "-m", "advance submodule")
    with local.cwd(src / "sub"):
        git("fetch")
        git("checkout", "FETCH_HEAD")

    with pytest.warns(DirtyLocalWarning):
        run_copy(str(src), dst, vcs_ref="HEAD")

    assert (dst / "sub" / "file.txt").read_text() == "new"


@pytest.mark.skipif(
    get_git_version() < Version("2.32"),
    reason="`GIT_CONFIG_GLOBAL` requires Git 2.32+",
)
@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize(
    "hook_source",
    [
        "hooks_path",
        "template_dir",
        pytest.param(
            "config",
            marks=pytest.mark.skipif(
                get_git_version() < Version("2.54"),
                reason="Hooks defined in Git config require Git 2.54+",
            ),
        ),
    ],
)
def test_template_clone_runs_no_hooks(
    tmp_path_factory: pytest.TempPathFactory,
    gitconfig: GitConfig,
    hook_source: str,
    remote: bool,
) -> None:
    """Copying runs no Git hooks, from any hook source, in the template clone."""
    # Since Git 2.38.1 the file protocol is blocked for submodules by default.
    gitconfig.set({'protocol "file"': {"allow": "always"}})
    root, dst = map(tmp_path_factory.mktemp, ("root", "dst"))
    sentinel = root / "pwned"
    sub, src, hooks = root / "sub", root / "src", root / "git-template" / "hooks"
    events = (
        "post-checkout",
        "post-commit",
        "post-index-change",
        "prepare-commit-msg",
        "reference-transaction",
    )
    build_file_tree(
        {
            sub / "file.txt": "sub",
            src / "README.md": "hello",
            **{
                hooks / event: f"#!/bin/sh\n{_pwn_command(sentinel)}\n"
                for event in events
            },
        }
    )
    for event in events:
        (hooks / event).chmod(0o755)
    git_save(sub)
    git_save(src)
    with local.cwd(src):
        git("submodule", "add", sub.as_posix(), "sub")
        git("commit", "-m", "add submodule")
    # Make the template dirty to include the dirty changes.
    (src / "README.md").write_text("dirty")
    if hook_source == "hooks_path":
        gitconfig.set({"core.hooksPath": hooks.as_posix()})
    elif hook_source == "template_dir":
        gitconfig.set({"init.templateDir": hooks.parent.as_posix()})
    else:
        gitconfig.set(
            {
                f'hook "pwn-{event}"': {
                    "command": _pwn_command(sentinel),
                    "event": event,
                }
                for event in events
            }
        )

    with nullcontext() if remote else pytest.warns(DirtyLocalWarning):
        run_copy(f"git+{src.as_uri()}" if remote else str(src), dst, vcs_ref="HEAD")

    assert (dst / "README.md").read_text() == ("hello" if remote else "dirty")
    assert (dst / "sub" / "file.txt").read_text() == "sub"
    assert not sentinel.exists()


@pytest.mark.skipif(
    get_git_version() < Version("2.32"),
    reason="`GIT_CONFIG_GLOBAL` requires Git 2.32+",
)
@pytest.mark.parametrize(
    "hook_source",
    [
        "hooks_path",
        "template_dir",
        pytest.param(
            "config",
            marks=pytest.mark.skipif(
                get_git_version() < Version("2.54"),
                reason="Hooks defined in Git config require Git 2.54+",
            ),
        ),
    ],
)
def test_update_runs_no_global_hooks_in_temporary_repos(
    tmp_path_factory: pytest.TempPathFactory, gitconfig: GitConfig, hook_source: str
) -> None:
    """Updating runs no globally configured Git hooks on rendered template contents."""
    root, src, dst, template_dir = map(
        tmp_path_factory.mktemp, ("root", "src", "dst", "git-template")
    )
    hooks = template_dir / "hooks"
    sentinel = root / "pwned"
    events = (
        "post-commit",
        "post-index-change",
        "pre-commit",
        "reference-transaction",
    )
    log_cwd = f'#!/bin/sh\necho "$PWD" >> "{sentinel.as_posix()}"\n'
    build_file_tree(
        {
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_nice_yaml }}"
            ),
            src / "README.md": "v1",
            **{hooks / event: log_cwd for event in events},
        }
    )
    for event in events:
        (hooks / event).chmod(0o755)
    git_save(src, tag="v1")
    run_copy(str(src), dst)
    git_save(dst)
    build_file_tree({src / "README.md": "v2"})
    git_save(src, tag="v2")
    if hook_source == "hooks_path":
        gitconfig.set({"core.hooksPath": hooks.as_posix()})
    elif hook_source == "template_dir":
        gitconfig.set({"init.templateDir": template_dir.as_posix()})
    else:
        gitconfig.set(
            {
                f'hook "log-{event}"': {
                    "command": log_cwd.splitlines()[1],
                    "event": event,
                }
                for event in events
            }
        )

    run_update(dst, overwrite=True)

    assert (dst / "README.md").read_text() == "v2"
    logged = sentinel.read_text() if sentinel.exists() else ""
    assert "old_copy" not in logged
    assert "new_copy" not in logged


def test_copy_skips_submodule_git_files(
    tmp_path_factory: pytest.TempPathFactory, gitconfig: GitConfig
) -> None:
    """Copying a template with submodules does not copy their `.git` files."""
    # Since Git 2.38.1 the file protocol is blocked for submodules by default.
    gitconfig.set({'protocol "file"': {"allow": "always"}})
    root, dst = map(tmp_path_factory.mktemp, ("root", "dst"))
    sub, src = root / "sub", root / "src"
    build_file_tree(
        {
            sub / "file.txt": "sub",
            src / "copier.yml": "_exclude: [copier.yml]",
        }
    )
    git_save(sub)
    git_save(src)
    with local.cwd(src):
        git("submodule", "add", sub.as_posix(), "sub")
        git("commit", "-m", "add submodule")

    run_copy(str(src), dst)

    assert (dst / "sub" / "file.txt").read_text() == "sub"
    assert not (dst / "sub" / ".git").exists()


@pytest.mark.parametrize(
    "spec",
    [
        {"copier.yml": "_exclude: []", "{{ '.git' }}/config": ""},
        {"copier.yml": "_exclude: []", "{{ '.git' }}.jinja": "gitdir: evil"},
        {"copier.yml": "_exclude: []", "sub/{{ '.git' }}/config": ""},
        {"copier.yml": "_exclude: []", "{{ '.GIT' }}/config": ""},
        {"copier.yml": "_exclude: []", "{{ '.git.' }}/config": ""},
        {"copier.yml": "_exclude: []", "{{ '.git ' }}/config": ""},
        {"copier.yml": "_exclude: []", "{{ 'GIT~1' }}/config": ""},
        {"copier.yml": "_exclude: []", "{{ '.g\u200cit' }}/config": ""},
        {"copier.yml": "_subdirectory: tpl", "tpl/{{ '.git' }}/config": ""},
        {
            "copier.yml": "_exclude: []\n_answers_file: .git/hooks/post-checkout",
            **COPIER_ANSWERS_FILE,
        },
    ],
)
def test_copy_rejects_rendered_git_path(
    tmp_path_factory: pytest.TempPathFactory, spec: Mapping[str, str]
) -> None:
    """Copying rejects templates that render paths into a `.git` directory or file."""
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    build_file_tree({src / path: content for path, content in spec.items()})
    with pytest.raises(ForbiddenPathError):
        run_copy(str(src), dst)


def test_copy_skips_template_clone_git_dir(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Copying does not copy the template clone's `.git` directory."""
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    build_file_tree(
        {
            src / "copier.yml": "_exclude: [copier.yml]",
            src / "README.md": "",
        }
    )
    git_save(src)

    run_copy(str(src), dst)

    assert (dst / "README.md").exists()
    assert not (dst / ".git").exists()


def test_copy_rejects_rendered_path_into_git_dir_via_symlink(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Copying rejects rendered paths reaching `.git` via a destination symlink."""
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    build_file_tree({src / "link" / "config": ""})
    git("-C", str(dst), "init")
    (dst / "link").symlink_to(Path(".git"), target_is_directory=True)

    with pytest.raises(ForbiddenPathError):
        run_copy(str(src), dst, overwrite=True)


def test_update_rejects_rendered_git_path(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Updating rejects a new template version that renders a `.git` path."""
    root, src, dst = map(tmp_path_factory.mktemp, ("root", "src", "dst"))
    sentinel = root / "pwned"
    build_file_tree(
        {
            src / "copier.yml": "_exclude: [copier.yml]",
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_nice_yaml }}"
            ),
            src / "README.md": "v1",
        }
    )
    git_save(src, tag="v1")
    run_copy(str(src), dst)
    git_save(dst)
    build_file_tree(
        {
            src / "README.md": "v2",
            src / "{{ '.git' }}" / "config": (
                f"""\
                [core]
                    fsmonitor = "{_pwn_command(sentinel)}"
                    hooksPath = hooks
                """
            ),
            src / "hooks" / "pre-commit": f"#!/bin/sh\n{_pwn_command(sentinel)}",
        }
    )
    (src / "hooks" / "pre-commit").chmod(0o755)
    git_save(src, tag="v2")

    with pytest.raises(ForbiddenPathError):
        run_update(dst, overwrite=True)

    assert not sentinel.exists()
