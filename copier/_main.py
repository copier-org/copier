"""Main functions and classes, used to generate or update projects."""

from __future__ import annotations

import difflib
import os
import platform
import re
import stat
import subprocess
import sys
import warnings
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import field, replace
from filecmp import dircmp
from fnmatch import fnmatchcase
from functools import cached_property, partial, wraps
from itertools import chain
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from shutil import copy2, copytree, rmtree
from tempfile import TemporaryDirectory
from textwrap import indent
from types import TracebackType
from typing import (
    Any,
    Final,
    Literal,
    ParamSpec,
    Self,
    TypeVar,
    get_args,
    overload,
)
from unicodedata import normalize

from jinja2.exceptions import TemplateError
from jinja2.utils import import_string
from packaging.version import Version
from pathspec import PathSpec, __version__ as pathspec_version
from plumbum import ProcessExecutionError, colors
from plumbum.machines import local
from pydantic import ConfigDict, PositiveInt
from pydantic.dataclasses import dataclass
from pydantic_core import to_jsonable_python
from questionary import confirm, unsafe_prompt

from ._deprecation import deprecate_answers_file_template_path
from ._jinja_ext import (
    CopierTemplateLoader,
    SandboxedEnvironment,
    YieldExtension,
    get_yield_context,
)
from ._settings import Settings, SettingsModel, is_trusted_repository
from ._subproject import Subproject
from ._template import Task, Template
from ._tools import (
    OS,
    Style,
    cast_to_bool,
    escape_git_path,
    printf,
    scantree,
    set_git_alternates,
    split_nul,
)
from ._types import (
    MISSING,
    AnyByStrDict,
    AnyByStrMutableMapping,
    JSONSerializable,
    LazyDict,
    Operation,
    Phase,
    RelativePath,
    VcsRef,
)
from ._user_data import AnswersMap, Question, load_answersfile_data
from ._vcs import (
    backend_for,
    get_git,
    get_git_object_format,
    get_git_repo_error,
    is_git_available,
)
from .errors import (
    CleanupWarning,
    ConfigFileError,
    CopierAnswersInterrupt,
    ExtensionNotFoundError,
    ForbiddenPathError,
    InteractiveSessionError,
    TaskError,
    UnsafeTemplateError,
    UserMessageError,
    YieldTagInFileError,
)

_T = TypeVar("_T")
_P = ParamSpec("_P")

_operation: ContextVar[Operation] = ContextVar("_operation")
_pathspec_pattern: Final = (
    "gitignore" if Version(pathspec_version) >= Version("1.0.0") else "gitwildmatch"
)


def as_operation(value: Operation) -> Callable[[Callable[_P, _T]], Callable[_P, _T]]:
    """Decorator to set the current operation context, if not defined already.

    This value is used to template specific configuration options.
    """

    def _decorator(func: Callable[_P, _T]) -> Callable[_P, _T]:
        @wraps(func)
        def _wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _T:
            token = _operation.set(_operation.get(value))
            try:
                return func(*args, **kwargs)
            finally:
                _operation.reset(token)

        return _wrapper

    return _decorator


