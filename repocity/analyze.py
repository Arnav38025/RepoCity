"""Analyze a local checkout into per-file stats.

Everything here runs locally. The only external program used is ``git`` itself
(``git log`` on the repo you point at) -- no network, no tokens, no API keys.
If the directory is not a git repo, or git is missing, recency falls back to
file modification times and commit counts are reported as 0.

Beyond line counts, each file gets lightweight, stdlib-only insights:
language detection, blank/comment lines, decision-point complexity,
function/class counts, TODO-style markers, raw imports, resolved local
dependencies, test detection, and (when git is available) churn and author
counts. The metrics are deliberately heuristics -- precise where the stdlib
allows it (Python is parsed with :mod:`ast`), regex-based elsewhere, and
always computed from a single read of the file.
"""

from __future__ import annotations

import ast
import fnmatch
import math
import os
import posixpath
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone

# Directories never walked, even with --include-hidden.
ALWAYS_SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv",
                    ".tox", "dist", "build", ".next", ".cache"}

# File patterns treated as generated/binary even when they look like text.
SKIP_GLOBS = (
    "*.min.js", "*.min.css", "*.map", "*.pyc", "*.pyo",
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "poetry.lock",
    "*.lock", "*.svg",
)

# Extensions that are almost always binary, even if they decode as text.
BINARY_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp3", ".mp4", ".wav", ".mov", ".avi", ".mkv",
    ".zip", ".tar", ".gz", ".7z", ".rar", ".pdf",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dat",
}

# --------------------------------------------------------------------------
# Language detection
# --------------------------------------------------------------------------

_EXTENSION_LANGUAGES = {
    ".py": "Python", ".pyi": "Python", ".pyw": "Python",
    ".js": "JavaScript", ".mjs": "JavaScript", ".cjs": "JavaScript",
    ".jsx": "JavaScript",
    ".ts": "TypeScript", ".mts": "TypeScript", ".cts": "TypeScript",
    ".tsx": "TypeScript",
    ".html": "HTML", ".htm": "HTML",
    ".css": "CSS", ".scss": "SCSS", ".sass": "Sass", ".less": "Less",
    ".java": "Java",
    ".c": "C", ".h": "C",
    ".cpp": "C++", ".cc": "C++", ".cxx": "C++", ".c++": "C++",
    ".hpp": "C++", ".hh": "C++", ".hxx": "C++",
    ".cs": "C#",
    ".go": "Go",
    ".rs": "Rust",
    ".rb": "Ruby", ".rake": "Ruby", ".gemspec": "Ruby",
    ".php": "PHP",
    ".sh": "Shell", ".bash": "Shell", ".zsh": "Shell", ".fish": "Shell",
    ".md": "Markdown", ".markdown": "Markdown", ".rst": "reStructuredText",
    ".json": "JSON", ".jsonc": "JSON", ".json5": "JSON",
    ".yaml": "YAML", ".yml": "YAML",
    ".toml": "TOML",
    ".sql": "SQL",
    ".txt": "Text", ".text": "Text",
    ".xml": "XML", ".xsl": "XML", ".plist": "XML",
    ".swift": "Swift",
    ".kt": "Kotlin", ".kts": "Kotlin",
    ".scala": "Scala", ".sc": "Scala",
    ".pl": "Perl", ".pm": "Perl",
    ".lua": "Lua",
    ".r": "R",
    ".jl": "Julia",
    ".ex": "Elixir", ".exs": "Elixir",
    ".erl": "Erlang", ".hrl": "Erlang",
    ".hs": "Haskell",
    ".ml": "OCaml", ".mli": "OCaml",
    ".clj": "Clojure", ".cljs": "Clojure",
    ".vue": "Vue", ".svelte": "Svelte",
    ".dart": "Dart",
    ".groovy": "Groovy", ".gradle": "Groovy",
    ".ini": "INI", ".cfg": "INI", ".conf": "INI",
    ".csv": "CSV", ".tsv": "CSV",
    ".tf": "Terraform", ".tfvars": "Terraform",
    ".proto": "Protocol Buffers",
    ".graphql": "GraphQL", ".gql": "GraphQL",
    ".prisma": "Prisma",
    ".dockerfile": "Dockerfile",
    ".mk": "Makefile",
    ".cmake": "CMake",
    ".vim": "Vim Script",
    ".el": "Emacs Lisp", ".lisp": "Common Lisp",
    ".m": "Objective-C", ".mm": "Objective-C",
    ".sol": "Solidity",
    ".zig": "Zig",
    ".nim": "Nim",
    ".cr": "Crystal",
    ".d": "D",
    ".pas": "Pascal",
    ".f90": "Fortran", ".f95": "Fortran",
    ".asm": "Assembly", ".s": "Assembly",
    ".ps1": "PowerShell", ".bat": "Batch", ".cmd": "Batch",
}

_FILENAME_LANGUAGES = {
    "dockerfile": "Dockerfile",
    "containerfile": "Dockerfile",
    "makefile": "Makefile",
    "gnumakefile": "Makefile",
    "cmakelists.txt": "CMake",
    "rakefile": "Ruby",
    "gemfile": "Ruby",
    "podfile": "Ruby",
    "brewfile": "Ruby",
    "vagrantfile": "Ruby",
    "jenkinsfile": "Groovy",
    "pipfile": "TOML",
    ".gitignore": "Text",
    ".dockerignore": "Text",
    ".gitattributes": "Text",
    ".editorconfig": "INI",
    "license": "Text",
    "licence": "Text",
    "readme": "Text",
    "changelog": "Text",
    "authors": "Text",
    "notice": "Text",
}

