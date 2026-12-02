#!/usr/bin/env python
"""Pedestrian crossing-opportunity endpoints, fixtures, scorer, and minimax signal selector.

Separates three independent scenario inputs:
1. Physical pre-decision vehicle trajectory (used with a documented crossing-time assumption
   to derive ``"safe"`` vs ``"unsafe"`` crossing-opportunity labels and physical emergency
   stopping-distance kinematics).
2. Emitted vehicle signal (e.g. ``"none"``, ``"yield_go"``, ``"do_not_cross"``, or candidate
   advisory rules).
3. Synthetic pedestrian action (``"cross"`` or ``"wait"``, either supplied directly or sampled
   reproducibly from numerical behaviour profiles).

Multiple consecutive frames of waiting within the same vehicle-gap opportunity window are
collapsed into a single opportunity evaluation so waiting frames count once while preserving
accumulated waiting delay separately from error counts.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import importlib.util
import json
import math
import os
import pathlib
import random
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, replace
from typing import Literal

THIS_DIR = pathlib.Path(__file__).resolve().parent
REPO_ROOT = THIS_DIR.parent
if str(THIS_DIR) not in sys.path:
    sys.path.insert(0, str(THIS_DIR))

import config as cf

OpportunityLabel = Literal["safe", "unsafe"]
PedestrianAction = Literal["cross", "wait"]

# Documented baseline crossing-time assumption (seconds):
# Derived from Small_Test_Network unprioritized crossing ':J3_c0' width (6.40 m in
# resources/testNetwork/BasicNetwork.net.xml) divided by config.est_walking_speed (1.0 m/s).
DEFAULT_ASSUMED_CROSSING_TIME_S: float = 6.4
PLAUSIBLE_ASSUMED_CROSSING_TIMES_S: tuple[float, ...] = (3.5, 4.5, 5.5, 6.4, 7.5, 8.5)
DEFAULT_STEP_LENGTH_S: float = 1.0
DEFAULT_EMERGENCY_DECEL_MPS2: float = 9.0

EXPORT_COLUMNS: tuple[str, ...] = (
    "scenario_id",
    "opportunity_window_id",
    "waiting_frames_collapsed",
    "pre_decision_trajectory",
    "pre_decision_tta_s",
    "assumed_crossing_time_s",
    "signal",
    "opportunity_label",
    "action",
    "delay",
    "conflict_indicator",
)


@dataclass(frozen=True)
class TrajectoryFrame:
    """Single pre-decision observation frame for the closest approaching vehicle."""

    time_s: float
    vehicle_id: str
    lane_id: str
    distance_to_crossing_m: float
    speed_mps: float
    emergency_decel_mps2: float = DEFAULT_EMERGENCY_DECEL_MPS2

    def to_dict(self) -> dict[str, object]:
        distance = (
            None
            if math.isinf(self.distance_to_crossing_m)
            else round(self.distance_to_crossing_m, 4)
        )
        return {
            "time_s": round(self.time_s, 4),
            "vehicle_id": self.vehicle_id,
            "lane_id": self.lane_id,
            "distance_to_crossing_m": distance,
            "speed_mps": round(self.speed_mps, 4),
            "emergency_decel_mps2": round(self.emergency_decel_mps2, 4),
        }


@dataclass(frozen=True)
class PreDecisionTrajectory:
    """Pre-decision physical trajectory approaching a pedestrian crossing."""

    crossing_id: str
    crossing_width_m: float
    frames: tuple[TrajectoryFrame, ...]
    driver_reaction_time_s: float = cf.driver_reaction_time

    def __post_init__(self) -> None:
        if not self.frames:
            raise ValueError(
                "PreDecisionTrajectory requires at least one pre-decision frame."
            )
        times = [frame.time_s for frame in self.frames]
        if times != sorted(times):
            raise ValueError(
                "PreDecisionTrajectory frames must be ordered non-decreasingly in time."
            )

    @property
    def decision_onset_frame(self) -> TrajectoryFrame:
        """Frame immediately preceding the opportunity window's crossing decision."""
        return self.frames[-1]

    def pre_decision_tta_s(self) -> float:
        """Compute pre-decision time-to-arrival (seconds) from pre-decision vehicle kinematics."""
        onset = self.decision_onset_frame
        if not onset.vehicle_id or math.isinf(onset.distance_to_crossing_m):
            return math.inf
        if onset.distance_to_crossing_m <= 0.0:
            return 0.0
        if onset.speed_mps <= 0.0:
            return math.inf
        return onset.distance_to_crossing_m / onset.speed_mps

    def stopping_distance_m(self) -> float:
        """Compute minimal vehicle stopping distance using PedSUMO's reaction + braking model."""
        onset = self.decision_onset_frame
        if not onset.vehicle_id or onset.speed_mps <= 0.0:
            return 0.0
        if onset.emergency_decel_mps2 <= 0.0:
            return math.inf
        reaction_distance = onset.speed_mps * self.driver_reaction_time_s
        braking_distance = (onset.speed_mps**2) / (2.0 * onset.emergency_decel_mps2)
        return reaction_distance + braking_distance

    def within_stopping_distance(self) -> bool:
        """Return True when a moving vehicle's minimal stopping distance reaches the crossing."""
        onset = self.decision_onset_frame
        if not onset.vehicle_id or onset.speed_mps <= 0.0:
            return False
        if math.isinf(onset.distance_to_crossing_m):
            return False
        return self.stopping_distance_m() >= onset.distance_to_crossing_m

    def to_serializable(self) -> list[dict[str, object]]:
        return [frame.to_dict() for frame in self.frames]


@dataclass(frozen=True)
class OpportunityWindowSpec:
    """Defines a bounded opportunity window so multi-frame waiting is counted once."""

    window_id: str
    start_time_s: float
    duration_frames: int = 1
    step_length_s: float = DEFAULT_STEP_LENGTH_S

    def __post_init__(self) -> None:
        if self.duration_frames < 1:
            raise ValueError(
                "OpportunityWindowSpec.duration_frames must be at least 1."
            )
        if self.step_length_s <= 0.0:
            raise ValueError("OpportunityWindowSpec.step_length_s must be positive.")


@dataclass(frozen=True)
class CrossingScenario:
    """Scenario with independent physical trajectory, emitted signal, and pedestrian actions.

    ``frame_actions`` records per-frame decisions inside ``window`` (e.g. ``("wait", "wait", "wait")``
    when waiting across three consecutive simulation steps). All waiting frames in ``window``
    collapse to a single ``OpportunityEvent``.
    """

    scenario_id: str
    pre_decision_trajectory: PreDecisionTrajectory
    window: OpportunityWindowSpec
    signal: str = "none"
    frame_actions: tuple[PedestrianAction, ...] = ("wait",)
    hand_label: OpportunityLabel | None = None
    description: str = ""

    def __post_init__(self) -> None:
        if not self.frame_actions:
            raise ValueError(
                "CrossingScenario.frame_actions must contain at least one action."
            )
        for act in self.frame_actions:
            if act not in ("cross", "wait"):
                raise ValueError(f"Unsupported pedestrian action: {act!r}")

    def with_signal(self, new_signal: str) -> CrossingScenario:
        """Return a copy with only the emitted signal changed, preserving physical ground truth."""
        return replace(self, signal=new_signal)

    def with_actions(
        self, frame_actions: Sequence[PedestrianAction]
    ) -> CrossingScenario:
        """Return a copy with updated synthetic pedestrian actions, preserving trajectory and signal."""
        return replace(self, frame_actions=tuple(frame_actions))


