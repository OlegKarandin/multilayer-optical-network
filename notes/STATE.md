# State: multilayer-optical-network (the simulator)

_Updated 2026-12-15. Rewrite this file as things change; keep it under ~60 lines._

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
- Local `master`, not pushed: the notes, fixes for the 13 reviewed bugs, repaired tests, and a rebuilt
  `german_17` (88 demands on 28 lightpaths). Version is still 0.2.3.
- Self-check mode is finished on branch `self-check`, not merged. The model tests its own consistency after
  every change, failure, recompute and solver answer, and stops at the first broken rule. Brought back one at a
  time, 6 of 7 old bugs were caught (measured). It cannot see a wrong "no solution" or a wrong status word.
- It also led to eight problems in the present code, none fixed. The main ones: `solve_allocation` ignores a
  demand's `avoid`; a pair called disjoint can sit inside one risk group that names a lightpath;
  `solve_allocation` can say `solution` for a lightpath that is down. Script: `found.py`, see the last table.
  The user confirmed as bugs: hidden protection shortfall, IP link between wrong sites, forgotten failure.
- The server uses v0.2.3, without any of this. The local folder still has the old name: close everything open
  in it, then run `rename-simulator-folder.ps1` in the parent folder.

## Next
1. Merge `self-check`, then fix the eight problems.
2. Make two-way lightpaths real, then rebuild `german_17` once: wavelength occupied in both directions, in slot
   booking and signal quality (`german_17` breaks this in 3 places, measured), and the full data rate in each
   direction. Then set `WAVELENGTH_TAKEN_IN_BOTH_DIRECTIONS = True` in `model/self_check.py`.
3. More bug hunts, each from a different angle, starting with random sequences of operations.
4. Push, let GitHub test the installed package, release 0.3.0.
5. The server stays on v0.2.3 for now: moving means rebuilding the client's saved networks.

## Waiting for the user
1. Merge `self-check`, and fix the eight problems before the two-way change? Recommended.
2. Push and release 0.3.0 after the steps above? It needs a temporary bypass of the branch protection.
3. Write the postponed test comparing our GNPy adapter with GNPy run directly? Recommended; slow, opt-in.
4. Give `german_17` shared-risk groups (SRLGs)? It has none. Cost: inventing or sourcing them, and a rebuild.

## How to run and check
- Tests: `conda run -n multilayer-optical-mcp python -m pytest tests/`. They import this checkout's `src/`;
  GitHub tests the installed package instead. Scripts outside pytest need `PYTHONPATH=src`.
- Full suite on `self-check`: 935 passed, 2 skipped, 61 s; 57 s with `OPTICAL_NET_SELF_CHECK=0` (measured
  2026-12-15).
- The 2 skipped tests need `OPTICAL_NET_RUN_GNPY_E2E=1`; they build a network with real GNPy.
- Lint: `conda run -n multilayer-optical-mcp python -m ruff check .` (clean, 2026-12-15).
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
