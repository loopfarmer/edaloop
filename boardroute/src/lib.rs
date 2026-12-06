//! Native PathFinder negotiated-congestion octilinear multi-layer PCB router.
//!
//! Prices reference-plane splits, 3W crosstalk proximity, per-layer routing costs,
//! H/V preferred directions, coupled differential-pair corridors, companion ground return vias,
//! and multi-via power transitions in one fast Rust pass.

use serde::{Deserialize, Serialize};
use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::time::Instant;

#[derive(Deserialize, Clone)]
pub struct LayerSpec {
    pub name: String,
    #[serde(default = "d_cost")]
    pub cost: f64,
    #[serde(default)]
    pub preferred: Option<String>, // "H" | "V" | None
}

#[derive(Deserialize, Clone)]
pub struct PadObs {
    pub net: String,
    pub x: f64,
    pub y: f64,
    pub hw: f64,
    pub hh: f64,
    #[serde(default)]
    pub ang: f64,
    #[serde(default)]
    pub layers: Vec<String>,
}

#[derive(Deserialize, Clone)]
pub struct SegObs {
    pub net: String,
    pub layer: String,
    pub start: [f64; 2],
    pub end: [f64; 2],
    pub width: f64,
    #[serde(default)]
    pub is_rf_or_hsi: bool,
}

#[derive(Deserialize, Clone)]
pub struct ViaObs {
    pub net: String,
    pub x: f64,
    pub y: f64,
    pub size: f64,
}

#[derive(Deserialize, Clone)]
pub struct RectObs {
    pub layer: String,
    pub bounds: [f64; 4], // [x0, y0, x1, y1]
}

#[derive(Deserialize, Clone)]
pub struct PinTarget {
    pub x: f64,
    pub y: f64,
    #[serde(default)]
    pub layers: Vec<String>,
}

#[derive(Deserialize, Clone)]
pub struct NetSpec {
    pub name: String,
    #[serde(default = "d_width")]
    pub width_mm: f64,
    #[serde(default = "d_clearance")]
    pub clearance_mm: f64,
    #[serde(default = "d_vias")]
    pub vias_per_transition: usize,
    #[serde(default)]
    pub is_hsi_or_clock: bool,
    pub pins: Vec<PinTarget>,
}

#[derive(Deserialize, Clone)]
pub struct DiffPairSpec {
    pub name: String,
    pub pos_net: String,
    pub neg_net: String,
    pub width_mm: f64,
    pub gap_mm: f64,
    #[serde(default = "d_clearance")]
    pub clearance_mm: f64,
    pub pos_pins: Vec<PinTarget>,
    pub neg_pins: Vec<PinTarget>,
}

#[derive(Deserialize, Clone)]
pub struct Problem {
    #[serde(default = "d_grid")]
    pub grid_mm: f64,
    pub outline: [f64; 4],
    pub layers: Vec<LayerSpec>,
    #[serde(default)]
    pub pads: Vec<PadObs>,
    #[serde(default)]
    pub locked_tracks: Vec<SegObs>,
    #[serde(default)]
    pub locked_vias: Vec<ViaObs>,
    #[serde(default)]
    pub keepouts: Vec<RectObs>,
    #[serde(default)]
    pub ref_voids: Vec<RectObs>,
    #[serde(default)]
    pub nets: Vec<NetSpec>,
    #[serde(default)]
    pub diff_pairs: Vec<DiffPairSpec>,
    #[serde(default = "d_via_size")]
    pub via_size_mm: f64,
    #[serde(default = "d_via_drill")]
    pub via_drill_mm: f64,
    #[serde(default = "d_iters")]
    pub max_iterations: usize,
    #[serde(default = "d_ground")]
    pub ground_net: String,
}

#[derive(Serialize, Clone, Debug)]
pub struct SegmentOut {
    pub net: String,
    pub layer: String,
    pub start: [f64; 2],
    pub end: [f64; 2],
    pub width: f64,
}

#[derive(Serialize, Clone, Debug)]
pub struct ViaOut {
    pub net: String,
    pub x: f64,
    pub y: f64,
    pub size: f64,
    pub drill: f64,
    pub layers: [String; 2],
}

#[derive(Serialize, Clone, Debug)]
pub struct Outcome {
    pub routed_nets: Vec<String>,
    pub failed_nets: Vec<String>,
    pub segments: Vec<SegmentOut>,
    pub vias: Vec<ViaOut>,
    pub iterations: usize,
    pub elapsed_ms: u128,
    pub congestion_resolved: bool,
}

fn d_cost() -> f64 {
    1.0
}
fn d_width() -> f64 {
    0.2
}
fn d_clearance() -> f64 {
    0.18
}
fn d_vias() -> usize {
    1
}
fn d_grid() -> f64 {
    0.25
}
fn d_via_size() -> f64 {
    0.56
}
fn d_via_drill() -> f64 {
    0.254
}
fn d_iters() -> usize {
    12
}
fn d_ground() -> String {
    "GND".to_string()
}

fn round4(v: f64) -> f64 {
    (v * 10000.0).round() / 10000.0
}

fn pt_rect_dist(px: f64, py: f64, cx: f64, cy: f64, hw: f64, hh: f64, ang_deg: f64) -> f64 {
    let a = ang_deg.to_radians();
    let dx = px - cx;
    let dy = py - cy;
    let lx = dx * a.cos() - dy * a.sin();
    let ly = dx * a.sin() + dy * a.cos();
    let ux = (lx.abs() - hw).max(0.0);
    let uy = (ly.abs() - hh).max(0.0);
    (ux * ux + uy * uy).sqrt()
}

fn pt_seg_dist(px: f64, py: f64, ax: f64, ay: f64, bx: f64, by: f64) -> f64 {
    let vx = bx - ax;
    let vy = by - ay;
    let l2 = vx * vx + vy * vy;
    let t = if l2 > 1e-12 {
        (((px - ax) * vx + (py - ay) * vy) / l2).clamp(0.0, 1.0)
    } else {
        0.0
    };
    let qx = ax + t * vx;
    let qy = ay + t * vy;
    ((px - qx).powi(2) + (py - qy).powi(2)).sqrt()
}

#[derive(Copy, Clone, Eq, PartialEq)]
struct State {
    f: i64,
    g: i64,
    idx: usize,
}

impl Ord for State {
    fn cmp(&self, other: &Self) -> Ordering {
        other.f.cmp(&self.f).then_with(|| other.g.cmp(&self.g))
    }
}

impl PartialOrd for State {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

const DIRS_8: [(isize, isize, f64); 8] = [
    (1, 0, 1.0),
    (-1, 0, 1.0),
    (0, 1, 1.0),
    (0, -1, 1.0),
    (1, 1, std::f64::consts::SQRT_2),
    (1, -1, std::f64::consts::SQRT_2),
    (-1, 1, std::f64::consts::SQRT_2),
    (-1, -1, std::f64::consts::SQRT_2),
];

struct GridEnv<'a> {
    nx: usize,
    ny: usize,
    nz: usize,
    x0: f64,
    y0: f64,
    g: f64,
    problem: &'a Problem,
    layer_idx: HashMap<String, usize>,
    xtalk_penalty: Vec<f64>,
    split_penalty: Vec<f64>,
    static_keepout: Vec<bool>,
}

