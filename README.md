# edaloop

An evidence-gated design loop for circuit boards, built for AI agents and the people who review their work.

edaloop joins open tools (atopile, KiCad, KiCadRoutingTools, Freerouting, ngspice, circuitRF, openEMS, Palace and EMerge) into one loop. Each tool answers the question it's best at. edaloop records every answer against the exact files it measured, and at any moment it can say what to do next.

**Status: prototype.** It has run on a handful of RF boards on one Mac, and AI agents have driven it in benchmarks. Nothing it has laid out has been fabricated or measured. Review its output yourself before you send anything to a fab.

## Why it exists

A clean DRC says a board is connected and meets its clearances. It says nothing about impedance, current or whether the ground under an RF line is whole. An agent also reports what it remembers, and that can go stale after one edit.

- **Evidence is tied to bytes.** Each result records a hash of what it measured, so saving the board retires every claim about the old one.
- **One authority per question.** KiCad owns DRC, for example. [AUTHORITY.md](edaloop/docs/AUTHORITY.md) gives each choice and the failure behind it.
- **Routers are held to your rules.** They work on copies, and any rule they rewrite is put back before grading.
- **Nets are routed by class.** RF goes first, then power, then signals. See [routing-classes.md](edaloop/docs/routing-classes.md).
- **RF review lessons are built in.** That covers welded ground vias, makers' via patterns, a 70 mil fence and supply on an inner layer. See [rf-layout-rules.md](edaloop/docs/rf-layout-rules.md).
- **Solvers check each other.** With three EM solvers, an outlier is named, and its error pattern suggests the setup fault.
- **People own the decisions.** Requirements and waivers can't be changed through the agent tools, and a waiver needs a name and a reason. It names one check, and is bound to the reading it accepted unless it says it accepts any.

## How data moves

![Data flow: a description or schematic is built into a KiCad project. Routers work on copies. Checks measure the files and record results in a ledger. The gate either names the next action or allows release.](edaloop/docs/figures/data-flow.svg)

## The stages

![The eleven stages in order, with the command, tool, output and checks for each.](edaloop/docs/figures/stage-sequence.svg)

## One board, step by step

These figures are real output from [`gain_block_demo.yaml`](edaloop/testbenches/gain_block_demo.yaml), a two-stage 900 MHz to 1.5 GHz gain block. It's a demonstration board that has never been built, and its parts' values are typical ones. [`build_figures.py`](edaloop/docs/figures/build_figures.py) draws the figures from a run.

### 1. Describe

A description is a short YAML file with the parts, nets and RF path. Write one by hand, or get one from an existing schematic. edaloop marks what it assumed and what it needs from you.

```bash
edaloop describe board.kicad_sch -o board.yaml --band-mhz 900 1500
```

```bash
edaloop bench
```

`bench` checks the description itself, with no KiCad files: connectivity, the RF path, the cascade and the DC bias.

