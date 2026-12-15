"""Turn file stats into a city layout and a viewer page (or raw JSON).

Layout is fully deterministic: same repo, same city. Districts are folders
(the top level by default, deeper with ``district_depth``), sorted by total
size with ties broken by name; inside a district, buildings are sorted by
size and packed onto a grid, largest first.

The data carries the analyzer's insights through to the viewer: per-building
language, complexity, churn, imports, resolved dependencies and a hotspot
score, per-district aggregates, repo-wide totals and superlatives, and the
top-level dependency ``edges`` list.
"""

from __future__ import annotations

import html
import json
import math
import os
import re
from datetime import datetime, timezone

from .analyze import FileStat, hotspot_scores, recency_days

# Recency buckets: (max days, color, label). Colors go warm -> cool.
RECENCY_BUCKETS = [
    (7, 0xFFB020, "changed in the last week"),
    (30, 0xFF7A1A, "changed in the last month"),
    (90, 0x2EC4B6, "changed in the last 3 months"),
    (365, 0x3B82F6, "changed in the last year"),
    (float("inf"), 0x64748B, "untouched for over a year"),
]

FOOTPRINT_MIN, FOOTPRINT_MAX = 1.0, 6.0
HEIGHT_MIN, HEIGHT_MAX = 1.0, 42.0  # tall enough for a real skyline
GAP = 1.2  # street width between buildings


def _scale(value: int, lo: int, hi: int, out_lo: float, out_hi: float) -> float:
    """Log scale so one giant file doesn't flatten the whole skyline."""
    if hi <= lo:
        return out_lo
    frac = math.log1p(max(0, value - lo)) / math.log1p(hi - lo)
    return out_lo + frac * (out_hi - out_lo)


def _height_scale(value: int, max_value: int, mode: str) -> float:
    """Map lines of code to building height.

    sqrt (the default) spreads the skyline out: small files stay low and
    the biggest files become unmistakable towers, instead of everything
    clustering in the middle the way a log scale does. log keeps the old
    compressed look; linear makes height directly proportional to lines.
    """
    if max_value <= 1:
        return HEIGHT_MIN
    if mode == "sqrt":
        frac = math.sqrt(value) / math.sqrt(max_value)
    elif mode == "linear":
        frac = value / max_value
    else:  # "log"
        frac = math.log1p(max(0, value - 1)) / math.log1p(max_value - 1)
    return HEIGHT_MIN + frac * (HEIGHT_MAX - HEIGHT_MIN)


def _color_for(days: int | None) -> int:
    if days is None:
        return RECENCY_BUCKETS[-1][1]
    for max_days, color, _ in RECENCY_BUCKETS:
        if days <= max_days:
            return color
    return RECENCY_BUCKETS[-1][1]


def _label_for(days: int | None) -> str:
    if days is None:
        return "no history"
    for max_days, _, label in RECENCY_BUCKETS:
        if days <= max_days:
            return label
    return RECENCY_BUCKETS[-1][2]


def _empty_repo() -> dict:
    return {
        "files": 0, "lines": 0, "districts": 0, "avg_lines": 0.0,
        "tallest": None, "most_recent": None,
        "languages": [], "total_complexity": 0, "todos": 0,
        "test_files": 0, "test_lines": 0, "dependency_edges": 0,
        "hotspots": [], "most_complex": None, "most_changed": None,
    }


def _language_lines(files: list[FileStat]) -> dict:
    """Language -> lines, ordered by lines descending, then name."""
    totals: dict[str, int] = {}
    for stat in files:
        totals[stat.language] = totals.get(stat.language, 0) + stat.lines
    return dict(sorted(totals.items(), key=lambda kv: (-kv[1], kv[0])))


