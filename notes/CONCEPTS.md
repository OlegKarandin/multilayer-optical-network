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
If the equipment refuses one step, such as removing the old lightpath, the commit says `committed_with_failures` and
reconcile names exactly that lightpath and its IP link.
**Where:** `model/commit.py`.

## Composition (per-OMS)
**What it is:** estimating a route's signal quality by adding up the noise of each OMS on it, computed once,
instead of running GNPy for every route. The chosen route is then checked exactly.
**Example:** the estimate may be off by at most 0.23 dB (`COMPOSITION_ERROR_BOUND_DB`), less than the 0.5 dB
design margin.
The estimate is always too good, by about 0.015 dB per line: 0.02 dB over 2 lines, 0.13 over 8, 0.23 over 16, the
longest route of `german_17` (measured, table in `composition.py`). Cause: noise from earlier lines adds power to
later ones. A mode accepted within 0.23 dB of its limit can therefore turn out just below it when computed exactly;
the lightpath then counts as down and is reported, and no slower mode is tried.
**Where:** `gnpy_adapter/composition.py`.

## Cost vector
**What it is:** seven numbers that describe a network state: wavelengths used, transponders, highest link
utilization, traffic lost, latency, total margin, and services at risk (riding a lightpath with less than 1 dB of
margin). Candidates are ranked by their weighted sum, in which margin counts as a benefit. The terms have different
units and every weight is 1 by default, so set the weights on purpose.
**Example:** `german_17`: 34, 46, 0.875, 0 Gbps, 130 ms, 59.8 dB, 17; sum 168.4 (measured).
**Where:** `evaluate_objective` in `model/objective.py`.

## Derived capacity
**What it is:** an IP link has no capacity of its own; it is read from its lightpath's mode, and is zero when
the margin is negative.
**Example:** a link on an `800G@15.1dB` lightpath carries 800 Gbps at +0.1 dB margin and 0 at -0.1 dB.
**Where:** `ip_link_capacity_gbps` in `model/network.py`.

## Design margin
**What it is:** signal quality held back from every feasibility check, to cover ageing and model error.
**Example:** 0.5 dB by default. On 174 sampled decisions it moved 42.5% down one mode step and cost 3% of
total capacity (measured 2026-08-23). The
packaged network lost almost nothing: one of 45 lightpaths went down one mode.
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
Both are needed: the layered one must know the services to see how much room a lightpath has, while the simple one
also works on a network without an IP layer. Reusing a lightpath costs 1, lighting one 5, each line 0.1: new lightpaths
are discouraged but still found, also in mixed routes.
**Example:** `route_service` uses the layered graph; `compute_disjoint_paths` uses the simple one.
**Where:** `model/multilayer_graph.py` (layered), `model/solvers.py` (simple).

## Lightpath
**What it is:** an optical connection between two sites, at one frequency and mode, over one or more OMSs.
It is two signals, one each way, so it occupies its frequency on the return lines too. Each IP link rides
exactly one, and a lightpath carries at most one IP link.
**Example:** `lp-cand-d0001-0` crosses `oms_0_1` and `oms_1_7` at 191.5 THz, which is then also taken on
`oms_7_1` and `oms_1_0`. The network has 23 lightpaths.
**Where:** `model/assets.py`; `two_way_lines` in `model/optical_network.py`.

## Line rate
**What it is:** the data rate a lightpath's mode carries, in each direction at the same time. An IP link's
utilization is that of its busier direction.
**Example:** `ipl-cand-d0035-0` has 800 Gbps and carries 500 one way and 700 the other: 700 of 800, or 87.5%.
**Where:** `ip_link_capacity_gbps` in `model/network.py`, `offered_load_per_direction` in
`model/ip_routing.py`.

## Loading state
**What it is:** the list of channels assumed to be lit when computing signal quality. It is written by the caller, so
a channel that does not exist yet can be included.
**Example:** old and new lightpath lit together, before either change is made. Limits: a channel carries no route, so
one that no lightpath explains disturbs every lightpath; and a channel lit on one line of a route is counted on all
its lines. The second errs on the safe side by at most about 0.2 dB: that is all that 48 channels cost against 2, on one
route of each length from 1 to 10 lines of `german_17` (measured).
**Where:** `gnpy_adapter/loading.py`; `recompute_qot_under_loading` in `gnpy_adapter/adapter.py`.

## Make-before-break
**What it is:** lighting the new lightpath and moving the traffic before removing the old one.
**Example:** services d0024 and d0027 ride `lp-cand-d0024-0`. New one first: no problem in any step. Old one removed
first: both services are down until they are moved, and the plan is refused although its end state is fine (measured).
A problem marked `transient` still refuses the plan. The instant of switching itself is not modelled.
**Where:** `validate_plan` in `model/validate.py`.

## Margin
**What it is:** the GSNR left over: GSNR, minus what the mode requires, minus the design margin. Always
computed, never set.
**Example:** `lp-cand-d0000-0`: 19.2 - 15.1 - 0.5 = 3.6 dB.
**Where:** `QoTState` in `model/qot.py`.

