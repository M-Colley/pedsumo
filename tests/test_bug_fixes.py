"""Regression tests for simulation bug fixes and SUMO 1.28+ compatibility."""

import csv
import importlib.util
import os
import pathlib
import random
import sys
import tempfile
import unittest

from test_main_logic import MODULE_DIR, MainLogicTestBase

XML2CSV_SWA_PATH = MODULE_DIR / "xml2csvSWA.py"


def load_xml2csv_swa():
    spec = importlib.util.spec_from_file_location("pedsumo_xml2csv_swa", XML2CSV_SWA_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class BugFixRegressionTests(MainLogicTestBase):
    def test_build_sweep_values_includes_unit_endpoint_without_float_drift(self):
        # 0.0 + 20 * 0.05 evaluates to 1.0000000000000002 in IEEE-754 arithmetic, which previously
        # skipped the 1.0 endpoint in --loop sweeps.
        grid = self.main.build_sweep_values(0.0, 0.05)
        self.assertEqual(len(grid), 21)
        self.assertEqual(grid[0], 0.0)
        self.assertEqual(grid[-1], 1.0)
        grid_tenths = self.main.build_sweep_values(0.0, 0.1)
        self.assertEqual(grid_tenths[3], 0.3)
        self.assertEqual(self.main.build_sweep_values(0.4, 0.0), [0.4])

    def test_loop_options_require_loop_flag_without_relying_on_float_identity(self):
        argv = sys.argv
        try:
            sys.argv = ["main.py", "--nogui", "--density", "0.0"]
            with self.assertRaises(SystemExit):
                self.main.get_options()
            sys.argv = ["main.py", "--nogui", "--loop", "--density", "0.0", "--av_step_size", "0.05"]
            parsed = self.main.get_options()
            self.assertTrue(parsed.loop)
            self.assertEqual(parsed.start_density, 0.0)
            self.assertEqual(parsed.av_step_size, 0.05)
            self.assertEqual(parsed.ehmi_step_size, 0.1)
        finally:
            sys.argv = argv

    def test_routing_threads_accepts_positive_integers_only(self):
        argv = sys.argv
        try:
            sys.argv = ["main.py", "--nogui", "--routing-threads", "4"]
            self.assertEqual(self.main.get_options().routing_threads, 4)
            sys.argv = ["main.py", "--nogui", "--routing-threads", "0"]
            with self.assertRaises(SystemExit):
                self.main.get_options()
        finally:
            sys.argv = argv

    def test_gender_and_vision_scalar_dfv_updates_propagate_to_sampling(self):
        # Regression test: changing male_gender_dfv or impaired_vision_dfv left attribute_dict and
        # gender_dfvs/vision_dfvs stale at import-time values.
        saved_gender = self.cf.attribute_dict["gender"]
        saved_vision = self.cf.attribute_dict["vision"]
        try:
            self.set_config(
                male_gender_dfv=2.75,
                female_gender_dfv=0.95,
                other_gender_dfv=1.25,
                impaired_vision_dfv=1.65,
                healthy_vision_dfv=1.05,
            )
            random.seed(11)
            self.main.generate_pedestrian_attributes("ped_sync")
            self.cf.sync_attribute_dfvs()
            self.assertEqual(self.cf.gender_dfvs["male"], 2.75)
            self.assertEqual(self.cf.vision_dfvs["impaired"], 1.65)
            self.assertEqual(self.cf.attribute_dict["gender"][0][2], 2.75)
            self.assertEqual(self.cf.attribute_dict["vision"][0][2], 1.65)
        finally:
            self.cf.attribute_dict["gender"] = saved_gender
            self.cf.attribute_dict["vision"] = saved_vision
            self.cf._synced_scalar_dfvs = None
            self.cf.sync_attribute_dfvs()

    def test_get_age_dfv_supports_default_and_custom_age_tables(self):
        self.assertEqual(self.cf.get_age_dfv(30), 1.2)
        saved_ages = self.cf.attribute_dict["age"]
        try:
            self.cf.attribute_dict["age"] = ([25, 1000, 1.42], [65, 1000, 0.77])
            self.assertEqual(self.cf.get_age_dfv(25), 1.42)
            self.assertEqual(self.cf.get_age_dfv(65), 0.77)
        finally:
            self.cf.attribute_dict["age"] = saved_ages

    def test_check_for_dangerous_situation_handles_stationary_and_moving_vehicles(self):
        self.traci.vehicle.emergency_decels = {"veh_stop": 9.0, "veh_fast": 8.0, "veh_slow": 9.0}
        self.traci.vehicle.lanes = {"veh_stop": "E0_1", "veh_fast": "E0_1", "veh_slow": "E0_1"}
        self.traci.vehicle.positions = {"veh_stop": 100.0, "veh_fast": 90.0, "veh_slow": 50.0}
        self.traci.vehicle.getEmergencyDecel = lambda veh: self.traci.vehicle.emergency_decels[veh]
        self.traci.vehicle.getLaneID = lambda veh: self.traci.vehicle.lanes[veh]
        self.traci.vehicle.getLanePosition = lambda veh: self.traci.vehicle.positions[veh]
        self.traci.lane.lengths = {"E0_1": 100.0}
        self.traci.vehicle.speeds = {"veh_stop": 0.0, "veh_fast": 15.0, "veh_slow": 5.0}

        # Empty vehicle ID and stationary vehicle at the stop line are not emergency braking conflicts.
        self.assertFalse(self.main.check_for_dangerous_situation(""))
        self.assertFalse(self.main.check_for_dangerous_situation("veh_stop"))
        # Moving vehicle 10m from crossing at 15 m/s cannot stop within 10m.
        self.assertTrue(self.main.check_for_dangerous_situation("veh_fast"))
        # Moving vehicle 50m from crossing at 5 m/s stops well ahead of the crossing.
        self.assertFalse(self.main.check_for_dangerous_situation("veh_slow"))

    def test_get_new_results_folder_disambiguates_same_second_collisions(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            self.set_config(
                resultsFolderPath=tmp_dir,
                scenarios=[["Small_Test_Network", "BasicConfig.sumocfg"]],
                sumocfgPath="BasicConfig.sumocfg",
            )
            self.main.av_density = 0.5
            self.main.ehmi_density = 0.2
            self.main.defiance_step_size = 0.1
            first = self.main.get_new_results_folder()
            second = self.main.get_new_results_folder()
            self.assertNotEqual(first, second)
            self.assertTrue(os.path.isdir(first))
            self.assertTrue(os.path.isdir(second))


class Xml2CsvSwaTests(unittest.TestCase):
    def test_stats_xml_conversion_reads_sumo_1_28_tags_independently_of_element_order(self):
        module = load_xml2csv_swa()
        sample_xml = """<?xml version="1.0" encoding="UTF-8"?>
<statistics>
    <safety collisions="1" emergencyStops="2" emergencyBraking="3"/>
    <performance clockBegin="1.0" clockEnd="2.0" clockDuration="1.0" traciDuration="0.2"
                 realTimeFactor="300.0" vehicleUpdatesPerSecond="1000.0"
                 personUpdatesPerSecond="500.0" begin="0.00" end="300.00" duration="300.00"/>
    <vehicles loaded="10" inserted="9" running="1" waiting="0"/>
    <teleports total="0" jam="0" yield="0" wrongLane="0"/>
    <persons loaded="20" running="2" jammed="0"/>
    <personTeleports total="0" abortWait="0" wrongDest="0"/>
    <vehicleTripStatistics count="8" routeLength="400.0" speed="8.5" duration="50.0"
                           waitingTime="10.0" timeLoss="15.0" departDelay="0.5"
                           departDelayWaiting="-1.0" totalTravelTime="400.0" totalDepartDelay="4.0"/>
    <pedestrianStatistics number="18" routeLength="120.0" duration="95.0" timeLoss="12.0"/>
    <rideStatistics number="0"/>
    <transportStatistics number="0"/>
</statistics>
"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            xml_path = pathlib.Path(tmp_dir) / "stats.xml"
            csv_path = pathlib.Path(tmp_dir) / "stats.csv"
            xml_path.write_text(sample_xml, encoding="utf-8")
            module.convert_stats_xml_to_csv(str(xml_path), str(csv_path))

            with csv_path.open(newline="", encoding="utf-8") as handle:
                rows = list(csv.reader(handle, delimiter=";"))
            self.assertEqual(len(rows), 2)
            header, values = rows
            row_map = dict(zip(header, values, strict=True))
            self.assertEqual(row_map["safety_collisions"], "1")
            self.assertEqual(row_map["safety_emergencyStops"], "2")
            self.assertEqual(row_map["vehicles_inserted"], "9")
            self.assertEqual(row_map["pedestrianStatistics_number"], "18")


if __name__ == "__main__":
    unittest.main()
