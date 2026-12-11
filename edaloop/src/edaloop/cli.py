"""Command line. Every command takes --json so that scripts and agents get the same data as people."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import checks, controller, route, toolchain
from .project import Project, ProjectError
from .scripts.kicad_pcb import ChainSpecError


def _out(data, as_json, text):
    print(json.dumps(data, indent=1, default=str) if as_json else text(data))


def _table(rows, cols):
    widths = [max(len(c), *(len(str(r.get(c, ""))) for r in rows)) if rows else len(c) for c in cols]
    lines = ["  ".join(c.ljust(w) for c, w in zip(cols, widths))]
    lines += ["  ".join(str(r.get(c, "")).ljust(w) for c, w in zip(cols, widths)) for r in rows]
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="edaloop", description=__doc__)
    ap.add_argument("-C", "--project", default=".", help="project directory (default: here)")
    ap.add_argument("--json", action="store_true")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("doctor", help="run every external tool and report what works")
    d.add_argument("--fix", action="store_true", help="set up private shims under ~/.cache/edaloop")
    sub.add_parser("status", help="the gate, with staleness resolved against the current files")
    sub.add_parser("next", help="the one next action")
    r = sub.add_parser("run", help="run one or more checks, or 'all' for every missing or stale gated check")
    r.add_argument("check", nargs="+")
    r.add_argument("--variant", default=None, help="optional KiCad build variant name")
    rt = sub.add_parser("route", help="route the unlocked nets in isolated copies and rank the results")
    rt.add_argument("--runs", type=int, default=3)
    rt.add_argument("--passes", type=int, default=20)
    rt.add_argument("--by-class", action="store_true", help="route RF, then power, then signal, with a sensor after each")
    rt.add_argument("--router", choices=["auto", "boardroute", "krt", "freerouting"], default="auto",
                    help="routing engine for non-RF nets (auto uses KRT by default; boardroute uses native Rust PathFinder)")
    st = sub.add_parser("stage", help="run the sensors a routing stage names in edaloop.yaml, quickest first")
    st.add_argument("name")
    a = sub.add_parser("adopt", help="replace the project board with a tournament result")
    a.add_argument("--rank", type=int, default=0)
    sub.add_parser("release", help="export fabrication files if the gate holds")
    sub.add_parser("review", help="export schematic, renders, BOM and gate status for a person to review, with no Gerbers")
    rep = sub.add_parser("report", help="write the HTML scorecard")
    rep.add_argument("-o", "--output", default="scorecard.html")
    sub.add_parser("checks", help="list the available checks")
    cr = sub.add_parser("critic", help="read a placement for what it will cost to route, without routing it or writing the ledger")
    cr.add_argument("--board", type=Path, help="another placement of this project's board (default: the project's board)")
    sub.add_parser("init", help="wire this folder into the loop: project file, MCP servers, hook, skill")
    sub.add_parser("hook", help="for the Claude Code hook: report what a design edit made stale")
    tb = sub.add_parser("bench", help="run the written test benches, or the ones named, with no KiCad files")
    tb.add_argument("files", nargs="*", type=Path)
    bd = sub.add_parser("build", help="make a placed KiCad project from a written board description")
    bd.add_argument("bench", type=Path)
    bd.add_argument("-o", "--output", type=Path, required=True)
    bd.add_argument("--footprints", type=Path, action="append", default=[], help="folder holding extra .pretty libraries")
    mk = sub.add_parser("make", help="description to reviewed layout: build, ground, route, finish, every check, and a review folder")
    mk.add_argument("bench", type=Path)
    mk.add_argument("-o", "--output", type=Path, required=True)
    mk.add_argument("--footprints", type=Path, action="append", default=[], help="folder holding extra .pretty libraries")
    mk.add_argument("--quick", action="store_true", help="leave out the three-solver EM check, for iterating. Nothing can be released without it")
    mk.add_argument("--refine", action="store_true", help="run edaroute refine on the placement before ground and routing")
    mk.add_argument("--guidelines", type=Path, default=None, help="optional edaroute placement guidelines YAML")
    ev = sub.add_parser("eval", help="run the framework against known-good production boards and print a scorecard")
    ev.add_argument("samples", nargs="*", help="sample names from evaluation/samples.yaml, by default all of them")
    ev.add_argument("--level", choices=["describe", "checks", "regenerate"], default="describe", help="describe: import and read each board. checks: also run the checks on its released copper. regenerate: rebuild it from its netlist and compare")
    ev.add_argument("-o", "--output", type=Path, default=Path("evaluation-work"))
    me = sub.add_parser("mechanical", help="write an OpenSCAD test mount and case for this board, and render them if OpenSCAD is installed")
    me.add_argument("-o", "--output", type=Path, default=None, help="by default a mechanical folder in the project")
    me.add_argument("--no-render", action="store_true", help="write the .scad only")
    ex = sub.add_parser("export", help="write this board in KiCad 6.0 and EAGLE 7.7 formats, read each back, and report")
    ex.add_argument("--format", nargs="+", choices=["kicad6", "eagle"], default=None, help="by default, both")
    ex.add_argument("-o", "--output", type=Path, default=None, help="by default an export folder in the project")
    fz = sub.add_parser("fritzing", help="write a Fritzing part (.fzpz) for this board")
    fz.add_argument("-o", "--output", type=Path, default=None, help="by default a fritzing folder in the project")
    cm = sub.add_parser("compare", help="two boards side by side: size, RF length, vias, and whether they join the same pads")
    cm.add_argument("first", type=Path)
    cm.add_argument("second", type=Path)
    cm.add_argument("--rf-net", action="append", default=[], help="an RF net to compare by length. Repeat it, or leave it out to use the chains in the first board's edaloop.yaml")
    cm.add_argument("--semantic", action="store_true", help="run KiCAD-Prism-style semantic component/net/copper diff")
    dl = sub.add_parser("docs-lab", help="generate deterministic Net-Class Atlas, Connector ICD, and Mechanical Outline HTML+SVG sheets")
    dl.add_argument("-o", "--output", type=Path, default=None, help="output folder (default: <project>/docs_lab)")
    dl.add_argument("--theme", choices=["light", "dark", "blueprint"], default="light")
    dl.add_argument("--step-dir", type=Path, action="append", default=[], help="directory of 3D .step/.stp models for orthographic projection")
    dl.add_argument("--pdf", action="store_true", help="also render multi-page A3 fabrication_pack.pdf via Chrome/WeasyPrint")
    js = sub.add_parser("jobset", help="write (and optionally run) a native KiCad .kicad_jobset file for outputs")
    js.add_argument("-o", "--output", type=Path, default=None, help="output .kicad_jobset path")
    js.add_argument("--variant", default=None, help="optional build variant name")
    js.add_argument("--run", action="store_true", help="execute via kicad-cli jobset run after writing")
    ds = sub.add_parser("describe", help="write a board description from an existing KiCad schematic or board")
    ds.add_argument("schematic", type=Path, help=".kicad_sch, or a .kicad_pcb when there is no schematic, as with an atopile build")
    ds.add_argument("-o", "--output", type=Path, required=True)
    ds.add_argument("--band-mhz", type=float, nargs=2, required=True, metavar=("LOW", "HIGH"))
    ds.add_argument("--name", help="board name, by default the schematic's")
    ds.add_argument("--chains-hint", type=Path, help="a YAML list of connector pairs each RF path runs between, such as [[J1, J2], [J3, J4]], for a board with too many routes to search")
    ds.add_argument("--ports", nargs=2, action="append", metavar=("NET_IN", "NET_OUT"),
                    help="for a module with no connectors, such as an atopile layout: the nets where an RF path enters and leaves it. Repeat it for each path")
    ds.add_argument("--ports-file", type=Path, help="the same as a YAML list of net pairs, such as [[RF_IN, RF_OUT]]")
    ds.add_argument("--ground", metavar="NET", help="the ground net, when it isn't called GND, such as an atopile layout's lv. The description calls it GND")
    cc = sub.add_parser("convert-chains", help="turn a Python chain spec (chains.py) into the YAML one edaloop reads")
    cc.add_argument("chains", help="the .py chain spec")
    cc.add_argument("-o", "--output", help="the .yaml to write (default: beside it)")
    sub.add_parser("ground", help="place ground vias at ground pads, before routing")
    fi = sub.add_parser("finish", help="adopt the by-class route, add the RF fence and stitching, and refill. It stops if the board "
                                       "changed since the route read it, so that nothing done to it after the route is lost")
    fi.add_argument("--as-is", action="store_true", help="finish the board as it is, without copying the by-class route over it")
    ha = sub.add_parser("hdi-audit", help="audit a .kicad_pcb for HDI vias, diff-pair skew, and zone priority collisions")
    ha.add_argument("board", type=Path)
    ha.add_argument("--config", type=Path, help="optional YAML/JSON HDI configuration")
    fs = sub.add_parser("fix-slivers", help="find same-net copper slivers and replace doubled-back tracks with perpendicular stubs")
    fs.add_argument("board", type=Path)
    fs.add_argument("--out", type=Path, help="write the fixed board here instead of in place")
    fs.add_argument("--check", action="store_true", help="only report the slivers, with their positions")
    fs.add_argument("--drc", type=Path, help="KiCad DRC JSON report, so its unlocated slivers point at candidates on their layer")
    ru = sub.add_parser("rules", help="fab and assembly house rules: list, build from your own copy of a house's document, show")
    ru.add_argument("rules_args", nargs=argparse.REMAINDER, help="list | build | derive | show | check; `edaloop rules -h` for each")
    args = ap.parse_args(argv)
    if args.cmd == "rules":
        from .houserules import cli as rules_cli
        return rules_cli.main(args.rules_args, as_json=args.json)

    try:
        if args.cmd == "doctor":
            if args.fix:
                print("\n".join(toolchain.fix()), file=sys.stderr)
            probes = [p.__dict__ for p in toolchain.doctor()]
            for row in probes:
                row["state"] = "ok" if row["ok"] else "MISSING"
            _out(probes, args.json, lambda x: _table(x, ["name", "state", "role", "detail", "fix"]))
            return 0
        if args.cmd == "checks":
            _out(controller.describe_checks(), args.json,
                 lambda x: "\n".join(f"{k:15} {v['stage']:9} {v['doc']}" for k, v in x.items()))
            return 0
        if args.cmd == "init":
            from .scaffold import init
            _out(init(Path(args.project)), True, str)
            return 0
        if args.cmd == "convert-chains":
            from .scaffold import convert_chains
            _out(convert_chains(Path(args.chains), Path(args.output) if args.output else None), True, str)
            return 0
        if args.cmd == "hook":
            from .scaffold import hook_message
            msg = hook_message(Path(args.project).resolve(), json.load(sys.stdin))
            if msg:
                print(json.dumps(msg))
            return 0
        if args.cmd == "bench":
            import tempfile

            from . import testbench
            with tempfile.TemporaryDirectory() as tmp:
                data = [testbench.run(testbench.find(str(f)), Path(tmp)) for f in (args.files or testbench.available())]
            rows = [{"bench": b["bench"], **r} for b in data for r in b["checks"]]
            _out(data, args.json, lambda _: _table(rows, ["bench", "check", "status", "detail"]))
            return 0 if data and all(b["ok"] for b in data) else 1
        if args.cmd == "eval":
            from . import evaluate
            card = evaluate.run(args.samples, args.output, args.level)
            _out(card, True, str)
            return 0
        if args.cmd == "compare":
            from . import compare as comparing
            if args.semantic:
                _out(comparing.semantic_diff(args.first, args.second), True, str)
                return 0
            nets = args.rf_net
            if not nets and (args.first.parent / "edaloop.yaml").exists():
                nets = checks._chain_nets(Project(args.first.parent))
            _out(comparing.compare(args.first, args.second, nets), True, str)
            return 0
        if args.cmd == "docs-lab":
            from . import docs_lab
            p = Project(Path(args.project))
            rf_nets = set(checks._chain_nets(p)) if p.section("rf").get("chains") and (p.root / p.section("rf")["chains"]).exists() else set()
            pwr_nets = {str(r.get("net")) for r in (p.section("power").get("rails") or []) if r.get("net")}
            res = docs_lab.generate_docs_lab(
                p.board,
                args.output or (p.root / "docs_lab"),
                theme=args.theme,
                rf_nets=rf_nets,
                clock_nets=set(p.section("route").get("hsi_clocks") or ()),
                power_nets=pwr_nets,
                heights=p.section("mechanical").get("part_height_mm") or {},
                step_dirs=args.step_dir,
                pdf=bool(args.pdf),
            )
            _out(res, True, str)
            return 1 if args.pdf and not (res.get("pdf_export") or {}).get("ok") else 0
        if args.cmd == "jobset":
            from . import jobset
            p = Project(Path(args.project))
            jpath = args.output or (p.root / f"{p.name}.kicad_jobset")
            jobset.write_jobset(jpath, p.name, variant=args.variant)
            res = {"jobset": str(jpath), "variant": args.variant}
            if args.run:
                res["run"] = jobset.run_jobset(jpath, p.project_file)
            _out(res, True, str)
            return 0 if not args.run or res["run"]["ok"] else 1
        if args.cmd == "describe":
            import tempfile

            from . import describe as described
            with tempfile.TemporaryDirectory() as tmp:
                try:
                    pairs = described.load_pairs(args.chains_hint) if args.chains_hint else None
                    ports = [*(args.ports or []), *(described.load_pairs(args.ports_file, "ports") if args.ports_file else [])] or None
                    result = described.describe_schematic(args.schematic, args.name or args.schematic.stem, list(args.band_mhz), args.output, Path(tmp),
                                                          pairs=pairs, ports=ports, ground=args.ground)
                except described.DescribeError as e:
                    print(f"edaloop: {e}", file=sys.stderr)
                    return 1
            _out(result, True, str)
            return 0
        if args.cmd == "make":
            from . import boardgen
            result = boardgen.make(args.bench, args.output, args.footprints, args.quick,
                                   refine=args.refine, guidelines=args.guidelines)
            _out(result, True, str)
            return 0 if result.get("made") else 1
        if args.cmd == "fritzing":
            from . import fritzing
            result = fritzing.export(Project(Path(args.project)), args.output)
            _out(result, True, str)
            return 0 if not result["problems"] else 1
        if args.cmd == "export":
            from . import export
            result = export.run(Project(Path(args.project)), args.format, args.output)
            _out(result, True, str)
            return 0 if result["ok"] else 1
        if args.cmd == "mechanical":
            from . import mechanical
            p = Project(Path(args.project))
            result = mechanical.build(p, args.output, render=not args.no_render)
            _out(result, True, str)
            return 0 if not result.get("problems") else 1
        if args.cmd == "hdi-audit":
            import yaml

            from . import hdi
            from .pcbfile import Board
            cfg = yaml.safe_load(args.config.read_text()) if args.config else {}
            metrics, findings = hdi.audit(Board(args.board), cfg)
            payload = {"board": str(args.board), "metrics": metrics,
                       "findings": [{"id": i, "message": m, "severity": s} for i, m, s in findings]}
            _out(payload, args.json, lambda d: (
                f"vias: {d['metrics']['vias']}\ndiff_pairs: {d['metrics']['diff_pairs']['pair_count']} pairs "
                f"(max skew {d['metrics']['diff_pairs']['max_skew_mm']} mm)\n"
                f"zone_collisions: {d['metrics']['zones']['collision_count']}"
                + "".join(f"\n  {f['severity']}: {f['message']}" for f in d["findings"][:25])
            ))
            return 1 if any(f["severity"] == "error" for f in payload["findings"]) else 0
        if args.cmd == "fix-slivers":
            from . import copper_hygiene
            from .pcbfile import Board
            if args.check:
                import json as _json
                drc = _json.loads(args.drc.read_text()) if args.drc else None
                metrics, findings = copper_hygiene.audit(Board(args.board), drc_report=drc)
                payload = {"board": str(args.board), "metrics": metrics,
                           "findings": [{"id": i, "message": m, "severity": s} for i, m, s in findings]}
                _out(payload, args.json, lambda d: (f"slivers: {d['metrics']['slivers']}, candidates: {d['metrics']['candidates']}, "
                     f"unfilled: {d['metrics']['unfilled']}, plain wedges: {d['metrics']['wedges']}")
                     + "".join(f"\n  {f['message']}" for f in d["findings"][:50]))
                return 1 if any(s == "error" for _i, _m, s in findings) else 0
            result = copper_hygiene.fix_board(args.board, args.out)
            _out(result, args.json, lambda d: f"fixed {d['changed']} wedge(s) -> {d['out']}"
                 + (f" ({d['slivers_left']} sliver(s) left)" if d.get("slivers_left") else ""))
            return 0
        if args.cmd == "build":
            from . import boardgen
            result = boardgen.build(args.bench, args.output, args.footprints)
            _out(result, True, str)
            return 0
        p = Project(Path(args.project))
        if args.cmd == "ground":
            from . import ground
            _out(ground.pad_vias(p), True, str)
            return 0
        if args.cmd == "finish":
            from . import ground
            try:
                _out(ground.finish(p, as_is=args.as_is), True, str)
            except ground.FinishRefused as e:
                print(f"edaloop: {e}", file=sys.stderr)
                return 2
            return 0
        if args.cmd == "critic":
            c = checks.placement_critique(p, args.board)
            data = {"cost": c.cost, "metrics": c.metrics, "findings": [{"id": i, "message": m, "severity": s} for i, m, s in c.findings]}
            _out(data, args.json, lambda x: f"cost {x['cost']}\n" + "\n".join(
                f"{k}: {v}" for k, v in x["metrics"].items() if not isinstance(v, (dict, str))) + "".join(
                f"\n  {f['severity']}: {f['message']}" for f in x["findings"]))
            return 1 if any(f["severity"] == "error" for f in data["findings"]) else 0
        if args.cmd == "status":
            data = controller.status(p)
            _out(data, args.json, lambda x: _table(x["gate"], ["check", "stage", "state", "summary"])
                 + f"\n\nready to release: {x['ready_to_release']}")
        elif args.cmd == "next":
            _out(controller.next_action(p), True, str)
        elif args.cmd == "run":
            with toolchain.ipc_session():
                if len(args.check) == 1 and args.check[0] == "all":
                    data = controller.run_all(p)
                    _out(data, args.json, lambda x: _table(x, ["check", "status", "seconds", "summary"]))
                elif len(args.check) == 1:
                    ev = checks.run_check(p, args.check[0], variant=args.variant) if args.variant is not None else checks.run_check(p, args.check[0])
                    _out(ev.__dict__, args.json, lambda e: f"{e['check']}: {e['status']} - {e['summary']}" + "".join(
                        f"\n  {'waived ' if f['waived_by'] else ''}{f['severity']}: {f['message']}" for f in e['findings'][:25]))
                    return 0 if ev.status in ("pass", "warn") else 1
                else:
                    for n in args.check:
                        checks.require_check(n)
                    data = [checks.run_check(p, n, variant=args.variant) if args.variant is not None else checks.run_check(p, n) for n in args.check]
                    rows = [{"check": e.check, "status": e.status, "seconds": e.seconds, "summary": e.summary} for e in data]
                    _out(rows if args.json else rows, args.json, lambda x: _table(x, ["check", "status", "seconds", "summary"]))
                    return 0 if all(e.status in ("pass", "warn") for e in data) else 1
        elif args.cmd == "stage":
            names = (p.section("stages") or {}).get(args.name)
            if not names:
                raise ProjectError(f"edaloop.yaml has no stage named {args.name}")
            for n in names:  # refuse a misspelt stage before any of it runs
                checks.require_check(n)
            data = [checks.run_check(p, n) for n in names]
            rows = [{"check": e.check, "status": e.status, "seconds": e.seconds, "summary": e.summary} for e in data]
            _out(rows, args.json, lambda x: _table(x, ["check", "status", "seconds", "summary"]))
            return 0 if all(e.status in ("pass", "warn") for e in data) else 1
        elif args.cmd == "route" and args.by_class:
            from . import route_classes
            rf = p.section("rf")
            cfg = p.section("route")
            data = route_classes.route(p.board, p.root / rf["chains"], p.section("power").get("rails", []),
                                       p.root / ".edaloop" / "route_classes", list(cfg.get("keep_nets") or ["GND"]),
                                       max_rise_c=float(p.section("power").get("max_rise_c", 10)),
                                       rf_target_ohm=float((rf.get("impedance") or {}).get("target", 50)),
                                       reference_layers=tuple(cfg.get("reference_layers") or ("In1.Cu",)),
                                       power_layers=tuple(cfg["power_layers"]) if cfg.get("power_layers") else None,
                                       layer_costs=cfg.get("layer_costs"),
                                       router=getattr(args, "router", cfg.get("router", "auto")))
            _out(data, True, str)
        elif args.cmd == "route":
            data = route.tournament(p, args.runs, args.passes)
            cols = ["name", "admissible", "unconnected", "errors", "rf_lost", "rf_added_mm", "ground_vias", "vias", "track_mm", "seconds"]
            _out(data, args.json, lambda x: _table([x["baseline"], *x["ranked"]], cols)
                 + f"\n\nfailed runs: {len(x['failed'])}\nrouters: {x['verdict']['reasons']}")
        elif args.cmd == "adopt":
            _out(route.adopt(p, args.rank), True, str)
        elif args.cmd == "review":
            _out(checks.review_pack(p), True, str)
        elif args.cmd == "release":
            with toolchain.ipc_session():
                data = checks.release(p)
            _out(data, True, str)
            return 0 if data["released"] else 1
        elif args.cmd == "report":
            from .report import write_report
            out = write_report(p, p.root / args.output)
            print(out)
        return 0
    except (ProjectError, ChainSpecError, FileExistsError, toolchain.ToolMissing) as e:
        print(f"edaloop: {e}", file=sys.stderr)
        if args.json and getattr(e, "detail", None):
            # A refusal with data behind it, such as a build's outline overflow, gives scripts the numbers rather than the prose.
            _out({"error": str(e), "detail": e.detail}, True, str)
        return 2


if __name__ == "__main__":
    sys.exit(main())
