"""Board operations that need pcbnew. Runs under KiCad's own Python 3.9.

One operation per process: pcbnew cannot load a second board in the same
process after the first save. Runs as a script, so of this package it imports only
channel_groups, which needs nothing but the standard library.

    kicad_ops.py export_dsn   <in.kicad_pcb> <out.kicad_pcb> <out.dsn> <keep,nets>
    kicad_ops.py import_ses   <in.kicad_pcb> <in.ses> <out.kicad_pcb>
    kicad_ops.py add_locked   <in.kicad_pcb> <tracks.json> <out.kicad_pcb>
    kicad_ops.py fill_zones   <in.kicad_pcb> <out.kicad_pcb>
    kicad_ops.py build_board  <seed.kicad_pcb> <spec.json> <out.kicad_pcb>
    kicad_ops.py board_facts  <in.kicad_pcb> <out.json>
    kicad_ops.py place_silk   <in.kicad_pcb> <out.kicad_pcb>
    kicad_ops.py z_coupon     <in.kicad_pcb> <net> <width_mm> <out.kicad_pcb>
    kicad_ops.py add_vias     <in.kicad_pcb> <vias.json> <out.kicad_pcb>
    kicad_ops.py remove_vias  <in.kicad_pcb> <points.json> <out.kicad_pcb>
    kicad_ops.py remove_tracks <in.kicad_pcb> <tracks.json> <out.kicad_pcb>
    kicad_ops.py export_footprints <in.kicad_pcb> <out.pretty>
    kicad_ops.py add_voids    <in.kicad_pcb> <voids.json> <out.kicad_pcb>
"""
import json
import math
import os
import re
import sys

import channel_groups
import outline_fit
import pcbnew


def export_dsn(src, dst, dsn, keep_nets="GND", scope="unlocked"):
    """Remove copper, then export. Scope "unlocked" keeps locked items; "all" removes them too. Ground stays."""
    keep = set(keep_nets.split(","))
    board = pcbnew.LoadBoard(src)
    removed = kept = 0
    for track in list(board.GetTracks()):
        if (track.IsLocked() and scope != "all") or track.GetNetname() in keep:
            kept += 1
        else:
            board.Remove(track)
            removed += 1
    pcbnew.SaveBoard(dst, board)
    if not pcbnew.ExportSpecctraDSN(board, dsn):
        raise SystemExit("ExportSpecctraDSN failed")
    print(json.dumps({"removed": removed, "kept": kept}))


def _sample_arc_pts_py39(x1, y1, xm, ym, x2, y2, step_mm=0.05):
    """Sample circular arc through (x1,y1)->(xm,ym)->(x2,y2) (Python 3.9 compatible)."""
    det = 2.0 * (x1 * (ym - y2) + xm * (y2 - y1) + x2 * (y1 - ym))
    if abs(det) < 1e-12:
        return [(x1, y1), (xm, ym), (x2, y2)]
    s1 = x1 * x1 + y1 * y1
    s2 = xm * xm + ym * ym
    s3 = x2 * x2 + y2 * y2
    cx = (s1 * (ym - y2) + s2 * (y2 - y1) + s3 * (y1 - ym)) / det
    cy = (s1 * (x2 - xm) + s2 * (x1 - x2) + s3 * (xm - x1)) / det
    r = math.hypot(x1 - cx, y1 - cy)
    tau = 2.0 * math.pi
    a1 = math.atan2(y1 - cy, x1 - cx)
    am = math.atan2(ym - cy, xm - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    ccw_m = (am - a1) % tau
    ccw_e = (a2 - a1) % tau
    sweep = ccw_e if ccw_m < ccw_e else -(tau - ccw_e)
    arc_len = r * abs(sweep)
    steps = max(2, min(256, int(math.ceil(arc_len / max(float(step_mm), 0.02)))))
    return [(cx + r * math.cos(a1 + sweep * i / steps), cy + r * math.sin(a1 + sweep * i / steps)) for i in range(steps + 1)]


def add_locked(src, spec, dst):
    """Add locked segments or circular arcs from a JSON list of net, start, [mid,] end, width and layer."""
    board = pcbnew.LoadBoard(src)
    nets = board.GetNetsByName()
    ids = {board.GetLayerName(i): i for i in range(pcbnew.PCB_LAYER_ID_COUNT)}
    added = 0
    for item in json.load(open(spec)):
        if item.get("mid") is not None:
            track = pcbnew.PCB_ARC(board)
            track.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(item["start"][0]), pcbnew.FromMM(item["start"][1])))
            track.SetMid(pcbnew.VECTOR2I(pcbnew.FromMM(item["mid"][0]), pcbnew.FromMM(item["mid"][1])))
            track.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(item["end"][0]), pcbnew.FromMM(item["end"][1])))
        else:
            track = pcbnew.PCB_TRACK(board)
            track.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(item["start"][0]), pcbnew.FromMM(item["start"][1])))
            track.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(item["end"][0]), pcbnew.FromMM(item["end"][1])))
        track.SetWidth(pcbnew.FromMM(item["width"]))
        track.SetLayer(ids[item["layer"]])
        track.SetNet(nets[item["net"]])
        track.SetLocked(True)
        board.Add(track)
        added += 1
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"added": added}))


def fill_zones(src, dst):
    board = pcbnew.LoadBoard(src)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"zones": len(board.Zones())}))


def import_ses(src, ses, dst):
    board = pcbnew.LoadBoard(src)
    if not pcbnew.ImportSpecctraSES(board, ses):
        raise SystemExit("ImportSpecctraSES failed")
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"tracks": len(board.GetTracks())}))


# ---------------------------------------------------------------- placement

_RAIL_NAME = re.compile(r"^(VDD|VCC|VBUS|V\+|\+?\d+V\d*|VIN|VBAT|V[0-9].*)", re.I)


def _pose(fp, x, y, rot):
    fp.SetOrientationDegrees(rot)
    fp.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y)))


def _pad_xy(fp, number):
    for pad in fp.Pads():
        if pad.GetNumber() == number:
            q = pad.GetPosition()
            return pcbnew.ToMM(q.x), pcbnew.ToMM(q.y)
    raise SystemExit("%s has no pad %s" % (fp.GetReference(), number))


def _at_pad(fp, rot, number, x, y):
    _pose(fp, 0, 0, rot)
    dx, dy = _pad_xy(fp, number)
    _pose(fp, x - dx, y - dy, rot)


def _courtyard(fp, gap):
    """A part's courtyard, grown by half the gap. Uses B.CrtYd for flipped parts, falling back to the opposite courtyard
    or the footprint's bounding box when KiCad can't close the courtyard."""
    fp.BuildCourtyardCaches()
    layer = pcbnew.B_CrtYd if fp.IsFlipped() else pcbnew.F_CrtYd
    s = pcbnew.SHAPE_POLY_SET(fp.GetCourtyard(layer))
    if s.OutlineCount() == 0:
        other = pcbnew.F_CrtYd if fp.IsFlipped() else pcbnew.B_CrtYd
        s = pcbnew.SHAPE_POLY_SET(fp.GetCourtyard(other))
    if s.OutlineCount() == 0:
        b = fp.GetBoundingBox(False)
        s = pcbnew.SHAPE_POLY_SET()
        s.NewOutline()
        for x, y in ((b.GetLeft(), b.GetTop()), (b.GetRight(), b.GetTop()), (b.GetRight(), b.GetBottom()), (b.GetLeft(), b.GetBottom())):
            s.Append(x, y)
    s.Inflate(pcbnew.FromMM(gap / 2.0), pcbnew.CORNER_STRATEGY_ROUND_ALL_CORNERS, pcbnew.FromMM(0.01))
    return s


def _hit(fp, others, gap):
    mine = _courtyard(fp, gap)
    for other in others:
        x = pcbnew.SHAPE_POLY_SET(mine)
        x.BooleanIntersection(_courtyard(other, gap))
        if x.Area() > 0:
            return other.GetReference()
    return None


def _load_footprint(fpid, dirs):
    if ":" not in fpid:
        raise SystemExit("footprint %s has no library: write it as library:name" % fpid)
    lib, name = fpid.split(":", 1)
    for root in dirs:
        path = os.path.join(root, lib + ".pretty")
        if os.path.isdir(path):
            fp = pcbnew.FootprintLoad(path, name)
            if fp:
                fp.SetFPID(pcbnew.LIB_ID(lib, name))
                return fp
    raise SystemExit("footprint not found: %s" % fpid)


def _attach(fps, item):
    """Pose one part relative to a pad or part already posed."""
    fp = fps[item["ref"]]
    if item.get("pad"):
        ax, ay = _pad_xy(fps[item["to"].split(".")[0]], item["to"].split(".")[1])
        _at_pad(fp, item["rot"], str(item["pad"]), ax + item.get("dx", 0.0), ay + item.get("dy", 0.0))
    else:
        c = fps[item["to"]].GetPosition()
        _pose(fp, pcbnew.ToMM(c.x) + item.get("dx", 0.0), pcbnew.ToMM(c.y) + item.get("dy", 0.0), item["rot"])
    return fp


# ---------------------------------------------------------------- deriving a layout

SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3}


def _farads(value):
    """A capacitor's value for ordering, smallest first. Anything unreadable sorts last."""
    import re
    text = str(value).strip().replace("\u00b5", "u").replace("\u03bc", "u")
    # 4u7 is 4.7 uF: the multiplier letter stands in for the decimal point.
    m = re.match(r"(\d+)([pnum])(\d+)", text)
    if m:
        return float(m.group(1) + "." + m.group(3)) * SI[m.group(2)]
    m = re.match(r"([\d.]+)\s*([pnum])?", text)
    return float(m.group(1)) * SI.get(m.group(2) or "", 1.0) if m else 1e9


def _rot_for(fp, a, b, direction):
    """The rotation that points the vector from pad a to pad b, or from the origin to pad b, along a direction on the board.

    A pad on a part with more than two faces the way its side of the package does, not the way it lies from the centre. On a QFN, the
    second pin sits well off the middle of its side, and pointing the centre-to-pad line along the board turned the part 33.8 degrees, so
    that the line ran in across the corner of the pad beside it."""
    _pose(fp, 0, 0, 0)
    bx, by = _pad_xy(fp, b)
    ax, ay = _pad_xy(fp, a) if a is not None else (0.0, 0.0)
    v = math.degrees(math.atan2(by - ay, bx - ax))
    if a is None and len(list(fp.Pads())) > 2:
        v = round(v / 90.0) * 90.0
    d = math.degrees(math.atan2(direction[1], direction[0]))
    return round((v - d) % 360, 1)


def _pad_span(fp, rot, a, b, direction):
    """How far apart two pads sit in a direction at this rotation."""
    _pose(fp, 0, 0, rot)
    ax, ay = _pad_xy(fp, a)
    bx, by = _pad_xy(fp, b)
    return abs((bx - ax) * direction[0] + (by - ay) * direction[1])


def _reach(fp, rot, pad, direction):
    """How far a part's courtyard extends from a pad, in a direction, at this rotation."""
    _pose(fp, 0, 0, rot)
    px, py = _pad_xy(fp, pad)
    box = _courtyard(fp, 0).BBox()
    corners = [(pcbnew.ToMM(x), pcbnew.ToMM(y)) for x in (box.GetLeft(), box.GetRight()) for y in (box.GetTop(), box.GetBottom())]
    return max((x - px) * direction[0] + (y - py) * direction[1] for x, y in corners)


def _pad_reach(fp, rot, pad, direction):
    """How far a pad's copper extends from its centre, in a direction, at this rotation."""
    _pose(fp, 0, 0, rot)
    px, py = _pad_xy(fp, pad)
    box = next(q for q in fp.Pads() if q.GetNumber() == pad).GetBoundingBox()
    corners = [(pcbnew.ToMM(x), pcbnew.ToMM(y)) for x in (box.GetLeft(), box.GetRight()) for y in (box.GetTop(), box.GetBottom())]
    return max((x - px) * direction[0] + (y - py) * direction[1] for x, y in corners)


class NoFold(SystemExit):
    """A row between a loop-through part's ports that neither fits straight nor folds."""


FOLD_TAP_STUB_MM = 0.1      # the stub a fold gives a tap it sets beside the line, when the description gives none: rf_rules' 0.1 mm


def tap_stub(stub, ref):
    """`rf_layout.tap_stub_mm` for one tap: one number for every tap, or {REF: mm} for the taps named, the rest on the line."""
    if isinstance(stub, dict):
        return stub.get(ref)
    return stub


def tap_offset(half_line, stub, pad_reach):
    """How far a tap's RF pad centre sits off the line's centre: the line's half width, the stub from its edge, then the pad's own reach
    back toward the line. None leaves the pad on the line."""
    if stub is None:
        return 0.0
    return half_line + float(stub) + pad_reach


EXIT_CLEARANCE_MM = 0.2     # copper to copper beside a pad's exit: the Default net class's clearance, as boardgen writes it
JOG_MIN_MM = 0.01           # an exit pad nearer the line than this is on it. A pad-to-pad turn rounded to 0.1 degree leaves less


def _is_square(rot):
    return abs((float(rot) + 45.0) % 90.0 - 45.0) < 0.05


def _exit_clear(fp, rot, number, direction, nets, half):
    """Whether a line `half` wide each side, clearance included, leaves a pad along a direction without crossing a pad of the same part
    on another net. A pad with no number is counted as another net's.

    It's asked in the part's own frame, with the direction turned into it, since a pad's bounding box at an odd angle is far bigger
    than the pad: at 49.6 degrees a TT1224's 4 mm ground pad's box reached into the line from pad 1, and the pad doesn't. A pad
    square in its footprint is then exact."""
    r = math.radians(float(rot))
    direction = (math.cos(r) * direction[0] - math.sin(r) * direction[1], math.sin(r) * direction[0] + math.cos(r) * direction[1])
    _pose(fp, 0, 0, 0.0)
    px, py = _pad_xy(fp, number)
    mine = nets.get(number)
    for pad in fp.Pads():
        n = pad.GetNumber()
        if n == number or (n and mine is not None and nets.get(n) == mine):
            continue
        box = pad.GetBoundingBox()
        corners = [(pcbnew.ToMM(x) - px, pcbnew.ToMM(y) - py) for x in (box.GetLeft(), box.GetRight()) for y in (box.GetTop(), box.GetBottom())]
        # The box's corners in turn round it, as (along, across), so that its edges join neighbours.
        ring = [(cx * direction[0] + cy * direction[1], -cx * direction[1] + cy * direction[0]) for cx, cy in (corners[0], corners[1], corners[3], corners[2])]
        ahead = _ahead_in_band(ring, half)
        if ahead is not None and ahead > 0.0:
            return False
    return True


def _ahead_in_band(ring, half):
    """How far along a convex polygon, given as (along, across) points in turn, reaches within `half` of the line, or None when
    no part of it is. Its corners inside the band, and where its edges cross the band's sides. Copper that only touches the band's
    side, to a nanometre, as a 0.25 mm line with 0.2 mm clearance does between 0.5 mm pitch pins, is outside it."""
    half -= 1e-6
    inside = [a for a, c in ring if -half < c < half]
    for (a1, c1), (a2, c2) in zip(ring, ring[1:] + ring[:1]):
        for side in (-half, half):
            if (c1 - side) * (c2 - side) < 0:
                inside.append(a1 + (a2 - a1) * (side - c1) / (c2 - c1))
    return max(inside) if inside else None


def _aimed_clear(fp, rot, entry, leave, travel, nets, half):
    """Whether, at a pad-to-pad turn, the line reaches the entry pad from behind along the row and leaves the exit pad forwards
    along it without crossing the part's own pads on other nets. On operacake's SKY13322 switch U3, RF in on pin 8 in the middle
    of one side and out on pin 1 at the far corner of the other, the turn is -153.4 degrees, and the line into pin 8 ran over
    pin 7."""
    return _exit_clear(fp, rot, entry, (-travel[0], -travel[1]), nets, half) and _exit_clear(fp, rot, leave, travel, nets, half)


