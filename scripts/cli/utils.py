"""Resolve worktree paths, budget resources and discover generated targets."""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from typing import Annotated

import typer

from .engine_contract import load_repo_spec
from .toolchains import get_toolchain_root

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CPP_EXTENSIONS = {".h", ".hpp", ".hh", ".cc", ".cpp", ".cxx", ".ixx", ".cppm"}
_LINKER = re.compile(
    r"^[A-Z]+_EXECUTABLE_LINKER__(.+?)(?:_(?:Debug|Release|RelWithDebInfo|MinSizeRel))?$"
)
_TARGETS = Annotated[
    list[str] | None,
    typer.Option("-t", "--target", help="Select named targets (repeatable)"),
]
_JOBS = Annotated[int | None, typer.Option("-j", "--parallel", min=1)]
_BUILD_DIR = Annotated[Path | None, typer.Option("--build-dir", envvar="DO_BUILD_DIR")]
_RECONFIGURE = Annotated[bool, typer.Option("-r", "--reconfigure")]
_VERBOSE = Annotated[bool, typer.Option("-v", "--verbose")]


def get_caller_cwd():
    return Path(os.environ.get("DO_CALLER_CWD") or Path.cwd())


def resolve_user_path(p):
    return (get_caller_cwd() / Path(p).expanduser()).resolve()


def parse_targets(raw):
    if raw is None:
        return []
    values = [raw] if isinstance(raw, str) else raw
    targets = list(
        dict.fromkeys(
            part for value in values for part in re.split(r"[,\s]+", value) if part
        )
    )
    if any(t.startswith("-") or t in {"all", "clean"} for t in targets):
        raise ValueError("Use explicit target names or the --all flag")
    return targets


def _get_spec(spec):
    return spec if spec is not None else load_repo_spec()


def _cpu_budget():
    cpus = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else os.cpu_count() or 1
    )
    return max(1, cpus - 4)


