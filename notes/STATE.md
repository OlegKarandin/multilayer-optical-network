# State: multilayer-optical-network (the simulator)

_Updated 2026-12-16. Rewrite this file as things change; keep it under ~60 lines._

## What this project is
Can one consistent model answer questions that cross the IP layer and the optical layer, such as "does this
fibre problem break that service's protection"? The code is an in-memory network simulator: GNPy computes
signal quality, solvers route and place traffic, and every change is checked on a copy before it is applied.

It is the bottom of a chain of three repositories:
```
agentic-optical-reoptimization   LLM agent + benchmark (local folder: storm-reoptimizer)
            | calls tools of
multilayer-optical-mcp           tool server (local folder: multilayer-optical-mcp-server)
            | installs, by git tag
multilayer-optical-network       THIS repo (local folder: multilayer-optical-mcp, the old name)
```

## Now
- Local `master`, not pushed: the notes, fixes for the 13 reviewed bugs, repaired tests, the self-check mode
  (the model tests its own consistency and stops at the first broken rule), and fixes for the eight problems
  found while writing it. Version is still 0.2.3.
- Branch `two-way-lightpaths`, not merged: a lightpath now occupies its wavelength in both directions, and
  each direction of an IP link has the full data rate. `german_17` is rebuilt: the same 88 demands on 23
  lightpaths instead of 28, and the 3 wavelength clashes it had are gone (measured).
- The server uses v0.2.3, without any of this. The local folder still has the old name: close everything open
  in it, then run `rename-simulator-folder.ps1` in the parent folder.

## Next
1. Merge `two-way-lightpaths`.
2. More bug hunts, each from a different angle, starting with random sequences of operations.
3. Push, let GitHub test the installed package, release 0.3.0.
4. The server stays on v0.2.3 for now: moving means rebuilding the client's saved networks.
   To move, the server needs:
   - load per direction: `offered_load_per_link` and `reserved_capacity_per_link` are gone, replaced by
     `offered_load_per_direction` and `reserved_per_direction` (it stops at import until this is done);
   - its own clash check, `_occupied_slot_error`, to count the return lines (`two_way_lines`);
   - `test_inject_failure_tool_unknown_asset_does_not_down_lightpath` to expect an error. With the two old
     functions stood in for, the other 95 tests pass (measured).

## Waiting for the user
1. Merge `two-way-lightpaths` into local `master`? Recommended.
2. Push and release 0.3.0 after the steps above? It needs a temporary bypass of the branch protection.
3. Write the postponed test comparing our GNPy adapter with GNPy run directly? Recommended; slow, opt-in.
4. Give `german_17` shared-risk groups (SRLGs)? It has none. Cost: inventing or sourcing them; the rebuild
   itself takes seconds.

## How to run and check
- Tests: `conda run -n multilayer-optical-mcp python -m pytest tests/`. They import this checkout's `src/`;
  GitHub tests the installed package instead. Scripts outside pytest need `PYTHONPATH=src`.
- Full suite: 1000 passed, 2 skipped, 46 s (measured 2026-12-16). `OPTICAL_NET_SELF_CHECK=0` runs it without
  the self-check.
- The 2 skipped tests need `OPTICAL_NET_RUN_GNPY_E2E=1`; they build a network with real GNPy
  (passed 2026-12-16).
- Lint: `conda run -n multilayer-optical-mcp python -m ruff check .` (clean, 2026-12-16).
- Before installing this repo into another environment, delete its `build/` folder: a leftover one once
  shipped old code that made every margin 0.5 dB too high.

## Where things are
| What | Where |
|---|---|
| Current code | `master` |
| Design rules and module map | `CLAUDE.md` |
| Reference network and its prebuilt state | `src/multilayer_optical_network/data/` |
| Old plans, designs, measurements | `docs/` (local only, not in git) |
| Bug hunt and test review of 2026-12-15 | `docs/reviews-2026-12-15/` (local only) |
| The eight problems, shown by a script | `docs/reviews-2026-12-15/self-check-findings/` (local only) |
