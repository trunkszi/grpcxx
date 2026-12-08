"""Check or format the C++ files owned by repository policy."""

from typing import Annotated

import typer

from .engine_contract import load_repo_spec
from .utils import (
    PROJECT_ROOT,
    _cpp_files,
    changed_cpp_files,
    find_clang_tool,
    resolve_user_path,
)


def format_cmd(
    ctx: typer.Context,
    paths: Annotated[list[str] | None, typer.Argument()] = None,
    check: bool = typer.Option(False, "--check"),
    incremental: bool = typer.Option(False, "--incremental"),
    all_sources: bool = typer.Option(False, "--all"),
):
    """Check formatting or apply clang-format to selected sources."""
    if not (paths or check or incremental or all_sources):
        raise ValueError("Select source paths, --check, --incremental, or --all")
    spec = load_repo_spec()
    roots = (
        [resolve_user_path(path) for path in paths]
        if paths
        else [
            PROJECT_ROOT / name
            for name in spec.format_roots
            if (PROJECT_ROOT / name).is_dir()
        ]
    )
    files = _cpp_files(paths or roots)
    if incremental:
        changed = set(changed_cpp_files(roots))
        files = [path for path in files if path.resolve() in changed]
        if not files:
            ctx.obj.info("No changed C++ files found")
            return
    elif not files:
        raise ValueError("No C++ files selected")
    tool = find_clang_tool("clang-format", spec)
    if not tool:
        raise ValueError("clang-format is unavailable")
    for offset in range(0, len(files), 64):
        flags = ["--dry-run", "--Werror"] if check else ["-i"]
        ctx.obj.run_command([tool, *flags, *files[offset : offset + 64]])
    ctx.obj.info(f"{'Checked' if check else 'Formatted'} {len(files)} C++ files")