impl<'a> GridEnv<'a> {
    fn new(problem: &'a Problem) -> Self {
        let [ox0, oy0, ox1, oy1] = problem.outline;
        let span_x = (ox1 - ox0).max(2.0);
        let span_y = (oy1 - oy0).max(2.0);
        let mut g = problem.grid_mm.max(0.1);
        // Cap cells per layer near 250k so large boards stay fast in memory & time.
        while ((span_x / g) * (span_y / g)) > 250_000.0 {
            g *= 1.25;
        }
        let nx = ((span_x / g).ceil() as usize + 1).max(4);
        let ny = ((span_y / g).ceil() as usize + 1).max(4);
        let nz = problem.layers.len().max(1);
        let mut layer_idx = HashMap::new();
        for (i, l) in problem.layers.iter().enumerate() {
            layer_idx.insert(l.name.clone(), i);
        }
        let n_cells = nx * ny * nz;
        let mut static_keepout = vec![false; n_cells];
        let mut xtalk_penalty = vec![0.0; n_cells];
        let mut split_penalty = vec![0.0; n_cells];

        // Edge clearance keepout ring (0.35 mm inside outline)
        let edge_m = 0.35_f64.min(span_x * 0.08).min(span_y * 0.08);
        for z in 0..nz {
            for ix in 0..nx {
                let x = ox0 + (ix as f64) * g;
                for iy in 0..ny {
                    let y = oy0 + (iy as f64) * g;
                    let idx = (z * ny + iy) * nx + ix;
                    if x < ox0 + edge_m || x > ox1 - edge_m || y < oy0 + edge_m || y > oy1 - edge_m
                    {
                        static_keepout[idx] = true;
                    }
                }
            }
        }
        for ko in &problem.keepouts {
            if let Some(&z) = layer_idx.get(&ko.layer) {
                let [kx0, ky0, kx1, ky1] = ko.bounds;
                let ix0 = (((kx0 - ox0) / g).floor() as isize).clamp(0, nx as isize - 1) as usize;
                let ix1 = (((kx1 - ox0) / g).ceil() as isize).clamp(0, nx as isize - 1) as usize;
                let iy0 = (((ky0 - oy0) / g).floor() as isize).clamp(0, ny as isize - 1) as usize;
                let iy1 = (((ky1 - oy0) / g).ceil() as isize).clamp(0, ny as isize - 1) as usize;
                for ix in ix0..=ix1 {
                    for iy in iy0..=iy1 {
                        static_keepout[(z * ny + iy) * nx + ix] = true;
                    }
                }
            }
        }
        for rv in &problem.ref_voids {
            // Apply split-plane penalty on every layer (adjacent layer voids spoil return path continuity).
            let [vx0, vy0, vx1, vy1] = rv.bounds;
            let ix0 = (((vx0 - ox0) / g).floor() as isize).clamp(0, nx as isize - 1) as usize;
            let ix1 = (((vx1 - ox0) / g).ceil() as isize).clamp(0, nx as isize - 1) as usize;
            let iy0 = (((vy0 - oy0) / g).floor() as isize).clamp(0, ny as isize - 1) as usize;
            let iy1 = (((vy1 - oy0) / g).ceil() as isize).clamp(0, ny as isize - 1) as usize;
            for z in 0..nz {
                for ix in ix0..=ix1 {
                    for iy in iy0..=iy1 {
                        split_penalty[(z * ny + iy) * nx + ix] = 25.0;
                    }
                }
            }
        }
        // Soft 3W crosstalk guard zone around locked RF / HSI segments
        for seg in &problem.locked_tracks {
            if !seg.is_rf_or_hsi {
                continue;
            }
            if let Some(&z) = layer_idx.get(&seg.layer) {
                let guard = (3.5 * seg.width).max(0.6);
                let x_lo = seg.start[0].min(seg.end[0]) - guard;
                let x_hi = seg.start[0].max(seg.end[0]) + guard;
                let y_lo = seg.start[1].min(seg.end[1]) - guard;
                let y_hi = seg.start[1].max(seg.end[1]) + guard;
                let ix0 = (((x_lo - ox0) / g).floor() as isize).clamp(0, nx as isize - 1) as usize;
                let ix1 = (((x_hi - ox0) / g).ceil() as isize).clamp(0, nx as isize - 1) as usize;
                let iy0 = (((y_lo - oy0) / g).floor() as isize).clamp(0, ny as isize - 1) as usize;
                let iy1 = (((y_hi - oy0) / g).ceil() as isize).clamp(0, ny as isize - 1) as usize;
                for ix in ix0..=ix1 {
                    let x = ox0 + (ix as f64) * g;
                    for iy in iy0..=iy1 {
                        let y = oy0 + (iy as f64) * g;
                        if pt_seg_dist(x, y, seg.start[0], seg.start[1], seg.end[0], seg.end[1])
                            <= guard
                        {
                            xtalk_penalty[(z * ny + iy) * nx + ix] += 8.0;
                        }
                    }
                }
            }
        }
        Self {
            nx,
            ny,
            nz,
            x0: ox0,
            y0: oy0,
            g,
            problem,
            layer_idx,
            xtalk_penalty,
            split_penalty,
            static_keepout,
        }
    }

    #[inline]
    fn idx(&self, ix: usize, iy: usize, z: usize) -> usize {
        (z * self.ny + iy) * self.nx + ix
    }

    #[inline]
    fn coords(&self, idx: usize) -> (usize, usize, usize) {
        let plane = self.nx * self.ny;
        let z = idx / plane;
        let rem = idx % plane;
        let iy = rem / self.nx;
        let ix = rem % self.nx;
        (ix, iy, z)
    }

    #[inline]
    fn xy(&self, ix: usize, iy: usize) -> (f64, f64) {
        (
            self.x0 + (ix as f64) * self.g,
            self.y0 + (iy as f64) * self.g,
        )
    }

    fn snap(&self, x: f64, y: f64, layer_name: &str) -> (usize, usize, usize) {
        let ix =
            (((x - self.x0) / self.g).round() as isize).clamp(0, self.nx as isize - 1) as usize;
        let iy =
            (((y - self.y0) / self.g).round() as isize).clamp(0, self.ny as isize - 1) as usize;
        let z = *self.layer_idx.get(layer_name).unwrap_or(&0);
        (ix, iy, z)
    }

    fn via_clear(&self, ix: usize, iy: usize, blocked_for_via: &[bool]) -> bool {
        let margin = ((self.problem.via_size_mm * 0.5 + 0.20) / self.g).ceil() as isize;
        // Check footprint of via radius against any layer's foreign obstacles (sampled on layer 0 / all layers)
        let _ = margin;
        (0..self.nz).all(|z| !blocked_for_via[self.idx(ix, iy, z)])
    }

