"""Tests for the Mercurial VCS backend.

These tests are skipped when the `hg` executable is not available, so the test
suite remains runnable on machines that only have Git installed.
"""

from __future__ import annotations

import shutil
from collections.abc import Iterator, Mapping
from pathlib import Path, PurePosixPath

import pytest
from plumbum import local
from plumbum.commands.base import BaseCommand

from copier import run_copy, run_update
from copier._subproject import Subproject
from copier._template import Template
from copier._vcs import backend_for, detect_backend_for_path
from copier._vcs.hg import HgBackend, get_repo
from copier.errors import UserMessageError

from .helpers import build_file_tree, git, git_save

pytestmark = pytest.mark.skipif(
    shutil.which("hg") is None, reason="Mercurial is not installed"
)


@pytest.fixture
def hg() -> Iterator[BaseCommand]:
    """Run `hg` with an isolated, user-independent configuration."""
    yield local["hg"].with_env(
        HGUSER="Copier <copier@copier>",
        HGRCPATH="",
    )


def _hg_init(hg: BaseCommand, path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    hg("init", str(path))


def _hg_commit(
    hg: BaseCommand, path: Path, message: str, tag: str | None = None
) -> None:
    hg("--cwd", str(path), "addremove")
    hg("--cwd", str(path), "commit", "-m", message)
    if tag:
        hg("--cwd", str(path), "tag", tag)


def test_get_repo_with_hg_prefix() -> None:
    assert get_repo("hg+https://example.org/repo") == "https://example.org/repo"


def test_get_repo_with_ssh_hg_prefix() -> None:
    assert get_repo("ssh://hg@example.org/repo") == "ssh://hg@example.org/repo"


def test_get_repo_with_local_repository(tmp_path: Path, hg: BaseCommand) -> None:
    _hg_init(hg, tmp_path)
    assert get_repo(str(tmp_path)) == tmp_path.as_posix()


def test_get_repo_with_plain_https_url() -> None:
    # Mercurial URLs have no distinctive suffix, so a bare https URL is not
    # recognised as a Mercurial repository on its own.
    assert get_repo("https://example.org/repo") is None


def test_get_repo_with_plain_directory(tmp_path: Path) -> None:
    assert get_repo(str(tmp_path)) is None


def test_backend_is_registered() -> None:
    assert backend_for("hg").name == "hg"


def test_is_in_repo_in_hg_repository(tmp_path: Path, hg: BaseCommand) -> None:
    _hg_init(hg, tmp_path)
    assert HgBackend.is_in_repo(tmp_path)


def test_is_in_repo_outside_hg_repository(tmp_path: Path) -> None:
    assert not HgBackend.is_in_repo(tmp_path)


def test_detect_backend_for_path_in_hg_repository(
    tmp_path: Path, hg: BaseCommand
) -> None:
    _hg_init(hg, tmp_path)
    assert detect_backend_for_path(tmp_path) is HgBackend


def test_template_vcs_detects_hg(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "copier.yml": "a: 1\n"})
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "init")
    assert Template(url=str(tmp_path)).vcs == "hg"


def test_subproject_vcs_detects_hg(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "a.txt": "a\n"})
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "init")
    assert Subproject(local_abspath=tmp_path).vcs == "hg"


def test_commit_and_commit_hash(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "a.txt": "a\n"})
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "init")
    backend = backend_for("hg")
    full = backend.commit_hash(tmp_path)
    assert full is not None and len(full) == 40
    assert backend.commit(tmp_path) == full[:12]


def test_version_from_tag(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "a.txt": "a\n"})
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "release", tag="1.2.3")
    version = backend_for("hg").version(tmp_path)
    assert version is not None
    assert version.release == (1, 2, 3)


def test_is_dirty(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "a.txt": "a\n"})
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "init")
    backend = backend_for("hg")
    assert not backend.is_dirty(tmp_path)
    build_file_tree({tmp_path / "a.txt": "changed\n"})
    assert backend.is_dirty(tmp_path)


def test_index_modes(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "plain.txt": "x\n", tmp_path / "run.sh": "#!/bin/sh\n"})
    (tmp_path / "run.sh").chmod(0o755)
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "init")
    modes = backend_for("hg").index_modes(tmp_path)
    assert modes[PurePosixPath("plain.txt")] == 0o644
    assert modes[PurePosixPath("run.sh")] & 0o111


