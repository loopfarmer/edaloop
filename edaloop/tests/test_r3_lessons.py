"""Tests for the checks and fixers added from the R3 carrier / FMC review: slivers, bus skew, pin contracts,
enable dividers, sourcing access, single-pin nets, PDN loads, declared pairs, module retention and isolation.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from edaloop import checks, copper_hygiene
from edaloop.pcbfile import Board
from edaloop.project import Project

STACKUP = (
    '(setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035))'
    ' (layer "dielectric 1" (type "core") (thickness 0.2) (epsilon_r 3.6))'
    ' (layer "B.Cu" (type "copper") (thickness 0.035))))'
)


def _seg(a, b, net, w=0.2, layer="F.Cu"):
    return {"net": net, "layer": layer, "a": a, "b": b, "w": w}


def _pcb(nets: list[str], body: str) -> str:
    head = '(kicad_pcb (version 20240108) (generator "t") (net 0 "")' + "".join(
        f' (net {i} "{n}")' for i, n in enumerate(nets, 1))
    return head + "\n" + STACKUP + "\n" + body + "\n)\n"


def _seg_text(a, b, net_id, w=0.2, layer="F.Cu"):
    return (f'\t(segment (start {a[0]} {a[1]}) (end {b[0]} {b[1]}) (width {w}) (layer "{layer}") '
            f'(net {net_id}) (uuid "00000000-0000-0000-0000-{abs(hash((a, b, layer))) % 10**12:012d}"))')


def _project(tmp_path: Path, pcb_text: str, yaml_extra: str = "") -> Project:
    (tmp_path / "b.kicad_pcb").write_text(pcb_text)
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\n" + yaml_extra)
    return Project(tmp_path)


# ---------------------------------------------------------------- 1. copper slivers

def test_find_slivers_names_the_vertex_of_an_acute_same_net_wedge():
    segs = [
        _seg((0, 0), (10, 0), "SIG"),
        _seg((0, 0), (2, 0.3), "SIG"),       # doubles back at 8.5 deg
        _seg((0, 0), (0, -5), "SIG"),        # a right angle is not a sliver
        _seg((20, 0), (30, 0), "OTHER"),
        _seg((20, 0), (22, 0.3), "THIRD"),   # different nets never make a same-net wedge
    ]
    found = copper_hygiene.find_slivers(segs)
    assert len(found) == 1
    s = found[0]
    assert s["net"] == "SIG" and s["layer"] == "F.Cu" and s["at"] == (0.0, 0.0)
    assert s["angle_deg"] == pytest.approx(8.53, abs=0.05)
    assert s["notch_mm"] > 0.3   # an 8.5 deg wedge stays under 0.08 mm for over half a millimetre


def test_find_slivers_ignores_exact_overlaps_and_reports_acute_t_joins():
    overlap = [_seg((0, 0), (10, 0), "A"), _seg((0, 0), (4, 0), "A")]
    assert copper_hygiene.find_slivers(overlap) == []
    t_join = [_seg((0, 0), (10, 0), "B"), _seg((5, 0), (7, 0.5), "B")]   # lands mid-track at 14 deg
    found = copper_hygiene.find_slivers(t_join)
    assert len(found) == 1 and found[0].get("t_join") and found[0]["at"] == (5.0, 0.0)


def test_merge_near_collinear_replaces_the_wedge_with_a_perpendicular_stub():
    segs = [_seg((0, 0), (10, 0), "SIG"), _seg((0, 0), (2, 0.3), "SIG"), _seg((0, 0), (0, -5), "SIG")]
    new, changes = copper_hygiene.merge_near_collinear(segs)
    assert len(changes) == 1 and changes[0]["foot"] == (2.0, 0.0)
    ends = {tuple(sorted((tuple(s["a"]), tuple(s["b"])))) for s in new}
    assert ((0.0, 0.0), (2.0, 0.0)) in ends          # the corner is used by the (0,-5) leg, so it stays joined
    assert ((2.0, 0.0), (10.0, 0.0)) in ends
    assert ((2.0, 0.0), (2.0, 0.3)) in ends
    assert copper_hygiene.find_slivers(new) == []


def test_merge_near_collinear_drops_a_dangling_corner_and_respects_other_nets():
    # The corner only turns a backtrack: nothing else lands on (0,0), so the corner piece is left out.
    new, changes = copper_hygiene.merge_near_collinear([_seg((0, 0), (10, 0), "S"), _seg((0, 0), (2, 0.3), "S")])
    assert len(changes) == 1
    assert not any((0.0, 0.0) in (tuple(s["a"]), tuple(s["b"])) for s in new)
    # Another net's track 0.2 mm from the stub blocks it: the wedge is left for a person, not shorted.
    blocked = [_seg((0, 0), (10, 0), "S"), _seg((0, 0), (2, 0.3), "S"), _seg((2.2, -1), (2.2, 1), "X")]
    new, changes = copper_hygiene.merge_near_collinear(blocked)
    assert changes == [] and len(new) == 3
    # So does another net's via.
    new, changes = copper_hygiene.merge_near_collinear(blocked[:2], vias=[{"x": 2.0, "y": 0.15, "r": 0.2, "net": "X"}])
    assert changes == []


def test_copper_hygiene_check_ranks_candidates_and_uses_kicads_unlocated_report(tmp_path):
    import json
    body = "\n".join([_seg_text((0, 0), (10, 0), 1), _seg_text((0, 0), (2, 0.6), 1), _seg_text((0, 0), (0, -5), 1),
                      _seg_text((20, 0), (30, 0), 2), _seg_text((20, 0), (24, 0.1), 2)])   # NET2's legs overlap to the end
    p = _project(tmp_path, _pcb(["SIG", "OTHER"], body))
    out = checks.copper_hygiene_check(p)
    assert out.metrics["candidates"] == 1 and out.metrics["wedges"] == 1
    (f,) = out.findings
    assert f.id == "copper_hygiene:candidate:SIG:F.Cu:0.000,0.000" and f.severity == "warning"
    assert "(0.000, 0.000)" in f.message
    assert "copper_hygiene_config" in out.inputs and ".edaloop/work/drc.json" in out.inputs

    # KiCad names a sliver on F.Cu with no position: the candidate there becomes the error to fix.
    (p.work / "drc.json").write_text(json.dumps({"violations": [
        {"type": "copper_sliver", "description": "Copper sliver (F.Cu)", "items": []},
        {"type": "copper_sliver", "description": "Copper sliver (In2.Cu)", "items": []}]}))
    out = checks.copper_hygiene_check(p)
    sev = {f.id: f.severity for f in out.findings}
    assert sev["copper_hygiene:candidate:SIG:F.Cu:0.000,0.000"] == "error"
    assert sev["copper_hygiene:kicad_unlocated:In2.Cu"] == "error"     # a layer with nothing to point at still fails
    assert out.metrics["kicad_sliver_layers"] == {"F.Cu": 1, "In2.Cu": 1}


def test_fill_spike_in_a_notch_is_a_sliver_and_a_blunt_fill_is_not():
    tip = (1.6, 0.25)          # a spike of GND fill pointing into SIG's 16.7 deg notch
    spike = [(5.0, 0.9), tip, (5.0, 0.45)]
    blunt = [(1.8, 0.2), (2.5, 0.2), (2.5, 0.5), (1.8, 0.5)]

    import types

    from edaloop.pcbfile import Track
    for poly, kind in ((spike, "sliver"), (blunt, "candidate")):
        tracks = [Track("segment", "SIG", "F.Cu", (0, 0), (10, 0), 0.2, 0, False),
                    Track("segment", "SIG", "F.Cu", (0, 0), (3, 0.9), 0.2, 0, False),
                    Track("segment", "SIG", "F.Cu", (0, 0), (0, -4), 0.2, 0, False)]
        tree = [["zone", ["net_name", "GND"], ["layer", "F.Cu"],
                   ["polygon", ["pts", *[["xy", str(x), str(y)] for x, y in [(0, -1), (20, -1), (20, 5), (0, 5)]]]],
                   ["filled_polygon", ["layer", "F.Cu"], ["pts", *[["xy", str(x), str(y)] for x, y in poly]]]]]
        rows = copper_hygiene.classify(types.SimpleNamespace(tree=tree, tracks=tracks))
        (r,) = [x for x in rows if x["net"] == "SIG"]
        assert r["kind"] == kind, (kind, r)
        if kind == "sliver":
            assert r["tip"] == tip and r["zone_net"] == "GND"


def test_copper_hygiene_check_and_fix_board_round_trip(tmp_path):
    body = "\n".join([_seg_text((0, 0), (10, 0), 1), _seg_text((0, 0), (2, 0.3), 1), _seg_text((0, 0), (0, -5), 1),
                      _seg_text((20, 0), (30, 0), 2)])
    p = _project(tmp_path, _pcb(["SIG", "OTHER"], body))
    assert checks.copper_hygiene_check(p).metrics["candidates"] == 1
    res = copper_hygiene.fix_board(p.board, tmp_path / "fixed.kicad_pcb")
    assert res["changed"] == 1 and res["slivers_left"] == 0
    fixed = Board(tmp_path / "fixed.kicad_pcb")
    segs = [t for t in fixed.tracks if t.kind == "segment"]
    assert len(segs) == 5                     # 4 - 2 removed + 3 added
    assert sum(1 for t in segs if t.net == "OTHER") == 1
    assert Board(p.board).tracks and len([t for t in Board(p.board).tracks if t.kind == "segment"]) == 4  # source untouched


# ---------------------------------------------------------------- 2. single-ended bus skew

STACKUP_4L = (
    '(setup (stackup (layer "F.Cu" (type "copper") (thickness 0.035))'
    ' (layer "dielectric 1" (type "prepreg") (thickness 0.1) (epsilon_r 3.6))'
    ' (layer "In1.Cu" (type "copper") (thickness 0.035))'
    ' (layer "dielectric 2" (type "core") (thickness 1.2) (epsilon_r 3.6))'
    ' (layer "In2.Cu" (type "copper") (thickness 0.035))'
    ' (layer "dielectric 3" (type "prepreg") (thickness 0.1) (epsilon_r 3.6))'
    ' (layer "B.Cu" (type "copper") (thickness 0.035))))'
)


def _bus_board(tmp_path, lengths: dict[str, tuple[float, str]]) -> Path:
    nets = list(lengths)
    body = [_seg_text((0, i), (mm, i), i, w=0.12, layer=layer) for i, (mm, layer) in enumerate(lengths.values(), 1) if mm > 0]
    head = '(kicad_pcb (version 20240108) (generator "t") (net 0 "")' + "".join(f' (net {i} "{n}")' for i, n in enumerate(nets, 1))
    path = tmp_path / "bus.kicad_pcb"
    path.write_text(head + "\n" + STACKUP_4L + "\n" + "\n".join(body) + "\n)\n")
    return path


def test_layer_speeds_from_stackup_inner_stripline_slower_than_outer_microstrip(tmp_path):
    from edaloop import bus_skew
    b = Board(_bus_board(tmp_path, {"A": (10.0, "F.Cu")}))
    v = bus_skew.layer_speed_mm_per_ps(b)
    assert v["In1.Cu"] == pytest.approx(0.299792458 / 3.6 ** 0.5, rel=1e-6)
    assert v["F.Cu"] == pytest.approx(0.299792458 / (0.64 * 3.6 + 0.36) ** 0.5, rel=1e-6)
    assert v["F.Cu"] > v["In1.Cu"]


def test_rgmii_bus_skew_against_clock_in_ps(tmp_path):
    from edaloop import hdi
    b = Board(_bus_board(tmp_path, {
        "GBE_RX_CLK": (20.0, "In1.Cu"), "GBE_RXD0": (20.5, "In1.Cu"), "GBE_RXD1": (19.8, "In1.Cu"),
        "GBE_RXD2": (20.0, "In2.Cu"), "GBE_RXD3": (20.2, "In1.Cu"), "GBE_RX_CTL": (37.0, "In1.Cu"),
        "GBE_TXD0": (5.0, "F.Cu")}))
    cfg = {"buses": {"RGMII_RX": {"clock": "GBE_RX_CLK", "nets": ["GBE_RXD*", "GBE_RX_CTL"],
                                  "max_skew_ps": 50, "max_spread_ps": 30}}}
    metrics, findings = hdi.audit(b, cfg)
    bus = metrics["buses"]["RGMII_RX"]
    assert sorted(bus["lines"]) == ["GBE_RXD0", "GBE_RXD1", "GBE_RXD2", "GBE_RXD3", "GBE_RX_CTL"]   # TXD0 not matched
    ctl = bus["lines"]["GBE_RX_CTL"]["skew_ps"]
    assert ctl == pytest.approx(17.0 / (0.299792458 / 3.6 ** 0.5), abs=0.05)                     # ~107.6 ps
    ids = {f[0] for f in findings}
    assert "hdi:bus:RGMII_RX:GBE_RX_CTL:skew" in ids and "hdi:bus:RGMII_RX:spread" in ids
    assert not any(i.startswith("hdi:bus:RGMII_RX:GBE_RXD") for i in ids)
    msg = next(f[1] for f in findings if f[0] == "hdi:bus:RGMII_RX:GBE_RX_CTL:skew")
    assert "+107" in msg and "Tune GBE_RX_CLK longer" in msg


def test_bus_package_delay_and_unrouted_line_are_reported(tmp_path):
    from edaloop import bus_skew
    b = Board(_bus_board(tmp_path, {"CLK": (10.0, "In1.Cu"), "D0": (10.0, "In1.Cu"), "D1": (0.0, "In1.Cu")}))
    cfg = {"buses": {"ADC": {"clock": "CLK", "nets": ["D0", "D1"], "max_skew_ps": 5,
                             "package_delay_ps": {"D0": 8.0}}}}
    metrics, findings = bus_skew.audit_buses(b, cfg)
    ids = {f[0] for f in findings}
    assert "hdi:bus:ADC:D0:skew" in ids                       # 0 mm of board skew, 8 ps in the package
    assert "hdi:bus:ADC:D1:unrouted" in ids                   # never reads as a clean line
    assert metrics["buses"]["ADC"]["lines"]["D0"]["skew_ps"] == pytest.approx(8.0)
    assert bus_skew.audit_buses(b, {"buses": {"X": {"clock": "CLK", "nets": ["NOPE*"]}}})[1][0][0] == "hdi:bus:X:no_nets"


# ---------------------------------------------------------------- 3. pin contracts with neighbours

class _Pcb:
    """A tiny board writer: footprints with pads on named nets, numbered for the file."""

    def __init__(self):
        self.nets: list[str] = []
        self.fps: list[str] = []
        self.extra: list[str] = []

    def net(self, name: str) -> int:
        if name not in self.nets:
            self.nets.append(name)
        return self.nets.index(name) + 1

    def fp(self, ref, value, x, y, pads, mpn=""):
        rows = []
        for num, dx, dy, w, h, net in pads:
            net_tok = f' (net {self.net(net)} "{net}")' if net else ""
            rows.append(f'(pad "{num}" smd rect (at {dx} {dy}) (size {w} {h}) (layers "F.Cu"){net_tok})')
        mp = f' (property "MPN" "{mpn}")' if mpn else ""
        self.fps.append(f'(footprint "L:{ref}" (at {x} {y}) (property "Reference" "{ref}") (property "Value" "{value}"){mp} '
                        + " ".join(rows) + ")")

    def two(self, ref, value, x, y, net_a, net_b):
        self.fp(ref, value, x, y, [("1", -0.5, 0, 0.6, 0.6, net_a), ("2", 0.5, 0, 0.6, 0.6, net_b)])

    def write(self, path: Path) -> Path:
        head = '(kicad_pcb (version 20240108) (generator "t") (net 0 "")' + "".join(f' (net {i} "{n}")' for i, n in enumerate(self.nets, 1))
        path.write_text(head + "\n" + STACKUP + "\n" + "\n".join(self.fps + self.extra) + "\n)\n")
        return path


DP_SUPPLY = {"3": "RAIL25", "9": "RAIL25", "6": "RAIL10", "24": "RAIL10", "31": "RAIL10", "42": "RAIL10",
             "19": "VIO_1V8", "30": "VIO_1V8", "41": "VIO_1V8"}


def _dp83867(pcb: _Pcb, *, ep_num="49", vdda1p8_net="", skip_cap=None, mdio_r="2k20", strap=("5k76", "2k49")):
    pads = []
    for n in range(1, 49):            # 12 pads a side round a 7 mm body, 0.5 mm pitch
        side, k = divmod(n - 1, 12)
        off = -2.75 + 0.5 * k
        dx, dy = [(-3.4, off), (off, 3.4), (3.4, -off), (-off, -3.4)][side]
        net = DP_SUPPLY.get(str(n), "")
        net = {"12": "RBIAS", "17": "MDIO", "38": "RX_CTL"}.get(str(n), net)
        if str(n) in ("13", "48"):
            net = vdda1p8_net
        pads.append((str(n), dx, dy, 0.25, 0.25, net))
    pads.append((ep_num, 0, 0, 5.15, 5.15, "GND"))
    pads += [("", 1.3, 1.3, 1.0, 1.0, "")] * 4      # paste apertures, no number
    pcb.fp("U8", "DP83867IRRGZR", 50, 50, pads, mpn="DP83867IRRGZR")
    k = 0
    for pin, net in DP_SUPPLY.items():
        for val in ("1uF", "100nF"):
            k += 1
            if skip_cap == (pin, val):
                continue
            side, j = divmod(int(pin) - 1, 12)
            off = -2.75 + 0.5 * j
            px, py = [(-3.4, off), (off, 3.4), (3.4, -off), (-off, -3.4)][side]
            pcb.two(f"C{k}", val, 50 + px * 1.5, 50 + py * 1.5, net, "GND")
    pcb.two("R1", "11k0", 40, 40, "RBIAS", "GND")
    pcb.two("R2", mdio_r, 41, 40, "VIO_1V8", "MDIO")
    pcb.two("R3", strap[0], 42, 40, "VIO_1V8", "RX_CTL")
    pcb.two("R4", strap[1], 43, 40, "RX_CTL", "GND")


def _contract_findings(path: Path, **kw):
    from edaloop import pin_contracts
    return pin_contracts.audit_pin_contracts(board=Board(path), **kw)


def test_parse_si_reads_the_values_builders_write():
    from edaloop.contract_rules import parse_si
    assert parse_si("11k0") == pytest.approx(11000)
    assert parse_si("1K50") == pytest.approx(1500)
    assert parse_si("5k76") == pytest.approx(5760)
    assert parse_si("2.49k") == pytest.approx(2490)
    assert parse_si("1M") == pytest.approx(1e6)
    assert parse_si("0R") == 0.0
    assert parse_si("100nF", "F") == pytest.approx(1e-7)
    assert parse_si("47uF", "F") == pytest.approx(47e-6)
    assert parse_si("4u7", "F") == pytest.approx(4.7e-6)
    assert parse_si("10µF", "F") == pytest.approx(1e-5)
    assert parse_si("DNP") is None and parse_si("") is None


def test_dp83867_contract_passes_a_datasheet_build(tmp_path):
    pcb = _Pcb()
    _dp83867(pcb)
    metrics, findings = _contract_findings(pcb.write(tmp_path / "ok.kicad_pcb"))
    assert metrics["contracts_matched"]["U8"].startswith("TI DP83867")
    assert findings == []


def test_dp83867_contract_catches_cap_mdio_strap_vdda1p8_and_ep(tmp_path):
    pcb = _Pcb()
    _dp83867(pcb, skip_cap=("41", "1uF"), mdio_r="1k50", strap=("10k", "2k49"), vdda1p8_net="VIO_1V8")
    _, findings = _contract_findings(pcb.write(tmp_path / "bad.kicad_pcb"))
    by_id = {f[0]: f for f in findings}
    assert by_id["pin_contracts:decoupling:U8.41:1uF"][2] == "error"
    assert "pin_contracts:decoupling:U8.41:100nF" not in by_id          # its 0.1 uF is still there
    assert by_id["pin_contracts:pin_resistor:U8.17"][2] == "warning"    # 1.5 k where the datasheet says 2.2 k
    assert "mode [2]" in by_id["pin_contracts:strap:U8.38"][1]           # 10k/2.49k is mode 2, not allowed on RX_CTRL
    assert by_id["pin_contracts:must_float:U8.13"][2] == "error"
    pcb = _Pcb()
    _dp83867(pcb, ep_num="57")
    _, findings = _contract_findings(pcb.write(tmp_path / "ep.kicad_pcb"))
    ids = {f[0] for f in findings}
    assert "pin_contracts:ep_mismatch:U8" in ids


def test_tps7a53_needs_47uf_on_out(tmp_path):
    def board(caps):
        pcb = _Pcb()
        pins = {"1": "IN", "2": "IN", "3": "IN", "6": "GND", "7": "GND", "12": "GND", "9": "FB", "10": "OUT_3V3", "11": "OUT_3V3"}
        pcb.fp("U9", "TPS7A5301RPSR", 10, 10, [(p, 0.5 * int(p), 0, 0.3, 0.3, n) for p, n in pins.items()], mpn="TPS7A5301RPSR")
        for i, v in enumerate(caps, 1):
            pcb.two(f"C{i}", v, 12 + i, 12, "OUT_3V3", "GND")
        return pcb.write(tmp_path / f"ldo{len(caps)}.kicad_pcb")
    _, findings = _contract_findings(board(["22uF", "10uF"]))
    (f,) = [x for x in findings if x[0] == "pin_contracts:min_cap:U9:OUT_3V3"]
    assert "47 uF" in f[1] and "32 uF" in f[1]
    _, findings = _contract_findings(board(["47uF", "22uF", "10uF"]))
    assert not [x for x in findings if x[0].startswith("pin_contracts:min_cap")]


# ---------------------------------------------------------------- 4. enable / UVLO / SENSE dividers

def _efuse_board(tmp_path, top=None, bot=None, src="P12V_IN", name="ef"):
    pcb = _Pcb()
    pcb.fp("U16", "TPS259470LRPWR", 10, 10, [("1", 0, 0, 0.3, 0.3, "EN_12V" if top or bot else src),
                                            ("5", 1, 0, 0.3, 0.3, src), ("6", 2, 0, 0.3, 0.3, "P12V_OUT"),
                                            ("8", 3, 0, 0.3, 0.3, "GND"), ("9", 4, 0, 0.3, 0.3, "ILM")],
           mpn="TPS259470LRPWR")
    pcb.two("R9", "10k", 20, 20, "ILM", "GND")
    if top:
        pcb.two("R1", top, 12, 12, src, "EN_12V")
    if bot:
        pcb.two("R2", bot, 13, 12, "EN_12V", "GND")
    return pcb.write(tmp_path / f"{name}.kicad_pcb")


def test_efuse_enable_tied_to_12v_is_over_abs_max(tmp_path):
    _, findings = _contract_findings(_efuse_board(tmp_path))
    (f,) = [x for x in findings if x[0] == "pin_contracts:divider:U16.1:abs_max"]
    assert "6.5 V abs max" in f[1] and f[2] == "error"


def test_efuse_divider_trip_window_and_margins(tmp_path):
    metrics, findings = _contract_findings(_efuse_board(tmp_path, "1M", "143k", name="good"))
    assert not [x for x in findings if ":divider:" in x[0]]
    (row,) = metrics["dividers"]
    assert row["trip_v"] == pytest.approx([9.292, 9.948], abs=0.002)      # 1.183-1.223 V x 8.0 with 1 % parts
    _, findings = _contract_findings(_efuse_board(tmp_path, "1M", "143k", name="win"),
                                     divider_windows={"U16": {"1": [10.0, 11.0]}})
    assert [x[0] for x in findings if ":divider:" in x[0]] == ["pin_contracts:divider:U16.1:window"]
    _, findings = _contract_findings(_efuse_board(tmp_path, "1M", "100k", name="high"))    # trips at ~13.3 V
    assert "pin_contracts:divider:U16.1:above_rail" in {x[0] for x in findings}
    _, findings = _contract_findings(_efuse_board(tmp_path, "100k", "1M", name="hot"))     # EN sits at ~11 V
    assert "pin_contracts:divider:U16.1:abs_max" in {x[0] for x in findings}


def test_divider_rail_must_be_known_and_config_dividers_cover_uncontracted_parts(tmp_path):
    path = _efuse_board(tmp_path, "1M", "143k", src="VIN_MAIN", name="unk")
    _, findings = _contract_findings(path)
    assert [x[2] for x in findings if x[0] == "pin_contracts:divider:U16.1:rail_unknown"] == ["warning"]
    _, findings = _contract_findings(path, rails={"VIN_MAIN": [10.8, 12.0, 13.2]})
    assert not [x for x in findings if ":divider:" in x[0]]

    pcb = _Pcb()
    pcb.fp("U5", "HOTSWAP", 10, 10, [("2", 0, 0, 0.3, 0.3, "UV"), ("1", 1, 0, 0.3, 0.3, "P24V_IN")])
    pcb.two("R1", "82k", 12, 12, "P24V_IN", "UV")
    pcb.two("R2", "10k", 13, 12, "UV", "GND")
    path = pcb.write(tmp_path / "hs.kicad_pcb")
    extra = [{"ref": "U5", "pin": "2", "threshold_v": [1.9, 2.0, 2.1], "abs_max_v": 5.0, "window_v": [16, 21], "name": "UV"}]
    metrics, findings = _contract_findings(path, extra_dividers=extra)
    assert metrics["dividers"][0]["trip_v"] == pytest.approx([17.171, 19.668], abs=0.002)   # 1.9 V x 9.038 and 2.1 V x 9.366, 1 % parts
    assert not [x for x in findings if ":divider:" in x[0]]
    _, findings = _contract_findings(path, extra_dividers=[{**extra[0], "ref": "U99"}])
    assert "pin_contracts:divider:U99:missing_part" in {x[0] for x in findings}


def test_pin_contracts_check_reads_rails_windows_and_dividers_from_yaml(tmp_path):
    src = _efuse_board(tmp_path, "1M", "143k", src="VIN_MAIN", name="b")
    p = _project(tmp_path, src.read_text(),
                 "pin_contracts:\n  rails: {VIN_MAIN: [10.8, 12.0, 13.2]}\n  divider_windows: {U16: {'1': [9.0, 10.0]}}\n")
    out = checks.pin_contracts_check(p)
    assert not [f for f in out.findings if ":divider:" in f.id]
    assert out.metrics["dividers"][0]["source"] == "VIN_MAIN"


# ---------------------------------------------------------------- 5. datasheet access

def test_nda_only_part_is_an_error_until_the_catalog_says_the_sheet_is_held():
    from edaloop import datasheets
    parts = [{"ref": "U5", "mpn": "AQC113C-B1-C"}, {"ref": "U6", "mpn": "AQC113C-B1-C"}, {"ref": "U8", "mpn": "DP83867IRRGZR"}]
    m, f = datasheets.audit_part_lifecycle(parts)
    (nda,) = [x for x in f if x[0] == "part_lifecycle:access:AQC113C-B1-C"]
    assert nda[2] == "error" and nda[1].startswith("U5, U6 (AQC113C-B1-C)") and "Marvell" in nda[1]
    assert m["by_access"]["nda"] == 1 and m["by_access"]["unknown"] == 1
    m, f = datasheets.audit_part_lifecycle(parts, catalog=[{"mpn": "AQC113C-B1-C", "access": "NDA signed"}])
    assert not [x for x in f if ":access:" in x[0]] and m["by_access"]["held"] == 1
    _, f = datasheets.audit_part_lifecycle(parts, access_cfg={"nda_severity": "warning"})
    assert [x[2] for x in f if ":access:" in x[0]] == ["warning"]


def test_access_from_datasheets_md_and_require_datasheet(tmp_path):
    from edaloop import datasheets
    (tmp_path / "X.md").write_text("---\nmpn: XPHY1\naccess: under NDA\n---\n")
    specs = datasheets.load_datasheet_specs(tmp_path)
    assert specs["XPHY1"].access == "nda"
    parts = [{"ref": "U1", "mpn": "XPHY1"}, {"ref": "U2", "mpn": "MYSTERY9", "datasheet": "~"},
             {"ref": "U3", "mpn": "TLV75525PDBVR", "datasheet": "https://www.ti.com/lit/ds/symlink/tlv755p.pdf"},
             {"ref": "R1", "mpn": "RC0402", "datasheet": ""}]
    m, f = datasheets.audit_part_lifecycle(parts, datasheet_specs=specs, access_cfg={"require_datasheet": True})
    ids = {x[0] for x in f}
    assert "part_lifecycle:access:XPHY1" in ids
    assert "part_lifecycle:no_datasheet:MYSTERY9" in ids
    assert "part_lifecycle:no_datasheet:TLV75525PDBVR" not in ids and "part_lifecycle:no_datasheet:RC0402" not in ids
    assert m["no_datasheet"] == ["MYSTERY9"]


def test_part_lifecycle_check_reads_board_datasheet_fields(tmp_path):
    pcb = _Pcb()
    pcb.fp("U5", "AQC113C", 10, 10, [("1", 0, 0, 0.3, 0.3, "X")], mpn="AQC113C-B1-C")
    p = _project(tmp_path, pcb.write(tmp_path / "t.kicad_pcb").read_text(), "part_lifecycle: {require_datasheet: true}\n")
    out = checks.part_lifecycle_check(p)
    assert {f.id for f in out.findings} >= {"part_lifecycle:access:AQC113C-B1-C"}


# ---------------------------------------------------------------- 6. single-pin nets

def test_lint_netmap_before_any_file_exists():
    from edaloop import net_hygiene
    netmap = {"U26_CT": ["U26.4"], "GBE_RESET_N": ["U26.1", "U8.43", "R5.2"], "unconnected-(U8-Pad13)": ["U8.13"],
              "LONE_TP": ["TP1.1"], "DUP": ["U1.5", "U1.5"], "EMPTY": []}
    f = net_hygiene.lint_netmap(netmap, float_ok={"U26.4"})
    by = {x[0]: x for x in f}
    assert set(by) == {"net_hygiene:single_pin:U26_CT", "net_hygiene:single_pin:LONE_TP", "net_hygiene:single_pin:DUP",
                       "net_hygiene:empty:EMPTY"}
    assert "datasheet lets float" in by["net_hygiene:single_pin:U26_CT"][1]
    assert "connect it" in by["net_hygiene:single_pin:LONE_TP"][1]


def test_net_hygiene_check_uses_contracts_and_skips_zoned_nets(tmp_path):
    pcb = _Pcb()
    pcb.fp("U26", "TPS3808G01DBVR", 10, 10, [("1", 0, 0, 0.3, 0.3, "RST"), ("2", 1, 0, 0.3, 0.3, "GND"),
                                             ("4", 2, 0, 0.3, 0.3, "U26_CT")], mpn="TPS3808G01DBVR")
    pcb.two("R1", "10k", 12, 12, "RST", "P3V3")
    pcb.two("C1", "100nF", 14, 12, "P3V3", "GND")
    pcb.fp("H1", "MountingHole", 30, 30, [("1", 0, 0, 3, 3, "CHASSIS")])
    pcb.extra.append(f'(zone (net {pcb.net("CHASSIS")}) (net_name "CHASSIS") (layer "F.Cu") '
                     '(polygon (pts (xy 25 25) (xy 35 25) (xy 35 35) (xy 25 35))))')
    p = _project(tmp_path, pcb.write(tmp_path / "n.kicad_pcb").read_text())
    out = checks.net_hygiene_check(p)
    assert [f.id for f in out.findings] == ["net_hygiene:single_pin:U26_CT"]
    assert "datasheet lets float" in out.findings[0].message and out.metrics["single_pin"] == 1


# ---------------------------------------------------------------- 7. rail currents from the design, IPC-2152

def test_ipc2152_fit_inverts_and_is_less_conservative_inside_than_ipc2221():
    from edaloop import power
    w = power.ipc2152_min_width_mm(1.0, 10.0, 35.0)
    assert w == pytest.approx(0.287, abs=0.005)                       # 15.5 sq mil at 1 oz, from the fit's constants
    assert power.ipc2152_rise_c(1.0, w, 35.0) == pytest.approx(10.0, rel=1e-3)
    assert power.ipc2152_min_width_mm(2.0, 10.0, 35.0) > w > power.ipc2152_min_width_mm(1.0, 20.0, 35.0)
    assert w < power.ipc2221_min_width_mm(1.0, 10.0, 35.0, outer=False)  # IPC-2221's inner-layer curve is the harsh one
    assert power.track_min_width_mm(1.0, 10.0, 35.0, True, "ipc2221") == power.ipc2221_min_width_mm(1.0, 10.0, 35.0, True)


def _pdn_board(tmp_path) -> Path:
    pcb = _Pcb()
    pcb.fp("J1", "PWR", 0, 0, [("1", 0, 0, 1, 1, "P12V_IN"), ("2", 1, 0, 1, 1, "GND")])
    pcb.fp("U2", "BUCK", 10, 0, [("1", 0, 0, 0.5, 0.5, "P12V_IN"), ("2", 1, 0, 0.5, 0.5, "P3V3_SYS")])
    pcb.fp("U24", "TLV75525PDBVR", 20, 0, [("1", 0, 0, 0.5, 0.5, "P3V3_SYS"), ("5", 1, 0, 0.5, 0.5, "RAIL25")])
    pcb.fp("U8", "DP83867IRRGZR", 30, 0, [("3", 0, 0, 0.3, 0.3, "RAIL25"), ("9", 1, 0, 0.3, 0.3, "RAIL25")], mpn="DP83867IRRGZR")
    pcb.fp("U9", "FPGA", 20, 10, [("1", 0, 0, 0.5, 0.5, "P3V3_SYS")])
    pcb.fp("U10", "MYSTERY", 25, 10, [("1", 0, 0, 0.5, 0.5, "P3V3_SYS")])
    pcb.two("C1", "10uF", 22, 2, "P3V3_SYS", "GND")
    for a, b, net in [((0, 0), (10, 0), "P12V_IN"), ((11, 0), (20, 0), "P3V3_SYS"),
                      ((20, 0), (20, 10), "P3V3_SYS"), ((20, 10), (25, 10), "P3V3_SYS"),
                      ((21, 0), (30, 0), "RAIL25"), ((30, 0), (31, 0), "RAIL25")]:
        pcb.extra.append(_seg_text(a, b, pcb.net(net), w=0.15))
    return pcb.write(tmp_path / "pdn.kicad_pcb")


PDN_CFG = {
    "part_currents": {"DP83867*": {"RAIL25": 0.06}, "U9": {"P3V3_SYS": 0.5}},
    "regulators": {"U24": {"in": "P3V3_SYS", "out": "RAIL25", "kind": "ldo"},
                   "U2": {"in": "P12V_IN", "out": "P3V3_SYS", "kind": "buck", "efficiency": 0.9}},
}


def test_rail_loads_follow_regulators_downstream_and_name_unknown_parts(tmp_path):
    from edaloop import pdn_loads
    b = Board(_pdn_board(tmp_path))
    loads, unknown, _ = pdn_loads.rail_loads(b, "RAIL25", PDN_CFG, source="U24.5")
    assert loads == {"U8.3": pytest.approx(0.03), "U8.9": pytest.approx(0.03)}     # split over the PHY's two pads
    loads, unknown, notes = pdn_loads.rail_loads(b, "P3V3_SYS", PDN_CFG, source="U2.2")
    assert loads["U24.1"] == pytest.approx(0.06) and loads["U9.1"] == pytest.approx(0.5)   # an LDO passes its load through
    assert unknown == ["U10"] and "C1.1" not in loads
    loads, _, _ = pdn_loads.rail_loads(b, "P12V_IN", PDN_CFG, source="J1.1")
    assert loads["U2.1"] == pytest.approx(0.56 * 3.3 / (12 * 0.9), rel=1e-6)       # a buck converts power, not current


def test_power_check_with_auto_loads_and_ipc2152(tmp_path):
    import yaml
    src = _pdn_board(tmp_path)
    cfg = {"power": {**PDN_CFG, "method": "ipc2152", "max_rise_c": 10,
                     "rails": [{"net": "P3V3_SYS", "source": "U2.2", "loads": "auto"},
                               {"net": "RAIL25", "source": "U24.5"}]}}
    p = _project(tmp_path, src.read_text(), yaml.safe_dump(cfg))
    out = checks.power_rails(p)
    rows = out.metrics["rails"]
    assert rows["RAIL25"]["total_a"] == pytest.approx(0.06, abs=1e-3)
    assert rows["P3V3_SYS"]["derived_loads"]["unknown"] == ["U10"]
    assert "IPC-2152" in out.metrics["method"]
    assert "power:P3V3_SYS:unknown_load" in {f.id for f in out.findings}
    (tmp_path / "edaloop.yaml").write_text("name: t\nboard: b.kicad_pcb\npower: {rails: [{net: RAIL25, source: U24.5, loads: auto}]}\n")
    with pytest.raises(ValueError, match="part_currents"):
        checks.power_rails(Project(tmp_path))


# ---------------------------------------------------------------- 8. declared-pair coverage

def _pairs_board(tmp_path) -> Path:
    pcb = _Pcb()
    pcb.fp("U1", "X", 0, 0, [("1", 0, 0, 0.3, 0.3, "LANE0_P"), ("2", 0, 1, 0.3, 0.3, "LANE0_N"),
                             ("3", 0, 2, 0.3, 0.3, "LANE2_P"), ("4", 0, 3, 0.3, 0.3, "LANE2_N"),
                             ("5", 0, 4, 0.3, 0.3, "EXTRA_P"), ("6", 0, 5, 0.3, 0.3, "EXTRA_N")])
    for k, net in enumerate(["LANE0_P", "LANE0_N", "EXTRA_P", "EXTRA_N"]):
        pcb.extra.append(_seg_text((0, k), (10, k), pcb.net(net), w=0.1))
    return pcb.write(tmp_path / "pairs.kicad_pcb")


DECLARED = [{"name": "LANE0", "pos": "LANE0_P", "neg": "LANE0_N"},
            {"name": "LANE1", "pos": "LANE1_P", "neg": "LANE1_N"},       # renamed away on the board
            {"name": "LANE2", "pos": "LANE2_P", "neg": "LANE2_N"}]       # on the board, never routed


def test_declared_pairs_name_what_is_missing_unrouted_and_undeclared(tmp_path):
    from edaloop import hdi
    metrics, findings = hdi.audit_diff_pairs(Board(_pairs_board(tmp_path)), {"diff_pairs": DECLARED, "auto_discover": True,
                                                                              "require_declared": True})
    cov = metrics["coverage"]
    assert cov == {"declared": 3, "on_board": 2, "missing": ["LANE1"], "unrouted": ["LANE2"], "undeclared": ["EXTRA_P/EXTRA_N"]}
    ids = {f[0] for f in findings}
    assert {"hdi:diff_pair:LANE1:not_on_board", "hdi:diff_pair:LANE2:unrouted", "hdi:diff_pair:EXTRA_P/EXTRA_N:undeclared"} <= ids
    assert "hdi:diff_pair:LANE1:unrouted" not in ids          # a missing net isn't misread as an unrouted one
    assert "LANE1_P, LANE1_N isn't a net" in next(f[1] for f in findings if f[0].endswith("LANE1:not_on_board"))


def test_hdi_check_reads_declared_pairs_from_a_file(tmp_path):
    import yaml
    src = _pairs_board(tmp_path)
    (tmp_path / "pairs.yaml").write_text(yaml.safe_dump({"diff_pairs": DECLARED}))
    p = _project(tmp_path, src.read_text(), "hdi: {pairs_file: pairs.yaml}\n")
    out = checks.hdi_audit(p)
    assert out.metrics["diff_pairs"]["coverage"]["missing"] == ["LANE1"]
    assert "pairs.yaml" in out.inputs
    (tmp_path / "pairs.yaml").unlink()
    with pytest.raises(FileNotFoundError):
        checks.hdi_audit(Project(tmp_path))


# ---------------------------------------------------------------- 9. module retention

def _som_board(tmp_path, rot=0, holes=((-35, 28), (35, 28), (-35, -28)), drill=2.7, net="GND", crowd=False) -> Path:
    pcb = _Pcb()
    pcb.fps.append(f'(footprint "L:SOMCONN" (at 100 80 {rot}) (property "Reference" "JSOM1") '
                   f'(pad "1" smd rect (at 0 0) (size 0.3 0.3) (layers "F.Cu") (net {pcb.net("SIG")} "SIG")))')
    import math as _m
    th = _m.radians(rot)
    for k, (lx, ly) in enumerate(holes, 1):
        x, y = 100 + lx * _m.cos(th) + ly * _m.sin(th), 80 - lx * _m.sin(th) + ly * _m.cos(th)
        pcb.fps.append(f'(footprint "L:MountingHole_M2.5" (at {x:.4f} {y:.4f}) (property "Reference" "H{k}") '
                       f'(pad "1" thru_hole circle (at 0 0) (size 5 5) (drill {drill}) (layers "*.Cu") (net {pcb.net(net)} "{net}")))')
    if crowd:
        pcb.two("C99", "100nF", 100 - 35 + 1.5, 80 + 28, "SIG", "GND")
    return pcb.write(tmp_path / f"som{rot}.kicad_pcb")


SOM = {"modules": [{"ref": "JSOM1", "name": "K26", "standoffs": [[-35, 28], [35, 28], [-35, -28], [35, -28]],
                    "hole_drill_mm": [2.5, 2.8], "tol_mm": 0.15, "net": "GND", "keepout_mm": 3.0}]}


def test_retention_finds_each_standoff_turned_with_its_anchor(tmp_path):
    from edaloop import retention
    holes4 = ((-35, 28), (35, 28), (-35, -28), (35, -28))
    for rot in (0, 90, 180):
        m, f = retention.audit(Board(_som_board(tmp_path, rot=rot, holes=holes4)), SOM)
        assert f == [], (rot, f)
        assert [r["hole"] for r in m["modules"]["K26"]["standoffs"]] == ["H1.1", "H2.1", "H3.1", "H4.1"]


def test_retention_reports_missing_drill_net_and_keepout(tmp_path):
    from edaloop import retention
    _, f = retention.audit(Board(_som_board(tmp_path)), SOM)                 # the fourth standoff has no hole
    (miss,) = [x for x in f if x[0] == "retention:K26:standoff4:missing"]
    assert "(135.00, 52.00)" in miss[1] and miss[2] == "error"
    _, f = retention.audit(Board(_som_board(tmp_path, holes=((-35, 28),), drill=2.2, net="CHASSIS", crowd=True)),
                           {"modules": [{**SOM["modules"][0], "standoffs": [[-35, 28]]}]})
    ids = {x[0] for x in f}
    assert {"retention:K26:standoff1:drill", "retention:K26:standoff1:net", "retention:K26:standoff1:keepout"} <= ids
    _, f = retention.audit(Board(_som_board(tmp_path)), {"modules": [{"ref": "JSOM1", "name": "K26"}]})
    assert [x[0] for x in f] == ["retention:K26:no_standoffs"]


def test_retention_check_runs_from_the_mechanical_section(tmp_path):
    import yaml
    src = _som_board(tmp_path)
    p = _project(tmp_path, src.read_text(), yaml.safe_dump({"mechanical": SOM}))
    out = checks.retention_check(p)
    assert [f.id for f in out.findings] == ["retention:K26:standoff4:missing"]
    assert "retention_config" in out.inputs


# ---------------------------------------------------------------- 10. isolation barriers

def _iso_board(tmp_path, gnd_y=3.0, via_at=None, fill=False, intruder=False) -> Path:
    pcb = _Pcb()
    # T1 bridges the barrier: one pad on each side, 1 mm apart, which is allowed.
    pcb.fp("T1", "MAGNETICS", 5, 5, [("1", 0, 0, 0.6, 0.6, "PRI_ETH_AP"), ("2", 1.0, 0, 0.6, 0.6, "PHY_AP")])
    pcb.extra.append(_seg_text((0, 0), (20, 0), pcb.net("PRI_ETH_AP"), w=0.2))
    pcb.extra.append(_seg_text((0, gnd_y), (20, gnd_y), pcb.net("GND"), w=0.2, layer="B.Cu"))
    pcb.extra.append(_seg_text((0, gnd_y), (20, gnd_y), pcb.net("SIG"), w=0.2))
    if via_at:
        pcb.extra.append(f'(via (at {via_at[0]} {via_at[1]}) (size 0.5) (drill 0.25) (layers "F.Cu" "B.Cu") (net {pcb.net("GND")}))')
    if fill:
        n = pcb.net("GND")
        pcb.extra.append(f'(zone (net {n}) (net_name "GND") (layer "F.Cu") (polygon (pts (xy 0 1.5) (xy 20 1.5) (xy 20 9) (xy 0 9))) '
                         '(filled_polygon (layer "F.Cu") (pts (xy 0 1.5) (xy 20 1.5) (xy 20 9) (xy 0 9))))')
    if intruder:
        pcb.two("C7", "100nF", 3, -3, "SIG", "GND")
    return pcb.write(tmp_path / f"iso{gnd_y}{bool(via_at)}{fill}{intruder}.kicad_pcb")


ISO = {"barriers": [{"name": "ETH", "side_a": ["PRI_ETH_*"], "gap_mm": 2.0, "allowed_refs": ["^T1$"]}]}


def test_isolation_gap_held_on_each_layer_with_bridging_parts_left_out(tmp_path):
    from edaloop import isolation
    m, f = isolation.audit(Board(_iso_board(tmp_path, gnd_y=3.0)), ISO)
    assert f == [] and m["barriers"]["ETH"]["min_gap_mm"] == pytest.approx(2.8)      # 3.0 - 0.1 - 0.1
    m, f = isolation.audit(Board(_iso_board(tmp_path, gnd_y=1.8)), ISO)
    assert [x[0] for x in f] == ["isolation:ETH:PRI_ETH_AP:SIG:F.Cu"]                 # GND on B.Cu is another layer
    assert "1.600 mm" in f[0][1]


def test_isolation_counts_vias_across_layers_and_zone_fills(tmp_path):
    from edaloop import isolation
    _, f = isolation.audit(Board(_iso_board(tmp_path, gnd_y=5.0, via_at=(10, 1.2))), ISO)
    assert "isolation:ETH:PRI_ETH_AP:GND:F.Cu" in {x[0] for x in f}                    # a through via is on F.Cu too
    _, f = isolation.audit(Board(_iso_board(tmp_path, gnd_y=5.0, fill=True)), ISO)
    (fill,) = [x for x in f if x[0] == "isolation:ETH:PRI_ETH_AP:GND:F.Cu"]
    assert "1.400 mm" in fill[1]                                                         # fill edge at y=1.5, track edge at 0.1


def test_isolation_corridor_and_missing_gap(tmp_path):
    from edaloop import isolation
    cfg = {"barriers": [{**ISO["barriers"][0], "rect": [0, -5, 8, -1]}]}
    m, f = isolation.audit(Board(_iso_board(tmp_path, intruder=True)), cfg)
    assert "isolation:ETH:in_corridor:C7" in {x[0] for x in f} and m["barriers"]["ETH"]["in_corridor"] == ["C7"]
    _, f = isolation.audit(Board(_iso_board(tmp_path)), {"barriers": [{"name": "X", "side_a": ["PRI_ETH_*"]}]})
    assert [x[0] for x in f] == ["isolation:X:no_gap"]
    _, f = isolation.audit(Board(_iso_board(tmp_path)), {"barriers": [{"name": "Y", "side_a": ["NOPE"], "gap_mm": 1}]})
    assert [x[0] for x in f] == ["isolation:Y:empty_side"]


def test_isolation_check_from_yaml(tmp_path):
    import yaml
    src = _iso_board(tmp_path, gnd_y=1.8)
    p = _project(tmp_path, src.read_text(), yaml.safe_dump({"isolation": ISO}))
    out = checks.isolation_check(p)
    assert [f.id for f in out.findings] == ["isolation:ETH:PRI_ETH_AP:SIG:F.Cu"] and "isolation_config" in out.inputs


# ---------------------------------------------------------------- 12. critic: PHY-to-magnetics distance, moat crossings

def _critic_board(tmp_path, t1_x=12.0, cap_x=30.0) -> Path:
    pcb = _Pcb()
    pcb.fp("U8", "DP83867", 30, 20, [("1", 0, 0, 0.3, 0.3, "MDI_AP"), ("2", 0, 1, 0.3, 0.3, "MDI_AN"), ("3", 1, 0, 0.3, 0.3, "GND")])
    pcb.fp("T1", "MAG", t1_x, 20, [("1", 1, 0, 0.5, 0.5, "MDI_AP"), ("2", 1, 1, 0.5, 0.5, "MDI_AN"),
                                    ("3", -1, 0, 0.5, 0.5, "PRI_AP"), ("4", -1, 1, 0.5, 0.5, "PRI_AN")])
    pcb.fp("J2", "RJ45", 4, 20, [("1", 0, 0, 0.5, 0.5, "PRI_AP"), ("2", 0, 1, 0.5, 0.5, "PRI_AN")])
    pcb.two("C9", "100nF", cap_x, 25, "MDI_AP", "GND")
    return pcb.write(tmp_path / f"critic{t1_x}{cap_x}.kicad_pcb")


CRITIC_CFG = {"proximity": [{"a": "U8", "b": "T1", "max_mm": 10.0, "name": "PHY to magnetics"}],
              "moats": [{"name": "ETH", "rect": [0, 0, 10, 40], "side_a": ["PRI_*"], "allowed_refs": ["^T1$"]}]}


def test_critic_charges_phy_to_magnetics_distance_and_moat_crossings(tmp_path):
    from edaloop import placement
    from edaloop.scripts.kicad_pcb import Board as KBoard
    near = placement.critique(KBoard(_critic_board(tmp_path, t1_x=22.0)), [], cfg=CRITIC_CFG)
    far = placement.critique(KBoard(_critic_board(tmp_path, t1_x=12.0)), [], cfg=CRITIC_CFG)
    ids = lambda c: {f[0] if isinstance(f, tuple) else f.id for f in c.findings}
    assert "placement:proximity:U8:T1" not in ids(near)
    assert "placement:proximity:U8:T1" in ids(far)
    assert far.metrics["proximity_excess_mm"] == pytest.approx(30 - 13 - 10, abs=0.01)   # nearest MDI pads 17 mm apart
    assert far.cost > near.cost
    bad = placement.critique(KBoard(_critic_board(tmp_path, t1_x=22.0, cap_x=5.0)), [], cfg=CRITIC_CFG)
    assert "placement:moat:ETH:C9" in ids(bad) and bad.metrics["moat_crossings"] == 2      # MDI_AP and GND inside the moat
    assert "placement:moat:ETH:J2" not in ids(bad) and "placement:moat:ETH:T1" not in ids(bad)
    assert bad.cost - near.cost >= 50