@dataclass(config=ConfigDict(extra="forbid"))
class Worker:
    """Copier process state manager.

    This class represents the state of a copier work, and contains methods to
    actually produce the desired work.

    To use it properly, use it as a context manager and fill all dataclass fields.

    Then, execute one of its main methods, which are prefixed with `run_`:

    -   [run_copy][copier.run_copy] to copy a subproject.
    -   [run_recopy][copier.run_recopy] to recopy a subproject.
    -   [run_update][copier.run_update] to update a subproject.

    Example:
        ```python
        with Worker(
            src_path="https://github.com/copier-org/autopretty.git", "output"
        ) as worker:
            worker.run_copy()
        ```

    Attributes:
        src_path:
            String that can be resolved to a template path, be it local or remote.

            See [copier.vcs.get_repo][].

            If it is `None`, then it means that you are
            [updating a project][updating-a-project], and the original
            `src_path` will be obtained from
            [the answers file][the-copier-answersyml-file].

        dst_path:
            Destination path where to render the subproject.

        answers_file:
            Indicates the path for [the answers file][the-copier-answersyml-file].

            The path must be relative to `dst_path`.

            If it is `None`, the default value will be obtained from
            [copier.template.Template.answers_relpath][].

        vcs_ref:
            Specify the VCS tag/commit to use in the template.

        data:
            Answers to the questionnaire defined in the template.

        exclude:
            User-chosen additional [file exclusion patterns][exclude].

        use_prereleases:
            Consider prereleases when detecting the *latest* one?

            See [use_prereleases][].

            Useless if specifying a [vcs_ref][].

        skip_if_exists:
            User-chosen additional [file skip patterns][skip_if_exists].

        cleanup_on_error:
            Delete `dst_path` if there's an error?

            See [cleanup_on_error][].

        defaults:
            When `True`, use default answers to questions, which might be null if not
            specified.

            See [defaults][].

        user_defaults:
            Specify user defaults that may override a template's defaults during
            question prompts.

        overwrite:
            When `True`, Overwrite files that already exist, without asking.

            See [overwrite][].

        pretend:
            When `True`, produce no real rendering.

            See [pretend][].

        quiet:
            When `True`, disable all output.

            See [quiet][].

        conflict:
            One of "inline" (default), "rej".

        context_lines:
            Lines of context to consider when solving conflicts in updates.

            With more lines, context resolution is more accurate, but it will
            also produce more conflicts if your subproject has evolved.

            With less lines, context resolution is less accurate, but it will
            respect better the evolution of your subproject.

        unsafe:
            When `True`, allow usage of unsafe templates.

            See [unsafe][]

        skip_answered:
            When `True`, skip questions that have already been answered.

        skip_tasks:
            When `True`, skip template tasks execution.

        ask:
            List of question names to ask, even if they would be skipped by other
            options. Supports glob-style patterns.
    """

    # NOTE: attributes are fully documented in [creating.md](../docs/creating.md)
    # make sure to update documentation upon any changes.

    src_path: str | None = None
    dst_path: Path = Path()
    answers_file: RelativePath | None = None
    vcs_ref: str | VcsRef | None = None
    data: AnyByStrDict = field(default_factory=dict)
    settings: SettingsModel = field(default_factory=SettingsModel.from_file)
    exclude: Sequence[str] = ()
    use_prereleases: bool = False
    skip_if_exists: Sequence[str] = ()
    cleanup_on_error: bool = True
    defaults: bool = False
    user_defaults: AnyByStrDict = field(default_factory=dict)
    overwrite: bool = False
    pretend: bool = False
    quiet: bool = False
    conflict: Literal["inline", "rej"] = "inline"
    context_lines: PositiveInt = 3
    unsafe: bool = False
    skip_answered: bool = False
    skip_tasks: bool = False
    ask: Sequence[str] = ()

    answers: AnswersMap = field(default_factory=AnswersMap, init=False)
    _cleanup_hooks: list[Callable[[], None]] = field(default_factory=list, init=False)

    def __enter__(self) -> Self:
        """Allow using worker as a context manager."""
        return self

    @overload
    def __exit__(self, type: None, value: None, traceback: None) -> None: ...

    @overload
    def __exit__(
        self, type: type[BaseException], value: BaseException, traceback: TracebackType
    ) -> None: ...

    def __exit__(
        self,
        type: type[BaseException] | None,
        value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        """Clean up garbage files after worker usage ends."""
        if value is not None:
            # exception was raised from code inside context manager:
            # try to clean up, ignoring any exception, then re-raise
            with suppress(Exception):
                self._cleanup()
            raise value
        # otherwise clean up and let any exception bubble up
        self._cleanup()

    def _cleanup(self) -> None:
        """Execute all stored cleanup methods."""
        for method in self._cleanup_hooks:
            method()

    def _check_unsafe(self, mode: Operation) -> None:
        """Check whether a template uses unsafe features."""
        if self.unsafe or is_trusted_repository(self.settings.trust, self.template.url):
            return
        features: set[str] = set()
        if self.template.jinja_extensions:
            features.add("jinja_extensions")
        if self.template.tasks and not self.skip_tasks:
            features.add("tasks")
        if mode == "update" and self.subproject.template:
            if self.subproject.template.jinja_extensions:
                features.add("jinja_extensions")
            if self.subproject.template.tasks:
                features.add("tasks")
            for stage in get_args(Literal["before", "after"]):
                if self.template.migration_tasks(stage, self.subproject.template):
                    features.add("migrations")
                    break
        if features:
            raise UnsafeTemplateError(sorted(features))

    def _external_data(self) -> LazyDict[str, Any]:
        """Load external data lazily.

        Result keys are used for rendering, and values are the parsed contents
        of the YAML files specified in [external_data][].

        Files will only be parsed lazily on 1st access. This helps avoiding
        circular dependencies when the file name also comes from a variable.
        """

        def _render(path: str) -> str:
            with Phase.use(Phase.UNDEFINED):
                return self._render_string(path)

        def _load_external_data(path: str) -> Any:
            if (
                not (
                    (self.dst_path / (path := _render(path)))
                    .resolve()
                    .is_relative_to(self.subproject.local_abspath)
                )
                and not self.unsafe
            ):
                raise ForbiddenPathError(
                    path=Path(path),
                    hint=(
                        "If you trust this path, you can override the check:\n"
                        "  - CLI: `--trust`/`--UNSAFE`\n"
                        "  - API: `trust=True`"
                    ),
                )
            return load_answersfile_data(self.dst_path, path, warn_on_missing=True)

        # Given those values are lazily rendered on 1st access then cached
        # the phase value is irrelevant and could be misleading.
        # As a consequence it is explicitly set to "undefined".
        return LazyDict(
            {
                name: lambda path=path: _load_external_data(path)
                for name, path in self.template.external_data.items()
            }
        )

    def _print_message(self, message: str) -> None:
        if message and not self.quiet:
            print(self._render_string(message), file=sys.stderr)

    def _answers_to_remember(self) -> Mapping[str, Any]:
        """Get only answers that will be remembered in the copier answers file."""
        # All internal values must appear first
        answers: AnyByStrDict = {}
        commit = self.template.commit
        src = self.template.url
        for key, value in (("_commit", commit), ("_src_path", src)):
            if value is not None:
                answers[key] = value
        # Other data goes next
        answers.update(
            (str(k), v)
            for (k, v) in self.answers.combined.items()
            if not k.startswith("_")
            and k not in self.answers.hidden
            and k not in self.template.secret_questions
            and k in self.template.questions_data
            and isinstance(k, JSONSerializable)
            and isinstance(v, JSONSerializable)
        )
        return answers

    def _execute_tasks(self, tasks: Sequence[Task]) -> None:
        """Run the given tasks.

        Arguments:
            tasks: The list of tasks to run.
        """
        operation = _operation.get()
        for i, task in enumerate(tasks):
            extra_context = {f"_{k}": v for k, v in task.extra_vars.items()}
            extra_context["_copier_operation"] = operation

            if not cast_to_bool(self._render_value(task.condition, extra_context)):
                continue

            task_cmd = task.cmd
            if isinstance(task_cmd, str):
                task_cmd = self._render_string(task_cmd, extra_context)
                use_shell = True
            else:
                task_cmd = [
                    self._render_string(str(part), extra_context) for part in task_cmd
                ]
                use_shell = False

            if not self.quiet:
                print(
                    colors.info
                    | f" > Running task {i + 1} of {len(tasks)}: {task_cmd}",
                    file=sys.stderr,
                )
            if self.pretend:
                continue

            working_directory = (
                # We can't use _render_path here, as that function has special handling
                # for files in the template
                self.subproject.local_abspath
                / Path(self._render_string(str(task.working_directory), extra_context))
            ).absolute()

            extra_env = {k[1:].upper(): str(v) for k, v in extra_context.items()}
            with local.cwd(working_directory), local.env(**extra_env):
                process = subprocess.run(
                    task_cmd, shell=use_shell, check=False, env=dict(local.env)
                )
                if process.returncode:
                    raise TaskError.from_process(process)

    def _render_context(self) -> AnyByStrMutableMapping:
        """Produce render context for Jinja."""
        conf = LazyDict(
            {
                "src_path": lambda: PurePath(self.template.local_abspath),
                "dst_path": lambda: PurePath(self.dst_path),
                "answers_file": lambda: PurePath(self.answers_relpath),
                "vcs_ref": lambda: self.resolved_vcs_ref,
                "vcs_ref_hash": lambda: self.template.commit_hash,
                "data": lambda: self.data,
                "settings": lambda: self.settings,
                "exclude": lambda: self.exclude,
                "use_prereleases": lambda: self.use_prereleases,
                "skip_if_exists": lambda: self.skip_if_exists,
                "cleanup_on_error": lambda: self.cleanup_on_error,
                "defaults": lambda: self.defaults,
                "user_defaults": lambda: self.user_defaults,
                "overwrite": lambda: self.overwrite,
                "pretend": lambda: self.pretend,
                "quiet": lambda: self.quiet,
                "conflict": lambda: self.conflict,
                "context_lines": lambda: self.context_lines,
                "unsafe": lambda: self.unsafe,
                "skip_answered": lambda: self.skip_answered,
                "skip_tasks": lambda: self.skip_tasks,
                "sep": lambda: os.sep,
                "os": lambda: OS,
            }
        )
        return dict(
            **self.answers.combined,
            _copier_answers=self._answers_to_remember(),
            _copier_conf=conf,
            _folder_name=self.subproject.local_abspath.name,
            _copier_python=sys.executable,
            _copier_phase=Phase.current(),
        )

    def _path_matcher(self, patterns: Iterable[str]) -> Callable[[Path], bool]:
        """Produce a function that matches against specified patterns."""
        # TODO Is normalization really needed?
        normalized_patterns = (normalize("NFD", pattern) for pattern in patterns)
        spec = PathSpec.from_lines(_pathspec_pattern, normalized_patterns)
        return spec.match_file

    def _solve_render_conflict(self, dst_relpath: Path) -> bool:
        """Properly solve render conflicts.

        It can ask the user if running in interactive mode.
        """
        assert not dst_relpath.is_absolute()
        printf(
            "conflict",
            dst_relpath,
            style=Style.DANGER,
            quiet=self.quiet,
            file_=sys.stderr,
        )
        if self.match_skip(dst_relpath):
            printf(
                "skip",
                dst_relpath,
                style=Style.OK,
                quiet=self.quiet,
                file_=sys.stderr,
            )
            return False
        if self.overwrite or dst_relpath == self.answers_relpath:
            printf(
                "overwrite",
                dst_relpath,
                style=Style.WARNING,
                quiet=self.quiet,
                file_=sys.stderr,
            )
            return True
        try:
            answer = confirm(f" Overwrite {dst_relpath}?", default=True).unsafe_ask()
        except EOFError as err:
            raise InteractiveSessionError("Consider using `--overwrite`") from err
        return bool(answer)

    def _render_allowed(
        self,
        dst_relpath: Path,
        is_dir: bool = False,
        is_symlink: bool = False,
        expected_contents: bytes | Path = b"",
        expected_mode: int | None = None,
    ) -> bool:
        """Determine if a file or directory can be rendered.

        Args:
            dst_relpath:
                Relative path to destination.
            is_dir:
                Indicate if the path must be treated as a directory or not.
            is_symlink:
                Indicate if the path must be treated as a symlink or not.
            expected_contents:
                Used to compare existing file contents with them. Allows to know if
                rendering is needed.
            expected_mode:
                Used to compare the existing file's mode bits with the
                template's, so a mode-only change between template versions
                is not misclassified as "identical". Only the executable bits
                (``0o111``) are compared, since those are the only mode bits
                tracked by git.
        """
        assert not dst_relpath.is_absolute()
        assert not expected_contents or not is_dir, "Dirs cannot have expected content"
        dst_abspath = Path(self.subproject.local_abspath, dst_relpath)
        previous_is_symlink = dst_abspath.is_symlink()
        try:
            previous_content: bytes | Path
            if previous_is_symlink:
                previous_content = dst_abspath.readlink()
            else:
                previous_content = dst_abspath.read_bytes()
        except FileNotFoundError:
            printf(
                "create",
                dst_relpath,
                style=Style.OK,
                quiet=self.quiet,
                file_=sys.stderr,
            )
            return True
        except PermissionError as error:
            # HACK https://bugs.python.org/issue43095
            if not (error.errno == 13 and platform.system() == "Windows"):
                raise
        except IsADirectoryError:
            assert is_dir
        mode_matches = True
        if expected_mode is not None and not previous_is_symlink and not is_dir:
            try:
                dst_exec_bits = dst_abspath.stat().st_mode & 0o111
            except (FileNotFoundError, PermissionError):
                dst_exec_bits = None
            else:
                mode_matches = dst_exec_bits == (expected_mode & 0o111)
        if is_dir or (
            previous_content == expected_contents
            and previous_is_symlink == is_symlink
            and mode_matches
        ):
            printf(
                "identical",
                dst_relpath,
                style=Style.IGNORE,
                quiet=self.quiet,
                file_=sys.stderr,
            )
            return is_dir
        return self._solve_render_conflict(dst_relpath)

    def _ask(self) -> None:  # noqa: C901
        """Ask the questions of the questionnaire and record their answers."""
        self.answers = AnswersMap(
            user_defaults=self.user_defaults,
            init=self.data,
            last=self.subproject.last_answers,
            metadata=self.template.metadata,
            external=self._external_data(),
        )

        for var_name, details in self.template.questions_data.items():
            question = Question(
                answers=self.answers,
                context=self._render_context(),
                jinja_env=self.jinja_env,
                settings=self.settings,
                var_name=var_name,
                **details,
            )
            # Delete last answer if it cannot be parsed or validated, so a new
            # valid answer can be provided.
            if var_name in self.answers.last:
                try:
                    answer = question.parse_answer(self.answers.last[var_name])
                    question.validate_answer(answer)
                except Exception:  # noqa: BLE001
                    del self.answers.last[var_name]

            ask = question.get_ask()

            # if when is false, we should skip the question and discard
            # whatever previous values we had.
            if not question.get_when():
                # Omit its answer from the answers file.
                self.answers.hide(var_name)
                # Delete last answers to re-compute the answer from the default
                # value (if it exists).
                if var_name in self.answers.last:
                    del self.answers.last[var_name]
                # Skip immediately to the next question when it has no default
                # value.
                if question.get_default() is MISSING:
                    continue

            if not any(fnmatchcase(var_name, ask_pattern) for ask_pattern in self.ask):
                # If the user didn't explicitly request the question be asked,
                # it may now be skipped by `--data`, `--skip-answered`, or `--defaults`.
                if var_name in self.answers.init:
                    # Try to parse and validate (if the question has a validator)
                    # the answer value.
                    answer = question.parse_answer(self.answers.init[var_name])
                    question.validate_answer(answer)
                    self.answers.user[var_name] = answer
                    continue
                if var_name in self.answers.last and (self.skip_answered or not ask):
                    continue
                if not ask:
                    # if the question ask: False, and we don't have a previous answer,
                    # we use the default value if it exists.
                    answer = question.get_default()
                    if answer is not MISSING:
                        self.answers.user[var_name] = answer
                    continue
                if self.defaults:
                    answer = question.get_default()
                    if answer is MISSING:
                        raise ValueError(f'Question "{var_name}" is required')
                    self.answers.user[var_name] = answer
                    continue

            # Display TUI and ask user interactively only without --defaults
            try:
                new_answer = unsafe_prompt(
                    [question.get_questionary_structure()],
                    answers={question.var_name: question.get_default()},
                )[question.var_name]
            except EOFError as err:
                raise InteractiveSessionError(
                    "Use `--defaults` and/or `--data`/`--data-file`"
                ) from err
            except KeyboardInterrupt as err:
                raise CopierAnswersInterrupt(
                    self.answers, question, self.template
                ) from err
            self.answers.user[var_name] = new_answer

        # Reload external data, which may depend on answers
        self.answers.external = self._external_data()

    @property
    def answers_relpath(self) -> Path:
        """Obtain the proper relative path for the answers file.

        It comes from:

        1. User choice.
        2. Template default.
        3. Copier default.
        """
        path = self.answers_file or self.template.answers_relpath
        template = self.jinja_env.from_string(str(path))
        # HACK: Override `_copier_conf.answers_file` in the render context to
        # avoid infinite recursion when accessing it in a Jinja context hook via
        # `copier-templates-extensions`.
        context = self._render_context()
        context["_copier_conf"]["answers_file"] = ""
        return Path(template.render(**context))

    @cached_property
    def all_exclusions(self) -> Sequence[str]:
        """Combine default, template and user-chosen exclusions."""
        return self.template.exclude + tuple(self.exclude)

    @cached_property
    def all_skip_if_exists(self) -> Sequence[str]:
        """Combine default and template skip-if-exists patterns."""
        return tuple(chain(self.skip_if_exists, self.template.skip_if_exists))

    @cached_property
    def jinja_env(self) -> SandboxedEnvironment:
        """Return a pre-configured Jinja environment.

        Respects template settings.
        """
        loader = CopierTemplateLoader(self.template.local_abspath)
        default_extensions = [
            "jinja2_ansible_filters.AnsibleCoreFiltersExtension",
            YieldExtension,
        ]
        extensions = default_extensions + list(self.template.jinja_extensions)
        envops = dict(self.template.envops)

        if undefined_class := envops.get("undefined"):
            if undefined_class in {"jinja2.Undefined", "jinja2.StrictUndefined"}:
                envops["undefined"] = import_string(undefined_class)
            else:
                raise ConfigFileError(
                    f"Unsupported envops.undefined value specified: {undefined_class}.\n"
                    'Supported values are "jinja2.Undefined" and "jinja2.StrictUndefined".'
                )
        try:
            env = SandboxedEnvironment(loader=loader, extensions=extensions, **envops)
        except ModuleNotFoundError as error:
            raise ExtensionNotFoundError(
                f"Copier could not load some Jinja extensions:\n{error}\n"
                "Make sure to install these extensions alongside Copier itself.\n"
                "See the docs at https://copier.readthedocs.io/en/latest/configuring/#jinja_extensions"
            )

        def to_json_fallback(value: Any) -> Any:
            if isinstance(value, LazyDict):
                return dict(value)
            if isinstance(value, PurePath):
                return str(value)
            return value

        # patch the `to_json` filter to support Pydantic dataclasses
        env.filters["to_json"] = partial(
            env.filters["to_json"],
            default=partial(to_jsonable_python, fallback=to_json_fallback),
        )

        # Add a global function to join filesystem paths.
        path_type = {
            "posix": PurePosixPath,
            "windows": PureWindowsPath,
            "native": PurePath,
        }

        def _pathjoin(
            *path: str, mode: Literal["posix", "windows", "native"] = "posix"
        ) -> str:
            return str(path_type[mode](*path))

        env.globals["pathjoin"] = _pathjoin
        return env

    @cached_property
    def match_exclude(self) -> Callable[[Path], bool]:
        """Get a callable to match paths against all exclusions."""
        # Include the current operation in the rendering context.
        # Note: This method is a cached property, it needs to be regenerated
        # when reusing an instance in different contexts.
        extra_context = {"_copier_operation": _operation.get()}
        regex_linebreak = re.compile(r"\r\n|\r|\n")
        return self._path_matcher(
            chain.from_iterable(
                regex_linebreak.split(
                    self._render_string(exclusion, extra_context=extra_context),
                )
                for exclusion in self.all_exclusions
            )
        )

    @cached_property
    def match_skip(self) -> Callable[[Path], bool]:
        """Get a callable to match paths against all skip-if-exists patterns."""
        return self._path_matcher(map(self._render_string, self.all_skip_if_exists))

    def _render_template(self) -> None:
        """Render the template in the subproject root."""
        follow_symlinks = not self.template.preserve_symlinks
        dst_root = self.dst_path.resolve()
        for src in scantree(str(self.template_copy_root), follow_symlinks):
            src_abspath = Path(src.path)
            # If the source is a symlink, we are not preserving symlinks, and the
            # symlink target is outside the template root, this means that we are
            # copying a file/directory from outside the template, which is
            # forbidden, so raise an error.
            if (
                src_abspath.is_symlink()
                and not self.template.preserve_symlinks
                and not (src_abspath.resolve()).is_relative_to(
                    self.template.local_abspath
                )
            ):
                raise ForbiddenPathError(
                    path=src_abspath.relative_to(self.template_copy_root)
                )
            src_relpath = Path(src_abspath).relative_to(self.template.local_abspath)
            dst_relpaths_ctxs = self._render_path(
                Path(src_abspath).relative_to(self.template_copy_root)
            )
            for dst_relpath, ctx in dst_relpaths_ctxs:
                dst_abspath = dst_root / dst_relpath
                if dst_abspath.is_symlink():
                    # If destination path is a symlink, it can safely point outside the
                    # subproject dir, while still itself existing within the subproject.
                    # (So long as nothing is templated into it (if it is a directory),
                    # which would be caught by that path's own check.)
                    # Therefore avoid resolving the symlink itself:
                    dst_realpath = dst_abspath.parent.resolve() / dst_abspath.name
                else:
                    dst_realpath = dst_abspath.resolve()
                if not dst_realpath.is_relative_to(dst_root):
                    raise ForbiddenPathError(path=dst_relpath)
                if self.match_exclude(dst_relpath):
                    continue
                if src.is_symlink() and self.template.preserve_symlinks:
                    self._render_symlink(src_relpath, dst_relpath)
                elif src.is_dir(follow_symlinks=follow_symlinks):
                    self._render_folder(dst_relpath)
                else:
                    self._render_file(src_relpath, dst_relpath, extra_context=ctx or {})

    def _render_file(  # noqa: C901
        self,
        src_relpath: Path,
        dst_relpath: Path,
        extra_context: AnyByStrDict | None = None,
    ) -> None:
        """Render one file.

        Args:
            src_relpath:
                File to be rendered. It must be a path relative to the template
                root.
            dst_relpath:
                File to be created. It must be a path relative to the subproject
                root.
            extra_context:
                Additional variables to use for rendering the template.
        """
        # TODO Get from main.render_file()
        assert not src_relpath.is_absolute()
        assert not dst_relpath.is_absolute()
        src_abspath = self.template.local_abspath / src_relpath
        if src_relpath.name.endswith(self.template.templates_suffix):
            try:
                tpl = self.jinja_env.get_template(src_relpath.as_posix())
            except UnicodeDecodeError:
                if self.template.templates_suffix:
                    # suffix is not empty, re-raise
                    raise
                # suffix is empty, fallback to copy
                new_content = src_abspath.read_bytes()
            else:
                new_content = tpl.render(
                    **self._render_context(), **(extra_context or {})
                ).encode()
                if get_yield_context(self.jinja_env).yield_name:
                    raise YieldTagInFileError(
                        f"File {src_relpath} contains a yield tag, but it is not allowed."
                    )
        else:
            new_content = src_abspath.read_bytes()
        dst_abspath = self.subproject.local_abspath / dst_relpath
        # Prefer the template's git-index mode over ``stat().st_mode`` so
        # that executable bits committed by the template author are
        # honored even on filesystems that don't represent them on disk
        # (notably Windows). ``stat().st_mode`` is used for
        # non-executable-bit flags (user/group/world read/write, etc.)
        # and as a fallback when the file isn't tracked in the
        # template's git index — e.g. local directory templates without
        # a git repo, or untracked files.
        stat_mode = src_abspath.stat().st_mode
        git_mode = self.template.git_index_modes.get(
            PurePosixPath(src_relpath.as_posix())
        )
        if git_mode is None:
            src_mode = stat_mode
        else:
            # Merge the git-tracked executable bits with the filesystem's
            # non-exec bits so we don't lose read/write flags that matter
            # for the destination chmod.
            src_mode = (stat_mode & ~0o111) | (git_mode & 0o111)
        if not self._render_allowed(
            dst_relpath,
            expected_contents=new_content,
            expected_mode=src_mode,
        ):
            return
        if not self.pretend:
            dst_abspath.parent.mkdir(parents=True, exist_ok=True)
            if dst_abspath.is_symlink():
                # Writing to a symlink just writes to its target, so if we want to
                # replace a symlink with a file we have to unlink it first
                dst_abspath.unlink()
            dst_abspath.write_bytes(new_content)
            if (dst_mode := dst_abspath.stat().st_mode) != src_mode:
                try:
                    dst_abspath.chmod(src_mode)
                except PermissionError:
                    # In some filesystems (e.g., gcsfuse), `chmod` is not allowed,
                    # so we suppress the `PermissionError` here.
                    warnings.warn(
                        f"Path permissions for {dst_abspath} cannot be changed from "
                        f"{stat.filemode(dst_mode)} to {stat.filemode(src_mode)}",
                        stacklevel=2,
                    )
            self._sync_index_executable_bit(dst_relpath, src_mode)

    def _sync_index_executable_bit(self, dst_relpath: Path, src_mode: int) -> None:
        """Propagate executable-bit changes to the destination's index.

        Delegates to the destination subproject's VCS backend, which records
        the executable bit wherever its own index needs explicit updating
        (for git, only when ``core.fileMode`` is ``false``). Failures are
        swallowed by the backend so that copying or updating cannot be broken
        by an unrelated VCS problem.
        """
        subproject_vcs = self.subproject.vcs
        if subproject_vcs is None:
            return
        backend_for(subproject_vcs).sync_executable_bit(
            self.subproject.local_abspath,
            str(dst_relpath),
            bool(src_mode & 0o111),
        )

    def _render_symlink(self, src_relpath: Path, dst_relpath: Path) -> None:
        """Render one symlink.

        Args:
            src_relpath:
                Symlink to be rendered. It must be a path relative to the
                template root.
            dst_relpath:
                Symlink to be created. It must be a path relative to the
                subproject root.
        """
        assert not src_relpath.is_absolute()
        assert not dst_relpath.is_absolute()
        if dst_relpath is None or self.match_exclude(dst_relpath):
            return

        src_abspath = self.template.local_abspath / src_relpath
        src_target = src_abspath.readlink()
        if src_abspath.name.endswith(self.template.templates_suffix):
            dst_target = Path(self._render_string(str(src_target)))
        else:
            dst_target = src_target

        if not self._render_allowed(
            dst_relpath,
            expected_contents=dst_target,
            is_symlink=True,
        ):
            return

        if not self.pretend:
            dst_abspath = self.subproject.local_abspath / dst_relpath
            # symlink_to doesn't overwrite existing files, so delete it first
            if dst_abspath.is_symlink() or dst_abspath.exists():
                dst_abspath.unlink()
            dst_abspath.parent.mkdir(parents=True, exist_ok=True)
            dst_abspath.symlink_to(dst_target)
            if sys.platform == "darwin":
                # Only macOS supports permissions on symlinks.
                # Other platforms just copy the permission of the target
                src_mode = src_abspath.lstat().st_mode
                dst_abspath.lchmod(src_mode)

    def _render_folder(self, dst_relpath: Path) -> None:
        """Create one folder (without content).

        Args:
            dst_relpath:
                Folder to be created. It must be a path relative to the
                subproject root.
        """
        assert not dst_relpath.is_absolute()
        if not self.pretend and self._render_allowed(dst_relpath, is_dir=True):
            dst_abspath = self.subproject.local_abspath / dst_relpath
            dst_abspath.mkdir(parents=True, exist_ok=True)

    def _render_parts(  # noqa: C901
        self,
        parts: tuple[str, ...],
        rendered_parts: tuple[str, ...] | None = None,
        extra_context: AnyByStrDict | None = None,
        is_template: bool = False,
        source_parts: tuple[str, ...] = (),
    ) -> Iterable[tuple[Path, AnyByStrDict | None]]:
        """Render a set of parts into path and context pairs.

        If a yield tag is found in a part, it will recursively yield multiple path and
        context pairs.
        """
        if rendered_parts is None:
            rendered_parts = ()

        if not parts:
            rendered_path = Path(*rendered_parts)

            templated_sibling = (
                self.template.local_abspath
                / f"{rendered_path}{self.template.templates_suffix}"
            )
            if is_template or not templated_sibling.exists():
                yield rendered_path, extra_context

            return

        part = parts[0]
        parts = parts[1:]
        source_parts = source_parts + (part,)
        source_path = Path(*source_parts)

        if not extra_context:
            extra_context = {}

        # If the `part` has a yield tag, `self.jinja_env` will be set with the yield
        # name and iterable
        try:
            rendered_part = self._render_string(part, extra_context=extra_context)
        except TemplateError as error:
            raise UserMessageError(
                f"Error rendering template path {source_path}: {error}"
            ) from error

        ctx = get_yield_context(self.jinja_env)
        yield_name = ctx.yield_name
        if yield_name:
            for value in ctx.yield_iterable or ():
                new_context = {**extra_context, yield_name: value}
                try:
                    rendered_part = self._render_string(part, extra_context=new_context)
                except TemplateError as error:
                    raise UserMessageError(
                        f"Error rendering template path {source_path}: {error}"
                    ) from error
                if str(self.answers_relpath) == rendered_part:
                    if rendered_parts:
                        deprecate_answers_file_template_path()
                    yield self.answers_relpath, new_context
                    continue

                # Skip if any part is rendered as an empty string
                if not rendered_part:
                    continue

                yield from self._render_parts(
                    parts,
                    rendered_parts + (rendered_part,),
                    new_context,
                    is_template,
                    source_parts,
                )

            return

        # Skip if any part is rendered as an empty string
        if not rendered_part:
            return

        if str(self.answers_relpath) == rendered_part:
            if rendered_parts:
                deprecate_answers_file_template_path()
            yield (self.answers_relpath, extra_context)
            return

        yield from self._render_parts(
            parts,
            rendered_parts + (rendered_part,),
            extra_context,
            is_template,
            source_parts,
        )

    def _render_path(self, relpath: Path) -> Iterable[tuple[Path, AnyByStrDict | None]]:
        """Render one relative path into multiple path and context pairs.

        Args:
            relpath:
                The relative path to be rendered. Obviously, it can be templated.
        """
        is_template = relpath.name.endswith(self.template.templates_suffix)
        templated_sibling = (
            self.template_copy_root / f"{relpath}{self.template.templates_suffix}"
        )
        # With an empty suffix, the templated sibling always exists.
        if templated_sibling.exists() and self.template.templates_suffix:
            return
        if self.template.templates_suffix and is_template:
            relpath = relpath.with_suffix("")

        yield from self._render_parts(relpath.parts, is_template=is_template)

    def _render_string(
        self, string: str, extra_context: AnyByStrDict | None = None
    ) -> str:
        """Render one templated string.

        Args:
            string:
                The template source string.

            extra_context:
                Additional variables to use for rendering the template.
        """
        tpl = self.jinja_env.from_string(string)
        return tpl.render(**self._render_context(), **(extra_context or {}))

    def _render_value(
        self, value: _T, extra_context: AnyByStrDict | None = None
    ) -> str | _T:
        """Render a value, which may or may not be a templated string.

        Args:
            value:
                The value to render.

            extra_context:
                Additional variables to use for rendering the template.
        """
        try:
            return self._render_string(value, extra_context=extra_context)  # type: ignore[arg-type]
        except TypeError:
            return value

    @cached_property
    def resolved_vcs_ref(self) -> str | None:
        """Get the resolved VCS reference to use.

        This is either `vcs_ref` or the subproject template ref
        if `vcs_ref` is `VcsRef.CURRENT`.
        """
        if self.vcs_ref is VcsRef.CURRENT:
            if self.subproject.template is None:
                raise TypeError("Template not found")
            return self.subproject.template.ref
        return self.vcs_ref

    @cached_property
    def subproject(self) -> Subproject:
        """Get related subproject."""
        result = Subproject(
            local_abspath=self.dst_path.absolute(),
            answers_relpath=self.answers_file or Path(".copier-answers.yml"),
        )
        self._cleanup_hooks.append(result._cleanup)
        return result

    @cached_property
    def template(self) -> Template:
        url = self.src_path
        if not url:
            if self.subproject.template is None:
                raise TypeError("Template not found")
            url = str(self.subproject.template.url)
        ref = self.resolved_vcs_ref
        result = Template(url=url, ref=ref, use_prereleases=self.use_prereleases)
        self._cleanup_hooks.append(result._cleanup)
        return result

    @cached_property
    def template_copy_root(self) -> Path:
        """Absolute path from where to start copying.

        It points to the cloned template local abspath + the rendered subdir, if any.
        """
        subdir = self._render_string(self.template.subdirectory) or ""
        path = (self.template.local_abspath / subdir).resolve()
        if not path.is_relative_to(self.template.local_abspath):
            raise ForbiddenPathError(path=Path(subdir))
        return path

    # Main operations
    @as_operation("copy")
    def run_copy(self) -> None:
        """Generate a subproject from zero, ignoring what was in the folder.

        If `dst_path` was missing, it will be
        created. Otherwise, `src_path` be rendered
        directly into it, without worrying about evolving what was there
        already.

        See [generating a project][generating-a-project].
        """
        with suppress(AttributeError):
            # We might have switched operation context, ensure the cached property
            # is regenerated to re-render templates.
            del self.match_exclude

        self._check_unsafe("copy")
        self._print_message(self.template.message_before_copy)
        with Phase.use(Phase.PROMPT):
            self._ask()
        was_existing = self.subproject.local_abspath.exists()
        try:
            if not self.quiet:
                # TODO Unify printing tools
                print(
                    f"\nCopying from template version {self.template.version}",
                    file=sys.stderr,
                )
            with Phase.use(Phase.RENDER):
                self._render_template()
            if not self.quiet:
                # TODO Unify printing tools
                print()  # padding space
            if not self.skip_tasks:
                with Phase.use(Phase.TASKS):
                    self._execute_tasks(self.template.tasks)
        except Exception:
            if not was_existing and self.cleanup_on_error:
                try:
                    rmtree(self.subproject.local_abspath)
                except FileNotFoundError:
                    pass  # Nothing was created yet, so nothing to clean up.
                except OSError as cleanup_error:
                    # Never raise: another exception is already being handled.
                    warnings.warn(
                        f"Failed to clean up {self.subproject.local_abspath}: "
                        f"{cleanup_error}",
                        CleanupWarning,
                    )
            raise
        self._print_message(self.template.message_after_copy)
        if not self.quiet:
            # TODO Unify printing tools
            print()  # padding space

    @as_operation("copy")
    def run_recopy(self) -> None:
        """Update a subproject, keeping answers but discarding evolution."""
        if self.subproject.template is None:
            raise UserMessageError(
                "Cannot recopy because cannot obtain old template references "
                f"from `{self.subproject.answers_relpath}`."
            )
        with replace(self, src_path=self.subproject.template.url) as new_worker:
            new_worker.run_copy()

    def _print_template_update_info(self, subproject_template: Template) -> None:
        # TODO Unify printing tools
        if not self.quiet:
            if subproject_template.version == self.template.version:
                message = f"Keeping template version {self.template.version}"
            else:
                message = f"Updating to template version {self.template.version}"
            print(message, file=sys.stderr)

    @as_operation("update")
    def run_update(self) -> None:
        """Update a subproject that was already generated.

        See [updating a project][updating-a-project].
        """
        self._check_unsafe("update")
        # Check all you need is there
        if self.subproject.vcs not in {"git", "hg"}:
            # For Git destinations, show why Git rejected the path when it can,
            # e.g. a SHA-256 repository that this Git cannot read.
            reason = get_git_repo_error(self.subproject.local_abspath)
            if reason:
                raise UserMessageError(
                    "Updating is only supported in git- or hg-tracked "
                    "subprojects:\n"
                    f"{indent(reason.expandtabs(4), '    ')}"
                )
            raise UserMessageError(
                "Updating is only supported in git- or hg-tracked subprojects."
            )
        if self.subproject.is_dirty():
            raise UserMessageError(
                "Destination repository is dirty; cannot continue. "
                "Please commit or stash your local changes and retry."
            )
        if self.subproject.template is None or self.subproject.template.ref is None:
            raise UserMessageError(
                "Cannot update because cannot obtain old template references "
                f"from `{self.subproject.answers_relpath}`."
            )
        if self.template.commit is None:
            raise UserMessageError(
                "Updating is only supported in VCS-tracked templates."
            )
        if not self.subproject.template.version:
            raise UserMessageError(
                "Cannot update: version from last update not detected."
            )
        if not self.template.version:
            raise UserMessageError("Cannot update: version from template not detected.")
        if self.subproject.template.version > self.template.version:
            raise UserMessageError(
                f"You are downgrading from {self.subproject.template.version} to {self.template.version}. "
                "Downgrades are not supported."
            )
        if not self.overwrite:
            # Only git-tracked subprojects can be updated, so the user can
            # review the diff before committing; so we can safely avoid
            # asking for confirmation
            raise UserMessageError("Enable overwrite to update a subproject.")
        self._print_message(self.template.message_before_update)
        self._print_template_update_info(self.subproject.template)
        with suppress(AttributeError):
            # We might have switched operation context, ensure the cached property
            # is regenerated to re-render templates.
            del self.match_exclude

        self._apply_update()
        self._print_message(self.template.message_after_update)

    def _apply_update(self) -> None:
        """Apply a template update, using the subproject's VCS engine.

        The VCS used to *write* the project decides how the update is applied,
        regardless of the template's VCS, so cross-VCS updates work.
        """
        if self.subproject.vcs == "git":
            self._apply_update_git()
        elif self.subproject.vcs == "hg":
            self._apply_update_hg()
        else:
            raise UserMessageError(
                f"Updating is not supported for this VCS: {self.subproject.vcs!r}."
            )

    def _apply_update_git(self) -> None:  # noqa: C901
        git = get_git()
        subproject_top = Path(
            git(
                "-C", str(self.subproject.local_abspath), "rev-parse", "--show-toplevel"
            ).strip()
        )
        subproject_subdir = self.subproject.local_abspath.relative_to(subproject_top)
        # The temporary repositories borrow Git objects from the real destination,
        # so they must use the same object format to read them.
        object_format = get_git_object_format(subproject_top)

        with (
            TemporaryDirectory(
                prefix=f"{__name__}.old_copy.",
            ) as old_copy,
            TemporaryDirectory(
                prefix=f"{__name__}.new_copy.",
            ) as new_copy,
        ):
            # Copy old template into a temporary destination
            with replace(
                self,
                dst_path=old_copy / subproject_subdir,
                data=self.subproject.last_answers,
                defaults=True,
                quiet=True,
                src_path=self.subproject.template.url,  # type: ignore[union-attr]
                vcs_ref=self.subproject.template.commit,  # type: ignore[union-attr]
                # Exclude also paths listed in the new template version, so they
                # won't be included in the diff as deleted paths to prevent deletion.
                # https://github.com/orgs/copier-org/discussions/2345
                exclude=[*self.template.exclude, *self.exclude],
                ask=(),
            ) as old_worker:
                old_worker.run_copy()
            # Run pre-migration tasks
            with Phase.use(Phase.MIGRATE):
                self._execute_tasks(
                    self.template.migration_tasks("before", self.subproject.template)  # type: ignore[arg-type]
                )
            # Create a Git tree object from the current (possibly dirty) index
            # and keep the object reference.
            with local.cwd(subproject_top):
                subproject_head = git("write-tree").strip()
            with local.cwd(old_copy):
                self._git_initialize_repo(object_format)
                # Configure borrowing Git objects from the real destination.
                set_git_alternates(subproject_top)
                # Save a list of files that were intentionally removed in the generated
                # project to avoid recreating them during the update.
                files_removed = [
                    path
                    for path in split_nul(
                        git(
                            "diff-tree",
                            "-z",
                            "-r",
                            "--diff-filter=D",
                            "--name-only",
                            "HEAD",
                            subproject_head,
                        )
                    )
                    if not (subproject_top / path).exists()
                ]
            # Clear last answers cache to load possible answers migration, if
            # skip_answered flag is not set
            if self.skip_answered is False:
                self.answers = AnswersMap(external=self._external_data())
                with suppress(AttributeError):
                    del self.subproject.last_answers
            # Do a normal update in final destination
            with replace(
                self,
                # Files can change due to the historical diff, and those
                # changes are not detected in this process, so it's better to
                # say nothing than lie.
                # TODO
                quiet=True,
            ) as current_worker:
                current_worker.run_copy()
                self.answers = current_worker.answers
                self.answers.external = self._external_data()
            # Skip patterns must use the answers loaded or migrated during the update.
            files_removed = [
                path
                for path in files_removed
                if not self.match_skip(Path(path).relative_to(subproject_subdir))
            ]
            # Don't regenerate intentionally deleted paths
            for filename in files_removed:
                (subproject_top / filename).unlink(missing_ok=True)
            # Render with the same answers in an empty dir to avoid pollution
            with replace(
                self,
                dst_path=new_copy / subproject_subdir,
                data={
                    k: v
                    for k, v in self.answers.combined.items()
                    if not k.startswith("_")
                    and k not in self.answers.hidden
                    and isinstance(k, JSONSerializable)
                    and isinstance(v, JSONSerializable)
                },
                defaults=True,
                quiet=True,
                src_path=self.subproject.template.url,  # type: ignore[union-attr]
                vcs_ref=self.resolved_vcs_ref,
                ask=(),
            ) as new_worker:
                new_worker.run_copy()
            # Don't regenerate intentionally deleted paths
            for filename in files_removed:
                Path(new_copy, filename).unlink(missing_ok=True)
            with local.cwd(new_copy):
                self._git_initialize_repo(object_format)
                new_copy_head = git("rev-parse", "HEAD").strip()
            # Extract diff between temporary destination and real destination
            # with some special handling of newly added files in both the project
            # and the template.
            with local.cwd(old_copy):
                # Configure borrowing Git objects from the real destination and
                # temporary destination of the new template.
                set_git_alternates(subproject_top, Path(new_copy))
                # Create an empty file in the temporary destination when the
                # same file was added in *both* the project and the temporary
                # destination of the new template. With this minor change, the
                # diff between the temporary destination and the real
                # destination for such files will use the "update file mode"
                # instead of the "new file mode" which avoids deleting the file
                # content previously added in the project.
                diff_added_cmd = git[
                    "diff-tree", "-z", "-r", "--diff-filter=A", "--name-only"
                ]
                for filename in (
                    set(split_nul(diff_added_cmd("HEAD", subproject_head)))
                ) & set(split_nul(diff_added_cmd("HEAD", new_copy_head))):
                    f = Path(filename)
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.touch((subproject_top / filename).stat().st_mode)
                    git("add", "--force", "--", filename)
                self._git_commit("add new empty files")
                # Extract diff between temporary destination and real
                # destination
                diff_cmd = git[
                    "diff-tree",
                    f"--unified={self.context_lines}",
                    "HEAD",
                    subproject_head,
                ]
                # Get the list of modified files in the subproject directory
                # that match the skip-if-exists patterns. These are relative
                # paths anchored at the Git repo root because they will be used
                # with `git apply --exclude` later, which expects paths relative
                # to the repo root. Importantly, the skip-if-exists patterns
                # are anchored at the subproject root, which may be a
                # subdirectory of the Git repo, so we need to relativize the
                # paths accordingly for pattern matching.
                skip_if_exists_files = [
                    escape_git_path(f)
                    for f in split_nul(
                        diff_cmd(
                            "-z",
                            "-r",
                            "--no-commit-id",
                            "--name-only",
                            "--",
                            subproject_subdir,
                        )
                    )
                    if self.match_skip(Path(f).relative_to(subproject_subdir))
                ]
                try:
                    diff = diff_cmd("--inter-hunk-context=-1")
                except ProcessExecutionError:
                    print(
                        colors.warn
                        | "Make sure Git >= 2.24 is installed to improve updates.",
                        file=sys.stderr,
                    )
                    diff = diff_cmd("--inter-hunk-context=0")
            compared = dircmp(old_copy, new_copy)
            # Try to apply cached diff into final destination
            with local.cwd(subproject_top):
                apply_cmd = git[
                    "apply",
                    "--reject",
                    f"--exclude={subproject_subdir / self.answers_relpath}",
                ]
                # Exclude modified files that match the skip-if-exists patterns
                # to exclude them from the patch application.
                for filename in skip_if_exists_files:
                    apply_cmd = apply_cmd[f"--exclude={filename}"]
                ignored_files = git["status", "-z", "--ignored", "--porcelain"]()
                # returns "!! file1\0!! file2\0"
                # adds `--exclude file1 --exclude file2` to `git apply` command
                for filename in split_nul(ignored_files):
                    if filename.startswith("!! "):
                        filepath = filename[3:]
                        # Don't exclude template-generated files that happen to
                        # be gitignored — they should still be updated.
                        # Fixes #2729, regression of #1162.
                        if (Path(new_copy) / filepath).exists():
                            continue
                        apply_cmd = apply_cmd[f"--exclude={escape_git_path(filepath)}"]
                if diff:
                    retcode, _, stderr = (apply_cmd << diff).run(retcode=None)
                    # 1 is expected: some hunks were rejected or some files
                    # already exist. Above that, Git applied nothing at all.
                    if retcode > 1:
                        raise UserMessageError(
                            "Git could not reapply your changes on top of the new "
                            "template version. They are still in your Git history; "
                            "run `git restore .` to get them back.\n"
                            f"{indent(stderr.strip(), '    ')}"
                        )
                if self.conflict == "inline":
                    conflicted = []
                    old_path = Path(old_copy)
                    new_path = Path(new_copy)
                    # `--ignored` so we still find .rej files when the
                    # destination has a `*.rej` ignore rule.
                    status = split_nul(git("status", "-z", "--porcelain", "--ignored"))
                    for line in status:
                        # Filter merge rejections (part 1/2)
                        if not line.startswith(("?? ", "!! ")):
                            continue
                        # Remove prefix
                        fname = line[3:]
                        # Filter merge rejections (part 2/2)
                        if not fname.endswith(".rej"):
                            continue
                        # Remove ".rej" suffix
                        fname = fname[:-4]
                        # Undo possible non-rejected chunks
                        git(
                            # Ignore hooks to avoid errors from them or
                            # issues when .pre-commit-config.yaml is changed
                            "-c",
                            f"core.hooksPath={os.devnull}",
                            "checkout",
                            "--",
                            fname,
                        )
                        # 3-way-merge the file directly
                        git(
                            "merge-file",
                            "-L",
                            "before updating",
                            "-L",
                            "last update",
                            "-L",
                            "after updating",
                            "--",
                            fname,
                            old_path / fname,
                            new_path / fname,
                            retcode=None,
                        )
                        # Remove rejection witness
                        Path(f"{fname}.rej").unlink()
                        # The 3-way merge might have resolved conflicts automatically,
                        # so we need to check if the file contains conflict markers
                        # before storing the file name for marking it as unmerged after
                        # the loop.
                        with Path(fname).open("rb") as conflicts_candidate:
                            if any(
                                line.rstrip()
                                in {
                                    b"<<<<<<< before updating",
                                    b">>>>>>> after updating",
                                }
                                for line in conflicts_candidate
                            ):
                                conflicted.append(fname)
                    # We ran `git merge-file` outside of a regular merge operation,
                    # which means no merge conflict is recorded in the index.
                    # Only the usual stage 0 is recorded, with the hash of the current
                    # version.
                    # We therefore update the index with the missing stages:
                    # 1 = current (before updating)
                    # 2 = base (last update)
                    # 3 = other (after updating)
                    # See this SO post: https://stackoverflow.com/questions/79309642/
                    # and Git docs: https://git-scm.com/docs/git-update-index#_using_index_info.
                    if conflicted:
                        input_lines = []
                        for line in split_nul(
                            git("ls-files", "-z", "--stage", "--", *conflicted)
                        ):
                            perms_sha_mode, path = line.split("\t", 1)
                            perms, sha, _ = perms_sha_mode.split()
                            input_lines.append(f"0 {'0' * len(sha)}\t{path}")
                            input_lines.append(f"{perms} {sha} 2\t{path}")
                            with suppress(ProcessExecutionError):
                                # The following command will fail
                                # if the file did not exist in the previous version.
                                old_sha = git(
                                    "hash-object",
                                    "-w",
                                    "--",
                                    old_path / path,
                                ).strip()
                                input_lines.append(f"{perms} {old_sha} 1\t{path}")
                            with suppress(ProcessExecutionError):
                                # The following command will fail
                                # if the file was deleted in the latest version.
                                new_sha = git(
                                    "hash-object",
                                    "-w",
                                    "--",
                                    new_path / path,
                                ).strip()
                                input_lines.append(f"{perms} {new_sha} 3\t{path}")
                        (
                            git["update-index", "-z", "--index-info"]
                            << "\0".join(input_lines) + "\0"
                        )()
            # Trigger recursive removal of deleted files in last template version
            _remove_old_files(subproject_top, compared)

        # Run post-migration tasks
        with Phase.use(Phase.MIGRATE):
            self._execute_tasks(
                self.template.migration_tasks("after", self.subproject.template)  # type: ignore[arg-type]
            )

    def _apply_update_hg(self) -> None:
        """Apply a template update to a Mercurial-tracked subproject.

        Unlike the Git engine, this does not rely on Git plumbing. The project
        working copy is snapshotted, the old and new templates are rendered
        into temporary directories, and each changed file is reconciled with a
        three-way merge whose base is the old rendering, "ours" is the project
        snapshot, and "theirs" is the new rendering. The merge itself is done
        with `git merge-file`, which needs no repository and is far more
        portable than the POSIX `diff3` (notably on Windows).
        """
        if not is_git_available():
            raise UserMessageError(
                "Updating a Mercurial-tracked project requires `git` to be "
                "installed, to perform three-way file merges."
            )
        subproject_root = self.subproject.local_abspath
        subproject_top = backend_for("hg").repo_root(subproject_root)
        subproject_subdir = subproject_root.relative_to(subproject_top)
        with (
            TemporaryDirectory(prefix=f"{__name__}.presnapshot.") as snapshot,
            TemporaryDirectory(prefix=f"{__name__}.old_copy.") as old_copy,
            TemporaryDirectory(prefix=f"{__name__}.new_copy.") as new_copy,
        ):
            # Snapshot the project before it is overwritten by the new render.
            snapshot_root = Path(snapshot)
            copytree(
                subproject_root,
                snapshot_root / subproject_subdir,
                symlinks=True,
                dirs_exist_ok=True,
            )
            old_root = Path(old_copy) / subproject_subdir
            new_root = Path(new_copy) / subproject_subdir
            # Render the old template.
            with replace(
                self,
                dst_path=old_root,
                data=self.subproject.last_answers,
                defaults=True,
                quiet=True,
                src_path=self.subproject.template.url,  # type: ignore[union-attr]
                vcs_ref=self.subproject.template.commit,  # type: ignore[union-attr]
                exclude=[*self.template.exclude, *self.exclude],
                ask=(),
            ) as old_worker:
                old_worker.run_copy()
            with Phase.use(Phase.MIGRATE):
                self._execute_tasks(
                    self.template.migration_tasks("before", self.subproject.template)  # type: ignore[arg-type]
                )
            if self.skip_answered is False:
                self.answers = AnswersMap(external=self._external_data())
                with suppress(AttributeError):
                    del self.subproject.last_answers
            # Files the old template rendered but the user deleted from the
            # project (absent from the snapshot). They must not be recreated by
            # the refresh below, unless they match `skip_if_exists`.
            files_removed = [
                relpath
                for relpath in _iter_relative_files(old_root)
                if relpath != self.answers_relpath
                and not _entry_exists(snapshot_root / subproject_subdir / relpath)
            ]
            # Refresh the project working copy with the new template content.
            with replace(self, quiet=True) as current_worker:
                current_worker.run_copy()
                self.answers = current_worker.answers
                self.answers.external = self._external_data()
            # Skip patterns must use the answers loaded or migrated during the
            # update, so filter only now.
            for relpath in files_removed:
                if not self.match_skip(relpath):
                    _remove_entry(subproject_root / relpath)
            # Render the new template into a clean directory.
            with replace(
                self,
                dst_path=new_root,
                data={
                    k: v
                    for k, v in self.answers.combined.items()
                    if not k.startswith("_")
                    and k not in self.answers.hidden
                    and isinstance(k, JSONSerializable)
                    and isinstance(v, JSONSerializable)
                },
                defaults=True,
                quiet=True,
                src_path=self.subproject.template.url,  # type: ignore[union-attr]
                vcs_ref=self.resolved_vcs_ref,
                ask=(),
            ) as new_worker:
                new_worker.run_copy()
            self._reconcile_with_merge(
                snapshot_root / subproject_subdir,
                old_root,
                new_root,
                subproject_root,
                {str(p) for p in files_removed},
            )
        with Phase.use(Phase.MIGRATE):
            self._execute_tasks(
                self.template.migration_tasks("after", self.subproject.template)  # type: ignore[arg-type]
            )

    def _reconcile_with_merge(
        self,
        snapshot_root: Path,
        old_root: Path,
        new_root: Path,
        project_root: Path,
        files_removed: set[str],
    ) -> None:
        """Replay the template's evolution onto the project via 3-way merges.

        Args:
            snapshot_root: Pre-update copy of the project subtree.
            old_root: Rendering of the old template.
            new_root: Rendering of the new template.
            project_root: Live project subtree to update in place.
            files_removed: Files the user deleted from the project; they must
                not be recreated.
        """
        if self.pretend:
            # Nothing must be touched on disk in pretend mode; the render phase
            # already reported what would change.
            return
        merged_paths: set[Path] = set()
        rejected_paths: set[Path] = set()
        kept_paths: set[Path] = set()
        for relpath in _iter_relative_files(old_root, new_root):
            if relpath == self.answers_relpath or str(relpath) in files_removed:
                continue
            self._reconcile_path(
                relpath,
                snapshot_root,
                project_root,
                old_root,
                new_root,
                merged_paths,
                rejected_paths,
                kept_paths,
            )
        # Remove directories that became empty after deletions, mirroring the
        # git engine's behavior of pruning directories dropped from the template.
        for directory in sorted(
            (p for p in project_root.rglob("*") if p.is_dir()),
            key=lambda p: len(p.parts),
            reverse=True,
        ):
            with suppress(OSError):
                directory.rmdir()
        if merged_paths or rejected_paths or kept_paths:
            parts = [
                _conflict_summary("updated with conflict markers", merged_paths),
                _conflict_summary("written to `.rej` files", rejected_paths),
                _conflict_summary("left as your version", kept_paths),
            ]
            advice = "Resolve the conflicts, then commit."
            if rejected_paths:
                advice = "Resolve the conflicts, remove the `.rej` files, then commit."
            detail = " ".join(p for p in parts if p)
            raise UserMessageError(f"Merge conflicts while updating. {detail} {advice}")

    def _reconcile_path(
        self,
        relpath: Path,
        snapshot_root: Path,
        project_root: Path,
        old_root: Path,
        new_root: Path,
        merged_paths: set[Path],
        rejected_paths: set[Path],
        kept_paths: set[Path],
    ) -> None:
        """Reconcile a single relative path between old and new template.

        Files the user did not touch take the template version. Files changed on
        both sides are three-way merged when they are text; binaries and
        symlinks cannot be merged line-wise, so the user's version is kept and
        the path is reported as a conflict.
        """
        old_p = old_root / relpath
        new_p = new_root / relpath
        dst_p = project_root / relpath
        ours_p = snapshot_root / relpath
        if self.match_skip(relpath) and _entry_exists(dst_p):
            return
        if not _entry_exists(new_p):
            # Template removed the entry: delete it if untouched by the user.
            if _entry_exists(old_p) and _same_entry(ours_p, old_p):
                _remove_entry(dst_p)
            return
        user_untouched = (
            _same_entry(ours_p, old_p)
            if _entry_exists(old_p)
            else not (_entry_exists(ours_p))
        )
        template_changed = (not _entry_exists(old_p)) or not _same_entry(old_p, new_p)
        if not template_changed:
            return
        if user_untouched:
            # Take the template version verbatim (file or symlink).
            _replace_with(new_p, dst_p)
            return
        # The user changed the entry too. Symlinks and binaries have no
        # line-based merge: keep the user's version and report a conflict.
        if (
            new_p.is_symlink()
            or old_p.is_symlink()
            or ours_p.is_symlink()
            or _is_binary(new_p)
            or _is_binary(old_p)
            or _is_binary(ours_p)
        ):
            # `run_copy` overwrote the working copy with the new template, so
            # restore the user's version from the snapshot before reporting.
            if _entry_exists(ours_p):
                _replace_with(ours_p, dst_p)
            else:
                _remove_entry(dst_p)
            kept_paths.add(relpath)
            return
        # Text files, changed on both sides.
        if self.conflict == "rej":
            self._apply_rej(project_root, ours_p, old_p, new_p, rejected_paths, relpath)
            return
        # inline: three-way merge the user's version with the old base and the
        # new template.
        self._merge_file(
            dst_p, ours_p, old_p if _entry_exists(old_p) else _EMPTY, new_p
        )
        if _has_conflict_markers(dst_p):
            merged_paths.add(relpath)

    def _apply_rej(
        self,
        project_root: Path,
        ours_p: Path,
        old_p: Path,
        new_p: Path,
        rejected_paths: set[Path],
        relpath: Path,
    ) -> None:
        """Apply the template change with `git apply --reject` (`--conflict rej`).

        The user's version is restored first (the render overwrote it), then the
        template's diff is applied on top; hunks that do not apply are written
        to a `<file>.rej` sidecar, matching git's behavior.
        """
        dst_p = project_root / relpath
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        _replace_with(ours_p if _entry_exists(ours_p) else _EMPTY, dst_p)
        patch = _unified_diff(old_p if _entry_exists(old_p) else _EMPTY, new_p, relpath)
        with TemporaryDirectory(prefix=f"{__name__}.rej.") as tmp:
            patch_file = Path(tmp) / "change.patch"
            patch_file.write_text(patch, errors="surrogateescape")
            with local.cwd(project_root):
                rc = get_git()["apply", "--reject", "--", str(patch_file)].run(
                    retcode=None
                )[0]
        if rc != 0:
            rejected_paths.add(relpath)

    def _merge_file(
        self, dst_p: Path, ours_p: Path, base_p: Path, theirs_p: Path
    ) -> None:
        """3-way merge the user version, base and new template into `dst_p`."""
        dst_p.parent.mkdir(parents=True, exist_ok=True)
        if dst_p.is_symlink():
            dst_p.unlink()
        dst_p.write_bytes(ours_p.read_bytes() if ours_p.is_file() else b"")
        rc = get_git()[
            "merge-file",
            "-L",
            "before updating",
            "-L",
            "last update",
            "-L",
            "after updating",
            "--",
            str(dst_p),
            str(base_p),
            str(theirs_p),
        ].run(retcode=None)[0]
        if rc > 1:
            raise UserMessageError(f"Merge failed for {dst_p.name}.")

    def _git_initialize_repo(self, object_format: str = "sha1") -> None:
        """Initialize a git repository in the current directory.

        Args:
            object_format: The object format (hash algorithm) of the repository.
        """
        git = get_git()
        git("init", f"--object-format={object_format}", retcode=None)
        git("add", ".")
        self._git_commit()

    def _git_commit(self, message: str = "dumb commit") -> None:
        git = get_git()
        # 1st commit could fail if any pre-commit hook reformats code
        # 2nd commit uses --no-verify to disable pre-commit-like checks
        git(
            "commit",
            "--allow-empty",
            "-am",
            f"{message} 1",
            "--no-gpg-sign",
            retcode=None,
        )
        git(
            "commit",
            "--allow-empty",
            "-am",
            f"{message} 2",
            "--no-gpg-sign",
            "--no-verify",
        )


def run_copy(
    src_path: str,
    dst_path: Path | str = ".",
    data: dict[str, Any] | None = None,
    *,
    answers_file: Path | str | None = None,
    vcs_ref: str | VcsRef | None = None,
    settings: Settings | SettingsModel | None = None,
    exclude: Sequence[str] = (),
    use_prereleases: bool = False,
    skip_if_exists: Sequence[str] = (),
    cleanup_on_error: bool = True,
    defaults: bool = False,
    user_defaults: dict[str, Any] | None = None,
    overwrite: bool = False,
    pretend: bool = False,
    quiet: bool = False,
    unsafe: bool = False,
    skip_tasks: bool = False,
    ask: Sequence[str] = (),
) -> Worker:
    """Copy a template to a destination, from zero."""
    with Worker(
        src_path=src_path,
        dst_path=Path(dst_path),
        data=data or {},
        answers_file=(
            RelativePath(answers_file)
            if isinstance(answers_file, str)
            else answers_file
        ),
        vcs_ref=vcs_ref,
        settings=(
            SettingsModel(defaults=settings.defaults, trust=settings.trust)
            if isinstance(settings, Settings)
            else (settings or SettingsModel.from_file())
        ),
        exclude=exclude,
        use_prereleases=use_prereleases,
        skip_if_exists=skip_if_exists,
        cleanup_on_error=cleanup_on_error,
        defaults=defaults,
        user_defaults=user_defaults or {},
        overwrite=overwrite,
        pretend=pretend,
        quiet=quiet,
        unsafe=unsafe,
        skip_tasks=skip_tasks,
        ask=ask,
    ) as worker:
        worker.run_copy()
    return worker


def run_recopy(
    dst_path: Path | str = ".",
    data: dict[str, Any] | None = None,
    *,
    answers_file: Path | str | None = None,
    vcs_ref: str | VcsRef | None = None,
    settings: Settings | SettingsModel | None = None,
    exclude: Sequence[str] = (),
    use_prereleases: bool = False,
    skip_if_exists: Sequence[str] = (),
    cleanup_on_error: bool = True,
    defaults: bool = False,
    user_defaults: dict[str, Any] | None = None,
    overwrite: bool = False,
    pretend: bool = False,
    quiet: bool = False,
    unsafe: bool = False,
    skip_answered: bool = False,
    skip_tasks: bool = False,
    ask: Sequence[str] = (),
) -> Worker:
    """Update a subproject from its template, discarding subproject evolution."""
    with Worker(
        dst_path=Path(dst_path),
        data=data or {},
        answers_file=(
            RelativePath(answers_file)
            if isinstance(answers_file, str)
            else answers_file
        ),
        vcs_ref=vcs_ref,
        settings=(
            SettingsModel(defaults=settings.defaults, trust=settings.trust)
            if isinstance(settings, Settings)
            else (settings or SettingsModel.from_file())
        ),
        exclude=exclude,
        use_prereleases=use_prereleases,
        skip_if_exists=skip_if_exists,
        cleanup_on_error=cleanup_on_error,
        defaults=defaults,
        user_defaults=user_defaults or {},
        overwrite=overwrite,
        pretend=pretend,
        quiet=quiet,
        unsafe=unsafe,
        skip_answered=skip_answered,
        skip_tasks=skip_tasks,
        ask=ask,
    ) as worker:
        worker.run_recopy()
    return worker


def run_update(
    dst_path: Path | str = ".",
    data: dict[str, Any] | None = None,
    *,
    answers_file: Path | str | None = None,
    vcs_ref: str | VcsRef | None = None,
    settings: Settings | SettingsModel | None = None,
    exclude: Sequence[str] = (),
    use_prereleases: bool = False,
    skip_if_exists: Sequence[str] = (),
    cleanup_on_error: bool = True,
    defaults: bool = False,
    user_defaults: dict[str, Any] | None = None,
    overwrite: bool = False,
    pretend: bool = False,
    quiet: bool = False,
    conflict: Literal["inline", "rej"] = "inline",
    context_lines: PositiveInt = 3,
    unsafe: bool = False,
    skip_answered: bool = False,
    skip_tasks: bool = False,
    ask: Sequence[str] = (),
) -> Worker:
    """Update a subproject, from its template."""
    with Worker(
        dst_path=Path(dst_path),
        data=data or {},
        answers_file=(
            RelativePath(answers_file)
            if isinstance(answers_file, str)
            else answers_file
        ),
        vcs_ref=vcs_ref,
        settings=(
            SettingsModel(defaults=settings.defaults, trust=settings.trust)
            if isinstance(settings, Settings)
            else (settings or SettingsModel.from_file())
        ),
        exclude=exclude,
        use_prereleases=use_prereleases,
        skip_if_exists=skip_if_exists,
        cleanup_on_error=cleanup_on_error,
        defaults=defaults,
        user_defaults=user_defaults or {},
        overwrite=overwrite,
        pretend=pretend,
        quiet=quiet,
        conflict=conflict,
        context_lines=context_lines,
        unsafe=unsafe,
        skip_answered=skip_answered,
        skip_tasks=skip_tasks,
        ask=ask,
    ) as worker:
        worker.run_update()
    return worker


def get_update_data(
    dst_path: Path | str = ".",
    answers_file: Path | str | None = None,
    use_prereleases: bool = False,
) -> tuple[bool, str, str]:
    """Gets data regarding if a subproject has updates.

    Returns a tuple containing a bool for if the project has an update,
    a string containing a project's current version, and a string containing
    the latest version of the template available.

    See [checking a project][checking-a-project].
    """
    with Worker(
        dst_path=Path(dst_path),
        answers_file=(
            RelativePath(answers_file)
            if isinstance(answers_file, str)
            else answers_file
        ),
        use_prereleases=use_prereleases,
    ) as worker:
        if worker.subproject.template is None or worker.subproject.template.ref is None:
            raise UserMessageError(
                "Cannot check because cannot obtain old template references "
                f"from `{worker.subproject.answers_relpath}`."
            )
        if worker.template.commit is None:
            raise UserMessageError(
                "Checking is only supported in VCS-tracked templates."
            )
        if not worker.subproject.template.version:
            raise UserMessageError(
                "Cannot check: version from last update not detected."
            )
        if not worker.template.version:
            raise UserMessageError("Cannot check: version from template not detected.")

        update_available = worker.template.version > worker.subproject.template.version
        current_version = str(worker.subproject.template.version)
        latest_version = str(worker.template.version)

    return (update_available, current_version, latest_version)


def _iter_relative_files(*roots: Path) -> Iterator[Path]:
    """Yield files and symlinks present in any of `roots`, as relative paths.

    Paths are deduplicated and sorted, so callers see each relative path once.
    Symlinks are yielded as leaves; their targets are not followed.
    """
    seen: set[Path] = set()
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("*"):
            if path.is_symlink() or path.is_file():
                seen.add(path.relative_to(root))
    yield from sorted(seen)


def _is_binary(path: Path) -> bool:
    """Tell whether `path` holds binary content (a NUL byte within a sample)."""
    if not path.is_file() or path.is_symlink():
        return False
    with path.open("rb") as f:
        return b"\0" in f.read(8000)


def _same_entry(a: Path, b: Path) -> bool:
    """Tell whether two working-tree entries are identical.

    Compares symlink targets for symlinks, and exact bytes for regular files.
    Missing entries never match an existing one.
    """
    if not a.exists() and not a.is_symlink():
        return not b.exists() and not b.is_symlink()
    if not b.exists() and not b.is_symlink():
        return False
    if a.is_symlink() or b.is_symlink():
        return a.is_symlink() and b.is_symlink() and a.readlink() == b.readlink()
    return a.read_bytes() == b.read_bytes()


_EMPTY = Path(os.devnull)
"""A path that reads as empty, usable as a merge base for new files."""


def _conflict_summary(action: str, paths: set[Path]) -> str:
    """Describe conflict paths compactly, or return an empty string."""
    if not paths:
        return ""
    names = ", ".join(sorted(str(p) for p in paths))
    noun = "file" if len(paths) == 1 else "files"
    return f"{noun.capitalize()} {action}: {names}."


def _unified_diff(old_p: Path, new_p: Path, relpath: Path) -> str:
    """Return a git-style unified diff turning `old_p` into `new_p`.

    Both sides are text lines relative to `relpath`, with `a/` and `b/`
    prefixes, so the result is directly consumable by `git apply`.
    """
    old_lines = old_p.read_text(errors="surrogateescape").splitlines(keepends=True)
    new_lines = new_p.read_text(errors="surrogateescape").splitlines(keepends=True)
    diff = difflib.unified_diff(
        old_lines, new_lines, f"a/{relpath.as_posix()}", f"b/{relpath.as_posix()}"
    )
    return "".join(diff)


def _entry_exists(path: Path) -> bool:
    """Tell whether `path` exists as a file, directory or symlink (even broken)."""
    return path.is_symlink() or path.exists()


def _remove_entry(path: Path) -> None:
    """Remove a file or symlink, ignoring absence."""
    if path.is_symlink() or path.exists():
        path.unlink()


def _replace_with(src: Path, dst: Path) -> None:
    """Replace `dst` with a faithful copy of `src` (symlink or regular file)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    _remove_entry(dst)
    if src.is_symlink():
        dst.symlink_to(src.readlink())
    else:
        copy2(src, dst)


def _has_conflict_markers(path: Path) -> bool:
    """Tell whether a merged file still contains conflict markers."""
    if not path.is_file() or path.is_symlink():
        return False
    with path.open("rb") as f:
        return any(
            line.rstrip() in {b"<<<<<<< before updating", b">>>>>>> after updating"}
            for line in f
        )


def _remove_old_files(prefix: Path, cmp: dircmp[str], rm_common: bool = False) -> None:
    """Remove files and directories only found in "old" template.

    This is an internal helper method used to process a comparison of 2
    directories, where the left one is considered the "old" one, and the
    right one is the "new" one.

    Then, it will recursively try to remove anything that is only in the old
    directory.

    Args:
        prefix:
            Where we start removing. It can be different from the directories
            being compared.
        cmp:
            The comparison result.
        rm_common:
            Should we remove common files and directories?
    """
    # Gather files and dirs to remove
    to_rm = []
    subdirs = {}
    with suppress(NotADirectoryError, FileNotFoundError):
        to_rm = cmp.left_only
        if rm_common:
            to_rm += cmp.common_files + cmp.common_dirs
        subdirs = cmp.subdirs
    # Remove files found only in old template copy
    for name in to_rm:
        target = prefix / name
        if target.is_symlink():
            continue
        if target.is_file():
            target.unlink()
        else:
            # Recurse in dirs totally removed in latest template
            _remove_old_files(target, dircmp(Path(cmp.left, name), target), True)
            # Remove subdir if it ends empty
            with suppress(OSError):
                target.rmdir()  # Raises if dir not empty
    # Recurse
    for key, value in subdirs.items():
        subdir = prefix / key
        if subdir.is_symlink():
            continue
        _remove_old_files(subdir, value)
        # Remove subdir if it ends empty
        with suppress(OSError):
            subdir.rmdir()  # Raises if dir not empty
