"""Run clang-tidy on selected compilation database entries."""

import json
import re
import shlex
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from itertools import islice
from pathlib import Path
from typing import Annotated, NamedTuple

import typer

from .cmd_build import _ensure_configured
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
)
from .utils import (
    _BUILD_DIR,
    _JOBS,
    _RECONFIGURE,
    _TARGETS,
    PROJECT_ROOT,
    _cpp_files,
    changed_cpp_files,
    find_clang_tool,
    get_build_concurrency,
    parse_targets,
    prepare_build_environment,
    resolve_user_path,
)

_OBJECT_TARGET = re.compile(r"(?:^|[/\s])CMakeFiles/([^/\s]+)\.dir/")

_REFLECTION_FLAGS = {"-freflection", "-freflection-latest"}
_REFLECTION_MARKERS = re.compile(
    r"\^\^|\[\[=|\[:|std::meta|define_static_|template for|blocks support disabled|"
    r"'meta' file not found|reflection is only|meta/meta|expansion statements"
)
_DRIVER_ERRORS = (
    "unable to find compilation database",
    "error while trying to load a compilation database",
    "unable to handle compilation",
    "unknown argument:",
    "no input files",
    "unsupported option",
    "no such file or directory",
)
_DIAGNOSTIC = re.compile(
    r"^(?:(.*?):(\d+):(\d+):\s+)?(?:[^:]+:\s+)?(fatal error|error|warning):\s+(.*)$"
)
_NOTE = re.compile(r"^(.*?):(\d+):\d+:\s+note:")
_RULE = re.compile(r"\[([^\],\s]+)(?:,[^\]]*)?\]\s*$")
_REDEFINITION = re.compile(r"\bredefinition of\b")
_QUOTED = re.compile(r"'([^']+)'")
_QUALIFIED = re.compile(r"\b[a-z_]\w*::[A-Za-z_]\w*")
_QUOTED_IDENTIFIER = re.compile(r"[A-Z]\w*|(?:::)?[A-Za-z_]\w*(?:::[A-Za-z_]\w*)+")
_DECLARATION_END = re.compile(r"\[\[.*?\]\]|([;{])", re.DOTALL)
_SOURCE_GUTTER = re.compile(r"^\s*\d+\s*\|", re.MULTILINE)
_DECLARATION = re.compile(
    r"\b(?:class|struct|enum(?:\s+(?:class|struct))?|union|concept)\s*"
    r"\[\[.*?\]\]\s*([A-Za-z_]\w*)"
    r"|\busing\s+(?:::)?(?:[A-Za-z_]\w*::)*([A-Za-z_]\w*)",
    re.DOTALL,
)
_MISSING_EXPORT = re.compile(r"\bno (?:member|type) named '([A-Za-z_]\w*)'")
_CPP_KEYWORDS = (
    "alignas alignof and and_eq asm auto bitand bitor bool break case catch char char8_t "
    "char16_t char32_t class compl concept const consteval constexpr constinit const_cast "
    "continue co_await co_return co_yield decltype default delete do double dynamic_cast "
    "else enum explicit export extern false final float for friend goto if import inline int "
    "long module mutable namespace new noexcept not not_eq nullptr operator or or_eq override "
    "private protected public register reinterpret_cast requires return short signed sizeof "
    "static static_assert static_cast struct switch template this thread_local throw true "
    "try typedef typeid typename union unsigned using virtual void volatile wchar_t while xor xor_eq"
)
_COMMON_WORDS = frozenset({
    "error", "warning", "const", "constexpr", "consteval", "static", "auto",
    "bool", "char", "void", "type", "value", "name", "std",
})
_DECLARATION_KEYWORDS = _COMMON_WORDS | frozenset(_CPP_KEYWORDS.split())
_GENERIC_DIRECTORIES = frozenset(
    ("", ".", "include", "src", "tests", "benches", "core", "detail", "v1")
)


