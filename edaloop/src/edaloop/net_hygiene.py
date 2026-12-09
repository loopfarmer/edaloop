"""Single-pin nets, found before a build spends ten minutes reaching KiCad's ERC.

A net with one pin connects nothing. KiCad's ERC reports it, but a generated board reaches ERC only at
the end of its build: a carrier board's supervisor had its CT pin on a net of its own, and the whole
build ran before ERC said so. The fix was to leave the pin unconnected, since the datasheet lets CT
float.

`lint_netmap` takes the net map a builder already holds ({net: ["U26.4", ...]}) and can run before any
file is written. `audit` reads a board. A one-pin net is an error unless the net is KiCad's own
`unconnected-...` name, or a zone carries the net (a mounting hole tied to a pour). When the pin's
contract says it may float, the message says to drop the net rather than add a connection.
"""
from __future__ import annotations

from collections.abc import Iterable

IGNORE_PREFIXES = ("unconnected-",)


def lint_netmap(netmap: dict[str, Iterable[str]], *, float_ok: Iterable[str] = (), ignore: Iterable[str] = (),
                ignore_prefixes: Iterable[str] = IGNORE_PREFIXES) -> list[tuple[str, str, str]]:
    """Findings for every net with fewer than two distinct pins. `float_ok` names pins ("U26.4") that may float."""
    may_float = {str(x) for x in float_ok}
    skip = {str(x) for x in ignore}
    prefixes = tuple(ignore_prefixes)
    out = []
    for net, pins in sorted(netmap.items()):
        if not net or net in skip or net.startswith(prefixes):
            continue
        distinct = sorted({str(p) for p in pins})
        if len(distinct) >= 2:
            continue
        if not distinct:
            out.append((f"net_hygiene:empty:{net}", f"net {net} has no pins at all", "warning"))
            continue
        pin = distinct[0]
        if pin in may_float:
            msg = (f"net {net} has one pin, {pin}, which its datasheet lets float: drop the net so the pin is left "
                   "unconnected, rather than adding a connection")
        else:
            msg = f"net {net} has one pin, {pin}: connect it to what it should drive or sense, or leave the pin unconnected"
        out.append((f"net_hygiene:single_pin:{net}", msg, "error"))
    return out


def board_netmap(board) -> dict[str, list[str]]:
    """{net: ["REF.PAD", ...]} from a board's numbered pads."""
    out: dict[str, list[str]] = {}
    for p in board.all_pads():
        ref, _, num = p["name"].partition(".")
        if not num or not p["net"]:
            continue
        out.setdefault(p["net"], []).append(p["name"])
    return out


def contract_float_ok(board) -> set[str]:
    """Pins the matched pin contracts say may float (roles float_ok and must_float, and nc)."""
    from . import pin_contracts
    comps, _ = pin_contracts.extract_board_components(board)
    out = set()
    for ref, info in comps.items():
        m = pin_contracts._match_contract(info["mpn"], info["value"])
        if not m:
            continue
        roles = m[1].get("roles") or {}
        for role in ("float_ok", "must_float", "nc"):
            out |= {f"{ref}.{p}" for p in roles.get(role) or ()}
    return out


def audit(board, cfg: dict | None = None) -> tuple[dict, list[tuple[str, str, str]]]:
    c = dict(cfg or {})
    netmap = board_netmap(board)
    zoned = {z["net"] for z in board.zones() if z.get("net")}
    findings = lint_netmap(netmap, float_ok=contract_float_ok(board) | set(c.get("float_ok") or ()),
                           ignore=zoned | set(c.get("ignore_nets") or ()))
    singles = [f[0].split(":", 2)[2] for f in findings if f[0].startswith("net_hygiene:single_pin:")]
    return {"nets": len(netmap), "single_pin": len(singles), "single_pin_nets": singles[:200]}, findings
