#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A .kicad_pcb read as geometry: pads, segments, vias, and a clearance test.

THE PAD TRANSFORM LIVES HERE AND NOWHERE ELSE. Other RF scripts here
ask this module where a pad is, because a sign error in it is
invisible -- it lands pads up to 6 mm away, and the wrong answer looks
plausible enough to "disprove" a set of rotations that were right.

    ax = fx + px*cos(t) + py*sin(t)
    ay = fy - px*sin(t) + py*cos(t)

validated to 0.000 mm against pcbnew's own GetPosition() over all 1450
pads of a two-sided board -- which is the check that matters, because
KiCad's DRC only reports the pads it has something to say about and on
these boards those are all on the front. THE SAME TRANSFORM SERVES BOTH
SIDES: a flipped footprint's pads are stored already in the flipped
frame. This file used to negate the local Y for a back-side footprint,
which put 276 of 603 back pads up to 3.810 mm out of place. A pad's own
(at x y rot) third element adds to the footprint's rotation.
"""
import math
import re


# ==========================================================================
# s-expressions
# ==========================================================================
def sexp(s, i=0):
    """Minimal reader. Returns (node, next_index). Atoms are str."""
    n = len(s)
    while i < n and s[i] in " \t\r\n":
        i += 1
    if s[i] == "(":
        out = []
        i += 1
        while True:
            while i < n and s[i] in " \t\r\n":
                i += 1
            if s[i] == ")":
                return out, i + 1
            v, i = sexp(s, i)
            out.append(v)
    if s[i] == '"':
        buf = []
        i += 1
        while s[i] != '"':
            if s[i] == "\\":
                i += 1
            buf.append(s[i])
            i += 1
        return "".join(buf), i + 1
    j = i
    while j < n and s[j] not in ' \t\r\n()"':
        j += 1
    return s[i:j], j


def kids(node, tag):
    return [c for c in node if isinstance(c, list) and c and c[0] == tag]


def kid(node, tag):
    g = kids(node, tag)
    return g[0] if g else None


def footprint_pose(fp):
    """A footprint's origin and rotation, degrees: (x, y, rot).

    KiCad 10 and earlier write it as (at x y rot). KiCad 11 (board file version 20261031) writes
    (transform (translate x y) (rotate rot) (scale 1 1)) instead; a flipped footprint still has scale 1 1
    there, its local coordinates already flipped as before, so the transform above serves both. A
    transform that scales, mirrors or has a part this doesn't know would put pads somewhere else, so it
    raises rather than guess.
    """
    at = kid(fp, "at")
    if at is not None:
        return float(at[1]), float(at[2]), float(at[3]) if len(at) > 3 else 0.0
    tr = kid(fp, "transform")
    if tr is None:
        raise ValueError("a footprint with neither (at ...) nor (transform ...)")
    other = [c[0] for c in tr[1:] if isinstance(c, list) and c[0] not in ("translate", "rotate", "scale")]
    scale = kid(tr, "scale")
    if other or (scale is not None and (float(scale[1]), float(scale[2])) != (1.0, 1.0)):
        raise ValueError("a footprint transform this reader can't apply: %s" % (other or ["scale %s %s" % (scale[1], scale[2])]))
    move, turn = kid(tr, "translate"), kid(tr, "rotate")
    return (float(move[1]) if move else 0.0, float(move[2]) if move else 0.0, float(turn[1]) if turn else 0.0)


_TRANSFORM = re.compile(r"\(transform\s*\(translate\s+(\S+)\s+(\S+)\)\s*\(rotate\s+(\S+)\)\s*\(scale\s+1\s+1\)\s*\)")


def poses_as_at(text):
    """A board's text with each KiCad 11 footprint (transform ...) written back as the (at x y rot) it replaced.

    For a tool that finds a footprint's place only by its (at ...), as KiCadRoutingTools does: given a
    KiCad 11 board, it puts every pad at the origin's frame and routes nothing that joins. KiCad 11 still
    reads (at ...). A transform with a scale or a part this can't write is refused, never passed on.
    """
    def at(m):
        x, y, rot = m.group(1), m.group(2), m.group(3)
        return "(at %s %s)" % (x, y) if float(rot) == 0 else "(at %s %s %s)" % (x, y, rot)
    out = _TRANSFORM.sub(at, text)
    if "(transform" in out:
        raise ValueError("a footprint transform that can't be written as (at ...): %s" % out[out.index("(transform"):][:120])
    return out


def spans(s, i=0):
    """One s-expression from s[i:] with where it sits: (tag, start, end, children), and the index after it."""
    n = len(s)
    while s[i] in " \t\r\n":
        i += 1
    if s[i] != "(":
        raise ValueError("expected ( at %d" % i)
    start, i, children, tag = i, i + 1, [], None
    while True:
        while s[i] in " \t\r\n":
            i += 1
        c = s[i]
        if c == ")":
            return (tag, start, i + 1, children), i + 1
        if c == "(":
            child, i = spans(s, i)
            children.append(child)
        elif c == '"':
            j = i + 1
            while s[j] != '"':
                j += 2 if s[j] == "\\" else 1
            if tag is None:
                tag = s[i + 1:j]
            i = j + 1
        else:
            j = i
            while j < n and s[j] not in ' \t\r\n()"':
                j += 1
            if tag is None:
                tag = s[i:j]
            i = j


def _num(v):
    t = ("%.6f" % v).rstrip("0").rstrip(".")
    return "0" if t in ("-0", "") else t


def _quoted(s, node):
    """The quoted strings directly in a node, in order: a property's name and value."""
    _, a, b, children = node
    out, i = [], a + 1
    for child in children + [(None, b, b, [])]:
        body = s[i:child[1]]
        k = 0
        while True:
            k = body.find('"', k)
            if k < 0:
                break
            j = k + 1
            while body[j] != '"':
                j += 2 if body[j] == "\\" else 1
            out.append(body[k + 1:j])
            k = j + 1
        i = child[2]
    return out


