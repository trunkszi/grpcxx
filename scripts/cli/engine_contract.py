"""Repository policy shared by all CLI commands."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path
from typing import Any

__all__ = (
    "BuildEnvHook",
    "RepoSpec",
    "VerifyGateResult",
    "VerifyHook",
    "VerifyRequest",
    "load_repo_spec",
    "set_repo_spec_for_testing",
)

BuildEnvHook = Callable[[Path, Path, str, dict[str, str]], None]
VerifyHook = Callable[["VerifyRequest"], "VerifyGateResult"]


@dataclass(frozen=True)
class VerifyRequest:
    project_root: Path
    build_dir: Path
    preset: str
    gate: str
    targets: tuple[str, ...] = ()
    probes: tuple[str, ...] = ()
    suite: str | None = None
    list_only: bool = False
    all_targets: bool = False
    no_build: bool = False
    core: int = 2
    jobs: int | None = None
    extra_args: tuple[str, ...] = ()
    verbose: bool = False
    out: Any = None


@dataclass(frozen=True)
class VerifyGateResult:
    gate: str
    preset: str
    build_dir: str
    artifacts: tuple[str, ...] = ()
    summary: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RepoSpec:
    name: str
    description: str
    cmake_options: Mapping[str, str] = field(default_factory=dict)
    sanitizer_cache_var: str | None = None
    tsan_cache_var: str | None = None
    toolchain_cache_var: str | None = None
    vcpkg_concurrency_cache_var: str | None = None
    ir_probe_cache_var: str | None = None
    supported_sanitizers: tuple[str, ...] = ("asan-ubsan",)
    supports_relwithdebinfo: bool = True
    supports_full_mode: bool = False
    supports_dpdk_mode: bool = False
    supports_static_musl: bool = True
    coverage_base_preset: str = "clang-glibc-debug"
    default_compiler: str = "clang"
    default_build_jobs_cap: int = 28
    default_test_jobs: int = 2
    default_vcpkg_concurrency: int = 8
    memlock_bytes: int = 64 * 1024 * 1024
    isolate_runtime_shm: bool = False
    runtime_sandbox_env: tuple[tuple[str, str, int], ...] = ()
    tool_env_overrides: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    host_unsafe_tests: frozenset[str] = frozenset()
    format_roots: tuple[str, ...] = ("include", "src", "tests", "benches")
    doc_default_paths: tuple[str, ...] = (
        "AGENTS.md",
        "README.md",
        "README.zh-CN.md",
        "docs",
    )
    verify_build_reuse_enabled: bool = True
    build_env_hook: BuildEnvHook | None = None
    verify_hook: VerifyHook | None = None


_test_spec: RepoSpec | None = None


def set_repo_spec_for_testing(spec: RepoSpec | None) -> None:
    global _test_spec
    _test_spec = spec


def load_repo_spec() -> RepoSpec:
    if _test_spec is not None:
        return _test_spec
    module_name = f"{__package__}.repo_spec"
    try:
        module = import_module(module_name)
    except ModuleNotFoundError as exc:
        if exc.name != module_name:
            raise
        raise ValueError(
            "This repository has no CLI policy in scripts/cli/repo_spec.py"
        ) from exc
    spec = module.REPO_SPEC
    if not isinstance(spec, RepoSpec):
        raise TypeError("REPO_SPEC must be a RepoSpec")
    return spec
