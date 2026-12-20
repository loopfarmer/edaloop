//! The solver against answers worked out by hand, on boards simple enough to have one.
//!
//! These run the built binary on a problem file, as edaloop does.

use serde_json::{json, Value};
use std::process::Command;
use std::sync::atomic::{AtomicUsize, Ordering};

const RHO: f64 = 1.72e-8; // ohm m, the copper resistivity the solver states
const ALPHA: f64 = 0.00393; // per C

fn run(problem: &Value) -> Value {
    // Tests run in parallel, sometimes on the same problem, so each run gets its own folder.
    static RUNS: AtomicUsize = AtomicUsize::new(0);
    let dir = std::env::temp_dir().join(format!("boardfield_test_{}_{}", std::process::id(), RUNS.fetch_add(1, Ordering::SeqCst)));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("problem.json");
    std::fs::write(&path, problem.to_string()).unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_boardfield")).arg(&path).output().expect("boardfield runs");
    assert!(out.status.success(), "boardfield failed: {}", String::from_utf8_lossy(&out.stderr));
    let results: Value = serde_json::from_slice(&out.stdout).expect("boardfield prints JSON");
    std::fs::remove_dir_all(&dir).ok();
    results[0].clone()
}

/// One straight track on F.Cu, fed at one end and loaded at the other.
fn strip(width_mm: f64, length_mm: f64, amps: f64) -> Value {
    json!({
        "bbox": [-2.0, -3.0, length_mm + 2.0, 3.0],
        "layers": [{"name": "F.Cu", "thickness_um": 35.0}, {"name": "B.Cu", "thickness_um": 35.0}],
        "dielectrics_mm": [1.5],
        "tracks": [{"layer": 0, "net": "V", "a": [0.0, 0.0], "b": [length_mm, 0.0], "w": width_mm}],
        "pads": [
            {"name": "S", "net": "V", "layers": [0], "x": 0.0, "y": 0.0, "hw": 0.25, "hh": 0.25},
            {"name": "L", "net": "V", "layers": [0], "x": length_mm, "y": 0.0, "hw": 0.25, "hh": 0.25}
        ],
        "rails": [{"net": "V", "source": "S", "loads": {"L": amps}}],
        "settings": {"dx_mm": 0.1, "levels": 4}
    })
}

#[test]
fn strip_drop_matches_rho_l_over_wt() {
    let (w, l, i) = (1.0, 10.0, 1.0);
    let o = run(&strip(w, l, i));
    assert_eq!(o["converged"], true);
    let drop_mv = o["rails"][0]["drops_mv"]["L"].as_f64().unwrap();
    let cold_mv = RHO * (l * 1e-3) / (w * 1e-3 * 35e-6) * i * 1e3;
    // Copper heats and its resistance rises, so the drop sits between cold and the hottest point's value.
    let rise = o["hotspot"]["rise_c"].as_f64().unwrap();
    let hot_mv = cold_mv * (1.0 + ALPHA * rise);
    assert!(
        drop_mv > cold_mv * 0.97 && drop_mv < hot_mv * 1.03,
        "drop {drop_mv:.3} mV, hand calculation {cold_mv:.3} mV cold to {hot_mv:.3} mV at the hotspot"
    );
}

#[test]
fn twice_the_width_gives_half_the_drop() {
    let narrow = run(&strip(1.0, 10.0, 1.0))["rails"][0]["drops_mv"]["L"].as_f64().unwrap();
    let wide = run(&strip(2.0, 10.0, 1.0))["rails"][0]["drops_mv"]["L"].as_f64().unwrap();
    let ratio = narrow / wide;
    // A little over 2: the narrow track runs hotter.
    assert!(ratio > 1.95 && ratio < 2.15, "narrow/wide drop ratio {ratio:.3}");
}

#[test]
fn heat_and_current_balance() {
    let o = run(&strip(1.0, 10.0, 1.0));
    let rail = &o["rails"][0];
    assert!(rail["balance_error_pct"].as_f64().unwrap().abs() < 0.1, "current balance {}", rail["balance_error_pct"]);
    assert!(o["energy_error_pct"].as_f64().unwrap().abs() < 1.0, "energy balance {}", o["energy_error_pct"]);
    // Joule heat in the copper is the drop times the current, and it's all the heat there is.
    let p_drop = rail["drops_mv"]["L"].as_f64().unwrap() * 1e-3 * 1.0;
    let heat = o["heat_in_w"].as_f64().unwrap();
    assert!((heat - p_drop).abs() < 0.01 * p_drop, "heat in {heat} W, I*V {p_drop} W");
}

#[test]
fn no_current_no_rise() {
    let o = run(&strip(1.0, 10.0, 0.0));
    assert!(o["hotspot"]["rise_c"].as_f64().unwrap().abs() < 1e-6, "rise {} C with no current", o["hotspot"]["rise_c"]);
}

#[test]
fn non_power_of_two_thermal_ratio_converges_and_conserves_energy() {
    for thermal_dx in [0.15, 0.25] {
        let mut problem = strip(1.0, 10.0, 1.0);
        problem["settings"] = json!({"dx_mm": 0.05, "thermal_dx_mm": thermal_dx, "levels": 4});
        let o = run(&problem);
        assert_eq!(o["converged"], true, "thermal_dx={thermal_dx}");
        let err = o["energy_error_pct"].as_f64().unwrap().abs();
        assert!(err < 1.0, "thermal_dx={thermal_dx} energy balance {err}");
    }
}

