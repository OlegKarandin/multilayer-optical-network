# Decisions and rejected ideas: multilayer-optical-network

_One or two lines each, newest first within a section. Source = where the decision is recorded. The standing
design rules are in `CLAUDE.md` and are not repeated here. "Project memory" = Claude's local notes._

_The plans, designs, findings, reviews and work logs named as sources were removed on 2026-12-16; what mattered is in
these notes. Those dated up to 2026-07-19, with the open-work list and the inspection roadmap, can still be read in git
history: `git ls-tree -r --name-only f2ff8d2^ docs/` lists them, `git show f2ff8d2^:docs/...` prints one. Later ones
are gone._

## Decisions in force
- 2026-12-16 — An SRLG or risk-group name in `avoid` that the network does not have is an error. Why: ignored, a typo
  means "avoid nothing"; the same rule as for failing an unknown name. Source: user.
- 2026-12-16 — Version 0.3.0 is released, after the code comments were cleaned. Source: user.
- 2026-12-16 — Lightpaths with different symbol rates may share a network. Signal quality is probed once per symbol
  rate, among neighbours of the slowest mode (before, 2026-07-24: with one mode for all). Why: a slow neighbour
  disturbs more, so ignoring it was too optimistic. Source: user; the worst-case rule is Claude's proposal.
- 2026-12-16 — A lightpath carries at most one IP link; a second one is refused. Why: each link got the full data
  rate, and with one router per site two links describe nothing that one does not. Two client ports with fixed
  rates would be the realistic extension if a study ever has several routers at a site. Source: user.
- 2026-12-16 — The old documents in `docs/` and the old work logs are removed, after their content was moved to these
  notes. Source: user.
- 2026-12-16 — The three scripts that compared the path solvers with brute force became a test
  (`tests/model/test_routes_against_brute_force.py`). Why: nothing else checks whether these solvers miss a route.
  Source: user.
- 2026-12-16 — Code comments hold no codes such as "S4-4" or "Task A6", only the reason in words (cleaned out
  2026-12-16). Why: only the removed documents explained them. Source: user.
- 2026-12-16 — The server moves to 0.3.0; the storm client stays on v0.2.3. Why: moving the client means rebuilding its
  saved networks. Source: user.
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
- 2026-08-23 — Every feasibility check holds back 0.5 dB (the design margin). Why: real systems do, the model had
  none, and it covers the error of estimated signal quality, so it must stay above 0.23 dB. Cost in total capacity,
  measured on 174 decisions on `german_17`: 1.4% at 0.2 dB, 3.0% at 0.5, 5.6% at 1, 11.9% at 2; no route became
  impossible. Source: design of 2026-08-23, merged as pull request 6.
- 2026-08-23 — While packing demands, routes are compared by an estimated signal quality, and only the lightpath that
  is taken is computed exactly. Why: GNPy was 88-92% of the run time, and most of the computed routes were
  thrown away. Source: findings of 2026-08-20 and design of 2026-08-23, merged as pull request 6.
- 2026-08-23 — The routing graph gets one wavelength layer per useful pattern of free wavelengths, not one per
  wavelength; the wavelength is picked afterwards, lowest free first. Why: the search spent half its work on copies of
  one route. `german_17`: 175 nodes became 51, no route lost (measured). Source: design of 2026-08-23, pull request 6.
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
- 2026-07-30 — `add_lightpath` accepts an occupied wavelength. Why: plan validation must be able to build a clash on
  its copy in order to report it; the check sits in the server's tool. Source: user, work log of the audit follow-ups.
- 2026-07-24 — Transponders at regeneration nodes are assumed unlimited when validating and committing. Why:
  planning spare transponders is a problem of its own. `solve_allocation` can still limit them
  (`spare_inventory`). Source: open-work list of 2026-07-19, section 5.
- 2026-07-24 — `avoid.risk_groups` matches runtime risk groups only; SRLGs go under `avoid.srlgs`. Source:
  open-work list, section 6.