def set_properties(text, edits):
    """A board's text with footprint properties changed and nothing else: what place_silk sets, written into the file
    so that no footprint goes through KiCad's UpdateItems, which loses text angles on save (10.99, c508d01f46).

    `edits` maps a reference to {property name: change}, a change holding any of: at = (x, y, angle) in the
    footprint's own frame, angle on the board as both KiCad 10 and 11 write it; hide = bool; font = (w, h, thickness)
    mm. A property that isn't there, or a reference no footprint has, is an error: nothing is added."""
    root, _ = spans(text)
    out, seen = [], set()
    for fp in (c for c in root[3] if c[0] == "footprint"):
        props = {(_quoted(text, c) or [""])[0]: c for c in fp[3] if c[0] == "property"}
        ref = _quoted(text, props["Reference"])[1] if "Reference" in props else None
        if ref not in edits:
            continue
        seen.add(ref)
        for name, change in edits[ref].items():
            if name not in props:
                raise ValueError("%s has no %s property" % (ref, name))
            node = props[name]
            kids = {c[0]: c for c in node[3]}
            if "at" in change:
                x, y, a = change["at"]
                at = kids["at"]
                out.append((at[1], at[2], "(at %s %s %s)" % (_num(x), _num(y), _num(a))))
            if "unlocked" in kids:
                out.append((kids["unlocked"][1], kids["unlocked"][2], ""))
            if "hide" in change:
                if "hide" in kids:
                    out.append((kids["hide"][1], kids["hide"][2], "(hide yes)" if change["hide"] else ""))
                elif change["hide"]:
                    layer = kids.get("layer") or kids["at"]
                    out.append((layer[2], layer[2], " (hide yes)"))
            if "font" in change:
                w, h, t = change["font"]
                font = {c[0]: c for c in kids["effects"][3]}["font"]
                fkids = {c[0]: c for c in font[3]}
                out.append((fkids["size"][1], fkids["size"][2], "(size %s %s)" % (_num(h), _num(w))))
                if "thickness" in fkids:
                    out.append((fkids["thickness"][1], fkids["thickness"][2], "(thickness %s)" % _num(t)))
                else:
                    out.append((fkids["size"][2], fkids["size"][2], " (thickness %s)" % _num(t)))
    missing = sorted(set(edits) - seen)
    if missing:
        raise ValueError("no footprint with reference %s" % ", ".join(missing))
    for a, b, new in sorted(out, reverse=True):
        text = text[:a] + new + text[b:]
    return text


