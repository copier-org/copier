from __future__ import annotations

import platform
import stat
from pathlib import Path
from shutil import rmtree
from textwrap import dedent
from typing import Literal

import pexpect
import pytest
from inline_snapshot import snapshot
from packaging.version import Version
from plumbum import local

from copier._cli import CopierApp
from copier._main import Worker, run_copy, run_update
from copier._tools import split_nul
from copier._types import VcsRef
from copier._user_data import load_answersfile_data
from copier._vcs import get_git_version
from copier.errors import UserMessageError

from .helpers import (
    BRACKET_ENVOPS_JSON,
    COPIER_CMD,
    COPIER_PATH,
    SUFFIX_TMPL,
    Spawn,
    build_file_tree,
    git,
    git_init,
    git_save,
)


@pytest.mark.impure
def test_updatediff(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    # Prepare repo bundle
    repo = src / "repo"
    bundle = src / "demo_updatediff_repo.bundle"
    last_commit = ""
    build_file_tree(
        {
            (repo / ".copier-answers.yml.jinja"): (
                """\
                # Changes here will be overwritten by Copier
                {{ _copier_answers|to_nice_yaml }}
                """
            ),
            (repo / "copier.yml"): (
                """\
                _envops:
                    "keep_trailing_newline": True
                project_name: to become a pirate
                author_name: Guybrush
                """
            ),
            (repo / "README.txt.jinja"): (
                """
                Let me introduce myself.

                My name is {{author_name}}, and my project is {{project_name}}.

                Thanks for your attention.
                """
            ),
        }
    )
    with local.cwd(repo):
        git("init")
        git("add", ".")
        git("commit", "-m", "Guybrush wants to be a pirate")
        git("tag", "v0.0.1")
    build_file_tree(
        {
            (repo / "copier.yml"): (
                """\
                _envops:
                    "keep_trailing_newline": True
                project_name: to become a pirate
                author_name: Guybrush
                _migrations:
                    -   version: v0.0.1
                        when: "{{ _stage == 'before' }}"
                        command: touch before-v0.0.1
                    -   version: v0.0.1
                        when: "{{ _stage == 'after' }}"
                        command: touch after-v0.0.1
                    -   version: v0.0.2
                        when: "{{ _stage == 'before' }}"
                        command: touch before-v0.0.2
                    -   version: v0.0.2
                        when: "{{ _stage == 'after' }}"
                        command: touch after-v0.0.2
                    -   version: v1.0.0
                        when: "{{ _stage == 'before' }}"
                        command: touch before-v1.0.0
                    -   version: v1.0.0
                        when: "{{ _stage == 'after' }}"
                        command: touch after-v1.0.0
                """
            ),
        }
    )
    with local.cwd(repo):
        git("init")
        git("add", ".")
        git("commit", "-m", "Add migrations")
        git("tag", "v0.0.2")
    build_file_tree(
        {
            (repo / "copier.yml"): (
                """\
                _envops:
                    "keep_trailing_newline": True
                project_name: to rule
                author_name: Elaine
                _migrations:
                    -   version: v0.0.1
                        when: "{{ _stage == 'before' }}"
                        command: touch before-v0.0.1
                    -   version: v0.0.1
                        when: "{{ _stage == 'after' }}"
                        command: touch after-v0.0.1
                    -   version: v0.0.2
                        when: "{{ _stage == 'before' }}"
                        command: touch before-v0.0.2
                    -   version: v0.0.2
                        when: "{{ _stage == 'after' }}"
                        command: touch after-v0.0.2
                    -   version: v1.0.0
                        when: "{{ _stage == 'before' }}"
                        command: touch before-v1.0.0
                    -   version: v1.0.0
                        when: "{{ _stage == 'after' }}"
                        command: touch after-v1.0.0
                """
            ),
            (repo / "README.txt.jinja"): (
                """
                Let me introduce myself.

                My name is {{author_name}}.

                My project is {{project_name}}.

                Thanks for your attention.
                """
            ),
        }
    )
    with local.cwd(repo):
        git("init")
        git("add", ".")
        git("commit", "-m", "Elaine wants to rule")
        git("bundle", "create", bundle, "--all")
        last_commit = git("describe", "--tags").strip()
    # Generate repo bundle
    target = dst / "target"
    readme = target / "README.txt"
    commit = git["commit", "--all"]
    # Run copier 1st time, with specific tag
    CopierApp.run(
        [
            "copier",
            "copy",
            str(bundle),
            str(target),
            "--defaults",
            "--overwrite",
            "--vcs-ref=v0.0.1",
        ],
        exit=False,
    )
    # Check it's copied OK
    assert load_answersfile_data(target) == {
        "_commit": "v0.0.1",
        "_src_path": str(bundle),
        "author_name": "Guybrush",
        "project_name": "to become a pirate",
    }
    assert readme.read_text() == dedent(
        """
        Let me introduce myself.

        My name is Guybrush, and my project is to become a pirate.

        Thanks for your attention.
        """
    )
    # Init destination as a new independent git repo
    with local.cwd(target):
        git("init")
        # Commit changes
        git("add", ".")
        commit("-m", "hello world")
        # Emulate the user modifying the README by hand
        readme.write_text(
            dedent(
                """
                Let me introduce myself.

                My name is Guybrush, and my project is to become a pirate.

                Thanks for your grog.
                """
            )
        )
        commit("-m", "I prefer grog")
        # Update target to latest tag and check it's updated in answers file
        CopierApp.run(["copier", "update", "--defaults", "--UNSAFE"], exit=False)
        assert load_answersfile_data(target) == {
            "_commit": "v0.0.2",
            "_src_path": str(bundle),
            "author_name": "Guybrush",
            "project_name": "to become a pirate",
        }
        # Check migrations were executed properly
        assert not (target / "before-v0.0.1").is_file()
        assert not (target / "after-v0.0.1").is_file()
        assert (target / "before-v0.0.2").is_file()
        assert (target / "after-v0.0.2").is_file()
        (target / "before-v0.0.2").unlink()
        (target / "after-v0.0.2").unlink()
        assert not (target / "before-v1.0.0").is_file()
        assert not (target / "after-v1.0.0").is_file()
        commit("-m", "Update template to v0.0.2")
        # Update target to latest commit, which is still untagged
        CopierApp.run(
            ["copier", "update", "--defaults", "--vcs-ref=HEAD"],
            exit=False,
        )
        # Check no new migrations were executed
        assert not (target / "before-v0.0.1").is_file()
        assert not (target / "after-v0.0.1").is_file()
        assert not (target / "before-v0.0.2").is_file()
        assert not (target / "after-v0.0.2").is_file()
        assert not (target / "before-v1.0.0").is_file()
        assert not (target / "after-v1.0.0").is_file()
        # Check it's updated OK
        assert load_answersfile_data(target) == {
            "_commit": last_commit,
            "_src_path": str(bundle),
            "author_name": "Guybrush",
            "project_name": "to become a pirate",
        }
        assert readme.read_text() == dedent(
            """
            Let me introduce myself.

            My name is Guybrush.

            My project is to become a pirate.

            Thanks for your grog.
            """
        )
        commit("-m", f"Update template to {last_commit}")
        assert not git("status", "--porcelain")
        # No more updates exist, so updating again should change nothing
        CopierApp.run(
            ["copier", "update", "--defaults", "--vcs-ref=HEAD"],
            exit=False,
        )
        assert not git("status", "--porcelain")
        # If I change an option, it updates properly
        run_update(
            data={"author_name": "Largo LaGrande", "project_name": "to steal a lot"},
            defaults=True,
            overwrite=True,
            vcs_ref="HEAD",
        )
        assert readme.read_text() == dedent(
            """
            Let me introduce myself.

            My name is Largo LaGrande.

            My project is to steal a lot.

            Thanks for your grog.
            """
        )
        commit("-m", "Subproject evolved")
        # Reapply template ignoring subproject evolution
        Worker(
            data={"author_name": "Largo LaGrande", "project_name": "to steal a lot"},
            defaults=True,
            overwrite=True,
            vcs_ref="HEAD",
        ).run_copy()
        assert readme.read_text() == dedent(
            """
            Let me introduce myself.

            My name is Largo LaGrande.

            My project is to steal a lot.

            Thanks for your attention.
            """
        )


@pytest.mark.xfail(
    get_git_version() >= Version("2.55.0"),
    reason=(
        "Git v2.55.0+ no longer supports `--inter-hunk-context=-1` "
        "(https://github.com/copier-org/copier/issues/2759)"
    ),
)
# This fails on Windows because there's some problem while detecting
# the diff. It seems like an older Git version were being used, while
# that's not the case...
# FIXME Some generous Windows power user please fix this test!
@pytest.mark.xfail(
    condition=platform.system() == "Windows", reason="Git broken on Windows?"
)
def test_commit_hooks_respected(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Commit hooks are taken into account when producing the update diff."""
    src, dst1, dst2 = map(tmp_path_factory.mktemp, ("src", "dst1", "dst2"))
    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": (
                    f"""
                    _envops: {BRACKET_ENVOPS_JSON}
                    _templates_suffix: {SUFFIX_TMPL}
                    _tasks:
                        - git init
                        - chmod +x .githooks/pre-commit
                        - git config core.hooksPath .githooks
                        - .githooks/pre-commit || true
                    what: grog
                    """
                ),
                # Minimal pre-commit hook that reformats `life.yml` and fails the
                # commit when it changed the file, like formatters run by
                # pre-commit frameworks do
                ".githooks/pre-commit": (
                    r"""\
                    #!/bin/sh
                    git ls-files --error-unmatch life.yml > /dev/null 2>&1 || exit 0
                    sed 's/^\(Line [0-9.]*\):[[:space:]]*/\1: /' life.yml > life.yml.fmt
                    if cmp -s life.yml life.yml.fmt; then
                        rm life.yml.fmt
                    else
                        mv life.yml.fmt life.yml
                        exit 1
                    fi
                    """
                ),
                "[[ _copier_conf.answers_file ]].tmpl": (
                    """
                    [[ _copier_answers|to_nice_yaml ]]
                    """
                ),
                "life.yml.tmpl": (
                    """\
                    # Following code should be reformatted by pre-commit after copying
                    Line 1:      hello
                    Line 2:      [[ what ]]
                    Line 3:      bye
                    """
                ),
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m", "feat: commit 1")
        git("tag", "v1")
    # Copy source template
    run_copy(
        src_path=str(src), dst_path=dst1, defaults=True, overwrite=True, unsafe=True
    )
    with local.cwd(dst1):
        life = Path("life.yml")
        git("add", ".")
        # 1st commit fails because pre-commit reformats life.yml
        git("commit", "-am", "feat: failed commit", retcode=1)
        # 2nd commit works because it's already formatted
        git("commit", "-am", "feat: copied v1")
        assert life.read_text() == dedent(
            """\
            # Following code should be reformatted by pre-commit after copying
            Line 1: hello
            Line 2: grog
            Line 3: bye
            """
        )
    # Evolve source template to v2
    with local.cwd(src):
        build_file_tree(
            {
                "life.yml.tmpl": (
                    """\
                    # Following code should be reformatted by pre-commit after copying
                    Line 1:     hello world
                    Line 2:     grow up
                    Line 3:     [[ what ]]
                    Line 4:     grow old
                    Line 5:     bye bye world
                    """
                ),
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m", "feat: commit 2")
        git("tag", "v2")
    # Update subproject to v2
    run_update(
        dst_path=dst1,
        defaults=True,
        overwrite=True,
        conflict="rej",
        context_lines=1,
        unsafe=True,
    )
    with local.cwd(dst1):
        git("commit", "-am", "feat: copied v2")
        assert life.read_text() == dedent(
            """\
            # Following code should be reformatted by pre-commit after copying
            Line 1: hello world
            Line 2: grow up
            Line 3: grog
            Line 4: grow old
            Line 5: bye bye world
            """
        )
        # No .rej files created (update diff was smart)
        assert not git("status", "--porcelain")
        # Subproject evolves
        life.write_text(
            dedent(
                """\
                Line 1: hello world
                Line 2: grow up
                Line 2.5: make friends
                Line 3: grog
                Line 4: grow old
                Line 4.5: no more work
                Line 5: bye bye world
                """
            )
        )
        git("commit", "-am", "chore: subproject is evolved")
    # A new subproject appears, which is a shallow clone of the 1st one.
    # Using file:// prefix to allow local shallow clones.
    git("clone", "--depth=1", f"file://{dst1}", dst2)
    with local.cwd(dst2):
        # Subproject re-updates just to change some values
        run_update(
            data={"what": "study"},
            defaults=True,
            overwrite=True,
            conflict="rej",
            context_lines=1,
            unsafe=True,
        )
        git("commit", "-am", "chore: re-updated to change values after evolving")
        # Subproject evolution was respected up to sane possibilities.
        # In an ideal world, this file would be exactly the same as what's written
        # a few lines above, just changing "grog" for "study". However, that's nearly
        # impossible to achieve, because each change hunk needs at least 1 line of
        # context to let git apply that patch smartly, and that context couldn't be
        # found because we changed data when updating, so the sanest thing we can
        # do is to provide a .rej file to notify those
        # unresolvable diffs. OTOH, some other changes are be applied.
        # If some day you are able to produce that ideal result, you should be
        # happy to modify these asserts.
        assert life.read_text() == dedent(
            """\
            Line 1: hello world
            Line 2: grow up
            Line 3: study
            Line 4: grow old
            Line 4.5: no more work
            Line 5: bye bye world
            """
        )
        # This time a .rej file is unavoidable
        assert Path(f"{life}.rej").is_file()


def test_post_checkout_hook_ignored(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Ignore post-checkout hook when conflicts are encountered."""
    # Prepare source template v1
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": (
                    f"""
                    _envops: {BRACKET_ENVOPS_JSON}
                    _templates_suffix: {SUFFIX_TMPL}
                    """
                ),
                "[[ _copier_conf.answers_file ]].tmpl": (
                    """
                    [[ _copier_answers|to_nice_yaml ]]
                    """
                ),
                "test.txt": "This is a file",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m", "feat: commit 1")
        git("tag", "v1")
    # Copy source template
    run_copy(
        src_path=str(src),
        dst_path=dst,
    )
    with local.cwd(dst):
        git("init")
        git("add", ".")
        # Commit initial copy
        git("commit", "-am", "feat: copied v1")
        # Introduce conflict
        Path("test.txt").write_text("This is a conflicting change")
        git("add", ".")
        git("commit", "-am", "feat: edit test.txt")
        # Add post-checkout hook that fails
        hook_file = Path(".git") / "hooks" / "post-checkout"
        hook_file.write_text("exit 1")
        hook_file.chmod(hook_file.stat().st_mode | stat.S_IXUSR)
    # Evolve source template to v2
    with local.cwd(src):
        build_file_tree(
            {
                "test.txt": "This is an edited file in v2",
            }
        )
        git("add", ".")
        git("commit", "-m", "feat: Update post-checkout")
        git("tag", "v2")
    # Update subproject to v2
    # No errors should be raised due to post-checkout hook
    run_update(
        dst_path=dst,
        overwrite=True,
    )


def test_update_from_tagged_to_head(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    # Build a template
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
                "example": "1",
            }
        )
        git("init")
        git("add", "-A")
        git("commit", "-m1")
        # Publish v1 release
        git("tag", "v1")
        # New commit, no release
        build_file_tree({"example": "2"})
        git("commit", "-am2")
        sha = git("rev-parse", "--short", "HEAD").strip()
    # Copy it without specifying version
    run_copy(src_path=str(src), dst_path=dst)
    example = dst / "example"
    assert example.read_text() == "1"
    assert load_answersfile_data(dst)["_commit"] == "v1"
    # Build repo on copy
    with local.cwd(dst):
        git("init")
        git("add", "-A")
        git("commit", "-m3")
    # Update project, it must let us do it
    run_update(dst, vcs_ref="HEAD", defaults=True, overwrite=True)
    assert example.read_text() == "2"
    assert load_answersfile_data(dst)["_commit"] == f"v1-1-g{sha}"


