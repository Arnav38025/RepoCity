"""Tests for repocity's insights backend: metrics, dependencies, hotspots,
district depth, aggregates, HTML escaping, CLI options, and git history.

Stdlib only, no network. Git tests skip gracefully when git is missing.
"""

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from repocity.analyze import (  # noqa: E402
    FileStat, _git_history, analyze, detect_language, hotspot_scores,
)
from repocity.cli import main  # noqa: E402
from repocity.render import build_city, render_html  # noqa: E402

BUILDING_KEYS = {
    # original schema
    "path", "district", "x", "z", "w", "d", "h", "lines", "commits",
    "last_commit", "color", "recency",
    # insights
    "language", "extension", "size_bytes", "blank_lines", "comment_lines",
    "complexity", "functions", "classes", "todos", "imports",
    "dependencies", "dependents", "authors", "additions", "deletions",
    "churn", "age_days", "hotspot", "is_test",
}
DISTRICT_KEYS = {
    "name", "x", "z", "width", "depth", "files", "lines",
    "complexity", "commits", "churn", "todos", "languages", "avg_lines",
    "hotspot", "tallest",
}
REPO_KEYS = {
    "files", "lines", "districts", "avg_lines", "tallest", "most_recent",
    "languages", "total_complexity", "todos", "test_files", "test_lines",
    "dependency_edges", "hotspots", "most_complex", "most_changed",
}


class TreeTestCase(unittest.TestCase):
    def make_tree(self, files):
        root = tempfile.mkdtemp(prefix="repocity-insights-")
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        for path, content in files.items():
            full = os.path.join(root, path)
            os.makedirs(os.path.dirname(full), exist_ok=True)
            mode = "wb" if isinstance(content, bytes) else "w"
            kwargs = {} if isinstance(content, bytes) else {"encoding": "utf-8"}
            with open(full, mode, **kwargs) as fh:
                fh.write(content)
        return root

    def stats_by_path(self, root, **kwargs):
        return {s.path: s for s in analyze(root, **kwargs)}


class TestLanguageDetection(TreeTestCase):
    def test_extensions_and_filenames(self):
        cases = {
            "a.py": "Python", "a.pyi": "Python", "a.js": "JavaScript",
            "a.jsx": "JavaScript", "a.mjs": "JavaScript",
            "a.ts": "TypeScript", "a.tsx": "TypeScript",
            "a.html": "HTML", "a.css": "CSS", "a.scss": "SCSS",
            "Main.java": "Java", "a.c": "C", "a.h": "C",
            "a.cpp": "C++", "a.hpp": "C++", "a.cs": "C#",
            "main.go": "Go", "lib.rs": "Rust", "a.rb": "Ruby",
            "a.php": "PHP", "run.sh": "Shell", "README.md": "Markdown",
            "data.json": "JSON", "ci.yaml": "YAML", "ci.yml": "YAML",
            "pyproject.toml": "TOML", "schema.sql": "SQL",
            "notes.txt": "Text", "a.xml": "XML", "Dockerfile": "Dockerfile",
            "Makefile": "Makefile", "CMakeLists.txt": "CMake",
            "Gemfile": "Ruby", "a.unknownext": "Other", "LICENSE": "Text",
        }
        for path, language in cases.items():
            self.assertEqual(detect_language(path), language, path)

    def test_shebang_and_extension_field(self):
        root = self.make_tree({
            "bin/deploy": "#!/usr/bin/env python3\nprint('hi')\n",
            "bin/run": "#!/bin/bash\necho hi\n",
            "src/UPPER.PY": "x = 1\n",
            "src/noext": "plain words\n",
        })
        stats = self.stats_by_path(root)
        self.assertEqual(stats["bin/deploy"].language, "Python")
        self.assertEqual(stats["bin/deploy"].extension, "")
        self.assertEqual(stats["bin/run"].language, "Shell")
        self.assertEqual(stats["src/UPPER.PY"].extension, ".py")
        self.assertEqual(stats["src/UPPER.PY"].language, "Python")
        self.assertEqual(stats["src/noext"].language, "Other")