_SHEBANG_LANGUAGES = (
    ("python", "Python"), ("node", "JavaScript"), ("deno", "TypeScript"),
    ("ruby", "Ruby"), ("perl", "Perl"), ("php", "PHP"),
    ("bash", "Shell"), ("zsh", "Shell"), ("sh", "Shell"),
)

# Languages whose files get a decision-point complexity score. Docs, data,
# markup and stylesheets stay at 0: counting the word "if" in a README or a
# JSON blob would be noise, not insight.
_CODE_LANGUAGES = {
    "Python", "JavaScript", "TypeScript", "Java", "C", "C++", "C#", "Go",
    "Rust", "Ruby", "PHP", "Shell", "SQL", "Swift", "Kotlin", "Scala",
    "Perl", "Lua", "R", "Julia", "Elixir", "Erlang", "Haskell", "OCaml",
    "Clojure", "Vue", "Svelte", "Dart", "Groovy", "Objective-C", "Solidity",
    "Zig", "Nim", "Crystal", "D", "Pascal", "Fortran", "PowerShell",
}


def _extension(path: str) -> str:
    """Lowercase extension including the dot, or "" when there is none."""
    ext = os.path.splitext(posixpath.basename(path))[1].lower()
    return "" if ext == "." else ext


def detect_language(path: str, text: str = "") -> str:
    """Lightweight language detection by filename, extension, or shebang."""
    name = posixpath.basename(path)
    lower = name.lower()
    if lower in _FILENAME_LANGUAGES:
        return _FILENAME_LANGUAGES[lower]
    if lower.startswith("dockerfile."):
        return "Dockerfile"
    ext = _extension(path)
    if ext in _EXTENSION_LANGUAGES:
        return _EXTENSION_LANGUAGES[ext]
    if text.startswith("#!"):
        shebang = text.split("\n", 1)[0].lower()
        for needle, language in _SHEBANG_LANGUAGES:
            if needle in shebang:
                return language
    return "Other"


# --------------------------------------------------------------------------
# Per-file stats
# --------------------------------------------------------------------------

# One raw import reference kept for dependency resolution, never serialized:
# (kind, target, relative level, imported names). ``kind`` is one of
# "python", "js", "c", "ruby", "php", "java" or "rust-mod".
_ImportRef = tuple


@dataclass
class FileStat:
    """Stats for one file, relative to the repo root."""

    path: str                    # posix-style path, e.g. "src/server.py"
    lines: int                   # non-blank lines of text
    commits: int = 0             # commits touching the file (0 without git)
    last_commit: str | None = None  # ISO date of most recent commit, if known
    mtime: float = 0.0           # fallback recency when git is unavailable
    language: str = "Other"
    extension: str = ""          # lowercase, including the dot, or ""
    size_bytes: int = 0
    blank_lines: int = 0
    comment_lines: int = 0
    complexity: int = 0          # decision points; 0 for docs/data/markup
    functions: int = 0
    classes: int = 0
    todos: int = 0               # TODO / FIXME / HACK / XXX markers
    imports: list[str] = field(default_factory=list)       # raw specifiers
    dependencies: list[str] = field(default_factory=list)  # resolved paths
    dependents: int = 0          # included files that depend on this one
    authors: int = 0             # distinct git authors (0 without git)
    additions: int = 0           # lines added across history (git numstat)
    deletions: int = 0           # lines deleted across history
    hotspot: float = 0.0         # 0..100, normalized across the repo
    is_test: bool = False
    # Internal import references (relative levels, imported names, ...) used
    # to resolve ``dependencies``; not part of the serialized schema.
    _import_refs: list = field(default_factory=list, repr=False, compare=False)

    @property
    def churn(self) -> int:
        return self.additions + self.deletions

    @property
    def district(self) -> str:
        """Top-level folder; files at the root belong to the '.' district."""
        return self.district_at(1)

    def district_at(self, depth: int = 1) -> str:
        """District name at ``depth`` path components.

        Files deep enough use their first ``depth`` folders (``src/pkg`` at
        depth 2); shallower files use the folder they actually live in, and
        root files always belong to ``"."``.
        """
        if depth < 1:
            raise ValueError("district depth must be >= 1")
        parts = self.path.split("/")
        if len(parts) <= 1:
            return "."
        return "/".join(parts[:min(depth, len(parts) - 1)])


# --------------------------------------------------------------------------
# Comment / string handling
# --------------------------------------------------------------------------

_HASH = (("#",), ())
_SLASH = (("//",), (("/*", "*/"),))
_COMMENT_SYNTAX = {
    "Python": _HASH, "Ruby": _HASH, "Shell": _HASH, "YAML": _HASH,
    "TOML": _HASH, "R": _HASH, "Perl": _HASH, "Dockerfile": _HASH,
    "Makefile": _HASH, "Elixir": _HASH, "CMake": _HASH, "INI": (("#", ";"), ()),
    "PowerShell": (("#",), (("<#", "#>"),)),
    "Julia": (("#",), (("#=", "=#"),)),
    "JavaScript": _SLASH, "TypeScript": _SLASH, "Java": _SLASH,
    "C": _SLASH, "C++": _SLASH, "C#": _SLASH, "Go": _SLASH, "Rust": _SLASH,
    "Swift": _SLASH, "Kotlin": _SLASH, "Scala": _SLASH, "Dart": _SLASH,
    "Groovy": _SLASH, "Objective-C": _SLASH, "Solidity": _SLASH,
    "Zig": (("//",), ()), "SCSS": _SLASH, "Less": _SLASH,
    "Protocol Buffers": _SLASH, "Prisma": (("//",), ()),
    "PHP": (("//", "#"), (("/*", "*/"),)),
    "Terraform": (("#", "//"), (("/*", "*/"),)),
    "CSS": ((), (("/*", "*/"),)),
    "HTML": ((), (("<!--", "-->"),)),
    "XML": ((), (("<!--", "-->"),)),
    "Markdown": ((), (("<!--", "-->"),)),
    "Vue": (("//",), (("<!--", "-->"), ("/*", "*/"))),
    "Svelte": (("//",), (("<!--", "-->"), ("/*", "*/"))),
    "SQL": (("--",), (("/*", "*/"),)),
    "Lua": (("--",), (("--[[", "]]"),)),
    "Haskell": (("--",), (("{-", "-}"),)),
    "OCaml": ((), (("(*", "*)"),)),
    "Clojure": ((";",), ()),
    "Emacs Lisp": ((";",), ()),
    "Common Lisp": ((";",), (("#|", "|#"),)),
    "Erlang": (("%",), ()),
    "Vim Script": (('"',), ()),
}


