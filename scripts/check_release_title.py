#!/usr/bin/env python3
"""Validate Compact Guard release titles."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PLUGIN_NAME = "Compact Guard"
TITLE_RE = re.compile(
    r"^(Compact Guard) v(\d+\.\d+\.\d+) \u2014 \S.*[^.\s]$"
)


def check_title(
    title: str,
    tag: str | None = None,
    plugin_json: str | None = None,
) -> str | None:
    """Return None when valid, otherwise a one-line failure reason."""
    match = TITLE_RE.fullmatch(title)
    if match is None:
        return _title_format_reason(title)

    version = match.group(2)
    if tag is not None:
        tag_version = tag[1:] if tag.startswith("v") else tag
        if version != tag_version:
            return (
                f"title version {version} does not match tag version {tag_version}"
            )

    if plugin_json is not None:
        try:
            data = json.loads(Path(plugin_json).read_text(encoding="utf-8"))
            plugin_version = str(data["version"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            detail = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            return f"cannot read plugin.json version from {plugin_json}: {detail}"
        if version != plugin_version:
            return (
                f"title version {version} does not match plugin.json "
                f"version {plugin_version}"
            )

    return None


def _title_format_reason(title: str) -> str:
    prefix = f"{PLUGIN_NAME} v"
    em_dash = " \u2014 "
    if not title.startswith(PLUGIN_NAME):
        return f"title must start with plugin name '{PLUGIN_NAME}'"
    if not re.match(r"^" + re.escape(PLUGIN_NAME) + r" v\d+\.\d+\.\d+ ", title):
        return (
            f"title must be '{PLUGIN_NAME} v<major>.<minor>.<patch> "
            "\u2014 <Theme>'"
        )
    if em_dash not in title:
        return "title must separate version and theme with an em dash (U+2014)"
    theme = title.split(em_dash, 1)[1]
    if not theme.strip():
        return "title must include a theme after the em dash"
    if theme.endswith(".") or theme[-1].isspace():
        return "title theme must not end with a period or whitespace"
    return (
        "title must match 'Compact Guard vX.Y.Z \u2014 Theme' with at least "
        "two theme characters and no trailing period"
    )


def _reconfigure_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8")
            except (OSError, ValueError):
                pass


def main(argv: list[str] | None = None) -> int:
    _reconfigure_utf8()
    parser = argparse.ArgumentParser(
        description="Validate a Compact Guard release title."
    )
    parser.add_argument("--title", required=True, help="Release title to validate")
    parser.add_argument(
        "--tag",
        help="Release tag; title version must match tag without leading v",
    )
    parser.add_argument(
        "--plugin-json",
        help="Path to plugin.json; title version must match its version",
    )
    args = parser.parse_args(argv)

    reason = check_title(args.title, tag=args.tag, plugin_json=args.plugin_json)
    if reason is not None:
        print(reason, file=sys.stderr)
        return 1
    print(f"Release title valid: {args.title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
