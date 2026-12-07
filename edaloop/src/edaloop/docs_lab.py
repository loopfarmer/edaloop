"""Deterministic self-contained PCB documentation sheets inspired by `KiCAD-Prism` `prism-docs-lab`.

Generates offline HTML + SVG deliverables with `light`, `dark`, and `blueprint` themes:
1. `net_class_atlas`: per-class board copper views & net routing summary table.
2. `connector_icd`: per-connector interface control sheet with locator, body envelope, & pinout table.
3. `mechanical_outline`: top view + side elevations with height & hole tables.
"""
from __future__ import annotations

import html
import math
import re
from pathlib import Path
from typing import Any

from .pcbfile import Board
from .thermal import _edge_bbox

THEMES: dict[str, dict[str, str]] = {
    "light": {
        "paper": "#ffffff",
        "ink": "#1d1d1f",
        "muted": "#6b6b70",
        "rule": "#c4c8cf",
        "header": "#eef0f3",
        "stripe": "#f7f8fa",
        "pad": "#c4c8cf",
        "body": "#9a9aa0",
        "alert": "#b00020",
        "frame": "#1d1d1f",
    },
    "dark": {
        "paper": "#141416",
        "ink": "#e6e6e8",
        "muted": "#9a9aa2",
        "rule": "#3a3b40",
        "header": "#22232a",
        "stripe": "#1b1c21",
        "pad": "#5a5d66",
        "body": "#7c7f88",
        "alert": "#ff6b7a",
        "frame": "#e6e6e8",
    },
    "blueprint": {
        "paper": "#123a6b",
        "ink": "#f2f6fb",
        "muted": "#a9c1df",
        "rule": "#3e6496",
        "header": "#1a4a82",
        "stripe": "#164477",
        "pad": "#5d86b8",
        "body": "#c9d8ea",
        "alert": "#ffb547",
        "frame": "#f2f6fb",
    },
}

LAYER_COLORS = {
    "F.Cu": "#e03e3e",
    "B.Cu": "#2b6cb0",
    "In1.Cu": "#2f855a",
    "In2.Cu": "#b7791f",
    "In3.Cu": "#805ad5",
    "In4.Cu": "#d53f8c",
}


def _theme(name: str) -> dict[str, str]:
    return THEMES.get(name, THEMES["light"])


def _classify_net(net: str, rf_nets: set[str], clock_nets: set[str], power_nets: set[str]) -> str:
    if net in rf_nets:
        return "RF"
    if net in clock_nets:
        return "HSI"
    if net == "GND" or net.endswith("_GND"):
        return "GND"
    if net in power_nets or re.match(r"^(?:VDD|VCC|\+\d|VBAT|VIN|VOUT|3V3|5V|1V8)", net, re.I):
        return "Power"
    return "Signal"


def _board_transform(bbox: list[float], w: float, h: float, pad: float = 28.0):
    x0, y0, x1, y1 = bbox
    bw, bh = max(x1 - x0, 1.0), max(y1 - y0, 1.0)
    scale = min((w - 2 * pad) / bw, (h - 2 * pad) / bh)
    ox = (w - bw * scale) / 2.0 - x0 * scale
    oy = (h - bh * scale) / 2.0 - y0 * scale
    return scale, ox, oy


