"""Configure the selected build tree and build explicit Ninja targets."""

import os
from typing import Annotated

import typer

from .build_reuse import verify_build_reuse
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
    get_preset_cache_variable,
    get_preset_toolchain_name,
)
from .toolchains import get_toolchain_root
from .utils import (
    _BUILD_DIR,
    _JOBS,
    _RECONFIGURE,
    _TARGETS,
    _VERBOSE,
    PROJECT_ROOT,
    _read_cmake_cache_value,
    configured_build_directory,
    find_clang_tool,
    get_build_concurrency,
    list_ninja_targets,
    ninja_executable_map,
    parse_targets,
    prepare_build_environment,
)

_CMAKE_TRUE = {"ON", "TRUE", "1", "YES", "Y"}
_OPTIMIZED_CONFIGS = {
    "Release": ("RELEASE", "-O3 -DNDEBUG"),
    "RelWithDebInfo": ("RELWITHDEBINFO", "-O2 -g -DNDEBUG"),
}


def _tuning_definitions(preset, spec, march=None, mtune=None, lto_jobs=None):
    build_type = get_preset_cache_variable(preset, "CMAKE_BUILD_TYPE")
    has_sanitizer = (
        bool(set(preset.lower().split("-")) & {"asan", "ubsan", "tsan", "msan", "lsan"})
        or any(
            str(get_preset_cache_variable(preset, var) or "").upper() in _CMAKE_TRUE
            for var in (spec.sanitizer_cache_var, spec.tsan_cache_var)
            if var
        )
        or "-fsanitize="
        in str(get_preset_cache_variable(preset, "CMAKE_CXX_FLAGS") or "")
    )
    if build_type not in _OPTIMIZED_CONFIGS or has_sanitizer:
        if any(value is not None for value in (march, mtune, lto_jobs)):
            raise ValueError(
                "CPU and LTO tuning require Release or RelWithDebInfo without sanitizers"
            )
        return {}, None

    cfg, base = _OPTIMIZED_CONFIGS[build_type]
    if march is not None and mtune is None:
        arch = march.lower()
        mtune = (
            "generic"
            if arch == "x86-64"
            else "none"
            if arch.startswith("x86-64-v")
            else march
        )
    cpu_flags = [
        f"-{kind}={value}"
        for kind, value in (("march", march), ("mtune", mtune))
        if value is not None and value.lower() != "none"
    ]
    lto_compile = []
    lto_link = []
    if lto_jobs is not None:
        if get_preset_toolchain_name(preset, spec).startswith("clang-"):
            if lto_jobs > 0:
                lto_link.append(f"-Wl,--thinlto-jobs={lto_jobs}")
        else:
            flto = f"-flto={lto_jobs}" if lto_jobs > 0 else "-flto=auto"
            lto_compile.append(flto)
            lto_link.append(flto)
    compile_flags = " ".join([base, *cpu_flags, *lto_compile])
    link_flags = " ".join(lto_link)
    definitions = {
        f"CMAKE_C_FLAGS_{cfg}": compile_flags,
        f"CMAKE_CXX_FLAGS_{cfg}": compile_flags,
        f"CMAKE_EXE_LINKER_FLAGS_{cfg}": link_flags,
        f"CMAKE_SHARED_LINKER_FLAGS_{cfg}": link_flags,
        "CMAKE_INTERPROCEDURAL_OPTIMIZATION": "ON" if lto_jobs is not None else "OFF",
    }
    ir_override = None
    if spec.ir_probe_cache_var:
        if lto_jobs is not None:
            ir_override = False
        elif (
            value := get_preset_cache_variable(preset, spec.ir_probe_cache_var)
        ) is not None:
            ir_override = str(value).upper() in _CMAKE_TRUE
    return definitions, ir_override


def _tuning_matches(cache, definitions, explicit):
    for key, expected in definitions.items():
        actual = _read_cmake_cache_value(cache, key)
        if key == "CMAKE_INTERPROCEDURAL_OPTIMIZATION":
            if ((actual or "").upper() in _CMAKE_TRUE) != (expected == "ON"):
                return False
        elif (actual is not None or explicit) and (actual or "") != expected:
            return False
    return True


