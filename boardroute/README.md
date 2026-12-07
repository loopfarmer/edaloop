# boardroute

Native Rust multi-layer octilinear PCB router using PathFinder negotiated-congestion A*.

Routes power, HSI, clock, and signal nets around rotated rectangular pad obstacles, locked RF copper, ground vias, and keepouts while pricing reference-plane splits, 3W crosstalk proximity, coupled differential pairs, companion ground return vias, and multi-via transitions in one pass.

```bash
cargo test --locked
cargo build --release --locked
./target/release/boardroute problem.json -o result.json
```

`edaloop` invokes `boardroute` through `edaloop route --by-class --router boardroute` and applies the resulting segments and vias atomically with `BoardEditor`. Exit status is `0` when every net routes cleanly, `1` if one or more nets fail to resolve, and `2` on invalid CLI arguments or malformed input JSON.
