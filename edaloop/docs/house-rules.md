# Fab and assembly house rules

A board is built by a house, to that house's published limits. edaloop treats those limits as a constraint you
select, like a stackup: `summit/advanced/class2`, `jlcpcb/standard/class2`, `pcbway/advanced/class3@flex`. Every
number carries the page and row it came from, so a DRC violation or a router limit can say *why*.

## No numbers ship with edaloop

House documents are the house's property, and some (Summit's PG-001) are marked confidential. edaloop ships
**recipes**: where in the document each value is printed (label, column, occurrence), never the value. You build
the package from your own copy:

```bash
edaloop rules list                                    # recipes, and packages you have built
edaloop rules build summit --source pg001="~/docs/Design-for-Manufacturability GuidelinesB.pdf"
edaloop rules build jlcpcb --fetch                    # web pages: fetched, cached in ~/.cache/edaloop/house-docs
edaloop rules show summit/advanced/class2             # every value, its status and its citation
```

Packages go to `~/.config/edaloop/house-rules/<house>.yaml` (or the first folder in `EDALOOP_HOUSE_RULES_PATH`).
They carry a "don't redistribute" header; keep them out of git (the repo's `.gitignore` covers
`*.house-rules.yaml`, `house-rules/*.yaml` and `*.pdf`). `rules check` refuses a recipe that holds a value or a
figure in its free text.

Every value a build reads is a **draft** until a person has checked it against the document. Drafts report as
warnings, never errors, and the `house_rules` check says the package isn't signed off. After checking:

```bash
edaloop rules signoff summit --by "Pat Lee"                     # every draft value
edaloop rules signoff summit --by "Pat Lee" --key drill.mech.min # or one rule at a time
```

The sign-off (who, when, which keys, the SHA-256 of each source copy) is recorded in the package, and changes its
digest, so evidence from before goes stale. Values the recipe marks ambiguous, conflict or needs_review are not
confirmed by a sign-off: they need the house's answer or an edit first. A rebuild keeps a sign-off rule by rule
only where the source copies are byte-identical and the rule came out exactly the same; anything else is a draft
again, and the build says how many. A package you write by hand has no `default_status: draft`, so its values are
taken as its author's.

If the document's SHA-256 differs from the one the recipe was written against (a new revision), every value is
built as `needs_review`, and the build report lists what moved.

Bundled recipes, all for public web pages: `jlcpcb`, `pcbway`, `oshpark`, `advancedpcb`, `eurocircuits` (mask and
legend only so far). A recipe for a document the house marks confidential, such as Summit's PG-001, maps that
document's layout, so it doesn't go in this repository either: put it in `recipes/` under your house-rules folder
(`~/.config/edaloop/house-rules/recipes/summit.yaml`), where `rules build` finds it before the bundled ones.
The examples below use a Summit selection; any built package works the same way.

`tests/test_house_rules_open.py` is the testbench for the open recipes: it fetches each house's pages, builds the
package and runs it through every consumer (DRU, KiCad DRC, validator, `rules` and `house_rules` checks, HDI
audit). It needs the network, so it runs only with `EDALOOP_FETCH_TESTS=1`, and weekly in CI (`house-rules.yml`),
where a failure most often means a house changed its page.

## What a package holds

Schema `edaloop.house-rules/1` (`src/edaloop/houserules/house-rules.schema.json`). Each rule key
(`keys.py`, about 90: `copper.outer.min_width`, `drill.mech.min`, `ring.mech.min`, `drill.laser.aspect_ratio`,
`drill.to_copper`, `silk.min_line_width`, `data.max_net_name_length`, ...) is a leaf, or varies by `tiers`,
`classes` (IPC 2/3) or `cases` (`when: {copper_oz: 1}`). A process (`@flex`) overrides the rigid rules.

Every leaf has a `status`:

| status | meaning | validator severity |
|---|---|---|
| confirmed | checked by a person against the document (`rules signoff`), or a hand-written package | error |
| draft | read by a build or ingest, not yet checked by a person | warning |
| needs_review | the source changed, or the value came from an LLM or a second-hand profile | warning |
| ambiguous | the document prints two readings (e.g. PG-001 p.5 vs p.6 microvia aspect) | warning |
| conflict | the same label printed twice with different values; the stricter kept | warning |
| class_missing | published for one IPC class only | warning |
| not_published | the house says nothing; edaloop doesn't invent one | listed as not checked |

## Using a selection

