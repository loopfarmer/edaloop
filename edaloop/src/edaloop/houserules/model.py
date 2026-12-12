"""House-rules packages: load, check, and resolve one (house, tier, IPC class) selection into cited numbers.

A package is one YAML (or JSON) file per house. Its `rules` map holds one entry per key from `keys.KEYS`.
An entry is a leaf, or splits by tier, by IPC class or by case (copper weight, layer count), in any nesting:

    copper.outer.min_width:
      tiers:
        standard: {value: 0.15, unit: mm, cite: {source: cap, page: 2, label: Min trace width}}
        advanced: {value: 0.1, unit: mm, cite: {source: cap, page: 2, label: Min trace width}}

    ring.mech.min:
      tiers:
        advanced:
          classes:
            "2": {value: 0.1, unit: mm, cite: {...}}
            "3": {value: 0.15, unit: mm, cite: {...}}

    copper.outer.min_width:
      cases:
        - when: {copper_oz: 1}
          value: 0.1
          unit: mm
          cite: {...}

Every leaf cites where its number came from. A tier that doesn't list a key inherits it from the nearest
less capable tier, since the cheaper process is always buildable on the dearer one, and the resolved rule
says so. A missing IPC class is never filled from the other class: Class 3 is stricter, so a Class 2 number
read as Class 3 would pass boards it shouldn't. Such a rule resolves with status `class_missing`.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import keys as K
from . import units

SCHEMA_ID = "edaloop.house-rules/1"
SCHEMA_PATH = Path(__file__).parent / "house-rules.schema.json"
STATUSES = ("confirmed", "draft", "needs_review", "ambiguous", "conflict", "class_missing", "not_published")
_LEAF_KEYS = {"value", "low", "high", "unit", "cite", "status", "note", "qualifier", "raw"}


class RulesError(ValueError):
    pass


@dataclass
class Citation:
    source: str
    title: str = ""
    document_id: str = ""
    revision: str = ""
    date: str = ""
    page: int | str | None = None
    section: str = ""
    label: str = ""
    column: str = ""
    url: str = ""
    raw: str = ""

    def short(self) -> str:
        doc = " ".join(x for x in (self.document_id or self.title, f"Rev {self.revision}" if self.revision else "") if x)
        where = []
        if self.page not in (None, ""):
            where.append(f"p.{self.page}")
        if self.section:
            where.append(self.section)
        if self.label:
            where.append(f"'{self.label}'")
        if self.column:
            where.append(f"[{self.column}]")
        if self.url and self.page in (None, ""):
            where.append(self.url)
        date = f" ({self.date})" if self.date else ""
        return f"{doc}{date} " + ", ".join(where)


@dataclass
class ResolvedRule:
    key: str
    value: object                 # canonical: mm, ratio, percent, count, oz, bool, text, list, or (low, high)
    sense: str
    quantity: str
    raw: str
    cite: Citation
    status: str = "confirmed"
    tier: str = ""
    ipc_class: str = ""
    inherited_from: str = ""      # the tier the value came from when it isn't the selected one
    case: dict = field(default_factory=dict)
    note: str = ""
    qualifier: str = ""           # "<", ">" when the house printed an open bound

    @property
    def mm(self) -> float:
        if self.quantity != "length" or isinstance(self.value, tuple):
            raise RulesError(f"{self.key} is not a single length")
        return float(self.value)

    def citation(self) -> str:
        bits = [self.cite.short()]
        if self.inherited_from:
            bits.append(f"inherited from tier '{self.inherited_from}'")
        if self.status != "confirmed":
            bits.append(f"status: {self.status}")
        return "; ".join(bits)

    def as_dict(self) -> dict:
        v = list(self.value) if isinstance(self.value, tuple) else self.value
        return {"key": self.key, "value": v, "sense": self.sense, "quantity": self.quantity, "raw": self.raw,
                "status": self.status, "tier": self.tier, "ipc_class": self.ipc_class, "inherited_from": self.inherited_from,
                "case": self.case, "note": self.note, "qualifier": self.qualifier, "citation": self.citation()}


@dataclass
class Package:
    data: dict
    path: Path | None = None

    @property
    def id(self) -> str:
        return str(self.data["id"])

    @property
    def name(self) -> str:
        return str(self.data.get("name", self.id))

    @property
    def tier_order(self) -> list[str]:
        return [str(t) for t in self.data.get("tier_order") or list(self.data.get("tiers") or {"standard": {}})]

    @property
    def ipc_classes(self) -> list[str]:
        return [str(c) for c in self.data.get("ipc_classes") or [2]]

    @property
    def sources(self) -> dict:
        return self.data.get("sources") or {}

    def digest(self) -> str:
        return hashlib.sha256(json.dumps(self.data, sort_keys=True, default=str).encode()).hexdigest()[:16]

    def tier_name(self, tier: str | None) -> str:
        if not tier:
            return str(self.data.get("default_tier") or self.tier_order[0])
        aliases = {str(k).lower(): str(v) for k, v in (self.data.get("tier_aliases") or {}).items()}
        t = aliases.get(str(tier).lower(), str(tier))
        if t not in self.tier_order:
            raise RulesError(f"{self.id} has no tier {tier!r}; it has {', '.join(self.tier_order)}")
        return t

    def class_name(self, ipc_class) -> str:
        if ipc_class in (None, ""):
            return str(self.data.get("default_class") or self.ipc_classes[0])
        c = str(ipc_class).lower().replace("class", "").strip()
        if c not in self.ipc_classes:
            raise RulesError(f"{self.id} publishes IPC class {', '.join(self.ipc_classes)}, not {ipc_class!r}")
        return c

    def rules_for(self, process: str | None) -> dict:
        if not process or process == self.data.get("default_process", "rigid"):
            return self.data.get("rules") or {}
        procs = self.data.get("processes") or {}
        if process not in procs:
            raise RulesError(f"{self.id} has no process {process!r}; it has rigid{''.join(', ' + p for p in procs)}")
        return procs[process].get("rules") or {}

    def resolve(self, tier: str | None = None, ipc_class=None, process: str | None = None, context: dict | None = None) -> Rules:
        t = self.tier_name(tier)
        c = self.class_name(ipc_class)
        given = {k: v for k, v in (context or {}).items() if v is not None}
        assumed = {k: v for k, v in (self.data.get("default_context") or {}).items() if k not in given}
        ctx = {**assumed, **given}
        out: dict[str, ResolvedRule] = {}
        for key, spec in self.rules_for(process).items():
            rr = _resolve_entry(self, key, spec, t, c, ctx)
            if rr is not None:
                used = sorted(k for k in rr.case if k in assumed)
                if used:
                    rr.note = (rr.note + " assumed " + ", ".join(f"{k}={assumed[k]}" for k in used) + " (package default_context)").strip()
                out[key] = rr
        return Rules(self, t, c, process or str(self.data.get("default_process", "rigid")), ctx, out)


@dataclass
class Rules:
    """One resolved selection. `rules[key]` is a ResolvedRule; `mm(key)` reads a length, or the default if absent."""
    package: Package
    tier: str
    ipc_class: str
    process: str
    context: dict
    rules: dict[str, ResolvedRule]

    @property
    def selector(self) -> str:
        proc = "" if self.process == "rigid" else f"@{self.process}"
        return f"{self.package.id}/{self.tier}/class{self.ipc_class}{proc}"

    def __contains__(self, key: str) -> bool:
        return key in self.rules

    def get(self, key: str) -> ResolvedRule | None:
        return self.rules.get(key)

    def mm(self, key: str, default: float | None = None) -> float | None:
        r = self.rules.get(key)
        if r is None or r.value is None or r.quantity != "length" or isinstance(r.value, tuple):
            return default
        return float(r.value)

    def number(self, key: str, default=None):
        r = self.rules.get(key)
        if r is None or r.value is None or isinstance(r.value, (tuple, list, str, bool)):
            return default
        return r.value

    def cite(self, key: str) -> str:
        r = self.rules.get(key)
        return r.citation() if r else f"{key}: not published by {self.package.name}"

    # ---- derived views for consumers ---------------------------------------------------------------

    def via_geometry(self, *, through_drill_mm: float | None = None, micro_drill_mm: float | None = None) -> dict:
        """Smallest legal via pads for this selection: drill plus twice the ring, rounded up to 0.005 mm.

        A builder may ask for a bigger drill than the minimum; the pad then grows with it. Read the rule's note
        before taking a house's smallest microvia: Summit, for one, recommends a larger one for reliability.
        """
        def up(x):
            return round(-(-x // 0.005) * 0.005, 4)
        out = {"selector": self.selector}
        d = through_drill_mm or self.mm("drill.mech.min")
        ring = self.mm("ring.mech.min")
        if d is not None and ring is not None:
            out["through"] = {"drill": round(d, 4), "pad": up(d + 2 * ring), "ring": ring,
                              "cite": {"drill.mech.min": self.cite("drill.mech.min"), "ring.mech.min": self.cite("ring.mech.min")}}
        md = micro_drill_mm or self.mm("drill.laser.min")
        mring = self.mm("ring.laser.min")
        if md is not None and mring is not None:
            out["micro"] = {"drill": round(md, 4), "pad": up(md + 2 * mring), "ring": mring,
                            "cite": {"drill.laser.min": self.cite("drill.laser.min"), "ring.laser.min": self.cite("ring.laser.min")}}
        bb = self.mm("drill.blind_buried.min")
        if bb is not None and ring is not None:
            out["blind_buried"] = {"drill": round(bb, 4), "pad": up(bb + 2 * ring), "ring": ring}
        h2h = self.mm("drill.hole_to_hole")
        if h2h is not None:
            out["hole_to_hole"] = h2h
        return out

    def router_constraints(self) -> dict:
        """What a router needs, as one flat dict in mm, with None for anything the house doesn't publish."""
        def mx(*ks):
            vals = [self.mm(k) for k in ks if self.mm(k) is not None]
            return max(vals) if vals else None
        return {
            "selector": self.selector,
            "outer_min_width_mm": self.mm("copper.outer.min_width"),
            "outer_min_space_mm": self.mm("copper.outer.min_space"),
            "inner_min_width_mm": self.mm("copper.inner.min_width"),
            "inner_min_space_mm": self.mm("copper.inner.min_space"),
            "min_width_mm": mx("copper.outer.min_width", "copper.inner.min_width"),
            "min_space_mm": mx("copper.outer.min_space", "copper.inner.min_space"),
            "edge_clearance_mm": self.mm("copper.to_edge"),
            "hole_clearance_mm": self.mm("drill.to_copper"),
            "hole_to_hole_mm": self.mm("drill.hole_to_hole"),
            "vias": self.via_geometry(),
        }

    def hdi_config(self) -> dict:
        """The `edaloop.hdi.audit_vias` settings this selection implies: plain numbers, safe to serialise. Pass the
        selection itself to `audit_vias` as `house_rules` for the citations."""
        cfg: dict = {"house_selector": self.selector}
        if self.number("drill.laser.aspect_ratio") is not None:
            cfg["max_microvia_aspect"] = float(self.number("drill.laser.aspect_ratio"))
        if self.number("via.max_stacked_microvias") is not None:
            cfg["max_stacked_microvias"] = int(self.number("via.max_stacked_microvias"))
        if self.mm("drill.blind_buried.min") is not None:
            cfg["min_blind_drill_mm"] = self.mm("drill.blind_buried.min")
        return cfg

    def as_dict(self) -> dict:
        return {"selector": self.selector, "house": self.package.name, "package_digest": self.package.digest(),
                "context": self.context, "rules": {k: r.as_dict() for k, r in sorted(self.rules.items())}}


