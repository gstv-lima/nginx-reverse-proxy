"""Terminal output helpers: colours, tables and prompts."""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence

from .errors import AbortError, ValidationError

_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def _c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def bold(text: str) -> str:
    return _c("1", text)


def dim(text: str) -> str:
    return _c("2", text)


def green(text: str) -> str:
    return _c("32", text)


def yellow(text: str) -> str:
    return _c("33", text)


def red(text: str) -> str:
    return _c("31", text)


def cyan(text: str) -> str:
    return _c("36", text)


def info(message: str) -> None:
    print(message)


def step(message: str) -> None:
    print(f"  {dim('->')} {message}")


def ok(message: str) -> None:
    print(f"  {green('ok')}   {message}")


def warn(message: str) -> None:
    print(f"  {yellow('warn')} {message}")


def error(message: str) -> None:
    print(f"{red('error')}: {message}", file=sys.stderr)


def table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> None:
    if not rows:
        return
    columns = len(headers)
    widths = [len(str(h)) for h in headers]
    for row in rows:
        for i in range(columns):
            widths[i] = max(widths[i], len(str(row[i])))
    line = "  ".join(str(h).upper().ljust(widths[i]) for i, h in enumerate(headers))
    print(bold(line.rstrip()))
    for row in rows:
        print("  ".join(str(row[i]).ljust(widths[i]) for i in range(columns)).rstrip())


def ask(
    prompt: str,
    default: str | None = None,
    validator=None,
    choices: Sequence[str] | None = None,
) -> str:
    """Prompt until the answer is valid. Re-asks instead of aborting on error."""
    if not sys.stdin.isatty():
        raise ValidationError(
            f"'{prompt}' is required and the session is not interactive; "
            "pass it as a command-line option"
        )
    suffix = f" [{default}]" if default else ""
    if choices:
        suffix = f" ({'/'.join(choices)})" + suffix
    while True:
        try:
            answer = input(f"{prompt}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            raise AbortError("aborted") from None
        if not answer:
            if default is None:
                continue
            answer = default
        if not answer:  # an empty default means "optional, skipped"
            return ""
        if choices and answer.lower() not in choices:
            error(f"choose one of: {', '.join(choices)}")
            continue
        if validator is None:
            return answer
        try:
            return validator(answer)
        except ValidationError as exc:
            error(str(exc))


def confirm(prompt: str, default: bool = True) -> bool:
    if not sys.stdin.isatty():
        return default
    suffix = "Y/n" if default else "y/N"
    while True:
        try:
            answer = input(f"{prompt} [{suffix}]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            raise AbortError("aborted") from None
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
