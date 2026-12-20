"""What should happen next. This is the part an agent actually loops on."""
from __future__ import annotations

from .checks import REGISTRY, _lookup, gate_state, requirement_message
from .ledger import Evidence
from .project import Project

# Who may change the design to clear a failure. Checks measure; these act.
REMEDY = {
    "schematic_readability": "Resolve and show part values and MPNs, then separate overlapping fields.",
    "project_files": "Copy the .kicad_pro and library tables next to the board.",
    "capture": "Fix the .ato source (atopile skills), then rerun capture.",
    "erc": "Edit the schematic with the KiCad MCP or the ato source.",
    "drc": "Move copper with the KiCad MCP, or run `edaloop route`. Waive only with a named reviewer and reason.",
    "rf_path": "off_axis: change placement, since re-routing can't fix it. vias or over_floor: relay that net and lock it.",
    "placement": "Change placement, not routing: each finding names the part to move. An RF net over its floor has pads in the way or off its line; an escape crossing wants the part beside its own pin, in pin order; a limiter crossing wants the other net's parts moved so it crosses elsewhere. Rerun `edaloop critic` after each move, since it takes seconds.",
    "rf_preserved": "RF copper differs from the recorded baseline, whether a router or a hand edit changed it. Restore it, or discard the router result. If the change is meant, tell a person what it does and check it with impedance and em_hops.",
    "impedance": "A short low section named as a part's land is that pad, and usually a review note. Otherwise change width or gap at the reported location. Check against rf-board-design-lessons.",
    "impedance_2d": "Adjust trace width, pair gap, or dielectric spacing on the flagged layer so the 2D quasi-TEM Laplace Z0/Zdiff matches the target; cross-check with full-wave `impedance` / `em_crosscheck` before fab release.",
    "rf_reference": "Move the named net off the reference layer under the RF line, to another layer or round the line by more than reference_margin_mm. Don't move the RF line to dodge it.",
    "rf_layout": "Each finding names a rule in docs/rf-layout-rules.md. Fence gaps and holes: rerun `edaloop ground`, and if a stretch stays open, move what blocks its vias. Placement findings, such as pad gaps, taps and bypass order: change placement, then re-lay the RF.",
    "power": "Widen the named segment, add a parallel path or a pour, or move the load. A short neck between pads: read thermal_field before widening it. No rails described: a person states each rail's source and load currents under power.rails.",
    "pdn": "Add parallel multi-decade decoupling capacitance, lower mounting/via loop inductance (closer return vias), or stagger capacitor values to damp anti-resonance peaks below Z_target.",
    "thermal_field": "Hotspot or drop: add copper or vias where it names. Not converged or an energy error: refine dx_mm and rerun, since a bad solve is no reading. A missing supply_v or max_part_rise_c is a person's figure to state, not an agent's to choose.",
    "em_fast": "A trend reading only. Change width or gap and rerun, then confirm with em_crosscheck before believing a pass or a failure.",
    "em_hops_fast": "2.5D ABCD hop screen flagged low return loss; check wide pad capacitance (add In1.Cu antipad voids or narrow tap) and confirm with full 3D em_hops.",
    "em_hops": "Read the worst hop's return loss against its geometry: a pad wider than the line, a via or a tap stub. Change the land or the line, then rerun. Don't change the band or the solver to pass.",
    "spice": "A part with no model: add one to the registry with its provenance, or have a person state an exclusion. A measurement that didn't resolve: fix the bench's probe or the circuit, not the limit.",
    "rules": "Fix via/track/annular-ring geometry, offset the board off (0,0) onto a properly sized sheet, move non-VIPPO vias out of SMD pads, raise silkscreen to >=0.8128/0.127 mm, resolve 3D model paths & FPID libraries, and remove suppressed 'ignore' DRC severities in .kicad_pro.",
    "em_crosscheck": "Follow metrics.diagnosis: fix the named outlier solver and rerun, or change the cross-section if the verdict is design_off_target.",
    "cascade": "Change the stage table only with a datasheet or measurement behind it.",
    "hdi": "Fix microvia layer spans/stack depth or aspect ratio in layout/stackup, tune differential-pair skew (hdi.tune_pair_skew), or assign distinct zone priorities on overlapping copper pours. A bus line over its ps budget: tune the line (or the clock) the finding names. A declared pair not on the board: update the declaration or restore the nets.",
    "hsi_integrity": "Move interfering non-ground tracks or keepouts off the reference plane under HSI/clock traces, add companion GND return vias within 1.2 mm of transition vias, and increase 3W/5W spacing from parallel aggressors.",
    "emi": "Shrink SMPS hot-loop area and keep switch nodes off inner layers, route high-speed/RF/clock nets clear of split-plane gaps and isolation moats, tighten perimeter GND stitching vias below lambda_eff/20, shorten or backdrill resonant via stubs, and observe board-edge setback.",
    "pin_contracts": "Fix schematic/netlist pin wiring against the component datasheet (NC pins left open, regulator EN/MODE/FB roles, supervisor SENSE/MR thresholds, balun ports, RF chain endpoints). Neighbourhood findings name the passive to add or change: a per-pin decoupling cap, an output cap to reach the datasheet minimum, a bias/pull-up/strap resistor value, or an enable/UVLO divider whose trip point, abs max or rail margin is off. Give rail tolerances under pin_contracts: rails.",
    "copper_hygiene": "Run `edaloop fix-slivers <board>` to replace doubled-back tracks with perpendicular stubs, replace multi-spoke or parallel redundant power traces with solid copper fills, and keep switch-node copper on F.Cu.",
    "route_geometry": "Smooth sawtooth trace bursts with octilinear 45-degree segments, snap interior vertices onto the 0.025 mm grid, and exit SMD pads axially before chamfering.",
    "net_hygiene": "Connect the named pin to what it should drive or sense, or remove the net so the pin is unconnected (KiCad names it unconnected-...). Where the message says the datasheet lets the pin float, remove the net. Builders can call net_hygiene.lint_netmap on their net map before writing any file.",
    "retention": "Place a mounting-hole footprint at each standoff position the finding gives (from the module maker's drawing), with the drill and net it names, and move any part out of its keepout. No positions given: copy them from the drawing into mechanical.modules.",
    "isolation": "Move the named copper out of the barrier's gap on that layer (re-route, or pull back the pour), or move the named part out of the moat corridor. Only parts that cross the barrier by design (magnetics, a Bob Smith capacitor) belong in allowed_refs, and adding one is a person's decision.",
    "part_lifecycle": "Replace NRND/EOL/obsolete or unreleased components in the governed `.kicad_dbl`, `Datasheets.md`, or Remote Symbol Provider catalog. An NDA-only datasheet: choose a part whose datasheet the team can read, or, once an NDA is signed and the datasheet is in hand, set the part's `access: held` in the catalog or Datasheets.md.",
    "symbolic": "Adjust component values or feedback topology in the symbolic linear stage to satisfy gain, bandwidth, and LHP stability bounds.",
    "doc_hygiene": "Fill missing `MPN`/`Datasheet` fields, resolve stand-in ASSUMED footprints, and label test points cleanly in schematic/board properties.",
    "dft": "Add bottom-side or dedicated pogo testpoints on missing rails, enforce >= 1.9 mm probe pitch, and keep tall parts clear of probe targets.",
    "rigid_flex": "Move vias/pads out of flex bend zones, orient crossing traces perpendicular to the bend axis, and ensure bend radius meets IPC-2223.",
    "requirements": "Clear the stale or missed checks listed. A requirement changes only when a person changes it.",
}


