"""HDI and mixed-signal audits and constraint-driven diff-pair helpers: microvia/buried-via spans,
differential-pair length/skew/via-balance, same-layer zone priority collisions, and coupled-pair routing.
"""
from __future__ import annotations

import math
import re

from shapely.geometry import Polygon

from .pcbfile import Board, Track

_PAIR_SUFFIXES = (("_P", "_N"), ("_DP", "_DN"), ("+", "-"))


def _layer_index_map(board: Board) -> dict[str, int]:
    layers = board.copper_layers()
    if layers:
        return {name: i for i, name in enumerate(layers)}
    # Fallback when the board only lists a setup stackup or standard 2-layer names.
    seen = [k[0] for k in board.dielectric_gaps_mm()]
    ordered = list(dict.fromkeys(seen)) or ["F.Cu", "B.Cu"]
    return {name: i for i, name in enumerate(ordered)}


def _span_gap_mm(a: str, b: str, idx: dict[str, int], gaps: dict[tuple[str, str], float]) -> float | None:
    if (a, b) in gaps:
        return gaps[(a, b)]
    if a not in idx or b not in idx:
        return None
    ia, ib = sorted((idx[a], idx[b]))
    rev = {v: k for k, v in idx.items()}
    total = 0.0
    for k in range(ia, ib):
        pair = (rev[k], rev[k + 1])
        if pair not in gaps:
            return None
        total += gaps[pair]
    return total


def _via_stacks(micros: list[Track], tol_mm: float = 0.02) -> dict[tuple[float, float], list[Track]]:
    """Cluster microvias whose centres fall within `tol_mm` of each other."""
    cell = max(tol_mm, 1e-4)
    buckets: dict[tuple[int, int], list[Track]] = {}
    for v in micros:
        bx, by = int(round(v.start[0] / cell)), int(round(v.start[1] / cell))
        buckets.setdefault((bx, by), []).append(v)
    visited: set[int] = set()
    stacks: dict[tuple[float, float], list[Track]] = {}
    for i, v in enumerate(micros):
        if i in visited:
            continue
        cluster = [v]
        visited.add(i)
        queue = [v]
        while queue:
            cur = queue.pop()
            cx, cy = int(round(cur.start[0] / cell)), int(round(cur.start[1] / cell))
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for other in buckets.get((cx + dx, cy + dy), []):
                        oid = id(other)
                        if any(id(x) == oid for x in cluster):
                            continue
                        if math.dist(cur.start, other.start) <= tol_mm:
                            cluster.append(other)
                            queue.append(other)
        for j, m in enumerate(micros):
            if any(id(x) == id(m) for x in cluster):
                visited.add(j)
        stacks[(round(v.start[0], 3), round(v.start[1], 3))] = cluster
    return stacks


def audit_vias(board: Board, cfg: dict | None = None) -> tuple[dict, list[tuple]]:
    """Audit through, blind/buried, and microvias for span legality, aspect ratio, and stack depth."""
    c = dict(cfg or {})
    max_aspect = float(c.get("max_microvia_aspect", 1.0))
    max_stacked = int(c.get("max_stacked_microvias", 2))
    stacked_sev = str(c.get("stacked_severity", "error"))
    min_drill = c.get("min_blind_drill_mm")
    idx = _layer_index_map(board)
    gaps = board.dielectric_gaps_mm()
    vias = [t for t in board.tracks if t.kind == "via"]
    through = [v for v in vias if v.via_type == "through"]
    blind = [v for v in vias if v.via_type == "blind"]
    micro = [v for v in vias if v.via_type == "micro"]
    findings: list[tuple] = []
    worst_aspect = 0.0

    for v in micro:
        x, y = round(v.start[0], 3), round(v.start[1], 3)
        if len(v.layers) >= 2 and v.layers[0] in idx and v.layers[1] in idx:
            span = abs(idx[v.layers[0]] - idx[v.layers[1]])
            if span != 1:
                findings.append(("hdi:via:micro_span",
                                 f"microvia on {v.net} at ({x}, {y}) spans {v.layers[0]}..{v.layers[1]} ({span} layers; must be 1)",
                                 "error"))
            gap = _span_gap_mm(v.layers[0], v.layers[1], idx, gaps)
            if gap is not None and v.drill > 0:
                aspect = gap / v.drill
                worst_aspect = max(worst_aspect, aspect)
                if aspect > max_aspect + 1e-6:
                    findings.append(("hdi:via:micro_aspect",
                                     f"microvia on {v.net} at ({x}, {y}) aspect ratio {aspect:.2f} exceeds {max_aspect:.2f} "
                                     f"(dielectric {gap:.3f} mm / drill {v.drill:.3f} mm)",
                                     "error"))

    for v in blind:
        x, y = round(v.start[0], 3), round(v.start[1], 3)
        if len(v.layers) >= 2 and v.layers[0] == v.layers[1]:
            findings.append(("hdi:via:invalid_span",
                             f"blind/buried via on {v.net} at ({x}, {y}) starts and ends on {v.layers[0]}",
                             "error"))
        if min_drill is not None and v.drill < float(min_drill) - 1e-6:
            findings.append(("hdi:via:drill_min",
                             f"blind/buried via on {v.net} at ({x}, {y}) drill {v.drill:.3f} mm below min {float(min_drill):.3f} mm",
                             "error"))

    stacks = _via_stacks(micro)
    stacked_max = 0
    for (sx, sy), group in stacks.items():
        spans = {tuple(sorted((idx[v.layers[0]], idx[v.layers[1]]))) for v in group
                 if len(v.layers) >= 2 and v.layers[0] in idx and v.layers[1] in idx}
        depth = len(spans) if spans else len(group)
        stacked_max = max(stacked_max, depth)
        if depth > max_stacked:
            findings.append(("hdi:via:stacked_depth",
                             f"{depth} stacked microvias at ({sx}, {sy}) exceeds max_stacked_microvias={max_stacked}",
                             stacked_sev))

    metrics = {
        "through": len(through),
        "blind_buried": len(blind),
        "micro": len(micro),
        "stacked_max": stacked_max,
        "max_microvia_aspect": round(worst_aspect, 3),
    }

    # Through-via drill aspect ratio (IPC-6012 standard fab ceiling ~10:1).
    max_through_aspect = float(c.get("max_through_aspect", 10.0))
    board_h = board.stackup_thickness_mm() or board.board_height_mm()
    worst_through_aspect = 0.0
    if board_h and board_h > 0:
        for v in through:
            if v.drill > 0:
                ar = board_h / v.drill
                worst_through_aspect = max(worst_through_aspect, ar)
                if ar > max_through_aspect + 1e-6:
                    x, y = round(v.start[0], 3), round(v.start[1], 3)
                    findings.append((
                        "hdi:via:through_aspect",
                        f"through via on {v.net} at ({x}, {y}) aspect ratio {ar:.2f}:1 exceeds {max_through_aspect:.2f}:1 "
                        f"(thickness {board_h:.3f} mm / drill {v.drill:.3f} mm)",
                        str(c.get("through_aspect_severity", "warning")),
                    ))
    metrics["max_through_aspect_ratio"] = round(worst_through_aspect, 3)

    # High-speed through-via stub length & quarter-wave resonance audit.
    max_stub_mm = c.get("max_stub_mm")
    max_sig_ghz = c.get("max_signal_ghz")
    if max_stub_mm is not None or max_sig_ghz is not None:
        stub_limit = float(max_stub_mm if max_stub_mm is not None else 0.25)
        hsi_nets = set(c.get("hsi_nets") or ())
        for pair in (c.get("diff_pairs") or ()):
            hsi_nets.add(str(pair.get("pos", "")))
            hsi_nets.add(str(pair.get("neg", "")))
        hsi_nets.discard("")
        # Build copper Z-center coordinates from stackup top-to-bottom.
        ordered = board.copper_layers()
        z_map: dict[str, float] = {}
        if ordered:
            z_cur = 0.0
            z_map[ordered[0]] = 0.0
            for i in range(len(ordered) - 1):
                z_cur += float(gaps.get((ordered[i], ordered[i + 1]), 0.15))
                z_map[ordered[i + 1]] = z_cur
            total_z = z_cur
        else:
            total_z = float(board_h or 1.6)
        er = 4.0
        # Map touching track/arc/pad layers per via net & position.
        touch_layers: dict[tuple[str, int, int], set[str]] = {}
        for t in board.tracks:
            if t.kind == "via" or not t.net or t.net not in hsi_nets:
                continue
            for pt in (t.start, t.end):
                k = (t.net, round(pt[0] * 100), round(pt[1] * 100))
                touch_layers.setdefault(k, set()).add(t.layer)
        worst_stub = 0.0
        lowest_fres_ghz: float | None = None
        for v in through:
            if not v.net or (hsi_nets and v.net not in hsi_nets):
                continue
            if not hsi_nets:
                continue
            k = (v.net, round(v.start[0] * 100), round(v.start[1] * 100))
            lyrs = touch_layers.get(k, set())
            zs = [z_map[lyr] for lyr in lyrs if lyr in z_map]
            if not zs:
                continue
            stub = max(min(zs), max(0.0, total_z - max(zs)))
            worst_stub = max(worst_stub, stub)
            fres_ghz = (299792458.0 / (4.0 * max(stub, 1e-6) * 1e-3 * math.sqrt(er))) / 1e9 if stub > 1e-4 else None
            if fres_ghz is not None:
                lowest_fres_ghz = fres_ghz if lowest_fres_ghz is None else min(lowest_fres_ghz, fres_ghz)
            bad_stub = stub > stub_limit + 1e-6
            bad_res = max_sig_ghz is not None and fres_ghz is not None and fres_ghz < 3.0 * float(max_sig_ghz)
            if bad_stub or bad_res:
                x, y = round(v.start[0], 3), round(v.start[1], 3)
                findings.append((
                    "hdi:via:stub_length",
                    f"through via on {v.net} at ({x}, {y}) unused stub {stub:.3f} mm "
                    f"(f_res≈{fres_ghz:.1f} GHz) exceeds limit {stub_limit:.3f} mm; consider backdrill or dual-stripline reassignment",
                    str(c.get("stub_severity", "warning")),
                ))
        metrics["worst_stub_mm"] = round(worst_stub, 3)
        metrics["lowest_stub_res_ghz"] = round(lowest_fres_ghz, 2) if lowest_fres_ghz is not None else None
    return metrics, findings