def to_local(fx, fy, frot_deg, ax, ay):
    """A board point in a footprint's own frame: the inverse of the pad transform at the top of this file."""
    t = math.radians(frot_deg)
    dx, dy = ax - fx, ay - fy
    return dx * math.cos(t) - dy * math.sin(t), dx * math.sin(t) + dy * math.cos(t)


# ==========================================================================
# geometry
# ==========================================================================
def pt_rect(px, py, cx, cy, hx, hy, ang):
    """Distance from a point to a ROTATED RECTANGLE, 0 inside.

    Pads are rectangles and must be tested as rectangles. A circumscribed
    circle makes a 1.95 x 0.60 mm SOIC pad look 1.02 mm wide in every
    direction, which is how a 3.17 mm hop comes back "blocked" while
    fourteen identical hops on the same board route without complaint.
    """
    dx, dy = px - cx, py - cy
    a = math.radians(ang)
    lx = dx * math.cos(a) - dy * math.sin(a)
    ly = dx * math.sin(a) + dy * math.cos(a)
    return math.hypot(max(abs(lx) - hx, 0.0), max(abs(ly) - hy, 0.0))


def pt_seg(px, py, x1, y1, x2, y2):
    vx, vy = x2 - x1, y2 - y1
    L2 = vx * vx + vy * vy
    if L2 < 1e-12:
        return math.hypot(px - x1, py - y1)
    t = max(0.0, min(1.0, ((px - x1) * vx + (py - y1) * vy) / L2))
    return math.hypot(px - (x1 + t * vx), py - (y1 + t * vy))


def mst(points):
    """Euclidean minimum spanning tree length.

    The honest floor for a net with more than two pads. Measuring such a
    net against the pad-to-pad distance of two of them counts its
    legitimate branches as excess -- which is how a bias-T tap on every
    channel of a board first read as 3.54 mm of waste apiece.
    """
    if len(points) < 2:
        return 0.0
    inside, out = [points[0]], list(points[1:])
    total = 0.0
    while out:
        best, bi = None, 0
        for i, q in enumerate(out):
            d = min(math.hypot(q[0] - r[0], q[1] - r[1]) for r in inside)
            if best is None or d < best:
                best, bi = d, i
        total += best
        inside.append(out.pop(bi))
    return total


def axis_snap(x1, y1, x2, y2, tol=0.02):
    """Force a nearly-horizontal or nearly-vertical run to be exactly one.

    Pad centres carry floating-point noise -- a pad meant for a row at
    y=10.000 lands at y=9.999668 -- so a run that is straight to the eye
    is 0.0003 mm off axis in the file. KiCad does not care. Freerouting
    does: it reports "traces not 45 degree" and then never writes its
    session file. The offset is three orders of magnitude inside the pad,
    so snapping cannot miss it.
    """
    if abs(y2 - y1) < tol:
        y2 = y1
    if abs(x2 - x1) < tol:
        x2 = x1
    return (round(x1, 4), round(y1, 4), round(x2, 4), round(y2, 4))