def _square_rot(fp, entry, leave, travel, nets, half, fallback, choice=0):
    """A square rotation for a part whose RF pads a pad-to-pad turn would leave at an angle, such as a TT1224 limiter's opposite corners.

    Each RF pad must face its way along the row: the entry pad's line leaves it backwards along the row, and the exit pad's forwards,
    neither crossing the part's own pads on other nets. The square rotations that do are ranked by how near the exit pad sits to the
    entry pad's line, so that the line's jog across the row is least, then by how near they are to the pad-to-pad turn. `choice` picks
    one by rank, the last if there are fewer.

    A part whose RF pads sit on two sides that meet, as LimeRFE's SKYA21003 switch U10 takes RF in on pin 2 at the left and out on
    pin 5 at the bottom, has no such rotation. Aimed pad to pad it turned 36.9 degrees, and the line out of pin 5 ran over ground
    pin 6. It's set square instead with its entry pad facing back along the row and its exit pad facing straight out across it,
    for `_side_exit` to send the line out that way. Only when none does either: the fallback."""
    back = (-travel[0], -travel[1])
    ranked = []
    for rot in (0.0, 90.0, 180.0, 270.0):
        if not (_exit_clear(fp, rot, entry, back, nets, half) and _exit_clear(fp, rot, leave, travel, nets, half)):
            continue
        _pose(fp, 0, 0, rot)
        ex, ey = _pad_xy(fp, entry)
        lx, ly = _pad_xy(fp, leave)
        if (lx - ex) * travel[0] + (ly - ey) * travel[1] <= 0:
            continue
        jog = abs(-(lx - ex) * travel[1] + (ly - ey) * travel[0])
        turn = abs((rot - float(fallback) + 180.0) % 360.0 - 180.0)
        ranked.append(((round(jog, 3), turn), rot))
    ranked.sort()
    if ranked:
        return ranked[min(choice, len(ranked) - 1)][1]
    across = [(-travel[1], travel[0]), (travel[1], -travel[0])]
    sideways = []
    for rot in (0.0, 90.0, 180.0, 270.0):
        if not _exit_clear(fp, rot, entry, back, nets, half):
            continue
        _pose(fp, 0, 0, rot)
        ex, ey = _pad_xy(fp, entry)
        lx, ly = _pad_xy(fp, leave)
        if (lx - ex) * travel[0] + (ly - ey) * travel[1] <= 0 or not any(_exit_clear(fp, rot, leave, d, nets, half) for d in across):
            continue
        sideways.append((abs((rot - float(fallback) + 180.0) % 360.0 - 180.0), rot))
    sideways.sort()
    return sideways[min(choice, len(sideways) - 1)][1] if sideways else fallback


def _side_exit(fp, rot, entry, leave, travel, sides, nets, half):
    """The direction across the row a part's exit pad must leave by, or None when it can leave along the row.

    A part with its RF pads on one side, such as a switch whose input and output are pins 6 and 8 of a row of five, is
    aimed square with both pads on the line, and can't send its output forward: the line would cross pins 9 and 10. It
    can send it straight out from that side, away from the body. So can a part whose exit pad is on the side beside its entry
    pad's, off the entry's line. Only a part with more than two pads, set square, is asked, and only when its own pads block the
    way forward. A part aimed corner to corner at an angle crosses the row anyway, and is left as it was."""
    if len(list(fp.Pads())) <= 2 or not _is_square(rot):
        return None
    if _exit_clear(fp, rot, leave, travel, nets, half):
        return None
    # The line must clear the neighbouring pads as it leaves, so at a pitch too fine for the line no side is clear, and
    # the part stays as it was.
    return next(([float(d[0]), float(d[1])] for d in sides if _exit_clear(fp, rot, leave, d, nets, half)), None)


def _side_jog(fps, item, following, axis, gap):
    """How far the line moves across the row after a part that sends its output out sideways: past the part's own courtyard
    on that side, the gap, and the reach of the next part's input pad to its courtyard edge facing back."""
    across = 1 if axis == "x" else 0
    sign = 1.0 if item[5][across] > 0 else -1.0
    fp = fps[item[0]]
    _pose(fp, 0, 0, item[1])
    pad = _pad_xy(fp, str(item[3]))[across]
    box = _courtyard(fp, 0).BBox()
    lo, hi = (pcbnew.ToMM(box.GetTop()), pcbnew.ToMM(box.GetBottom())) if across else (pcbnew.ToMM(box.GetLeft()), pcbnew.ToMM(box.GetRight()))
    edge = (hi - pad) if sign > 0 else (pad - lo)
    reach = 0.0
    if following is not None and following[2] is not None:
        nxt = fps[following[0]]
        _pose(nxt, 0, 0, following[1])
        e = _pad_xy(nxt, str(following[2]))[across]
        nbox = _courtyard(nxt, 0).BBox()
        nlo, nhi = (pcbnew.ToMM(nbox.GetTop()), pcbnew.ToMM(nbox.GetBottom())) if across else (pcbnew.ToMM(nbox.GetLeft()), pcbnew.ToMM(nbox.GetRight()))
        reach = (e - nlo) if sign > 0 else (nhi - e)
    return sign * (edge + gap + reach)


def _row_lines(fps, walk, attach, line, axis, gap=0.5):
    """Where the line runs across the board at each part of a row.

    A part whose exit pad sits off its entry pad's line, a square-set TT1224 for one, moves the line across by that much for the parts
    after it, so that every hop stays straight and on its pads' axis. Where the line jogs like that, the stretch of the row with the most
    parts, counting those stacked off its taps, keeps the line the description gives, and the rest move to suit."""
    across = 1 if axis == "x" else 0
    offsets, stretch, here, counts = [], [], 0.0, [0]
    for item in walk:
        ref, rot, entry, leave = item[:4]
        offsets.append(here)
        stretch.append(len(counts) - 1)
        counts[-1] += 1 + len(attach.get(ref, []))
        if entry is not None and leave is not None and str(entry) != str(leave):
            _pose(fps[ref], 0, 0, rot)
            jog = _pad_xy(fps[ref], str(leave))[across] - _pad_xy(fps[ref], str(entry))[across]
            if len(item) > 5 and item[5]:
                index = walk.index(item)
                jog += _side_jog(fps, item, walk[index + 1] if index + 1 < len(walk) else None, axis, gap)
            if abs(jog) > JOG_MIN_MM:
                here += jog
                counts.append(0)
    keep = max(range(len(counts)), key=lambda i: (counts[i], -i))
    base = next(o for o, s in zip(offsets, stretch) if s == keep)
    return [round(float(line) + o - base, 4) for o in offsets]


def _row_end(chain, index):
    """The part and pin where the row that starts at chain[index] ends: its last hop, the one no further hop leaves from."""
    start = chain[index][1]
    for _net, _entry, leave in chain[index:]:
        ref, pin = leave.split(".")
        if not any(c[1].split(".")[0] == ref for c in chain if c[1] != start):
            return ref, pin
    return None, None


def _pair_legs(nets, chain):
    """The other leg of each balanced pair the row carries, such as an antenna's 300 ohm feed into a balun: a net off the
    chain that joins the same two parts as one of the chain's hops, and at most one part off the row, the one across the
    pair. A rail is never one, whatever it joins, and its name says what it is."""
    on_row = {x.split(".")[0] for c in chain for x in c[1:]}
    hops = [{entry.split(".")[0], leave.split(".")[0]} for _net, entry, leave in chain]
    chain_nets = {c[0] for c in chain}
    legs = set()
    for net, members in nets.items():
        refs = [m.split(".")[0] for m in members]
        if net in chain_nets or net == "GND" or _RAIL_NAME.match(net):
            continue
        if {r for r in refs if r in on_row} in hops and len([r for r in refs if r not in on_row]) <= 1:
            legs.add(net)
    return legs


def _across_pair(by_pin, pin, legs):
    """Whether a part with `pin` on a row net has only ground and one leg of the pair on its other pins, as a GDT across
    a balanced feed does."""
    others = [n for p, n in by_pin.items() if p != pin]
    return sum(n in legs for n in others) == 1 and all(n in legs or n == "GND" for n in others) and len(by_pin) <= 3


