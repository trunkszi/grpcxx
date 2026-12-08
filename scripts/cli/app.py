"""Register commands and pass one output sink through each invocation."""

from typing import Annotated

import typer

from .output import Output, OutputFormat

app = typer.Typer(
    no_args_is_help=False, context_settings={"help_option_names": ["-h", "--help"]}
)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    fmt: Annotated[OutputFormat, typer.Option("--format", "-f")] = OutputFormat.text,
    version: Annotated[bool, typer.Option("--version", "-V")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
):
    """Configure, build, test and audit C++ projects."""
    out = ctx.obj if isinstance(ctx.obj, Output) else Output(fmt)
    out.verbose = verbose
    ctx.obj = out
    if version:
        out.info("do-cli 0.1.0")
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        raise ValueError(
            "Choose a command, or select a build target with -t, --list, or --all"
        )


_registered = False


def register():
    global _registered
    if _registered:
        return
    from .cmd_bench import bench_cmd
    from .cmd_build import build_cmd
    from .cmd_coverage import coverage_cmd
    from .cmd_docs import docs_cmd
    from .cmd_format import format_cmd
    from .cmd_setup import setup_cmd
    from .cmd_test import test_cmd
    from .cmd_tidy import tidy_cmd
    from .cmd_verify import verify_cmd

    for name, command in {
        "bench": bench_cmd,
        "build": build_cmd,
        "coverage": coverage_cmd,
        "docs": docs_cmd,
        "format": format_cmd,
        "setup": setup_cmd,
        "test": test_cmd,
        "tidy": tidy_cmd,
        "verify": verify_cmd,
    }.items():
        app.command(name)(command)
    _registered = True
