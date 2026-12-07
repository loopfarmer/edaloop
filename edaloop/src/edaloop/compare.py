"""Two boards side by side: is what the flow made as good as the board it stands against?

Reads the files only. It's for a generated board against a hand-routed one of the same design, so it first says whether they are the same design.
"""
from __future__ import annotations

import math
from collections import Counter
from pathlib import Path

from .pcbfile import Board, _child, _children, _val, footprint_pose
from .thermal import _edge_bbox


def _facts(path: Path, rf_nets: list[str]) -> dict:
    board = Board(path)
    x1, y1, x2, y2 = _edge_bbox(board)
    length: dict[str, float] = {}
    vias: dict[str, int] = {}
    for t in board.tracks:
        if t.kind == "via":
            vias[t.net] = vias.get(t.net, 0) + 1
        else:
            length[t.net] = length.get(t.net, 0.0) + math.hypot(t.end[0] - t.start[0], t.end[1] - t.start[1])
    nets: dict[str, set] = {}
    for p in board.all_pads():
        if p["net"] and not p["net"].startswith("unconnected-"):
            nets.setdefault(p["net"], set()).add(p["name"])
    return {"size_mm": [round(x2 - x1, 2), round(y2 - y1, 2)], "area_mm2": round((x2 - x1) * (y2 - y1), 1), "copper_mm": round(sum(length.values()), 1),
            "vias": sum(vias.values()), "ground_vias": vias.get("GND", 0), "rf_mm": {n: round(length.get(n, 0.0), 2) for n in rf_nets},
            "rf_vias": sum(vias.get(n, 0) for n in rf_nets), "nets": nets}


def compare(first: Path, second: Path, rf_nets: list[str] | None = None) -> dict:
    """Facts for each board and the differences that matter. Nets that differ mean the two aren't the same design, and lengths then don't compare."""
    nets = list(rf_nets or [])
    a, b = _facts(first, nets), _facts(second, nets)
    a_nets, b_nets = a.pop("nets"), b.pop("nets")
    # Names can differ between flows, so a connection is the same if the same pads are joined. Only ground-free nets are compared by pads.
    a_sets = {frozenset(v) for v in a_nets.values()}
    b_sets = {frozenset(v) for v in b_nets.values()}
    only_a = sorted(n for n, v in a_nets.items() if frozenset(v) not in b_sets)
    only_b = sorted(n for n, v in b_nets.items() if frozenset(v) not in a_sets)
    a_rf, b_rf = sum(a["rf_mm"].values()), sum(b["rf_mm"].values())
    return {"first": str(first), "second": str(second), "same_connections": not only_a and not only_b,
            "nets_only_in_first": only_a, "nets_only_in_second": only_b, "first_board": a, "second_board": b,
            "rf_net_changes_mm": {n: round(a["rf_mm"][n] - b["rf_mm"][n], 2) for n in nets if abs(a["rf_mm"][n] - b["rf_mm"][n]) >= 0.01},
             "difference": {"rf_mm": round(a_rf - b_rf, 2), "rf_vias": a["rf_vias"] - b["rf_vias"], "area_mm2": round(a["area_mm2"] - b["area_mm2"], 1),
                            "copper_mm": round(a["copper_mm"] - b["copper_mm"], 1), "vias": a["vias"] - b["vias"]}}


def _board_snapshot(path: Path) -> dict:
    """Extract semantic component, net, copper, zone, and stackup entities keyed cleanly."""
    b = Board(path)
    comps: dict[str, dict] = {}
    uuids: list[str] = []
    for node in b.tree:
        if not (isinstance(node, list) and node and node[0] == "footprint"):
            continue
        ref = ""
        val = ""
        for pr in _children(node, "property"):
            if len(pr) >= 3 and pr[1] == "Reference":
                ref = str(pr[2])
            elif len(pr) >= 3 and pr[1] == "Value":
                val = str(pr[2])
        if not ref:
            ref = str(_val(node, "fp_text", "?"))
        fp_name = str(node[1]) if len(node) > 1 and isinstance(node[1], str) else ""
        fx, fy, rot = footprint_pose(node)
        lyr = str(_val(node, "layer", "F.Cu"))
        uid = str(_val(node, "uuid", ""))
        if uid:
            uuids.append(uid)
        attr = _child(node, "attr")
        dnp = bool(attr and "dnp" in [str(x).lower() for x in attr[1:]])
        comps[ref] = {
            "x": round(fx, 3),
            "y": round(fy, 3),
            "rot": round(rot, 2),
            "layer": lyr,
            "footprint": fp_name,
            "value": val,
            "dnp": dnp,
            "uuid": uid,
        }

    nets: dict[str, list[str]] = {}
    for p in b.all_pads():
        if p["net"]:
            nets.setdefault(p["net"], []).append(p["name"])
    nets_sorted = {n: sorted(v) for n, v in nets.items()}

    trk_len: dict[str, float] = {}
    trk_layers: dict[str, set[str]] = {}
    via_cnt: dict[str, int] = {}
    for t in b.tracks:
        if t.kind == "via":
            via_cnt[t.net] = via_cnt.get(t.net, 0) + 1
        else:
            trk_len[t.net] = trk_len.get(t.net, 0.0) + math.hypot(t.end[0] - t.start[0], t.end[1] - t.start[1])
            trk_layers.setdefault(t.net, set()).add(t.layer)

    zones = sorted(
        (z["name"] or z["net"], tuple(sorted(z["layers"])), bool(z["is_keepout"]))
        for z in b.zones()
    )
    dup_uuids = sorted(u for u, c in Counter(uuids).items() if c > 1)
    return {
        "components": comps,
        "nets": nets_sorted,
        "track_mm": {k: round(v, 3) for k, v in trk_len.items()},
        "track_layers": {k: sorted(v) for k, v in trk_layers.items()},
        "vias": via_cnt,
        "zones": zones,
        "stackup": b.stackup_digest(),
        "dup_uuids": dup_uuids,
    }


