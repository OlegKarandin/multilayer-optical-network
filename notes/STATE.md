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
- Merged into local `master` 2026-12-15, not pushed: the notes, fixes for all 13 reviewed bugs (routing under
  failures, protected pairs, reserved capacity, multi-step repair plans), repaired tests, and a rebuilt
  `german_17` (same 88 demands on 28 lightpaths instead of 46). Version is still 0.2.3.
- The server uses v0.2.3, without these fixes. Its 96 tests pass against the new code (measured locally).
- The local folder is to be renamed to `multilayer-optical-network`: close everything open in it, then run
  `rename-simulator-folder.ps1` in the parent folder.

## Next
1. Self-check mode: the model tests its own consistency. Handed to a separate session; nothing written yet.
2. Make a lightpath occupy its wavelength in both directions, in slot booking and in signal quality (the return
   direction now uses the forward fibre's channels). Then rebuild `german_17`, which breaks this rule in 3
   places (measured), once the data-rate question below is settled.
3. More bug hunts, each from a different angle, starting with random sequences of operations.
4. Push, let GitHub test the installed package (not checked locally: the install failed), release 0.3.0.
5. Before the server moves to it, recheck the storm benchmark's answers: routing menus change.

## Waiting for the user
1. Push and release 0.3.0 after the steps above? It needs a temporary bypass of the branch protection.
2. Write the postponed test that compares our GNPy adapter with GNPy run directly? Recommended: today's tests
   compare the adapter with itself, which once let two physics bugs through. Cost: a slow, opt-in test.
3. Give `german_17` shared-risk groups (SRLGs)? It has none. Cost: inventing or sourcing them, and a rebuild.
4. Give each direction of an IP link the full data rate, instead of one shared figure? Recommended: yes, before
   the release. 12 of `german_17`'s 28 links would go from full to not full (measured, with reserved traffic).

## How to run and check
- Tests: `conda run -n multilayer-optical-mcp python -m pytest tests/`. They import this checkout's `src/`;
  GitHub tests the installed package instead. Scripts outside pytest need `PYTHONPATH=src`.
- Full suite: 747 passed, 2 skipped, 35-60 s on the laptop (measured 2026-12-15).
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
| Last full list of open work, 2026-07-25 | `git show f2ff8d2^:docs/2026-07-19-open-todos.md` |