class _TidyDiagnostic(NamedTuple):
    file: str
    line: int
    message: str
    header: str
    evidence: str
    notes: frozenset[str]
    note_sites: frozenset[tuple[str, int]]
    direct: bool


def _diagnostic_blocks(output):
    current = []
    for line in output.splitlines():
        if _DIAGNOSTIC.match(line):
            if current:
                yield current
            current = [line]
        elif current:
            current.append(line)
    if current:
        yield current


def _is_poison_candidate(name):
    return (
        len(name) >= 4
        and _QUOTED_IDENTIFIER.fullmatch(name) is not None
        and name.lower() not in _DECLARATION_KEYWORDS
    )


def _declared_symbols(text):
    text = _SOURCE_GUTTER.sub("", text)
    # Braces inside an annotation do not end the declaration.
    end = next((m.start() for m in _DECLARATION_END.finditer(text) if m[1]), len(text))
    return {
        name
        for annotated, alias in _DECLARATION.findall(text[:end])
        if _is_poison_candidate(name := annotated or alias)
    }


def _reflection_symbols(by_file, reflection_files):
    symbols = set()
    for file in reflection_files:
        source = Path(file)
        stem = "".join(part.capitalize() for part in source.stem.split("_") if part)
        if len(stem) >= 4:
            symbols.add(stem)
        if source.parent.name not in _GENERIC_DIRECTORIES:
            symbols.add(f"{source.parent.name}::")
        for block in by_file[file]:
            if block.direct:
                symbols.update(_declared_symbols(block.evidence))
                path = PROJECT_ROOT / source
                if path.is_file():
                    start = max(0, block.line - 1)
                    with path.open(errors="replace") as stream:
                        declaration = "".join(islice(stream, start, start + 12))
                    symbols.update(_declared_symbols(declaration))
            symbols.update(_QUALIFIED.findall(block.evidence))
            for quoted in _QUOTED.findall(block.evidence):
                if quoted.lower() not in _COMMON_WORDS and _QUOTED_IDENTIFIER.fullmatch(
                    quoted
                ):
                    symbols.add(quoted)
                symbols.update(_QUALIFIED.findall(quoted))
    return symbols


def _symbol_pattern(symbols):
    patterns = [
        re.escape(symbol) + ("" if symbol.endswith("::") else r"(?!\w)")
        for symbol in sorted(symbols)
    ]
    return re.compile(r"(?<!\w)(?:" + "|".join(patterns) + ")") if patterns else None


