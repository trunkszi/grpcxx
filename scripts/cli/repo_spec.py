"""Build settings and host code generation tools for grpcxx."""

import os
from pathlib import Path

from .engine_contract import RepoSpec
from .verify_hooks import grpcxx_verify_hook


def grpcxx_build_env_hook(
    project_root: Path, build_dir: Path, preset: str, env: dict[str, str]
) -> None:
    """Expose the host tools associated with this build tree."""
    tools = build_dir / "vcpkg_installed" / "x64-linux-gcc-glibc" / "tools"
    prefixes = [
        str(path)
        for name in ("protobuf", "capnproto")
        if (path := tools / name).is_dir()
    ]
    if prefixes:
        env["PATH"] = os.pathsep.join([*prefixes, env.get("PATH", os.defpath)])
    protoc = tools / "protobuf" / "protoc"
    if protoc.is_file():
        env["PROTOC"] = str(protoc)
    fory = Path.home() / ".local/share/fory-venv/bin/python3"
    if fory.is_file():
        env["FORY_PYTHON"] = str(fory)


REPO_SPEC = RepoSpec(
    name="grpcxx",
    description="Build and verify grpcxx RPC targets.",
    cmake_options={"tests": "GRPCXX_BUILD_TESTING", "bench": "GRPCXX_BUILD_BENCHMARKS"},
    sanitizer_cache_var=None,
    toolchain_cache_var=None,
    supports_relwithdebinfo=False,
    tool_env_overrides={
        "clang-tidy": ("GRPCXX_CLANG_TIDY_BIN", "GRPCXX_CLANG_TIDY"),
        "clang-format": ("GRPCXX_CLANG_FORMAT_BIN", "GRPCXX_CLANG_FORMAT"),
        "toolchain_root": ("GRPCXX_TOOLCHAIN_ROOT",),
    },
    format_roots=("src", "tests", "benches", "examples"),
    doc_default_paths=("README.md", "README.zh-CN.md", "docs"),
    build_env_hook=grpcxx_build_env_hook,
    verify_hook=grpcxx_verify_hook,
)