    fn compute_blocked(&self, own_nets: &HashSet<&str>, half_w: f64, clr: f64) -> Vec<bool> {
        let mut blocked = self.static_keepout.clone();
        let need_track = half_w + clr;

        for pad in &self.problem.pads {
            if own_nets.contains(pad.net.as_str()) {
                continue;
            }
            let r = (pad.hw * pad.hw + pad.hh * pad.hh).sqrt() + need_track;
            let ix0 = (((pad.x - r - self.x0) / self.g).floor() as isize)
                .clamp(0, self.nx as isize - 1) as usize;
            let ix1 = (((pad.x + r - self.x0) / self.g).ceil() as isize)
                .clamp(0, self.nx as isize - 1) as usize;
            let iy0 = (((pad.y - r - self.y0) / self.g).floor() as isize)
                .clamp(0, self.ny as isize - 1) as usize;
            let iy1 = (((pad.y + r - self.y0) / self.g).ceil() as isize)
                .clamp(0, self.ny as isize - 1) as usize;
            let z_list: Vec<usize> =
                if pad.layers.iter().any(|l| l == "*.Cu") || pad.layers.is_empty() {
                    (0..self.nz).collect()
                } else {
                    pad.layers
                        .iter()
                        .filter_map(|l| self.layer_idx.get(l).copied())
                        .collect()
                };
            for z in z_list {
                for ix in ix0..=ix1 {
                    let x = self.x0 + (ix as f64) * self.g;
                    for iy in iy0..=iy1 {
                        let y = self.y0 + (iy as f64) * self.g;
                        if pt_rect_dist(x, y, pad.x, pad.y, pad.hw, pad.hh, pad.ang) < need_track {
                            for pad in &self.problem.pads {
                                if !own_nets.contains(pad.net.as_str()) {
                                    continue;
                                }
                                // Own pads may always be entered/exited on their own copper layer(s) (necking clearance near own pin).
                                let r = (pad.hw * pad.hw + pad.hh * pad.hh).sqrt() + 0.15;
                                let ix0 = (((pad.x - r - self.x0) / self.g).floor() as isize)
                                    .clamp(0, self.nx as isize - 1)
                                    as usize;
                                let ix1 = (((pad.x + r - self.x0) / self.g).ceil() as isize)
                                    .clamp(0, self.nx as isize - 1)
                                    as usize;
                                let iy0 = (((pad.y - r - self.y0) / self.g).floor() as isize)
                                    .clamp(0, self.ny as isize - 1)
                                    as usize;
                                let iy1 = (((pad.y + r - self.y0) / self.g).ceil() as isize)
                                    .clamp(0, self.ny as isize - 1)
                                    as usize;
                                let z_list: Vec<usize> = if pad.layers.iter().any(|l| l == "*.Cu")
                                    || pad.layers.is_empty()
                                {
                                    (0..self.nz).collect()
                                } else {
                                    pad.layers
                                        .iter()
                                        .filter_map(|l| self.layer_idx.get(l).copied())
                                        .collect()
                                };
                                for z in z_list {
                                    for ix in ix0..=ix1 {
                                        let x = self.x0 + (ix as f64) * self.g;
                                        for iy in iy0..=iy1 {
                                            let y = self.y0 + (iy as f64) * self.g;
                                            if pt_rect_dist(
                                                x, y, pad.x, pad.y, pad.hw, pad.hh, pad.ang,
                                            ) <= 0.12
                                            {
                                                // Unblock if clear of every foreign pad's minimum clearance
                                                let hits_foreign =
                                                    self.problem.pads.iter().any(|fp| {
                                                        !own_nets.contains(fp.net.as_str())
                                                            && (fp.layers.is_empty()
                                                                || fp.layers.iter().any(|l| {
                                                                    l == "*.Cu"
                                                                        || l == &self.problem.layers
                                                                            [z]
                                                                            .name
                                                                }))
                                                            && pt_rect_dist(
                                                                x, y, fp.x, fp.y, fp.hw, fp.hh,
                                                                fp.ang,
                                                            ) < clr * 0.85
                                                    });
                                                if !hits_foreign {
                                                    blocked[self.idx(ix, iy, z)] = false;
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            blocked[self.idx(ix, iy, z)] = true;
                        }
                    }
                }
            }
        }

        for seg in &self.problem.locked_tracks {
            if own_nets.contains(seg.net.as_str()) {
                continue;
            }
            if let Some(&z) = self.layer_idx.get(&seg.layer) {
                let rad = seg.width * 0.5 + need_track;
                let ix0 = (((seg.start[0].min(seg.end[0]) - rad - self.x0) / self.g).floor()
                    as isize)
                    .clamp(0, self.nx as isize - 1) as usize;
                let ix1 = (((seg.start[0].max(seg.end[0]) + rad - self.x0) / self.g).ceil()
                    as isize)
                    .clamp(0, self.nx as isize - 1) as usize;
                let iy0 = (((seg.start[1].min(seg.end[1]) - rad - self.y0) / self.g).floor()
                    as isize)
                    .clamp(0, self.ny as isize - 1) as usize;
                let iy1 = (((seg.start[1].max(seg.end[1]) + rad - self.y0) / self.g).ceil()
                    as isize)
                    .clamp(0, self.ny as isize - 1) as usize;
                for ix in ix0..=ix1 {
                    let x = self.x0 + (ix as f64) * self.g;
                    for iy in iy0..=iy1 {
                        let y = self.y0 + (iy as f64) * self.g;
                        if pt_seg_dist(x, y, seg.start[0], seg.start[1], seg.end[0], seg.end[1])
                            < rad
                        {
                            for pad in &self.problem.pads {
                                if !own_nets.contains(pad.net.as_str()) {
                                    continue;
                                }
                                // Own pads may always be entered/exited on their own copper layer(s) (necking clearance near own pin).
                                let r = (pad.hw * pad.hw + pad.hh * pad.hh).sqrt() + 0.15;
                                let ix0 = (((pad.x - r - self.x0) / self.g).floor() as isize)
                                    .clamp(0, self.nx as isize - 1)
                                    as usize;
                                let ix1 = (((pad.x + r - self.x0) / self.g).ceil() as isize)
                                    .clamp(0, self.nx as isize - 1)
                                    as usize;
                                let iy0 = (((pad.y - r - self.y0) / self.g).floor() as isize)
                                    .clamp(0, self.ny as isize - 1)
                                    as usize;
                                let iy1 = (((pad.y + r - self.y0) / self.g).ceil() as isize)
                                    .clamp(0, self.ny as isize - 1)
                                    as usize;
                                let z_list: Vec<usize> = if pad.layers.iter().any(|l| l == "*.Cu")
                                    || pad.layers.is_empty()
                                {
                                    (0..self.nz).collect()
                                } else {
                                    pad.layers
                                        .iter()
                                        .filter_map(|l| self.layer_idx.get(l).copied())
                                        .collect()
                                };
                                for z in z_list {
                                    for ix in ix0..=ix1 {
                                        let x = self.x0 + (ix as f64) * self.g;
                                        for iy in iy0..=iy1 {
                                            let y = self.y0 + (iy as f64) * self.g;
                                            if pt_rect_dist(
                                                x, y, pad.x, pad.y, pad.hw, pad.hh, pad.ang,
                                            ) <= 0.12
                                            {
                                                // Unblock if clear of every foreign pad's minimum clearance
                                                let hits_foreign =
                                                    self.problem.pads.iter().any(|fp| {
                                                        !own_nets.contains(fp.net.as_str())
                                                            && (fp.layers.is_empty()
                                                                || fp.layers.iter().any(|l| {
                                                                    l == "*.Cu"
                                                                        || l == &self.problem.layers
                                                                            [z]
                                                                            .name
                                                                }))
                                                            && pt_rect_dist(
                                                                x, y, fp.x, fp.y, fp.hw, fp.hh,
                                                                fp.ang,
                                                            ) < clr * 0.85
                                                    });
                                                if !hits_foreign {
                                                    blocked[self.idx(ix, iy, z)] = false;
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            blocked[self.idx(ix, iy, z)] = true;
                        }
                    }
                }
            }
        }

        for via in &self.problem.locked_vias {
            if own_nets.contains(via.net.as_str()) {
                continue;
            }
            let rad = via.size * 0.5 + need_track;
            let ix0 = (((via.x - rad - self.x0) / self.g).floor() as isize)
                .clamp(0, self.nx as isize - 1) as usize;
            let ix1 = (((via.x + rad - self.x0) / self.g).ceil() as isize)
                .clamp(0, self.nx as isize - 1) as usize;
            let iy0 = (((via.y - rad - self.y0) / self.g).floor() as isize)
                .clamp(0, self.ny as isize - 1) as usize;
            let iy1 = (((via.y + rad - self.y0) / self.g).ceil() as isize)
                .clamp(0, self.ny as isize - 1) as usize;
            for z in 0..self.nz {
                for ix in ix0..=ix1 {
                    let x = self.x0 + (ix as f64) * self.g;
                    for iy in iy0..=iy1 {
                        let y = self.y0 + (iy as f64) * self.g;
                        if ((x - via.x).powi(2) + (y - via.y).powi(2)).sqrt() < rad {
                            for pad in &self.problem.pads {
                                if !own_nets.contains(pad.net.as_str()) {
                                    continue;
                                }
                                // Own pads may always be entered/exited on their own copper layer(s) (necking clearance near own pin).
                                let r = (pad.hw * pad.hw + pad.hh * pad.hh).sqrt() + 0.15;
                                let ix0 = (((pad.x - r - self.x0) / self.g).floor() as isize)
                                    .clamp(0, self.nx as isize - 1)
                                    as usize;
                                let ix1 = (((pad.x + r - self.x0) / self.g).ceil() as isize)
                                    .clamp(0, self.nx as isize - 1)
                                    as usize;
                                let iy0 = (((pad.y - r - self.y0) / self.g).floor() as isize)
                                    .clamp(0, self.ny as isize - 1)
                                    as usize;
                                let iy1 = (((pad.y + r - self.y0) / self.g).ceil() as isize)
                                    .clamp(0, self.ny as isize - 1)
                                    as usize;
                                let z_list: Vec<usize> = if pad.layers.iter().any(|l| l == "*.Cu")
                                    || pad.layers.is_empty()
                                {
                                    (0..self.nz).collect()
                                } else {
                                    pad.layers
                                        .iter()
                                        .filter_map(|l| self.layer_idx.get(l).copied())
                                        .collect()
                                };
                                for z in z_list {
                                    for ix in ix0..=ix1 {
                                        let x = self.x0 + (ix as f64) * self.g;
                                        for iy in iy0..=iy1 {
                                            let y = self.y0 + (iy as f64) * self.g;
                                            if pt_rect_dist(
                                                x, y, pad.x, pad.y, pad.hw, pad.hh, pad.ang,
                                            ) <= 0.12
                                            {
                                                // Unblock if clear of every foreign pad's minimum clearance
                                                let hits_foreign =
                                                    self.problem.pads.iter().any(|fp| {
                                                        !own_nets.contains(fp.net.as_str())
                                                            && (fp.layers.is_empty()
                                                                || fp.layers.iter().any(|l| {
                                                                    l == "*.Cu"
                                                                        || l == &self.problem.layers
                                                                            [z]
                                                                            .name
                                                                }))
                                                            && pt_rect_dist(
                                                                x, y, fp.x, fp.y, fp.hw, fp.hh,
                                                                fp.ang,
                                                            ) < clr * 0.85
                                                    });
                                                if !hits_foreign {
                                                    blocked[self.idx(ix, iy, z)] = false;
                                                }
                                            }
                                        }
                                    }
                                }
                            }
                            blocked[self.idx(ix, iy, z)] = true;
                        }
                    }
                }
            }
        }
        for pad in &self.problem.pads {
            if !own_nets.contains(pad.net.as_str()) {
                continue;
            }
            // Own pads may always be entered/exited on their own copper layer(s) (necking clearance near own pin).
            let r = (pad.hw * pad.hw + pad.hh * pad.hh).sqrt() + 0.15;
            let ix0 = (((pad.x - r - self.x0) / self.g).floor() as isize)
                .clamp(0, self.nx as isize - 1) as usize;
            let ix1 = (((pad.x + r - self.x0) / self.g).ceil() as isize)
                .clamp(0, self.nx as isize - 1) as usize;
            let iy0 = (((pad.y - r - self.y0) / self.g).floor() as isize)
                .clamp(0, self.ny as isize - 1) as usize;
            let iy1 = (((pad.y + r - self.y0) / self.g).ceil() as isize)
                .clamp(0, self.ny as isize - 1) as usize;
            let z_list: Vec<usize> =
                if pad.layers.iter().any(|l| l == "*.Cu") || pad.layers.is_empty() {
                    (0..self.nz).collect()
                } else {
                    pad.layers
                        .iter()
                        .filter_map(|l| self.layer_idx.get(l).copied())
                        .collect()
                };
            for z in z_list {
                for ix in ix0..=ix1 {
                    let x = self.x0 + (ix as f64) * self.g;
                    for iy in iy0..=iy1 {
                        let y = self.y0 + (iy as f64) * self.g;
                        if pt_rect_dist(x, y, pad.x, pad.y, pad.hw, pad.hh, pad.ang) <= 0.12 {
                            // Unblock if clear of every foreign pad's minimum clearance
                            let hits_foreign = self.problem.pads.iter().any(|fp| {
                                !own_nets.contains(fp.net.as_str())
                                    && (fp.layers.is_empty()
                                        || fp.layers.iter().any(|l| {
                                            l == "*.Cu" || l == &self.problem.layers[z].name
                                        }))
                                    && pt_rect_dist(x, y, fp.x, fp.y, fp.hw, fp.hh, fp.ang)
                                        < clr * 0.85
                            });
                            if !hits_foreign {
                                blocked[self.idx(ix, iy, z)] = false;
                            }
                        }
                    }
                }
            }
        }
        blocked
    }

    #[allow(clippy::too_many_arguments)]
    fn astar_path(
        &self,
        start: (usize, usize, usize),
        goals: &HashSet<usize>,
        blocked: &[bool],
        via_blocked: &[bool],
        present_occ: &[u16],
        history_cost: &[f64],
        own_net_cells: &HashSet<usize>,
        present_weight: f64,
        price_splits: bool,
    ) -> Option<Vec<usize>> {
        if goals.is_empty() {
            return None;
        }
        let n = self.nx * self.ny * self.nz;
        let start_idx = self.idx(start.0, start.1, start.2);
        if goals.contains(&start_idx) {
            return Some(vec![start_idx]);
        }

        // Goal centroid for fast admissible octilinear heuristic
        let (gx_sum, gy_sum, gz_cnt) = goals.iter().fold((0.0, 0.0, 0usize), |acc, &gi| {
            let (ix, iy, _) = self.coords(gi);
            (acc.0 + ix as f64, acc.1 + iy as f64, acc.2 + 1)
        });
        let gcx = gx_sum / (gz_cnt as f64);
        let gcy = gy_sum / (gz_cnt as f64);

        let mut g_score = vec![i64::MAX; n];
        let mut parent = vec![usize::MAX; n];
        let mut heap = BinaryHeap::new();

        g_score[start_idx] = 0;
        let h0 = ((start.0 as f64 - gcx).abs() + (start.1 as f64 - gcy).abs()) * 900.0;
        heap.push(State {
            f: h0 as i64,
            g: 0,
            idx: start_idx,
        });

        let via_penalty = 6000_i64;
        let max_expansions = (n * 2).min(450_000);
        let mut expansions = 0usize;

        while let Some(State { g, idx, .. }) = heap.pop() {
            if g > g_score[idx] {
                continue;
            }
            if goals.contains(&idx) {
                let mut path = vec![idx];
                let mut cur = idx;
                while cur != start_idx {
                    cur = parent[cur];
                    if cur == usize::MAX {
                        break;
                    }
                    path.push(cur);
                }
                path.reverse();
                return Some(path);
            }
            expansions += 1;
            if expansions > max_expansions {
                break;
            }
            let (ix, iy, z) = self.coords(idx);
            let lspec = &self.problem.layers[z];

            for (dx, dy, dist_mul) in DIRS_8 {
                let nix_s = ix as isize + dx;
                let niy_s = iy as isize + dy;
                if nix_s < 0 || niy_s < 0 || nix_s >= self.nx as isize || niy_s >= self.ny as isize
                {
                    continue;
                }
                let nix = nix_s as usize;
                let niy = niy_s as usize;
                let nidx = self.idx(nix, niy, z);
                if !goals.contains(&nidx) && blocked[nidx] {
                    continue;
                }
                let mut step_f = dist_mul * 1000.0 * lspec.cost;
                if let Some(pref) = lspec.preferred.as_deref() {
                    if (pref == "H" && dy != 0) || (pref == "V" && dx != 0) {
                        step_f += 220.0;
                    }
                }
                if !own_net_cells.contains(&nidx) {
                    let occ = present_occ[nidx] as f64;
                    if occ > 0.0 {
                        step_f += occ * present_weight * 1000.0;
                    }
                    step_f += history_cost[nidx] * 1000.0;
                    step_f += self.xtalk_penalty[nidx] * 100.0;
                    if price_splits {
                        step_f += self.split_penalty[nidx] * 250.0;
                    }
                }
                let ng = g + (step_f as i64).max(1);
                if ng < g_score[nidx] {
                    g_score[nidx] = ng;
                    parent[nidx] = idx;
                    let dx_h = (nix as f64 - gcx).abs();
                    let dy_h = (niy as f64 - gcy).abs();
                    let oct = (dx_h.min(dy_h) * 1.414 + (dx_h - dy_h).abs()) * 900.0;
                    heap.push(State {
                        f: ng + oct as i64,
                        g: ng,
                        idx: nidx,
                    });
                }
            }

            if self.nz > 1 && idx != start_idx && self.via_clear(ix, iy, via_blocked) {
                for nz_target in 0..self.nz {
                    if nz_target == z {
                        continue;
                    }
                    let nidx = self.idx(ix, iy, nz_target);
                    if !goals.contains(&nidx) && blocked[nidx] {
                        continue;
                    }
                    let mut vcost =
                        via_penalty + ((nz_target as isize - z as isize).abs() as i64) * 500;
                    if !own_net_cells.contains(&nidx) {
                        vcost += (present_occ[nidx] as f64 * present_weight * 1000.0) as i64;
                        vcost += (history_cost[nidx] * 1000.0) as i64;
                    }
                    let ng = g + vcost;
                    if ng < g_score[nidx] {
                        g_score[nidx] = ng;
                        parent[nidx] = idx;
                        let dx_h = (ix as f64 - gcx).abs();
                        let dy_h = (iy as f64 - gcy).abs();
                        let oct = (dx_h.min(dy_h) * 1.414 + (dx_h - dy_h).abs()) * 900.0;
                        heap.push(State {
                            f: ng + oct as i64,
                            g: ng,
                            idx: nidx,
                        });
                    }
                }
            }
        }
        None
    }
}

fn pin_mst_order(pins: &[PinTarget]) -> Vec<(usize, usize)> {
    let n = pins.len();
    if n < 2 {
        return Vec::new();
    }
    let mut in_tree = vec![false; n];
    in_tree[0] = true;
    let mut edges = Vec::with_capacity(n - 1);
    for _ in 1..n {
        let mut best = (f64::MAX, 0, 0);
        for i in 0..n {
            if !in_tree[i] {
                continue;
            }
            for j in 0..n {
                if in_tree[j] {
                    continue;
                }
                let d = ((pins[i].x - pins[j].x).powi(2) + (pins[i].y - pins[j].y).powi(2)).sqrt();
                if d < best.0 {
                    best = (d, i, j);
                }
            }
        }
        in_tree[best.2] = true;
        edges.push((best.1, best.2));
    }
    edges
}

#[allow(clippy::too_many_arguments)]
fn emit_simplified(
    env: &GridEnv,
    net: &str,
    width: f64,
    vias_per_trans: usize,
    blocked: &[bool],
    paths: &[Vec<usize>],
    pins: &[PinTarget],
    pin_snaps: &[(usize, usize, usize)],
    segments_out: &mut Vec<SegmentOut>,
    vias_out: &mut Vec<ViaOut>,
) {
    // Emit exact pin-to-snap spurs so off-grid SMD pad centres always touch KiCad netlist endpoints.
    for (p, &(sx, sy, sz)) in pins.iter().zip(pin_snaps.iter()) {
        let (gx, gy) = env.xy(sx, sy);
        if ((p.x - gx).powi(2) + (p.y - gy).powi(2)).sqrt() > 1e-4 {
            let lyr = env.problem.layers[sz].name.clone();
            segments_out.push(SegmentOut {
                net: net.to_string(),
                layer: lyr,
                start: [round4(p.x), round4(p.y)],
                end: [round4(gx), round4(gy)],
                width,
            });
        }
    }

    let mut seen_vias: HashSet<(usize, usize)> = HashSet::new();
    for path in paths {
        if path.len() < 2 {
            continue;
        }
        let mut run_start = env.coords(path[0]);
        let mut prev = run_start;
        let mut prev_dir: Option<(isize, isize)> = None;

        for &cidx in &path[1..] {
            let cur = env.coords(cidx);
            if cur.2 != prev.2 {
                // Flush current same-layer segment run before changing layer.
                if (prev.0, prev.1) != (run_start.0, run_start.1) {
                    let (ax, ay) = env.xy(run_start.0, run_start.1);
                    let (bx, by) = env.xy(prev.0, prev.1);
                    segments_out.push(SegmentOut {
                        net: net.to_string(),
                        layer: env.problem.layers[run_start.2].name.clone(),
                        start: [round4(ax), round4(ay)],
                        end: [round4(bx), round4(by)],
                        width,
                    });
                }
                if seen_vias.insert((cur.0, cur.1)) {
                    let (vx, vy) = env.xy(cur.0, cur.1);
                    let l_top = env.problem.layers[0].name.clone();
                    let l_bot = env.problem.layers[env.nz - 1].name.clone();
                    vias_out.push(ViaOut {
                        net: net.to_string(),
                        x: round4(vx),
                        y: round4(vy),
                        size: env.problem.via_size_mm,
                        drill: env.problem.via_drill_mm,
                        layers: [l_top.clone(), l_bot.clone()],
                    });
                    if vias_per_trans > 1 {
                        let extra = (env.problem.via_size_mm + 0.30).max(0.85);
                        let mut added_extra = 1;
                        for k in 0..8 {
                            if added_extra >= vias_per_trans {
                                break;
                            }
                            let ang = (k as f64) * std::f64::consts::PI / 4.0;
                            let ex = vx + extra * ang.cos();
                            let ey = vy + extra * ang.sin();
                            let snap_e = env.snap(ex, ey, &l_top);
                            let idx_top = env.idx(snap_e.0, snap_e.1, 0);
                            let idx_bot = env.idx(snap_e.0, snap_e.1, env.nz - 1);
                            if !blocked[idx_top] && !blocked[idx_bot] {
                                vias_out.push(ViaOut {
                                    net: net.to_string(),
                                    x: round4(ex),
                                    y: round4(ey),
                                    size: env.problem.via_size_mm,
                                    drill: env.problem.via_drill_mm,
                                    layers: [l_top.clone(), l_bot.clone()],
                                });
                                added_extra += 1;
                            }
                        }
                    }
                }
                run_start = cur;
                prev = cur;
                prev_dir = None;
                continue;
            }
            let d = (
                (cur.0 as isize - prev.0 as isize).signum(),
                (cur.1 as isize - prev.1 as isize).signum(),
            );
            if let Some(pd) = prev_dir {
                if d != pd {
                    let (ax, ay) = env.xy(run_start.0, run_start.1);
                    let (bx, by) = env.xy(prev.0, prev.1);
                    segments_out.push(SegmentOut {
                        net: net.to_string(),
                        layer: env.problem.layers[run_start.2].name.clone(),
                        start: [round4(ax), round4(ay)],
                        end: [round4(bx), round4(by)],
                        width,
                    });
                    run_start = prev;
                }
            }
            prev = cur;
            prev_dir = Some(d);
        }
        if (prev.0, prev.1) != (run_start.0, run_start.1) {
            let (ax, ay) = env.xy(run_start.0, run_start.1);
            let (bx, by) = env.xy(prev.0, prev.1);
            segments_out.push(SegmentOut {
                net: net.to_string(),
                layer: env.problem.layers[run_start.2].name.clone(),
                start: [round4(ax), round4(ay)],
                end: [round4(bx), round4(by)],
                width,
            });
        }
    }
}

pub fn route_board(problem: &Problem) -> Outcome {
    let started = Instant::now();
    let env = GridEnv::new(problem);
    let n_cells = env.nx * env.ny * env.nz;

    let mut segments_out = Vec::new();
    let mut vias_out = Vec::new();
    let mut routed_nets = Vec::new();
    let mut failed_nets = Vec::new();

    let mut present_occ = vec![0u16; n_cells];
    let mut history_cost = vec![0.0_f64; n_cells];

    // Phase A: Coupled differential pairs routed first along centerlines with symmetric via & return-via pairs.
    for dp in &problem.diff_pairs {
        if dp.pos_pins.len() < 2 || dp.neg_pins.len() < 2 {
            failed_nets.push(dp.pos_net.clone());
            failed_nets.push(dp.neg_net.clone());
            continue;
        }
        let pa = &dp.pos_pins[0];
        let pb = &dp.pos_pins[dp.pos_pins.len() - 1];
        let na = dp
            .neg_pins
            .iter()
            .min_by(|u, v| {
                let du = (u.x - pa.x).powi(2) + (u.y - pa.y).powi(2);
                let dv = (v.x - pa.x).powi(2) + (v.y - pa.y).powi(2);
                du.partial_cmp(&dv).unwrap_or(Ordering::Equal)
            })
            .unwrap();
        let nb = dp
            .neg_pins
            .iter()
            .min_by(|u, v| {
                let du = (u.x - pb.x).powi(2) + (u.y - pb.y).powi(2);
                let dv = (v.x - pb.x).powi(2) + (v.y - pb.y).powi(2);
                du.partial_cmp(&dv).unwrap_or(Ordering::Equal)
            })
            .unwrap();

        let ms = ((pa.x + na.x) * 0.5, (pa.y + na.y) * 0.5);
        let me = ((pb.x + nb.x) * 0.5, (pb.y + nb.y) * 0.5);
        let own: HashSet<&str> = [dp.pos_net.as_str(), dp.neg_net.as_str()]
            .into_iter()
            .collect();
        let blocked = env.compute_blocked(&own, dp.width_mm + dp.gap_mm * 0.5, dp.clearance_mm);
        let lyr_a = pa
            .layers
            .first()
            .map(|s| s.as_str())
            .unwrap_or(env.problem.layers[0].name.as_str());
        let lyr_b = pb
            .layers
            .first()
            .map(|s| s.as_str())
            .unwrap_or(env.problem.layers[0].name.as_str());
        let start_node = env.snap(ms.0, ms.1, lyr_a);
        let end_node = env.snap(me.0, me.1, lyr_b);
        let mut goal_set = HashSet::new();
        goal_set.insert(env.idx(end_node.0, end_node.1, end_node.2));
        let own_cells = HashSet::new();
        if let Some(cpath) = env.astar_path(
            start_node,
            &goal_set,
            &blocked,
            &blocked,
            &present_occ,
            &history_cost,
            &own_cells,
            4.0,
            true,
        ) {
            let half = (dp.width_mm + dp.gap_mm) * 0.5;
            let dx = me.0 - ms.0;
            let dy = me.1 - ms.1;
            let d = (dx * dx + dy * dy).sqrt().max(1e-6);
            let nx = -dy / d;
            let ny = dx / d;
            let side = if (pa.x - ms.0) * nx + (pa.y - ms.1) * ny >= 0.0 {
                1.0
            } else {
                -1.0
            };

            let mut csegs = Vec::new();
            let mut cvias = Vec::new();
            emit_simplified(
                &env,
                &dp.name,
                dp.width_mm,
                1,
                &blocked,
                std::slice::from_ref(&cpath),
                &[],
                &[],
                &mut csegs,
                &mut cvias,
            );

            // Pad fanout spurs to coupled endpoints + parallel P/N centerline shifts
            let off_p = [side * nx * half, side * ny * half];
            let off_n = [-off_p[0], -off_p[1]];
            let (sgx, sgy) = env.xy(start_node.0, start_node.1);
            let (egx, egy) = env.xy(end_node.0, end_node.1);
            let l0 = env.problem.layers[start_node.2].name.clone();
            let l1 = env.problem.layers[end_node.2].name.clone();
            segments_out.push(SegmentOut {
                net: dp.pos_net.clone(),
                layer: l0.clone(),
                start: [round4(pa.x), round4(pa.y)],
                end: [round4(sgx + off_p[0]), round4(sgy + off_p[1])],
                width: dp.width_mm,
            });
            segments_out.push(SegmentOut {
                net: dp.neg_net.clone(),
                layer: l0.clone(),
                start: [round4(na.x), round4(na.y)],
                end: [round4(sgx + off_n[0]), round4(sgy + off_n[1])],
                width: dp.width_mm,
            });
            for cs in &csegs {
                segments_out.push(SegmentOut {
                    net: dp.pos_net.clone(),
                    layer: cs.layer.clone(),
                    start: [
                        round4(cs.start[0] + off_p[0]),
                        round4(cs.start[1] + off_p[1]),
                    ],
                    end: [round4(cs.end[0] + off_p[0]), round4(cs.end[1] + off_p[1])],
                    width: dp.width_mm,
                });
                segments_out.push(SegmentOut {
                    net: dp.neg_net.clone(),
                    layer: cs.layer.clone(),
                    start: [
                        round4(cs.start[0] + off_n[0]),
                        round4(cs.start[1] + off_n[1]),
                    ],
                    end: [round4(cs.end[0] + off_n[0]), round4(cs.end[1] + off_n[1])],
                    width: dp.width_mm,
                });
            }
            segments_out.push(SegmentOut {
                net: dp.pos_net.clone(),
                layer: l1.clone(),
                start: [round4(egx + off_p[0]), round4(egy + off_p[1])],
                end: [round4(pb.x), round4(pb.y)],
                width: dp.width_mm,
            });
            segments_out.push(SegmentOut {
                net: dp.neg_net.clone(),
                layer: l1.clone(),
                start: [round4(egx + off_n[0]), round4(egy + off_n[1])],
                end: [round4(nb.x), round4(nb.y)],
                width: dp.width_mm,
            });

            // Symmetric via pairs + companion GND return vias at layer changes
            for cv in &cvias {
                vias_out.push(ViaOut {
                    net: dp.pos_net.clone(),
                    x: round4(cv.x + off_p[0]),
                    y: round4(cv.y + off_p[1]),
                    size: cv.size.min(0.4),
                    drill: cv.drill.min(0.2),
                    layers: cv.layers.clone(),
                });
                vias_out.push(ViaOut {
                    net: dp.neg_net.clone(),
                    x: round4(cv.x + off_n[0]),
                    y: round4(cv.y + off_n[1]),
                    size: cv.size.min(0.4),
                    drill: cv.drill.min(0.2),
                    layers: cv.layers.clone(),
                });
                let gnd_off = half + 0.65;
                vias_out.push(ViaOut {
                    net: problem.ground_net.clone(),
                    x: round4(cv.x + side * nx * gnd_off),
                    y: round4(cv.y + side * ny * gnd_off),
                    size: problem.via_size_mm,
                    drill: problem.via_drill_mm,
                    layers: [
                        env.problem.layers[0].name.clone(),
                        env.problem.layers[env.nz - 1].name.clone(),
                    ],
                });
                vias_out.push(ViaOut {
                    net: problem.ground_net.clone(),
                    x: round4(cv.x - side * nx * gnd_off),
                    y: round4(cv.y - side * ny * gnd_off),
                    size: problem.via_size_mm,
                    drill: problem.via_drill_mm,
                    layers: [
                        env.problem.layers[0].name.clone(),
                        env.problem.layers[env.nz - 1].name.clone(),
                    ],
                });
            }
            for &cidx in &cpath {
                present_occ[cidx] = present_occ[cidx].saturating_add(1);
            }
            routed_nets.push(dp.pos_net.clone());
            routed_nets.push(dp.neg_net.clone());
        } else {
            failed_nets.push(dp.pos_net.clone());
            failed_nets.push(dp.neg_net.clone());
        }
    }

    // Phase B: Single-ended / Power / Signal nets solved with PathFinder Negotiated Congestion.
    let active_nets: Vec<&NetSpec> = problem.nets.iter().filter(|n| n.pins.len() >= 2).collect();
    let blocked_per_net: Vec<Vec<bool>> = active_nets
        .iter()
        .map(|net| {
            let mut own = HashSet::new();
            own.insert(net.name.as_str());
            env.compute_blocked(&own, net.width_mm * 0.5, net.clearance_mm)
        })
        .collect();
    let via_blocked_per_net: Vec<Vec<bool>> = active_nets
        .iter()
        .map(|net| {
            let mut own = HashSet::new();
            own.insert(net.name.as_str());
            env.compute_blocked(&own, env.problem.via_size_mm * 0.5, net.clearance_mm + 0.04)
        })
        .collect();

    let mut net_paths: Vec<Option<Vec<Vec<usize>>>> = vec![None; active_nets.len()];
    let mut net_cells: Vec<Vec<usize>> = vec![Vec::new(); active_nets.len()];
    let net_snaps: Vec<Vec<(usize, usize, usize)>> = active_nets
        .iter()
        .map(|net| {
            net.pins
                .iter()
                .map(|p| {
                    let lyr = p
                        .layers
                        .iter()
                        .find(|l| env.layer_idx.contains_key(*l))
                        .map(|s| s.as_str())
                        .unwrap_or(env.problem.layers[0].name.as_str());
                    env.snap(p.x, p.y, lyr)
                })
                .collect()
        })
        .collect();

    let mut iters_used = 0usize;
    let mut congestion_resolved = false;
    let max_iters = problem.max_iterations.max(1);

    for iter in 0..max_iters {
        iters_used = iter + 1;
        let present_weight = 1.5 * (1.4_f64).powi(iter as i32);

        for ni in 0..active_nets.len() {
            // Skip rerouting nets that already have 0 congestion conflict after iteration 0
            if iter > 0 && net_paths[ni].is_some() {
                let conflicted = net_cells[ni].iter().any(|&c| present_occ[c] > 1);
                if !conflicted {
                    continue;
                }
                for &c in &net_cells[ni] {
                    present_occ[c] = present_occ[c].saturating_sub(1);
                }
                net_cells[ni].clear();
            }

            let net = active_nets[ni];
            let snaps = &net_snaps[ni];
            let mst_edges = pin_mst_order(&net.pins);
            let mut tree_cells: HashSet<usize> = HashSet::new();
            for &s in snaps {
                tree_cells.insert(env.idx(s.0, s.1, s.2));
            }
            let mut built_paths: Vec<Vec<usize>> = Vec::with_capacity(mst_edges.len());
            let mut net_ok = true;

            for (ia, ib) in mst_edges {
                let start = snaps[ib];
                let mut goals = tree_cells.clone();
                let start_idx = env.idx(start.0, start.1, start.2);
                let ia_idx = env.idx(snaps[ia].0, snaps[ia].1, snaps[ia].2);
                goals.remove(&start_idx);
                if goals.is_empty() {
                    goals.insert(ia_idx);
                }
                if let Some(p) = env.astar_path(
                    start,
                    &goals,
                    &blocked_per_net[ni],
                    &via_blocked_per_net[ni],
                    &present_occ,
                    &history_cost,
                    &tree_cells,
                    present_weight,
                    net.is_hsi_or_clock,
                ) {
                    for &c in &p {
                        tree_cells.insert(c);
                    }
                    built_paths.push(p);
                } else {
                    net_ok = false;
                    break;
                }
            }

            if net_ok {
                let uniq: Vec<usize> = built_paths
                    .iter()
                    .flatten()
                    .copied()
                    .collect::<HashSet<usize>>()
                    .into_iter()
                    .collect();
                for &c in &uniq {
                    present_occ[c] = present_occ[c].saturating_add(1);
                }
                net_cells[ni] = uniq;
                net_paths[ni] = Some(built_paths);
            } else {
                net_cells[ni].clear();
                net_paths[ni] = None;
            }
        }

        let overused: Vec<usize> = present_occ
            .iter()
            .enumerate()
            .filter_map(|(c, &cnt)| if cnt > 1 { Some(c) } else { None })
            .collect();
        if overused.is_empty() && net_paths.iter().all(|p| p.is_some()) {
            congestion_resolved = true;
            break;
        }
        for c in overused {
            history_cost[c] += ((present_occ[c] - 1) as f64) * 1.25;
        }
    }

    for (ni, net) in active_nets.iter().enumerate() {
        if let Some(ref paths) = net_paths[ni] {
            let conflicted = net_cells[ni].iter().any(|&c| present_occ[c] > 1);
            if conflicted && !congestion_resolved && active_nets.len() > 1 {
                failed_nets.push(net.name.clone());
                continue;
            }
            emit_simplified(
                &env,
                &net.name,
                net.width_mm,
                net.vias_per_transition,
                &via_blocked_per_net[ni],
                paths,
                &net.pins,
                &net_snaps[ni],
                &mut segments_out,
                &mut vias_out,
            );
            routed_nets.push(net.name.clone());
        } else {
            failed_nets.push(net.name.clone());
        }
    }

    Outcome {
        routed_nets,
        failed_nets,
        segments: segments_out,
        vias: vias_out,
        iterations: iters_used,
        elapsed_ms: started.elapsed().as_millis(),
        congestion_resolved,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn two_layer() -> Vec<LayerSpec> {
        vec![
            LayerSpec {
                name: "F.Cu".into(),
                cost: 1.0,
                preferred: Some("H".into()),
            },
            LayerSpec {
                name: "B.Cu".into(),
                cost: 1.5,
                preferred: Some("V".into()),
            },
        ]
    }

    #[test]
    fn routes_around_pad_obstacle() {
        let p = Problem {
            grid_mm: 0.25,
            outline: [0.0, 0.0, 12.0, 8.0],
            layers: two_layer(),
            pads: vec![PadObs {
                net: "BLK".into(),
                x: 6.0,
                y: 4.0,
                hw: 1.0,
                hh: 1.2,
                ang: 0.0,
                layers: vec!["F.Cu".into()],
            }],
            locked_tracks: vec![],
            locked_vias: vec![],
            keepouts: vec![],
            ref_voids: vec![],
            nets: vec![NetSpec {
                name: "SIG1".into(),
                width_mm: 0.2,
                clearance_mm: 0.18,
                vias_per_transition: 1,
                is_hsi_or_clock: false,
                pins: vec![
                    PinTarget {
                        x: 2.0,
                        y: 4.0,
                        layers: vec!["F.Cu".into()],
                    },
                    PinTarget {
                        x: 10.0,
                        y: 4.0,
                        layers: vec!["F.Cu".into()],
                    },
                ],
            }],
            diff_pairs: vec![],
            via_size_mm: 0.56,
            via_drill_mm: 0.254,
            max_iterations: 8,
            ground_net: "GND".into(),
        };
        let out = route_board(&p);
        assert_eq!(out.routed_nets, vec!["SIG1"]);
        assert!(out.failed_nets.is_empty());
        assert!(!out.segments.is_empty());
    }

    #[test]
    fn resolves_two_net_crossing_with_pathfinder() {
        let p = Problem {
            grid_mm: 0.25,
            outline: [0.0, 0.0, 12.0, 12.0],
            layers: two_layer(),
            pads: vec![],
            locked_tracks: vec![],
            locked_vias: vec![],
            keepouts: vec![],
            ref_voids: vec![],
            nets: vec![
                NetSpec {
                    name: "N_H".into(),
                    width_mm: 0.2,
                    clearance_mm: 0.18,
                    vias_per_transition: 1,
                    is_hsi_or_clock: false,
                    pins: vec![
                        PinTarget {
                            x: 2.0,
                            y: 6.0,
                            layers: vec!["F.Cu".into()],
                        },
                        PinTarget {
                            x: 10.0,
                            y: 6.0,
                            layers: vec!["F.Cu".into()],
                        },
                    ],
                },
                NetSpec {
                    name: "N_V".into(),
                    width_mm: 0.2,
                    clearance_mm: 0.18,
                    vias_per_transition: 1,
                    is_hsi_or_clock: false,
                    pins: vec![
                        PinTarget {
                            x: 6.0,
                            y: 2.0,
                            layers: vec!["F.Cu".into()],
                        },
                        PinTarget {
                            x: 6.0,
                            y: 10.0,
                            layers: vec!["F.Cu".into()],
                        },
                    ],
                },
            ],
            diff_pairs: vec![],
            via_size_mm: 0.56,
            via_drill_mm: 0.254,
            max_iterations: 10,
            ground_net: "GND".into(),
        };
        let out = route_board(&p);
        assert!(out.congestion_resolved);
        assert!(out.failed_nets.is_empty());
        assert_eq!(out.routed_nets.len(), 2);
    }

    #[test]
    fn diff_pair_layer_transition_emits_companion_gnd_return_vias() {
        let p = Problem {
            grid_mm: 0.25,
            outline: [0.0, 0.0, 14.0, 10.0],
            layers: two_layer(),
            pads: vec![],
            locked_tracks: vec![],
            locked_vias: vec![],
            keepouts: vec![],
            ref_voids: vec![],
            nets: vec![],
            diff_pairs: vec![DiffPairSpec {
                name: "HS".into(),
                pos_net: "HS_P".into(),
                neg_net: "HS_N".into(),
                width_mm: 0.14,
                gap_mm: 0.14,
                clearance_mm: 0.15,
                pos_pins: vec![
                    PinTarget {
                        x: 2.0,
                        y: 5.2,
                        layers: vec!["F.Cu".into()],
                    },
                    PinTarget {
                        x: 12.0,
                        y: 5.2,
                        layers: vec!["B.Cu".into()],
                    },
                ],
                neg_pins: vec![
                    PinTarget {
                        x: 2.0,
                        y: 4.8,
                        layers: vec!["F.Cu".into()],
                    },
                    PinTarget {
                        x: 12.0,
                        y: 4.8,
                        layers: vec!["B.Cu".into()],
                    },
                ],
            }],
            via_size_mm: 0.56,
            via_drill_mm: 0.254,
            max_iterations: 6,
            ground_net: "GND".into(),
        };
        let out = route_board(&p);
        assert_eq!(out.routed_nets, vec!["HS_P", "HS_N"]);
        assert!(
            out.vias.iter().any(|v| v.net == "GND"),
            "companion GND return vias required on diff-pair transition"
        );
    }

    #[test]
    fn hsi_avoids_reference_plane_split_void() {
        let p = Problem {
            grid_mm: 0.25,
            outline: [0.0, 0.0, 14.0, 12.0],
            layers: vec![LayerSpec {
                name: "F.Cu".into(),
                cost: 1.0,
                preferred: None,
            }],
            pads: vec![],
            locked_tracks: vec![],
            locked_vias: vec![],
            keepouts: vec![],
            ref_voids: vec![RectObs {
                layer: "In1.Cu".into(),
                bounds: [5.0, 4.0, 9.0, 8.0],
            }],
            nets: vec![NetSpec {
                name: "CLK".into(),
                width_mm: 0.15,
                clearance_mm: 0.15,
                vias_per_transition: 1,
                is_hsi_or_clock: true,
                pins: vec![
                    PinTarget {
                        x: 2.0,
                        y: 6.0,
                        layers: vec!["F.Cu".into()],
                    },
                    PinTarget {
                        x: 12.0,
                        y: 6.0,
                        layers: vec!["F.Cu".into()],
                    },
                ],
            }],
            diff_pairs: vec![],
            via_size_mm: 0.56,
            via_drill_mm: 0.254,
            max_iterations: 6,
            ground_net: "GND".into(),
        };
        let out = route_board(&p);
        assert_eq!(out.routed_nets, vec!["CLK"]);
        // Verify routed path detours around y in [4.0, 8.0] over the central void [5.0, 9.0]
        let detoured = out
            .segments
            .iter()
            .any(|s| s.start[1] < 4.1 || s.end[1] < 4.1 || s.start[1] > 7.9 || s.end[1] > 7.9);
        assert!(
            detoured,
            "CLK net should detour around the In1.Cu reference void"
        );
    }
}