@pytest.mark.parametrize(
    ("old_tag", "next_tag"),
    [
        ("1.0.0.dev1", "1.0.0.dev2"),
        ("1.0.0a1", "1.0.0a2"),
        ("1.0.0", "1.0.1"),
        ("1.0.0.post1", "1.0.0.post2"),
    ],
)
def test_update_between_untagged_commits_around_new_tag(
    tmp_path_factory: pytest.TempPathFactory, old_tag: str, next_tag: str
) -> None:
    """Updating to a descendant commit is never a downgrade.

    The old commit is several commits past `old_tag`, while the new commit is
    only one commit past `next_tag`, which was created after the old commit.
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    build_file_tree(
        {
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_nice_yaml }}"
            ),
            src / "message.txt": "original",
        }
    )
    git_save(src, tag=old_tag)
    # The old commit is farther past its tag than the new commit will be
    # past the next tag; commit distance must not outweigh tag order.
    for _ in range(3):
        git_save(src, allow_empty=True)
    old_sha = git("-C", str(src), "rev-parse", "HEAD").strip()

    run_copy(str(src), dst, vcs_ref=old_sha)
    git_save(dst)

    git_save(src, tag=next_tag, allow_empty=True)
    # The new commit is only 1 commit past the new tag.
    build_file_tree({src / "message.txt": "updated"})
    git_save(src)
    new_sha = git("-C", str(src), "rev-parse", "HEAD").strip()

    run_update(dst, vcs_ref=new_sha, overwrite=True)
    assert (dst / "message.txt").read_text() == "updated"


def test_update_from_post_release_tag_to_descendant_commit(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A commit after a post-release tag is newer than that tag."""
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    build_file_tree(
        {
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_nice_yaml }}"
            ),
            src / "message.txt": "original",
        }
    )
    git_save(src, tag="1.0.0.post1")

    run_copy(str(src), dst, vcs_ref="1.0.0.post1")
    git_save(dst)

    build_file_tree({src / "message.txt": "updated"})
    git_save(src)
    for _ in range(2):
        git_save(src, allow_empty=True)
    new_sha = git("-C", src, "rev-parse", "HEAD").strip()

    run_update(dst, vcs_ref=new_sha, overwrite=True)
    assert (dst / "message.txt").read_text() == "updated"


def test_update_to_older_commit_is_a_downgrade(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    build_file_tree(
        {
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_nice_yaml }}"
            )
        }
    )
    git_save(src, tag="1.0.0.dev1")
    git_save(src, tag="1.0.0.dev2", allow_empty=True)
    git_save(src, allow_empty=True)
    newer_sha = git("-C", str(src), "rev-parse", "HEAD").strip()

    run_copy(str(src), dst, vcs_ref=newer_sha)
    git_save(dst)

    with pytest.raises(UserMessageError, match="Downgrades are not supported"):
        run_update(dst, vcs_ref="1.0.0.dev1", overwrite=True, unsafe=True)