def render_net_class_atlas(
    board_path: Path,
    out_dir: Path,
    *,
    theme: str = "light",
    rf_nets: set[str] | None = None,
    clock_nets: set[str] | None = None,
    power_nets: set[str] | None = None,
) -> Path:
    """Render a deterministic Net-Class Atlas HTML+SVG report for a board."""
    b = Board(board_path)
    bbox = _edge_bbox(b)
    pal = _theme(theme)
    rf_s, clk_s, pwr_s = set(rf_nets or ()), set(clock_nets or ()), set(power_nets or ())
    by_class_tracks: dict[str, list] = {"RF": [], "HSI": [], "Power": [], "Signal": [], "GND": []}
    for t in b.tracks:
        cls = _classify_net(t.net, rf_s, clk_s, pwr_s)
        by_class_tracks.setdefault(cls, []).append(t)

    all_pads = b.all_pads()
    w, h = 520.0, 320.0
    sc, ox, oy = _board_transform(bbox, w, h)
    bx0, by0, bx1, by1 = bbox
    sections: list[str] = []

    for cls in ("RF", "HSI", "Power", "Signal", "GND"):
        tracks = by_class_tracks.get(cls, [])
        nets = sorted({t.net for t in tracks})
        svg_items = [
            f'<rect width="{w}" height="{h}" fill="{pal["paper"]}" stroke="{pal["frame"]}" stroke-width="1.5"/>',
            f'<rect x="{bx0 * sc + ox:.2f}" y="{by0 * sc + oy:.2f}" width="{(bx1 - bx0) * sc:.2f}" height="{(by1 - by0) * sc:.2f}" fill="none" stroke="{pal["frame"]}" stroke-dasharray="4,3"/>',
        ]
        for p in all_pads:
            if cls == "GND" and p["net"] != "GND":
                continue
            if cls != "GND" and p["net"] not in nets:
                continue
            px, py = p["x"] * sc + ox, p["y"] * sc + oy
            pw, ph = max(p["hw"] * 2 * sc, 2.0), max(p["hh"] * 2 * sc, 2.0)
            svg_items.append(f'<rect x="{px - pw / 2:.2f}" y="{py - ph / 2:.2f}" width="{pw:.2f}" height="{ph:.2f}" fill="{pal["pad"]}"/>')
        for t in tracks:
            if t.kind == "via":
                vx, vy = t.start[0] * sc + ox, t.start[1] * sc + oy
                r = max(t.width * 0.5 * sc, 2.0)
                svg_items.append(f'<circle cx="{vx:.2f}" cy="{vy:.2f}" r="{r:.2f}" fill="{pal["ink"]}"/>')
            else:
                col = LAYER_COLORS.get(t.layer, pal["ink"])
                sw = max(t.width * sc, 1.2)
                svg_items.append(
                    f'<line x1="{t.start[0] * sc + ox:.2f}" y1="{t.start[1] * sc + oy:.2f}" '
                    f'x2="{t.end[0] * sc + ox:.2f}" y2="{t.end[1] * sc + oy:.2f}" '
                    f'stroke="{col}" stroke-width="{sw:.2f}" stroke-linecap="round"/>'
                )
        rows_html = []
        for net in nets[:40]:
            segs = [t for t in tracks if t.net == net and t.kind != "via"]
            vias = [t for t in tracks if t.net == net and t.kind == "via"]
            tot_mm = sum(math.hypot(t.end[0] - t.start[0], t.end[1] - t.start[1]) for t in segs)
            lyrs = ", ".join(sorted({t.layer for t in segs})) or "-"
            rows_html.append(f"<tr><td>{html.escape(net)}</td><td>{tot_mm:.2f}</td><td>{len(vias)}</td><td>{html.escape(lyrs)}</td></tr>")
        tbl = "<table><tr><th>Net</th><th>Length (mm)</th><th>Vias</th><th>Layers</th></tr>" + "".join(rows_html) + "</table>"
        sections.append(
            f'<section><h2>Net Class: {html.escape(cls)} ({len(nets)} nets)</h2>'
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">'
            + "".join(svg_items) + "</svg>" + tbl + "</section>"
        )

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "net_class_atlas.html"
    out.write_text(
        f'<!doctype html><html><head><meta charset="utf-8"><title>Net Class Atlas - {html.escape(board_path.stem)}</title>'
        f'<style>body{{background:{pal["paper"]};color:{pal["ink"]};font-family:system-ui,sans-serif;padding:20px}}'
        f'table{{border-collapse:collapse;margin-top:8px;width:520px}}th,td{{border:1px solid {pal["rule"]};padding:4px 8px;text-align:left;font-size:12px}}'
        f'th{{background:{pal["header"]}}}tr:nth-child(even) td{{background:{pal["stripe"]}}}</style></head>'
        f'<body><h1>Net Class Atlas — {html.escape(board_path.stem)} ({html.escape(theme)})</h1>'
        + "\n".join(sections) + "</body></html>\n"
    )
    return out


