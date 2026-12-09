"""Structured datasheet ingestion (`Datasheets.md`), KiCad `.kicad_dbl` database libraries,
and KiCAD-Prism / KiCad HTTP Remote Symbol Provider adapters with source-page provenance.
"""
from __future__ import annotations

import json
import re
import sqlite3
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_PAGE_RE = re.compile(r"(?:p\.?\s*|page\s*|#page=)(\d+)", re.I)
_NUM_RE = re.compile(r"[-+]?\d+(?:\.\d+)?")
_STATUS_NORM = {
    "active": "active",
    "released": "active",
    "production": "active",
    "approved": "active",
    "nrnd": "nrnd",
    "not recommended for new designs": "nrnd",
    "draft": "unreleased",
    "unreleased": "unreleased",
    "preview": "unreleased",
    "eol": "eol",
    "end of life": "eol",
    "obsolete": "obsolete",
    "discontinued": "obsolete",
}


@dataclass
class DatasheetSpec:
    mpn: str
    manufacturer: str = ""
    description: str = ""
    pins: dict[str, dict[str, str]] = field(default_factory=dict)
    abs_max: dict[str, float] = field(default_factory=dict)
    max_current_a: float | None = None
    r_th_ja_c_per_w: float | None = None
    height_mm: float | None = None
    lifecycle: str = "active"
    access: str = "public"   # public | registration | nda | held (NDA signed, sheet in hand) | unavailable
    revision: str = ""
    provenance: dict[str, str] = field(default_factory=dict)
    source: str = ""


_ACCESS_NORM = {
    "public": "public", "open": "public", "yes": "public", "available": "public",
    "registration": "registration", "login": "registration", "account": "registration", "myti": "registration",
    "nda": "nda", "under nda": "nda", "confidential": "nda", "restricted": "nda", "secure": "nda",
    "none": "unavailable", "unavailable": "unavailable", "no": "unavailable", "missing": "unavailable",
    "held": "held", "nda signed": "held", "nda_signed": "held", "nda held": "held", "under nda, signed": "held",
}

# Parts whose full datasheet a design team found it couldn't read without an NDA. A catalog's or
# Datasheets.md's own `access` overrides an entry here, either way.
KNOWN_ACCESS: list[tuple[str, str, str]] = [
    (r"^AQC1\d\d", "nda", "Marvell AQtion 10GBASE-T PHYs: the full datasheet and register map are released under NDA "
                          "(found in a carrier board review, Dec 2026)"),
]


def normalize_access(raw: Any) -> str:
    txt = str(raw or "").strip().lower()
    if not txt:
        return ""
    return _ACCESS_NORM.get(txt, "nda" if "nda" in txt else txt)


def _normalize_lifecycle(raw: str | None) -> str:
    txt = str(raw or "").strip().lower()
    if not txt:
        return "active"
    return _STATUS_NORM.get(txt, txt)


def _extract_provenance(text: str, source: str) -> str:
    m = _PAGE_RE.search(text or "")
    if m and source:
        return f"{source}#page={m.group(1)}"
    if m:
        return f"#page={m.group(1)}"
    return source or "inline"


def _float_val(raw: Any) -> float | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    m = _NUM_RE.search(str(raw or ""))
    return float(m.group(0)) if m else None


