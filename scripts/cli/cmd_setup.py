"""Validate or prepare the selected compiler SDK."""

import typer

from .engine_contract import load_repo_spec
from .preset import _COMPILER, COMPILER_ALIASES
from .toolchains import (
    check_toolchain,
    get_toolchain_root,
    prepare_toolchains,
)


def setup_cmd(
    ctx: typer.Context,
    compiler: _COMPILER = None,
    ensure: bool = typer.Option(False, "--ensure"),
):
    """Check the selected compiler and optionally fetch a verified SDK."""
    spec = load_repo_spec()
    choice = compiler or spec.default_compiler
    if choice not in COMPILER_ALIASES:
        raise ValueError(f"Unknown compiler {choice!r}")
    name = COMPILER_ALIASES[choice]
    root = get_toolchain_root(spec.tool_env_overrides.get("toolchain_root", ()))
    if ensure:
        root = prepare_toolchains(name, root=root).root
    else:
        check_toolchain(name, root)
    ctx.obj.info(f"Validated {name}", toolchain_root=str(root))