@pytest.mark.parametrize("subproject_path", [Path(), Path("subproject")])
@pytest.mark.parametrize("skip_pattern", ["skip_me", "/skip_me"])
def test_skip_update(
    tmp_path_factory: pytest.TempPathFactory,
    skip_pattern: str,
    subproject_path: Path,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    dst_subproject = dst / subproject_path
    with local.cwd(src):
        build_file_tree(
            {
                "copier.yaml": f"_skip_if_exists: ['{skip_pattern}']",
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "skip_me": "1",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "1.0.0")
    run_copy(str(src), dst_subproject, defaults=True, overwrite=True)
    skip_me = dst_subproject / "skip_me"
    answers = load_answersfile_data(dst_subproject)
    assert skip_me.read_text() == "1"
    assert answers["_commit"] == "1.0.0"
    skip_me.write_text("2")
    with local.cwd(dst):
        git("init")
        git("add", ".")
        git("commit", "-m1")
    with local.cwd(src):
        build_file_tree({"skip_me": "3"})
        git("commit", "-am2")
        git("tag", "2.0.0")
    run_update(dst_subproject, defaults=True, overwrite=True)
    answers = load_answersfile_data(dst_subproject)
    assert skip_me.read_text() == "2"
    assert answers["_commit"] == "2.0.0"
    assert not (dst_subproject / "skip_me.rej").exists()


@pytest.mark.parametrize(
    "file_name",
    (
        "skip_normal_file",
        pytest.param(
            "skip_unicode_âñ",
            marks=pytest.mark.xfail(
                platform.system() in {"Darwin", "Windows"},
                reason="OS without proper UTF-8 filesystem.",
            ),
        ),
        "skip file with whitespace",
        " skip_leading_whitespace",
        "skip_trailing_whitespace ",
        "   skip_multi_whitespace   ",
        pytest.param(
            "\tskip_other_whitespace\t\\t",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            "\a\f\n\t\vskip_control\a\f\n\t\vcharacters\v\t\n\f\a",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            "skip_back\\slash",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            "!skip_special",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            "sk\\ip_with_backslash_in_skip_pattern",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
    ),
)
def test_skip_update_deleted(
    file_name: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """
    Ensure that paths in ``skip_if_exists`` are always recreated
    if they are absent before updating.
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "copier.yaml": "_skip_if_exists: ['*skip*', '*sk\\ip*']",
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                file_name: "1",
                "another_file": "foobar",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "1.0.0")
    run_copy(str(src), dst, defaults=True, overwrite=True)
    skip_me = dst / file_name
    answers = load_answersfile_data(dst)
    assert skip_me.read_text() == "1"
    assert answers["_commit"] == "1.0.0"
    skip_me.unlink()
    with local.cwd(dst):
        git("init")
        git("add", ".")
        git("commit", "-m1")
    run_update(dst, overwrite=True)
    assert skip_me.exists()
    assert skip_me.read_text() == "1"


@pytest.mark.parametrize(
    "file_name",
    (
        "normal_file",
        pytest.param(
            "unicode_âñ",
            marks=pytest.mark.xfail(
                platform.system() in {"Darwin", "Windows"},
                reason="OS without proper UTF-8 filesystem.",
            ),
        ),
        "file with whitespace",
        " leading_whitespace",
        "trailing_whitespace ",
        "   multi_whitespace   ",
        pytest.param(
            "\tother_whitespace\t\\t",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            # This param accounts for some limitations that would
            # otherwise make the test fail:
            #   * \r in path segment names is converted to \n by Jinja rendering,
            #     hence the rendered file would be named differently altogether.
            #   * The pathspec lib does not account for different kinds of escaped
            #     whitespace at the end of the pattern, only a space.
            #     If there are control characters at the end of the string
            #     that would be stripped by .strip(), the pattern would end
            #     in the backslash that should have escaped it.
            "\a\f\n\t\vcontrol\a\f\n\t\vcharacters\v\t\n\f\a",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            "back\\slash",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            "!special",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
        pytest.param(
            "dont_wildmatch*",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Disallowed characters in file name",
            ),
        ),
    ),
)
def test_update_deleted_path(
    file_name: str, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """
    Ensure that deleted paths are not regenerated during updates,
    even if the template has changes in that path.
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                file_name: "foo",
                "another_file": "foobar",
                "dont_wildmatch": "bar",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "1.0.0")
    run_copy(str(src), dst, defaults=True, overwrite=True)
    updated_file = dst / file_name
    dont_wildmatch = dst / "dont_wildmatch"
    answers = load_answersfile_data(dst)
    assert dont_wildmatch.read_text() == "bar"
    assert updated_file.read_text() == "foo"
    assert answers["_commit"] == "1.0.0"
    updated_file.unlink()
    with local.cwd(dst):
        git("init")
        git("add", ".")
        git("commit", "-m1")
    with local.cwd(src):
        build_file_tree({file_name: "bar", "dont_wildmatch": "baz"})
        git("commit", "-am2")
        git("tag", "2.0.0")
    run_update(dst, overwrite=True)
    assert dont_wildmatch.exists()
    assert dont_wildmatch.read_text() == "baz"
    assert not updated_file.exists()


def test_update_deleted_path_not_used_as_pattern(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """
    Test that user-deleted paths don't cause deletion of other paths matching
    the same pattern when updating a project.
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    build_file_tree(
        {
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_yaml }}"
            ),
            src / "test.txt": "remove",
            src / "foo" / "test.txt": "keep",
            src / "foo" / "bar" / "test.txt": "keep",
        }
    )
    git_save(src, message="initial commit")

    run_copy(str(src), dst)
    assert (dst / "test.txt").read_text() == "remove"
    assert (dst / "foo" / "test.txt").read_text() == "keep"
    assert (dst / "foo" / "bar" / "test.txt").read_text() == "keep"

    (dst / "test.txt").unlink()
    git_save(dst, message="remove test.txt")

    run_update(str(dst), overwrite=True)
    assert not (dst / "test.txt").exists()
    assert (dst / "foo" / "test.txt").read_text() == "keep"
    assert (dst / "foo" / "bar" / "test.txt").read_text() == "keep"


@pytest.mark.parametrize(
    "answers_file", [None, ".copier-answers.yml", ".custom.copier-answers.yaml"]
)
def test_overwrite_answers_file_always(
    tmp_path_factory: pytest.TempPathFactory, answers_file: str | None
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    with local.cwd(src):
        build_file_tree(
            {
                "copier.yaml": "question_1: true",
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "answer_1.jinja": "{{ question_1 }}",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "1")
        build_file_tree({"copier.yaml": "question_1: false"})
        git("commit", "-am2")
        git("tag", "2")
    # When copying, there's nothing to overwrite, overwrite=False shouldn't hang
    run_copy(str(src), dst, vcs_ref="1", defaults=True, answers_file=answers_file)
    with local.cwd(dst):
        git("init")
        git("add", ".")
        git("commit", "-m1")
        # When updating, the only thing to overwrite is the copier answers file,
        # which shouldn't ask, so also this shouldn't hang with overwrite=False
        run_update(defaults=True, overwrite=True, answers_file=answers_file)
    answers = load_answersfile_data(dst, answers_file or ".copier-answers.yml")
    assert answers["question_1"] is True
    assert answers["_commit"] == "2"
    assert (dst / "answer_1").read_text() == "True"


def test_file_removed(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    # Add a file in the template repo
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "1.txt": "content 1",
                Path("dir 2", "2.txt"): "content 2",
                Path("dir 3", "subdir 3", "3.txt"): "content 3",
                Path("dir 4", "subdir 4", "4.txt"): "content 4",
                Path("dir 5", "subdir 5", "5.txt"): "content 5",
                "toignore.txt": "should survive update",
            }
        )
        git("init")
        git("add", "-A")
        git("commit", "-m1")
        git("tag", "1")
    # Copy in subproject
    with local.cwd(dst):
        git("init")
        run_copy(str(src))
        # Subproject has an extra file
        build_file_tree(
            {
                "I.txt": "content I",
                Path("dir II", "II.txt"): "content II",
                Path("dir 3", "subdir III", "III.txt"): "content III",
                Path("dir 4", "subdir 4", "IV.txt"): "content IV",
            }
        )
        git("add", "-A")
        git("commit", "-m2")
    # All files exist
    assert (dst / ".copier-answers.yml").is_file()
    assert (dst / "1.txt").is_file()
    assert (dst / "dir 2" / "2.txt").is_file()
    assert (dst / "dir 3" / "subdir 3" / "3.txt").is_file()
    assert (dst / "dir 4" / "subdir 4" / "4.txt").is_file()
    assert (dst / "dir 5" / "subdir 5" / "5.txt").is_file()
    assert (dst / "toignore.txt").is_file()
    assert (dst / "I.txt").is_file()
    assert (dst / "dir II" / "II.txt").is_file()
    assert (dst / "dir 3" / "subdir III" / "III.txt").is_file()
    assert (dst / "dir 4" / "subdir 4" / "IV.txt").is_file()
    # Template removes file 1
    with local.cwd(src):
        Path("1.txt").unlink()
        rmtree("dir 2")
        rmtree("dir 3")
        rmtree("dir 4")
        rmtree("dir 5")
        build_file_tree({"6.txt": "content 6"})
        git("add", "-A")
        git("commit", "-m3")
        git("tag", "2")
    # Subproject updates
    with local.cwd(dst):
        Path(".gitignore").write_text("toignore.txt")
        git("add", ".gitignore")
        git("commit", "-m", "ignore file")
        with pytest.raises(
            UserMessageError, match="Enable overwrite to update a subproject."
        ):
            run_update(conflict="rej")
        run_update(conflict="rej", overwrite=True)
    # Check what must still exist
    assert (dst / ".copier-answers.yml").is_file()
    assert (dst / "I.txt").is_file()
    assert (dst / "dir II" / "II.txt").is_file()
    assert (dst / "dir 3" / "subdir III" / "III.txt").is_file()
    assert (dst / "dir 4" / "subdir 4" / "IV.txt").is_file()
    assert (dst / "6.txt").is_file()
    assert (dst / "toignore.txt").is_file()
    # Check what must not exist
    assert not (dst / "1.txt").exists()
    assert not (dst / "dir 2").exists()
    assert not (dst / "dir 3" / "subdir 3").exists()
    assert not (dst / "dir 4" / "subdir 4" / "4.txt").exists()
    assert not (dst / "dir 5").exists()


@pytest.mark.parametrize("interactive", [True, False])
def test_update_inline_changed_answers_and_questions(
    tmp_path_factory: pytest.TempPathFactory, interactive: bool, spawn: Spawn
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "copier.yml": "b: false",
                "content.jinja": """\
                    aaa
                    {%- if b %}
                    bbb
                    {%- endif %}
                    zzz
                    """,
            }
        )
        git("init")
        git("add", "-A")
        git("commit", "-m1")
        git("tag", "1")
        build_file_tree(
            {
                "copier.yml": dedent(
                    """\
                    b: false
                    c: false
                    """
                ),
                "content.jinja": """\
                    aaa
                    {%- if b %}
                    bbb
                    {%- endif %}
                    {%- if c %}
                    ccc
                    {%- endif %}
                    zzz
                    """,
            }
        )
        git("commit", "-am2")
        git("tag", "2")
    # Init project
    if interactive:
        tui = spawn(COPIER_PATH + ("copy", "-r1", str(src), str(dst)))
        tui.expect_exact("b (bool)")
        tui.expect_exact("(y/N)")
        tui.send("y")
        tui.expect_exact(pexpect.EOF)
    else:
        run_copy(str(src), dst, data={"b": True}, vcs_ref="1")
    assert "ccc" not in (dst / "content").read_text()
    with local.cwd(dst):
        git("init")
        git("add", "-A")
        git("commit", "-m1")
        # Project evolution
        Path("content").write_text(
            dedent(
                """\
                aaa
                bbb
                jjj
                zzz
                """
            )
        )
        git("commit", "-am2")
        # Update from template, inline, with answer changes
        if interactive:
            tui = spawn(COPIER_PATH + ("update", "--conflict=inline"))
            tui.expect_exact("b (bool)")
            tui.expect_exact("(Y/n)")
            tui.sendline()
            tui.expect_exact("c (bool)")
            tui.expect_exact("(y/N)")
            tui.send("y")
            tui.expect_exact(pexpect.EOF)
        else:
            run_update(
                data={"c": True}, defaults=True, overwrite=True, conflict="inline"
            )
        assert Path("content").read_text() == dedent(
            """\
            aaa
            bbb
            <<<<<<< before updating
            jjj
            =======
            ccc
            >>>>>>> after updating
            zzz
            """
        )


@pytest.mark.parametrize("conflict", ["rej", "inline"])
def test_update_in_repo_subdirectory(
    tmp_path_factory: pytest.TempPathFactory, conflict: Literal["rej", "inline"]
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    subdir = Path("subdir")

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "version.txt": "v1",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "v1")

    run_copy(str(src), dst / subdir)

    with local.cwd(dst):
        git("init")
        git("add", ".")
        git("commit", "-m1")

    assert (dst / subdir / ".copier-answers.yml").is_file()
    assert (dst / subdir / "version.txt").is_file()
    assert (dst / subdir / "version.txt").read_text() == "v1"

    with local.cwd(dst):
        build_file_tree({subdir / "version.txt": "v1 edited"})
        git("add", ".")
        git("commit", "-m1e")

    with local.cwd(src):
        build_file_tree({"version.txt": "v2"})
        git("add", ".")
        git("commit", "-m2")
        git("tag", "v2")

    run_update(dst / subdir, overwrite=True, conflict=conflict)

    assert (dst / subdir / ".copier-answers.yml").is_file()
    assert (dst / subdir / "version.txt").is_file()
    if conflict == "rej":
        assert (dst / subdir / "version.txt").read_text() == "v2"
        assert (dst / subdir / "version.txt.rej").is_file()
    else:
        assert (dst / subdir / "version.txt").read_text() == dedent(
            """\
            <<<<<<< before updating
            v1 edited
            =======
            v2
            >>>>>>> after updating
            """
        )


@pytest.mark.parametrize(
    "context_lines",
    [
        pytest.param(
            1,
            marks=pytest.mark.xfail(
                raises=AssertionError,
                reason="Not enough context lines to resolve the conflict.",
                strict=True,
            ),
        ),
        pytest.param(
            2,
            marks=pytest.mark.xfail(
                raises=AssertionError,
                reason="Not enough context lines to resolve the conflict.",
                strict=True,
            ),
        ),
        3,
    ],
)
@pytest.mark.parametrize("api", [True, False])
def test_update_needs_more_context(
    tmp_path_factory: pytest.TempPathFactory, context_lines: int, api: bool
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    # Create a template where some code blocks are similar
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "sample.py": dedent(
                    """\
                    def function_one():
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("Previous line lied.")

                    def function_two():
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("Previous line lied.")
                    """
                ),
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "v1")
    # Render and evolve that project
    with local.cwd(dst):
        if api:
            run_copy(str(src), ".")
        else:
            CopierApp.run(["copier", "copy", str(src), "."], exit=False)
        git("init")
        git("add", ".")
        git("commit", "-m1")
        build_file_tree(
            {
                "sample.py": dedent(
                    """\
                    def function_one():
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("Previous line lied.")

                    def function_two():
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is new.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("Previous line lied.")
                    """
                )
            }
        )
        git("commit", "-am2")
    # Evolve the template
    with local.cwd(src):
        build_file_tree(
            {
                "sample.py": dedent(
                    """\
                    def function_zero():
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("Previous line lied.")

                    def function_one():
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("Previous line lied.")

                    def function_two():
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("This line is equal to the next one.")
                        print("Previous line lied.")
                    """
                )
            }
        )
        git("commit", "-am3")
        git("tag", "v2")
    # Update the project
    if api:
        run_update(dst, overwrite=True, conflict="inline", context_lines=context_lines)
    else:
        COPIER_CMD(
            "update",
            str(dst),
            "--conflict=inline",
            f"--context-lines={context_lines}",
        )
    # Check the update result
    assert (dst / "sample.py").read_text() == dedent(
        """\
        def function_zero():
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("Previous line lied.")

        def function_one():
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("Previous line lied.")

        def function_two():
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("This line is new.")
            print("This line is equal to the next one.")
            print("This line is equal to the next one.")
            print("Previous line lied.")
        """
    )


@pytest.mark.parametrize("gitignore_rej", [False, True])
@pytest.mark.parametrize(
    "filename",
    [
        "README.md",
        "spa ces",
        # Double quotes are not supported in file names on Windows.
        "qu`o'tes" if platform.system() == "Windows" else 'qu`o"tes',
        "m4â4ñ4a",
    ],
)
def test_conflicted_files_are_marked_unmerged(
    tmp_path_factory: pytest.TempPathFactory,
    filename: str,
    gitignore_rej: bool,
) -> None:
    # Template in v1 has a file with a single line;
    # in v2 it changes that line.
    # Meanwhile, downstream project appended contents to the first line.
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    # First, create the template with an initial file
    build_file_tree(
        {
            (src / filename): "upstream version 1",
            (src / "{{_copier_conf.answers_file}}.jinja"): (
                "{{_copier_answers|to_nice_yaml}}"
            ),
        }
    )
    with local.cwd(src):
        git_init("hello template")
        git("tag", "v1")

    # Generate the project a first time, assert the file exists
    run_copy(str(src), dst, defaults=True, overwrite=True)
    assert (dst / filename).exists()
    assert load_answersfile_data(dst).get("_commit") == "v1"

    # Start versioning the generated project
    with local.cwd(dst):
        git_init("hello project")

        # Optionally gitignore .rej files. Inline-conflict resolution
        # must still produce inline markers — the .rej is just an
        # internal artifact of the resolution, never something the
        # downstream user wants to see, so it's reasonable for them to
        # ignore it. Regression for the case where copier's `git status
        # --porcelain` invocation silently dropped ignored .rej files.
        if gitignore_rej:
            Path(".gitignore").write_text("*.rej\n")
            git("add", ".gitignore")
            git("commit", "-m", "ignore .rej files")

        # After first commit, change the file, commit again
        Path(filename).write_text("upstream version 1 + downstream")
        git("commit", "-am", "updated file")

    # Now change the template
    with local.cwd(src):
        # Update the file
        Path(filename).write_text("upstream version 2")

        # Commit the changes
        git("add", ".", "-A")
        git("commit", "-m", "change line in file")
        git("tag", "v2")

    # Finally, update the generated project
    run_update(dst_path=dst, defaults=True, overwrite=True, conflict="inline")
    assert load_answersfile_data(dst).get("_commit") == "v2"

    # Assert that the file still exists, has inline conflict markers,
    # and is reported as "unmerged" by Git.
    assert (dst / filename).exists()

    expected_contents = dedent(
        """\
        <<<<<<< before updating
        upstream version 1 + downstream
        =======
        upstream version 2
        >>>>>>> after updating
        """
    )
    assert (dst / filename).read_text().splitlines() == expected_contents.splitlines()
    assert not (dst / f"{filename}.rej").exists()

    with local.cwd(dst):
        lines = split_nul(git("status", "-z", "--porcelain=v1"))
        assert any(line.startswith("UU") and line[3:] == filename for line in lines)


def test_3way_merged_files_without_conflicts_are_not_marked_unmerged(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    filename = "readme.md"

    # Template in v1 has a file with a single line;
    # in v2 it changes that line.
    # Meanwhile, downstream project made the same change.
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    # First, create the template with an initial file
    build_file_tree(
        {
            (src / filename): "upstream version 1",
            (src / "{{_copier_conf.answers_file}}.jinja"): (
                "{{_copier_answers|to_nice_yaml}}"
            ),
        }
    )
    with local.cwd(src):
        git_init("hello template")
        git("tag", "v1")

    # Generate the project a first time, assert the file exists
    run_copy(str(src), dst, defaults=True, overwrite=True)
    assert (dst / filename).exists()
    assert load_answersfile_data(dst).get("_commit") == "v1"

    # Start versioning the generated project
    with local.cwd(dst):
        git_init("hello project")

        # After first commit, change the file, commit again
        Path(filename).write_text("upstream version 2")
        git("commit", "-am", "updated file")

    # Now change the template
    with local.cwd(src):
        # Update the file
        Path(filename).write_text("upstream version 2")

        # Commit the changes
        git("add", ".", "-A")
        git("commit", "-m", "change line in file")
        git("tag", "v2")

    # Finally, update the generated project
    run_update(dst_path=dst, defaults=True, overwrite=True, conflict="inline")
    assert load_answersfile_data(dst).get("_commit") == "v2"

    # Assert that the file still exists, does not have inline conflict markers,
    # and is not reported as "unmerged" by Git.
    assert (dst / filename).exists()

    expected_contents = "upstream version 2"
    assert (dst / filename).read_text() == expected_contents
    assert not (dst / f"{filename}.rej").exists()

    with local.cwd(dst):
        lines = split_nul(git("status", "-z", "--porcelain=v1"))
        assert not any(line.startswith("UU") and line[3:] == filename for line in lines)


def test_update_with_new_file_in_template_and_project(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_yaml }}"
                ),
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)
    assert load_answersfile_data(dst).get("_commit") == "v1"

    with local.cwd(dst):
        git_init("v1")
        Path(".gitlab-ci.yml").write_text(
            dedent(
                """\
                tests:
                    stage: test
                    script:
                        - ./test.sh

                pages:
                    stage: deploy
                    script:
                        - ./deploy.sh
                """
            )
        )
        git("add", ".")
        git("commit", "-m", "v2")

    with local.cwd(src):
        Path(".gitlab-ci.yml.jinja").write_text(
            dedent(
                """\
                tests:
                    stage: test
                    script:
                        - ./test.sh --slow
                """
            )
        )
        git("add", ".")
        git("commit", "-m", "v2")
        git("tag", "v2")

    run_update(dst_path=dst, defaults=True, overwrite=True, conflict="inline")
    assert load_answersfile_data(dst).get("_commit") == "v2"
    assert (dst / ".gitlab-ci.yml").read_text() == dedent(
        """\
        tests:
            stage: test
            script:
        <<<<<<< before updating
                - ./test.sh

        pages:
            stage: deploy
            script:
                - ./deploy.sh
        =======
                - ./test.sh --slow
        >>>>>>> after updating
        """
    )


@pytest.mark.parametrize(
    "filename",
    [
        "m4â4ñ4a",
        pytest.param(
            'qu"otes',
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Double quotes are not supported in file names on Windows.",
            ),
        ),
        pytest.param(
            "tab\there",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Control characters are not supported in file names on Windows.",
            ),
        ),
        pytest.param(
            "line\nbreak",
            marks=pytest.mark.skipif(
                platform.system() == "Windows",
                reason="Control characters are not supported in file names on Windows.",
            ),
        ),
    ],
)
def test_update_with_new_file_in_template_and_project_with_special_characters(
    tmp_path_factory: pytest.TempPathFactory, filename: str
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_yaml }}"
                ),
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst)

    with local.cwd(dst):
        git_init("v1")
        Path(filename).write_text("project\n")
        git("add", ".")
        git("commit", "-m", "v2")

    with local.cwd(src):
        Path(filename).write_text("template\n")
        git("add", ".")
        git("commit", "-m", "v2")
        git("tag", "v2")

    run_update(dst_path=dst, overwrite=True, conflict="inline")
    assert load_answersfile_data(dst).get("_commit") == "v2"
    assert (dst / filename).read_text() == dedent(
        """\
        <<<<<<< before updating
        project
        =======
        template
        >>>>>>> after updating
        """
    )


def test_update_with_new_file_in_template_and_project_via_migration(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """Merge conflicts are yielded when both template and project add same file.

    The project adds content to `.gitlab-ci.yml` on top of what template v1 provides.
    In a template v2, `.gitlab-ci.yml.jinja` is moved to `.gitlab/ci/main.yml.jinja`
    and `.gitlab-ci.yml.jinja` now includes the generated `.gitlab/ci/main.yml`. To
    retain the project's changes/additions to `.gitlab-ci.yml`, a pre-update migration
    task copies `.gitlab-ci.yml` (containing those changes/additions) to
    `.gitlab/ci/main.yml` and stages it, then Copier applies template v2's version of
    that file (which was also moved there, but Git doesn't recognize it as status `R`
    but as `A`).
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_yaml }}"
                ),
                ".gitlab-ci.yml.jinja": (
                    """\
                    tests:
                        stage: test
                        script:
                            - ./test.sh
                    """
                ),
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)
    assert load_answersfile_data(dst).get("_commit") == "v1"
    assert (dst / ".gitlab-ci.yml").exists()

    with local.cwd(dst):
        with Path(".gitlab-ci.yml").open(mode="at") as f:
            f.write(
                dedent(
                    """\

                    pages:
                        stage: deploy
                        script:
                            - ./deploy.sh
                    """
                )
            )
        git_init("v1")

    with local.cwd(src):
        old_file = Path(".gitlab-ci.yml.jinja")
        new_file = Path(".gitlab", "ci", "main.yml.jinja")
        new_file.parent.mkdir(parents=True)
        # Move `.gitlab-ci.yml.jinja` to `.gitlab/ci/main.yml.jinja`
        git("mv", old_file, new_file)
        # Make a small modification in `.gitlab/ci/main.yml.jinja`
        new_file.write_text(new_file.read_text().replace("test.sh", "test.sh --slow"))
        # Include `.gitlab/ci/main.yml.jinja` in `.gitlab-ci.yml.jinja`
        old_file.write_text(
            dedent(
                """\
                include:
                    - local: .gitlab/ci/main.yml
                """
            )
        )
        # Add a pre-migration that copies `.gitlab-ci.yml` to
        # `.gitlab/ci/main.yml` and stages it, so that the user changes made in
        # the project are retained after moving the file.
        build_file_tree(
            {
                "copier.yml": (
                    """\
                    _migrations:
                    -   version: v2
                        when: "{{ _stage == 'before' }}"
                        command: "{{ _copier_python }} {{ _copier_conf.src_path / 'migrate.py' }}"
                    """
                ),
                "migrate.py": (
                    """\
                    from pathlib import Path
                    from plumbum.cmd import git

                    f = Path(".gitlab", "ci", "main.yml")
                    f.parent.mkdir(parents=True)
                    f.write_text(Path(".gitlab-ci.yml").read_text())
                    git("add", f)
                    """
                ),
            }
        )
        git("add", ".")
        git("commit", "-m", "v2")
        git("tag", "v2")

    run_update(
        dst_path=dst, defaults=True, overwrite=True, conflict="inline", unsafe=True
    )
    assert load_answersfile_data(dst).get("_commit") == "v2"
    assert (dst / ".gitlab-ci.yml").read_text() == dedent(
        """\
        <<<<<<< before updating
        tests:
            stage: test
            script:
                - ./test.sh

        pages:
            stage: deploy
            script:
                - ./deploy.sh
        =======
        include:
            - local: .gitlab/ci/main.yml
        >>>>>>> after updating
        """
    )
    assert (dst / ".gitlab" / "ci" / "main.yml").read_text() == dedent(
        """\
        tests:
            stage: test
            script:
        <<<<<<< before updating
                - ./test.sh

        pages:
            stage: deploy
            script:
                - ./deploy.sh
        =======
                - ./test.sh --slow
        >>>>>>> after updating
        """
    )


