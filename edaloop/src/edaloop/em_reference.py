"""A quasi-static reference for a coplanar line: a 2D field solve of the cross-section, with no EM tool in it.

Solvers can agree or disagree for reasons of their own meshes. This is a different method on the same drawing: Laplace's
equation by finite volumes on a graded grid, with perfect conductors. Z0 comes from the capacitance with and without the
dielectric. It ignores conductor loss and dispersion, so it's a sanity reference for a low-loss line, not a measurement.
"""
from __future__ import annotations

import math

import numpy as np
import scipy.sparse as sparse
import scipy.sparse.linalg as sparse_linalg

C0 = 299792458.0
E0 = 8.8541878128e-12


def _graded(points: list[float], cell: float, ratio: float = 1.2, largest: float = 150.0) -> np.ndarray:
    """Lines through each point: the given size at every point, growing towards the middle of each interval."""
    points = sorted(set(points))
    lines = [points[0]]
    for a, b in zip(points, points[1:]):
        left, right, xa, xb, da, db = [], [], a, b, cell, cell
        while xb - xa > da + db:
            xa += da
            left.append(xa)
            da = min(da * ratio, largest)
            if xb - xa > da + db:
                xb -= db
                right.append(xb)
                db = min(db * ratio, largest)
        lines += left + right[::-1] + [b]
    return np.array(sorted(set(np.round(lines, 6))))


def _energy(x: np.ndarray, y: np.ndarray, fixed: np.ndarray, eps: np.ndarray) -> float:
    """Twice the stored energy per unit length for unit potential, in units of epsilon_0: the capacitance."""
    dx, dy = np.diff(x), np.diff(y)
    # Face conductances between neighbouring nodes, from the cells either side.
    gx = np.zeros((len(x) - 1, len(y)))
    gx[:, :-1] += eps * dy[None, :] / 2
    gx[:, 1:] += eps * dy[None, :] / 2
    gx /= dx[:, None]
    gy = np.zeros((len(x), len(y) - 1))
    gy[:-1, :] += eps * dx[:, None] / 2
    gy[1:, :] += eps * dx[:, None] / 2
    gy /= dy[None, :]
    free = fixed < 0
    index = -np.ones(fixed.shape, dtype=int)
    index[free] = np.arange(free.sum())
    a = np.concatenate([index[:-1, :].ravel(), index[:, :-1].ravel()])
    b = np.concatenate([index[1:, :].ravel(), index[:, 1:].ravel()])
    g = np.concatenate([gx.ravel(), gy.ravel()])
    pa = np.concatenate([fixed[:-1, :].ravel(), fixed[:, :-1].ravel()])
    pb = np.concatenate([fixed[1:, :].ravel(), fixed[:, 1:].ravel()])
    both = (a >= 0) & (b >= 0)
    n = int(free.sum())
    rows = np.concatenate([a[both], b[both], a[both], b[both]])
    cols = np.concatenate([b[both], a[both], a[both], b[both]])
    vals = np.concatenate([-g[both], -g[both], g[both], g[both]])
    rhs = np.zeros(n)
    only_a = (a >= 0) & (b < 0)
    only_b = (b >= 0) & (a < 0)
    rows = np.concatenate([rows, a[only_a], b[only_b]])
    cols = np.concatenate([cols, a[only_a], b[only_b]])
    vals = np.concatenate([vals, g[only_a], g[only_b]])
    np.add.at(rhs, a[only_a], g[only_a] * pb[only_a])
    np.add.at(rhs, b[only_b], g[only_b] * pa[only_b])
    solution = sparse_linalg.spsolve(sparse.csc_matrix((vals, (rows, cols)), shape=(n, n)), rhs)
    phi = fixed.copy()
    phi[free] = solution
    va = phi[np.concatenate([np.arange(fixed.shape[0] - 1).repeat(fixed.shape[1]), np.arange(fixed.shape[0]).repeat(fixed.shape[1] - 1)]),
             np.concatenate([np.tile(np.arange(fixed.shape[1]), fixed.shape[0] - 1), np.tile(np.arange(fixed.shape[1] - 1), fixed.shape[0])])]
    vb = phi[np.concatenate([np.arange(1, fixed.shape[0]).repeat(fixed.shape[1]), np.arange(fixed.shape[0]).repeat(fixed.shape[1] - 1)]),
             np.concatenate([np.tile(np.arange(fixed.shape[1]), fixed.shape[0] - 1), np.tile(np.arange(1, fixed.shape[1]), fixed.shape[0])])]
    return float(np.sum(g * (va - vb) ** 2))