def _derive_layout(fps, spec, square=False, choice=0):
    """Rotations and bias positions from the netlist, so that a new board needs only its parts and nets.

    The row: each part's input and output pads on the line, facing along it. A two-pin part with one pin on an RF net is a tap, reaching
    up if its other end is a rail and down if that's ground. Its RF pad is on the line, unless `rf_layout.tap_stub_mm` is set: then it sits
    beside the line, that far from the line's edge, on a stub. Rails rise from each tap in one column: the
    smallest capacitor nearest the choke, then the bulk, then any link onward. Capacitors go in pairs, the first pair at the rail's
    feed, where the cable's RF arrives, and the next at the load.

    A part with more than two pads is aimed pad to pad, which turns it to an odd angle when its RF pads sit on different corners. With
    `square`, such a part is set square instead, at `_square_rot`'s `choice`, and the line jogs across the row at it: see `_row_lines`.
    """
    layout, pins = spec["layout"], spec["pins"]
    chain, nets, parts = spec["chain"], spec["nets"], spec["parts"]
    axis = layout["axis"]
    travel = (0.0, 1.0) if axis == "y" else (1.0, 0.0)
    up = (1.0, 0.0) if axis == "y" else (0.0, -1.0)
    down = (-up[0], -up[1])
    rules = spec.get("rf_layout") or {}
    stub = rules.get("tap_stub_mm")
    widths = spec.get("net_width") or {}
    chain_nets = {c[0] for c in chain}
    on_row = {x.split(".")[0] for c in chain for x in c[1:]}
    # A module with no connectors: each path's end parts and their pads on the nets where it enters and leaves.
    port_in = {p["in"][1].split(".")[0]: p["in"][1].split(".")[1] for p in spec.get("ports") or []}
    port_out = {p["out"][1].split(".")[0]: p["out"][1].split(".")[1] for p in spec.get("ports") or []}
    taps = {}
    legs = _pair_legs(nets, chain)
    for net, entry, leave in chain:
        for member in nets[net]:
            ref, pin = member.split(".")
            if member not in (entry, leave) and ref not in on_row and ref not in taps and (len(pins[ref]) <= 2 or _across_pair(pins[ref], pin, legs)):
                taps[ref] = (net, pin)
    # Rail pairs: which anchor pad carries which capacitors.
    anchors = {}                                        # rail net -> anchor pins, feed first
    for net, _entry, _leave in reversed(chain):
        for ref, (tap_net, pin) in taps.items():
            if tap_net == net:
                far = next((p for p in pins[ref] if p != pin), None)
                rail = pins[ref].get(far)
                if rail and rail != "GND" and rail not in chain_nets and rail not in legs:
                    anchors.setdefault(rail, []).append(ref + "." + far)
    done = {r for r in taps} | on_row
    stacks = {}                                         # anchor pin -> the parts rising from it, in order

    def rail_plan(rail):
        here = anchors.get(rail, [])
        members = [m.split(".") for m in nets[rail]]
        loose = [(r, p) for r, p in members if r not in done and r in pins and len(pins[r]) == 2]
        caps = sorted([x for x in loose if pins[x[0]].get(next((q for q in pins[x[0]] if q != x[1]), "")) == "GND" and x[0][0] == "C"],
                      key=lambda x: _farads(parts[x[0]].get("value")))
        others = [x for x in loose if x not in caps]
        links = [x for x in others if pins[x[0]].get(next((q for q in pins[x[0]] if q != x[1]), "")) != "GND"]
        return here, caps, others, links
    # Load ends first, so that a link up to the supply belongs to the rail it feeds, and the supply then knows its anchors.
    order = list(anchors)[::-1]
    seen = set()
    while order:
        rail = order.pop(0)
        if rail in seen:
            continue
        seen.add(rail)
        here, caps, others, links = rail_plan(rail)
        if not here:
            continue
        pairs = max(1, len(caps) // 2)
        for a in here:
            stacks.setdefault(a, [])
        # Further anchors reached through a link on another rail arrive here before their capacitors are shared out.
        for i, a in enumerate(here[:pairs]):
            # One small and one bulk at each anchor, the small one nearest the choke.
            stacks[a] += caps[i::pairs]
        last = here[min(pairs, len(here)) - 1]
        for ref, pin in others:
            stacks[last].append((ref, pin))
            done.add(ref)
            far = next((p for p in pins[ref] if p != pin), None)
            onward = pins[ref].get(far)
            if onward and onward not in ("GND",) and onward not in chain_nets:
                anchors.setdefault(onward, []).append(ref + "." + far)
                order.append(onward)
                seen.discard(onward)
        done.update(x[0] for x in caps)

    walk, attach = [], {}

    outline = spec["outline"]
    edge = (outline[0] - layout["line"]) if outline and up[0] else (layout["line"] if outline else 20.0)
    room = edge - 1.3

    def rise(group, anchor_pin, sign, climbed):
        ref, pin = anchor_pin.split(".")
        prev_fp, prev_pad = fps[ref], pin
        prev_rot = prev_fp.GetOrientationDegrees()
        for item in stacks.get(anchor_pin, []):
            r, p = item if isinstance(item, tuple) else item
            far = next(q for q in pins[r] if q != p)
            grounded = pins[r].get(far) == "GND"
            direction = (-travel[0], -travel[1]) if grounded else sign
            rot = _rot_for(fps[r], p, far, direction)
            gap = _reach(prev_fp, prev_rot, prev_pad, sign) + _reach(fps[r], rot, p, (-sign[0], -sign[1])) + 0.15
            height = climbed[0] + gap + _reach(fps[r], rot, far, sign) + _pad_span(fps[r], rot, p, far, sign)
            if not grounded and height > room:
                # No height left for a link, so its branch turns and runs along the board instead.
                sign = (-travel[0], -travel[1])
                rot = _rot_for(fps[r], p, far, sign)
                gap = _reach(prev_fp, prev_rot, prev_pad, sign) + _reach(fps[r], rot, p, (-sign[0], -sign[1])) + 0.15
            group.append({"ref": r, "rot": rot, "pad": p, "to": prev_fp.GetReference() + "." + prev_pad, "dx": sign[0] * gap, "dy": sign[1] * gap})
            climbed[0] += gap if sign in (up, down) else 0.0
            if not grounded:
                climbed[0] += _pad_span(fps[r], rot, p, far, sign) if sign in (up, down) else 0.0
                rise(group, r + "." + far, sign, climbed)
                prev_fp, prev_pad, prev_rot = fps[r], far, rot
            else:
                prev_fp, prev_pad, prev_rot = fps[r], p, rot

    rows = []
    for index, (net, entry, leave) in enumerate(chain):
        ref = entry.split(".")[0]
        if not walk or walk[-1][3] is None:
            walk = []
            rows.append(walk)
            back = _row_end(chain, index)
            if ref in port_in:
                # A module's path starts at the pad on its entry net: the part lies from that pad toward the row.
                rot = _rot_for(fps[ref], port_in[ref], entry.split(".")[1], travel)
            elif back[0] == ref and back[1] != entry.split(".")[1]:
                # A row that comes back to the part it left, through another port, as from one SMA of a two-SMA kit to the
                # other: the part faces its return port along the row, so that the row runs between the two.
                rot = _rot_for(fps[ref], entry.split(".")[1], back[1], travel)
            else:
                rot = _rot_for(fps[ref], None, entry.split(".")[1], travel)
            walk.append([ref, rot, None, entry.split(".")[1]])
            walk_start = entry
        for ref, (tap_net, pin) in taps.items():
            if tap_net != net:
                continue
            far = next((p for p in pins[ref] if p != pin and pins[ref][p] in legs), None) or next((p for p in pins[ref] if p != pin), None)
            # A part across a balanced pair hangs off the line like a grounded tap, toward the pair's other leg, with no stack.
            grounded = far is None or pins[ref].get(far) in ("GND", None) or pins[ref].get(far) in legs
            side = down if grounded else up
            rot = _rot_for(fps[ref], pin, far, side) if far else 0.0
            half_line = float(widths.get(net, spec.get("rf_line_width_mm") or 0.0)) / 2
            mm = tap_stub(stub, ref)
            if mm is None and spec.get("fold_taps") and far:
                # A row that only fits folded, with its taps beside the line: see build_board. The stub is the shortest that takes
                # the tap's courtyard clear of its neighbours on the line, by the row's gap, so that it takes no length along the row.
                # The tap goes on after the part before it, so only the part after it can sit beside it. That part's turn isn't known
                # yet: a two-pad part lies along the row, and anything else may lie either way.
                # It's rounded up to the 0.01 mm the stub is written in, never down: a stub 0.005 mm short leaves the tap's
                # courtyard touching the next part's, and the fold then can't hang the tap off that part's pad.
                back_to_line = (-side[0], -side[1])
                # On the last hop of a row that returns to its first part, the part after is that part's return port, whose
                # courtyard is the connector's: the part before is the neighbour then.
                nxt = fps[leave.split(".")[0] if leave.split(".")[0] != walk[0][0] else entry.split(".")[0]]
                nbox = _courtyard(nxt, 0).BBox()
                w, h = pcbnew.ToMM(nbox.GetWidth()), pcbnew.ToMM(nbox.GetHeight())
                reach = (min(w, h) if len(list(nxt.Pads())) == 2 else max(w, h)) / 2
                needed = (reach + float(layout.get("gap_mm", 0.1)) + _reach(fps[ref], rot, pin, back_to_line) - half_line
                          - _pad_reach(fps[ref], rot, pin, back_to_line))
                mm = max(FOLD_TAP_STUB_MM, math.ceil(needed * 100 - 1e-6) / 100)
                spec.setdefault("taps_beside", {})[ref] = mm
            off = tap_offset(half_line, mm, _pad_reach(fps[ref], rot, pin, (-side[0], -side[1]))) if far else 0.0
            walk.append([ref, rot, pin, pin, [round(side[0] * off, 4), round(side[1] * off, 4)]])
            if far and not grounded:
                fps[ref].SetOrientationDegrees(rot)
                group = []
                _pose(fps[ref], 0, 0, rot)
                px, py = _pad_xy(fps[ref], pin)
                fx, fy = _pad_xy(fps[ref], far)
                # The stack climbs from the line, so it starts the tap's offset higher.
                rise(group, ref + "." + far, up, [abs((fx - px) * up[0] + (fy - py) * up[1]) + off])
                attach[ref] = group
        ref, pin = leave.split(".")
        # Not the hop this row started with: a row that returns to its first part ends there.
        following = next((c for c in chain if c[1].split(".")[0] == ref and c[1] != walk_start), None)
        if following:
            out_pin = following[1].split(".")[1]
            rot = _rot_for(fps[ref], pin, out_pin, travel)
            half = max(float(widths.get(n, spec.get("rf_line_width_mm") or 0.0)) for n in (net, following[0])) / 2 + EXIT_CLEARANCE_MM
            if len(list(fps[ref].Pads())) > 2 and not _is_square(rot) and (square or not _aimed_clear(
                    fps[ref], rot, pin, out_pin, travel, pins.get(ref) or {}, half)):
                # Aimed pad to pad, a part whose line would cross one of its own pads on another net is set square, as an
                # overflowing row's are, whether or not the row fits: a row that fits and shorts isn't a row.
                rot = _square_rot(fps[ref], pin, out_pin, travel, pins.get(ref) or {}, half, rot, choice)
            side = _side_exit(fps[ref], rot, pin, out_pin, travel, (up, down), pins.get(ref) or {}, half)
            # [ref, rot, entry, leave, tap offset, side exit]: a part whose exit pad can't leave along the row leaves across it.
            walk.append([ref, rot, pin, out_pin, [0.0, 0.0], side] if side else [ref, rot, pin, out_pin])
        elif ref == walk[0][0]:
            walk.append([ref, walk[0][1], pin, None])
        elif ref in port_out:
            # And ends at the pad on its exit net, which faces on along the row, away from the parts before it.
            walk.append([ref, _rot_for(fps[ref], pin, port_out[ref], travel), pin, None])
        else:
            walk.append([ref, _rot_for(fps[ref], None, pin, (-travel[0], -travel[1])), pin, None])
    # A person's rotation for a part wins over the derived one. A part whose RF pads sit on opposite corners, like a TT1224
    # limiter, is otherwise turned to put both on the line, which can make it far longer along the row.
    turned = layout.get("rotation") or {}
    for walk_row in rows:
        for item in walk_row:
            if item[0] in turned:
                item[1] = float(turned[item[0]])
    return rows, attach


def _solve_row(fps, layout, trace=None, laid=None):
    """Walk the cascade along its line: each input pad goes on the line as close as the courtyards allow.

    `lines`, from `_row_lines`, gives the line at each part where it jogs. Left out, the line is straight. A row folded to fit
    between a loop-through part's ports adds its line's segments, as point pairs, to `trace`. A straight row adds each part after
    the first to `laid`, with its stack and where the line enters and leaves it, for `_fold_into`."""
    axis = 1 if layout["axis"] == "y" else 0
    line, start = layout["line"], layout["start"]
    lines = layout.get("lines") or [line] * len(layout["walk"])
    gap, step = layout.get("gap_mm", 0.1), 0.05
    placed, inline, previous = [], [], None
    groups = layout.get("attach") or {}
    sideways = False
    # How far a fold keeps other pads from its line's centre: half the line and the critic's clearance.
    hops = layout.get("hops")
    band = float(hops["width"]) / 2 + HOP_CLEARANCE_MM if hops else 0.0

    def point(s):
        return (line, s) if axis else (s, line)

    walk = layout["walk"]
    first = walk[0][0]
    short, away = None, []
    records = []
    limit = origin = span = 0.0
    last_ref = last_pad = None
    # A row that returns to its first part, through another port, is placed between the two ports and ends at the second.
    back = str(walk[-1][2]) if len(walk) > 1 and walk[-1][0] == first and walk[-1][3] is None else None
    for row, line in zip(walk, lines):
        ref, rot, entry, leave = row[:4]
        if back is not None and ref == first and previous is not None:
            if short:
                travel = (0.0, 1.0) if axis else (1.0, 0.0)
                folded = _fold_between(fps[first], walk[0][3], back, records, travel, gap, layout.get("fold_side"),
                                       _hop_judge(fps, layout.get("hops")))
                if folded is None:
                    raise NoFold("the row doesn't fit between %s's ports: %s.%s and %s.%s are %.2f mm apart, but the row from %s.%s "
                                     "to %s.%s runs %.2f mm along the line, with %s the first part past %s.%s, and no fold of it into "
                                     "a U between the ports fits either" % (
                                         first, first, walk[0][3], first, back, span, first, walk[0][3], last_ref, last_pad,
                                         abs(previous - origin), short, first, back))
                if trace is not None:
                    trace.extend(folded)
            break
        # A tap's pad sits off the line, beside it, by this much.
        ox, oy = row[4] if len(row) > 4 else (0.0, 0.0)
        entry, leave = (str(entry) if entry is not None else None), (str(leave) if leave is not None else None)
        fp = fps[ref]
        if fp in placed:
            # A part on two chain nets, or both a tap and in another tap's stack, is posed once: where it came first.
            previous = _pad_xy(fp, leave)[axis] if leave else previous
            continue
        if previous is None:
            _pose(fp, *point(start), rot)
            # Bring the pad that faces the cascade onto the line, keeping the origin where it was asked for.
            px, py = _pad_xy(fp, leave)
            if axis:
                _pose(fp, line - (px - line), start, rot)
            else:
                _pose(fp, start, line - (py - line), rot)
            group = []
        else:
            # Past a part that sends its output out sideways, the next part's input sits straight out from that exit pad, level
            # with it along the row, unless the courtyards need it further on: 0.3 mm on, the hop out of operacake's U2 pin 8 was
            # off its pads' axis by that much.
            s = previous + (0.0 if sideways else 0.3)
            while True:
                at = point(s)
                _at_pad(fp, rot, entry, at[0] + ox, at[1] + oy)
                group = _stack(fps, [item for item in groups.get(ref, []) if fps[item["ref"]] not in placed])
                clash = _hit(fp, [x for x in inline if x not in away], gap) or _hit(fp, [x for x in placed if x not in inline and x not in away], 0.1)
                clash = clash or next((h for h in (_hit(g, placed + [fp] + [o for o in group if o is not g], 0.1)
                                                   for g in group) if h), None)
                if not clash:
                    break
                s += step
                if back is not None and not short and s > limit:
                    # Past the return port: carry on without it, to measure how long the row is.
                    short, away, s = ref, [fps[first]], previous + 0.3
                if s > start + 500:
                    raise SystemExit("no room for %s on the line: it keeps hitting %s" % (ref, clash))
        if back is not None and previous is None:
            limit = _pad_xy(fp, back)[axis]
            origin = _pad_xy(fp, leave)[axis]
            span = abs(limit - origin)
        placed += group + [fp]
        inline.append(fp)
        if previous is not None:
            here = point(s)
            beside = (ox, oy) != (0.0, 0.0)
            records.append({"ref": ref, "main": fp, "units": group + [fp], "in": here, "beside": beside, "pad": entry, "band": band,
                            "out": here if beside or entry == leave or leave is None else _pad_xy(fp, leave)})
        # A tap set beside the line (rf_layout.tap_stub_mm) takes no length along it: the next part starts from the part before
        # the tap, and goes past the tap only if their courtyards would touch.
        if not (previous is not None and (ox, oy) != (0.0, 0.0)):
            previous = _pad_xy(fp, leave)[axis] if leave else None
            sideways = len(row) > 5 and bool(row[5])
        last_ref, last_pad = ref, leave
    if laid is not None and back is None:
        laid.extend(records)
    return placed


HOP_LIMIT = 0.05            # the critic's limit on an RF hop's path over its floor
HOP_CLEARANCE_MM = 0.2


def _spanning(points):
    """The length of the shortest tree joining points: Prim's, for the few pads on one net."""
    if len(points) < 2:
        return 0.0
    total = 0.0
    best = {i: math.dist(points[0], points[i]) for i in range(1, len(points))}
    while best:
        i = min(best, key=best.get)
        total += best.pop(i)
        for j in best:
            best[j] = min(best[j], math.dist(points[i], points[j]))
    return total


def _to_segment(p, a, b):
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1.0)))
    return math.dist(p, (a[0] + t * dx, a[1] + t * dy))


def _hop_judge(fps, hops):
    """A stand-in, for the placer, for the critic's RF hop reading (placement.rf_hops): each hop's straight line from entry to
    exit pad plus a stub to each of its other pads, against its floor, the shortest tree over its own pads. Where the straight line
    passes within half the line, the clearance and most of a pad's own half size of another net's pad, the path would go round, so it
    counts 30% over. These are rough: the critic's own reading is a grid search, too slow to run per candidate. Returns a
    function of the parts placed so far that gives (hops over the critic's limit, mm over it), or None without the chain."""
    if not hops:
        return None
    pins, chain = hops["pins"], hops["chain"]

    def judge(placed):
        on = {fp.GetReference() for fp in placed}
        pads = []
        for fp in placed:
            for pad in fp.Pads():
                if pad.IsOnLayer(pcbnew.F_Cu):
                    b = pad.GetBoundingBox()
                    pads.append((pins.get(fp.GetReference(), {}).get(pad.GetNumber()), fp.GetReference() + "." + pad.GetNumber(),
                                 (pcbnew.ToMM(b.GetLeft()), pcbnew.ToMM(b.GetTop()), pcbnew.ToMM(b.GetRight()), pcbnew.ToMM(b.GetBottom()))))
        where = {name: ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2) for _net, name, box in pads}
        over, excess = 0, 0.0
        for net, a, z in chain:
            if a.split(".")[0] not in on or z.split(".")[0] not in on or a not in where or z not in where:
                continue
            pa, pz = where[a], where[z]
            own = [where[name] for n, name, _box in pads if n == net]
            floor = _spanning(own) if len(own) > 2 else math.dist(pa, pz)
            if floor <= 0:
                continue
            estimate = math.dist(pa, pz) + sum(_to_segment(p, pa, pz) for p in own if p not in (pa, pz))
            half = float(hops["net_width"].get(net, hops["width"])) / 2 + HOP_CLEARANCE_MM
            for n, _name, box in pads:
                if n == net:
                    continue
                c = ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2)
                if _to_segment(c, pa, pz) < half + max(box[2] - box[0], box[3] - box[1]) / 2 * 0.7:
                    estimate *= 1.3
                    break
            if estimate > floor * (1 + HOP_LIMIT):
                over += 1
                excess += estimate - floor * (1 + HOP_LIMIT)
        return over, round(excess, 3)
    return judge


FOLD_STEP_MM = 0.1
FOLD_TRIES = 60          # turn choices tried, best first, on each side


def _angle(d):
    """KiCad's rotation, in degrees counter-clockwise on the board, that takes travel along +x to direction d."""
    return {(1, 0): 0.0, (0, -1): 90.0, (-1, 0): 180.0, (0, 1): 270.0}[(round(d[0]), round(d[1]))]


def _turned(p, pivot, degrees):
    """A point turned about a pivot as KiCad turns a footprint: counter-clockwise on the board, where y runs down."""
    a = math.radians(degrees)
    x, y = p[0] - pivot[0], p[1] - pivot[1]
    return (pivot[0] + x * math.cos(a) + y * math.sin(a), pivot[1] - x * math.sin(a) + y * math.cos(a))


FOLD_MIN_HOP_MM = 0.3       # the shortest hop a straight row starts its search from, as `_solve_row` does


def _fold_hops(records, start, travel, gap, fixed, compact=True):
    """Each record's hop from the line point before it, for a fold to lay the row from, and the row's points along it.

    The straight row's own hop is the shortest that keeps a part's courtyard off the parts before it, except after a tap set
    beside the line: there the part also had to clear the tap and its stack where the straight row put them, but a fold hangs the
    tap at the next part's input pad instead. lna915's L3 and its C10 pushed U3 2.3 mm past C8 that way, and every fold then kept
    that hop. So a part after a tap slides back toward the line's last part, FOLD_STEP_MM at a time, never below FOLD_MIN_HOP_MM,
    for as long as its courtyard and its stack's clear the parts before it on the line and `fixed`, and each tap since the last
    part still hangs at its input pad, on one side of the line or the other, clear of them all. Where a tap can't hang there
    even before sliding, the hop is left as it was, so the fold can still set the tap back along it. The parts are left where
    they were.

    Without `compact`, each hop is the straight row's own, as the parts are.

    Returns (hops, s_in, s_out): s_in and s_out are each record's points along the row laid with those hops, a tap beside the line
    taking no length, at the end of the line before it."""
    along = lambda p: p[0] * travel[0] + p[1] * travel[1]

    def clash(units, main, against):
        return _hit(main, against, gap) or any(_hit(u, against + [o for o in units if o is not u], 0.1) for u in units if u is not main)

    def taps_hang(pending, point, against):
        # Each tap moved along to `point`, tried on its own side and then turned to the other, and put back after.
        hung = []
        for t in pending:
            d = along(point) - along(t["in"])
            _shift(t["units"], d * travel[0], d * travel[1])
            ok = not clash(t["units"], t["main"], against + hung)
            if not ok:
                _flip(t["units"], point)
                ok = not clash(t["units"], t["main"], against + hung)
                _flip(t["units"], point)
            _shift(t["units"], -d * travel[0], -d * travel[1])
            if not ok:
                return False
            hung += t["units"]
        return True

    hops, s_in, s_out = [], [], []
    last, pos, prior, pending = start, along(start), list(fixed), []
    for r in records:
        hop = along(r["in"]) - along(last)
        if r.get("beside"):
            hops.append(hop)
            s_in.append(pos)
            s_out.append(pos)
            pending.append(r)
            continue
        if compact and pending and taps_hang(pending, r["in"], prior + r["units"]):
            moved = 0.0
            while hop - moved - FOLD_STEP_MM >= FOLD_MIN_HOP_MM:
                _shift(r["units"], -FOLD_STEP_MM * travel[0], -FOLD_STEP_MM * travel[1])
                moved += FOLD_STEP_MM
                point = (r["in"][0] - moved * travel[0], r["in"][1] - moved * travel[1])
                if clash(r["units"], r["main"], prior) or not taps_hang(pending, point, prior + r["units"]):
                    moved -= FOLD_STEP_MM
                    _shift(r["units"], FOLD_STEP_MM * travel[0], FOLD_STEP_MM * travel[1])
                    break
            _shift(r["units"], moved * travel[0], moved * travel[1])
            hop -= moved
        hops.append(hop)
        s_in.append(pos + hop)
        pos += hop + along(r["out"]) - along(r["in"])
        s_out.append(pos)
        prior += r["units"]
        last, pending = r["out"], []
    return hops, s_in, s_out