/// The GPU solver must agree with the CPU one. It skips, with a notice, where there is no GPU, as on CI.
#[test]
fn gpu_agrees_with_cpu() {
    static RUNS: AtomicUsize = AtomicUsize::new(0);
    let dir = std::env::temp_dir().join(format!("boardfield_gpu_{}_{}", std::process::id(), RUNS.fetch_add(1, Ordering::SeqCst)));
    std::fs::create_dir_all(&dir).unwrap();
    let path = dir.join("problem.json");
    std::fs::write(&path, strip(1.0, 10.0, 1.0).to_string()).unwrap();
    let out = Command::new(env!("CARGO_BIN_EXE_boardfield")).arg(&path).args(["--backend", "both"]).output().unwrap();
    std::fs::remove_dir_all(&dir).ok();
    if out.status.code() == Some(3) {
        println!("NOTICE: skipping, no GPU adapter: {}", String::from_utf8_lossy(&out.stderr).trim());
        return;
    }
    assert!(out.status.success(), "boardfield failed: {}", String::from_utf8_lossy(&out.stderr));
    let results: Value = serde_json::from_slice(&out.stdout).unwrap();
    let (cpu, gpu) = (&results[0], &results[1]);
    // The GPU result names its graphics API (vulkan, metal, ...), never "cpu".
    assert_eq!(cpu["backend"].as_str(), Some("cpu"));
    assert_ne!(gpu["backend"].as_str(), Some("cpu"));
    let read = |o: &Value| (o["rails"][0]["drops_mv"]["L"].as_f64().unwrap(), o["hotspot"]["rise_c"].as_f64().unwrap());
    let ((d_cpu, r_cpu), (d_gpu, r_gpu)) = (read(cpu), read(gpu));
    // The GPU sweeps in single precision, so allow 1%.
    assert!((d_gpu - d_cpu).abs() < 0.01 * d_cpu, "drop: cpu {d_cpu} mV, gpu {d_gpu} mV");
    assert!((r_gpu - r_cpu).abs() < 0.01 * r_cpu.max(0.1), "rise: cpu {r_cpu} C, gpu {r_gpu} C");
}

#[test]
fn stacked_vias_obey_their_spans_and_barrel_resistance() {
    let mut p = strip(1.0, 1.0, 1.0);
    p["layers"] = json!(["F", "In1", "In2", "B"].map(|name| json!({"name":name,"thickness_um":35.0})));
    p["dielectrics_mm"] = json!([0.1, 1.2, 0.2]);
    p["tracks"] = json!([]);
    p["pads"][1]["x"] = json!(0.0);
    p["pads"][1]["layers"] = json!([3]);
    // Contact only the four barrel cells so the reference excludes pad spreading resistance.
    for pad in p["pads"].as_array_mut().unwrap() {
        pad["hw"] = json!(0.09);
        pad["hh"] = json!(0.09);
    }
    let via = |a, b| json!({"net":"V","x":0.0,"y":0.0,"size":0.4,"drill":0.2,"span":[a,b]});
    p["vias"] = json!([via(0, 1), via(2, 3)]);
    assert_eq!(run(&p)["rails"][0]["unreached"], json!(["L"]));
    p["vias"] = json!([via(0, 1), via(1, 2), via(2, 3)]);
    let result = run(&p);
    let drop = result["rails"][0]["drops_mv"]["L"].as_f64().unwrap();
    let area = std::f64::consts::PI * (125e-6_f64.powi(2) - 100e-6_f64.powi(2));
    let expected = RHO * 1.5e-3 / area * 1e3;
    assert!((drop / expected - 1.0).abs() < 0.02, "{drop} versus {expected}");
    for v in p["vias"].as_array_mut().unwrap() {
        v["copper_filled"] = json!(true);
    }
    let filled = run(&p)["rails"][0]["drops_mv"]["L"].as_f64().unwrap();
    assert!((filled / drop - 0.36).abs() < 0.01);
}

#[test]
fn outline_poly_and_thermal_sink_constrain_and_cool_board() {
    let mut base = strip(1.0, 1.0, 1.0);
    base["bbox"] = json!([0.0, 0.0, 20.0, 20.0]);
    base["tracks"] = json!([]);
    base["rails"] = json!([]);
    base["parts"] = json!([{"name": "U1", "layer": 0, "x": 5.0, "y": 5.0, "hw": 1.0, "hh": 1.0, "watts": 0.5}]);
    let full_rise = run(&base)["hotspot"]["rise_c"].as_f64().unwrap();

    // L-shaped outline keeps only the heated area + arms (smaller area -> higher rise if no sink).
    let mut lshape = base.clone();
    lshape["outline_polys"] = json!([[[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [20.0, 10.0], [20.0, 20.0], [0.0, 20.0]]]);
    let lshape_rise = run(&lshape)["hotspot"]["rise_c"].as_f64().unwrap();
    assert!(lshape_rise > full_rise, "expected cut-away outline ({lshape_rise:.2} C) hotter than full rect ({full_rise:.2} C)");

    // Adding a strong chassis mounting sink right near U1 lowers the peak temperature rise.
    let mut cooled = lshape.clone();
    cooled["thermal_sinks"] = json!([{"name": "H1", "x": 5.0, "y": 5.0, "radius_mm": 2.0, "h_w_m2k": 500.0}]);
    let cooled_rise = run(&cooled)["hotspot"]["rise_c"].as_f64().unwrap();
    assert!(cooled_rise < lshape_rise * 0.8, "expected mounting sink ({cooled_rise:.2} C) to cool board below {lshape_rise:.2} C");
}