def test_get_latest_tag(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "a.txt": "a\n"})
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "v1", tag="1.0.0")
    build_file_tree({tmp_path / "a.txt": "b\n"})
    _hg_commit(hg, tmp_path, "v2", tag="2.0.0")
    assert backend_for("hg").get_latest_tag(str(tmp_path)) == "2.0.0"


def test_get_latest_tag_ignores_prereleases(tmp_path: Path, hg: BaseCommand) -> None:
    build_file_tree({tmp_path / "a.txt": "a\n"})
    _hg_init(hg, tmp_path)
    _hg_commit(hg, tmp_path, "stable", tag="1.0.0")
    build_file_tree({tmp_path / "a.txt": "b\n"})
    _hg_commit(hg, tmp_path, "pre", tag="2.0.0rc1")
    backend = backend_for("hg")
    assert backend.get_latest_tag(str(tmp_path)) == "1.0.0"
    assert backend.get_latest_tag(str(tmp_path), use_prereleases=True) == "2.0.0rc1"


def test_run_copy_from_hg_template(tmp_path: Path, hg: BaseCommand) -> None:
    src = tmp_path / "template"
    build_file_tree(
        {
            src / "copier.yml": "name:\n  type: str\n",
            src / "hello.txt.jinja": "Hello {{ name }}\n",
        }
    )
    _hg_init(hg, src)
    _hg_commit(hg, src, "init", tag="1.0.0")
    dst = tmp_path / "out"
    run_copy(f"hg+{src}", dst, data={"name": "World"}, defaults=True, quiet=True)
    assert (dst / "hello.txt").read_text() == "Hello World\n"
    # Mercurial metadata must not leak into the rendered project.
    assert not (dst / ".hg").exists()


def _make_hg_template(src: Path, greeting: str) -> None:
    """Write an hg template rendering a greeting file and an answers file."""
    build_file_tree(
        {
            src / "copier.yml": "name:\n  type: str\n",
            src / "greeting.txt.jinja": greeting,
            src / ".copier-answers.yml.jinja": "{{ _copier_answers|tojson }}\n",
        }
    )


def _copy_and_commit(hg: BaseCommand, src: Path, proj: Path) -> None:
    """Copy the hg template into an hg-tracked project and commit it."""
    run_copy(f"hg+{src}", proj, data={"name": "World"}, defaults=True, quiet=True)
    _hg_init(hg, proj)
    _hg_commit(hg, proj, "initial")


def test_run_update_hg_applies_template_changes(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src = tmp_path / "template"
    _make_hg_template(src, "Hello {{ name }}\nline2\nline3\n")
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    proj = tmp_path / "proj"
    _copy_and_commit(hg, src, proj)
    # Evolve the template.
    build_file_tree(
        {src / "greeting.txt.jinja": "Hello {{ name }}\nline2 changed\nline3\n"}
    )
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "greeting.txt").read_text() == "Hello World\nline2 changed\nline3\n"


def test_run_update_hg_preserves_user_changes(tmp_path: Path, hg: BaseCommand) -> None:
    src = tmp_path / "template"
    _make_hg_template(src, "Hello {{ name }}\nline2\nline3\nline4\n")
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    proj = tmp_path / "proj"
    _copy_and_commit(hg, src, proj)
    # User edits their own line and commits.
    build_file_tree({proj / "greeting.txt": "Hello World\nline2\nline3\nline4 user\n"})
    _hg_commit(hg, proj, "user edit")
    # Template changes a different line.
    build_file_tree(
        {src / "greeting.txt.jinja": "Hello {{ name }}\nline2 tpl\nline3\nline4\n"}
    )
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (
        proj / "greeting.txt"
    ).read_text() == "Hello World\nline2 tpl\nline3\nline4 user\n"