def _lay_fold(records, start, heads, turns, extra, straight, gap, done, finish=None, cap=None, defer=True):
    """Lay a row's records, as placed straight, along a folded line: part i on heading `heads[k]`, k the turns at or before i. Each
    part and its stack turn about its input point as one piece, and each hop keeps at least its length in `straight`, growing in
    FOLD_STEP_MM steps where a part would touch one in `done`, then by `extra[i]`. A hop grows to 30 mm at most, or, with `cap`,
    a hop not into a turn to `cap` mm over its straight length, so that a hop that can only clear an earlier leg by running on
    along its own fails fast. `finish` is the point the line ends at, a return port's pad, or None for a row that ends at its last
    part.

    A tap beside the line hangs at the next part's input pad (see `_hang`), or at `finish`. With `defer`, it takes no room on the
    line: it hangs as that part is placed, and the part's hop grows until it can. Without, it takes room where its own hop puts it,
    as on the straight row, and hangs once every part is down, or stays there. Either way, no tap's pad but its own may sit on
    the line once it's all laid: with `defer`, the taps hang again to clear it. Returns (the line's last point, its segments, the
    parts placed), or the index of the record that found no room."""
    here, heading, done, segments = start, heads[0], list(done), []
    pending = []                                # taps beside the line since the last part on it, each with its point and way
    hung = []                                   # and those whose part is placed, each with that part's input point, its goal
    for i, r in enumerate(records):
        new = heads[sum(1 for t in turns if t <= i)]
        degrees = _angle(new) - _angle(heads[0])
        pivot = r["in"]
        for fp in r["units"]:
            fp.Rotate(pcbnew.VECTOR2I(pcbnew.FromMM(pivot[0]), pcbnew.FromMM(pivot[1])), pcbnew.EDA_ANGLE(degrees, pcbnew.DEGREES_T))
        out = _turned(r["out"], pivot, degrees)
        turning = new != heading
        main = r["main"]
        moved = [0.0, 0.0]

        def put(target, pivot=pivot, moved=moved, r=r, main=main, pending=pending, here=here):
            dx, dy = target[0] - pivot[0] - moved[0], target[1] - pivot[1] - moved[1]
            _shift(r["units"], dx, dy)
            moved[0] += dx
            moved[1] += dy
            hit = _hit(main, done, gap) or next(
                (h for h in (_hit(u, done + [o for o in r["units"] if o is not u], 0.1) for u in r["units"] if u is not main) if h), None)
            # With `defer`, the taps before it hang at its input pad, clear of the line so far, or the part moves on.
            return hit or (defer and pending and not r.get("beside")
                           and not _hang(pending, target, done + r["units"], gap, segments + [(here, target)]) and "its taps")

        # A corner part, where the line turns, is a two-pad part such as a coupling capacitor, turned to stand along the new
        # heading. The hop into it arrives straight along the old heading at the side of its first pad, and the line leaves its
        # second pad along the new one, so no hop bends. That's how lna915's released board turns at C5.
        way = heading if turning else new
        hop = straight[i]
        if r.get("beside") and defer:
            # The tap waits where its hop puts it, touching nothing it's checked against, until the next part is placed.
            target = (here[0] + hop * way[0], here[1] + hop * way[1])
            _shift(r["units"], target[0] - pivot[0], target[1] - pivot[1])
            pending.append({"r": r, "point": target, "way": way, "spot": target, "flipped": False})
            continue
        limit = 30.0 if cap is None or turning else min(30.0, hop + cap)
        while put((here[0] + hop * way[0], here[1] + hop * way[1])) and hop <= limit:
            hop += FOLD_STEP_MM
        # Extra length, to even the legs, goes on after the hop has found room, so that it always lengthens the line.
        hop += extra.get(i, 0.0)
        while True:
            target = (here[0] + hop * way[0], here[1] + hop * way[1])
            clash = put(target)
            if not clash:
                break
            hop += FOLD_STEP_MM
            if hop > (30.0 if cap is None or turning else min(30.0, limit + extra.get(i, 0.0))):
                return i
        if r.get("beside"):
            # Without `defer`: the tap holds this room, and the line runs on from where it was.
            pending.append({"r": r, "point": target, "way": way, "spot": target, "flipped": False})
            done.extend(r["units"])
            continue
        for t in pending:
            if defer:
                done.extend(t["r"]["units"])
            t["goal"] = target
        hung += pending
        pending = []
        segments.append((here, target))
        here = (out[0] + moved[0], out[1] + moved[1])
        if r["in"] != r["out"]:
            segments.append((target, here))
        heading = new
        done.extend(r["units"])
    end = finish if finish is not None else here
    line = list(segments)
    if finish is not None:
        segments.append((here, finish))
        # The last hop is only checked once it runs straight into the return port: until the legs are even it's a measure of
        # how far they miss, not a line anything has to keep off.
        if min(abs(here[0] - finish[0]), abs(here[1] - finish[1])) < 0.01:
            line.append((here, finish))
    for t in pending:
        t["goal"] = end
    if defer:
        if pending and not _hang(pending, end, done, gap, line):
            return records.index(pending[0]["r"])
        for t in pending:
            done.extend(t["r"]["units"])
        hung += pending
        # A tap hung before the hops that fold back past it were laid can sit on one: they all hang again, clear of the line.
        over = next((t for t in hung if _pads_on_line(t["r"], line)), None)
        if over is not None and not _rehang(hung, done, [], gap, line):
            return records.index(over["r"])
        return here, segments, done
    for t in hung + pending:
        # Each tap tries its part's input pad clear of everything else; where it can't, it stays where it held room, which
        # mustn't be on the line.
        if not _hang([t], t["goal"], [fp for fp in done if fp not in t["r"]["units"]], gap, line) and _pads_on_line(t["r"], line):
            return records.index(t["r"])
    return here, segments, done


def _hang(pending, goal, against, gap, segments=()):
    """Hang each tap beside a folded line at `goal`, the next part's input pad, as lna915's released board hangs L2 off P1.3: its
    stub then joins the line where a pad already is, which adds nothing to the hop's path over its floor. Where it would touch
    something there, it tries the other side of the line at that pad, turned about the line with its stack, and only then slides
    back along the line toward where its own hop put it. `pending` holds, for each tap, its record, that point and the way the line
    runs there, and where it is now: each starts again from that point, so a part that moves on can hang its taps again. Returns
    whether every tap found room clear of `against`, of the taps hung before it, and, but for its own pad that joins the line, of
    the line's `segments`; where one doesn't, every tap waits at its point."""
    move = _move_tap
    hung = []
    for t in pending:
        r, point, way = t["r"], t["point"], t["way"]
        reach = (goal[0] - point[0]) * way[0] + (goal[1] - point[1]) * way[1]
        back = math.copysign(FOLD_STEP_MM, reach)
        tries = [(reach, False), (reach, True)] + [(reach - k * back, False) for k in range(1, int(abs(reach) / FOLD_STEP_MM) + 1)]
        for d, other_side in tries:
            move(t, (point[0] + d * way[0], point[1] + d * way[1]), other_side)
            others = against + hung
            if not (_hit(r["main"], others, gap) or any(_hit(u, others + [o for o in r["units"] if o is not u], 0.1)
                                                        for u in r["units"] if u is not r["main"]) or _pads_on_line(r, segments)):
                break
        else:
            for t2 in pending:
                move(t2, t2["point"], False)
            return False
        hung += r["units"]
    return True


def _move_tap(t, to, side):
    """Move a tap waiting beside a folded line, as `_hang` holds it, so that it joins the line at `to`, turned to the other side
    of the line if `side`."""
    if t["flipped"]:
        _flip(t["r"]["units"], t["spot"])
    _shift(t["r"]["units"], to[0] - t["spot"][0], to[1] - t["spot"][1])
    if side:
        _flip(t["r"]["units"], to)
    t["spot"], t["flipped"] = to, side


def _rehang(hung, done, extra, gap, segments):
    """Hang every tap already hung beside a folded line again, in the order they were hung, each at its part's input pad and
    clear of `segments`, which a later hop adds: lna915's taps hang early, before the hops that fold back past them are laid, and
    one moving to the other side of the line can need the room the next one took. Each keeps clear of the parts in `done` that
    aren't taps, of `extra`, and of the taps hung again before it. Where one finds no room, they all go back where they were."""
    taps = {id(fp) for t in hung for fp in t["r"]["units"]}
    parts = [fp for fp in done if id(fp) not in taps] + list(extra)
    was = [(t["spot"], t["flipped"]) for t in hung]
    placed = []
    for t in hung:
        if not _hang([t], t["goal"], parts + placed, gap, segments):
            for t2, (spot, flipped) in zip(hung, was):
                _move_tap(t2, spot, flipped)
            return False
        placed += t["r"]["units"]
    return True


def _pads_on_line(r, segments):
    """Whether a tap's pads, or its stack's, sit within the record's band of a line segment: all of them but the tap's own pad,
    which its stub joins to the line. A courtyard can clear the parts on the line while a pad sits on the line between them, as a
    choke hung at one part's input pad did across the next hop on a fold."""
    band = r.get("band") or 0.0
    if not band or not segments:
        return False

    def near(box, a, b):
        # Whether segment a-b passes within `band` of the box: it crosses it, or an end or a corner is that close.
        x0, y0, x1, y1 = box
        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
        if any(_to_segment(c, a, b) < band for c in corners):
            return True
        if any(x0 - band < p[0] < x1 + band and y0 - band < p[1] < y1 + band for p in (a, b)):
            return True
        # Crossing the box from side to side, between its corners: the box's diagonals cut the segment.
        return any(_cross(a, b, corners[k], corners[k + 2]) for k in (0, 1))
    for u in r["units"]:
        for pad in u.Pads():
            if u is r["main"] and pad.GetNumber() == str(r.get("pad")):
                continue
            if not pad.IsOnLayer(pcbnew.F_Cu):
                continue
            b = pad.GetBoundingBox()
            x0, y0, x1, y1 = pcbnew.ToMM(b.GetLeft()), pcbnew.ToMM(b.GetTop()), pcbnew.ToMM(b.GetRight()), pcbnew.ToMM(b.GetBottom())
            if any(near((x0, y0, x1, y1), a, b) for a, b in segments):
                return True
    return False


def _cross(a, b, c, d):
    """Whether segments a-b and c-d cross."""
    def side(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    return side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0


def _flip(units, about):
    """Turn parts 180 degrees about a point, as a tap moves to the other side of the line."""
    for fp in units:
        fp.Rotate(pcbnew.VECTOR2I(pcbnew.FromMM(about[0]), pcbnew.FromMM(about[1])), pcbnew.EDA_ANGLE(180.0, pcbnew.DEGREES_T))


def _fold_between(port, out_pad, back_pad, records, travel, gap, side=None, judge=None):
    """Fold a row that's too long for the gap between a loop-through part's ports into a U: along the row, across it, along, back
    across, and along into the return port, the way lna915's released board snakes its amplifier between its two SMAs.

    `records` is the row as placed straight, past the return port: each part with its bias stack, and the line's points where it
    enters and leaves. The line turns only at a corner part, a two-pad part on the line, turned to stand along the new heading, so
    that no hop bends. Each part and its stack turn together, as one piece, and every hop keeps at least its straight length,
    growing in FOLD_STEP_MM steps where a part would touch another. The two legs across must come out equal, so a straight hop in
    the shorter one grows to match. A tap set beside the line takes no length along it, and hangs off the next part's input pad.

    The turn choices that can fit, by the row's straight lengths, are tried best first, the legs across nearest equal, on each side
    of the line (`side`, +1 or -1 across, tries one only). Of the folds that fit, the one `judge` scores best wins: fewest hops over
    the critic's limit, then least excess, then the shortest line. Returns the line's segments, or None when no fold fits."""
    n = len(records)
    if n < 2:
        return None
    across = (-travel[1], travel[0]) if travel[1] else (0.0, 1.0)
    along = lambda p: p[0] * travel[0] + p[1] * travel[1]
    cross = lambda p: p[0] * across[0] + p[1] * across[1]
    start, finish = _pad_xy(port, out_pad), _pad_xy(port, back_pad)
    room = along(finish) - along(start)
    saved = [[(fp, fp.GetPosition(), fp.GetOrientationDegrees()) for fp in r["units"]] for r in records]
    def restore():
        for group in saved:
            for fp, pos, rot in group:
                fp.SetOrientationDegrees(rot)
                fp.SetPosition(pos)

    def attempt(turns, sign, extra, straight, compact):
        """Place the row along the U; None if a part finds no room within 30 mm, else (miss across, room left, segments)."""
        restore()
        heads = [travel, (sign * across[0], sign * across[1]), travel, (-sign * across[0], -sign * across[1]), travel]
        got = _lay_fold(records, start, heads, turns, extra, straight, gap, [port], finish, defer=compact)
        if isinstance(got, int):
            return None
        here, segments, done = got
        return cross(finish) - cross(here), along(finish) - along(here), segments, done

    # The line turns only at a two-pad part on the line, never at a tap or at a part with more pads, whose other pins would sit
    # in the way of a line arriving from the side.
    corners = {i for i, r in enumerate(records) if r["in"] != r["out"] and len(list(r["main"].Pads())) == 2}
    sides = [side] if side in (1, -1) else [-1, 1]
    best = None
    # Each record's hop from the line point before it, the last part's exit, passing over taps set beside the line; and each
    # part's place along the row laid with those hops, to rank the turn choices. The hops are tried as short as the parts and
    # their taps allow (`_fold_hops`), with each tap hung as its part is placed, and then as the straight row has them, each tap
    # holding its own room until the row is down (`_lay_fold`): of all the folds that fit, either way, the best wins.
    for compact in (True, False):
        straight, s_in, s_out = _fold_hops(records, start, travel, gap, [port], compact)

        def leg(a, b, s_in=s_in, s_out=s_out):     # the row's length from the hop into part a to the hop into part b
            return (s_in[b] if b < n else s_out[-1]) - (s_out[a - 1] if a > 0 else along(start))

        choices = []
        for t1 in range(0, n):
            for t2 in range(t1 + 1, n):
                for t3 in range(t2 + 1, n):
                    for t4 in range(t3 + 1, n):
                        if not corners.issuperset((t1, t2, t3, t4)):
                            continue
                        flat = leg(0, t1) + leg(t2, t3) + leg(t4, n)
                        if flat > room:
                            continue
                        choices.append((abs(leg(t1, t2) - leg(t3, t4)) + flat / room, (t1, t2, t3, t4)))
        choices.sort()
        for _score, turns in choices[:FOLD_TRIES]:
            for sign in sides:
                extra = {}
                for _ in range(6):
                    got = attempt(turns, sign, extra, straight, compact)
                    if got is None:
                        break
                    miss, left, segments, done = got
                    if abs(miss) < 0.01:
                        # The last hop runs straight into the return port, and its part mustn't touch the port.
                        if left >= 0.3 and not _hit(records[-1]["main"], [port], gap):
                            length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in segments)
                            score = (*(judge(done) if judge else (0, 0.0)), round(length, 2))
                            if best is None or score < best[0]:
                                best = (score, turns, sign, dict(extra), straight, compact)
                        break
                    # Lengthen the across leg that falls short: the first if the row comes back past the port's line, else the
                    # second. The hop that grows is a straight one inside that leg, into a part on the line, so that it stays
                    # straight and the line grows with it; a leg with no such hop can't be evened.
                    a, b = (turns[0], turns[1]) if miss * sign > 0 else (turns[2], turns[3])
                    grow = next((k for k in range(a + 1, b) if not records[k].get("beside")), None)
                    if grow is None:
                        break
                    extra[grow] = extra.get(grow, 0.0) + abs(miss)
    if best is None:
        restore()
        return None
    # The best fold, placed again.
    return attempt(*best[1:])[2]