def _solve(width: float, gap: float, copper: float, height: float, er: float, side: float, air: float, cell: float) -> tuple[float, float]:
    x = _graded([-width / 2 - gap - side, -width / 2 - gap, -width / 2, width / 2, width / 2 + gap, width / 2 + gap + side], cell)
    y = _graded([0.0, height, height + copper, height + copper + air], cell)
    yc = (y[1:] + y[:-1]) / 2
    fixed = np.full((len(x), len(y)), -1.0)
    fixed[:, 0] = 0.0                                  # the reference plane
    band = (y >= height - 1e-9) & (y <= height + copper + 1e-9)
    fixed[np.ix_(np.abs(x) <= width / 2 + 1e-9, band)] = 1.0
    if gap is not None:
        fixed[np.ix_(np.abs(x) >= width / 2 + gap - 1e-9, band)] = 0.0
    with_board = np.ones((len(x) - 1, len(y) - 1))
    with_board[:, yc < height] = er
    empty = np.ones_like(with_board)
    loaded, bare = _energy(x, y, fixed, with_board) * E0, _energy(x, y, fixed, empty) * E0
    return 1 / (C0 * math.sqrt(loaded * bare)), loaded / bare


def coplanar_z0(width_um: float, gap_um: float, copper_um: float, height_um: float, er: float, side_um: float = 3000.0,
                air_um: float = 3000.0, cells: tuple[float, ...] = (8.0, 4.0)) -> dict:
    """Z0 and effective permittivity of a coplanar line over a plane, with the last two grids extrapolated."""
    reads = [_solve(width_um, gap_um, copper_um, height_um, er, side_um, air_um, c) for c in cells]
    z = reads[-1][0] if len(reads) < 2 else 2 * reads[-1][0] - reads[-2][0]
    eps = reads[-1][1] if len(reads) < 2 else 2 * reads[-1][1] - reads[-2][1]
    return {"z0_ohm": round(z, 2), "eps_eff_static": round(eps, 3), "grid_change_ohm": round(abs(reads[-1][0] - reads[0][0]), 3)}


def _extrap(reads: list[tuple[float, float]]) -> tuple[float, float, float]:
    z = reads[-1][0] if len(reads) < 2 else 2.0 * reads[-1][0] - reads[-2][0]
    eps = reads[-1][1] if len(reads) < 2 else 2.0 * reads[-1][1] - reads[-2][1]
    return z, eps, abs(reads[-1][0] - reads[0][0])


def _solve_microstrip(
    width: float,
    copper: float,
    height: float,
    er: float,
    side: float,
    air: float,
    cell: float,
    soldermask_um: float = 0.0,
    soldermask_er: float = 3.5,
    etch_factor: float | None = None,
) -> tuple[float, float]:
    # Trapezoidal etch factor: w_top = w_bot - 2 * t / EF (clamped >= 0.4 * width).
    w_eff = width if not etch_factor or etch_factor <= 0 else max(0.4 * width, width - copper / float(etch_factor))
    x = _graded([-w_eff / 2 - side, -w_eff / 2, w_eff / 2, w_eff / 2 + side], cell)
    y_pts = [0.0, height, height + copper, height + copper + air]
    if soldermask_um > 0:
        y_pts.append(height + copper + soldermask_um)
    y = _graded(y_pts, cell)
    yc = (y[1:] + y[:-1]) / 2
    xc = (x[1:] + x[:-1]) / 2
    fixed = np.full((len(x), len(y)), -1.0)
    fixed[:, 0] = 0.0
    band = (y >= height - 1e-9) & (y <= height + copper + 1e-9)
    fixed[np.ix_(np.abs(x) <= w_eff / 2 + 1e-9, band)] = 1.0
    with_board = np.ones((len(x) - 1, len(y) - 1))
    with_board[:, yc < height] = er
    if soldermask_um > 0:
        sm_band = (yc >= height) & (yc <= height + copper + soldermask_um)
        outside_cu = np.abs(xc) > w_eff / 2
        with_board[np.ix_(outside_cu, sm_band)] = soldermask_er
        above_cu = yc >= height + copper
        with_board[:, above_cu & (yc <= height + copper + soldermask_um)] = soldermask_er
    empty = np.ones_like(with_board)
    loaded, bare = _energy(x, y, fixed, with_board) * E0, _energy(x, y, fixed, empty) * E0
    return 1.0 / (C0 * math.sqrt(loaded * bare)), loaded / bare