def _discover_pairs(nets: set[str]) -> list[dict]:
    """Auto-discover differential pairs named `*_P`/`*_N`, `*_DP`/`*_DN`, or `*+`/`*-`."""
    found = []
    used = set()
    for pos_suf, neg_suf in _PAIR_SUFFIXES:
        for net in sorted(nets):
            if net in used or not net.endswith(pos_suf):
                continue
            base = net[:-len(pos_suf)]
            partner = base + neg_suf
            if partner in nets and partner not in used:
                used.update((net, partner))
                found.append({"name": base or net, "pos": net, "neg": partner})
    return found


def _pair_path(tracks, idx, endpoints=None):
    """Trace one unbranched leg in electrical order, independent of file order."""
    from collections import defaultdict

    graph = defaultdict(list)
    contacts = defaultdict(set)

    def link(a, b, label):
        graph[a].append((b, label))
        graph[b].append((a, label))

    for t in tracks:
        if t.kind != "via":
            contacts[t.start].add(t.layer)
            contacts[t.end].add(t.layer)
            link((*t.start, t.layer), (*t.end, t.layer), ("trace", t.layer))
        elif len(t.layers) != 2 or any(layer not in idx for layer in t.layers):
            return None
        elif t.via_type != "through":
            contacts[t.start].update(t.layers)
    for t in tracks:
        if t.kind != "via":
            continue
        lo, hi = sorted(idx[layer] for layer in t.layers)
        touched = [layer for layer in contacts[t.start] if layer in idx and lo <= idx[layer] <= hi]
        if len(touched) != 2 or (t.via_type == "micro" and hi - lo != 1):
            return None
        link((*t.start, touched[0]), (*t.start, touched[1]), ("via", t.via_type, lo, hi))

    ends = [pt for pt in graph if len(graph[pt]) == 1]
    if len(ends) != 2 or any(len(edges) > 2 for edges in graph.values()):
        return None
    if endpoints is not None:
        ends = [tuple(pt) for pt in endpoints]
        if len(ends) != 2 or any(len(graph.get(pt, ())) != 1 for pt in ends):
            return None
    current = ends[0]
    seen = set()
    path = []
    while current != ends[1]:
        seen.add(current)
        onward = [(pt, label) for pt, label in graph[current] if pt not in seen]
        if len(onward) != 1:
            return None
        current, label = onward[0]
        if label[0] == "via" or not path or path[-1] != label:
            path.append(label)
    if len(seen) + 1 != len(graph):
        return None
    return tuple(path) if endpoints is not None else min(tuple(path), tuple(reversed(path)))


def _path_delay_ps(tracks, rates, via_ps):
    """Estimate delay from supplied layer propagation and per-via delays."""
    total = 0.0
    for track in tracks:
        if track.kind == "via":
            delay = via_ps.get(track.via_type)
        elif track.kind in ("segment", "arc") and track.layer in rates:
            delay = track.length_mm() * float(rates[track.layer])
        else:
            return None
        if delay is None or not math.isfinite(float(delay)) or float(delay) <= 0:
            return None
        total += float(delay)
    return total


def audit_diff_pairs(board: Board, cfg: dict | None = None) -> tuple[dict, list[tuple]]:
    """Measure routed length, intra-pair skew, via-count balance, and inter-pair group skew."""
    c = dict(cfg or {})
    explicit = list(c.get("diff_pairs") or [])
    if c.get("pairs_file"):
        from pathlib import Path as _Path

        import yaml as _yaml
        pf = _Path(str(c["pairs_file"]))
        if not pf.exists():
            raise FileNotFoundError(f"hdi.pairs_file {pf} doesn't exist, so the declared pairs can't be checked")
        loaded = _yaml.safe_load(pf.read_text()) or []
        explicit += list(loaded.get("diff_pairs", []) if isinstance(loaded, dict) else loaded)
    auto = bool(c.get("auto_discover", not explicit))
    include_barrel = bool(c.get("include_via_barrel", False))
    default_max_skew = float(c.get("max_skew_mm", 0.5))
    default_max_via_diff = c.get("max_via_diff")
    default_max_vias_per_leg = c.get("max_vias_per_leg", 2)
    skew_sev = str(c.get("diff_pair_severity", "error"))

    idx = _layer_index_map(board)
    gaps = board.dielectric_gaps_mm()
    by_net: dict[str, list[Track]] = {}
    net_len: dict[str, float] = {}
    net_vias: dict[str, int] = {}
    for t in board.tracks:
        if not t.net:
            continue
        by_net.setdefault(t.net, []).append(t)
        if t.kind == "via":
            net_vias[t.net] = net_vias.get(t.net, 0) + 1
            if include_barrel and len(t.layers) >= 2:
                gap = _span_gap_mm(t.layers[0], t.layers[1], idx, gaps)
                if gap is not None:
                    net_len[t.net] = net_len.get(t.net, 0.0) + gap
        else:
            net_len[t.net] = net_len.get(t.net, 0.0) + t.length_mm()

    pairs = list(explicit)
    board_nets = board.net_names() | {t.net for t in board.tracks if t.net}
    routed_nets = {t.net for t in board.tracks if t.kind != "via" and t.net}
    declared = {(str(p["pos"]), str(p["neg"])) for p in explicit}
    discovered = _discover_pairs(routed_nets)
    if auto:
        for row in discovered:
            if (row["pos"], row["neg"]) not in declared:
                pairs.append(row)

    findings: list[tuple] = []
    rows = {}
    by_group: dict[str, list[float]] = {}
    max_skew_seen = 0.0
    for row in pairs:
        pos, neg = str(row["pos"]), str(row["neg"])
        name = str(row.get("name") or f"{pos}/{neg}")
        l_pos = round(net_len.get(pos, 0.0), 4)
        l_neg = round(net_len.get(neg, 0.0), 4)
        v_pos = net_vias.get(pos, 0)
        v_neg = net_vias.get(neg, 0)
        skew = round(abs(l_pos - l_neg), 4)
        via_diff = abs(v_pos - v_neg)
        max_skew_seen = max(max_skew_seen, skew)
        pos_layers = sorted({t.layer for t in by_net.get(pos, ()) if t.kind != "via"})
        neg_layers = sorted({t.layer for t in by_net.get(neg, ()) if t.kind != "via"})
        rows[name] = {
            "pos": pos, "neg": neg, "pos_mm": l_pos, "neg_mm": l_neg,
            "skew_mm": skew, "pos_vias": v_pos, "neg_vias": v_neg, "via_diff": via_diff,
            "pos_layers": pos_layers, "neg_layers": neg_layers, "co_layer": pos_layers == neg_layers,
        }
        absent = [n for n in (pos, neg) if n not in board_nets]
        if absent and (pos, neg) in declared:
            rows[name]["missing"] = absent
            findings.append((f"hdi:diff_pair:{name}:not_on_board",
                             f"declared diff pair {name}: {', '.join(absent)} isn't a net on this board. A renamed or dropped "
                             "net leaves the pair unchecked; update the declaration or the board", skew_sev))
            continue
        if l_pos == 0.0 or l_neg == 0.0:
            findings.append((f"hdi:diff_pair:{name}:unrouted",
                             f"diff pair {name} ({pos}/{neg}) has zero routed length ({l_pos}/{l_neg} mm)", skew_sev))
            continue
        if pos_layers != neg_layers:
            findings.append(("hdi:diff_pair_layer_mismatch",
                             f"diff pair {name} violates co-layer lock: {pos} on {pos_layers} vs {neg} on {neg_layers}",
                             skew_sev))
        pos_path = _pair_path(by_net[pos], idx, row.get("pos_endpoints"))
        neg_path = _pair_path(by_net[neg], idx, row.get("neg_endpoints"))
        incomplete_endpoints = ("pos_endpoints" in row) != ("neg_endpoints" in row)
        if incomplete_endpoints or pos_path is None or neg_path is None or pos_path != neg_path:
            findings.append((f"hdi:diff_pair:{name}:topology",
                             f"{name} requires connected, matched layer and via paths. "
                             f"{pos}={pos_path}, {neg}={neg_path}", skew_sev))
        leg_budget = row.get("max_vias_per_leg", default_max_vias_per_leg)
        if leg_budget is not None and max(v_pos, v_neg) > int(leg_budget):
            findings.append(("hdi:diff_pair_excess_vias",
                             f"diff pair {name} via transitions ({pos}={v_pos}, {neg}={v_neg}) exceed per-leg budget {int(leg_budget)}",
                             skew_sev))
        delay_limit = row.get("max_skew_ps", c.get("max_skew_ps"))
        if delay_limit is not None:
            rates = row.get("layer_ps_per_mm", c.get("layer_ps_per_mm", {}))
            via_ps = row.get("via_delay_ps", c.get("via_delay_ps", {}))
            delays = [_path_delay_ps(by_net[net], rates, via_ps) for net in (pos, neg)]
            if None in delays or pos_path is None or neg_path is None:
                findings.append((f"hdi:diff_pair:{name}:delay_unverified",
                                 f"{name} requires connected straight segments and delay data for every layer and via type",
                                 skew_sev))
            else:
                skew_ps = abs(delays[0] - delays[1])
                rows[name].update(pos_ps=delays[0], neg_ps=delays[1], skew_ps=skew_ps)
                if skew_ps > float(delay_limit):
                    findings.append((f"hdi:diff_pair:{name}:delay",
                                     f"{name} estimated skew {skew_ps:.3f} ps exceeds {delay_limit} ps", skew_sev))
        limit = float(row.get("max_skew_mm", default_max_skew))
        if skew > limit + 1e-6:
            findings.append((f"hdi:diff_pair:{name}:skew",
                             f"diff pair {name} skew {skew:.3f} mm ({pos}={l_pos:.2f}, {neg}={l_neg:.2f}) exceeds {limit:.3f} mm",
                             skew_sev))
        vlimit = row.get("max_via_diff", default_max_via_diff)
        if vlimit is not None and via_diff > int(vlimit):
            findings.append((f"hdi:diff_pair:{name}:via_mismatch",
                             f"diff pair {name} via mismatch {via_diff} ({pos}={v_pos}, {neg}={v_neg}) exceeds {int(vlimit)}",
                             skew_sev))
        # Diff-pair via transition symmetry check: pair each P via with nearest N via sharing layer span.
        max_via_offset = float(row.get("max_via_pair_offset_mm", c.get("max_via_pair_offset_mm", 2.5)))
        p_vias = [t for t in by_net.get(pos, ()) if t.kind == "via"]
        n_vias = [t for t in by_net.get(neg, ()) if t.kind == "via"]
        if p_vias and n_vias and len(p_vias) == len(n_vias):
            used_n: set[int] = set()
            worst_sep = 0.0
            for pv in p_vias:
                best_j = None
                best_d = math.inf
                for j, nv in enumerate(n_vias):
                    if j in used_n or nv.layers != pv.layers:
                        continue
                    d = math.dist(pv.start, nv.start)
                    if d < best_d:
                        best_d = d
                        best_j = j
                if best_j is not None:
                    used_n.add(best_j)
                    worst_sep = max(worst_sep, best_d)
            rows[name]["max_via_pair_offset_mm"] = round(worst_sep, 3)
            if worst_sep > max_via_offset + 1e-6:
                findings.append((
                    f"hdi:diff_pair:{name}:via_asymmetry",
                    f"diff pair {name} transition vias separated by {worst_sep:.2f} mm > {max_via_offset:.2f} mm; keep via transitions symmetric",
                    "warning",
                ))
        if row.get("min_length_mm") is not None and min(l_pos, l_neg) < float(row["min_length_mm"]) - 1e-6:
            findings.append((f"hdi:diff_pair:{name}:min_length",
                             f"diff pair {name} min length {min(l_pos, l_neg):.2f} mm below {float(row['min_length_mm']):.2f} mm",
                             skew_sev))
        if row.get("max_length_mm") is not None and max(l_pos, l_neg) > float(row["max_length_mm"]) + 1e-6:
            findings.append((f"hdi:diff_pair:{name}:max_length",
                             f"diff pair {name} max length {max(l_pos, l_neg):.2f} mm exceeds {float(row['max_length_mm']):.2f} mm",
                             skew_sev))
        if row.get("group"):
            by_group.setdefault(str(row["group"]), []).append((l_pos + l_neg) / 2.0)

    group_limits = c.get("group_skew_mm") or {}
    default_group_limit = c.get("max_group_skew_mm")
    group_metrics = {}
    for grp, lengths in sorted(by_group.items()):
        spread = round(max(lengths) - min(lengths), 4) if len(lengths) >= 2 else 0.0
        group_metrics[grp] = {"pairs": len(lengths), "skew_mm": spread}
        glim = group_limits.get(grp, default_group_limit)
        if glim is not None and spread > float(glim) + 1e-6:
            findings.append((f"hdi:diff_pair:group:{grp}",
                             f"diff-pair group {grp} inter-pair skew {spread:.3f} mm exceeds {float(glim):.3f} mm",
                             skew_sev))

    coverage = {}
    if explicit:
        undeclared = sorted(f"{r['pos']}/{r['neg']}" for r in discovered if (r["pos"], r["neg"]) not in declared)
        missing = sorted(n for n, r in rows.items() if r.get("missing"))
        unrouted = sorted(n for n, r in rows.items() if not r.get("missing") and (r["pos_mm"] == 0.0 or r["neg_mm"] == 0.0))
        coverage = {"declared": len(declared), "on_board": len(declared) - len(missing), "missing": missing,
                    "unrouted": unrouted, "undeclared": undeclared}
        if undeclared and c.get("require_declared", False):
            for u in undeclared:
                findings.append((f"hdi:diff_pair:{u}:undeclared",
                                 f"{u} is routed as a differential pair but isn't in the declared list, so its skew limit is the "
                                 "default one. Declare it, or rename the nets if they aren't a pair", "warning"))
    return {"pairs": rows, "groups": group_metrics, "pair_count": len(rows), "max_skew_mm": round(max_skew_seen, 4),
            "coverage": coverage}, findings


