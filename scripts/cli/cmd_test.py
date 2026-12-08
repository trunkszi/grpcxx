"""Build the selected tests and their CTest fixtures before execution."""

import fnmatch
import re
from pathlib import Path
from typing import Annotated

import typer

from .cmd_build import _CMAKE_TRUE, _build_targets, _ensure_configured
from .engine_contract import load_repo_spec
from .preset import (
    _COMPILER,
    _DEBUG,
    _DEV,
    _DPDK,
    _FULL,
    _PRESET,
    _RELWITHDEBINFO,
    _SANITIZER,
    _resolve_mode,
)
from .utils import (
    _BUILD_DIR,
    _JOBS,
    _RECONFIGURE,
    _TARGETS,
    _VERBOSE,
    _capture,
    _check_host_tests,
    _fixture_closure,
    _read_cmake_cache_value,
    _runtime_command,
    get_test_concurrency,
    list_ctest_targets,
    list_ninja_targets,
    ninja_executable_map,
    parse_targets,
    resolve_user_path,
    runtime_execution_context,
)


def _select_tests(directory, targets, pattern, label):
    if pattern:
        re.compile(pattern)
    if targets:
        pattern = "^(" + "|".join(re.escape(t) for t in targets) + ")$"
    # Exclude implicit fixtures from the initial selection so an anchored
    # selector can also identify the user-selected test for --case.
    if pattern or label:
        selected = list_ctest_targets(directory, pattern, label)
        if targets:
            selected = [test for test in selected if test["name"] in targets]
        if not selected:
            raise ValueError("No CTest tests matched the selection")
        if missing := set(targets) - {t["name"] for t in selected}:
            raise ValueError(f"Unknown CTest targets: {', '.join(sorted(missing))}")
        return selected
    selected = list_ctest_targets(directory)
    if not selected:
        raise ValueError("No CTest tests are configured")
    return selected


def _ninja_inputs(directory, target="all"):
    if not (Path(directory) / "build.ninja").is_file():
        return set()
    return set(
        _capture(["ninja", "-C", directory, "-t", "inputs", target]).splitlines()
    )


def _test_build_targets(tests, directory):
    root = Path(directory).resolve()
    available = dict(list_ninja_targets(root))
    by_path = {path: target for target, path in ninja_executable_map(root).items()}
    targets = []
    all_inputs = None
    for test in tests:
        name = test["name"]
        command = test.get("command", [])
        if not command or Path(command[0]).name == "NOT_AVAILABLE":
            if name not in available:
                raise ValueError(f"No build target or command for CTest test {name!r}")
            targets.append(name)
            continue

        executable = (root / command[0]).resolve()
        if executable.is_relative_to(root):
            target = (
                by_path.get(executable)
                or (name if name in available else None)
                or (executable.name if executable.name in available else None)
            )
            if target:
                targets.append(target)
        elif name in available:
            # Subdirectory audit aliases may be absent from the default graph
            # inputs even when their generated inputs are present.
            if all_inputs is None:
                all_inputs = _ninja_inputs(root, "all")
            target_inputs = _ninja_inputs(root, name)
            if name in all_inputs or (
                target_inputs - {"."} and target_inputs <= all_inputs
            ):
                targets.append(name)
    return list(dict.fromkeys(targets))


def _case_selected(listing, pattern):
    positive, _, negative = pattern.partition("-")
    include = (positive or "*").split(":")
    exclude = negative.split(":") if negative else []
    suite = ""
    for line in listing.splitlines():
        name = line.partition("#")[0].strip()
        if name.endswith(".") and not line[:1].isspace():
            suite = name
        elif suite and name and line[:1].isspace():
            name = suite + name
            if any(fnmatch.fnmatchcase(name, p) for p in include) and not any(
                fnmatch.fnmatchcase(name, p) for p in exclude
            ):
                return True
    return False