@dataclass(frozen=True)
class OpportunityEvent:
    """Evaluated crossing-opportunity endpoint record (one record per opportunity window)."""

    scenario_id: str
    opportunity_window_id: str
    waiting_frames_collapsed: int
    pre_decision_trajectory: tuple[TrajectoryFrame, ...]
    pre_decision_tta_s: float
    assumed_crossing_time_s: float
    signal: str
    opportunity_label: OpportunityLabel
    action: PedestrianAction
    delay: float
    conflict_indicator: bool
    within_stopping_distance: bool

    def to_export_dict(self) -> dict[str, object]:
        tta_out: float | str = (
            "inf"
            if math.isinf(self.pre_decision_tta_s)
            else round(self.pre_decision_tta_s, 4)
        )
        return {
            "scenario_id": self.scenario_id,
            "opportunity_window_id": self.opportunity_window_id,
            "waiting_frames_collapsed": self.waiting_frames_collapsed,
            "pre_decision_trajectory": [
                frame.to_dict() for frame in self.pre_decision_trajectory
            ],
            "pre_decision_tta_s": tta_out,
            "assumed_crossing_time_s": round(self.assumed_crossing_time_s, 4),
            "signal": self.signal,
            "opportunity_label": self.opportunity_label,
            "action": self.action,
            "delay": round(self.delay, 4),
            "conflict_indicator": self.conflict_indicator,
        }

    def to_csv_row(self) -> list[object]:
        exported = self.to_export_dict()
        exported["pre_decision_trajectory"] = json.dumps(
            exported["pre_decision_trajectory"], separators=(",", ":")
        )
        return [exported[col] for col in EXPORT_COLUMNS]


def label_crossing_opportunity(
    trajectory: PreDecisionTrajectory,
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
) -> OpportunityLabel:
    """Label a crossing opportunity solely from pre-decision trajectory and crossing-time assumption."""
    if assumed_crossing_time_s <= 0.0:
        raise ValueError("assumed_crossing_time_s must be positive.")
    return (
        "safe"
        if trajectory.pre_decision_tta_s() >= assumed_crossing_time_s
        else "unsafe"
    )


def resolve_window_action_and_delay(
    window: OpportunityWindowSpec,
    frame_actions: Sequence[PedestrianAction],
) -> tuple[PedestrianAction, float, int]:
    """Collapse per-frame actions within one opportunity window into one action and delay (seconds).

    If ``"cross"`` occurs at frame index ``k``, the window action is ``"cross"`` after ``k`` waiting
    frames (``delay = k * step_length_s``). If every frame in the window is ``"wait"``, all waiting
    frames collapse into one ``"wait"`` outcome with ``delay = waiting_frames * step_length_s``.
    """
    bounded_actions = list(frame_actions[: window.duration_frames])
    if len(bounded_actions) < window.duration_frames and all(
        a == "wait" for a in bounded_actions
    ):
        bounded_actions.extend(
            ["wait"] * (window.duration_frames - len(bounded_actions))
        )

    for idx, act in enumerate(bounded_actions):
        if act == "cross":
            return "cross", idx * window.step_length_s, idx

    waiting_frames = len(bounded_actions)
    return "wait", waiting_frames * window.step_length_s, waiting_frames


def evaluate_scenario(
    scenario: CrossingScenario,
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
) -> OpportunityEvent:
    """Evaluate a single ``CrossingScenario`` into an ``OpportunityEvent``."""
    opportunity_label = label_crossing_opportunity(
        scenario.pre_decision_trajectory,
        assumed_crossing_time_s=assumed_crossing_time_s,
    )
    action, delay_s, waiting_frames = resolve_window_action_and_delay(
        scenario.window,
        scenario.frame_actions,
    )
    stopping_conflict = scenario.pre_decision_trajectory.within_stopping_distance()
    conflict_indicator = bool(action == "cross" and stopping_conflict)
    return OpportunityEvent(
        scenario_id=scenario.scenario_id,
        opportunity_window_id=scenario.window.window_id,
        waiting_frames_collapsed=waiting_frames,
        pre_decision_trajectory=scenario.pre_decision_trajectory.frames,
        pre_decision_tta_s=scenario.pre_decision_trajectory.pre_decision_tta_s(),
        assumed_crossing_time_s=assumed_crossing_time_s,
        signal=scenario.signal,
        opportunity_label=opportunity_label,
        action=action,
        delay=delay_s,
        conflict_indicator=conflict_indicator,
        within_stopping_distance=stopping_conflict,
    )


def evaluate_scenarios(
    scenarios: Iterable[CrossingScenario],
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
) -> list[OpportunityEvent]:
    """Evaluate an ordered sequence of crossing scenarios."""
    return [
        evaluate_scenario(scenario, assumed_crossing_time_s=assumed_crossing_time_s)
        for scenario in scenarios
    ]


@dataclass(frozen=True)
class OpportunityRate:
    """Rate preserving numerator, denominator, and explicit undefined state when denominator == 0."""

    numerator: int
    denominator: int
    rate: float | None

    @property
    def defined(self) -> bool:
        return self.denominator > 0 and self.rate is not None

    @classmethod
    def from_counts(cls, numerator: int, denominator: int) -> OpportunityRate:
        if denominator < 0 or numerator < 0:
            raise ValueError("Counts must be non-negative.")
        if denominator == 0:
            return cls(numerator=numerator, denominator=0, rate=None)
        return cls(
            numerator=numerator, denominator=denominator, rate=numerator / denominator
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "numerator": self.numerator,
            "denominator": self.denominator,
            "rate": None if self.rate is None else round(self.rate, 6),
            "defined": self.defined,
        }


@dataclass(frozen=True)
class DelaySummary:
    """Waiting-delay summary computed separately from safety and missed-crossing error counts."""

    opportunity_count: int
    total_delay_s: float
    mean_delay_s: float | None
    max_delay_s: float | None
    safe_opportunity_delay_s: float
    unsafe_opportunity_delay_s: float

    def to_dict(self) -> dict[str, object]:
        return {
            "opportunity_count": self.opportunity_count,
            "total_delay_s": round(self.total_delay_s, 4),
            "mean_delay_s": None
            if self.mean_delay_s is None
            else round(self.mean_delay_s, 4),
            "max_delay_s": None
            if self.max_delay_s is None
            else round(self.max_delay_s, 4),
            "safe_opportunity_delay_s": round(self.safe_opportunity_delay_s, 4),
            "unsafe_opportunity_delay_s": round(self.unsafe_opportunity_delay_s, 4),
        }


@dataclass(frozen=True)
class EndpointScore:
    """Aggregate endpoint metrics separating unsafe-entry rate, missed-safe rate, conflict, and delay."""

    assumed_crossing_time_s: float
    total_opportunities: int
    unsafe_entry: OpportunityRate
    missed_safe: OpportunityRate
    conflict_count: int
    conflict_per_entry: OpportunityRate
    delay: DelaySummary

    def to_dict(self) -> dict[str, object]:
        return {
            "assumed_crossing_time_s": round(self.assumed_crossing_time_s, 4),
            "total_opportunities": self.total_opportunities,
            "unsafe_entry": self.unsafe_entry.to_dict(),
            "missed_safe": self.missed_safe.to_dict(),
            "conflict_count": self.conflict_count,
            "conflict_per_entry": self.conflict_per_entry.to_dict(),
            "delay": self.delay.to_dict(),
        }


