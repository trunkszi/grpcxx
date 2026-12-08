"""Build and report Clang coverage for an explicit CTest selection."""

import re
import tempfile
from pathlib import Path
from typing import Annotated

import typer

from .cmd_build import _build_targets, _ensure_configured
from .cmd_test import _select_tests, _test_build_targets
from .engine_contract import load_repo_spec
from .preset import load_available_presets
from .utils import (
    _TARGETS,
    PROJECT_ROOT,
    _check_host_tests,
    _fixture_closure,
    _runtime_command,
    find_clang_tool,
    get_test_concurrency,
    list_ctest_targets,
    parse_targets,
    resolve_user_path,
    runtime_execution_context,
)

_COVERAGE_FLAGS = "-fprofile-instr-generate -fcoverage-mapping"


def coverage_cmd(
    ctx: typer.Context,
    target: _TARGETS = None,
    report_format: str = typer.Option("html", "--report-format"),
    output: Annotated[Path | None, typer.Option("--output")] = None,
    all_targets: bool = typer.Option(False, "--all"),
):
    """Instrument and report the chosen tests."""
    targets = parse_targets(target)
    if bool(targets) == all_targets:
        raise ValueError("Choose -t test targets or --all")
    if report_format not in {"html", "lcov", "text"}:
        raise ValueError("Coverage report format must be html, lcov, or text")
    spec = load_repo_spec()
    preset = spec.coverage_base_preset
    available = load_available_presets()
    if preset not in available:
        raise ValueError(
            f"Unknown coverage base preset {preset!r}; available: {', '.join(sorted(available))}"
        )
    profdata, cov = (
        find_clang_tool(name, spec) for name in ("llvm-profdata", "llvm-cov")
    )
    if not profdata or not cov:
        raise ValueError("llvm-profdata and llvm-cov are required for coverage")
    directory = _ensure_configured(
        preset,
        ctx.obj,
        spec,
        build_dir=PROJECT_ROOT / "build" / "clang-glibc-coverage",
        components={"tests": True, "bench": False},
        env_flags={"CFLAGS": _COVERAGE_FLAGS, "CXXFLAGS": _COVERAGE_FLAGS},
    )
    tests = _select_tests(directory, targets, None, None)
    closure = _fixture_closure(tests, list_ctest_targets(directory))
    _check_host_tests(closure, False, spec)
    selected = _test_build_targets(closure, directory)
    if selected:
        _build_targets(
            directory, ctx.obj, spec, preset, selected, None, ctx.obj.verbose
        )
    exact = "^(" + "|".join(re.escape(t["name"]) for t in tests) + ")$"
    with tempfile.TemporaryDirectory(prefix="coverage-", dir=directory) as scratch:
        profiles = Path(scratch)
        with runtime_execution_context(directory, spec) as env:
            env["LLVM_PROFILE_FILE"] = str(profiles / "%m-%p.profraw")
            command = [
                "ctest",
                "--test-dir",
                directory,
                "-R",
                exact,
                "--output-on-failure",
                "--no-tests=error",
                "-j",
                str(get_test_concurrency(spec, None)),
            ]
            ctx.obj.run_command(_runtime_command(command, spec), env=env)
        raw = sorted(profiles.glob("*.profraw"))
        if not raw:
            raise ValueError("Tests generated no LLVM raw profiles")
        merged = profiles / "coverage.profdata"
        ctx.obj.run_command([profdata, "merge", "-sparse", *raw, "-o", merged])
        binaries = set()
        tests = _fixture_closure(
            _select_tests(directory, targets, None, None), list_ctest_targets(directory)
        )
        for test in tests:
            if not test.get("command"):
                continue
            binary = (directory / test["command"][0]).resolve()
            if binary.is_relative_to(directory) and binary.is_file():
                with binary.open("rb") as source:
                    if source.read(4) == b"\x7fELF":
                        binaries.add(binary)
        if not binaries:
            raise ValueError("No instrumented test executables were discovered")
        first, *others = sorted(binaries)
        common = [first, f"-instr-profile={merged}"]
        for binary in others:
            common.extend(("-object", binary))
        destination = resolve_user_path(output) if output else directory / "report"
        if not output and report_format != "html":
            destination = destination.with_suffix(
                ".txt" if report_format == "text" else ".lcov"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        if report_format == "html":
            ctx.obj.run_command(
                [cov, "show", *common, "-format=html", f"-output-dir={destination}"]
            )
        else:
            args = ["report"] if report_format == "text" else ["export", "-format=lcov"]
            result = ctx.obj.run_command([cov, *args, *common])
            destination.write_text(result.stdout)
    ctx.obj.info(
        "Coverage report complete", path=str(destination), format=report_format
    )
