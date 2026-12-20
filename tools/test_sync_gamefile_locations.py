#!/usr/bin/env python3
"""Tests for sync_gamefile_locations.py: the position maths and the naming
rules, on a container small enough to check by hand.

    python tools/test_sync_gamefile_locations.py
"""
import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync_gamefile_locations as S  # noqa: E402

# A quarter turn about z, as the file writes a rotation (w,x,y,z).
QUARTER_Z = f"{math.cos(math.pi / 4)},0,0,{math.sin(math.pi / 4)}"


def child(entity, pos, rot="1,0,0,0", ltype="3", cls="MissionLocationTemplate", inner=""):
    return (f'<Child entityName="{entity}" class="{cls}" locationType="{ltype}" '
            f'guid="g-{abs(hash(entity)) % 10**8}" pos="{pos}" rot="{rot}">'
            f'<ChildObjectContainers>{inner}</ChildObjectContainers></Child>')


XML = ("<ObjectContainer><ChildObjectContainers>"
       + child("sector_a_001 (North Reach)", "1000,0,0", QUARTER_Z, "1", "BaseLocationTemplate",
               child("cluster_a_001", "100,0,0", "1,0,0,0", "2", "BaseLocationTemplate",
                     child("location_ht_a_logistics_xl_hub_002 (Depot One)", "10,0,5")
                     + child("location_ht_a_campsite_s_001 (Campsite)-002", "0,0,0")
                     + child("location_ht_a_campsite_xs_001 (Campsite)-001", "0,1,0")
                     + child("location_ht_a_game_logic_xs_003 (Unoccupied Territory)-007", "0,2,0")
                     + child("location_org_a_meteorite_s_003_closehub-031", "0,3,0")
                     + '<Child entityName="tile_ht_a_cover_010m_799" class="ObjectContainer" pos="9,9,9"/>'))
       + "</ChildObjectContainers></ObjectContainer>").encode()


class SyncGamefileLocationsTests(unittest.TestCase):
    def setUp(self):
        self.records, self.stats = S.build_records(S.read_locations(XML), "Nyx", "Nyx1")
        self.by_name = {r["name"]: r for r in self.records}

    def test_positions_compose_down_the_tree_through_each_parents_rotation(self):
        # The sector is turned a quarter about z, so its children's +x is the
        # container's +y: 1000 along x, then (100 + 10) along y, 5 up.
        got = self.by_name["Depot One"]["local_km"]
        for g, want in zip(got, (1.0, 0.110, 0.005)):
            self.assertAlmostEqual(g, want, places=6)

    def test_what_is_kept_and_what_it_is_called(self):
        self.assertEqual(sorted(self.by_name),
                         ["Campsite 001", "Campsite 002", "Depot One", "Meteorite Site", "North Reach"])
        self.assertEqual(self.stats["placeholder"], 1)      # Unoccupied Territory
        self.assertEqual(self.stats["unnamed_region"], 1)   # the nameless cluster
        self.assertEqual(self.by_name["North Reach"]["type"], "Region")
        self.assertEqual(self.by_name["Depot One"]["type"], "Logistics Site")
        self.assertEqual(self.by_name["Meteorite Site"]["type"], "Meteorite Site")
        # repeats are numbered by template then instance, not by file order
        self.assertEqual(self.by_name["Campsite 001"]["template"], "location_ht_a_campsite_s_001")
        for r in self.records:
            self.assertEqual((r["system"], r["container"], r["qt_valid"]), ("Nyx", "Nyx1", False))


def rec(name, typ, km, uuid):
    return {"uuid": uuid, "name": name, "type": typ, "local_km": list(km)}


class CarryForwardTests(unittest.TestCase):
    def test_a_patch_keeps_each_sites_uuid_and_name(self):
        # Last sync: two campsites, a depot, a probe that this patch removes.
        previous = [rec("Campsite 001", "Campsite", (1, 0, 0), "old-a"),
                    rec("Campsite 002", "Campsite", (2, 0, 0), "old-b"),
                    rec("Depot One", "Logistics Site", (3, 0, 0), "old-d"),
                    rec("Probe", "Probe", (9, 0, 0), "old-p")]
        # This patch: new guids, the file's order flips the campsite numbers,
        # positions drift 0.3 m, one campsite is new, and a probe sits where a
        # campsite used to (a different type never inherits).
        records = [rec("Campsite 001", "Campsite", (2.0003, 0, 0), "new-b"),
                   rec("Campsite 002", "Campsite", (1.0003, 0, 0), "new-a"),
                   rec("Campsite 003", "Campsite", (5, 0, 0), "new-c"),
                   rec("Depot One", "Logistics Site", (3, 0, 0.0002), "new-d"),
                   rec("Probe", "Probe", (1, 0, 0), "new-q")]
        self.assertEqual(S.carry_forward(records, previous), 3)
        got = {r["uuid"]: r["name"] for r in records}
        self.assertEqual(got["old-a"], "Campsite 001")
        self.assertEqual(got["old-b"], "Campsite 002")
        self.assertEqual(got["old-d"], "Depot One")
        self.assertEqual(got["new-c"], "Campsite 003")   # next free number
        self.assertEqual(got["new-q"], "Probe")          # no carried "Probe" left to clash
        self.assertEqual(len({r["name"] for r in records}), len(records))

    def test_a_new_site_never_takes_a_kept_or_removed_sites_number(self):
        # Cave 001 is gone this patch, Cave 002 stays, one cave is new: it is
        # Cave 003, not the freed 001 (an override may still name that one).
        previous = [rec("Cave 001", "Cave", (7, 0, 0), "old-1"),
                    rec("Cave 002", "Cave", (1, 0, 0), "old-2")]
        records = [rec("Cave 001", "Cave", (5, 0, 0), "new-x"),
                   rec("Cave 002", "Cave", (1, 0, 0), "new-y")]
        self.assertEqual(S.carry_forward(records, previous), 1)
        self.assertEqual({r["uuid"]: r["name"] for r in records},
                         {"old-2": "Cave 002", "new-x": "Cave 003"})


if __name__ == "__main__":
    unittest.main(verbosity=1)
