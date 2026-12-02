"""Unit and acceptance tests for pedestrian crossing-opportunity endpoints."""

from __future__ import annotations

import csv
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE_DIR = REPO_ROOT / "SumoWithAVs"
ENDPOINTS_PATH = MODULE_DIR / "crossing_endpoints.py"


def load_endpoints_module():
    if str(MODULE_DIR) not in sys.path:
        sys.path.insert(0, str(MODULE_DIR))
    spec = importlib.util.spec_from_file_location(
        "pedsumo_crossing_endpoints", ENDPOINTS_PATH
    )
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules["pedsumo_crossing_endpoints"] = module
    spec.loader.exec_module(module)
    return module


class CrossingEndpointsFixtureAndScorerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ce = load_endpoints_module()

    def test_four_hand_labelled_fixtures_span_safe_unsafe_and_cross_wait_with_misleading_signals(
        self,
    ):
        fixtures = self.ce.build_hand_labelled_fixtures()
        self.assertEqual(len(fixtures), 4)

        events = self.ce.evaluate_scenarios(fixtures, assumed_crossing_time_s=6.4)
        cells = {(event.opportunity_label, event.action) for event in events}
        self.assertEqual(
            cells,
            {
                ("safe", "cross"),
                ("safe", "wait"),
                ("unsafe", "cross"),
                ("unsafe", "wait"),
            },
        )

        # Verify hand labels match computed labels at baseline 6.4 s crossing-time assumption
        for fixture, event in zip(fixtures, events, strict=True):
            self.assertEqual(event.opportunity_label, fixture.hand_label)

        # At least one misleading signal (yield_go on unsafe OR do_not_cross on safe)
        misleading = [
            e
            for e in events
            if (e.opportunity_label == "unsafe" and e.signal == "yield_go")
            or (e.opportunity_label == "safe" and e.signal == "do_not_cross")
        ]
        self.assertGreaterEqual(len(misleading), 2)

    def test_opportunity_window_collapses_multiple_waiting_frames_into_one_count(self):
        fixtures = self.ce.build_hand_labelled_fixtures()
        events = self.ce.evaluate_scenarios(fixtures, assumed_crossing_time_s=6.4)
        score = self.ce.score_opportunity_events(events, assumed_crossing_time_s=6.4)

        # Fixture 2 has 4 waiting frames and Fixture 4 has 5 waiting frames, yet total opportunities == 4
        self.assertEqual(score.total_opportunities, 4)
        self.assertEqual(
            score.safe_opportunities
            if hasattr(score, "safe_opportunities")
            else score.missed_safe.denominator,
            2,
        )
        self.assertEqual(score.unsafe_entry.denominator, 2)
        self.assertEqual(score.missed_safe.numerator, 1)
        self.assertAlmostEqual(score.missed_safe.rate, 0.5)
        self.assertEqual(score.unsafe_entry.numerator, 1)
        self.assertAlmostEqual(score.unsafe_entry.rate, 0.5)

        by_id = {e.scenario_id: e for e in events}
        self.assertEqual(
            by_id["fixture_safe_wait_misleading_stop"].waiting_frames_collapsed, 4
        )
        self.assertAlmostEqual(by_id["fixture_safe_wait_misleading_stop"].delay, 4.0)
        self.assertEqual(
            by_id["fixture_unsafe_wait_aligned"].waiting_frames_collapsed, 5
        )
        self.assertAlmostEqual(by_id["fixture_unsafe_wait_aligned"].delay, 5.0)

    def test_evaluation_distinguishes_unsafe_entry_signal_from_missed_safe_opportunity_signal(
        self,
    ):
        fixtures = self.ce.build_hand_labelled_fixtures()
        events = self.ce.evaluate_scenarios(fixtures, assumed_crossing_time_s=6.4)
        by_signal = self.ce.score_by_signal(events, assumed_crossing_time_s=6.4)

        # Permissive signal ('yield_go') leads to unsafe entry on unsafe opportunity, 0 missed safe
        self.assertAlmostEqual(by_signal["yield_go"].unsafe_entry.rate, 1.0)
        self.assertAlmostEqual(by_signal["yield_go"].missed_safe.rate, 0.0)
        self.assertEqual(by_signal["yield_go"].conflict_count, 1)

        # Restrictive signal ('do_not_cross') leads to missed safe opportunity, 0 unsafe entries
        self.assertAlmostEqual(by_signal["do_not_cross"].unsafe_entry.rate, 0.0)
        self.assertAlmostEqual(by_signal["do_not_cross"].missed_safe.rate, 1.0)
        self.assertEqual(by_signal["do_not_cross"].conflict_count, 0)

    def test_undefined_rate_is_returned_with_zero_denominator_when_opportunity_type_absent(
        self,
    ):
        fixtures = self.ce.build_hand_labelled_fixtures()
        safe_only = [f for f in fixtures if f.hand_label == "safe"]
        unsafe_only = [f for f in fixtures if f.hand_label == "unsafe"]

        safe_score = self.ce.score_opportunity_events(
            self.ce.evaluate_scenarios(safe_only, assumed_crossing_time_s=6.4)
        )
        self.assertIsNone(safe_score.unsafe_entry.rate)
        self.assertFalse(safe_score.unsafe_entry.defined)
        self.assertEqual(safe_score.unsafe_entry.denominator, 0)
        self.assertEqual(safe_score.missed_safe.denominator, 2)

        unsafe_score = self.ce.score_opportunity_events(
            self.ce.evaluate_scenarios(unsafe_only, assumed_crossing_time_s=6.4)
        )
        self.assertIsNone(unsafe_score.missed_safe.rate)
        self.assertFalse(unsafe_score.missed_safe.defined)
        self.assertEqual(unsafe_score.missed_safe.denominator, 0)
        self.assertEqual(unsafe_score.unsafe_entry.denominator, 2)

    def test_delays_are_computed_separately_from_error_counts(self):
        fixtures = list(self.ce.build_hand_labelled_fixtures())
        longer_wait_fixtures = [
            fixtures[0],
            self.ce.CrossingScenario(
                scenario_id=fixtures[1].scenario_id,
                pre_decision_trajectory=fixtures[1].pre_decision_trajectory,
                window=self.ce.OpportunityWindowSpec(
                    window_id=fixtures[1].window.window_id,
                    start_time_s=fixtures[1].window.start_time_s,
                    duration_frames=10,
                ),
                signal=fixtures[1].signal,
                frame_actions=("wait",) * 10,
            ),
            fixtures[2],
            fixtures[3],
        ]
        base_score = self.ce.score_opportunity_events(
            self.ce.evaluate_scenarios(fixtures)
        )
        long_score = self.ce.score_opportunity_events(
            self.ce.evaluate_scenarios(longer_wait_fixtures)
        )

        # Error numerators and denominators are invariant to waiting duration inside the window
        self.assertEqual(base_score.unsafe_entry, long_score.unsafe_entry)
        self.assertEqual(base_score.missed_safe, long_score.missed_safe)
        # Delay increases independently by +6.0 s (10 s vs 4 s)
        self.assertAlmostEqual(
            long_score.delay.total_delay_s - base_score.delay.total_delay_s, 6.0
        )

    def test_crossing_time_sensitivity_shifts_labels_monotonically(self):
        fixtures = self.ce.build_hand_labelled_fixtures()
        sensitivity = self.ce.analyze_crossing_time_sensitivity(
            fixtures, assumed_crossing_times_s=(3.5, 6.4, 7.8, 8.5)
        )
        safe_counts = [row["safe_opportunities"] for row in sensitivity]
        unsafe_counts = [row["unsafe_opportunities"] for row in sensitivity]
        # TTAs are 0.75, 4.5, 7.5, 8.0 -> safe counts at (3.5, 6.4, 7.8, 8.5) are (3, 2, 1, 0)
        self.assertEqual(safe_counts, [3, 2, 1, 0])
        self.assertEqual(unsafe_counts, [1, 2, 3, 4])
        # At 8.5 s, 0 safe opportunities occur -> missed_safe rate is None with denominator 0
        self.assertIsNone(sensitivity[-1]["missed_safe"]["rate"])
        self.assertEqual(sensitivity[-1]["missed_safe"]["denominator"], 0)

    def test_exports_include_all_required_endpoint_fields(self):
        fixtures = self.ce.build_hand_labelled_fixtures()
        events = self.ce.evaluate_scenarios(fixtures)
        with tempfile.TemporaryDirectory() as tmp_dir:
            csv_path = pathlib.Path(tmp_dir) / "events.csv"
            json_path = pathlib.Path(tmp_dir) / "events.json"
            self.ce.export_events_csv(events, csv_path)
            self.ce.export_events_json(events, json_path)

            with csv_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.DictReader(handle, delimiter=";"))
            self.assertEqual(len(rows), 4)
            required = {
                "scenario_id",
                "pre_decision_trajectory",
                "signal",
                "opportunity_label",
                "action",
                "delay",
                "conflict_indicator",
            }
            self.assertTrue(required.issubset(rows[0].keys()))
            parsed_traj = json.loads(rows[0]["pre_decision_trajectory"])
            self.assertEqual(len(parsed_traj), 3)

            json_payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(len(json_payload), 4)
            self.assertTrue(required.issubset(json_payload[0].keys()))


class AcceptanceAndSelectorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ce = load_endpoints_module()

    def test_always_wait_misses_every_safe_and_always_cross_enters_every_unsafe(self):
        fixtures = self.ce.build_hand_labelled_fixtures()
        wait_events = self.ce.simulate_profile_on_scenarios(
            self.ce.ALWAYS_WAIT_PROFILE, fixtures, seed=42
        )
        cross_events = self.ce.simulate_profile_on_scenarios(
            self.ce.ALWAYS_CROSS_PROFILE, fixtures, seed=42
        )
        wait_score = self.ce.score_opportunity_events(wait_events)
        cross_score = self.ce.score_opportunity_events(cross_events)

        self.assertEqual(
            wait_score.missed_safe.numerator, wait_score.missed_safe.denominator
        )
        self.assertAlmostEqual(wait_score.missed_safe.rate, 1.0)
        self.assertEqual(wait_score.unsafe_entry.numerator, 0)
        self.assertAlmostEqual(wait_score.unsafe_entry.rate, 0.0)

        self.assertEqual(
            cross_score.unsafe_entry.numerator, cross_score.unsafe_entry.denominator
        )
        self.assertAlmostEqual(cross_score.unsafe_entry.rate, 1.0)
        self.assertEqual(cross_score.missed_safe.numerator, 0)
        self.assertAlmostEqual(cross_score.missed_safe.rate, 0.0)

    def test_changing_only_emitted_signal_preserves_physical_ground_truth(self):
        fixtures = self.ce.build_hand_labelled_fixtures()
        for profile in (
            self.ce.ALWAYS_WAIT_PROFILE,
            self.ce.default_synthetic_profiles()[0],
        ):
            events_a = self.ce.simulate_profile_on_scenarios(
                profile, fixtures, seed=42, signal_emitter="yield_go"
            )
            events_b = self.ce.simulate_profile_on_scenarios(
                profile, fixtures, seed=42, signal_emitter="do_not_cross"
            )
            for ev_a, ev_b in zip(events_a, events_b, strict=True):
                self.assertEqual(ev_a.opportunity_label, ev_b.opportunity_label)
                self.assertEqual(
                    ev_a.pre_decision_trajectory, ev_b.pre_decision_trajectory
                )
                self.assertEqual(ev_a.pre_decision_tta_s, ev_b.pre_decision_tta_s)
                self.assertEqual(
                    ev_a.within_stopping_distance, ev_b.within_stopping_distance
                )

    def test_repeating_seed_reproduces_identical_event_log(self):
        fixtures = self.ce.build_hand_labelled_fixtures()
        profile = self.ce.default_synthetic_profiles()[1]
        run_a = self.ce.simulate_profile_on_scenarios(profile, fixtures, seed=99)
        run_b = self.ce.simulate_profile_on_scenarios(profile, fixtures, seed=99)
        self.assertEqual(
            [e.to_export_dict() for e in run_a],
            [e.to_export_dict() for e in run_b],
        )

    def test_shared_signal_selector_minimises_worst_unsafe_rate_and_preserves_counts(
        self,
    ):
        # Construct deterministic multi-gap benchmark spanning safe and unsafe TTAs
        scenarios = []
        for idx, tta_s in enumerate((1.5, 3.0, 4.5, 5.8, 6.8, 7.5, 8.5, 10.0)):
            speed = 10.0
            dist = tta_s * speed
            scenarios.append(
                self.ce.CrossingScenario(
                    scenario_id=f"synth_gap_{idx}",
                    pre_decision_trajectory=self.ce.PreDecisionTrajectory(
                        crossing_id=":J3_c0",
                        crossing_width_m=6.4,
                        frames=(
                            self.ce.TrajectoryFrame(
                                float(idx * 10),
                                f"v{idx}",
                                "E2_1",
                                dist + 10.0,
                                speed,
                                9.0,
                            ),
                            self.ce.TrajectoryFrame(
                                float(idx * 10 + 1), f"v{idx}", "E2_1", dist, speed, 9.0
                            ),
                        ),
                    ),
                    window=self.ce.OpportunityWindowSpec(
                        window_id=f"w_{idx}",
                        start_time_s=float(idx * 10 + 1),
                        duration_frames=3,
                    ),
                )
            )

        profiles = (
            self.ce.SyntheticBehaviourProfile(
                profile_id="p_eager",
                critical_gap_s=5.5,
                gap_slope=float("inf"),
            ),
            self.ce.SyntheticBehaviourProfile(
                profile_id="p_cautious",
                critical_gap_s=7.2,
                gap_slope=float("inf"),
            ),
        )
        candidates = self.ce.default_candidate_signals()

        result = self.ce.select_shared_signal(
            candidates,
            profiles,
            scenarios,
            missed_opportunity_ceiling=0.25,
            assumed_crossing_time_s=6.4,
            seed=42,
        )
        self.assertFalse(result.all_candidates_failed)
        self.assertEqual(result.status, "selected")
        # tta_gated_balanced_6_8s blocks all 4 unsafe gaps (TTA < 6.4) -> 0/4 unsafe entries across
        # both profiles while missing 0/4 safe gaps (all 4 safe gaps have TTA >= 6.8 s)!
        self.assertEqual(result.selected_candidate_id, "tta_gated_balanced_6_8s")
        self.assertAlmostEqual(result.selected_worst_unsafe_entry_rate, 0.0)

        # Verify profile-level numerators and denominators are preserved on every candidate
        for cand_summary in result.candidate_summaries:
            self.assertEqual(len(cand_summary.profile_evaluations), 2)
            for prof_eval in cand_summary.profile_evaluations:
                self.assertEqual(prof_eval.unsafe_entry.denominator, 4)
                self.assertEqual(prof_eval.missed_safe.denominator, 4)

    def test_shared_signal_selector_reports_when_every_candidate_fails(self):
        fixtures = self.ce.build_hand_labelled_fixtures()
        profiles = self.ce.default_synthetic_profiles()
        only_restrictive = (
            self.ce.CandidateSignal(
                candidate_id="always_do_not_cross",
                description="Blocks crossings unconditionally.",
                emitter="do_not_cross",
            ),
        )
        failed = self.ce.select_shared_signal(
            only_restrictive,
            profiles,
            fixtures,
            missed_opportunity_ceiling=0.0,
            assumed_crossing_time_s=6.4,
            seed=42,
        )
        self.assertTrue(failed.all_candidates_failed)
        self.assertIsNone(failed.selected_candidate_id)
        self.assertEqual(failed.status, "all_candidates_failed")
        self.assertGreater(len(failed.candidate_summaries[0].failure_reasons), 0)


if __name__ == "__main__":
    unittest.main()
