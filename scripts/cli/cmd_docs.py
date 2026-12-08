"""Run the repository's Markdown and diagram checks."""

from pathlib import Path
from typing import Annotated

import typer

from .engine_contract import load_repo_spec
from .utils import PROJECT_ROOT, resolve_user_path


def docs_cmd(
    ctx: typer.Context,
    paths: Annotated[list[str] | None, typer.Argument()] = None,
    fix: bool = typer.Option(False, "--fix"),
):
    """Check Markdown, lint Mermaid, and render a terminal preview."""
    spec = load_repo_spec()
    defaults = [
        PROJECT_ROOT / name
        for name in spec.doc_default_paths
        if (PROJECT_ROOT / name).exists()
    ]
    selected = set()
    for value in paths or defaults:
        path = resolve_user_path(value)
        if not path.is_relative_to(PROJECT_ROOT.resolve()) or not path.exists():
            raise ValueError(f"Invalid documentation path: {path}")
        for entry in path.rglob("*.md") if path.is_dir() else (path,):
            if (
                entry.suffix == ".md"
                and entry.is_file()
                and entry.resolve().is_relative_to(PROJECT_ROOT.resolve())
            ):
                selected.add(entry)
    if not selected:
        raise ValueError("No Markdown files selected")
    files = sorted(selected)
    if fix:
        for file in files:
            ctx.obj.run_command(["rumdl", "fmt", "--no-cache", "-d", "MD013", file])
    for file in files:
        ctx.obj.run_command(["rumdl", "check", "--no-cache", "-d", "MD013", file])
        if "```mermaid" in Path(file).read_text():
            ctx.obj.run_command(["merman-cli", "lint", "--markdown", file])
        ctx.obj.run_command(["glow", "-s", "dark", "-w", "100", file])
