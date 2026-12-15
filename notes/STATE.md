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
- Version 0.2.3. The notes, corrected documents and the test-path fix are merged into local `master`
  (2026-12-15), not pushed.
- The server uses simulator v0.2.3 since 2026-12-15 (server pull request 6, merged).
- Two reviews finished 2026-12-15; reports and scripts in `docs/reviews-2026-12-15/` (local only). Nothing is
  fixed yet. Bugs: 13 demonstrated, in routing, protection and plan validation. Tests: one file takes 509
  of 516 s (measured); 11 groups of tests cannot catch what they claim.
- The local folder is to be renamed to `multilayer-optical-network`: close everything open in it, then run
  `rename-simulator-folder.ps1` in the parent folder.

## Next
1. Fix the confirmed bugs, each with a test that fails first; start with routing over failed fibres.
2. Speed up `test_layer_dominance_equivalence.py`, then repair the ineffective tests.
3. Before the server moves to a version with these fixes, check that the storm benchmark's answers hold.

## Waiting for the user
1. Push local `master`? It is protected, so it needs a pull request or a temporary bypass. GitHub's full test
   run only happens after that.
2. Write the postponed test that compares our GNPy adapter with GNPy run directly? Recommended: today's
   tests compare the adapter with itself, and that let two physics bugs through before the 2026-07-27
   audit. Cost: a slow test, best kept opt-in.
3. Give `german_17` shared-risk groups (SRLGs)? It has none, so no test on this network exercises
   "SRLG-disjoint at design time". Cost: the groups must be invented or sourced, and the state file rebuilt.

4. Three findings may be modelling choices: failing only the return fibre does not take a lightpath down;
   "link" disjointness also counts shared ROADMs; a lightpath carries new traffic in one direction only.

## How to run and check
- Tests: `conda run -n multilayer-optical-mcp python -m pytest tests/`. They import this checkout's `src/`;
  GitHub tests the installed package instead. Scripts outside pytest need `PYTHONPATH=src`.
- Full suite: 733 passed, 2 skipped, 8.6 min on GitHub (measured, 2026-11-29, commit `0883a5e`). It took
  over 10 min on the laptop: run only the relevant test files locally and leave the full run to GitHub.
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
| Last full list of open work, 2026-07-25 | `git show f2ff8d2^:docs/2026-07-19-open-todos.md` |
