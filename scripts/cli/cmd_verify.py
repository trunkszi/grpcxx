"""Dispatch explicit verification selections to repository policy."""

from dataclasses import asdict
from typing import Annotated

import typer

from .cmd_build import _ensure_configured
from .engine_contract import VerifyGateResult, VerifyRequest, load_repo_spec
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
    _TARGETS,
    _VERBOSE,
    PROJECT_ROOT,
    get_build_concurrency,
    parse_targets,
)


def verify_cmd(
    ctx: typer.Context,
    gate: str | None = typer.Argument(None),
    extra_args: Annotated[list[str] | None, typer.Argument()] = None,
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
    probe: Annotated[list[str] | None, typer.Option("--probe")] = None,
    suite: str | None = typer.Option(None, "--suite"),
    core: int = typer.Option(2, "--core", min=0),
    no_build: bool = typer.Option(False, "--no-build"),
    list_only: bool = typer.Option(False, "--list"),
    all_targets: bool = typer.Option(False, "--all"),
    verbose: _VERBOSE = False,
):
    """Select a verification gate and explicit targets, probes, or a suite."""
    targets = tuple(parse_targets(target))
    probes = tuple(parse_targets(probe))
    if gate is None or not any((targets, probes, suite, list_only, all_targets)):
        raise ValueError(
            "Specify a verification gate and -t, --probe, --suite, --list, or --all"
        )
    if sum(map(bool, (targets, probes, suite, all_targets))) > 1:
        raise ValueError("Choose one of -t, --probe, --suite, or --all")
    spec = load_repo_spec()
    if spec.verify_hook is None:
        raise ValueError("This repository has no verification hook")
    name = _resolve_mode(
        spec, compiler, preset, debug, dev, sanitizer, relwithdebinfo, full, dpdk
    )
    directory = _ensure_configured(
        name, ctx.obj, spec, build_dir=build_dir, no_build=no_build
    )
    result = spec.verify_hook(
        VerifyRequest(
            PROJECT_ROOT,
            directory,
            name,
            gate,
            targets=targets,
            probes=probes,
            suite=suite,
            list_only=list_only,
            all_targets=all_targets,
            no_build=no_build,
            core=core,
            jobs=get_build_concurrency(spec, parallel),
            extra_args=tuple(extra_args or ()),
            verbose=verbose or ctx.obj.verbose,
            out=ctx.obj,
        )
    )
    if not isinstance(result, VerifyGateResult):
        raise TypeError("Verification hook did not return a VerifyGateResult")
    ctx.obj.info(f"Verification gate {result.gate}", **asdict(result))