def audit_zone_priorities(board: Board, cfg: dict | None = None) -> tuple[dict, list[tuple]]:
    """Detect same-layer overlapping copper zones belonging to different nets with identical priority."""
    c = dict(cfg or {})
    sev = str(c.get("zone_priority_severity", "error"))
    zones = [z for z in board.zones() if not z["is_keepout"] and z["net"] and len(z["outline"]) >= 3]
    by_layer: dict[str, list[tuple[dict, Polygon]]] = {}
    for z in zones:
        poly = Polygon(z["outline"])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if poly.is_empty or poly.area <= 1e-9:
            continue
        for lyr in z["layers"]:
            by_layer.setdefault(lyr, []).append((z, poly))

    collisions = []
    findings: list[tuple] = []
    for lyr, items in sorted(by_layer.items()):
        for i, (za, pa) in enumerate(items):
            for zb, pb in items[i + 1:]:
                if za["net"] == zb["net"] or za["priority"] != zb["priority"]:
                    continue
                if not pa.intersects(pb):
                    continue
                area = pa.intersection(pb).area
                if area <= 1e-6:
                    continue
                label_a = f"{za['net']} ({za['name'] or 'unnamed'})"
                label_b = f"{zb['net']} ({zb['name'] or 'unnamed'})"
                collisions.append({"layer": lyr, "net_a": za["net"], "net_b": zb["net"], "priority": za["priority"], "area_mm2": round(area, 4)})
                tag = re.sub(r"[^A-Za-z0-9_]", "_", f"{lyr}_{za['net']}_{zb['net']}")
                findings.append((f"hdi:zone_priority:{tag}",
                                 f"{lyr}: copper zones {label_a} and {label_b} overlap ({area:.2f} mm2) with equal priority {za['priority']}",
                                 sev))
    return {"copper_zones": len(zones), "collisions": collisions, "collision_count": len(collisions)}, findings


def _ref_planes_by_layer(
    board: Board,
    route_cfg: dict | None = None,
    plane_layers: set[str] | None = None,
) -> dict[str, list[str]]:
    """Nearest reference plane layer(s) for each copper layer on the board.

    On dual-stripline stackups where two inner signal layers sit between solid
    plane layers, walks outward in both directions to the nearest plane layer
    rather than treating the adjacent signal layer as a reference plane.
    """
    layers = board.copper_layers() or ["F.Cu", "B.Cu"]
    explicit_top = list((route_cfg or {}).get("reference_layers") or [])
    refs: dict[str, list[str]] = {}
    if len(layers) <= 2:
        top, bot = layers[0], layers[-1]
        refs[top] = explicit_top or [bot]
        refs[bot] = [top]
        return refs
    if plane_layers is None:
        ltypes = board.copper_layer_types()
        plane_layers = {nm for nm, typ in ltypes.items() if typ == "power"}
    for i, lyr in enumerate(layers):
        if i == 0:
            below = next((layers[j] for j in range(1, len(layers)) if layers[j] in plane_layers), layers[1])
            refs[lyr] = explicit_top or [below]
        elif i == len(layers) - 1:
            above = next((layers[j] for j in range(len(layers) - 2, -1, -1) if layers[j] in plane_layers), layers[-2])
            refs[lyr] = [above]
        else:
            above = next((layers[j] for j in range(i - 1, -1, -1) if layers[j] in plane_layers), layers[i - 1])
            below = next((layers[j] for j in range(i + 1, len(layers)) if layers[j] in plane_layers), layers[i + 1])
            refs[lyr] = [above] if above == below else [above, below]
    return refs


def _ref_gap_mm(board: Board, layer: str, refs: list[str], default_mm: float = 0.2) -> float:
    gaps = board.dielectric_gaps_mm()
    found: list[float] = []
    for r in refs:
        d = board.layer_distance_mm(layer, r) if hasattr(board, "layer_distance_mm") else gaps.get((layer, r))
        if d is not None:
            found.append(d)
        elif (layer, r) in gaps:
            found.append(gaps[(layer, r)])
    return min(found) if found else default_mm


def _parallel_overlap_mm(
    a_start: tuple[float, float], a_end: tuple[float, float],
    b_start: tuple[float, float], b_end: tuple[float, float],
    cos_min: float = 0.9,
) -> float:
    """Projected parallel overlap length (mm) between two nearly collinear segments."""
    va = (a_end[0] - a_start[0], a_end[1] - a_start[1])
    vb = (b_end[0] - b_start[0], b_end[1] - b_start[1])
    la, lb = math.hypot(*va), math.hypot(*vb)
    if la < 1e-6 or lb < 1e-6:
        return 0.0
    ua = (va[0] / la, va[1] / la)
    ub = (vb[0] / lb, vb[1] / lb)
    if abs(ua[0] * ub[0] + ua[1] * ub[1]) < cos_min:
        return 0.0
    t0 = (b_start[0] - a_start[0]) * ua[0] + (b_start[1] - a_start[1]) * ua[1]
    t1 = (b_end[0] - a_start[0]) * ua[0] + (b_end[1] - a_start[1]) * ua[1]
    lo, hi = min(t0, t1), max(t0, t1)
    return max(0.0, min(la, hi) - max(0.0, lo))


