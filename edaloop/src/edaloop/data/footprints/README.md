# Footprints for the shipped testbenches

`lband_element` and `cband_element` name their RF parts' land patterns `RFLib_FP:*` and `CBandLib_FP:*`. These libraries stand in for them so the boards build with no network. `edaloop build` and `make` look here after any `--footprints` folder, and use a library here only if no earlier folder has one of the same name.

None of these were checked against Mini-Circuits' own case-style drawings, which couldn't be fetched when they were added. Each footprint's `descr` names the footprint it was copied from and what changed:

| Footprint | Copied from | Change or assumption |
|---|---|---|
| `RFLib_FP:LFCN_FV1206` | `Filter:Filter_Mini-Circuits_FV1206` | The two plated ground holes drill 0.254 mm (was 0.3), so the 0.61 mm pad keeps a 0.178 mm ring. The stock footprint fails a 0.1778 mm annular-ring rule. Copper unchanged |
| `RFLib_FP:RLM_TT1224` | `RF_Mini-Circuits:Mini-Circuits_TT1224_ClockwisePinNumbering` | Unchanged: the six pads only. KiCad's PL-258 variant carries the maker's 17 ground vias in the footprint, which made its courtyard 10.16 mm deep, and turned to the limiter's diagonal it no longer fit `cband_element`'s outline. edaloop places those vias itself, from its maker-pattern table |
| `CBandLib_FP:HFCN_FV1206-1` | `Filter:Filter_Mini-Circuits_FV1206-1` | Unchanged |
| `CBandLib_FP:MC1631-1` | `MINI-CIRCUITS_MC1631-1` in [igouss/cern-kicad-libs](https://github.com/igouss/cern-kicad-libs) at `980670f`, not KiCad, which has none | Renamed, and its dimension drawings, 3D-model link, and `Description` and `Datasheet` fields removed (the fields failed DRC's schematic-parity check). Copper unchanged. Its pad centres agree within 0.03 mm with two independent MC1631-1 footprints, in Synchrotron-SOLEIL's KiCad-Lib and MTalon63/satrx. Those two carry no licence, so they were only compared |
| `CBandLib_FP:DQ1225` | `Package_DFN_QFN:QFN-12-1EP_3x3mm_P0.51mm_EP1.45x1.45mm`, which KiCad drew from Mini-Circuits' DQ1225 drawing | Renamed only. Its pads agree with `MINI-CIRCUITS_DQ1225` in the CERN library: 0.51 mm pitch, with a 1.45 mm paddle as pad 13 |

Until 2026-11, MC1631-1 and DQ1225 were generic DFN-8 and QFN-12 packages, marked ASSUMED. Neither is a guess any more, but check both against Mini-Circuits' drawings before building a real board from them.

Each footprint's `descr` begins `edaloop stand-in`, and that's how a board using one is recognised. When a build falls back on these, it says so on stderr and lists the parts under `stand_in_footprints` in its result. The `project_files` check, which is in the release gate, then reports every part placed on one. A copied footprint is a warning. A footprint whose `descr` says `ASSUMED`, a guessed package, is an error that blocks release, until a person waives it with a name and a reason, or the board is rebuilt from the real library. None here is marked so now.

All but one of these files are derived from the KiCad footprint library, licensed CC-BY-SA 4.0 with KiCad's exception for designs that use them. `MC1631-1.kicad_mod` comes from the CERN library, licensed CERN-OHL-P-2.0 (SPDX `CERN-OHL-P-2.0`). Each stays under its own licence, not this repository's MIT licence.