def _comment_syntax(language: str):
    return _COMMENT_SYNTAX.get(language, ((), ()))


def _count_comment_lines(lines: list[str], language: str) -> int:
    """Lines that are comments: a comment prefix, or inside a block comment.

    A trailing comment after code does not make the whole line a comment
    line, matching how most line counters report it. Blank lines inside a
    block comment stay blank.
    """
    prefixes, blocks = _comment_syntax(language)
    if not prefixes and not blocks:
        return 0
    count = 0
    open_end = None  # closing marker of the block comment we are inside
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if open_end is not None:
            count += 1
            if open_end in stripped:
                open_end = None
            continue
        matched = False
        for start, end in blocks:
            if stripped.startswith(start):
                count += 1
                matched = True
                if end not in stripped[len(start):]:
                    open_end = end
                break
        if not matched and prefixes and stripped.startswith(prefixes):
            count += 1
    return count


def _blank_out(segment: str) -> str:
    """Replace a segment with spaces, keeping newlines so lines line up."""
    return "".join("\n" if ch == "\n" else " " for ch in segment)


def _strip_comments(text: str, language: str, strip_strings: bool = False) -> str:
    """Blank out comments (and optionally string literals) in ``text``.

    A small scanner rather than regexes, so a ``//`` inside a string or a
    quote inside a comment does not confuse it. Newlines are preserved, so
    line-oriented regexes still see the original line structure. This is a
    heuristic: regex literals, Rust lifetimes and similar edge cases can
    still fool it, which is acceptable for counting.
    """
    prefixes, blocks = _comment_syntax(language)
    if not prefixes and not blocks and not strip_strings:
        return text
    # Single quotes are lifetimes in Rust and quotes in prose-heavy files;
    # only treat them as string delimiters where that is safe.
    quotes = '"' if language in ("Rust", "Haskell", "OCaml") else "\"'"
    if language in ("JavaScript", "TypeScript", "Vue", "Svelte", "Go"):
        quotes += "`"
    out = []
    i, n = 0, len(text)
    while i < n:
        block = next((b for b in blocks if text.startswith(b[0], i)), None)
        if block is not None:
            end = text.find(block[1], i + len(block[0]))
            end = n if end == -1 else end + len(block[1])
            out.append(_blank_out(text[i:end]))
            i = end
            continue
        prefix = next((p for p in prefixes if text.startswith(p, i)), None)
        if prefix is not None:
            end = text.find("\n", i)
            end = n if end == -1 else end
            out.append(_blank_out(text[i:end]))
            i = end
            continue
        ch = text[i]
        if ch in quotes:
            triple = language == "Python" and text.startswith(ch * 3, i)
            if triple:
                end = text.find(ch * 3, i + 3)
                end = n if end == -1 else end + 3
            else:
                j = i + 1
                while j < n:
                    c = text[j]
                    if c == "\\":
                        j += 2
                        continue
                    if c == ch or (c == "\n" and ch != "`"):
                        break
                    j += 1
                end = j + 1 if j < n and text[j] == ch else j
            segment = text[i:end]
            out.append(_blank_out(segment) if strip_strings else segment)
            i = end
            continue
        out.append(ch)
        i += 1
    return "".join(out)


# --------------------------------------------------------------------------
# Complexity, functions, classes
# --------------------------------------------------------------------------

# A ternary "?", but not "?." (optional chaining), "??" (nullish), or "?:"
# (a TypeScript optional member). Rust's "?" operator is excluded by simply
# not counting ternaries for Rust.
_TERNARY = re.compile(r"(?<!\?)\?(?![.?:])")

