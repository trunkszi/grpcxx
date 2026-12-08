"""Resolve CLI modes against the repository's CMake configure presets."""

import json
import os
import re
from pathlib import Path
from typing import Annotated

import typer

from .engine_contract import load_repo_spec
from .toolchains import COMPILERS, TOOLCHAINS, get_toolchain_root
from .utils import PROJECT_ROOT

COMPILER_ALIASES = {
    "clang": "clang-glibc",
    "gcc": "gcc-glibc",
    "musl-clang": "clang-musl",
    "musl-gcc": "gcc-musl",
    **{name: name for name in TOOLCHAINS},
}
_PRESET = Annotated[str | None, typer.Option("--preset")]
_COMPILER = Annotated[str | None, typer.Option("-c", "--compiler")]
_DEBUG = Annotated[bool, typer.Option("-d", "--debug")]
_DEV = Annotated[bool, typer.Option("--dev")]
_SANITIZER = Annotated[str, typer.Option("-s", "--sanitizer")]
_RELWITHDEBINFO = Annotated[bool, typer.Option("--relwithdebinfo")]
_FULL = Annotated[bool, typer.Option("--full")]
_DPDK = Annotated[bool, typer.Option("--dpdk")]


def _load_presets():
    entries = {}
    visited = set()

    def read(path, ancestors):
        path = path.resolve()
        if path in ancestors:
            raise ValueError(f"Cyclic preset include: {path}")
        if path in visited:
            return
        text = path.read_text()
        comments = r'("(?:[^"\\]|\\.)*")|//[^\n]*|/\*[\s\S]*?\*/'
        data = json.loads(re.sub(comments, lambda m: m[1] or " ", text))
        for included in data.get("include", ()):
            read(path.parent / included, ancestors | {path})
        for entry in data.get("configurePresets", ()):
            if entry["name"] in entries:
                raise ValueError(f"Duplicate configure preset: {entry['name']}")
            entries[entry["name"]] = entry
        visited.add(path)

    read(PROJECT_ROOT / "CMakePresets.json", set())
    return entries


def load_available_presets():
    return {
        name
        for name, entry in _load_presets().items()
        if not entry.get("hidden", False)
    }


def _expand(value):
    if not isinstance(value, str):
        return value
    value = value.replace("${sourceDir}", str(PROJECT_ROOT))
    return re.sub(r"\$p?env\{([^}]+)\}", lambda m: os.environ.get(m[1], ""), value)


def get_preset_cache_variable(name, key):
    entries = _load_presets()

    def visit(current, ancestors):
        if current in ancestors:
            raise ValueError(f"Cyclic preset inheritance: {current}")
        if current not in entries:
            raise ValueError(f"Unknown configure preset: {current}")
        entry = entries[current]
        variables = entry.get("cacheVariables", {})
        if key in variables:
            v = variables[key]
            return True, v.get("value") if isinstance(v, dict) else v
        parents = entry.get("inherits", [])
        for parent in [parents] if isinstance(parents, str) else parents:
            found, value = visit(parent, ancestors | {current})
            if found:
                return True, value
        return False, None

    return _expand(visit(name, set())[1])


def get_preset_toolchain_name(name, spec=None):
    if spec is not None and spec.toolchain_cache_var:
        configured = get_preset_cache_variable(name, spec.toolchain_cache_var)
        if configured in TOOLCHAINS:
            return configured
    chainload = get_preset_cache_variable(name, "VCPKG_CHAINLOAD_TOOLCHAIN_FILE")
    if chainload and Path(chainload).stem in TOOLCHAINS:
        return Path(chainload).stem
    for toolchain in TOOLCHAINS:
        if name == toolchain or name.startswith(toolchain + "-"):
            return toolchain
    raise ValueError(f"Cannot infer a toolchain for preset {name!r}")


def get_expected_cxx_compiler(name, spec=None):
    if compiler := get_preset_cache_variable(name, "CMAKE_CXX_COMPILER"):
        return str(compiler)
    toolchain = get_preset_toolchain_name(name, spec)
    wrapper = PROJECT_ROOT / "cmake" / "toolchain" / "wrappers" / f"{toolchain}-cxx"
    if wrapper.is_file() and os.access(wrapper, os.X_OK):
        return str(wrapper)
    overrides = (
        spec.tool_env_overrides.get("toolchain_root", ()) if spec is not None else ()
    )
    return str(get_toolchain_root(overrides) / toolchain / COMPILERS[toolchain])


def resolve_preset(
    debug=False,
    dev=False,
    relwithdebinfo=False,
    full=False,
    dpdk=False,
    compiler="clang",
    sanitizer="asan-ubsan",
    *,
    preset=None,
    spec=None,
) -> str:
    spec = spec if spec is not None else load_repo_spec()
    if preset is not None and (
        any((debug, dev, relwithdebinfo, full, dpdk)) or sanitizer != "asan-ubsan"
    ):
        raise ValueError(
            "--preset cannot be combined with build mode or sanitizer options"
        )
    available = load_available_presets()
    if preset is None:
        dev = dev or sanitizer != "asan-ubsan"
        if sum((debug, dev, relwithdebinfo)) > 1 or (full and dpdk):
            raise ValueError("Choose one build mode and at most one extension")
        if compiler not in COMPILER_ALIASES:
            raise ValueError(
                f"Unknown compiler {compiler!r}; choose from {', '.join(COMPILER_ALIASES)}"
            )
        toolchain = COMPILER_ALIASES[compiler]
        if toolchain.endswith("-musl") and not spec.supports_static_musl:
            raise ValueError("Static musl presets are not supported")
        if dev and sanitizer not in spec.supported_sanitizers:
            raise ValueError(
                f"Unsupported sanitizer {sanitizer!r}; choose from {', '.join(spec.supported_sanitizers)}"
            )
        if relwithdebinfo and not spec.supports_relwithdebinfo:
            raise ValueError("RelWithDebInfo presets are not supported")
        if full and not spec.supports_full_mode:
            raise ValueError("Full presets are not supported")
        if dpdk and not spec.supports_dpdk_mode:
            raise ValueError("DPDK presets are not supported")
        mode = (
            sanitizer
            if dev
            else "debug"
            if debug
            else "relwithdebinfo"
            if relwithdebinfo
            else "release"
        )
        extension = "-full" if full else "-dpdk" if dpdk else ""
        preset = f"{toolchain}{extension}"
        if not (dpdk and dev and sanitizer == "asan-ubsan"):
            preset += f"-{mode}"
    if preset not in available:
        raise ValueError(
            f"Unknown preset {preset!r}; available: {', '.join(sorted(available))}"
        )
    return preset


def _resolve_mode(
    spec,
    compiler,
    preset,
    debug,
    dev,
    sanitizer,
    relwithdebinfo=False,
    full=False,
    dpdk=False,
):
    return resolve_preset(
        debug,
        dev,
        relwithdebinfo,
        full,
        dpdk,
        compiler or spec.default_compiler,
        sanitizer,
        preset=preset,
        spec=spec,
    )
