# Concepts: multilayer-optical-network

_Each term once, alphabetical. Plain definition, one example from this project, where it lives. Examples use
the packaged `german_17` network; numbers read from its state file on 2026-12-16 unless marked. Paths are
under `src/multilayer_optical_network/`._

## Allocation
**What it is:** carrying a list of traffic demands in Gbps: each one first fills spare capacity on lightpaths
that are already lit, and new lightpaths are lit only where needed. RSA, by contrast, only lights lightpaths.
**Example:** the 88 demands of `german_17` fit on 23 lightpaths because most of them share.
**Where:** `solve_allocation` in `model/allocation.py`.

## Commit and reconcile
**What it is:** commit applies a validated plan to the live model; reconcile then compares the live state
with the intended one and lists every difference ("drift").
**Example:** the demo commits its repair plan and reconcile returns `in_sync=True drift=()`.
**Where:** `model/commit.py`.

## Composition (per-OMS)
**What it is:** estimating a route's signal quality by adding up the noise of each OMS on it, computed once,
instead of running GNPy for every route. The chosen route is then checked exactly.
**Example:** the estimate may be off by at most 0.23 dB (`COMPOSITION_ERROR_BOUND_DB`), less than the 0.5 dB
design margin.
**Where:** `gnpy_adapter/composition.py`.

## Derived capacity
**What it is:** an IP link has no capacity of its own; it is read from its lightpath's mode, and is zero when
the margin is negative.
**Example:** a link on an `800G@15.1dB` lightpath carries 800 Gbps at +0.1 dB margin and 0 at -0.1 dB.
**Where:** `ip_link_capacity_gbps` in `model/network.py`.

## Design margin
**What it is:** signal quality held back from every feasibility check, to cover ageing and model error.
**Example:** 0.5 dB by default. On 174 sampled decisions it moved 42.5% down one mode step and cost 3% of
total capacity (measured, design document of 2026-08-23).
**Where:** `DEFAULT_DESIGN_MARGIN_DB` in `model/optical_network.py`.

## Disjointness basis and level
**What it is:** two paths are disjoint if they share nothing, and the basis says what counts as shared:
`physical` equipment, `srlg`, `risk_group`, or `union` (all of them). The level refines the
physical check only: "link" lets two paths share a ROADM site, "node" does not.
**Example:** service d0004's two paths are disjoint under `physical`, but not under `risk_group` once a
hazard zone covers an amplifier on each.
**Where:** `model/exposure.py` (`path_basis_keys`), `model/solvers.py` (`check_disjointness`).

## Exposure
**What it is:** which services have their working path, protection path or both inside a risk group.
**Example:** the zone {`amp_0_1_0`, `amp_1_6_0`} hits both paths of d0004.
**Where:** `compute_exposure` in `model/exposure.py`.

## Fill policy
**What it is:** what load to assume on the fibre when deciding whether a new lightpath will work: the
channels lit now (`ACTUAL`) or every channel lit (`FULL`, the default).
**Example:** under `FULL`, a lightpath is tested against a complete grid of 48 channels, so its mode still
works after the fibre fills up.
**Where:** `FillPolicy` in `model/spectrum.py`.

## GNPy adapter
**What it is:** the only code that calls GNPy, the open-source library that simulates light through fibres
and amplifiers. It translates our model into GNPy's and reads back signal quality.
**Example:** `compute_qot` returns 19.2 dB GSNR for the one-hop lightpath `lp-cand-d0000-0`.
**Where:** `gnpy_adapter/`.

## Grooming
**What it is:** carrying several services on one lightpath, and the map that records which ones.
**Example:** the busiest IP link, `ipl-cand-d0035-0`, is on the working path of 12 services. A lightpath can be
reused from either end.
**Where:** `model/allocation.py`; the map is each service's paths in `model/ip_assets.py`.

## GSNR
**What it is:** generalized signal-to-noise ratio, in dB: signal power over all noise, from amplifiers and
from fibre nonlinearity. Higher is better.
**Example:** 19.2 dB over one hop (`lp-cand-d0000-0`), 17.6 dB over two (`lp-cand-d0001-0`).
**Where:** `QoTState` in `model/qot.py`.

## Inject degradation / inject failure
**What it is:** the what-if tools. Degradation worsens the physics of one asset and recomputes margins;
failure takes assets down completely.
**Example:** in the demo, failing the hazard zone takes down 4 lightpaths and drops d0004. Cutting only the
return-direction fibre also takes a lightpath down.
**Where:** `model/whatif.py`.

## Layered graph
**What it is:** the routing graph that holds IP links, wavelengths and fibres together, so one search can
mix reusing a lightpath with lighting a new one. A simpler graph of OMSs only is used for optical-only
questions.
**Example:** `route_service` uses the layered graph; `compute_disjoint_paths` uses the simple one.
**Where:** `model/multilayer_graph.py` (layered), `model/solvers.py` (simple).

## Lightpath
**What it is:** an optical connection between two sites, at one frequency and mode, over one or more OMSs.
It is two signals, one each way, so it occupies its frequency on the return lines too. Each IP link rides
exactly one, and a lightpath carries at most one IP link.
**Example:** `lp-cand-d0001-0` crosses `oms_0_1` and `oms_1_7` at 191.5 THz, which is then also taken on
`oms_7_1` and `oms_1_0`. The network has 23 lightpaths.
**Where:** `model/assets.py`; `two_way_lines` in `model/optical_network.py`.

