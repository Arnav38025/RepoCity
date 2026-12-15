"""Command line interface: repocity <path> [-o output] [--json]."""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__
from .analyze import analyze
from .render import build_city, render_html, render_json


def _positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(
            f"must be >= 1, got {number}")
    return number


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="repocity",
        description="Turn a codebase into an explorable 3D city. "
                    "No API keys, no accounts -- reads a local checkout.",
    )
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {__version__}",
                        help="Show the repocity version and exit")
    parser.add_argument("path", help="Path to a local repository checkout")
    parser.add_argument("-o", "--output", default=None,
                        help="Output file (default: city.html, or city.json with --json)")
    parser.add_argument("--json", action="store_true",
                        help="Emit raw city data as JSON instead of the HTML viewer")
    parser.add_argument("--max-files", type=int, default=2000,
                        help="Only include the N largest files (default: 2000)")
    parser.add_argument("--height-scale", choices=["log", "sqrt", "linear"],
                        default="sqrt",
                        help="How building height maps to lines of code "
                             "(default: sqrt -- a dramatic skyline)")
    parser.add_argument("--title", default=None,
                        help="Title shown in the HTML viewer "
                             "(default: the scanned directory's name)")
    parser.add_argument("--district-depth", type=_positive_int, default=1,
                        help="Path components that name a district: 1 is the "
                             "top-level folder, 2 splits src/pkg from src/web "
                             "(default: 1)")
    parser.add_argument("--include-hidden", action="store_true",
                        help="Include dotfiles and dot-directories")
    parser.add_argument("--no-git", action="store_true",
                        help="Ignore git history; use file modification times")
    parser.add_argument("--exclude", action="append", default=[],
                        help="Skip paths matching GLOB (repeatable)")
    args = parser.parse_args(argv)

    if not os.path.isdir(args.path):
        print(f"repocity: not a directory: {args.path}", file=sys.stderr)
        return 2

    stats = analyze(args.path, max_files=args.max_files,
                    include_hidden=args.include_hidden,
                    extra_excludes=tuple(args.exclude))
    if args.no_git:
        for stat in stats:
            stat.commits, stat.last_commit = 0, None
            stat.authors, stat.additions, stat.deletions = 0, 0, 0
    city = build_city(stats, height_scale=args.height_scale,
                      district_depth=args.district_depth)
    output = args.output or ("city.json" if args.json else "city.html")
    title = args.title or os.path.basename(os.path.abspath(args.path)) \
        or "repocity"
    text = render_json(city) if args.json else render_html(city, title=title)
    with open(output, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"repocity: {city['repo']['files']} files, "
          f"{city['repo']['lines']} lines, "
          f"{city['repo']['districts']} districts -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