# --------------------------------------------------------------------------------------------- resolution

def _is_leaf(spec) -> bool:
    return isinstance(spec, dict) and ("value" in spec or "low" in spec or "high" in spec or spec.get("status") == "not_published")


def _matches(when: dict, ctx: dict) -> bool | None:
    """True or False when the context says; None when the context lacks a parameter the case needs."""
    for k, want in (when or {}).items():
        if k not in ctx or ctx[k] is None:
            return None
        have = float(ctx[k])
        if isinstance(want, (list, tuple)):
            lo, hi = (float(want[0]) if want[0] is not None else -1e18), (float(want[1]) if want[1] is not None else 1e18)
            if not (lo - 1e-9 <= have <= hi + 1e-9):
                return False
        elif abs(have - float(want)) > 1e-9:
            return False
    return True


def _leaf_value(key: K.Key, leaf: dict):
    unit = leaf.get("unit")
    if key.sense == "range" or ("low" in leaf or "high" in leaf):
        lo = units.normalise(key.quantity, leaf["low"], unit) if leaf.get("low") is not None else None
        hi = units.normalise(key.quantity, leaf["high"], unit) if leaf.get("high") is not None else None
        return (lo, hi)
    return units.normalise(key.quantity, leaf["value"], unit)


def _citation(pkg: Package, cite: dict | None) -> Citation:
    cite = dict(cite or {})
    src = pkg.sources.get(cite.get("source", ""), {})
    return Citation(source=str(cite.get("source", "")), title=str(src.get("title", "")), document_id=str(src.get("document_id", "")),
                    revision=str(src.get("revision", "")), date=str(src.get("date", "")), page=cite.get("page"),
                    section=str(cite.get("section", "")), label=str(cite.get("label", "")), column=str(cite.get("column", "")),
                    url=str(cite.get("url") or src.get("url") or ""), raw=str(cite.get("raw", "")))