def status(p: Project) -> dict:
    rows = gate_state(p)
    ready = all(r["state"] in ("pass", "warn") for r in rows)
    return {"project": p.name, "ready_to_release": ready, "gate": rows}


def next_action(p: Project) -> dict:
    """The first gated check that does not hold, in gate order, and what to do about it."""
    latest = p.ledger.latest()
    for row in gate_state(p):
        name, state = row["check"], row["state"]
        if state in ("empty", "unknown"):
            return {"action": "ask_person", "check": name, "question": row["summary"],
                    "do_not": "An agent mustn't choose what the gate holds."}
        if state in ("missing", "stale"):
            return {"action": "run_check", "check": name, "reason": f"{name} evidence is {state}",
                    "command": f"edaloop run {name}"}
        if state in ("fail", "error"):
            ev: Evidence = latest[name]
            live = [f for f in ev.findings if not f["waived_by"]][:10]
            step = {"action": "fix", "check": name, "state": state, "summary": ev.summary,
                    "findings": live, "remedy": REMEDY.get(name, ""), "then": f"edaloop run {name}"}
            if "diagnosis" in ev.metrics:
                step["diagnosis"] = ev.metrics["diagnosis"]
                decision = _needs_person(p, name, ev, live)
                if decision:
                    return decision
            return step
    return {"action": "release", "command": "edaloop release", "reason": "every gated check holds on these bytes"}