# language -> (keywords, count &&/||, count ternary, case-insensitive)
_COMPLEXITY_PROFILES = {
    "JavaScript": (("if", "for", "while", "case", "catch"), True, True, False),
    "TypeScript": (("if", "for", "while", "case", "catch"), True, True, False),
    "Vue": (("if", "for", "while", "case", "catch"), True, True, False),
    "Svelte": (("if", "for", "while", "case", "catch"), True, True, False),
    "Java": (("if", "for", "while", "case", "catch"), True, True, False),
    "C": (("if", "for", "while", "case"), True, True, False),
    "C++": (("if", "for", "while", "case", "catch"), True, True, False),
    "C#": (("if", "for", "while", "foreach", "case", "catch"), True, True, False),
    "Objective-C": (("if", "for", "while", "case", "catch"), True, True, False),
    "Solidity": (("if", "for", "while", "catch"), True, True, False),
    "PHP": (("if", "elseif", "for", "foreach", "while", "case", "catch"), True, True, False),
    "Swift": (("if", "for", "while", "case", "catch", "guard"), True, True, False),
    "Kotlin": (("if", "for", "while", "when", "catch"), True, False, False),
    "Scala": (("if", "for", "while", "case", "catch"), True, False, False),
    "Dart": (("if", "for", "while", "case", "catch"), True, True, False),
    "Groovy": (("if", "for", "while", "case", "catch"), True, True, False),
    "Go": (("if", "for", "case"), True, False, False),
    "Rust": (("if", "for", "while", "match"), True, False, False),
    "Zig": (("if", "for", "while", "catch"), True, False, False),
    "Ruby": (("if", "elsif", "unless", "for", "while", "until", "when",
              "rescue", "and", "or"), True, True, False),
    "Shell": (("if", "elif", "for", "while", "until", "case"), True, False, False),
    "Perl": (("if", "elsif", "unless", "for", "foreach", "while", "until"), True, True, False),
    "Lua": (("if", "elseif", "for", "while", "until", "and", "or"), False, False, False),
    "R": (("if", "for", "while"), True, False, False),
    "Julia": (("if", "elseif", "for", "while", "catch"), True, True, False),
    "SQL": (("when", "and", "or"), False, False, True),
    "Python": (("if", "elif", "for", "while", "except", "and", "or"), False, False, False),
}
_DEFAULT_PROFILE = (("if", "for", "while", "case", "catch"), True, False, False)


def _regex_complexity(code: str, language: str) -> int:
    keywords, operators, ternary, insensitive = _COMPLEXITY_PROFILES.get(
        language, _DEFAULT_PROFILE)
    flags = re.IGNORECASE if insensitive else 0
    total = 0
    for word in keywords:
        total += len(re.findall(r"\b" + word + r"\b", code, flags))
    if operators:
        total += code.count("&&") + code.count("||")
    if ternary:
        total += len(_TERNARY.findall(code))
    return total


_CONTROL_WORDS = {
    "if", "for", "while", "switch", "catch", "return", "new", "typeof",
    "sizeof", "do", "else", "synchronized", "with", "function", "await",
    "yield", "delete", "void", "in", "of", "case", "throw", "assert",
}

_JS_METHOD = re.compile(
    r"^[ \t]*(?:(?:public|private|protected|static|async|get|set|override|"
    r"abstract|readonly|final)\s+)*\*?\s*([A-Za-z_$][\w$]*)\s*"
    r"(?:<[^>{};]*>)?\s*\([^;{}]*\)\s*(?::[^{;]+)?\{",
    re.MULTILINE,
)
# name(args) { -- a C-like definition, as opposed to a call or a prototype
# (both end in ";"). Allows const/noexcept/override, a Java "throws" clause,
# and a C++ constructor initializer list before the opening brace.
_C_LIKE_FUNCTION = re.compile(
    r"\b([A-Za-z_~]\w*)\s*\((?:[^;{}])*?\)\s*"
    r"(?:const\s*)?(?:noexcept\s*)?(?:override\s*)?(?:final\s*)?"
    r"(?:throws\s+[^{;]+?)?(?::[^{;]+?)?\{"
)


def _count_js_functions(code: str) -> int:
    functions = len(re.findall(r"\bfunction\s*\*?\s*[\w$]*\s*\(", code))
    functions += code.count("=>")
    for match in _JS_METHOD.finditer(code):
        if match.group(1) not in _CONTROL_WORDS:
            functions += 1
    return functions


def _count_c_like_functions(code: str) -> int:
    count = 0
    for match in _C_LIKE_FUNCTION.finditer(code):
        if match.group(1) in _CONTROL_WORDS:
            continue
        before = code[:match.start()].rstrip()
        # obj.method() { / ptr->fn() { / new Foo() { are not definitions.
        if before.endswith((".", "->")) or re.search(r"\bnew$", before):
            continue
        count += 1
    return count


def _functions_and_classes(code: str, language: str):
    """(functions, classes) heuristics on comment/string-stripped code."""
    if language in ("JavaScript", "TypeScript", "Vue", "Svelte"):
        return (_count_js_functions(code),
                len(re.findall(r"\bclass\s+[A-Za-z_$]", code)))
    if language in ("Java", "C#", "Scala", "Groovy", "Dart", "Solidity"):
        return (_count_c_like_functions(code),
                len(re.findall(r"\b(?:class|interface|enum|record|object|trait)\s+\w+", code)))
    if language in ("C", "C++", "Objective-C"):
        return (_count_c_like_functions(code),
                len(re.findall(r"\b(?:class|struct|union|enum)\s+\w+\s*(?::[^{;]*)?\{", code)))
    if language == "Go":
        return (len(re.findall(r"(?m)^func\s+", code)),
                len(re.findall(r"(?m)^type\s+\w+\s+(?:struct|interface)\b", code)))
    if language == "Rust":
        return (len(re.findall(r"\bfn\s+\w+\s*[(<]", code)),
                len(re.findall(r"\b(?:struct|enum|trait)\s+\w+", code)))
    if language == "Ruby":
        return (len(re.findall(r"(?m)^\s*def\s+", code)),
                len(re.findall(r"(?m)^\s*(?:class|module)\s+[A-Z]", code)))
    if language == "PHP":
        return (len(re.findall(r"\bfunction\s+&?\s*\w*\s*\(", code)),
                len(re.findall(r"\b(?:class|interface|trait|enum)\s+\w+", code)))
    if language == "Shell":
        return (len(re.findall(
            r"(?m)^\s*(?:function\s+[A-Za-z_][\w-]*\s*(?:\(\))?|"
            r"[A-Za-z_][\w-]*\s*\(\))\s*\{", code)), 0)
    if language == "Swift":
        return (len(re.findall(r"\bfunc\s+\w+", code)),
                len(re.findall(r"\b(?:class|struct|enum|protocol|actor)\s+\w+", code)))
    if language == "Kotlin":
        return (len(re.findall(r"\bfun\s+(?:<[^>]+>\s*)?\w+\s*\(", code)),
                len(re.findall(r"\b(?:class|interface|object)\s+\w+", code)))
    if language == "Python":  # unparseable Python; ast handles the rest
        return (len(re.findall(r"(?m)^\s*(?:async\s+)?def\s+\w+", code)),
                len(re.findall(r"(?m)^\s*class\s+\w+", code)))
    return (0, 0)