def test_cmd(
    ctx: typer.Context,
    target: _TARGETS = None,
    build_dir: _BUILD_DIR = None,
    preset: _PRESET = None,
    compiler: _COMPILER = None,
    debug: _DEBUG = False,
    dev: _DEV = False,
    sanitizer: _SANITIZER = "asan-ubsan",
    relwithdebinfo: _RELWITHDEBINFO = False,
    full: _FULL = False,
    dpdk: _DPDK = False,
    parallel: _JOBS = None,
    case: str | None = typer.Option(None, "--case"),
    pattern: str | None = typer.Option(None, "-R"),
    label: str | None = typer.Option(None, "-L"),
    allow_host_net: bool = typer.Option(False, "--allow-host-net"),
    list_tests: bool = typer.Option(False, "--list"),
    all_targets: bool = typer.Option(False, "--all"),
    verbose: _VERBOSE = False,
    no_build: bool = typer.Option(False, "--no-build"),
    output_junit: Annotated[Path | None, typer.Option("--output-junit")] = None,
    reconfigure: _RECONFIGURE = False,
):
    """Select CTest tests by name, regex, or label."""
    if no_build and reconfigure:
        raise ValueError("--no-build cannot be combined with --reconfigure")
    targets = parse_targets(target)
    if not targets and not any((pattern, label, list_tests, all_targets)):
        raise ValueError("Select tests with -t, -R, -L, --list, or --all")
    if (targets and pattern) or (all_targets and any((targets, pattern, label))):
        raise ValueError("Choose explicit test selectors or --all")
    if case is not None and (len(targets) != 1 or list_tests):
        raise ValueError(
            "--case requires exactly one -t target and cannot be combined with --list"
        )
    spec = load_repo_spec()
    name = _resolve_mode(
        spec, compiler, preset, debug, dev, sanitizer, relwithdebinfo, full, dpdk
    )
    directory = _ensure_configured(
        name,
        ctx.obj,
        spec,
        build_dir=build_dir,
        no_build=no_build,
        reconfigure=reconfigure,
        components={"tests": True},
    )
    if no_build:
        if not (directory / "CTestTestfile.cmake").is_file():
            raise ValueError(f"No configured CTest tests in {directory}")
        if tests_var := spec.cmake_options.get("tests"):
            enabled = _read_cmake_cache_value(directory / "CMakeCache.txt", tests_var)
            if enabled and enabled.upper() not in _CMAKE_TRUE:
                raise ValueError(f"CTest tests are disabled in {directory}")
    selected = _select_tests(directory, targets, pattern, label)
    if list_tests:
        ctx.obj.table("CTest tests", ["Name"], [[test["name"]] for test in selected])
        return
    closure = _fixture_closure(selected, list_ctest_targets(directory))
    _check_host_tests(closure, allow_host_net, spec)
    if not no_build:
        build_targets = _test_build_targets(closure, directory)
        if build_targets:
            _build_targets(
                directory, ctx.obj, spec, name, build_targets, parallel, verbose
            )
    junit = None
    if output_junit is not None:
        junit = resolve_user_path(output_junit)
        junit.parent.mkdir(parents=True, exist_ok=True)

    with runtime_execution_context(directory, spec) as env:
        if case is not None:
            test = _select_tests(directory, targets, pattern, label)[0]
            command = test.get("command", [])
            if not command or Path(command[0]).name == "NOT_AVAILABLE":
                executable = ninja_executable_map(directory).get(test["name"])
                if executable is None or not executable.is_file():
                    raise ValueError("The selected test has no executable")
                command = [executable]
            executable = (directory / command[0]).resolve()
            if (
                no_build or executable.is_relative_to(directory)
            ) and not executable.is_file():
                raise ValueError(f"Test executable does not exist: {executable}")
            working_dir = next(
                (
                    p["value"]
                    for p in test.get("properties", ())
                    if p["name"] == "WORKING_DIRECTORY"
                ),
                directory,
            )
            listing = ctx.obj.run_command(
                _runtime_command(
                    [*command, "--gtest_list_tests", f"--gtest_filter={case}"], spec
                ),
                cwd=working_dir,
                env=env,
            )
            if not _case_selected(listing.stdout, case):
                raise ValueError(f"GoogleTest filter matched zero cases: {case}")
            arguments = [*command, f"--gtest_filter={case}"]
            if junit is not None:
                arguments.append(f"--gtest_output=xml:{junit}")
            ctx.obj.run_command(
                _runtime_command(arguments, spec),
                cwd=working_dir,
                env=env,
            )
            return

        exact = "^(" + "|".join(re.escape(test["name"]) for test in selected) + ")$"
        command = [
            "ctest",
            "--test-dir",
            directory,
            "-R",
            exact,
            "--output-on-failure",
            "--no-tests=error",
            "-j",
            str(get_test_concurrency(spec, parallel)),
        ]
        if junit is not None:
            command.extend(("--output-junit", str(junit)))
        if verbose or ctx.obj.verbose:
            command.append("--verbose")
        ctx.obj.run_command(_runtime_command(command, spec), env=env)