## Margin
**What it is:** the GSNR left over: GSNR, minus what the mode requires, minus the design margin. Always
computed, never set.
**Example:** `lp-cand-d0000-0`: 19.2 - 15.1 - 0.5 = 3.6 dB.
**Where:** `QoTState` in `model/qot.py`.

## Line rate
**What it is:** the data rate a lightpath's mode carries, in each direction at the same time. An IP link's
utilization is that of its busier direction.
**Example:** `ipl-cand-d0035-0` has 800 Gbps and carries 500 one way and 700 the other: 700 of 800, or 87.5%.
**Where:** `ip_link_capacity_gbps` in `model/network.py`, `offered_load_per_direction` in
`model/ip_routing.py`.

## Mode (transceiver mode)
**What it is:** a data rate and the GSNR it requires. Faster modes need a cleaner signal.
**Example:** 11 modes, from `300G@4.8dB` to `800G@15.1dB`, in 50 Gbps steps.
**Where:** `model/modes.py`, `data/modulation_formats.yaml`.

## OMS (optical multiplex section)
**What it is:** the line between two neighbouring ROADMs, with its fibres and amplifiers. Each direction is
a separate OMS with its own equipment.
**Example:** `oms_0_1` and `oms_1_0` are the two directions between sites 0 and 1.
**Where:** `model/assets.py`.

## Operating network and state file
**What it is:** a network already carrying traffic, built offline by `multilayer-optical-network-build` and
saved to a file, so loading it is fast.
**Example:** `german_17_state.json`: 23 lightpaths, 88 services. Built with the default settings and
`--max-iters 10`; takes about 6 seconds (measured).
**Where:** `model/scenario.py`, `build_cli.py`, `state_file.py`.

## Plan and validation
**What it is:** a plan is an ordered list of changes. Validation plays it on a copy and checks the network
after every step, not only at the end.
**Example:** "light the new path, move the service, remove the old path" is checked three times.
**Where:** `model/plan.py`, `model/validate.py`.

## QoT (quality of transmission)
**What it is:** whether a signal arrives clean enough: the GSNR, the margin, and the asset that limits it.
**Example:** `lp-cand-d0000-0` is limited by amplifier `amp_0_1_0`.
**Where:** `model/qot.py`.

## Risk group (dynamic)
**What it is:** a list of assets that may fail together, defined at run time. This repo never knows why.
**Example:** the demo's `hazard-zone-1` = {`amp_0_1_0`, `amp_1_6_0`}.
**Where:** `define_risk_group` in `model/optical_network.py`.

## ROADM
**What it is:** the optical switch at a site, which adds, drops or passes channels.
**Example:** `roadm_0` at site 0; every OMS ends at one.
**Where:** `model/assets.py`.

## RSA (routing and spectrum assignment)
**What it is:** choosing a route and a free frequency slot for a new lightpath.
**Example:** `lp-cand-d0000-0` got `oms_0_1` at 191.4 THz, the first slot of the grid.
**Where:** `solve_rsa` in `model/allocation.py`.

## Random-operation hunt
**What it is:** a program that applies random operations (light, tear down, fail, repair, commit, solve) to a
small random network and, after every step, compares the network with answers worked out separately. It cuts
a failing sequence down to the few steps that matter.
**Example:** light a lightpath, fail it, ask for a new route: every option cost "infinity".
**Where:** `tests/random_operations.py`; a short version runs with the tests.

## Self-check
**What it is:** the model testing its own consistency: it works its rules out again from the raw records and
stops at the first broken one. On in the tests, off in normal use.
**Example:** after a fibre is marked failed, every lightpath that needs it, in either direction, must be down;
if one is still up, `inject_failure` stops with `up_despite_failure` and the lightpath's id.
**Where:** `model/self_check.py` (optical rules, the switch), `model/self_check_ip.py` (IP and solver rules).

## Service
**What it is:** a traffic demand between two routers, with a working path and, if protected, a protection
path. Both are lists of IP links.
**Example:** d0004: 100 Gbps from router_1 to router_7, working over two IP links, protected by one. 26 of
the 88 services are protected.
**Where:** `model/ip_assets.py`.

## Snapshot and branch
**What it is:** a snapshot is a saved, read-only state of the network; a branch is a working copy made from
one, so ideas can be tried without touching the live state.
**Example:** branch, inject a failure, look at what drops, then restore the original snapshot.
**Where:** `model/snapshots.py`.

## SRLG (shared-risk link group)
**What it is:** assets known at design time to fail together, such as fibres in one duct. A dynamic risk
group is the run-time counterpart.
**Example:** `german_17` defines none, so only hand-made test networks exercise SRLGs.
**Where:** `add_srlg` in `model/optical_network.py`.

## Standing baseline
**What it is:** a validation option that lists problems already present before the plan separately, so they
do not fail it. A problem the plan makes worse still counts; one it makes smaller does not.
**Example:** a link 100 Gbps over capacity before the plan is set aside, also if the plan brings it to
50 Gbps; if the plan makes it 300 Gbps over, the plan fails. A lightpath that is already down may get a
little noisier, but not lose a lower mode that would still have worked.
**Where:** `validate_plan(baseline="standing")` in `model/validate.py`.