```python
from edaloop.houserules import select
rules = select("summit/advanced/class2", context={"copper_oz": 1})
rules.mm("drill.mech.min")      # in mm, whatever unit the document printed
rules.cite("drill.mech.min")    # "<document id> Rev <rev> (<date>) p.<page>, '<row label>' [<tier>]"
rules.via_geometry()        # {"through": {drill, pad, ring}, "micro": {...}} from drill + ring + aspect ratio
rules.router_constraints()  # min track, clearance, via sizes for the autorouter
rules.hdi_config()          # max_microvia_aspect, max_stacked_microvias, min_blind_drill_mm for hdi.audit_vias
```

### KiCad

```bash
edaloop rules dru summit/advanced/class2 --board B.kicad_pcb --write --project
```

writes `B.kicad_dru` (each rule named `house:<key>`, each with a `#` comment citing the page; the board's own
rules are kept below `# Board rules`) and merges the minimums into `B.kicad_pro`'s `design_settings.rules`. The
through-via hole floor is raised to thickness / aspect ratio. Keys the house doesn't publish are listed as comments
and KiCad's own default stays in force.

### Checking a board

```bash
edaloop rules validate summit/advanced/class2 B.kicad_pcb --kicad
```

measures tracks per layer, drills and rings per via type, through and microvia aspect ratio from the stackup,
hole-to-hole, drill-to-copper (other nets only), copper-to-edge, layer count, thickness, net-name length and silk
text. Copper spacing is left to KiCad: `--kicad` runs `kicad-cli pcb drc` on a copy with the house DRU and maps
each `house:` violation back to its citation.

In a project, set it in `edaloop.yaml` and the loop does the rest:

```yaml
rules:
  house: summit/advanced/class2
  house_context: {copper_oz: 1}
hdi:
  house: summit/advanced/class2     # hdi.audit_vias takes its limits (explicit hdi settings still win)
```

- `house_rules` check (verify, needs a board): the validator, findings `house:<key>` with the citation. Its
  config digest includes the package's own digest, so rebuilding from a new document makes the evidence stale.
- `rules` check: with `rules.house` set, the profile it reads is made from the house package
  (`kicad_mcp.export_profile`) instead of the rule pack's `rules/manufacture/*.yaml`. Its
  `published_capabilities` are the house's minimums; its `engineering_defaults` (what the AI router designs to)
  and "preferred" drills add edaloop's margin, `kicad_mcp.DEFAULT_MARGIN_MM`, which a project overrides with
  `rules.house_margin: {trace, clearance, drill, ring, edge}` in mm (0 routes at the limit). A limit the house
  doesn't publish is skipped, and the check says so in a `rules:limit_not_published` warning.
- `hdi` check: microvia aspect, stack depth and blind drill findings cite the house; an unpublished stack limit is a
  warning saying the default is edaloop's.

## Adding a house

1. **Ingest** a first draft from the document:
   ```bash
   edaloop rules ingest guide.pdf --id myfab --name "My Fab" --tiers Standard,Advanced \
       --section 1-7 --section flex=8-11 [--llm]
   ```
   Rows are matched to keys by label; tier columns from the table header; units from the cell, or the document's
   prevailing unit (a bare number is `needs_review`). A label printed twice in one section is a `conflict`. Rows no
   label matches are listed; `--llm` asks Claude (`claude-opus-5-5`, structured output) to map them, and those
   values are marked `needs_review` with the model named in the note. `--section` keeps a process's tables
   (flex) from colliding with the rigid ones.
2. **Review** the draft: fix values, set `status: confirmed` on what you checked.
3. **Derive** a recipe from the reviewed package and the document, and check it round-trips:
   ```bash
   edaloop rules derive myfab.yaml --source doc=guide.pdf > recipes/myfab.yaml
   edaloop rules check recipes/myfab.yaml
   edaloop rules build myfab --source doc=guide.pdf --compare myfab.yaml
   ```
4. Commit the recipe only.

`edaloop rules diff DRAFT REFERENCE` reports how a draft (or an imported profile) compares with a reviewed package.
`edaloop rules profile --import rules/manufacture/x.yaml` turns an existing kicad_mcp_rules profile into a draft
package citing that file.

## Measured on the Summit PG-001 document

- `rules build summit` from the PDF: every key placed, numeric values identical to the hand-curated package across
  three tiers, two classes and flex.
- `rules ingest` with no recipe: 60 keys, 27 of the 39 shared keys agree; the misses are open ranges read as one
  bound and lists/text, and 36 rows unmapped (headers, panel sizes, stiffeners).
- The old kicad_mcp_rules `summit_standard.yaml` profile against PG-001 standard: 2 of 10 shared keys agree; the
  drill minimum, trace width and space, drill-to-copper, copper-to-edge and layer count all differ from the
  document. Run `rules profile --import` and `rules diff` on your copy to see the figures.
