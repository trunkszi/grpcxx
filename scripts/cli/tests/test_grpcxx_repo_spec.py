"""Regression coverage for host dependencies and native codegen audits."""

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli import verify_hooks
from cli.engine_contract import VerifyRequest
from cli.repo_spec import REPO_SPEC, grpcxx_build_env_hook

REPOSITORY = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def isolate_tool_overrides(monkeypatch):
    for key in (
        "TOOLCHAIN_ROOT",
        "UARCH_TOOLCHAIN_ROOT",
        "CLANG_TIDY_BIN",
        "GRPCXX_TOOLCHAIN_ROOT",
    ):
        monkeypatch.delenv(key, raising=False)


def test_presets_keep_legacy_names_and_match_modes():
    matrix = json.loads((REPOSITORY / "CMakePresets.json").read_text())
    configure = {
        p["name"]: p for p in matrix["configurePresets"] if not p.get("hidden")
    }
    toolchains = {"clang-glibc", "gcc-glibc", "clang-musl", "gcc-musl"}
    assert set(configure) == toolchains | {"clang-asan", "gcc-asan"} | {
        f"{t}-{p}" for t in toolchains for p in ("debug", "release")
    } | {"clang-glibc-asan-ubsan", "gcc-glibc-asan-ubsan"}
    for kind in ("buildPresets", "testPresets"):
        assert {p["name"]: p["configurePreset"] for p in matrix[kind]} == {
            name: name for name in configure
        }
    for name, p in configure.items():
        assert p["cacheVariables"].get(
            "CMAKE_BUILD_TYPE",
            matrix["configurePresets"][0]["cacheVariables"]["CMAKE_BUILD_TYPE"],
        ) == ("Release" if name.endswith("-release") else "Debug")


def test_policy_and_host_tools(tmp_path, monkeypatch):
    assert REPO_SPEC.cmake_options == {
        "tests": "GRPCXX_BUILD_TESTING",
        "bench": "GRPCXX_BUILD_BENCHMARKS",
    }
    assert (
        REPO_SPEC.name == "grpcxx" and REPO_SPEC.build_env_hook is grpcxx_build_env_hook
    )
    assert REPO_SPEC.verify_hook is verify_hooks.grpcxx_verify_hook
    assert REPO_SPEC.toolchain_cache_var is REPO_SPEC.sanitizer_cache_var is None
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    build = tmp_path / "build"
    env = {"PATH": "/usr/bin", "PROTOC": "existing"}
    grpcxx_build_env_hook(tmp_path, build, "clang-glibc-debug", env)
    assert env == {"PATH": "/usr/bin", "PROTOC": "existing"}
    tools = build / "vcpkg_installed/x64-linux-gcc-glibc/tools"
    protoc = tools / "protobuf/protoc"
    fory = tmp_path / ".local/share/fory-venv/bin/python3"
    for tool in (protoc, fory):
        tool.parent.mkdir(parents=True)
        tool.touch()
    (tools / "capnproto").mkdir()
    grpcxx_build_env_hook(tmp_path, build, "clang-glibc-debug", env)
    assert env == {
        "PATH": os.pathsep.join(
            map(str, (protoc.parent, tools / "capnproto", "/usr/bin"))
        ),
        "PROTOC": str(protoc),
        "FORY_PYTHON": str(fory),
    }


@pytest.mark.parametrize(
    "bad", [None, "idiv", ".gcc_except_table", "_ZTI", "__cxa_throw"]
)
def test_transport_audit_requires_native_evidence(tmp_path, monkeypatch, bad):
    target = "grpcxx-transport-codegen"
    tools = ("objdump", ["readobj"], "nm", "size")
    directory = tmp_path / f"tests/units/h2/CMakeFiles/{target}.dir"
    directory.mkdir(parents=True)
    for name in verify_hooks._OBJECTS:
        (directory / name).touch()
    monkeypatch.setattr(
        verify_hooks, "list_ninja_targets", lambda _: [(target, "target")]
    )
    monkeypatch.setattr(verify_hooks, "_audit_tools", lambda *_: tools)

    class Output:
        def run_command(self, argv, **kwargs):
            tool = argv[0]
            diag = ""
            if tool == "objdump":
                diag = "\n".join(
                    f"{i:x} <{name})>:" for i, name in enumerate(verify_hooks._HOT)
                )
                if bad == "idiv":
                    diag += "\n  1: idiv %eax"
            if (tool == "readobj" and bad == ".gcc_except_table") or (
                tool == "nm" and bad in {"_ZTI", "__cxa_throw"}
            ):
                diag = bad
            return SimpleNamespace(stdout=diag)

    req = VerifyRequest(
        REPOSITORY,
        tmp_path,
        "clang-glibc-debug",
        "codegen",
        targets=(target,),
        no_build=True,
        out=Output(),
    )
    if bad:
        with pytest.raises(ValueError, match="Unexpected division|Exception"):
            verify_hooks.grpcxx_verify_hook(req)
    else:
        assert len(verify_hooks.grpcxx_verify_hook(req).artifacts) == 9