def _memory_budget():
    try:
        rows = Path("/proc/meminfo").read_text().splitlines()
        total = next(
            int(line.split()[1]) * 1024
            for line in rows
            if line.startswith("MemAvailable:")
        )
        cgroup = Path("/sys/fs/cgroup")
        if (cgroup / "memory.max").exists():
            limit = (cgroup / "memory.max").read_text().strip()
            if limit != "max":
                total = min(
                    total, int(limit) - int((cgroup / "memory.current").read_text())
                )
        return max(1, total // (2 * 1024**3))
    except (OSError, StopIteration, ValueError):
        return _cpu_budget()


def get_build_concurrency(spec=None, explicit_jobs=None):
    if explicit_jobs is not None:
        if explicit_jobs < 1:
            raise ValueError("Parallel jobs must be positive")
        return explicit_jobs
    return max(
        1, min(_get_spec(spec).default_build_jobs_cap, _cpu_budget(), _memory_budget())
    )


def get_test_concurrency(spec=None, explicit_jobs=None):
    if explicit_jobs is not None:
        if explicit_jobs < 1:
            raise ValueError("Parallel jobs must be positive")
        return explicit_jobs
    return _get_spec(spec).default_test_jobs


def _command_environment(build_dir, spec):
    temporary = Path(build_dir).resolve() / "tmp"
    temporary.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update(
        TMPDIR=str(temporary),
        TMP=str(temporary),
        TEMP=str(temporary),
        PYTHONDONTWRITEBYTECODE="1",
    )
    env.setdefault("CCACHE_DIR", str(Path.home() / ".cache/ccache"))
    env.setdefault(
        "VCPKG_DEFAULT_BINARY_CACHE", str(Path.home() / ".cache/vcpkg/archives")
    )
    env.setdefault("VCPKG_FORCE_SYSTEM_BINARIES", "1")
    env.setdefault("VCPKG_MAX_CONCURRENCY", str(spec.default_vcpkg_concurrency))
    return env


def prepare_build_environment(build_dir, spec=None, preset=""):
    spec = _get_spec(spec)
    env = _command_environment(build_dir, spec)
    if spec.build_env_hook is not None:
        spec.build_env_hook(PROJECT_ROOT, Path(build_dir), preset, env)
    return env


@contextmanager
def runtime_execution_context(build_dir, spec=None):
    spec = _get_spec(spec)
    env = _command_environment(build_dir, spec)
    if not spec.isolate_runtime_shm:
        yield env
        return
    # The short absolute prefix leaves room for Unix-domain socket names.
    uid_tag = hashlib.sha256(str(os.geteuid()).encode()).hexdigest()[:4]
    for _ in range(16):
        sandbox = Path("/tmp") / f"d-{uid_tag}-{secrets.token_hex(3)}"
        try:
            sandbox.mkdir(mode=0o700)
        except FileExistsError:
            continue
        break
    else:
        raise ValueError("Could not allocate a short runtime sandbox")
    try:
        for key, relative, mode in spec.runtime_sandbox_env:
            directory = (sandbox / relative).resolve()
            if not directory.is_relative_to(sandbox) or directory == sandbox:
                raise ValueError(f"Invalid sandbox path: {relative}")
            directory.mkdir(mode=mode, parents=True, exist_ok=True)
            env[key] = str(directory)
        yield env
    finally:
        shutil.rmtree(sandbox)


def _runtime_command(command, spec):
    if not spec.isolate_runtime_shm or not spec.memlock_bytes:
        return command
    if shutil.which("prlimit") is None:
        raise ValueError("prlimit is required for the runtime memlock budget")
    return ["prlimit", f"--memlock={spec.memlock_bytes}", "--", *command]


def _check_host_tests(tests, allow_host_net, spec):
    unsafe = sorted({test["name"] for test in tests} & spec.host_unsafe_tests)
    if unsafe and os.geteuid() == 0 and not allow_host_net:
        raise ValueError(f"Root requires --allow-host-net for: {', '.join(unsafe)}")


def _read_cmake_cache_value(cache_path, key):
    cache = Path(cache_path)
    if cache.is_file():
        for line in cache.read_text().splitlines():
            field, sep, value = line.partition("=")
            if sep and field.partition(":")[0] == key:
                return value
    return None


def configured_build_directory(value):
    directory = resolve_user_path(value)
    cache = directory / "CMakeCache.txt"
    if cache.is_file():
        source = _read_cmake_cache_value(cache, "CMAKE_HOME_DIRECTORY")
        if source is None or Path(source).resolve() != PROJECT_ROOT.resolve():
            raise ValueError(
                f"Build directory belongs to a different checkout: {directory}"
            )
    elif any(directory.is_relative_to(Path(root)) for root in ("/tmp", "/var/tmp")):
        raise ValueError(
            f"Cannot configure an unconfigured temporary build directory: {directory}"
        )
    return directory


def find_clang_tool(name, spec=None):
    overrides = spec.tool_env_overrides if spec is not None else {}
    standard = {"clang-tidy": "CLANG_TIDY_BIN", "clang-format": "CLANG_FORMAT_BIN"}.get(
        name
    )
    env_keys = (*overrides.get(name, ()), *((standard,) if standard else ()))
    for env_key in env_keys:
        if override := os.environ.get(env_key):
            if found := shutil.which(override):
                return found
            path = resolve_user_path(override)
            if path.is_file() and os.access(path, os.X_OK):
                return str(path)
            raise ValueError(f"{env_key} does not name an executable: {override}")
    local = (
        get_toolchain_root(overrides.get("toolchain_root", ()))
        / "clang-glibc"
        / "bin"
        / name
    )
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    for candidate in [*(f"{name}-{v}" for v in (23, 22, 21, 20)), name]:
        if found := shutil.which(candidate):
            return found
    return None


def _capture(command, cwd=None):
    result = subprocess.run(
        list(map(str, command)),
        cwd=cwd or PROJECT_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError(
            result.stderr.strip() or f"{command[0]} exited {result.returncode}"
        )
    return result.stdout


def _ninja_rules(build_dir):
    for line in _capture(
        ["ninja", "-C", build_dir, "-t", "targets", "all"]
    ).splitlines():
        path, marker, rule = line.rpartition(": ")
        if marker:
            yield path, rule


def ninja_executable_map(build_dir):
    directory = Path(build_dir).resolve()
    return {
        match[1]: (directory / path).resolve()
        for path, rule in _ninja_rules(directory)
        if (match := _LINKER.fullmatch(rule))
    }


def list_ninja_targets(build_dir):
    selected = {}
    for path, rule in _ninja_rules(build_dir):
        if match := _LINKER.fullmatch(rule):
            selected[match[1]] = "executable"
        elif (
            "/" not in path
            and rule in {"phony", "CUSTOM_COMMAND"}
            and not path.startswith("cmake_object_order_")
            and path
            not in {"all", "test", "clean", "help", "edit_cache", "rebuild_cache"}
        ):
            selected.setdefault(path, "target")
    return sorted(selected.items())


def list_ctest_targets(build_dir, filter_pattern=None, label=None):
    command = ["ctest", "--test-dir", build_dir, "--show-only=json-v1"]
    if filter_pattern:
        command.extend(("-R", filter_pattern))
    if label:
        command.extend(("-L", label))
    return json.loads(_capture(command))["tests"]


def _fixture_closure(selected, tests):
    by_name = {test["name"]: test for test in tests}
    providers = {}
    required = {}
    for test in tests:
        props = {p["name"]: p["value"] for p in test.get("properties", [])}
        for role in ("FIXTURES_SETUP", "FIXTURES_CLEANUP"):
            for fixture in props.get(role, ()):
                providers.setdefault(fixture, []).append(test["name"])
        required[test["name"]] = props.get("FIXTURES_REQUIRED", ())
    pending = deque(test["name"] for test in selected)
    seen = {}
    while pending:
        name = pending.popleft()
        if name in seen:
            continue
        seen[name] = by_name[name]
        for fixture in required[name]:
            pending.extend(providers.get(fixture, ()))
    return list(seen.values())


def _cpp_files(paths):
    result = set()
    for path in paths:
        path = resolve_user_path(path)
        if not path.is_relative_to(PROJECT_ROOT.resolve()) or not path.exists():
            raise ValueError(f"Invalid repository path: {path}")
        for file in path.rglob("*") if path.is_dir() else [path]:
            if file.is_file() and file.suffix in CPP_EXTENSIONS:
                if not file.resolve().is_relative_to(PROJECT_ROOT.resolve()):
                    raise ValueError(f"Source symlink leaves this checkout: {file}")
                result.add(file)
    return sorted(result)


def changed_cpp_files(roots, extensions=None):
    extensions = extensions or CPP_EXTENSIONS
    checkout = PROJECT_ROOT.resolve()
    allowed_roots = []
    for path in roots:
        root = path.resolve() if isinstance(path, Path) else resolve_user_path(path)
        if root.exists() and root.is_relative_to(checkout):
            allowed_roots.append(root)

    base = "HEAD"
    for ref in ("clt/main", "origin/main", "main"):
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", ref],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode == 0:
            base = _capture(["git", "merge-base", "HEAD", ref]).strip()
            break

    diff = ["git", "diff", "--name-only", "--diff-filter=ACMR", "-z"]
    changed = _capture([*diff, f"{base}...HEAD"]).split("\0") if base != "HEAD" else []
    changed.extend(_capture([*diff, "HEAD"]).split("\0"))
    changed.extend(
        _capture(["git", "ls-files", "--others", "--exclude-standard", "-z"]).split(
            "\0"
        )
    )
    selected = set()
    for relative in filter(None, changed):
        path = (checkout / relative).resolve()
        if (
            path.suffix in extensions
            and path.is_file()
            and path.is_relative_to(checkout)
            and any(path.is_relative_to(root) for root in allowed_roots)
        ):
            selected.add(path)
    return sorted(selected)
