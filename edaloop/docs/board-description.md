# Board descriptions

A description is one YAML file with a board's parts, nets, RF path and stackup. `testbenches/` holds examples. `edaloop describe` writes one from a schematic or a board, and marks with `REQUIRED` what the source can't say, such as a load's current. A build refuses until a person fills those in.

`describe` takes a connector for an RF port when its value or footprint names one, such as SMA, U.FL or Type-N. With only one such port, another `J` of three pins or fewer, none on a rail, is tried as the path's other end, as an antenna's feed studs are, before the path is taken to end at a radio. `notes` says when it did. A part across two nets of the path, such as a GDT across a balanced pair, is never a hop, and only `L` and a number is an inductor, so `LIM1` is a signal part. A series inductor is a choke, which the path doesn't pass, unless it's a filter's: neither of its nets a supply, and one of them a ladder's node, with a capacitor or inductor to ground and another series capacitor or inductor on it, or both with one to ground, as a pi section's are. A bias choke's far side has its decoupling capacitor but nothing in series that carries the signal on, so it stays a choke. A ferrite bead is never a filter's. In choosing the longest path, a filter's inductors add no length, and of two paths alike the one through fewer comes first, so an injector's LO arm, through its lowpass to the combining node, doesn't outrank the antenna's path to the output. A supply is a net named like one, whole or in any part of its hierarchy, split at `.`, `/` and `-`: `VDD`, `+5V/1`, `branch.dsa-VDD`, `3V3_LO1`, and atopile's power interface's `hv`, as in `vin-hv`. A path never runs along a net named for a no-connect (`NC`), nor through logic: not along a net named for a clock, a bus, a strobe, an enable or a step attenuator's parallel/serial select (`CLK`, `SPI`, `DATA`, `LE`, `EN`, `PS`, `MUTE` and the like), not through an FPGA, processor, logic gate, clock chip or oscillator (`DIGITAL_PART`), and not through a `J` of more than three pins that doesn't say it's RF, such as a control header. When that leaves no two connectors joined, each path runs from its RF port to the furthest radio it reaches, and `notes` says so. A board with no RF port and no such path is refused.

`assumed` lists defaults it used, such as the stackup when reading a schematic, and anything it left out or guessed about the RF path. From a board, it also reads the stackup, the RF track width, `layout.clearance_mm` from the Default net class of the project beside it, where that differs from edaloop's 0.2 mm, and `layout.gap_mm`: the closest two neighbouring parts on the RF path sit on the board, courtyard to courtyard, rounded down to 0.05 mm. That's never looser than the 0.5 mm default, and a pair whose courtyards overlap, as one covering a two-SMA kit's whole footprint does, isn't counted. A footprint with no courtyard is measured by the box `describe` gives its copy, its pads and 0.25 mm. `assumed` says which pair set it. `likely_rails` lists nets that look like supplies but have no currents yet. They aren't checked until you add them under `project.rails` with their source and load currents, and until then the power check fails rather than passing with nothing to check.

### Boards with many connectors

`describe` finds each RF path by trying every route between connectors, and keeps the longest. A board with many connectors and small signal nets has more routes than it can try (`SEARCH_LIMIT` steps), and a search cut short wanders through logic. So it stops, and names the connector pairs that have a route, with the fewest hops between each:

```
edaloop: more routes between the 7 connectors than can be searched. Name the connector pairs each RF path runs between with --chains-hint, ...
Pairs with a route, fewest hops first: J1-J2 (6 hops); J1-J5 (8 hops); J2-J5 (8 hops)
```

Name the pairs from the design in a YAML file, and describe again:

```bash
echo '[[J2, J5]]' > pairs.yaml
```

```bash
edaloop describe board.kicad_pcb -o d.yaml --band-mhz 1 3800 --chains-hint pairs.yaml
```

Each path then ends only at its partner, and each pair gets a search budget of its own. A pair whose routes still can't all be tried gets its most direct route, and `assumed` says so. That route can leave out a part on a longer branch, such as a filter beside a bypass, so check it. A pair that can't be joined without parts already on another path is named in `assumed` too. The MCP tool takes the same pairs as `chains_hint`.

### Modules with no connectors

A board laid out from one module of a larger design, as an atopile layout is, has no connectors. Its RF path enters and leaves it on nets, where the module joins the rest of the system, so `describe` finds no ends and refuses. Name each path's entry and exit net with `--ports`, once for each path:

```bash
edaloop describe module.kicad_pcb -o d.yaml --band-mhz 100 6000 --ports RF_IN RF_OUT --ground lv
```