# ==========================================================================
# the board
# ==========================================================================
class Pad(object):
    def __init__(self, ref, num, x, y, hx, hy, ang, net, layers, shape):
        self.ref, self.num, self.x, self.y = ref, num, x, y
        self.hx, self.hy, self.ang = hx, hy, ang
        self.net, self.layers, self.shape = net, layers, shape

    def on(self, layer):
        """Through-hole pads carry "*.Cu" and obstruct every layer, which
        is what they physically do."""
        return any(l == layer or l == "*.Cu" or
                   (l.startswith("*.") and layer.endswith(l[1:]))
                   for l in self.layers)

    def clear_of(self, px, py, need):
        return pt_rect(px, py, self.x, self.y, self.hx, self.hy,
                       self.ang) >= need

    def __repr__(self):
        return "%s.%s@(%.3f,%.3f)" % (self.ref, self.num, self.x, self.y)


class Board(object):
    """Read-only geometry plus rewrite/save. Never edited through a tool
    that keeps its own in-memory copy: such a copy goes stale the moment
    anything else writes the file, and in this workflow that is every
    kicad-cli run with --save-board."""

    def __init__(self, path, clearance=0.2, step=0.05):
        self.path = path
        self.clearance = clearance
        self.step = step
        self.text = open(path).read()
        root, _ = sexp(self.text)
        self.pads, self.segs, self.vias = [], [], []
        for fp in kids(root, "footprint"):
            fx, fy, frot = footprint_pose(fp)
            ref = ""
            for pr in kids(fp, "property"):
                if len(pr) > 2 and pr[1] == "Reference":
                    ref = pr[2]
            t = math.radians(frot)
            for pd in kids(fp, "pad"):
                pat = kid(pd, "at")
                px, py = float(pat[1]), float(pat[2])
                prot = float(pat[3]) if len(pat) > 3 else 0.0
                # NO NEGATION FOR A BACK-SIDE FOOTPRINT -- KiCad stores a
                # flipped footprint's pads already in the flipped frame,
                # so one rotation serves both sides. Measured against
                # pcbnew's GetPosition() over 1450 pads: without this,
                # 276 of 603 back pads land up to 3.810 mm out; with it,
                # all 1357 uniquely-named pads agree to 0.000 mm.
                ax = fx + px * math.cos(t) + py * math.sin(t)
                ay = fy - px * math.sin(t) + py * math.cos(t)
                sz = kid(pd, "size")
                hx, hy = float(sz[1]) / 2.0, float(sz[2]) / 2.0
                nk = kid(pd, "net")
                lay = kid(pd, "layers") or []
                # A PAD'S ANGLE IN THE FILE IS ABSOLUTE: the footprint's
                # rotation is already in it.  Adding frot again swaps a
                # pad's width and height on a footprint at 90/270 and
                # mis-turns it at any other angle.  Checked against
                # pcbnew's pad polygons.
                self.pads.append(Pad(ref, pd[1], ax, ay, hx, hy,
                                     prot,
                                     (nk[2] if len(nk) > 2 else nk[1]) if nk and len(nk) > 1 else "",
                                     lay[1:], pd[2]))
                # .shape is the pad TYPE (smd, thru_hole); .form is its outline (circle, rect,
                # oval, roundrect).  A round pad tested as its bounding square reads a corner
                # 0.99 mm from a 0.75 mm-radius pin as copper.
                self.pads[-1].form = pd[3] if len(pd) > 3 else ""
        for sg in kids(root, "segment"):
            s, e = kid(sg, "start"), kid(sg, "end")
            self.segs.append(dict(
                x1=float(s[1]), y1=float(s[2]),
                x2=float(e[1]), y2=float(e[2]),
                net=(kid(sg, "net") or ["", ""])[1],
                layer=(kid(sg, "layer") or ["", ""])[1],
                locked=bool(kids(sg, "locked")),
                w=float((kid(sg, "width") or ["", 0.2])[1])))
        for v in kids(root, "via"):
            a = kid(v, "at")
            self.vias.append(dict(
                x=float(a[1]), y=float(a[2]),
                net=(kid(v, "net") or ["", ""])[1],
                d=float((kid(v, "size") or ["", 0.6])[1]),
                # KEEP THE LOCK AND THE DRILL.  D188.  save() deletes every via
                # block and rebuilds it from this dict, so a field that is
                # not read here is a field deleted from the board.  Any
                # tool that opens a board and saves it -- even one that
                # only ADDS vias somewhere else -- silently unlocked every
                # via already on it and reset every drill to 0.30.
                dr=float((kid(v, "drill") or ["", 0.30])[1]),
                locked=bool(kids(v, "locked"))))
        self.index = {(p.ref, p.num): p for p in self.pads}

    # ------------------------------------------------------- measurement
    def net_pads(self, net):
        return [p for p in self.pads if p.net == net]

    def net_len(self, net):
        return sum(math.hypot(s["x2"] - s["x1"], s["y2"] - s["y1"])
                   for s in self.segs if s["net"] == net)

    def net_vias(self, net):
        return sum(1 for v in self.vias if v["net"] == net)

    def net_bends(self, net):
        """direction changes on this net's polyline"""
        dirs = set()
        for s in self.segs:
            if s["net"] == net:
                dirs.add(round(math.degrees(math.atan2(
                    s["y2"] - s["y1"], s["x2"] - s["x1"])) % 180.0, 1))
        return max(0, len(dirs) - 1)

    def floor(self, net, a=None, z=None):
        """spanning-tree lower bound over the net's own pads"""
        P = self.net_pads(net)
        if len(P) > 2:
            return mst([(p.x, p.y) for p in P])
        if a and z and a in self.index and z in self.index:
            pa, pz = self.index[a], self.index[z]
            return math.hypot(pz.x - pa.x, pz.y - pa.y)
        return mst([(p.x, p.y) for p in P])

    # -------------------------------------------------------- clearance
    def blocked(self, x1, y1, x2, y2, net, layer, w):
        """First obstruction on a candidate run, or None.

        Same-layer obstacles only, except through-hole pads. Sampled
        along the run rather than solved, because the rectangle test is
        cheap and the sampling pitch is far finer than any pad.
        """
        half = w / 2.0
        L = math.hypot(x2 - x1, y2 - y1)
        n = max(2, int(L / self.step) + 1)
        for i in range(n + 1):
            t = i / float(n)
            px, py = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
            for p in self.pads:
                if p.net == net or not p.on(layer):
                    continue
                if not p.clear_of(px, py, self.clearance + half):
                    return "pad %s.%s" % (p.ref, p.num)
            for s in self.segs:
                if s["net"] == net or s["layer"] != layer:
                    continue
                if pt_seg(px, py, s["x1"], s["y1"], s["x2"], s["y2"]) \
                        < self.clearance + half + s["w"] / 2.0:
                    return "trace %s" % s["net"]
            for v in self.vias:
                if v["net"] == net:
                    continue
                if math.hypot(px - v["x"], py - v["y"]) \
                        < self.clearance + half + v["d"] / 2.0:
                    return "via %s" % v["net"]
        return None

    # -------------------------------------------------------- rewriting
    def rewrite(self, net, runs, w, layer="F.Cu", locked=False):
        """Drop every segment and via on `net`, lay `runs` instead.

        locked=True makes KiCad write (locked yes), which the DSN export
        turns into (type fix) -- the form Freerouting routes AROUND.
        """
        self.segs = [s for s in self.segs if s["net"] != net]
        self.vias = [v for v in self.vias if v["net"] != net]
        for (x1, y1, x2, y2) in runs:
            self.segs.append(dict(x1=x1, y1=y1, x2=x2, y2=y2, net=net,
                                  layer=layer, w=w, locked=locked))

    def via(self, x, y, net, d=0.6):
        """A run that changes layer needs one of these at BOTH ends.
        Not on a fine-pitch pad: via-in-pad on a 0.5 mm QFN costs four
        hole_clearance and two clearance violations. Offset it and reach
        it with a surface stub."""
        self.vias.append(dict(x=x, y=y, net=net, d=d))

    def save(self, out=None):
        body = self.text
        body = re.sub(r'\n\t\(segment\n(?:.*?\n)*?\t\)', '', body)
        body = re.sub(r'\n\t\(via\n(?:.*?\n)*?\t\)', '', body)
        add = []
        for s in self.segs:
            add.append(
                '\t(segment\n\t\t(start %.4f %.4f)\n\t\t(end %.4f %.4f)\n'
                '\t\t(width %.2f)\n\t\t(layer "%s")\n%s\t\t(net "%s")\n\t)'
                % (s["x1"], s["y1"], s["x2"], s["y2"], s["w"], s["layer"],
                   "\t\t(locked yes)\n" if s.get("locked") else "",
                   s["net"]))
        for v in self.vias:
            add.append(
                '\t(via\n\t\t(at %.4f %.4f)\n\t\t(size %.2f)\n'
                '\t\t(drill %.2f)\n\t\t(layers "F.Cu" "B.Cu")\n'
                '%s\t\t(net "%s")\n\t)'
                % (v["x"], v["y"], v["d"], v.get("dr", 0.30),
                   "\t\t(locked yes)\n" if v.get("locked") else "",
                   v["net"]))
        i = body.rindex(")")
        body = body[:i] + "\n".join(add) + "\n" + body[i:]
        open(out or self.path, "w").write(body)
        return len(self.segs), len(self.vias)


