# Decisions and rejected ideas: multilayer-optical-network

_One or two lines each, newest first within a section. Source = where the decision is recorded. The standing
design rules are in `CLAUDE.md` and are not repeated here. "Project memory" = Claude's local notes._

## Decisions in force
- 2026-12-16 — A lightpath carries at most one IP link; a second one is refused. Why: each link got the full data
  rate, and with one router per site two links describe nothing that one does not. Two client ports with fixed
  rates would be the realistic extension if a study ever has several routers at a site. Source: user.
- 2026-12-16 — Write the test that compares the adapter with GNPy run directly (postponed on 2026-08-04). Why: the
  random-operation hunt checks the bookkeeping, not the GNPy numbers. Source: user.
- 2026-12-15 — Failing a site by its name (`B`) means failing its ROADM (`roadm_B`), and failing an unknown name is
  an error. Why: both reported "nothing went down", so a typo looked like a harmless failure. Source: user.
- 2026-12-15 — Each direction of an IP link has its lightpath's full data rate. Why: the two directions are
  separate signals on separate fibres, and demands are already one-way. Source: user.
- 2026-12-15 — A lightpath occupies its wavelength in both directions. Why: it carries traffic both ways, so
  both fibres are lit. Source: user.
- 2026-12-15 — The simulator gets a self-check mode, built before the next bug hunt: it tests its own
  consistency and stops at the first broken rule. Source: user. On in tests, off in normal use (Claude's
  proposal).
- 2026-12-15 — A lightpath carries traffic both ways: a demand B to A may reuse a lightpath lit A to B. Why: IP
  links are already two-way. Source: user.
- 2026-12-15 — "Link-disjoint" paths may share a ROADM site; only "node" forbids it. Source: user.
- 2026-12-15 — If only the return-direction fibre fails, the lightpath goes down. Why: degrading that fibre
  already takes it down. Source: user.
- 2026-12-15 — The server moves to simulator v0.2.3, and the local folder takes the repository's name. Source:
  user.
- 2026-12-15 — Local tests run against the checkout; GitHub still tests the installed package. Why: edits
  were not being tested locally, while the installed run catches data files missing from a release.
  Source: user asked for the fix; the GitHub half keeps commit `33450c6`'s intent.
- 2026-08-24 — `docs/` (plans, designs, investigations) stays out of git; only code and main documents are
  committed. Source: commit `f2ff8d2`; user's global instructions.
- 2026-08-15 — Simulator and tool server are separate repositories; the server pins a simulator tag. Why:
  reuse the simulator without MCP, keep each repo small. Source: repo-split plan; project memory.
- 2026-08-05 — The optical layer is usable without the IP layer (`OpticalNetworkModel`, extended by
  `NetworkModel`). Why: another project needs the physics without IP traffic. Source: project memory.
- 2026-08-04 — A single live change (add, remove or re-mode a lightpath) is refused only if it harms
  *other* assets. Its own direct effects (its mode becomes infeasible, its traffic drops) are reported, not
  blocked. Why: tearing down an in-use lightpath can be intended. Enforced in the server. Source: user,
  project memory.
- 2026-08-04 — Restoration brings back the working path only and flags `protection_pending`; re-protecting
  is a separate second step by the caller. Source: user, project memory.
- 2026-08-04 — The disjointness `level` has no effect under the `srlg` and `risk_group` bases, and results
  say so (`level_applied`). Source: user agreed, project memory.
- 2026-07-24 — Transponders at regeneration nodes are assumed unlimited when validating and committing. Why:
  planning spare transponders is a problem of its own. `solve_allocation` can still limit them
  (`spare_inventory`). Source: open-work list of 2026-07-19, section 5.
- 2026-07-24 — Signal quality is probed with one reference mode, not once per candidate mode. Source:
  open-work list, section 6.
- 2026-07-24 — `avoid.risk_groups` matches runtime risk groups only; SRLGs go under `avoid.srlgs`. Source:
  open-work list, section 6.
- 2026-07-23 — New lightpaths are accepted as if the fibre were fully loaded (`FillPolicy.FULL` is the
  default); tests that need the actual load ask for it. Why: the chosen mode stays feasible as the network
  fills. Source: user, project memory.
- 2026-07-14 — Building a loaded network is an offline job, never a server tool. Why: the server works on a
  network that is already operating. Source: user corrected the first draft, project memory.
- 2026-07-10 — Every transceiver sits behind a ROADM, in tests too ("a transceiver without the ROADM is
  nonsense, even for a test"). In general, prefer the physically faithful model to a shortcut that gives
  the same number. Source: user, project memory.

## Rejected or tried and failed (do not propose again without new evidence)
- 2026-08-23 — Replacing NetworkX's shortest-path search with SciPy's. Why not: measured at 0.4x the speed
  on our graph. Source: wavelength-layer design, section 10.
- 2026-08-07 — A state file holding the whole physical layer, or a replayable list of operations. Why not:
  the first duplicates the topology file; the second needs a new plan operation only for its own loader.
  Source: state-file design.
- 2026-08-04 — Making the disjointness `level` filter SRLGs or risk groups. Why not: some levels would then
  miss real shared risk. Use `basis="union"`. Source: user agreed, project memory.
- 2026-08-04 — Refusing a single live change on *any* violation. Why not: it blocked legitimate operations
  (two existing tests broke). Source: project memory.
- 2026-07-28 — Another small patch to the disjoint-path search in `solvers.py`. Why not: three patches in a
  row each introduced a new wrong answer. If it must change, redesign it to try the least-shared
  combinations first. Source: project memory.
- 2026-07-24 — Tracking two ideas as open work: a fast approximation of fibre nonlinearity, and the
  Suurballe/Bhandari algorithms for guaranteed disjoint pairs. Source: user asked to drop both, open-work
  list header.
