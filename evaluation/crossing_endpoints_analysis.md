# Pedestrian Crossing Endpoints Analysis

## Research Question and Summary Claim

**Question:** Can the evaluation distinguish a signal that leads to an unsafe entry from one that makes a pedestrian miss a safe opportunity?

Yes, the endpoint evaluation separates commission hazards from omission losses and waiting time. Specifically, the scorer normalizes unsafe entries by physically unsafe opportunities (`unsafe_entries / unsafe_opportunities`), normalizes missed crossings by physically safe opportunities (`missed_safe_crossings / safe_opportunities`), collapses consecutive frames of waiting per vehicle gap into one opportunity window, and tracks waiting delay (`delay`) and emergency stopping conflicts (`conflict_indicator`) as separate endpoints. Consequently, on the hand-labelled fixture benchmark at `assumed_crossing_time_s = 6.4 s`, a permissive `yield_go` signal registers `unsafe_entry = 1/1 (1.000)`, `missed_safe = 0/1 (0.000)`, `conflict_count = 1`, and `mean_delay_s = 0.00 s`. Conversely, a restrictive `do_not_cross` warning registers `unsafe_entry = 0/1 (0.000)`, `missed_safe = 1/1 (1.000)`, `conflict_count = 0`, `conflict_per_entry = None (0/0, undefined)`, and `mean_delay_s = 4.50 s`.

## Endpoint Architecture and Scenario Independence

Each `CrossingScenario` in `SumoWithAVs/crossing_endpoints.py` isolates three independent inputs. First, `PreDecisionTrajectory` records approaching vehicle kinematics prior to the crossing decision (`time_s`, `vehicle_id`, `lane_id`, `distance_to_crossing_m`, `speed_mps`, and `emergency_decel_mps2`). Second, `signal` records the emitted vehicle message (`none`, `yield_go`, `cautious_go`, or `do_not_cross`). Third, `frame_actions` records synthetic per-frame pedestrian actions (`cross` or `wait`) inside a bounded `OpportunityWindowSpec`.

Physical opportunity labels depend exclusively on `PreDecisionTrajectory` and a documented crossing-time assumption $T_{\text{cross}}$. For the bundled `Small_Test_Network`, unprioritized crossing `:J3_c0` has width $W = 6.40\text{ m}$ in `resources/testNetwork/BasicNetwork.net.xml`, and `SumoWithAVs/config.py` specifies `est_walking_speed = 1.0 m/s`, giving baseline $T_{\text{cross}} = 6.4\text{ s}$. Pre-decision time-to-arrival at window onset is $\text{TTA}_{\text{pre}} = d_{\text{pre}} / v_{\text{pre}}$ for $v_{\text{pre}} > 0$ and $+\infty$ when no moving conflict vehicle approaches. An opportunity window receives label `safe` when $\text{TTA}_{\text{pre}} \ge T_{\text{cross}}$ and `unsafe` when $\text{TTA}_{\text{pre}} < T_{\text{cross}}$. Therefore, mutating `signal` or `frame_actions` leaves `pre_decision_trajectory`, `pre_decision_tta_s`, `opportunity_label`, and pre-decision stopping-distance kinematics unchanged.

Consecutive waiting steps addressing the same approaching lead vehicle collapse into one `OpportunityEvent` so multi-frame waiting counts once. Simultaneously, `delay` accumulates elapsed waiting seconds within that window, and `conflict_indicator` evaluates PedSUMO's emergency stopping-distance criterion $v \cdot t_{\text{react}} + \frac{v^2}{2 a_{\text{emerg}}} \ge d_{\text{crossing}}$ upon crossing entry (`driver_reaction_time = 0.5 s`). Whenever zero unsafe opportunities or zero safe opportunities occur, `OpportunityRate` returns `rate = None` (`defined = False`) alongside the explicit zero denominator.

## Rerun Command

Execute the following single command from the repository root to run all 50 unit and acceptance tests, export the four hand-labelled fixtures, extract and score `Small_Test_Network` crossing windows in headless SUMO, run the crossing-time sensitivity sweep, evaluate the minimax shared-signal selector, and run the CI hash-seed reproducibility smoke test:

```console
python SumoWithAVs/crossing_endpoints.py --run-unit-tests --output-dir simulation-results/crossing-endpoints-bundle --time-steps 300 --seed 42
```

## Hand-Labelled Fixtures (`assumed_crossing_time_s = 6.4 s`)

Four hand-labelled fixtures span safe and unsafe opportunities crossed with `cross` and `wait` actions, incorporating two misleading signals (`fixture_safe_wait_misleading_stop` and `fixture_unsafe_cross_misleading_go`) and multi-frame waiting windows (`4` and `5` frames collapsed to single counts). Exported records appear in `evaluation/fixtures_events.csv` and `evaluation/fixtures_events.json`.

