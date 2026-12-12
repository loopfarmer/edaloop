"""The rule vocabulary: every key a house-rules file may hold, what it measures, and which way is stricter.

`sense` says how a board is judged against the value:
  min    the board's feature must be at least this (widths, spaces, drills, rings)
  max    the board's feature must be at most this (aspect ratios, stack depth, tolerances)
  range  a `[low, high]` pair (layer count, thickness)
  value  a fact about the process (finishes, materials, yes/no support); not judged against geometry

`labels` are the row labels a house's own table uses for the key. The ingester matches table rows against them,
so adding a house usually means adding its wording here. A label is a regular expression, matched case-blind
against the whole row label with runs of space collapsed.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Key:
    name: str
    quantity: str          # units.QUANTITIES
    sense: str             # min | max | range | value
    text: str
    labels: tuple[str, ...] = ()
    group: str = ""
    checked_by: tuple[str, ...] = field(default_factory=tuple)   # who consumes it: dru, pro, validate, hdi, router


def _k(name, quantity, sense, text, labels=(), checked_by=()):
    return Key(name, quantity, sense, text, tuple(labels), name.split(".")[0], tuple(checked_by))


KEYS: dict[str, Key] = {k.name: k for k in [
    # ---- board and stackup
    _k("board.layer_count", "count", "range", "Copper layer count the tier builds", [r"layer count"], ("validate",)),
    _k("board.thickness", "length", "range", "Finished board thickness", [r"finished (pcb )?thickness.*", r"board thickness", r"pcb thickness"], ("validate",)),
    _k("board.thickness_tolerance", "percent", "max", "Finished thickness tolerance, +/-", [r"finished thickness tolerance.*", r"thickness tolerance.*"]),
    _k("board.min_core_thickness", "length", "min", "Thinnest core", [r"minimum core thickness"]),
    _k("board.max_laminations", "count", "max", "Sequential lamination cycles", [r"multiple laminations?"]),
    _k("board.max_panel_size", "text", "value", "Production panel size", [r"panel size"]),
    _k("board.max_size", "text", "value", "Largest finished board", [r"max(imum)? (finished )?(pcb|board) size.*"]),
    _k("board.min_size", "text", "value", "Smallest finished board", [r"min(imum)? (finished )?(pcb|board) size.*"]),
    _k("board.outline_tolerance", "length", "max", "Routed outline (fabrication) tolerance, +/-", [r"fabrication tolerances?.*", r"rout(e|ing)? tolerance.*", r"dimension tolerance"]),
    _k("board.materials", "list", "value", "Laminates the house builds"),
    _k("board.flatness", "text", "value", "Bow and twist standard", [r"flatness.*"]),

    # ---- copper
    _k("copper.inner.weight_oz", "copper_oz", "range", "Inner copper foil weights", [r"copper foil weights internal.*", r"inner (layer )?copper.*"]),
    _k("copper.outer.weight_oz", "copper_oz", "range", "Outer copper foil weights", [r"copper foil weights external.*", r"outer (layer )?copper.*"]),
    _k("copper.inner.min_width", "length", "min", "Inner-layer track width", [r"internal line width", r"inner (layer )?(min(imum)? )?(trace|track|line) width"], ("dru", "pro", "validate", "router")),
    _k("copper.inner.min_space", "length", "min", "Inner-layer copper-to-copper spacing", [r"internal spacing", r"inner (layer )?(min(imum)? )?spac(e|ing)"], ("dru", "pro", "router")),
    _k("copper.outer.min_width", "length", "min", "Outer-layer track width", [r"external line width", r"outer (layer )?(min(imum)? )?(trace|track|line) width", r"min(imum)? trace( width)?", r"trace width"], ("dru", "pro", "validate", "router")),
    _k("copper.outer.min_space", "length", "min", "Outer-layer copper-to-copper spacing", [r"external spacing", r"outer (layer )?(min(imum)? )?spac(e|ing)", r"min(imum)? spacing", r"trace spacing"], ("dru", "pro", "router")),
    _k("copper.width_tolerance", "percent", "max", "Etched track width tolerance, +/-", [r"(track|trace|line) width tolerance"]),
    _k("copper.to_edge", "length", "min", "Copper to routed board edge", [r"conductor to (pcb )?edge", r"(copper|trace|line) to (board )?(edge|outline)", r"board edge keepout"], ("dru", "pro", "validate", "router")),
    _k("copper.to_edge_vscore", "length", "min", "Copper to a V-score line", [r"v-?cut", r"v-?score"]),
    _k("copper.to_npth", "length", "min", "Track to non-plated hole", [r"trace to non-plated hole.*", r"npth to (track|trace)"], ("dru",)),
    _k("copper.min_feature_note", "text", "value", "Acid-trap and sliver guidance"),

    # ---- drilling
    _k("drill.mech.min", "length", "min", "Smallest mechanically drilled hole", [r"min(imum)? mech(anically)? drill(ed)? hole size", r"min(imum)? drill size", r"min(imum)? (mechanically )?drilled hole size", r"thru via"], ("dru", "pro", "validate", "hdi", "router")),
    _k("drill.mech.aspect_ratio", "ratio", "max", "Through-hole aspect ratio, board thickness / drill", [r"hole aspect ratio: mechanical", r"aspect ratio"], ("validate",)),
    _k("drill.blind_buried.min", "length", "min", "Smallest mechanically drilled blind or buried via", [r"blind/ ?buried(/ ?epoxy filled)? vias", r"blind/buried vias"], ("dru", "validate", "hdi")),
    _k("drill.blind_buried.aspect_ratio", "ratio", "max", "Blind/buried via aspect ratio", [r"hole aspect ratio: buried/ ?blind/ ?thru via"], ("validate", "hdi")),
    _k("drill.laser.min", "length", "min", "Smallest laser-drilled microvia", [r"laser drilled micro ?vias", r"laser micro ?vias", r"min(imum)? laser drill(ing)?"], ("dru", "pro", "validate", "hdi", "router")),
    _k("drill.laser.max", "length", "max", "Largest laser-drilled microvia", [r"max(imum)? laser drill(ing)?"], ("validate",)),
    _k("drill.laser.aspect_ratio", "ratio", "max", "Microvia aspect ratio, depth including foil / diameter", [r"hole aspect ratio: laser microvia", r"microvia aspect ratio", r"laser drilled via aspect ratio"], ("validate", "hdi")),
    _k("drill.npth.min", "length", "min", "Smallest non-plated hole", [r"min(imum)? non-?plated holes?"], ("validate",)),
    _k("drill.to_copper", "length", "min", "Drilled hole edge to unrelated copper", [r"drilled hole to copper", r"hole to copper.*", r"plated drill to internal layer copper clearance", r"copper to hole clearance"], ("dru", "pro", "validate", "router")),
    _k("drill.hole_to_hole", "length", "min", "Hole wall to hole wall", [r"hole[- ]to[- ]hole.*", r"via hole-to-hole spacing", r"drill-to-drill"], ("dru", "pro", "validate", "router")),
    _k("drill.pth_tolerance", "length", "max", "Plated hole size tolerance, +/-", [r"plated hole tolerances?.*"]),
    _k("drill.npth_tolerance", "length", "max", "Non-plated hole size tolerance, +/-", [r"non[- ]plated hole tolerances?.*"]),
    _k("drill.backdrill", "text", "value", "Back-drill capability", [r"filled back drill", r"back-?drill.*"]),

    # ---- annular ring
    _k("ring.mech.min", "length", "min", "Annular ring of a mechanically drilled plated hole (via)", [r"annular ring: mechanically", r"drilled hole", r"min(imum)? annular ring", r"pth annular ring", r"min(imum)? width of annular ring"], ("dru", "pro", "validate", "hdi", "router")),
    _k("ring.component.min", "length", "min", "Annular ring of a component (PTH) hole", [r"component hole ring"], ("validate",)),
    _k("ring.laser.min", "length", "min", "Annular ring of a laser microvia", [r"annular ring: laser drilled microvias"], ("dru", "validate", "hdi", "router")),
    _k("ring.npth.min", "length", "min", "Copper ring around a connected NPTH", [r"npth pad annular ring"]),

    # ---- via structures
    _k("via.blind", "bool", "value", "Blind vias offered", [r"blind vias?"], ("validate",)),
    _k("via.buried", "bool", "value", "Buried vias offered", [r"buried vias?"], ("validate",)),
    _k("via.micro", "bool", "value", "Laser microvias offered", (), ("validate",)),
    _k("via.max_stacked_microvias", "count", "max", "Microvias stacked on one another", (), ("validate", "hdi")),
    _k("via.staggered_microvias", "bool", "value", "Staggered microvias offered"),
    _k("via.fill.min_drill", "length", "min", "Smallest drill the house fills (epoxy or copper)", [r"min(imum)? hole diameter for via fill.*"], ("validate",)),
    _k("via.fill.aspect_ratio", "ratio", "max", "Aspect ratio for a filled via", (), ("validate",)),
    _k("via.unfilled.aspect_ratio", "ratio", "max", "Aspect ratio for an unfilled mechanically drilled via"),
    _k("via.fill.types", "list", "value", "Fill materials offered (non-conductive epoxy, conductive, copper)", [r"non-?conductive via fill"]),
    _k("via.in_pad", "bool", "value", "Via-in-pad, plated over (VIPPO / IPC-4761 Type VII)", [r"via[- ]in[- ]pad.*"]),
    _k("via.plugged.max_drill", "length", "max", "Largest hole plugged with UV-curable ink", [r"plugged uv curable.*", r"plugged vias"]),
    _k("via.protection", "text", "value", "IPC-4761 via protection types offered", [r"via protection for ipc-? ?4761"]),
    _k("via.antipad.clearance", "length", "min", "Plane relief beyond the pad or hole", [r"relief from plane.*", r"anti-?pad"], ("validate",)),
    _k("via.castellation", "bool", "value", "Castellated (half) holes offered", [r"castellat(ion|ed holes?)"]),
    _k("via.castellation.min_drill", "length", "min", "Smallest castellated hole", [r"min(imum)? (diameter of )?(plated half|castellated) holes?"]),

    # ---- solder mask
    _k("mask.min_clearance", "length", "min", "Solder mask clearance (expansion) around a pad", [r"min(imum)? mask clearance.*", r"soldermask expansion", r"solder mask (opening|expansion)"], ("pro",)),
    _k("mask.min_web", "length", "min", "Solder mask web (dam) between openings", [r"soldermask web minimum", r"min(imum)? soldermask web", r"soldermask bridge", r"solder ?mask (bridge|dam|web)"], ("pro",)),
    _k("mask.min_thickness", "length", "min", "Solder mask thickness", [r"min(imum)? soldermask thickness"]),
    _k("mask.type", "text", "value", "Solder mask process", [r"soldermask type"]),
    _k("mask.colors", "text", "value", "Solder mask colours", [r"soldermask colou?r"]),
    _k("mask.expansion_policy", "text", "value", "What the house wants in the mask layer"),

    # ---- legend / silkscreen
    _k("silk.min_line_width", "length", "min", "Legend line (stroke) width", [r"(minimum )?line width.*legend", r"silkscreen minimum line width", r"minimum character width.*"], ("dru", "pro", "validate")),
    _k("silk.min_text_height", "length", "min", "Legend character height", [r"minimum (text|character) height.*"], ("dru", "pro", "validate")),
    _k("silk.to_pad", "length", "min", "Legend to exposed copper / mask opening", [r"pad to silkscreen", r"silkscreen on pads.*"], ("pro",)),
    _k("silk.to_edge", "length", "min", "Legend to board edge"),
    _k("silk.feature", "text", "value", "Legend feature size as published", [r"ink jet legend feature size"]),
    _k("silk.color", "text", "value", "Legend colours", [r"legend colou?r"]),

    # ---- electrical
    _k("impedance.tolerance", "percent", "max", "Controlled-impedance tolerance, +/-", [r"impedance( control)?( tolerance)?"], ("validate",)),
    _k("finish.options", "list", "value", "Surface finishes offered"),
    _k("plating.nickel_min", "length", "min", "Electroplated nickel thickness", [r"nickel plating thickness"]),
    _k("plating.gold_min", "length", "min", "Electroplated gold thickness", [r"gold plating thickness"]),
    _k("plating.tin_lead", "text", "value", "Tin-lead plating thickness", [r"tin lead plating thickness"]),
    _k("plating.low_stress_nickel", "length", "min", "Low-stress nickel thickness", [r"low stress nickel"]),

    # ---- data, marking, panel
    _k("data.max_net_name_length", "count", "max", "Longest net name the house's netlist compare takes", (), ("validate",)),
    _k("data.formats", "list", "value", "Data the house wants"),
    _k("marking.logo_area", "text", "value", "Space reserved for the house logo and date code"),
    _k("panel.board_spacing", "length", "min", "Routed gap between boards in a panel"),
    _k("panel.score_web", "length", "value", "Material left at a score line"),
    _k("design.teardrops", "text", "value", "Teardrop guidance"),
    _k("design.non_functional_pads", "text", "value", "Non-functional pad guidance"),
    _k("design.standards", "list", "value", "IPC design and acceptance standards the house builds to"),

    # ---- assembly
    _k("assembly.component_spacing", "length", "min", "Body-to-body spacing between parts", (), ("validate",)),
    _k("assembly.min_pitch", "length", "min", "Finest lead pitch the assembler places", [r"smt pitch"]),
    _k("assembly.fiducials", "text", "value", "Fiducial requirements"),
    _k("assembly.paste", "text", "value", "Stencil and paste rules"),
    _k("assembly.component_to_edge", "length", "min", "Part to board edge for handling", (), ("validate",)),
]}

GROUPS = sorted({k.group for k in KEYS.values()})


def get(name: str) -> Key:
    try:
        return KEYS[name]
    except KeyError:
        raise KeyError(f"unknown house-rules key {name!r}") from None
