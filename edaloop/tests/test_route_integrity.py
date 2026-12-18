import pytest

from edaloop import hdi
from edaloop.pcbfile import Board


def board(tmp_path, copper):
    path = tmp_path / "sample.kicad_pcb"
    path.write_text(f"""(kicad_pcb (net 1 "D_P") (net 2 "D_N") (net 3 "GND")
        (layers (0 "F.Cu" signal) (2 "In1.Cu" power) (4 "In2.Cu" power) (31 "B.Cu" signal))
        {copper})""")
    return Board(path)


def test_layer_mismatch(tmp_path):
    pcb = board(tmp_path, """
        (segment (start 0 1) (end 10 1) (width 0.1) (layer "F.Cu") (net 1))
        (segment (start 0 2) (end 10 2) (width 0.1) (layer "B.Cu") (net 2))""")
    _, findings = hdi.audit_diff_pairs(pcb)
    assert any("topology" in f[0] for f in findings)


def test_odd_balance_rejected():
    with pytest.raises(ValueError, match="paired"):
        hdi.balance_pair_vias([], [], [{}], [])


@pytest.mark.parametrize("span,hole,missing", [("In1.Cu", False, 1), ("B.Cu", True, 0), ("B.Cu", False, 0)])
def test_reference_integrity(tmp_path, span, hole, missing):
    copper = f"""
        (segment (start 1 1) (end 8 1) (width 0.1) (layer "F.Cu") (net 1))
        (via (at 8 1) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
        (via (at 9 1) (size 0.6) (drill 0.3) (layers "F.Cu" "{span}") (net 3))"""
    for layer in ("In1.Cu", "In2.Cu"):
        left = 4 if hole and layer == "In1.Cu" else 0
        copper += f"""(zone (net 3) (layer "{layer}")
          (polygon (pts (xy 0 0) (xy 10 0) (xy 10 3) (xy 0 3)))
          (filled_polygon (layer "{layer}") (pts (xy {left} 0) (xy 10 0) (xy 10 3) (xy {left} 3))))"""
    metrics, _ = hdi.audit_hsi_integrity(board(tmp_path, copper), {"clocks": ["D_P"]})
    assert metrics["missing_return_vias"] == missing
    assert metrics["split_crossings"] == int(hole)


@pytest.mark.parametrize("span", ["B.Cu", "In1.Cu", None])
def test_pair_transition_order_and_span(tmp_path, span):
    copper = ""
    for net in (1, 2):
        end = "B.Cu" if net == 1 else span
        copper += f"""
            (segment (start 4 {net}) (end 8 {net}) (width 0.1) (layer "B.Cu") (net {net}))
            (segment (start 0 {net}) (end 4 {net}) (width 0.1) (layer "F.Cu") (net {net}))"""
        if end:
            copper += f'(via (at 4 {net}) (size 0.5) (drill 0.2) (layers "F.Cu" "{end}") (net {net}))'
    _, findings = hdi.audit_diff_pairs(board(tmp_path, copper))
    assert any("topology" in f[0] for f in findings) == (span != "B.Cu")


def test_endpoint_and_delay_contract(tmp_path):
    pcb = board(tmp_path, """
        (segment (start 0 1) (end 10 1) (width 0.1) (layer "F.Cu") (net 1))
        (segment (start 0 2) (end 9 2) (width 0.1) (layer "F.Cu") (net 2))""")
    pair = dict(pos="D_P", neg="D_N", max_skew_mm=2, max_skew_ps=5,
                pos_endpoints=[[0, 1, "F.Cu"], [10, 1, "F.Cu"]],
                neg_endpoints=[[0, 2, "F.Cu"], [9, 2, "F.Cu"]])
    cfg = {"diff_pairs": [pair]}
    assert hdi.audit_diff_pairs(pcb, cfg)[1][0][0].endswith(":delay_unverified")
    cfg["layer_ps_per_mm"] = {"F.Cu": 6}
    assert hdi.audit_diff_pairs(pcb, cfg)[1][0][0].endswith(":delay")
    pair["max_skew_ps"] = 6
    assert not hdi.audit_diff_pairs(pcb, cfg)[1]
    pair["neg_endpoints"][1][0] = 10
    assert hdi.audit_diff_pairs(pcb, cfg)[1][0][0].endswith(":topology")
