"""Convert SUMO XML output files in a simulation-results folder to semicolon-separated CSVs."""

import argparse
import csv
import importlib.util
import os
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET

pythonPath = sys.executable
sumoPath = "sumo"
xml2csvPath = ""
automaticPathAdjust = True
custom_conversion = ["stats.xml", "most.stats.xml"]

STATS_HEADER = [
    "performance_clockBegin",
    "performance_clockEnd",
    "performance_clockDuration",
    "performance_traciDuration",
    "performance_realTimeFactor",
    "performance_vehicleUpdatesPerSecond",
    "performance_personUpdatesPerSecond",
    "performance_begin",
    "performance_end",
    "performance_duration",
    "vehicles_inserted",
    "vehicles_loaded",
    "vehicles_running",
    "vehicles_waiting",
    "teleports_jam",
    "teleports_total",
    "teleports_wrongLane",
    "teleports_yield",
    "safety_collisions",
    "safety_emergencyStops",
    "persons_jammed",
    "persons_loaded",
    "persons_running",
    "personTeleports_abortWait",
    "personTeleports_total",
    "personTeleports_wrongDest",
    "vehicleTripStatistics_count",
    "vehicleTripStatistics_departDelay",
    "vehicleTripStatistics_departDelayWaiting",
    "vehicleTripStatistics_duration",
    "vehicleTripStatistics_routeLength",
    "vehicleTripStatistics_speed",
    "vehicleTripStatistics_timeLoss",
    "vehicleTripStatistics_totalDepartDelay",
    "vehicleTripStatistics_totalTravelTime",
    "vehicleTripStatistics_waitingTime",
    "pedestrianStatistics_duration",
    "pedestrianStatistics_number",
    "pedestrianStatistics_routeLength",
    "pedestrianStatistics_timeLoss",
    "rideStatistics_number",
    "transportStatistics_number",
]

STATS_FIELD_SPECS = [
    ("performance", "clockBegin"),
    ("performance", "clockEnd"),
    ("performance", "clockDuration"),
    ("performance", "traciDuration"),
    ("performance", "realTimeFactor"),
    ("performance", "vehicleUpdatesPerSecond"),
    ("performance", "personUpdatesPerSecond"),
    ("performance", "begin"),
    ("performance", "end"),
    ("performance", "duration"),
    ("vehicles", "inserted"),
    ("vehicles", "loaded"),
    ("vehicles", "running"),
    ("vehicles", "waiting"),
    ("teleports", "jam"),
    ("teleports", "total"),
    ("teleports", "wrongLane"),
    ("teleports", "yield"),
    ("safety", "collisions"),
    ("safety", "emergencyStops"),
    ("persons", "jammed"),
    ("persons", "loaded"),
    ("persons", "running"),
    ("personTeleports", "abortWait"),
    ("personTeleports", "total"),
    ("personTeleports", "wrongDest"),
    ("vehicleTripStatistics", "count"),
    ("vehicleTripStatistics", "departDelay"),
    ("vehicleTripStatistics", "departDelayWaiting"),
    ("vehicleTripStatistics", "duration"),
    ("vehicleTripStatistics", "routeLength"),
    ("vehicleTripStatistics", "speed"),
    ("vehicleTripStatistics", "timeLoss"),
    ("vehicleTripStatistics", "totalDepartDelay"),
    ("vehicleTripStatistics", "totalTravelTime"),
    ("vehicleTripStatistics", "waitingTime"),
    ("pedestrianStatistics", "duration"),
    ("pedestrianStatistics", "number"),
    ("pedestrianStatistics", "routeLength"),
    ("pedestrianStatistics", "timeLoss"),
    ("rideStatistics", "number"),
    ("transportStatistics", "number"),
]


def resolve_sumo_home() -> str | None:
    """Return a valid SUMO_HOME directory from the environment or ``eclipse-sumo`` package."""
    env_home = os.getenv("SUMO_HOME")
    if env_home and os.path.isdir(env_home):
        return env_home
    if importlib.util.find_spec("sumo") is not None:
        import sumo  # type: ignore[import-not-found]

        pkg_home = getattr(sumo, "SUMO_HOME", None)
        if pkg_home and os.path.isdir(pkg_home):
            return pkg_home
    return env_home if env_home else None


def resolve_xml2csv_path() -> str:
    """Resolve the path to SUMO's ``tools/xml/xml2csv.py`` utility."""
    if not automaticPathAdjust and xml2csvPath:
        return xml2csvPath
    sumo_home = resolve_sumo_home()
    if not sumo_home:
        return ""
    return os.path.join(sumo_home, "tools", "xml", "xml2csv.py")


