"""Console output utilities."""

from __future__ import annotations

from rich.console import Console

console = Console()

_last_error: str | None = None


def route_to_stderr() -> None:
    """Redirect all console output to stderr.

    Used by ACP mode: stdout must carry only the JSON-RPC stream, so every
    info()/error() line is routed to stderr instead. The shared ``console``
    object is flipped in place rather than rebound: several modules bind the
    object itself at import time (``from vibepod.utils.console import
    console``), and a rebound module global would never reach those.
    """
    console.stderr = True


def visible(text: str, *, multiline: bool = True) -> str:
    """Return *text* with every character a terminal would not show as itself escaped.

    Escape sequences could erase or rewrite the lines around them, and a lone
    carriage return or a Unicode line separator ends a YAML line where the
    terminal shows none, so they are written out (``\\x1b``, ``\\u2028``).
    With *multiline* false, newlines and tabs are written out too: for a key
    name or a path, which must stay on its line. Escape the result for Rich
    markup before printing it with markup on.
    """
    shown: list[str] = []
    for index, char in enumerate(text):
        if (multiline and char in "\n\t") or char.isprintable():
            shown.append(char)
        elif multiline and char == "\r" and text[index + 1 : index + 2] == "\n":
            continue
        elif ord(char) < 0x100:
            shown.append(f"\\x{ord(char):02x}")
        elif ord(char) < 0x10000:
            shown.append(f"\\u{ord(char):04x}")
        else:
            shown.append(f"\\U{ord(char):08x}")
    return "".join(shown)


def info(message: str) -> None:
    console.print(f"[cyan]{message}[/cyan]")


def success(message: str) -> None:
    console.print(f"[green]{message}[/green]")


def warning(message: str) -> None:
    console.print(f"[yellow]{message}[/yellow]")


def error(message: str) -> None:
    global _last_error
    _last_error = message
    console.print(f"[red]{message}[/red]")


def last_error() -> str | None:
    """Return the most recent error() message, if any.

    ACP mode reports a pre-launch abort to the editor as a JSON-RPC error at
    exit; the abort sites only know how to print, so this is where the text
    comes from.
    """
    return _last_error