FOLD_LEGS = 6            # the most legs along the row an outline fold tries
FOLD_BEAM = 3            # turn parts tried at each end of a leg: the latest that fit along, the earliest across
FOLD_PLANS = 2000        # turn choices gathered before the best are tried
FOLD_CAP_MM = 3.0        # how far a hop along a later leg may grow past its straight length before its leg moves further across
FOLD_GROW_MM = 0.5       # and how far it moves each time
FOLD_GROWS = 24
FOLD_SLACK_MM = 0.01     # kept inside the margin, so that a part placed exactly on it isn't read as past it


def _fold_into(first, start, records, travel, axis, room, gap, judge=None):
    """Fold a row that's too long for the board outline along one line into a serpentine: along, across, back, across, along, and
    so on, each leg along the row within `room[0]` mm, and all the legs within `room[1]` mm across it.

    `first` is the row's first part, which stays where it is, `start` its exit pad, and `records` the rest of the row as placed
    straight, as for `_fold_between`. No leg runs back past the first part, so the row starts at the board's edge, as a straight
    row does: a connector there stays there. The line turns only at a two-pad part on it, which stands across the turn, and each part turns
    with its bias stack, so each leg is laid as a straight row is. Each later leg moves further across, FOLD_GROW_MM at a time,
    until it clears the legs before it. Turn choices are gathered by the row's straight lengths, fewest legs first, then the least
    length across, and tried on each side of the line. Of the folds whose parts fit the room, the one `judge` scores best wins, as
    for `_fold_between`. Returns (the line's segments, the turn parts' references), or None when no fold fits."""
    n = len(records)
    if n < 2:
        return None
    across = (-travel[1], travel[0]) if travel[1] else (0.0, 1.0)
    along = lambda p: p[0] * travel[0] + p[1] * travel[1]
    saved = [[(fp, fp.GetPosition(), fp.GetOrientationDegrees()) for fp in r["units"]] for r in records]
    # The straight row's own hops, each tap holding its room as there: an outline fold has no gap to save length in.
    straight, s_in, s_out = _fold_hops(records, start, travel, gap, [first], compact=False)

    def leg(a, b):
        return (s_in[b] if b < n else s_out[-1]) - (s_out[a - 1] if a > 0 else along(start))

    corners = sorted(i for i, r in enumerate(records) if r["in"] != r["out"] and len(list(r["main"].Pads())) == 2)
    plans = []

    def gather(turns, i0, pos, sense, wide):
        # A leg along the row from record i0, at `pos` along it from the start, running `sense`.
        if len(plans) >= FOLD_PLANS:
            return
        end = pos + sense * leg(i0, n)
        if turns and 0.0 <= end <= room[0]:
            plans.append(((len(turns), wide), tuple(turns)))
        if len(turns) // 2 + 1 >= FOLD_LEGS:
            return
        fit = [t for t in corners if t >= i0 + (1 if turns else 0) and 0.0 <= pos + sense * leg(i0, t) <= room[0]]
        for t in fit[-FOLD_BEAM:][::-1]:
            at = pos + sense * leg(i0, t)
            for t2 in [c for c in corners if c > t][:FOLD_BEAM]:
                if wide + leg(t, t2) <= room[1]:
                    gather(turns + [t, t2], t2, at, -sense, wide + leg(t, t2))

    gather([], 0, 0.0, 1, 0.0)
    plans.sort()

    def restore():
        for group in saved:
            for fp, pos, rot in group:
                fp.SetOrientationDegrees(rot)
                fp.SetPosition(pos)

    def lay(turns, sign):
        """The row laid along the serpentine, each later leg as little further across as clears the legs before it; None if a
        part finds no room."""
        heads, sense = [travel], 1
        for _ in range(len(turns) // 2):
            sense = -sense
            heads += [(sign * across[0], sign * across[1]), (sense * travel[0], sense * travel[1])]
        extra = {}
        for _ in range(FOLD_GROWS):
            restore()
            got = _lay_fold(records, start, heads, turns, extra, straight, gap, [first], None, FOLD_CAP_MM, defer=False)
            if not isinstance(got, int):
                return got
            # The leg the stuck part is on: on a leg across, nothing is left to move; on a later leg along, the hop into its
            # turn part, which runs across, grows.
            k = sum(1 for t in turns if t <= got)
            if k == 0 or k % 2:
                return None
            extra[turns[k - 1]] = extra.get(turns[k - 1], 0.0) + FOLD_GROW_MM
        return None

    along_axis, across_axis = ("y", "x") if axis == "x" else ("x", "y")
    begin = _extent([first], along_axis)[0]
    best = None
    for _score, turns in plans[:FOLD_TRIES]:
        for sign in (-1, 1):
            got = lay(turns, sign)
            if got is None:
                continue
            _here, segments, done = got
            lo, hi = _extent(done, along_axis)
            lo2, hi2 = _extent(done, across_axis)
            if hi - lo > room[0] or hi2 - lo2 > room[1] or lo < begin - 0.01:
                continue
            length = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in segments)
            score = (*(judge(done) if judge else (0, 0.0)), len(turns), round(length, 2))
            if best is None or score < best[0]:
                best = (score, turns, sign)
    if best is None:
        restore()
        return None
    # The best fold, laid again.
    return lay(best[1], best[2])[1], [records[t]["main"].GetReference() for t in best[1]]


def _stack(fps, items):
    """Pose a tap's stack. A stack that branches, as a divider off one pad does, can put two parts in one place, and moving
    the tap along the line never parts them: such a part, and what hangs off it, is left out here and goes to the shelf."""
    kept, dropped = [], set()
    for item in items:
        fp = _attach(fps, item) if item["to"].split(".")[0] not in dropped else None
        if fp is None or _hit(fp, kept, 0.1):
            dropped.add(item["ref"])
            continue
        kept.append(fp)
    return kept


def _extent(group, axis):
    boxes = [_courtyard(fp, 0).BBox() for fp in group]
    if axis == "y":
        return min(pcbnew.ToMM(b.GetLeft()) for b in boxes), max(pcbnew.ToMM(b.GetRight()) for b in boxes)
    return min(pcbnew.ToMM(b.GetTop()) for b in boxes), max(pcbnew.ToMM(b.GetBottom()) for b in boxes)


def _offset(fps, placed, offsets):
    """`layout.place`: move named parts by [dx, dy] mm from where placement put them. For what the rules can't place, such as a
    part whose RF pads sit on one side with other pins between, where a hop has to leave its pad across the row. All the moves
    are made, then each moved part is checked against every other, so that two parts moved together can't land on each other."""
    for ref, (dx, dy) in sorted(offsets.items()):
        _shift([fps[ref]], float(dx), float(dy))
    for ref in sorted(offsets):
        hit = _hit(fps[ref], [x for x in placed if x is not fps[ref]], 0)
        if hit:
            raise SystemExit("layout.place moves %s onto %s: their courtyards overlap. Change the offset, or move %s too" % (ref, hit, hit))


def _shift(group, dx, dy):
    for fp in group:
        q = fp.GetPosition()
        fp.SetPosition(pcbnew.VECTOR2I(q.x + pcbnew.FromMM(dx), q.y + pcbnew.FromMM(dy)))


def _box_mm(fp, gap=0.0):
    b = _courtyard(fp, 0).BBox()
    return (pcbnew.ToMM(b.GetLeft()) - gap, pcbnew.ToMM(b.GetTop()) - gap, pcbnew.ToMM(b.GetRight()) + gap, pcbnew.ToMM(b.GetBottom()) + gap)


def _line_bands(boxes, lines, band, axis, x0, y0, x1, y1):
    """The keep-out along the RF line, one box for each straight stretch of it. A stretch runs from the part where the line last jogged,
    so that the hop out of that part is covered, to its own last part. The first and last reach a millimetre past the row."""
    starts = [i for i in range(len(lines)) if i == 0 or abs(lines[i] - lines[i - 1]) > 1e-6]
    out = []
    for k, i in enumerate(starts):
        j = starts[k + 1] - 1 if k + 1 < len(starts) else len(lines) - 1
        first, last = boxes[max(i - 1, 0)], boxes[j]
        if axis == "x":
            lo, hi = (x0 - 1 if k == 0 else first[0]), (x1 + 1 if k == len(starts) - 1 else last[2])
            out.append((lo, lines[i] - band, hi, lines[i] + band))
        else:
            lo, hi = (y0 - 1 if k == 0 else first[1]), (y1 + 1 if k == len(starts) - 1 else last[3])
            out.append((lines[i] - band, lo, lines[i] + band, hi))
    return out


def _seat_channel_parts(fps, row, refs, spec, attach, walk, lines=None, folded=None):
    """Put a channel's own support parts in and beside its row, keeping off the RF line and the bias stacks. A folded row's line
    is its segments, each kept clear by the band."""
    layout, pins = spec["layout"], spec["pins"]
    axis, line = layout["axis"], float(layout["line"])
    boxes = [_box_mm(fp) for fp in row]
    x0, y0 = min(b[0] for b in boxes), min(b[1] for b in boxes)
    x1, y1 = max(b[2] for b in boxes), max(b[3] for b in boxes)
    margin = 12.0
    # The RF line and everything between a stack and the line stay clear, for the line itself and for its via fence.
    band = float(layout.get("rf_keepout_mm", 1.2))
    if folded:
        obstacles = [(min(a[0], b[0]) - band, min(a[1], b[1]) - band, max(a[0], b[0]) + band, max(a[1], b[1]) + band) for a, b in folded]
    elif lines and len(set(lines)) > 1:
        inline = [_box_mm(fps[w[0]]) for w in walk]
        obstacles = _line_bands(inline, lines, band, axis, x0, y0, x1, y1)
    else:
        obstacles = [(x0 - 1, line - band, x1 + 1, line + band)] if axis == "x" else [(line - band, y0 - 1, line + band, y1 + 1)]
    for fp in row:
        crowded = len(list(fp.Pads())) > 4
        obstacles.append(_box_mm(fp, 1.0 if crowded else 0.4))
    for walk_row, at in zip(walk, lines or [line] * len(walk)):
        for item in attach.get(walk_row[0], []):
            b = _box_mm(fps[item["ref"]], 0.4)
            if folded:
                # A folded row's stacks don't rise from one line, so each keeps clear only of its own box.
                obstacles.append(b)
                continue
            obstacles.append((b[0], min(b[1], at), b[2], max(b[3], at)) if axis == "x" else (min(b[0], at), b[1], max(b[2], at), b[3]))
    net_pads = {}

    def note(fp):
        by_pin = pins.get(fp.GetReference(), {})
        for pad in fp.Pads():
            net = by_pin.get(pad.GetNumber())
            if net and net not in channel_groups.GROUND:
                q = pad.GetPosition()
                net_pads.setdefault(net, []).append((pcbnew.ToMM(q.x), pcbnew.ToMM(q.y)))

    for fp in row:
        note(fp)
    region = (x0, y0 - margin, x1, y1 + margin) if axis == "x" else (x0 - margin, y0, x1 + margin, y1)
    low, high = (y0, y1) if axis == "x" else (x0, x1)
    out = []
    # Per-pin decoupling first, before anything else round the IC: each cap beside its own pin, in the pins' order, so
    # no pin's escape has to cross a neighbour's. A cap that isn't clear there is seated as usual below.
    seated = {fp.GetReference() for fp in row}
    for ic, caps in channel_groups.pin_caps(pins, seated).items():
        caps = [c for c in caps if c[0] in refs]
        if not caps:
            continue
        ic_fp = fps[ic]
        ic_box = _box_mm(ic_fp, 1.0 if len(list(ic_fp.Pads())) > 4 else 0.4)
        ic_pads = {pad.GetNumber(): pad.GetPosition() for pad in ic_fp.Pads()}
        entries = []
        for ref, ic_pin, cap_pin in caps:
            if ic_pin not in ic_pads:
                continue
            fp = fps[ref]
            shapes = {}
            for rot in (0.0, 90.0, 180.0, 270.0):
                _pose(fp, 0, 0, rot)
                pads = [(pins[ref].get(pad.GetNumber()), pcbnew.ToMM(pad.GetPosition().x), pcbnew.ToMM(pad.GetPosition().y))
                        for pad in fp.Pads() if pins[ref].get(pad.GetNumber())]
                pads.sort(key=lambda t: t[0] != pins[ref][cap_pin])     # the pin's net first
                # Beside one IC the caps sit a courtyard apart, as close as their pins; other parts keep the usual gap.
                shapes[rot] = {"box": _box_mm(fp, 0.05), "pads": pads}
            q = ic_pads[ic_pin]
            entries.append((ref, (pcbnew.ToMM(q.x), pcbnew.ToMM(q.y)), shapes))
        group = []
        for ref, (x, y, rot) in channel_groups.beside_pins(ic_box, entries).items():
            fp = fps[ref]
            _pose(fp, x, y, rot)
            if any(channel_groups._overlap(_box_mm(fp, 0.05), o) for o in obstacles):
                continue
            group.append(fp)
        for fp in group:
            obstacles.append(_box_mm(fp, 0.3))
            note(fp)
            out.append(fp)
    refs = [r for r in refs if r not in {fp.GetReference() for fp in out}]
    for ref in channel_groups.seating_order(refs, pins, {fp.GetReference() for fp in row} | {fp.GetReference() for fp in out}):
        fp = fps[ref]
        crowded = len(list(fp.Pads())) > 4
        shapes = {}
        for rot in (0.0, 90.0):
            _pose(fp, 0, 0, rot)
            by_pin = pins.get(ref, {})
            pads = []
            for pad in fp.Pads():
                net = by_pin.get(pad.GetNumber())
                if net:
                    q = pad.GetPosition()
                    pads.append((net, pcbnew.ToMM(q.x), pcbnew.ToMM(q.y)))
            shapes[rot] = {"box": _box_mm(fp, 0.8 if crowded else 0.3), "pads": pads}
        spot = channel_groups.seat(shapes, obstacles, net_pads, region, stack_low=low, stack_high=high, axis=axis)
        if spot is None:
            return out, ref
        _pose(fp, spot[0], spot[1], spot[2])
        obstacles.append(_box_mm(fp, 0.3))
        note(fp)
        out.append(fp)
    return out, None