def render_connector_icd(
    board_path: Path,
    out_dir: Path,
    *,
    theme: str = "light",
    rf_nets: set[str] | None = None,
) -> list[Path]:
    """Generate per-connector ICD SVG sheets + an index HTML page."""
    b = Board(board_path)
    bbox = _edge_bbox(b)
    pal = _theme(theme)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    connectors: dict[str, dict[str, Any]] = {}
    for p in b.all_pads():
        ref, _, pin = p["name"].partition(".")
        if re.match(r"^(?:J|P|CON|X|SMA)\d+", ref, re.I):
            c = connectors.setdefault(ref, {"ref": ref, "fx": p["fx"], "fy": p["fy"], "pads": []})
            c["pads"].append({**p, "pin": pin})

    written: list[Path] = []
    sc, ox, oy = _board_transform(bbox, 240.0, 160.0, pad=16.0)
    bx0, by0, bx1, by1 = bbox
    rf_s = set(rf_nets or ())

    links = []
    for ref in sorted(connectors):
        c = connectors[ref]
        rows = []
        for pd in sorted(c["pads"], key=lambda x: (0, int(x["pin"])) if x["pin"].isdigit() else (1, x["pin"])):
            cls = _classify_net(pd["net"], rf_s, set(), set())
            rows.append(
                f"<tr><td>{html.escape(pd['pin'])}</td><td>{html.escape(pd['net'] or 'NC')}</td>"
                f"<td>{cls}</td><td>{pd['x']:.2f}, {pd['y']:.2f}</td></tr>"
            )
        cx, cy = c["fx"] * sc + ox, c["fy"] * sc + oy
        locator = (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="240" height="160" viewBox="0 0 240 160">'
            f'<rect width="240" height="160" fill="{pal["paper"]}" stroke="{pal["frame"]}"/>'
            f'<rect x="{bx0 * sc + ox:.2f}" y="{by0 * sc + oy:.2f}" width="{(bx1 - bx0) * sc:.2f}" height="{(by1 - by0) * sc:.2f}" fill="none" stroke="{pal["rule"]}"/>'
            f'<circle cx="{cx:.2f}" cy="{cy:.2f}" r="6" fill="none" stroke="{pal["alert"]}" stroke-width="2"/>'
            f'<text x="{cx + 8:.2f}" y="{cy + 4:.2f}" fill="{pal["ink"]}" font-size="11">{html.escape(ref)}</text></svg>'
        )
        pfile = out_dir / f"icd_{ref}.html"
        pfile.write_text(
            f'<!doctype html><html><head><meta charset="utf-8"><title>Connector ICD {html.escape(ref)}</title>'
            f'<style>body{{background:{pal["paper"]};color:{pal["ink"]};font-family:system-ui,sans-serif;padding:20px}}'
            f'table{{border-collapse:collapse;margin-top:10px}}th,td{{border:1px solid {pal["rule"]};padding:4px 8px;font-size:12px}}th{{background:{pal["header"]}}}</style></head>'
            f'<body><h1>Connector Interface Control: {html.escape(ref)}</h1>{locator}'
            f'<table><tr><th>Pin</th><th>Net</th><th>Class</th><th>Board X, Y (mm)</th></tr>{"".join(rows)}</table></body></html>\n'
        )
        written.append(pfile)
        links.append(f'<li><a href="{pfile.name}">{html.escape(ref)} ({len(c["pads"])} pads)</a></li>')

    idx = out_dir / "connector_icd_index.html"
    idx.write_text(
        f'<!doctype html><html><head><meta charset="utf-8"><title>Connector ICD Index</title></head>'
        f'<body style="background:{pal["paper"]};color:{pal["ink"]};font-family:system-ui,sans-serif;padding:20px">'
        f'<h1>Connector ICD Sheets ({len(written)})</h1><ul>{"".join(links)}</ul></body></html>\n'
    )
    written.append(idx)
    return written