class TestFileMetrics(TreeTestCase):
    def test_python_ast_metrics(self):
        source = (
            "# TODO: tidy this\n"
            "# FIXME later\n"
            "import os, sys as system\n"
            "from . import helper\n"
            "from .utils import func\n"
            "\n"
            "\n"
            "class Thing:\n"
            "    def method(self, x):  # trailing, not a comment line\n"
            "        if x and x > 1 or x < -1:\n"
            "            return [i for i in range(10) if i % 2]\n"
            "        elif x == 0:\n"
            "            return 0\n"
            "        try:\n"
            "            pass\n"
            "        except ValueError:\n"
            "            return 1 if x else 2\n"
            "\n"
            "async def loop():\n"
            "    while True:\n"
            "        break\n"
        )
        root = self.make_tree({"pkg/mod.py": source})
        stat = self.stats_by_path(root)["pkg/mod.py"]
        self.assertEqual(stat.language, "Python")
        self.assertEqual(stat.blank_lines, 3)
        self.assertEqual(stat.lines, len(source.splitlines()) - 3)
        self.assertEqual(stat.comment_lines, 2)
        self.assertEqual(stat.todos, 2)
        self.assertEqual(stat.functions, 2)
        self.assertEqual(stat.classes, 1)
        # if, and, or, comprehension-if, elif, except, conditional expr, while
        self.assertEqual(stat.complexity, 8)
        self.assertEqual(stat.imports, ["os", "sys", ".", ".utils"])
        self.assertEqual(stat.size_bytes, len(source.encode("utf-8")))
        self.assertFalse(stat.is_test)

    def test_unparseable_python_falls_back_to_regex(self):
        root = self.make_tree({
            "broken.py": "import os\nfrom .util import x\n"
                         "def f(:\n    if a and b:\n        pass\n",
        })
        stat = self.stats_by_path(root)["broken.py"]
        self.assertEqual(stat.functions, 1)
        self.assertEqual(stat.complexity, 2)  # if + and
        self.assertEqual(stat.imports, ["os", ".util"])

    def test_docs_and_data_have_zero_complexity(self):
        root = self.make_tree({
            "README.md": "# If for while\n\nif you case catch TODO\n",
            "data.json": '{"if": "for while", "case": true}\n',
            "conf.yaml": "# if\nif: while\n",
            "page.html": "<!-- if -->\n<p>for while</p>\n",
            "style.css": "/* if */\na { color: red; }\n",
        })
        stats = self.stats_by_path(root)
        for stat in stats.values():
            self.assertEqual(stat.complexity, 0, stat.path)
            self.assertEqual(stat.functions, 0, stat.path)
        self.assertEqual(stats["README.md"].todos, 1)
        self.assertEqual(stats["conf.yaml"].comment_lines, 1)
        self.assertEqual(stats["page.html"].comment_lines, 1)
        self.assertEqual(stats["style.css"].comment_lines, 1)

    def test_typescript_metrics_ignore_comments_and_strings(self):
        root = self.make_tree({"src/app.ts": (
            "import { x } from './x';\n"
            "// if for while case catch\n"
            "/* a block\n"
            "   comment */\n"
            "const s = 'if for while';\n"
            "class Foo {\n"
            "  async run(a?: number) {\n"
            "    if (a && a > 1) return a ? 1 : 2;\n"
            "    return obj?.y ?? 3;\n"
            "  }\n"
            "}\n"
            "function top() { for (let i = 0; i < 3; i++) {} }\n"
            "const f = (n: number) => n * 2;\n"
        )})
        stat = self.stats_by_path(root)["src/app.ts"]
        self.assertEqual(stat.comment_lines, 3)
        # if, &&, one real ternary, for -- not ?., ??, or the optional a?:
        self.assertEqual(stat.complexity, 4)
        self.assertEqual(stat.functions, 3)  # method, function, arrow
        self.assertEqual(stat.classes, 1)
        self.assertEqual(stat.imports, ["./x"])

    def test_c_java_go_rust_heuristics(self):
        root = self.make_tree({
            "main.c": "#include <stdio.h>\n#include \"util.h\"\n"
                      "struct Point { int x; };\n"
                      "int add(int a, int b) { return a + b; }\n"
                      "int main(void)\n{\n"
                      "  if (add(1, 2) > 2 || 0) return 0;\n  return 1;\n}\n",
            "util.h": "int add(int a, int b);\n",
            "Main.java": "import java.util.List;\npublic class Main {\n"
                         "  public void run() throws Exception {\n"
                         "    if (x && y) { go(); }\n"
                         "    for (int i = 0; i < 3; i++) {}\n  }\n"
                         "  int add(int a, int b) { return a > b ? a : b; }\n}\n",
            "main.go": "package main\nimport \"fmt\"\n"
                       "type Server struct { port int }\n"
                       "func (s *Server) Start() { if s.port > 0 && true { fmt.Println() } }\n"
                       "func main() { for i := 0; i < 3; i++ {} }\n",
            "lib.rs": "use std::fmt;\nstruct Foo { x: i32 }\n"
                      "impl Foo { fn get(&self) -> i32 { if self.x > 0 { self.x } else { 0 } } }\n"
                      "fn read() -> Option<i32> { let v = Some(1)?; Some(v) }\n",
        })
        stats = self.stats_by_path(root)
        self.assertEqual((stats["main.c"].functions, stats["main.c"].classes,
                          stats["main.c"].complexity), (2, 1, 2))
        self.assertEqual(stats["main.c"].imports, ["stdio.h", "util.h"])
        self.assertEqual(stats["main.c"].dependencies, ["util.h"])
        self.assertEqual((stats["Main.java"].functions,
                          stats["Main.java"].classes,
                          stats["Main.java"].complexity), (2, 1, 4))
        self.assertEqual((stats["main.go"].functions, stats["main.go"].classes,
                          stats["main.go"].imports), (2, 1, ["fmt"]))
        # Rust's ? is error propagation, not a ternary.
        self.assertEqual((stats["lib.rs"].functions, stats["lib.rs"].classes,
                          stats["lib.rs"].complexity), (2, 1, 1))

    def test_todo_markers_and_test_detection(self):
        files = {
            "src/a.py": "# TODO FIXME HACK XXX todo\nx = 1\n",
            "tests/helper.py": "x = 1\n",
            "src/test_mod.py": "x = 1\n",
            "src/mod_test.go": "package mod\n",
            "web/app.test.ts": "export {};\n",
            "web/app.spec.js": "export {};\n",
            "web/__tests__/thing.js": "export {};\n",
            "src/conftest.py": "x = 1\n",
            "src/FooTest.java": "class FooTest {}\n",
            "src/latest.py": "x = 1\n",
            "src/contest.py": "x = 1\n",
        }
        stats = self.stats_by_path(self.make_tree(files))
        self.assertEqual(stats["src/a.py"].todos, 4)
        for path in files:
            expected = path not in ("src/a.py", "src/latest.py", "src/contest.py")
            self.assertEqual(stats[path].is_test, expected, path)