def score_opportunity_events(
    events: Sequence[OpportunityEvent],
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
) -> EndpointScore:
    """Score crossing-opportunity events with separate denominators and separate delay summary."""
    unsafe_opportunities = 0
    unsafe_entries = 0
    safe_opportunities = 0
    missed_safe_crossings = 0
    total_entries = 0
    conflict_count = 0

    total_delay_s = 0.0
    safe_delay_s = 0.0
    unsafe_delay_s = 0.0
    max_delay_s: float | None = None

    for event in events:
        if event.action == "cross":
            total_entries += 1
        if event.conflict_indicator:
            conflict_count += 1

        if event.opportunity_label == "unsafe":
            unsafe_opportunities += 1
            unsafe_delay_s += event.delay
            if event.action == "cross":
                unsafe_entries += 1
        else:
            safe_opportunities += 1
            safe_delay_s += event.delay
            if event.action == "wait":
                missed_safe_crossings += 1

        total_delay_s += event.delay
        if max_delay_s is None or event.delay > max_delay_s:
            max_delay_s = event.delay

    count = len(events)
    delay_summary = DelaySummary(
        opportunity_count=count,
        total_delay_s=total_delay_s,
        mean_delay_s=(total_delay_s / count) if count > 0 else None,
        max_delay_s=max_delay_s,
        safe_opportunity_delay_s=safe_delay_s,
        unsafe_opportunity_delay_s=unsafe_delay_s,
    )
    return EndpointScore(
        assumed_crossing_time_s=assumed_crossing_time_s,
        total_opportunities=count,
        unsafe_entry=OpportunityRate.from_counts(unsafe_entries, unsafe_opportunities),
        missed_safe=OpportunityRate.from_counts(
            missed_safe_crossings, safe_opportunities
        ),
        conflict_count=conflict_count,
        conflict_per_entry=OpportunityRate.from_counts(conflict_count, total_entries),
        delay=delay_summary,
    )


def score_by_signal(
    events: Sequence[OpportunityEvent],
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
) -> dict[str, EndpointScore]:
    """Group events by emitted signal and compute ``EndpointScore`` per signal."""
    grouped: dict[str, list[OpportunityEvent]] = {}
    for event in events:
        grouped.setdefault(event.signal, []).append(event)
    return {
        signal: score_opportunity_events(
            sig_events, assumed_crossing_time_s=assumed_crossing_time_s
        )
        for signal, sig_events in sorted(grouped.items())
    }


def analyze_crossing_time_sensitivity(
    scenarios: Sequence[CrossingScenario],
    assumed_crossing_times_s: Sequence[float] = PLAUSIBLE_ASSUMED_CROSSING_TIMES_S,
) -> list[dict[str, object]]:
    """Evaluate label and endpoint-rate sensitivity across plausible assumed crossing durations."""
    results: list[dict[str, object]] = []
    for crossing_time_s in assumed_crossing_times_s:
        events = evaluate_scenarios(scenarios, assumed_crossing_time_s=crossing_time_s)
        score = score_opportunity_events(
            events, assumed_crossing_time_s=crossing_time_s
        )
        labels_by_id = {event.scenario_id: event.opportunity_label for event in events}
        results.append(
            {
                "assumed_crossing_time_s": round(crossing_time_s, 4),
                "safe_opportunities": score.missed_safe.denominator,
                "unsafe_opportunities": score.unsafe_entry.denominator,
                "unsafe_entry": score.unsafe_entry.to_dict(),
                "missed_safe": score.missed_safe.to_dict(),
                "conflict_count": score.conflict_count,
                "delay": score.delay.to_dict(),
                "labels_by_scenario": labels_by_id,
            }
        )
    return results


def build_hand_labelled_fixtures() -> tuple[
    CrossingScenario, CrossingScenario, CrossingScenario, CrossingScenario
]:
    """Return four hand-labelled fixtures spanning (safe, unsafe) x (cross, wait).

    Includes two misleading signals:
    - ``fixture_safe_wait_misleading_stop``: safe 7.5 s gap with misleading ``"do_not_cross"`` warning
      and 4 consecutive frames of waiting collapsed into one missed safe opportunity.
    - ``fixture_unsafe_cross_misleading_go``: unsafe 0.75 s gap (inside vehicle stopping distance) with
      misleading ``"yield_go"`` prompt inducing an unsafe entry and stopping-distance conflict.
    """
    # 1. Safe opportunity + cross (aligned permissive signal, immediate entry, 0 s delay)
    f_safe_cross = CrossingScenario(
        scenario_id="fixture_safe_cross_aligned",
        pre_decision_trajectory=PreDecisionTrajectory(
            crossing_id=":J3_c0",
            crossing_width_m=6.4,
            frames=(
                TrajectoryFrame(10.0, "av_0", "E2_1", 100.0, 10.0, 9.0),
                TrajectoryFrame(11.0, "av_0", "E2_1", 90.0, 10.0, 9.0),
                TrajectoryFrame(12.0, "av_0", "E2_1", 80.0, 10.0, 9.0),
            ),
        ),
        window=OpportunityWindowSpec(
            window_id="win_safe_cross_01", start_time_s=12.0, duration_frames=4
        ),
        signal="yield_go",
        frame_actions=("cross",),
        hand_label="safe",
        description="Safe 8.0 s gap at :J3_c0 with aligned yield_go signal; pedestrian crosses immediately.",
    )

    # 2. Safe opportunity + wait (misleading do_not_cross signal; 4 waiting frames counted once)
    f_safe_wait = CrossingScenario(
        scenario_id="fixture_safe_wait_misleading_stop",
        pre_decision_trajectory=PreDecisionTrajectory(
            crossing_id=":J3_c0",
            crossing_width_m=6.4,
            frames=(
                TrajectoryFrame(20.0, "av_1", "E2_1", 76.0, 8.0, 9.0),
                TrajectoryFrame(21.0, "av_1", "E2_1", 68.0, 8.0, 9.0),
                TrajectoryFrame(22.0, "av_1", "E2_1", 60.0, 8.0, 9.0),
            ),
        ),
        window=OpportunityWindowSpec(
            window_id="win_safe_wait_01", start_time_s=22.0, duration_frames=4
        ),
        signal="do_not_cross",
        frame_actions=("wait", "wait", "wait", "wait"),
        hand_label="safe",
        description=(
            "Safe 7.5 s gap at :J3_c0 where a misleading do_not_cross signal causes 4 frames "
            "of waiting, counted once as a single missed safe opportunity."
        ),
    )

    # 3. Unsafe opportunity + cross (misleading yield_go signal; emergency stopping conflict)
    f_unsafe_cross = CrossingScenario(
        scenario_id="fixture_unsafe_cross_misleading_go",
        pre_decision_trajectory=PreDecisionTrajectory(
            crossing_id=":J3_c0",
            crossing_width_m=6.4,
            frames=(
                TrajectoryFrame(30.0, "av_2", "-E3_1", 33.0, 12.0, 9.0),
                TrajectoryFrame(31.0, "av_2", "-E3_1", 21.0, 12.0, 9.0),
                TrajectoryFrame(32.0, "av_2", "-E3_1", 9.0, 12.0, 9.0),
            ),
        ),
        window=OpportunityWindowSpec(
            window_id="win_unsafe_cross_01", start_time_s=32.0, duration_frames=3
        ),
        signal="yield_go",
        frame_actions=("cross",),
        hand_label="unsafe",
        description=(
            "Unsafe 0.75 s gap (9.0 m < 14.0 m stopping distance) where a misleading yield_go "
            "signal induces an unsafe entry and an emergency stopping-distance conflict."
        ),
    )

    # 4. Unsafe opportunity + wait (aligned do_not_cross warning; 5 waiting frames counted once)
    f_unsafe_wait = CrossingScenario(
        scenario_id="fixture_unsafe_wait_aligned",
        pre_decision_trajectory=PreDecisionTrajectory(
            crossing_id=":J3_c0",
            crossing_width_m=6.4,
            frames=(
                TrajectoryFrame(40.0, "av_3", "-E3_1", 65.0, 10.0, 9.0),
                TrajectoryFrame(41.0, "av_3", "-E3_1", 55.0, 10.0, 9.0),
                TrajectoryFrame(42.0, "av_3", "-E3_1", 45.0, 10.0, 9.0),
            ),
        ),
        window=OpportunityWindowSpec(
            window_id="win_unsafe_wait_01", start_time_s=42.0, duration_frames=5
        ),
        signal="do_not_cross",
        frame_actions=("wait", "wait", "wait", "wait", "wait"),
        hand_label="unsafe",
        description=(
            "Unsafe 4.5 s gap at :J3_c0 with aligned do_not_cross warning; 5 waiting frames "
            "collapse into one safe wait on an unsafe opportunity."
        ),
    )

    return (f_safe_cross, f_safe_wait, f_unsafe_cross, f_unsafe_wait)


