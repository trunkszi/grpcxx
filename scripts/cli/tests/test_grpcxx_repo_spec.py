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


@pytest.mark.parametrize("available", [True, False], ids=["pinned", "missing"])
def test_public_overlay_snapshot(tmp_path, available):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    subprocess.run(["git", "init", "--quiet", str(upstream)], check=True)
    (upstream / "portfile.cmake").write_text("# overlay fixture\n")
    subprocess.run(["git", "-C", str(upstream), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(upstream),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "-m",
            "Add overlay fixture",
        ],
        check=True,
    )
    pin = subprocess.check_output(
        ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True
    ).strip()
    if not available:
        pin = "1" * 40

    config = tmp_path / "gitconfig"
    config.write_text(
        f'[url "{upstream.as_uri()}"]\n'
        "    insteadOf = https://github.com/trunkszi/vcpkg.git\n"
    )
    home = tmp_path / "home"
    private_overlay = home / ".local/vcpkg"
    private_overlay.mkdir(parents=True)
    (private_overlay / "sentinel").write_text("preserve\n")
    cache = tmp_path / "cache"
    env_file = tmp_path / "github-env"
    ports_file = tmp_path / "overlay-path"
    script = REPOSITORY / ".github/scripts/setup-ci-deps.sh"
    result = subprocess.run(
        [
            "bash",
            "--noprofile",
            "--norc",
            "-c",
            'source "$1"; install_one_toolchain() { :; }; main gcc-glibc',
            "bash",
            str(script),
        ],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "GIT_CONFIG_GLOBAL": str(config),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GITHUB_ENV": str(env_file),
            "VCPKG_OVERLAY_PORTS_FILE": str(ports_file),
            "TRUNKSZI_CI_CACHE_DIR": str(cache),
            "TRUNKSZI_VCPKG_OVERLAY_REF": pin,
        },
        capture_output=True,
        text=True,
        check=False,
    )

    assert list(private_overlay.iterdir()) == [private_overlay / "sentinel"]
    assert (private_overlay / "sentinel").read_text() == "preserve\n"
    snap_root = cache / "vcpkg"
    snapshot = snap_root / pin
    assert not list(snap_root.glob(".snapshot.*"))
    if available:
        assert result.returncode == 0, result.stderr
        assert ports_file.read_text() == f"{snapshot}\n"
        assert env_file.read_text() == f"VCPKG_OVERLAY_PORTS={snapshot}\n"
        assert (snapshot / "portfile.cmake").read_bytes() == (
            upstream / "portfile.cmake"
        ).read_bytes()
        assert (
            subprocess.check_output(
                ["git", "-C", str(snapshot), "rev-parse", "HEAD"], text=True
            ).strip()
            == pin
        )
    else:
        assert result.returncode != 0
        assert f"Unable to check out trunkszi/vcpkg at {pin}" in result.stderr
        assert not snapshot.exists()
        assert not ports_file.exists()
        assert not env_file.exists()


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