def semantic_diff(first: Path, second: Path) -> dict:
    """Compare two `.kicad_pcb` files with `KiCAD-Prism`–style lifecycle & electrical classification.

    Lifecycle kinds: `added`, `removed`, `modified`, `collision`, `duplicate_uuid`.
    Domains: `component`, `net`, `track`, `via`, `zone`, `stackup`.
    Classifies changes as `electrical` vs `graphical_noise`.
    """
    a = _board_snapshot(first)
    b = _board_snapshot(second)
    changes: list[dict] = []

    def emit(kind: str, domain: str, item: str, detail: str, *, electrical: bool = True):
        changes.append({
            "kind": kind,
            "domain": domain,
            "item": item,
            "detail": detail,
            "classification": "electrical" if electrical else "graphical_noise",
        })

    for uid in b["dup_uuids"]:
        emit("duplicate_uuid", "component", uid, "duplicate UUID in target board", electrical=False)

    # Components
    all_refs = sorted(set(a["components"]) | set(b["components"]))
    for ref in all_refs:
        ca, cb = a["components"].get(ref), b["components"].get(ref)
        if ca is None:
            emit("added", "component", ref, f"added {cb['footprint']} at ({cb['x']}, {cb['y']})")
        elif cb is None:
            emit("removed", "component", ref, f"removed {ca['footprint']}")
        else:
            diffs = []
            elec = False
            for k in ("layer", "footprint", "value", "dnp", "x", "y", "rot"):
                if ca[k] != cb[k]:
                    diffs.append(f"{k}: {ca[k]} -> {cb[k]}")
                    elec = True
            if diffs:
                emit("modified", "component", ref, "; ".join(diffs), electrical=elec)

    # Component center collision sanity check on target board
    pos_seen: dict[tuple[float, float, str], str] = {}
    for ref, cb in sorted(b["components"].items()):
        key = (round(cb["x"], 2), round(cb["y"], 2), cb["layer"])
        if key in pos_seen:
            emit("collision", "component", ref, f"coincident origin with {pos_seen[key]} on {cb['layer']}")
        else:
            pos_seen[key] = ref

    # Nets & copper
    for net in sorted(set(a["nets"]) | set(b["nets"])):
        pa, pb = a["nets"].get(net), b["nets"].get(net)
        if pa is None:
            emit("added", "net", net, f"added net ({len(pb)} pads)")
        elif pb is None:
            emit("removed", "net", net, f"removed net ({len(pa)} pads)")
        elif pa != pb:
            emit("modified", "net", net, f"pads changed ({len(pa)} -> {len(pb)})")

    for net in sorted(set(a["track_mm"]) | set(b["track_mm"])):
        la, lb = a["track_mm"].get(net, 0.0), b["track_mm"].get(net, 0.0)
        lya, lyb = a["track_layers"].get(net, []), b["track_layers"].get(net, [])
        if abs(la - lb) >= 0.01 or lya != lyb:
            emit("modified", "track", net, f"length {la:.2f} -> {lb:.2f} mm, layers {lya} -> {lyb}")

    for net in sorted(set(a["vias"]) | set(b["vias"])):
        va, vb = a["vias"].get(net, 0), b["vias"].get(net, 0)
        if va != vb:
            emit("modified", "via", net, f"vias {va} -> {vb}")

    if a["zones"] != b["zones"]:
        emit("modified", "zone", "zones", f"zone definitions changed ({len(a['zones'])} -> {len(b['zones'])})")
    if a["stackup"] != b["stackup"]:
        emit("modified", "stackup", "stackup", "stackup digest changed")

    by_kind = dict(Counter(c["kind"] for c in changes))
    by_domain = dict(Counter(c["domain"] for c in changes))
    return {
        "first": str(first),
        "second": str(second),
        "changed": bool(changes),
        "total_changes": len(changes),
        "electrical_changes": sum(1 for c in changes if c["classification"] == "electrical"),
        "by_kind": by_kind,
        "by_domain": by_domain,
        "changes": changes,
    }