def _place_rows(fps, layout, rows, attach, spec=None):
    """Each channel as its own row, solved alone and then stacked below the one before, clear of its bias stacks."""
    placed, floor = [], None
    gap = float(layout.get("row_gap_mm", 1.3))
    by_row = {}
    if spec and len(rows) > 1 and layout.get("channel_parts", "beside") == "beside":
        members = [{w[0] for w in walk} | {i["ref"] for w in walk for i in attach.get(w[0], [])} for walk in rows]
        owners = channel_groups.channel_owners(spec["pins"], members)
        owners.update(channel_groups.spread_bypass(spec["pins"], members, owners))
        for ref, i in owners.items():
            if ref in fps:
                by_row.setdefault(i, []).append(ref)
    elif spec and len(rows) == 1 and layout.get("channel_parts", "beside") == "beside":
        # One path: every other part with a net to place by goes round it, nearest what it joins, in place of a shelf sorted by size.
        members = {w[0] for w in rows[0]} | {i["ref"] for w in rows[0] for i in attach.get(w[0], [])}
        by_row[0] = [r for r in fps if r not in members and any(n not in channel_groups.GROUND and not n.startswith("unconnected-") for n in spec["pins"].get(r, {}).values())]
    columns = max(int(layout.get("columns", 1)), 1)
    per_column = -(-len(rows) // columns)
    column_gap = float(layout.get("column_gap_mm", 3.0))
    column_shift, reach, home, first_top = 0.0, None, 0.0, 0.0
    for index, walk in enumerate(rows):
        first = fps[walk[0][0]]
        _pose(first, 0, 0, walk[0][1])
        box = _courtyard(first, 0).BBox()
        low = pcbnew.ToMM(box.GetTop() if layout["axis"] == "y" else box.GetLeft())
        lines = _row_lines(fps, walk, attach, layout["line"], layout["axis"], float(layout.get("gap_mm", 0.1)))
        folded = []
        hops = {"chain": spec["chain"], "pins": spec["pins"], "width": float(spec.get("rf_line_width_mm") or 0.3),
                "net_width": spec.get("net_width") or {}} if spec else None
        laid = []
        row = _solve_row(fps, {**layout, "walk": walk, "attach": attach, "start": layout.get("start", 0.9 - low), "lines": lines,
                               "hops": hops}, folded, laid)
        into = spec and spec.get("fold_outline") and spec.get("outline") and not folded
        if into:
            # A row too long for the outline along one line, folded to fit it: see build_board. It starts where a straight row
            # would, and has the outline's length from there, inside the margin, and its width less the margin and the 0.9 mm a
            # folded row keeps from the edge.
            outline = spec["outline"]
            length, width = (outline[0], outline[1]) if layout["axis"] == "x" else (outline[1], outline[0])
            along_axis = "y" if layout["axis"] == "x" else "x"
            lo, hi = _extent(row, along_axis)
            begin = 0.9 if "start" not in layout else lo
            limit = length - outline_fit.MARGIN_MM
            if hi + (begin - lo) > limit:
                travel = (0.0, 1.0) if layout["axis"] == "y" else (1.0, 0.0)
                got = _fold_into(fps[walk[0][0]], _pad_xy(fps[walk[0][0]], str(walk[0][3])), laid, travel, layout["axis"],
                                 (limit - begin - FOLD_SLACK_MM, width - 0.9 - outline_fit.MARGIN_MM - FOLD_SLACK_MM),
                                 float(layout.get("gap_mm", 0.1)),
                                 _hop_judge(fps, hops))
                if got:
                    folded[:] = got[0]
                    spec.setdefault("folds", []).append({"row": index, "turns": got[1]})
        if folded:
            # A fold's legs can reach behind its connector, which the row's start is set from, and across the board past an edge
            # its line never comes near. Move the row along so that nothing sits before where its first part's courtyard begins, as
            # it would in a straight row, and across so that nothing sits closer than that to the board's edge. A folded row has no
            # one line for layout.line to set.
            along_at = _extent(row, "y" if layout["axis"] == "x" else "x")[0]
            across_at = _extent(row, "x" if layout["axis"] == "x" else "y")[0]
            behind = (0.9 if "start" not in layout else along_at) - along_at
            over = max(0.9 - across_at, 0.0)
            if into:
                # Folded to fit the outline, it also keeps inside the far edge across, as near to it as fits.
                outline = spec["outline"]
                width = outline[1] if layout["axis"] == "x" else outline[0]
                far = _extent(row, "x" if layout["axis"] == "x" else "y")[1]
                if far + over > width - outline_fit.MARGIN_MM - FOLD_SLACK_MM:
                    over = max(0.9 - across_at, width - outline_fit.MARGIN_MM - FOLD_SLACK_MM - far)
            dx, dy = (max(behind, 0.0), over) if layout["axis"] == "x" else (over, max(behind, 0.0))
            if dx or dy:
                _shift(row, dx, dy)
                folded[:] = [((a[0] + dx, a[1] + dy), (b[0] + dx, b[1] + dy)) for a, b in folded]
        if by_row.get(index):
            # A part that finds no room goes to the shelf with the shared ones rather than failing the board.
            row += _seat_channel_parts(fps, row, by_row[index], spec, attach, walk, lines, folded)[0]
        across, stack = ("y", "x") if layout["axis"] == "x" else ("x", "y")
        if index == 0:
            home, first_top = _extent(row, across)[0], _extent(row, stack)[0]
        elif index % per_column == 0:
            # A new column: along by the width of everything so far, and back to the top.
            floor, column_shift = None, reach + column_gap - home
        if column_shift:
            _shift(row, column_shift, 0) if layout["axis"] == "x" else _shift(row, 0, column_shift)
        top = _extent(row, stack)[0]
        step = (floor + gap - top) if floor is not None else (first_top - top)
        _shift(row, step, 0) if layout["axis"] == "y" else _shift(row, 0, step)
        floor = _extent(row, stack)[1]
        end = _extent(row, across)[1]
        reach = end if reach is None else max(reach, end)
        placed += row
    return placed


def _shelf(extras, placed, layout):
    """Parts on no row, such as regulators and headers, packed in lines below the rows for the router to reach. Largest first."""
    if not extras:
        return []
    def size(fp):
        b = _courtyard(fp, 0).BBox()
        return pcbnew.ToMM(b.GetWidth()), pcbnew.ToMM(b.GetHeight())
    boxes = [_courtyard(fp, 0).BBox() for fp in placed]
    left = min(pcbnew.ToMM(b.GetLeft()) for b in boxes)
    right = max(pcbnew.ToMM(b.GetRight()) for b in boxes)
    y = max(pcbnew.ToMM(b.GetBottom()) for b in boxes) + 1.5
    x = left
    span = max(right - left, 20.0)
    tallest = 0.0
    gap = 0.8
    for fp in sorted(extras, key=lambda f: -max(size(f))):
        _pose(fp, 0, 0, 0)
        w, h = size(fp)
        if x + w > left + span and x > left:
            x, y, tallest = left, y + tallest + gap, 0.0
        box = _courtyard(fp, 0).BBox()
        _pose(fp, x - pcbnew.ToMM(box.GetLeft()), y - pcbnew.ToMM(box.GetTop()), 0)
        x += w + gap
        tallest = max(tallest, h)
    return list(extras)


SHELF_GAP_MM = 0.8          # between parts packed off the rows, as on the shelf
SHELF_CLEAR_MM = 1.5        # from the rows to the first of them, as on the shelf
SHELF_STRIP = 2.0           # how much longer than wide a board with no outline is before the shelf counts as a strip: a choice,
                            # not a measurement. four_channel_demo's is 1.47


def _pack(extras, placed, region):
    """Parts on no row packed round the rows into `region` (x0, y0, x1, y1), y1 None for no limit: a skyline, each part, largest
    first, at whichever of its two turns and of the places along the skyline puts its far edge highest up, then furthest left. The
    rows, and anything else already placed, raise the skyline under them, SHELF_CLEAR_MM clear, so parts go beside the rows where
    the region is wider than they are, and below them. Returns the parts packed, or None if one doesn't fit the region."""
    x0, y0, x1, y1 = region
    gap, clear = SHELF_GAP_MM, SHELF_CLEAR_MM
    boxes = [_box_mm(fp) for fp in placed]
    # The skyline as breakpoints: from each x to the next, or to x1, at height y.
    cuts = sorted({x0, *(min(max(b[0] - clear, x0), x1) for b in boxes), *(min(max(b[2] + clear, x0), x1) for b in boxes)})
    sky = []
    for a, b in zip(cuts, cuts[1:] + [x1]):
        if b - a <= 1e-9:
            continue
        under = [box[3] + clear for box in boxes if box[0] - clear < b - 1e-9 and box[2] + clear > a + 1e-9]
        sky.append([a, max([y0] + under)])

    def size(fp, rot):
        _pose(fp, 0, 0, rot)
        b = _box_mm(fp)
        return b[2] - b[0], b[3] - b[1], b

    def spot(w):
        best = None
        for i, (x, _y) in enumerate(sky):
            if x + w > x1 + 1e-9:
                break
            top, j = 0.0, i
            while j < len(sky) and sky[j][0] < x + w - 1e-9:
                top = max(top, sky[j][1])
                j += 1
            if best is None or top < best[1] - 1e-9:
                best = (x, top)
        return best

    out = []
    for fp in sorted(extras, key=lambda f: -max(size(f, 0.0)[:2])):
        choice = None
        for rot in (0.0, 90.0):
            w, h, _b = size(fp, rot)
            got = spot(w)
            if got is None:
                continue
            key = (got[1] + h, got[0])
            if choice is None or key < choice[0]:
                choice = (key, rot, got, w, h)
        if choice is None or (y1 is not None and choice[0][0] > y1 + 1e-9):
            return None
        _key, rot, (x, y), w, h = choice
        _w, _h, b = size(fp, rot)
        _pose(fp, x - b[0], y - b[1], rot)
        out.append(fp)
        # The part's box and its gap raise the skyline from x to x + w + gap.
        end = min(x + w + gap, x1)
        rest = [s for s in sky if s[0] < x - 1e-9]
        after = next((s[1] for s in reversed(sky) if s[0] <= end + 1e-9), y0)
        rest.append([x, y + h + gap])
        if end < x1 - 1e-9:
            rest.append([end, after])
        rest += [s for s in sky if s[0] > end + 1e-9]
        sky[:] = rest
    return out


def _over_the_board(overlays, span):
    """A footprint with no pads, such as a shield cover or a logo, joins no net and takes no room on the board of its own: it sits
    over the parts, centred on them, and doesn't size the board. Its courtyard can then overlap theirs, as a cover's does."""
    left, right, top, bottom = span
    for fp in overlays:
        _pose(fp, 0, 0, 0)
        b = _box_mm(fp)
        _pose(fp, (left + right) / 2 - (b[0] + b[2]) / 2, (top + bottom) / 2 - (b[1] + b[3]) / 2, 0)


def _outline(board, x1, y1, x2, y2):
    shape = pcbnew.PCB_SHAPE(board)
    shape.SetShape(pcbnew.SHAPE_T_RECT)
    shape.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y1)))
    shape.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x2), pcbnew.FromMM(y2)))
    shape.SetLayer(pcbnew.Edge_Cuts)
    shape.SetWidth(pcbnew.FromMM(0.1))
    board.Add(shape)


def _pour(board, net, layer, x1, y1, x2, y2, clearance):
    zone = pcbnew.ZONE(board)
    zone.SetLayer(layer)
    zone.SetNet(net)
    outline = zone.Outline()
    outline.NewOutline()
    for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
        outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    zone.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
    zone.SetLocalClearance(pcbnew.FromMM(clearance))
    zone.SetMinThickness(pcbnew.FromMM(0.15))
    zone.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_ALWAYS)
    board.Add(zone)


def fits(span, outline, margin=0.5):
    """Whether parts spanning (left, right, top, bottom) sit inside an outline from the origin, with a margin. No outline always fits."""
    if outline is None:
        return True
    left, right, top, bottom = span
    return left >= margin and top >= margin and right <= outline[0] - margin and bottom <= outline[1] - margin


def _pad_nets(fps, spec):
    """Each footprint's pads against the description's pins: {ref: {pad number: net}}, the pads listed as open, and the
    problems. A pin the description leaves open gets the name KiCad gives a no-connect pin, so that schematic parity
    holds."""
    layout = spec["layout"]
    opens = set(spec["open_pins"])
    assigned, problems, unlisted = {}, [], []
    for ref, fp in fps.items():
        numbers = set()
        mine = assigned.setdefault(ref, {})
        for pad in fp.Pads():
            number = pad.GetNumber()
            if not number:
                continue
            numbers.add(number)
            name = spec["pins"][ref].get(number)
            if name:
                mine[number] = name
            elif ref + "." + number in opens:
                mine[number] = "unconnected-(%s-Pad%s)" % (ref, number)
            elif layout.get("unlisted_pads") == "open":
                unlisted.append("%s.%s" % (ref, number))
            else:
                problems.append("%s.%s is on the footprint but on no net" % (ref, number))
        problems += ["%s.%s is on a net but not on the footprint" % (ref, n) for n in spec["pins"][ref] if n not in numbers]
    if problems:
        raise SystemExit("pin and pad counts disagree on %d pads, which may be pins the schematic dropped. Confirm against the datasheet, "
                         "then list them in open_pins, or set layout.unlisted_pads to open. First: %s" % (len(problems), "; ".join(problems[:10])))
    return assigned, unlisted


def solve_placement(fps, spec):
    """Pose every footprint in `fps` for the description in `spec`, and fit the outline. Returns the parts placed, the
    parts set square, the span (left, right, top, bottom) and the outline (w, h), in mm.

    Only asks each footprint for its pads and courtyard at a pose, so it runs on pcbnew's footprints or on fpmodel's."""
    layout = spec["layout"]
    def extent(group):
        boxes = [_courtyard(fp, 0).BBox() for fp in group]
        return (min(pcbnew.ToMM(b.GetLeft()) for b in boxes), max(pcbnew.ToMM(b.GetRight()) for b in boxes),
                min(pcbnew.ToMM(b.GetTop()) for b in boxes), max(pcbnew.ToMM(b.GetBottom()) for b in boxes))

    def place(square, choice=0):
        spec["packed"] = False
        rows, attach = _derive_layout(fps, spec, square, choice)
        placed = _place_rows(fps, layout, rows, attach, spec)
        rest = [x for x in fps.values() if x not in placed]
        overlays = [x for x in rest if not len(list(x.Pads()))]
        extras = [x for x in rest if x not in overlays]
        on_rows = list(placed)
        placed += _shelf(extras, on_rows, layout)
        if extras:
            # The shelf is one strip as wide as the rows, which on a board with hundreds of parts off its rows is far longer than
            # the rows are. Where it overflows a fixed outline, the parts are packed into the outline round the rows instead. With
            # no outline, where the shelf makes a strip, a board more than SHELF_STRIP times as long as it's wide, they're packed
            # beside and below the rows into a square, and kept so if its longer side is shorter. Otherwise the board is placed as
            # before.
            outline = spec["outline"]
            span = extent(placed)
            if outline is not None and not fits(span, outline):
                packed = _pack(extras, on_rows, (0.9, 0.9, outline[0] - 0.9, outline[1] - 0.9))
                if packed is None:
                    _shelf(extras, on_rows, layout)
                else:
                    spec["packed"] = True
            elif outline is None and max(span[1] - span[0], span[3] - span[2]) > SHELF_STRIP * min(span[1] - span[0], span[3] - span[2]):
                left, right, top, bottom = extent(on_rows)
                need = (right - left) * (bottom - top) + sum((_box_mm(f)[2] - _box_mm(f)[0] + SHELF_GAP_MM) *
                                                             (_box_mm(f)[3] - _box_mm(f)[1] + SHELF_GAP_MM) for f in extras)
                width = max(right - left, 20.0, math.sqrt(need))
                _pack(extras, on_rows, (left, top, left + width, None))
                l2, r2, t2, b2 = extent(on_rows + extras)
                if max(r2 - l2, b2 - t2) < max(span[1] - span[0], span[3] - span[2]):
                    spec["packed"] = True
                else:
                    _shelf(extras, on_rows, layout)
        _offset(fps, placed, layout.get("place") or {})
        span = extent(placed)
        _over_the_board(overlays, span)
        return rows, placed + overlays, span

    try:
        rows, placed, span = place(False)
    except NoFold as refused:
        # A row between a loop-through part's ports that won't fold with its taps on the line gets one more try with them beside it,
        # where they take no length along the row. Taps beside the line measured worse on gain_block_demo, so that's never the first
        # choice, and the build says which it moved.
        spec["fold_taps"] = True
        spec["taps_beside"] = {}
        try:
            rows, placed, span = place(False)
        except NoFold:
            raise SystemExit(str(refused.code) + ", even with its taps beside the line") from None
        if not spec["taps_beside"]:
            raise SystemExit(str(refused.code)) from None
    squared = []
    if not fits(span, spec["outline"]):
        # A part turned to an odd angle to put two corner pads on the line is longer along the row than it is square. Where the row
        # doesn't fit, such parts are set square and the line jogs at them. A board that fits is never changed by this.
        # Each such part tries its square rotations in `_square_rot`'s order, least jog first, until the row fits.
        turned = {w[0]: w[1] for row in rows for w in row}
        tried = []
        for choice in range(4):
            rows2, placed2, span2 = place(True, choice)
            rotations = {w[0]: w[1] for row in rows2 for w in row}
            if rotations == turned or rotations in tried:
                break
            tried.append(rotations)
            if fits(span2, spec["outline"]):
                break
        if tried and not fits(span2, spec["outline"]):
            rows2, placed2, span2 = place(True, 0)     # none fits: report the first, with the least jog
            rotations = tried[0]
        if tried:
            squared = sorted(r for r in rotations if rotations[r] != turned.get(r))
            placed, span = placed2, span2
        else:
            rows, placed, span = place(False)
    fold_tried = False
    if spec["outline"] is not None and not fits(span, spec["outline"]):
        over = outline_fit.overflow(span, spec["outline"], layout["axis"], squared)
        length = spec["outline"][0] if layout["axis"] == "x" else spec["outline"][1]
        if over and over["row_mm"] > length - 2 * outline_fit.MARGIN_MM and not over["fits_on_axis"]:
            # Still too long along its axis, and it wouldn't fit turned: fold each row that's too long for the outline along one
            # line. Without its parts set square first, as a fold has room across for an odd angle, then with them. A row that
            # fits turned isn't folded: a straight row along the other axis is better, and the hint says so.
            fold_tried = True
            turned = {w[0]: w[1] for row in rows for w in row}
            spec["fold_outline"] = True
            for square in ([False, True] if squared else [False]):
                spec["folds"] = []
                rows2, placed2, span2 = place(square, 0)
                if spec["folds"] and fits(span2, spec["outline"]):
                    rows, placed, span = rows2, placed2, span2
                    rotations = {w[0]: w[1] for row in rows for w in row}
                    squared = sorted(r for r in rotations if rotations[r] != turned.get(r)) if square else []
                    break
            else:
                # No fold fits: placed again as before, to report.
                spec["fold_outline"], spec["folds"] = False, []
                rows, placed, span = place(bool(squared), 0)
    left, right, top, bottom = span
    if spec["outline"] is None:
        # No outline given: the smallest that holds the parts with room for the pour and stitching, with the parts moved to suit.
        side = 2.5
        dx, dy = side - left, side - top
        _shift(placed, dx, dy)
        left, right, top, bottom = left + dx, right + dx, top + dy, bottom + dy
        spec["outline"] = [round(right + side + 0.05, 1), round(bottom + side + 0.05, 1)]
    w, h = spec["outline"]
    over = outline_fit.overflow((left, right, top, bottom), (w, h), layout["axis"], squared, folded=fold_tried)
    if over:
        # As data on stdout for scripts and agents (boardgen reads it into BuildError.detail), and as one line on stderr for people.
        print(json.dumps(over), flush=True)
        raise SystemExit(outline_fit.message(over))
    return placed, squared, (left, right, top, bottom), (w, h)