`--ports-file` takes the same as a YAML list of net pairs, such as `[[RF_IN, RF_OUT]]`, and the MCP tool takes it as `ports`. Each net is searched as if a connector sat on it, so the path is found through signal parts as between connectors, and runs from the first net to the second. A port net is taken as RF whatever its name. A port is the pad on that net where the path enters or leaves: the description's `chain` starts and ends at the parts that hold them, and its `ports` records the net and the pad for each path, as `{in: [RF_IN, C1.1], out: [RF_OUT, C2.2]}`. A build turns the first part so that its port pad starts the row and the last so that its port pad ends it. A port net with nothing else on it has no hop to route, so no check measures it, and a tap on a port net, such as a termination, isn't on the row. A module that splits into branches after its first part, as a receiver with a filter bank does, has a longer route from one branch's end back through the split into another branch than along any one branch, so name each branch: its first pair from the module's input, and the rest from the split net, such as `--ports RF_IN BRANCH_A_OUT --ports SPLIT BRANCH_B_OUT`. `--ground` names the ground when it isn't called `GND`, as an atopile power interface calls it `lv`: the description calls it `GND`, which a build pours, and `assumed` says so.

A reference that more than one footprint carries, such as stitching vias drawn as footprints all called `GND_VIA`, isn't one part. `describe` leaves those footprints out and lists them in `assumed`.

## How a board is placed

Placement comes from the nets and the footprints' courtyards. Nothing is placed by hand.

1. **RF rows.** Each RF path is one row. Every part is rotated so that its RF pads lie on the line, and placed as close to the last as the courtyards allow. A part whose input and output pads are on the same side, such as a switch with its RF on pins 6 and 8 of a row of five, can't send its output along the line without crossing its own pins. Its output leaves straight out from that side instead: the line moves across the row, past the part's courtyard and the gap, and the next part sits directly out from the pad. A row that comes back to the part it started at, through another port, as from one SMA of a two-SMA kit to the other, is placed between the two ports. The part's courtyard has to leave that gap open. A row too long for the gap is folded into a U between the ports, as lna915's released board snakes its amplifier between its two SMAs: along, across, along, back across, and along into the return port. The line turns only at a two-pad part on it, such as a coupling capacitor, which stands across the turn so that no hop bends, and each part turns with its bias stack. Of the folds that fit, the placer keeps the one with the fewest hops over the critic's limit, then the least excess, then the shortest line, by a quick stand-in for the critic. If none fits with the row's taps on the line, it tries once more with them beside it, where they take no length along the row, and the build names the taps it moved and writes them to `rf_layout.tap_stub_mm` in `edaloop.yaml`. A tap beside the line hangs off the next part's input pad, on the other side of the line if its own side is taken there, so that its stub adds nothing to the hop, and none of its pads but the one its stub joins may sit on the folded line. Since the fold moves a tap off the line, the part after it is tried as close to the part before as their courtyards allow while the tap can still hang at its input pad, rather than past where the tap and its stack sat on the straight row, and the placer keeps whichever fold, that way or the straight row's, scores best. A folded row has no one line for `layout.line` to set, so it moves along and across the board as far as it needs to keep off the start and top edges. If that fails too, the row is refused with the gap and the row's length. A row too long for a fixed outline along its axis, even with its odd-angled parts set square, and too long to fit turned, is folded to fit the outline the same way, as a serpentine: along, across, back, and on for as many legs as it needs, each leg within the outline's length and all of them within its width. It turns only at a two-pad part on the line, as above, never runs back past its first part, so a connector at the start stays at the board's edge, and moves each later leg across as far as it needs to clear the legs before it. Of the folds that fit, the placer keeps the one with the fewest hops over the critic's limit, then the least excess, then the fewest turns, then the shortest line, and tries it first with no part set square. The build names the parts each folded row turns at, under `folds` in its result. A row that would fit turned isn't folded: a straight row along the other axis is better, and the hint says to set it. A row too wide for the outline across, or parts packed past it, aren't folded either. A board that fits straight is placed as before. A footprint copied from a board that has no courtyard, as from EAGLE, gets a box round each group of pads only where the board places another part between the groups. Otherwise it gets one box round all its pads.
2. **Bias stacks.** A two-pin part with one pin on an RF net is a tap. Rails rise from it in a column, with the smallest capacitor nearest the choke. A part across a balanced pair, such as a GDT across an antenna's feed studs, is a tap too: its pad on the line, the rest of it toward the pair's other leg. The other leg is a net joining the same two parts as a hop of the path, and no rail.
3. **Channel parts.** On a board with several rows, a part that serves one row goes in and beside that row. Ownership comes from the nets: a part is a row's if the nets lead only to that row. A net or part reaching two rows is shared. When a rail has at least one capacitor per row, each row gets an equal share, and any left over go with the shared parts.
4. **One path.** On a board with one RF path, every other part with a net goes round it, nearest what it joins.
5. **Per-pin decoupling.** Before anything else goes round an IC on a row, each capacitor on a net that joins it to one pin of the IC, and nothing else, goes beside that pin: straight out from the IC's side, in the pins' order along it, a courtyard apart. A step attenuator's ACG caps are the usual case. Placed anywhere else, one pin's cap can sit across a neighbour's escape, and no route order joins both. A cap that isn't clear beside its pin is placed as in 3 and 4.
6. **Shared parts.** The rest goes in a shelf after the last row, such as headers and control logic: lines as wide as the rows, largest part first, 0.8 mm apart and 1.5 mm below the rows. On a board with hundreds of parts off its rows, that's a strip far longer than the rows. So where the shelf overflows a fixed outline, the parts are packed into the outline instead, round the rows: beside them where the outline is wider, and below them, each part, largest first and turned either way, wherever its far edge comes highest. With no outline, where the shelf makes a board more than twice as long as it's wide, they're packed the same way beside and below the rows into a square, and kept so if its longer side is shorter. The build says `packed: true` when it did either. A board whose shelf fits, or isn't a strip, is placed as before. A part with no pads at all, such as a shield cover or a logo, joins no net and takes no room of its own: it goes over the parts, centred on them, and doesn't size the board. Its courtyard then overlaps theirs, as a cover's does on the board it came from, which DRC reports. A part whose courtyard KiCad can't close, such as lines that don't meet, takes the box round its pads and drawing instead.

