"""Run the shared CLI and keep machine output to a single JSON result."""

import io
import sys
from contextlib import redirect_stdout

from typer.core import TyperGroup
from typer.main import get_command

from .app import app, register
from .output import CommandFailure, Output, OutputFormat


def _global_options(args):
    index = 0
    machine = False
    while index < len(args):
        option = args[index]
        if option in ("--format", "-f") and index + 1 < len(args):
            machine = args[index + 1] == "json"
            index += 2
        elif option.startswith("--format="):
            machine = option == "--format=json"
            index += 1
        elif option in ("--verbose", "-v"):
            index += 1
        else:
            break
    return index, machine


def run() -> int:
    register()
    command = get_command(app)
    args = sys.argv[1:]
    index, machine = _global_options(args)
    if (
        index < len(args)
        and args[index].startswith("-")
        and args[index] not in ("-h", "--help", "-V", "--version")
    ):
        args.insert(index, "build")
    out = Output(OutputFormat.json if machine else OutputFormat.text)
    stream = io.StringIO() if machine else sys.stdout
    code = 0
    with redirect_stdout(stream):
        try:
            assert isinstance(command, TyperGroup)
            result = command.main(
                args=args, prog_name="do", standalone_mode=False, obj=out
            )
            if isinstance(result, int):
                code = result
        except KeyboardInterrupt:
            out.emit("error", "Interrupted")
            code = 130
        except Exception as exc:  # noqa: BLE001 - CLI must emit one error envelope.
            out.emit("error", str(exc))
            code = exc.code if isinstance(exc, CommandFailure) and exc.code > 0 else 1
    if machine and stream.getvalue():
        out.info(stream.getvalue().rstrip())
    return out.finish(code)


if __name__ == "__main__":
    sys.exit(run())