# --------------------------------------------------------------------------
# Imports
# --------------------------------------------------------------------------

_JS_IMPORT = re.compile(
    r"(?:\bimport\s*(?:[^'\"`;]*?\sfrom\s*)?"
    r"|\bexport\s+[^'\"`;]*?\sfrom\s*"
    r"|\bimport\s*\(\s*"
    r"|\brequire\s*\(\s*)"
    r"(['\"`])([^'\"`]+)\1"
)
_C_INCLUDE = re.compile(r"(?m)^\s*#\s*include\s*([<\"])([^>\"]+)[>\"]")
_JAVA_IMPORT = re.compile(r"(?m)^\s*import\s+(static\s+)?([\w.]+(?:\.\*)?)\s*;")
_GO_IMPORT_BLOCK = re.compile(r"(?ms)^import\s*\((.*?)\)")
_GO_IMPORT_ONE = re.compile(r"(?m)^import\s+(?:[\w.]+\s+)?\"([^\"]+)\"")
_RUST_USE = re.compile(r"(?m)^\s*(?:pub\s+)?use\s+([^;]+);")
_RUST_MOD = re.compile(r"(?m)^\s*(?:pub\s+)?mod\s+(\w+)\s*;")
_RUBY_REQUIRE = re.compile(r"\b(require_relative|require)\s*\(?\s*(['\"])([^'\"]+)\2")
_PHP_REQUIRE = re.compile(
    r"\b(?:require|include)(?:_once)?\s*\(?\s*(['\"])([^'\"]+)\1")
_PY_IMPORT_LINE = re.compile(r"(?m)^[ \t]*import\s+(.+)$")
_PY_FROM_LINE = re.compile(r"(?m)^[ \t]*from\s+([.\w]+)\s+import\s+(.+)$")


def _dedupe(items: list[str]) -> list[str]:
    """Dedupe keeping source order."""
    seen, out = set(), []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _python_imports_from_ast(tree) -> tuple[list[str], list]:
    imports, refs = [], []
    # ast.walk is breadth-first; sort by position for source order.
    nodes = [n for n in ast.walk(tree)
             if isinstance(n, (ast.Import, ast.ImportFrom))]
    for node in sorted(nodes, key=lambda n: (n.lineno, n.col_offset)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append(alias.name)
                refs.append(("python", alias.name, 0, ()))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            raw = "." * node.level + module
            names = tuple(a.name for a in node.names)
            imports.append(raw)
            refs.append(("python", module, node.level, names))
    return imports, refs


def _python_imports_from_regex(code: str) -> tuple[list[str], list]:
    """Fallback for Python that does not parse (syntax errors, templates)."""
    found = []  # (position, raw, ref), so source order survives both regexes
    for match in _PY_FROM_LINE.finditer(code):
        target = match.group(1)
        level = len(target) - len(target.lstrip("."))
        module = target[level:]
        names = tuple(
            part.strip().strip("()").split(" as ")[0].strip()
            for part in match.group(2).split(",")
            if part.strip().strip("()")
        )
        found.append((match.start(), target, ("python", module, level, names)))
    for match in _PY_IMPORT_LINE.finditer(code):
        for part in match.group(1).split(","):
            name = part.strip().split(" as ")[0].strip()
            if re.fullmatch(r"[\w.]+", name or ""):
                found.append((match.start(), name, ("python", name, 0, ())))
    found.sort(key=lambda item: item[0])
    return [f[1] for f in found], [f[2] for f in found]


def _extract_imports(text: str, language: str) -> tuple[list[str], list]:
    """Raw import specifiers plus internal references for resolution."""
    # Comments go, strings stay: the specifier itself is usually a string.
    code = _strip_comments(text, language)
    imports: list[str] = []
    refs: list = []
    if language in ("JavaScript", "TypeScript", "Vue", "Svelte"):
        for match in _JS_IMPORT.finditer(code):
            spec = match.group(2)
            imports.append(spec)
            refs.append(("js", spec, 0, ()))
    elif language in ("C", "C++", "Objective-C"):
        for match in _C_INCLUDE.finditer(code):
            imports.append(match.group(2))
            if match.group(1) == '"':  # quoted = local; <...> is the system
                refs.append(("c", match.group(2), 0, ()))
    elif language in ("Java", "Kotlin", "Scala", "Groovy"):
        for match in _JAVA_IMPORT.finditer(code):
            imports.append(match.group(2))
            if language == "Java":
                refs.append(("java", match.group(2), 0,
                             ("static",) if match.group(1) else ()))
    elif language == "Go":
        blocks = _GO_IMPORT_BLOCK.findall(code)
        for block in blocks:
            imports.extend(re.findall(r"\"([^\"]+)\"", block))
        if not blocks:
            imports.extend(_GO_IMPORT_ONE.findall(code))
    elif language == "Rust":
        events = [(m.start(), m.group(1).strip(), None)
                  for m in _RUST_USE.finditer(code)]
        events += [(m.start(), m.group(1), ("rust-mod", m.group(1), 0, ()))
                   for m in _RUST_MOD.finditer(code)]
        for _, raw, ref in sorted(events, key=lambda e: e[0]):
            imports.append(raw)
            if ref:
                refs.append(ref)
    elif language == "Ruby":
        for match in _RUBY_REQUIRE.finditer(code):
            imports.append(match.group(3))
            if match.group(1) == "require_relative":
                refs.append(("ruby", match.group(3), 0, ()))
    elif language == "PHP":
        for match in _PHP_REQUIRE.finditer(code):
            imports.append(match.group(2))
            refs.append(("php", match.group(2), 0, ()))
    return imports, refs


# --------------------------------------------------------------------------
# Whole-file metrics
# --------------------------------------------------------------------------

_TODO = re.compile(r"\b(?:TODO|FIXME|HACK|XXX)\b")
_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "testdata"}