def _strictest(key: K.Key, leaves: list[tuple[dict, dict]]) -> tuple[dict, dict]:
    def val(pair):
        try:
            v = _leaf_value(key, pair[1])
        except (units.UnitError, KeyError, TypeError, ValueError):
            return 0.0
        return v[0] if isinstance(v, tuple) else (v if isinstance(v, (int, float)) else 0.0)
    return (max if key.sense == "min" else min)(leaves, key=val)


def _walk(pkg: Package, key: K.Key, spec, tier: str, cls: str, ctx: dict, trail: dict):
    """The leaf this selection lands on, with how it got there, or None."""
    if spec is None:
        return None
    if _is_leaf(spec):
        return spec, trail
    if not isinstance(spec, dict):
        raise RulesError(f"{key.name}: an entry must be a mapping, not {type(spec).__name__}")
    if "tiers" in spec:
        order = pkg.tier_order
        idx = order.index(tier)
        for i in range(idx, -1, -1):          # the selected tier, then each cheaper one
            got = _walk(pkg, key, spec["tiers"].get(order[i]), tier, cls, ctx, {**trail, "tier": order[i]})
            if got is not None:
                return got
        return None
    if "classes" in spec:
        classes = {str(k): v for k, v in spec["classes"].items()}
        if cls in classes:
            return _walk(pkg, key, classes[cls], tier, cls, ctx, {**trail, "ipc_class": cls})
        return {"status": "class_missing", "note": f"class {cls} not published; published: {', '.join(classes)}"}, {**trail, "ipc_class": cls}
    if "cases" in spec:
        unknown = []
        for case in spec["cases"]:
            m = _matches(case.get("when") or {}, ctx)
            if m:
                body = {k: v for k, v in case.items() if k != "when"}
                return _walk(pkg, key, body, tier, cls, ctx, {**trail, "case": case.get("when") or {}})
            if m is None:
                unknown.append(case)
        if unknown:
            # The board's context doesn't say which case applies: take the strictest, and say so.
            leaves = []
            for case in unknown:
                body = {k: v for k, v in case.items() if k != "when"}
                got = _walk(pkg, key, body, tier, cls, ctx, {**trail, "case": case.get("when") or {}})
                if got is not None and _is_leaf(got[0]):
                    leaves.append((got[1], got[0]))
            if leaves:
                t, leaf = _strictest(key, leaves)
                return {**leaf, "note": (leaf.get("note", "") + " strictest case taken; the selection gives no "
                                         + ", ".join(sorted({k for c in unknown for k in (c.get("when") or {})}))).strip()}, t
        return None
    raise RulesError(f"{key.name}: entry has none of value/low/high, tiers, classes, cases: {sorted(spec)}")


