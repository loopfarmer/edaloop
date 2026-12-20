# Who answers what

Each question has one authority. Each entry records the evidence behind the choice, from runs on the author's boards on 2026-11-03.

| Question | Authority | Why, and what was rejected |
|---|---|---|
| Board geometry | The `.kicad_pcb` | circuitRF 1.6.5's KiCad export still starts with a BOM and KiCad 10.0.5 will not load it. An earlier patched run on 1.0.2 also lost pad nets. Flow is one way: KiCad into circuitRF. |
| DRC and ERC | `kicad-cli` | circuitRF's import carries no design rules, so its DRC has nothing to enforce. |
| Design rules in force | The `.kicad_pro` | A board copied without one ran on KiCad's defaults and reported 125 false violations. `project_files` now fails in that case. |
| What a placement will cost to route, before routing | `placement` (`placement.py`, also `edaloop critic`), with the method in `placement-critic.md` | On one 5-arm combiner board every expensive routing problem was visible in the pads: caps out of pin order left a pin no router order could reach, mixer RF lines were 49 to 74% over their floor round other pads, and I2C crossed an RF line beside a limiter. Each took a routing run, or a full check run after one, to find. It reads low, never high: a hop it passes can still route long. |
| RF path quality | `rf_path`, using `scripts/rf_path.py` | DRC has no view of jogs, detours or vias in a cascade. |
| RF layout: fence, plane across a trace's width, pad gaps, supply on top, bias order | `rf_layout`, with the rules in `rf-layout-rules.md` | DRC passes all of these. Each one moved a real board in review. |
| Line impedance on real copper | circuitRF `impedance` | Quick and specific. The dips it reports are priced as return loss at the top of band. |
| Field-solver truth | At least two different solvers: EMerge and Palace by default. openEMS reads high on narrow coplanar lines, so it isn't a default | One Palace Draft run read 36.2 ohm on a 49 ohm line with no warning. |
| Autorouting | KiCadRoutingTools, pinned to the project's rules | With rules pinned it beat Freerouting on 4 of 7 boards and tied on 2, and both timed out on a full reroute of an 8-layer, 788-net board. Unpinned, it rewrites the project's rules so its copper passes. PCBWorld and OrthoRoute's own README steer ordinary boards away from OrthoRoute. |
| Design rules during routing | The original `.kicad_pro`, restored after each router call | KiCadRoutingTools lowered one test board's minimum via from 0.56 to 0.25 mm in the file beside its output. |
| Parts | The local pcbparts catalogue | atopile's hosted API no longer resolves. |
| DC, transient, noise | ngspice on KiCad's netlist | circuitRF has none of these. A part with no model fails the bench. |
| Heating and drop | `power`, first-order | DRC passed 1.5 A through 0.2 mm, a 49 C rise. Load currents can be derived (`pdn_loads.py`) from per-part currents a person states once, with a regulator's input worked out from its output's loads, so a part change doesn't need every rail retyped. `method: ipc2152` sizes by a curve fit to IPC-2152's baseline chart, an ESTIMATE not compared against the chart here; IPC-2221 stays the default. |
| Heating and drop with pours | `thermal_field` (`boardfield`) | The IPC-2221 screen gave 49 C on a trace beside copper where the field solve gave 12 C. Checked against closed forms, not yet against a real board. |
| AC PDN impedance & decoupling loop ESL | `pdn` (`pdn.py`) | Evaluates 10 kHz–500 MHz $\|Z_{\text{PDN}}(f)\|$ against $Z_{\text{target}}$ from real capacitor values, via/trace mounting loop inductance, and plane cavity capacitance. |
| Pin roles & RF chain continuity | `pin_contracts` (`pin_contracts.py`) | Boards passed ERC 0 and DRC 0 while balun RF landed on NC pins, regulator EN landed on MODE, or supervisor thresholds never released. Netlist-level pin contracts catch dead wiring before simulation or fab. The same contracts carry the parts round a pin (`contract_rules.py`): per-pin decoupling, output-capacitance minimums, bias, pull-up and strap resistors, the exposed pad's number, and enable/UVLO/SENSE dividers worked to a trip voltage. A carrier and an FMC board passed every other check with an LDO under its stability capacitance and an eFuse enable tied to 12 V. |
| Part lifecycle & datasheet provenance | `part_lifecycle` (`datasheets.py`) | Checks `.kicad_dbl`, `Datasheets.md` specs, and HTTP catalog payloads so NRND/EOL/unreleased parts fail early before procurement. |
| Symbolic linear pre-SPICE analysis | `symbolic` (`symbolic.py`) | Exact small-signal MNA generalized eigenvalues (poles/zeros/DC gain/bandwidth) over filter, bias, and feedback subcircuits before running full SPICE or 3D EM. |
| Documentation & library hygiene | `doc_hygiene` (`checks.py`) | Catches missing MPN/Datasheet metadata, unlabeled testpoints, and guessed stand-in packages before review or assembly. |
| Automated Design-for-Test (DfT) | `dft` (`mechanical.py`) | Validates rail pogo testpoint coverage, probe pitch, pad size, and STEP/height-based tall-component clearance alongside `test_rig.json` export. |
| Rigid-flex bend rules | `rigid_flex` (`rigid_flex.py`) | Enforces IPC-2223 minimum bend radius ratios, zero vias/pads inside bend regions, and perpendicular trace crossings. |
| HSI return paths & crosstalk | `hsi_integrity` (`hdi.py`) | Split-plane crossings, un-stitched via transitions, and parallel 3W/5W crosstalk pass KiCad DRC cleanly while breaking high-speed differential pairs and sample clocks. |
| Same-net copper slivers & power/switch copper hygiene | `copper_hygiene` (`copper_hygiene.py`) | KiCad 10's DRC reported a carrier board's copper sliver with no position, and finding it took a bisection of tracks and vias. The sliver was two same-net tracks meeting at 18 degrees. This check names every such wedge with its vertex, and `edaloop fix-slivers` removes the doubled-back case. Opt-in `power_nets` and `switch_nets` also audit uncovered multi-spoke power fanouts, parallel redundant track loops, and inner-layer switch-node copper. |
| Route geometry & axial pad exits | `route_geometry` (`layout_contracts.py`, `route_classes.py`) | Checks routed traces for octilinear angles, `< 0.635 mm` sawtooth bursts, `0.025 mm` grid alignment, and straight axial pad-end escapes before chamfering. |
| Schematic readability & sheet utilization | `schematic_readability` (`checks.py`, `schematic.py`) | Audits populated symbols across root and child sheets for visible resolved `Value`/`MPN` properties, coincident text/label anchors, and paper-area utilization sanity. |
| Single-ended bus skew | `hdi` (`bus_skew.py`) | Differential-pair matching doesn't cover RGMII, parallel ADC data or SPI, where each line's flight time against its clock is what matters. A carrier board's RGMII receive bus was 17 mm (about 115 ps) out, found by hand. Budgets are in picoseconds, from the stackup's epsilon_r, so a layer change counts. |
| Declared differential pairs | `hdi` (`hdi.py`) | A verifier held a carrier's pair count to a floor that was edited three times in a day (77, 65, 67) as parts changed; a count can't say which pair went missing. Declared pairs (inline or `pairs_file`) are checked one by one: absent from the board, on it but unrouted, or routed but undeclared. |
| Datasheet access | `part_lifecycle` (`datasheets.py`) | A 10GBASE-T PHY reached layout before anyone found its full datasheet is NDA-only, and it had to be replaced. Access (`public`, `registration`, `nda`, `held`, `unavailable`) comes from the catalog or Datasheets.md, with a short built-in list of parts known to be NDA-only; the catalog overrides it. |
| Single-pin nets | `net_hygiene` (`net_hygiene.py`) | KiCad's ERC is the authority on the schematic, but a generated board reaches it only at the end of a long build; a supervisor's CT pin on a net of its own cost a full ten-minute carrier build. This reads the board's pads in a second, and `lint_netmap` runs on a builder's net map before any file exists. ERC still decides. |
| Module retention | `retention` (`retention.py`) | A SOM carrier passed every electrical check with nothing holding the module but its connectors. A board file can't say a module needs standoffs, so a person gives the positions, drill and keepout from the maker's drawing under `mechanical.modules`, and the check holds the board to them, turned with the anchor footprint. |
| Isolation barriers | `isolation` (`isolation.py`) | A carrier's 2 mm Ethernet moat lived only inside its builder, and edaroute had its own moat corridor; a hand edit could close the gap with every check passing. The gap is measured edge to edge on each layer between the two net groups' tracks, pads, vias and fills, leaving out the parts named to bridge it. The gap itself is the design's requirement and is never defaulted. edaroute reads the same section for placement. |
| Placement: PHY-to-magnetics distance, moat crossings | placement critic (`placement.py`), first-order | A critic that ranks placements can't keep a PHY near its magnetics or a part out of an isolation moat unless it is charged for them. `proximity` rows charge the excess distance between two parts' nearest pads on a shared net; `moats` charge each net a part puts across a barrier (edaroute passes edaloop's `isolation` barriers). Both are cost terms for ranking placements, not a sign-off; the `isolation` check is the sign-off for the copper. |
| Fast RF hop screen (`--quick`) | `em_hops_fast` (`em_hops.py`) | 2.5D ABCD cross-section + wide-pad shunt capacitance model for fast `--quick` iteration; never substitutes for 3D `em_hops` at release. |
| RF width | circuitRF in a loop | The chain file said 0.30 mm, which reads 55.4 ohm. A closed-form tool said 0.396 mm. The loop found the board's 0.36 mm. |
| Router safety | `compare_copper` and the ground-via count | Freerouting scored 0 DRC errors on a board that had lost 53 stitching vias during the strip step. |
| Requirements and waivers | A person, in `edaloop.yaml` | No MCP tool can change them. |

## Tool boundaries

- **Sensors** report and change nothing: every edaloop check.
- **Actuators** change the design: KiCad MCP, `.ato` source, routers, skills.

The KiCad MCP has about 124 tools here and circuitRF's MCP has 15. An agent starts from `next_action`, which names the one check or fix in play, so it does not have to choose among all of them.


## Differential routing evidence

The HDI audit compares each leg's connected trace layers and ordered via types and spans.
It treats reversed walks as equivalent unless both `pos_endpoints` and `neg_endpoints`
specify ordered pairs of `[x_mm, y_mm, layer]` coordinates on the differential pair row.
Branched paths and ambiguous transitions require review. Unequal via counts require paired rerouting.

For a delay budget, set `max_skew_ps`, `layer_ps_per_mm` keyed by copper layer, and
`via_delay_ps` keyed by via type under `hdi` or on the pair row. The estimate sums straight
trace propagation and a fixed delay per via. Missing rates and arcs leave that estimate unverified.

Refill and save the PCB before running `hsi_integrity`. The audit reads stored filled polygons,
checks signal centerlines against reference copper and checks nearby ground vias for span and
copper contact. At signal via landings, `antipad_clearance_mm` adds the declared clearance
to the pad radius excluded from the centerline check. Its default is zero.

## Physical and routing contracts

The `rules` check reads the following optional entries in `edaloop.yaml`. Use project-specific
values derived from approved packages, assembly instructions and electrical limits. The example
shows independent declarations. Coordinates and lengths are millimetres.

```yaml
rules:
  components:
    U1:
      footprint: Lib:Chip
      mount: smd
      pin_count: 9
      terminals_mm: {"1": [-1, 0], "9": [0, 0]}
      tolerance_mm: 0.05
      body_mm: [3, 3]
      model:
        file: chip.step
        sha256: "<approved model SHA-256>"
        rotate: [0, 0, 0]
        offset: [0, 0, 0]
        scale: [1, 1, 1]
      paste_window: {pin: 9, min_fraction: 0.4, max_fraction: 0.6}
  connectors:
    J1: {angle_deg: 180, width_mm: 6, depth_mm: 12}
  route_geometry:
    grid_mm: 0.025
    origin_mm: [0, 0]
    nets: [CLK]
    pad_exits: {"U1.1": [-1, 0]}
    tuned_nets: []
  ground_pads:
    C1.2: {net: GND, count: 2, max_mm: 1, tangent_mm: 0.05, reference_layer: In1.Cu}
  rf_corridors:
    input:
      start_mm: [2, 6]
      end_mm: [14, 6]
      layer: F.Cu
      ground_net: GND
      reference_layer: In1.Cu
      band_mm: 2
      max_gap_mm: 2
      shunts: [C1.1]
      max_stub_mm: 0.3
  port_protection:
    J1.1:
      signal_pad: D1.1
      return_pad: D1.2
      ground_net: GND
      max_mm: 2
      max_pf: 0.5
      bias_v: 5
      ratings:
        ExampleClamp: {capacitance_pf: 0.3, vrwm_v: 8, iec_61000_4_2: true}
  power_copper:
    VCC: {min_width_mm: 0.5, junction_radius_mm: 0.6, parallel_gap_mm: 1, thermal_relief_mm: [[10, 5]]}
```

Model verification compares an approved file digest and the footprint-local transform. Terminal
targets are local pad centres. Pin counts use distinct numbered pads. Body checks use a centred
rectangular envelope and a same-side planar overlap test against other bodies, courtyards or pad
bounds. Use the solid check below to resolve vertical separation. Paste
coverage assumes axis-aligned rectangular pads and separate unnumbered rectangular apertures.

Connector angles are counterclockwise from local +X in the as-placed footprint frame. Clearance
starts at the body bounding box. The nearest edge comes from the board bounding rectangle.
For an internal connector set `outward: false` and supply a mounting `reason`. Insertion clearance
still applies. Check cutouts and enclosure hardware separately.

Pad exits use board-space axial unit vectors. Tuned nets retain angle and grid checks. Ground pad
checks require stored reference fill by default. Set `require_fill: false` for a placement-only
count. RF corridors count spanning vias on each side of a straight axis. Port checks use the
clamp footprint's MPN property, declared ratings and direct straight copper between pad centres.
Power checks use the last saved fill, track widths, endpoint junctions and directly tied parallel
runs. Thermal relief coordinates exempt only the solid junction test. These geometric measurements
do not establish allowable current or component temperature.


### Placed STEP solids and RF orientation

Install the optional solver with `uv sync --extra dev --extra solids`. The `rules` check
accepts these additional project declarations.

```yaml
rules:
  solid_clearance:
    refs: [J1, U1, L2]
    tolerance_mm3: 0.000001
  unshielded_inductors:
    - refs: [L1, L2]
      reach_mm: 3
      axis_offset_mm: 0.25
      tolerance_deg: 5
```

For each named reference, KiCad exports the placed component alone. OpenCascade checks
the common volume for each pair whose 3D bounds overlap. Touching surfaces have zero
common volume. The volume tolerance controls intersection noise. Each selected footprint
requires one resolvable STEP model. Ambiguous references, missing geometry and unavailable
tools block verification. Pairs covered by this check use the solid result in place of the
planar body overlap test. The component identity and connector access checks still apply.
Inductor checks compare the pin 1–2 axes of selected same-layer parts and measure the
reach and perpendicular offset to the other winding's midpoint.

### Verified power candidates

The following example enables additive reinforcement during edaroute verified export.
Replace the example loads, cooling conditions, zone priority and limits with project data.

```yaml
rules:
  power_copper:
    VCC:
      min_width_mm: 0.3
      junction_radius_mm: 0.5
      thermal_relief_mm: [[10, 5]]
      auto_pour: {margin_mm: 0.25, clearance_mm: 0.2, priority: 3}
power:
  rails:
    - net: VCC
      source: J1.1
      loads: {U1.1: 0.2, U2.1: 0.2}
      max_drop_mv: 20
      max_a_per_mm: 5
thermal:
  max_rise_c: 30
  dx_mm: 0.1
  ambient_c: 25
  h_w_m2k: 10
```

The planner merges overlapping square patches around uncovered junctions and skips
declared thermal relief points. It preserves the original tracks. Native KiCad refill
and DRC precede the final geometry audit and boardfield DC and steady-state solve.
The solve requires a declared copper stack, valid via spans, unique source and load pads,
positive loads in amperes, explicit temperature-rise and voltage-drop limits, and
optionally a peak sheet-current limit. It checks convergence, energy balance, power
balance and every declared load. Include explicit boardfield `thermal.parts` entries
for part dissipation. Without those entries the rise covers copper heating alone.
The results depend on grid spacing, stackup, losses and boundary conditions.


### HDI electrical and thermal fields

Build boardfield with `cargo build --release --locked` from its crate directory. Rebuild
older binaries before solving boards with vias. The exporter checks the solver's via model
version to prevent older executables from treating blind vias as full-depth conductors.

The solver uses the board's ordered copper layers and dielectric thicknesses. It rasterizes
each via on its inclusive copper span, connects adjacent layers electrically and adds
thermal conductance through the intervening dielectric sublayers. Stacked microvias must
share copper at every transition. A missing stage can leave a load unreachable.

```yaml
thermal:
  qualify_export: true
  max_rise_c: 20
  dx_mm: 0.05
  thermal_dx_mm: 0.1
  via_construction:
    micro: {plating_um: 15, copper_filled: true}
    blind: {plating_um: 20}
    buried: {plating_um: 20}
    through: {plating_um: 25}
```

Use fabricator data for the construction values. The default is a 25 µm copper wall and
a hollow core. Enable copper fill only for solid copper. Resin fill retains the wall-only
approximation. KiCad drill diameter is treated as the inner diameter of a cylindrical
barrel. The model uses nominal copper properties and omits taper, interface resistance
and separate cap plating. It approximates landing copper as a disk on each spanned layer.
Check grid sensitivity for fine HDI features. The reported peak sheet current describes
in-plane copper. It cannot establish barrel current limits.

## Zero-dependency 2D quasi-TEM impedance (`impedance_2d`)

`impedance_2d` (v1) runs `edaloop/em_reference.py`'s graded-grid 2D finite-volume Laplace solver
for microstrip (with optional LPI soldermask and trapezoidal etch factor), CPWG, single-stripline,
dual-stripline, and odd/even-mode differential pairs (`Z_diff = 2 Z_odd`, `Z_comm = Z_even / 2`).
It is tagged `model: "quasi_tem_2d_laplace"` and serves as a fast zero-dependency pre-check or
CI check; full-wave EM (`em_crosscheck` / `impedance` via circuitRF) remains the sign-off authority.

## HDI via aspect, stub resonance & transition symmetry (`hdi` v6)

`hdi` v6 adds three IPC-6012 / Bogatin physical checks alongside microvia and diff-pair skew rules:
- **Through-via drill aspect ratio (`hdi:via:through_aspect`):** flags `board_thickness / drill` exceeding `max_through_aspect` (default `10.0`).
- **High-speed via stub length (`hdi:via:stub_length`):** computes unused barrel stub length from actual stackup Z-coordinates and quarter-wave resonance `f_res = c / (4 * L_stub * sqrt(eps_r))` against `max_stub_mm` (default `0.25 mm` when configured) or `3 * max_signal_ghz`.
- **Differential-pair transition symmetry (`hdi:diff_pair:<name>:via_asymmetry`):** pairs matched P/N transition vias sharing a layer span and flags separation above `max_via_pair_offset_mm` (default `2.5 mm`).

## Real PDN zone geometry & MLCC DC-bias derating (`pdn` v2)

`pdn` v2 replaces the hardcoded `120 mm²` cavity area fallback and top-layer `h_plane_mm` guess
with measured overlapping rail/GND zone polygon intersection and real rail-to-plane dielectric
spacing (`plane_area_assumed` reports whether a fallback was used). Class-II MLCCs (`X5R`, `X7R`,
`X6S`) apply an empirical package-dependent DC-bias retention curve (`C0G`/`NP0` exempt, tagged
`derating_assumed` when dielectric is unspecified) and warn when `V_dc > 80%` of rated voltage.

## Analytical EMI pre-compliance screen (`emi`)

`emi` (v1) runs `edaloop/emi.py` to screen a routed board for six physical EMI risks: SMPS hot-loop area
and inner-layer switch nodes, split-plane/slot-antenna crossings (reusing `hdi.audit_hsi_integrity`),
perimeter ground-stitching via spacing vs `lambda_eff / 20`, high-speed via-stub quarter-wave resonance
(reusing `hdi.audit_vias`), board-edge radiation setback, and isolation-moat crossings. It is tagged
`model: "analytical_emi_prescan"` and is a fast pre-compliance screen, never a substitute for 3D full-wave
radiated-emissions simulation or EMC chamber testing.