def test_update_with_separate_git_directory(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst, dst_git_dir = map(tmp_path_factory.mktemp, ("src", "dst", "dst_git_dir"))

    with local.cwd(src):
        build_file_tree(
            {
                "version.txt": "v1",
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "v1")

    run_copy(str(src), dst, overwrite=True)
    assert load_answersfile_data(dst).get("_commit") == "v1"

    with local.cwd(dst):
        git("init", "--separate-git-dir", dst_git_dir)
        # Add a file to make sure the subproject's tree object is different from
        # that of the fresh copy from the old template version; otherwise, we
        # cannot test the linking of local (temporary) repositories for
        # borrowing Git objects.
        build_file_tree({"foo.txt": "bar"})
        git("add", ".")
        git("commit", "-m1")

    with local.cwd(src):
        build_file_tree({"version.txt": "v2"})
        git("add", ".")
        git("commit", "-m2")
        git("tag", "v2")

    run_update(dst, overwrite=True)
    assert load_answersfile_data(dst).get("_commit") == "v2"


def test_update_with_skip_answered_and_new_answer(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": "boolean: false",
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers["boolean"] is False

    with local.cwd(dst):
        git_init("v1")

    run_update(dst, data={"boolean": "true"}, skip_answered=True, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers["boolean"] is True


@pytest.mark.parametrize("cli", [True, False])
def test_update_vcs_ref_current(
    tmp_path_factory: pytest.TempPathFactory,
    cli: bool,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": "boolean: false",
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
            }
        )
        git_init("v1")
        git("tag", "v1")

    if cli:
        CopierApp.run(
            ["copier", "copy", str(src), str(dst), "--defaults", "--overwrite"],
            exit=False,
        )
    else:
        run_copy(str(src), dst, defaults=True, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers["_commit"] == "v1"
    assert answers["boolean"] is False

    with local.cwd(dst):
        git_init("v1")

    with local.cwd(src):
        build_file_tree({"README.md": "# Template Update"})
        git_save(message="update template", tag="v2")

    if cli:
        with local.cwd(dst):
            CopierApp.run(
                [
                    "copier",
                    "update",
                    "--data",
                    "boolean=true",
                    "--vcs-ref=:current:",
                ],
                exit=False,
            )
    else:
        run_update(
            dst, data={"boolean": "true"}, vcs_ref=VcsRef.CURRENT, overwrite=True
        )
    answers = load_answersfile_data(dst)
    assert answers["_commit"] == "v1"
    assert answers["boolean"] is True

    # assert that the README.md file was not created
    assert not (dst / "README.md").exists()


def test_update_dont_validate_computed_value(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": dedent(
                    """\
                    computed:
                        type: str
                        default: foo
                        when: false
                        validator: "This validator should never be rendered"
                    """
                ),
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "v1")

    run_copy(str(src), dst, overwrite=True)
    answers = load_answersfile_data(dst)
    assert "computed" not in answers

    with local.cwd(dst):
        git("init")
        git("add", ".")
        git("commit", "-m1")

    run_update(dst, overwrite=True)
    answers = load_answersfile_data(dst)
    assert "computed" not in answers


def test_update_git_submodule(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst, submodule = map(tmp_path_factory.mktemp, ("src", "dst", "submodule"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "version.txt": "v1",
            }
        )
        git("init")
        git("add", ".")
        git("commit", "-m1")
        git("tag", "v1")

    run_copy(str(src), submodule)

    with local.cwd(submodule):
        git("init")
        git("add", ".")
        git("commit", "-m1")

    assert (submodule / ".copier-answers.yml").is_file()
    assert (submodule / "version.txt").is_file()
    assert (submodule / "version.txt").read_text() == "v1"

    with local.cwd(dst):
        git("init")
        # See https://github.com/git/git/security/advisories/GHSA-3wp6-j8xr-qw85
        # for more details on why we need to set `protocol.file.allow=always` to
        # be able to clone a local submodule.
        git("-c", "protocol.file.allow=always", "submodule", "add", submodule, "sub")
        git("add", ".")
        git("commit", "-m", "add submodule")

    assert (dst / "sub" / ".copier-answers.yml").is_file()
    assert (dst / "sub" / "version.txt").is_file()
    assert (dst / "sub" / "version.txt").read_text() == "v1"

    with local.cwd(src):
        build_file_tree({"version.txt": "v2"})
        git("add", ".")
        git("commit", "-m2")
        git("tag", "v2")

    run_update(dst / "sub", overwrite=True)

    assert (dst / "sub" / ".copier-answers.yml").is_file()
    assert (dst / "sub" / "version.txt").is_file()
    assert (dst / "sub" / "version.txt").read_text() == "v2"


def test_gitignore_file_unignored(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    env_file = ".env"
    gitignore_file = ".gitignore"

    # Template in v1 has a file with a single line;
    # in v2 it changes that line.
    # Meanwhile, downstream project made the same change.
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    # First, create the template with an initial file
    build_file_tree(
        {
            (src / gitignore_file): "",
            (src / env_file): "",
            (src / "{{_copier_conf.answers_file}}.jinja"): (
                "{{_copier_answers|to_nice_yaml}}"
            ),
        }
    )

    with local.cwd(src):
        git_init("hello template")
        git("tag", "v1")

    # Generate the project a first time, assert the file exists
    run_copy(str(src), dst)
    for f in (env_file, gitignore_file):
        assert (dst / f).exists()
    assert load_answersfile_data(dst).get("_commit") == "v1"

    # Start versioning the generated project
    with local.cwd(dst):
        git_init("hello project")

    # Add a file to the `.gitignore` file
    with local.cwd(src):
        Path(gitignore_file).write_text(env_file)
        git("commit", "-am", "ignore file")
        git("tag", "v2")

    # Update the generated project
    run_update(dst_path=dst, overwrite=True)
    assert load_answersfile_data(dst).get("_commit") == "v2"

    # Commit project changes.
    with local.cwd(dst):
        git("commit", "-am", "update to template v2")

    # Remove the file previously added to `.gitignore`
    with local.cwd(src):
        Path(gitignore_file).write_text("")
        git("commit", "-am", "un-ignore file")
        git("tag", "v3")

    # Update the generated project.
    # This would fail if `git add` was called without the `--force` flag;
    # Otherwise, it should succeed.
    run_update(dst_path=dst, overwrite=True)
    assert load_answersfile_data(dst).get("_commit") == "v3"


def test_update_keeps_template_generated_gitignored_file(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    build_file_tree(
        {
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_yaml }}"
            ),
            src / ".env.jinja": "VERSION=v1",
        }
    )
    with local.cwd(src):
        git_init("v1")
        git("tag", "v1")

    build_file_tree({src / ".env.jinja": "VERSION=v2"})
    with local.cwd(src):
        git("commit", "-am2")
        git("tag", "v2")

    run_copy(str(src), dst, vcs_ref="v1")
    assert (dst / ".env").read_text() == "VERSION=v1"
    with local.cwd(dst):
        Path(".gitignore").write_text(".env\n")
        git("init")
        git("add", ".")
        assert ".env" not in git("ls-files", "--", ".env").splitlines()
        git("commit", "-m1")

    run_update(dst, overwrite=True)
    assert (dst / ".env").read_text() == "VERSION=v2"


def test_update_with_answers_with_umlaut(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": (
                    """\
                    umlaut:
                        type: str
                    """
                ),
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, data={"umlaut": "äöü"}, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers["umlaut"] == "äöü"

    with local.cwd(dst):
        git_init("v1")

    run_update(dst, skip_answered=True, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers["umlaut"] == "äöü"


def test_conflict_on_update_with_unicode_in_content(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "copier.yml": "b: false",
                "content.jinja": """\
                    aaa🐍
                    {%- if b %}
                    bbb🐍
                    {%- endif %}
                    zzz🐍
                    """,
            },
            encoding="utf-8",
        )
        git("init")
        git("add", "-A")
        git("commit", "-m1")
        git("tag", "1")
        build_file_tree(
            {
                "copier.yml": dedent(
                    """\
                    b: false
                    c: false
                    """
                ),
                "content.jinja": """\
                    aaa🐍
                    {%- if b %}
                    bbb🐍
                    {%- endif %}
                    {%- if c %}
                    ccc🐍
                    {%- endif %}
                    zzz🐍
                    """,
            },
            encoding="utf-8",
        )
        git("commit", "-am2")
        git("tag", "2")
    # Init project
    run_copy(str(src), dst, data={"b": True}, vcs_ref="1")
    assert "ccc" not in (dst / "content").read_text(encoding="utf-8")
    with local.cwd(dst):
        git("init")
        git("add", "-A")
        git("commit", "-m1")
        # Project evolution
        Path("content").write_text(
            dedent(
                """\
                aaa🐍
                bbb🐍
                jjj🐍
                zzz🐍
                """
            ),
            encoding="utf-8",
        )
        git("commit", "-am2")
        # Update from template, inline, with answer changes
        run_update(data={"c": True}, defaults=True, overwrite=True, conflict="inline")
        assert Path("content").read_text(encoding="utf-8") == dedent(
            """\
            aaa🐍
            bbb🐍
            <<<<<<< before updating
            jjj🐍
            =======
            ccc🐍
            >>>>>>> after updating
            zzz🐍
            """
        )


def test_conditional_computed_value(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    build_file_tree(
        {
            src / "copier.yml": (
                """\
                first:
                    type: bool

                second:
                    type: bool
                    default: "{{ first }}"
                    when: "{{ first }}"
                """
            ),
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_nice_yaml }}"
            ),
            src / "log.txt.jinja": "{{ first }} {{ second }}",
        }
    )
    with local.cwd(src):
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, data={"first": True}, defaults=True)
    answers = load_answersfile_data(dst)
    assert answers["first"] is True
    assert answers["second"] is True
    assert (dst / "log.txt").read_text() == "True True"

    with local.cwd(dst):
        git_init("v1")

    run_update(dst, data={"first": False}, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers["first"] is False
    assert "second" not in answers
    assert (dst / "log.txt").read_text() == "False False"

    with local.cwd(dst):
        git("add", ".")
        git("commit", "-m", "v2")

    run_update(dst, data={"first": True}, defaults=True, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers["first"] is True
    assert answers["second"] is True
    assert (dst / "log.txt").read_text() == "True True"


def test_disable_secret_validator_on_replay(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    build_file_tree(
        {
            src / "copier.yml": (
                """\
                token:
                    type: str
                    secret: true
                    default: ""
                    validator: "{% if token == '' %}Must not be empty{% endif %}"
                """
            ),
            src / "{{ _copier_conf.answers_file }}.jinja": (
                "{{ _copier_answers|to_nice_yaml }}"
            ),
            src / ".gitignore": ".env",
            src / ".env.jinja": "TOKEN={{ token }}",
        }
    )
    with local.cwd(src):
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True)
    answers = load_answersfile_data(dst)
    assert answers == {"_src_path": str(src), "_commit": "v1"}
    assert (dst / ".env").read_text() == "TOKEN="

    with local.cwd(dst):
        git_init("v1")

    run_update(dst, data={"token": "$up3r-$3cr3t"}, overwrite=True)
    answers = load_answersfile_data(dst)
    assert answers == {"_src_path": str(src), "_commit": "v1"}
    assert (dst / ".env").read_text() == "TOKEN=$up3r-$3cr3t"


def test_exclude_added_in_new_version(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "copy-only": "foo",
                "copy-and-update": "foo",
            }
        )
        git_save(tag="v1")
        build_file_tree(
            {
                "copier.yml": "_exclude:\n - copy-only",
                "copy-only": "bar",
                "copy-and-update": "bar",
            }
        )
        git_save(tag="v2")
    copy_only = dst / "copy-only"
    copy_and_update = dst / "copy-and-update"

    run_copy(str(src), dst, defaults=True, overwrite=True, vcs_ref="v1")
    for file in (copy_only, copy_and_update):
        assert file.exists()
        assert file.read_text() == "foo"

    with local.cwd(dst):
        git_save()

    run_update(str(dst), overwrite=True)
    assert copy_only.read_text() == "foo"
    assert copy_and_update.read_text() == "bar"


@pytest.mark.parametrize("subproject_path", [Path(), Path("subproject")])
@pytest.mark.parametrize("skip_answered", [False, True])
@pytest.mark.parametrize("deleted_file", ["other.txt", "app/keep.txt"])
def test_templated_skip_with_deleted_files(
    tmp_path_factory: pytest.TempPathFactory,
    subproject_path: Path,
    skip_answered: bool,
    deleted_file: str,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    dst_subproject = dst / subproject_path
    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": """\
                    directory: default-directory
                    _skip_if_exists:
                        - "{{ directory }}/keep.txt"
                """,
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_nice_yaml }}"
                ),
                "{{ directory }}/keep.txt": "template v1",
                "other.txt": "other v1",
            }
        )
        git_save(tag="v1")
        build_file_tree(
            {"{{ directory }}/keep.txt": "template v2", "other.txt": "other v2"}
        )
        git_save(tag="v2")

    run_copy(
        str(src),
        dst_subproject,
        data={"directory": "app"},
        defaults=True,
        vcs_ref="v1",
    )
    keep = dst_subproject / "app" / "keep.txt"
    keep.write_text("user content")
    (dst_subproject / deleted_file).unlink()
    git_save(dst)

    run_update(
        dst_subproject, defaults=True, overwrite=True, skip_answered=skip_answered
    )

    assert keep.read_text() == (
        "template v2" if deleted_file == "app/keep.txt" else "user content"
    )
    assert (dst_subproject / "other.txt").exists() == (deleted_file != "other.txt")
    assert load_answersfile_data(dst_subproject)["directory"] == "app"


@pytest.mark.parametrize("skip_answered", [False, True])
def test_templated_skip_uses_updated_answers(
    tmp_path_factory: pytest.TempPathFactory, skip_answered: bool
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))
    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": """\
                    kept_file: first.txt
                    _skip_if_exists:
                        - "{{ kept_file }}"
                """,
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_nice_yaml }}"
                ),
                "first.txt": "template v1",
                "second.txt": "template v1",
                "other.txt": "other",
            }
        )
        git_save(tag="v1")
        build_file_tree({"first.txt": "template v2", "second.txt": "template v2"})
        git_save(tag="v2")

    run_copy(str(src), dst, defaults=True, vcs_ref="v1")
    (dst / "second.txt").write_text("user content")
    (dst / "other.txt").unlink()
    git_save(dst)

    run_update(
        dst,
        data={"kept_file": "second.txt"},
        defaults=True,
        overwrite=True,
        skip_answered=skip_answered,
    )

    assert (dst / "first.txt").read_text() == "template v2"
    assert (dst / "second.txt").read_text() == "user content"
    assert not (dst / "other.txt").exists()
    assert load_answersfile_data(dst)["kept_file"] == "second.txt"


def test_skip_if_exists_templated(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "copier.yml": """\
                    _skip_if_exists:
                        - "{{ 'skip-if-exists.txt' }}"
                """,
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "skip-if-exists.txt": "foo",
            }
        )
        git_save(tag="v1")
        build_file_tree({"skip-if-exists.txt": "bar"})
        git_save(tag="v2")

    run_copy(str(src), dst, defaults=True, overwrite=True, vcs_ref="v1")
    assert (dst / "skip-if-exists.txt").read_text() == "foo"

    with local.cwd(dst):
        git_save()
        build_file_tree({"skip-if-exists.txt": "baz"})
        git_save()

    run_update(str(dst), overwrite=True)
    assert (dst / "skip-if-exists.txt").read_text() == "baz"


def test_render_copier_conf_as_json_without_circular_reference(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """See https://github.com/copier-org/copier/issues/2448."""
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_yaml }}",
                "copier_conf.json.jinja": "{{ _copier_conf|to_json }}",
            }
        )
        git_save(tag="v1")

    run_copy(str(src), dst, overwrite=True, unsafe=True)
    assert (dst / "copier_conf.json").exists()

    with local.cwd(dst):
        git_save()

    run_update(str(dst), overwrite=True, unsafe=True)
    assert (dst / "copier_conf.json").exists()


