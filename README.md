# repocity

Turn any codebase into an explorable **3D city**.

Point repocity at a local git repository and it generates a single HTML file:
a city where every file is a building, every folder is a district, and you can
fly around your codebase, hover any building to see what it is, and instantly
spot the parts of the code that are huge, old, complex, or changing fast —
then click a tower to see its complexity, churn, authors, and the files it
depends on, drawn as arcs across the city.

![mapping](https://img.shields.io/badge/buildings-files-blue)
![keys](https://img.shields.io/badge/api%20keys-none-green)

## The mapping

| City element | Code element |
|---|---|
| Building | One source file |
| Building height | Lines of code (square-root scale — small files stay low, the biggest files become towers) |
| Building footprint | Lines of code (log scale) |
| Building color | Switchable: recency, language, complexity, or hotspot score |
| Arcs (on click) | Local dependencies (cyan) and dependents (violet) of the pinned file |
| Minimap | The whole city from above; click to travel |
| Lit windows | Recently changed files glow; older files stay dark |
| Rooftop beacon | The tallest 5% of buildings get an antenna and a red beacon |
| Street grid | A ground grid ties the districts together |
| District (ground plate) | Top-level folder (or deeper, with `--district-depth`) |
| District label | Folder name, floating above the tallest tower |

## No keys, no accounts, no network (for analysis)

repocity never talks to GitHub, never needs a token, and never uploads your
code anywhere. It reads a checkout **on your own disk** using `git log`, which
runs locally. The generated HTML page loads Three.js from a CDN so you can open
it in any browser; the city data itself is embedded in the page. If you want a
fully offline viewer, swap the CDN import for a local Three.js build — the data
format is plain JSON (see `city.json` below).

## Install

Requires Python 3.9+ and git. No third-party dependencies.

```bash
pip install repocity
# or, from source:
git clone https://github.com/Arnav38025/RepoCity.git
cd RepoCity
pip install -e .
```

## Use it

```bash
# Build a city from any repo on your disk:
repocity /path/to/your-repo -o city.html

# Then just open city.html in a browser. Drag to orbit, scroll to zoom,
# hover a building for details, use the search box to find a file.

# Emit just the data (for your own visualizers):
repocity /path/to/your-repo --json -o city.json
```

### Example output

Running it on this repo itself:

```console
$ repocity . -o city.html
repocity: 12 files, 3603 lines, 3 districts -> city.html
```

### Options

```
repocity PATH [options]
  -o, --output FILE     Output file (default: city.html, or city.json with --json)
  --json                Emit raw city data as JSON instead of the HTML viewer
  --max-files N         Only include the N largest files (default: 2000)
  --height-scale MODE   How height maps to lines: sqrt (default, dramatic skyline), log, or linear
  --include-hidden      Include dotfiles and dot-directories (skipped by default)
  --no-git              Ignore git history; use file modification times for recency
  --exclude GLOB        Skip paths matching GLOB (repeatable)
  --title TITLE         Viewer title (default: the scanned directory's name)
  --district-depth N    Folder depth that defines a district (default: 1)
  --version             Show the repocity version and exit
```

## What it skips

By default repocity skips `.git`, `node_modules`, `__pycache__`, virtual
environments, and generated/minified artifacts (`*.min.js`, `*.map`,
`package-lock.json`, `*.pyc`, images, fonts, archives). Everything else that
looks like text is included. Use `--exclude` to add your own patterns.

## Exploring the city

- **Color by** recency, language, decision-point complexity, or hotspot
  score (size + complexity + churn + commits, normalized 0-100). The legend
  follows the mode.
- **Filter** by district or language, or hide tests — windows, beacons, and
  picking follow the filter, and search still finds hidden files.
- **Insights** (`i`) — language breakdown, clickable top hotspots, most
  complex / most changed files, test share, TODOs, and dependency edges.
- **Click a building** for its full card: language, complexity,
  functions/classes, comment and blank lines, churn (+/-), authors, age,
  hotspot meter, and clickable local dependencies.
- **Minimap** (`m`), day/dusk/night, auto-orbit, PNG snapshot and JSON
  export, and shareable view state in the URL hash. Keyboard: `/` search,
  `c` color mode, `r` reset, `1/2/3` scene, `esc` unpin. Reduced-motion
  preferences are respected.

## What the analysis measures

Per file, in one local pass with no dependencies: language (extension,
filename, or shebang), non-blank/blank/comment lines, decision-point
complexity (real `ast` parsing for Python; comment/string-aware heuristics
for JS/TS, Java, C/C++, Go, Rust, and friends; docs and data score 0),
functions and classes, TODO/FIXME markers, test detection, raw imports, and
**resolved local dependencies** (Python relative/package imports, JS/TS
relative and `@/` imports with extension/index resolution, quoted C/C++
includes, and more). One `git log --numstat` run adds commits, last change,
distinct authors, and additions/deletions per file. Everything lands in the
`--json` output too: buildings, district aggregates, repo aggregates, and a
top-level `edges` list.

## How recency color works

Each file's color comes from its most recent commit:

| Last changed | Color |
|---|---|
| Within 7 days | Bright amber |
| Within 30 days | Orange |
| Within 90 days | Teal |
| Within a year | Blue |
| Over a year ago / no git history | Slate grey |

So a city that's mostly grey has a lot of code nobody has touched in a long
time — and the glowing amber towers are where the action is.

## How it works

1. **Analyze** (`repocity/analyze.py`) — walks the tree, measures each text
   file (above), resolves local imports into a dependency graph, and runs
   `git log` once for commits, churn, and authors. Falls back to file
   modification times when the directory isn't a git repo.
2. **Layout** (`repocity/render.py`) — groups files into districts by
   top-level folder, sorts by size, and packs buildings onto a deterministic
   grid (same repo → same city, every time).
3. **Render** — writes a standalone HTML viewer (Three.js) with color modes,
   filters, insights, dependency arcs, a minimap, and export. Paths and
   titles are escaped so a hostile filename can't break out of the page.
   Or `--json` for just the data.

## Development

```bash
python -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).