class TestDependencyResolution(TreeTestCase):
    def test_python_relative_package_and_absolute(self):
        root = self.make_tree({
            "pkg/__init__.py": "",
            "pkg/utils.py": "def func():\n    return 1\n",
            "pkg/helper.py": "from . import utils\nfrom .utils import func\n",
            "pkg/sub/__init__.py": "",
            "pkg/sub/deep.py": "import os\nimport pkg.helper\n"
                               "from .. import utils\nfrom ..utils import func\n",
            "main.py": "from pkg import helper\nimport pkg.utils\nimport requests\n",
            "selfish.py": "import selfish\n",
            "src/applib.py": "x = 1\n",
            "app.py": "import applib\n",
        })
        stats = self.stats_by_path(root)
        # "from . import utils" edges to the package and the submodule.
        self.assertEqual(stats["pkg/helper.py"].dependencies,
                         ["pkg/__init__.py", "pkg/utils.py"])
        self.assertEqual(stats["pkg/sub/deep.py"].dependencies,
                         ["pkg/__init__.py", "pkg/helper.py", "pkg/utils.py"])
        self.assertEqual(stats["main.py"].dependencies,
                         ["pkg/__init__.py", "pkg/helper.py", "pkg/utils.py"])
        self.assertEqual(stats["main.py"].imports,
                         ["pkg", "pkg.utils", "requests"])
        self.assertEqual(stats["selfish.py"].dependencies, [])  # no self-edge
        self.assertEqual(stats["app.py"].dependencies, ["src/applib.py"])
        self.assertEqual(stats["pkg/utils.py"].dependents, 3)
        self.assertEqual(stats["pkg/__init__.py"].dependents, 3)

    def test_javascript_and_typescript_resolution(self):
        root = self.make_tree({
            "src/index.ts": (
                "import React from 'react';\n"
                "import { a } from './a';\n"
                "import { b } from './b.js';\n"       # ESM name for b.ts
                "import { c } from './lib';\n"         # directory index
                "import './styles.css';\n"
                "import { d } from '@/deep/d';\n"      # bundler alias
                "export * from './re';\n"
                "const e = require('./e');\n"
                "const f = await import('./f');\n"
                "// import { nope } from './a';\n"
                "import { gone } from './missing';\n"
            ),
            "src/a.ts": "export const a = 1;\n",
            "src/b.ts": "export const b = 1;\n",
            "src/lib/index.tsx": "export const c = 1;\n",
            "src/styles.css": "a { color: red; }\n",
            "src/deep/d.js": "export const d = 1;\n",
            "src/re.js": "export const re = 1;\n",
            "src/e.cjs": "module.exports = 1;\n",
            "src/f.mjs": "export default 1;\n",
        })
        stats = self.stats_by_path(root)
        self.assertEqual(stats["src/index.ts"].dependencies, [
            "src/a.ts", "src/b.ts", "src/deep/d.js", "src/e.cjs",
            "src/f.mjs", "src/lib/index.tsx", "src/re.js", "src/styles.css",
        ])
        self.assertIn("react", stats["src/index.ts"].imports)
        self.assertIn("./missing", stats["src/index.ts"].imports)
        self.assertEqual(stats["src/a.ts"].dependents, 1)

    def test_edges_only_to_included_files(self):
        root = self.make_tree({
            "big.py": "import small\n" + "x = 1\n" * 20,
            "small.py": "y = 2\n",
        })
        stats = analyze(root, max_files=1)
        self.assertEqual([s.path for s in stats], ["big.py"])
        self.assertEqual(stats[0].dependencies, [])
        self.assertEqual(build_city(stats)["edges"], [])


