"""Rich text events and one machine-readable JSON result per invocation."""

import json
import os
import shlex
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from enum import Enum
from typing import NamedTuple

from rich.console import Console
from rich.table import Table


class OutputFormat(str, Enum):
    text = "text"
    json = "json"


class CommandFailure(RuntimeError):
    def __init__(self, command, code):
        super().__init__(f"Command failed ({code}): {shlex.join(map(str, command))}")
        self.code = code


class _CommandResult(NamedTuple):
    exited: int
    stdout: str
    stderr: str


def _forward(stream, terminal):
    lines = []
    for line in stream:
        terminal.write(line)
        terminal.flush()
        lines.append(line)
    return "".join(lines)


class Output:
    def __init__(self, fmt=OutputFormat.text):
        self.fmt, self.events, self.started = fmt, [], time.monotonic()
        self.console = Console()

    def emit(self, level, message, **data):
        self.events.append({"level": level, "message": message, "data": data})
        if self.fmt == OutputFormat.text:
            self.console.print(f"{level.upper()}: {message}", markup=False)

    def info(self, message, **data):
        self.emit("info", message, **data)

    def warning(self, message, **data):
        self.emit("warning", message, **data)

    def table(self, title, columns, rows):
        self.emit("table", title, columns=columns, rows=rows)
        if self.fmt == OutputFormat.text:
            table = Table(*columns, title=title)
            for row in rows:
                table.add_row(*map(str, row))
            self.console.print(table)

    def run_command(self, command, *, cwd=None, env=None):
        from .utils import PROJECT_ROOT

        command = list(map(str, command))
        self.info(shlex.join(command))
        with subprocess.Popen(
            command,
            cwd=str(cwd or PROJECT_ROOT),
            env={**os.environ, **(env or {})},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
        ) as process:
            if self.fmt == OutputFormat.json:
                stdout, stderr = process.communicate()
            else:
                with ThreadPoolExecutor(max_workers=2) as executor:
                    stdout_reader = executor.submit(
                        _forward, process.stdout, sys.stdout
                    )
                    stderr_reader = executor.submit(
                        _forward, process.stderr, sys.stderr
                    )
                    stdout, stderr = stdout_reader.result(), stderr_reader.result()
            result = _CommandResult(process.wait(), stdout, stderr)
        self.emit(
            "command",
            shlex.join(command),
            exit_code=result.exited,
            stdout=result.stdout,
            stderr=result.stderr,
        )
        if result.exited:
            raise CommandFailure(command, result.exited)
        return result

    def finish(self, exit_code=0):
        if self.fmt == OutputFormat.json:
            print(
                json.dumps(
                    {
                        "success": exit_code == 0,
                        "exit_code": exit_code,
                        "elapsed_seconds": round(time.monotonic() - self.started, 3),
                        "events": self.events,
                    }
                )
            )
        return exit_code