def build_board(seed, spec_path, dst):
    """Parts, nets, solved positions, outline and ground pours on the seed's stackup. No tracks."""
    spec = json.load(open(spec_path))
    layout = spec["layout"]
    board = pcbnew.LoadBoard(seed)
    fps = {}
    for ref, part in spec["parts"].items():
        fp = _load_footprint(layout["footprints"][ref], spec["lib_dirs"])
        fp.SetReference(ref)
        # As schematic.shown_value: KiCad reads a symbol's empty Value as its reference, so the footprint says the same, or parity fails.
        fp.SetValue(str(part.get("value") or "").strip() or ref)
        fp.SetPath(pcbnew.KIID_PATH("/" + spec["uuids"][ref]))
        on_sheet = (spec.get("sheet_of") or {}).get(ref)
        fp.SetSheetname(on_sheet["name"] if on_sheet else "/")
        fp.SetSheetfile(on_sheet["file"] if on_sheet else os.path.basename(dst).replace(".kicad_pcb", ".kicad_sch"))
        fp.SetDNP(bool(part.get("dnp")))
        field = pcbnew.PCB_FIELD(fp, pcbnew.FIELD_T_USER, "MPN")
        field.SetText(str(part.get("mpn", "")))
        field.SetLayer(pcbnew.F_Fab)
        field.SetVisible(False)
        fp.Add(field)
        board.Add(fp)
        fps[ref] = fp
    assigned, unlisted = _pad_nets(fps, spec)
    nets = {}
    # In the order they were always added: every described pin's net, then the open pins' names, part by part.
    for name in [n for pins in spec["pins"].values() for n in pins.values()] + [n for r in fps for n in assigned[r].values()]:
        if name not in nets:
            nets[name] = pcbnew.NETINFO_ITEM(board, name)
            board.Add(nets[name])
    for ref, fp in fps.items():
        for pad in fp.Pads():
            name = assigned[ref].get(pad.GetNumber())
            if name:
                pad.SetNet(nets[name])
    placed, squared, (left, right, top, bottom), (w, h) = solve_placement(fps, spec)
    ox, oy = (float(v) for v in (layout.get("origin_mm") or [0.0, 0.0]))
    if ox or oy:
        for f in fps.values():
            pos = f.GetPosition()
            f.SetPosition(pcbnew.VECTOR2I(pos.x + pcbnew.FromMM(ox), pos.y + pcbnew.FromMM(oy)))
    _outline(board, ox, oy, ox + w, oy + h)
    inset = 0.6
    ground = nets["GND"]
    for layer in board.GetEnabledLayers().CuStack():
        _pour(board, ground, layer, ox + inset, oy + inset, ox + w - inset, oy + h - inset, layout.get("pour_clearance_mm", 0.3))
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"parts": len(placed), "unlisted_pads": unlisted, "set_square": squared, "folds": spec.get("folds") or [], "packed": bool(spec.get("packed")), "taps_beside": spec.get("taps_beside") or {}, "span_mm": [round(left, 2), round(top, 2), round(right, 2), round(bottom, 2)],
                      "outline_mm": [w, h], "origin_mm": [ox, oy],
                      "positions": {r: [round(pcbnew.ToMM(f.GetPosition().x) - ox, 3),
                                        round(pcbnew.ToMM(f.GetPosition().y) - oy, 3),
                                        f.GetOrientationDegrees()] for r, f in fps.items()}}))


def _local_clearance(pad, fp):
    """A pad's own clearance override in mm, or its footprint's, or None when the net class rules. Land patterns set these:
    KiCad's TT1224 PL-258 asks for 0.94 mm round its RF pads."""
    for owner in (pad, fp):
        get = getattr(owner, "GetLocalClearance", None)
        value = get() if get else None
        if value:
            return pcbnew.ToMM(value)
    return None


def board_facts(src, out):
    """True pad shapes, angles and courtyards, which the file reader only approximates at odd rotations."""
    board = pcbnew.LoadBoard(src)
    pads, yards = [], []
    for fp in board.GetFootprints():
        box = _courtyard(fp, 0).BBox()
        yards.append({"ref": fp.GetReference(), "x1": pcbnew.ToMM(box.GetLeft()), "y1": pcbnew.ToMM(box.GetTop()),
                      "x2": pcbnew.ToMM(box.GetRight()), "y2": pcbnew.ToMM(box.GetBottom()), "rot": fp.GetOrientationDegrees(),
                      "back": bool(fp.IsFlipped()), "value": fp.GetValue()})
        for pad in fp.Pads():
            p, size = pad.GetPosition(), pad.GetSize(pcbnew.F_Cu)
            pads.append({"ref": fp.GetReference(), "pad": pad.GetNumber(), "net": pad.GetNetname(),
                         "x": pcbnew.ToMM(p.x), "y": pcbnew.ToMM(p.y), "w": pcbnew.ToMM(size.x), "h": pcbnew.ToMM(size.y),
                         "rot": pad.GetOrientationDegrees(), "back": pad.IsOnLayer(pcbnew.B_Cu), "drill": pcbnew.ToMM(pad.GetDrillSizeX()),
                         "front": pad.IsOnLayer(pcbnew.F_Cu), "clearance": _local_clearance(pad, fp)})
    # Rule areas that forbid vias, the board's own and each footprint's (KiCad's U.FL has one between its ground
    # pads). A via goes through every layer, so a keepout on any layer rules a site out.
    keepouts = []
    zones = list(board.Zones()) + [(fp.GetReference(), z) for fp in board.GetFootprints() for z in fp.Zones()]
    for item in zones:
        ref, zone = item if isinstance(item, tuple) else ("", item)
        if not (zone.GetIsRuleArea() and zone.GetDoNotAllowVias()):
            continue
        outline = zone.Outline()
        for i in range(outline.OutlineCount()):
            chain = outline.Outline(i)
            pts = [[pcbnew.ToMM(chain.CPoint(j).x), pcbnew.ToMM(chain.CPoint(j).y)] for j in range(chain.PointCount())]
            keepouts.append({"ref": ref, "name": zone.GetZoneName(), "pts": pts})
    vtype_names = {pcbnew.VIATYPE_THROUGH: "through", pcbnew.VIATYPE_MICROVIA: "micro"}
    for attr in ("VIATYPE_BLIND", "VIATYPE_BURIED", "VIATYPE_BLIND_BURIED"):
        if hasattr(pcbnew, attr):
            vtype_names[getattr(pcbnew, attr)] = "blind"
    vias = []
    for t in board.GetTracks():
        if t.GetClass() != "PCB_VIA":
            continue
        v = pcbnew.Cast_to_PCB_VIA(t) if hasattr(pcbnew, "Cast_to_PCB_VIA") else t
        top, bot = v.TopLayer(), v.BottomLayer()
        vias.append({
            "x": round(pcbnew.ToMM(v.GetPosition().x), 4),
            "y": round(pcbnew.ToMM(v.GetPosition().y), 4),
            "size": round(pcbnew.ToMM(v.GetWidth(top)), 4),
            "drill": round(pcbnew.ToMM(v.GetDrillValue()), 4),
            "net": v.GetNetname(),
            "type": vtype_names.get(v.GetViaType(), "through"),
            "layers": [board.GetLayerName(top), board.GetLayerName(bot)],
        })
    zone_rows = [{"net": z.GetNetname(), "layers": [board.GetLayerName(lyr) for lyr in z.GetLayerSet().Seq()],
                  "priority": int(z.GetAssignedPriority()), "is_rule_area": bool(z.GetIsRuleArea()), "name": z.GetZoneName()}
                 for z in board.Zones()]
    box = board.GetBoardEdgesBoundingBox()
    json.dump({"pads": pads, "courtyards": yards, "keepouts": keepouts,
               "outline": [pcbnew.ToMM(box.GetLeft()), pcbnew.ToMM(box.GetTop()), pcbnew.ToMM(box.GetRight()), pcbnew.ToMM(box.GetBottom())],
               "vias": vias, "zones": zone_rows},
              open(out, "w"))
    print(json.dumps({"pads": len(pads)}))


def place_silk(src, dst):
    """Put each reference where it clears pads, other references and the edge. One that fits nowhere is hidden, and reported."""
    board = pcbnew.LoadBoard(src)
    edge = board.GetBoardEdgesBoundingBox()
    margin = pcbnew.FromMM(0.35)
    clear = pcbnew.FromMM(0.15)
    def rect(box):
        return box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom()
    obstacles = []
    for fp in board.GetFootprints():
        obstacles += [rect(pad.GetBoundingBox()) for pad in fp.Pads()]
        obstacles += [rect(g.GetBoundingBox()) for g in fp.GraphicalItems() if g.GetLayer() in (pcbnew.F_SilkS, pcbnew.B_SilkS) and g.GetClass() != "PCB_TEXT"]

    def hits(box, others):
        x1, y1, x2, y2 = box
        return any(x1 - clear < o[2] and x2 + clear > o[0] and y1 - clear < o[3] and y2 + clear > o[1] for o in others)
    placed, hidden = [], []
    for fp in sorted(board.GetFootprints(), key=lambda f: f.GetReference()):
        fp.Value().SetVisible(False)
        text = fp.Reference()
        text.SetVisible(True)
        text.SetTextHeight(pcbnew.FromMM(0.85))
        text.SetTextWidth(pcbnew.FromMM(0.85))
        text.SetTextThickness(pcbnew.FromMM(0.13))
        text.SetKeepUpright(True)
        yard = _courtyard(fp, 0).BBox()
        cx, cy = (yard.GetLeft() + yard.GetRight()) // 2, (yard.GetTop() + yard.GetBottom()) // 2
        done = False
        for angle in (0, 90):
            text.SetTextAngleDegrees(angle)
            box = text.GetBoundingBox()
            hw, hh = box.GetWidth() // 2, box.GetHeight() // 2
            for extra in (0.1, 0.4, 0.8, 1.2, 1.8, 2.6):
                e = pcbnew.FromMM(extra)
                for x, y in ((cx, yard.GetTop() - hh - e), (cx, yard.GetBottom() + hh + e), (yard.GetLeft() - hw - e, cy), (yard.GetRight() + hw + e, cy)):
                    text.SetPosition(pcbnew.VECTOR2I(int(x), int(y)))
                    box = rect(text.GetBoundingBox())
                    inside = (box[0] > edge.GetLeft() + margin and box[2] < edge.GetRight() - margin and
                              box[1] > edge.GetTop() + margin and box[3] < edge.GetBottom() - margin)
                    if inside and not hits(box, obstacles) and not hits(box, placed):
                        placed.append(box)
                        done = True
                        break
                if done:
                    break
            if done:
                break
        if not done:
            text.SetVisible(False)
            hidden.append(fp.GetReference())
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"placed": len(placed), "hidden": hidden}))


def z_coupon(src, net, width, dst):
    """One long straight line down the middle of a board already stripped of parts and tracks.

    Hops packed between parts are too short for a cross-section reading, so width is solved here instead.
    """
    board = pcbnew.LoadBoard(src)
    box = board.GetBoardEdgesBoundingBox()
    x1, y1, x2, y2 = (pcbnew.ToMM(v) for v in (box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom()))
    if x2 - x1 >= y2 - y1:
        a, b = (x1 + (x2 - x1) * 0.15, (y1 + y2) / 2), (x2 - (x2 - x1) * 0.15, (y1 + y2) / 2)
    else:
        a, b = ((x1 + x2) / 2, y1 + (y2 - y1) * 0.15), ((x1 + x2) / 2, y2 - (y2 - y1) * 0.15)
    track = pcbnew.PCB_TRACK(board)
    track.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(a[0]), pcbnew.FromMM(a[1])))
    track.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(b[0]), pcbnew.FromMM(b[1])))
    track.SetWidth(pcbnew.FromMM(float(width)))
    track.SetLayer(pcbnew.F_Cu)
    if net not in board.GetNetsByName():
        board.Add(pcbnew.NETINFO_ITEM(board, net))
    track.SetNet(board.GetNetsByName()[net])
    board.Add(track)
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"length_mm": round(((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2) ** 0.5, 2)}))


def add_vias(src, spec, dst):
    board = pcbnew.LoadBoard(src)
    nets = board.GetNetsByName()
    items = json.load(open(spec))
    blind_val = getattr(pcbnew, "VIATYPE_BLIND", getattr(pcbnew, "VIATYPE_BLIND_BURIED", pcbnew.VIATYPE_THROUGH))
    buried_val = getattr(pcbnew, "VIATYPE_BURIED", blind_val)
    vtype_map = {
        "through": pcbnew.VIATYPE_THROUGH,
        "blind": blind_val,
        "buried": buried_val,
        "blind_buried": blind_val,
        "micro": pcbnew.VIATYPE_MICROVIA,
        "microvia": pcbnew.VIATYPE_MICROVIA,
    }
    for item in items:
        via = pcbnew.PCB_VIA(board)
        via.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(item["x"]), pcbnew.FromMM(item["y"])))
        via.SetWidth(pcbnew.FromMM(item["size"]))
        via.SetDrill(pcbnew.FromMM(item["drill"]))
        via.SetViaType(vtype_map.get(str(item.get("type", "through")).lower(), pcbnew.VIATYPE_THROUGH))
        span = item.get("layers") or ["F.Cu", "B.Cu"]
        via.SetLayerPair(board.GetLayerID(span[0]), board.GetLayerID(span[1]))
        via.SetNet(nets[item["net"]])
        via.SetLocked(bool(item.get("locked")))
        board.Add(via)
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"added": len(items)}))


CLUSTER_MM = 2.0      # pads closer than this belong to one courtyard box


def _pads_box(pads):
    box = None
    for pad in pads:
        b = pad.GetBoundingBox()
        if box is None:
            box = b
        else:
            box.Merge(b)
    return box


