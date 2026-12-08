"""Audit the optimized transport objects in a configured build."""

import re

from .engine_contract import VerifyGateResult, VerifyRequest, load_repo_spec
from .preset import get_preset_toolchain_name
from .toolchains import get_toolchain_root
from .utils import get_build_concurrency, list_ninja_targets, prepare_build_environment

_TARGET = "grpcxx-transport-codegen"
_GATES = ("all", "asm", "codegen", "size", "tier1")
_OBJECTS = frozenset(
    {
        "h2_client_session.cc.o",
        "h2_server_session.cc.o",
        "client_channel_service.cc.o",
        "client_channel_io.cc.o",
        "grpc_server_service.cc.o",
        "grpc_server_io.cc.o",
        "channel_coordinator_service.cc.o",
        "stream_multiplexer.cc.o",
        "stream_multiplexer_io.cc.o",
    }
)
_COLD = (
    "StreamMultiplexer::StreamMultiplexer(",
    "ClientChannelService::Impl::SeedEndpoints(",
    "ClientChannelService::Impl::StepResolver(",
    "ClientChannelService::Impl::CancelResolver(",
    "ClientChannelService::ReconcileEndpoints(",
    "ClientChannelService::ReResolve(",
    "cares::ComputeTimerDeadline(",
    "ChannelCoordinatorService::ChannelCoordinatorService(",
    "ChannelCoordinatorService::Start(",
    "ChannelCoordinatorService::Set",
    "ChannelCoordinatorService::AddEndpoint(",
    "ChannelCoordinatorService::ReconcileEndpoints(",
    "ChannelCoordinatorService::ClearEndpoints(",
    "ChannelCoordinatorService::Shutdown(",
    "EndpointFailover<",
    "FastDivisorU32::try_new(",
    "fmt::",
)
_HOT = (
    "H2ClientSession::Receive(",
    "H2ServerSession::Receive(",
    "ClientChannelService::PollOnce(",
    "GrpcServerService::PollOnce(",
    "ChannelCoordinatorService::SelectIndex(",
    "ChannelCoordinatorService::SelectEndpoint(",
)
_GCC_PREFIXES = {
    "gcc-glibc": "x86_64-unknown-linux-gnu-",
    "gcc-musl": "x86_64-unknown-linux-musl-",
}


def _audit_tools(preset, spec):
    toolchain = get_preset_toolchain_name(preset, spec)
    root = get_toolchain_root(spec.tool_env_overrides["toolchain_root"])
    tools = root / toolchain / "bin"
    if prefix := _GCC_PREFIXES.get(toolchain):
        return (
            tools / f"{prefix}objdump",
            [tools / f"{prefix}readelf", "-SW"],
            tools / f"{prefix}nm",
            tools / f"{prefix}size",
        )
    return (
        tools / "llvm-objdump",
        [tools / "llvm-readobj", "--sections"],
        tools / "llvm-nm",
        tools / "llvm-size",
    )


def _audit_object(out, tools, obj, include_size):
    disassembler, sections, symbols, size = tools
    assembly = out.run_command(
        [disassembler, "-d", "-C", "--no-show-raw-insn", obj]
    ).stdout
    hot = set()
    current = ""
    for line in assembly.splitlines():
        if match := re.match(r"^[0-9a-f]+ <(.+)>:", line):
            current = match[1]
            if any(tag in current for tag in _HOT):
                hot.add(current)
        if not any(tag in current for tag in _COLD) and re.search(
            r"\b(?:i?div[bwlq]?|__udivti3)\b", line
        ):
            raise ValueError(f"Unexpected division in {obj.name}, {current}: {line}")
    if ".gcc_except_table" in out.run_command([*sections, obj]).stdout:
        raise ValueError(f"Exception table in {obj.name}")
    names = out.run_command([symbols, obj]).stdout
    if "__cxa_throw" in names or "_ZTI" in names:
        raise ValueError(f"Exception or RTTI symbol in {obj.name}")
    if include_size:
        out.run_command([size, obj])
    return hot


def grpcxx_verify_hook(request: VerifyRequest) -> VerifyGateResult:
    """Build an explicit transport audit target and inspect its native objects."""
    if request.gate not in _GATES:
        raise ValueError(
            f"Unknown grpcxx verification gate: {request.gate}; choose {', '.join(_GATES)}"
        )
    available = _TARGET in dict(list_ninja_targets(request.build_dir))
    summary = {"targets": (_TARGET,) if available else ()}
    directory = str(request.build_dir)
    if request.list_only:
        request.out.table(
            "grpcxx audits", ("Target",), [(target,) for target in summary["targets"]]
        )
        return VerifyGateResult(
            request.gate, request.preset, directory, summary=summary
        )
    selected = (
        request.targets or request.probes or ((_TARGET,) if request.all_targets else ())
    )
    if not available or not selected or set(selected) != {_TARGET} or request.suite:
        raise ValueError(f"Select the configured {_TARGET} target")
    spec = load_repo_spec()
    if not request.no_build:
        request.out.run_command(
            [
                "cmake",
                "--build",
                request.build_dir,
                "--parallel",
                str(get_build_concurrency(spec, request.jobs)),
                "--target",
                _TARGET,
            ],
            cwd=request.project_root,
            env=prepare_build_environment(request.build_dir, spec, request.preset),
        )
    codegen_dir = request.build_dir / "tests/units/h2/CMakeFiles" / f"{_TARGET}.dir"
    objects = {}
    for obj in codegen_dir.rglob("*.cc.o"):
        if obj.name in _OBJECTS:
            if obj.name in objects:
                raise ValueError(f"Duplicate native object: {obj.name}")
            objects[obj.name] = obj
    if missing := _OBJECTS - objects.keys():
        raise ValueError(
            f"Missing optimized transport objects: {', '.join(sorted(missing))}"
        )
    tools = _audit_tools(request.preset, spec)
    hot = set()
    for obj in objects.values():
        hot.update(_audit_object(request.out, tools, obj, request.gate == "size"))
    if len(hot) < len(_HOT) or any(
        not any(tag in symbol for symbol in hot) for tag in _HOT
    ):
        raise ValueError(f"Incomplete transport hot-path evidence: {sorted(hot)}")
    return VerifyGateResult(
        request.gate,
        request.preset,
        directory,
        artifacts=tuple(str(objects[name]) for name in sorted(objects)),
        summary={"objects": len(objects), "hot_symbols": len(hot)},
    )
