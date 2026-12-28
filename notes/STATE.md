# State: multilayer-optical-network (the simulator)

_Updated 2026-12-28. Rewrite this file as things change; keep it under ~60 lines._

## What this project is
Can one consistent model answer questions that cross the IP layer and the optical layer, such as "does this
fibre problem break that service's protection"? The code is an in-memory network simulator: GNPy computes
signal quality, solvers route and place traffic, and every change is checked on a copy before it is applied.
It is the bottom of a chain of three repositories:
```
agentic-optical-reoptimization   LLM agent + benchmark (local folder: storm-reoptimizer)
multilayer-optical-mcp           tool server (local folder: multilayer-optical-mcp-server)
multilayer-optical-network       THIS repo (local folder: multilayer-optical-mcp, the old name)
```

## Now
- Version 0.4.0 (2026-12-28). New: the real network (`model/real_network.py`), a sealed second network with hidden
  losses and failures that can be measured and changed but not looked into. Nothing else changed in how results are calculated.
- Version 0.3.0 (2026-12-16). New since 0.2.3: fixes for the 13 reviewed bugs and 24 later ones, the self-check
  mode (the model tests its own consistency), two-way lightpaths, the random-operation hunt, the comparison with GNPy
  run directly (they agree to 0.0001 dB), one IP link per lightpath, mixed symbol rates, the brute-force route test, the notes.
- Also in it, the faults found through the server: a failed lightpath stays down when its mode or a neighbour changes;
  misspelt constraints and plan keys, unknown group names, lightpaths without a line and negative noise figures are
  refused; a failed `inject_degradation` changes nothing; `protection_pending` has a test.
- Known and not fixed: a network built by hand without a wavelength grid accepts a frequency between two channels
  (loaded networks have the grid).
- The server moves to 0.4.0 with this release. The storm client is on 0.3.0, pinned to server commit `50f5b56`.
- The local folder still has the old name: close everything in it, then run `rename-simulator-folder.ps1` one level up.

## Next
Not scheduled: keeping the routing graph between calls (9% of a repeated call, measured 2026-08-23; a stale graph
   would give wrong answers); naming which neighbouring channel caused a margin loss.

## Waiting for the user
1. Give `german_17` shared-risk groups (SRLGs)? It has none; they would have to be invented or sourced.

## How to run and check (all with `conda run -n multilayer-optical-mcp python -m ...`)
- `pytest tests/`: 1179 passed, 2 skipped, 100 s (measured 2026-12-28). Tests import this checkout's `src/`; scripts need `PYTHONPATH=src`.
  2 skipped tests build with real GNPy: `OPTICAL_NET_RUN_GNPY_E2E=1` (passed 2026-12-28). GitHub never runs them, and
  one is the only check of the 0.23 dB error bound.
- Longer hunts: `tests.random_operations 0 300 40 --slots 4` (4 minutes);
  `tests.model.test_routes_against_brute_force 1000 5000` (2.5 minutes; nothing found).
- Lint: `ruff check .`
- Before installing this repo elsewhere, delete its `build/` folder: an old one once shipped outdated code.