def microstrip_z0(
    width_um: float,
    copper_um: float,
    height_um: float,
    er: float,
    *,
    soldermask_um: float = 0.0,
    soldermask_er: float = 3.5,
    etch_factor: float | None = None,
    side_um: float = 2500.0,
    air_um: float = 2500.0,
    cells: tuple[float, ...] = (10.0, 5.0),
) -> dict:
    """2D quasi-TEM Laplace Z0 for microstrip with optional soldermask and trapezoidal etch factor."""
    reads = [
        _solve_microstrip(width_um, copper_um, height_um, er, side_um, air_um, c, soldermask_um, soldermask_er, etch_factor)
        for c in cells
    ]
    z, eps, dgrid = _extrap(reads)
    return {
        "z0_ohm": round(z, 2),
        "eps_eff_static": round(eps, 3),
        "grid_change_ohm": round(dgrid, 3),
        "model": "quasi_tem_2d_laplace",
    }


def _solve_stripline(
    width: float,
    copper: float,
    h_below: float,
    h_above: float,
    er: float,
    er_above: float,
    side: float,
    cell: float,
) -> tuple[float, float]:
    total_h = h_below + copper + h_above
    x = _graded([-width / 2 - side, -width / 2, width / 2, width / 2 + side], cell)
    y = _graded([0.0, h_below, h_below + copper, total_h], cell)
    yc = (y[1:] + y[:-1]) / 2
    fixed = np.full((len(x), len(y)), -1.0)
    fixed[:, 0] = 0.0
    fixed[:, -1] = 0.0
    band = (y >= h_below - 1e-9) & (y <= h_below + copper + 1e-9)
    fixed[np.ix_(np.abs(x) <= width / 2 + 1e-9, band)] = 1.0
    with_board = np.full((len(x) - 1, len(y) - 1), er)
    with_board[:, yc >= h_below + copper / 2.0] = er_above
    empty = np.ones_like(with_board)
    loaded, bare = _energy(x, y, fixed, with_board) * E0, _energy(x, y, fixed, empty) * E0
    return 1.0 / (C0 * math.sqrt(loaded * bare)), loaded / bare


def stripline_z0(
    width_um: float,
    copper_um: float,
    h_below_um: float,
    h_above_um: float,
    er: float,
    *,
    er_above: float | None = None,
    side_um: float = 2000.0,
    cells: tuple[float, ...] = (10.0, 5.0),
) -> dict:
    """2D quasi-TEM Laplace Z0 for symmetric, asymmetric, or dual-stripline single-ended traces."""
    ea = float(er if er_above is None else er_above)
    reads = [_solve_stripline(width_um, copper_um, h_below_um, h_above_um, er, ea, side_um, c) for c in cells]
    z, eps, dgrid = _extrap(reads)
    return {
        "z0_ohm": round(z, 2),
        "eps_eff_static": round(eps, 3),
        "grid_change_ohm": round(dgrid, 3),
        "model": "quasi_tem_2d_laplace",
    }