def _tidy_failure(status, output, *, capable):
    """Return the diagnostics that prevent admitting this run."""
    if status < 0 or any(marker in output.lower() for marker in _DRIVER_ERRORS):
        return output or f"clang-tidy exited {status}"

    if capable:
        return (
            (output or f"clang-tidy exited {status}")
            if status or next(_diagnostic_blocks(output), None)
            else ""
        )

    blocks = []
    by_file = {}
    direct_lines = {}
    for header, *detail in _diagnostic_blocks(output):
        file, number, _, severity, message = _DIAGNOSTIC.match(header).groups()
        check = _RULE.search(message)
        if (
            not file
            or (check and not check[1].startswith("clang-diagnostic-"))
            or (severity == "fatal error" and "'meta' file not found" not in message)
            or _REDEFINITION.search(message)
        ):
            return header
        evidence = "\n".join(
            [message, *(line for line in detail if not _NOTE.match(line))]
        )
        direct = bool(_REFLECTION_MARKERS.search(evidence))
        line = int(number)
        if direct:
            direct_lines.setdefault(file, []).append(line)
        note_sites = frozenset(
            (note[1], int(note[2])) for entry in detail if (note := _NOTE.match(entry))
        )
        notes = frozenset(path for path, _ in note_sites)
        block = _TidyDiagnostic(
            file, line, message, header, evidence, notes, note_sites, direct
        )
        by_file.setdefault(file, []).append(block)
        blocks.append(block)

    if not direct_lines:
        if blocks:
            return "\n".join(block.header for block in blocks)
        return (output or f"clang-tidy exited {status}") if status else ""

    # clang-tidy's header filter can hide instantiation notes. Follow visible
    # notes to a fixed point, then use symbols named by those diagnostics.
    reflection_files = set(direct_lines)
    while related := {
        file
        for file, group in by_file.items()
        if file not in reflection_files
        and any(block.notes & reflection_files for block in group)
    }:
        reflection_files.update(related)
    symbols = _reflection_symbols(by_file, reflection_files)
    poisoned = _symbol_pattern(symbols)
    # A failed re-export can hide the original declaration from its callers.
    while (
        exports := {
            match[1]
            for block in blocks
            if (
                block.file in reflection_files
                or block.notes & reflection_files
                or (poisoned is not None and poisoned.search(block.evidence))
            )
            and (match := _MISSING_EXPORT.search(block.message))
            and _is_poison_candidate(match[1])
        }
        - symbols
    ):
        symbols.update(exports)
        poisoned = _symbol_pattern(symbols)

    # The declaration and its consteval initializer can be reported at different
    # columns or in either order. Later checks cite the declaration in a note.
    constant_blocks = [
        block for block in blocks if "constant expression" in block.message
    ]
    constant_expression_lines = {
        (block.file, block.line)
        for block in constant_blocks
        if (
            block.file in reflection_files
            or block.notes & reflection_files
            or (poisoned is not None and poisoned.search(block.evidence))
        )
    }
    while propagated := {
        (block.file, block.line)
        for block in constant_blocks
        if (block.file, block.line) not in constant_expression_lines
        and block.note_sites & constant_expression_lines
    }:
        constant_expression_lines.update(propagated)

    unsuppressed = []
    for block in blocks:
        named = poisoned is not None and poisoned.search(block.evidence)
        constant_expression = "constant expression" in block.message
        line_site = block.file, block.line
        if (
            block.file not in reflection_files
            and not block.notes & reflection_files
            and not named
            and not (constant_expression and line_site in constant_expression_lines)
        ) or (
            "undeclared identifier" in block.message
            and not block.direct
            and not named
            and not any(
                0 <= block.line - anchor <= 30
                for anchor in direct_lines.get(block.file, ())
            )
        ):
            unsuppressed.append(block.header)
    return "\n".join(unsuppressed)


def _run_tidy(tool, arguments, env):
    return subprocess.run(
        [tool, *arguments],
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    )


def _supports_reflection(tool, directory, env):
    probe = directory / "reflection.cc"
    probe.write_text("[[maybe_unused]] constexpr auto type = ^^int;\n")
    for flag in ("-freflection", "-freflection-latest"):
        result = _run_tidy(tool, [probe, "--", "-std=c++26", flag], env)
        if result.returncode < 0:
            raise RuntimeError(
                result.stdout or f"clang-tidy probe exited {result.returncode}"
            )
        if result.returncode == 0 and "fatal error:" not in result.stdout:
            return True
    return False