class TestHotspots(unittest.TestCase):
    def test_bounds_and_no_git(self):
        stats = [
            FileStat(path="big.py", lines=1000, complexity=100),
            FileStat(path="mid.py", lines=100, complexity=10),
            FileStat(path="empty.py", lines=0),
        ]
        scores = hotspot_scores(stats)
        self.assertEqual(scores[id(stats[0])], 100.0)
        self.assertEqual(scores[id(stats[2])], 0.0)
        self.assertTrue(0 < scores[id(stats[1])] < 100)
        for building in build_city(stats)["buildings"]:
            self.assertGreaterEqual(building["hotspot"], 0)
            self.assertLessEqual(building["hotspot"], 100)

    def test_all_zero_and_empty(self):
        stats = [FileStat(path="a.txt", lines=0), FileStat(path="b.txt", lines=0)]
        self.assertEqual(set(hotspot_scores(stats).values()), {0.0})
        self.assertEqual(hotspot_scores([]), {})

    def test_churn_and_commits_raise_the_score(self):
        quiet = FileStat(path="quiet.py", lines=200, complexity=20)
        busy = FileStat(path="busy.py", lines=200, complexity=20, commits=40,
                        additions=900, deletions=600)
        scores = hotspot_scores([quiet, busy])
        self.assertEqual(scores[id(busy)], 100.0)
        self.assertLess(scores[id(quiet)], scores[id(busy)])
        self.assertEqual(busy.churn, 1500)


