"""Older and foreign formats for a finished board, for tools that can't read KiCad 10's files. These aren't fabrication files, and the gate doesn't hold them back."""
from __future__ import annotations

import re
from pathlib import Path

from . import export_kicad6, toolchain
from .project import Project

FORMATS = ("kicad6", "eagle")
EAGLE = Path(__file__).with_name("export_eagle.py")

_PROTEL_RE = re.compile(r"\.g\d+$", re.IGNORECASE)
_GERBER_SUFFIXES = frozenset({
    ".gbr", ".gbrjob", ".drl", ".xln",
    ".gtl", ".gbl", ".gts", ".gbs", ".gto", ".gbo", ".gtp", ".gbp",
})


def clean_gerber_dir(gerber_dir: Path) -> list[Path]:
    """Remove stale KiCad and Protel-named Gerber/drill files while preserving non-fab files."""
    if not gerber_dir.exists():
        return []
    removed: list[Path] = []
    for entry in sorted(gerber_dir.iterdir()):
        if not entry.is_file():
            continue
        suf = entry.suffix.lower()
        if suf in _GERBER_SUFFIXES or suf.startswith(".gm") or _PROTEL_RE.search(suf):
            entry.unlink()
            removed.append(entry)
    return removed


def run(p: Project, formats: list[str] | None = None, out: Path | None = None) -> dict:
    """Write each format into its own folder, read it back, and report. A format that fails its read-back says so, and its files aren't to be trusted."""
    root = out or p.root / "export"
    paths = toolchain.paths()
    result: dict = {"folder": str(root), "formats": {}}
    for name in formats or FORMATS:
        dst = root / name
        if name == "kicad6":
            if not p.schematic:
                result["formats"][name] = {"ok": False, "problems": ["the project names no schematic, and this format converts one"]}
                continue
            done = export_kicad6.export(str(p.root), str(p.board), str(p.schematic), str(dst), cli=paths["kicad_cli"])
            result["formats"][name] = {"ok": not done["problems"], **done}
        elif name == "eagle":
            # Under KiCad's Python with pcbnew on KiCad 10; under edaloop's own on KiCad 11, where export_eagle.py reads the
            # board through boardread.py instead.
            python = paths["kicad_python"] if toolchain.kicad_backend() == "swig" else paths["ipc_python"]
            cmd = [python, EAGLE, p.board, p.board.stem, dst, paths["kicad_cli"]]
            if p.schematic:
                cmd.append(p.schematic)
            r = toolchain.run(cmd, timeout=1800)
            dst.mkdir(parents=True, exist_ok=True)
            (dst / "export_report.txt").write_text(r.stdout)      # KiCad's bindings print debug noise to stderr, which only matters on a crash
            failed = [x.split("FAILED: ", 1)[1] for x in r.stdout.splitlines() if "FAILED: " in x]
            ok = r.returncode == 0 and any(x.strip() == "OK" for x in r.stdout.splitlines())
            result["formats"][name] = {"ok": ok, "problems": failed or ([] if ok else [(r.stdout + r.stderr).strip()[-300:]]), "report": "export_report.txt"}
        else:
            raise ValueError(f"no such format: {name}. There are {list(FORMATS)}")
    result["ok"] = all(x["ok"] for x in result["formats"].values())
    return result