def tidy_cmd(
    ctx: typer.Context,
    paths: Annotated[list[str] | None, typer.Argument()] = None,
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
    all_targets: bool = typer.Option(False, "--all"),
    incremental: bool = typer.Option(False, "--incremental"),
    fix: bool = typer.Option(False, "--fix"),
    reconfigure: _RECONFIGURE = False,
):
    """Analyze translation units selected by paths or targets."""
    targets = parse_targets(target)
    if not any((targets, paths, incremental, all_targets)):
        raise ValueError("Select source paths, -t targets, --incremental, or --all")
    if all_targets and any((paths, targets, incremental)):
        raise ValueError("Choose paths, -t targets, or --incremental, or --all")
    spec = load_repo_spec()
    path_set = {p.resolve() for p in _cpp_files(paths)} if paths else set()
    changed = None
    if incremental:
        roots = (
            [resolve_user_path(path) for path in paths]
            if paths
            else [
                PROJECT_ROOT / name
                for name in spec.format_roots
                if (PROJECT_ROOT / name).is_dir()
            ]
        )
        changed = set(changed_cpp_files(roots))
        if not changed:
            ctx.obj.info("No changed C++ files found")
            return
    name = _resolve_mode(
        spec, compiler, preset, debug, dev, sanitizer, relwithdebinfo, full, dpdk
    )
    directory = _ensure_configured(
        name, ctx.obj, spec, build_dir=build_dir, reconfigure=reconfigure
    )
    database = directory / "compile_commands.json"
    if not database.is_file():
        raise ValueError(f"Compilation database does not exist: {database}")
    explicit_files = {
        path for value in paths or () if (path := resolve_user_path(value)).is_file()
    }
    root = PROJECT_ROOT.resolve()
    matched_targets = set()
    selected = []
    for entry in json.loads(database.read_text()):
        source = (Path(entry["directory"]) / entry["file"]).resolve()
        if not source.is_relative_to(root):
            continue
        parts = set(source.relative_to(root).parts)
        if parts & {"build", "_deps", "vcpkg_installed"}:
            continue
        owner = _OBJECT_TARGET.search(
            entry.get("output") or entry.get("command") or " ".join(entry["arguments"])
        )
        owner_name = owner[1] if owner else None
        if (paths and source not in path_set) or (
            changed is not None and source not in changed
        ):
            continue
        if targets and owner_name not in targets:
            continue
        if source not in explicit_files and (
            parts & {"negative", "compile_fail"}
            or source.stem.endswith("_compile_fail")
        ):
            continue
        if owner_name:
            matched_targets.add(owner_name)
        selected.append((source, entry))
    if not incremental and (missing := set(targets) - matched_targets):
        raise ValueError(f"No translation units for: {', '.join(sorted(missing))}")
    if not selected:
        if incremental:
            ctx.obj.info("No changed translation units selected")
            return
        raise ValueError("No translation units selected")
    tool = find_clang_tool("clang-tidy", spec)
    if tool is None:
        raise ValueError("clang-tidy is unavailable")
    sources = sorted({source for source, _ in selected})
    jobs = 1 if fix else min(get_build_concurrency(spec, parallel), len(sources))
    env = prepare_build_environment(directory, spec, name)
    env["OMP_NUM_THREADS"] = "1" if fix or jobs > 1 else str(parallel or 1)
    ctx.obj.run_command([tool, "--verify-config"], cwd=PROJECT_ROOT, env=env)
    with tempfile.TemporaryDirectory(prefix="tidy-", dir=directory) as temporary:
        scratch = Path(temporary)
        capable = _supports_reflection(tool, scratch, env)
        removed = {"-freflection-latest"} if capable else _REFLECTION_FLAGS
        extra = (
            ["--extra-arg=-freflection", "--warnings-as-errors=*"]
            if capable
            else ["--extra-arg=-D__is_consteval_only(...)=false"]
        )
        commands = []
        for _, entry in selected:
            command = dict(entry)
            original = command.pop("command", "")
            arguments = command.get("arguments") or shlex.split(original)
            command["arguments"] = [flag for flag in arguments if flag not in removed]
            commands.append(command)
        (scratch / database.name).write_text(json.dumps(commands))
        tidy_extra = [*extra, *(("--fix",) if fix else ())]

        def run(source):
            return _run_tidy(tool, [source, "-p", scratch, *tidy_extra], env)

        with ExitStack() as stack:
            if jobs > 1:
                workers = stack.enter_context(ThreadPoolExecutor(max_workers=jobs))
                results = workers.map(run, sources)
            else:
                results = map(run, sources)
            for source, result in zip(sources, results, strict=True):
                ctx.obj.info(f"Checking {source}")
                if failure := _tidy_failure(
                    result.returncode, result.stdout, capable=capable
                ):
                    raise RuntimeError(f"clang-tidy failed for {source}:\n{failure}")
        if not capable:
            ctx.obj.warning("Excluded P2996 diagnostics unsupported by clang-tidy")