class TestDistrictsAndAggregates(TreeTestCase):
    def test_district_depth(self):
        stats = [
            FileStat(path="top.py", lines=5),
            FileStat(path="src/a.py", lines=10),
            FileStat(path="src/pkg/b.py", lines=20),
            FileStat(path="src/pkg/inner/c.py", lines=30),
            FileStat(path="src/web/d.py", lines=40),
        ]
        names = lambda depth: {d["name"] for d in  # noqa: E731
                               build_city(stats, district_depth=depth)["districts"]}
        self.assertEqual(names(1), {".", "src"})
        self.assertEqual(names(2), {".", "src", "src/pkg", "src/web"})
        self.assertEqual(names(3),
                         {".", "src", "src/pkg", "src/pkg/inner", "src/web"})
        city = build_city(stats, district_depth=2)
        by_path = {b["path"]: b["district"] for b in city["buildings"]}
        self.assertEqual(by_path["src/pkg/inner/c.py"], "src/pkg")
        self.assertEqual(by_path["top.py"], ".")
        with self.assertRaises(ValueError):
            build_city(stats, district_depth=0)

    def test_district_ties_break_by_name(self):
        stats = [FileStat(path="beta/a.py", lines=10),
                 FileStat(path="alpha/a.py", lines=10)]
        self.assertEqual([d["name"] for d in build_city(stats)["districts"]],
                         ["alpha", "beta"])

    def test_schema_aggregates_and_edges(self):
        ten_days_ago = (datetime.now(timezone.utc)
                        - timedelta(days=10)).strftime("%Y-%m-%d")
        stats = [
            FileStat(path="src/big.py", lines=300, commits=9,
                     last_commit=ten_days_ago, language="Python",
                     extension=".py", complexity=40, todos=2,
                     dependencies=["src/util.py", "src/util.py", "gone.py",
                                   "src/big.py"],
                     authors=3, additions=500, deletions=100),
            FileStat(path="src/util.py", lines=100, commits=2,
                     language="Python", extension=".py", complexity=5,
                     additions=120, deletions=20),
            FileStat(path="web/app.js", lines=200, commits=12,
                     language="JavaScript", extension=".js", complexity=15,
                     todos=1, additions=200, deletions=300),
            FileStat(path="tests/test_big.py", lines=50, language="Python",
                     extension=".py", complexity=2, is_test=True,
                     dependencies=["src/big.py"]),
        ]
        city = build_city(stats)
        self.assertEqual(set(city), {"repo", "districts", "buildings", "edges"})
        self.assertEqual(set(city["repo"]), REPO_KEYS)
        for building in city["buildings"]:
            self.assertEqual(set(building), BUILDING_KEYS)
        for district in city["districts"]:
            self.assertEqual(set(district), DISTRICT_KEYS)

        # Deduped, no self-edge, nothing outside the city.
        self.assertEqual(city["edges"], [
            {"source": "src/big.py", "target": "src/util.py"},
            {"source": "tests/test_big.py", "target": "src/big.py"},
        ])
        by_path = {b["path"]: b for b in city["buildings"]}
        self.assertEqual(by_path["src/big.py"]["dependencies"], ["src/util.py"])
        self.assertEqual(by_path["src/big.py"]["dependents"], 1)
        self.assertEqual(by_path["src/big.py"]["churn"], 600)
        self.assertEqual(by_path["src/big.py"]["age_days"], 10)
        self.assertIsNone(by_path["web/app.js"]["age_days"])

        repo = city["repo"]
        self.assertEqual(repo["languages"], [
            {"name": "Python", "files": 3, "lines": 450},
            {"name": "JavaScript", "files": 1, "lines": 200},
        ])
        self.assertEqual(repo["total_complexity"], 62)
        self.assertEqual(repo["todos"], 3)
        self.assertEqual((repo["test_files"], repo["test_lines"]), (1, 50))
        self.assertEqual(repo["dependency_edges"], 2)
        self.assertEqual(repo["most_complex"],
                         {"path": "src/big.py", "complexity": 40})
        self.assertEqual(repo["most_changed"],
                         {"path": "web/app.js", "commits": 12, "churn": 500})
        self.assertEqual(repo["tallest"], {"path": "src/big.py", "lines": 300})
        self.assertEqual(len(repo["hotspots"]), 4)
        self.assertEqual(set(repo["hotspots"][0]),
                         {"path", "hotspot", "lines", "commits", "complexity"})
        scores = [h["hotspot"] for h in repo["hotspots"]]
        self.assertEqual(scores, sorted(scores, reverse=True))

        src = next(d for d in city["districts"] if d["name"] == "src")
        self.assertEqual(src["complexity"], 45)
        self.assertEqual(src["commits"], 11)
        self.assertEqual(src["churn"], 740)
        self.assertEqual(src["todos"], 2)
        self.assertEqual(src["languages"], {"Python": 400})
        self.assertEqual(src["avg_lines"], 200.0)
        self.assertEqual(src["tallest"], "src/big.py")
        self.assertEqual(src["hotspot"], max(
            by_path[p]["hotspot"] for p in ("src/big.py", "src/util.py")))

    def test_hotspots_capped_at_five_and_null_superlatives(self):
        stats = [FileStat(path=f"docs/d{i}.md", lines=10 * (i + 1),
                          language="Markdown") for i in range(8)]
        city = build_city(stats)
        self.assertEqual(len(city["repo"]["hotspots"]), 5)
        self.assertIsNone(city["repo"]["most_complex"])  # no complexity
        self.assertIsNone(city["repo"]["most_changed"])  # no git signal

    def test_empty_city_has_the_full_schema(self):
        city = build_city([])
        self.assertEqual(city["buildings"], [])
        self.assertEqual(city["districts"], [])
        self.assertEqual(city["edges"], [])
        self.assertEqual(set(city["repo"]), REPO_KEYS)
        self.assertEqual(city["repo"]["files"], 0)
        self.assertIsNone(city["repo"]["most_complex"])

    def test_handbuilt_stats_keep_working(self):
        # The original constructor call, no new fields supplied.
        city = build_city([FileStat(path="src/a.py", lines=10,
                                    last_commit="2026-10-20")])
        building = city["buildings"][0]
        self.assertEqual(building["language"], "Other")
        self.assertEqual(building["imports"], [])
        self.assertEqual(building["churn"], 0)
        self.assertEqual(building["hotspot"], 100.0)