def _parse_markdown_tables(body: str) -> list[list[dict[str, str]]]:
    """Parse GFM pipe-tables from Markdown into lists of row dicts."""
    tables: list[list[dict[str, str]]] = []
    lines = body.splitlines()
    i = 0
    while i < len(lines):
        if "|" in lines[i] and i + 1 < len(lines) and re.match(r"^\s*\|?\s*[-:]+", lines[i + 1]):
            headers = [h.strip().lower() for h in lines[i].strip().strip("|").split("|")]
            i += 2
            rows: list[dict[str, str]] = []
            while i < len(lines) and "|" in lines[i] and not lines[i].lstrip().startswith("#"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                if len(cells) >= 2:
                    rows.append({headers[k]: cells[k] for k in range(min(len(headers), len(cells)))})
                i += 1
            if rows:
                tables.append(rows)
            continue
        i += 1
    return tables


def parse_datasheets_md(text: str, source: str = "") -> DatasheetSpec:
    """Parse a `Datasheets.md` document (YAML frontmatter + Markdown tables) with page provenance."""
    meta: dict[str, Any] = {}
    body = text
    if text.lstrip().startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            try:
                loaded = yaml.safe_load(parts[1]) or {}
                if isinstance(loaded, dict):
                    meta = loaded
            except yaml.YAMLError:
                meta = {}
            body = parts[2]

    src_uri = str(meta.get("source") or meta.get("datasheet") or source or "datasheets.md")
    mpn = str(meta.get("mpn") or meta.get("part") or Path(source).stem or "UNKNOWN")
    spec = DatasheetSpec(
        mpn=mpn,
        manufacturer=str(meta.get("manufacturer") or ""),
        description=str(meta.get("description") or ""),
        lifecycle=_normalize_lifecycle(meta.get("lifecycle") or meta.get("status")),
        access=normalize_access(meta.get("access") or meta.get("datasheet_access")) or "public",
        revision=str(meta.get("revision") or meta.get("rev") or ""),
        source=src_uri,
    )

    if isinstance(meta.get("provenance"), dict):
        spec.provenance.update({str(k): str(v) for k, v in meta["provenance"].items()})

    for k_src, attr in (
        ("max_current_a", "max_current_a"),
        ("i_max_a", "max_current_a"),
        ("r_th_ja_c_per_w", "r_th_ja_c_per_w"),
        ("rth_ja", "r_th_ja_c_per_w"),
        ("height_mm", "height_mm"),
        ("max_height_mm", "height_mm"),
    ):
        if k_src in meta:
            v = _float_val(meta[k_src])
            if v is not None:
                setattr(spec, attr, v)
                spec.provenance.setdefault(attr, src_uri)

    for tbl in _parse_markdown_tables(body):
        for row in tbl:
            param = row.get("parameter") or row.get("symbol") or row.get("name") or ""
            val = row.get("value") or row.get("max") or row.get("typ") or ""
            prov_src = row.get("source") or row.get("page") or ""
            prov = _extract_provenance(prov_src, src_uri)

            pin_num = row.get("pin") or row.get("pad") or row.get("number")
            pin_role = row.get("role") or row.get("type") or row.get("function") or ""
            if pin_num and (pin_role or "pin_name" in row or "name" in row):
                spec.pins[str(pin_num)] = {
                    "name": row.get("name") or row.get("pin_name") or str(pin_num),
                    "role": pin_role.lower(),
                    "provenance": prov,
                }
                continue

            pl = param.lower()
            num = _float_val(val)
            if num is None:
                continue
            if any(tok in pl for tok in ("i_max", "max current", "imax", "output current")):
                spec.max_current_a = num
                spec.provenance["max_current_a"] = prov
            elif any(tok in pl for tok in ("r_thja", "rthja", "theta_ja", "thermal resistance")):
                spec.r_th_ja_c_per_w = num
                spec.provenance["r_th_ja_c_per_w"] = prov
            elif any(tok in pl for tok in ("height", "package height", "thickness")):
                spec.height_mm = num
                spec.provenance["height_mm"] = prov
            elif param:
                spec.abs_max[param] = num
                spec.provenance[f"abs_max.{param}"] = prov
    return spec


def load_datasheet_specs(paths_or_dir: Path | list[Path | str] | str) -> dict[str, DatasheetSpec]:
    """Load `.md` / `.yaml` / `.json` datasheet specifications indexed by MPN."""
    if isinstance(paths_or_dir, (str, Path)):
        p = Path(paths_or_dir)
        files = sorted(p.rglob("*")) if p.is_dir() else ([p] if p.exists() else [])
    else:
        files = []
        for item in paths_or_dir:
            ip = Path(item)
            if ip.is_dir():
                files.extend(sorted(ip.rglob("*")))
            elif ip.exists():
                files.append(ip)

    specs: dict[str, DatasheetSpec] = {}
    for f in files:
        if not f.is_file():
            continue
        suf = f.suffix.lower()
        if suf == ".md":
            spec = parse_datasheets_md(f.read_text(errors="replace"), str(f.name))
            specs[spec.mpn] = spec
        elif suf in (".yaml", ".yml", ".json"):
            data = yaml.safe_load(f.read_text(errors="replace")) or {}
            items = data.values() if isinstance(data, dict) and "mpn" not in data else [data]
            for entry in items:
                if not isinstance(entry, dict) or not entry.get("mpn"):
                    continue
                spec = DatasheetSpec(
                    mpn=str(entry["mpn"]),
                    manufacturer=str(entry.get("manufacturer") or ""),
                    description=str(entry.get("description") or ""),
                    pins={str(k): dict(v) for k, v in (entry.get("pins") or {}).items()},
                    max_current_a=_float_val(entry.get("max_current_a")),
                    r_th_ja_c_per_w=_float_val(entry.get("r_th_ja_c_per_w")),
                    height_mm=_float_val(entry.get("height_mm")),
                    lifecycle=_normalize_lifecycle(entry.get("lifecycle")),
                    access=normalize_access(entry.get("access") or entry.get("datasheet_access")) or "public",
                    revision=str(entry.get("revision") or ""),
                    provenance={str(k): str(v) for k, v in (entry.get("provenance") or {}).items()},
                    source=str(entry.get("source") or f.name),
                )
                specs[spec.mpn] = spec
    return specs


def fetch_datasheets_md(mpn: str, base_url: str = "https://datasheets.md") -> DatasheetSpec:
    """Fetch a structured datasheet record from a `Datasheets.md` endpoint (explicitly caller-invoked)."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", mpn.strip())
    url = f"{base_url.rstrip('/')}/api/v1/parts/{slug}.md"
    req = urllib.request.Request(url, headers={"User-Agent": "edaloop"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return parse_datasheets_md(r.read().decode("utf-8", errors="replace"), source=url)


def to_pin_contract(spec: DatasheetSpec) -> dict[str, Any]:
    """Convert a `DatasheetSpec` into the contract schema used by `pin_contracts.py`."""
    roles: dict[str, list[str]] = {}
    rf_ports: list[str] = []
    for pnum, info in spec.pins.items():
        role = str(info.get("role") or info.get("name") or "").lower()
        if not role:
            continue
        if role in ("nc", "no_connect", "no connect", "dnf"):
            roles.setdefault("nc", []).append(pnum)
        elif role in ("gnd", "ground", "ep", "exposed_pad"):
            roles.setdefault("gnd", []).append(pnum)
        elif role in ("rf_in", "rf_out", "rf_pri", "rf_sec", "rf"):
            roles.setdefault(role, []).append(pnum)
            rf_ports.append(pnum)
        else:
            roles.setdefault(role, []).append(pnum)
    contract: dict[str, Any] = {
        "name": spec.description or f"{spec.manufacturer} {spec.mpn}".strip(),
        "roles": roles,
        "provenance": spec.provenance or {"spec": spec.source},
    }
    if spec.pins:
        contract["expected_pads"] = len(spec.pins)
    if rf_ports:
        contract["rf_ports"] = sorted(set(rf_ports))
    return contract


def load_kicad_dbl(dbl_path: Path) -> list[dict[str, Any]]:
    """Load components from a KiCad `.kicad_dbl` database library (SQLite or JSON catalog)."""
    p = Path(dbl_path)
    if not p.exists():
        return []
    cfg = json.loads(p.read_text(errors="replace"))
    src = cfg.get("source") or {}
    dsn = str(src.get("connection_string") or src.get("sqlite_path") or src.get("path") or "")
    rows: list[dict[str, Any]] = []

    db_file: Path | None = None
    m = re.search(r"(?:Data Source|Database)=([^;]+)", dsn, re.I)
    if m:
        db_file = (p.parent / m.group(1)).resolve()
    elif dsn.endswith((".sqlite", ".db", ".sqlite3")):
        db_file = (p.parent / dsn).resolve()

    if db_file and db_file.exists():
        con = sqlite3.connect(str(db_file))
        con.row_factory = sqlite3.Row
        try:
            for lib in cfg.get("libraries") or []:
                table = str(lib.get("table") or "")
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
                    continue
                cur = con.execute(f'SELECT * FROM "{table}"')
                for rec in cur.fetchall():
                    d = dict(rec)
                    d["_library"] = lib.get("name") or table
                    d["lifecycle"] = _normalize_lifecycle(
                        d.get("Lifecycle") or d.get("lifecycle") or d.get("Status") or d.get("status")
                    )
                    rows.append(d)
        finally:
            con.close()
        return rows

    json_file = src.get("json_path")
    if json_file:
        jp = p.parent / str(json_file)
        if jp.exists():
            data = json.loads(jp.read_text(errors="replace"))
            for item in (data if isinstance(data, list) else data.get("parts") or []):
                if isinstance(item, dict):
                    item["lifecycle"] = _normalize_lifecycle(
                        item.get("lifecycle") or item.get("Lifecycle") or item.get("status")
                    )
                    rows.append(item)
    return rows


def parse_prism_catalog_payload(payload: dict | list) -> list[dict[str, Any]]:
    """Parse KiCAD-Prism / KiCad HTTP Library v1 JSON payloads with immutable revisions & lifecycle."""
    items = payload if isinstance(payload, list) else (
        payload.get("parts") or payload.get("items") or payload.get("components") or []
    )
    out: list[dict[str, Any]] = []
    for raw in items:
        if not isinstance(raw, dict):
            continue
        fields = raw.get("fields") or {}
        mpn = (
            raw.get("mpn")
            or raw.get("part_number")
            or (fields.get("MPN", {}).get("value") if isinstance(fields.get("MPN"), dict) else fields.get("MPN"))
            or raw.get("name")
            or ""
        )
        lifecycle_raw = (
            raw.get("lifecycle")
            or raw.get("status")
            or (fields.get("Lifecycle", {}).get("value") if isinstance(fields.get("Lifecycle"), dict) else fields.get("Lifecycle"))
        )
        out.append({
            "id": raw.get("id") or mpn,
            "mpn": str(mpn),
            "revision": str(raw.get("revision") or raw.get("version") or ""),
            "lifecycle": _normalize_lifecycle(lifecycle_raw),
            "symbolIdStr": raw.get("symbolIdStr") or "",
            "footprint": raw.get("footprint") or (fields.get("Footprint", {}).get("value") if isinstance(fields.get("Footprint"), dict) else ""),
            "datasheet": raw.get("datasheet") or (fields.get("Datasheet", {}).get("value") if isinstance(fields.get("Datasheet"), dict) else ""),
            "height_mm": _float_val(raw.get("height_mm") or fields.get("Height")),
            "max_current_a": _float_val(raw.get("max_current_a") or fields.get("MaxCurrent")),
            "r_th_ja_c_per_w": _float_val(raw.get("r_th_ja_c_per_w") or fields.get("RthJA")),
        })
    return out


def fetch_prism_remote_library(base_url: str, token: str | None = None) -> list[dict[str, Any]]:
    """Fetch components from a KiCAD-Prism HTTP Remote Symbol Provider endpoint."""
    headers = {"User-Agent": "edaloop", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    base = base_url.rstrip("/")

    def _get(url: str) -> Any:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))

    cats = _get(f"{base}/v1/categories.json")
    if isinstance(cats, dict) and ("parts" in cats or "items" in cats):
        return parse_prism_catalog_payload(cats)
    cat_list = cats if isinstance(cats, list) else cats.get("categories") or []
    all_parts: list[dict[str, Any]] = []
    for c in cat_list:
        cid = c.get("id") if isinstance(c, dict) else c
        if cid is None:
            continue
        all_parts.extend(parse_prism_catalog_payload(_get(f"{base}/v1/parts/category/{cid}.json")))
    return all_parts


def audit_part_lifecycle(
    parts: list[dict[str, Any]],
    *,
    catalog: list[dict[str, Any]] | None = None,
    datasheet_specs: dict[str, DatasheetSpec] | None = None,
    require_released: bool = False,
    access_cfg: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    """Verify component lifecycle states (Active / NRND / EOL / Obsolete / Unreleased) and datasheet access.

    Access is the question a review asked too late about a 10GBASE-T PHY: can this team read the part's full
    datasheet? `nda` is an error by default (`nda_severity`), `unavailable` a warning, `registration` a warning
    only when `flag_registration` is set. With `require_datasheet`, a part with no datasheet on record at all
    (no URL in the board's Datasheet field, the catalog, or a Datasheets.md) is a warning.
    """
    by_mpn: dict[str, dict[str, Any]] = {}
    for row in catalog or ():
        mpn = str(row.get("mpn") or row.get("MPN") or "").strip()
        if mpn:
            by_mpn[mpn.upper()] = row
    for mpn, spec in (datasheet_specs or {}).items():
        by_mpn.setdefault(mpn.upper(), {
            "mpn": mpn,
            "lifecycle": spec.lifecycle,
            "revision": spec.revision,
            "provenance": spec.source,
        })

    findings: list[tuple[str, str, str]] = []
    counts = {"active": 0, "nrnd": 0, "eol": 0, "obsolete": 0, "unreleased": 0, "unknown": 0}
    matched = 0
    for part in parts:
        ref = str(part.get("ref") or "?")
        mpn = str(part.get("mpn") or part.get("MPN") or part.get("value") or "").strip()
        row = by_mpn.get(mpn.upper())
        if row is None:
            counts["unknown"] += 1
            if require_released:
                findings.append((f"part_lifecycle:{ref}", f"{ref} ({mpn}): missing from governed library catalog", "error"))
            continue
        matched += 1
        st = _normalize_lifecycle(row.get("lifecycle"))
        counts[st if st in counts else "unknown"] += 1
        if st in ("eol", "obsolete"):
            findings.append((f"part_lifecycle:{ref}", f"{ref} ({mpn}) is marked {st.upper()}", "error"))
        elif st == "nrnd":
            findings.append((f"part_lifecycle:{ref}", f"{ref} ({mpn}) is NRND (Not Recommended for New Designs)", "warning"))
        elif st == "unreleased" and require_released:
            findings.append((f"part_lifecycle:{ref}", f"{ref} ({mpn}) is unreleased/draft", "error"))

    ac = dict(access_cfg or {})
    access_counts = {"public": 0, "registration": 0, "nda": 0, "held": 0, "unavailable": 0, "unknown": 0}
    by_mpn_refs: dict[str, list[str]] = {}
    for part in parts:
        mpn = str(part.get("mpn") or part.get("MPN") or part.get("value") or "").strip()
        if mpn:
            by_mpn_refs.setdefault(mpn, []).append(str(part.get("ref") or "?"))
    no_sheet: list[str] = []
    for mpn, refs in sorted(by_mpn_refs.items()):
        row = by_mpn.get(mpn.upper()) or {}
        spec = (datasheet_specs or {}).get(mpn)
        access = normalize_access(row.get("access") or row.get("Access") or row.get("datasheet_access")
                                  or row.get("Datasheet Access"))
        if not access and spec is not None:
            access = spec.access
        why = ""
        if not access:
            hit = next(((a, w) for pat, a, w in KNOWN_ACCESS if re.search(pat, mpn, re.I)), None)
            if hit:
                access, why = hit
        access = access or "unknown"
        access_counts[access if access in access_counts else "unknown"] += 1
        who = ", ".join(refs)
        if access == "nda":
            findings.append((f"part_lifecycle:access:{mpn}",
                             f"{who} ({mpn}): the full datasheet is under NDA, so nobody without it can check the pinout, "
                             f"straps or layout rules this board relies on.{' ' + why if why else ''}",
                             str(ac.get("nda_severity", "error"))))
        elif access == "unavailable":
            findings.append((f"part_lifecycle:access:{mpn}", f"{who} ({mpn}): no datasheet can be obtained", "warning"))
        elif access == "registration" and ac.get("flag_registration"):
            findings.append((f"part_lifecycle:access:{mpn}", f"{who} ({mpn}): the datasheet needs a vendor login", "warning"))
        if ac.get("require_datasheet"):
            url = next((str(p.get("datasheet") or "") for p in parts if str(p.get("mpn") or p.get("value") or "").strip() == mpn), "")
            has = (url not in ("", "~") or spec is not None or bool(row.get("datasheet") or row.get("Datasheet")))
            if not has and not re.match(r"^(?:[RCL]\d|TP\d|J\d|H\d|MH\d|FID)", refs[0]):
                no_sheet.append(mpn)
                findings.append((f"part_lifecycle:no_datasheet:{mpn}", f"{who} ({mpn}): no datasheet on record", "warning"))
    return {"checked": len(parts), "matched": matched, "by_status": counts, "by_access": access_counts,
            "no_datasheet": no_sheet}, findings