def companion_return_vias(
    signal_vias: list[dict | Track],
    existing_vias: list | tuple = (),
    pads: list[dict] = (),
    tracks: list[Track] = (),
    ground_net: str = "GND",
    offset_mm: float = 0.65,
    via_size: float = 0.6096,
    via_drill: float = 0.254,
    clearance_mm: float = 0.18,
    outline: tuple[float, float, float, float] | None = None,
) -> list[dict]:
    """Generate DRC-safe companion GND return vias beside HSI / clock layer-transition vias."""
    from .geometry import point_rect, point_seg

    sig_pts: list[tuple[float, float, float, str]] = []
    for v in signal_vias:
        if isinstance(v, Track):
            sig_pts.append((float(v.start[0]), float(v.start[1]), float(v.width), str(v.net)))
        else:
            sig_pts.append((float(v["x"]), float(v["y"]), float(v.get("size", 0.3)), str(v.get("net", ""))))
    if not sig_pts:
        return []

    taken_vias: list[tuple[float, float, float]] = [(x, y, s) for x, y, s, _ in sig_pts]
    for ev in existing_vias:
        if isinstance(ev, Track):
            taken_vias.append((float(ev.start[0]), float(ev.start[1]), float(ev.width)))
        elif isinstance(ev, dict):
            taken_vias.append((float(ev["x"]), float(ev["y"]), float(ev.get("size", via_size))))
        elif isinstance(ev, (tuple, list)) and len(ev) >= 2:
            taken_vias.append((float(ev[0]), float(ev[1]), float(ev[2]) if len(ev) > 2 else via_size))

    segs = [t for t in tracks if t.kind != "via"]
    g_rad = via_size / 2.0

    def is_clear(cx: float, cy: float) -> bool:
        if outline is not None:
            x1, y1, x2, y2 = outline
            if not (x1 + g_rad + 0.2 <= cx <= x2 - g_rad - 0.2 and y1 + g_rad + 0.2 <= cy <= y2 - g_rad - 0.2):
                return False
        for vx, vy, vs in taken_vias:
            if math.hypot(cx - vx, cy - vy) < g_rad + vs / 2.0 + clearance_mm:
                return False
        for p in pads:
            if p.get("net") == ground_net:
                continue
            if point_rect(cx, cy, p) < g_rad + clearance_mm:
                return False
        for t in segs:
            if t.net == ground_net:
                continue
            if point_seg(cx, cy, t.start, t.end) < g_rad + t.width / 2.0 + clearance_mm:
                return False
        return True

    def try_add(cands: list[tuple[float, float]]) -> bool:
        for cx, cy in cands:
            cx_r, cy_r = round(cx, 3), round(cy, 3)
            if is_clear(cx_r, cy_r):
                v_out = {
                    "x": cx_r, "y": cy_r, "size": via_size, "drill": via_drill,
                    "net": ground_net, "type": "through", "layers": ["F.Cu", "B.Cu"], "locked": True,
                }
                placed.append(v_out)
                taken_vias.append((cx_r, cy_r, via_size))
                return True
        return False

    placed: list[dict] = []
    paired: set[int] = set()
    # Pair nearby diff-pair vias (< 2.5 mm) so symmetric return vias flank the P/N transition axis.
    for i, (x1, y1, _, n1) in enumerate(sig_pts):
        if i in paired:
            continue
        best_j, best_d = None, 2.5
        for j, (x2, y2, _, n2) in enumerate(sig_pts):
            if j <= i or j in paired or n1 == n2:
                continue
            d = math.hypot(x2 - x1, y2 - y1)
            if 1e-4 < d <= best_d:
                best_d, best_j = d, j
        if best_j is not None:
            paired.add(i)
            paired.add(best_j)
            x2, y2, _, _ = sig_pts[best_j]
            mx, my = (x1 + x2) / 2.0, (y1 + y2) / 2.0
            dx, dy = (x2 - x1) / best_d, (y2 - y1) / best_d
            nx, ny = -dy, dx
            # Orthogonal flanking return vias on both sides of the pair midpoint, plus radial fallbacks.
            for side in (1.0, -1.0):
                cands = [
                    (mx + side * nx * (offset_mm + r), my + side * ny * (offset_mm + r))
                    for r in (0.0, 0.2, 0.4)
                ] + [
                    ((x1 if side > 0 else x2) + (offset_mm + 0.1) * math.cos(a),
                     (y1 if side > 0 else y2) + (offset_mm + 0.1) * math.sin(a))
                    for a in (k * math.pi / 4.0 for k in range(8))
                ]
                try_add(cands)

    for i, (vx, vy, vs, _) in enumerate(sig_pts):
        if i in paired:
            continue
        base_r = max(offset_mm, g_rad + vs / 2.0 + clearance_mm + 0.05)
        cands = [
            (vx + r * math.cos(k * math.pi / 4.0), vy + r * math.sin(k * math.pi / 4.0))
            for r in (base_r, base_r + 0.25, base_r + 0.5)
            for k in range(8)
        ]
        try_add(cands)
    return placed