def _pad_clusters(fp):
    """A footprint's pads in groups, each pad within CLUSTER_MM of another in its group: the indices, in pad order."""
    pads = list(fp.Pads())
    gap = pcbnew.FromMM(CLUSTER_MM)
    boxes = []
    for pad in pads:
        b = pad.GetBoundingBox()
        b.Inflate(gap // 2)
        boxes.append(b)
    owner = list(range(len(pads)))

    def find(i):
        while owner[i] != i:
            owner[i] = owner[owner[i]]
            i = owner[i]
        return i
    for i in range(len(pads)):
        for j in range(i + 1, len(pads)):
            if boxes[i].Intersects(boxes[j]):
                owner[find(i)] = find(j)
    groups = {}
    for i in range(len(pads)):
        groups.setdefault(find(i), []).append(i)
    return sorted(groups.values())


def _parts_between(board, fp, groups):
    """Whether the board puts another part's pad in the space between a footprint's groups of pads: inside the box round all of
    them, but in none of the groups' own boxes. That's the board showing the space is free, as between the two SMAs of a
    two-SMA kit with the amplifier between them. A footprint with nothing there, an IC with a row of pins each side, keeps one box."""
    pads = list(fp.Pads())
    whole = _pads_box(pads)
    own = [_pads_box([pads[i] for i in group]) for group in groups]
    for other in board.Footprints():
        if other is fp or other.IsFlipped() != fp.IsFlipped():
            continue
        for pad in other.Pads():
            q = pad.GetPosition()
            if whole.Contains(q) and not any(b.Contains(q) for b in own):
                return True
    return False


def export_footprints(src, pretty):
    """Each footprint a board uses, as a library, at rest, with a courtyard. A board from another tool often has few courtyards, and placement needs them."""
    board = pcbnew.LoadBoard(src)
    if board is None:
        raise SystemExit("KiCad couldn't read %s as a board" % src)
    os.makedirs(pretty, exist_ok=True)
    made = {}
    added = 0
    split = []
    for fp in board.Footprints():
        name = str(fp.GetFPID().GetLibItemName())
        if name in made:
            continue
        copy = pcbnew.FOOTPRINT(fp)
        if copy.IsFlipped():
            copy.Flip(copy.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
        copy.SetOrientationDegrees(0)
        copy.SetPosition(pcbnew.VECTOR2I(0, 0))
        for pad in copy.Pads():
            pad.SetNetCode(0)
        copy.BuildCourtyardCaches()
        if copy.GetCourtyard(pcbnew.F_CrtYd).OutlineCount() == 0 and len(list(copy.Pads())):
            groups = _pad_clusters(fp)
            if len(groups) > 1 and not _parts_between(board, fp, groups):
                groups = [list(range(len(list(fp.Pads()))))]
            pads = list(copy.Pads())
            m = pcbnew.FromMM(0.25)
            for group in groups:
                box = _pads_box([pads[i] for i in group])
                rect = pcbnew.PCB_SHAPE(copy)
                rect.SetShape(pcbnew.SHAPE_T_RECT)
                rect.SetStart(pcbnew.VECTOR2I(box.GetLeft() - m, box.GetTop() - m))
                rect.SetEnd(pcbnew.VECTOR2I(box.GetRight() + m, box.GetBottom() + m))
                rect.SetLayer(pcbnew.F_CrtYd)
                rect.SetWidth(pcbnew.FromMM(0.05))
                copy.Add(rect)
            added += 1
            if len(groups) > 1:
                split.append(name)
        # Not pcbnew.FootprintSave: it picks its writer from what the folder already holds, and this one starts empty.
        pcbnew.PCB_IO_MGR.FindPlugin(pcbnew.PCB_IO_MGR.KICAD_SEXP).FootprintSave(pretty, copy)
        made[name] = True
    print(json.dumps({"footprints": len(made), "courtyards_added": added, "courtyards_split": split}))


def remove_tracks(src, spec, dst):
    """Remove the tracks with these ends, to 0.01 mm. Nothing else is touched."""
    board = pcbnew.LoadBoard(src)
    wanted = json.load(open(spec))
    removed = 0

    def at(point, xy):
        return abs(pcbnew.ToMM(point.x) - xy[0]) < 0.01 and abs(pcbnew.ToMM(point.y) - xy[1]) < 0.01
    for track in list(board.GetTracks()):
        if track.GetClass() == "PCB_VIA":
            continue
        if any(at(track.GetStart(), w["start"]) and at(track.GetEnd(), w["end"]) and track.GetNetname() == w["net"] for w in wanted):
            board.Remove(track)
            removed += 1
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"removed": removed}))


def add_voids(src, spec, dst):
    """Rule areas that keep pours off a layer. Tracks and vias are still allowed through, so only the plane changes."""
    board = pcbnew.LoadBoard(src)
    data = json.load(open(spec))
    layer = board.GetLayerID(data["layer"])
    for item in data["voids"]:
        zone = pcbnew.ZONE(board)
        zone.SetLayer(layer)
        if item.get("name"):
            zone.SetZoneName(str(item["name"]))
        zone.SetIsRuleArea(True)
        zone.SetDoNotAllowZoneFills(True)
        zone.SetDoNotAllowTracks(False)
        zone.SetDoNotAllowVias(False)
        zone.SetDoNotAllowPads(False)
        zone.SetDoNotAllowFootprints(False)
        outline = zone.Outline()
        outline.NewOutline()
        for x, y in item["pts"]:
            outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
        board.Add(zone)
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"voids": len(data["voids"])}))


def add_zones(src, spec, dst):
    """Add copper pour zones from JSON spec to the board."""
    board = pcbnew.LoadBoard(src)
    data = json.load(open(spec))
    added = 0
    for item in data.get("zones") or []:
        pts = item.get("pts") or []
        if len(pts) < 3:
            continue
        zone = pcbnew.ZONE(board)
        net = board.FindNet(str(item["net"]))
        if net is None:
            continue
        zone.SetNet(net)
        zone.SetLayer(board.GetLayerID(str(item["layer"])))
        zone.SetAssignedPriority(int(item.get("priority", 1)))
        zone.SetLocalClearance(pcbnew.FromMM(float(item.get("clearance_mm", 0.25))))
        zone.SetMinThickness(pcbnew.FromMM(float(item.get("min_thickness_mm", 0.2))))
        if item.get("name"):
            zone.SetZoneName(str(item["name"]))
        outline = zone.Outline()
        outline.NewOutline()
        for x, y in pts:
            outline.Append(pcbnew.FromMM(float(x)), pcbnew.FromMM(float(y)))
        board.Add(zone)
        added += 1
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"zones": added}))


def ends_to_centre(via_xy, via_width, ends, tol=0.001):
    """Which track ends to move onto a via's centre before its unused inner pads come off. KiCad keeps an inner pad only
    where it sees a track joined to the via, and an end inside the ring but off the centre isn't always seen (one
    0.304 mm out on a 0.305 mm ring lost its pad and opened the net). `ends` is [(key, x, y, width)] for the via's own
    net's unlocked tracks on inner layers. An end is moved if its copper reaches the ring, and isn't already central."""
    vx, vy = via_xy
    return [key for key, x, y, width in ends if tol < math.hypot(x - vx, y - vy) <= (via_width + width) / 2]


def strip_inner_pads(src, nets_csv, radius, dst):
    """Take the unused inner-layer pads off signal vias beside an RF line. A through via's ring on the plane keeps the pour back, and that antipad can reach under the trace.

    A track end on an inner layer that reaches the ring off its centre is moved onto the centre first, so KiCad sees it
    joined. If the strip still opens a net, the pads go back on the vias that opened it, and they're listed."""
    board = pcbnew.LoadBoard(src)
    nets = set(nets_csv.split(","))
    radius = float(radius)
    lines = []
    for t in board.GetTracks():
        if t.GetClass() == "PCB_TRACK" and t.GetNetname() in nets:
            a, b = t.GetStart(), t.GetEnd()
            lines.append(tuple(pcbnew.ToMM(v) for v in (a.x, a.y, b.x, b.y)))

    def distance(x, y, x1, y1, x2, y2):
        dx, dy = x2 - x1, y2 - y1
        length = dx * dx + dy * dy
        s = 0.0 if length == 0 else max(0.0, min(1.0, ((x - x1) * dx + (y - y1) * dy) / length))
        return math.hypot(x - x1 - s * dx, y - y1 - s * dy)

    def unconnected():
        board.BuildConnectivity()
        return board.GetConnectivity().GetUnconnectedCount(False)

    before = unconnected()
    inner = [t for t in board.GetTracks() if t.GetClass() == "PCB_TRACK" and not t.IsLocked()
             and t.GetLayer() not in (pcbnew.F_Cu, pcbnew.B_Cu)]
    changed, moved = [], 0
    for via in board.GetTracks():
        if via.GetClass() != "PCB_VIA" or via.GetNetname() == "GND":
            continue
        p = via.GetPosition()
        if any(distance(pcbnew.ToMM(p.x), pcbnew.ToMM(p.y), *line) < radius for line in lines) and not via.GetRemoveUnconnected():
            ends = [((t, end), pcbnew.ToMM(getattr(t, "Get" + end)().x), pcbnew.ToMM(getattr(t, "Get" + end)().y), pcbnew.ToMM(t.GetWidth()))
                    for t in inner if t.GetNetCode() == via.GetNetCode() for end in ("Start", "End")]
            for t, end in ends_to_centre((pcbnew.ToMM(p.x), pcbnew.ToMM(p.y)), pcbnew.ToMM(via.GetWidth()), ends):
                getattr(t, "Set" + end)(p)
                moved += 1
            via.SetRemoveUnconnected(True)
            via.SetKeepStartEnd(True)
            changed.append(via)
    kept = []
    if changed and unconnected() > before:
        # One via at a time, the strips that opened something are given back.
        for via in changed:
            now = unconnected()
            via.SetRemoveUnconnected(False)
            if unconnected() < now:
                p = via.GetPosition()
                kept.append({"net": via.GetNetname(), "at": [round(pcbnew.ToMM(p.x), 3), round(pcbnew.ToMM(p.y), 3)]})
            else:
                via.SetRemoveUnconnected(True)
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"changed": len(changed) - len(kept), "track_ends_centred": moved, "kept_pads": kept,
                      "unconnected_before": before, "unconnected_after": unconnected()}))


def plane_coverage(src, nets_csv, layer_name, out):
    """How much of each RF trace's width has ground beneath it, from the stored fill. Sampled along and across each F.Cu segment."""
    board = pcbnew.LoadBoard(src)
    nets = set(nets_csv.split(","))
    layer = board.GetLayerID(layer_name)
    ground = pcbnew.SHAPE_POLY_SET()
    pad_antipads = pcbnew.SHAPE_POLY_SET()
    rf_pad_boxes = []
    same_net_pth = {}
    for fp in board.Footprints():
        for pad in fp.Pads():
            pnet = pad.GetNetname()
            if pnet not in nets:
                continue
            rf_pad_boxes.append(pad.GetBoundingBox())
            dsz = pad.GetDrillSize()
            drill_d = max(pcbnew.ToMM(dsz.x), pcbnew.ToMM(dsz.y))
            if drill_d > 0:
                pos = pad.GetPosition()
                clr = max(_local_clearance(pad, fp) or 0.0, 0.25) + 0.05
                same_net_pth.setdefault(pnet, []).append((pcbnew.ToMM(pos.x), pcbnew.ToMM(pos.y), drill_d / 2.0 + clr))
    for zone in board.Zones():
        if zone.GetNetname() == "GND" and zone.IsOnLayer(layer) and not zone.GetIsRuleArea():
            ground.Append(zone.GetFilledPolysList(layer))
        elif zone.GetIsRuleArea() and zone.GetDoNotAllowZoneFills() and zone.IsOnLayer(layer):
            zname = str(zone.GetZoneName() or "")
            bbox = zone.GetBoundingBox()
            area_mm2 = pcbnew.ToMM(bbox.GetWidth()) * pcbnew.ToMM(bbox.GetHeight())
            if zname.startswith("rf_pad_antipad:") or (area_mm2 <= 10.0 and any(bbox.Intersects(pb) for pb in rf_pad_boxes)):
                pad_antipads.Append(zone.Outline())
    found = {}
    for t in board.GetTracks():
        cls = t.GetClass()
        if cls not in ("PCB_TRACK", "PCB_ARC") or t.GetLayer() != pcbnew.F_Cu or t.GetNetname() not in nets:
            continue
        pnet = t.GetNetname()
        pth_holes = same_net_pth.get(pnet, ())
        a, b = t.GetStart(), t.GetEnd()
        x1, y1, x2, y2 = (pcbnew.ToMM(v) for v in (a.x, a.y, b.x, b.y))
        if cls == "PCB_ARC":
            m = t.GetMid()
            xm, ym = pcbnew.ToMM(m.x), pcbnew.ToMM(m.y)
            pts = _sample_arc_pts_py39(x1, y1, xm, ym, x2, y2, step_mm=0.05)
            chords = list(zip(pts, pts[1:]))
        else:
            chords = [((x1, y1), (x2, y2))]
        width = pcbnew.ToMM(t.GetWidth())
        for (cx1, cy1), (cx2, cy2) in chords:
            length = math.hypot(cx2 - cx1, cy2 - cy1)
            if length == 0:
                continue
            ux, uy = (cx2 - cx1) / length, (cy2 - cy1) / length
            row = found.setdefault(pnet, {"coverage": 1.0, "at": [round(cx1, 3), round(cy1, 3)]})
            steps = max(1, int(length / 0.05))
            for i in range(steps + 1):
                x, y = cx1 + ux * length * i / steps, cy1 + uy * length * i / steps
                active = []
                for k in range(13):
                    px = x - uy * (-width / 2 + width * k / 12)
                    py = y + ux * (-width / 2 + width * k / 12)
                    if any(math.hypot(px - hx, py - hy) <= hr for hx, hy, hr in pth_holes):
                        continue
                    pt = pcbnew.VECTOR2I(pcbnew.FromMM(px), pcbnew.FromMM(py))
                    if not pad_antipads.Contains(pt):
                        active.append(pt)
                if not active:
                    continue
                hit = sum(ground.Contains(pt) for pt in active)
                if hit / len(active) < row["coverage"]:
                    row.update(coverage=hit / len(active), at=[round(x, 3), round(y, 3)])
    json.dump(found, open(out, "w"))
    print(json.dumps({"nets": len(found)}))


def remove_vias(src, spec, dst):
    """Remove the vias at these points, to 0.01 mm. Other copper isn't touched."""
    board = pcbnew.LoadBoard(src)
    removed = 0
    points = json.load(open(spec))
    for track in list(board.GetTracks()):
        if track.GetClass() != "PCB_VIA":
            continue
        p = track.GetPosition()
        if any(abs(pcbnew.ToMM(p.x) - x) < 0.01 and abs(pcbnew.ToMM(p.y) - y) < 0.01 for x, y in points):
            board.Remove(track)
            removed += 1
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"removed": removed}))


def lock_nets(src, nets_csv, dst):
    """Lock all tracks and vias belonging to the named comma-separated nets."""
    board = pcbnew.LoadBoard(src)
    wanted = {n.strip() for n in str(nets_csv).split(",") if n.strip()}
    locked_tracks = 0
    locked_vias = 0
    for item in board.GetTracks():
        if item.GetNetname() not in wanted:
            continue
        item.SetLocked(True)
        if item.GetClass() == "PCB_VIA":
            locked_vias += 1
        else:
            locked_tracks += 1
    pcbnew.SaveBoard(dst, board)
    print(json.dumps({"locked_tracks": locked_tracks, "locked_vias": locked_vias}))


if __name__ == "__main__":
    op = {"export_dsn": export_dsn, "import_ses": import_ses, "add_locked": add_locked, "fill_zones": fill_zones,
          "build_board": build_board, "board_facts": board_facts, "add_vias": add_vias, "remove_vias": remove_vias, "strip_inner_pads": strip_inner_pads, "plane_coverage": plane_coverage,
          "z_coupon": z_coupon, "place_silk": place_silk, "add_voids": add_voids, "add_zones": add_zones, "remove_tracks": remove_tracks, "export_footprints": export_footprints, "lock_nets": lock_nets}[sys.argv[1]]
    op(*sys.argv[2:])
    # pcbnew's bindings can segfault during interpreter shutdown, after the work is saved and reported.
    sys.stdout.flush()
    os._exit(0)