def _needs_person(p: Project, name: str, ev: Evidence, live: list) -> dict | None:
    """When the reference backs the agreeing solvers, the design is fine by every other method, and all that's left is a waiver.

    An agent can't grant one, so this hands the decision over instead of sending it round the same check again.
    """
    diagnosis = ev.metrics["diagnosis"]
    reference = ev.metrics.get("reference") or {}
    if diagnosis.get("verdict") != "outlier" or not reference.get("backs"):
        return None
    if set(reference["backs"]) != set(diagnosis.get("agreeing") or []):
        return None
    outliers = ", ".join(diagnosis["outliers"])
    # Each one is bound to the reading in front of the person, so a different reading later comes back to them.
    waivers = [{"match": f["id"], "message": f["message"], "by": "YOUR NAME", "reason": "YOUR REASON"} for f in live]
    limit = (p.section("em") or {}).get("max_spread_pct", 2)
    # The requirements this check's own readings miss would still hold the release, so they're offered too, quoted the same way.
    for req in (getattr(p, "cfg", None) or {}).get("requirements") or []:
        if str(req.get("metric", "")).startswith(f"{name}."):
            value = _lookup(ev.metrics, req["metric"].split(".", 1)[1])
            low, high = req.get("min"), req.get("max")
            if value is not None and not ((low is None or value >= low) and (high is None or value <= high)):
                waivers.append({"match": f"requirements:{req['id']}", "message": requirement_message(req, value),
                                "by": "YOUR NAME", "reason": "YOUR REASON"})
    spread = ev.metrics.get("all_spread_pct", ev.metrics["spread_pct"])
    return {"action": "ask_person", "check": name,
            "question": f"{outliers} disagrees with {', '.join(diagnosis['agreeing'])} by {spread}%, past the {limit}% limit. "
                        f"The 2D reference reads {reference['z0_ohm']} ohm, which backs the others. Waive it, or hold the release?",
            "findings": live, "diagnosis": diagnosis, "if_waived": {"add_to_edaloop_yaml": {"waivers": waivers}},
            "see": "docs/openems-coupon-bias.md", "do_not": "An agent mustn't add this waiver itself."}


def run_all(p: Project, stop_on_failure: bool = False, skip: tuple = (), progress=None) -> list[dict]:
    """Run missing or stale gated checks in order. Results already fresh are not recomputed. `progress` is told each check's name before it runs."""
    from .checks import run_check
    done = []
    for row in gate_state(p):
        if row["state"] in ("pass", "warn") or row["check"] in skip or row["check"] not in REGISTRY:
            continue
        if progress:
            progress(row["check"])
        ev = run_check(p, row["check"])
        done.append({"check": ev.check, "status": ev.status, "summary": ev.summary, "seconds": ev.seconds})
        if stop_on_failure and ev.status in ("fail", "error"):
            break
    return done


def describe_checks() -> dict:
    return {k: {"stage": v["stage"], "doc": v["doc"]} for k, v in REGISTRY.items()}