@pytest.mark.skipif(
    condition=platform.system() == "Windows",
    reason="Windows does not have UNIX-like permissions",
)
@pytest.mark.parametrize("file_mode", [True, False])
def test_update_propagates_executable_bit_addition(
    tmp_path_factory: pytest.TempPathFactory,
    file_mode: bool,
) -> None:
    """A template that gains ``+x`` between versions (without changing the
    file's content) must propagate that bit to existing destinations on
    ``copier update``.
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    # Template v1: launcher.sh is NOT executable.
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
                "launcher.sh": "#!/bin/sh\necho hi\n",
            }
        )
        git_save(tag="v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)
    assert (dst / "launcher.sh").stat().st_mode & 0o111 == 0
    with local.cwd(dst):
        git("init")
        git("config", "core.fileMode", str(file_mode).lower())
        git("add", "-A")
        git("commit", "-m", "init")
        # TODO: simplify with ``--format %(objectmode)`` once the minimum
        # git version is raised to 2.38+ (--format cannot be combined with
        # --stage; see git-ls-files(1)).
        mode = git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
    assert mode == "100644"

    # Template v2: launcher.sh gains +x with no content change.
    with local.cwd(src):
        Path("launcher.sh").chmod(
            Path("launcher.sh").stat().st_mode
            | stat.S_IXUSR
            | stat.S_IXGRP
            | stat.S_IXOTH
        )
        git("commit", "-am", "make executable")
        git("tag", "v2")

    run_update(str(dst), defaults=True, overwrite=True)

    # On disk, the bit must be set after the update.
    assert (dst / "launcher.sh").stat().st_mode & 0o111 != 0
    with local.cwd(dst):
        # TODO: simplify with ``--format %(objectmode)`` once the minimum
        # git version is raised to 2.38+ (--format cannot be combined with
        # --stage; see git-ls-files(1)).
        mode = git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
        # Preserve the leading space — porcelain columns are index (XY) and
        # worktree, and a leading space distinguishes " M" (unstaged) from
        # "M " (staged). ``.strip()`` would swallow the space.
        status = git("status", "--porcelain", "--", "launcher.sh").rstrip("\n")
    if file_mode:
        # With ``core.fileMode=true``, copier must NOT stage the index mode
        # change — git picks up the on-disk ``chmod`` as an unstaged
        # modification, matching copier's normal behavior of leaving
        # rendered changes unstaged for user review. Guards against
        # auto-staging regression.
        assert mode == "100644"
        assert status.startswith(" M"), f"expected unstaged change, got {status!r}"
        # A subsequent ``git add`` records 100755 via git's normal flow.
        with local.cwd(dst):
            git("add", "--", "launcher.sh")
            mode_after_add = (
                git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
            )
        assert mode_after_add == "100755"
    else:
        # With ``core.fileMode=false``, git would ignore the on-disk chmod,
        # so copier must explicitly call ``git update-index --chmod=+x``
        # to record the new mode in the index.
        assert mode == "100755"


@pytest.mark.skipif(
    condition=platform.system() == "Windows",
    reason="Windows does not have UNIX-like permissions",
)
@pytest.mark.parametrize("file_mode", [True, False])
def test_update_propagates_executable_bit_removal(
    tmp_path_factory: pytest.TempPathFactory,
    file_mode: bool,
) -> None:
    """When a template drops the executable bit between versions, the
    destination's on-disk mode and git index must lose ``+x`` too.
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
                "launcher.sh": "#!/bin/sh\necho hi\n",
            }
        )
        Path("launcher.sh").chmod(
            Path("launcher.sh").stat().st_mode
            | stat.S_IXUSR
            | stat.S_IXGRP
            | stat.S_IXOTH
        )
        git_save(tag="v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)
    with local.cwd(dst):
        git("init")
        git("config", "core.fileMode", str(file_mode).lower())
        git("add", "-A")
        if not file_mode:
            # With core.fileMode=false, git add ignores on-disk exec bits,
            # so we must set the index mode explicitly to start at 100755.
            git("update-index", "--chmod=+x", "--", "launcher.sh")
        git("commit", "-m", "init")
        # TODO: simplify with ``--format %(objectmode)`` once the minimum
        # git version is raised to 2.38+ (--format cannot be combined with
        # --stage; see git-ls-files(1)).
        mode = git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
    assert mode == "100755"

    # Template v2: drop +x (no content change).
    with local.cwd(src):
        Path("launcher.sh").chmod(
            Path("launcher.sh").stat().st_mode
            & ~(stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        )
        git("commit", "-am", "drop executable")
        git("tag", "v2")

    run_update(str(dst), defaults=True, overwrite=True)

    assert (dst / "launcher.sh").stat().st_mode & 0o111 == 0
    with local.cwd(dst):
        # TODO: simplify with ``--format %(objectmode)`` once the minimum
        # git version is raised to 2.38+ (--format cannot be combined with
        # --stage; see git-ls-files(1)).
        mode = git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
        # Preserve the leading space — porcelain columns are index (XY) and
        # worktree, and a leading space distinguishes " M" (unstaged) from
        # "M " (staged). ``.strip()`` would swallow the space.
        status = git("status", "--porcelain", "--", "launcher.sh").rstrip("\n")
    if file_mode:
        # Same rationale as the addition test: with ``core.fileMode=true``
        # the chmod should be visible to git as unstaged, and copier must
        # not pre-stage it via ``git update-index --chmod``.
        assert mode == "100755"
        assert status.startswith(" M"), f"expected unstaged change, got {status!r}"
        with local.cwd(dst):
            git("add", "--", "launcher.sh")
            mode_after_add = (
                git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
            )
        assert mode_after_add == "100644"
    else:
        assert mode == "100644"


@pytest.mark.skipif(
    condition=platform.system() != "Windows",
    reason="Exercises the Windows code path where the filesystem does not "
    "represent UNIX-like mode bits.",
)
def test_update_preserves_exec_bit_authored_on_unix(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    """A Windows user running ``copier update`` on a template that was
    authored on Linux/macOS must see executable-bit changes propagate
    to the destination's git index.

    On Windows, git's default ``core.fileMode=false`` means the
    executable bit is never represented on disk, only in the index.
    Copier cannot rely on ``os.stat().st_mode`` to read the template's
    intended mode — it must consult the template's git index instead.
    This test sets up the template using only ``git update-index
    --chmod`` (no on-disk ``chmod``, which would be a no-op on Windows
    anyway) and verifies the bit survives end-to-end into the
    destination's index.
    """
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    # Template v1: launcher.sh is NOT executable. Set up the git index
    # entry without touching on-disk mode bits — mimics how a
    # Linux-authored commit appears to a Windows clone.
    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": "{{ _copier_answers|to_nice_yaml }}",
                "launcher.sh": "#!/bin/sh\necho hi\n",
            }
        )
        git_save(tag="v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)
    with local.cwd(dst):
        git("init")
        # Windows default — explicit here to avoid relying on it.
        git("config", "core.fileMode", "false")
        git("add", "-A")
        git("commit", "-m", "init")
        # TODO: simplify with ``--format %(objectmode)`` once the minimum
        # git version is raised to 2.38+ (--format cannot be combined with
        # --stage; see git-ls-files(1)).
        mode = git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
    assert mode == "100644"

    # Template v2: launcher.sh gains +x via ``git update-index --chmod``
    # only. No on-disk ``chmod`` — this is the scenario where the
    # template author committed ``100755`` from Linux, and the
    # destination is a filesystem that does not carry exec bits.
    with local.cwd(src):
        git("update-index", "--chmod=+x", "launcher.sh")
        git("commit", "-am", "make executable")
        git("tag", "v2")

    run_update(str(dst), defaults=True, overwrite=True)

    # The destination's git index must record 100755, even though
    # ``src_abspath.stat().st_mode`` on Windows would not show the exec
    # bit. This only works because copier reads the template's intended
    # mode from its git index via ``Template.git_index_modes``.
    with local.cwd(dst):
        mode = git("ls-files", "--stage", "--", "launcher.sh").strip().split()[0]
    assert mode == "100755"


@pytest.mark.skipif(
    condition=platform.system() == "Windows",
    reason="Windows does not have UNIX-like permissions",
)
@pytest.mark.parametrize("file_mode", [True, False])
def test_update_with_exec_bit_change_and_merge_conflict(
    tmp_path_factory: pytest.TempPathFactory,
    file_mode: bool,
) -> None:
    """``copier update`` on a file that gains ``+x`` AND has a
    conflicting local edit must register a proper merge conflict in the
    index — the executable-bit plumbing must not silently collapse the
    conflict stages.

    Regression guard: ``git update-index --chmod`` on a file with
    stages 1/2/3 collapses them into stage 0, destroying the conflict.
    Copier only avoids this because ``_sync_git_index_executable_bit``
    runs in ``_render_file`` *before* the conflict registration in
    ``_apply_update``. This test locks in that ordering guarantee
    against future refactors.
    """
    filename = "launcher.sh"
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    # Template v1: non-exec launcher.sh with one line of content.
    build_file_tree(
        {
            (src / filename): "upstream version 1",
            (src / "{{_copier_conf.answers_file}}.jinja"): (
                "{{_copier_answers|to_nice_yaml}}"
            ),
        }
    )
    with local.cwd(src):
        git_init("hello template")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)
    with local.cwd(dst):
        git_init("hello project")
        if not file_mode:
            git("config", "core.fileMode", "false")
        # Downstream edit that conflicts with template v2.
        Path(filename).write_text("upstream version 1 + downstream")
        git("commit", "-am", "downstream edit")

    # Template v2: gain +x AND change the same line (conflicts with the
    # downstream edit above).
    with local.cwd(src):
        Path(filename).write_text("upstream version 2")
        Path(filename).chmod(
            Path(filename).stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        )
        git("add", ".", "-A")
        git("commit", "-m", "make executable and update content")
        git("tag", "v2")

    run_update(dst_path=dst, defaults=True, overwrite=True, conflict="inline")

    # The conflict must still be registered. If our ``update-index``
    # index manipulation were called after stages 1/2/3 were registered,
    # it would collapse them into stage 0 and the conflict would
    # silently disappear. Quick human-readable sanity check that
    # conflict markers were written to the working tree:
    assert "<<<<<<< before updating" in (dst / filename).read_text()
    # Snapshot the full human-readable ``git status`` — a natural user
    # view of the post-update state. If ``_sync_git_index_executable_bit``
    # ever regresses into stomping conflict stages, this snapshot will
    # diverge immediately. ``git diff`` is scoped to ``filename`` to
    # avoid unstable tmp-path strings that otherwise appear in the
    # ``.copier-answers.yml`` diff (``_src_path`` points at the test's
    # tmp dir).
    # ``editorconfig-checker-disable`` / ``-enable`` wrap the snapshots
    # below because git's output format (2-space indents on hints, tabs
    # on unmerged-path entries, 1-space diff context prefix) violates
    # copier's ``.editorconfig`` rules, which the CI pre-commit hook
    # enforces. The snapshots are literal copies of git's output, so
    # editing them would defeat the regression guard.
    with local.cwd(dst):
        # editorconfig-checker-disable
        assert git("status") == snapshot("""\
On branch main
Unmerged paths:
  (use "git restore --staged <file>..." to unstage)
  (use "git add <file>..." to mark resolution)
	both modified:   launcher.sh

Changes not staged for commit:
  (use "git add <file>..." to update what will be committed)
  (use "git restore <file>..." to discard changes in working directory)
	modified:   .copier-answers.yml

no changes added to commit (use "git add" and/or "git commit -a")
""")
        assert git("diff", "--", filename) == snapshot("""\
diff --cc launcher.sh
index f163f4b,d20125d..0000000
--- a/launcher.sh
+++ b/launcher.sh
@@@ -1,1 -1,1 +1,5 @@@
- upstream version 1 + downstream
 -upstream version 2
++<<<<<<< before updating
++upstream version 1 + downstream
++=======
++upstream version 2
++>>>>>>> after updating
""")
        # editorconfig-checker-enable


@pytest.mark.skipif(
    get_git_version() < Version("2.29.0"),
    reason="Git v2.29.0+ is required for SHA-256 repositories",
)
def test_update_sha256_repository(tmp_path_factory: pytest.TempPathFactory) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_nice_yaml }}"
                ),
                "README.md": "v1",
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)

    with local.cwd(dst):
        git("init", "--object-format=sha256")
        git("add", ".")
        git("commit", "-m", "v1")

    with local.cwd(src):
        build_file_tree({"README.md": "v2"})
        git_save(message="v2", tag="v2")

    run_update(dst, defaults=True, overwrite=True)

    assert (dst / "README.md").read_text() == "v2"
    assert load_answersfile_data(dst).get("_commit") == "v2"


