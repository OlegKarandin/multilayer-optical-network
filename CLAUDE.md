# multilayer-optical-network

@notes/STATE.md
@notes/DECISIONS.md

Before explaining a project term, check notes/CONCEPTS.md.

A deterministic, in-memory model of a multi-layer (IP-over-optical) network:
an optical layer (ROADMs, OMS, fibers, amplifiers, lightpaths) under an IP layer
(routers, links bound to lightpaths, a demand matrix), with GNPy for
quality-of-transmission (QoT), standard routing / spectrum-assignment /
disjoint-path solvers, a plan validator, and snapshot/branch state.

It is the engine under the
[`multilayer-optical-mcp`](https://github.com/OlegKarandin/multilayer-optical-mcp)
server, which exposes it as 43 MCP tools and pins this repo by git tag. It is
also usable standalone as a library (`examples/risk_group_exposure.py`).

The repo makes no novelty claim. QoT, routing and RSA are solved problems; the
value is one consistent model across both layers, plus two primitives that are
usually hand-rolled: **dynamic risk groups** (runtime asset partitions that
routing and disjointness can be tested against) and **what-if on the physics**
(perturb an impairment and let margin move as a consequence).

## Hard boundaries

- **Disaster-agnostic.** Nothing here knows about storms, floods, heat or
  weather. Risk groups arrive as asset lists. Event interpretation lives in the
  downstream app (`agentic-optical-reoptimization`). Adding a geo or weather
  dependency here is always wrong.
- **No MCP here.** The tool surface is the server repo's job. This package must
  stay importable and fully testable with no MCP dependency.
- **No LLM anywhere,** including tests.
- **Out of scope:** launch-power/tilt optimization, control-plane signalling
  (GMPLS, NETCONF, ...). The model produces validated plans; actuation is
  someone else's.

## Design rules (do not violate)

- **Read vs. mutate are separated.** Read functions never change state.
  Mutations go through a model clone / snapshot branch; ground truth is never
  mutated during exploration.
- **Every mutation is simulatable before commit.** `validate_plan` replays a
  plan on a clone and checks **every intermediate state**, not just the
  endpoints. A live commit requires a prior successful validation, and
  `reconcile` reads back actual state and reports drift as typed records.
- **Results are typed, never prose.** Violations are pydantic records
  (`model/violations.py`). Solvers return a typed status (`solution`,
  `partial`, `no_solution`) and never raise for infeasibility or a spent budget;
  a heuristic that runs out of budget returns its best result so far.
- **IP link capacity is derived, never stored.** Capacity is read from the
  lightpath's transceiver mode. There is no way to set it directly, and adding
  one would let the two layers drift.
- **Capacity is zero when margin is negative.** A mode the optical layer can no
  longer support means the link is down, not running at nominal rate. Every
  QoT recompute re-evaluates this gate.
- **Margin is an output, never a dial.** What-if degrades the physics
  (`inject_degradation`: NF/loss deltas on an asset), then recomputes. The only
  margin-as-input function is the physics-free screening sweep
  (`margin_threshold_sweep`), which claims nothing causal.
- **Branches are bounded.** `SnapshotStore` caps snapshot count and reaps on a
  TTL. Don't add an unbounded cache of models.

## Layout

```
src/multilayer_optical_network/
  model/
    assets.py, ip_assets.py     typed optical and IP assets
    optical_network.py          OpticalNetworkModel: optical layer only
    network.py                  NetworkModel(OpticalNetworkModel): adds IP layer, services, grooming
    snapshots.py                SnapshotStore: create / branch / restore / diff
    modes.py, spectrum.py       transceiver modes, flex-grid slots, FillPolicy
    qot.py, qot_results.py      QoT state, QoTCache, HarvestCache
    solvers.py                  k-shortest, disjoint pairs, check_disjointness (flat OMS graph)
    multilayer_graph.py         layered IP + wavelength + optical graph
    allocation.py, placement_common.py   solve_rsa, solve_allocation (heuristic)
    route_service.py, restoration.py, multilayer_disjoint.py
    exposure.py                 risk-group exposure, disjointness basis keys
    ip_routing.py, objective.py simulate_ip_routing, evaluate_objective
    whatif.py                   threshold sweep, inject_degradation / inject_failure, sensitivity
    plan.py, validate.py, commit.py, violations.py
    real_network.py             RealNetwork: sealed copy with hidden differences; no way to get it out
    self_check.py, self_check_ip.py   the model tests its own consistency (off by default)
    topology_import.py, optical_topology_import.py, traffic.py, scenario.py
  gnpy_adapter/
    adapter.py                  compute_qot, recompute_qot_under_loading (the only GNPy caller)
    synthesize.py, translate.py model -> GNPy network and equipment
    loading.py                  Channel, LoadingState
    composition.py, bands.py
  build_cli.py                  offline operating-network builder (console script)
  topology_loader.py, state_file.py   load a topology, or a prebuilt state file
  testing.py                    shared fixture builders (bidirectional ROADM-terminated spans)
  data/                         german_17 reference topology + state, modulation formats
tests/  model/, gnpy_adapter/, fixtures/ (toy_2span.json, GNPy eqpt configs)
```

The public API is the lazy re-export table in `__init__.py`. Anything a
consumer (the server, the app's offline tools) imports should come from there.

## The cross-layer couplings

The layers are coupled. Model them as independent and every cross-layer answer
is a plausible wrong number. Three couplings must stay explicit:

1. **IP link = lightpath**, both directions of lookup; a second link on a lightpath is
   refused, as it would double the rate. Provisioning a
   lightpath brings its IP link up; tearing it down brings it down.
2. **Capacity = f(mode)**, gated by margin ≥ 0 (above). Each direction of an IP link has
   the full rate, so load, reservations and spare capacity are counted per direction.
3. **Grooming map: demand → lightpaths.** This is what answers "which services
   ride this lightpath" (`get_affected_services`) and makes IP reroute and
   groom-away restoration possible.

Layer-consistency tests (`test_layer_consistency.py`,
`test_capacity_coupling.py`, `test_injection_layer_consistency.py`) test the
couplings directly. Any change touching modes, lightpaths or grooming needs one.

## Disjointness

- **Always relative to a named basis:** `physical`, `srlg`, `risk_group`, or
  `union`. The same pair can be disjoint under one and correlated under another.
  That is the core scenario: SRLG-disjoint at design time, both legs inside a
  runtime risk group.
- **Level is separate from basis:** `node`, `link`, `srlg`, `risk_group`.
  `best_effort=True` returns the minimum-shared pair when full disjointness is
  infeasible; otherwise infeasible is `no_solution`.
- **Computing and auditing are different operations.** `check_disjointness`
  audits an existing pair; it is not a side effect of `compute_disjoint_paths`.
- Each path's own endpoint ROADMs/nodes are excluded under every basis
  (`path_endpoint_exclusions`). Two paths between the same endpoints always
  share them, and counting that as correlation makes every pair "shared".

## GNPy adapter contract

- **A loading state is an arbitrary constructed channel set,** not "the current
  network". Make-before-break is evaluated as `current ∪ new` without
  provisioning anything. Don't build anything around a before/after pair.
- **QoT is per direction.** A bidirectional OMS is two physical fiber runs with
  their own amp/fiber chains. Backward QoT needs a real paired reverse OMS;
  there is no `reversed(uids)` fallback. A lightpath's usable mode is gated by
  the worse direction.
- **Use GNPy's advanced amplifier model.** `inject_degradation` rewrites
  `nf_fit_coeff`/ripple on `advanced_model` amps. A bare NF delta on a
  `variable_gain` amp silently does nothing.
- **Power mode is design-time only** (`power_mode=True`,
  `delta_power_range_db=[0,0,step]`), and amp gains are reset per loading
  scenario because GNPy mutates saturation in place.
- **Checked against GNPy run directly:** `tests/gnpy_adapter/test_against_gnpy.py` writes the
  same network as GNPy's own files and must get the same GSNR to 0.0001 dB. A new physical
  parameter gets a case there.
- **Symbol rates may be mixed.** A slow signal disturbs its neighbours more (equal power per
  channel). A recompute gives every neighbour its own rate; a solver accepts a lightpath as if
  the fibre were full of the slowest mode, and tests each rate once (`ModeRegistry.signals`).
  A GSNR says nothing about modes with a higher rate (`ModeRegistry.feasible`).
- **GNPy is pinned (`gnpy==2.14.0`).** Ground-truth tests drift across versions
  (solver tolerances), so a GNPy upgrade is its own change with re-baselined
  tests.
- **Caches are content-addressed.** `QoTCache`/`HarvestCache` and the GNPy
  network cache key on a physical fingerprint, never on model identity, so
  clones share hits and a mutated amp/fiber misses naturally. Keep it that way:
  no invalidation hooks. `recompute_qot_under_loading(only_missing=True)` is how
  incremental recomputes stay cheap.
  Exception: `RealNetwork` computes with a network cache of its own
  (`use_network_cache`). In a shared one, a what-if that guesses the hidden loss
  would be faster and log nothing, which confirms the guess.
- **The GN model is quasi-static.** It cannot certify the switching instant of a
  make-before-break (EDFA transients). Validation covers every quasi-static
  intermediate state, and the docs must say the transient window is uncovered.

## Modelling conventions

- **No ROADM-less transceivers, even in tests.** Every OMS endpoint resolves to
  a registered `roadm_<node>`. Use `testing.add_bidir_span` rather than a bare
  amp+fiber OMS.
- **A lightpath is two signals, one each way.** It occupies its wavelength on the
  return lines too. Code that books a slot or compares lines goes through
  `two_way_lines` (`optical_network.py`) or `spectrum.reserve`; because every booking
  covers both directions, reading a path's own lines is enough to find a free slot.
  Parallel lines between two sites cannot be paired, so only the line crossed is booked.
- **Parallel OMS need a `MultiDiGraph`.** NetworkX's `shortest_simple_paths`
  doesn't support multigraphs, so solvers collapse to a simple graph and
  re-expand parallel edges. Path enumeration in `solvers.py` is fragile: any
  change there needs property tests and more than one review pass.
- **Two graph substrates exist:** the flat OMS graph (`solvers.py`) and the layered graph (`multilayer_graph.py`).
  Wavelength layers are node-split, and only patterns of free slots not contained in another get a layer
  (`maximal_slot_classes`). One layer per slot made the path search ~1000x slower. Keep `_RAW_PATH_CAP`.
- **`FillPolicy` is an acceptance-time parameter only** (`ACTUAL` vs `FULL`
  reference loading). It is never stored on the model.
- **Snapshot contract:** `SnapshotStore.get()` returns a frozen, read-only model.
  Mutate through `current()` or a `clone()`, and `clone()` is always unfrozen.
- **The offline builder is not a tool.** `multilayer-optical-network-build`
  takes minutes to tens of minutes, which is why prebuilt state files exist
  (`data/german_17_state.json`). Never call it per server start.

## Working here

- **Environment:** conda env `multilayer-optical-mcp`. Run everything as
  `conda run -n multilayer-optical-mcp python -m pytest ...`.
- **Which code the tests run:** pytest puts `src/` first on the import path
  (`pythonpath` in `pyproject.toml`), so it tests this checkout even when a
  copy of the package is installed in the environment. CI clears that setting
  on purpose, to test the installed package and catch missing data files.
  Scripts run outside pytest import the installed copy unless `PYTHONPATH=src`
  is set.
- **Tests:** `pytest tests/` is the default suite. `OPTICAL_NET_RUN_GNPY_E2E=1`
  enables the slow real-GNPy end-to-end and ground-truth tests. Tests are
  deterministic and seeded: same inputs, same outputs.
- **Self-check:** the suite runs with it on; a broken rule stops with `SelfCheckError` and typed
  records. Elsewhere: `OPTICAL_NET_SELF_CHECK=1`, or `self_check.switched(True)`;
  `self_check.broken_rules(model)` only reports. A new mutator ends with the one-line hook the
  others have, a new solver gets `@checked(...)`. Its rules read raw records and never call the code
  they check. `OPTICAL_NET_SELF_CHECK=0` turns it off for the suite; a test that builds an impossible
  network on purpose is marked `no_self_check(reason=...)`.
- **Random operations:** `tests/random_operations.py` hunts for faults with random sequences and
  checks them independently; a short run is in the suite. A new mutator or solver gets a step there.
- **Solver tests** assert *a* feasible result where one is known to exist and
  `no_solution` where none does, never optimality.
- **Lint:** `ruff==0.15.15`, pinned in both `pyproject.toml` and CI. Unpinned,
  a new release's default rule set floods unchanged code.
- **Releases:** bump `version` in `pyproject.toml`, tag `vX.Y.Z`, push the tag.
  The server pins a tag, so a tag that only exists locally breaks its install.
  Moving the server to a new tag is a separate PR in the server repo.
- **`master` is protected:** PR, review, linear history. Branch first.