## Mode (transceiver mode)
**What it is:** a data rate, the GSNR it requires and a symbol rate. Higher data rates need a cleaner signal.
Every channel has the same power, so one with a low symbol rate is denser and disturbs its neighbours more.
**Example:** 11 modes, from `300G@4.8dB` to `800G@15.1dB`, in 50 Gbps steps.
**Where:** `model/modes.py`, `data/modulation_formats.yaml`.

## Modelling assumptions
**What it is:** what the numbers take for granted. Values are the defaults, also used by `german_17`.
- Signal: GNPy's analytic noise model, no Raman effect. The packaged modes are all at 87.5 GBd; others may be
  mixed in. 100 GHz grid of 48 channels.
- Transmitter: 0 dBm, signal-to-noise ratio 35 dB. (The 40 dB in the equipment block is never used.)
- ROADM: -20 dBm per channel at its output; 33 dB for adding plus dropping, half charged at each end, nothing for
  passing through.
- Amplifiers: noise figure 5.5 dB, the same at any gain; at most 25 dB gain and 23 dBm output. GNPy sets the gains:
  writing 5 or 25 dB for `amp_0_1_0` in the model changed nothing (measured). Each line has
  one extra amplifier behind its first ROADM.
- A lightpath has one signal quality, that of its worse direction, so an IP link loses capacity both ways at once.
- One router per site; no wavelength conversion; no limit on transponders when validating a plan.
- IP links: traffic above capacity is reported, not shared out or rerouted.
**Where:** `gnpy_adapter/synthesize.py`, `translate.py`, `bands.py`; `model/optical_topology_import.py`.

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

## Protection (1:1)
**What it is:** a protected service has a second path whose capacity is fully reserved, never shared with another
service's reservation. When the working path fails, the service moves to it by itself; it is dropped only if both fail.
**Example:** two 100 Gbps services protected over one link reserve 200 Gbps there, even if their working paths cannot
fail together.
**Where:** `reserved_per_direction` and `simulate_ip_routing` in `model/ip_routing.py`.

## QoT (quality of transmission)
**What it is:** whether a signal arrives clean enough: the GSNR, the margin, and the asset that limits it.
**Example:** `lp-cand-d0000-0` is limited by amplifier `amp_0_1_0`.
**Where:** `model/qot.py`.

## Random-operation hunt
**What it is:** a program that applies random operations (light, tear down, fail, repair, commit, solve) to a
small random network and, after every step, compares the network with answers worked out separately. It cuts
a failing sequence down to the few steps that matter.
**Example:** light a lightpath, fail it, ask for a new route: every option cost "infinity".
**Where:** `tests/random_operations.py`; a short version runs with the tests.

## Real network
**What it is:** a sealed second network next to the model, which starts as a copy of it plus differences the model does
not show (extra loss, failures, another design margin). It can be measured and changed, never looked into.
**Example:** with 3 dB of hidden loss on one fibre of the two-span test network, the real network reads 18.38 dB where the
model says 18.86 dB (measured in the tests). Nothing it returns names the fibre. At most 40 dB per fibre: a break is a
failure. A signal that could not be computed is listed as unread, never as healthy.
**Where:** `RealNetwork`, `sync_failures`, `both_networks` and `load_real_network` in `model/real_network.py`.

## Risk group (dynamic)
**What it is:** a list of assets that may fail together, defined at run time. This repo never knows why.
Names the model does not know are accepted and ignored, because the caller may keep its own list of assets.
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

## Self-check
**What it is:** the model testing its own consistency: it works its rules out again from the raw records and
stops at the first broken one. On in the tests, off in normal use.
**Example:** after a fibre is marked failed, every lightpath that needs it, in either direction, must be down;
if one is still up, `inject_failure` stops with `up_despite_failure` and the lightpath's id.
**Where:** `model/self_check.py` (optical rules, the switch), `model/self_check_ip.py` (IP and solver rules).

## Sensitivity
**What it is:** which element caused a loss of signal quality. Comparing the running totals would blame every element
behind the faulty one; this exchanges one element at a time.
**Example:** 3 dB more noise figure on `amp_0_1_0` lowers the margin of `lp-cand-d0000-0` from 3.6 to 3.2 dB. The
result names that amplifier only; the other six elements read 0.0 (measured).
**Where:** `whatif_sensitivity` in `model/whatif.py`. Give it the channels of one route, not `loading_from_model`.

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

## Traffic generator
**What it is:** makes demands by a gravity rule: the traffic of a site pair grows with the number of lines at both
sites and falls with their distance. A seed varies the site weights by up to 15%. Volumes are rounded to 100 Gbps
units, and the 30% with the largest weight are protected.
**Example:** `german_17`: 88 demands of 100 Gbps. On a large network the rounding can leave no demand at all; then set
`pair_density` or a smaller unit. The builder stops with an error in that case.
**Where:** `generate_demands` in `model/traffic.py`.

## Wavelength layer
**What it is:** a copy of the optical network inside the routing graph, for wavelengths that are free on the same
lines. If wavelength A is free only where B is free too, A offers no extra route and gets no layer.
**Example:** one wavelength free on every line is enough for a single layer: `german_17` has 1 layer for 48
wavelengths. Full fibres need more: 18 layers at 73% full with one-line lightpaths, 46 at 75% with two-line ones
(measured 2026-08-23).
**Where:** `maximal_slot_classes` in `model/multilayer_graph.py`.