def resolve_sumo_binary() -> str | None:
    """Locate the ``sumo`` executable via ``sumolib``, ``SUMO_HOME``, or ``PATH``."""
    if sumoPath != "sumo" and os.path.isfile(sumoPath):
        return sumoPath
    found_on_path = shutil.which(sumoPath)
    if found_on_path:
        return found_on_path
    sumo_home = resolve_sumo_home()
    if sumo_home:
        tools_dir = os.path.join(sumo_home, "tools")
        if os.path.isdir(tools_dir) and tools_dir not in sys.path:
            sys.path.append(tools_dir)
        if importlib.util.find_spec("sumolib") is not None:
            from sumolib import checkBinary

            candidate = checkBinary("sumo")
            if candidate and (os.path.isfile(candidate) or shutil.which(candidate)):
                return candidate
        for name in ("sumo.exe", "sumo"):
            candidate = os.path.join(sumo_home, "bin", name)
            if os.path.isfile(candidate):
                return candidate
    return None


def convert_stats_xml_to_csv(stats_path: str, output_csv_path: str) -> None:
    """Convert a SUMO ``stats.xml`` file into a semicolon-delimited CSV."""
    tree = ET.parse(stats_path)
    root = tree.getroot()
    sections = {child.tag: child.attrib for child in root}
    stats_row = [sections.get(tag, {}).get(attr) for tag, attr in STATS_FIELD_SPECS]

    with open(output_csv_path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle, delimiter=";")
        writer.writerow(STATS_HEADER)
        writer.writerow(stats_row)


def main() -> None:
    resolved_xml2csv = resolve_xml2csv_path()
    if not resolved_xml2csv or not os.path.isfile(resolved_xml2csv):
        print(
            "xml2csvSWA: Could not find xml2csv.py. Set SUMO_HOME or install eclipse-sumo "
            f"(looked in: {resolved_xml2csv!r})."
        )
        sys.exit(1)

    exclude_files: list[str] = []
    delete_after_convert = False
    zip_folder_after_convert = False
    delete_original_folder_after_zip = True

    arg_parser = argparse.ArgumentParser()
    arg_parser.add_argument(
        "-fn",
        "--foldername",
        action="store",
        dest="fn",
        default="",
        help="folder name in simulation-results",
    )
    args = arg_parser.parse_args()

    folder_name = args.fn or input("Enter name of folder in 'simulation-results': ")
    script_dir = os.path.dirname(os.path.abspath(__file__))
    folder_path = os.path.join(script_dir, "..", "simulation-results", folder_name)
    if not os.path.exists(folder_path):
        folder_path = os.path.join("..", "simulation-results", folder_name)
    if not os.path.exists(folder_path):
        print(
            "Not a correct folder name, aborting script. "
            "Make sure that the folder is located in 'simulation-results'."
        )
        sys.exit(1)

    xml_files = sorted(f for f in os.listdir(folder_path) if f.endswith(".xml"))
    if not xml_files:
        print(f"No xml files in folder '{folder_name}'.")

    for xml_file in xml_files:
        if xml_file in exclude_files:
            continue
        print(f"Converting {xml_file}...")
        path_to_xml_file = os.path.join(folder_path, xml_file)
        if xml_file in custom_conversion:
            sumo_bin = resolve_sumo_binary()
            if sumo_bin is not None:
                subprocess.run([sumo_bin, "--version"], check=False)
            csv_name = f"{os.path.splitext(xml_file)[0]}.csv"
            convert_stats_xml_to_csv(path_to_xml_file, os.path.join(folder_path, csv_name))
        else:
            subprocess.run([pythonPath, resolved_xml2csv, path_to_xml_file], check=True)
        if delete_after_convert:
            os.remove(path_to_xml_file)

    print("Finished!")

    if exclude_files:
        print("Files excluded from converting to csv: " + str(exclude_files))
    if delete_after_convert:
        print("Also, deleted all converted xml files.")
    if zip_folder_after_convert:
        shutil.make_archive(folder_path, "zip", folder_path)
        zip_message = f"Made zip archive of '{folder_name}'."
        if delete_original_folder_after_zip:
            shutil.rmtree(folder_path)
            zip_message += " (And deleted original folder.)"
        print(zip_message)


if __name__ == "__main__":
    main()