## The schematic

A board with one RF path is drawn on one page. A board with several gets one page per path, holding the parts only that path uses, one page for what they share, and a root page linking them. Pages connect by net name. Every build exports the netlist and compares it with the description, so a drawing can't change a connection unnoticed.

## Heat

The temperature check solves twice. The first solve is the copper's own heat, judged against `power.max_rise_c`. The second adds each part's heat, found by following each load's stated current through series resistors and chokes to the part that uses it, at `thermal.supply_v`. All of that power counts as heat, and the result is the board's temperature under the part, so junctions run hotter.

A rail can give its own `volts`, and then its parts are charged at that voltage rather than the supply's. If the rail's `source` is a regulator, the regulator is charged what it drops, (V_in − V_out) × I_out, plus any current it takes beyond what it passes on: the output's power is already counted in the parts that use it. Current that reaches a connector rather than an active part, such as a bias-T feeding an active antenna, leaves the board and isn't counted. It's listed in `part_current_off_board`. Without `volts`, every load is charged the supply's voltage, which overstates a board with regulated rails.

```yaml
rails:
  - {net: VIN, source: J2.1, loads: {U1.1: 0.102, L5.1: 0.05}}
  - {net: V3V3, source: U1.2, volts: 3.3, loads: {U2.1: 0.1}}
```

The second solve works out convection and radiation for the board's size and heat, since a small board sheds heat faster per area than a large one, unless you set `thermal.part_h_w_m2k`. It leaves out conduction through connectors and wires, so small boards read somewhat hot.

Part rise only warns until you set `thermal.max_part_rise_c`, because the limit depends on your parts' ratings and your enclosure. Give a part's real dissipation with `thermal.part_watts: {U2: 0.18}`, or 0 to leave it out.

## Layout options

All of these go under `layout`, and all are optional except `footprints`.

`footprints` names each part's footprint as `library:name`, where the library is a `.pretty` folder. The build looks in the `--footprints` folders, then edaloop's stand-ins, then KiCad's own libraries, and checks every part before it places any. A part with no footprint, a name with no library (as a board imported from EAGLE has), a library it can't find or a footprint its library doesn't have stops the build, with each part named. `--json` lists them under `detail.parts`.

`edaloop describe` from a board catches this first. If any of the board's footprints wouldn't load, it copies every footprint the board uses into `<description>_footprints/imported.pretty`, beside the description, and names each part `imported:<name>`. The copies are the board's own, flattened to the top side at no rotation, and given a courtyard where the board had none. The description's first lines give the build command, with `--footprints <description>_footprints`. Copying needs KiCad's Python. Without it, the description keeps the board's names, and the result's `board_footprints.problem` says what's missing. A board whose footprints already load is left alone.