def build_city(stats: list[FileStat], height_scale: str = "sqrt",
               district_depth: int = 1) -> dict:
    """Build the city data structure from analyzed file stats.

    ``district_depth`` is how many path components name a district: 1 (the
    default) is the top-level folder, 2 splits ``src/pkg`` from ``src/web``,
    and so on. Files shallower than the depth keep the folder they live in;
    root files are always the ``"."`` district.

    Hotspot scores, dependents and edges are recomputed from the stats as
    given, so callers that clear git history (``--no-git``) or hand in their
    own FileStats still get consistent data. A district's hotspot is the
    maximum building hotspot in it -- one dangerous tower makes the
    neighborhood worth a look, which a mean would wash out.
    """
    if district_depth < 1:
        raise ValueError("district depth must be >= 1")
    if not stats:
        return {"repo": _empty_repo(), "districts": [], "buildings": [],
                "edges": []}
    now = datetime.now(timezone.utc)
    scores = hotspot_scores(stats)
    ages = {id(s): recency_days(s, now=now) for s in stats}
    # Edges only to files in this city, never to oneself, deduped.
    known = {s.path for s in stats}
    dependencies = {
        id(s): sorted({d for d in s.dependencies
                       if d in known and d != s.path})
        for s in stats
    }
    dependents = {path: 0 for path in known}
    edges = []
    for stat in stats:
        for target in dependencies[id(stat)]:
            dependents[target] += 1
            edges.append({"source": stat.path, "target": target})
    edges.sort(key=lambda e: (e["source"], e["target"]))

    max_lines = max(s.lines for s in stats)
    districts: dict[str, list[FileStat]] = {}
    for stat in stats:
        districts.setdefault(stat.district_at(district_depth), []).append(stat)
    # Districts largest-first (ties by name); files inside largest-first.
    ordered = sorted(districts.items(),
                     key=lambda kv: (-sum(s.lines for s in kv[1]), kv[0]))

    buildings: list[dict] = []
    district_meta: list[dict] = []
    cursor_x = 0.0
    for name, files in ordered:
        files.sort(key=lambda s: (-s.lines, s.path))
        cols = max(1, math.ceil(math.sqrt(len(files))))
        # District footprint: grid of its largest footprint + streets.
        cell = FOOTPRINT_MAX + GAP
        width = cols * cell
        depth = math.ceil(len(files) / cols) * cell
        district_lines = sum(s.lines for s in files)
        district_meta.append({
            "name": name, "x": cursor_x, "z": 0.0,
            "width": width, "depth": depth, "files": len(files),
            "lines": district_lines,
            "complexity": sum(s.complexity for s in files),
            "commits": sum(s.commits for s in files),
            "churn": sum(s.churn for s in files),
            "todos": sum(s.todos for s in files),
            "languages": _language_lines(files),
            "avg_lines": round(district_lines / len(files), 1),
            # Max, not mean: see the docstring.
            "hotspot": max(scores[id(s)] for s in files),
            "tallest": files[0].path,  # files are largest-first, ties by path
        })
        for i, stat in enumerate(files):
            col, row = i % cols, i // cols
            footprint = _scale(stat.lines, 1, max_lines,
                               FOOTPRINT_MIN, FOOTPRINT_MAX)
            height = _height_scale(stat.lines, max_lines, height_scale)
            days = ages[id(stat)]
            buildings.append({
                "path": stat.path, "district": name,
                "x": cursor_x + col * cell, "z": row * cell,
                "w": round(footprint, 2), "d": round(footprint, 2),
                "h": round(height, 2),
                "lines": stat.lines, "commits": stat.commits,
                "last_commit": stat.last_commit,
                "color": "#%06x" % _color_for(days),
                "recency": _label_for(days),
                "language": stat.language,
                "extension": stat.extension,
                "size_bytes": stat.size_bytes,
                "blank_lines": stat.blank_lines,
                "comment_lines": stat.comment_lines,
                "complexity": stat.complexity,
                "functions": stat.functions,
                "classes": stat.classes,
                "todos": stat.todos,
                "imports": list(stat.imports),
                "dependencies": dependencies[id(stat)],
                "dependents": dependents[stat.path],
                "authors": stat.authors,
                "additions": stat.additions,
                "deletions": stat.deletions,
                "churn": stat.churn,
                "age_days": days,
                "hotspot": scores[id(stat)],
                "is_test": stat.is_test,
            })
        cursor_x += width + 8.0  # avenue between districts

    by_size = sorted(stats, key=lambda s: (-s.lines, s.path))
    tallest = by_size[0]
    dated = [s for s in stats if ages[id(s)] is not None]
    most_recent = (min(dated, key=lambda s: (ages[id(s)], s.path))
                   if dated else None)
    # No positive signal, no superlative: a docs-only tree has no "most
    # complex" file, and a tree without git has no "most changed" one.
    complex_files = [s for s in stats if s.complexity > 0]
    most_complex = (sorted(complex_files,
                           key=lambda s: (-s.complexity, s.path))[0]
                    if complex_files else None)
    changed = [s for s in stats if s.commits > 0 or s.churn > 0]
    most_changed = (sorted(changed,
                           key=lambda s: (-s.commits, -s.churn, s.path))[0]
                    if changed else None)
    language_files: dict[str, int] = {}
    for stat in stats:
        language_files[stat.language] = language_files.get(stat.language, 0) + 1
    languages = [
        {"name": name, "files": language_files[name], "lines": lines}
        for name, lines in _language_lines(stats).items()
    ]
    hotspots = [
        {"path": s.path, "hotspot": scores[id(s)], "lines": s.lines,
         "commits": s.commits, "complexity": s.complexity}
        for s in sorted(stats, key=lambda s: (-scores[id(s)], s.path))[:5]
    ]
    tests = [s for s in stats if s.is_test]
    return {
        "repo": {
            "files": len(stats),
            "lines": sum(s.lines for s in stats),
            "districts": len(district_meta),
            "avg_lines": round(sum(s.lines for s in stats) / len(stats), 1),
            "tallest": {"path": tallest.path, "lines": tallest.lines},
            "most_recent": (
                {"path": most_recent.path,
                 "last_commit": most_recent.last_commit}
                if most_recent else None
            ),
            "languages": languages,
            "total_complexity": sum(s.complexity for s in stats),
            "todos": sum(s.todos for s in stats),
            "test_files": len(tests),
            "test_lines": sum(s.lines for s in tests),
            "dependency_edges": len(edges),
            "hotspots": hotspots,
            "most_complex": (
                {"path": most_complex.path,
                 "complexity": most_complex.complexity}
                if most_complex else None
            ),
            "most_changed": (
                {"path": most_changed.path, "commits": most_changed.commits,
                 "churn": most_changed.churn}
                if most_changed else None
            ),
        },
        "districts": district_meta,
        "buildings": buildings,
        "edges": edges,
    }


def _viewer_template() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "viewer.html"), encoding="utf-8") as fh:
        return fh.read()


def render_html(city: dict, title: str = "repocity") -> str:
    """Fill the viewer template with the city data.

    The title is HTML-escaped and the JSON payload has every ``</`` escaped
    as ``<\\/`` (valid JSON, same string), so a path or title containing
    ``</script>`` cannot break out of the viewer's script tag. Substitution
    is a single pass, so placeholder-looking text inside the data or title
    is left alone.
    """
    template = _viewer_template()
    payload = json.dumps(city, ensure_ascii=False)
    payload = (payload.replace("</", "<\\/")
               .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))
    safe_title = html.escape(title, quote=True)
    return re.sub(
        r"__CITY_DATA__|__TITLE__",
        lambda m: payload if m.group(0) == "__CITY_DATA__" else safe_title,
        template,
    )


def render_json(city: dict) -> str:
    return json.dumps(city, indent=2, ensure_ascii=False)