def _is_test(path: str) -> bool:
    parts = path.split("/")
    if any(part.lower() in _TEST_DIRS for part in parts[:-1]):
        return True
    name, lower = parts[-1], parts[-1].lower()
    if lower == "conftest.py":
        return True
    if re.match(r"test([_-]|\.)", lower):
        return True
    if re.search(r"([_-](test|tests|spec)|\.(test|spec))\.[^.]+$", lower):
        return True
    # TestFoo.java / FooTest.java / FooSpec.scala -- capital T/S, so
    # "latest.py" and "contest.py" are not tests.
    if re.match(r"Test[A-Z0-9]", name):
        return True
    if re.search(r"(Test|Tests|Spec)\.[^.]+$", name):
        return True
    return False


def _python_ast_metrics(tree):
    """(complexity, functions, classes) from a parsed Python module.

    Complexity counts decision points: if/elif, for, while, conditional
    expressions, comprehension conditions, exception handlers, boolean
    operators (each extra operand), and match cases.
    """
    match_case = getattr(ast, "match_case", None)  # Python 3.10+
    complexity = functions = classes = 0
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            functions += 1
        elif isinstance(node, ast.ClassDef):
            classes += 1
        elif isinstance(node, (ast.If, ast.For, ast.AsyncFor, ast.While,
                               ast.IfExp, ast.ExceptHandler)):
            complexity += 1
        elif isinstance(node, ast.BoolOp):
            complexity += len(node.values) - 1
        elif isinstance(node, ast.comprehension):
            complexity += len(node.ifs)
        elif match_case is not None and isinstance(node, match_case):
            complexity += 1
    return complexity, functions, classes


def _split_lines(text: str) -> list[str]:
    """Split like text-mode reading does (universal newlines)."""
    if not text:
        return []
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    parts = normalized.split("\n")
    if normalized.endswith("\n"):
        parts.pop()
    return parts


def _text_metrics(path: str, text: str) -> dict:
    """All content-derived fields for one file, from its decoded text."""
    language = detect_language(path, text)
    lines = _split_lines(text)
    metrics = {
        "language": language,
        "extension": _extension(path),
        "lines": sum(1 for line in lines if line.strip()),
        "blank_lines": sum(1 for line in lines if not line.strip()),
        "comment_lines": _count_comment_lines(lines, language),
        "complexity": 0,
        "functions": 0,
        "classes": 0,
        "todos": len(_TODO.findall(text)),
        "imports": [],
        "is_test": _is_test(path),
        "_import_refs": [],
    }
    if language == "Python":
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            tree = None
        if tree is not None:
            (metrics["complexity"], metrics["functions"],
             metrics["classes"]) = _python_ast_metrics(tree)
            imports, refs = _python_imports_from_ast(tree)
        else:
            code = _strip_comments(text, language, strip_strings=True)
            metrics["complexity"] = _regex_complexity(code, language)
            metrics["functions"], metrics["classes"] = _functions_and_classes(
                code, language)
            imports, refs = _python_imports_from_regex(
                _strip_comments(text, language))
        metrics["imports"] = _dedupe(imports)
        metrics["_import_refs"] = refs
        return metrics
    if language in _CODE_LANGUAGES:
        code = _strip_comments(text, language, strip_strings=True)
        metrics["complexity"] = _regex_complexity(code, language)
        metrics["functions"], metrics["classes"] = _functions_and_classes(
            code, language)
    imports, refs = _extract_imports(text, language)
    metrics["imports"] = _dedupe(imports)
    metrics["_import_refs"] = refs
    return metrics


# --------------------------------------------------------------------------
# Dependency resolution (local files only)
# --------------------------------------------------------------------------

_JS_EXTENSIONS = (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".mts",
                  ".cts", ".json", ".vue", ".svelte", ".css")
_TS_EXTENSIONS = (".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts",
                  ".cjs", ".json", ".vue", ".svelte", ".css")


def _first_known(candidates, known: set) -> str | None:
    for candidate in candidates:
        if candidate in known:
            return candidate
    return None


def _python_module_file(bases: list, parts: list, known: set) -> str | None:
    if not parts:
        return None
    for base in bases:
        stem = "/".join(base + parts)
        found = _first_known(
            (stem + ".py", stem + "/__init__.py", stem + ".pyi"), known)
        if found:
            return found
    return None