| Key | Default | Meaning |
|---|---|---|
| `axis` | `x` | The direction the RF line runs. |
| `line` | | The RF line's position across the board. |
| `gap_mm` | `0.1` | Courtyard gap between parts on the line. |
| `clearance_mm` | `0.2` | Copper-to-copper clearance of every net class in the project, which DRC and the router keep. A part whose own pads sit closer than this, as lna915's SAW filter's do at 0.145 mm, fails DRC however it's placed. Set it no lower than your fabricator makes. |
| `rotation` | none | A part's rotation in degrees, by reference, in place of the derived one. A part whose RF pads sit on different corners, like a TT1224 limiter, is derived turned to put both pads on the line, which makes it longer along the row. If the row then overflows the outline, such parts are set square and the line jogs at them: see [RF pads on a part's corners](rf-layout-rules.md#rf-pads-on-a-parts-corners). Set a rotation here to choose yourself. Whatever the rotation, where a part's exit pad sits off its entry pad's line, the line jogs there, so each hop stays on its pads' axis. |
| `place` | none | Moves named parts from where placement put them, as `{REF: [dx, dy]}` in mm, after everything is placed and before the outline is checked. For what the rules can't place. A part whose entry and exit RF pads sit on one side with other pins between them, like operacake's switch U2 (pins 6 and 8), gets the line laid along that side, so the hop out of the middle pad has to bend round the pins beyond it. There, `{U2: [2, 0], C9: [0, 2]}` drops the next part below the exit pad and clears the critic. A move that lands a part's courtyard on another part is refused, with both named. |
| `row_gap_mm` | `1.3` | Gap between one row's parts and the next row's. |
| `columns` | `1` | Rows per column follow from this, for a long many-channel board. Connectors in inner columns aren't at a board edge, so this suits vertical connectors. |
| `column_gap_mm` | `3` | Gap between columns. |
| `channel_parts` | `beside` | `shelf` puts every off-row part in the shelf instead. |
| `rf_keepout_mm` | `1.2` | Half width of the band along the RF line that channel parts stay out of. |
| `tap_plane_void_mm` | off | Clears In1.Cu under the pads of parts hanging off the RF line, this far past each pad. This cuts your reference plane, so it's your call. Read `em_hops` on the result. |
| `schematic_pages` | one per path | `one` draws everything on one sheet. A board with one path always does. |
| `unlisted_pads` | refuse | `open` lets a footprint have pads the schematic doesn't. The rules check still reports them, because they may be pins a symbol dropped. Confirm them against the datasheet first. |

The RF layout rules' limits go under `project.rf_layout`, which the build copies to `rf_layout:` in `edaloop.yaml`, so that placement builds to the same numbers the `rf_layout` check measures. Placement reads `tap_stub_mm` from it. Unset, a shunt tap's RF pad goes on the line. Set to a number, every tap sits beside the line, that far from the line's edge, on a stub. Set to `{REF: mm}`, the taps named do, and the rest stay on the line. A tap beside the line takes no length along it. That measured worse on gain_block_demo: see [Taps beside the line](rf-layout-rules.md#taps-beside-the-line).

## When the parts don't fit

A build that can't fit the parts inside the outline, 0.5 mm in from its edge, stops and says by how much and what to change. The data comes first:

```
edaloop --json build description.yaml -o out
```

exits 2 and prints `{"error": ..., "detail": {...}}`. `detail.error` is `outline_overflow`, and `detail` holds the parts' span, the outline, `over_mm` (how far past each edge), the row's length along `layout.axis` (`row_mm`) and its width across, the parts set square, `folded` (whether the placer tried to fold the row into the outline, and no fold fit), and `hint`. When the row is too long for the board along its axis but would fit turned, `fits_on_axis` names the other axis and the hint says to set it. Otherwise the hint names the side to move `layout.line` away from, or how much to shorten the row. The same hint ends the error line people see.

A build that fails leaves its output folder as it found it, so the next build can go into the same folder. A folder that already holds files is still refused.

## Limits

- Placement handles straight RF rows, and folds one between a loop-through part's ports or into a fixed outline too short for it. It doesn't fold a row to avoid an obstacle or fit an outline with a cut-out. The parts off the rows are packed round them only as rectangles, by their courtyards' boxes, so an L-shaped part's empty corner isn't used, and every part goes on the front, so a board with parts on both sides of its real outline won't fit that outline: LimeRFE's courtyards alone come to more than its 141 x 178 mm, and it packs into 210 x 210 mm, while LibreVNA fits its own 122 x 98 mm.
- Ownership reads nets, not intent. A part with a net to only one row goes to that row, even if you wanted it elsewhere.
- Routing a long multi-channel board can leave nets open, and the flow reports them rather than hiding them. See the review for each board.
