"""Check the shared engine through its repository and command interfaces."""

import json
import os
import subprocess
import sys
from dataclasses import fields, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from cli import (
    cmd_bench,
    cmd_build,
    cmd_coverage,
    cmd_format,
    cmd_test,
    cmd_tidy,
    preset,
    toolchains,
    utils,
)
from cli.app import app, register
from cli.engine_contract import (
    RepoSpec,
    VerifyGateResult,
    VerifyRequest,
    load_repo_spec,
    set_repo_spec_for_testing,
)
from cli.output import OutputFormat


def test_hook_field_order():
    request_fields = (
        "project_root build_dir preset gate targets probes suite list_only all_targets no_build core jobs extra_args verbose out"
    )
    assert tuple(f.name for f in fields(VerifyRequest)) == tuple(request_fields.split())
    result_fields = ("gate", "preset", "build_dir", "artifacts", "summary")
    assert tuple(f.name for f in fields(VerifyGateResult)) == result_fields
    assert len(fields(RepoSpec)) == 28


REPOSITORY = Path(__file__).resolve().parents[3]
_BANNED_HEX = "6d646f65 7a65726f697063 7a65726f6e6574 7a65726f6673 7a65726f6576656e74 7a65726f6c6f67 636c745f637070 6e65786f7261"
BANNED_TOKENS = tuple(bytes.fromhex(h).decode() for h in _BANNED_HEX.split())
_CLI_FILES = (
    "pyproject.toml uv.lock .gitignore .python-version __init__.py __main__.py engine_contract.py "
    "app.py output.py preset.py toolchains.py build_reuse.py utils.py cmd_build.py cmd_test.py "
    "cmd_bench.py cmd_verify.py cmd_format.py cmd_tidy.py cmd_docs.py cmd_coverage.py cmd_setup.py "
    "tests/__init__.py tests/test_engine_contract.py"
)
CORE_FILES = ("do", *(f"scripts/cli/{name}" for name in _CLI_FILES.split()))


def test_core_files_are_portable():
    assert len(CORE_FILES) == len(set(CORE_FILES)) == 25
    forbidden = (*BANNED_TOKENS, *(bytes.fromhex(h).decode() for h in ("2f726f6f742f", "2f686f6d652f")))
    for filename in CORE_FILES:
        contents = (REPOSITORY / filename).read_text()
        assert len(contents.splitlines()) <= 800, filename
        assert not [token for token in forbidden if token in contents.lower()], filename
    assert (REPOSITORY / "do").stat().st_mode & 0o777 == 0o755


