use boardroute::{route_board, Problem};

fn main() {
    let args: Vec<String> = std::env::args().collect();
    if args.len() < 2 || args[1] == "--help" {
        eprintln!("usage: boardroute problem.json [-o result.json]");
        std::process::exit(2);
    }
    let out_path = args
        .iter()
        .position(|a| a == "-o")
        .and_then(|i| args.get(i + 1))
        .cloned();
    let text = std::fs::read_to_string(&args[1]).unwrap_or_else(|e| {
        eprintln!("boardroute: {}: {e}", args[1]);
        std::process::exit(2);
    });
    let problem: Problem = serde_json::from_str(&text).unwrap_or_else(|e| {
        eprintln!("boardroute: bad problem json: {e}");
        std::process::exit(2);
    });
    let outcome = route_board(&problem);
    let serialized = serde_json::to_string_pretty(&outcome).unwrap_or_else(|e| {
        eprintln!("boardroute: serialize failed: {e}");
        std::process::exit(2);
    });
    if let Some(p) = out_path {
        std::fs::write(&p, serialized).unwrap_or_else(|e| {
            eprintln!("boardroute: write {p}: {e}");
            std::process::exit(2);
        });
    } else {
        println!("{serialized}");
    }
    if !outcome.failed_nets.is_empty() {
        std::process::exit(1);
    }
}