def _resolve_python(source: str, module: str, level: int, names: tuple,
                    known: set) -> list[str]:
    source_dir = posixpath.dirname(source)
    dir_parts = source_dir.split("/") if source_dir else []
    if level:
        # Level 1 is the file's own package, 2 its parent, and so on.
        if level - 1 > len(dir_parts):
            return []
        bases = [dir_parts[:len(dir_parts) - (level - 1)]]
    else:
        # Absolute imports: the repo root, the usual source roots, then any
        # ancestor of the importing file (a service folder on sys.path).
        bases = [[], ["src"], ["lib"]]
        bases += [dir_parts[:i] for i in range(1, len(dir_parts) + 1)]
        seen, unique = set(), []
        for base in bases:
            if tuple(base) not in seen:
                seen.add(tuple(base))
                unique.append(base)
        bases = unique
    parts = module.split(".") if module else []
    resolved = []
    if parts:
        found = _python_module_file(bases, parts, known)
        if found:
            resolved.append(found)
    elif level:
        # "from . import x": the package itself is a dependency too.
        init = "/".join(bases[0] + ["__init__.py"]) if bases[0] else "__init__.py"
        if init in known:
            resolved.append(init)
    # "from pkg import helper" may name a submodule, not just an attribute;
    # when that submodule exists it is a real edge as well.
    for name in names:
        if name and name != "*":
            found = _python_module_file(bases, parts + name.split("."), known)
            if found:
                resolved.append(found)
    return resolved


def _resolve_js(source: str, spec: str, language: str, known: set) -> str | None:
    spec = spec.split("?")[0].split("#")[0]
    if spec.startswith(("./", "../")) or spec in (".", ".."):
        starts = [posixpath.normpath(
            posixpath.join(posixpath.dirname(source), spec))]
    elif spec.startswith("@/"):
        # The near-universal bundler alias for the source root.
        starts = ["src/" + spec[2:], spec[2:]]
    elif spec.startswith("/"):
        starts = [spec.lstrip("/")]
    else:
        return None  # a bare specifier: node_modules, not a local file
    extensions = _TS_EXTENSIONS if language == "TypeScript" else _JS_EXTENSIONS
    for start in starts:
        if start.startswith("../") or start == "..":
            continue  # escapes the scanned tree
        candidates = [start]
        # ESM-style TypeScript writes "./foo.js" for what is foo.ts on disk.
        for written, actual in ((".js", (".ts", ".tsx")), (".mjs", (".mts",)),
                                (".cjs", (".cts",)), (".jsx", (".tsx",))):
            if start.endswith(written):
                candidates += [start[:-len(written)] + ext for ext in actual]
        candidates += [start + ext for ext in extensions]
        candidates += [start + "/index" + ext for ext in extensions]
        found = _first_known(candidates, known)
        if found:
            return found
    return None


def _resolve_relative(source: str, target: str, known: set,
                       extra_bases=(), suffixes=("",)) -> str | None:
    bases = [posixpath.dirname(source), ""] + list(extra_bases)
    for base in bases:
        joined = posixpath.normpath(posixpath.join(base, target)) if base \
            else posixpath.normpath(target)
        if joined.startswith("../"):
            continue
        found = _first_known([joined + s for s in suffixes], known)
        if found:
            return found
    return None


def _resolve_java(target: str, names: tuple, known: set) -> str | None:
    if target.endswith(".*"):
        return None
    parts = target.split(".")
    if "static" in names and len(parts) > 1:
        parts = parts[:-1]  # import static a.b.C.method -> a.b.C
    suffix = "/".join(parts) + ".java"
    matches = sorted(p for p in known if p == suffix or p.endswith("/" + suffix))
    # Shortest path first (src/main/java/... over a nested copy), then name.
    matches.sort(key=lambda p: (len(p), p))
    return matches[0] if matches else None


def _resolve_dependencies(stats: list[FileStat]) -> None:
    """Fill in dependencies/dependents, edges to included files only."""
    known = {s.path for s in stats}
    for stat in stats:
        deps = set()
        for kind, target, level, names in stat._import_refs:
            if kind == "python":
                deps.update(_resolve_python(stat.path, target, level, names, known))
            elif kind == "js":
                found = _resolve_js(stat.path, target, stat.language, known)
                if found:
                    deps.add(found)
            elif kind == "c":
                found = _resolve_relative(stat.path, target, known,
                                          extra_bases=("include", "src"))
                if found:
                    deps.add(found)
            elif kind == "ruby":
                found = _resolve_relative(stat.path, target, known,
                                          suffixes=("", ".rb"))
                if found:
                    deps.add(found)
            elif kind == "php":
                found = _resolve_relative(stat.path, target.lstrip("/"), known)
                if found:
                    deps.add(found)
            elif kind == "java":
                found = _resolve_java(target, names, known)
                if found:
                    deps.add(found)
            elif kind == "rust-mod":
                base = posixpath.dirname(stat.path)
                stem = posixpath.join(base, target) if base else target
                found = _first_known((stem + ".rs", stem + "/mod.rs"), known)
                if found:
                    deps.add(found)
        deps.discard(stat.path)  # no self-edges
        stat.dependencies = sorted(deps & known)
    counts = {s.path: 0 for s in stats}
    for stat in stats:
        for dep in stat.dependencies:
            counts[dep] += 1
    for stat in stats:
        stat.dependents = counts[stat.path]


# --------------------------------------------------------------------------
# Hotspots
# --------------------------------------------------------------------------

