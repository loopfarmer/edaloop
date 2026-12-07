"""Pure-Python / NumPy symbolic & frequency-domain linear circuit MNA analyzer (`SLiCAP`-style).

Constructs Modified Nodal Analysis (MNA) matrices ``(G + sC) x = B u`` for passive RLC
networks and voltage-controlled voltage sources (VCVS / op-amp approximations) to compute:
- exact DC gain,
- finite poles and zeros via generalized eigenvalue decomposition,
- stability margin (all finite poles in LHP),
- -3 dB bandwidth, and
- closed-form human-readable rational transfer function ``H(s)``.
Uses ``sympy`` when available, with a zero-dependency NumPy/SciPy fallback in CI.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
from scipy import linalg

try:  # optional enhancement; never required in CI
    import sympy as _sp  # type: ignore
except ImportError:  # pragma: no cover
    _sp = None


@dataclass
class LinearElement:
    kind: str                 # "R" | "C" | "L" | "VCVS"
    name: str
    nodes: tuple[str, ...]    # (n1, n2) for R/C/L; (nout+, nout-, nctrl+, nctrl-) for VCVS
    value: float


def _norm_node(name: str, ground: set[str] | None = None) -> str:
    g = ground or {"0", "GND", "GROUND", "AGND", "PGND", "DGND"}
    return "0" if str(name).strip().upper() in g else str(name).strip()


def build_mna_matrices(
    elements: list[LinearElement],
    input_node: str,
    *,
    input_ref: str = "0",
) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict[str, int]]:
    """Build real MNA matrices ``(G, C, b)`` with voltage excitation at `(input_node, input_ref)`."""
    node_set: set[str] = set()
    extra_vars = ["I_vin"]
    for el in elements:
        for nd in el.nodes:
            n = _norm_node(nd)
            if n != "0":
                node_set.add(n)
        k = el.kind.upper()
        if k == "L":
            extra_vars.append(f"I_{el.name}")
        elif k in ("VCVS", "E"):
            extra_vars.append(f"I_{el.name}")

    in_p = _norm_node(input_node)
    in_n = _norm_node(input_ref)
    for n in (in_p, in_n):
        if n != "0":
            node_set.add(n)

    ordered_nodes = sorted(node_set)
    idx: dict[str, int] = {n: i for i, n in enumerate(ordered_nodes)}
    n_nodes = len(ordered_nodes)
    dim = n_nodes + len(extra_vars)
    var_idx = {v: n_nodes + i for i, v in enumerate(extra_vars)}

    G = np.zeros((dim, dim), dtype=float)
    C = np.zeros((dim, dim), dtype=float)
    b = np.zeros(dim, dtype=float)

    # Independent unit voltage source on input_node .. input_ref
    vin_row = var_idx["I_vin"]
    if in_p in idx:
        pi = idx[in_p]
        G[pi, vin_row] += 1.0
        G[vin_row, pi] += 1.0
    if in_n in idx:
        ni = idx[in_n]
        G[ni, vin_row] -= 1.0
        G[vin_row, ni] -= 1.0
    b[vin_row] = 1.0

    for el in elements:
        k = el.kind.upper()
        nodes = [_norm_node(x) for x in el.nodes]
        if k == "R":
            if el.value <= 0:
                raise ValueError(f"resistor {el.name} must have positive resistance")
            gval = 1.0 / float(el.value)
            a, bnd = nodes[0], nodes[1]
            if a in idx:
                G[idx[a], idx[a]] += gval
            if bnd in idx:
                G[idx[bnd], idx[bnd]] += gval
            if a in idx and bnd in idx:
                G[idx[a], idx[bnd]] -= gval
                G[idx[bnd], idx[a]] -= gval
        elif k == "C":
            cval = float(el.value)
            a, bnd = nodes[0], nodes[1]
            if a in idx:
                C[idx[a], idx[a]] += cval
            if bnd in idx:
                C[idx[bnd], idx[bnd]] += cval
            if a in idx and bnd in idx:
                C[idx[a], idx[bnd]] -= cval
                C[idx[bnd], idx[a]] -= cval
        elif k == "L":
            erow = var_idx[f"I_{el.name}"]
            a, bnd = nodes[0], nodes[1]
            if a in idx:
                G[idx[a], erow] += 1.0
                G[erow, idx[a]] += 1.0
            if bnd in idx:
                G[idx[bnd], erow] -= 1.0
                G[erow, idx[bnd]] -= 1.0
            C[erow, erow] -= float(el.value)
        elif k in ("VCVS", "E"):
            erow = var_idx[f"I_{el.name}"]
            op, on, cp, cn = nodes[0], nodes[1], nodes[2], nodes[3]
            gain = float(el.value)
            if op in idx:
                G[idx[op], erow] += 1.0
                G[erow, idx[op]] += 1.0
            if on in idx:
                G[idx[on], erow] -= 1.0
                G[erow, idx[on]] -= 1.0
            if cp in idx:
                G[erow, idx[cp]] -= gain
            if cn in idx:
                G[erow, idx[cn]] += gain
        else:
            raise ValueError(f"unsupported linear element kind: {el.kind!r}")

    return G, C, b, idx


def _finite_eigenvalues(A: np.ndarray, B: np.ndarray, tol: float = 1e9) -> np.ndarray:
    """Finite eigenvalues of ``(A + s B) x = 0``, i.e. ``A x = (-s) B x`` -> ``s = -lambda``."""
    vals = linalg.eigvals(A, -B)
    finite = [v for v in vals if np.isfinite(v) and abs(v) < tol]
    return np.asarray(finite, dtype=complex)


def _format_poly(roots: np.ndarray, gain: float) -> str:
    if len(roots) == 0:
        return f"{gain:.4g}"
    coeffs = np.poly(roots).real
    terms = []
    deg = len(coeffs) - 1
    for i, c in enumerate(coeffs):
        if abs(c) < 1e-18:
            continue
        p = deg - i
        if p == 0:
            terms.append(f"{c:.4g}")
        elif p == 1:
            terms.append(f"{c:.4g}*s")
        else:
            terms.append(f"{c:.4g}*s^{p}")
    return f"{gain:.4g}*(" + " + ".join(terms) + ")"


def analyze_transfer_function(
    elements: list[LinearElement],
    input_node: str,
    output_node: str,
    *,
    input_ref: str = "0",
    output_ref: str = "0",
    f_min_hz: float = 1.0,
    f_max_hz: float = 1e9,
    n_freqs: int = 240,
) -> dict[str, Any]:
    """Compute DC gain, finite poles/zeros, LHP stability, -3 dB bandwidth, and rational H(s)."""
    G, C, b, idx = build_mna_matrices(elements, input_node, input_ref=input_ref)
    c_out = np.zeros(G.shape[0], dtype=float)
    on_p, on_n = _norm_node(output_node), _norm_node(output_ref)
    if on_p in idx:
        c_out[idx[on_p]] += 1.0
    if on_n in idx:
        c_out[idx[on_n]] -= 1.0

    # DC solve (s = 0)
    try:
        dc_x = np.linalg.solve(G, b)
        dc_gain = float(c_out @ dc_x)
    except np.linalg.LinAlgError:
        dc_gain = float("nan")

    poles = _finite_eigenvalues(G, C)
    # Zeros from Rosenbrock system matrix [[G + sC, b], [-c_out^T, 0]]
    dim = G.shape[0]
    G_ros = np.zeros((dim + 1, dim + 1), dtype=float)
    C_ros = np.zeros((dim + 1, dim + 1), dtype=float)
    G_ros[:dim, :dim] = G
    G_ros[:dim, dim] = -b
    G_ros[dim, :dim] = c_out
    C_ros[:dim, :dim] = C
    zeros = _finite_eigenvalues(G_ros, C_ros)

    # Frequency sweep for -3 dB bandwidth and gain/phase profile
    freqs = np.logspace(np.log10(max(f_min_hz, 1e-3)), np.log10(max(f_max_hz, 1.0)), n_freqs)
    mag_db = np.empty(n_freqs, dtype=float)
    phase_deg = np.empty(n_freqs, dtype=float)
    for k, f in enumerate(freqs):
        s = 1j * 2.0 * np.pi * f
        try:
            x = np.linalg.solve(G + s * C, b)
            h = complex(c_out @ x)
            mag_db[k] = 20.0 * np.log10(max(abs(h), 1e-18))
            phase_deg[k] = float(np.degrees(np.angle(h)))
        except np.linalg.LinAlgError:
            mag_db[k] = -360.0
            phase_deg[k] = 0.0

    dc_db = 20.0 * np.log10(max(abs(dc_gain), 1e-18)) if np.isfinite(dc_gain) else float("-inf")
    bw_3db_hz: float | None = None
    below = np.where(mag_db <= (mag_db[0] - 3.0))[0]
    if len(below) > 0:
        bw_3db_hz = float(freqs[int(below[0])])

    stable = bool(all(p.real <= 1e-9 for p in poles))
    expr_str = f"({_format_poly(zeros, 1.0)}) / ({_format_poly(poles, 1.0)})"
    if _sp is not None and len(poles) <= 6 and len(zeros) <= 6:  # pragma: no cover
        s_sym = _sp.Symbol("s")
        num_sp = _sp.prod([s_sym - complex(z) for z in zeros]) if len(zeros) else _sp.Integer(1)
        den_sp = _sp.prod([s_sym - complex(p) for p in poles]) if len(poles) else _sp.Integer(1)
        expr_str = str(_sp.simplify(num_sp / den_sp))

    return {
        "dc_gain": round(dc_gain, 6) if np.isfinite(dc_gain) else None,
        "dc_gain_db": round(float(dc_db), 3) if np.isfinite(dc_db) else None,
        "bw_3db_hz": round(bw_3db_hz, 3) if bw_3db_hz is not None else None,
        "stable": stable,
        "poles_hz": [round(float(abs(p) / (2.0 * np.pi)), 4) for p in poles],
        "poles_rad_s": [[round(float(p.real), 4), round(float(p.imag), 4)] for p in poles],
        "zeros_rad_s": [[round(float(z.real), 4), round(float(z.imag), 4)] for z in zeros],
        "transfer_expr": expr_str,
        "peak_db": round(float(np.max(mag_db)), 3),
        "backend": "sympy+numpy" if _sp is not None else "numpy+scipy",
    }


def audit_symbolic_benches(benches: list[dict[str, Any]]) -> tuple[dict[str, Any], list[tuple[str, str, str]]]:
    """Evaluate symbolic linear circuit benches from `edaloop.yaml` under `symbolic.benches`."""
    results: list[dict[str, Any]] = []
    findings: list[tuple[str, str, str]] = []
    for bench in benches:
        name = str(bench.get("name") or "bench")
        els = [
            LinearElement(
                kind=str(e["kind"]),
                name=str(e.get("name") or f"{e['kind']}{idx}"),
                nodes=tuple(str(n) for n in e["nodes"]),
                value=float(e["value"]),
            )
            for idx, e in enumerate(bench.get("elements") or ())
        ]
        res = analyze_transfer_function(
            els,
            str(bench.get("input", "IN")),
            str(bench.get("output", "OUT")),
            f_min_hz=float(bench.get("f_min_hz", 1.0)),
            f_max_hz=float(bench.get("f_max_hz", 1e9)),
        )
        res["name"] = name
        results.append(res)

        if bench.get("stable", True) and not res["stable"]:
            findings.append((f"symbolic:{name}:unstable", f"{name}: right-half-plane pole detected", "error"))
        dc_db = res.get("dc_gain_db")
        if bench.get("min_dc_gain_db") is not None and (dc_db is None or dc_db < float(bench["min_dc_gain_db"])):
            findings.append((f"symbolic:{name}:gain_low", f"{name}: DC gain {dc_db} dB < {bench['min_dc_gain_db']} dB", "error"))
        if bench.get("max_dc_gain_db") is not None and (dc_db is None or dc_db > float(bench["max_dc_gain_db"])):
            findings.append((f"symbolic:{name}:gain_high", f"{name}: DC gain {dc_db} dB > {bench['max_dc_gain_db']} dB", "error"))
        bw = res.get("bw_3db_hz")
        if bench.get("bw_min_hz") is not None and (bw is None or bw < float(bench["bw_min_hz"])):
            findings.append((f"symbolic:{name}:bw_low", f"{name}: -3 dB BW {bw} Hz < {bench['bw_min_hz']} Hz", "error"))
        if bench.get("bw_max_hz") is not None and bw is not None and bw > float(bench["bw_max_hz"]):
            findings.append((f"symbolic:{name}:bw_high", f"{name}: -3 dB BW {bw} Hz > {bench['bw_max_hz']} Hz", "error"))

    return {"benches": results, "count": len(results)}, findings
