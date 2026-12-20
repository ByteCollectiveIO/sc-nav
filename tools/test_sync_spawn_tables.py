#!/usr/bin/env python3
"""Tests for sync_spawn_tables.py: rock-class parsing, display names, and one
planet's allow-list built from a hand-sized .ale document.

    python tools/test_sync_spawn_tables.py
"""
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gamefiles as G  # noqa: E402
import sync_spawn_tables as S  # noqa: E402

LOC = {
    "items_commodities_gold": "Gold",
    "items_commodities_carinite": "Carinite",
    "items_commodities_gatalafungi": "Gatala Fungi",
    "items_commodities_heartofthewoods": "Heart of the Woods",
    "items_commodities_heartofthewoods_desc": "a long description",
    "actor_species_creature_kopion": "Kopion",
    "actor_species_creature_kopion_forest": "Forest Kopion",
    "actor_species_creature_marok": "Marok",
    "actor_species_creature_quazigrazer_boreal": "Boreal Quasi Grazer",
}


class RockClassTests(unittest.TestCase):
    def test_method_and_tier_from_the_class_name(self):
        self.assertEqual(S.rock_class("EntityClassDefinition.MineableRock_SurfaceRare_Gold_v5"),
                         ("Gold", "ship", "Rare"))
        self.assertEqual(S.rock_class("EntityClassDefinition.MineableRock_AsteroidLegendary_Savrilium_RCD_large"),
                         ("Savrilium", "ship", "Legendary"))
        self.assertEqual(S.rock_class("EntityClassDefinition.MineableRock_GroundVehicle_Glacosite_v5"),
                         ("Glacosite", "roc", None))
        self.assertEqual(S.rock_class("EntityClassDefinition.MineableRock_FPS_Carinite_large"),
                         ("Carinite", "hand", None))

    def test_templates_tests_and_creature_drops_are_not_ores(self):
        for n in ("EntityClassDefinition.MineableRock_SurfaceRare_TEMPLATE",
                  "EntityClassDefinition.MineableRock_test_Gold",
                  "EntityClassDefinition.MineableRock_FPS_VlkMineablePearls",
                  "EntityClassDefinition.MineableRock_FPS_Floor_Blocker_Placeholder",
                  "EntityClassDefinition.Kopion_Forest"):
            self.assertIsNone(S.rock_class(n), n)

    def test_ores_merge_methods_and_take_the_commoner_tier(self):
        recs = {"a": "EntityClassDefinition.MineableRock_FPS_Carinite",
                "b": "EntityClassDefinition.MineableRock_GroundVehicle_Carinite_small",
                "c": "EntityClassDefinition.MineableRock_SurfaceRare_Gold",
                "d": "EntityClassDefinition.MineableRock_AsteroidUncommon_Gold"}
        ores = S.build_ores(recs, LOC)
        self.assertEqual(ores["Carinite"], {"methods": ["roc", "hand"], "tier": None})
        self.assertEqual(ores["Gold"], {"methods": ["ship"], "tier": "Uncommon"})


class DisplayNameTests(unittest.TestCase):
    def test_species_from_the_longest_matching_run(self):
        self.assertEqual(S.species_display("EntityClassDefinition.Kopion_Forest", LOC), "Forest Kopion")
        self.assertEqual(S.species_display(
            "EntityClassDefinition.Boids_Birds_SphereFlying_Marok_Forest", LOC), "Marok")
        # the classes say "quasi", the species keys "quazi"
        self.assertEqual(S.species_display("EntityClassDefinition.Quasigrazer_Boreal", LOC),
                         "Boreal Quasi Grazer")
        self.assertIsNone(S.species_display("EntityClassDefinition.Unknown_Beast", LOC))

    def test_flora_by_nearest_commodity_key(self):
        self.assertEqual(S.flora_display("gatalafungus", LOC), "Gatala Fungi")
        self.assertEqual(S.flora_display("heart_of_woods", LOC), "Heart of the Woods")
        self.assertIsNone(S.flora_display("zzz", LOC))


class BuildBodyTests(unittest.TestCase):
    def test_allow_list_from_distributions(self):
        records = {"g": "EntityClassDefinition.MineableRock_SurfaceRare_Gold_v5",
                   "k": "EntityClassDefinition.Kopion_Forest",
                   "m": "EntityClassDefinition.Boids_Birds_SphereFlying_Marok_Forest"}
        resources = {"r-gold": {"name": "gold", "bMinable": True},
                     "r-fung": {"name": "gatalafungus", "bMinable": False}}
        creatures = {"c-k": {"entityClass": "k"}, "c-m": {"entityClass": "m"},
                     "c-x": {"entityClass": "missing"}}
        ale = {"data": {"General": {
            "resourceDistributions": [
                {"planetResourceGUID": "r-gold", "distributions": [{"entityClass": "g"}]},
                {"planetResourceGUID": "r-fung", "distributions": [{"entityClass": "0000"}]},
            ],
            "creatureDistributions": [
                {"creatureGUID": "c-k"}, {"creatureGUID": "c-m"}, {"creatureGUID": "c-x"}],
        }}}
        body, problems = S.build_body(ale, records, creatures, resources, LOC)
        self.assertEqual(body["ores"], [{"name": "Gold", "methods": ["ship"]}])
        self.assertEqual(body["harvestables"], ["Gatala Fungi"])
        self.assertEqual(body["fauna"], ["Forest Kopion", "Marok"])
        self.assertEqual(len(problems), 1)          # the unresolvable creature is reported
        self.assertIn("c-x", problems[0])


class DataCoreTests(unittest.TestCase):
    def test_guid_text_order(self):
        raw = bytes.fromhex("00404164fd34eecb9fe1267f4f929fb9")
        self.assertEqual(G.cig_guid(raw), "cbee34fd-6441-4000-b99f-924f7f26e19f")

    def test_record_table_of_a_tiny_v8_image(self):
        # header: 4 zero bytes, version 8, 4 x u16, then 26 counts; one record,
        # nothing else, one name in the blob.
        blob = b"EntityClassDefinition.Test\0"
        counts = [0, 0, 0, 0, 1] + [0] * 19 + [0, len(blob)]
        head = struct.pack("<ii4H26I", 0, 8, 0, 0, 0, 0, *counts)
        guid = bytes(range(16))
        rec = struct.pack("<IIII16sHH", 0, 0, 0, 0, guid, 0, 0)
        recs = G.datacore_records(head + rec + blob)
        self.assertEqual(recs, {G.cig_guid(guid): "EntityClassDefinition.Test"})

    def test_unknown_version_is_refused(self):
        head = struct.pack("<ii4H26I", 0, 6, 0, 0, 0, 0, *([0] * 26))
        with self.assertRaises(ValueError):
            G.datacore_records(head)


if __name__ == "__main__":
    unittest.main(verbosity=1)