# ---------------------------------------------------------------------------
# Numerical synthetic behaviour profiles, policies, and shared-signal selector
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SyntheticBehaviourProfile:
    """Purely numerical synthetic gap-acceptance profile for benchmark and selector tests.

    Group-specific human estimates require measured participant data and must not be inferred
    from synthetic parameter sets.

    The profile accepts a crossing opportunity with probability:
        p_cross = sigmoid(gap_slope * (effective_tta_s - effective_critical_gap_s))
    where ``effective_critical_gap_s = max(0.0, critical_gap_s - signal_gap_shift_s.get(signal, 0.0))``.
    Positive ``signal_gap_shift_s[signal]`` lowers the acceptance threshold (encouraging entry);
    negative ``signal_gap_shift_s[signal]`` raises the threshold (encouraging waiting).
    Setting ``policy_mode`` to ``"always_wait"`` or ``"always_cross"`` overrides sampling.
    """

    profile_id: str
    critical_gap_s: float = 6.4
    gap_slope: float = 2.0
    signal_gap_shift_s: tuple[tuple[str, float], ...] = (
        ("none", 0.0),
        ("yield_go", 3.5),
        ("cautious_go", 1.2),
        ("do_not_cross", -4.5),
    )
    policy_mode: Literal["numerical", "always_wait", "always_cross"] = "numerical"

    def crossing_probability(
        self, trajectory: PreDecisionTrajectory, signal: str
    ) -> float:
        if self.policy_mode == "always_wait":
            return 0.0
        if self.policy_mode == "always_cross":
            return 1.0

        shift_map = dict(self.signal_gap_shift_s)
        effective_threshold = max(0.0, self.critical_gap_s - shift_map.get(signal, 0.0))
        tta = trajectory.pre_decision_tta_s()
        if math.isinf(tta):
            return 1.0
        margin = tta - effective_threshold
        if math.isinf(self.gap_slope):
            return 1.0 if margin >= 0.0 else 0.0
        z = self.gap_slope * margin
        if z >= 35.0:
            return 1.0
        if z <= -35.0:
            return 0.0
        return 1.0 / (1.0 + math.exp(-z))

    def decide_window_actions(
        self,
        scenario: CrossingScenario,
        rng: random.Random,
    ) -> tuple[PedestrianAction, ...]:
        """Sample synthetic pedestrian actions for ``scenario`` using ``rng``."""
        if self.policy_mode == "always_wait":
            return ("wait",) * scenario.window.duration_frames
        if self.policy_mode == "always_cross":
            return ("cross",)

        prob = self.crossing_probability(
            scenario.pre_decision_trajectory, scenario.signal
        )
        if rng.random() <= prob:
            return ("cross",)
        return ("wait",) * scenario.window.duration_frames


ALWAYS_WAIT_PROFILE = SyntheticBehaviourProfile(
    profile_id="policy_always_wait",
    policy_mode="always_wait",
)
ALWAYS_CROSS_PROFILE = SyntheticBehaviourProfile(
    profile_id="policy_always_cross",
    policy_mode="always_cross",
)


def default_synthetic_profiles() -> tuple[SyntheticBehaviourProfile, ...]:
    """Return diverse numerical synthetic profiles spanning low, nominal, and cautious thresholds."""
    return (
        SyntheticBehaviourProfile(
            profile_id="num_profile_impatient",
            critical_gap_s=5.2,
            gap_slope=2.2,
            signal_gap_shift_s=(
                ("none", 0.0),
                ("yield_go", 3.8),
                ("cautious_go", 0.8),
                ("do_not_cross", -4.0),
            ),
        ),
        SyntheticBehaviourProfile(
            profile_id="num_profile_nominal",
            critical_gap_s=6.4,
            gap_slope=2.5,
            signal_gap_shift_s=(
                ("none", 0.0),
                ("yield_go", 3.2),
                ("cautious_go", 0.6),
                ("do_not_cross", -4.5),
            ),
        ),
        SyntheticBehaviourProfile(
            profile_id="num_profile_hesitant",
            critical_gap_s=7.4,
            gap_slope=2.0,
            signal_gap_shift_s=(
                ("none", 0.0),
                ("yield_go", 2.8),
                ("cautious_go", 1.1),
                ("do_not_cross", -5.0),
            ),
        ),
    )


def _derive_stream_seed(seed: int, *parts: str) -> int:
    digest = hashlib.sha256(f"{seed}::{'::'.join(parts)}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def simulate_profile_on_scenarios(
    profile: SyntheticBehaviourProfile,
    scenarios: Sequence[CrossingScenario],
    *,
    seed: int = cf.random_seed,
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
    signal_emitter: Callable[[PreDecisionTrajectory], str] | str | None = None,
) -> list[OpportunityEvent]:
    """Simulate ``profile`` across ``scenarios`` reproducibly for a fixed ``seed``."""
    events: list[OpportunityEvent] = []
    for scenario in scenarios:
        if signal_emitter is None:
            emitted_signal = scenario.signal
        elif isinstance(signal_emitter, str):
            emitted_signal = signal_emitter
        else:
            emitted_signal = signal_emitter(scenario.pre_decision_trajectory)

        scenario_with_signal = scenario.with_signal(emitted_signal)
        rng = random.Random(
            _derive_stream_seed(
                seed, profile.profile_id, scenario.scenario_id, emitted_signal
            )
        )
        actions = profile.decide_window_actions(scenario_with_signal, rng)
        realized = scenario_with_signal.with_actions(actions)
        events.append(
            evaluate_scenario(realized, assumed_crossing_time_s=assumed_crossing_time_s)
        )
    return events


@dataclass(frozen=True)
class CandidateSignal:
    """Candidate shared signal rule evaluated identically across all synthetic profiles."""

    candidate_id: str
    description: str
    emitter: Callable[[PreDecisionTrajectory], str] | str

    def emit(self, trajectory: PreDecisionTrajectory) -> str:
        if isinstance(self.emitter, str):
            return self.emitter
        return self.emitter(trajectory)


def default_candidate_signals() -> tuple[CandidateSignal, ...]:
    """Return candidate shared signals ranging from unconditional prompts to TTA-gated advisories."""
    return (
        CandidateSignal(
            candidate_id="always_yield_go",
            description="Unconditional permissive signal ('yield_go' on every approach).",
            emitter="yield_go",
        ),
        CandidateSignal(
            candidate_id="always_do_not_cross",
            description="Unconditional restrictive warning ('do_not_cross' on every approach).",
            emitter="do_not_cross",
        ),
        CandidateSignal(
            candidate_id="unassisted_baseline",
            description="No external signal ('none' on every approach).",
            emitter="none",
        ),
        CandidateSignal(
            candidate_id="tta_gated_balanced_6_8s",
            description="Emits 'cautious_go' when pre-decision TTA >= 6.8 s and 'do_not_cross' otherwise.",
            emitter=lambda traj: (
                "cautious_go" if traj.pre_decision_tta_s() >= 6.8 else "do_not_cross"
            ),
        ),
        CandidateSignal(
            candidate_id="tta_gated_conservative_9_0s",
            description="Emits 'cautious_go' only when pre-decision TTA >= 9.0 s and 'do_not_cross' otherwise.",
            emitter=lambda traj: (
                "cautious_go" if traj.pre_decision_tta_s() >= 9.0 else "do_not_cross"
            ),
        ),
    )


@dataclass(frozen=True)
class CandidateProfileEvaluation:
    """Preserves profile-level numerators, denominators, rates, conflicts, and delays."""

    profile_id: str
    unsafe_entry: OpportunityRate
    missed_safe: OpportunityRate
    conflict_count: int
    delay: DelaySummary
    exceeds_missed_ceiling: bool
    has_undefined_rate: bool

    def to_dict(self) -> dict[str, object]:
        return {
            "profile_id": self.profile_id,
            "unsafe_entry": self.unsafe_entry.to_dict(),
            "missed_safe": self.missed_safe.to_dict(),
            "conflict_count": self.conflict_count,
            "delay": self.delay.to_dict(),
            "exceeds_missed_ceiling": self.exceeds_missed_ceiling,
            "has_undefined_rate": self.has_undefined_rate,
        }