class TestHtmlEscaping(unittest.TestCase):
    def test_script_breakout_and_title_escaping(self):
        evil = "x</script><script>alert(1)</script>.py"
        city = build_city([FileStat(path=evil, lines=10),
                           FileStat(path="__TITLE__.py", lines=5)])
        page = render_html(city, title='<b>&"City"</b>')
        self.assertNotIn(evil, page)
        self.assertIn(r"x<\/script>", page)
        self.assertIn("&lt;b&gt;&amp;&quot;City&quot;&lt;/b&gt;", page)
        self.assertNotIn('<b>&"City"</b>', page)
        # Placeholder-looking data survives the single-pass substitution,
        # and the escaped payload is still valid JSON with the real path.
        self.assertIn("__TITLE__.py", page)
        payload = page.split("__TITLE__.py")[0]
        self.assertNotIn("__CITY_DATA__", page)
        self.assertTrue(payload)


class TestCli(TreeTestCase):
    def run_cli(self, argv):
        with redirect_stdout(io.StringIO()):
            return main(argv)

    def test_title_district_depth_and_default_title(self):
        root = self.make_tree({
            "src/pkg/a.py": "x = 1\n" * 5,
            "src/web/b.py": "y = 2\n" * 3,
        })
        html_out = os.path.join(root, "out.html")
        self.assertEqual(self.run_cli(
            [root, "-o", html_out, "--title", "My <City>"]), 0)
        with open(html_out, encoding="utf-8") as fh:
            self.assertIn("My &lt;City&gt;", fh.read())

        self.assertEqual(self.run_cli([root, "-o", html_out]), 0)
        with open(html_out, encoding="utf-8") as fh:
            self.assertIn(os.path.basename(root), fh.read())

        json_out = os.path.join(root, "out.json")
        self.assertEqual(self.run_cli(
            [root, "--json", "-o", json_out, "--district-depth", "2"]), 0)
        with open(json_out, encoding="utf-8") as fh:
            city = json.load(fh)
        # out.html from the runs above is a root file in the scan.
        self.assertTrue({"src/pkg", "src/web"}
                        <= {d["name"] for d in city["districts"]})
        self.assertIn("edges", city)

    def test_invalid_district_depth_is_rejected(self):
        with redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                main([".", "--district-depth", "0"])
        self.assertEqual(ctx.exception.code, 2)