- 2026-07-23 — New lightpaths are accepted as if the fibre were fully loaded (`FillPolicy.FULL` is the
  default); tests that need the actual load ask for it. Why: the chosen mode stays feasible as the network
  fills. Source: user, project memory.
- 2026-07-19 — Generated traffic can be sparse: the seed then also decides which site pairs carry traffic
  (`pair_density`). Off by default. Why: in real networks most pairs exchange little. Source: user's request, design
  of 2026-07-19.
- 2026-07-14 — Building a loaded network is an offline job, never a server tool. Why: the server works on a
  network that is already operating. Source: user corrected the first draft, project memory.
- 2026-07-13 — A protected route is found by listing candidate routes and comparing them in pairs, on physical
  equipment only. A candidate is scored by applying it to a copy with the same code as a real change. Why: it works
  for every disjointness basis, gives the least-shared pair when none is disjoint, and score and reality cannot drift
  apart. Source: design of 2026-07-13, "decisions locked".
- 2026-07-10 — Every transceiver sits behind a ROADM, in tests too ("a transceiver without the ROADM is
  nonsense, even for a test"). In general, prefer the physically faithful model to a shortcut that gives
  the same number. Source: user, project memory.
- 2026-07-10 — Recomputing signal quality uses the channels really lit; a full fibre is only a load one can ask for.
  Why: otherwise lighting or removing a channel would never change a neighbour's margin. New lightpaths are accepted
  against a full fibre since 2026-07-23. Source: inspection roadmap, "load-model decision, adopted".
- 2026-06-14 — Routing and restoration search one graph that holds IP links and wavelengths together, without
  wavelength conversion, after Zhu, Zang, Zhu and Mukherjee (IEEE/ACM Trans. Networking 11(2), 2003). Failed or avoided
  equipment is removed before the search, and partial restoration is always offered, with its shortfall. Source:
  approved design of 2026-06-14, "locked during brainstorming".
- 2026-06-06 — `simulate_ip_routing` only adds up traffic on the paths that services have; it never routes. A service
  is the one unit of demand. Why: "who rides this lightpath" must have a stable answer. Source: "with the user", plan
  of 2026-06-06 for the IP layer.
- 2026-06-05 — `solve_rsa` picks the route first, shortest fibre length first, and reads the mode from the signal
  quality: the fastest one that works in the worse direction. All sites have the same transponder type. Source:
  "settled with the user", plan of 2026-06-05.

## Rejected or tried and failed (do not propose again without new evidence)
- 2026-08-23 — Replacing NetworkX's shortest-path search with SciPy's. Why not: measured at 0.4x the speed
  on our graph. Source: wavelength-layer design, section 10.
- 2026-08-23 — Estimating a route by adding up its lines, each computed as a lightpath of its own. Why not: it counts
  the transmitter and the add and drop sites once per line: 1.2 dB too low over 2 lines, 1.6 dB over 3 (measured).
  Take the differences inside one computation instead. Source: findings of 2026-08-20, section 7.
- 2026-08-20 — Continuing a GNPy run from a stored halfway state. Why not: exact, but the estimate saves more, and an
  amplifier state restored wrongly would go unnoticed. The fallback if the estimate ever fails. Source: same findings.
- 2026-08-20 — Looking at a single candidate route per demand. Why not: the cheapest is often a lightpath with too
  little room. The search stops at the first route that carries the whole demand. Source: same findings, section 6.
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
  Suurballe/Bhandari algorithms for guaranteed disjoint pairs. Why not the second: the guarantee holds for shared
  equipment only. With shared-risk groups the problem is NP-hard (Hu, 2003), and those algorithms cannot return the
  least-shared pair. Source: user asked to drop both, open-work list of 2026-07-19; reason from the inspection roadmap.
- 2026-07-23 — Speeding up GNPy's nonlinear-noise calculation. Why not: it is 18% of a run, and 48 channels cost only
  1.3 times as much as one (measured). Fewer runs is what helps. Source: approved design of 2026-07-23.