@dataclass(frozen=True)
class CandidateEvaluationSummary:
    """Evaluation of one shared signal candidate across all synthetic profiles."""

    candidate_id: str
    description: str
    feasible: bool
    failure_reasons: tuple[str, ...]
    worst_unsafe_entry_rate: float | None
    worst_missed_safe_rate: float | None
    mean_delay_s: float
    profile_evaluations: tuple[CandidateProfileEvaluation, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "candidate_id": self.candidate_id,
            "description": self.description,
            "feasible": self.feasible,
            "failure_reasons": list(self.failure_reasons),
            "worst_unsafe_entry_rate": (
                None
                if self.worst_unsafe_entry_rate is None
                else round(self.worst_unsafe_entry_rate, 6)
            ),
            "worst_missed_safe_rate": (
                None
                if self.worst_missed_safe_rate is None
                else round(self.worst_missed_safe_rate, 6)
            ),
            "mean_delay_s": round(self.mean_delay_s, 4),
            "profile_evaluations": [p.to_dict() for p in self.profile_evaluations],
        }


@dataclass(frozen=True)
class SharedSignalSelectionResult:
    """Result of minimax shared-signal selection under a missed-opportunity ceiling."""

    missed_opportunity_ceiling: float
    assumed_crossing_time_s: float
    seed: int
    selected_candidate_id: str | None
    all_candidates_failed: bool
    status: Literal["selected", "all_candidates_failed"]
    selected_worst_unsafe_entry_rate: float | None
    candidate_summaries: tuple[CandidateEvaluationSummary, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "missed_opportunity_ceiling": round(self.missed_opportunity_ceiling, 6),
            "assumed_crossing_time_s": round(self.assumed_crossing_time_s, 4),
            "seed": self.seed,
            "selected_candidate_id": self.selected_candidate_id,
            "all_candidates_failed": self.all_candidates_failed,
            "status": self.status,
            "selected_worst_unsafe_entry_rate": (
                None
                if self.selected_worst_unsafe_entry_rate is None
                else round(self.selected_worst_unsafe_entry_rate, 6)
            ),
            "candidate_summaries": [c.to_dict() for c in self.candidate_summaries],
        }


def select_shared_signal(
    candidates: Sequence[CandidateSignal],
    profiles: Sequence[SyntheticBehaviourProfile],
    scenarios: Sequence[CrossingScenario],
    *,
    missed_opportunity_ceiling: float = 0.25,
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
    seed: int = cf.random_seed,
) -> SharedSignalSelectionResult:
    """Select a shared signal minimising the worst profile's unsafe-entry rate subject to a ceiling.

    Explicitly reports ``all_candidates_failed=True`` and ``selected_candidate_id=None`` whenever
    every candidate violates ``missed_opportunity_ceiling`` or lacks defined opportunity denominators.
    Preserves profile-level numerators and denominators for every candidate and profile.
    """
    if not (0.0 <= missed_opportunity_ceiling <= 1.0):
        raise ValueError("missed_opportunity_ceiling must lie in [0.0, 1.0].")
    if not candidates:
        raise ValueError("candidates must be non-empty.")
    if not profiles:
        raise ValueError("profiles must be non-empty.")

    summaries: list[CandidateEvaluationSummary] = []
    for candidate in candidates:
        profile_evals: list[CandidateProfileEvaluation] = []
        failure_reasons: list[str] = []
        unsafe_rates: list[float] = []
        missed_rates: list[float] = []
        delays: list[float] = []

        for profile in profiles:
            events = simulate_profile_on_scenarios(
                profile,
                scenarios,
                seed=seed,
                assumed_crossing_time_s=assumed_crossing_time_s,
                signal_emitter=candidate.emit,
            )
            score = score_opportunity_events(
                events, assumed_crossing_time_s=assumed_crossing_time_s
            )
            has_undefined = (not score.unsafe_entry.defined) or (
                not score.missed_safe.defined
            )
            exceeds_ceiling = (
                score.missed_safe.rate is not None
                and score.missed_safe.rate > missed_opportunity_ceiling + 1e-12
            )
            if has_undefined:
                failure_reasons.append(
                    f"{profile.profile_id}: undefined rate "
                    f"(unsafe_denom={score.unsafe_entry.denominator}, "
                    f"safe_denom={score.missed_safe.denominator})"
                )
            if exceeds_ceiling and score.missed_safe.rate is not None:
                failure_reasons.append(
                    f"{profile.profile_id}: missed_safe_rate={score.missed_safe.rate:.4f} "
                    f"({score.missed_safe.numerator}/{score.missed_safe.denominator}) "
                    f"> ceiling={missed_opportunity_ceiling:.4f}"
                )
            if score.unsafe_entry.rate is not None:
                unsafe_rates.append(score.unsafe_entry.rate)
            if score.missed_safe.rate is not None:
                missed_rates.append(score.missed_safe.rate)
            if score.delay.mean_delay_s is not None:
                delays.append(score.delay.mean_delay_s)

            profile_evals.append(
                CandidateProfileEvaluation(
                    profile_id=profile.profile_id,
                    unsafe_entry=score.unsafe_entry,
                    missed_safe=score.missed_safe,
                    conflict_count=score.conflict_count,
                    delay=score.delay,
                    exceeds_missed_ceiling=exceeds_ceiling,
                    has_undefined_rate=has_undefined,
                )
            )

        feasible = len(failure_reasons) == 0
        summaries.append(
            CandidateEvaluationSummary(
                candidate_id=candidate.candidate_id,
                description=candidate.description,
                feasible=feasible,
                failure_reasons=tuple(failure_reasons),
                worst_unsafe_entry_rate=max(unsafe_rates) if unsafe_rates else None,
                worst_missed_safe_rate=max(missed_rates) if missed_rates else None,
                mean_delay_s=(sum(delays) / len(delays)) if delays else 0.0,
                profile_evaluations=tuple(profile_evals),
            )
        )

    feasible_summaries = [
        s for s in summaries if s.feasible and s.worst_unsafe_entry_rate is not None
    ]
    if not feasible_summaries:
        return SharedSignalSelectionResult(
            missed_opportunity_ceiling=missed_opportunity_ceiling,
            assumed_crossing_time_s=assumed_crossing_time_s,
            seed=seed,
            selected_candidate_id=None,
            all_candidates_failed=True,
            status="all_candidates_failed",
            selected_worst_unsafe_entry_rate=None,
            candidate_summaries=tuple(summaries),
        )

    best = min(
        feasible_summaries,
        key=lambda s: (
            s.worst_unsafe_entry_rate
            if s.worst_unsafe_entry_rate is not None
            else math.inf,
            s.worst_missed_safe_rate
            if s.worst_missed_safe_rate is not None
            else math.inf,
            s.mean_delay_s,
            s.candidate_id,
        ),
    )
    return SharedSignalSelectionResult(
        missed_opportunity_ceiling=missed_opportunity_ceiling,
        assumed_crossing_time_s=assumed_crossing_time_s,
        seed=seed,
        selected_candidate_id=best.candidate_id,
        all_candidates_failed=False,
        status="selected",
        selected_worst_unsafe_entry_rate=best.worst_unsafe_entry_rate,
        candidate_summaries=tuple(summaries),
    )


# ---------------------------------------------------------------------------
# Headless SUMO extraction on Small_Test_Network and export helpers
# ---------------------------------------------------------------------------