def test_run_update_hg_conflict_writes_markers_and_fails(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src = tmp_path / "template"
    _make_hg_template(src, "Hello {{ name }}\nline2\nline3\n")
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    proj = tmp_path / "proj"
    _copy_and_commit(hg, src, proj)
    # Both sides change the same line.
    build_file_tree({proj / "greeting.txt": "Hello World\nline2 user\nline3\n"})
    _hg_commit(hg, proj, "user edit")
    build_file_tree(
        {src / "greeting.txt.jinja": "Hello {{ name }}\nline2 tpl\nline3\n"}
    )
    _hg_commit(hg, src, "v2", tag="2.0.0")
    with pytest.raises(UserMessageError, match="updated with conflict markers"):
        run_update(proj, defaults=True, overwrite=True, quiet=True)
    content = (proj / "greeting.txt").read_text()
    assert "<<<<<<< before updating" in content
    assert ">>>>>>> after updating" in content


def test_run_update_hg_deletes_file_removed_from_template(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src = tmp_path / "template"
    build_file_tree(
        {
            src / "copier.yml": "name:\n  type: str\n",
            src / "greeting.txt.jinja": "Hello {{ name }}\n",
            src / "extra.txt.jinja": "extra\n",
            src / ".copier-answers.yml.jinja": "{{ _copier_answers|tojson }}\n",
        }
    )
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    proj = tmp_path / "proj"
    _copy_and_commit(hg, src, proj)
    assert (proj / "extra.txt").exists()
    (src / "extra.txt.jinja").unlink()
    _hg_commit(hg, src, "v2 drop extra", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert not (proj / "extra.txt").exists()


def test_run_update_mercurial_template_into_git_project(
    tmp_path: Path, hg: BaseCommand
) -> None:
    """An hg template can update a git-tracked project (cross-VCS update)."""
    src = tmp_path / "template"
    _make_hg_template(src, "Hello {{ name }}\nline2\n")
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    proj = tmp_path / "proj"
    run_copy(f"hg+{src}", proj, data={"name": "World"}, defaults=True, quiet=True)
    git_save(proj)
    build_file_tree({src / "greeting.txt.jinja": "Hello {{ name }}\nline2 changed\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "greeting.txt").read_text() == "Hello World\nline2 changed\n"


def test_run_update_git_template_into_mercurial_project(
    tmp_path: Path, hg: BaseCommand
) -> None:
    """A git template can update an hg-tracked project (cross-VCS update)."""
    src = tmp_path / "template"
    _make_hg_template(src, "Hello {{ name }}\nline2\n")
    git_save(src, tag="1.0.0")
    proj = tmp_path / "proj"
    run_copy(str(src), proj, data={"name": "World"}, defaults=True, quiet=True)
    _hg_init(hg, proj)
    _hg_commit(hg, proj, "initial")
    build_file_tree({src / "greeting.txt.jinja": "Hello {{ name }}\nline2 changed\n"})
    with local.cwd(src):
        git("commit", "-am", "v2")
        git("tag", "2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "greeting.txt").read_text() == "Hello World\nline2 changed\n"


def _template_with(
    hg: BaseCommand, src: Path, files: Mapping[str | Path, str | bytes | Path]
) -> None:
    """Write an hg template from `files`, with the answers file, and tag v1."""
    spec: dict[str | Path, str | bytes | Path] = {
        src / "copier.yml": "name:\n  type: str\n",
        src / ".copier-answers.yml.jinja": "{{ _copier_answers|tojson }}\n",
        **files,
    }
    build_file_tree(spec)
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")


def _init_project(hg: BaseCommand, src: Path, proj: Path) -> None:
    run_copy(f"hg+{src}", proj, data={"name": "World"}, defaults=True, quiet=True)
    _hg_init(hg, proj)
    _hg_commit(hg, proj, "initial")


def test_run_update_hg_binary_template_change(tmp_path: Path, hg: BaseCommand) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    _template_with(hg, src, {src / "data.bin": b"\x00\x01v1\n"})
    _init_project(hg, src, proj)
    build_file_tree({src / "data.bin": b"\x00\x01v2\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "data.bin").read_bytes() == b"\x00\x01v2\n"


def test_run_update_hg_binary_conflict_keeps_user_version(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    _template_with(hg, src, {src / "data.bin": b"\x00\x01v1\n"})
    _init_project(hg, src, proj)
    build_file_tree({proj / "data.bin": b"\x00\x01user\n"})
    _hg_commit(hg, proj, "user edit")
    build_file_tree({src / "data.bin": b"\x00\x01tpl\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    with pytest.raises(UserMessageError, match="left as your version"):
        run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "data.bin").read_bytes() == b"\x00\x01user\n"


def test_run_update_hg_retargets_symlink(tmp_path: Path, hg: BaseCommand) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    build_file_tree(
        {
            src / "copier.yml": "_preserve_symlinks: true\n",
            src / "a.txt": "A\n",
            src / "b.txt": "B\n",
            src / "link.txt": Path("a.txt"),
            src / ".copier-answers.yml.jinja": "{{ _copier_answers|tojson }}\n",
        }
    )
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    run_copy(f"hg+{src}", proj, defaults=True, quiet=True)
    assert (proj / "link.txt").readlink() == Path("a.txt")
    _hg_init(hg, proj)
    _hg_commit(hg, proj, "initial")
    (src / "link.txt").unlink()
    (src / "link.txt").symlink_to("b.txt")
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "link.txt").is_symlink()
    assert (proj / "link.txt").readlink() == Path("b.txt")


def test_run_update_hg_pretend_touches_nothing(tmp_path: Path, hg: BaseCommand) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    _template_with(hg, src, {src / "g.txt.jinja": "Hello {{ name }}\nv1\n"})
    _init_project(hg, src, proj)
    build_file_tree({src / "g.txt.jinja": "Hello {{ name }}\nv2\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True, pretend=True)
    assert (proj / "g.txt").read_text() == "Hello World\nv1\n"


def test_run_update_hg_conflict_rej_writes_rej_and_fails(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    _template_with(hg, src, {src / "g.txt.jinja": "Hello {{ name }}\nline2\nline3\n"})
    _init_project(hg, src, proj)
    build_file_tree({proj / "g.txt": "Hello World\nline2 user\nline3\n"})
    _hg_commit(hg, proj, "user edit")
    build_file_tree({src / "g.txt.jinja": "Hello {{ name }}\nline2 tpl\nline3\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    with pytest.raises(UserMessageError, match=r"written to `\.rej` files"):
        run_update(proj, defaults=True, overwrite=True, quiet=True, conflict="rej")
    # The working file keeps the user's version, without conflict markers.
    content = (proj / "g.txt").read_text()
    assert "<<<<<<<" not in content
    assert "line2 user" in content
    # Rejected hunk is written to the sidecar.
    rej = proj / "g.txt.rej"
    assert rej.is_file()
    assert "line2 tpl" in rej.read_text()


def test_run_update_hg_conflict_rej_no_conflict(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    _template_with(hg, src, {src / "g.txt.jinja": "Hello {{ name }}\nv1\n"})
    _init_project(hg, src, proj)
    build_file_tree({src / "g.txt.jinja": "Hello {{ name }}\nv2\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True, conflict="rej")
    assert (proj / "g.txt").read_text() == "Hello World\nv2\n"
    assert not list(proj.glob("*.rej"))


def test_run_update_hg_conflict_rej_binary_keeps_user_version(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    _template_with(hg, src, {src / "data.bin": b"\x00\x01v1\n"})
    _init_project(hg, src, proj)
    build_file_tree({proj / "data.bin": b"\x00\x01user\n"})
    _hg_commit(hg, proj, "user edit")
    build_file_tree({src / "data.bin": b"\x00\x01tpl\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    with pytest.raises(UserMessageError):
        run_update(proj, defaults=True, overwrite=True, quiet=True, conflict="rej")
    assert (proj / "data.bin").read_bytes() == b"\x00\x01user\n"


def test_run_update_hg_conflict_rej_partial_hunks(
    tmp_path: Path, hg: BaseCommand
) -> None:
    """Non-conflicting hunks are applied; only the rejected one goes to .rej."""
    src, proj = tmp_path / "template", tmp_path / "proj"
    body = "".join(f"line{i}\n" for i in range(1, 21))
    _template_with(hg, src, {src / "g.txt.jinja": body})
    _init_project(hg, src, proj)
    lines = (proj / "g.txt").read_text().splitlines()
    lines[1] = "line2 USER"
    build_file_tree({proj / "g.txt": "\n".join(lines) + "\n"})
    _hg_commit(hg, proj, "user edit")
    tpl_lines = body.splitlines()
    tpl_lines[0] = "line1 TPL"
    tpl_lines[17] = "line18 TPL"
    build_file_tree({src / "g.txt.jinja": "\n".join(tpl_lines) + "\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    with pytest.raises(UserMessageError, match=r"written to `\.rej` files"):
        run_update(proj, defaults=True, overwrite=True, quiet=True, conflict="rej")
    content = (proj / "g.txt").read_text()
    assert "line18 TPL" in content  # applied hunk
    assert "line1\n" in content  # rejected hunk left untouched
    rej = (proj / "g.txt.rej").read_text()
    assert "line1 TPL" in rej
    assert "line18 TPL" not in rej


def test_run_update_hg_conflict_rej_symlink_keeps_user_version(
    tmp_path: Path, hg: BaseCommand
) -> None:
    src, proj = tmp_path / "template", tmp_path / "proj"
    build_file_tree(
        {
            src / "copier.yml": "_preserve_symlinks: true\n",
            src / "a.txt": "A\n",
            src / "b.txt": "B\n",
            src / "c.txt": "C\n",
            src / "link.txt": Path("a.txt"),
            src / ".copier-answers.yml.jinja": "{{ _copier_answers|tojson }}\n",
        }
    )
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    run_copy(f"hg+{src}", proj, defaults=True, quiet=True)
    _hg_init(hg, proj)
    _hg_commit(hg, proj, "initial")
    (proj / "link.txt").unlink()
    (proj / "link.txt").symlink_to("c.txt")
    _hg_commit(hg, proj, "user retarget")
    (src / "link.txt").unlink()
    (src / "link.txt").symlink_to("b.txt")
    _hg_commit(hg, src, "v2", tag="2.0.0")
    with pytest.raises(UserMessageError, match="left as your version"):
        run_update(proj, defaults=True, overwrite=True, quiet=True, conflict="rej")
    assert (proj / "link.txt").readlink() == Path("c.txt")
    assert not list(proj.glob("*.rej"))


def _hg_save(hg: BaseCommand, path: Path, tag: str | None = None) -> None:
    _hg_init(hg, path)
    _hg_commit(hg, path, tag or "save", tag=tag)


def test_run_update_hg_uses_updated_skip_answers(
    tmp_path: Path, hg: BaseCommand
) -> None:
    """`skip_if_exists` is evaluated against the answers migrated during update."""
    src, proj = tmp_path / "template", tmp_path / "proj"
    build_file_tree(
        {
            src / "copier.yml": (
                'kept_file: first.txt\n_skip_if_exists:\n  - "{{ kept_file }}"\n'
            ),
            src / ".copier-answers.yml.jinja": "{{ _copier_answers|tojson }}\n",
            src / "first.txt": "template v1\n",
            src / "second.txt": "template v1\n",
            src / "other.txt": "other\n",
        }
    )
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    run_copy(
        f"hg+{src}", proj, data={"kept_file": "first.txt"}, defaults=True, quiet=True
    )
    build_file_tree({proj / "second.txt": "user content\n"})
    (proj / "other.txt").unlink()
    _hg_save(hg, proj)
    build_file_tree(
        {src / "first.txt": "template v2\n", src / "second.txt": "template v2\n"}
    )
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(
        proj,
        data={"kept_file": "second.txt"},
        defaults=True,
        overwrite=True,
        quiet=True,
    )
    assert (proj / "first.txt").read_text() == "template v2\n"
    assert (proj / "second.txt").read_text() == "user content\n"
    assert not (proj / "other.txt").exists()


def test_run_update_hg_recreates_deleted_skip_file(
    tmp_path: Path, hg: BaseCommand
) -> None:
    """A `skip_if_exists` file deleted by the user is recreated on update."""
    src, proj = tmp_path / "template", tmp_path / "proj"
    build_file_tree(
        {
            src / "copier.yml": (
                "directory: default-directory\n"
                '_skip_if_exists:\n  - "{{ directory }}/keep.txt"\n'
            ),
            src / ".copier-answers.yml.jinja": "{{ _copier_answers|tojson }}\n",
            src / "{{ directory }}" / "keep.txt": "template v1\n",
            src / "other.txt": "other v1\n",
        }
    )
    _hg_init(hg, src)
    _hg_commit(hg, src, "v1", tag="1.0.0")
    run_copy(f"hg+{src}", proj, data={"directory": "app"}, defaults=True, quiet=True)
    (proj / "app" / "keep.txt").unlink()
    _hg_save(hg, proj)
    build_file_tree(
        {
            src / "{{ directory }}" / "keep.txt": "template v2\n",
            src / "other.txt": "other v2\n",
        }
    )
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "app" / "keep.txt").read_text() == "template v2\n"


def test_run_update_hg_project_in_repo_subdirectory(
    tmp_path: Path, hg: BaseCommand
) -> None:
    """Updating a project that lives in a subdirectory of an hg repo works."""
    src, repo = tmp_path / "template", tmp_path / "repo"
    proj = repo / "sub"
    _template_with(
        hg,
        src,
        {src / "g.txt.jinja": "v1\n", src / "other.txt": "other v1\n"},
    )
    repo.mkdir()
    _hg_init(hg, repo)
    run_copy(f"hg+{src}", proj, data={"name": "World"}, defaults=True, quiet=True)
    (proj / "other.txt").unlink()
    _hg_commit(hg, repo, "initial")
    build_file_tree({src / "g.txt.jinja": "v2\n", src / "other.txt": "other v2\n"})
    _hg_commit(hg, src, "v2", tag="2.0.0")
    run_update(proj, defaults=True, overwrite=True, quiet=True)
    assert (proj / "g.txt").read_text() == "v2\n"
    assert not (proj / "other.txt").exists()