def _resolve_entry(pkg: Package, key_name: str, spec, tier: str, cls: str, ctx: dict) -> ResolvedRule | None:
    key = K.KEYS.get(key_name) or K.Key(key_name, "text", "value", "house-specific", group=key_name.split(".")[0])
    got = _walk(pkg, key, spec, tier, cls, ctx, {})
    if got is None:
        return None
    leaf, trail = got
    status = str(leaf.get("status", pkg.data.get("default_status", "confirmed")))
    if status in ("class_missing", "not_published") and "value" not in leaf and "low" not in leaf:
        return ResolvedRule(key_name, None, key.sense, key.quantity, "", _citation(pkg, leaf.get("cite")), status,
                            trail.get("tier", tier), cls, note=str(leaf.get("note", "")))
    try:
        value = _leaf_value(key, leaf)
    except (units.UnitError, KeyError, TypeError, ValueError) as exc:
        raise RulesError(f"{pkg.id}: {key_name}: {exc}") from exc
    raw = str(leaf.get("raw") or (f"{leaf.get('value', '')} {leaf.get('unit', '')}".strip() if "value" in leaf
                                   else f"{leaf.get('low')}..{leaf.get('high')} {leaf.get('unit', '')}".strip()))
    got_tier = trail.get("tier", tier)
    return ResolvedRule(key_name, value, key.sense, key.quantity, raw, _citation(pkg, leaf.get("cite")), status,
                        tier, str(trail.get("ipc_class", cls)), got_tier if got_tier != tier else "", dict(trail.get("case") or {}),
                        str(leaf.get("note", "")), str(leaf.get("qualifier", "")))