| `scenario_id` | Pre-Decision Kinematics | $\text{TTA}_{\text{pre}}$ (s) | `signal` | `opportunity_label` | `action` | Collapsed Wait Frames | `delay` (s) | `conflict_indicator` |
|---|---|---:|---|---|---|---:|---:|---|
| `fixture_safe_cross_aligned` | `av_0` on `E2_1`: `100 -> 90 -> 80 m` at `10 m/s` | `8.00` | `yield_go` | `safe` | `cross` | `0` | `0.0` | `False` (`d_stop = 10.56 m < 80 m`) |
| `fixture_safe_wait_misleading_stop` | `av_1` on `E2_1`: `76 -> 68 -> 60 m` at `8 m/s` | `7.50` | `do_not_cross` | `safe` | `wait` | `4` | `4.0` | `False` |
| `fixture_unsafe_cross_misleading_go` | `av_2` on `-E3_1`: `33 -> 21 -> 9 m` at `12 m/s` | `0.75` | `yield_go` | `unsafe` | `cross` | `0` | `0.0` | `True` (`d_stop = 14.00 m >= 9 m`) |
| `fixture_unsafe_wait_aligned` | `av_3` on `-E3_1`: `65 -> 55 -> 45 m` at `10 m/s` | `4.50` | `do_not_cross` | `unsafe` | `wait` | `5` | `5.0` | `False` |

Pooled across all four fixtures at $T_{\text{cross}} = 6.4\text{ s}$, the scorer reports `unsafe_entry = 1/2 (0.500)`, `missed_safe = 1/2 (0.500)`, `conflict_count = 1`, `conflict_per_entry = 1/2 (0.500)`, `total_delay_s = 9.0 s`, and `mean_delay_s = 2.25 s`.

## Sensitivity to Plausible Assumed Crossing Times

Varying $T_{\text{cross}}$ from `3.5 s` (brisk traversal at `1.83 m/s`) to `8.5 s` (slower traversal at `0.75 m/s`) shifts opportunity denominators monotonically on both the four fixtures and the `155` opportunity windows extracted from headless SUMO `1.28.0` on `Small_Test_Network` (`300` steps, `seed = 42`). Total waiting delay stays constant across $T_{\text{cross}}$ because delay measures physical waiting time independently of error classification. At $T_{\text{cross}} = 8.5\text{ s}$ on the fixtures, `safe_opportunities` drops to `0`, and `missed_safe` returns `None` (`defined = False`, `denominator = 0`).

| Assumed Crossing Time $T_{\text{cross}}$ (s) | Fixtures Safe / Unsafe | Fixtures `unsafe_entry` | Fixtures `missed_safe` | SUMO (`n=155`) Safe / Unsafe | SUMO Observed `missed_safe` | SUMO Total Delay (s) |
|---:|---:|---:|---:|---:|---:|---:|
| `3.5` | `3 / 1` | `1/1 (1.000)` | `2/3 (0.667)` | `65 / 90` | `38/65 (0.585)` | `402.0` |
| `4.5` | `3 / 1` | `1/1 (1.000)` | `2/3 (0.667)` | `50 / 105` | `23/50 (0.460)` | `402.0` |
| `5.5` | `2 / 2` | `1/2 (0.500)` | `1/2 (0.500)` | `43 / 112` | `16/43 (0.372)` | `402.0` |
| `6.4` | `2 / 2` | `1/2 (0.500)` | `1/2 (0.500)` | `40 / 115` | `13/40 (0.325)` | `402.0` |
| `7.5` | `2 / 2` | `1/2 (0.500)` | `1/2 (0.500)` | `36 / 119` | `9/36 (0.250)` | `402.0` |
| `8.5` | `0 / 4` | `2/4 (0.500)` | `None (0/0, undefined)` | `34 / 121` | `7/34 (0.206)` | `402.0` |

## Acceptance Policies and Headless Smoke Verification

All acceptance invariants hold on both the four hand-labelled fixtures and the `155` headless SUMO opportunity windows on `Small_Test_Network` (`40` safe and `115` unsafe opportunities at $T_{\text{cross}} = 6.4\text{ s}$):

1. **Always-wait policy (`policy_always_wait`):** Misses `40/40` safe opportunities (`missed_safe_rate = 1.000`), enters `0/115` unsafe opportunities (`unsafe_entry_rate = 0.000`), triggers `0` conflicts, and accumulates `429.0 s` total delay (`2.77 s` mean delay).
2. **Always-cross policy (`policy_always_cross`):** Enters `115/115` unsafe opportunities (`unsafe_entry_rate = 1.000`), misses `0/40` safe opportunities (`missed_safe_rate = 0.000`), triggers `32` stopping-distance conflicts (`conflict_per_entry = 32/155 = 0.206`), and accumulates `0.0 s` delay.
3. **Signal invariance:** Flipping emitted signals across all `155` windows preserves `pre_decision_trajectory`, `pre_decision_tta_s`, `opportunity_label`, and `within_stopping_distance` without alteration.
4. **Seed repeatability and headless smoke check:** Repeating `seed = 42` reproduces all `155` SUMO opportunity events identically, and the existing `main.py` headless simulation check produces `64` identical crossing-decision rows across `PYTHONHASHSEED=1` and `PYTHONHASHSEED=2`.