@pytest.mark.skipif(
    get_git_version() < Version("2.29.0"),
    reason="Git v2.29.0+ is required for SHA-256 repositories",
)
def test_update_sha256_repository_inline_conflict(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_nice_yaml }}"
                ),
                "README.md": "line 1\n",
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)

    with local.cwd(dst):
        git("init", "--object-format=sha256")
        Path("README.md").write_text("line 1 changed by project\n")
        git("add", ".")
        git("commit", "-m", "v1")

    with local.cwd(src):
        build_file_tree({"README.md": "line 1 changed by template\n"})
        git_save(message="v2", tag="v2")

    run_update(dst, defaults=True, overwrite=True, conflict="inline")

    assert (dst / "README.md").read_text() == dedent(
        """\
        <<<<<<< before updating
        line 1 changed by project
        =======
        line 1 changed by template
        >>>>>>> after updating
        """
    )
    assert load_answersfile_data(dst).get("_commit") == "v2"
    with local.cwd(dst):
        stage_entries = split_nul(git("ls-files", "-z", "--stage", "--", "README.md"))
        stages = []
        for entry in stage_entries:
            meta, path = entry.split("\t", 1)
            _, oid, stage = meta.split()
            assert path == "README.md"
            assert len(oid) == 64
            stages.append(stage)
        assert stages == ["1", "2", "3"]
        assert "UU README.md" in split_nul(git("status", "-z", "--porcelain"))