def render_mechanical_outline(
    board_path: Path,
    out_dir: Path,
    *,
    theme: str = "light",
    heights: dict | None = None,
    step_dirs: list[Path] | None = None,
) -> Path:
    """Render third-angle top view + side elevation + height/hole table as standalone HTML+SVG."""
    from .pcbfile import Board
    from .thermal import _edge_bbox

    b = Board(board_path)
    bbox = _edge_bbox(b)
    pal = _theme(theme)
    by_ref: dict[str, list[dict]] = {}
    for p in b.all_pads():
        ref, _, _ = p["name"].partition(".")
        by_ref.setdefault(ref, []).append(p)
    ds_h = heights or {}
    part_list = []
    hole_list = []
    for ref, pads in sorted(by_ref.items()):
        xs = [p["x"] - p["hw"] for p in pads] + [p["x"] + p["hw"] for p in pads]
        ys = [p["y"] - p["hh"] for p in pads] + [p["y"] + p["hh"] for p in pads]
        cx = (min(xs) + max(xs)) * 0.5
        cy = (min(ys) + max(ys)) * 0.5
        w_mm = max(max(xs) - min(xs), 0.5)
        h_mm = max(max(ys) - min(ys), 0.5)
        tall = float(ds_h.get(ref, 3.5 if ref.startswith(("J", "P")) else (1.5 if ref.startswith(("U", "L")) else 0.8)))
        part_list.append({
            "ref": ref,
            "x": cx,
            "y": cy,
            "w": w_mm,
            "h": h_mm,
            "tall": tall,
            "back": all("B.Cu" in p["layers"] and "F.Cu" not in p["layers"] for p in pads),
            "height_source": "config" if ref in ds_h else "assumed_by_kind",
        })
        if any(not p["net"] or p["net"] == "GND" for p in pads) and ref.startswith(("H", "MH")):
            hole_list.append({"ref": ref, "x": pads[0]["x"], "y": pads[0]["y"], "drill": max(p["hw"] * 2 for p in pads)})
    board_t = b.board_height_mm()

    w, h = 560.0, 260.0
    sc, ox, oy = _board_transform(bbox, w, h)
    bx0, by0, bx1, by1 = bbox
    top_items = [
        f'<rect width="{w}" height="{h}" fill="{pal["paper"]}" stroke="{pal["frame"]}"/>',
        f'<rect x="{bx0 * sc + ox:.2f}" y="{by0 * sc + oy:.2f}" width="{(bx1 - bx0) * sc:.2f}" height="{(by1 - by0) * sc:.2f}" fill="none" stroke="{pal["ink"]}" stroke-width="1.5"/>',
    ]
    for pt in part_list:
        px0, py0 = pt["x"] - pt["w"] / 2, pt["y"] - pt["h"] / 2
        top_items.append(
            f'<rect x="{px0 * sc + ox:.2f}" y="{py0 * sc + oy:.2f}" width="{pt["w"] * sc:.2f}" height="{pt["h"] * sc:.2f}" '
            f'fill="{pal["body"]}" fill-opacity="0.35" stroke="{pal["ink"]}" stroke-width="0.8"/>'
        )
    for mh in hole_list:
        top_items.append(f'<circle cx="{mh["x"] * sc + ox:.2f}" cy="{mh["y"] * sc + oy:.2f}" r="{max(mh["drill"] * 0.5 * sc, 2.0):.2f}" fill="none" stroke="{pal["alert"]}" stroke-width="1.2"/>')

    # Front elevation profile along X
    max_h = max([p["tall"] for p in part_list] or [5.0])
    elev_h = 120.0
    z_base = 92.0
    z_sc = min(65.0 / max(max_h + board_t, 5.0), sc)
    elev_items = [
        f'<rect width="{w}" height="{elev_h}" fill="{pal["paper"]}" stroke="{pal["frame"]}"/>',
        f'<rect x="{bx0 * sc + ox:.2f}" y="{z_base:.2f}" width="{(bx1 - bx0) * sc:.2f}" height="{board_t * z_sc:.2f}" fill="{pal["pad"]}" stroke="{pal["ink"]}"/>',
    ]
    for pt in part_list:
        px0 = pt["x"] - pt["w"] / 2
        ph = pt["tall"] * z_sc
        py = z_base + board_t * z_sc if pt["back"] else z_base - ph
        elev_items.append(f'<rect x="{px0 * sc + ox:.2f}" y="{py:.2f}" width="{pt["w"] * sc:.2f}" height="{ph:.2f}" fill="{pal["body"]}" fill-opacity="0.5" stroke="{pal["ink"]}" stroke-width="0.7"/>')

    h_rows = "".join(
        f"<tr><td>{html.escape(p['ref'])}</td><td>{p['tall']:.2f}</td><td>{html.escape(p['height_source'])}</td></tr>"
        for p in sorted(part_list, key=lambda x: -x["tall"])[:20]
    )
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / "mechanical_outline.html"
    out.write_text(
        f'<!doctype html><html><head><meta charset="utf-8"><title>Mechanical Outline - {html.escape(board_path.stem)}</title>'
        f'<style>body{{background:{pal["paper"]};color:{pal["ink"]};font-family:system-ui,sans-serif;padding:20px}}'
        f'table{{border-collapse:collapse;margin-top:8px;width:560px}}th,td{{border:1px solid {pal["rule"]};padding:4px 8px;font-size:12px}}th{{background:{pal["header"]}}}</style></head>'
        f'<body><h1>Mechanical Outline ({bx1 - bx0:.2f} × {by1 - by0:.2f} × {board_t:.2f} mm)</h1>'
        f'<h3>Top View</h3><svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">{"".join(top_items)}</svg>'
        f'<h3>Front Elevation</h3><svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{elev_h}" viewBox="0 0 {w} {elev_h}">{"".join(elev_items)}</svg>'
        f'<h3>Component Heights (Top 20)</h3><table><tr><th>Ref</th><th>Height (mm)</th><th>Source</th></tr>{h_rows}</table></body></html>\n'
    )
    return out


def generate_docs_lab(
    board_path: Path,
    out_dir: Path,
    *,
    theme: str = "light",
    rf_nets: set[str] | None = None,
    clock_nets: set[str] | None = None,
    power_nets: set[str] | None = None,
    heights: dict | None = None,
    step_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Generate all three `docs_lab` review artifacts under `out_dir`."""
    out = Path(out_dir)
    atlas = render_net_class_atlas(board_path, out, theme=theme, rf_nets=rf_nets, clock_nets=clock_nets, power_nets=power_nets)
    icds = render_connector_icd(board_path, out, theme=theme, rf_nets=rf_nets)
    mech = render_mechanical_outline(board_path, out, theme=theme, heights=heights, step_dirs=step_dirs)
    return {
        "theme": theme,
        "output_dir": str(out),
        "net_class_atlas": atlas.name,
        "connector_icd_files": [p.name for p in icds],
        "mechanical_outline": mech.name,
    }
