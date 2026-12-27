"""Write, or check, the help texts that mm-cli embeds.

    python native/tools/cli_surface.py            # rewrite crates/mm-cli/src/surface.json
    python native/tools/cli_surface.py --check    # exit 1 when the file is out of date

One entry per command: its path, the usage pieces, the help and epilog texts as Click cleans them,
the option rows, and the names of its subcommands. ``help.rs`` lays them out as Click does.
"""

from __future__ import annotations

import inspect
import json
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]
OUT = ROOT / "native/crates/mm-cli/src/surface.json"
sys.path.insert(0, str(ROOT / "packages/memtomem/src"))

import click  # noqa: E402

from memtomem.cli import cli  # noqa: E402


def clean(text: str | None) -> str:
    return inspect.cleandoc(text) if text else ""


def entries(command: click.Command, path: list[str], parent: click.Context | None) -> list[dict]:
    ctx = click.Context(command, info_name=path[-1] if path else "mm", parent=parent, **(command.context_settings or {}))
    if command.deprecated or any(a.help for a in command.get_params(ctx) if isinstance(a, click.Argument)):
        raise SystemExit(f"{path}: help.rs lays out no deprecated command and no argument help")
    rows = [
        p.get_help_record(ctx) for p in command.get_params(ctx) if not isinstance(p, click.Argument)
    ]
    entry = {
        "path": " ".join(path),
        "usage": command.collect_usage_pieces(ctx),
        "help": clean(command.help).partition("\f")[0],
        "summary": clean(command.short_help) or None,
        "hidden": command.hidden,
        "options": [row for row in rows if row],
        "epilog": clean(command.epilog),
        "commands": None,
    }
    out = [entry]
    if isinstance(command, click.Group):
        names = command.list_commands(ctx)
        entry["commands"] = names
        for name in names:
            out += entries(command.get_command(ctx, name), [*path, name], ctx)
    return out


def main() -> int:
    lines = [json.dumps(e, ensure_ascii=False, separators=(",", ":")) for e in entries(cli, [], None)]
    text = "[\n" + ",\n".join(lines) + "\n]\n"
    if "--check" in sys.argv[1:]:
        if OUT.read_text(encoding="utf-8") == text:
            return 0
        print(f"{OUT} is out of date: run native/tools/cli_surface.py", file=sys.stderr)
        return 1
    OUT.write_text(text, encoding="utf-8")
    print(f"{len(lines)} commands, {len(text.encode())} bytes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
