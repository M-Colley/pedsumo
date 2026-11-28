"""Tests for network indexing, TraCI subscription fast-paths, and geometry caching."""

import unittest

from test_main_logic import MainLogicTestBase


class PerformanceOptimizationTests(MainLogicTestBase):
    def tearDown(self):
        self.main._RUNTIME_CACHE.reset(active=False)
        super().tearDown()

    def test_create_incoming_lanes_dictionary_skips_internal_lanes_and_matches_crossings(self):
        queried_links: list[str] = []
        lanes = [
            "E2_0",
            "E2_1",
            "-E3_1",
            ":J3_0_0",
            ":J3_1_0",
            ":J3_c0_0",
            ":J3_w0_0",
        ]
        internal_foes = {":J3_c0_0": [":J3_0_0", ":J3_1_0"]}
        links = {
            "E2_0": [(":J3_w1_0", False, False, False, "", "M", "s", 2.0)],
            "E2_1": [("E3_1", False, False, False, ":J3_1_0", "M", "s", 14.4)],
            "-E3_1": [("-E2_1", False, False, False, ":J3_0_0", "M", "s", 14.4)],
        }

        self.traci.lane.getIDList = lambda: lanes
        self.traci.lane.getInternalFoes = lambda lane: internal_foes.get(lane, [])

        def get_links(lane: str):
            queried_links.append(lane)
            return links.get(lane, [])

        self.traci.lane.getLinks = get_links
        self.main.verbosity = self.main.Verbosity.NONE

        result = self.main.create_incoming_lanes_dictionary()
        self.assertEqual(result, {":J3_c0_0": {"E2_1", "-E3_1"}})
        # None of the internal, crossing, or walkingarea ':' lanes should be queried for links.
        self.assertTrue(all(not lane.startswith(":") for lane in queried_links))

    def test_reset_crossed_pedestrians_prunes_empty_crossings(self):
        self.main.crossing_dict = {":J3_c0_0": {"E2_1"}}
        next_edges = {"ped_done": ":J3_w0", "ped_still_waiting": ":J3_c0"}
        self.traci.person.getNextEdge = lambda ped: next_edges[ped]
        self.traci.person.setColor = lambda ped, color: None
        self.traci.person.setParameter = lambda ped, key, val: None

        waiting_only_done = {"ped_done": 3}
        crossing_waiting = {":J3_c0": {"ped_done"}}
        self.main.reset_crossed_pedestrians(waiting_only_done, crossing_waiting)
        self.assertEqual(waiting_only_done, {})
        self.assertEqual(crossing_waiting, {})

    def test_person_next_edge_subscription_cache_avoids_repeated_get_next_edge_rpc(self):
        self.main.crossing_dict = {":J3_c0_0": {"E2_1"}}
        rpc_calls = 0
        subscribed: list[str] = []

        def get_next_edge(ped: str) -> str:
            nonlocal rpc_calls
            rpc_calls += 1
            return ":J3_c0"

        self.traci.person.getNextEdge = get_next_edge
        self.traci.person.subscribe = lambda ped, vars_: subscribed.append(ped)
        self.traci.person.getAllSubscriptionResults = lambda: {
            "ped0": {self.main.VAR_NEXT_EDGE: ":J3_c0"}
        }

        self.main._RUNTIME_CACHE.reset(active=True)
        self.main._RUNTIME_CACHE.step_person_subscriptions = (
            self.traci.person.getAllSubscriptionResults()
        )
        waiting: dict[str, int] = {}
        crossing_waiting: dict[str, set[str]] = {}
        self.main.find_pedestrians_about_to_enter_unprioritized_crossing(
            {"ped0"}, waiting, crossing_waiting
        )
        self.assertEqual(rpc_calls, 0)
        self.assertEqual(waiting, {"ped0": 0})
        self.assertEqual(crossing_waiting, {":J3_c0": {"ped0"}})

    def test_runtime_geometry_cache_eliminates_duplicate_traci_queries_and_resets_cleanly(self):
        length_calls = 0
        width_calls = 0

        def get_length(lane_id: str) -> float:
            nonlocal length_calls
            length_calls += 1
            return 7.0

        def get_width(veh_id: str) -> float:
            nonlocal width_calls
            width_calls += 1
            return 1.8

        self.traci.lane.getLength = get_length
        self.traci.vehicle.getWidth = get_width
        self.traci.vehicle.getHeight = lambda veh_id: 1.4

        self.main._RUNTIME_CACHE.reset(active=True)
        self.main.get_street_width_defiance_factor(":J3_c0")
        self.main.get_street_width_defiance_factor(":J3_c0")
        self.main.get_vehicle_size_defiance_factor("veh0")
        self.main.get_vehicle_size_defiance_factor("veh0")
        self.assertEqual(length_calls, 1)
        self.assertEqual(width_calls, 1)

        self.main._RUNTIME_CACHE.reset(active=False)
        self.main.get_street_width_defiance_factor(":J3_c0")
        self.assertEqual(length_calls, 2)


if __name__ == "__main__":
    unittest.main()
