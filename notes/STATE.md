# State: multilayer-optical-network (the simulator)

_Updated 2026-12-16. Rewrite this file as things change; keep it under ~60 lines._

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
- Local `master`, not pushed, still version 0.2.3: fixes for the 13 reviewed bugs and 24 later ones, the self-check
  mode (the model tests its own consistency), two-way lightpaths, the random-operation hunt, the comparison with GNPy
  run directly (they agree to 0.0001 dB), the notes.
- Branch `one-link-per-lightpath`, not merged: a second IP link on a lightpath is refused. No saved network has one.
- Branch `notes/old-documents`, on top of it: the old documents' content in these notes, and the brute-force test.
- Known and not fixed:
  - neighbours with other symbol rates are computed wrong by 0.1-0.3 dB (question 2); the packaged modes share one;
  - changing the mode of a failed lightpath brings its traffic back until the next recompute: cutting `fiber_0_1_0`
    drops 4 services, after the change only 2 (measured). Plan validation and the server recompute at once;
  - `protection_pending` has no test: always answering "no" passes the suite (measured).
- The local folder still has the old name: close everything in it, then run `rename-simulator-folder.ps1` one level up.

## Next
1. Merge `one-link-per-lightpath`, then `notes/old-documents`.
2. Clean codes such as "S4-4" and "Task A6", and references to removed documents, out of the code comments.
3. Fix the mode change of a failed lightpath; test `protection_pending`.
   Also, found through the server (details and snippets: `docs/open-bugs-2026-12-16/`, local only): a lightpath without
   any line is accepted; `inject_degradation` can fail and leave its change applied, and accepts a negative noise
   figure; a plan without `ops` counts as empty; misspelt `avoid` keys and unknown `level` values are ignored.
4. Push, let GitHub test the installed package, release 0.3.0.
5. The server stays on v0.2.3 for now: moving means rebuilding the client's saved networks.
   To move, the server needs:
   - `offered_load_per_direction` and `reserved_per_direction` instead of the two `..._per_link` functions;
   - the return lines (`two_way_lines`) in its own clash check, `_occupied_slot_error`;
   - `test_inject_failure_tool_unknown_asset_does_not_down_lightpath` to expect an error.
6. Not scheduled: keeping the routing graph between calls (9% of a repeated call, measured 2026-08-23; a stale graph
   would give wrong answers); naming which neighbouring channel caused a margin loss.

## Waiting for the user
1. Merge the two branches into local `master`? Recommended.
2. Mixed symbol rates in one network: build it now, or wait until a study needs it? The recompute, the solvers and the
   caches all assume one rate.
3. Push and release 0.3.0? It needs a temporary bypass of the branch protection.
4. Give `german_17` shared-risk groups (SRLGs)? It has none; they would have to be invented or sourced.

## How to run and check (all with `conda run -n multilayer-optical-mcp python -m ...`)
- `pytest tests/`: 1049 passed, 2 skipped, 70-100 s (measured 2026-12-16). Tests import this checkout's `src/`; scripts need `PYTHONPATH=src`.
  2 skipped tests build with real GNPy: `OPTICAL_NET_RUN_GNPY_E2E=1` (passed 2026-12-16). GitHub never runs them, and
  one is the only check of the 0.23 dB error bound.
- Longer hunts: `tests.random_operations 0 300 40 --slots 4` (4 minutes);
  `tests.model.test_routes_against_brute_force 1000 5000` (2.5 minutes; nothing found).
- Lint: `ruff check .`
- Before installing this repo elsewhere, delete its `build/` folder: an old one once shipped outdated code.