def test_standard_library_entry_points():
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    env.pop("PYTHONPATH", None)
    subprocess.run(
        [sys.executable, "-B", "-S", "-c", 'import sys; sys.path.insert(0, "scripts"); import cli; assert cli.__all__ == ()'],
        cwd=REPOSITORY,
        env=env,
        check=True,
    )
    result = subprocess.run(
        [sys.executable, "-B", "-S", "scripts/cli/toolchains.py", "--help"],
        cwd=REPOSITORY,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    assert "check" in result.stdout and "ensure" in result.stdout


@pytest.fixture
def policy(monkeypatch):
    spec = RepoSpec(
        "fixture",
        "Test policy",
        cmake_options={"tests": "BUILD_CHECKS", "bench": "BUILD_MEASURES"},
        supports_dpdk_mode=True,
        supported_sanitizers=("asan-ubsan", "tsan"),
    )
    set_repo_spec_for_testing(spec)
    monkeypatch.delenv("DO_BUILD_DIR", raising=False)
    yield spec
    set_repo_spec_for_testing(None)


def test_override_and_parallel_budget(policy):
    assert load_repo_spec() is policy
    assert utils.get_build_concurrency(policy, 31) == 31
    assert utils.get_test_concurrency(policy, 19) == 19
    assert utils.get_test_concurrency(policy) == 2


def test_toolchain_preset_precedence(monkeypatch, tmp_path, policy):
    (tmp_path / "CMakePresets.json").write_text(
        json.dumps(
            {
                "configurePresets": [
                    {"name": "base", "hidden": True, "cacheVariables": {"SDK_FAMILY": "gcc-musl"}},
                    {
                        "name": "clang-glibc-release",
                        "inherits": "base",
                        "cacheVariables": {"VCPKG_CHAINLOAD_TOOLCHAIN_FILE": "${sourceDir}/cmake/gcc-glibc.cmake"},
                    },
                    {"name": "clang-musl-debug"},
                    {"name": "unknown"},
                ]
            }
        )
    )
    monkeypatch.setattr(preset, "PROJECT_ROOT", tmp_path)
    assert (
        preset.get_preset_toolchain_name("clang-glibc-release", replace(policy, toolchain_cache_var="SDK_FAMILY")) == "gcc-musl"
    )
    assert preset.get_preset_toolchain_name("clang-glibc-release") == "gcc-glibc"
    assert preset.get_preset_toolchain_name("clang-musl-debug") == "clang-musl"
    with pytest.raises(ValueError, match="Cannot infer"):
        preset.get_preset_toolchain_name("unknown")


def test_dpdk_does_not_fall_back(monkeypatch, policy):
    names = {"clang-glibc-dpdk", "clang-glibc-dpdk-release", "clang-glibc-tsan", "clang-glibc-dpdk-tsan"}
    monkeypatch.setattr(preset, "load_available_presets", lambda: names)
    assert preset.resolve_preset(dpdk=True, dev=True) == "clang-glibc-dpdk"
    assert preset.resolve_preset(dpdk=True) == "clang-glibc-dpdk-release"
    assert preset.resolve_preset(dpdk=True, sanitizer="tsan") == "clang-glibc-dpdk-tsan"
    assert preset.resolve_preset(sanitizer="tsan") == "clang-glibc-tsan"
    with pytest.raises(ValueError, match="clang-glibc-dpdk-debug"):
        preset.resolve_preset(dpdk=True, debug=True)
    with pytest.raises(ValueError, match="Unsupported sanitizer"):
        preset.resolve_preset(sanitizer="lsan")


def test_named_and_path_tool_overrides(monkeypatch, tmp_path, policy):
    executable = tmp_path / "tidy-99"
    executable.write_text("#!/bin/sh\n")
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    spec = replace(policy, tool_env_overrides={"clang-tidy": ("FIXTURE_TIDY",)})
    for setting in (executable.name, str(executable)):
        monkeypatch.setenv("FIXTURE_TIDY", setting)
        assert utils.find_clang_tool("clang-tidy", spec) == str(executable)
    monkeypatch.delenv("FIXTURE_TIDY")
    monkeypatch.setenv("CLANG_TIDY_BIN", "missing")
    with pytest.raises(ValueError, match="CLANG_TIDY_BIN"):
        utils.find_clang_tool("clang-tidy", spec)


def test_offline_toolchain_reuses_local_sdk(monkeypatch, tmp_path):
    local = tmp_path / "sdk"
    compiler = local / "clang-glibc" / toolchains.COMPILERS["clang-glibc"]
    compiler.parent.mkdir(parents=True)
    compiler.touch(mode=0o755)
    calls = []
    monkeypatch.setenv("TOOLCHAIN_ROOT", str(local))
    monkeypatch.setattr(toolchains, "check_toolchain", lambda *args: calls.append(args))
    result = toolchains.prepare_toolchains("clang-glibc", cache=tmp_path / "cache", client=object(), system="ubuntu22")
    assert result.root == local
    assert calls == [("clang-glibc", local)]
    assert not (tmp_path / "cache").exists()


def test_short_runtime_sandbox(tmp_path, policy):
    spec = replace(policy, isolate_runtime_shm=True, runtime_sandbox_env=(("TEST_IPC", "ipc", 0o700),))
    with utils.runtime_execution_context(tmp_path, spec) as env:
        directory = Path(env["TEST_IPC"])
        assert len(os.fsencode(directory.parent)) == 18
        assert directory.is_dir()
        assert directory.stat().st_mode & 0o777 == 0o700
    assert not directory.parent.exists()


def test_external_build_cache_reuse(monkeypatch, policy):
    with TemporaryDirectory(prefix="do-fixture-", dir="/var/tmp") as temporary:
        directory = Path(temporary)
        with pytest.raises(ValueError, match="unconfigured temporary"):
            utils.configured_build_directory(directory)
        with pytest.raises(ValueError, match="unconfigured temporary"):
            utils.configured_build_directory("/tmp/absent-do-fixture")
        cache = directory / "CMakeCache.txt"
        cache.write_text(f"CMAKE_HOME_DIRECTORY:INTERNAL={REPOSITORY}\n")
        monkeypatch.setenv("DO_BUILD_DIR", str(directory))
        actual = cmd_build._ensure_configured("unused", object(), policy)
        assert actual == directory
        cache.write_text(f"CMAKE_HOME_DIRECTORY:INTERNAL={directory}\n")
        with pytest.raises(ValueError, match="different checkout"):
            utils.configured_build_directory(directory)


def test_ninja_target_uses_output_path(monkeypatch, tmp_path):
    monkeypatch.setattr(
        utils,
        "_capture",
        lambda _: (
            "somewhere/renamed: CXX_EXECUTABLE_LINKER__test_owner_Release\n"
            "tools/name: C_EXECUTABLE_LINKER__tool\n"
            "cmake_object_order_foo: phony\n"
            "audit: phony\n"
        ),
    )
    assert utils.ninja_executable_map(tmp_path) == {"test_owner": tmp_path / "somewhere/renamed", "tool": tmp_path / "tools/name"}
    assert dict(utils.list_ninja_targets(tmp_path)) == {"test_owner": "executable", "tool": "executable", "audit": "target"}


class Commands:
    verbose = False
    listing = "Running main()\n"

    def __init__(self):
        self.calls = []

    def run_command(self, command, **kwargs):
        self.calls.append((command, kwargs))
        return SimpleNamespace(stdout=self.listing)


def test_coverage_uses_environment(monkeypatch, policy, request):
    scratch = REPOSITORY / "build" / ".cli-test"
    scratch.mkdir(parents=True, exist_ok=True)
    storage = TemporaryDirectory(dir=scratch)
    request.addfinalizer(storage.cleanup)
    monkeypatch.setattr(cmd_coverage, "PROJECT_ROOT", Path(storage.name))
    monkeypatch.setattr(cmd_coverage, "load_available_presets", lambda: {policy.coverage_base_preset})
    monkeypatch.setattr(cmd_coverage, "find_clang_tool", lambda name, _: name)

    def no_tests(*args):
        raise ValueError("Fixture stops after configure")

    monkeypatch.setattr(cmd_coverage, "_select_tests", no_tests)
    monkeypatch.setenv("CXXFLAGS", "-DFIXTURE")
    commands = Commands()
    with pytest.raises(ValueError, match="Fixture stops"):
        cmd_coverage.coverage_cmd(
            SimpleNamespace(obj=commands), target=["one"], report_format="html", output=None, all_targets=False
        )
    [(command, kwargs)] = commands.calls
    assert list(map(str, command[:3])) == ["cmake", "--preset", policy.coverage_base_preset]
    assert not any(str(arg).startswith(("-DCMAKE_C_FLAGS", "-DCMAKE_CXX_FLAGS")) for arg in command)
    assert "-DBUILD_CHECKS=ON" in command and "-DBUILD_MEASURES=OFF" in command
    assert kwargs["env"]["CFLAGS"].endswith("-fprofile-instr-generate -fcoverage-mapping")
    assert kwargs["env"]["CXXFLAGS"] == "-DFIXTURE -fprofile-instr-generate -fcoverage-mapping"
    monkeypatch.setattr(cmd_coverage, "load_available_presets", set)
    with pytest.raises(ValueError, match="Unknown coverage base preset"):
        cmd_coverage.coverage_cmd(
            SimpleNamespace(obj=Commands()), target=["one"], report_format="html", output=None, all_targets=False
        )


@pytest.mark.parametrize("cmd", ["build", "test", "bench", "verify", "tidy", "coverage"])
def test_target_first_json(cmd):
    result = subprocess.run(
        [sys.executable, "-B", "-m", "cli", "--format", "json", cmd],
        cwd=REPOSITORY,
        env={**os.environ, "PYTHONPATH": str(REPOSITORY / "scripts")},
        text=True,
        check=False,
        capture_output=True,
    )
    message = json.loads(result.stdout)
    assert result.returncode == message["exit_code"] == 1
    assert "-t" in message["events"][0]["message"]


def test_test_command_guards_fixture_and_empty_case(monkeypatch, tmp_path, policy):
    main = {"name": "fast", "command": [str(tmp_path / "fast")],
            "properties": [{"name": "FIXTURES_REQUIRED", "value": ["prepare"]}]}
    fixture = {"name": "fixture", "command": [str(tmp_path / "fixture")],
               "properties": [{"name": "FIXTURES_SETUP", "value": ["prepare"]}]}
    monkeypatch.setattr(cmd_test, "_ensure_configured", lambda *a, **kw: tmp_path)
    monkeypatch.setattr(preset, "load_available_presets", lambda: {"clang-glibc-release"})
    monkeypatch.setattr(cmd_test, "list_ctest_targets", lambda *args: [main, fixture] if len(args) == 1 else [main])
    monkeypatch.setattr(cmd_test, "list_ninja_targets", lambda _: [("fast", "executable"), ("fixture", "executable")])
    monkeypatch.setattr(cmd_test, "ninja_executable_map", lambda _: {})
    monkeypatch.setattr(utils.os, "geteuid", lambda: 0)
    register()
    set_repo_spec_for_testing(replace(policy, host_unsafe_tests=frozenset({"fixture"})))
    run = CliRunner().invoke
    for flags in ([], ["--no-build"]):
        (tmp_path / "CTestTestfile.cmake").touch()
        result = run(app, ["test", "-t", "fast", *flags])
        assert isinstance(result.exception, ValueError) and "--allow-host-net" in str(result.exception)

    set_repo_spec_for_testing(policy)
    built = []
    commands = Commands()
    monkeypatch.setattr(cmd_test, "_build_targets", lambda *args: built.extend(args[4]))
    class RecordingOutput(Commands):
        def __init__(self, fmt=OutputFormat.text):
            self.calls = commands.calls

    monkeypatch.setattr("cli.app.Output", RecordingOutput)
    (tmp_path / "fast").touch()
    result = CliRunner().invoke(app, ["test", "-t", "fast", "--case", "No.Test"])
    assert isinstance(result.exception, ValueError) and "zero cases" in str(result.exception)
    assert built == ["fast", "fixture"]
    assert len(commands.calls) == 1
    assert "--gtest_list_tests" in commands.calls[0][0]

    flags = ["test", "-t", "fast", "--no-build"]
    assert "--reconfigure" in str(run(app, [*flags, "-r"]).exception)
    (tmp_path / "CTestTestfile.cmake").unlink()
    assert "No configured CTest" in str(run(app, flags).exception)
    (tmp_path / "CTestTestfile.cmake").touch()
    cache = tmp_path / "CMakeCache.txt"
    cache.write_text("BUILD_CHECKS:BOOL=OFF\n")
    assert "disabled" in str(run(app, flags).exception)
    cache.write_text("BUILD_CHECKS:BOOL=ON\n")
    junit = tmp_path / "reports" / "test.xml"
    result = run(app, [*flags, "--output-junit", str(junit)])
    assert result.exit_code == 0 and junit.parent.is_dir()
    assert commands.calls[-1][0][-2:] == ["--output-junit", str(junit)]
    case = [*flags, "--case", "Suite.Case", "--output-junit", str(junit)]
    (tmp_path / "fast").unlink()
    assert "does not exist" in str(run(app, case).exception)
    (tmp_path / "fast").touch()
    monkeypatch.setattr(Commands, "listing", "Suite.\n  Case\n")
    assert run(app, case).exit_code == 0
    assert commands.calls[-1][0][-1] == f"--gtest_output=xml:{junit}"
    assert not any("--gtest_output" in arg for arg in commands.calls[-2][0] if isinstance(arg, str))
    assert built == ["fast", "fixture"]


def test_build_targets_preserve_jobs_and_strip(monkeypatch, tmp_path, policy):
    from cli.output import Output

    executable = tmp_path / "renamed"
    executable.touch()
    calls = []
    monkeypatch.setattr(Output, "run_command", lambda self, command, **kw: calls.append((command, kw)))
    configurations = []
    monkeypatch.setattr(cmd_build, "_ensure_configured", lambda *a, **kw: configurations.append(kw) or tmp_path)
    monkeypatch.setattr(cmd_build, "list_ninja_targets", lambda _: [("binary", "executable")])
    monkeypatch.setattr(cmd_build, "ninja_executable_map", lambda _: {"binary": executable})
    monkeypatch.setattr(cmd_build, "find_clang_tool", lambda name, _: name)
    monkeypatch.setattr(preset, "load_available_presets", lambda: {"clang-glibc-release"})
    set_repo_spec_for_testing(replace(policy, verify_build_reuse_enabled=False))
    register()
    result = CliRunner().invoke(app, ["build", "-t", "binary", "-j", "31", "--strip"])
    assert result.exit_code == 0, result.exception
    assert calls[0][0] == ["cmake", "--build", tmp_path, "--parallel", "31", "--target", "binary"]
    assert calls[1][0] == ["llvm-strip", "--strip-debug", executable]
    calls.clear()
    run = CliRunner().invoke
    assert run(app, ["build", "--clean", "-r", "--tests", "--no-bench"]).exit_code == 0
    assert [cmd for cmd, _ in calls] == [["cmake", "--build", tmp_path, "--target", "clean"]]
    assert configurations[-1]["reconfigure"] and configurations[-1]["components"] == {"tests": True, "bench": False}
    calls.clear()
    assert run(app, ["build", "-t", "binary", "--clean", "--no-tests", "--bench"]).exit_code == 0
    assert [cmd[-1] for cmd, _ in calls] == ["clean", "binary"]
    assert configurations[-1]["components"] == {"tests": False, "bench": True}


def test_verify_hook_receives_suite(monkeypatch, tmp_path, policy):
    from cli import cmd_verify

    requests = []

    def verify(request):
        requests.append(request)
        return VerifyGateResult(request.gate, request.preset, str(request.build_dir), ("result.json",), {"success": True})

    monkeypatch.setattr(cmd_verify, "_ensure_configured", lambda *a, **kw: tmp_path)
    monkeypatch.setattr(preset, "load_available_presets", lambda: {"clang-glibc-release"})
    set_repo_spec_for_testing(replace(policy, verify_hook=verify))
    register()
    result = CliRunner().invoke(app, ["verify", "tier2", "--suite", "example", "--core", "3", "-j", "5"])
    assert result.exit_code == 0, result.exception
    [request] = requests
    assert request.project_root == REPOSITORY
    assert request.build_dir == tmp_path
    assert (request.gate, request.suite, request.core, request.jobs) == ("tier2", "example", 3, 5)
    assert request.targets == request.probes == request.extra_args == ()


def test_command_option_whitelist():
    from typer.main import get_command

    register()
    command = get_command(app)
    mode_options = "--build-dir --preset -c --compiler -d --debug --dev -s --sanitizer --relwithdebinfo --full --dpdk -j --parallel"
    modes = set(mode_options.split())
    target = {"-t", "--target"}
    reconfigure = {"-r", "--reconfigure"}
    common = modes | target | {"--list", "--all", "-v", "--verbose"}
    build_options = "--strip --clean --tests --no-tests --bench --no-bench --march --mtune --lto-jobs"
    expected = {
        "build": common | reconfigure | set(build_options.split()),
        "test": common | reconfigure | {"--case", "-R", "-L", "--allow-host-net", "--no-build", "--output-junit"},
        "bench": common | reconfigure | {"--filter", "--no-build", "bench_args"},
        "verify": common | {"gate", "extra_args", "--probe", "--suite", "--core", "--no-build"},
        "tidy": modes | target | reconfigure | {"paths", "--all", "--incremental", "--fix"},
        "format": {"paths", "--check", "--incremental", "--all"},
        "docs": {"paths", "--fix"},
        "coverage": target | {"--report-format", "--output", "--all"},
        "setup": {"-c", "--compiler", "--ensure"},
    }
    assert set(command.commands) == set(expected)
    for name, options in expected.items():
        actual = {option for param in command.commands[name].params for option in (*param.opts, *param.secondary_opts)}
        assert actual == options, name


@pytest.mark.parametrize(
    "override", [{"debug": True}, {"dev": True}, {"relwithdebinfo": True}, {"full": True}, {"dpdk": True}, {"sanitizer": "tsan"}]
)
def test_named_preset_rejects_modes(monkeypatch, policy, override):
    monkeypatch.setattr(preset, "load_available_presets", lambda: {"clang-glibc-release"})
    with pytest.raises(ValueError, match="--preset"):
        preset.resolve_preset(preset="clang-glibc-release", **override)


def test_build_cpu_budget_reserves_four(monkeypatch, policy):
    monkeypatch.setattr(utils, "_memory_budget", lambda: 100)
    monkeypatch.setattr(utils.os, "sched_getaffinity", lambda _: set(range(8)))
    assert utils.get_build_concurrency(policy) == 4
    assert utils.get_build_concurrency(policy, 8) == 8
    monkeypatch.setattr(utils.os, "sched_getaffinity", lambda _: {7})
    assert utils.get_build_concurrency(policy) == 1


def test_build_reuse_requires_database(tmp_path):
    from cli.build_reuse import verify_build_reuse

    with pytest.raises(ValueError, match="compile_commands.json"):
        verify_build_reuse(tmp_path)


_REFLECTION_DIAGNOSTICS = (
    "reflect.h:20:7: error: expected expression [clang-diagnostic-error]\n"
    "   20 | constexpr auto type = ^^int;\n"
    "bridge.h:80:3: error: expected expression [clang-diagnostic-error]\n"
    "reflect.h:20:7: note: in instantiation requested here\n"
)


def test_tidy_accepts_reflection_cascade():
    assert cmd_tidy._tidy_failure(1, _REFLECTION_DIAGNOSTICS, capable=False) == ""
    assert cmd_tidy._tidy_failure(1, "x.h:2:1: fatal error: 'meta' file not found", capable=False) == ""
    assert cmd_tidy._tidy_failure(1, _REFLECTION_DIAGNOSTICS, capable=True)


@pytest.mark.parametrize(
    "diagnostic",
    [
        "check.cc:3:1: warning: use nullptr [modernize-use-nullptr]",
        "clang-tidy: error: unknown argument: -unsupported",
        "clang-tidy: error: unable to find compilation database",
        "clang-tidy: error: no input files",
        "check.cc:3:1: fatal error: 'required.h' file not found",
        "unrelated.cc:40:1: error: expected expression [clang-diagnostic-error]",
        "reflect.h:22:1: error: redefinition of 'value' [clang-diagnostic-error]",
    ],
)
def test_tidy_blocks_unrelated_failures(diagnostic):
    assert cmd_tidy._tidy_failure(1, _REFLECTION_DIAGNOSTICS + diagnostic, capable=False)
    assert cmd_tidy._tidy_failure(-11, _REFLECTION_DIAGNOSTICS, capable=False)
    assert cmd_tidy._tidy_failure(0, "x.h:2:1: fatal error: 'meta' file not found", capable=True)


@pytest.mark.parametrize("fmt", [OutputFormat.text, OutputFormat.json])
def test_output_uses_devnull_and_captures_streams(tmp_path, capsys, fmt):
    from cli.output import Output

    output = Output(fmt)
    command = [
        sys.executable,
        "-c",
        (
            "import os, stat, sys; "
            "assert stat.S_ISCHR(os.fstat(0).st_mode); "
            "assert sys.stdin.read() == ''; "
            "print(os.environ['COMMAND_FIXTURE']); "
            "print(os.getcwd(), file=sys.stderr)"
        ),
    ]
    result = output.run_command(command, cwd=tmp_path, env={"COMMAND_FIXTURE": "fixture"})
    assert result.exited == 0
    assert result.stdout == "fixture\n"
    assert result.stderr == f"{tmp_path}\n"
    captured = capsys.readouterr()
    if fmt == OutputFormat.json:
        assert not captured.out and not captured.err
        output.finish()
        event = json.loads(capsys.readouterr().out)["events"][-1]
        assert event["data"] == {"exit_code": 0, "stdout": result.stdout, "stderr": result.stderr}
    else:
        assert "fixture" in captured.out.splitlines()
        assert captured.err == result.stderr


def test_output_records_failed_exit(capsys):
    from cli.output import CommandFailure, Output

    output = Output(OutputFormat.json)
    command = [sys.executable, "-c", "import sys; print('failed'); sys.exit(7)"]
    with pytest.raises(CommandFailure) as raised:
        output.run_command(command)
    assert raised.value.code == 7
    assert output.events[-1]["data"]["stdout"] == "failed\n"
    assert capsys.readouterr().out == ""


_HIDDEN_REFLECTION_NOTES = (
    "include/math/sample_layout.h:20:3: error: expected expression [clang-diagnostic-error]\n"
    "   20 | auto member = ^^int;\n"
    "include/math/bridge.h:80:3: error: expected expression [clang-diagnostic-error]\n"
    "include/math/sample_layout.h:23:3: note: in instantiation requested here\n"
    "include/math/bridge.h:85:3: error: no viable overload for 'BufferExtent' [clang-diagnostic-error]\n"
    "check.cc:101:16: error: constexpr variable 'deduced' must be initialized by a constant expression\n"
    "check.cc:103:5: error: static assertion expression is not an integral constant expression\n"
    "check.cc:102:16: note: declared here\n"
    "check.cc:102:16: error: constexpr variable 'derived' must be initialized by a constant expression\n"
    "check.cc:101:16: note: declared here\n"
    "check.cc:104:5: error: static assertion expression is not an integral constant expression\n"
    "check.cc:101:16: note: declared here\n"
    "check.cc:101:35: error: call to consteval function 'math::Build<SampleLayout>' is not a constant expression\n"
    "check.cc:230:3: error: constexpr variable 'BufferExtent' must be initialized by a constant expression [clang-diagnostic-error]\n"
    "other.h:48:3: error: static assertion expression is not an integral constant expression [clang-diagnostic-error]\n"
    "   48 | static_assert(math::slots > 0);\n"
    "other.h:60:3: error: no member named 'offset' in 'SampleLayout' [clang-diagnostic-error]\n"
)


def test_tidy_traces_constant_expression_declarations():
    assert cmd_tidy._tidy_failure(1, _HIDDEN_REFLECTION_NOTES, capable=False) == ""


@pytest.mark.parametrize(
    "diagnostic",
    [
        "include/math/sample_layout.h:51:1: error: use of undeclared identifier 'oops' [clang-diagnostic-error]",
        "include/math/sample_layout.h:19:1: error: use of undeclared identifier 'oops' [clang-diagnostic-error]",
        "include/math/sample_layout.h:30:1: error: redefinition of 'SampleLayout' [clang-diagnostic-error]",
        "include/math/sample_layout.h:30:1: warning: use nullptr [modernize-use-nullptr]",
        "check.cc:110:4: error: constexpr variable 'unrelated' must be initialized by a constant expression [clang-diagnostic-error]",
        "check.cc:112:5: error: static assertion expression is not an integral constant expression",
        "check.cc:101:16: error: no member named 'bogus' in 'Widget'",
        "check.cc:113:8: error: no member named 'other' in 'Widget'",
        "other.cc:45:1: error: no matching function for call to 'SampleLayoutSuffix' [clang-diagnostic-error]",
        "clang-tidy: error: unsupported option -foo",
        "clang-tidy: error: no such file or directory: source.cc",
        "clang-tidy: error: too many errors emitted, stopping now [clang-diagnostic-error]",
    ],
)
def test_tidy_keeps_unrelated_diagnostics(diagnostic):
    bad = "check.cc:110:4: error: constexpr variable 'unrelated' must be initialized by a constant expression"
    notes = {"check.cc:112": f"\ncheck.cc:110:4: note: declared here\n{bad}\n  110 | constexpr int unrelated = runtime();",
             "check.cc:113": "\ncheck.cc:101:16: note: declared here"}
    failure = cmd_tidy._tidy_failure(1, _HIDDEN_REFLECTION_NOTES + diagnostic + notes.get(diagnostic[:12], ""), capable=False)
    assert diagnostic in failure and (not diagnostic.startswith("check.cc:112") or bad in failure)


def test_prebuild_targets_follow_ctest_commands(monkeypatch, tmp_path):
    (tmp_path / "build.ninja").touch()
    probe_inputs = {".", "probes/p.cc", "probes/p.cc.o", "probes/p.ll"}
    inputs = {
        "all": probe_inputs | {"named_audit"},
        "probe_audit": probe_inputs,
        "named_audit": {"."},
        "negative_compile": {".", "negative/bad.cc", "negative/bad.cc.o"},
        "empty_audit": {"."},
    }
    queried = []

    def capture(command):
        assert command[:5] == ["ninja", "-C", tmp_path, "-t", "inputs"]
        target = command[-1]
        queried.append(target)
        return "\n".join(sorted(inputs[target]))

    monkeypatch.setattr(cmd_test, "_capture", capture, raising=False)
    names = set(inputs) - {"all"} | {"renamed_test", "actual_target", "cold_test"}
    monkeypatch.setattr(cmd_test, "list_ninja_targets", lambda _: [(n, "") for n in names])
    executable = tmp_path / "bin" / "custom-output"
    monkeypatch.setattr(cmd_test, "ninja_executable_map", lambda _: {"actual_target": executable})
    tests = [
        {"name": "renamed_test", "command": [str(executable)]},
        {"name": "cold_test", "command": []},
        {"name": "cold_test", "command": ["NOT_AVAILABLE"]},
        {"name": "probe_audit", "command": [sys.executable, "check.py"]},
        {"name": "named_audit", "command": [sys.executable, "check.py"]},
        {"name": "negative_compile", "command": ["/usr/bin/cmake", "-P", "negative.cmake"]},
        {"name": "empty_audit", "command": [sys.executable, "check.py"]},
        {"name": "external_only", "command": [sys.executable, "check.py"]},
    ]
    assert cmd_test._test_build_targets(tests, tmp_path) == ["actual_target", "cold_test", "probe_audit", "named_audit"]
    assert queried == ["all", "probe_audit", "named_audit", "negative_compile", "empty_audit"]


def test_cold_ctest_without_target_reports_selection_error(monkeypatch, tmp_path):
    monkeypatch.setattr(cmd_test, "list_ninja_targets", lambda _: [])
    monkeypatch.setattr(cmd_test, "ninja_executable_map", lambda _: {})
    with pytest.raises(ValueError, match="No build target or command for CTest test 'missing'"):
        cmd_test._test_build_targets([{"name": "missing", "command": []}], tmp_path)


def test_build_tuning_and_cache_reset(monkeypatch, tmp_path, policy):
    spec = replace(policy, ir_probe_cache_var="ENABLE_IR", sanitizer_cache_var="SAN")
    values = {"CMAKE_BUILD_TYPE": "Release", "ENABLE_IR": True, "VCPKG_TARGET_TRIPLET": "test-triplet"}
    monkeypatch.setattr(cmd_build, "get_preset_cache_variable", lambda _, key: values.get(key))
    monkeypatch.setattr(cmd_build, "get_preset_toolchain_name", lambda name, _: f"{name.split('-')[0]}-glibc")
    flags = "CMAKE_CXX_FLAGS_RELEASE"
    for arch, fragment in [
        ("x86-64", "-march=x86-64 -mtune=generic"),
        ("x86-64-v3", "-march=x86-64-v3"),
        ("znver5", "-march=znver5 -mtune=znver5"),
        ("none", ""),
    ]:
        defs, ir = cmd_build._tuning_definitions("clang-release", spec, march=arch)
        assert defs[flags] == " ".join(filter(None, ["-O3 -DNDEBUG", fragment])) and ir is True
    with monkeypatch.context() as patch:
        patch.setitem(values, "CMAKE_BUILD_TYPE", "RelWithDebInfo")
        defs, _ = cmd_build._tuning_definitions("clang-relwithdebinfo", spec, mtune="generic")
        assert defs["CMAKE_CXX_FLAGS_RELWITHDEBINFO"] == "-O2 -g -DNDEBUG -mtune=generic"
    defs, _ = cmd_build._tuning_definitions("clang-release", spec, march="znver5", mtune="generic")
    assert defs[flags].endswith("-march=znver5 -mtune=generic")
    tunes = [("clang", 4, "-Wl,--thinlto-jobs=4"), ("clang", 0, ""), ("gcc", 4, "-flto=4"), ("gcc", 0, "-flto=auto")]
    for compiler, jobs, link in tunes:
        defs, ir = cmd_build._tuning_definitions(f"{compiler}-release", spec, lto_jobs=jobs)
        assert defs["CMAKE_EXE_LINKER_FLAGS_RELEASE"] == defs["CMAKE_SHARED_LINKER_FLAGS_RELEASE"] == link
        assert defs[flags] == ("-O3 -DNDEBUG " + link if compiler == "gcc" else "-O3 -DNDEBUG")
        assert defs["CMAKE_INTERPROCEDURAL_OPTIMIZATION"] == "ON" and ir is False
    for key, value, name in [
        ("CMAKE_BUILD_TYPE", "Debug", "clang-debug"),
        ("SAN", True, "clang-release"),
        ("CMAKE_CXX_FLAGS", "-fsanitize=thread", "clang-release"),
        ("SAN", False, "gcc-asan-ubsan"),
    ]:
        with monkeypatch.context() as patch:
            patch.setitem(values, key, value)
            with pytest.raises(ValueError, match="without sanitizers"):
                cmd_build._tuning_definitions(name, spec, mtune="generic")
    monkeypatch.setattr(cmd_build, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(utils, "PROJECT_ROOT", tmp_path)
    directory = tmp_path / "build/clang-release"
    directory.mkdir(parents=True)
    commands = Commands()
    configure = cmd_build._ensure_configured
    cache = directory / "CMakeCache.txt"
    expected = {"CMAKE_HOME_DIRECTORY": str(tmp_path), "CMAKE_BUILD_TYPE": "Release",
                "VCPKG_TARGET_TRIPLET": "test-triplet", "ENABLE_IR": "ON", flags: "-O3 -DNDEBUG"}
    cache.write_text("".join(f"{key}:STRING={value}\n" for key, value in expected.items()))
    assert configure("clang-release", commands, spec) == directory and not commands.calls
    source = tmp_path / "CMakeLists.txt"
    source.touch()
    later = cache.stat().st_mtime_ns + 1000
    os.utime(source, ns=(later, later))
    configure("clang-release", commands, spec)
    assert commands.calls[-1][0][:2] == ["cmake", "--preset"]
    configure("clang-release", commands, spec, reconfigure=True, march="znver5", lto_jobs=4)
    command = commands.calls[-1][0]
    assert command[:2] == ["cmake", "--fresh"] and "-DENABLE_IR=OFF" in command
    assert f"-D{flags}=-O3 -DNDEBUG -march=znver5 -mtune=znver5" in command
    assert not {"-DCMAKE_CXX_FLAGS=", "-DCMAKE_EXE_LINKER_FLAGS="} & {str(x).partition("=")[0] + "=" for x in command}
    expected.update({flags: "-O3 -DNDEBUG -march=znver5", "CMAKE_INTERPROCEDURAL_OPTIMIZATION": "ON", "ENABLE_IR": "OFF"})
    cache.write_text("".join(f"{key}:STRING={value}\n" for key, value in expected.items()))
    configure("clang-release", commands, spec)
    assert {f"-D{flags}=-O3 -DNDEBUG", "-DCMAKE_INTERPROCEDURAL_OPTIMIZATION=OFF", "-DENABLE_IR=ON"} <= set(commands.calls[-1][0])


def test_bench_no_build_and_passthrough(monkeypatch, tmp_path, policy):
    from cli.output import Output

    binary = tmp_path / "engine_bench"
    commands = Commands()
    monkeypatch.setattr(Output, "run_command", lambda _, *args, **kw: commands.run_command(*args, **kw))
    monkeypatch.setattr(cmd_bench, "_ensure_configured", lambda *args, **kw: tmp_path)
    monkeypatch.setattr(cmd_bench, "ninja_executable_map", lambda _: {"engine_bench": binary})
    monkeypatch.setattr(cmd_bench, "_build_targets", lambda *args: pytest.fail("Unexpected prebuild"))
    monkeypatch.setattr(preset, "load_available_presets", lambda: {"clang-glibc-release"})
    register()
    argv = ["bench", "-t", "engine_bench", "--no-build"]
    assert "--reconfigure" in str(CliRunner().invoke(app, [*argv, "-r"]).exception)
    assert "Missing benchmark" in str(CliRunner().invoke(app, argv).exception)
    binary.touch()
    result = CliRunner().invoke(app, [*argv, "--filter", "fast", "--", "--benchmark_min_time=0.5s"])
    assert result.exit_code == 0, result.exception
    assert commands.calls[0][0] == [binary, "--benchmark_filter=fast", "--benchmark_min_time=0.5s"]


@pytest.mark.parametrize("base_branch", ["main", "baseline"])
def test_changed_files_include_branch_worktree_and_untracked(monkeypatch, tmp_path, base_branch):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", base_branch)
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.com")
    (tmp_path / "src").mkdir()
    sources = [tmp_path / "src" / name for name in ("changed.cc", "committed.cc", "new file.hpp")]
    sources[0].touch()
    git("add", "src")
    git("commit", "-m", "baseline")
    git("switch", "-c", "sample")
    sources[1].touch()
    git("add", "src")
    git("commit", "-m", "branch change")
    sources[0].write_text("int changed;")
    sources[2].touch()
    (tmp_path / "outside.cc").touch()
    monkeypatch.setattr(utils, "PROJECT_ROOT", tmp_path)
    expected = sources if base_branch == "main" else [sources[0], sources[2]]
    assert utils.changed_cpp_files([tmp_path / "src"]) == expected


@pytest.mark.parametrize("include_root", [True, False])
def test_changed_files_reject_non_git_directory(monkeypatch, tmp_path, include_root):
    source = tmp_path / "src"
    source.mkdir()
    (source / "sample.cc").touch()
    monkeypatch.setattr(utils, "PROJECT_ROOT", tmp_path)
    with pytest.raises(ValueError):
        utils.changed_cpp_files([source] if include_root else [])


def test_incremental_empty_and_tidy_fix_is_serial(monkeypatch, tmp_path, policy):
    from cli.output import Output

    seen = []
    monkeypatch.setattr(Output, "run_command", lambda *args, **kw: None)
    monkeypatch.setattr(preset, "load_available_presets", lambda: {"clang-glibc-release"})
    for module in (cmd_format, cmd_tidy):
        monkeypatch.setattr(module, "PROJECT_ROOT", tmp_path)
        monkeypatch.setattr(module, "changed_cpp_files", lambda _: [])
    register()
    for command in ("format", "tidy"):
        result = CliRunner().invoke(app, [command, "--incremental"])
        assert result.exit_code == 0 and "No changed C++ files" in result.output
    files = [tmp_path / "a.cc", tmp_path / "z.cc"]
    entries = [{"file": str(p), "directory": str(tmp_path), "arguments": ["clang++", "-c", str(p)]} for p in reversed(files)]
    (tmp_path / "compile_commands.json").write_text(json.dumps(entries))
    monkeypatch.setattr(cmd_tidy, "_ensure_configured", lambda *args, **kw: tmp_path)
    monkeypatch.setattr(cmd_tidy, "find_clang_tool", lambda *args: "tidy")
    monkeypatch.setattr(cmd_tidy, "_supports_reflection", lambda *args: True)
    monkeypatch.setattr(cmd_tidy, "ThreadPoolExecutor", lambda *args, **kw: pytest.fail("Fix must be serial"))
    monkeypatch.setattr(
        cmd_tidy, "_run_tidy", lambda _, args, env: seen.append((args, env)) or SimpleNamespace(returncode=0, stdout="")
    )
    monkeypatch.setattr(cmd_tidy, "changed_cpp_files", lambda _: files)
    result = CliRunner().invoke(app, ["tidy", "--incremental", "--fix", "-j", "8"])
    assert result.exit_code == 0, result.exception
    assert [args[0] for args, _ in seen] == files
    assert all(args[-1] == "--fix" and env["OMP_NUM_THREADS"] == "1" for args, env in seen)
    monkeypatch.setattr(cmd_tidy, "changed_cpp_files", lambda _: [tmp_path / "only.hpp"])
    result = CliRunner().invoke(app, ["tidy", "--incremental"])
    assert result.exit_code == 0 and "No changed translation units" in result.output


@pytest.mark.parametrize("on_disk", [False, True])
def test_tidy_follows_annotated_declarations_and_reexports(tmp_path, monkeypatch, on_disk):
    monkeypatch.setattr(cmd_tidy, "PROJECT_ROOT", tmp_path)
    pool, layout = tmp_path / "pool_index.hpp", tmp_path / "entry.hpp"
    annotation = "class[[= Annotation{}]] OptionalPoolIndex {"
    if on_disk:
        pool.write_text("\n" * 29 + annotation)
        annotation = "class[[= Annotation{"
    layout.write_text("struct[[= Annotation{\n    1}]] SampleCli {\n};\n")
    diagnostics = (
        f"{pool}:30:1: error: expected expression\n  30 | {annotation}\n"
        f"{layout.name}:0:1: error: expected expression\n  1 | struct[[= Annotation{{\n"
        "primitives.hpp:214:1: error: no member named 'OptionalPoolIndex' in namespace 'infra'\n"
        "client.hpp:3:1: error: no type named 'FinalIndex' in 'Adapter<PublicIndex>'\n"
        "primitives.hpp:137:1: error: no member named 'OptionalPoolIndex' in namespace 'infra::mem'\n"
        "bridge.hpp:4:1: error: no type named 'PublicIndex' in 'Adapter<OptionalPoolIndex>'\n"
        "cli.hpp:4:1: error: no member named 'SampleCli' in namespace 'api'\n"
    )
    assert cmd_tidy._tidy_failure(1, diagnostics, capable=False) == ""
    unrelated = "other.hpp:5:1: error: no member named 'bar' in namespace 'other'"
    assert cmd_tidy._tidy_failure(1, diagnostics + unrelated, capable=False) == unrelated


@pytest.mark.parametrize("error", [
    "no member named 'bogus' in 'Box<T>'", "no member named 'bogus' in 'Box<TypeParam>'",
    "no member named 'size' in 'Widget'",
    "use of undeclared identifier 'frobnicate'\n  9 | return buf.size();",
])
def test_tidy_rejects_unrelated_diagnostics_with_shared_tokens(error):
    reflection = ("holder.hpp:1:1: error: expected expression\n  1 | template <class T, class TypeParam> struct[[= Tag{}]] Holder {\n"
                  "holder.hpp:2:1: error: no member named 'size' in 'Holder'\n")
    unrelated = f"other.cc:9:5: error: {error}"
    assert cmd_tidy._tidy_failure(1, reflection + unrelated, capable=False) == unrelated.splitlines()[0]