# --------------------------------------------------------------------------------------------- loading

def search_path(extra=()) -> list[Path]:
    dirs = [Path(p).expanduser() for p in extra]
    env = os.environ.get("EDALOOP_HOUSE_RULES_PATH")
    if env:
        dirs += [Path(p).expanduser() for p in env.split(os.pathsep) if p]
    # No packages ship with edaloop: each is built by the user from their own copy of the house's document
    # (`edaloop rules build`), because the numbers in it are the house's.
    dirs += [Path("~/.config/edaloop/house-rules").expanduser()]
    return dirs


def _read(path: Path) -> dict:
    text = path.read_text()
    data = json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)
    if not isinstance(data, dict):
        raise RulesError(f"{path}: not a mapping")
    return data


def list_packages(extra=()) -> list[Package]:
    seen, out = set(), []
    for d in search_path(extra):
        if not d.is_dir():
            continue
        for f in sorted([*d.glob("*.yaml"), *d.glob("*.yml"), *d.glob("*.json")]):
            try:
                data = _read(f)
            except (RulesError, yaml.YAMLError, json.JSONDecodeError):
                continue
            if data.get("schema") != SCHEMA_ID or data.get("id") in seen:
                continue
            seen.add(data["id"])
            out.append(Package(data, f))
    return out


def load_package(name_or_path, extra=()) -> Package:
    p = Path(str(name_or_path)).expanduser()
    if p.suffix in (".yaml", ".yml", ".json") and p.is_file():
        data = _read(p)
        if data.get("schema") != SCHEMA_ID:
            raise RulesError(f"{p}: schema is {data.get('schema')!r}, expected {SCHEMA_ID}")
        return Package(data, p)
    for pkg in list_packages(extra):
        if pkg.id == str(name_or_path) or str(name_or_path) in (pkg.data.get("aliases") or []):
            return pkg
    names = ", ".join(pk.id for pk in list_packages(extra))
    raise RulesError(f"no house-rules package {name_or_path!r}; found: {names}")


def parse_selector(selector: str) -> tuple[str, str | None, str | None, str | None]:
    """`summit/advanced/class2@rigid` -> ('summit', 'advanced', '2', 'rigid'). Tier, class and process are optional."""
    s = str(selector).strip()
    process = None
    if "@" in s:
        s, process = s.rsplit("@", 1)
    parts = [x for x in s.split("/") if x]
    if not parts:
        raise RulesError("empty house-rules selector")
    house, tier, cls = parts[0], None, None
    for part in parts[1:]:
        low = part.lower()
        if low.startswith("class") or low in ("2", "3", "c2", "c3"):
            cls = low.replace("class", "").replace("c", "")
        elif tier is None:
            tier = part
        else:
            raise RulesError(f"selector {selector!r}: more than one tier")
    return house, tier, cls, process


def select(selector, context: dict | None = None, extra=()) -> Rules:
    """Resolve `house[/tier][/classN][@process]`, or a dict with those keys, or a Rules (returned as is)."""
    if isinstance(selector, Rules):
        return selector
    if isinstance(selector, dict):
        sel = dict(selector)
        pkg = load_package(sel.get("package") or sel["house"], extra)
        return pkg.resolve(sel.get("tier"), sel.get("ipc_class") or sel.get("class"), sel.get("process"),
                           {**(sel.get("context") or {}), **(context or {})})
    try:
        house, tier, cls, process = parse_selector(selector)
    except RulesError as e:
        # Say what would have been valid, when the house itself is known.
        head = str(selector).strip().split("@")[0].split("/")[0]
        try:
            pkg = load_package(head, extra) if head else None
        except RulesError:
            pkg = None
        if pkg is None:
            raise
        raise RulesError(f"{e}; {pkg.id} has tier(s) {', '.join(pkg.tier_order)} and IPC class(es) "
                         f"{', '.join(pkg.ipc_classes)}, as {pkg.id}/<tier>/class<N>[@process]") from e
    return load_package(house, extra).resolve(tier, cls, process, context)