![The demo's RF path from connector to connector, with part of its description.](edaloop/docs/figures/step-1-describe.svg)

### 2. Place

```bash
edaloop build testbenches/gain_block_demo.yaml -o my_board
```

This draws the schematic, proves it against the description, and adds the pours. Rotations and positions come from the nets and courtyards, so the RF pads land on one line.

![The placed board, with no copper routed.](edaloop/docs/figures/step-2-place.svg)

### 3. Ground

```bash
edaloop -C my_board ground
```

This welds a via to each ground pad before anything routes. The via's ring overlaps the pad, and its hole stays outside so solder can't wick into it. Known parts get their maker's pattern.

![The board with ground vias at each ground pad.](edaloop/docs/figures/step-3-ground.svg)

### 4 to 6. Route, by class

```bash
edaloop -C my_board route --by-class
```

RF is laid first, straight and locked, with no vias.

![The board with its RF line laid.](edaloop/docs/figures/step-4-route-rf.svg)

Power follows. The top layer costs more, so supply runs inside.

![The board with supply on an inner layer.](edaloop/docs/figures/step-5-route-power.svg)

Signals come last, and no router can use the plane under the RF line.

![The board with all signals routed.](edaloop/docs/figures/step-6-route-signal.svg)

### 7. Finish

```bash
edaloop -C my_board finish
```

This adds the fence along the RF line, stitches the pours and refills them. KiCad's DRC has the last word on each new via.

Finish starts from the routed copy in `.edaloop/route_classes/3_signal.kicad_pcb` and copies it over the board. If the board was changed after the route, for example by a script that routed the nets the router left, finish stops instead of throwing the change away. Then route again, or run `edaloop -C my_board finish --as-is` to finish the board as it is.

![The finished board, with a via fence along the RF line and stitching across the pours.](edaloop/docs/figures/step-7-finish.svg)

### 8. Verify

```bash
edaloop -C my_board run all
```

Each check runs its own authority and records the result. A result that's still current isn't run again.

![Each check's result on the demo board.](edaloop/docs/figures/step-8-verify.svg)

The demo doesn't pass, and that's the gate doing its job. The warnings are for a person to read, and the failures come from the solver disagreement in the next step.

### 9. Simulate

Each RF hop is solved as routed, with its pads. Three solvers then read the same line, and an outlier gets named rather than averaged in.

![Return loss for each RF hop, and the line's impedance in three solvers.](edaloop/docs/figures/step-9-simulate.svg)

Here openEMS reads about 7% above the other two, and the 2D reference backs the other two. Refining its grid doesn't close the gap. See [openems-coupon-bias.md](edaloop/docs/openems-coupon-bias.md). So a board's default `em.solvers` is now EMerge and Palace, which agree within 0.04% on gain_block_demo. A board can list openEMS again.

### 10. Evaluate

`next` is what an agent loops on. When a decision belongs to a person, it stops and says so. On the demo, it asks whether to waive the openEMS disagreement or hold the release.

```bash
edaloop -C my_board next
```

![The next action and gate state on the demo board.](edaloop/docs/figures/step-10-evaluate.svg)

### 11. Release

```bash
edaloop -C my_board release
```

This exports fabrication files, only if every gated check holds on these exact bytes. `edaloop review` makes a pack for a person with renders, a BOM and fab notes, but no Gerbers.

### Handing off to other tools

```bash
edaloop -C my_board export
```

This writes the board in KiCad 6.0 and EAGLE 7.7 formats, for tools that can't read KiCad 10, and reads each back through KiCad to check that no net, pad or via changed. See [exports.md](edaloop/docs/exports.md). Neither format has been opened in Altium or EAGLE itself.

## Requirements

edaloop drives other tools, and each step needs only some of them. `uv run edaloop doctor` runs every tool it knows, says which work, and gives the fix for each one that doesn't. A check whose tool is missing records an error that names the tool, never a pass.

### What each step needs

| Step | Needs |
|---|---|
| `edaloop bench`, and the Python tests | Python and uv only |
| `build`, `ground`, `drc`, `erc`, `export` | KiCad 10, its Python with `pcbnew`, and `xmllint` for the EAGLE export |
| Routing (`route`, `make`) | The above, circuitRF to solve the RF line width, and KiCadRoutingTools for power and signal nets. Freerouting is the fallback router |
| `impedance`, `em_fast`, `em_hops`, `em_crosscheck` | circuitRF with its EM solvers (Palace, openEMS, EMerge, and Gmsh to mesh). `em_crosscheck` needs at least two |
| `spice` | ngspice |
| `power`, `thermal_field` | `boardfield`, built from this repository |
| `mechanical` | OpenSCAD |
| `capture` | atopile, when the design is written in `ato` |

### The tools

| Tool | Version | How to get it | `toolchain.yaml` key |
|---|---|---|---|
| Python | 3.11 or later | Your system, or `uv python install` | |
| [uv](https://docs.astral.sh/uv/) | Recent | Its installer | |
| Rust | 1.91 or later. CI builds with 1.99 | [rustup](https://rustup.rs) | |
| KiCad | 10. CI uses 10.0.8 | [kicad.org](https://www.kicad.org/download/), or the `kicad/kicad:10.0.8` Docker image | `kicad_cli` |
| KiCad's Python | The one KiCad ships: 3.9 on macOS, 3.13 in the Docker image | Comes with KiCad. It must import `pcbnew` | `kicad_python` |
| kicad-python | 0.10 or later, for KiCad 11, which has no `pcbnew`. See [KiCad 11](#kicad-11) | Into edaloop's environment, or any Python with it and shapely | `ipc_python`, and `kicad_backend` |
| `xmllint` | Any | `libxml2-utils` on Debian and Ubuntu. macOS has it | On `PATH` |
| [circuitRF](https://github.com/potatobeanradio/circuitRF) | 1.6.5 or later, for EMerge and compare mode | Clone it to `~/.cache/edaloop/circuitRF`, install the .NET 10 SDK, then `dotnet build src/Cli -c Release` | `circuitrf`, and `dotnet_root` for the .NET runtime |
| EM solvers | As circuitRF installs them | `circuitrf solver install <palace\|openems\|emerge\|gmsh> --yes` | Found by circuitRF |
| [KiCadRoutingTools](https://github.com/drandyhaas/KiCadRoutingTools) | Recent | Clone it to `~/.cache/edaloop/ext/KiCadRoutingTools`. Make a venv at `~/.cache/edaloop/krt-venv` with its `requirements.txt` (numpy, scipy, shapely, Pillow, ortools), then run `build_router.py` in it. That downloads a prebuilt router, or builds one with `cargo`. `doctor` looks for `rust_router/grid_router.so` | `krt` |
| Freerouting | One whose jar answers `--version`, which is how `doctor` checks it | Its jar, and a Java runtime | `freerouting_jar`, `java` |
| ngspice | Developed against 47. The KiCad image has 44.2, which runs the KiCad half of CI | Your package manager | `ngspice` |
| `boardfield` | This repository | `cargo build --release` in `boardfield/` | `boardfield` |
| `boardhand` | This repository | `cargo build --release` in `boardhand/` | `boardhand` |
| OpenSCAD | Developed with 2021.01 | [openscad.org](https://openscad.org) | `openscad` |
| atopile | Recent | atopile's own instructions | `ato` |

These are optional, and nothing in the loop needs them to run: OrthoRoute (`orthoroute`, `orthoroute_python`) for large regular backplanes; a fabricator rule pack (`rule_pack`) for the `rules` check; a local pcbparts catalogue (`pcbparts_db`) for `capture`; and the KiCad MCP server (`kicad_mcp`) for agents that edit KiCad files directly.

### Telling edaloop where the tools are

The defaults are a macOS install with Homebrew. Elsewhere, list the paths in `~/.config/edaloop/toolchain.yaml`, one key per tool from the table above. This is what CI's `kicad` job writes, inside KiCad's Docker image:

```yaml
kicad_cli: /usr/bin/kicad-cli
kicad_python: /usr/bin/python3
ngspice: /usr/bin/ngspice
```

`boardhand`'s tests find KiCad through `BOARDHAND_TEST_KICAD_CLI` and `BOARDHAND_TEST_KICAD_PY` instead.

### KiCad 11

KiCad 11 (due about February 2027; tested on the 10.99 nightly of 23 November 2026, c508d01f46) ships no Python and no
`pcbnew`. Board edits go through its IPC API instead: `kicad_ipc_ops.py` takes the same operations as `kicad_ops.py`, and
each one starts a headless `kicad-cli api-server` on its board, makes its change in one commit and saves. `kicad_backend`
in `toolchain.yaml` picks the path: `auto` (the default) uses `pcbnew` wherever `kicad_python` still imports it, `swig`
and `ipc` force one. `doctor` says which it found.

The nightly PPA's `/usr/bin/kicad-cli-nightly` is a shell script that runs the real `kicad-cli` as a child without
`exec`, so stopping the process that was started leaves the server running. edaloop starts each api-server in its own
process group and stops the whole group, so `kicad_cli` can name that wrapper. Anything else that drives `kicad-cli api-server`
through it, kicad-python's `KiCad(headless=True)` included, leaves servers behind.

Until kicad-python 0.10 is on PyPI, build it from a checkout of
[kicad-python](https://gitlab.com/kicad/code/kicad-python) whose `kicad` submodule is at your KiCad's commit, with
`protoc` 25 or older (`grpcio-tools` 1.62 has one), and install it into edaloop's environment with
`uv pip install -e <checkout>`. `uv sync` removes it again, since edaloop can't declare it yet.

Placement runs on `fpmodel.py`, which reads footprints from their libraries and answers what placement asks of
them (pads and courtyards at a pose) as `pcbnew` does, with no KiCad. The board is then written as text, KiCad fills
its pours and saves it, and KiCad reads every footprint and pad back: one that isn't where placement put it fails the
build. Footprints never go through the API's `UpdateItems`, which on the nightly saves a turned footprint's texts at
the wrong angle ([KiCad #26164](https://gitlab.com/kicad/code/kicad/-/work_items/26164)). On every board tried, placement matches `pcbnew`'s to the micrometre, except where `pcbnew`'s own
nanometre rounding decides whether two courtyards exactly the clearance apart touch.

The EAGLE export reads the board through `boardread.py`, a read-only parse of the file, where there is no `pcbnew`.
Footprints come first from the libraries installed with the `kicad-cli` edaloop is set up with, so a board built for
KiCad 11 takes KiCad 11's footprints when KiCad 10 is installed too.

KiCad 11 also writes a footprint's place as `(transform ...)` rather than `(at ...)`. edaloop's readers and boardhand
take both, and a board goes to KiCadRoutingTools and to circuitRF, which read only `(at ...)`, as a copy written back
that way.

### Running in Docker

KiCad's official image has `kicad-cli`, `pcbnew`, the standard footprints and ngspice. `.github/workflows/ci.yml` runs the KiCad half of the flow in it: `doctor`, the tests, then building, grounding, checking and exporting `gain_block_demo`. That job is the reference for a working Linux setup. It doesn't route yet, because circuitRF and KiCadRoutingTools aren't installed in it. [feature-test.md](edaloop/docs/feature-test.md) records a run of every step those tools allow on `gain_block_demo`, with its results.

To use that image from a machine without KiCad, point edaloop at the wrappers in [`edaloop/tools/kicad-docker`](edaloop/tools/kicad-docker). `kicad-cli`, `kicad-python` and `ngspice` there each run the tool they're named after in CI's image. They mount your home folder, `/tmp`, the current folder and the checkout at the same paths inside, so the files edaloop hands over line up:

```yaml
kicad_cli: /path/to/edaloop/edaloop/tools/kicad-docker/kicad-cli
kicad_python: /path/to/edaloop/edaloop/tools/kicad-docker/kicad-python
ngspice: /path/to/edaloop/edaloop/tools/kicad-docker/ngspice
```

They need a running Docker daemon. Two settings change what they do:
- `EDALOOP_DOCKER_MOUNTS` adds more folders, colon-separated, for projects outside those four.
- `EDALOOP_KICAD_IMAGE` picks another image, for example a registry mirror.

Each call starts a container, so a full `make` takes longer than with KiCad installed.

KiCad's own footprint libraries stay inside the image, but the placer runs outside it. So the first build copies them out once, to `~/.cache/edaloop/kicad-docker/`, and searches that copy.

## Getting started

Install what the steps you want need: see [Requirements](#requirements). `doctor` checks each tool and tells you how to get the ones that are missing.

```bash
cd edaloop && uv sync && uv run edaloop doctor --fix
```

Try it with no KiCad files:

```bash
uv run edaloop bench
```

Or take the demo through the whole flow. `--quick` leaves out the three-solver EM check, so its result can't be released:

```bash
uv run edaloop make testbenches/gain_block_demo.yaml -o my_board --quick
```

For your own KiCad project, run these in its folder:

```bash
edaloop init
```

```bash
edaloop next
```

[`edaloop/README.md`](edaloop/README.md) lists every command, and [board-description.md](edaloop/docs/board-description.md) covers descriptions and placement. AI agents use the MCP server and [`SKILL.md`](edaloop/src/edaloop/agent/SKILL.md).

## What's in this repository

| Folder | What it is | Language |
|---|---|---|
| [`edaloop/`](edaloop/README.md) | The loop: evidence ledger, gate, checks, placement, by-class routing and MCP server | Python |
| [`boardfield/`](boardfield/README.md) | Current and temperature fields on a board's own copper, pours included | Rust, WGSL |
| [`boardhand/`](boardhand/README.md) | Guarded board edits over MCP, with revision checks and recoverable writes | Rust |
| [`edaloop/testbenches/`](edaloop/testbenches) | Board descriptions that run with no KiCad files | YAML |
| [`edaloop/evaluation/`](edaloop/evaluation/README.md) | 20 open production boards to test edaloop against, fetched at pinned commits | YAML |
| [`AGENTS.md`](AGENTS.md) | Instructions for AI coding agents working on this repository. `CLAUDE.md` links to it | Markdown |

No real board files are stored here. [Evaluation boards](edaloop/evaluation/README.md) stay in their own repositories under their own licences.

## Known limits

- **The placer isn't general.** It lays out RF cascades with taps and bias rails, one row per channel, and packs other parts on a shelf for the router.
- **Two test benches build on stand-in land patterns.** `lband_element` and `cband_element` name custom RF footprints that aren't in this repository. Without your own library in `--footprints`, they build on bundled stand-ins copied from KiCad's library, two of which guess the package. The build says so, and `project_files` holds a guessed package back from release. See [the stand-ins' README](edaloop/src/edaloop/data/footprints/README.md). `gain_block_demo` uses only KiCad's standard footprints.
- **Readings aren't measurements.** Part heat is an upper estimate, and stackups and heights are assumed unless you state them. Nothing has been held against a bench.
- **openEMS reads high on narrow coplanar lines.** Refining its grid doesn't close the gap, and the cause is unknown. See [openems-coupon-bias.md](edaloop/docs/openems-coupon-bias.md).
- **Some layout rules are measured, not enforced.** The router isn't forbidden from an RF part's pad gap, a limiter's pad field or a run alongside an RF line, though `rf_layout` reports each.

## Tests

```bash
cd edaloop && uv run --extra dev pytest
```

```bash
cd boardfield && cargo build --release
```

```bash
cd boardhand && cargo test
```

`boardfield` has an accuracy suite against closed forms, run from `edaloop/`:

```bash
uv run python benchmarks/thermal_validate.py /tmp/field-check
```

`boardhand`'s fixture tests skip unless `BOARDHAND_FIXTURE_SMALL` and `BOARDHAND_FIXTURE_LARGE` name KiCad boards. Any board works for the small one; the checks of the original private board's exact contents run only with `BOARDHAND_FIXTURE_SMALL_IS_ORIGINAL` set. CI uses the `gain_block_demo` board. Its tests check what it writes with KiCad when they find it, at macOS paths by default; set `BOARDHAND_TEST_KICAD_CLI` and `BOARDHAND_TEST_KICAD_PY` to use another install.

CI's `kicad` job runs the parts that need KiCad 10, in KiCad's own Docker image: `edaloop doctor`, the Python tests, a build and export of `gain_block_demo`, and `boardhand`'s tests against real `kicad-cli` and `pcbnew`.

## Acknowledgements

`boardhand` is inspired by [Konnect](https://github.com/mixelpixx/Konnect): replies that report what was observed, guarded writes, and a router round trip that can't lose copper. It's a separate implementation written from [its own spec](boardhand/SPEC.md).

## Licence

[MIT](LICENSE). The tools this drives have their own licences, and they run as separate programs. Palace's build includes ParMETIS, which limits commercial use. Check each tool's terms before relying on it commercially.