def test_unknown_gate_lists_legal_names(tmp_path):
    request = VerifyRequest(REPOSITORY, tmp_path, "clang-glibc-debug", "unknown")
    with pytest.raises(ValueError) as error:
        verify_hooks.grpcxx_verify_hook(request)
    assert str(error.value) == (
        "Unknown grpcxx verification gate: unknown; choose all, asm, codegen, size, tier1"
    )


def test_nonempty_partial_overlay_is_preserved(tmp_path):
    overlay = tmp_path / "overlay"
    upstream = tmp_path / "vcpkg-root/ports"
    for port, body in (
        ("abseil", "UPSTREAM-ABSEIL\n"),
        ("protobuf", "UPSTREAM-PROTOBUF\n"),
        ("c-ares", "UPSTREAM-CARES\n"),
    ):
        directory = upstream / port
        directory.mkdir(parents=True)
        (directory / "portfile.cmake").write_text(body)
        (directory / "vcpkg.json").write_text("{}\n")
    (upstream / "protobuf/vcpkg.json").write_text('{"name":"protobuf"}\n')
    for port in ("abseil", "protobuf", "c-ares", "fory", "nexora"):
        directory = overlay / port
        directory.mkdir(parents=True)
        (directory / "vcpkg.json").write_text(f"PARTIAL-{port}\n")
    script = REPOSITORY / ".github/scripts/setup-ci-deps.sh"
    env = {**os.environ, "VCPKG_ROOT": str(tmp_path / "vcpkg-root")}
    command = f"""
        set -euo pipefail
        source {json.dumps(str(script))}
        ensure_abseil_port {json.dumps(str(overlay))}
        ensure_protobuf_port {json.dumps(str(overlay))}
        ensure_c_ares_single_thread_port {json.dumps(str(overlay))}
        ensure_fory_port {json.dumps(str(overlay))}
        ensure_nexora_port {json.dumps(str(overlay))}
        ensure_fory_port {json.dumps(str(overlay / "fresh"))}
    """
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", command],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    for port in ("abseil", "protobuf", "c-ares", "fory", "nexora"):
        assert (overlay / port / "vcpkg.json").read_text() == f"PARTIAL-{port}\n"
        assert not (overlay / port / "portfile.cmake").exists()
        assert not (overlay / port / port).exists()
    fresh = overlay / "fresh/fory"
    assert (fresh / "portfile.cmake").is_file()
    assert '"name": "fory"' in (fresh / "vcpkg.json").read_text()
    assert not (fresh / "fory").exists()


def test_empty_overlay_directory_is_copied_without_nesting(tmp_path):
    overlay = tmp_path / "overlay"
    upstream = tmp_path / "vcpkg-root/ports/abseil"
    upstream.mkdir(parents=True)
    (upstream / "portfile.cmake").write_text("PORTFILE\n")
    (upstream / "vcpkg.json").write_text("JSON\n")
    (overlay / "abseil").mkdir(parents=True)
    script = REPOSITORY / ".github/scripts/setup-ci-deps.sh"
    env = {**os.environ, "VCPKG_ROOT": str(tmp_path / "vcpkg-root")}
    command = f"""
        set -euo pipefail
        source {json.dumps(str(script))}
        ensure_abseil_port {json.dumps(str(overlay))}
    """
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", command],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (overlay / "abseil/portfile.cmake").read_text() == "PORTFILE\n"
    assert (overlay / "abseil/vcpkg.json").read_text() == "JSON\n"
    assert not (overlay / "abseil/abseil").exists()


def test_existing_fory_venv_is_relinked_without_download(tmp_path):
    home = tmp_path / "home"
    venv = home / ".local/share/fory-venv/bin"
    venv.mkdir(parents=True)
    python = venv / "python3"
    python.write_text("#!/bin/sh\nexit 0\n")
    python.chmod(0o755)
    foryc = venv / "foryc"
    foryc.write_text("#!/bin/sh\nexit 0\n")
    foryc.chmod(0o755)
    script = REPOSITORY / "scripts/install-dependencies.sh"
    env = {**os.environ, "HOME": str(home), "PATH": "/usr/bin:/bin"}
    command = f"""
        set -euo pipefail
        source {json.dumps(str(script))}
        ensure_fory_compiler
        test -L "$HOME/.local/bin/foryc"
        test "$(readlink "$HOME/.local/bin/foryc")" = {json.dumps(str(foryc))}
    """
    result = subprocess.run(
        ["bash", "--noprofile", "--norc", "-c", command],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (home / ".local/bin/foryc").is_symlink()