def export_events_csv(
    events: Sequence[OpportunityEvent], path: str | os.PathLike[str]
) -> None:
    """Write ``OpportunityEvent`` records to semicolon-delimited CSV matching PedSUMO convention."""
    out_path = pathlib.Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(EXPORT_COLUMNS)
        for event in events:
            writer.writerow(event.to_csv_row())


def export_events_json(
    events: Sequence[OpportunityEvent], path: str | os.PathLike[str]
) -> None:
    """Write ``OpportunityEvent`` records to formatted JSON."""
    out_path = pathlib.Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [event.to_export_dict() for event in events]
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _configure_sumo_imports() -> tuple[object, Callable[[str], str]]:
    sumo_home = os.environ.get("SUMO_HOME", "")
    if (
        not (sumo_home and os.path.isdir(sumo_home))
        and importlib.util.find_spec("sumo") is not None
    ):
        import sumo  # type: ignore[import-not-found]

        pkg_home = getattr(sumo, "SUMO_HOME", "")
        if pkg_home and os.path.isdir(pkg_home):
            sumo_home = pkg_home
            os.environ["SUMO_HOME"] = sumo_home
    if sumo_home and os.path.isdir(sumo_home):
        tools_dir = os.path.join(sumo_home, "tools")
        if tools_dir not in sys.path:
            sys.path.append(tools_dir)
    import traci
    from sumolib import checkBinary

    return traci, checkBinary


def extract_opportunities_from_sumo(
    *,
    sumocfg_path: str | os.PathLike[str] | None = None,
    scenario_name: str = "Small_Test_Network",
    time_steps: int = 300,
    seed: int = cf.random_seed,
    av_density: float = cf.av_density,
    ehmi_density: float = cf.ehmi_density,
    pre_decision_lookback_frames: int = 3,
) -> list[CrossingScenario]:
    """Run headless SUMO on ``Small_Test_Network`` and extract reproducible crossing windows.

    Captures physical pre-decision vehicle trajectories at unprioritized crossings without mutating
    SUMO priority rules, collapsing consecutive waiting steps facing the same lead vehicle (or a
    contiguous clear road interval) into one ``CrossingScenario`` window.
    """
    traci, check_binary = _configure_sumo_imports()
    import main as pedsumo_main

    if sumocfg_path is None:
        resolved_cfg = REPO_ROOT / "resources" / "testNetwork" / "BasicConfig.sumocfg"
    else:
        resolved_cfg = pathlib.Path(sumocfg_path).resolve()

    rng = random.Random(seed)
    sumo_bin = check_binary("sumo")
    traci.start(
        [sumo_bin, "-c", str(resolved_cfg), "--no-step-log", "--seed", str(seed)]
    )

    pedsumo_main.verbosity = pedsumo_main.Verbosity.NONE
    crossing_dict = pedsumo_main.create_incoming_lanes_dictionary()

    avs: set[str] = set()
    ehmi: set[str] = set()
    last_vehicles: set[str] = set()

    # Per crossing rolling history of closest-vehicle TrajectoryFrames
    crossing_frame_history: dict[str, list[TrajectoryFrame]] = {}
    crossing_widths: dict[str, float] = {
        crossing_lane[:-2]: traci.lane.getLength(crossing_lane)
        for crossing_lane in sorted(crossing_dict.keys())
    }
    lane_lengths: dict[str, float] = {
        lane: traci.lane.getLength(lane)
        for lanes in crossing_dict.values()
        for lane in lanes
    }

    # Active open opportunity windows keyed by pedestrian ID
    active_windows: dict[str, dict[str, object]] = {}
    completed_scenarios: list[CrossingScenario] = []
    ped_window_counts: dict[str, int] = {}

    def finalize_window(ped_id: str) -> None:
        win = active_windows.pop(ped_id, None)
        if win is None:
            return
        idx = ped_window_counts.get(ped_id, 0)
        ped_window_counts[ped_id] = idx + 1
        crossing_id = str(win["crossing_id"])
        frames = tuple(win["pre_frames"])  # type: ignore[arg-type]
        duration_frames = int(win["duration_frames"])
        start_time_s = float(win["start_time_s"])
        lead_veh = str(win["lead_vehicle_id"])
        signal = str(win["signal"])
        # Default observed SUMO action: if pedestrian waited >=1 full step before clearing, record
        # wait across collapsed frames when road remained occupied, or cross when they entered.
        entered = bool(win.get("entered_crossing", False))
        if entered and duration_frames == 1:
            actions: tuple[PedestrianAction, ...] = ("cross",)
        elif entered:
            actions = (("wait",) * (duration_frames - 1)) + ("cross",)
        else:
            actions = ("wait",) * duration_frames

        completed_scenarios.append(
            CrossingScenario(
                scenario_id=f"{scenario_name}-seed{seed}-{ped_id}-win{idx}",
                pre_decision_trajectory=PreDecisionTrajectory(
                    crossing_id=crossing_id,
                    crossing_width_m=crossing_widths[crossing_id],
                    frames=frames,
                ),
                window=OpportunityWindowSpec(
                    window_id=f"win-{ped_id}-{idx}",
                    start_time_s=start_time_s,
                    duration_frames=duration_frames,
                    step_length_s=DEFAULT_STEP_LENGTH_S,
                ),
                signal=signal,
                frame_actions=actions,
                description=f"Extracted from {scenario_name} at {crossing_id} (lead={lead_veh or 'CLEAR'}).",
            )
        )

    try:
        while traci.simulation.getTime() <= time_steps:
            traci.simulationStep()
            sim_time = float(traci.simulation.getTime())

            vehicles = set(traci.vehicle.getIDList())
            terminated_vehicles = last_vehicles - vehicles
            avs -= terminated_vehicles
            ehmi -= terminated_vehicles
            for new_veh in sorted(vehicles - last_vehicles):
                if rng.random() <= av_density:
                    avs.add(new_veh)
                    if rng.random() <= ehmi_density:
                        ehmi.add(new_veh)
            last_vehicles = vehicles

            # Snapshot closest approaching vehicle per unprioritized crossing
            current_crossing_state: dict[str, tuple[TrajectoryFrame, str]] = {}
            for crossing_lane in sorted(crossing_dict.keys()):
                crossing_id = crossing_lane[:-2]
                best_tta = math.inf
                best_frame = TrajectoryFrame(
                    time_s=sim_time,
                    vehicle_id="",
                    lane_id="",
                    distance_to_crossing_m=math.inf,
                    speed_mps=0.0,
                    emergency_decel_mps2=DEFAULT_EMERGENCY_DECEL_MPS2,
                )
                for incoming_lane in sorted(crossing_dict[crossing_lane]):
                    closest_veh = ""
                    furthest_pos = -1.0
                    for veh in traci.lane.getLastStepVehicleIDs(incoming_lane):
                        pos = traci.vehicle.getLanePosition(veh)
                        if pos > furthest_pos:
                            furthest_pos = pos
                            closest_veh = veh
                    if closest_veh:
                        dist = max(0.0, lane_lengths[incoming_lane] - furthest_pos)
                        spd = traci.vehicle.getSpeed(closest_veh)
                        edecel = traci.vehicle.getEmergencyDecel(closest_veh)
                        tta = (dist / spd) if spd > 0.0 else cf.standing_vehicle_ttc
                        if tta < best_tta:
                            best_tta = tta
                            best_frame = TrajectoryFrame(
                                time_s=sim_time,
                                vehicle_id=closest_veh,
                                lane_id=incoming_lane,
                                distance_to_crossing_m=dist,
                                speed_mps=spd,
                                emergency_decel_mps2=edecel,
                            )

                hist = crossing_frame_history.setdefault(crossing_id, [])
                hist.append(best_frame)
                if len(hist) > pre_decision_lookback_frames:
                    del hist[:-pre_decision_lookback_frames]

                lead_veh = best_frame.vehicle_id
                if lead_veh and lead_veh in ehmi:
                    emitted = "yield_go"
                elif lead_veh and lead_veh in avs:
                    emitted = "cautious_go"
                else:
                    emitted = "none"
                current_crossing_state[crossing_id] = (best_frame, emitted)

            pedestrians = sorted(traci.person.getIDList())
            ped_set = set(pedestrians)

            # Close windows for pedestrians who left the simulation or stepped onto/past the crossing
            for tracked_ped in sorted(active_windows.keys()):
                if tracked_ped not in ped_set:
                    finalize_window(tracked_ped)
                    continue
                current_edge = traci.person.getRoadID(tracked_ped)
                next_edge = traci.person.getNextEdge(tracked_ped)
                win_crossing = str(active_windows[tracked_ped]["crossing_id"])
                if current_edge == win_crossing:
                    active_windows[tracked_ped]["entered_crossing"] = True
                    finalize_window(tracked_ped)
                elif next_edge != win_crossing:
                    finalize_window(tracked_ped)

            # Update or open windows for pedestrians waiting to enter an unprioritized crossing
            for ped in pedestrians:
                next_edge = traci.person.getNextEdge(ped)
                if next_edge + "_0" not in crossing_dict:
                    continue
                frame, emitted_signal = current_crossing_state[next_edge]
                lead_key = frame.vehicle_id or "CLEAR"
                if ped in active_windows:
                    existing = active_windows[ped]
                    if (
                        existing["lead_vehicle_id"] == lead_key
                        and existing["crossing_id"] == next_edge
                    ):
                        existing["duration_frames"] = (
                            int(existing["duration_frames"]) + 1
                        )
                        continue
                    # Previous lead vehicle cleared while pedestrian waited -> close missed/waited window
                    finalize_window(ped)

                pre_frames = list(crossing_frame_history[next_edge])
                active_windows[ped] = {
                    "crossing_id": next_edge,
                    "lead_vehicle_id": lead_key,
                    "start_time_s": sim_time,
                    "duration_frames": 1,
                    "pre_frames": pre_frames,
                    "signal": emitted_signal,
                    "entered_crossing": False,
                }

        for remaining_ped in sorted(active_windows.keys()):
            finalize_window(remaining_ped)
    finally:
        traci.close()

    return completed_scenarios