def _solve_diff_mode(
    topology: str,
    width: float,
    gap: float,
    copper: float,
    h_below: float,
    h_above: float | None,
    er: float,
    er_above: float,
    coplanar_gap: float | None,
    soldermask_um: float,
    soldermask_er: float,
    side: float,
    air: float,
    cell: float,
    mode: str,
) -> tuple[float, float]:
    """Exploit x=0 symmetry plane: Dirichlet V=0 for odd mode, Neumann (free) for even mode."""
    x_pts = [0.0, gap / 2.0, gap / 2.0 + width, gap / 2.0 + width + side]
    if topology == "cpwg" and coplanar_gap is not None:
        x_pts.append(gap / 2.0 + width + coplanar_gap)
        x_pts.append(gap / 2.0 + width + coplanar_gap + side)
    x = _graded(x_pts, cell)
    is_strip = topology in ("stripline", "dual_stripline")
    if is_strip:
        ha = h_below if h_above is None else h_above
        y = _graded([0.0, h_below, h_below + copper, h_below + copper + ha], cell)
    else:
        y_pts = [0.0, h_below, h_below + copper, h_below + copper + air]
        if soldermask_um > 0:
            y_pts.append(h_below + copper + soldermask_um)
        y = _graded(y_pts, cell)
    yc = (y[1:] + y[:-1]) / 2
    xc = (x[1:] + x[:-1]) / 2
    fixed = np.full((len(x), len(y)), -1.0)
    fixed[:, 0] = 0.0
    if is_strip:
        fixed[:, -1] = 0.0
    if mode == "odd":
        fixed[0, :] = 0.0
    band = (y >= h_below - 1e-9) & (y <= h_below + copper + 1e-9)
    trace_x = (x >= gap / 2.0 - 1e-9) & (x <= gap / 2.0 + width + 1e-9)
    fixed[np.ix_(trace_x, band)] = 1.0
    if topology == "cpwg" and coplanar_gap is not None:
        gnd_x = x >= gap / 2.0 + width + coplanar_gap - 1e-9
        fixed[np.ix_(gnd_x, band)] = 0.0
    if is_strip:
        with_board = np.full((len(x) - 1, len(y) - 1), er)
        with_board[:, yc >= h_below + copper / 2.0] = er_above
    else:
        with_board = np.ones((len(x) - 1, len(y) - 1))
        with_board[:, yc < h_below] = er
        if soldermask_um > 0:
            sm_mask = yc <= h_below + copper + soldermask_um
            in_cu = (xc >= gap / 2.0) & (xc <= gap / 2.0 + width)
            with_board[:, sm_mask & (yc >= h_below + copper)] = soldermask_er
            with_board[np.ix_(~in_cu, (yc >= h_below) & (yc < h_below + copper))] = soldermask_er
    empty = np.ones_like(with_board)
    loaded, bare = _energy(x, y, fixed, with_board) * E0, _energy(x, y, fixed, empty) * E0
    return 1.0 / (C0 * math.sqrt(loaded * bare)), loaded / bare


def diff_pair_z(
    topology: str,
    width_um: float,
    gap_um: float,
    copper_um: float,
    h_below_um: float,
    er: float,
    *,
    h_above_um: float | None = None,
    er_above: float | None = None,
    coplanar_gap_um: float | None = None,
    soldermask_um: float = 0.0,
    soldermask_er: float = 3.5,
    side_um: float = 2000.0,
    air_um: float = 2000.0,
    cells: tuple[float, ...] = (10.0, 5.0),
) -> dict:
    """Solve odd/even modal impedances for edge-coupled differential pairs using 2D quasi-TEM Laplace."""
    topo = topology.lower()
    if topo not in ("microstrip", "cpwg", "stripline", "dual_stripline"):
        raise ValueError(f"unsupported diff-pair topology: {topology!r}")
    ea = float(er if er_above is None else er_above)
    odd_reads = [
        _solve_diff_mode(topo, width_um, gap_um, copper_um, h_below_um, h_above_um, er, ea, coplanar_gap_um, soldermask_um, soldermask_er, side_um, air_um, c, "odd")
        for c in cells
    ]
    even_reads = [
        _solve_diff_mode(topo, width_um, gap_um, copper_um, h_below_um, h_above_um, er, ea, coplanar_gap_um, soldermask_um, soldermask_er, side_um, air_um, c, "even")
        for c in cells
    ]
    z_odd, eps_odd, d_odd = _extrap(odd_reads)
    z_even, eps_even, _ = _extrap(even_reads)
    k = (z_even - z_odd) / max(z_even + z_odd, 1e-9)
    return {
        "topology": topo,
        "z_odd_ohm": round(z_odd, 2),
        "z_even_ohm": round(z_even, 2),
        "z_diff_ohm": round(2.0 * z_odd, 2),
        "z_comm_ohm": round(0.5 * z_even, 2),
        "k_coupling": round(k, 4),
        "eps_eff_odd": round(eps_odd, 3),
        "eps_eff_even": round(eps_even, 3),
        "grid_change_ohm": round(2.0 * d_odd, 3),
        "model": "quasi_tem_2d_laplace",
    }