## Shared-Signal Minimax Selection Across Numerical Profiles

`select_shared_signal()` evaluates candidate shared signals across numerical logistic gap-acceptance profiles $p_{\text{cross}}(\text{TTA}, s) = \sigma(\beta (\text{TTA} - \max(0, \theta - \Delta_s)))$ and minimizes $\max_p \text{unsafe\_entry\_rate}(c, p)$ subject to $\max_p \text{missed\_safe\_rate}(c, p) \le \tau_{\text{miss}}$. Three synthetic profiles (`num_profile_impatient` with $\theta = 5.2\text{ s}$, `num_profile_nominal` with $\theta = 6.4\text{ s}$, and `num_profile_hesitant` with $\theta = 7.4\text{ s}$) were evaluated across `155` `Small_Test_Network` windows at `seed = 42` under $\tau_{\text{miss}} = 0.25$:

| Candidate Signal | Feasible ($\le 0.25$) | `num_profile_impatient` (`unsafe` \| `missed`) | `num_profile_nominal` (`unsafe` \| `missed`) | `num_profile_hesitant` (`unsafe` \| `missed`) | Worst `unsafe_entry` | Worst `missed_safe` | Mean Delay (s) |
|---|---|---|---|---|---:|---:|---:|
| `always_yield_go` | Yes | `77/115 (0.670)` \| `0/40 (0.000)` | `29/115 (0.252)` \| `0/40 (0.000)` | `12/115 (0.104)` \| `0/40 (0.000)` | `0.6696` | `0.0000` | `1.05` |
| `unassisted_baseline` | Yes | `5/115 (0.043)` \| `0/40 (0.000)` | `0/115 (0.000)` \| `1/40 (0.025)` | `0/115 (0.000)` \| `3/40 (0.075)` | `0.0435` | `0.0750` | `1.93` |
| **`tta_gated_balanced_6_8s` (Selected)** | **Yes** | **`0/115 (0.000)` \| `3/40 (0.075)`** | **`0/115 (0.000)` \| `3/40 (0.075)`** | **`0/115 (0.000)` \| `3/40 (0.075)`** | **`0.0000`** | **`0.0750`** | **`2.04`** |
| `tta_gated_conservative_9_0s` | Yes | `0/115 (0.000)` \| `7/40 (0.175)` | `0/115 (0.000)` \| `7/40 (0.175)` | `0/115 (0.000)` \| `7/40 (0.175)` | `0.0000` | `0.1750` | `2.16` |
| `always_do_not_cross` | Yes | `0/115 (0.000)` \| `7/40 (0.175)` | `0/115 (0.000)` \| `9/40 (0.225)` | `0/115 (0.000)` \| `10/40 (0.250)` | `0.0000` | `0.2500` | `2.26` |

Setting $\tau_{\text{miss}} = 0.0$ over the restrictive candidate subset (`always_do_not_cross`, `tta_gated_conservative_9_0s`) triggers explicit infeasibility reporting (`status = "all_candidates_failed"`, `all_candidates_failed = true`, `selected_candidate_id = null`), preserving each profile's exact numerator and denominator (`7/40`, `9/40`, and `10/40`) alongside per-profile violation diagnostics.

## Epistemic Distinctions

### Observations from Prior Participants

Zero human-participant trials are executed in this repository or benchmark. Legacy defiance multipliers in `SumoWithAVs/config.py` encode heuristic weights inspired by prior pedestrian-AV literature. Consequently, group-specific human unsafe-entry probabilities, compliance shifts, and missed-opportunity tolerances require empirical measurement from human participants before informing deployment claims.

### Outputs from Synthetic Fixtures and Headless SUMO

All reported counts, rates, delays, sensitivity curves, and selector rankings (`4` fixture events, `64` headless smoke rows, `155` `Small_Test_Network` opportunity windows, `77/115` unsafe entries for `num_profile_impatient` under `always_yield_go`, and `0/115` unsafe entries with `3/40` missed safe opportunities under `tta_gated_balanced_6_8s`) are deterministic computational outputs generated from synthetic parameter profiles and Eclipse SUMO `1.28.0` trajectories at `seed = 42`.

### Assumptions for Future Studies

Future empirical human-subjects studies must test and calibrate four modelling assumptions:

1. **Pre-decision vehicle kinematics:** Opportunity labels project clearance time from pre-decision constant-velocity time-to-arrival; early vehicle yielding deceleration changes perceived physical clearance margins.
2. **Crossing-time heterogeneity:** Required crossing duration $T_{\text{cross}}$ varies with pedestrian mobility speed, start-up latency, and street width, shifting safe and unsafe denominators as quantified in the sensitivity table.
3. **Emergency conflict kinematics:** Physical conflict detection assumes `driver_reaction_time = 0.5 s` and vehicle `emergencyDecel` (`9.0 m/s^2`), which bound dry-pavement braking performance.
4. **Repeated-exposure signal trust:** Synthetic profiles apply stationary gap-shift parameters per signal token, leaving habituation and trust erosion after repeated misleading prompts to empirical measurement.