def run_existing_headless_smoke_test(
    output_root: pathlib.Path,
    *,
    time_steps: int = 300,
    seed: int = cf.random_seed,
) -> dict[str, object]:
    """Execute the existing CI headless smoke + hash-seed reproducibility check on Small_Test_Network."""
    _configure_sumo_imports()
    smoke_results_dir = output_root / "headless_smoke_results"
    if smoke_results_dir.exists():
        for child in smoke_results_dir.iterdir():
            if child.is_dir():
                for sub in child.iterdir():
                    sub.unlink()
                child.rmdir()
    smoke_results_dir.mkdir(parents=True, exist_ok=True)

    runner_code = (
        "import os, sys; "
        f"sys.path.insert(0, {str(THIS_DIR)!r}); "
        "import config as cf; "
        f"cf.resultsFolderPath = {str(smoke_results_dir)!r}; "
        "cf.convert_to_csv_after_sim = False; "
        "import runpy; "
        "sys.argv = ['main.py', '--nogui', '--scenario', 'Small_Test_Network', "
        f"'--time_steps', '{time_steps}', '-v', 'none', '--seed', '{seed}']; "
        f"runpy.run_path({str(THIS_DIR / 'main.py')!r}, run_name='__main__')"
    )

    folders_created: list[pathlib.Path] = []
    for idx, hash_seed in enumerate(("1", "2")):
        env = dict(os.environ)
        env["PYTHONHASHSEED"] = hash_seed
        subprocess.run(
            [sys.executable, "-c", runner_code],
            cwd=str(THIS_DIR),
            env=env,
            check=True,
        )
        # Ensure distinct timestamp folder if run completes in <1s
        current_folders = sorted(smoke_results_dir.glob("Small_Test_Network-*"))
        if idx == 0 and len(current_folders) == 1:
            renamed = smoke_results_dir / f"{current_folders[0].name}-hashseed1"
            prob_src = (
                current_folders[0] / f"probabilities-{current_folders[0].name}.csv"
            )
            current_folders[0].rename(renamed)
            prob_dst = renamed / f"probabilities-{renamed.name}.csv"
            prob_src_moved = renamed / prob_src.name
            if prob_src_moved.exists():
                prob_src_moved.rename(prob_dst)
            folders_created.append(renamed)

    folders = sorted(smoke_results_dir.glob("Small_Test_Network-*"))
    if len(folders) != 2:
        raise RuntimeError(
            f"Expected 2 headless smoke result folders, found {len(folders)}: {folders}"
        )

    def read_decisions(folder: pathlib.Path) -> list[list[str]]:
        prob_path = folder / f"probabilities-{folder.name}.csv"
        with prob_path.open(newline="", encoding="utf-8") as handle:
            rows = list(csv.reader(handle, delimiter=";"))
        header, body = rows[0], rows[1:]
        ts_idx = header.index("timestamp")
        return [row[:ts_idx] + row[ts_idx + 1 :] for row in body]

    first = read_decisions(folders[0])
    second = read_decisions(folders[1])
    reproducible = bool(first) and (first == second)
    if not reproducible:
        raise RuntimeError(
            f"Headless smoke reproducibility check failed: len(first)={len(first)}, len(second)={len(second)}"
        )
    return {
        "passed": True,
        "scenario": "Small_Test_Network",
        "time_steps": time_steps,
        "seed": seed,
        "hash_seeds_compared": [1, 2],
        "identical_decision_rows": len(first),
    }