def audit_hsi_integrity(
    board: Board,
    cfg: dict | None = None,
    route_cfg: dict | None = None,
    rf_nets: set[str] | None = None,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Audit HSI diff-pairs & clocks for split-plane crossings, transition return vias, and 3W/5W crosstalk."""
    from .geometry import point_seg, seg_seg

    c = dict(cfg or {})
    rc = dict(route_cfg or {})
    _REF_NET_RE = re.compile(r"(?i)(?:^|[_-])(?:gnd|vss|shield|chassis|earth|rtn|0v)(?:$|[_-]|[0-9])")
    if c.get("ground_nets"):
        ground_nets = set(c["ground_nets"])
    else:
        ground_nets = set(rc.get("keep_nets") or ["GND"])
        ref_zone_layers: dict[str, set[str]] = {}
        for z in board.zones():
            zn = str(z.get("net") or "")
            if not z.get("is_keepout") and zn and _REF_NET_RE.search(zn):
                ref_zone_layers.setdefault(zn, set()).update(z.get("layers") or ())
        for zn, zlyrs in ref_zone_layers.items():
            if len(zlyrs) >= 2:
                ground_nets.add(zn)
    pairs = list(c.get("diff_pairs") or c.get("hsi_pairs") or rc.get("hsi_pairs") or [])
    if bool(c.get("auto_discover", False)):
        known = {(p["pos"], p["neg"]) for p in pairs}
        routed_nets = {t.net for t in board.tracks if t.kind != "via" and t.net}
        for row in _discover_pairs(routed_nets):
            if (row["pos"], row["neg"]) not in known:
                pairs.append(row)
    clocks = [str(n) for n in (c.get("hsi_clocks") or c.get("clocks") or rc.get("hsi_clocks") or rc.get("clocks") or [])]

    pair_mates: dict[str, set[str]] = {}
    hsi_nets: set[str] = set()
    for p in pairs:
        pos, neg = str(p["pos"]), str(p["neg"])
        hsi_nets.update((pos, neg))
        pair_mates.setdefault(pos, set()).add(neg)
        pair_mates.setdefault(neg, set()).add(pos)
    clock_nets = set(clocks)
    watched_nets = (hsi_nets | clock_nets) - set(rf_nets or ()) - ground_nets

    segs = [t for t in board.tracks if t.kind != "via"]
    vias = [t for t in board.tracks if t.kind == "via"]
    from shapely.ops import unary_union

    from .thermal import _zones

    gnd_vias = [v for v in vias if v.net in ground_nets]
    layers_list = board.copper_layers() or ["F.Cu", "B.Cu"]
    layer_types = board.copper_layer_types() if hasattr(board, "copper_layer_types") else {}

    keepouts_by_layer: dict[str, list[Polygon]] = {}
    layer_idx = {layer: i for i, layer in enumerate(layers_list)}
    fills = {}
    for fill in _zones(board, layer_idx) if watched_nets else ():
        if fill["net"] in ground_nets:
            key = (fill["net"], layers_list[fill["layer"]])
            fills.setdefault(key, []).append(Polygon(fill["pts"]).buffer(0))
    planes = {key: unary_union(polys) for key, polys in fills.items()}
    plane_layers = {nm for nm, typ in layer_types.items() if typ == "power"} | {lyr for (_, lyr) in planes}
    refs_map = _ref_planes_by_layer(board, rc, plane_layers=plane_layers)
    transitions = {(v.net, v.start): v.width / 2 for v in vias}
    transitions_by_net: dict[str, list[tuple[tuple[float, float], float]]] = {}
    for v in vias:
        if v.net:
            transitions_by_net.setdefault(v.net, []).append((v.start, v.width / 2))
    # Own-net through-hole pads also punch antipads through every inner reference plane.
    tht_pads_by_net: dict[str, list[tuple[tuple[float, float], float]]] = {}
    for pad in board.all_pads():
        pn = str(pad.get("net") or "")
        if pn and pn in watched_nets and "*.Cu" in (pad.get("layers") or ()):
            pr = max(float(pad.get("hw", 0.0)), float(pad.get("hh", 0.0)))
            if pr > 0.0:
                tht_pads_by_net.setdefault(pn, []).append(((float(pad["x"]), float(pad["y"])), pr))
    for z in board.zones():
        if len(z["outline"]) < 3:
            continue
        if not z["is_keepout"]:
            continue
        poly = Polygon(z["outline"])
        if not poly.is_valid:
            poly = poly.buffer(0)
        if not poly.is_empty:
            for lyr in z["layers"]:
                keepouts_by_layer.setdefault(lyr, []).append(poly)

    segs_by_layer: dict[str, list[Track]] = {}
    for t in segs:
        segs_by_layer.setdefault(t.layer, []).append(t)

    ref_margin = float(c.get("reference_margin_mm", 0.5))
    max_ret_mm = float(c.get("return_via_max_mm", 1.2))
    xtalk_min_run = float(c.get("crosstalk_min_run_mm", 2.0))
    xtalk_override = c.get("crosstalk_ratio")
    iso_nets = set(c.get("isolation_nets") or ()) | set((route_cfg or {}).get("isolation_nets") or ())

    split_crossings = 0
    missing_return_vias = 0
    crosstalk_violations = 0
    broadside_crosstalk_violations = 0
    findings: list[tuple[str, str, str]] = []
    seen_ids: set[str] = set()

    def add_finding(fid: str, msg: str, sev: str) -> None:
        if fid not in seen_ids:
            seen_ids.add(fid)
            findings.append((fid, msg, sev))

    from shapely.geometry import LineString, Point
    from shapely.prepared import prep

    copper_by_layer: dict[str, list] = {}
    for (_net, layer), poly in planes.items():
        copper_by_layer.setdefault(layer, []).append(prep(poly))
    prep_keepouts_by_layer: dict[str, list] = {
        layer: [prep(kp) for kp in kps] for layer, kps in keepouts_by_layer.items()
    }

    # 1. Reference-plane split crossings (tracks or keepouts on reference planes under HSI/clock tracks)
    for t in segs:
        if t.net not in watched_nets or t.net in iso_nets:
            continue
        ref_layers = refs_map.get(t.layer, [])
        t_line = LineString([t.start, t.mid, t.end]) if (t.kind == "arc" and t.mid is not None) else LineString([t.start, t.end])
        # A signal via necessarily clears its reference plane. Limit the
        # exemption to the via landing and its declared antipad clearance.
        reference_line = t_line
        clearance = float(c.get("antipad_clearance_mm", 0.0))
        exempted_vias: set[tuple[float, float]] = set()
        for point in (t.start, t.end):
            radius = transitions.get((t.net, point))
            if radius:
                exempted_vias.add(point)
                reference_line = reference_line.difference(Point(point).buffer(radius + clearance))
        # Also exempt own-net via antipads when a tangent arc, trimmed segment
        # endpoint, or interior segment passes through that via's antipad disk.
        for vp, vr in transitions_by_net.get(t.net, ()):
            if vp in exempted_vias:
                continue
            r_ex = vr + clearance
            if point_seg(vp[0], vp[1], t.start, t.end) <= r_ex + 1e-6:
                reference_line = reference_line.difference(Point(vp).buffer(r_ex))
        # Exempt own-net through-hole pad antipads (e.g., RJ45/connector launch pins).
        for pp, pr in tht_pads_by_net.get(t.net, ()):
            r_ex = pr + clearance
            if math.dist(t.start, pp) <= r_ex + 1e-6 or math.dist(t.end, pp) <= r_ex + 1e-6:
                reference_line = reference_line.difference(Point(pp).buffer(r_ex))
        tx0, tx1 = (t.start[0], t.end[0]) if t.start[0] <= t.end[0] else (t.end[0], t.start[0])
        ty0, ty1 = (t.start[1], t.end[1]) if t.start[1] <= t.end[1] else (t.end[1], t.start[1])
        t_half = t.width / 2.0
        for rl in ref_layers:
            copper = copper_by_layer.get(rl, ())
            if not copper:
                add_finding(f"hsi:unverified_reference:{t.net}:{rl}",
                            f"{t.net} has no stored reference fill on {rl}. Refill and verify the board.", "error")
            elif (not reference_line.is_empty) and not any(poly.covers(reference_line) for poly in copper):
                split_crossings += 1
                add_finding(f"hsi:split_plane:{t.net}",
                            f"{t.net} lacks continuous filled reference on {rl} from {t.start} to {t.end}", "error")
            for intr in segs_by_layer.get(rl, []):
                if intr.net in ground_nets or intr.net == t.net:
                    continue
                pad = ref_margin + t_half + intr.width / 2.0
                ix0, ix1 = (intr.start[0], intr.end[0]) if intr.start[0] <= intr.end[0] else (intr.end[0], intr.start[0])
                iy0, iy1 = (intr.start[1], intr.end[1]) if intr.start[1] <= intr.end[1] else (intr.end[1], intr.start[1])
                if ix1 + pad < tx0 or ix0 - pad > tx1 or iy1 + pad < ty0 or iy0 - pad > ty1:
                    continue
                if seg_seg(t.start, t.end, intr.start, intr.end) < pad:
                    split_crossings += 1
                    add_finding(
                        f"hsi:split_plane:{t.net}",
                        f"{t.net} on {t.layer} crosses non-ground track '{intr.net}' on reference plane {rl} near ({intr.start[0]:.2f}, {intr.start[1]:.2f})",
                        "error",
                    )
                    break
            for kp in prep_keepouts_by_layer.get(rl, ()):
                if kp.intersects(t_line):
                    split_crossings += 1
                    add_finding(
                        f"hsi:split_plane:{t.net}",
                        f"{t.net} on {t.layer} crosses keepout/split void in reference plane {rl} near ({t.start[0]:.2f}, {t.start[1]:.2f})",
                        "error",
                    )
                    break

    # 2. Layer-transition companion GND return via check
    # Pre-compute each GND via's contacted reference-plane layers once (avoids O(|vias|*|gnd_vias|*layers) polygon distance calls).
    gnd_via_contacts: list[tuple[tuple[float, float], set[str]]] = []
    for g in gnd_vias:
        if len(g.layers) != 2 or any(layer not in layer_idx for layer in g.layers):
            continue
        lo, hi = sorted(layer_idx[layer] for layer in g.layers)
        gp = Point(g.start)
        gr = g.width / 2.0
        contacted = set()
        for layer in layers_list[lo:hi + 1]:
            plane = planes.get((g.net, layer))
            if plane is not None and plane.distance(gp) < gr:
                contacted.add(layer)
        if contacted:
            gnd_via_contacts.append((g.start, contacted))
    for v in vias:
        if v.net not in watched_nets or v.net in iso_nets:
            continue
        # On 4+ layer boards, transitioning layers changes reference plane (or crosses cavity) unless both ends share a single plane.
        v_lyrs = list(v.layers) if len(v.layers) >= 2 else [layers_list[0], layers_list[-1]]
        end_refs = [set(refs_map.get(lyr, [])) for lyr in (v_lyrs[0], v_lyrs[-1])]
        needs_ret = len(layers_list) > 2 or not (end_refs[0] & end_refs[1])
        if not needs_ret:
            continue
        nearest = math.inf
        for gstart, contacted in gnd_via_contacts:
            if all(refs & contacted for refs in end_refs):
                d = math.dist(v.start, gstart)
                if d < nearest:
                    nearest = d
        if nearest > max_ret_mm + 1e-3:
            missing_return_vias += 1
            add_finding(
                f"hsi:missing_return_via:{v.net}",
                f"{v.net} transition via at ({v.start[0]:.2f}, {v.start[1]:.2f}) has no GND return via within {max_ret_mm:g} mm (nearest {nearest:.2f} mm)",
                "error",
            )

    # 3. 3W / 5W co-planar aggressor-to-victim crosstalk check
    for vseg in segs:
        if vseg.net not in watched_nets:
            continue
        h_mm = _ref_gap_mm(board, vseg.layer, refs_map.get(vseg.layer, []))
        ratio = float(xtalk_override) if xtalk_override is not None else (5.0 if vseg.net in clock_nets else 3.0)
        guard_gap = max(ratio * h_mm, ratio * vseg.width)
        mates = pair_mates.get(vseg.net, set())
        vx0, vx1 = (vseg.start[0], vseg.end[0]) if vseg.start[0] <= vseg.end[0] else (vseg.end[0], vseg.start[0])
        vy0, vy1 = (vseg.start[1], vseg.end[1]) if vseg.start[1] <= vseg.end[1] else (vseg.end[1], vseg.start[1])
        v_half = vseg.width / 2.0
        for aseg in segs_by_layer.get(vseg.layer, []):
            if aseg.net == vseg.net or aseg.net in mates or aseg.net in ground_nets:
                continue
            half_sum = v_half + aseg.width / 2.0
            pad = guard_gap + half_sum
            ax0, ax1 = (aseg.start[0], aseg.end[0]) if aseg.start[0] <= aseg.end[0] else (aseg.end[0], aseg.start[0])
            if ax1 + pad < vx0 or ax0 - pad > vx1:
                continue
            ay0, ay1 = (aseg.start[1], aseg.end[1]) if aseg.start[1] <= aseg.end[1] else (aseg.end[1], aseg.start[1])
            if ay1 + pad < vy0 or ay0 - pad > vy1:
                continue
            center_d = seg_seg(vseg.start, vseg.end, aseg.start, aseg.end)
            edge_gap = center_d - half_sum
            if edge_gap >= guard_gap:
                continue
            ov = _parallel_overlap_mm(vseg.start, vseg.end, aseg.start, aseg.end)
            if ov >= xtalk_min_run:
                crosstalk_violations += 1
                sev = "error" if (edge_gap < 2.0 * h_mm and ov >= 5.0) else "warning"
                add_finding(
                    f"hsi:crosstalk:{aseg.net}:{vseg.net}",
                    f"{aseg.net} runs {ov:.1f} mm parallel to {vseg.net} on {vseg.layer} with {max(0.0, edge_gap):.2f} mm edge gap (guard {guard_gap:.2f} mm, {ratio:g}W/H)",
                    sev,
                )

    # 3b. Dual-stripline broadside parallel-run crosstalk check across adjacent inner signal layers
    bs_min_run = float(c.get("broadside_min_run_mm", 5.0))
    bs_err_run = float(c.get("broadside_error_run_mm", 10.0))
    bs_guard_override = c.get("broadside_guard_mm")
    for idx_l in range(1, len(layers_list) - 2):
        la, lb = layers_list[idx_l], layers_list[idx_l + 1]
        if la in plane_layers or lb in plane_layers:
            continue
        segs_a = segs_by_layer.get(la, [])
        segs_b = segs_by_layer.get(lb, [])
        if not segs_a or not segs_b:
            continue
        h_near = min(
            _ref_gap_mm(board, la, refs_map.get(la, [])),
            _ref_gap_mm(board, lb, refs_map.get(lb, [])),
        )
        bs_guard = float(bs_guard_override) if bs_guard_override is not None else max(1.0 * h_near, 0.10)
        for vseg in segs_a:
            if vseg.net in ground_nets:
                continue
            v_is_watched = vseg.net in watched_nets
            mates_v = pair_mates.get(vseg.net, set())
            vx0, vx1 = (vseg.start[0], vseg.end[0]) if vseg.start[0] <= vseg.end[0] else (vseg.end[0], vseg.start[0])
            vy0, vy1 = (vseg.start[1], vseg.end[1]) if vseg.start[1] <= vseg.end[1] else (vseg.end[1], vseg.start[1])
            v_half = vseg.width / 2.0
            for aseg in segs_b:
                if aseg.net == vseg.net or aseg.net in mates_v or aseg.net in ground_nets:
                    continue
                if not (v_is_watched or aseg.net in watched_nets):
                    continue
                half_sum = v_half + aseg.width / 2.0
                pad = bs_guard + half_sum
                ax0, ax1 = (aseg.start[0], aseg.end[0]) if aseg.start[0] <= aseg.end[0] else (aseg.end[0], aseg.start[0])
                if ax1 + pad < vx0 or ax0 - pad > vx1:
                    continue
                ay0, ay1 = (aseg.start[1], aseg.end[1]) if aseg.start[1] <= aseg.end[1] else (aseg.end[1], aseg.start[1])
                if ay1 + pad < vy0 or ay0 - pad > vy1:
                    continue
                center_d = seg_seg(vseg.start, vseg.end, aseg.start, aseg.end)
                edge_gap = center_d - half_sum
                if edge_gap >= bs_guard:
                    continue
                ov = _parallel_overlap_mm(vseg.start, vseg.end, aseg.start, aseg.end)
                if ov >= bs_min_run:
                    broadside_crosstalk_violations += 1
                    sev = "error" if (edge_gap <= 0.0 and ov >= bs_err_run) else "warning"
                    add_finding(
                        f"hsi:broadside_crosstalk:{aseg.net}:{vseg.net}",
                        f"{aseg.net} ({lb}) runs {ov:.1f} mm parallel broadside to {vseg.net} ({la}) with {edge_gap:.2f} mm lateral gap (guard {bs_guard:.2f} mm)",
                        sev,
                    )

    # 4. 90-degree bend check on controlled-impedance HSI diff pairs & clocks (`high_speed_rules.yaml`)
    right_angle_bends = 0
    if bool(c.get("prohibit_90_degree", True)) and watched_nets:
        ignore_meanders = bool(c.get("allow_tuning_meanders", False))
        for where in board.right_angles(watched_nets - iso_nets, ignore_meanders=ignore_meanders):
            right_angle_bends += 1
            bnet = where.split(" at ", 1)[0]
            add_finding(
                f"hsi:right_angle:{bnet}",
                f"90 degree or sharper bend on controlled-impedance net {where}",
                "error",
            )

    metrics = {
        "watched_nets": len(watched_nets),
        "split_crossings": split_crossings,
        "missing_return_vias": missing_return_vias,
        "crosstalk_violations": crosstalk_violations,
        "broadside_crosstalk_violations": broadside_crosstalk_violations,
        "right_angle_bends": right_angle_bends,
    }
    return metrics, findings


def audit_dru_diff_pair_gaps(
    board: Board,
    dru_source=None,
    cfg: dict | None = None,
) -> tuple[dict, list[tuple[str, str, str]]]:
    """Validate companion `.kicad_dru` `(constraint diff_pair_gap ... (max ...))` rules."""
    from pathlib import Path

    from . import dru

    c = dict(cfg or {})
    require_max = bool(c.get("require_dru_diff_pair_max_gap", False))
    src = dru_source
    if src is None and hasattr(board, "path"):
        cand = Path(board.path).with_suffix(".kicad_dru")
        if cand.is_file():
            src = cand
    findings: list[tuple[str, str, str]] = []
    if src is None:
        if require_max:
            findings.append((
                "hdi:dru_diff_pair_gap",
                "companion .kicad_dru with diff_pair_gap (max ...) constraint is required but missing",
                "error",
            ))
        return {"present": False, "rules": 0, "max_gap_rules": 0}, findings
    ruleset = dru.parse_dru(src)
    for code, msg, sev in dru.validate_diff_pair_gap_rules(ruleset, require_max=True):
        findings.append((f"hdi:{code}", msg, sev))
    max_rules = [r for r in ruleset.diff_pair_gaps if r.max_mm is not None and r.max_mm > 0]
    if require_max and not max_rules:
        findings.append((
            "hdi:dru_diff_pair_gap",
            "companion .kicad_dru declares no diff_pair_gap (max ...) upper-bound constraint",
            "error",
        ))
    return {
        "present": True,
        "rules": len(ruleset.diff_pair_gaps),
        "max_gap_rules": len(max_rules),
        "max_gaps_mm": {r.name: r.max_mm for r in max_rules},
    }, findings


def audit(board: Board, cfg: dict | None = None, *, dru_source=None) -> tuple[dict, list[tuple]]:
    """Run all HDI / mixed-signal audits (vias, diff pairs, single-ended bus skew, zone priorities, and HSI integrity)."""
    c = dict(cfg or {})
    v_metrics, v_find = audit_vias(board, c)
    d_metrics, d_find = audit_diff_pairs(board, c)
    z_metrics, z_find = audit_zone_priorities(board, c)
    all_findings = [*v_find, *d_find, *z_find]
    metrics = {"vias": v_metrics, "diff_pairs": d_metrics, "zones": z_metrics}
    dru_metrics, dru_find = audit_dru_diff_pair_gaps(board, dru_source=dru_source, cfg=c)
    if dru_metrics["present"] or dru_find:
        metrics["dru_diff_pair_gaps"] = dru_metrics
        all_findings.extend(dru_find)
    if c.get("buses"):
        from .bus_skew import audit_buses
        b_metrics, b_find = audit_buses(board, c)
        metrics["buses"] = b_metrics["buses"]
        all_findings.extend(b_find)
    if any(c.get(k) for k in ("hsi_pairs", "diff_pairs", "hsi_clocks", "clocks")) or d_metrics["pair_count"] > 0:
        i_metrics, i_find = audit_hsi_integrity(board, c)
        metrics["integrity"] = i_metrics
        all_findings.extend(i_find)
    return metrics, all_findings


def _octilinear_join(a: tuple[float, float], b: tuple[float, float]) -> list[tuple[float, float]]:
    dx, dy = b[0] - a[0], b[1] - a[1]
    adx, ady = abs(dx), abs(dy)
    if adx < 1e-6 or ady < 1e-6 or abs(adx - ady) < 1e-6:
        return [a, b]
    d = min(adx, ady)
    mid = (round(a[0] + math.copysign(d, dx), 4), round(a[1] + math.copysign(d, dy), 4))
    return [a, mid, b]


def _pair_segments_clear(segs: list[dict], obstacles, net_pair: tuple[str, str], extra_segs: list[dict] | None = None) -> bool:
    """Check whether all segments in a pair clear Obstacles (ignoring own partner net except P/N spacing)."""
    if obstacles is None:
        return True
    pos_net, neg_net = net_pair
    for s in segs:
        a, b, w = tuple(s["start"]), tuple(s["end"]), float(s["width"])
        # Temporarily rely on obstacles.clear for foreign items
        for p in getattr(obstacles, "pads", ()):
            if p["net"] not in net_pair:
                from .geometry import seg_rect
                if seg_rect(a, b, p) < obstacles.clearance + w / 2.0:
                    return False
        for t in getattr(obstacles, "tracks", ()):
            if t.net not in net_pair:
                from .geometry import seg_seg
                if seg_seg(a, b, t.start, t.end) < obstacles.clearance + w / 2.0 + t.width / 2.0:
                    return False
        for line in list(getattr(obstacles, "lines", ())) + list(extra_segs or ()):
            if line["net"] not in net_pair:
                from .geometry import seg_seg
                if seg_seg(a, b, tuple(line["start"]), tuple(line["end"])) < obstacles.clearance + w / 2.0 + float(line["width"]) / 2.0:
                    return False
    return True


def _build_coupled_candidate(
    pos_net: str,
    neg_net: str,
    start_pos: tuple[float, float],
    start_neg: tuple[float, float],
    end_pos: tuple[float, float],
    end_neg: tuple[float, float],
    width_mm: float,
    gap_mm: float,
    layer: str,
    offset_mm: float = 0.0,
) -> tuple[list[dict], float, float]:
    ms = ((start_pos[0] + start_neg[0]) / 2.0, (start_pos[1] + start_neg[1]) / 2.0)
    me = ((end_pos[0] + end_neg[0]) / 2.0, (end_pos[1] + end_neg[1]) / 2.0)
    dx, dy = me[0] - ms[0], me[1] - ms[1]
    length = math.hypot(dx, dy)
    ux, uy = dx / length, dy / length
    nx, ny = -uy, ux
    side = 1.0 if ((start_pos[0] - ms[0]) * nx + (start_pos[1] - ms[1]) * ny) >= 0 else -1.0
    half = (width_mm + gap_mm) / 2.0
    p_off = (side * half * nx, side * half * ny)
    n_off = (-side * half * nx, -side * half * ny)
    trim = min(length * 0.2, max(half * 2.0, 0.25))
    cs = (ms[0] + ux * trim + nx * offset_mm, ms[1] + uy * trim + ny * offset_mm)
    ce = (me[0] - ux * trim + nx * offset_mm, me[1] - uy * trim + ny * offset_mm)
    trunk_pts_pos = [(round(cs[0] + p_off[0], 4), round(cs[1] + p_off[1], 4)),
                     (round(ce[0] + p_off[0], 4), round(ce[1] + p_off[1], 4))]
    trunk_pts_neg = [(round(cs[0] + n_off[0], 4), round(cs[1] + n_off[1], 4)),
                     (round(ce[0] + n_off[0], 4), round(ce[1] + n_off[1], 4))]
    pos_pts = _octilinear_join(start_pos, trunk_pts_pos[0]) + trunk_pts_pos[1:] + _octilinear_join(trunk_pts_pos[-1], end_pos)[1:]
    neg_pts = _octilinear_join(start_neg, trunk_pts_neg[0]) + trunk_pts_neg[1:] + _octilinear_join(trunk_pts_neg[-1], end_neg)[1:]

    def to_segs(net: str, pts: list[tuple[float, float]]) -> list[dict]:
        return [
            {"net": net, "start": [round(a[0], 4), round(a[1], 4)], "end": [round(b[0], 4), round(b[1], 4)],
             "width": round(width_mm, 4), "layer": layer}
            for a, b in zip(pts, pts[1:]) if math.dist(a, b) > 1e-6
        ]

    segments = to_segs(pos_net, pos_pts) + to_segs(neg_net, neg_pts)
    pos_len = sum(math.dist(a, b) for a, b in zip(pos_pts, pos_pts[1:]))
    neg_len = sum(math.dist(a, b) for a, b in zip(neg_pts, neg_pts[1:]))
    return segments, pos_len, neg_len


def plan_coupled_pair(
    pos_net: str,
    neg_net: str,
    start_pos: tuple[float, float],
    start_neg: tuple[float, float],
    end_pos: tuple[float, float],
    end_neg: tuple[float, float],
    width_mm: float,
    gap_mm: float,
    layer: str = "F.Cu",
    via_layers: tuple[str, str] | None = None,
    via_size: float = 0.25,
    via_drill: float = 0.1,
    obstacles=None,
    clearance_mm: float = 0.1,
) -> dict:
    """Plan coupled parallel octilinear segments (and optional microvia launches) for a differential pair.

    When `obstacles` is supplied, tests orthogonal trunk detours and selects the shortest clear path.
    """
    ms = ((start_pos[0] + start_neg[0]) / 2.0, (start_pos[1] + start_neg[1]) / 2.0)
    me = ((end_pos[0] + end_neg[0]) / 2.0, (end_pos[1] + end_neg[1]) / 2.0)
    if math.hypot(me[0] - ms[0], me[1] - ms[1]) < 1e-6:
        raise ValueError("start and end midpoints coincide")

    offsets = (0.0,) if obstacles is None else (0.0, 0.4, -0.4, 0.8, -0.8, 1.2, -1.2, 1.8, -1.8, 2.6, -2.6, 3.6, -3.6)
    chosen = None
    best_total = float("inf")
    fallback = None
    for off in offsets:
        segs, pos_len, neg_len = _build_coupled_candidate(
            pos_net, neg_net, start_pos, start_neg, end_pos, end_neg, width_mm, gap_mm, layer, offset_mm=off,
        )
        if fallback is None:
            fallback = (segs, pos_len, neg_len)
        if obstacles is None:
            chosen = (segs, pos_len, neg_len)
            break
        if _pair_segments_clear(segs, obstacles, (pos_net, neg_net)):
            total = pos_len + neg_len
            if total < best_total:
                best_total = total
                chosen = (segs, pos_len, neg_len)
                if off == 0.0:
                    break
    segments, pos_len, neg_len = chosen or fallback
    vias = []
    if via_layers is not None:
        vtype = "micro" if via_layers[0] != via_layers[1] else "through"
        for net, pt in ((pos_net, start_pos), (neg_net, start_neg), (pos_net, end_pos), (neg_net, end_neg)):
            vias.append({"x": round(pt[0], 4), "y": round(pt[1], 4), "size": via_size, "drill": via_drill,
                         "net": net, "type": vtype, "layers": list(via_layers)})
    return {"segments": segments, "vias": vias, "pos_length_mm": round(pos_len, 4), "neg_length_mm": round(neg_len, 4)}


def tune_pair_skew(
    segment: dict,
    delta_mm: float,
    min_gap_mm: float | None = None,
    max_amp_mm: float = 1.5,
    side: int = 1,
    chamfer: bool = True,
    chamfer_mm: float | None = None,
) -> dict:
    """Replace a straight segment with an octilinear (45° chamfered by default) meander adding `delta_mm` of routed length."""
    if delta_mm <= 0:
        raise ValueError("delta_mm must be positive")
    (ax, ay), (bx, by) = tuple(segment["start"]), tuple(segment["end"])
    width = float(segment["width"])
    gap = float(min_gap_mm) if min_gap_mm is not None else 3.0 * width
    length = math.hypot(bx - ax, by - ay)
    pitch = width + gap
    ux, uy = (bx - ax) / length, (by - ay) / length
    nx, ny = -uy * (1 if side >= 0 else -1), ux * (1 if side >= 0 else -1)
    margin = max(pitch, 0.2)
    usable = length - 2 * margin
    if usable < pitch:
        raise ValueError(f"segment length {length:.3f} mm too short for trombone pitch {pitch:.3f} mm")
    max_bumps = max(1, int(usable // (2 * pitch)))
    chosen = None
    k45 = 2.0 * (math.sqrt(2.0) - 1.0)
    min_flat = max(width, 0.12)
    if chamfer:
        # Prefer pure 45-degree trapezoidal ramps (0 -> +45 -> 0 -> -45 -> 0): zero 90-deg turns at every delta_mm!
        for bumps in range(1, max_bumps + 1):
            step_preview = usable / bumps
            h = (delta_mm / bumps) / k45
            if h <= max_amp_mm + 1e-9 and (2.0 * h + min_flat) <= step_preview - 0.02:
                w_top = min(pitch, step_preview - 2.0 * h - 0.02)
                chosen = ("trap45", bumps, h, w_top)
                break
    if chosen is None:
        for bumps in range(1, max_bumps + 1):
            step_preview = usable / bumps
            w_bump = min(pitch, step_preview * 0.5)
            c = 0.0
            if chamfer:
                c_req = float(chamfer_mm) if chamfer_mm is not None else 0.35 * pitch
                c = min(c_req, 0.4 * w_bump, 0.4 * max(step_preview - w_bump, 1e-4), 0.4 * (delta_mm / (2.0 * bumps)))
            amp = (delta_mm / bumps + 4.0 * (2.0 - math.sqrt(2.0)) * c) / 2.0
            if amp <= max_amp_mm + 1e-9:
                chosen = ("ubump", bumps, amp, c)
                break
    if chosen is None:
        raise ValueError(f"delta_mm={delta_mm:.3f} exceeds max_amp_mm={max_amp_mm:.3f} over usable span {usable:.3f} mm")
    mode, bumps, amp, aux = chosen
    pts: list[tuple[float, float]] = [(ax, ay)]
    step = usable / bumps
    s = margin
    for _ in range(bumps):
        if mode == "trap45":
            w_top = aux
            s0 = s + (step - w_top) / 2.0
            s1 = s0 + w_top
            pts.extend([
                (ax + ux * (s0 - amp), ay + uy * (s0 - amp)),
                (ax + ux * s0 + nx * amp, ay + uy * s0 + ny * amp),
                (ax + ux * s1 + nx * amp, ay + uy * s1 + ny * amp),
                (ax + ux * (s1 + amp), ay + uy * (s1 + amp)),
            ])
        else:
            c = aux
            w_bump = min(pitch, step * 0.5)
            s0 = s + (step - w_bump) / 2.0
            s1 = s0 + w_bump
            if chamfer and c > 1e-5:
                pts.extend([
                    (ax + ux * (s0 - c), ay + uy * (s0 - c)),
                    (ax + ux * s0 + nx * c, ay + uy * s0 + ny * c),
                    (ax + ux * s0 + nx * (amp - c), ay + uy * s0 + ny * (amp - c)),
                    (ax + ux * (s0 + c) + nx * amp, ay + uy * (s0 + c) + ny * amp),
                    (ax + ux * (s1 - c) + nx * amp, ay + uy * (s1 - c) + ny * amp),
                    (ax + ux * s1 + nx * (amp - c), ay + uy * s1 + ny * (amp - c)),
                    (ax + ux * s1 + nx * c, ay + uy * s1 + ny * c),
                    (ax + ux * (s1 + c), ay + uy * (s1 + c)),
                ])
            else:
                pts.extend([
                    (ax + ux * s0, ay + uy * s0),
                    (ax + ux * s0 + nx * amp, ay + uy * s0 + ny * amp),
                    (ax + ux * s1 + nx * amp, ay + uy * s1 + ny * amp),
                    (ax + ux * s1, ay + uy * s1),
                ])
        s += step
    pts.append((bx, by))
    segs = [
        {"net": segment["net"], "start": [round(p[0], 5), round(p[1], 5)], "end": [round(q[0], 5), round(q[1], 5)],
         "width": width, "layer": segment["layer"]}
        for p, q in zip(pts, pts[1:]) if math.dist(p, q) > 1e-6
    ]
    new_len = sum(math.dist(s["start"], s["end"]) for s in segs)
    return {"segments": segs, "added_mm": round(new_len - length, 5), "bumps": bumps, "amplitude_mm": round(amp, 5)}


def _meander_clears(cand_segs: list[dict], partner_segs: list[dict], obstacles, clearance_mm: float) -> bool:
    from .geometry import seg_rect, seg_seg
    for cs in cand_segs:
        a, b, w = tuple(cs["start"]), tuple(cs["end"]), float(cs["width"])
        net = cs["net"]
        lyr = cs["layer"]
        for ps in partner_segs:
            if ps.get("layer") != lyr:
                continue
            if seg_seg(a, b, tuple(ps["start"]), tuple(ps["end"])) < w / 2.0 + float(ps["width"]) / 2.0 + clearance_mm:
                return False
        if obstacles is not None:
            for p in getattr(obstacles, "pads", ()):
                if p["net"] != net and seg_rect(a, b, p) < obstacles.clearance + w / 2.0:
                    return False
            for t in getattr(obstacles, "tracks", ()):
                if t.net != net and (t.kind == "via" or t.layer == lyr):
                    if seg_seg(a, b, t.start, t.end) < obstacles.clearance + w / 2.0 + t.width / 2.0:
                        return False
            for line in getattr(obstacles, "lines", ()):
                if line["net"] != net and line.get("layer", lyr) == lyr:
                    if seg_seg(a, b, tuple(line["start"]), tuple(line["end"])) < obstacles.clearance + w / 2.0 + float(line["width"]) / 2.0:
                        return False
    return True


def tune_pair_skew_corridor(
    segments: list[dict],
    delta_mm: float,
    obstacles=None,
    min_gap_mm: float | None = None,
    max_amp_sweep: tuple[float, ...] = (0.45, 0.75, 1.1, 1.5, 2.2),
    clearance_mm: float = 0.1,
    partner_segments: list[dict] | None = None,
    chamfer: bool = True,
) -> dict:
    """Corridor-aware multi-segment skew tuning: distributes `delta_mm` across eligible segments while checking clearances."""
    if delta_mm <= 1e-6:
        return {"segments": list(segments), "added_mm": 0.0, "tuned_segments": 0}
    out = [dict(s) for s in segments]
    partner = list(partner_segments or ())
    remaining = float(delta_mm)
    added_total = 0.0
    tuned_count = 0

    # Longest segments first give the most meander headroom per bump.
    order = sorted(range(len(out)), key=lambda i: -math.dist(out[i]["start"], out[i]["end"]))
    for idx in order:
        if remaining <= 1e-4:
            break
        seg = out[idx]
        length = math.dist(seg["start"], seg["end"])
        w = float(seg["width"])
        gap = float(min_gap_mm) if min_gap_mm is not None else 3.0 * w
        pitch = w + gap
        usable = length - 2 * max(pitch, 0.2)
        if usable < pitch:
            continue
        max_bumps = max(1, int(usable // (2 * pitch)))
        placed_res = None
        for amp_lim in max_amp_sweep:
            cap_add = min(remaining, 2.0 * max_bumps * amp_lim)
            if cap_add <= 1e-4:
                continue
            for side in (1, -1):
                try:
                    res = tune_pair_skew(seg, cap_add, min_gap_mm=gap, max_amp_mm=amp_lim, side=side, chamfer=chamfer)
                except ValueError:
                    continue
                if _meander_clears(res["segments"], partner, obstacles, clearance_mm):
                    placed_res = res
                    break
            if placed_res is not None:
                break
        if placed_res is not None:
            out[idx:idx + 1] = placed_res["segments"]
            # Shift indices if we replaced 1 segment with N segments -> simpler to re-resolve remaining iteratively;
            # break and recurse on updated list if more skew remains!
            added_total += placed_res["added_mm"]
            remaining -= placed_res["added_mm"]
            tuned_count += 1
            if remaining > 1e-4:
                rest = tune_pair_skew_corridor(
                    out, remaining, obstacles=obstacles, min_gap_mm=min_gap_mm,
                    max_amp_sweep=max_amp_sweep, clearance_mm=clearance_mm, partner_segments=partner,
                    chamfer=chamfer,
                )
                return {
                    "segments": rest["segments"],
                    "added_mm": round(added_total + rest["added_mm"], 5),
                    "tuned_segments": tuned_count + rest["tuned_segments"],
                }
            break
    return {"segments": out, "added_mm": round(added_total, 5), "tuned_segments": tuned_count}


def balance_pair_vias(
    pos_segs: list[dict],
    neg_segs: list[dict],
    pos_vias: list[dict],
    neg_vias: list[dict],
    alt_layer: str = "In4.Cu",
    via_size: float = 0.25,
    via_drill: float = 0.1,
    breakout_hops: int = 3,
) -> tuple[list[dict], list[dict], list[dict], list[dict]]:
    """Keep balanced legs intact. A count alone cannot specify a legal paired transition."""
    if len(pos_vias) != len(neg_vias):
        raise ValueError("via imbalance requires paired rerouting with a defined layer stack")
    return tuple([dict(item) for item in items] for items in (pos_segs, neg_segs, pos_vias, neg_vias))


def route_hsi_pairs(
    board: Board,
    pairs_cfg: list[dict],
    clearance_mm: float = 0.1,
    allowed_layers: list[str] | None = None,
    reference_layers: tuple[str, ...] = ("In1.Cu",),
) -> tuple[list[dict], list[dict], dict]:
    """Route declared HSI differential pairs with obstacle avoidance, via balance, and corridor skew tuning."""
    from . import route_classes
    all_pads = board.all_pads()
    by_net_pads: dict[str, list[dict]] = {}
    for pad in all_pads:
        if pad["net"]:
            by_net_pads.setdefault(pad["net"], []).append(pad)
    copper = board.copper_layers() or ["F.Cu", "B.Cu"]
    candidates = [lyr for lyr in (allowed_layers or copper) if lyr not in reference_layers] or ["F.Cu"]
    default_layer = candidates[0]

    # Prefer inner stripline layer if board has >2 copper layers and an inner layer is allowed.
    inner_cands = [lyr for lyr in candidates if lyr not in ("F.Cu", "B.Cu")]
    if inner_cands:
        default_layer = inner_cands[0]

    obs_by_layer = {lyr: route_classes.Obstacles(board, lyr, clearance_mm) for lyr in set([default_layer, *candidates])}
    all_segs: list[dict] = []
    all_vias: list[dict] = []
    report: list[dict] = []

    for row in pairs_cfg:
        pos_net = str(row["pos"])
        neg_net = str(row["neg"])
        p_pads = by_net_pads.get(pos_net, [])
        n_pads = by_net_pads.get(neg_net, [])
        if len(p_pads) < 2 or len(n_pads) < 2:
            report.append({"name": row.get("name") or f"{pos_net}/{neg_net}", "status": "skipped_missing_pads"})
            continue
        p0, p1 = (p_pads[0]["x"], p_pads[0]["y"]), (p_pads[-1]["x"], p_pads[-1]["y"])
        # Match nearest negative endpoints to positive endpoints.
        n_pts = [(q["x"], q["y"]) for q in n_pads]
        n0 = min(n_pts, key=lambda q: math.dist(p0, q))
        n1 = max(n_pts, key=lambda q: math.dist(p0, q)) if len(n_pts) > 1 else n0
        lyr = str(row.get("layer") or default_layer)
        w = float(row.get("width_mm", 0.14))
        gap = float(row.get("gap_mm", 0.14))
        max_skew = float(row.get("max_skew_mm", 0.25))
        obs = obs_by_layer.setdefault(lyr, route_classes.Obstacles(board, lyr, clearance_mm))
        via_span = None
        if lyr not in ("F.Cu", "B.Cu") and "F.Cu" in p_pads[0]["layers"]:
            via_span = ("F.Cu", lyr)

        planned = plan_coupled_pair(
            pos_net, neg_net, p0, n0, p1, n1, w, gap, layer=lyr, via_layers=via_span, obstacles=obs, clearance_mm=clearance_mm,
        )
        p_segs = [s for s in planned["segments"] if s["net"] == pos_net]
        n_segs = [s for s in planned["segments"] if s["net"] == neg_net]
        p_vias = [v for v in planned["vias"] if v["net"] == pos_net]
        n_vias = [v for v in planned["vias"] if v["net"] == neg_net]

        p_len = sum(math.dist(s["start"], s["end"]) for s in p_segs)
        n_len = sum(math.dist(s["start"], s["end"]) for s in n_segs)
        skew = abs(p_len - n_len)
        if skew > max_skew and skew > 0.05:
            target_delta = skew - max_skew * 0.5
            if p_len < n_len:
                res = tune_pair_skew_corridor(p_segs, target_delta, obstacles=obs, min_gap_mm=max(gap, 0.2), clearance_mm=clearance_mm, partner_segments=n_segs)
                p_segs = res["segments"]
            else:
                res = tune_pair_skew_corridor(n_segs, target_delta, obstacles=obs, min_gap_mm=max(gap, 0.2), clearance_mm=clearance_mm, partner_segments=p_segs)
                n_segs = res["segments"]

        for s in p_segs + n_segs:
            obs.add(s)
        all_segs.extend(p_segs + n_segs)
        all_vias.extend(p_vias + n_vias)
        p_final = sum(math.dist(s["start"], s["end"]) for s in p_segs)
        n_final = sum(math.dist(s["start"], s["end"]) for s in n_segs)
        report.append({
            "name": row.get("name") or f"{pos_net}/{neg_net}",
            "layer": lyr,
            "pos_mm": round(p_final, 3),
            "neg_mm": round(n_final, 3),
            "skew_mm": round(abs(p_final - n_final), 3),
        })
    existing_gnd = [t for t in board.tracks if t.kind == "via"]
    return_vias = companion_return_vias(
        all_vias, existing_gnd, all_pads, list(board.tracks), ground_net="GND", clearance_mm=max(clearance_mm, 0.15),
    )
    all_vias.extend(return_vias)
    return all_segs, all_vias, {
        "pairs": report, "segments": len(all_segs), "vias": len(all_vias), "return_vias_placed": len(return_vias),
    }
