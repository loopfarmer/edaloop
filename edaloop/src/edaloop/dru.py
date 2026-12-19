"""KiCad custom DRC rules (`.kicad_dru`) parser, generator, and netclass clearance lookup.

Supports netclass-to-netclass clearances (e.g. `A.NetClass == 'RF' && B.NetClass == 'HSI'`),
layer-scoped reference keepouts, and localized courtyard rules for both KiCad DRC and `boardroute`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .pcbfile import parse_sexpr

_NETCLASS_A = re.compile(r"A\s*\.\s*(?:NetClass|netclass)\s*==\s*['\"]([^'\"]+)['\"]")
_NETCLASS_B = re.compile(r"B\s*\.\s*(?:NetClass|netclass)\s*==\s*['\"]([^'\"]+)['\"]")
_SINGLE_NETCLASS = re.compile(r"(?:A|B)\s*\.\s*(?:NetClass|netclass)\s*==\s*['\"]([^'\"]+)['\"]")
_LAYER_COND = re.compile(r"A\s*\.\s*Layer\s*==\s*['\"]([^'\"]+)['\"]")
_REF_COND = re.compile(r"A\s*\.\s*Reference\s*(?:==|match)\s*['\"]([^'\"]+)['\"]")
_VIA_POLICY_COMMENT = re.compile(r"#\s*via_policy\s*:\s*([A-Za-z0-9_.-]+)")


def _parse_mm(raw: str) -> float:
    s = str(raw).strip().lower()
    if s.endswith("mm"):
        return float(s[:-2].strip())
    if s.endswith("um"):
        return float(s[:-2].strip()) / 1000.0
    if s.endswith("mil"):
        return float(s[:-3].strip()) * 0.0254
    return float(s)


@dataclass
class ClassClearanceRule:
    name: str
    class_a: str
    class_b: str
    clearance_mm: float
    layer: str | None = None
    severity: str = "error"


@dataclass
class CourtyardOverrideRule:
    name: str
    pattern: str
    clearance_mm: float
    severity: str = "warning"


@dataclass
class DiffPairGapRule:
    name: str
    netclass: str
    min_mm: float | None = None
    opt_mm: float | None = None
    max_mm: float | None = None
    layer: str | None = None
    severity: str = "error"


@dataclass
class CustomRuleSet:
    version: int = 1
    class_clearances: list[ClassClearanceRule] = field(default_factory=list)
    courtyard_overrides: list[CourtyardOverrideRule] = field(default_factory=list)
    diff_pair_gaps: list[DiffPairGapRule] = field(default_factory=list)
    edge_clearance_mm: float | None = None
    hole_clearance_mm: float | None = None
    via_policy: str | None = None
    via_weld_hole_gap_mm: float | None = None
    raw_rules: list[dict] = field(default_factory=list)

    def to_boardroute_clearances(self) -> list[dict]:
        """Serialize pairwise class clearances into the JSON schema expected by `boardroute`."""
        return [
            {
                "class_a": r.class_a,
                "class_b": r.class_b,
                "clearance_mm": round(float(r.clearance_mm), 4),
            }
            for r in self.class_clearances
        ]


def parse_dru(source: str | Path) -> CustomRuleSet:
    """Parse KiCad `(version 1)` `.kicad_dru` file content or path."""
    if isinstance(source, Path) or (isinstance(source, str) and "\n" not in source and Path(source).exists()):
        path = Path(source)
        if not path.exists():
            return CustomRuleSet()
        text = path.read_text(errors="replace")
    else:
        text = str(source)
    if not text.strip():
        return CustomRuleSet()

    # Strip KiCad line comments (`# ...`) outside strings before S-expr parsing.
    m_vp = _VIA_POLICY_COMMENT.search(text)
    cleaned_lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    wrapped = "(\n" + "\n".join(cleaned_lines) + "\n)"
    nodes = parse_sexpr(wrapped)

    ruleset = CustomRuleSet()
    if m_vp:
        ruleset.via_policy = m_vp.group(1).strip()
    for node in nodes:
        if not isinstance(node, list) or not node:
            continue
        if node[0] == "version" and len(node) >= 2:
            try:
                ruleset.version = int(float(node[1]))
            except (TypeError, ValueError):
                pass
            continue
        if node[0] != "rule" or len(node) < 2:
            continue
        name = str(node[1])
        cond = ""
        sev = "error"
        layer = None
        constraints: list[list] = []
        for child in node[2:]:
            if not isinstance(child, list) or not child:
                continue
            tag = child[0]
            if tag == "condition" and len(child) >= 2:
                cond = str(child[1])
            elif tag == "severity" and len(child) >= 2:
                sev = str(child[1])
            elif tag == "layer" and len(child) >= 2:
                layer = str(child[1])
            elif tag == "constraint" and len(child) >= 2:
                constraints.append(child)

        if layer is None:
            ml = _LAYER_COND.search(cond)
            if ml:
                layer = ml.group(1)

        for c in constraints:
            ctype = str(c[1])
            min_mm: float | None = None
            opt_mm: float | None = None
            max_mm: float | None = None
            for sub in c[2:]:
                if isinstance(sub, list) and len(sub) >= 2 and sub[0] in ("min", "opt", "max"):
                    try:
                        val = _parse_mm(str(sub[1]))
                    except ValueError:
                        val = None
                    if sub[0] == "min":
                        min_mm = val
                    elif sub[0] == "opt":
                        opt_mm = val
                    elif sub[0] == "max":
                        max_mm = val
            if ctype in ("diff_pair_gap", "diff_pair_uncoupled"):
                singles = _SINGLE_NETCLASS.findall(cond)
                nc = singles[0] if singles else "*"
                ruleset.diff_pair_gaps.append(
                    DiffPairGapRule(name, nc, min_mm=min_mm, opt_mm=opt_mm, max_mm=max_mm, layer=layer, severity=sev)
                )
                continue
            if ctype == "edge_clearance" and min_mm is not None and not _SINGLE_NETCLASS.search(cond):
                ruleset.edge_clearance_mm = max(ruleset.edge_clearance_mm or 0.0, min_mm)
            elif ctype == "hole_clearance" and min_mm is not None and not _SINGLE_NETCLASS.search(cond):
                ruleset.hole_clearance_mm = max(ruleset.hole_clearance_mm or 0.0, min_mm)
                if "Via" in cond or "Mask_Dam" in name:
                    ruleset.via_weld_hole_gap_mm = min_mm
                    if not ruleset.via_policy:
                        ruleset.via_policy = "option1_hybrid"
            if ctype in ("clearance", "edge_clearance", "hole_clearance") and min_mm is not None:
                ma = _NETCLASS_A.search(cond)
                mb = _NETCLASS_B.search(cond)
                if ma and mb:
                    ruleset.class_clearances.append(
                        ClassClearanceRule(name, ma.group(1), mb.group(1), min_mm, layer=layer, severity=sev)
                    )
                else:
                    singles = _SINGLE_NETCLASS.findall(cond)
                    if len(singles) >= 2:
                        ruleset.class_clearances.append(
                            ClassClearanceRule(name, singles[0], singles[1], min_mm, layer=layer, severity=sev)
                        )
                    elif len(singles) == 1:
                        ruleset.class_clearances.append(
                            ClassClearanceRule(name, singles[0], "*", min_mm, layer=layer, severity=sev)
                        )
            elif ctype == "courtyard_clearance" and min_mm is not None:
                mr = _REF_COND.search(cond)
                pat = mr.group(1) if mr else "*"
                ruleset.courtyard_overrides.append(
                    CourtyardOverrideRule(name, pat, min_mm, severity=sev)
                )

        ruleset.raw_rules.append({"name": name, "condition": cond, "layer": layer, "severity": sev})
    return ruleset


def generate_dru(
    rules: dict | CustomRuleSet | None = None,
    *,
    rf_class: str = "RF",
    hsi_class: str = "HSI",
    power_class: str = "Power",
    signal_class: str = "Default",
    reference_layer: str = "In1.Cu",
) -> str:
    """Emit valid KiCad `(version 1)` `.kicad_dru` custom rules from config dict or `CustomRuleSet`."""
    lines = ["(version 1)", ""]
    if isinstance(rules, CustomRuleSet):
        for r in rules.class_clearances:
            cond = (
                f"A.NetClass == '{r.class_a}' && B.NetClass == '{r.class_b}'"
                if r.class_b != "*"
                else f"A.NetClass == '{r.class_a}' || B.NetClass == '{r.class_a}'"
            )
            lines += [
                f'(rule "{r.name}"',
                f'  (constraint clearance (min {r.clearance_mm:.3f}mm))',
                f'  (condition "{cond}")',
                *(["  (layer \"" + r.layer + "\")"] if r.layer else []),
                f'  (severity {r.severity}))',
                "",
            ]
        for cr in rules.courtyard_overrides:
            cond = f"A.Reference match '{cr.pattern}'" if cr.pattern != "*" else "A.Type == 'Footprint'"
            lines += [
                f'(rule "{cr.name}"',
                f'  (constraint courtyard_clearance (min {cr.clearance_mm:.3f}mm))',
                f'  (condition "{cond}")',
                f'  (severity {cr.severity}))',
                "",
            ]
        for dp in rules.diff_pair_gaps:
            parts = []
            if dp.min_mm is not None:
                parts.append(f"(min {dp.min_mm:.4f}mm)")
            if dp.opt_mm is not None:
                parts.append(f"(opt {dp.opt_mm:.4f}mm)")
            if dp.max_mm is not None:
                parts.append(f"(max {dp.max_mm:.4f}mm)")
            if parts:
                lines += [
                    f'(rule "{dp.name}"',
                    f'  (constraint diff_pair_gap {" ".join(parts)})',
                    *(["  (condition \"A.NetClass == '" + dp.netclass + "'\")"] if dp.netclass and dp.netclass != "*" else []),
                    *(["  (layer \"" + dp.layer + "\")"] if dp.layer else []),
                    f'  (severity {dp.severity}))',
                    "",
                ]
        if rules.edge_clearance_mm is not None:
            lines += [
                '(rule "Board_edge_clearance"',
                f'  (constraint edge_clearance (min {rules.edge_clearance_mm:.4f}mm))',
                '  (severity error))',
                "",
            ]
        if rules.hole_clearance_mm is not None:
            lines += [
                '(rule "Drill_to_metal_clearance"',
                f'  (constraint hole_clearance (min {rules.hole_clearance_mm:.4f}mm))',
                '  (severity error))',
                "",
            ]
        if rules.via_policy in ("option1_hybrid", "no_vippo"):
            dam_mm = float(rules.via_weld_hole_gap_mm if rules.via_weld_hole_gap_mm is not None else 0.18)
            lines = [f"# via_policy: {rules.via_policy}", "# small_pad_minor_max_mm: 1.25", *lines] + [
                '(rule "Non_VIPPO_Small_Pad_Hole_Mask_Dam"',
                f'  (constraint hole_clearance (min {dam_mm:.3f}mm))',
                "  (condition \"A.Type == 'Via' && B.Type == 'Pad' && B.PadType == 'SMD' && B.NetName == 'GND'\")",
                "  (severity error))",
                "",
            ]
        elif rules.via_policy:
            lines = [f"# via_policy: {rules.via_policy}", *lines]
        return "\n".join(lines).rstrip() + "\n"

    cfg = dict(rules or {})
    matrix = cfg.get("netclass_clearances") or {}
    # Built-in high-integrity defaults unless overridden
    entries: list[tuple[str, str, str, float, str | None]] = []
    seen: set[tuple[str, str]] = set()
    for pair_key, val in matrix.items():
        if isinstance(val, dict):
            ca = str(val.get("class_a") or "")
            cb = str(val.get("class_b") or "*")
            mm = float(val.get("clearance_mm", 0.25))
            lyr = val.get("layer")
        else:
            ca, _, cb = str(pair_key).replace(":", "/").partition("/")
            cb = cb or "*"
            mm = float(val)
            lyr = None
        if ca:
            seen.add(tuple(sorted((ca, cb))))
            entries.append((f"{ca}_vs_{cb}".replace("*", "any"), ca, cb, mm, lyr))

    defaults = [
        ("RF_vs_HSI", rf_class, hsi_class, float(cfg.get("rf_hsi_clearance_mm", 0.60)), None),
        ("RF_vs_Power", rf_class, power_class, float(cfg.get("rf_power_clearance_mm", 0.50)), None),
        ("RF_vs_Default", rf_class, signal_class, float(cfg.get("rf_signal_clearance_mm", 0.45)), None),
        ("HSI_vs_Power", hsi_class, power_class, float(cfg.get("hsi_power_clearance_mm", 0.35)), None),
    ]
    for name, ca, cb, mm, lyr in defaults:
        if tuple(sorted((ca, cb))) not in seen:
            entries.append((name, ca, cb, mm, lyr))

    for name, ca, cb, mm, lyr in entries:
        if cb != "*":
            cond = f"A.NetClass == '{ca}' && B.NetClass == '{cb}'"
            if ca == rf_class or cb == rf_class:
                cond += (
                    " && A.NetName != 'GND' && B.NetName != 'GND'"
                    " && !(A.NetName ~ '^unconnected-') && !(B.NetName ~ '^unconnected-')"
                    " && !A.intersectsCourtyard('U*') && !B.intersectsCourtyard('U*')"
                )
        else:
            cond = f"A.NetClass == '{ca}' || B.NetClass == '{ca}'"
        lines += [
            f'(rule "{name}"',
            f'  (constraint clearance (min {mm:.3f}mm))',
            f'  (condition "{cond}")',
            *(["  (layer \"" + lyr + "\")"] if lyr else []),
            "  (severity error))",
            "",
        ]

    # Reference-plane integrity guard for RF lines (no non-GND copper directly on reference_layer near RF)
    rf_ref_keepout = cfg.get("rf_reference_clearance_mm")
    if rf_ref_keepout is not None:
        lines += [
            '(rule "RF_reference_isolation"',
            f'  (constraint clearance (min {float(rf_ref_keepout):.3f}mm))',
            f'  (layer "{reference_layer}")',
            f'  (condition "A.NetClass == \'{rf_class}\' || B.NetClass == \'{rf_class}\'")',
            "  (severity warning))",
            "",
        ]

    for idx, co in enumerate(cfg.get("courtyard_overrides") or []):
        pat = str(co.get("pattern") or "*")
        mm = float(co.get("clearance_mm", 0.10))
        rname = str(co.get("name") or f"Courtyard_relax_{idx}")
        cond = f"A.Reference match '{pat}'" if pat != "*" else "A.Type == 'Footprint'"
        lines += [
            f'(rule "{rname}"',
            f'  (constraint courtyard_clearance (min {mm:.3f}mm))',
            f'  (condition "{cond}")',
            "  (severity warning))",
            "",
        ]
    if cfg.get("edge_clearance_mm") is not None:
        lines += [
            '(rule "Board_edge_clearance"',
            f'  (constraint edge_clearance (min {float(cfg["edge_clearance_mm"]):.4f}mm))',
            "  (severity error))",
            "",
        ]
    if cfg.get("hole_clearance_mm") is not None:
        lines += [
            '(rule "Drill_to_metal_clearance"',
            f'  (constraint hole_clearance (min {float(cfg["hole_clearance_mm"]):.4f}mm))',
            "  (severity error))",
            "",
        ]
    for idx, dp in enumerate(cfg.get("diff_pair_gaps") or []):
        rname = str(dp.get("name") or f"DiffPair_gap_{idx}")
        nc = str(dp.get("netclass") or "*")
        lyr = dp.get("layer")
        sev = str(dp.get("severity") or "error")
        parts = []
        if dp.get("min_mm") is not None:
            parts.append(f"(min {float(dp['min_mm']):.4f}mm)")
        if dp.get("opt_mm") is not None:
            parts.append(f"(opt {float(dp['opt_mm']):.4f}mm)")
        if dp.get("max_mm") is not None:
            parts.append(f"(max {float(dp['max_mm']):.4f}mm)")
        if parts:
            lines += [
                f'(rule "{rname}"',
                f'  (constraint diff_pair_gap {" ".join(parts)})',
                *(["  (condition \"A.NetClass == '" + nc + "'\")"] if nc != "*" else []),
                *(["  (layer \"" + str(lyr) + "\")"] if lyr else []),
                f'  (severity {sev}))',
                "",
            ]
    via_policy = str(cfg.get("via_policy") or "")
    if via_policy in ("option1_hybrid", "no_vippo"):
        dam_mm = float(cfg.get("via_weld_hole_gap_mm", 0.18))
        small_max = float(cfg.get("small_pad_minor_max_mm", 1.25))
        lines = [f"# via_policy: {via_policy}", f"# small_pad_minor_max_mm: {small_max:.2f}", *lines] + [
            '(rule "Non_VIPPO_Small_Pad_Hole_Mask_Dam"',
            f'  (constraint hole_clearance (min {dam_mm:.3f}mm))',
            "  (condition \"A.Type == 'Via' && B.Type == 'Pad' && B.PadType == 'SMD' && B.NetName == 'GND'\")",
            "  (severity error))",
            "",
        ]
    elif via_policy:
        lines = [f"# via_policy: {via_policy}", *lines]
    return "\n".join(lines).rstrip() + "\n"


def clearance_between(ruleset: CustomRuleSet | None, class_a: str | None, class_b: str | None, default_mm: float) -> float:
    """Return the strictest clearance (mm) applicable between `class_a` and `class_b`."""
    best = float(default_mm)
    if ruleset is None or (not class_a and not class_b):
        return best
    ca = class_a or ""
    cb = class_b or ""
    for rule in ruleset.class_clearances:
        if (rule.class_a == ca and rule.class_b in (cb, "*")) or (
            rule.class_a == cb and rule.class_b in (ca, "*")
        ):
            best = max(best, float(rule.clearance_mm))
    return best


def validate_diff_pair_gap_rules(ruleset: CustomRuleSet | None, *, require_max: bool = True) -> list[tuple[str, str, str]]:
    """Validate `.kicad_dru` `(constraint diff_pair_gap ... (max ...))` bounds.

    Returns a list of `(code, message, severity)` tuples for missing `(max ...)` bounds or
    inconsistent `min <= opt <= max` intervals.
    """
    issues: list[tuple[str, str, str]] = []
    if ruleset is None:
        return issues
    for rule in ruleset.diff_pair_gaps:
        if require_max and rule.max_mm is None:
            issues.append((
                "dru_diff_pair_gap",
                f".kicad_dru rule '{rule.name}' ({rule.netclass}) defines diff_pair_gap without a (max ...) upper bound",
                "error",
            ))
        if rule.max_mm is not None and rule.max_mm <= 0:
            issues.append((
                "dru_diff_pair_gap",
                f".kicad_dru rule '{rule.name}' has non-positive diff_pair_gap max={rule.max_mm} mm",
                "error",
            ))
        if rule.min_mm is not None and rule.max_mm is not None and rule.min_mm > rule.max_mm + 1e-6:
            issues.append((
                "dru_diff_pair_gap",
                f".kicad_dru rule '{rule.name}' has diff_pair_gap min={rule.min_mm} mm > max={rule.max_mm} mm",
                "error",
            ))
        if rule.opt_mm is not None:
            if rule.min_mm is not None and rule.opt_mm < rule.min_mm - 1e-6:
                issues.append((
                    "dru_diff_pair_gap",
                    f".kicad_dru rule '{rule.name}' has diff_pair_gap opt={rule.opt_mm} mm < min={rule.min_mm} mm",
                    "error",
                ))
            if rule.max_mm is not None and rule.opt_mm > rule.max_mm + 1e-6:
                issues.append((
                    "dru_diff_pair_gap",
                    f".kicad_dru rule '{rule.name}' has diff_pair_gap opt={rule.opt_mm} mm > max={rule.max_mm} mm",
                    "error",
                ))
    return issues