# ==========================================================================
# the chain spec
# ==========================================================================
class ChainSpecError(ValueError):
    """A chain spec that can't be read, or doesn't say what it must."""


def _pad(text, where):
    ref, dot, pin = str(text).partition(".")
    if not (ref and dot and pin):
        raise ChainSpecError("%s: %r should be REF.PIN, such as J1.1" % (where, text))
    return (ref, pin)


_CHAIN_META_KEYS = {
    "chains", "chain", "extra_chains", "width_mm", "rf_line_width_mm", "net_width_mm",
    "hsi_pairs", "hsi_clocks", "power_rails", "part_watts", "placement",
    "guidelines", "locked_rotation", "moat_barriers", "rigid_clusters", "pin_contracts",
}
_BOARD_DESC_KEYS = _CHAIN_META_KEYS | {
    "name", "summary", "band_mhz", "supply_v", "outline_mm", "stackup",
    "parts", "nets", "ports", "open_pins", "spice", "layout", "project",
    "stages", "design_table",
}


def load_chains(path):
    """Read a chain spec or board description: each RF net's ENTRY and EXIT pad.

    Everything else on the net is a TAP and gets a perpendicular stub off
    the spine. Written out rather than inferred, because a "furthest pair"
    heuristic picks the wrong spine for any multi-pad combining node.

    Accepts either a `chains_<board>.yaml` chain spec:

        width_mm: 0.3              # optional (or rf_line_width_mm), default 0.30
        net_width_mm: {RF2: 0.5}   # optional
        chains:
          - {net: RF1, entry: J1.1, exit: U1.2}   # `leave` alias accepted for `exit`

    or a board description YAML using `chain: [[RF1, J1.1, U1.2], ...]`.

    Returns (chains, width, net_width), chains as (net, (ref, pin), (ref, pin)).
    A Python chain spec is refused: it would be code run from the project
    folder. `edaloop convert-chains` turns one into YAML.
    """
    if str(path).endswith(".py"):
        raise ChainSpecError("%s is Python, which edaloop no longer runs. Convert it with: "
                             "edaloop convert-chains %s" % (path, path))
    try:
        import yaml
    except ImportError:
        raise ChainSpecError("reading %s needs PyYAML: pip install pyyaml, or run this through edaloop" % path) from None
    with open(path) as fh:
        doc = yaml.safe_load(fh)
    if not isinstance(doc, dict):
        raise ChainSpecError("%s: needs a non-empty 'chains:' list" % path)

    chains = []
    if "chains" in doc:
        raw = doc.get("chains")
        if not isinstance(raw, list) or not raw:
            raise ChainSpecError("%s: needs a non-empty 'chains:' list" % path)
        for i, row in enumerate(raw):
            where = "%s: chains[%d]" % (path, i)
            if not isinstance(row, dict):
                raise ChainSpecError("%s: needs exactly net, entry and exit" % where)
            keys = set(row)
            has_exit = "exit" in keys and "leave" not in keys and keys == {"net", "entry", "exit"}
            has_leave = "leave" in keys and "exit" not in keys and keys == {"net", "entry", "leave"}
            if not (has_exit or has_leave):
                raise ChainSpecError("%s: needs exactly net, entry and exit" % where)
            out_pad = row["exit"] if "exit" in row else row["leave"]
            chains.append((str(row["net"]), _pad(row["entry"], where), _pad(out_pad, where)))
        allowed = _BOARD_DESC_KEYS if "chain" in doc or "parts" in doc else _CHAIN_META_KEYS
    elif "chain" in doc:
        raw = doc.get("chain")
        if not isinstance(raw, list) or not raw:
            raise ChainSpecError("%s: needs a non-empty 'chain:' or 'chains:' list" % path)
        for i, row in enumerate(raw):
            where = "%s: chain[%d]" % (path, i)
            if isinstance(row, dict):
                keys = set(row)
                if not (keys == {"net", "entry", "exit"} or keys == {"net", "entry", "leave"}):
                    raise ChainSpecError("%s: needs exactly net, entry and exit" % where)
                out_pad = row["exit"] if "exit" in row else row["leave"]
                chains.append((str(row["net"]), _pad(row["entry"], where), _pad(out_pad, where)))
            elif isinstance(row, (list, tuple)) and len(row) == 3:
                chains.append((str(row[0]), _pad(row[1], where), _pad(row[2], where)))
            else:
                raise ChainSpecError("%s: needs [net, entry, exit]" % where)
        for j, row in enumerate(doc.get("extra_chains") or []):
            where = "%s: extra_chains[%d]" % (path, j)
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                raise ChainSpecError("%s: needs [net, entry, exit]" % where)
            chains.append((str(row[0]), _pad(row[1], where), _pad(row[2], where)))
        allowed = _BOARD_DESC_KEYS
    else:
        raise ChainSpecError("%s: needs a non-empty 'chains:' list" % path)

    unknown = set(doc) - allowed
    if unknown:
        raise ChainSpecError("%s: unknown key(s) %s" % (path, ", ".join(sorted(unknown))))
    width = float(doc.get("width_mm", doc.get("rf_line_width_mm", 0.30)))
    layout_nw = (doc.get("layout") or {}).get("net_width") if isinstance(doc.get("layout"), dict) else None
    raw_nw = doc.get("net_width_mm") or layout_nw or {}
    net_width = {str(k): float(v) for k, v in raw_nw.items()}
    return chains, width, net_width


def dump_chains(chains, width=None, net_width=None, note=""):
    """Write a chain spec as YAML, with no dependency: every string is JSON-quoted, which YAML reads as is."""
    import json
    q = json.dumps
    lines = ["# " + ln for ln in note.splitlines()] if note else []
    if width is not None:
        lines.append("width_mm: %s" % float(width))
    if net_width:
        lines.append("net_width_mm: {%s}" % ", ".join("%s: %s" % (q(k), float(v)) for k, v in net_width.items()))
    lines.append("chains:")
    for net, entry, leave in chains:
        lines.append("  - {net: %s, entry: %s, exit: %s}" % (q(net), q("%s.%s" % tuple(entry)), q("%s.%s" % tuple(leave))))
    return "\n".join(lines) + "\n"