def hotspot_scores(stats: list[FileStat]) -> dict:
    """0..100 hotspot score per stat (keyed by ``id(stat)``).

    A hotspot is big, branchy, and frequently rewritten, so the score is a
    weighted mean of four log-normalized dimensions -- lines (0.35),
    complexity (0.30), churn (0.20) and commits (0.15) -- where each
    dimension is ``log1p(value) / log1p(repo max)``. The log keeps one giant
    file from flattening everyone else to zero. Dimensions with no signal
    anywhere in the repo (no git history, or a docs-only tree with no
    complexity) are dropped and the remaining weights renormalized, so the
    score still spans a sensible range; a repo with no signal at all scores
    every file 0.
    """
    dimensions = (
        ("lines", 0.35, lambda s: s.lines),
        ("complexity", 0.30, lambda s: s.complexity),
        ("churn", 0.20, lambda s: s.churn),
        ("commits", 0.15, lambda s: s.commits),
    )
    active = []
    for _, weight, value in dimensions:
        peak = max((value(s) for s in stats), default=0)
        if peak > 0:
            active.append((weight, value, math.log1p(peak)))
    scores = {}
    total_weight = sum(weight for weight, _, _ in active)
    for stat in stats:
        if not active:
            scores[id(stat)] = 0.0
            continue
        score = sum(
            weight * math.log1p(max(0, value(stat))) / peak
            for weight, value, peak in active
        ) / total_weight
        scores[id(stat)] = round(max(0.0, min(100.0, score * 100)), 1)
    return scores


# --------------------------------------------------------------------------
# Git history
# --------------------------------------------------------------------------

@dataclass
class _GitStat:
    commits: int = 0
    last_commit: str | None = None
    authors: set = field(default_factory=set)
    additions: int = 0
    deletions: int = 0


def _git_history(root: str) -> dict[str, _GitStat]:
    """Per-file history from one ``git log --numstat`` run.

    Commit counts, the most recent commit date, distinct authors, and lines
    added/deleted. Renames are disabled so paths stay literal, binary files
    (``-`` in numstat) count as touched with no line churn, and
    ``--relative`` keeps paths relative to ``root`` even when it is a
    subdirectory of a larger repo. Returns {} when git is unavailable or the
    directory is not a repo.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", root, "-c", "core.quotePath=false", "log",
             "--relative", "--format=%x1e%H%x1f%aI%x1f%an%x1f%ae",
             "--numstat", "--no-renames"],
            capture_output=True, text=True, timeout=120, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    history: dict[str, _GitStat] = {}
    date = None
    author = ""
    seen_in_commit: set = set()
    # split("\n"), not splitlines(): splitlines() also breaks on \x1e.
    for line in proc.stdout.split("\n"):
        if line.startswith("\x1e"):
            fields = line[1:].split("\x1f")
            date = fields[1][:10] if len(fields) > 1 else None  # YYYY-MM-DD
            name = fields[2] if len(fields) > 2 else ""
            email = fields[3] if len(fields) > 3 else ""
            author = (email or name).strip().lower()
            seen_in_commit = set()
            continue
        match = re.match(r"(\d+|-)\t(\d+|-)\t(.+)$", line)
        if not match or date is None:
            continue
        added, deleted, path = match.groups()
        path = path.strip().strip('"')
        entry = history.setdefault(path, _GitStat())
        if path not in seen_in_commit:
            seen_in_commit.add(path)
            entry.commits += 1
        if entry.last_commit is None or date > entry.last_commit:
            entry.last_commit = date
        if author:
            entry.authors.add(author)
        entry.additions += 0 if added == "-" else int(added)
        entry.deletions += 0 if deleted == "-" else int(deleted)
    return history


# --------------------------------------------------------------------------
# The walk
# --------------------------------------------------------------------------

def analyze(root: str, max_files: int = 2000, include_hidden: bool = False,
            extra_excludes: tuple[str, ...] = ()) -> list[FileStat]:
    """Walk ``root`` and return stats for its text files, largest first."""
    root = os.path.abspath(root)
    history = _git_history(root)
    stats: list[FileStat] = []
    for dirpath, dirnames, filenames in os.walk(root):
        # Prune skipped directories in place so os.walk never descends.
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in ALWAYS_SKIP_DIRS
            and (include_hidden or not d.startswith("."))
            and not any(fnmatch.fnmatch(d, pat) for pat in extra_excludes)
        )
        for name in sorted(filenames):
            if not include_hidden and name.startswith("."):
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if any(fnmatch.fnmatch(rel, pat) for pat in SKIP_GLOBS + extra_excludes):
                continue
            if _extension(rel) in BINARY_EXTS:
                continue
            # One read serves the binary check, the size, and every metric.
            try:
                with open(full, "rb") as fh:
                    raw = fh.read()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                continue
            metrics = _text_metrics(rel, text)
            git = history.get(rel)
            try:
                mtime = os.path.getmtime(full)
            except OSError:
                mtime = 0.0
            stats.append(FileStat(
                path=rel,
                lines=metrics.pop("lines"),
                commits=git.commits if git else 0,
                last_commit=git.last_commit if git else None,
                mtime=mtime,
                size_bytes=len(raw),
                authors=len(git.authors) if git else 0,
                additions=git.additions if git else 0,
                deletions=git.deletions if git else 0,
                **metrics,
            ))
    stats.sort(key=lambda s: (-s.lines, s.path))
    stats = stats[:max_files]
    # Dependencies and hotspots are repo-wide, so they are computed after
    # truncation: edges only ever point at files actually in the city.
    _resolve_dependencies(stats)
    scores = hotspot_scores(stats)
    for stat in stats:
        stat.hotspot = scores[id(stat)]
    return stats


def recency_days(stat: FileStat, now: datetime | None = None) -> int | None:
    """Days since the file last changed, from git or (fallback) mtime."""
    now = now or datetime.now(timezone.utc)
    if stat.last_commit:
        try:
            day = datetime.strptime(stat.last_commit, "%Y-%m-%d")
            day = day.replace(tzinfo=timezone.utc)
            return max(0, (now - day).days)
        except ValueError:
            pass
    if stat.mtime:
        return max(0, int((now.timestamp() - stat.mtime) // 86400))
    return None