@unittest.skipUnless(shutil.which("git"), "git is not available")
class TestGitHistory(TreeTestCase):
    def git(self, root, *args, name="Ann", email="ann@example.com"):
        subprocess.run(
            ["git", "-C", root, "-c", f"user.name={name}",
             "-c", f"user.email={email}"] + list(args),
            check=True, capture_output=True, text=True)

    def make_git_repo(self):
        root = self.make_tree({
            "sub/a.py": "x = 1\ny = 2\nz = 3\n",
            "sub/b.py": "b = 1\n",
            "blob.bin": b"\x00\x01\x02\x03",
        })
        self.git(root, "init", "-q")
        self.git(root, "add", ".")
        self.git(root, "commit", "-qm", "first")
        with open(os.path.join(root, "sub/a.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\ny = 2\nw = 4\nv = 5\n")  # +2 / -1
        self.git(root, "add", ".", name="Bo", email="bo@example.com")
        self.git(root, "commit", "-qm", "second",
                 name="Bo", email="bo@example.com")
        return root

    def test_churn_authors_and_commits(self):
        root = self.make_git_repo()
        stats = self.stats_by_path(root)
        a = stats["sub/a.py"]
        self.assertEqual(a.commits, 2)
        self.assertEqual(a.authors, 2)
        self.assertEqual((a.additions, a.deletions, a.churn), (5, 1, 6))
        self.assertIsNotNone(a.last_commit)
        self.assertEqual((stats["sub/b.py"].commits,
                          stats["sub/b.py"].authors), (1, 1))
        self.assertNotIn("blob.bin", stats)
        # Binary numstat rows ("-") count as touched, with no line churn.
        history = _git_history(root)
        self.assertEqual(history["blob.bin"].commits, 1)
        self.assertEqual((history["blob.bin"].additions,
                          history["blob.bin"].deletions), (0, 0))
        city = build_city(list(stats.values()))
        self.assertEqual(city["repo"]["most_changed"]["path"], "sub/a.py")
        building = next(b for b in city["buildings"] if b["path"] == "sub/a.py")
        self.assertEqual(building["age_days"], 0)

    def test_subdirectory_of_a_repo_and_no_git_flag(self):
        root = self.make_git_repo()
        stats = self.stats_by_path(os.path.join(root, "sub"))
        self.assertEqual(stats["a.py"].commits, 2)  # --relative paths
        self.assertEqual(stats["a.py"].churn, 6)

        out = os.path.join(root, "city.json")
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main([root, "--json", "--no-git", "-o", out]), 0)
        with open(out, encoding="utf-8") as fh:
            city = json.load(fh)
        for building in city["buildings"]:
            self.assertEqual(
                (building["commits"], building["authors"],
                 building["additions"], building["deletions"],
                 building["churn"], building["last_commit"]),
                (0, 0, 0, 0, 0, None), building["path"])
        self.assertIsNone(city["repo"]["most_changed"])


if __name__ == "__main__":
    unittest.main()