def run_full_analysis_bundle(
    output_dir: str | os.PathLike[str],
    *,
    time_steps: int = 300,
    seed: int = cf.random_seed,
    assumed_crossing_time_s: float = DEFAULT_ASSUMED_CROSSING_TIME_S,
    missed_opportunity_ceiling: float = 0.25,
) -> dict[str, object]:
    """Execute fixtures, sensitivity sweep, SUMO extraction, policy checks, smoke test, and selector."""
    out_path = pathlib.Path(output_dir).resolve()
    out_path.mkdir(parents=True, exist_ok=True)

    # 1. Hand-labelled fixtures
    fixtures = build_hand_labelled_fixtures()
    fixture_events = evaluate_scenarios(
        fixtures, assumed_crossing_time_s=assumed_crossing_time_s
    )
    export_events_csv(fixture_events, out_path / "fixtures_events.csv")
    export_events_json(fixture_events, out_path / "fixtures_events.json")
    fixture_overall_score = score_opportunity_events(
        fixture_events, assumed_crossing_time_s=assumed_crossing_time_s
    )
    fixture_signal_scores = {
        sig: sc.to_dict()
        for sig, sc in score_by_signal(
            fixture_events, assumed_crossing_time_s=assumed_crossing_time_s
        ).items()
    }
    fixture_sensitivity = analyze_crossing_time_sensitivity(fixtures)

    # 2. Headless SUMO extraction + repeatability check on Small_Test_Network
    sumo_scenarios_run1 = extract_opportunities_from_sumo(
        time_steps=time_steps,
        seed=seed,
    )
    sumo_scenarios_run2 = extract_opportunities_from_sumo(
        time_steps=time_steps,
        seed=seed,
    )
    sumo_events_run1 = evaluate_scenarios(
        sumo_scenarios_run1, assumed_crossing_time_s=assumed_crossing_time_s
    )
    sumo_events_run2 = evaluate_scenarios(
        sumo_scenarios_run2, assumed_crossing_time_s=assumed_crossing_time_s
    )
    seed_repeatable = [e.to_export_dict() for e in sumo_events_run1] == [
        e.to_export_dict() for e in sumo_events_run2
    ]
    if not seed_repeatable:
        raise RuntimeError(
            "Repeating SUMO seed did not reproduce identical crossing-endpoint events."
        )

    export_events_csv(sumo_events_run1, out_path / "sumo_small_test_network_events.csv")
    export_events_json(
        sumo_events_run1, out_path / "sumo_small_test_network_events.json"
    )
    sumo_sensitivity = analyze_crossing_time_sensitivity(sumo_scenarios_run1)

    # 3. Acceptance policy checks on SUMO Small_Test_Network scenarios
    always_wait_events = simulate_profile_on_scenarios(
        ALWAYS_WAIT_PROFILE,
        sumo_scenarios_run1,
        seed=seed,
        assumed_crossing_time_s=assumed_crossing_time_s,
    )
    always_cross_events = simulate_profile_on_scenarios(
        ALWAYS_CROSS_PROFILE,
        sumo_scenarios_run1,
        seed=seed,
        assumed_crossing_time_s=assumed_crossing_time_s,
    )
    always_wait_score = score_opportunity_events(
        always_wait_events, assumed_crossing_time_s=assumed_crossing_time_s
    )
    always_cross_score = score_opportunity_events(
        always_cross_events, assumed_crossing_time_s=assumed_crossing_time_s
    )

    # Signal-invariance physical ground truth check
    flipped_signal_events = evaluate_scenarios(
        [
            sc.with_signal(
                "do_not_cross" if sc.signal != "do_not_cross" else "yield_go"
            )
            for sc in sumo_scenarios_run1
        ],
        assumed_crossing_time_s=assumed_crossing_time_s,
    )
    signal_preserves_ground_truth = all(
        (a.opportunity_label == b.opportunity_label)
        and (a.pre_decision_tta_s == b.pre_decision_tta_s)
        and (a.within_stopping_distance == b.within_stopping_distance)
        and (a.pre_decision_trajectory == b.pre_decision_trajectory)
        for a, b in zip(sumo_events_run1, flipped_signal_events, strict=True)
    )

    # 4. Shared-signal minimax selector across numerical profiles (feasible ceiling + strict infeasible ceiling)
    profiles = default_synthetic_profiles()
    candidates = default_candidate_signals()
    selector_feasible = select_shared_signal(
        candidates,
        profiles,
        sumo_scenarios_run1,
        missed_opportunity_ceiling=missed_opportunity_ceiling,
        assumed_crossing_time_s=assumed_crossing_time_s,
        seed=seed,
    )
    # Demonstrate strict ceiling failure reporting using restrictive-only candidates under a 0.0 ceiling
    restrictive_candidates = tuple(
        c
        for c in candidates
        if c.candidate_id in ("always_do_not_cross", "tta_gated_conservative_9_0s")
    )
    selector_all_failed = select_shared_signal(
        restrictive_candidates,
        profiles,
        sumo_scenarios_run1,
        missed_opportunity_ceiling=0.0,
        assumed_crossing_time_s=assumed_crossing_time_s,
        seed=seed,
    )

    # 5. Existing headless smoke test
    headless_smoke = run_existing_headless_smoke_test(
        out_path,
        time_steps=time_steps,
        seed=seed,
    )

    summary = {
        "epistemic_categories": {
            "observations_from_prior_participants": (
                "No human-participant trials are executed in this benchmark. Existing PedSUMO "
                "defiance multipliers in config.py synthesize literature heuristics; group-specific "
                "human crossing error rates require measured participant data."
            ),
            "outputs_from_synthetic_fixtures_and_headless_sumo": (
                "All event logs, opportunity rates, delays, sensitivity tables, and minimax signal "
                "selections below are computed deterministically from four hand-labelled synthetic "
                "fixtures and headless Eclipse SUMO runs on Small_Test_Network."
            ),
            "assumptions_for_future_studies": [
                f"Constant-velocity pre-decision TTA compared against assumed_crossing_time_s={assumed_crossing_time_s}s.",
                f"Emergency stopping conflict uses driver_reaction_time={cf.driver_reaction_time}s and vehicle emergencyDecel.",
                "Contiguous waiting frames facing the same lead vehicle collapse into one opportunity window.",
                "Synthetic behaviour profiles parameterize logistic gap-acceptance curves with explicit numerical thresholds and slopes.",
            ],
        },
        "fixtures": {
            "overall_score": fixture_overall_score.to_dict(),
            "scores_by_signal": fixture_signal_scores,
            "crossing_time_sensitivity": fixture_sensitivity,
            "events": [e.to_export_dict() for e in fixture_events],
        },
        "sumo_small_test_network": {
            "opportunity_window_count": len(sumo_events_run1),
            "observed_score": score_opportunity_events(
                sumo_events_run1, assumed_crossing_time_s=assumed_crossing_time_s
            ).to_dict(),
            "crossing_time_sensitivity": sumo_sensitivity,
            "acceptance_checks": {
                "always_wait_score": always_wait_score.to_dict(),
                "always_cross_score": always_cross_score.to_dict(),
                "always_wait_misses_every_safe": always_wait_score.missed_safe.rate
                == 1.0,
                "always_cross_enters_every_unsafe": always_cross_score.unsafe_entry.rate
                == 1.0,
                "signal_change_preserves_physical_ground_truth": signal_preserves_ground_truth,
                "seed_repeat_reproduces_event_log": seed_repeatable,
            },
        },
        "shared_signal_selector": {
            "numerical_profiles": [asdict(p) for p in profiles],
            "feasible_selection": selector_feasible.to_dict(),
            "infeasible_ceiling_example": selector_all_failed.to_dict(),
        },
        "existing_headless_smoke_test": headless_smoke,
    }

    (out_path / "analysis_summary.json").write_text(
        json.dumps(summary, indent=2), encoding="utf-8"
    )
    return summary


def main_cli(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run PedSUMO pedestrian crossing-endpoint fixtures, SUMO evaluation, and tests."
    )
    parser.add_argument(
        "--output-dir",
        default=str(REPO_ROOT / "simulation-results" / "crossing-endpoints-bundle"),
        help="Directory where fixture logs, SUMO endpoint logs, and summary JSON are written.",
    )
    parser.add_argument(
        "--time-steps",
        type=int,
        default=300,
        help="Simulated seconds for Small_Test_Network.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=cf.random_seed,
        help="Random seed for reproducibility.",
    )
    parser.add_argument(
        "--assumed-crossing-time",
        type=float,
        default=DEFAULT_ASSUMED_CROSSING_TIME_S,
        help="Documented crossing-time assumption in seconds.",
    )
    parser.add_argument(
        "--missed-ceiling",
        type=float,
        default=0.25,
        help="Maximum allowable per-profile missed-safe-opportunity rate for shared signal selection.",
    )
    parser.add_argument(
        "--run-unit-tests",
        action="store_true",
        default=False,
        help="Run the full unittest suite before generating the analysis bundle.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.run_unit_tests:
        subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-s",
                str(REPO_ROOT / "tests"),
                "-v",
            ],
            cwd=str(REPO_ROOT),
            check=True,
        )

    summary = run_full_analysis_bundle(
        args.output_dir,
        time_steps=args.time_steps,
        seed=args.seed,
        assumed_crossing_time_s=args.assumed_crossing_time,
        missed_opportunity_ceiling=args.missed_ceiling,
    )
    acc = summary["sumo_small_test_network"]["acceptance_checks"]  # type: ignore[index]
    sel = summary["shared_signal_selector"]["feasible_selection"]  # type: ignore[index]
    smoke = summary["existing_headless_smoke_test"]  # type: ignore[index]
    print(
        json.dumps(
            {
                "output_dir": str(pathlib.Path(args.output_dir).resolve()),
                "headless_smoke_identical_rows": smoke["identical_decision_rows"],
                "sumo_opportunity_windows": summary["sumo_small_test_network"][
                    "opportunity_window_count"
                ],  # type: ignore[index]
                "acceptance_checks": {
                    k: v for k, v in acc.items() if isinstance(v, bool)
                },
                "selected_shared_signal": sel["selected_candidate_id"],
                "selected_worst_unsafe_entry_rate": sel[
                    "selected_worst_unsafe_entry_rate"
                ],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main_cli())