def _ensure_configured(
    preset,
    out,
    spec,
    *,
    build_dir=None,
    no_build=False,
    reconfigure=False,
    components=None,
    env_flags=None,
    march=None,
    mtune=None,
    lto_jobs=None,
):
    if reconfigure and no_build:
        raise ValueError("--reconfigure cannot be combined with --no-build")
    external = build_dir if build_dir is not None else os.environ.get("DO_BUILD_DIR")
    directory = configured_build_directory(
        external if external else PROJECT_ROOT / "build" / preset
    )
    cache = directory / "CMakeCache.txt"
    cached = cache.is_file()
    inside = directory.is_relative_to(PROJECT_ROOT.resolve())
    explicit = any(value is not None for value in (march, mtune, lto_jobs))
    if reconfigure and external and not cached and not inside:
        raise ValueError(f"Cannot reconfigure an unowned build tree: {directory}")
    if cached and external and not (reconfigure or explicit):
        return directory

    tuning, ir_override = _tuning_definitions(preset, spec, march, mtune, lto_jobs)
    requested = {
        spec.cmake_options[key]: value
        for key, value in (components or {}).items()
        if key in spec.cmake_options
    }
    if ir_override is not None:
        requested[spec.ir_probe_cache_var] = ir_override
    drift = cached and not _tuning_matches(cache, tuning, explicit)
    if cached:
        if no_build:
            return directory
        if not reconfigure:
            inputs = (
                PROJECT_ROOT / "CMakePresets.json",
                PROJECT_ROOT / "CMakeLists.txt",
                *(PROJECT_ROOT / "cmake").glob("*.cmake"),
            )
            cache_time = cache.stat().st_mtime_ns
            fresh_inputs = all(
                path.stat().st_mtime_ns <= cache_time
                for path in inputs
                if path.exists()
            )
            components_match = all(
                ((_read_cmake_cache_value(cache, key) or "").upper() in _CMAKE_TRUE)
                == value
                for key, value in requested.items()
            )
            identity_matches = all(
                not (expected := get_preset_cache_variable(preset, key))
                or expected == _read_cmake_cache_value(cache, key)
                for key in ("CMAKE_BUILD_TYPE", "VCPKG_TARGET_TRIPLET")
            )
            if fresh_inputs and components_match and identity_matches and not drift:
                return directory
        if not external and not inside:
            raise ValueError(
                f"Cannot reconfigure an implicit build tree outside this checkout: {directory}"
            )
    elif no_build:
        raise ValueError(f"No configured build directory: {directory}")

    env = prepare_build_environment(directory, spec, preset)
    for key, value in (env_flags or {}).items():
        env[key] = f"{env.get(key, '')} {value}".strip()
    get_preset_toolchain_name(preset, spec)
    env.setdefault(
        "TOOLCHAIN_ROOT",
        str(get_toolchain_root(spec.tool_env_overrides.get("toolchain_root", ()))),
    )
    command = [
        "cmake",
        *(("--fresh",) if reconfigure else ()),
        "--preset",
        preset,
        "-B",
        directory,
        "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
    ]
    command.extend(
        f"-D{key}={'ON' if value else 'OFF'}" for key, value in requested.items()
    )
    if variable := spec.vcpkg_concurrency_cache_var:
        command.append(f"-D{variable}={env['VCPKG_MAX_CONCURRENCY']}")
    if explicit or drift:
        command.extend(f"-D{key}={value}" for key, value in tuning.items())
    out.run_command(command, cwd=PROJECT_ROOT, env=env)
    return directory


def _build_targets(
    directory, out, spec, preset, targets, parallel, verbose=False, *, all_targets=False
):
    if not targets and not all_targets:
        raise ValueError("No build targets selected")
    jobs = get_build_concurrency(spec, parallel)
    command = [
        "cmake",
        "--build",
        directory,
        "--parallel",
        str(jobs),
        "--target",
        *(("all",) if all_targets else targets),
    ]
    if verbose:
        command.append("--verbose")
    out.run_command(command, env=prepare_build_environment(directory, spec, preset))


def build_cmd(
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
    list_targets: bool = typer.Option(False, "--list"),
    all_targets: bool = typer.Option(False, "--all"),
    strip: bool = typer.Option(False, "--strip"),
    reconfigure: _RECONFIGURE = False,
    clean: bool = typer.Option(False, "--clean"),
    tests: Annotated[bool | None, typer.Option("--tests/--no-tests")] = None,
    bench: Annotated[bool | None, typer.Option("--bench/--no-bench")] = None,
    march: Annotated[str | None, typer.Option("--march")] = None,
    mtune: Annotated[str | None, typer.Option("--mtune")] = None,
    lto_jobs: Annotated[int | None, typer.Option("--lto-jobs", min=0)] = None,
    verbose: _VERBOSE = False,
):
    """Build named targets or list the available target names."""
    targets = parse_targets(target)
    if clean and list_targets:
        raise ValueError("--clean cannot be combined with --list")
    if strip and not targets and not all_targets:
        raise ValueError("--strip requires -t or --all")
    if not any((targets, list_targets, all_targets, clean)):
        raise ValueError("Select build targets with -t, --list, --clean, or --all")
    if targets and all_targets:
        raise ValueError("Choose -t or --all")
    spec = load_repo_spec()
    name = _resolve_mode(
        spec, compiler, preset, debug, dev, sanitizer, relwithdebinfo, full, dpdk
    )
    components = {
        key: value
        for key, value in (("tests", tests), ("bench", bench))
        if value is not None
    }
    directory = _ensure_configured(
        name,
        ctx.obj,
        spec,
        build_dir=build_dir,
        reconfigure=reconfigure,
        components=components,
        march=march,
        mtune=mtune,
        lto_jobs=lto_jobs,
    )
    if clean:
        ctx.obj.run_command(
            ["cmake", "--build", directory, "--target", "clean"],
            env=prepare_build_environment(directory, spec, name),
        )
        if not targets and not all_targets:
            return
    available = dict(list_ninja_targets(directory))
    unknown = set(targets) - available.keys()
    if unknown:
        raise ValueError(f"Unknown build targets: {', '.join(sorted(unknown))}")
    if list_targets:
        ctx.obj.table(
            "Build targets",
            ["Name", "Kind"],
            [(k, v) for k, v in available.items() if not targets or k in targets],
        )
        return

    executable_map = ninja_executable_map(directory) if strip else {}
    strip_paths = [executable_map[t] for t in targets if t in executable_map]
    if strip and all_targets:
        strip_paths = list(executable_map.values())
    tool = find_clang_tool("llvm-strip", spec) if strip else None
    if strip and (not strip_paths or tool is None):
        raise ValueError("--strip requires an executable target and llvm-strip")
    _build_targets(
        directory,
        ctx.obj,
        spec,
        name,
        targets,
        parallel,
        verbose,
        all_targets=all_targets,
    )
    if spec.verify_build_reuse_enabled:
        verify_build_reuse(directory)
    for binary in strip_paths:
        if binary.is_file():
            ctx.obj.run_command([tool, "--strip-debug", binary])
        elif not all_targets:
            raise ValueError(f"Executable not found after build: {binary}")