# --------------------------------------------------------------------------------------------- checking

def check_package(data: dict, *, require_citations: bool = True) -> list[str]:
    """Every problem with a package, as plain sentences. Empty means it loads, its units parse and every value is cited."""
    problems: list[str] = []
    try:
        import jsonschema
        schema = json.loads(SCHEMA_PATH.read_text())
        for err in sorted(jsonschema.Draft202012Validator(schema).iter_errors(data), key=lambda e: list(e.path)):
            problems.append(f"schema: {'/'.join(str(p) for p in err.path)}: {err.message}")
    except ImportError:
        if data.get("schema") != SCHEMA_ID:
            problems.append(f"schema: expected {SCHEMA_ID}")
    pkg = Package(data)
    sources = set(pkg.sources)

    def leaf_check(key_name: str, path: str, leaf: dict):
        key = K.KEYS.get(key_name)
        if key is None and not key_name.startswith("x-"):
            problems.append(f"{path}: unknown key (custom keys start with x-)")
            return
        unknown = set(leaf) - _LEAF_KEYS
        if unknown:
            problems.append(f"{path}: unknown fields {sorted(unknown)}")
        cite = leaf.get("cite")
        if require_citations:
            if not cite or not cite.get("source"):
                problems.append(f"{path}: no citation")
            elif cite["source"] not in sources:
                problems.append(f"{path}: cites source {cite['source']!r}, which `sources` doesn't list")
            elif cite.get("page") in (None, "") and not cite.get("url") and not pkg.sources[cite["source"]].get("url") and not cite.get("section"):
                problems.append(f"{path}: citation gives no page, section or URL")
        if leaf.get("status") not in (None, *STATUSES):
            problems.append(f"{path}: status {leaf.get('status')!r} is not one of {', '.join(STATUSES)}")
        if key is not None and leaf.get("status") != "not_published":
            try:
                _leaf_value(key, leaf)
            except (units.UnitError, KeyError, TypeError, ValueError) as exc:
                problems.append(f"{path}: {exc}")

    def walk(key_name: str, path: str, spec):
        if _is_leaf(spec):
            leaf_check(key_name, path, spec)
            return
        if not isinstance(spec, dict):
            problems.append(f"{path}: not a mapping")
            return
        if "tiers" in spec:
            for t, sub in spec["tiers"].items():
                if str(t) not in pkg.tier_order:
                    problems.append(f"{path}/tiers/{t}: not in tier_order")
                walk(key_name, f"{path}/tiers/{t}", sub)
        elif "classes" in spec:
            for c, sub in spec["classes"].items():
                if str(c) not in pkg.ipc_classes:
                    problems.append(f"{path}/classes/{c}: not in ipc_classes")
                walk(key_name, f"{path}/classes/{c}", sub)
        elif "cases" in spec:
            for i, case in enumerate(spec["cases"]):
                walk(key_name, f"{path}/cases/{i}", {k: v for k, v in case.items() if k != "when"})
        else:
            problems.append(f"{path}: no value, tiers, classes or cases")

    for key_name, spec in (data.get("rules") or {}).items():
        walk(key_name, f"rules/{key_name}", spec)
    for proc, body in (data.get("processes") or {}).items():
        for key_name, spec in (body.get("rules") or {}).items():
            walk(key_name, f"processes/{proc}/rules/{key_name}", spec)
    return problems


def coverage(pkg: Package, tier=None, ipc_class=None) -> dict:
    """How much of the vocabulary a selection fills, by group, for the docs and `edaloop rules show`."""
    r = pkg.resolve(tier, ipc_class)
    by_group: dict[str, list[int]] = {}
    for k in K.KEYS.values():
        g = by_group.setdefault(k.group, [0, 0])
        g[1] += 1
        if k.name in r.rules and r.rules[k.name].value is not None:
            g[0] += 1
    return {g: {"filled": a, "of": b} for g, (a, b) in sorted(by_group.items())}