def test_update_unreadable_git_repository(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_nice_yaml }}"
                ),
                "README.md": "v1",
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)

    with local.cwd(dst):
        git_init("v1")
        # Like a SHA-256 repository read by a Git older than v2.29.0.
        git("config", "core.repositoryformatversion", "1")
        git("config", "extensions.copiertest", "true")

    with pytest.raises(UserMessageError, match="copiertest"):
        run_update(dst, defaults=True, overwrite=True)


def test_update_fails_when_git_cannot_apply_project_changes(
    tmp_path_factory: pytest.TempPathFactory,
) -> None:
    src, dst = map(tmp_path_factory.mktemp, ("src", "dst"))

    with local.cwd(src):
        build_file_tree(
            {
                "{{ _copier_conf.answers_file }}.jinja": (
                    "{{ _copier_answers|to_nice_yaml }}"
                ),
                "README.md": "v1\n",
            }
        )
        git_init("v1")
        git("tag", "v1")

    run_copy(str(src), dst, defaults=True, overwrite=True)

    with local.cwd(dst):
        Path("README.md").write_text("changed by project\n")
        git_init("v1")
        # Makes `git apply` abort before it reads the patch, like a patch that
        # is too large does, without needing a ~1 GiB fixture.
        git("config", "apply.whitespace", "not-a-valid-option")

    with local.cwd(src):
        build_file_tree({"README.md": "v2\n"})
        git_save(message="v2", tag="v2")

    with pytest.raises(UserMessageError, match="not-a-valid-option"):
        run_update(dst, defaults=True, overwrite=True)
