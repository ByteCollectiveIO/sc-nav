"""nav_core tests against the real poi/containers dataset.

Run: python3 test_nav_core.py
"""

import dataclasses
import json
import math
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import nav_core
from nav_core import (
    compute_state,
    detect_container,
    great_circle,
    global_to_local_km,
    latlon_from_local,
    load_data,
    local_km_to_global,
    poi_global_m,
    search_pois,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "poi"
NAV = load_data(DATA_DIR)


def surface_pois(container_name, system="Stanton"):
    return [
        p
        for p in NAV.pois.values()
        if p.system == system and p.container_name == container_name
    ]


class DataLoadingTests(unittest.TestCase):
    def test_counts(self):
        # 493 as of the 2026-08-07 sync (tools/sync_containers.py): upstream
        # moved the Glaciem mission arcs to Keeger and the ARC-L1/CRU-L4-class
        # refinery stations out of the container catalog into the POI catalog.
        self.assertEqual(len(NAV.containers), 493)
        # Starmap POIs (ids well below the synthesized-station range) are the
        # data-integrity snapshot; container-stations are added on top.
        starmap = [p for p in NAV.pois.values() if p.id < nav_core.CONTAINER_POI_START]
        self.assertEqual(len(starmap), 1937)
        self.assertIn("Stanton", NAV.systems)

    def test_container_stations_synthesized(self):
        synth = [p for p in NAV.pois.values() if p.id >= nav_core.CONTAINER_POI_START]
        self.assertTrue(synth)
        # Lagrange stations are searchable by their L-code (folded into the name).
        # (Wide Forest / ARC-L1 lives in the POI catalog since the 2026-08
        # upstream revision — Lively Pathway / ARC-L2 still proves the fold.)
        self.assertTrue(any(p.name.startswith("Lively Pathway Station") and "ARC-L2" in p.name
                            for p in synth))
        # all are directly-QT-able space POIs at the container's position
        self.assertTrue(all(p.container_name is None and p.global_m is not None and p.qt_marker
                            for p in synth))

    def test_space_pois_have_global_coords(self):
        space = [p for p in NAV.pois.values()
                 if p.container_name is None and p.id < nav_core.CONTAINER_POI_START]
        self.assertEqual(len(space), 13)
        self.assertTrue(all(p.global_m is not None for p in space))


class LatLonConventionTests(unittest.TestCase):
    def test_latlon_matches_dataset(self):
        """Derived lat/lon must match the stored values for ~all surface POIs.
        (3 known data-entry outliers exist in the dataset, e.g. 'Test Entry #1'.)"""
        mismatches = 0
        checked = 0
        for p in NAV.pois.values():
            cont = NAV.container_of(p)
            if not cont or not cont.body_radius or p.local_km is None:
                continue
            lat, lon, r = latlon_from_local(p.local_km)
            if r == 0:
                continue
            checked += 1
            lat_err = abs(lat - p.latitude)
            lon_err = abs((lon - p.longitude + 180) % 360 - 180)
            if lat_err > 0.01 or lon_err > 0.01:
                mismatches += 1
        self.assertGreater(checked, 1800)
        self.assertLessEqual(mismatches, 3)


class TransformTests(unittest.TestCase):
    def test_round_trip_on_rotating_body(self):
        daymar = NAV.containers[("Stanton", "Daymar")]
        self.assertGreater(daymar.rotation_speed, 0)
        local = (100.0, -200.0, 150.0)
        for t in (0.0, time.time(), 1.7e9 + 1234.5):
            g = local_km_to_global(daymar, local, t)
            back = global_to_local_km(daymar, g, t)
            for a, b in zip(local, back):
                self.assertAlmostEqual(a, b, places=6)

    def test_rotation_moves_global_position(self):
        daymar = NAV.containers[("Stanton", "Daymar")]
        local = (daymar.body_radius / 1000.0, 0.0, 0.0)
        g1 = local_km_to_global(daymar, local, 0.0)
        # half a rotation later the surface point is on the far side
        g2 = local_km_to_global(daymar, local, daymar.rotation_speed * 1800.0)
        self.assertGreater(nav_core.dist3(g1, g2), daymar.body_radius * 1.9)

    def test_non_rotating_body_is_static(self):
        # Stars don't spin in the dataset
        star = NAV.containers[("Stanton", "Stanton Star")]
        local = (1000.0, 2000.0, 3000.0)
        self.assertEqual(
            local_km_to_global(star, local, 0.0),
            local_km_to_global(star, local, 1e9),
        )


class DetectionTests(unittest.TestCase):
    def test_detects_container_from_poi_position(self):
        t = time.time()
        for name in ("Daymar", "Microtech", "Hurston", "Yela"):
            poi = surface_pois(name)[0]
            pos = poi_global_m(NAV, poi, t)
            found = detect_container(NAV, pos)
            self.assertIsNotNone(found, name)
            self.assertEqual(found.name, name)

    def test_deep_space_detects_nothing(self):
        self.assertIsNone(detect_container(NAV, (9e12, 9e12, 9e12)))


class GreatCircleTests(unittest.TestCase):
    def test_due_north(self):
        d, b = great_circle(0, 50, 10, 50, 1000_000)
        self.assertAlmostEqual(b, 0.0, places=6)
        self.assertAlmostEqual(d, math.radians(10) * 1000_000, places=3)

    def test_due_east_on_equator(self):
        d, b = great_circle(0, 10, 0, 20, 1000_000)
        self.assertAlmostEqual(b, 90.0, places=6)

    def test_antimeridian_wrap(self):
        _, b = great_circle(0, 179, 0, -179, 1000_000)
        self.assertAlmostEqual(b, 90.0, places=6)  # shortest path is eastward


class ComputeStateTests(unittest.TestCase):
    def test_standing_at_poi(self):
        t = time.time()
        pois = surface_pois("Daymar")
        here = pois[0]
        dest = next(p for p in pois[1:] if p.id != here.id)
        pos = poi_global_m(NAV, here, t)

        state = compute_state(NAV, pos, t, destination_id=dest.id)

        self.assertEqual(state["system"], "Stanton")
        self.assertEqual(state["container"]["name"], "Daymar")
        # lat/lon must match the POI we're standing at
        self.assertAlmostEqual(state["latitude"], here.latitude, places=3)
        lon_err = abs((state["longitude"] - here.longitude + 180) % 360 - 180)
        self.assertLess(lon_err, 1e-3)
        # nearest POI is the one we're standing at, ~0 m away
        self.assertEqual(state["nearest_pois"][0]["id"], here.id)
        self.assertLess(state["nearest_pois"][0]["distance_m"], 1.0)
        # destination block is populated with same-container surface nav
        d = state["destination"]
        self.assertEqual(d["id"], dest.id)
        self.assertTrue(d["same_container"])
        self.assertIsNotNone(d["bearing_deg"])
        self.assertGreaterEqual(d["bearing_deg"], 0)
        self.assertLess(d["bearing_deg"], 360)
        self.assertGreater(d["surface_distance_m"], 0)
        self.assertGreater(d["distance_m"], 0)

    def test_speed_and_eta(self):
        t = time.time()
        pois = surface_pois("Daymar")
        here, dest = pois[0], pois[1]
        pos2 = poi_global_m(NAV, here, t)
        # fabricate a previous sample 10s earlier, 5 km away -> 500 m/s
        pos1 = (pos2[0] + 5000.0, pos2[1], pos2[2])
        state = compute_state(
            NAV, pos2, t, destination_id=dest.id, prev_pos=pos1, prev_t=t - 10
        )
        self.assertAlmostEqual(state["speed_ms"], 500.0, places=6)
        self.assertIsNotNone(state["destination"]["eta_s"])

    def test_space_poi_destination(self):
        t = time.time()
        space_poi = next(p for p in NAV.pois.values() if p.container_name is None)
        pos = poi_global_m(NAV, surface_pois("Daymar")[0], t)
        state = compute_state(NAV, pos, t, destination_id=space_poi.id)
        d = state["destination"]
        self.assertFalse(d["same_container"])
        self.assertIsNotNone(d["distance_m"])
        self.assertIsNone(d["bearing_deg"])


class CustomPoiTests(unittest.TestCase):
    def test_capture_on_body(self):
        t = time.time()
        ref = surface_pois("Daymar")[0]
        pos = poi_global_m(NAV, ref, t)
        poi = nav_core.custom_poi_from_position(
            NAV, pos, t, "My Stash", "Stash", nav_core.CUSTOM_ID_START
        )
        self.assertTrue(poi.custom)
        self.assertEqual(poi.container_name, "Daymar")
        self.assertEqual(poi.system, "Stanton")
        # captured at the reference POI -> same lat/lon and ~same local coords
        self.assertAlmostEqual(poi.latitude, ref.latitude, places=4)
        for a, b in zip(poi.local_km, ref.local_km):
            self.assertAlmostEqual(a, b, places=3)
        # and it resolves back to the same global position at any later time
        g = poi_global_m(NAV, poi, t + 12345)
        ref_g = poi_global_m(NAV, ref, t + 12345)
        self.assertLess(nav_core.dist3(g, ref_g), 1.0)

    def test_capture_in_deep_space(self):
        poi = nav_core.custom_poi_from_position(
            NAV, (9e12, 9e12, 9e12), time.time(), "Nowhere", "Landmark", 1000001
        )
        self.assertIsNone(poi.container_name)
        self.assertEqual(poi.global_m, (9e12, 9e12, 9e12))
        self.assertIsNone(poi.latitude)

    def test_dict_round_trip_and_merge(self):
        t = time.time()
        ref = surface_pois("Yela")[0]
        pos = poi_global_m(NAV, ref, t)
        poi = nav_core.custom_poi_from_position(NAV, pos, t, "Cache A", "Cave", 1000002)
        back = nav_core.poi_from_custom_dict(nav_core.custom_poi_to_dict(poi))
        self.assertEqual(back, poi)

        nav2 = load_data(DATA_DIR)
        nav_core.merge_custom_pois(nav2, [nav_core.custom_poi_to_dict(poi)])
        self.assertIn(1000002, nav2.pois)
        found = search_pois(nav2, query="cache a")
        self.assertEqual(found[0]["id"], 1000002)
        self.assertTrue(found[0]["custom"])
        # custom POI shows up in nav state nearest list at its position
        state = compute_state(nav2, pos, t)
        self.assertIn(1000002, [n["id"] for n in state["nearest_pois"]])

    def test_survey_marks_split_out_of_nearest_pois(self):
        # Survey marks (#36) must not crowd the distance-capped NEARBY list:
        # they land in `nearest_survey`, never `nearest_pois`, so real POIs
        # (even a farther one) still surface.
        t = time.time()
        ref = surface_pois("Yela")[0]
        pos = poi_global_m(NAV, ref, t)
        nav2 = load_data(DATA_DIR)
        normal = nav_core.custom_poi_from_position(
            nav2, pos, t, "Cache Z", "Cave", 1000010)
        nav2.pois[normal.id] = normal
        for i in range(20):                        # a pocket's worth of marks
            sp = nav_core.custom_poi_from_position(
                nav2, pos, t, f"Survey {i}", "survey", 1000020 + i,
                survey={"rocks": "none", "ores": [], "salvage": False})
            nav2.pois[sp.id] = sp
        state = compute_state(nav2, pos, t)
        near_ids = [n["id"] for n in state["nearest_pois"]]
        surv_ids = [n["id"] for n in state["nearest_survey"]]
        self.assertIn(1000010, near_ids)                       # real POI survives
        self.assertFalse(any(1000020 <= i < 1000040 for i in near_ids))
        self.assertEqual(len(surv_ids), 10)                    # capped, own list
        self.assertTrue(all(1000020 <= i < 1000040 for i in surv_ids))

    def test_owner_round_trips(self):
        t = time.time()
        pos = poi_global_m(NAV, surface_pois("Daymar")[0], t)
        poi = nav_core.custom_poi_from_position(
            NAV, pos, t, "Owned", "Stash", 1000003, owner_id=7, owner_handle="Pilot7"
        )
        back = nav_core.poi_from_custom_dict(nav_core.custom_poi_to_dict(poi))
        self.assertEqual(back.owner_id, 7)
        self.assertEqual(back.owner_handle, "Pilot7")

    def test_qt_marker_custom_poi_round_trips(self):
        t = time.time()
        pos = poi_global_m(NAV, surface_pois("Daymar")[0], t)
        poi = nav_core.custom_poi_from_position(
            NAV, pos, t, "Daymar OM-3", "Orbital Marker", 1000004, qt_marker=True
        )
        self.assertTrue(poi.qt_marker)
        # it's its own nearest QT marker
        self.assertEqual(poi.nearest_qt, "Daymar OM-3")
        self.assertEqual(poi.nearest_qt_dist_m, 0.0)
        # qt_marker survives the dict round trip (default-False path stays False)
        back = nav_core.poi_from_custom_dict(nav_core.custom_poi_to_dict(poi))
        self.assertTrue(back.qt_marker)
        self.assertFalse(
            nav_core.poi_from_custom_dict({"id": 1, "name": "x"}).qt_marker
        )

    def test_custom_qt_marker_becomes_nearest_for_others(self):
        # A user-added QT marker should become the nearest-jump answer for a
        # nearby non-marker entity once the index is rebuilt.
        t = time.time()
        nav2 = load_data(DATA_DIR)
        ref = [p for p in nav2.pois.values()
               if p.container_name == "Daymar" and not p.qt_marker and p.local_km][0]
        pos = poi_global_m(nav2, ref, t)
        marker = nav_core.custom_poi_from_position(
            nav2, pos, t, "Test OM", "Orbital Marker", 1000005, qt_marker=True
        )
        nav2.pois[marker.id] = marker
        nav_core.assign_qt_markers(nav2)
        self.assertIn(marker, nav2.qt_markers)
        self.assertEqual(nav2.pois[ref.id].nearest_qt, "Test OM")


class QtIncrementalTests(unittest.TestCase):
    """Single-marker QT index maintenance (scaling deferral #3): the full
    assign_qt_markers rebuild scales with total entities and runs under
    hub.lock, so the common events use incremental paths — qt_marker_added
    (improvement pass) and qt_marker_removed (dependents-only re-resolve).
    The gold standard for both is EXACT parity with the full rebuild,
    including the same-body-beats-any-off-body tier preference."""

    @staticmethod
    def _snap(nav):
        return {("p", p.id): (p.nearest_qt, p.nearest_qt_dist_m)
                for p in nav.pois.values()} | \
               {("o", o.id): (o.nearest_qt, o.nearest_qt_dist_m)
                for o in nav.observations.values()}

    def _assert_parity(self, nav):
        got = self._snap(nav)
        nav_core.assign_qt_markers(nav)
        self.assertEqual(got, self._snap(nav))

    def test_added_on_body_marker_matches_full_rebuild(self):
        t = time.time()
        nav = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav)
        ref = [p for p in nav.pois.values()
               if p.container_name == "Daymar" and not p.qt_marker and p.local_km][0]
        pos = poi_global_m(nav, ref, t)
        marker = nav_core.custom_poi_from_position(
            nav, pos, t, "Inc OM", "Orbital Marker", 1000010, qt_marker=True)
        nav.pois[marker.id] = marker
        nav_core.qt_marker_added(nav, marker)
        self.assertTrue(any(p is marker for p in nav.qt_markers))
        self.assertEqual((marker.nearest_qt, marker.nearest_qt_dist_m),
                         ("Inc OM", 0.0))                    # self-assignment
        self.assertEqual(nav.pois[ref.id].nearest_qt, "Inc OM")
        self._assert_parity(nav)

    def test_added_deep_space_marker_matches_full_rebuild(self):
        nav = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav)
        marker = nav_core.custom_poi_from_position(
            nav, (30_000_000e3, 1.0e9, 0.0), time.time(),
            "Deep Beacon", "Custom", 1000011, qt_marker=True)
        nav.pois[marker.id] = marker
        nav_core.qt_marker_added(nav, marker)
        self._assert_parity(nav)

    def test_removed_marker_reassigns_only_dependents_to_parity(self):
        nav = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav)
        victim = max(nav.qt_markers, key=lambda m: sum(
            1 for p in nav.pois.values() if p.nearest_qt == m.name))
        self.assertTrue(any(p.nearest_qt == victim.name
                            for p in nav.pois.values()))     # has dependents
        victim.qt_marker = False
        nav_core.qt_marker_removed(nav, victim.name)
        self.assertFalse(any(p is victim for p in nav.qt_markers))
        self.assertFalse(any(p.nearest_qt == victim.name
                             for p in nav.pois.values()))   # nobody points at it
        self._assert_parity(nav)

    def test_private_flip_round_trip_matches_full_rebuild(self):
        t = time.time()
        nav = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav)
        ref = [p for p in nav.pois.values()
               if p.container_name == "Daymar" and not p.qt_marker and p.local_km][0]
        marker = nav_core.custom_poi_from_position(
            nav, poi_global_m(nav, ref, t), t, "Flip OM", "Orbital Marker",
            1000012, qt_marker=True)
        nav.pois[marker.id] = marker
        nav_core.qt_marker_added(nav, marker)
        # goes private: leaves the shared index, dependents re-resolve
        marker.private = True
        nav_core.qt_marker_removed(nav, marker.name)
        self._assert_parity(nav)
        # back to public: the improvement pass restores it
        marker.private = False
        nav_core.qt_marker_added(nav, marker)
        self.assertEqual(nav.pois[ref.id].nearest_qt, "Flip OM")
        self._assert_parity(nav)

    def test_added_ignores_private_or_non_marker(self):
        nav = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav)
        before = self._snap(nav)
        plain = nav_core.custom_poi_from_position(
            nav, (1.0e9, 1.0e9, 0.0), time.time(), "Not a marker", "Custom",
            1000013, qt_marker=False)
        nav.pois[plain.id] = plain
        nav_core.qt_marker_added(nav, plain)          # must be a no-op
        self.assertFalse(any(p is plain for p in nav.qt_markers))
        after = {k: v for k, v in self._snap(nav).items() if k != ("p", plain.id)}
        self.assertEqual(before, after)


class PrivatePoiTests(unittest.TestCase):
    def _private_poi(self, nav, t, owner_id=7):
        ref = [p for p in nav.pois.values()
               if p.container_name == "Daymar" and p.local_km][0]
        pos = poi_global_m(nav, ref, t)
        poi = nav_core.custom_poi_from_position(
            nav, pos, t, "Secret Spot", "Stash", nav_core.CUSTOM_ID_START,
            owner_id=owner_id, owner_handle="Pilot7", private=True,
        )
        nav.pois[poi.id] = poi
        return poi, pos

    def test_private_flag_round_trips(self):
        t = time.time()
        nav2 = load_data(DATA_DIR)
        poi, _ = self._private_poi(nav2, t)
        self.assertTrue(poi.private)
        back = nav_core.poi_from_custom_dict(nav_core.custom_poi_to_dict(poi))
        self.assertTrue(back.private)
        # default path stays shared
        self.assertFalse(nav_core.poi_from_custom_dict({"id": 1, "name": "x"}).private)

    def test_visible_only_to_owner(self):
        t = time.time()
        nav2 = load_data(DATA_DIR)
        poi, _ = self._private_poi(nav2, t, owner_id=7)
        shared = poi  # alias for readability
        self.assertTrue(nav_core.poi_visible_to(shared, frozenset({7})))
        self.assertFalse(nav_core.poi_visible_to(shared, frozenset({99})))
        self.assertFalse(nav_core.poi_visible_to(shared, frozenset()))

    def test_search_hides_private_from_others(self):
        t = time.time()
        nav2 = load_data(DATA_DIR)
        self._private_poi(nav2, t, owner_id=7)
        # owner sees it
        owner_hits = [r["id"] for r in
                      search_pois(nav2, query="secret", viewer_owner_ids=frozenset({7}))]
        self.assertIn(nav_core.CUSTOM_ID_START, owner_hits)
        # everyone else does not
        other_hits = [r["id"] for r in
                      search_pois(nav2, query="secret", viewer_owner_ids=frozenset({99}))]
        self.assertNotIn(nav_core.CUSTOM_ID_START, other_hits)
        anon_hits = [r["id"] for r in search_pois(nav2, query="secret")]
        self.assertNotIn(nav_core.CUSTOM_ID_START, anon_hits)

    def test_compute_state_hides_private_from_others(self):
        t = time.time()
        nav2 = load_data(DATA_DIR)
        poi, pos = self._private_poi(nav2, t, owner_id=7)
        owner_ids = [n["id"] for n in
                     compute_state(nav2, pos, t, viewer_owner_ids=frozenset({7}))["nearest_pois"]]
        self.assertIn(poi.id, owner_ids)
        other_ids = [n["id"] for n in
                     compute_state(nav2, pos, t, viewer_owner_ids=frozenset({99}))["nearest_pois"]]
        self.assertNotIn(poi.id, other_ids)

    def test_compute_state_blocks_private_destination(self):
        t = time.time()
        nav2 = load_data(DATA_DIR)
        poi, pos = self._private_poi(nav2, t, owner_id=7)
        # a non-owner can't resolve the private POI as a destination
        state = compute_state(nav2, pos, t, destination_id=poi.id,
                              viewer_owner_ids=frozenset({99}))
        self.assertIsNone(state["destination"])
        # the owner can
        state = compute_state(nav2, pos, t, destination_id=poi.id,
                              viewer_owner_ids=frozenset({7}))
        self.assertIsNotNone(state["destination"])

    def test_private_qt_marker_excluded_from_index(self):
        # A private POI marked qt_marker must never enter the shared QT index,
        # or its name/location would leak via other entities' nearest_qt.
        t = time.time()
        nav2 = load_data(DATA_DIR)
        ref = [p for p in nav2.pois.values()
               if p.container_name == "Daymar" and not p.qt_marker and p.local_km][0]
        pos = poi_global_m(nav2, ref, t)
        marker = nav_core.custom_poi_from_position(
            nav2, pos, t, "Hidden OM", "Orbital Marker", nav_core.CUSTOM_ID_START,
            qt_marker=True, private=True, owner_id=7,
        )
        nav2.pois[marker.id] = marker
        nav_core.assign_qt_markers(nav2)
        self.assertNotIn(marker, nav2.qt_markers)
        self.assertNotEqual(nav2.pois[ref.id].nearest_qt, "Hidden OM")


def _obs(nav, ref_name, t, category, data, obs_id, **kw):
    ref = [p for p in nav.pois.values()
           if p.system == "Stanton" and p.container_name == ref_name][0]
    pos = poi_global_m(nav, ref, t)
    return ref, pos, nav_core.observation_from_position(nav, pos, t, category, data, obs_id, **kw)


class ObservationTests(unittest.TestCase):
    def test_quality_mapping(self):
        cases = {1: "Lowest", 2: "Low to Mid", 4: "Low to Mid",
                 5: "Good / High", 6: "Good / High", 7: "Very High", 8: "Perfect"}
        for band, label in cases.items():
            self.assertEqual(nav_core.quality_for_band(band), label)
        self.assertEqual(nav_core.quality_for_band(0), "Lowest")
        self.assertEqual(nav_core.quality_for_band(99), "Perfect")

    def test_resource_capture_geometry_and_derived_quality(self):
        t = time.time()
        ref, pos, obs = _obs(NAV, "Daymar", t, "resource", {"ore": "Quantanium", "band": 7},
                             nav_core.OBSERVATION_ID_START, biome="Desert", owner_handle="Miner3")
        self.assertEqual(obs.category, "resource")
        self.assertEqual(obs.data["quality"], "Very High")   # derived from band
        self.assertEqual(obs.container_name, "Daymar")
        self.assertIsNotNone(obs.height_m)                   # altitude auto-recorded
        self.assertAlmostEqual(obs.latitude, ref.latitude, places=4)
        g = poi_global_m(NAV, obs, t + 9999)
        ref_g = poi_global_m(NAV, ref, t + 9999)
        self.assertLess(nav_core.dist3(g, ref_g), 1.0)

    def test_unknown_band_yields_unk_quality(self):
        # Band is unknown until mined: "Unk"/None/garbage -> band None, quality "Unk".
        t = time.time()
        for raw in ("Unk", None, "", "xyz"):
            _r, _p, obs = _obs(NAV, "Daymar", t, "resource", {"ore": "Gold", "band": raw},
                               nav_core.OBSERVATION_ID_START + 50)
            self.assertIsNone(obs.data["band"], raw)
            self.assertEqual(obs.data["quality"], "Unk", raw)
        base = nav_core._observation_base(obs)
        self.assertEqual(base["name"], "Gold (B?)")          # display handles None band
        # a real band still derives normally
        _r, _p, good = _obs(NAV, "Daymar", t, "resource", {"ore": "Gold", "band": 7},
                            nav_core.OBSERVATION_ID_START + 51)
        self.assertEqual(good.data["band"], 7)
        self.assertEqual(good.data["quality"], "Very High")

    def test_reported_q_derives_the_band(self):
        # A 4.10 scan states Q per composition line, never a band. Q wins and
        # the band becomes a pure projection of it, so the two cannot disagree.
        t = time.time()
        for q, band, label in ((762, 7, "Very High"), (344, 3, "Low to Mid"),
                               (547, 5, "Good / High"), (0, 1, "Lowest"),
                               (1000, 8, "Perfect")):
            _r, _p, obs = _obs(NAV, "Daymar", t, "resource",
                               {"ore": "Quantanium", "band": 2, "q": q},
                               nav_core.OBSERVATION_ID_START + 60)
            self.assertEqual(obs.data["q"], q)
            self.assertEqual(obs.data["band"], band, q)      # not the sent 2
            self.assertEqual(obs.data["quality"], label, q)
        # out of range clamps rather than rejecting; unreadable q falls back to
        # the hand-picked band and records no q at all
        for raw, band in ((2500, 8), (-5, 1)):
            _r, _p, obs = _obs(NAV, "Daymar", t, "resource",
                               {"ore": "Gold", "band": "Unk", "q": raw},
                               nav_core.OBSERVATION_ID_START + 61)
            self.assertEqual(obs.data["band"], band, raw)
        for raw in (None, "", "xyz"):
            _r, _p, obs = _obs(NAV, "Daymar", t, "resource",
                               {"ore": "Gold", "band": 6, "q": raw},
                               nav_core.OBSERVATION_ID_START + 62)
            self.assertIsNone(obs.data["q"], raw)
            self.assertEqual(obs.data["band"], 6, raw)
        # and a record that never carried q at all still normalizes
        _r, _p, old = _obs(NAV, "Daymar", t, "resource", {"ore": "Gold", "band": 4},
                           nav_core.OBSERVATION_ID_START + 63)
        self.assertIsNone(old.data["q"])
        self.assertEqual(old.data["band"], 4)

    def test_wildlife_has_no_quality(self):
        t = time.time()
        _ref, _pos, obs = _obs(NAV, "Daymar", t, "wildlife", {"species": "Kopion"},
                               nav_core.OBSERVATION_ID_START + 5, biome="Desert")
        self.assertEqual(obs.category, "wildlife")
        self.assertEqual(obs.data, {"species": "Kopion"})
        self.assertNotIn("quality", obs.data)
        self.assertNotIn("band", obs.data)
        base = nav_core._observation_base(obs)
        self.assertEqual(base["kind"], "wildlife")
        self.assertEqual(base["name"], "Kopion")
        self.assertEqual(base["species"], "Kopion")

    def test_shard_id_flows_through_capture_and_serialization(self):
        t = time.time()
        _r, _p, obs = _obs(NAV, "Daymar", t, "resource", {"ore": "Gold", "band": 3},
                           nav_core.OBSERVATION_ID_START + 60,
                           shard_id="pub_use1b_12030094_130")
        self.assertEqual(obs.shard_id, "pub_use1b_12030094_130")
        # Survives the persistence round-trip and reaches the UI-facing dict.
        self.assertEqual(nav_core.observation_to_dict(obs)["shard_id"],
                         "pub_use1b_12030094_130")
        back = nav_core.observation_from_dict(nav_core.observation_to_dict(obs))
        self.assertEqual(back.shard_id, "pub_use1b_12030094_130")
        self.assertEqual(nav_core._observation_base(obs)["shard_id"],
                         "pub_use1b_12030094_130")
        # Legacy/untagged capture stays None (the "unknown shard" case).
        _r, _p, legacy = _obs(NAV, "Daymar", t, "resource", {"ore": "Gold", "band": 3},
                              nav_core.OBSERVATION_ID_START + 61)
        self.assertIsNone(legacy.shard_id)
        self.assertIsNone(nav_core._observation_base(legacy)["shard_id"])

    def test_dict_round_trip_both_categories(self):
        t = time.time()
        for i, (cat, data) in enumerate([("resource", {"ore": "Bexalite", "band": 5}),
                                         ("wildlife", {"species": "Marok"})]):
            _r, _p, obs = _obs(NAV, "Yela", t, cat, data, nav_core.OBSERVATION_ID_START + 10 + i)
            back = nav_core.observation_from_dict(nav_core.observation_to_dict(obs))
            self.assertEqual(back, obs)

    def test_categories_kept_separate_in_state(self):
        t = time.time()
        nav2 = load_data(DATA_DIR)
        ref, pos, r = _obs(nav2, "Yela", t, "resource", {"ore": "Gold", "band": 6}, 2000020)
        _r2, _p2, w = _obs(nav2, "Yela", t, "wildlife", {"species": "Kopion"}, 2000021)
        nav2.observations[r.id] = r
        nav2.observations[w.id] = w
        state = compute_state(nav2, pos, t)
        kinds = {o["kind"] for o in state["nearest_observations"]}
        ids = {o["id"] for o in state["nearest_observations"]}
        self.assertEqual(kinds, {"resource", "wildlife"})
        self.assertTrue({2000020, 2000021} <= ids)
        # observations never leak into the POI bucket
        self.assertFalse(ids & {p["id"] for p in state["nearest_pois"]})

    def test_observation_as_destination(self):
        t = time.time()
        nav2 = load_data(DATA_DIR)
        ref, pos, w = _obs(nav2, "Daymar", t, "wildlife", {"species": "Valakkar"}, 2000030)
        nav2.observations[w.id] = w
        away = (pos[0] + 5000.0, pos[1], pos[2])
        state = compute_state(nav2, away, t, destination_id=w.id,
                              prev_pos=(away[0] + 5000, away[1], away[2]), prev_t=t - 10)
        self.assertEqual(state["destination"]["kind"], "wildlife")
        self.assertEqual(state["destination"]["name"], "Valakkar")
        self.assertIsNotNone(state["destination"]["distance_m"])

    def test_search_filters_by_category(self):
        nav2 = load_data(DATA_DIR)
        t = time.time()
        _r, _p, r = _obs(nav2, "Daymar", t, "resource", {"ore": "Titanium", "band": 4}, 2000040)
        _r2, _p2, w = _obs(nav2, "Daymar", t, "wildlife", {"species": "Kopion"}, 2000041)
        nav2.observations.update({r.id: r, w.id: w})
        res = nav_core.search_observations(nav2, category="resource")
        self.assertTrue(all(o["kind"] == "resource" for o in res))
        wild = nav_core.search_observations(nav2, category="wildlife", type_value="Kopion")
        self.assertEqual([o["id"] for o in wild], [2000041])


    def test_legacy_flat_resource_record_preserves_fields(self):
        # Pre-generalization resource_nodes.json stored ore/band/quality at the
        # top level with no "data" key — these must survive a load.
        t = time.time()
        nav2 = load_data(DATA_DIR)
        ref = [p for p in nav2.pois.values()
               if p.system == "Stanton" and p.container_name == "Daymar"][0]
        pos = poi_global_m(nav2, ref, t)
        legacy = {
            "id": 2000099, "ore": "Taranite", "band": 6, "quality": "Good / High",
            "system": "Stanton", "container": "Daymar",
            "local_km": list(nav_core.global_to_local_km(nav2.container_of(ref), pos, t)),
            "global_m": None, "latitude": ref.latitude, "longitude": ref.longitude,
            "height_m": 100.0, "biome": "Desert", "note": "old",
            "owner_id": 2, "owner_handle": "Legacy", "observed_at": "2026-01-01T00:00:00+00:00",
            # NOTE: no "category", no "data"
        }
        nav_core.merge_observations(nav2, [legacy], "resource")
        obs = nav2.observations[2000099]
        self.assertEqual(obs.category, "resource")
        self.assertEqual(obs.data["ore"], "Taranite")   # not "Unknown"
        self.assertEqual(obs.data["band"], 6)            # not 1
        self.assertEqual(obs.data["quality"], "Good / High")
        self.assertEqual(obs.owner_handle, "Legacy")


    def test_merge_skips_bad_records_without_aborting(self):
        # One malformed/unknown-category record must not stop the rest loading.
        nav2 = load_data(DATA_DIR)
        t = time.time()
        _r, _p, good = _obs(nav2, "Daymar", t, "resource", {"ore": "Gold", "band": 5}, 2000200)
        good_d = nav_core.observation_to_dict(good)
        bad_category = {"id": 2000201, "category": "made_up", "data": {}}
        bad_missing_id = {"category": "resource", "data": {"ore": "X", "band": 1}}
        nav_core.merge_observations(nav2, [bad_category, good_d, bad_missing_id])
        self.assertIn(2000200, nav2.observations)          # good one loaded
        self.assertNotIn(2000201, nav2.observations)        # unknown category skipped
        # custom POIs likewise tolerate a junk record
        before = len(nav2.pois)
        nav_core.merge_custom_pois(nav2, [{"not": "a poi"}])
        self.assertEqual(len(nav2.pois), before)

    def test_observation_base_data_cannot_clobber_canonical_fields(self):
        # A data dict carrying a reserved key must not override the real field.
        t = time.time()
        nav2 = load_data(DATA_DIR)
        _r, _p, obs = _obs(nav2, "Daymar", t, "wildlife", {"species": "Kopion"}, 2000210)
        obs.data["container"] = "EVIL"      # hostile/legacy data key
        obs.data["kind"] = "poi"
        base = nav_core._observation_base(obs)
        self.assertEqual(base["kind"], "wildlife")          # canonical wins
        self.assertEqual(base["container"], "Daymar")


class NearestQtTests(unittest.TestCase):
    def test_only_qtmarker_1_counts(self):
        # QTMarker is 1 / -1 / 0 / null; only 1 is a real jump marker.
        raw = [
            {"item_id": 1, "PoiName": "Active", "System": "Stanton", "Planet": "Daymar",
             "Type": "Outpost", "XCoord": 1, "YCoord": 2, "ZCoord": 3, "QTMarker": 1},
            {"item_id": 2, "PoiName": "Minus", "System": "Stanton", "Planet": "Daymar",
             "Type": "Outpost", "XCoord": 1, "YCoord": 2, "ZCoord": 3, "QTMarker": -1},
            {"item_id": 3, "PoiName": "Null", "System": "Stanton", "Planet": "Daymar",
             "Type": "Outpost", "XCoord": 1, "YCoord": 2, "ZCoord": 3, "QTMarker": None},
            {"item_id": 4, "PoiName": "Zero", "System": "Stanton", "Planet": "Daymar",
             "Type": "Outpost", "XCoord": 1, "YCoord": 2, "ZCoord": 3, "QTMarker": 0},
        ]
        nav2 = nav_core.parse_data([], raw)
        self.assertTrue(nav2.pois[1].qt_marker)
        for i in (2, 3, 4):
            self.assertFalse(nav2.pois[i].qt_marker, f"item {i} QTMarker should not count")

    def test_landing_zone_type_counts_but_only_exact(self):
        # Type == "Landing Zone" (exact) is a QT marker even if QTMarker isn't 1
        # (e.g. Area18). "Landing Zone3" / "Landing Zone 3" must NOT match.
        def poi(i, t, qt):
            return {"item_id": i, "PoiName": f"p{i}", "System": "Stanton", "Planet": "X",
                    "Type": t, "XCoord": 0, "YCoord": 0, "ZCoord": 0, "QTMarker": qt}
        nav2 = nav_core.parse_data([], [
            poi(1, "Landing Zone", 0),       # Area18 case -> marker
            poi(2, "Landing Zone3", 0),      # near-miss -> NOT a marker
            poi(3, "Landing Zone 3", 0),     # near-miss -> NOT a marker
            poi(4, "  Landing Zone  ", 0),   # whitespace only -> marker
            poi(5, "Outpost", 1),            # QTMarker path still works
        ])
        self.assertTrue(nav2.pois[1].qt_marker)
        self.assertFalse(nav2.pois[2].qt_marker)
        self.assertFalse(nav2.pois[3].qt_marker)
        self.assertTrue(nav2.pois[4].qt_marker)
        self.assertTrue(nav2.pois[5].qt_marker)

    def test_qt_marker_poi_is_its_own_nearest(self):
        nav2 = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav2)
        kudre = next(p for p in nav2.pois.values()
                     if p.container_name == "Daymar" and p.name == "Kudre Ore")
        self.assertTrue(kudre.qt_marker)
        self.assertEqual(kudre.nearest_qt, "Kudre Ore")

    def test_non_qt_poi_gets_a_same_body_marker(self):
        nav2 = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav2)
        # a Daymar POI that is NOT itself a QT marker
        p = next(p for p in nav2.pois.values()
                 if p.container_name == "Daymar" and not p.qt_marker and p.local_km)
        self.assertIsNotNone(p.nearest_qt)
        # the assigned marker is a real QT marker on the same body
        target = next(q for q in nav2.pois.values()
                      if q.container_name == "Daymar" and q.name == p.nearest_qt)
        self.assertTrue(target.qt_marker)

    def test_observation_gets_nearest_qt(self):
        nav2 = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav2)            # build the index first
        t = time.time()
        ref = next(p for p in nav2.pois.values()
                   if p.container_name == "Daymar" and p.name == "Kudre Ore")
        pos = poi_global_m(nav2, ref, t)
        obs = nav_core.observation_from_position(nav2, pos, t, "resource",
                                                 {"ore": "Gold", "band": 4}, 2000300)
        # captured right at Kudre Ore (a QT marker) -> that's the nearest, ~0 m
        self.assertEqual(obs.nearest_qt, "Kudre Ore")
        self.assertLess(obs.nearest_qt_dist_m, 1.0)
        self.assertEqual(nav_core._observation_base(obs)["nearest_qt"], "Kudre Ore")

    def test_nearest_qt_distance(self):
        nav2 = load_data(DATA_DIR)
        nav_core.assign_qt_markers(nav2)
        # a QT marker itself: distance 0
        kudre = next(p for p in nav2.pois.values()
                     if p.container_name == "Daymar" and p.name == "Kudre Ore")
        self.assertEqual(kudre.nearest_qt_dist_m, 0.0)
        # a non-QT Daymar POI: positive distance in meters, and it equals the
        # local-frame distance to the assigned marker.
        p = next(p for p in nav2.pois.values()
                 if p.container_name == "Daymar" and not p.qt_marker and p.local_km)
        marker = next(q for q in nav2.pois.values()
                      if q.container_name == "Daymar" and q.name == p.nearest_qt)
        self.assertGreater(p.nearest_qt_dist_m, 0.0)
        expected_m = nav_core.dist3(p.local_km, marker.local_km) * 1000.0
        self.assertAlmostEqual(p.nearest_qt_dist_m, expected_m, places=3)


class BreadcrumbHelperTests(unittest.TestCase):
    def test_surface_distance_matches_great_circle(self):
        # 1 degree of latitude on a 1000 km radius body
        d = nav_core.surface_distance_m(0, 0, 1, 0, 1_000_000)
        self.assertAlmostEqual(d, math.radians(1) * 1_000_000, places=3)
        # zero move -> ~zero distance (well under the 250 m gate; acos rounding
        # leaves a sub-meter residue, never exactly 0.0)
        self.assertLess(nav_core.surface_distance_m(10, 20, 10, 20, 1_000_000), 1.0)


class DestinationFixTests(unittest.TestCase):
    """Regressions for the code-review fixes to compute_state's destination."""

    def test_same_named_container_other_system_is_not_same_container(self):
        # Build a synthetic cross-system name collision: a container named
        # "Daymar" in a fake system, with a POI on it.
        nav2 = load_data(DATA_DIR)
        stanton_daymar = nav2.containers[("Stanton", "Daymar")]
        fake = nav_core.Container(
            name="Daymar", system="FakeSys", type="Planet", internal_name="x",
            pos=(5e11, 0, 0), body_radius=stanton_daymar.body_radius,
            om_radius=stanton_daymar.om_radius, grid_radius=stanton_daymar.grid_radius,
            rotation_speed=0, rotation_adjustment=0,
        )
        nav2.containers[("FakeSys", "Daymar")] = fake
        far_poi = nav_core.Poi(
            id=999001, name="Far", system="FakeSys", container_name="Daymar",
            type="Outpost", local_km=(fake.body_radius / 1000.0, 0, 0), global_m=None,
            latitude=0.0, longitude=0.0, height_m=0.0, qt_marker=False, custom=True,
        )
        nav2.pois[far_poi.id] = far_poi

        t = time.time()
        # Stand on Stanton's Daymar; destination is the FakeSys 'Daymar' POI.
        here = [p for p in nav2.pois.values()
                if p.system == "Stanton" and p.container_name == "Daymar"][0]
        pos = poi_global_m(nav2, here, t)
        state = compute_state(nav2, pos, t, destination_id=far_poi.id)
        # Names match but systems differ -> must NOT be treated as same container.
        self.assertFalse(state["destination"]["same_container"])
        self.assertIsNone(state["destination"]["bearing_deg"])

    def test_destination_summarizer_matches_resolved_entity(self):
        # If an id somehow exists in BOTH pois and observations, the summarizer
        # must follow the resolved entity (pois wins) and not crash.
        nav2 = load_data(DATA_DIR)
        t = time.time()
        ref = [p for p in nav2.pois.values()
               if p.system == "Stanton" and p.container_name == "Daymar"][0]
        pos = poi_global_m(nav2, ref, t)
        shared_id = 1234567
        poi = nav_core.custom_poi_from_position(nav2, pos, t, "Dup", "Stash", shared_id)
        obs = nav_core.observation_from_position(nav2, pos, t, "resource", {"ore": "Gold", "band": 3}, shared_id)
        nav2.pois[shared_id] = poi
        nav2.observations[shared_id] = obs
        state = compute_state(nav2, pos, t, destination_id=shared_id)
        # pois.get wins -> summarized as a POI, no AttributeError
        self.assertEqual(state["destination"]["kind"], "poi")
        self.assertEqual(state["destination"]["name"], "Dup")

    def test_eta_zero_surface_distance_does_not_fall_back_to_3d(self):
        nav2 = load_data(DATA_DIR)
        t = time.time()
        ref = [p for p in nav2.pois.values()
               if p.system == "Stanton" and p.container_name == "Daymar"][0]
        cont = nav2.container_of(ref)
        # Same lat/lon as ref but +0.5 km altitude: scale the LOCAL radial vector
        # so direction (hence lat/lon) is unchanged, then convert back to global.
        lk = ref.local_km
        r = math.sqrt(sum(c * c for c in lk))
        higher_local = tuple(c * (r + 0.5) / r for c in lk)
        higher = nav_core.local_km_to_global(cont, higher_local, t)
        prev = (higher[0] + 5000.0, higher[1], higher[2])  # 5 km away, dt 5s -> moving
        state = compute_state(nav2, higher, t, destination_id=ref.id,
                              prev_pos=prev, prev_t=t - 5)
        d = state["destination"]
        # surface distance is ~0 (same lat/lon); ETA must be ~0, not derived
        # from the nonzero 3D altitude difference.
        self.assertTrue(d["same_container"])
        self.assertLess(d["surface_distance_m"], 50.0)
        self.assertLess(d["eta_s"], 1.0)


class SearchTests(unittest.TestCase):
    def test_search_by_name(self):
        results = search_pois(NAV, query="sand cave", system="Stanton")
        self.assertTrue(results)
        self.assertTrue(all("sand cave" in r["name"].lower() for r in results))

    def test_container_filter(self):
        results = search_pois(NAV, container="Daymar", limit=1000)
        self.assertTrue(results)
        self.assertTrue(all(r["container"] == "Daymar" for r in results))


class PoiOverrideTests(unittest.TestCase):
    """Admin quality-control overrides: flag bad + force QT, keyed by name-key
    so they survive re-imports (nav_core.apply_poi_overrides)."""

    def _space(self, pid, name, qt, gx):
        return nav_core.Poi(
            id=pid, name=name, system="Stanton", container_name=None,
            type="Station", local_km=None, global_m=(gx, 0.0, 0.0),
            latitude=None, longitude=None, height_m=None, qt_marker=qt)

    def _nav(self):
        nav = nav_core.NavData()
        nav.pois[10] = self._space(10, "Port Olisar", True, 1e6)
        nav.pois[11] = self._space(11, "Grim HEX", False, 2e6)
        # sibling of #10 with the same order-insensitive name-key (collision case)
        nav.pois[12] = self._space(12, "Olisar Port", True, 3e6)
        return nav

    def _ov(self, poi, bad=False, qt=None):
        return {"key": nav_core.poi_override_key(poi), "bad": bad, "qt_override": qt}

    def test_key_is_order_insensitive(self):
        nav = self._nav()
        self.assertEqual(nav_core.poi_override_key(nav.pois[10]),
                         nav_core.poi_override_key(nav.pois[12]))

    def test_bad_excludes_from_routing_and_search(self):
        nav = self._nav()
        nav_core.apply_poi_overrides(nav, [self._ov(nav.pois[10], bad=True)])
        nav_core.assign_qt_markers(nav)
        # Both siblings sharing the key are disabled (collision applies to all).
        self.assertFalse(nav_core.poi_active(nav.pois[10]))
        self.assertFalse(nav_core.poi_active(nav.pois[12]))
        self.assertNotIn(nav.pois[10], nav.qt_markers)
        self.assertNotIn(nav.pois[12], nav.qt_markers)
        names = [r["name"] for r in search_pois(nav, query="olisar")]
        self.assertEqual(names, [])

    def test_qt_force_on_and_off(self):
        nav = self._nav()
        # Force the non-marker on, force a marker off.
        nav_core.apply_poi_overrides(nav, [
            self._ov(nav.pois[11], qt=1),
            self._ov(nav.pois[10], qt=0),
        ])
        nav_core.assign_qt_markers(nav)
        self.assertTrue(nav.pois[11].qt_marker)
        self.assertIn(nav.pois[11], nav.qt_markers)
        self.assertFalse(nav.pois[10].qt_marker)
        self.assertNotIn(nav.pois[10], nav.qt_markers)

    def test_clear_restores_imported_qt(self):
        nav = self._nav()
        nav_core.apply_poi_overrides(nav, [self._ov(nav.pois[10], qt=0)])
        self.assertFalse(nav.pois[10].qt_marker)
        # Removing the override reverts to the imported value with no reload.
        nav_core.apply_poi_overrides(nav, [])
        self.assertTrue(nav.pois[10].qt_marker)
        self.assertTrue(nav_core.poi_active(nav.pois[10]))

    def test_survives_reimport(self):
        # A fresh import builds new Poi objects; overrides re-apply by key.
        overrides = [self._ov(self._space(10, "Port Olisar", True, 1e6), bad=True)]
        fresh = self._nav()
        nav_core.apply_poi_overrides(fresh, overrides)
        nav_core.assign_qt_markers(fresh)
        self.assertFalse(nav_core.poi_active(fresh.pois[10]))

    def test_compute_state_nulls_bad_destination(self):
        t = time.time()
        pois = surface_pois("Daymar")
        here, dest = pois[0], pois[1]
        pos = poi_global_m(NAV, here, t)
        # Baseline: destination resolves normally.
        base = compute_state(NAV, pos, t, destination_id=dest.id)
        self.assertIsNotNone(base["destination"])
        try:
            dest.disabled = True
            state = compute_state(NAV, pos, t, destination_id=dest.id)
            self.assertIsNone(state["destination"])
        finally:
            dest.disabled = False


class ResourceStatsTests(unittest.TestCase):
    R = 295_000.0

    def _body_nav(self):
        nav = nav_core.NavData()
        nav.containers[("Stanton", "Yela")] = nav_core.Container(
            name="Yela", system="Stanton", type="Moon", internal_name="",
            pos=(0, 0, 0), body_radius=self.R, om_radius=0, grid_radius=0,
            rotation_speed=0, rotation_adjustment=0,
        )
        self._oid = nav_core.OBSERVATION_ID_START
        return nav

    def _add(self, nav, lat, lon, ore, body="Yela", band=None):
        nav.observations[self._oid] = nav_core.Observation(
            id=self._oid, category="resource", system="Stanton",
            container_name=body, local_km=None, global_m=None,
            latitude=lat, longitude=lon, height_m=0.0, biome=None, note=None,
            owner_id=None, owner_handle=None, observed_at="2026-01-01",
            data={"ore": ore, "band": band},
        )
        self._oid += 1

    def test_grid_cell_center_round_trips(self):
        for lat, lon in [(0, 0), (45, 90), (-60, -150), (88, 179), (-88, -179)]:
            i, j = nav_core.grid_cell(lat, lon, self.R)
            clat, clon = nav_core.grid_cell_center(i, j, self.R)
            self.assertEqual((i, j), nav_core.grid_cell(clat, clon, self.R))

    def test_equal_area_cells(self):
        # Equal-area: a cell near the pole and one at the equator cover ~same m².
        # Cell count is uniform in (lon, sin lat), so this is structural — assert
        # the dims are the documented equal-area dimensions.
        n_lon, n_lat = nav_core.grid_dims(self.R)
        self.assertEqual(n_lon, round(2 * math.pi * self.R / nav_core.RESOURCE_CELL_M))
        self.assertEqual(n_lat, round(2 * self.R / nav_core.RESOURCE_CELL_M))

    def test_forecast_none_without_data(self):
        nav = self._body_nav()
        self.assertIsNone(nav_core.resource_forecast(nav, "Stanton", "Yela", 0, 0, self.R))

    def test_local_cluster_sharpens_above_base_rate(self):
        nav = self._body_nav()
        for _ in range(15):
            self._add(nav, 10.0, 20.0, "Quantanium")
        for _ in range(3):
            self._add(nav, 10.02, 20.02, "Bexalite")
        for _ in range(6):                      # far cluster, pulls the base rate down
            self._add(nav, -40.0, 100.0, "Bexalite")
        base, base_n = nav_core.body_base_rate(nav, "Stanton", "Yela")
        self.assertEqual(base_n, 24)
        fc = nav_core.resource_forecast(nav, "Stanton", "Yela", 10.0, 20.0, self.R)
        top = fc["ranked"][0]
        self.assertEqual(top["ore"], "Quantanium")
        self.assertEqual(fc["n_local"], 18)     # the far cluster is out of the neighborhood
        # Local evidence pushes Quantanium above its body-wide share.
        self.assertGreater(top["p"], base["Quantanium"])

    def test_empty_neighborhood_falls_back_to_base_rate(self):
        nav = self._body_nav()
        for _ in range(10):
            self._add(nav, 10.0, 20.0, "Quantanium")
        fc = nav_core.resource_forecast(nav, "Stanton", "Yela", -70.0, -120.0, self.R)
        self.assertEqual(fc["n_local"], 0)
        self.assertAlmostEqual(fc["ranked"][0]["p"], 1.0, places=6)   # only ore seen on body

    def _zone(self, name, lat, lon, radius_m=50_000.0, **kw):
        return {"id": abs(hash(name)) % 10_000, "name": name, "system": "Stanton",
                "body": "Yela", "center_lat": lat, "center_lon": lon,
                "radius_m": radius_m, "closed": 0, **kw}

    def test_survey_area_scopes_the_forecast_prior(self):
        """Two areas a moon apart must not forecast each other's ore.

        The 2026-09-20 field report: scan area A, fly to area B on the far side,
        and B still ranked A's ore first, because the prior was the whole body.
        """
        nav = self._body_nav()
        for _ in range(5):
            self._add(nav, 45.0, 10.0, "Quantanium")      # area A, far away
        for _ in range(2):
            self._add(nav, -45.0, -170.0, "Hadanite")     # area B, underfoot
        a = self._zone("Area A", 45.0, 10.0)
        b = self._zone("Area B", -45.0, -170.0)

        # Body-wide prior (no zone) = the old behaviour: the 5 distant marks
        # outvote the 2 under your feet.
        bare = nav_core.resource_forecast(nav, "Stanton", "Yela", -45.0, -170.0, self.R)
        self.assertEqual(bare["ranked"][0]["ore"], "Quantanium")
        self.assertEqual(bare["scope"], {"kind": "body", "name": "Yela", "n": 7})

        zone = nav_core.forecast_zone_at([a, b], "Stanton", "Yela", -45.0, -170.0,
                                         self.R, 0.0)
        self.assertEqual(zone["name"], "Area B")
        fc = nav_core.resource_forecast(nav, "Stanton", "Yela", -45.0, -170.0,
                                        self.R, zone=zone)
        self.assertEqual([r["ore"] for r in fc["ranked"]], ["Hadanite"])
        self.assertEqual(fc["scope"], {"kind": "zone", "name": "Area B", "n": 2})
        self.assertEqual(fc["n_body"], 7)          # body count still reported
        self.assertEqual(fc["n_local"], 2)

    def test_empty_or_absent_area_keeps_the_body_prior(self):
        nav = self._body_nav()
        for _ in range(4):
            self._add(nav, 45.0, 10.0, "Quantanium")
        # A zone claimed on untouched ground has nothing to say yet, so the
        # body still supplies the prior rather than the forecast going blank.
        fresh = self._zone("Just Claimed", -10.0, 60.0)
        fc = nav_core.resource_forecast(nav, "Stanton", "Yela", -10.0, 60.0,
                                        self.R, zone=fresh)
        self.assertEqual(fc["scope"]["kind"], "body")
        self.assertEqual(fc["ranked"][0]["ore"], "Quantanium")

    def test_zone_biomes_rank_the_areas_own_biomes_across_lanes(self):
        nav = self._body_nav()
        area = self._zone("Area B", -45.0, -170.0)

        def mark(lat, lon, biome, cat="resource"):
            self._add(nav, lat, lon, "Hadanite")
            o = nav.observations[self._oid - 1]
            o.biome = biome
            if cat != "resource":
                o.category, o.data = cat, {"species": "Kopion"}

        mark(-45.0, -170.0, "Tundra")
        mark(-45.01, -170.0, "Tundra", cat="wildlife")   # every lane counts
        mark(-45.0, -170.01, "Ice Caves")
        mark(-45.0, -170.02, None)                       # no biome: ignored
        for _ in range(5):
            mark(45.0, 10.0, "Desert")                   # outside the area
        hint = nav_core.zone_biomes(nav, "Stanton", "Yela", self.R, area)
        self.assertEqual(hint["zone"], "Area B")
        self.assertEqual(hint["ranked"], [{"biome": "Tundra", "n": 2},
                                          {"biome": "Ice Caves", "n": 1}])
        self.assertEqual(hint["n"], 3)
        # Outside any area there is no hint — never a body-wide favourite.
        self.assertIsNone(nav_core.zone_biomes(nav, "Stanton", "Yela", self.R, None))
        empty = self._zone("Just Claimed", -10.0, 60.0)
        self.assertIsNone(nav_core.zone_biomes(nav, "Stanton", "Yela", self.R, empty))

    def test_forecast_zone_picks_the_smallest_and_skips_archived(self):
        big = self._zone("Whole Ridge", 10.0, 20.0, radius_m=50_000.0)
        small = self._zone("The Outcrop", 10.0, 20.0, radius_m=5_000.0)
        closed = self._zone("Old Survey", 10.0, 20.0, radius_m=1_000.0, closed=1)
        pick = nav_core.forecast_zone_at([big, small, closed], "Stanton", "Yela",
                                         10.0, 20.0, self.R, 0.0)
        self.assertEqual(pick["name"], "The Outcrop")   # most specific claim wins
        # From orbit you are in no area at all (SURFACE_ZONE_MAX_HEIGHT_M).
        self.assertIsNone(nav_core.forecast_zone_at(
            [big, small], "Stanton", "Yela", 10.0, 20.0, self.R,
            nav_core.SURFACE_ZONE_MAX_HEIGHT_M + 1))
        # Another body's zone never applies, whatever the coordinates.
        elsewhere = {**big, "body": "Daymar"}
        self.assertIsNone(nav_core.forecast_zone_at(
            [elsewhere], "Stanton", "Yela", 10.0, 20.0, self.R, 0.0))

    def test_cells_only_for_visited_areas(self):
        nav = self._body_nav()
        for _ in range(4):
            self._add(nav, 10.0, 20.0, "Quantanium")
        self._add(nav, -40.0, 100.0, "Bexalite")
        cells = nav_core.resource_cells(nav, "Stanton", "Yela", self.R)
        self.assertEqual(len(cells), 2)
        comp_sums = [round(sum(c["comp"].values()), 6) for c in cells]
        self.assertTrue(all(s == 1.0 for s in comp_sums))   # each cell is a distribution
        self.assertEqual({c["top"] for c in cells}, {"Quantanium", "Bexalite"})

    def test_local_km_latlon_round_trips(self):
        for lat, lon in [(0, 0), (30, -45), (-72, 120)]:
            x, y, z = nav_core.local_km_from_latlon(lat, lon, self.R)
            blat, blon, _ = nav_core.latlon_from_local((x, y, z))
            self.assertAlmostEqual(blat, lat, places=4)
            self.assertAlmostEqual(blon, lon, places=4)

    def test_ore_names_listed(self):
        nav = self._body_nav()
        self._add(nav, 0, 0, "Quantanium")
        self._add(nav, 1, 1, "Bexalite")
        self.assertEqual(nav_core.resource_ore_names(nav), ["Bexalite", "Quantanium"])

    def test_hotspots_rank_by_confidence_not_raw_rate(self):
        # 8/10 (well sampled) should outrank 3/3 (lucky), despite the lower rate.
        nav = self._body_nav()
        nav.containers[("Stanton", "Daymar")] = nav_core.Container(
            name="Daymar", system="Stanton", type="Moon", internal_name="",
            pos=(1e9, 0, 0), body_radius=self.R, om_radius=0, grid_radius=0,
            rotation_speed=0, rotation_adjustment=0,
        )
        for _ in range(8):
            self._add(nav, 10, 20, "Quantanium", body="Daymar", band=7)
        for _ in range(2):
            self._add(nav, 10, 20, "Bexalite", body="Daymar")
        for _ in range(3):
            self._add(nav, -30, 80, "Quantanium", body="Yela", band=4)
        hs = nav_core.resource_hotspots(nav, "Quantanium")
        self.assertEqual(hs[0]["body"], "Daymar")     # 8/10 beats 3/3
        self.assertEqual(hs[1]["body"], "Yela")
        self.assertAlmostEqual(hs[0]["p"], 0.8)
        self.assertEqual(hs[0]["avg_band"], 7.0)
        self.assertGreater(hs[0]["score"], hs[1]["score"])

    def test_moon_two_hop_travel_from_outside_its_system(self):
        nav = nav_core.NavData()

        def cont(name, internal, pos):
            return nav_core.Container(
                name=name, system="Stanton", type="Planet", internal_name=internal,
                pos=pos, body_radius=200_000, om_radius=0, grid_radius=0,
                rotation_speed=0, rotation_adjustment=0,
            )
        nav.containers[("Stanton", "Crusader")] = cont("Crusader", "Stanton2", (0, 0, 0))
        nav.containers[("Stanton", "Daymar")] = cont("Daymar", "Stanton2b", (1e6, 0, 0))
        nav.containers[("Stanton", "ArcCorp")] = cont("ArcCorp", "Stanton3", (5e10, 0, 0))
        nav.containers[("Stanton", "Wala")] = cont("Wala", "Stanton3b", (5e10 + 1e6, 0, 0))
        self.assertEqual(nav_core.parent_planet(nav, nav.containers[("Stanton", "Daymar")]).name, "Crusader")

        self._oid = nav_core.OBSERVATION_ID_START
        for _ in range(4):
            self._add(nav, 10, 20, "Quantanium", body="Daymar", band=7)

        # From ArcCorp's neighborhood you can't jump straight to Daymar (a
        # Crusader moon) — it routes via Crusader and costs more.
        far = nav_core.resource_hotspots(nav, "Quantanium", from_pos=(5e10, 0, 0), sort="near")[0]
        self.assertEqual(far["via"], "Crusader")
        # Standing at Crusader, the jump is direct.
        near = nav_core.resource_hotspots(nav, "Quantanium", from_pos=(0, 0, 0), sort="near")[0]
        self.assertIsNone(near["via"])
        self.assertGreater(far["travel_m"], near["travel_m"])

    def test_hotspot_carries_nearest_qt_marker(self):
        nav = self._body_nav()
        # a jumpable QT marker on the body, near the ore cluster
        nav.pois[1] = nav_core.Poi(
            id=1, name="Yela OM-1", system="Stanton", container_name="Yela",
            type="Outpost", local_km=nav_core.local_km_from_latlon(10, 20, self.R),
            global_m=None, latitude=10, longitude=20, height_m=None, qt_marker=True,
        )
        nav_core.index_qt_markers(nav)
        for _ in range(4):
            self._add(nav, 10, 20, "Quantanium")
        hs = nav_core.resource_hotspots(nav, "Quantanium")
        self.assertEqual(hs[0]["nearest_qt"], "Yela OM-1")
        self.assertIsNotNone(hs[0]["nearest_qt_dist_m"])


def _line_nav(coords):
    """A toy system of directly-QT-able space POIs at the given xyz coords, so
    travel_cost reduces to straight-line distance (no via-hops, no gates)."""
    nav = nav_core.NavData()
    nav.systems = ["Test"]
    for i, (x, y, z) in enumerate(coords):
        nav.pois[i] = nav_core.Poi(
            id=i, name=f"P{i}", system="Test", container_name=None,
            type="Orbital Station", local_km=None, global_m=(float(x), float(y), float(z)),
            latitude=None, longitude=None, height_m=None, qt_marker=True,
        )
    nav_core.index_qt_markers(nav)
    return nav


class TravelCostTests(unittest.TestCase):
    def test_intra_system_straight_line(self):
        nav = _line_nav([(0, 0, 0), (10, 0, 0)])
        leg = nav_core.travel_cost(nav, nav.pois[0], nav.pois[1])
        self.assertFalse(leg["cross_system"])
        self.assertAlmostEqual(leg["distance_m"], 10.0)
        self.assertEqual(leg["qt_marker"], "P1")

    def test_moon_two_hop_via_parent(self):
        # A surface POI on a moon, reached from far away, routes via its planet.
        port = next(p for p in NAV.pois.values()
                    if p.name == "Port Tressler" and p.system == "Stanton")
        daymar = next(p for p in NAV.pois.values()
                      if p.system == "Stanton" and p.container_name == "Daymar")
        leg = nav_core.travel_cost(NAV, port, daymar)
        self.assertEqual(leg["via"], "Crusader")
        self.assertFalse(leg["cross_system"])

    def test_system_path_takes_the_direct_lane(self):
        self.assertEqual(nav_core.system_path("Stanton", "Pyro"), ["Stanton", "Pyro"])
        self.assertEqual(nav_core.system_path("Stanton", "Nyx"), ["Stanton", "Nyx"])
        self.assertEqual(nav_core.system_path("Nyx", "Stanton"), ["Nyx", "Stanton"])
        self.assertEqual(nav_core.system_path("Stanton", "Stanton"), ["Stanton"])

    def test_cross_system_leg(self):
        area = next(p for p in NAV.pois.values()
                    if p.name == "Area18" and p.system == "Stanton")
        orb = next(p for p in NAV.pois.values()
                   if p.name == "Orbituary" and p.system == "Pyro")
        leg = nav_core.travel_cost(NAV, area, orb)
        self.assertTrue(leg["cross_system"])
        self.assertEqual(leg["via_gate"], ["Stanton", "Pyro"])
        self.assertGreater(leg["distance_m"], 0)


class PlanRouteTests(unittest.TestCase):
    def _coords(self):
        return [(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)]

    def test_empty_is_trivially_feasible(self):
        res = nav_core.plan_route(_line_nav(self._coords()), [], usable_scu=100)
        self.assertTrue(res["summary"]["feasible"])
        self.assertEqual(res["stops"], [])

    def test_merges_shared_pickup_into_one_stop(self):
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 2},
                {"id": "B", "commodity": "y", "scu": 10, "from_id": 0, "to_id": 3}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertEqual(res["summary"]["num_stops"], 3)       # P0 not duplicated
        self.assertEqual(res["stops"][0]["stop_id"], 0)
        self.assertEqual(len(res["stops"][0]["pickups"]), 2)

    def test_precedence_pickup_before_dropoff(self):
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 3, "to_id": 0},
                {"id": "B", "commodity": "y", "scu": 10, "from_id": 1, "to_id": 2}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        pos = {s["stop_id"]: i for i, s in enumerate(res["stops"])}
        for p in pkgs:
            self.assertLess(pos[p["from_id"]], pos[p["to_id"]])

    def test_chooses_shorter_tour(self):
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 1},
                {"id": "B", "commodity": "y", "scu": 10, "from_id": 0, "to_id": 3}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertEqual([s["stop_id"] for s in res["stops"]], [0, 1, 3])
        self.assertAlmostEqual(res["summary"]["total_distance_m"], 30.0)

    def test_capacity_infeasible_reports_min_capacity(self):
        nav = _line_nav(self._coords())
        # both load at the same stop -> 200 SCU aboard simultaneously, unavoidable
        pkgs = [{"id": "A", "commodity": "x", "scu": 100, "from_id": 0, "to_id": 1},
                {"id": "B", "commodity": "y", "scu": 100, "from_id": 0, "to_id": 1}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=150, start_id=0)
        self.assertFalse(res["summary"]["feasible"])
        self.assertEqual(res["summary"]["min_capacity_scu"], 200)
        self.assertEqual(res["stops"], [])
        ok = nav_core.plan_route(nav, pkgs, usable_scu=200, start_id=0)
        self.assertTrue(ok["summary"]["feasible"])
        self.assertEqual(ok["summary"]["peak_load_scu"], 200)

    def test_running_onboard_load(self):
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 40, "from_id": 0, "to_id": 2}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        by_id = {s["stop_id"]: s for s in res["stops"]}
        self.assertEqual(by_id[0]["onboard_scu"], 40.0)
        self.assertEqual(by_id[2]["onboard_scu"], 0.0)

    def test_unknown_poi_raises(self):
        nav = _line_nav(self._coords())
        with self.assertRaises(ValueError):
            nav_core.plan_route(nav, [{"scu": 1, "from_id": 0, "to_id": 999}],
                                usable_scu=100)

    def test_cross_system_plan(self):
        area = next(p for p in NAV.pois.values()
                    if p.name == "Area18" and p.system == "Stanton")
        orb = next(p for p in NAV.pois.values()
                   if p.name == "Orbituary" and p.system == "Pyro")
        pkgs = [{"id": "A", "commodity": "Gold", "scu": 50,
                 "from_id": area.id, "to_id": orb.id}]
        res = nav_core.plan_route(NAV, pkgs, usable_scu=696, start_id=area.id)
        self.assertTrue(res["summary"]["feasible"])
        self.assertEqual(res["summary"]["num_stops"], 2)
        self.assertTrue(res["stops"][1]["leg"]["cross_system"])


class JumpGateRoutingTests(unittest.TestCase):
    """Cross-system legs: gates resolve by name on both sides (Pyro's only
    from the wiki feed), a gate costs TIME, and an unknown side is never free.
    Regression: with Pyro's side costed at zero, a Pyro->Stanton->Pyro round
    trip undercut a Pyro->Pyro hop and 129/200 random 3x3 Stanton->Pyro cargo
    bundles crossed the gate more than once."""

    @classmethod
    def setUpClass(cls):
        cls.nav = load_data(DATA_DIR)
        locs = json.loads((DATA_DIR / "locations.json").read_text())["locations"]
        nav_core.build_gate_registry(cls.nav, locs)

    def _poi(self, name, system):
        return next(p for p in self.nav.pois.values()
                    if p.name == name and p.system == system)

    def test_every_gate_side_resolves(self):
        for (a, b) in nav_core.GATE_NAMES:
            g = self.nav.gates.get((a, b))
            self.assertIsNotNone(g, (a, b))
            self.assertEqual(g.system, a)
        # Pyro's side is a wiki stand-in, not a POI the org listed.
        pyro = self.nav.gates[("Pyro", "Stanton")]
        self.assertNotIn(pyro, self.nav.pois.values())

    def test_gate_is_time_not_distance(self):
        leg = nav_core.travel_cost(self.nav, self._poi("Area18", "Stanton"),
                                   self._poi("Orbituary", "Pyro"))
        self.assertFalse(leg["partial"])
        self.assertEqual(leg["gate_s"], nav_core.GATE_TRAVERSAL_S)
        self.assertAlmostEqual(nav_core.leg_eta_s(leg),
                               nav_core._leg_time_s(leg["distance_m"])
                               + nav_core.GATE_TRAVERSAL_S)

    def test_stanton_nyx_is_a_direct_lane(self):
        area = self._poi("Area18", "Stanton")
        nyx = next(p for p in self.nav.pois.values() if p.system == "Nyx")
        for a, b in ((area, nyx), (nyx, area)):
            leg = nav_core.travel_cost(self.nav, a, b)
            self.assertEqual(leg["via_gate"], [a.system, b.system])
            self.assertEqual(leg["gate_s"], nav_core.GATE_TRAVERSAL_S)
            self.assertFalse(leg["partial"])

    def test_transit_system_is_crossed_gate_to_gate(self):
        # No transit exists in today's network (every pair is direct), so
        # take the Stanton<->Nyx lane away and check a route through Pyro.
        from unittest import mock
        area = self._poi("Area18", "Stanton")
        nyx = next(p for p in self.nav.pois.values() if p.system == "Nyx")
        links = {"Stanton": ["Pyro"], "Pyro": ["Stanton", "Nyx"], "Nyx": ["Pyro"]}
        with mock.patch.dict(nav_core.GATE_LINKS, links, clear=True):
            leg = nav_core.travel_cost(self.nav, area, nyx)
        self.assertEqual(leg["via_gate"], ["Stanton", "Pyro", "Nyx"])
        self.assertEqual(leg["gate_s"], 2 * nav_core.GATE_TRAVERSAL_S)
        p_in = nav_core.entity_global_m(self.nav, self.nav.gates[("Pyro", "Stanton")], 0)
        p_out = nav_core.entity_global_m(self.nav, self.nav.gates[("Pyro", "Nyx")], 0)
        self.assertGreater(leg["distance_m"], nav_core.dist3(p_in, p_out))

    def test_unknown_gate_side_is_the_star_not_free(self):
        nav = nav_core.NavData()
        for i, (sysname, xyz) in enumerate([("Stanton", (3e10, 0, 0)),
                                            ("Pyro", (0, 4e10, 0))]):
            nav.pois[i] = nav_core.Poi(
                id=i, name=f"S{i}", system=sysname, container_name=None,
                type="Space Station", local_km=None, global_m=xyz, latitude=None,
                longitude=None, height_m=None, qt_marker=True)
        leg = nav_core.travel_cost(nav, nav.pois[0], nav.pois[1])
        self.assertTrue(leg["partial"])
        self.assertAlmostEqual(leg["distance_m"], 7e10)

    def test_bundle_to_pyro_crosses_the_gate_once(self):
        import random

        def pool(system):
            return sorted((p for p in self.nav.pois.values()
                           if p.system == system and p.container_name
                           and not p.custom and p.qt_marker), key=lambda p: p.id)
        stanton, pyro = pool("Stanton"), pool("Pyro")
        self.assertGreaterEqual(len(pyro), 3)
        rng = random.Random(7)
        for _ in range(40):
            s, p = rng.sample(stanton, 3), rng.sample(pyro, 3)
            pkgs = [{"from_id": s[i].id, "to_id": p[i].id, "scu": 10} for i in range(3)]
            res = nav_core.plan_route(self.nav, pkgs, usable_scu=500)
            systems = [st["system"] for st in res["stops"]]
            crossings = sum(1 for a, b in zip(systems, systems[1:]) if a != b)
            self.assertEqual(crossings, 1, [st["name"] for st in res["stops"]])
        leg = res["stops"][3]["leg"]
        self.assertTrue(leg["cross_system"])
        self.assertGreaterEqual(res["summary"]["total_time_s"],
                                nav_core.GATE_TRAVERSAL_S)


class RoundTripPlanTests(unittest.TestCase):
    """A↔B contract sets (cargo both ways between the same stops) — the
    one-visit-per-location model makes their precedence circular, so the
    planner splits the both-role locations and revisits. Before this the
    min-capacity search came back inf, which 500'd the whole /api/route/plan
    response at JSON serialization (2026-08-30 report)."""

    def _coords(self):
        return [(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)]

    def test_two_way_pair_plans_with_revisit(self):
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 1},
                {"id": "B", "commodity": "y", "scu": 10, "from_id": 1, "to_id": 0}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertTrue(res["summary"]["feasible"])
        self.assertEqual([s["stop_id"] for s in res["stops"]], [0, 1, 0])
        self.assertEqual([s["onboard_scu"] for s in res["stops"]], [10.0, 10.0, 0.0])
        # 0 -> 1 -> 0: the return leg counts in the totals
        self.assertAlmostEqual(res["summary"]["total_distance_m"], 20.0)

    def test_pickup_precedes_dropoff_across_revisits(self):
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 2},
                {"id": "B", "commodity": "y", "scu": 10, "from_id": 2, "to_id": 0}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertTrue(res["summary"]["feasible"])
        for p in pkgs:
            picked = False
            for s in res["stops"]:
                if any(v["id"] == p["id"] for v in s["pickups"]):
                    picked = True
                if any(v["id"] == p["id"] for v in s["dropoffs"]):
                    self.assertTrue(picked, f"package {p['id']} dropped before pickup")
                    break

    def test_inbound_drop_lands_on_first_visit_not_the_return(self):
        # The 2026-08-30 report's shape: a feeder package into the hub plus a
        # round trip through it. The hub's inbound cargo must be dropped on the
        # first pass, not displayed as carried along the loop and back.
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "alum", "scu": 91, "from_id": 1, "to_id": 2},
                {"id": "B", "commodity": "sili", "scu": 101, "from_id": 2, "to_id": 1},
                {"id": "C", "commodity": "tung", "scu": 91, "from_id": 1, "to_id": 2},
                {"id": "D", "commodity": "waste", "scu": 5, "from_id": 0, "to_id": 1},
                {"id": "E", "commodity": "scrap", "scu": 5, "from_id": 0, "to_id": 1}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=384, start_id=0)
        self.assertTrue(res["summary"]["feasible"])
        self.assertEqual([s["stop_id"] for s in res["stops"]], [0, 1, 2, 1])
        first_hub = res["stops"][1]
        self.assertEqual({p["id"] for p in first_hub["dropoffs"]}, {"D", "E"})
        self.assertEqual([s["onboard_scu"] for s in res["stops"]],
                         [10.0, 182.0, 101.0, 0.0])
        self.assertEqual(res["summary"]["peak_load_scu"], 182.0)
        self.assertEqual(res["summary"]["num_stops"], 4)

    def test_cyclic_bundle_summary_is_json_serializable(self):
        # Whatever the verdict, the summary must never carry inf/NaN — the
        # response layer rejects them and the client sees a bare "plan failed".
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 300, "from_id": 0, "to_id": 1},
                {"id": "B", "commodity": "y", "scu": 300, "from_id": 1, "to_id": 0}]
        for cap in (10, 1000):        # infeasible and feasible verdicts
            res = nav_core.plan_route(nav, pkgs, usable_scu=cap, start_id=0)
            json.dumps(res["summary"], allow_nan=False)

    def test_cyclic_over_capacity_still_reports_min_capacity(self):
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 80, "from_id": 0, "to_id": 1},
                {"id": "B", "commodity": "y", "scu": 80, "from_id": 1, "to_id": 0}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=50, start_id=0)
        self.assertFalse(res["summary"]["feasible"])
        self.assertEqual(res["summary"]["min_capacity_scu"], 80.0)
        self.assertEqual(res["stops"], [])

    def test_acyclic_bundles_untouched_by_the_split(self):
        # No cycle -> the classic model, byte-identical stops (regression guard
        # for the split machinery sitting on the common path).
        nav = _line_nav(self._coords())
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 2},
                {"id": "B", "commodity": "y", "scu": 10, "from_id": 2, "to_id": 3}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertEqual([s["stop_id"] for s in res["stops"]], [0, 2, 3])
        self.assertEqual(res["summary"]["num_stops"], 3)


class MultiPickupGroupTests(unittest.TestCase):
    """Multi-pickup deliveries: one commodity total spread over several pickup
    locations with an unknown per-location split. Rows share a `group` id and
    carry the delivery total in `group_scu`; the solver counts that total once,
    holds it conservatively from the first pickup, and requires every pickup
    before the drop."""

    def _coords(self):
        return [(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)]

    def _group(self, total, from_ids, to_id):
        return [{"id": f"g-{fid}", "commodity": "Scrap", "scu": 0,
                 "group": "G", "group_scu": total, "from_id": fid, "to_id": to_id}
                for fid in from_ids]

    def test_visits_all_pickups_before_drop(self):
        nav = _line_nav(self._coords())
        # total 3 SCU of Scrap from P0 and P1, delivered to P3
        pkgs = self._group(3, [0, 1], 3)
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertTrue(res["summary"]["feasible"])
        pos = {s["stop_id"]: i for i, s in enumerate(res["stops"])}
        self.assertIn(0, pos); self.assertIn(1, pos)        # both pickups visited
        self.assertLess(pos[0], pos[3])
        self.assertLess(pos[1], pos[3])

    def test_total_counted_once_conservatively_from_first_pickup(self):
        nav = _line_nav(self._coords())
        pkgs = self._group(3, [0, 1], 3)
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        by_id = {s["stop_id"]: s for s in res["stops"]}
        # full total aboard from the very first pickup (not 1.5 split), once only
        self.assertEqual(by_id[0]["onboard_scu"], 3.0)
        self.assertEqual(by_id[1]["onboard_scu"], 3.0)
        self.assertEqual(by_id[3]["onboard_scu"], 0.0)
        self.assertEqual(res["summary"]["peak_load_scu"], 3.0)

    def test_peak_is_group_total_not_sum_of_rows(self):
        nav = _line_nav(self._coords())
        # two independent groups of 3 SCU each to the same drop; conservative peak
        # = both totals held together = 6 (never 4 rows * something)
        pkgs = (self._group(3, [0, 1], 3))
        for p in self._group(3, [1, 2], 3):
            p["id"] = p["id"] + "-2"; p["group"] = "H"
            pkgs.append(p)
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertEqual(res["summary"]["peak_load_scu"], 6.0)

    def test_capacity_margin_uses_full_total(self):
        nav = _line_nav(self._coords())
        pkgs = self._group(3, [0, 1], 3)
        infeasible = nav_core.plan_route(nav, pkgs, usable_scu=2, start_id=0)
        self.assertFalse(infeasible["summary"]["feasible"])
        self.assertEqual(infeasible["summary"]["min_capacity_scu"], 3.0)
        ok = nav_core.plan_route(nav, pkgs, usable_scu=3, start_id=0)
        self.assertTrue(ok["summary"]["feasible"])

    def test_group_total_mixes_with_normal_packages(self):
        nav = _line_nav(self._coords())
        pkgs = self._group(3, [0, 1], 3)
        pkgs.append({"id": "N", "commodity": "Gold", "scu": 10,
                     "from_id": 0, "to_id": 3})
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        by_id = {s["stop_id"]: s for s in res["stops"]}
        self.assertEqual(by_id[0]["onboard_scu"], 13.0)   # 3 (group) + 10 (normal)
        self.assertEqual(res["summary"]["peak_load_scu"], 13.0)

    def test_packages_scu_counts_group_once(self):
        recs = [{"group": "G", "group_scu": 3, "scu": 0},
                {"group": "G", "group_scu": 3, "scu": 0},
                {"group": None, "scu": 10}]
        self.assertEqual(nav_core.packages_scu(recs), 13.0)


class InventoryPickupTests(unittest.TestCase):
    """#48: holdings -> cargo-planner packages (docs/inventory-pickup-runs.md)."""

    def _nav(self):
        nav = _line_nav([(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)])
        nav.pois[3].name = "P1"          # two POIs share a name: ambiguous
        return nav

    def _item(self, **kw):
        base = {"holding_id": 1, "item_name": "Iron", "unit": "SCU", "qty": 10,
                "short": 0, "quality": None, "location": "P0", "from_id": 0,
                "from_name": "P0", "label": "Inventory"}
        return {**base, **kw}

    def test_stored_id_wins_while_the_poi_exists(self):
        nav = self._nav()
        self.assertEqual(nav_core.resolve_location_poi(nav, "anything", poi_id=2), 2)

    def test_vanished_stored_id_falls_back_to_the_name(self):
        nav = self._nav()
        self.assertEqual(nav_core.resolve_location_poi(nav, "p2", poi_id=99), 2)

    def test_unique_case_folded_name_matches(self):
        self.assertEqual(nav_core.resolve_location_poi(self._nav(), "  p0 "), 0)

    def test_a_renamed_station_still_resolves_by_its_words(self):
        # 2026-10-18: holdings logged at the synth-fold name read as unknown once
        # the catalog named the station 'ARC-L1 Wide Forest Station'.
        nav = self._nav()
        nav.pois[2].name = "ARC-L1 Wide Forest Station"
        for text in ("Wide Forest Station (ARC-L1)", "arc l1 wide forest station"):
            self.assertEqual(nav_core.resolve_location_poi(nav, text), 2, text)

    def test_word_order_match_is_still_refused_when_ambiguous(self):
        nav = self._nav()
        nav.pois[0].name = "ARC-L1 Wide Forest Station"
        nav.pois[2].name = "Wide Forest Station ARC-L1"
        self.assertIsNone(nav_core.resolve_location_poi(nav, "Wide Forest Station (ARC-L1)"))

    def test_an_exact_name_wins_over_a_word_order_match(self):
        nav = self._nav()
        nav.pois[0].name = "ARC-L1 Wide Forest Station"
        nav.pois[2].name = "Wide Forest Station (ARC-L1)"
        self.assertEqual(nav_core.resolve_location_poi(nav, "Wide Forest Station (ARC-L1)"), 2)

    def test_ambiguous_or_unknown_or_blank_name_is_none(self):
        nav = self._nav()
        self.assertIsNone(nav_core.resolve_location_poi(nav, "P1"))
        self.assertIsNone(nav_core.resolve_location_poi(nav, "Area18 hangar"))
        self.assertIsNone(nav_core.resolve_location_poi(nav, ""))
        self.assertIsNone(nav_core.resolve_location_poi(nav, None))

    def test_scu_holding_becomes_a_package_to_the_dropoff(self):
        plan = nav_core.build_pickup_plan([self._item()], 2)
        (p,) = plan["packages"]
        self.assertEqual((p["from_id"], p["to_id"], p["scu"], p["commodity"]),
                         (0, 2, 10.0, "Iron"))
        self.assertFalse(p["zero_scu"])

    def test_non_scu_unit_rides_as_a_zero_scu_stop(self):
        plan = nav_core.build_pickup_plan(
            [self._item(item_name="Medical pen", unit="each", qty=12)], 2)
        (p,) = plan["packages"]
        self.assertEqual(p["scu"], 0.0)
        self.assertTrue(p["zero_scu"])
        self.assertEqual(p["commodity"], "12 each Medical pen")

    def test_quality_labels_the_commodity(self):
        (p,) = nav_core.build_pickup_plan([self._item(quality=800)], 2)["packages"]
        self.assertEqual(p["commodity"], "Iron Q800")

    def test_short_part_is_to_gather_never_a_stop(self):
        plan = nav_core.build_pickup_plan([self._item(qty=6, short=4)], 2)
        self.assertEqual(plan["packages"][0]["scu"], 6.0)
        self.assertEqual(plan["still_to_gather"][0]["qty"], 4.0)
        plan = nav_core.build_pickup_plan([self._item(qty=0, short=4)], 2)
        self.assertEqual(plan["packages"], [])
        self.assertEqual(len(plan["still_to_gather"]), 1)

    def test_unresolved_and_already_there_are_split_out(self):
        plan = nav_core.build_pickup_plan(
            [self._item(holding_id=1, from_id=None, from_name=None),
             self._item(holding_id=2, from_id=2, from_name="P2")], 2)
        self.assertEqual([r["holding_id"] for r in plan["unresolved"]], [1])
        self.assertEqual([r["holding_id"] for r in plan["already_there"]], [2])
        self.assertEqual(plan["packages"], [])

    def test_no_dropoff_yet_leaves_to_id_open(self):
        plan = nav_core.build_pickup_plan([self._item(from_id=2)], None)
        self.assertEqual(plan["already_there"], [])
        self.assertIsNone(plan["packages"][0]["to_id"])

    def test_zero_scu_packages_still_get_visited_by_plan_route(self):
        nav = _line_nav([(0, 0, 0), (10, 0, 0), (20, 0, 0)])
        items = [self._item(holding_id=1, from_id=0),
                 self._item(holding_id=2, item_name="Pen", unit="each", qty=3, from_id=1)]
        pkgs = nav_core.build_pickup_plan(items, 2)["packages"]
        res = nav_core.plan_route(nav, pkgs, usable_scu=10, start_id=0)
        self.assertTrue(res["summary"]["feasible"])
        pos = {s["stop_id"]: i for i, s in enumerate(res["stops"])}
        self.assertLess(pos[0], pos[2])
        self.assertLess(pos[1], pos[2])
        self.assertEqual(res["summary"]["peak_load_scu"], 10.0)


class SplitTripsTests(unittest.TestCase):
    """plan_route_trips: a bundle too big for the hold becomes several trips when
    the player opts in, instead of an infeasible plan."""

    def _nav(self):
        # P0, P1 pickups; P2 the drop-off; P3 far away
        return _line_nav([(0, 0, 0), (10, 0, 0), (20, 0, 0), (1000, 0, 0)])

    def _pkg(self, pid, frm, scu, to=2, **kw):
        return {"id": pid, "commodity": "Iron", "scu": scu, "from_id": frm, "to_id": to, **kw}

    def _picked(self, plan):
        """{package id: scu} over every pickup in the plan."""
        return {p["id"]: p["scu"] for s in plan["stops"] for p in s["pickups"]}

    def test_a_bundle_that_fits_is_one_trip_and_unchanged(self):
        nav = self._nav()
        pkgs = [self._pkg("a", 0, 10), self._pkg("b", 1, 10)]
        res = nav_core.plan_route_trips(nav, pkgs, usable_scu=30)
        self.assertTrue(res["summary"]["feasible"])
        self.assertEqual(res["summary"]["trips"], 1)
        self.assertEqual(res["stops"], nav_core.plan_route(nav, pkgs, usable_scu=30)["stops"])

    def test_too_much_cargo_splits_into_trips_that_each_fit(self):
        nav = self._nav()
        pkgs = [self._pkg("a", 0, 24), self._pkg("b", 1, 16), self._pkg("c", 1, 30)]
        res = nav_core.plan_route_trips(nav, pkgs, usable_scu=30)
        sm = res["summary"]
        self.assertTrue(sm["feasible"])
        self.assertEqual(sm["trips"], 3)                 # 70 SCU / 30 SCU hold
        self.assertLessEqual(sm["peak_load_scu"], 30)
        self.assertEqual(sm["unsplit_capacity_scu"], 70)
        # every SCU is still collected exactly once
        self.assertAlmostEqual(sum(self._picked(res).values()), 70)
        # each trip ends at the drop-off
        ends = {}
        for s in res["stops"]:
            ends[s["trip"]] = s["stop_id"]
        self.assertEqual(set(ends.values()), {2})

    def test_a_package_bigger_than_the_hold_is_carried_in_parts(self):
        nav = self._nav()
        res = nav_core.plan_route_trips(nav, [self._pkg("big", 0, 50)], usable_scu=20)
        self.assertEqual(res["summary"]["trips"], 3)
        self.assertEqual(self._picked(res), {"big.1": 20, "big.2": 20, "big.3": 10})
        self.assertEqual(res["summary"]["split_packages"], 1)

    def test_trips_after_the_first_start_at_the_previous_end(self):
        nav = self._nav()
        res = nav_core.plan_route_trips(
            nav, [self._pkg("a", 0, 20), self._pkg("b", 1, 20)], usable_scu=20, start_id=3)
        self.assertEqual(res["summary"]["trips"], 2)
        by_trip = {}
        for s in res["stops"]:
            by_trip.setdefault(s["trip"], []).append(s)
        # from the far start, the nearest pickup (P1) fills trip 1 ...
        self.assertEqual([s["stop_id"] for s in by_trip[1]], [1, 2])
        # ... and trip 2 leaves from where trip 1 ended (P2), not from P1 or P3
        self.assertEqual(by_trip[2][0]["stop_id"], 0)
        self.assertAlmostEqual(by_trip[2][0]["leg"]["distance_m"], 20.0)

    def test_no_top_off_split_when_whole_packages_do_it_faster(self):
        nav = self._nav()
        nav.pois[3].global_m = (30.0, 0.0, 0.0)          # P3 a pickup just past the drop
        # hold 40: plain greedy tops trip 1 off with 16 of "b" and revisits P0 for
        # the rest; whole-first takes a + c, then b in one piece — faster, fewer stops
        pkgs = [self._pkg("a", 1, 24), self._pkg("b", 0, 30), self._pkg("c", 3, 16)]
        res = nav_core.plan_route_trips(nav, pkgs, usable_scu=40)
        self.assertEqual(res["summary"]["trips"], 2)
        self.assertEqual(self._picked(res), {"a": 24, "b": 30, "c": 16})
        self.assertEqual(res["summary"]["split_packages"], 0)

    def test_zero_scu_packages_ride_the_first_trip(self):
        nav = self._nav()
        pkgs = [self._pkg("a", 0, 20), self._pkg("b", 1, 20), self._pkg("pen", 1, 0)]
        res = nav_core.plan_route_trips(nav, pkgs, usable_scu=20)
        trip_of = {p["id"]: s["trip"] for s in res["stops"] for p in s["pickups"]}
        self.assertEqual(trip_of["pen"], 1)

    def test_groups_are_never_split(self):
        nav = self._nav()
        pkgs = [self._pkg("g1", 0, 0, group="G", group_scu=50),
                self._pkg("g2", 1, 0, group="G", group_scu=50)]
        res = nav_core.plan_route_trips(nav, pkgs, usable_scu=20)
        self.assertFalse(res["summary"]["feasible"])
        self.assertIn("multi-pickup", res["summary"]["reason"])


class GoalLogisticsTests(unittest.TestCase):
    """derive_goal_logistics: a goal's contributions grouped by where they're staged."""

    def _r(self, owner, item, qty, poi=None, loc=None, short=0, delivered=0, unit="SCU", q=None):
        return {"owner_id": owner, "item_id": f"commodity:{item.lower()}", "item_name": item,
                "unit": unit, "quality": q, "qty": qty, "short": short, "delivered": delivered,
                "location": loc, "poi_id": poi}

    def test_groups_by_place_and_ranks_by_what_is_left_to_deliver(self):
        rows = [self._r("A", "Iron", 10, poi=1, loc="Everus"),
                self._r("B", "Iron", 30, poi=2, loc="Baijini"),
                self._r("B", "Tin", 5, poi=1, loc="Everus")]
        out = nav_core.derive_goal_logistics(rows)
        self.assertEqual([g["poi_id"] for g in out], [2, 1])
        everus = out[1]
        self.assertEqual(everus["contributors"], 2)
        self.assertEqual(everus["to_deliver"], {"SCU": 15})

    def test_splits_delivered_promised_and_left(self):
        (g,) = nav_core.derive_goal_logistics(
            [self._r("A", "Iron", 20, poi=1, short=5, delivered=10)])
        (ln,) = g["lines"]
        self.assertEqual((ln["to_deliver"], ln["delivered"], ln["promised"]), (5, 10, 5))

    def test_free_text_places_group_case_insensitively_and_units_stay_apart(self):
        rows = [self._r("A", "Iron", 4, loc="My Cutlass"),
                self._r("B", "Pen", 3, loc="my cutlass", unit="each")]
        (g,) = nav_core.derive_goal_logistics(rows)
        self.assertIsNone(g["poi_id"])
        self.assertEqual(g["to_deliver"], {"SCU": 4, "each": 3})

    def test_one_line_per_member_item_and_quality(self):
        rows = [self._r("A", "Iron", 4, poi=1), self._r("A", "Iron", 6, poi=1),
                self._r("A", "Iron", 2, poi=1, q=800)]
        (g,) = nav_core.derive_goal_logistics(rows)
        self.assertEqual({l["quality"]: l["to_deliver"] for l in g["lines"]}, {None: 10, 800: 2})


class SellRouteTests(unittest.TestCase):
    """plan_sell_route (#48 §8): fixed pickups, the planner chooses where each
    commodity sells. Coordinates are Gm-scale so flying time actually matters."""

    G = 1e9

    def _nav(self):
        # P0 Iron stash, P1 Silicon stash, P2 a station nearby, P3 far away, P4 nearer still
        return _line_nav([(0, 0, 0), (2 * self.G, 0, 0), (4 * self.G, 0, 0),
                          (400 * self.G, 0, 0), (3 * self.G, 0, 0)])

    def _pt(self, name, poi, sell, stock=0, **kw):
        return {"commodity": name, "poi_id": poi, "sell": sell, "scu_sell_stock": stock,
                "terminal": f"T{poi}", **kw}

    def _holdings(self, iron=20, silicon=10):
        return [{"holding_id": 1, "commodity": "Iron", "scu": iron, "from_id": 0, "label": "Inventory"},
                {"holding_id": 2, "commodity": "Silicon", "scu": silicon, "from_id": 1, "label": "Inventory"}]

    def _sold_at(self, res):
        return {s["commodity"]: s["poi_id"] for s in res["summary"]["sales"]}

    def test_one_station_that_buys_everything_beats_a_tiny_better_price_far_away(self):
        prices = [self._pt("Iron", 2, 100), self._pt("Silicon", 2, 100),
                  self._pt("Iron", 3, 101)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100)
        self.assertTrue(res["summary"]["feasible"])
        self.assertEqual(self._sold_at(res), {"Iron": 2, "Silicon": 2})
        self.assertEqual(res["summary"]["revenue"], 30 * 100)
        self.assertTrue(res["summary"]["assignment_label"].startswith("Sell all at"))

    def test_a_split_wins_when_the_price_gap_pays_for_the_detour(self):
        prices = [self._pt("Iron", 2, 100), self._pt("Silicon", 2, 100),
                  self._pt("Iron", 4, 100_000)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100)
        self.assertEqual(self._sold_at(res), {"Iron": 4, "Silicon": 2})

    def test_total_and_per_hour_can_choose_differently(self):
        prices = [self._pt("Iron", 2, 100), self._pt("Silicon", 2, 100),
                  self._pt("Iron", 3, 130), self._pt("Silicon", 3, 130)]
        nav = self._nav()
        fast = nav_core.plan_sell_route(nav, prices, self._holdings(), 100, sort="per_hour")
        most = nav_core.plan_sell_route(nav, prices, self._holdings(), 100, sort="total")
        self.assertEqual(set(self._sold_at(fast).values()), {2})
        self.assertEqual(set(self._sold_at(most).values()), {3})
        self.assertGreater(most["summary"]["revenue"], fast["summary"]["revenue"])
        self.assertGreater(fast["summary"]["auec_per_hour"], most["summary"]["auec_per_hour"])

    def test_runners_up_are_other_assignments(self):
        prices = [self._pt("Iron", 2, 100), self._pt("Silicon", 2, 100),
                  self._pt("Iron", 4, 90), self._pt("Silicon", 4, 90)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100)
        alts = res["summary"]["alternatives"]
        self.assertTrue(alts)
        best = res["summary"]["assignment_label"]
        self.assertTrue(all(a["label"] != best for a in alts))

    def test_demand_caps_what_sells_and_reports_the_rest(self):
        prices = [self._pt("Iron", 2, 100, stock=5), self._pt("Silicon", 2, 100)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100)
        iron = next(s for s in res["summary"]["sales"] if s["commodity"] == "Iron")
        self.assertEqual((iron["scu_sold"], iron["left_over"]), (5, 15))
        self.assertEqual(res["summary"]["revenue"], 5 * 100 + 10 * 100)

    def test_unpriced_or_unmeasured_items_are_listed_not_planned(self):
        prices = [self._pt("Iron", 2, 100)]
        hs = self._holdings() + [{"holding_id": 3, "commodity": "Iron", "scu": 0,
                                  "from_id": 0, "label": "pens"}]
        res = nav_core.plan_sell_route(self._nav(), prices, hs, 100)
        self.assertEqual(sorted(h["holding_id"] for h in res["summary"]["no_market"]), [2, 3])
        self.assertEqual([p["id"] for p in res["packages"]], ["h1"])

    def test_case_insensitive_commodity_match(self):
        prices = [self._pt("Iron", 2, 100)]
        hs = [{"holding_id": 1, "commodity": "iron", "scu": 5, "from_id": 0}]
        res = nav_core.plan_sell_route(self._nav(), prices, hs, 100)
        self.assertEqual(res["packages"][0]["commodity"], "Iron")

    def test_camped_buyer_avoided_unless_it_is_the_only_one(self):
        prices = [self._pt("Iron", 2, 200), self._pt("Iron", 4, 100), self._pt("Silicon", 4, 100)]
        nav = self._nav()
        res = nav_core.plan_sell_route(nav, prices, self._holdings(), 100, avoid_poi_ids={2})
        self.assertEqual(self._sold_at(res)["Iron"], 4)
        res = nav_core.plan_sell_route(nav, prices, self._holdings(), 100, avoid_poi_ids={4})
        sil = next(s for s in res["summary"]["sales"] if s["commodity"] == "Silicon")
        self.assertEqual(sil["poi_id"], 4)          # its only buyer, camped or not
        self.assertTrue(sil["camped"])

    def test_unusable_and_not_buying_stops_are_never_used(self):
        prices = [self._pt("Iron", 2, 500), self._pt("Iron", 4, 100), self._pt("Silicon", 4, 100)]
        nav = self._nav()
        res = nav_core.plan_sell_route(nav, prices, self._holdings(), 100, exclude_poi_ids={2})
        self.assertEqual(self._sold_at(res)["Iron"], 4)
        res = nav_core.plan_sell_route(nav, prices, self._holdings(), 100,
                                       avoid_sells={(2, "iron")})
        self.assertEqual(self._sold_at(res)["Iron"], 4)

    def test_single_terminal_only_uses_a_station_that_buys_everything(self):
        prices = [self._pt("Iron", 2, 100), self._pt("Silicon", 4, 100)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100,
                                       single_terminal=True)
        self.assertFalse(res["summary"]["feasible"])
        self.assertIn("single station", res["summary"]["reason"])

    def test_a_small_hold_needs_split_trips(self):
        prices = [self._pt("Iron", 2, 100), self._pt("Silicon", 2, 100)]
        nav = self._nav()
        res = nav_core.plan_sell_route(nav, prices, self._holdings(), 12)
        self.assertFalse(res["summary"]["feasible"])
        res = nav_core.plan_sell_route(nav, prices, self._holdings(), 12, split_trips=True)
        self.assertTrue(res["summary"]["feasible"])
        self.assertGreaterEqual(res["summary"]["trips"], 2)

    def test_many_commodities_simplify_the_search(self):
        names = ["A", "B", "C", "D", "E", "F"]
        prices = [self._pt(n, poi, 100 + poi) for n in names for poi in (2, 3, 4)]
        hs = [{"holding_id": i, "commodity": n, "scu": 1, "from_id": 0} for i, n in enumerate(names)]
        res = nav_core.plan_sell_route(self._nav(), prices, hs, 100)
        self.assertTrue(res["summary"]["feasible"])
        self.assertTrue(res["summary"]["simplified"])

    def test_a_buyer_short_on_demand_sends_the_rest_to_the_next(self):
        # P2 takes only 5 of 20 Iron; P4 (nearby) takes the rest at a fair price
        prices = [self._pt("Iron", 2, 300, stock=5), self._pt("Iron", 4, 250),
                  self._pt("Iron", 3, 200), self._pt("Silicon", 2, 100)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100)
        sm = res["summary"]
        self.assertNotIn("P3", sm["assignment_label"])     # a buyer that gets nothing isn't named
        iron = {s["poi_id"]: s for s in sm["sales"] if s["commodity"] == "Iron"}
        self.assertEqual(set(iron), {2, 4})
        self.assertEqual((iron[2]["scu_sold"], iron[4]["scu_sold"]), (5, 15))
        self.assertEqual(sm["revenue"], 5 * 300 + 15 * 250 + 10 * 100)
        self.assertEqual(sm["split_sales"], 1)
        self.assertIn("+", sm["assignment_label"])
        # the one Iron holding is carried in two parts, one per buyer
        parts = {p["id"]: (p["to_id"], p["scu"]) for p in res["packages"] if p["commodity"] == "Iron"}
        self.assertEqual(parts, {"h1~1": (2, 5), "h1~2": (4, 15)})

    def test_no_split_when_the_overflow_buyer_isnt_worth_the_trip(self):
        # the only other Iron buyer is far away and pays little: deliver it all to
        # P2 and report the left over rather than fly 400 Gm for 15 SCU
        prices = [self._pt("Iron", 2, 300, stock=5), self._pt("Iron", 3, 10),
                  self._pt("Silicon", 2, 100)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100)
        iron = [s for s in res["summary"]["sales"] if s["commodity"] == "Iron"]
        self.assertEqual([(s["poi_id"], s["left_over"]) for s in iron], [(2, 15)])
        self.assertEqual(res["summary"]["split_sales"], 0)

    def test_alternatives_carry_their_own_packages(self):
        prices = [self._pt("Iron", 2, 100), self._pt("Silicon", 2, 100),
                  self._pt("Iron", 4, 90), self._pt("Silicon", 4, 90)]
        res = nav_core.plan_sell_route(self._nav(), prices, self._holdings(), 100)
        for alt in res["summary"]["alternatives"]:
            self.assertEqual(sum(p["scu"] for p in alt["packages"]), 30)

    def test_nothing_sellable(self):
        res = nav_core.plan_sell_route(self._nav(), [], self._holdings(), 100)
        self.assertFalse(res["summary"]["feasible"])
        self.assertEqual(len(res["summary"]["no_market"]), 2)


class QuickPicksTests(unittest.TestCase):
    def setUp(self):
        self.nav = _line_nav([(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)])

    def _run(self, ship, pkgs):
        # mirror the persisted shape: packages keyed by id, plus a stops list
        return {"ship": ship, "stops": [{}], "packages":
                {str(i): {**p, "id": str(i)} for i, p in enumerate(pkgs)}}

    def test_lanes_ranked_by_frequency_with_names(self):
        runs = [
            self._run("Hull C", [{"commodity": "Gold", "scu": 50, "from_id": 0, "to_id": 1}]),
            self._run("Hull C", [{"commodity": "Gold", "scu": 50, "from_id": 0, "to_id": 1}]),
            self._run("MOLE", [{"commodity": "Iron", "scu": 10, "from_id": 2, "to_id": 3}]),
        ]
        picks = nav_core.derive_quick_picks(self.nav, runs)
        self.assertEqual([(l["from_id"], l["to_id"], l["count"]) for l in picks["lanes"]],
                         [(0, 1, 2), (2, 3, 1)])
        self.assertEqual(picks["lanes"][0]["from_name"], "P0")
        self.assertEqual(picks["lanes"][0]["to_name"], "P1")

    def test_lane_with_unresolvable_poi_is_dropped(self):
        runs = [self._run("Hull C", [{"commodity": "x", "scu": 1, "from_id": 0, "to_id": 999}])]
        self.assertEqual(nav_core.derive_quick_picks(self.nav, runs)["lanes"], [])

    def test_commodity_carries_most_common_scu(self):
        runs = [
            self._run("A", [{"commodity": "Gold", "scu": 50, "from_id": 0, "to_id": 1}]),
            self._run("A", [{"commodity": "Gold", "scu": 50, "from_id": 0, "to_id": 1}]),
            self._run("A", [{"commodity": "Gold", "scu": 32, "from_id": 0, "to_id": 1}]),
        ]
        picks = nav_core.derive_quick_picks(self.nav, runs)
        gold = next(c for c in picks["commodities"] if c["commodity"] == "Gold")
        self.assertEqual(gold["count"], 3)
        self.assertEqual(gold["scu"], 50.0)

    def test_ships_ranked(self):
        runs = [self._run("MOLE", []), self._run("Hull C", []), self._run("Hull C", [])]
        self.assertEqual([s["ship"] for s in nav_core.derive_quick_picks(self.nav, runs)["ships"]],
                         ["Hull C", "MOLE"])

    def test_run_packages_falls_back_to_stops(self):
        run = {"stops": [{"pickups": [{"commodity": "x", "scu": 1, "from_id": 0, "to_id": 1}]}]}
        self.assertEqual(len(nav_core.run_packages(run)), 1)


class RunStatsTests(unittest.TestCase):
    def test_total_reward_prefers_stored_total(self):
        self.assertEqual(nav_core.run_total_reward({"total_reward": 5000}), 5000.0)

    def test_total_reward_sums_rewards_map_when_no_total(self):
        run = {"rewards": {"A": 1000, "B": 2500, "": 0}}
        self.assertEqual(nav_core.run_total_reward(run), 3500.0)

    def test_total_reward_zero_when_absent(self):
        self.assertEqual(nav_core.run_total_reward({}), 0.0)

    def test_stats_totals_and_auec_per_hour(self):
        runs = [
            {"total_reward": 360000, "total_time_s": 3600, "total_distance_m": 5e9,
             "packages": {"0": {"scu": 100, "from_id": 0, "to_id": 1}}},
            {"total_reward": 180000, "total_time_s": 1800, "total_distance_m": 2e9,
             "packages": {"0": {"scu": 50, "from_id": 0, "to_id": 1}}},
        ]
        s = nav_core.derive_run_stats(runs)
        self.assertEqual(s["num_runs"], 2)
        self.assertEqual(s["total_reward"], 540000.0)
        self.assertEqual(s["total_scu"], 150.0)
        self.assertEqual(s["total_distance_m"], 7e9)
        self.assertEqual(s["total_time_s"], 5400.0)
        # 540000 aUEC over 1.5 h
        self.assertEqual(s["auec_per_hour"], 360000.0)

    def test_stats_use_clocked_time_where_a_run_was_timed(self):
        runs = [
            # timed: estimate 30 min, really took 60
            {"total_reward": 100000, "total_time_s": 1800, "actual_time_s": 3600, "packages": {}},
            # untimed: the estimate stands
            {"total_reward": 50000, "total_time_s": 1800, "packages": {}},
        ]
        s = nav_core.derive_run_stats(runs)
        self.assertEqual(s["total_time_s"], 5400.0)
        self.assertEqual(s["auec_per_hour"], 100000.0)
        self.assertEqual((s["timed_runs"], s["time_ratio"]), (1, 2.0))
        self.assertEqual(nav_core._run_rate(runs[0]), 100000.0)   # record pings too

    def test_a_clock_started_late_does_not_count(self):
        self.assertFalse(nav_core.run_clock_counts(5, 1260))       # seconds, vs 21 min planned
        self.assertFalse(nav_core.run_clock_counts(300, 1260 * 2))  # under a quarter of the plan
        self.assertFalse(nav_core.run_clock_counts(100, None))     # under the 2 min floor
        self.assertTrue(nav_core.run_clock_counts(1260 * 2, 1260))
        self.assertTrue(nav_core.run_clock_counts(900, 1260))      # faster than planned is fine

    def test_time_ratio_is_the_median(self):
        runs = [{"total_time_s": 100, "actual_time_s": a} for a in (150, 200, 900)]
        self.assertEqual(nav_core.run_time_ratio(runs), (2.0, 3))
        self.assertEqual(nav_core.run_time_ratio([{"total_time_s": 100}]), (None, 0))

    def test_run_clock_segments(self):
        t0 = "2026-12-05T10:00:00+00:00"
        c = nav_core.run_clock_apply(None, "start", t0)
        self.assertTrue(nav_core.run_clock_running(c))
        now = datetime.fromisoformat("2026-12-05T10:10:00+00:00").timestamp()
        self.assertEqual(nav_core.run_clock_elapsed_s(c, now), 600)
        c = nav_core.run_clock_apply(c, "pause", "2026-12-05T10:05:00+00:00")
        self.assertEqual(nav_core.run_clock_apply(c, "pause", "2026-12-05T10:06:00+00:00"), c)  # no-op
        c = nav_core.run_clock_apply(c, "start", "2026-12-05T10:20:00+00:00")
        later = datetime.fromisoformat("2026-12-05T10:30:00+00:00").timestamp()
        self.assertEqual(nav_core.run_clock_elapsed_s(c, later), 300 + 600)   # the pause is not counted
        self.assertEqual(nav_core.run_clock_elapsed_s({"segments": [["junk", None], [1]]}, later), 0)
        with self.assertRaises(ValueError):
            nav_core.run_clock_apply(c, "rewind", t0)

    def test_stats_auec_per_hour_null_without_time(self):
        s = nav_core.derive_run_stats([{"total_reward": 1000, "packages": {}}])
        self.assertIsNone(s["auec_per_hour"])

    def test_stats_empty(self):
        s = nav_core.derive_run_stats([])
        self.assertEqual(s["num_runs"], 0)
        self.assertEqual(s["total_reward"], 0.0)
        self.assertIsNone(s["auec_per_hour"])


class RunRecordTests(unittest.TestCase):
    """derive_run_record: a run only sets a record when it strictly beats an
    established prior best — the first qualifying haul isn't a 'record'."""

    def test_beats_prior_total_and_rate(self):
        run = {"total_reward": 900000, "total_time_s": 1800}   # 1.8M/hr
        prior = [{"total_reward": 500000, "total_time_s": 3600},   # 500k/hr
                 {"total_reward": 700000, "total_time_s": 1800}]   # 1.4M/hr
        rec = nav_core.derive_run_record(run, prior)
        self.assertEqual(rec["total"], 900000)
        self.assertEqual(rec["rate"], 1800000.0)

    def test_only_the_metric_that_wins_is_reported(self):
        # Big total but slow -> a total record but no rate record.
        run = {"total_reward": 1000000, "total_time_s": 36000}   # 100k/hr
        prior = [{"total_reward": 500000, "total_time_s": 1800}]  # 1M/hr
        rec = nav_core.derive_run_record(run, prior)
        self.assertEqual(rec["total"], 1000000)
        self.assertNotIn("rate", rec)

    def test_ties_do_not_break_a_record(self):
        run = {"total_reward": 500000, "total_time_s": 3600}
        prior = [{"total_reward": 500000, "total_time_s": 3600}]
        self.assertEqual(nav_core.derive_run_record(run, prior), {})

    def test_first_qualifying_run_is_not_a_record(self):
        # Nothing to beat -> no ping, even though the run has a positive reward/rate.
        run = {"total_reward": 400000, "total_time_s": 1800}
        self.assertEqual(nav_core.derive_run_record(run, []), {})
        # Priors with no usable reward/time still don't establish a baseline.
        self.assertEqual(nav_core.derive_run_record(run, [{"total_reward": 0}]), {})

    def test_rate_needs_time_to_qualify(self):
        run = {"total_reward": 999999}   # no time -> no rate
        prior = [{"total_reward": 100, "total_time_s": 3600}]
        rec = nav_core.derive_run_record(run, prior)
        self.assertEqual(rec["total"], 999999)
        self.assertNotIn("rate", rec)


class GuildLeaderboardTests(unittest.TestCase):
    def _run(self, did, name, reward, time_s, pkgs):
        return {"discord_id": did, "display_name": name, "total_reward": reward,
                "total_time_s": time_s, "packages":
                {str(i): {**p, "id": str(i)} for i, p in enumerate(pkgs)}}

    def test_groups_runs_by_member(self):
        runs = [
            self._run("a", "Alice", 100000, 3600, [{"scu": 50}]),
            self._run("a", "Alice", 50000, 1800, [{"scu": 25}]),
            self._run("b", "Bob", 20000, 3600, [{"scu": 10}]),
        ]
        rows = {r["discord_id"]: r for r in nav_core.derive_guild_leaderboard(runs)}
        self.assertEqual(set(rows), {"a", "b"})
        self.assertEqual(rows["a"]["num_runs"], 2)
        self.assertEqual(rows["a"]["total_reward"], 150000.0)
        self.assertEqual(rows["a"]["total_scu"], 75.0)
        self.assertEqual(rows["b"]["total_reward"], 20000.0)

    def test_name_lifted_from_freshest_run_that_has_one(self):
        # runs arrive freshest-first; the freshest carries no name, the next does.
        runs = [self._run("a", None, 100, 0, []),
                self._run("a", "Alice", 100, 0, [])]
        rows = nav_core.derive_guild_leaderboard(runs)
        self.assertEqual(rows[0]["display_name"], "Alice")

    def test_runs_without_discord_id_skipped(self):
        runs = [{"total_reward": 5, "packages": {}}]
        self.assertEqual(nav_core.derive_guild_leaderboard(runs), [])


class GuildCargoStatsTests(unittest.TestCase):
    def setUp(self):
        self.nav = _line_nav([(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)])

    def _run(self, did, ship, pkgs, **extra):
        return {"discord_id": did, "ship": ship, "packages":
                {str(i): {**p, "id": str(i)} for i, p in enumerate(pkgs)}, **extra}

    def test_headline_totals_and_hauler_count(self):
        runs = [
            self._run("a", "Hull C", [{"commodity": "Gold", "scu": 100, "from_id": 0, "to_id": 1}],
                      total_reward=200000, total_time_s=3600),
            self._run("b", "MOLE", [{"commodity": "Gold", "scu": 50, "from_id": 0, "to_id": 1}],
                      total_reward=100000, total_time_s=3600),
        ]
        s = nav_core.derive_guild_cargo_stats(self.nav, runs)
        self.assertEqual(s["num_runs"], 2)
        self.assertEqual(s["num_haulers"], 2)
        self.assertEqual(s["total_reward"], 300000.0)
        self.assertEqual(s["total_scu"], 150.0)

    def test_top_commodities_ranked_by_scu(self):
        runs = [
            self._run("a", "A", [{"commodity": "Gold", "scu": 30, "from_id": 0, "to_id": 1},
                                 {"commodity": "Iron", "scu": 80, "from_id": 0, "to_id": 1}]),
        ]
        s = nav_core.derive_guild_cargo_stats(self.nav, runs)
        self.assertEqual([c["commodity"] for c in s["top_commodities"]], ["Iron", "Gold"])
        self.assertEqual(s["top_commodities"][0]["scu"], 80.0)

    def test_lanes_resolve_names_and_drop_unresolvable(self):
        runs = [
            self._run("a", "A", [{"commodity": "x", "scu": 1, "from_id": 0, "to_id": 1}]),
            self._run("a", "A", [{"commodity": "y", "scu": 1, "from_id": 0, "to_id": 999}]),
        ]
        s = nav_core.derive_guild_cargo_stats(self.nav, runs)
        self.assertEqual([(l["from_name"], l["to_name"]) for l in s["top_lanes"]],
                         [("P0", "P1")])


class MarketStatsTests(unittest.TestCase):
    def _deal(self, seller, buyer, mode, qty, final_auec, item="Gold"):
        return {"seller_id": seller, "buyer_id": buyer, "mode": mode, "qty": qty,
                "final_auec": final_auec, "item_name": item}

    def test_totals_and_trader_count(self):
        deals = [
            self._deal("a", "b", "sale", 2, 1000),
            self._deal("a", "c", "auction", 1, 5000),
        ]
        s = nav_core.derive_market_stats(deals)
        self.assertEqual(s["num_deals"], 2)
        self.assertEqual(s["auec_volume"], 6000.0)
        self.assertEqual(s["items_moved"], 3.0)
        self.assertEqual(s["num_traders"], 3)        # a, b, c
        self.assertEqual(s["auec_deals"], 2)

    def test_barter_excluded_from_auec_but_counted(self):
        deals = [
            self._deal("a", "b", "sale", 1, 2000),
            self._deal("a", "c", "barter", 1, None, item="Iron"),
        ]
        s = nav_core.derive_market_stats(deals)
        self.assertEqual(s["auec_volume"], 2000.0)   # barter contributes no aUEC
        self.assertEqual(s["barter_deals"], 1)
        self.assertEqual(s["auec_deals"], 1)
        self.assertEqual(s["items_moved"], 2.0)      # but its qty still moved

    def test_top_sellers_ranked_by_auec(self):
        deals = [
            self._deal("a", "x", "sale", 1, 1000),
            self._deal("b", "x", "sale", 1, 9000),
            self._deal("a", "x", "sale", 1, 500),
        ]
        s = nav_core.derive_market_stats(deals)
        self.assertEqual([t["discord_id"] for t in s["top_sellers"]], ["b", "a"])
        self.assertEqual(s["top_sellers"][1]["auec"], 1500.0)
        self.assertEqual(s["top_sellers"][1]["deals"], 2)

    def test_top_items_ranked_by_qty(self):
        deals = [
            self._deal("a", "x", "sale", 3, 100, item="Gold"),
            self._deal("a", "x", "sale", 8, 100, item="Iron"),
        ]
        s = nav_core.derive_market_stats(deals)
        self.assertEqual([i["item"] for i in s["top_items"]], ["Iron", "Gold"])
        self.assertEqual(s["top_items"][0]["qty"], 8.0)

    def test_empty(self):
        s = nav_core.derive_market_stats([])
        self.assertEqual(s["num_deals"], 0)
        self.assertEqual(s["auec_volume"], 0)
        self.assertEqual(s["top_sellers"], [])


class EventFillTests(unittest.TestCase):
    def _event(self, roster, min_players=0, max_players=None):
        return {"min_players": min_players, "max_players": max_players,
                "roles": [{"role": r, "needed": n} for r, n in roster]}

    def _signup(self, did, roles, status="going"):
        return {"discord_id": did, "roles": roles, "status": status}

    def test_headline_totals_and_min_met(self):
        # 3 signups, min 3, max 5: min met, 2 spots left, Medical 2/2, Escort n/a.
        ev = self._event([("Medical", 2)], min_players=3, max_players=5)
        signups = [self._signup("a", ["Medical"]), self._signup("b", ["Escort"]),
                   self._signup("c", ["Medical"])]
        f = nav_core.derive_event_fill(ev, signups)
        self.assertEqual(f["total_going"], 3)
        self.assertEqual(f["spots_left"], 2)
        self.assertTrue(f["min_met"])
        self.assertFalse(f["is_full"])
        self.assertEqual({r["role"]: r["filled"] for r in f["roster"]}["Medical"], 2)

    def test_min_not_met(self):
        ev = self._event([], min_players=4)
        f = nav_core.derive_event_fill(ev, [self._signup("a", [])])
        self.assertFalse(f["min_met"])
        self.assertEqual(f["total_going"], 1)

    def test_double_count_rule(self):
        # Two members each cover Medical AND Escort: headline counts them once,
        # both role bars fill.
        ev = self._event([("Medical", 2), ("Escort", 2)], min_players=2, max_players=5)
        signups = [self._signup("a", ["Medical", "Escort"]),
                   self._signup("b", ["Medical", "Escort"])]
        f = nav_core.derive_event_fill(ev, signups)
        self.assertEqual(f["total_going"], 2)
        roster = {r["role"]: r for r in f["roster"]}
        self.assertEqual(roster["Medical"]["filled"], 2)
        self.assertEqual(roster["Escort"]["filled"], 2)
        self.assertEqual(roster["Medical"]["short"], 0)

    def test_short_count(self):
        ev = self._event([("Surveyor", 3)])
        f = nav_core.derive_event_fill(ev, [self._signup("a", ["Surveyor"])])
        roster = {r["role"]: r for r in f["roster"]}
        self.assertEqual(roster["Surveyor"]["filled"], 1)
        self.assertEqual(roster["Surveyor"]["short"], 2)

    def test_surplus_clamps_short_to_zero(self):
        ev = self._event([("Medical", 1)])
        signups = [self._signup("a", ["Medical"]), self._signup("b", ["Medical"])]
        roster = {r["role"]: r
                  for r in nav_core.derive_event_fill(ev, signups)["roster"]}
        self.assertEqual(roster["Medical"]["filled"], 2)
        self.assertEqual(roster["Medical"]["short"], 0)

    def test_unlimited_max(self):
        ev = self._event([], max_players=None)
        f = nav_core.derive_event_fill(ev, [self._signup("a", []),
                                            self._signup("b", [])])
        self.assertIsNone(f["spots_left"])
        self.assertFalse(f["is_full"])

    def test_full_when_max_reached(self):
        ev = self._event([], max_players=2)
        f = nav_core.derive_event_fill(ev, [self._signup("a", []),
                                            self._signup("b", [])])
        self.assertTrue(f["is_full"])
        self.assertEqual(f["spots_left"], 0)

    def test_maybe_and_withdrawn_excluded(self):
        ev = self._event([("Medical", 2)], max_players=5)
        signups = [self._signup("a", ["Medical"], status="going"),
                   self._signup("b", ["Medical"], status="maybe"),
                   self._signup("c", ["Medical"], status="withdrawn")]
        f = nav_core.derive_event_fill(ev, signups)
        self.assertEqual(f["total_going"], 1)
        self.assertEqual({r["role"]: r["filled"] for r in f["roster"]}["Medical"], 1)

    def test_missing_status_counts_as_going(self):
        ev = self._event([], max_players=5)
        f = nav_core.derive_event_fill(ev, [{"discord_id": "a", "roles": []}])
        self.assertEqual(f["total_going"], 1)

    def test_duplicate_member_deduped(self):
        # Defensive: a stray double signup for one member counts once.
        ev = self._event([("Medical", 2)], max_players=5)
        f = nav_core.derive_event_fill(
            ev, [self._signup("a", ["Medical"]), self._signup("a", ["Medical"])])
        self.assertEqual(f["total_going"], 1)
        self.assertEqual({r["role"]: r["filled"] for r in f["roster"]}["Medical"], 1)

    def test_empty(self):
        ev = self._event([("Medical", 2)], min_players=1, max_players=4)
        f = nav_core.derive_event_fill(ev, [])
        self.assertEqual(f["total_going"], 0)
        self.assertEqual(f["spots_left"], 4)
        self.assertFalse(f["min_met"])
        self.assertFalse(f["is_full"])
        self.assertEqual(f["roster"][0]["filled"], 0)
        self.assertEqual(f["roster"][0]["short"], 2)


class DeriveEventPhaseTests(unittest.TestCase):
    """Lifecycle phase derived from timestamps (open/closed/live/ended) + the
    cancelled/completed overrides. `now` is fixed; events are placed relative."""
    def setUp(self):
        self.now = datetime(2026, 6, 24, 12, 0, tzinfo=timezone.utc)

    def _ev(self, start_delta_min, *, deadline_delta_min=None, duration_min=None,
            status="scheduled"):
        def iso(delta):
            return (self.now + timedelta(minutes=delta)).isoformat()
        ev = {"start_at": iso(start_delta_min), "status": status,
              "duration_min": duration_min}
        if deadline_delta_min is not None:
            ev["signup_deadline"] = iso(deadline_delta_min)
        return ev

    def _phase(self, ev):
        return nav_core.derive_event_phase(ev, self.now)

    def test_open_before_deadline(self):
        p = self._phase(self._ev(60 * 24, deadline_delta_min=60 * 12))
        self.assertEqual(p["phase"], "open")
        self.assertTrue(p["signups_open"])

    def test_open_no_deadline_before_start(self):
        p = self._phase(self._ev(120))
        self.assertEqual(p["phase"], "open")

    def test_closed_after_deadline_before_start(self):
        p = self._phase(self._ev(300, deadline_delta_min=-60))
        self.assertEqual(p["phase"], "closed")
        self.assertFalse(p["signups_open"])

    def test_live_within_duration(self):
        p = self._phase(self._ev(-30, duration_min=120))
        self.assertEqual(p["phase"], "live")
        self.assertFalse(p["signups_open"])

    def test_ended_after_duration(self):
        p = self._phase(self._ev(-300, duration_min=60))
        self.assertEqual(p["phase"], "ended")

    def test_no_duration_live_within_grace(self):
        # Started 30 min ago, no duration → still live inside the 3h grace window.
        p = self._phase(self._ev(-30))
        self.assertEqual(p["phase"], "live")

    def test_no_duration_ended_after_grace(self):
        # Started past the grace window with no duration → finished.
        p = self._phase(self._ev(-(nav_core.EVENT_LIVE_GRACE_MIN + 30)))
        self.assertEqual(p["phase"], "ended")

    def test_cancelled_override(self):
        p = self._phase(self._ev(120, status="cancelled"))
        self.assertEqual(p["phase"], "cancelled")
        self.assertFalse(p["signups_open"])

    def test_completed_override_before_end(self):
        # Marked completed even though the clock says it'd be live → ended.
        p = self._phase(self._ev(-10, duration_min=120, status="completed"))
        self.assertEqual(p["phase"], "ended")

    def test_signup_close_falls_back_to_start(self):
        p = self._phase(self._ev(120))
        self.assertEqual(p["signup_close"], self._ev(120)["start_at"])


class RosterBoardTests(unittest.TestCase):
    def _signup(self, did, roles=None, status="going"):
        return {"discord_id": did, "roles": roles or [], "status": status}

    def _group(self, gid, name="Alpha", **kw):
        g = {"id": gid, "parent_id": None, "name": name, "kind": "squad",
             "ship": None, "capacity": None, "leader_id": None, "notes": None, "sort": 0}
        g.update(kw)
        return g

    def test_members_land_in_their_group_pool_gets_the_rest(self):
        groups = [self._group(1), self._group(2, name="Bravo")]
        signups = [self._signup("a"), self._signup("b"), self._signup("c")]
        assignments = [{"discord_id": "a", "group_id": 1, "slot": "pilot"},
                       {"discord_id": "b", "group_id": 2, "slot": None}]
        b = nav_core.derive_roster_board(groups, assignments, signups)
        g1 = next(g for g in b["groups"] if g["id"] == 1)
        self.assertEqual([m["discord_id"] for m in g1["members"]], ["a"])
        self.assertEqual(g1["members"][0]["slot"], "pilot")
        self.assertEqual([m["discord_id"] for m in b["unassigned"]], ["c"])
        self.assertEqual(b["assigned_count"], 2)
        self.assertEqual(b["total_going"], 3)

    def test_withdrawn_or_unknown_assignment_is_dropped(self):
        # 'b' withdrew, 'z' was never a signup: both fall out of the plan.
        groups = [self._group(1)]
        signups = [self._signup("a"), self._signup("b", status="withdrawn")]
        assignments = [{"discord_id": "a", "group_id": 1, "slot": None},
                       {"discord_id": "b", "group_id": 1, "slot": None},
                       {"discord_id": "z", "group_id": 1, "slot": None}]
        b = nav_core.derive_roster_board(groups, assignments, signups)
        g1 = b["groups"][0]
        self.assertEqual([m["discord_id"] for m in g1["members"]], ["a"])
        self.assertEqual(b["assigned_count"], 1)
        self.assertEqual(b["unassigned"], [])

    def test_capacity_and_short(self):
        groups = [self._group(1, capacity=3)]
        signups = [self._signup("a"), self._signup("b")]
        assignments = [{"discord_id": "a", "group_id": 1, "slot": None},
                       {"discord_id": "b", "group_id": 1, "slot": None}]
        g1 = nav_core.derive_roster_board(groups, assignments, signups)["groups"][0]
        self.assertEqual(g1["filled"], 2)
        self.assertEqual(g1["capacity"], 3)
        self.assertEqual(g1["short"], 1)

    def test_no_capacity_leaves_short_none(self):
        g1 = nav_core.derive_roster_board([self._group(1)], [], [])["groups"][0]
        self.assertIsNone(g1["capacity"])
        self.assertIsNone(g1["short"])

    def test_leader_sorts_first_and_is_flagged(self):
        groups = [self._group(1, leader_id="b")]
        signups = [self._signup("a"), self._signup("b")]
        names = {"a": "Aaron", "b": "Zed"}
        assignments = [{"discord_id": "a", "group_id": 1, "slot": None},
                       {"discord_id": "b", "group_id": 1, "slot": None}]
        g1 = nav_core.derive_roster_board(groups, assignments, signups, names)["groups"][0]
        self.assertEqual([m["discord_id"] for m in g1["members"]], ["b", "a"])
        self.assertTrue(g1["members"][0]["is_leader"])

    def test_names_map_used_else_stub(self):
        b = nav_core.derive_roster_board(
            [self._group(1)],
            [{"discord_id": "123456789", "group_id": 1, "slot": None}],
            [self._signup("123456789")], {"123456789": "Ace"})
        self.assertEqual(b["groups"][0]["members"][0]["name"], "Ace")
        b2 = nav_core.derive_roster_board(
            [], [], [self._signup("987654321")])
        self.assertEqual(b2["unassigned"][0]["name"], "Member 4321")

    def test_duplicate_assignment_seats_member_once(self):
        # A stray double (member somehow in two groups): first wins, no double count.
        groups = [self._group(1), self._group(2)]
        signups = [self._signup("a")]
        assignments = [{"discord_id": "a", "group_id": 1, "slot": None},
                       {"discord_id": "a", "group_id": 2, "slot": None}]
        b = nav_core.derive_roster_board(groups, assignments, signups)
        self.assertEqual(b["assigned_count"], 1)
        seated = sum(len(g["members"]) for g in b["groups"])
        self.assertEqual(seated, 1)


class EventManifestTests(unittest.TestCase):
    def test_manifest_renders_groups_seats_leader_and_pool(self):
        ev = {"title": "Bunker Op", "location": "Everus Harbor"}
        board = {
            "groups": [
                {"id": 1, "name": "Alpha", "ship": "Cutlass", "capacity": 3,
                 "filled": 2, "members": [
                     {"name": "Zed", "slot": "pilot", "is_leader": True},
                     {"name": "Ana", "slot": "gunner", "is_leader": False}]},
                {"id": 2, "name": "Bravo", "ship": None, "capacity": None,
                 "filled": 0, "members": []},
            ],
            "unassigned": [{"name": "Cid"}],
        }
        text = nav_core.build_event_manifest(ev, board)
        self.assertIn("**Bunker Op — Fleet Manifest**", text)
        self.assertIn("Rally: Everus Harbor", text)
        self.assertIn("__Alpha (Cutlass, 2/3)__", text)
        self.assertIn("• Zed — pilot ⭐", text)
        self.assertIn("• Ana — gunner", text)
        self.assertIn("_(empty)_", text)
        self.assertIn("__Unassigned (1)__", text)
        self.assertIn("• Cid", text)

    def test_manifest_omits_empty_pool_and_rally(self):
        text = nav_core.build_event_manifest(
            {"title": "Solo"}, {"groups": [], "unassigned": []})
        self.assertIn("**Solo — Fleet Manifest**", text)
        self.assertNotIn("Rally:", text)
        self.assertNotIn("Unassigned", text)


class ShipSeatTemplateTests(unittest.TestCase):
    def test_single_seat_is_just_pilot(self):
        self.assertEqual(nav_core.ship_seat_template(1), ["Pilot"])

    def test_two_seat_adds_copilot(self):
        self.assertEqual(nav_core.ship_seat_template(2), ["Pilot", "Co-Pilot"])

    def test_length_always_matches_crew(self):
        for n in range(1, 12):
            self.assertEqual(len(nav_core.ship_seat_template(n)), n)

    def test_extra_seats_become_turrets(self):
        self.assertEqual(nav_core.ship_seat_template(4),
                         ["Pilot", "Co-Pilot", "Turret 1", "Turret 2"])

    def test_role_flag_flavors_one_specialist_seat(self):
        # A 3-crew medical ship gets a Medic seat in place of a turret.
        self.assertEqual(nav_core.ship_seat_template(3, {"is_medical"}),
                         ["Pilot", "Co-Pilot", "Medic"])

    def test_specialist_only_when_room_and_first_flag_wins(self):
        # 2-crew has no room for a specialist; priority order is deterministic.
        self.assertEqual(nav_core.ship_seat_template(2, {"is_medical"}),
                         ["Pilot", "Co-Pilot"])
        self.assertEqual(nav_core.ship_seat_template(4, {"is_salvage", "is_mining"}),
                         ["Pilot", "Co-Pilot", "Mining Op", "Turret 1"])

    def test_junk_crew_coerces_to_one(self):
        self.assertEqual(nav_core.ship_seat_template(None), ["Pilot"])
        self.assertEqual(nav_core.ship_seat_template("x"), ["Pilot"])
        self.assertEqual(nav_core.ship_seat_template(0), ["Pilot"])


class EventTaxonomyTests(unittest.TestCase):
    def test_flat_roles_match_groups(self):
        import event_taxonomy
        flat = [r for g in event_taxonomy.ROLE_GROUPS for r in g["roles"]]
        self.assertEqual(event_taxonomy.ROLES, flat)

    def test_taxonomy_payload_shape(self):
        import event_taxonomy
        t = event_taxonomy.taxonomy()
        self.assertEqual(set(t), {"types", "categories", "role_groups", "roles",
                                  "mission_suggestions", "roe"})
        self.assertIn("Survey Op", t["types"])
        self.assertIn("Surveyor", t["roles"])
        # "Event" and "Race" categories were added in the multi-type pass.
        self.assertIn("Event", t["categories"])
        self.assertIn("Race", t["categories"])


class CatalogTests(unittest.TestCase):
    def test_feed_id_synthesis_and_dedupe(self):
        import catalog
        items = catalog.feed_items(
            ["Titanium", "Medical Supplies", "Titanium"],   # dup collapses
            [{"name": "Argo MOLE", "scu": 96}])
        ids = {it["item_id"] for it in items}
        self.assertIn("commodity:titanium", ids)
        self.assertIn("commodity:medical-supplies", ids)
        self.assertIn("ship:argo-mole", ids)
        self.assertEqual(sum(1 for it in items if it["item_id"] == "commodity:titanium"), 1)
        com = next(it for it in items if it["item_id"] == "commodity:titanium")
        self.assertEqual(com["unit"], "SCU")
        ship = next(it for it in items if it["item_id"] == "ship:argo-mole")
        self.assertEqual((ship["kind"], ship["unit"]), ("ship", "each"))

    def test_equipment_items_in_feed(self):
        import catalog
        items = catalog.feed_items(
            ["Titanium"], [],
            ["Omnisky III Cannon", "Omnisky III Cannon"])   # dup collapses
        eq = next(it for it in items if it["item_id"] == "item:omnisky-iii-cannon")
        self.assertEqual((eq["kind"], eq["unit"]), ("item", "each"))
        self.assertEqual(sum(1 for it in items if it["item_id"] == "item:omnisky-iii-cannon"), 1)
        # the equipment names also flow through build() + are searchable
        cat = catalog.build(["Titanium"], [], [], ["Omnisky III Cannon"])
        self.assertTrue(any(h["name"] == "Omnisky III Cannon" for h in catalog.search(cat, "omni")))

    def test_item_specs_ride_item_entries_only(self):
        import catalog
        specs = {"TurboDrive": {"category": "Power Plants", "size": "2",
                                "class": "Military", "grade": "C"}}
        cat = catalog.build(["Titanium"], [{"name": "Argo MOLE"}], [],
                            ["TurboDrive"], item_specs=specs)
        item = next(it for it in cat if it["item_id"] == "item:turbodrive")
        self.assertEqual(item["spec"]["grade"], "C")
        # commodities/ships never carry a spec (only kind=="item" does)
        com = next(it for it in cat if it["item_id"] == "commodity:titanium")
        ship = next(it for it in cat if it["item_id"] == "ship:argo-mole")
        self.assertNotIn("spec", com)
        self.assertNotIn("spec", ship)
        # an item with no spec entry simply carries none
        cat2 = catalog.build([], [], [], ["Mystery Gizmo"], item_specs=specs)
        self.assertNotIn("spec", cat2[0])

    def test_custom_item_and_build_override(self):
        import catalog
        cust = catalog.custom_item({"id": 7, "name": "Size 3 Shield", "kind": "component"})
        self.assertEqual(cust["item_id"], "custom:7")
        self.assertEqual(cust["unit"], "each")          # default for component
        cat = catalog.build(["Titanium"], [], [{"id": 7, "name": "Aaa Gear", "kind": "gear"}])
        self.assertEqual(cat[0]["name"], "Aaa Gear")    # sorts ahead of Titanium

    def test_search_prefix_ranks_above_contains(self):
        import catalog
        cat = catalog.build(["Titanium", "Astatine", "Quantanium"], [], [])
        hits = catalog.search(cat, "tan")
        names = [h["name"] for h in hits]
        self.assertTrue(names)
        self.assertTrue(all("tan" in n.lower() for n in names))
        self.assertEqual(len(catalog.search(cat, "", limit=2)), 2)


class InventoryRollupTests(unittest.TestCase):
    def test_rollup_sums_and_breaks_down(self):
        rows = [
            {"item_id": "commodity:titanium", "item_name": "Titanium", "unit": "SCU",
             "qty": 80, "owner_id": "A", "location": "Area18"},
            {"item_id": "commodity:titanium", "item_name": "Titanium", "unit": "SCU",
             "qty": 40, "owner_id": "B", "location": "Area18"},
            {"item_id": "commodity:titanium", "item_name": "Titanium", "unit": "SCU",
             "qty": 30, "owner_id": "A", "location": "Lorville"},
            {"item_id": "commodity:laranite", "item_name": "Laranite", "unit": "SCU",
             "qty": 10, "owner_id": "A", "location": ""},
        ]
        roll = nav_core.derive_inventory_rollup(rows)
        self.assertEqual(roll[0]["item_id"], "commodity:titanium")
        self.assertEqual(roll[0]["total"], 150)
        self.assertEqual(roll[0]["holders"], 2)         # A and B
        self.assertEqual(roll[0]["by_owner"][0], {"owner_id": "A", "qty": 110})
        self.assertEqual(roll[1]["by_location"][0]["location"], "—")

    def test_empty(self):
        self.assertEqual(nav_core.derive_inventory_rollup([]), [])

    def test_by_quality_keeps_lots_separate_best_first_unrated_last(self):
        # #151: the game stacks each quality value separately and never blends,
        # so the org rollup shows the lots it has, not one averaged number.
        rows = [
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 10, "owner_id": "A", "location": "Area18", "quality": 300},
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 5, "owner_id": "A", "location": "Area18", "quality": 900},
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 7, "owner_id": "B", "location": "Orison", "quality": None},
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 2, "owner_id": "B", "location": "Orison", "quality": 900},
        ]
        roll = nav_core.derive_inventory_rollup(rows)
        self.assertEqual(roll[0]["total"], 24)
        self.assertEqual(roll[0]["by_quality"], [
            {"quality": 900, "qty": 7}, {"quality": 300, "qty": 10},
            {"quality": None, "qty": 7}])

    def test_by_band_groups_lots_best_band_first(self):
        # #151 step 5: the org sees B8…B1 + unrated, each carrying its exact lots.
        rows = [
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 10, "owner_id": "A", "location": "Area18", "quality": 734},
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 3, "owner_id": "B", "location": "Orison", "quality": 700},
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 5, "owner_id": "B", "location": "Orison", "quality": 0},
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty": 2, "owner_id": "A", "location": "Area18", "quality": None},
        ]
        roll = nav_core.derive_inventory_rollup(rows)
        self.assertEqual([(b["band"], b["qty"]) for b in roll[0]["by_band"]],
                         [(6, 13), (1, 5), (None, 2)])
        self.assertEqual(roll[0]["by_band"][0]["lots"],
                         [{"quality": 734, "qty": 10}, {"quality": 700, "qty": 3}])

    def test_quality_band(self):
        self.assertIsNone(nav_core.quality_band(None))
        self.assertEqual([nav_core.quality_band(q) for q in (0, 1, 125, 126, 734, 1000)],
                         [1, 1, 1, 2, 6, 8])

    def test_zero_qty_holdings_stay_out_of_the_rollup(self):
        # The shell row an un-gathered goal pledge hangs off isn't org stock.
        rows = [
            {"item_id": "commodity:titanium", "item_name": "Titanium", "unit": "SCU",
             "qty": 0, "owner_id": "A", "location": "Daymar"},
            {"item_id": "commodity:titanium", "item_name": "Titanium", "unit": "SCU",
             "qty": 12, "owner_id": "B", "location": "Area18"},
        ]
        roll = nav_core.derive_inventory_rollup(rows)
        self.assertEqual(roll[0]["total"], 12)
        self.assertEqual(roll[0]["holders"], 1)
        self.assertEqual([l["location"] for l in roll[0]["by_location"]], ["Area18"])


class GoalProgressTests(unittest.TestCase):
    GOAL = {"line_items": [
        {"item_id": "commodity:titanium", "item_name": "Titanium", "unit": "SCU",
         "qty_needed": 500},
        {"item_id": "commodity:laranite", "item_name": "Laranite", "unit": "SCU",
         "qty_needed": 300},
    ]}

    def test_delivered_is_counted_per_line_and_contributor(self):
        rows = [
            {"item_id": "commodity:titanium", "qty": 100, "owner_id": "A", "delivered": 60},
            {"item_id": "commodity:titanium", "qty": 50, "owner_id": "B"},
            {"item_id": "commodity:laranite", "qty": 30, "owner_id": "B", "delivered": 30},
        ]
        p = nav_core.derive_goal_progress(self.GOAL, rows)
        ti, la = p["lines"]
        self.assertEqual((ti["delivered"], la["delivered"]), (60, 30))
        by = {c["owner_id"]: c.get("delivered", 0) for c in p["per_contributor"]}
        self.assertEqual(by, {"A": 60, "B": 30})

    def test_delivered_never_exceeds_the_stocked_part(self):
        # 100 pledged, 40 of it not gathered yet: at most 60 can be at the drop-off
        rows = [{"item_id": "commodity:titanium", "qty": 100, "short": 40,
                 "owner_id": "A", "delivered": 100}]
        p = nav_core.derive_goal_progress(self.GOAL, rows)
        self.assertEqual(p["lines"][0]["delivered"], 60)

    def test_per_line_and_overall(self):
        rows = [
            {"item_id": "commodity:titanium", "qty": 320, "owner_id": "A"},
            {"item_id": "commodity:titanium", "qty": 80, "owner_id": "B"},
            {"item_id": "commodity:laranite", "qty": 150, "owner_id": "A"},
        ]
        p = nav_core.derive_goal_progress(self.GOAL, rows)
        tit = next(l for l in p["lines"] if l["item_id"] == "commodity:titanium")
        self.assertEqual((tit["have"], tit["needed"]), (400, 500))
        self.assertEqual(tit["pct"], 80.0)
        self.assertEqual(tit["short"], 100)
        self.assertEqual(p["overall_pct"], 68.8)        # (400+150)/(500+300)
        self.assertFalse(p["is_met"])
        self.assertEqual(p["per_contributor"][0],
                         {"owner_id": "A", "qty": 470, "promised": 0})

    def test_quality_floor_counts_only_qualifying_lots(self):
        # #151 step 2: a line with min_q counts lots at/above it; under-floor qty
        # is reported as have_low (never counted); unrated counts but is flagged;
        # Q0 (station-bought) fails any floor. Lines without a floor are unchanged.
        goal = {"line_items": [
            {"item_id": "commodity:agricium", "item_name": "Agricium", "unit": "SCU",
             "qty_needed": 100, "min_q": 700},
            {"item_id": "commodity:laranite", "item_name": "Laranite", "unit": "SCU",
             "qty_needed": 50}]}
        rows = [
            {"item_id": "commodity:agricium", "qty": 40, "owner_id": "A", "quality": 850},
            {"item_id": "commodity:agricium", "qty": 30, "owner_id": "A", "quality": 300},
            {"item_id": "commodity:agricium", "qty": 20, "owner_id": "B", "quality": None},
            {"item_id": "commodity:agricium", "qty": 10, "owner_id": "B", "quality": 0},
            {"item_id": "commodity:laranite", "qty": 50, "owner_id": "B", "quality": 5},
        ]
        p = nav_core.derive_goal_progress(goal, rows)
        agr = next(l for l in p["lines"] if l["item_id"] == "commodity:agricium")
        self.assertEqual((agr["have"], agr["have_low"], agr["unrated"]), (60, 40, 20))
        self.assertEqual(agr["pct"], 60.0)
        self.assertEqual(agr["min_q"], 700)
        lar = next(l for l in p["lines"] if l["item_id"] == "commodity:laranite")
        self.assertEqual(lar["have"], 50)
        self.assertNotIn("have_low", lar)
        self.assertFalse(p["is_met"])
        by = {c["owner_id"]: c for c in p["per_contributor"]}
        self.assertEqual((by["A"]["qty"], by["A"]["low"]), (40, 30))
        self.assertEqual((by["B"]["qty"], by["B"].get("low")), (70, 10))

    def test_lot_qualifies(self):
        self.assertTrue(nav_core.lot_qualifies(None, 700))     # unrated passes
        self.assertTrue(nav_core.lot_qualifies(5, 0))          # no floor
        self.assertTrue(nav_core.lot_qualifies(0, None))
        self.assertFalse(nav_core.lot_qualifies(0, 1))         # station-bought fails
        self.assertTrue(nav_core.lot_qualifies(700, 700))
        self.assertFalse(nav_core.lot_qualifies(699, 700))

    def test_oversupply_one_line_does_not_mask_shortfall(self):
        rows = [
            {"item_id": "commodity:titanium", "qty": 5000, "owner_id": "A"},  # way over
            {"item_id": "commodity:laranite", "qty": 0, "owner_id": "A"},
        ]
        p = nav_core.derive_goal_progress(self.GOAL, rows)
        self.assertEqual(p["overall_pct"], 62.5)        # 500/800, capped line
        self.assertFalse(p["is_met"])

    def test_met_when_all_lines_full(self):
        rows = [
            {"item_id": "commodity:titanium", "qty": 500, "owner_id": "A"},
            {"item_id": "commodity:laranite", "qty": 300, "owner_id": "B"},
        ]
        p = nav_core.derive_goal_progress(self.GOAL, rows)
        self.assertEqual(p["overall_pct"], 100.0)
        self.assertTrue(p["is_met"])

    def test_pledges_count_toward_fill_but_are_reported_apart(self):
        # `short` on a contribution = pledged, not yet gathered. It still fills the
        # goal (a promise is what the board is for) but never passes as stock.
        rows = [
            {"item_id": "commodity:titanium", "qty": 300, "owner_id": "A"},
            {"item_id": "commodity:titanium", "qty": 200, "owner_id": "B", "short": 200},
            {"item_id": "commodity:laranite", "qty": 300, "owner_id": "A", "short": 50},
        ]
        p = nav_core.derive_goal_progress(self.GOAL, rows)
        tit = next(l for l in p["lines"] if l["item_id"] == "commodity:titanium")
        self.assertEqual((tit["have"], tit["promised"], tit["on_hand"]), (500, 200, 300))
        self.assertTrue(p["is_met"])                    # pledged still counts as filled
        by = {c["owner_id"]: c for c in p["per_contributor"]}
        self.assertEqual((by["B"]["qty"], by["B"]["promised"]), (200, 200))
        self.assertEqual((by["A"]["qty"], by["A"]["promised"]), (600, 50))

    def test_a_short_larger_than_the_contribution_is_clamped(self):
        rows = [{"item_id": "commodity:titanium", "qty": 100, "owner_id": "A", "short": 999}]
        p = nav_core.derive_goal_progress(self.GOAL, rows)
        tit = next(l for l in p["lines"] if l["item_id"] == "commodity:titanium")
        self.assertEqual((tit["promised"], tit["on_hand"]), (100, 0))

    def test_no_line_items_is_not_met(self):
        p = nav_core.derive_goal_progress({"line_items": []}, [])
        self.assertEqual(p["overall_pct"], 100.0)       # vacuous need → 100%
        self.assertFalse(p["is_met"])                   # but an empty goal isn't "met"


class AuctionStateTests(unittest.TestCase):
    NOW = datetime(2026, 6, 25, 12, 0, tzinfo=timezone.utc)

    def _auction(self, **over):
        a = {"mode": "auction", "status": "open", "start_price": 100,
             "buyout_auec": None, "ends_at": "2026-06-25T18:00:00+00:00"}
        a.update(over)
        return a

    def _bid(self, oid, bidder, amount, created_at, status="active"):
        return {"id": oid, "bidder_id": bidder, "amount_auec": amount,
                "status": status, "created_at": created_at}

    def test_high_bid_and_next_min(self):
        offers = [self._bid(1, "A", 100, "2026-06-25T10:00:00+00:00"),
                  self._bid(2, "B", 250, "2026-06-25T10:05:00+00:00")]
        s = nav_core.derive_auction_state(self._auction(), offers, self.NOW)
        self.assertEqual((s["high_bid"], s["high_bidder"]), (250, "B"))
        self.assertEqual(s["bid_count"], 2)
        self.assertEqual(s["next_min_bid"], 251)
        self.assertFalse(s["is_closed"])

    def test_next_min_is_start_price_with_no_bids(self):
        s = nav_core.derive_auction_state(self._auction(start_price=150), [], self.NOW)
        self.assertIsNone(s["high_bid"])
        self.assertEqual(s["next_min_bid"], 150)

    def test_equal_amount_ties_to_earliest(self):
        offers = [self._bid(1, "A", 200, "2026-06-25T10:00:00+00:00"),
                  self._bid(2, "B", 200, "2026-06-25T10:05:00+00:00")]
        s = nav_core.derive_auction_state(self._auction(), offers, self.NOW)
        self.assertEqual(s["high_bidder"], "A")          # earliest holds the lead

    def test_withdrawn_and_lost_bids_ignored(self):
        offers = [self._bid(1, "A", 500, "2026-06-25T10:00:00+00:00", "withdrawn"),
                  self._bid(2, "B", 300, "2026-06-25T10:05:00+00:00", "lost"),
                  self._bid(3, "C", 200, "2026-06-25T10:06:00+00:00")]
        s = nav_core.derive_auction_state(self._auction(), offers, self.NOW)
        self.assertEqual((s["high_bid"], s["high_bidder"]), (200, "C"))
        self.assertEqual(s["bid_count"], 1)

    def test_buyout_short_circuits_before_end(self):
        offers = [self._bid(1, "A", 300, "2026-06-25T10:00:00+00:00"),
                  self._bid(2, "B", 1000, "2026-06-25T10:05:00+00:00")]   # >= buyout
        s = nav_core.derive_auction_state(
            self._auction(buyout_auec=1000), offers, self.NOW)
        self.assertTrue(s["bought_out"])
        self.assertTrue(s["is_closed"])                  # closed though ends_at is future
        self.assertEqual((s["winner_id"], s["winning_amount"]), ("B", 1000))

    def test_buyout_winner_is_earliest_to_hit_it(self):
        offers = [self._bid(1, "A", 1200, "2026-06-25T10:00:00+00:00"),
                  self._bid(2, "B", 1500, "2026-06-25T10:05:00+00:00")]
        s = nav_core.derive_auction_state(
            self._auction(buyout_auec=1000), offers, self.NOW)
        self.assertEqual(s["winner_id"], "A")            # first past the buyout wins

    def test_closes_and_picks_winner_at_end_time(self):
        offers = [self._bid(1, "A", 100, "2026-06-25T10:00:00+00:00"),
                  self._bid(2, "B", 250, "2026-06-25T10:05:00+00:00")]
        past = datetime(2026, 6, 25, 19, 0, tzinfo=timezone.utc)   # after ends_at
        s = nav_core.derive_auction_state(self._auction(), offers, past)
        self.assertTrue(s["time_up"])
        self.assertTrue(s["is_closed"])
        self.assertEqual((s["winner_id"], s["winning_amount"]), ("B", 250))

    def test_expired_with_no_bids_has_no_winner(self):
        past = datetime(2026, 6, 25, 19, 0, tzinfo=timezone.utc)
        s = nav_core.derive_auction_state(self._auction(), [], past)
        self.assertTrue(s["is_closed"])
        self.assertIsNone(s["winner_id"])

    def test_terminal_status_is_closed(self):
        s = nav_core.derive_auction_state(
            self._auction(status="completed"), [], self.NOW)
        self.assertTrue(s["is_closed"])


class TradeTerminalCrosswalkTests(unittest.TestCase):
    """nav_core.match_terminals resolves UEX commodity terminals onto routable
    nav POIs by name (the trade-route planner's placement step, #21)."""

    def _nav(self):
        nav = nav_core.NavData()

        def poi(pid, name, system="Stanton"):
            nav.pois[pid] = nav_core.Poi(
                id=pid, name=name, system=system, container_name=None, type="Station",
                local_km=None, global_m=(float(pid), 0.0, 0.0), latitude=None,
                longitude=None, height_m=None, qt_marker=True)

        poi(1, "Wide Forest Station (ARC-L1)")   # synth_container_pois' Lagrange fold
        poi(2, "Everus Harbor")                  # plain station, exact match
        poi(3, "Gateway Station Pyro")           # gateway, word-order flipped vs UEX
        poi(4, "Area18")                         # city
        return nav

    def _term(self, **kw):
        # Minimal UEX terminal row shape (only the fields the matcher reads).
        row = {"id": kw.get("id", 100), "type": "commodity", "star_system_name": "Stanton",
               "displayname": None, "space_station_name": None, "outpost_name": None,
               "city_name": None, "nickname": None, "name": None}
        row.update(kw)
        return row

    def test_lagrange_word_order_flip(self):
        # UEX 'ARC-L1 Wide Forest Station' -> synth 'Wide Forest Station (ARC-L1)'.
        rows = [self._term(id=1, name="Admin - ARC-L1",
                           displayname="ARC-L1 Wide Forest Station",
                           space_station_name="ARC-L1 Wide Forest Station")]
        resolved, unmatched = nav_core.match_terminals(self._nav(), rows)
        self.assertEqual(unmatched, [])
        self.assertEqual(resolved[0]["poi_id"], 1)
        self.assertEqual(resolved[0]["id"], 1)

    def test_shop_prefix_in_name_is_ignored(self):
        # The `name` field carries a shop-type prefix ('Admin - ...'); the physical
        # location must come from the place-name fields, and several shops at one
        # station all resolve to the same POI.
        rows = [self._term(id=10, name="Admin - Everus Harbor",
                           space_station_name="Everus Harbor"),
                self._term(id=11, name="Platinum Bay - Everus Harbor",
                           space_station_name="Everus Harbor")]
        resolved, unmatched = nav_core.match_terminals(self._nav(), rows)
        self.assertEqual(unmatched, [])
        self.assertEqual({r["poi_id"] for r in resolved}, {2})

    def test_gateway_word_order_flip(self):
        rows = [self._term(id=20, name="Admin - Pyro Gateway (Stanton)",
                           displayname="Pyro Gateway",
                           space_station_name="Pyro Gateway (Stanton)")]
        resolved, _ = nav_core.match_terminals(self._nav(), rows)
        self.assertEqual(resolved[0]["poi_id"], 3)

    def test_city_exact_match(self):
        rows = [self._term(id=30, name="TDD - Area18", city_name="Area18")]
        resolved, _ = nav_core.match_terminals(self._nav(), rows)
        self.assertEqual(resolved[0]["poi_id"], 4)

    def test_unresolved_terminal_is_reported_not_placed(self):
        rows = [self._term(id=40, name="Admin - Rat's Nest",
                           displayname="Rat's Nest", space_station_name="Rat's Nest")]
        resolved, unmatched = nav_core.match_terminals(self._nav(), rows)
        self.assertEqual(resolved, [])
        self.assertEqual(len(unmatched), 1)
        self.assertEqual(unmatched[0]["id"], 40)

    def test_resolved_record_shape(self):
        rows = [self._term(id=50, displayname="Everus Harbor",
                           space_station_name="Everus Harbor")]
        resolved, _ = nav_core.match_terminals(self._nav(), rows)
        self.assertEqual(set(resolved[0]), {"id", "name", "system", "poi_id", "poi_name"})
        self.assertEqual(resolved[0]["poi_name"], "Everus Harbor")


class TradeStopKindTests(unittest.TestCase):
    """nav_core.terminal_stop_kinds / stop_exclusions — which stops a ship can
    physically use (#34). A Hull-C has no landing gear: it can only moor at a
    station cargo dock."""

    def _nav(self):
        nav = nav_core.NavData()

        def poi(pid, name, system="Stanton"):
            nav.pois[pid] = nav_core.Poi(
                id=pid, name=name, system=system, container_name=None, type="Station",
                local_km=None, global_m=(float(pid), 0.0, 0.0), latitude=None,
                longitude=None, height_m=None, qt_marker=True)

        poi(1, "Everus Harbor")          # station with a cargo dock
        poi(2, "HDMS-Bezdek")            # surface outpost
        poi(3, "Gateway Station Pyro")   # gateway: dock asserted from architecture
        poi(4, "Levski")                 # planetary city that HAS a cargo dock
        poi(5, "ARC-L1 Station")         # station, no cargo dock
        return nav

    def _term(self, poi_name, *, ttype="commodity", station=0, city=0, outpost=0,
              loading_dock=0, tid=1):
        return {"id": tid, "type": ttype, "star_system_name": "Stanton",
                "displayname": poi_name, "space_station_name": poi_name if station else None,
                "city_name": poi_name if city else None,
                "outpost_name": poi_name if outpost else None,
                "id_space_station": station, "id_city": city, "id_outpost": outpost,
                "has_loading_dock": loading_dock, "nickname": None, "name": poi_name}

    def _kinds(self):
        rows = [
            self._term("Everus Harbor", station=1, loading_dock=1, tid=1),
            self._term("HDMS-Bezdek", outpost=1, tid=2),
            self._term("Gateway Station Pyro", station=1, tid=3),        # feed omits the dock
            # Levski states its dock on a NON-commodity desk only — the whole reason
            # the classifier runs over the unfiltered feed.
            self._term("Levski", city=1, tid=4),
            self._term("Levski", city=1, loading_dock=1, ttype="item", tid=5),
            self._term("ARC-L1 Station", station=1, tid=6),
        ]
        return nav_core.terminal_stop_kinds(self._nav(), rows)

    def test_places_classified_from_uex_location_ids(self):
        k = self._kinds()
        self.assertEqual(k[1]["place"], "station")
        self.assertEqual(k[2]["place"], "outpost")
        self.assertEqual(k[4]["place"], "city")

    def test_dock_flag_is_ored_across_all_terminals_at_the_stop(self):
        # Levski's commodity desk has no dock flag; its item desk does. A
        # commodity-only view would wrongly call Levski undockable.
        self.assertTrue(self._kinds()[4]["dock"])

    def test_gateway_dock_asserted_despite_missing_feed_flag(self):
        # UEX omits has_loading_dock on several gateways; every gateway has a cargo
        # deck, so architecture wins over an incomplete feed.
        self.assertTrue(self._kinds()[3]["dock"])

    def test_station_without_a_dock_is_not_dockable(self):
        k = self._kinds()
        self.assertEqual(k[5]["place"], "station")
        self.assertFalse(k[5]["dock"])

    def test_stations_mode_excludes_surface_and_city_stops(self):
        ex = nav_core.stop_exclusions(self._kinds(), "stations")
        self.assertIn(2, ex)            # outpost
        self.assertIn(4, ex)            # Levski is a planetary city...
        self.assertNotIn(1, ex)

    def test_dock_mode_keeps_a_planetary_stop_that_has_a_dock(self):
        # The two modes are independent axes, not nested: Levski is planetary but
        # dockable, so "cargo dock" keeps the stop "stations only" drops.
        ex = nav_core.stop_exclusions(self._kinds(), "dock")
        self.assertNotIn(4, ex)         # ...yet a Hull-C can dock there
        self.assertIn(2, ex)            # outpost: no dock
        self.assertIn(5, ex)            # station, but no dock

    def test_no_outposts_mode_keeps_cities(self):
        # "Stations & cities" (#44): players avoiding outposts want to stay
        # INDOORS, not to stay in orbit — a city loads through a freight
        # elevator under a roof. So this drops only the outpost, keeping the
        # city that "stations only" would have thrown out with it.
        ex = nav_core.stop_exclusions(self._kinds(), "no_outposts")
        self.assertEqual(ex, frozenset({2}))    # the surface outpost, and only it
        self.assertNotIn(4, ex)                 # Levski (city) survives
        self.assertNotIn(1, ex)                 # stations survive
        self.assertNotIn(5, ex)                 # including dockless ones

    def test_no_outposts_is_looser_than_stations_only(self):
        k = self._kinds()
        self.assertLess(len(nav_core.stop_exclusions(k, "no_outposts")),
                        len(nav_core.stop_exclusions(k, "stations")))

    def test_unclassifiable_stop_counts_as_an_outpost(self):
        # terminal_stop_kinds defaults an unknown place to "outpost" (the strict
        # case). That default must hold here too — a stop we can't vouch for is
        # not silently sold as an indoor city.
        self.assertIn(9, nav_core.stop_exclusions(
            {9: {"place": "outpost", "dock": False}}, "no_outposts"))

    def test_any_and_unknown_modes_exclude_nothing(self):
        # An unrecognized restriction must never silently drop stops.
        self.assertEqual(nav_core.stop_exclusions(self._kinds(), "any"), frozenset())
        self.assertEqual(nav_core.stop_exclusions(self._kinds(), "bogus"), frozenset())


class TradeRankingTests(unittest.TestCase):
    """nav_core.rank_trades — best buy->sell trades over the live price feed (#21
    step 2). Price points use the shape /api/trade/prices emits."""

    def _pt(self, commodity, terminal_id, poi_id, system="Stanton", buy=None,
            sell=None, scu_buy=0, scu_sell_stock=0, updated_at=None):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": system, "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": updated_at}

    def test_budget_caps_load_to_affordable(self):
        pts = [self._pt("Gold", 1, 101, buy=100), self._pt("Gold", 2, 102, sell=200)]
        out = nav_core.rank_trades(nav_core.NavData(), pts, capacity_scu=96,
                                   sort="margin", budget=1000)
        self.assertEqual(out[0]["max_scu"], 10)          # floor(1000 / 100 buy)
        self.assertEqual(out[0]["buy_cost"], 1000)
        self.assertEqual(out[0]["trade_profit"], 10 * 100)

    def test_budget_below_one_unit_drops_trade(self):
        pts = [self._pt("Gold", 1, 101, buy=100), self._pt("Gold", 2, 102, sell=200)]
        out = nav_core.rank_trades(nav_core.NavData(), pts, capacity_scu=96, budget=50)
        self.assertEqual(out[0]["max_scu"], None)        # can't afford a single SCU

    def test_max_age_drops_stale_and_undated_points(self):
        now = 1_000_000.0
        fresh = [self._pt("Gold", 1, 101, buy=100, updated_at=now - 3600),
                 self._pt("Gold", 2, 102, sell=200, updated_at=now - 3600)]
        self.assertEqual(len(nav_core.rank_trades(nav_core.NavData(), fresh,
                         max_age_s=7200, now_ts=now)), 1)
        stale = [self._pt("Gold", 1, 101, buy=100, updated_at=now - 99999),
                 self._pt("Gold", 2, 102, sell=200, updated_at=now - 3600)]
        self.assertEqual(nav_core.rank_trades(nav_core.NavData(), stale,
                         max_age_s=7200, now_ts=now), [])
        undated = [self._pt("Gold", 1, 101, buy=100),          # updated_at None
                   self._pt("Gold", 2, 102, sell=200, updated_at=now)]
        self.assertEqual(nav_core.rank_trades(nav_core.NavData(), undated,
                         max_age_s=7200, now_ts=now), [])

    def test_pairs_buy_low_sell_high(self):
        pts = [self._pt("Gold", 1, 101, buy=100),    # buy here for 100
               self._pt("Gold", 2, 102, sell=180),   # best sell
               self._pt("Gold", 3, 103, sell=150)]   # weaker sell
        out = nav_core.rank_trades(nav_core.NavData(), pts, sort="margin")
        self.assertEqual(out[0]["profit_per_scu"], 80)
        self.assertEqual(out[0]["sell_terminal_id"], 2)
        self.assertEqual(out[0]["buy_terminal_id"], 1)
        self.assertEqual(out[1]["profit_per_scu"], 50)

    def test_no_positive_margin_returns_empty(self):
        pts = [self._pt("Gold", 1, 101, buy=200), self._pt("Gold", 2, 102, sell=150)]
        self.assertEqual(nav_core.rank_trades(nav_core.NavData(), pts), [])

    def test_same_dock_is_not_a_trade(self):
        pts = [self._pt("Gold", 1, 101, buy=100), self._pt("Gold", 2, 101, sell=200)]
        self.assertEqual(nav_core.rank_trades(nav_core.NavData(), pts), [])

    def test_min_margin_filter(self):
        pts = [self._pt("Gold", 1, 101, buy=100), self._pt("Gold", 2, 102, sell=140)]
        self.assertEqual(nav_core.rank_trades(nav_core.NavData(), pts, min_margin=50), [])
        self.assertEqual(len(nav_core.rank_trades(nav_core.NavData(), pts, min_margin=40)), 1)

    def test_commodity_filter(self):
        pts = [self._pt("Gold", 1, 101, buy=100), self._pt("Gold", 2, 102, sell=200),
               self._pt("Iron", 3, 103, buy=10), self._pt("Iron", 4, 104, sell=90)]
        out = nav_core.rank_trades(nav_core.NavData(), pts, commodity="Iron")
        self.assertEqual({r["commodity"] for r in out}, {"Iron"})

    def test_system_filter_excludes_cross_system_pairs(self):
        pts = [self._pt("Gold", 1, 101, system="Stanton", buy=100),
               self._pt("Gold", 2, 102, system="Pyro", sell=300)]
        self.assertEqual(nav_core.rank_trades(nav_core.NavData(), pts, system="Stanton"), [])

    def test_capacity_clamps_to_supply_and_demand(self):
        pts = [self._pt("Gold", 1, 101, buy=100, scu_buy=30),
               self._pt("Gold", 2, 102, sell=200, scu_sell_stock=50)]
        out = nav_core.rank_trades(nav_core.NavData(), pts, capacity_scu=96, sort="margin")
        self.assertEqual(out[0]["max_scu"], 30)          # min(96, 30, 50)
        self.assertEqual(out[0]["trade_profit"], 30 * 100)
        self.assertEqual(out[0]["buy_cost"], 30 * 100)

    def test_unknown_stock_does_not_clamp(self):
        pts = [self._pt("Gold", 1, 101, buy=100), self._pt("Gold", 2, 102, sell=200)]
        out = nav_core.rank_trades(nav_core.NavData(), pts, capacity_scu=96, sort="margin")
        self.assertEqual(out[0]["max_scu"], 96)          # 0 stock = unknown, hold caps it

    def test_per_hour_folds_in_travel_and_capacity(self):
        # Two real Stanton space POIs -> travel_cost yields a finite leg + ETA.
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:2]
        a, b = spc[0], spc[1]
        pts = [self._pt("Gold", 1, a.id, buy=100, scu_buy=100),
               self._pt("Gold", 2, b.id, sell=300, scu_sell_stock=100)]
        out = nav_core.rank_trades(NAV, pts, capacity_scu=96, sort="per_hour")
        self.assertEqual(len(out), 1)
        self.assertIsNotNone(out[0]["distance_m"])
        self.assertGreater(out[0]["profit_per_hour"], 0)


class TradeSolverTests(unittest.TestCase):
    """nav_core.plan_trade_route + cost_trade_legs — the multi-leg trade solver
    and manual coster (#21 step 3). Uses three real Stanton space POIs so the
    reused travel_cost yields finite legs."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0, updated_at=None):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": updated_at}

    def _prices(self):
        # Gold: buy @A 100 -> sell @B 300.  Iron: buy @B 50 -> sell @C 200.
        return [self._pt("Gold", 1, self.A, buy=100, scu_buy=500),
                self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500),
                self._pt("Iron", 3, self.B, buy=50, scu_buy=500),
                self._pt("Iron", 4, self.C, sell=200, scu_sell_stock=500)]

    def test_auto_chains_two_legs(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="profit")
        s = plan["summary"]
        self.assertTrue(s["feasible"])
        self.assertEqual(s["legs"], 2)
        # (300-100)*100 + (200-50)*100
        self.assertEqual(s["total_profit"], 35000)
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Gold", "Iron"})

    def test_buying_where_you_just_sold_merges_the_stop(self):
        # Sell Gold at B then buy Iron at B -> B is one physical stop, not two.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="profit")
        self.assertEqual(plan["summary"]["stops"], 3)   # A(buy) B(sell+buy) C(sell)

    def test_filtered_mode_restricts_commodities(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, commodities=["Gold"], sort="profit")
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Gold"})

    def test_max_stops_caps_legs(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=2, sort="profit")
        self.assertEqual(plan["summary"]["legs"], 1)    # max_stops//2

    def test_excluded_stop_is_dropped_from_both_ends(self):
        # C is unusable (say: a surface outpost, and we're flying a Hull-C). The Iron
        # leg sells at C, so it must vanish — leaving only the Gold leg.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="profit",
            exclude_poi_ids=frozenset({self.C}))
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Gold"})
        for lg in plan["legs"]:
            self.assertNotIn(self.C, (lg["buy_poi_id"], lg["sell_poi_id"]))

    def test_excluding_every_stop_is_infeasible_not_a_bad_route(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="profit",
            exclude_poi_ids=frozenset({self.A, self.B, self.C}))
        self.assertFalse(plan["summary"]["feasible"])
        self.assertEqual(plan["legs"], [])

    def test_held_cargo_is_never_sold_at_an_unusable_stop(self):
        # The regression that matters: a re-plan must not route a Hull-C to a stop it
        # can't dock at just because that's where the buyer is. B is the only Gold
        # buyer; excluding it must strand the cargo loudly, not sell it there anyway.
        # (Contrast avoid_poi_ids, which the held-sell leg deliberately ignores — you
        # can run a pirate blockade, but you cannot land a Hull-C on a moon.)
        held = {"commodity": "Gold", "scu": 100, "buy_price": 100}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, held=held, max_stops=6,
            exclude_poi_ids=frozenset({self.B}))
        self.assertEqual(plan["legs"], [])
        self.assertIn("STOPS", plan["summary"]["reason"])

    def test_held_cargo_still_sells_at_a_usable_stop(self):
        held = {"commodity": "Gold", "scu": 100, "buy_price": 100}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, held=held, max_stops=6,
            exclude_poi_ids=frozenset({self.C}))
        self.assertTrue(plan["legs"])
        self.assertEqual(plan["legs"][0]["sell_poi_id"], self.B)
        self.assertTrue(plan["legs"][0]["held"])

    def test_no_trades_is_infeasible(self):
        losing = [self._pt("Gold", 1, self.A, buy=300, scu_buy=500),
                  self._pt("Gold", 2, self.B, sell=100, scu_sell_stock=500)]
        plan = nav_core.plan_trade_route(NAV, losing, 100, start_id=self.A)
        self.assertFalse(plan["summary"]["feasible"])
        self.assertEqual(plan["legs"], [])

    def test_start_ref_reports_origin(self):
        plan = nav_core.plan_trade_route(NAV, self._prices(), 100, start_id=self.A)
        self.assertEqual(plan["start"]["id"], self.A)

    def test_manual_costs_given_legs(self):
        legs = [{"commodity": "Gold", "buy_terminal_id": 1, "sell_terminal_id": 2},
                {"commodity": "Iron", "buy_terminal_id": 3, "sell_terminal_id": 4}]
        plan = nav_core.cost_trade_legs(
            NAV, self._prices(), legs, 100, start_id=self.A)
        self.assertEqual(plan["summary"]["legs"], 2)
        self.assertEqual(plan["summary"]["total_profit"], 35000)

    def test_manual_honors_scu_cap(self):
        legs = [{"commodity": "Gold", "buy_terminal_id": 1, "sell_terminal_id": 2, "scu": 10}]
        plan = nav_core.cost_trade_legs(NAV, self._prices(), legs, 100, start_id=self.A)
        self.assertEqual(plan["legs"][0]["scu"], 10)
        self.assertEqual(plan["summary"]["total_profit"], 2000)   # (300-100)*10

    def test_manual_rejects_unknown_terminal(self):
        legs = [{"commodity": "Gold", "buy_terminal_id": 999, "sell_terminal_id": 2}]
        with self.assertRaises(ValueError):
            nav_core.cost_trade_legs(NAV, self._prices(), legs, 100, start_id=self.A)

    def test_budget_caps_solver_capital(self):
        # Gold buy @100: budget 3000 affords 30 SCU even though the 100-SCU hold
        # and 500-SCU supply would allow more -> peak capital never exceeds budget.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, budget=3000, sort="profit")
        self.assertTrue(plan["summary"]["feasible"])
        self.assertLessEqual(plan["summary"]["peak_capital"], 3000)
        gold = next(lg for lg in plan["legs"] if lg["commodity"] == "Gold")
        self.assertEqual(gold["scu"], 30)                # floor(3000 / 100)

    def test_summary_splits_deadhead_and_loaded_time(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit")
        s = plan["summary"]
        self.assertIn("deadhead_time_s", s)
        self.assertIn("loaded_time_s", s)
        self.assertGreater(s["loaded_time_s"], 0)
        self.assertGreaterEqual(s["deadhead_time_s"], 0)
        # move time (deadhead + loaded) plus dwell must reconcile with the total.
        self.assertAlmostEqual(
            s["total_time_s"],
            s["deadhead_time_s"] + s["loaded_time_s"] + 2 * nav_core.STOP_DWELL_S * s["legs"])
        self.assertTrue(0 <= s["loaded_pct"] <= 100)

    def test_legs_carry_price_freshness(self):
        now = 1_000_000.0
        prices = [self._pt("Gold", 1, self.A, buy=100, scu_buy=500, updated_at=now - 10),
                  self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500, updated_at=now - 20)]
        plan = nav_core.plan_trade_route(NAV, prices, 100, start_id=self.A, sort="profit")
        lg = plan["legs"][0]
        self.assertEqual(lg["buy_updated_at"], now - 10)
        self.assertEqual(lg["sell_updated_at"], now - 20)
        self.assertEqual(plan["summary"]["oldest_updated_at"], now - 20)

    def test_max_age_filters_solver_candidates(self):
        now = 1_000_000.0
        prices = self._prices()
        for p in prices:                                 # make the Gold sell stale
            p["updated_at"] = now if p["terminal_id"] != 2 else now - 99999
        plan = nav_core.plan_trade_route(
            NAV, prices, 100, start_id=self.A, sort="profit",
            max_age_s=7200, now_ts=now)
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Iron"})

    def test_route_score_penalizes_empty_flight(self):
        # Equal profit, different empty-hold time: weight>1 must rank the fuller
        # (less deadhead) route higher; weight 1 leaves both objectives unchanged.
        low = {"total_profit": 1000, "total_time_s": 4000, "deadhead_time_s": 500}
        high = {"total_profit": 1000, "total_time_s": 4000, "deadhead_time_s": 2000}
        self.assertEqual(nav_core._route_score(low, "profit", 1.0), 1000)
        self.assertGreater(nav_core._route_score(low, "profit", 3.0),
                           nav_core._route_score(high, "profit", 3.0))
        base = nav_core._route_score(low, "per_hour", 1.0)
        self.assertAlmostEqual(base, 1000 / (4000 / 3600.0))
        self.assertGreater(nav_core._route_score(low, "per_hour", 3.0),
                           nav_core._route_score(high, "per_hour", 3.0))


class TradeReturnTests(unittest.TestCase):
    """Return on capital (#43): profit ÷ buy cost, per leg and per route, plus
    the minimum-return floor. Uses the same three-POI fixture as the solver
    tests, with a cheap high-return trade against a rich low-return one."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": 500 if buy else 0,
                "scu_sell_stock": 500 if sell else 0, "updated_at": None}

    def _prices(self):
        # Waste: 10 -> 30 = +20/SCU on 10 capital = 200% return, but only 2,000
        # aUEC on a 100 SCU hold. Gold: 1000 -> 1300 = +300/SCU = 30% return,
        # and 30,000 aUEC. The whole point of the feature is that these are
        # different questions.
        return [self._pt("Waste", 1, self.A, buy=10),
                self._pt("Waste", 2, self.B, sell=30),
                self._pt("Gold", 3, self.A, buy=1000),
                self._pt("Gold", 4, self.B, sell=1300)]

    def test_helper_is_profit_over_cost(self):
        # The real trade from the 2026-08-02 capture: 3,408 -> 5,559.
        self.assertEqual(nav_core.trade_return_pct(3408, 5559 - 3408), 63.1)
        self.assertEqual(nav_core.trade_return_pct(100, 30), 30.0)

    def test_helper_is_scale_invariant(self):
        # Computed from prices, so hold size / budget / supply caps can't move
        # it — that's why it's well-defined before a load is known.
        self.assertEqual(nav_core.trade_return_pct(1000, 300),
                         nav_core.trade_return_pct(1000, 300))
        for scu in (1, 50, 100):
            plan = nav_core.plan_trade_route(
                NAV, self._prices(), scu, start_id=self.A, commodities=["Gold"],
                sort="profit")
            self.assertEqual(plan["legs"][0]["return_pct"], 30.0, scu)

    def test_helper_guards(self):
        self.assertIsNone(nav_core.trade_return_pct(0, 100))     # free cargo isn't ∞%
        self.assertIsNone(nav_core.trade_return_pct(None, 100))
        self.assertIsNone(nav_core.trade_return_pct(100, None))

    def test_leg_and_route_return(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, commodities=["Gold"],
            sort="profit")
        leg = plan["legs"][0]
        self.assertEqual(leg["return_pct"], 30.0)
        self.assertEqual(leg["profit"], 30000)
        self.assertEqual(leg["buy_cost"], 100000)
        self.assertEqual(plan["summary"]["return_pct"], 30.0)

    def test_route_return_is_against_peak_not_summed_capital(self):
        # Two Gold-sized legs recycle the same aUEC, so the trader fronts one
        # hold-fill, not two. Summing the buys would halve the stated return.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit", max_stops=6)
        sm = plan["summary"]
        self.assertGreater(len(plan["legs"]), 1)
        self.assertEqual(sm["return_pct"],
                         round(100.0 * sm["total_profit"] / sm["peak_capital"], 1))

    def test_floor_drops_low_return_trades(self):
        # 30% Gold is out at a 50% floor; 200% Waste survives — even though Gold
        # is by far the richer trade in absolute aUEC.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit", max_stops=6,
            min_return_pct=50)
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Waste"})

    def test_floor_boundary_is_inclusive(self):
        # "minimum 30%" must keep a 30.0% trade, not round it out.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, commodities=["Gold"],
            sort="profit", min_return_pct=30)
        self.assertTrue(plan["legs"])

    def test_no_floor_keeps_everything(self):
        for floor in (None, 0):
            plan = nav_core.plan_trade_route(
                NAV, self._prices(), 100, start_id=self.A, sort="profit",
                max_stops=6, min_return_pct=floor)
            self.assertIn("Gold", {lg["commodity"] for lg in plan["legs"]}, floor)

    def test_impossible_floor_is_infeasible(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            min_return_pct=10_000)
        self.assertFalse(plan["summary"]["feasible"])
        self.assertEqual(plan["legs"], [])

    def test_held_leg_has_no_return(self):
        # Sunk cargo: buy_cost is 0, so there's no capital for this leg to be a
        # return on. None, not a number computed off what was already spent.
        held = {"commodity": "Gold", "scu": 100, "buy_price": 1000}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, held=held, max_stops=2)
        self.assertTrue(plan["legs"][0]["held"])
        self.assertIsNone(plan["legs"][0]["return_pct"])

    def test_held_leg_carries_the_size_its_cargo_is_boxed_in(self):
        # No box PLAN on a held leg (it's bought and boxed already), but the size
        # is still true and the sell kiosk prices per container (#46) — so the
        # sell step can ask for the number actually on the screen.
        held = {"commodity": "Gold", "scu": 100, "buy_price": 1000, "box_size": 24}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, held=held, max_stops=2)
        leg = plan["legs"][0]
        self.assertTrue(leg["held"])
        self.assertIsNone(leg["box"])
        self.assertEqual(leg["box_size"], 24)

    def test_floor_survives_into_the_replan_continuation(self):
        held = {"commodity": "Gold", "scu": 100, "buy_price": 1000}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, held=held, max_stops=6,
            min_return_pct=50)
        cont = [lg for lg in plan["legs"] if not lg.get("held")]
        self.assertTrue(cont)
        self.assertEqual({lg["commodity"] for lg in cont}, {"Waste"})

    def test_sort_by_return_picks_the_ratio_not_the_money(self):
        # Waste is 200% on pocket change; Gold is 30% on ten times the aUEC.
        # 'return' must take Waste — that IS what maximizing return on capital
        # means, and it's why the UI warns to watch TOTAL PROFIT beside it.
        by_return = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="return")
        self.assertEqual({lg["commodity"] for lg in by_return["legs"]}, {"Waste"})
        by_profit = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="profit")
        self.assertIn("Gold", {lg["commodity"] for lg in by_profit["legs"]})
        # ...and the two objectives really do disagree in opposite directions.
        self.assertGreater(by_return["summary"]["return_pct"],
                           by_profit["summary"]["return_pct"])
        self.assertGreater(by_profit["summary"]["total_profit"],
                           by_return["summary"]["total_profit"])

    def test_return_mode_refuses_a_route_diluting_leg(self):
        # The regression that motivated the greedy accept test: taking Waste
        # (200% on 1k) then chaining Gold (30% on 100k) raises peak capital for
        # the whole route and drops it to 32%. A ratio objective must stop, even
        # though Gold is a fine trade and there's stop budget left over.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="return")
        self.assertEqual([lg["commodity"] for lg in plan["legs"]], ["Waste"])
        self.assertEqual(plan["summary"]["return_pct"], 200.0)

    def test_return_mode_still_chains_non_diluting_legs(self):
        # ...but a second leg at the same capital is pure gain: more profit, same
        # denominator. Stopping short would be just as wrong as over-chaining.
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        prices = self._prices() + [
            self._pt("Scrap", 7, self.B, buy=10), self._pt("Scrap", 8, self.C, sell=30)]
        plan = nav_core.plan_trade_route(
            NAV, prices, 100, start_id=self.A, max_stops=6, sort="return")
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Waste", "Scrap"})
        self.assertEqual(plan["summary"]["return_pct"], 400.0)   # 4000 profit / 1000 peak

    def test_unknown_sort_still_means_per_hour(self):
        # Same rule as the other filters: an unrecognized value falls back to the
        # default objective rather than silently becoming a new one.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="bogus")
        self.assertTrue(plan["summary"]["feasible"])

    def test_route_score_return_mode(self):
        low = {"total_profit": 1000, "total_time_s": 4000, "deadhead_time_s": 500,
               "return_pct": 40.0}
        high = {"total_profit": 1000, "total_time_s": 4000, "deadhead_time_s": 500,
                "return_pct": 90.0}
        self.assertEqual(nav_core._route_score(low, "return", 1.0), 40.0)
        self.assertGreater(nav_core._route_score(high, "return", 1.0),
                           nav_core._route_score(low, "return", 1.0))
        # Missing return (no capital at risk) scores 0, never crashes.
        self.assertEqual(nav_core._route_score({"total_profit": 5, "total_time_s": 1,
                                                "deadhead_time_s": 0}, "return", 1.0), 0.0)

    def test_rank_trades_sort_by_return(self):
        rows = nav_core.rank_trades(NAV, self._prices(), capacity_scu=100,
                                    sort="return")
        self.assertEqual([r["commodity"] for r in rows], ["Waste", "Gold"])

    def test_rank_trades_floor_and_field(self):
        rows = nav_core.rank_trades(NAV, self._prices(), capacity_scu=100,
                                    sort="margin")
        self.assertEqual({r["commodity"]: r["return_pct"] for r in rows},
                         {"Gold": 30.0, "Waste": 200.0})
        # The two floors answer different questions and both apply.
        only_rich = nav_core.rank_trades(NAV, self._prices(), capacity_scu=100,
                                         sort="margin", min_margin=100)
        self.assertEqual([r["commodity"] for r in only_rich], ["Gold"])
        only_return = nav_core.rank_trades(NAV, self._prices(), capacity_scu=100,
                                           sort="margin", min_return_pct=50)
        self.assertEqual([r["commodity"] for r in only_return], ["Waste"])

    # --- return on the BANKROLL (#44 fix) -----------------------------------
    # The v0.92.0 live regression: 'return' + a 100k max spend produced a
    # 115-aUEC Waste loop at 874% — the best ratio on DEPLOYED capital, useless
    # on the money the player actually brought. With a budget the denominator
    # becomes the constant bankroll, so under-deployment stops winning.

    def test_bankroll_return_picks_the_money_not_the_ratio(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6,
            sort="return", budget=100_000)
        self.assertIn("Gold", {lg["commodity"] for lg in plan["legs"]})
        sm = plan["summary"]
        self.assertEqual(sm["return_on_budget_pct"],
                         round(100.0 * sm["total_profit"]
                               / max(sm["peak_capital"], 100_000), 1))

    def test_bankroll_return_keeps_chaining_positive_legs(self):
        # A constant denominator restores profit-mode monotonicity: any
        # positive leg improves the route, so the no-budget early-stop must
        # NOT fire and Waste chains alongside Gold instead of excluding it.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6,
            sort="return", budget=100_000)
        self.assertEqual({lg["commodity"] for lg in plan["legs"]},
                         {"Waste", "Gold"})

    def test_bankroll_return_readout_divides_by_the_budget(self):
        # A route that deploys less than the bankroll reads the honest smaller
        # multiple: 32k profit is 32% of the 100k fronted but 3.2% of a 1M
        # bankroll. Both figures ship — return_pct stays deployed-capital.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6,
            sort="return", budget=1_000_000)
        sm = plan["summary"]
        self.assertEqual(sm["return_on_budget_pct"],
                         round(100.0 * sm["total_profit"] / 1_000_000, 1))
        self.assertEqual(sm["return_pct"],
                         round(100.0 * sm["total_profit"] / sm["peak_capital"], 1))
        self.assertLess(sm["return_on_budget_pct"], sm["return_pct"])

    def test_no_budget_summary_has_no_bankroll_field(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="return")
        self.assertNotIn("return_on_budget_pct", plan["summary"])

    def test_route_score_return_with_budget(self):
        lowcap = {"total_profit": 1000, "deadhead_time_s": 0,
                  "peak_capital": 500, "return_pct": 200.0}
        bigcap = {"total_profit": 30000, "deadhead_time_s": 0,
                  "peak_capital": 100_000, "return_pct": 30.0}
        # Without a bankroll the ratio wins; with one, the money does.
        self.assertGreater(nav_core._route_score(lowcap, "return", 1.0),
                           nav_core._route_score(bigcap, "return", 1.0))
        self.assertGreater(nav_core._route_score(bigcap, "return", 1.0, budget=100_000),
                           nav_core._route_score(lowcap, "return", 1.0, budget=100_000))

    def test_rank_trades_bankroll_return_ranks_by_run_profit(self):
        rows = nav_core.rank_trades(NAV, self._prices(), capacity_scu=100,
                                    sort="return", budget=100_000)
        self.assertEqual([r["commodity"] for r in rows], ["Gold", "Waste"])


class TradeSortOrderingTests(unittest.TestCase):
    """Cross-sort ordering guarantee (#45, user-reported live inversion: the
    per-hour sort returned 389k/hr while the profit sort's route ran 489k/hr).
    Each sort must meet or beat the other sorts ON ITS OWN METRIC. _solve_route
    makes this structural by pooling chains built under every leg-scoring
    heuristic and ranking the superset by the requested objective — so the
    guarantee holds on any data, not just where one greedy happens to
    converge."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:4]
        cls.A, cls.B, cls.C, cls.D = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": 500 if buy else 0,
                "scu_sell_stock": 500 if sell else 0, "updated_at": None}

    def _prices(self):
        # A spread of shapes so the per-mode greedies genuinely diverge: a fat
        # ratio on pocket change, a rich slow hauler, and two middling chains.
        return [self._pt("Waste", 1, self.A, buy=10),
                self._pt("Waste", 2, self.B, sell=30),
                self._pt("Gold", 3, self.A, buy=1000),
                self._pt("Gold", 4, self.D, sell=1400),
                self._pt("Meds", 5, self.B, buy=200),
                self._pt("Meds", 6, self.C, sell=290),
                self._pt("Scrap", 7, self.C, buy=40),
                self._pt("Scrap", 8, self.D, sell=70)]

    def _plans(self, budget=None):
        return {sort: nav_core.plan_trade_route(
                    NAV, self._prices(), 100, start_id=self.A, max_stops=8,
                    sort=sort, budget=budget)["summary"]
                for sort in ("per_hour", "profit", "return")}

    def test_each_sort_wins_its_own_metric(self):
        for budget in (None, 100_000):
            sms = self._plans(budget)
            ph = {k: (v.get("profit_per_hour") or 0) for k, v in sms.items()}
            pf = {k: v["total_profit"] for k, v in sms.items()}
            self.assertGreaterEqual(ph["per_hour"], max(ph.values()), budget)
            self.assertGreaterEqual(pf["profit"], max(pf.values()), budget)

    def test_return_sort_wins_its_own_metric(self):
        # No bankroll: the deployed-capital ratio. With one: the bankroll
        # multiple (which every summary carries once a budget is passed).
        sms = self._plans()
        rp = {k: (v.get("return_pct") or 0) for k, v in sms.items()}
        self.assertGreaterEqual(rp["return"], max(rp.values()))
        sms = self._plans(100_000)
        rb = {k: (v.get("return_on_budget_pct") or 0) for k, v in sms.items()}
        self.assertGreaterEqual(rb["return"], max(rb.values()))


class TradeLegalityTests(unittest.TestCase):
    """nav_core commodity legality filter (#42): plan over the whole market,
    legal goods only, or contraband only. Same three-POI fixture as the solver
    tests, with a WiDoW leg (buy @A -> sell @C) alongside legal Gold."""

    ILLICIT = frozenset({"widow"})

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": None}

    def _prices(self):
        return [self._pt("Gold", 1, self.A, buy=100, scu_buy=500),
                self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500),
                self._pt("WiDoW", 5, self.A, buy=200, scu_buy=500),
                self._pt("WiDoW", 6, self.C, sell=900, scu_sell_stock=500)]

    def _plan(self, legality, **kw):
        return nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, max_stops=6, sort="profit",
            legality=legality, illicit=self.ILLICIT, **kw)

    def test_predicate_truth_table(self):
        allows = nav_core.legality_allows
        for mode in ("any", "", None, "nonsense"):
            self.assertTrue(allows("WiDoW", mode, self.ILLICIT))
        self.assertFalse(allows("WiDoW", "legal", self.ILLICIT))
        self.assertTrue(allows("Gold", "legal", self.ILLICIT))
        self.assertTrue(allows("WiDoW", "illicit", self.ILLICIT))
        self.assertFalse(allows("Gold", "illicit", self.ILLICIT))
        # Case and stray whitespace come from the feed, not the player.
        self.assertFalse(allows("  widow ", "legal", self.ILLICIT))

    def test_unknown_commodity_counts_as_legal(self):
        # A commodity the flag feed doesn't list must never vanish from a
        # legal-only plan — and must not be guessed into the contraband set.
        self.assertTrue(nav_core.legality_allows("Quantanium", "legal", self.ILLICIT))
        self.assertFalse(nav_core.legality_allows("Quantanium", "illicit", self.ILLICIT))

    def test_no_flags_loaded_degrades_safely(self):
        # Feed missing: legal plans the whole market, illicit finds nothing —
        # never the reverse (which would quietly plan legal goods as "illicit").
        self.assertTrue(nav_core.legality_allows("WiDoW", "legal", frozenset()))
        self.assertFalse(nav_core.legality_allows("WiDoW", "illicit", frozenset()))

    def test_any_plans_both(self):
        self.assertEqual({lg["commodity"] for lg in self._plan("any")["legs"]},
                         {"Gold", "WiDoW"})

    def test_legal_drops_contraband(self):
        self.assertEqual({lg["commodity"] for lg in self._plan("legal")["legs"]},
                         {"Gold"})

    def test_illicit_keeps_only_contraband(self):
        self.assertEqual({lg["commodity"] for lg in self._plan("illicit")["legs"]},
                         {"WiDoW"})

    def test_illicit_with_no_contraband_market_is_infeasible(self):
        # Not "fall back to legal goods": say there's no run to make.
        plan = nav_core.plan_trade_route(
            NAV, [p for p in self._prices() if p["commodity"] == "Gold"], 100,
            start_id=self.A, legality="illicit", illicit=self.ILLICIT)
        self.assertFalse(plan["summary"]["feasible"])
        self.assertEqual(plan["legs"], [])

    def test_legality_stacks_with_the_commodity_filter(self):
        # Orthogonal axes: picking WiDoW in filtered mode and then asking for
        # legal-only leaves nothing, rather than one silently beating the other.
        self.assertEqual(self._plan("legal", commodities=["WiDoW"])["legs"], [])
        self.assertEqual(
            {lg["commodity"] for lg in self._plan("illicit", commodities=["WiDoW"])["legs"]},
            {"WiDoW"})

    def test_held_contraband_still_gets_a_buyer_under_legal(self):
        # The guarantee that makes legality a preference rather than a wall:
        # switching to LEGAL mid-run must not strand the WiDoW already aboard.
        # (Same reasoning as avoid_poi_ids, opposite of the #34 stop exclusion.)
        held = {"commodity": "WiDoW", "scu": 100, "buy_price": 200}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, held=held, max_stops=6,
            legality="legal", illicit=self.ILLICIT)
        self.assertTrue(plan["legs"])
        self.assertEqual(plan["legs"][0]["commodity"], "WiDoW")
        self.assertTrue(plan["legs"][0]["held"])
        # ...while the continuation it chains obeys the new preference.
        self.assertNotIn("WiDoW", {lg["commodity"] for lg in plan["legs"][1:]})


class TradeDangerAvoidTests(unittest.TestCase):
    """nav_core pirate danger-board avoidance (#24): the avoid_poi_ids / avoid_pairs
    solver filter and the trade_avoid_sets / trade_leg_warnings pure helpers. Reuses
    the Gold A->B, Iron B->C fixture from the solver tests."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": None}

    def _prices(self):
        return [self._pt("Gold", 1, self.A, buy=100, scu_buy=500),
                self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500),
                self._pt("Iron", 3, self.B, buy=50, scu_buy=500),
                self._pt("Iron", 4, self.C, sell=200, scu_sell_stock=500)]

    # --- trade_avoid_sets ---------------------------------------------------
    def test_avoid_sets_split_point_and_lane(self):
        warnings = [{"kind": "point", "anchor_a_poi": self.A, "anchor_b_poi": None},
                    {"kind": "lane", "anchor_a_poi": self.B, "anchor_b_poi": self.C}]
        pois, pairs = nav_core.trade_avoid_sets(warnings)
        self.assertEqual(pois, frozenset({self.A}))
        self.assertEqual(pairs, frozenset({frozenset({self.B, self.C})}))

    def test_avoid_sets_skip_unanchored_and_degenerate(self):
        warnings = [{"kind": "point", "anchor_a_poi": None, "anchor_b_poi": None},
                    {"kind": "lane", "anchor_a_poi": self.A, "anchor_b_poi": None},
                    {"kind": "lane", "anchor_a_poi": self.A, "anchor_b_poi": self.A}]
        self.assertEqual(nav_core.trade_avoid_sets(warnings), (frozenset(), frozenset()))

    def test_avoid_sets_empty_input(self):
        self.assertEqual(nav_core.trade_avoid_sets(None), (frozenset(), frozenset()))
        self.assertEqual(nav_core.trade_avoid_sets([]), (frozenset(), frozenset()))

    # --- avoid in the solver ------------------------------------------------
    def test_avoid_poi_drops_every_trade_touching_it(self):
        # B is Gold's sell and Iron's buy — warning at B kills both trades.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_poi_ids={self.B})
        self.assertEqual(plan["legs"], [])

    def test_avoid_poi_keeps_unaffected_trades(self):
        # C is only Iron's sell — warning at C drops Iron, Gold A->B survives.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_poi_ids={self.C})
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Gold"})

    def test_avoid_pair_drops_only_the_snared_lane(self):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_pairs={frozenset({self.B, self.C})})
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Gold"})

    def test_no_avoid_matches_baseline(self):
        base = nav_core.plan_trade_route(NAV, self._prices(), 100,
                                         start_id=self.A, sort="profit")
        same = nav_core.plan_trade_route(NAV, self._prices(), 100, start_id=self.A,
                                         sort="profit", avoid_poi_ids=None, avoid_pairs=None)
        self.assertEqual(same["summary"]["total_profit"], base["summary"]["total_profit"])
        self.assertEqual(len(same["legs"]), len(base["legs"]))

    # --- trade_leg_warnings -------------------------------------------------
    def test_leg_warnings_point_touches_an_endpoint(self):
        leg = {"buy_poi_id": self.A, "sell_poi_id": self.B}
        w = {"id": 1, "kind": "point", "anchor_a_poi": self.B, "anchor_b_poi": None,
             "severity": "deadly"}
        self.assertEqual([h["id"] for h in nav_core.trade_leg_warnings(leg, [w])], [1])

    def test_leg_warnings_lane_needs_both_endpoints(self):
        leg = {"buy_poi_id": self.A, "sell_poi_id": self.B}
        exact = {"id": 1, "kind": "lane", "anchor_a_poi": self.B, "anchor_b_poi": self.A,
                 "severity": "active"}   # same pair, order-independent
        partial = {"id": 2, "kind": "lane", "anchor_a_poi": self.A, "anchor_b_poi": self.C,
                   "severity": "active"}  # shares only A -> no transit modeling in v1
        self.assertEqual([h["id"] for h in nav_core.trade_leg_warnings(leg, [exact, partial])], [1])

    def test_leg_warnings_deadliest_first(self):
        leg = {"buy_poi_id": self.A, "sell_poi_id": self.B}
        ws = [{"id": 1, "kind": "point", "anchor_a_poi": self.A, "severity": "sighted"},
              {"id": 2, "kind": "point", "anchor_a_poi": self.B, "severity": "deadly"}]
        self.assertEqual([h["id"] for h in nav_core.trade_leg_warnings(leg, ws)], [2, 1])

    def test_leg_warnings_none_when_untouched(self):
        leg = {"buy_poi_id": self.A, "sell_poi_id": self.B}
        w = {"id": 1, "kind": "point", "anchor_a_poi": self.C, "severity": "deadly"}
        self.assertEqual(nav_core.trade_leg_warnings(leg, [w]), [])


class TradeStockTests(unittest.TestCase):
    """Stock reports (#21): the buy-side avoid_buys solver filter and the
    stock_avoid_buys / trade_leg_stock pure helpers. Reuses the Gold A->B,
    Iron B->C fixture from the danger-avoid tests."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": None}

    def _prices(self):
        return [self._pt("Gold", 1, self.A, buy=100, scu_buy=500),
                self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500),
                self._pt("Iron", 3, self.B, buy=50, scu_buy=500),
                self._pt("Iron", 4, self.C, sell=200, scu_sell_stock=500)]

    # --- stock_avoid_buys ---------------------------------------------------
    def test_avoid_buys_from_out_reports_only(self):
        reports = [{"poi_id": self.A, "commodity": "GOLD", "kind": "out"},
                   {"poi_id": self.B, "commodity": "Iron", "kind": "low", "scu": 10},
                   {"poi_id": None, "commodity": "Gold", "kind": "out"},
                   {"poi_id": self.C, "commodity": "", "kind": "out"}]
        self.assertEqual(nav_core.stock_avoid_buys(reports),
                         frozenset({(self.A, "gold")}))

    def test_avoid_buys_empty_input(self):
        self.assertEqual(nav_core.stock_avoid_buys(None), frozenset())
        self.assertEqual(nav_core.stock_avoid_buys([]), frozenset())

    # --- avoid_buys in the solver -------------------------------------------
    def test_out_report_drops_only_that_buy(self):
        # Gold's buy at A reported out -> Gold gone; Iron (buys at B) survives.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_buys={(self.A, "gold")})
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Iron"})

    def test_out_report_does_not_block_selling_there(self):
        # A Gold report anchored at B touches only Gold's *sell* end — nothing
        # buys Gold at B, so both trades survive untouched.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_buys={(self.B, "gold")})
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Gold", "Iron"})

    def test_replan_threads_avoid_buys(self):
        # No held cargo -> replan degrades to plan; the filter must still apply.
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_buys={(self.A, "gold")})
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Iron"})

    def test_no_avoid_buys_matches_baseline(self):
        base = nav_core.plan_trade_route(NAV, self._prices(), 100,
                                         start_id=self.A, sort="profit")
        same = nav_core.plan_trade_route(NAV, self._prices(), 100, start_id=self.A,
                                         sort="profit", avoid_buys=None)
        self.assertEqual(same["summary"]["total_profit"], base["summary"]["total_profit"])
        self.assertEqual(len(same["legs"]), len(base["legs"]))

    # --- trade_leg_stock ----------------------------------------------------
    def test_leg_stock_matches_buy_end_and_commodity_only(self):
        leg = {"buy_poi_id": self.A, "sell_poi_id": self.B, "commodity": "Gold"}
        rs = [{"poi_id": self.A, "commodity": "gold", "kind": "low", "created": 1},
              {"poi_id": self.B, "commodity": "Gold", "kind": "out", "created": 2},
              {"poi_id": self.A, "commodity": "Iron", "kind": "out", "created": 3}]
        hits = nav_core.trade_leg_stock(leg, rs)
        self.assertEqual([h["kind"] for h in hits], ["low"])

    def test_leg_stock_out_ranks_before_low(self):
        leg = {"buy_poi_id": self.A, "sell_poi_id": self.B, "commodity": "Gold"}
        rs = [{"poi_id": self.A, "commodity": "Gold", "kind": "low", "created": 5},
              {"poi_id": self.A, "commodity": "Gold", "kind": "out", "created": 1}]
        self.assertEqual([h["kind"] for h in nav_core.trade_leg_stock(leg, rs)],
                         ["out", "low"])

    def test_leg_stock_safe_on_missing_anchor(self):
        self.assertEqual(nav_core.trade_leg_stock({"commodity": "Gold"}, [
            {"poi_id": self.A, "commodity": "Gold", "kind": "out"}]), [])
        self.assertEqual(nav_core.trade_leg_stock(
            {"buy_poi_id": self.A, "commodity": "Gold"}, None), [])

    # --- demand side (sell end) ----------------------------------------------
    def test_avoid_sets_split_by_side(self):
        reports = [{"poi_id": self.A, "commodity": "Gold", "kind": "out"},  # legacy: supply
                   {"poi_id": self.B, "commodity": "Gold", "kind": "out", "side": "demand"},
                   {"poi_id": self.C, "commodity": "Iron", "kind": "low", "side": "demand"}]
        self.assertEqual(nav_core.stock_avoid_buys(reports),
                         frozenset({(self.A, "gold")}))
        self.assertEqual(nav_core.stock_avoid_sells(reports),
                         frozenset({(self.B, "gold")}))

    def test_no_demand_drops_only_that_sell(self):
        # Gold's sell at B reported not buying -> Gold gone; Iron (which BUYS at
        # B and sells at C) survives untouched.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_sells={(self.B, "gold")})
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Iron"})

    def test_no_demand_does_not_block_buying_there(self):
        # An Iron demand report at B touches only a *sell* that doesn't exist
        # there (Iron sells at C) — both trades survive.
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit",
            avoid_sells={(self.B, "iron")})
        self.assertEqual({lg["commodity"] for lg in plan["legs"]}, {"Gold", "Iron"})

    def test_replan_held_cargo_avoids_no_demand_buyer(self):
        # Held Gold aboard; B pays best but was just reported not buying —
        # the held-cargo sell leg must route to the lesser buyer C instead.
        prices = self._prices() + [self._pt("Gold", 5, self.C, sell=250,
                                            scu_sell_stock=500)]
        held = {"commodity": "Gold", "scu": 50, "buy_price": 100}
        free = nav_core.replan_trade_route(
            NAV, prices, 100, start_id=self.A, sort="profit", held=held)
        self.assertEqual(free["legs"][0]["sell_poi_id"], self.B)   # baseline: best price
        steered = nav_core.replan_trade_route(
            NAV, prices, 100, start_id=self.A, sort="profit", held=held,
            avoid_sells={(self.B, "gold")})
        self.assertEqual(steered["legs"][0]["sell_poi_id"], self.C)

    def test_replan_held_cargo_unsellable_when_all_buyers_reported(self):
        held = {"commodity": "Gold", "scu": 50, "buy_price": 100}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 100, start_id=self.A, sort="profit", held=held,
            avoid_sells={(self.B, "gold")})       # B is Gold's only buyer
        self.assertEqual(plan["legs"], [])
        self.assertIn("no known buyer", plan["summary"]["reason"])

    def test_leg_stock_demand_matches_sell_end_only(self):
        leg = {"buy_poi_id": self.A, "sell_poi_id": self.B, "commodity": "Gold"}
        rs = [{"poi_id": self.B, "commodity": "Gold", "kind": "out",
               "side": "demand", "created": 1},
              {"poi_id": self.A, "commodity": "Gold", "kind": "out",
               "side": "demand", "created": 2},   # demand report at the BUY end: inert
              {"poi_id": self.B, "commodity": "Gold", "kind": "low",
               "created": 3}]                     # supply report at the SELL end: inert
        hits = nav_core.trade_leg_stock(leg, rs)
        self.assertEqual([(h["side"], h["poi_id"]) for h in hits],
                         [("demand", self.B)])


class TradeReplanTests(unittest.TestCase):
    """nav_core.replan_trade_route — mid-run re-solve from the live position,
    carrying forward sunk (bought-not-sold) cargo (#21 step 5). Uses real Stanton
    space POIs so the reused travel_cost yields finite legs."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:4]
        cls.A, cls.B, cls.C, cls.D = (p.id for p in spc)
        cls.posA = next(p for p in NAV.pois.values() if p.id == cls.A).global_m

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": None}

    def test_no_held_cargo_is_a_plain_replan(self):
        prices = [self._pt("Gold", 1, self.A, buy=100, scu_buy=500),
                  self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500)]
        plan = nav_core.replan_trade_route(NAV, prices, 100, start_pos=self.posA,
                                           held=None, sort="profit")
        self.assertTrue(plan["summary"]["feasible"])
        self.assertFalse(any(lg.get("held") for lg in plan["legs"]))

    def test_held_cargo_sold_first_at_richest_buyer(self):
        # Holding 40 SCU of Gold bought @100; two buyers, the richer one wins.
        prices = [self._pt("Gold", 2, self.B, sell=250, scu_sell_stock=500),
                  self._pt("Gold", 3, self.C, sell=300, scu_sell_stock=500)]
        held = {"commodity": "Gold", "scu": 40, "buy_price": 100}
        plan = nav_core.replan_trade_route(NAV, prices, 100, start_pos=self.posA,
                                           held=held, sort="profit")
        first = plan["legs"][0]
        self.assertTrue(first["held"])
        self.assertEqual(first["commodity"], "Gold")
        self.assertEqual(first["scu"], 40)
        self.assertEqual(first["buy_cost"], 0)             # already paid — sunk
        self.assertIsNone(first["to_buy"])                 # no empty approach to a buy
        self.assertEqual(first["sell_price"], 300)         # richest reachable buyer
        self.assertEqual(first["profit"], (300 - 100) * 40)
        self.assertEqual(plan["summary"]["carried_commodity"], "Gold")
        self.assertEqual(plan["summary"]["carried_scu"], 40)

    def test_held_sell_then_chains_more_trades(self):
        # After offloading Gold at C, an Iron trade (buy@C -> sell@D) chains on.
        prices = [self._pt("Gold", 2, self.C, sell=300, scu_sell_stock=500),
                  self._pt("Iron", 3, self.C, buy=50, scu_buy=500),
                  self._pt("Iron", 4, self.D, sell=200, scu_sell_stock=500)]
        held = {"commodity": "Gold", "scu": 40, "buy_price": 100}
        plan = nav_core.replan_trade_route(NAV, prices, 100, start_pos=self.posA,
                                           held=held, sort="profit")
        self.assertTrue(plan["legs"][0]["held"])
        self.assertGreaterEqual(len(plan["legs"]), 2)
        self.assertIn("Iron", {lg["commodity"] for lg in plan["legs"]})

    def test_held_leg_uses_no_forward_capital(self):
        # peak_capital across the route ignores the sunk buy (buy already paid).
        prices = [self._pt("Gold", 2, self.C, sell=300, scu_sell_stock=500)]
        held = {"commodity": "Gold", "scu": 40, "buy_price": 100}
        plan = nav_core.replan_trade_route(NAV, prices, 100, start_pos=self.posA,
                                           held=held, sort="profit")
        self.assertEqual(plan["summary"]["peak_capital"], 0)

    def test_unsellable_held_cargo_reports_reason(self):
        # Nobody buys Platinum -> the hold can't be cleared -> infeasible w/ reason.
        prices = [self._pt("Iron", 3, self.C, buy=50, scu_buy=500),
                  self._pt("Iron", 4, self.D, sell=200, scu_sell_stock=500)]
        held = {"commodity": "Platinum", "scu": 40, "buy_price": 100}
        plan = nav_core.replan_trade_route(NAV, prices, 100, start_pos=self.posA, held=held)
        self.assertFalse(plan["summary"]["feasible"])
        self.assertIn("Platinum", plan["summary"]["reason"])
        self.assertEqual(plan["legs"], [])


class TradeLegRealizedTests(unittest.TestCase):
    """nav_core.trade_leg_realized — realized profit from entered actuals, falling
    back to the plan when a side (or the whole leg) was left unentered (#21 step 5,
    actual-figures pass)."""

    def _leg(self, **over):
        base = {"buy_price": 100, "sell_price": 300, "scu": 40, "profit": 8000}
        base.update(over)
        return base

    def test_no_actuals_returns_planned(self):
        self.assertEqual(nav_core.trade_leg_realized(self._leg()), 8000)

    def test_full_actuals_override(self):
        # bought 40 @110, sold 40 @320 -> (320-110)*40
        leg = self._leg(actual_buy_price=110, actual_buy_scu=40,
                        actual_sell_price=320, actual_sell_scu=40)
        self.assertEqual(nav_core.trade_leg_realized(leg), (320 - 110) * 40)

    def test_partial_actuals_fall_back_per_side(self):
        # only the sell was entered (got 350); buy falls back to planned 100/40.
        leg = self._leg(actual_sell_price=350)
        self.assertEqual(nav_core.trade_leg_realized(leg), 350 * 40 - 100 * 40)

    def test_actual_scu_only(self):
        # moved only 25 SCU (short fill); prices planned.
        leg = self._leg(actual_buy_scu=25, actual_sell_scu=25)
        self.assertEqual(nav_core.trade_leg_realized(leg), (300 - 100) * 25)

    def test_held_leg_buy_falls_back_to_sunk_price(self):
        # held cargo: no actual buy entered -> sunk buy_price/scu; sell actual given.
        leg = self._leg(held=True, buy_price=100, actual_sell_price=280, actual_sell_scu=40)
        self.assertEqual(nav_core.trade_leg_realized(leg), 280 * 40 - 100 * 40)

    def test_topup_lots_add_their_own_realized(self):
        # Primary planned (8000) + Iron lot planned ((200-50)*100) + Copper lot
        # with sell actuals (110*8 - 100*10). A lot's buy figures ARE actuals.
        leg = self._leg(extras=[
            {"commodity": "Iron", "scu": 100, "buy_price": 50, "sell_price": 200},
            {"commodity": "Copper", "scu": 10, "buy_price": 100, "sell_price": 120,
             "actual_sell_price": 110, "actual_sell_scu": 8}])
        self.assertEqual(nav_core.trade_leg_realized(leg),
                         8000 + (200 - 50) * 100 + (110 * 8 - 100 * 10))

    def test_lots_ride_on_top_of_primary_actuals(self):
        leg = self._leg(actual_sell_price=350,
                        extras=[{"commodity": "Iron", "scu": 10,
                                 "buy_price": 50, "sell_price": 200}])
        self.assertEqual(nav_core.trade_leg_realized(leg),
                         (350 * 40 - 100 * 40) + (200 - 50) * 10)


class TopupCandidatesTests(unittest.TestCase):
    """nav_core.topup_candidates — mid-run same-hop top-up suggestions
    (docs/trade-topup.md): buy HERE, sell at the leg's destination, sized to
    the FREE hold. No routing: every candidate shares the leg's travel, so
    richest-profit order is profit-per-hour order by construction."""

    A, B, C = 11, 22, 33

    def _pt(self, commodity, tid, poi, buy=None, sell=None,
            scu_buy=500, scu_sell_stock=500):
        return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                "scu_buy": scu_buy if buy else 0,
                "scu_sell_stock": scu_sell_stock if sell else 0,
                "updated_at": None}

    def _prices(self):
        return [
            self._pt("Iron", 1, self.A, buy=50),
            self._pt("Iron", 2, self.B, sell=200),
            self._pt("Copper", 3, self.A, buy=100),
            self._pt("Copper", 4, self.B, sell=120),
            # Sells only somewhere else — never a same-hop suggestion.
            self._pt("Gold", 5, self.A, buy=100),
            self._pt("Gold", 6, self.C, sell=400),
            # Negative margin on this hop — dropped.
            self._pt("Waste", 7, self.A, buy=10),
            self._pt("Waste", 8, self.B, sell=5),
        ]

    def _rows(self, free=1000, prices=None, **kw):
        args = dict(buy_poi_id=self.A, sell_poi_id=self.B)
        args.update(kw)
        return nav_core.topup_candidates(prices if prices is not None
                                         else self._prices(), free, **args)

    def test_same_hop_positive_margin_only_richest_first(self):
        rows = self._rows()
        self.assertEqual([r["commodity"] for r in rows], ["Iron", "Copper"])
        self.assertEqual(rows[0]["max_scu"], 500)          # supply-capped
        self.assertEqual(rows[0]["trade_profit"], (200 - 50) * 500)

    def test_free_hold_caps_the_fill(self):
        self.assertEqual(self._rows(free=40)[0]["max_scu"], 40)

    def test_no_free_hold_no_rows(self):
        self.assertEqual(self._rows(free=0), [])

    def test_excluded_commodities_dropped(self):
        rows = self._rows(exclude={"iron"})
        self.assertEqual([r["commodity"] for r in rows], ["Copper"])

    def test_stock_reports_steer_each_side(self):
        rows = self._rows(avoid_buys=frozenset({(self.A, "iron")}))
        self.assertEqual([r["commodity"] for r in rows], ["Copper"])
        rows = self._rows(avoid_sells=frozenset({(self.B, "copper")}))
        self.assertEqual([r["commodity"] for r in rows], ["Iron"])

    def test_legality_filters(self):
        illicit = frozenset({"iron"})
        rows = self._rows(legality="legal", illicit=illicit)
        self.assertEqual([r["commodity"] for r in rows], ["Copper"])
        rows = self._rows(legality="illicit", illicit=illicit)
        self.assertEqual([r["commodity"] for r in rows], ["Iron"])

    def test_return_floor_applies(self):
        # Iron returns 300% on capital, Copper 20% — a 50% floor drops Copper.
        rows = self._rows(min_return_pct=50)
        self.assertEqual([r["commodity"] for r in rows], ["Iron"])

    def test_best_desk_per_side_wins(self):
        prices = [self._pt("Iron", 1, self.A, buy=60),
                  self._pt("Iron", 9, self.A, buy=50),        # cheaper desk here
                  self._pt("Iron", 2, self.B, sell=180),
                  self._pt("Iron", 10, self.B, sell=200)]     # richer desk there
        rows = self._rows(free=100, prices=prices)
        self.assertEqual((rows[0]["buy_price"], rows[0]["sell_price"]), (50, 200))

    def test_box_policy_snaps_the_fill(self):
        # Same #46 discipline as the planners: a hand-loaded top-up is quoted
        # in whole containers (505 -> 21 x 24), never as loose SCU.
        prices = [self._pt("Iron", 1, self.A, buy=50, scu_buy=505),
                  self._pt("Iron", 2, self.B, sell=200, scu_sell_stock=505)]
        rows = self._rows(free=505, prices=prices,
                          box=nav_core.box_policy(loading="hand"))
        self.assertEqual(rows[0]["max_scu"], 504)
        self.assertEqual(rows[0]["box"]["size"], 24)


class TradeReplanMultiHeldTests(unittest.TestCase):
    """replan_trade_route with a LIST of held lots (top-up cargo aboard,
    docs/trade-topup.md): every lot gets its own held sell leg, chained
    greedily; a buyer-less lot strands BY NAME while the rest still plans."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:4]
        cls.A, cls.B, cls.C, cls.D = (p.id for p in spc)
        cls.posA = next(p for p in NAV.pois.values() if p.id == cls.A).global_m

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": None}

    def test_every_lot_gets_a_held_sell_leg(self):
        prices = [self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500),
                  self._pt("Iron", 3, self.C, sell=200, scu_sell_stock=500)]
        held = [{"commodity": "Gold", "scu": 40, "buy_price": 100, "box_size": 24},
                {"commodity": "Iron", "scu": 60, "buy_price": 50}]
        plan = nav_core.replan_trade_route(NAV, prices, 100, start_pos=self.posA,
                                           held=held, sort="profit")
        held_legs = [lg for lg in plan["legs"] if lg.get("held")]
        self.assertEqual({lg["commodity"] for lg in held_legs}, {"Gold", "Iron"})
        by = {lg["commodity"]: lg for lg in held_legs}
        self.assertEqual(by["Gold"]["box_size"], 24)       # #46 stamp survives
        self.assertEqual(by["Gold"]["buy_cost"], 0)        # sunk — no forward capital
        self.assertEqual(plan["summary"]["carried_scu"], 100)
        self.assertNotIn("stranded_held", plan["summary"])

    def test_single_dict_still_works(self):
        prices = [self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500)]
        plan = nav_core.replan_trade_route(
            NAV, prices, 100, start_pos=self.posA,
            held={"commodity": "Gold", "scu": 40, "buy_price": 100}, sort="profit")
        self.assertTrue(plan["legs"][0]["held"])
        self.assertEqual(plan["summary"]["carried_commodity"], "Gold")

    def test_buyerless_lot_strands_by_name_while_the_rest_plans(self):
        prices = [self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=500)]
        held = [{"commodity": "Gold", "scu": 40, "buy_price": 100},
                {"commodity": "Platinum", "scu": 10, "buy_price": 500}]
        plan = nav_core.replan_trade_route(NAV, prices, 100, start_pos=self.posA,
                                           held=held, sort="profit")
        self.assertEqual([lg["commodity"] for lg in plan["legs"] if lg.get("held")],
                         ["Gold"])
        self.assertEqual(plan["summary"]["stranded_held"], ["Platinum"])

    def test_all_stranded_names_every_lot_in_the_reason(self):
        plan = nav_core.replan_trade_route(
            NAV, [], 100, start_pos=self.posA,
            held=[{"commodity": "Gold", "scu": 40, "buy_price": 100},
                  {"commodity": "Iron", "scu": 10, "buy_price": 50}])
        self.assertFalse(plan["summary"]["feasible"])
        self.assertIn("Gold", plan["summary"]["reason"])
        self.assertIn("Iron", plan["summary"]["reason"])


class TradeMixedLoadTests(unittest.TestCase):
    """Plan-time mixed loads (docs/trade-topup.md §PR 2): _trade_bundle_candidates
    fills a stop's hold across several commodities per (buy, sell) POI pair, and
    plan_trade_route(cargo='mixed') ranks lanes on the bundle. The equivalence
    obligation — a small hold degenerates to the single-commodity plan — is
    pinned here."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:4]
        cls.A, cls.B, cls.C, cls.D = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0, updated_at=None):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": updated_at}

    def _capped_pair(self):
        # A->B: three supply-capped commodities on the same lane. Margins:
        # Gold 200 (cap 100), Iron 150 (cap 150), Copper 50 (uncapped).
        return [self._pt("Gold", 1, self.A, buy=100, scu_buy=100),
                self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=1000),
                self._pt("Iron", 3, self.A, buy=50, scu_buy=150),
                self._pt("Iron", 4, self.B, sell=200, scu_sell_stock=1000),
                self._pt("Copper", 5, self.A, buy=20),
                self._pt("Copper", 6, self.B, sell=70)]

    def test_bundle_fills_the_hold_across_commodities(self):
        rows = nav_core._trade_bundle_candidates(self._capped_pair(), 500)
        # Superset pool: the three single rows plus one bundle row for the pair
        # (a route may still ping-pong the lane with single fills).
        self.assertEqual(len(rows), 4)
        bundles = [r for r in rows if r.get("lots")]
        self.assertEqual(len(bundles), 1)
        self.assertIs(rows[0], bundles[0])             # richest row, so it sorts first
        r = bundles[0]
        # Richest margin first: 100 Gold + 150 Iron + 250 Copper = full hold.
        self.assertEqual(r["commodity"], "Iron")       # richest LOT is primary: 150*150
        self.assertEqual(r["max_scu"], 500)
        self.assertEqual(r["trade_profit"], 100 * 200 + 150 * 150 + 250 * 50)
        self.assertEqual(r["buy_cost"], 100 * 100 + 150 * 50 + 250 * 20)
        self.assertEqual(r["primary"], {"scu": 150, "profit": 22500, "buy_cost": 7500})
        lots = {x["commodity"]: x for x in r["lots"]}
        self.assertEqual(set(lots), {"Gold", "Copper"})
        self.assertEqual(lots["Gold"]["scu"], 100)     # its own supply cap held
        self.assertEqual(lots["Copper"]["scu"], 250)   # the remaining hold
        self.assertEqual(lots["Gold"]["profit"], 20000)
        # Bundle return: total profit over total capital.
        self.assertEqual(r["return_pct"],
                         round(100.0 * r["trade_profit"] / r["buy_cost"], 1))

    def test_small_hold_degenerates_to_the_single_pool(self):
        # Hold below every cap: every pair's fill is one full-size lot, so no
        # bundle rows emit and the mixed pool IS the single pool — which is
        # what makes the route-level equivalence structural.
        singles = nav_core._trade_candidates(self._capped_pair(), 50)
        bundles = nav_core._trade_bundle_candidates(self._capped_pair(), 50)
        self.assertEqual(bundles, singles)

    def test_small_hold_plans_identically_to_single(self):
        # The equivalence obligation, at route level, on both objectives.
        for sort in ("profit", "per_hour"):
            single = nav_core.plan_trade_route(
                NAV, self._capped_pair(), 50, start_id=self.A, sort=sort)
            mixed = nav_core.plan_trade_route(
                NAV, self._capped_pair(), 50, start_id=self.A, sort=sort,
                cargo="mixed")
            self.assertEqual(single["legs"], mixed["legs"])
            self.assertEqual(single["summary"], mixed["summary"])

    def test_bundled_lane_beats_a_single_great_commodity(self):
        # The headline scenario: lane A->B has four mediocre supply-capped
        # commodities; lane C->D has one great one, also capped. Single mode
        # ranks per commodity and picks the C->D lane; mixed sees the bundle.
        prices = [self._pt("W1", 1, self.A, buy=10, scu_buy=100),
                  self._pt("W1", 2, self.B, sell=110, scu_sell_stock=1000),
                  self._pt("W2", 3, self.A, buy=10, scu_buy=100),
                  self._pt("W2", 4, self.B, sell=110, scu_sell_stock=1000),
                  self._pt("W3", 5, self.A, buy=10, scu_buy=100),
                  self._pt("W3", 6, self.B, sell=110, scu_sell_stock=1000),
                  self._pt("W4", 7, self.A, buy=10, scu_buy=100),
                  self._pt("W4", 8, self.B, sell=110, scu_sell_stock=1000),
                  self._pt("Gem", 9, self.C, buy=100, scu_buy=120),
                  self._pt("Gem", 10, self.D, sell=250, scu_sell_stock=1000)]
        single = nav_core.plan_trade_route(NAV, prices, 400, start_id=self.A,
                                           max_stops=2, sort="profit")
        mixed = nav_core.plan_trade_route(NAV, prices, 400, start_id=self.A,
                                          max_stops=2, sort="profit", cargo="mixed")
        # Single: best one commodity moves 120 Gem = 18,000. Mixed: the A->B
        # bundle moves 4 × 100 × 100 = 40,000.
        self.assertEqual(single["legs"][0]["commodity"], "Gem")
        self.assertEqual(single["summary"]["total_profit"], 18000)
        self.assertEqual(mixed["summary"]["total_profit"], 40000)
        leg = mixed["legs"][0]
        self.assertEqual(len(leg["lots"]), 3)
        self.assertEqual(leg["bundle"]["scu"], 400)
        self.assertEqual(leg["bundle"]["profit"], 40000)
        # The leg's own figures are the primary lot's, not the bundle's.
        self.assertEqual(leg["scu"], 100)
        self.assertEqual(leg["profit"], 10000)

    def test_budget_refill_prefers_return_per_auec(self):
        # Wallet binds, not the hold: margin order buys 100 Gold (margin 200,
        # cost 10,000) and is broke; return order buys 500 Copper (margin 50 on
        # cost 20) for 25,000 profit on the same 10,000 aUEC.
        prices = [self._pt("Gold", 1, self.A, buy=100, scu_buy=1000),
                  self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=1000),
                  self._pt("Copper", 3, self.A, buy=20, scu_buy=1000),
                  self._pt("Copper", 4, self.B, sell=70, scu_sell_stock=1000)]
        rows = nav_core._trade_bundle_candidates(prices, 500, budget=10_000)
        # Both fills degenerate to one lot here (the wallet dies on whichever
        # commodity leads), so no bundle row emits — but the richest row the
        # pool offers must be the return-ordered pick, not the margin one.
        r = rows[0]
        self.assertEqual(r["commodity"], "Copper")
        self.assertEqual(r["max_scu"], 500)
        self.assertEqual(r["trade_profit"], 25_000)
        self.assertLessEqual(r["buy_cost"], 10_000)

    def test_budget_refill_mixes_by_return_per_auec(self):
        # A true budget-bound BUNDLE: Copper's supply caps at 300, so after the
        # return-ordered fill takes all 300 (6,000 aUEC) the leftover wallet
        # buys 40 Gold — 2 lots, 23,000 profit. Margin order instead burns the
        # whole 10,000 on 100 Gold for 20,000.
        prices = [self._pt("Gold", 1, self.A, buy=100, scu_buy=1000),
                  self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=1000),
                  self._pt("Copper", 3, self.A, buy=20, scu_buy=300),
                  self._pt("Copper", 4, self.B, sell=70, scu_sell_stock=1000)]
        rows = nav_core._trade_bundle_candidates(prices, 500, budget=10_000)
        bundle = next(r for r in rows if r.get("lots"))
        self.assertEqual(bundle["trade_profit"], 300 * 50 + 40 * 200)
        self.assertEqual(bundle["buy_cost"], 300 * 20 + 40 * 100)
        self.assertEqual(bundle["commodity"], "Copper")   # richest lot is primary
        self.assertEqual(bundle["lots"][0]["commodity"], "Gold")
        self.assertEqual(bundle["lots"][0]["scu"], 40)

    def test_per_lot_filters_apply_to_lots(self):
        # Legality (#42) and the return floor (#43) each drop a would-be lot.
        prices = self._capped_pair()
        rows = nav_core._trade_bundle_candidates(
            prices, 500, legality="legal", illicit=frozenset({"copper"}))
        names = {rows[0]["commodity"]} | {x["commodity"] for x in rows[0].get("lots") or ()}
        self.assertNotIn("Copper", names)
        # Copper's return is 250% — a 300% floor drops it (and Gold's 200%),
        # leaving Iron's 300% alone as a plain single row.
        rows = nav_core._trade_bundle_candidates(prices, 500, min_return_pct=300)
        self.assertEqual([r["commodity"] for r in rows], ["Iron"])
        self.assertNotIn("lots", rows[0])

    def test_lots_are_box_snapped(self):
        # Hand-load best-fit policy: each lot's fill is whole containers.
        box = nav_core.box_policy(loading="hand")
        rows = nav_core._trade_bundle_candidates(self._capped_pair(), 505, box=box)
        r = next(x for x in rows if x.get("lots"))
        for x in [dict(scu=r["primary"]["scu"], box=r.get("box"))] + list(r["lots"]):
            plan = x.get("box") if isinstance(x, dict) else None
            if plan:
                self.assertEqual(plan["scu"], plan["boxes"] * plan["size"])

    def test_summary_totals_and_peak_capital_are_the_bundles(self):
        # One leg (max_stops=2): the bundle's 57,500 beats any single fill, and
        # the summary's profit + peak capital are the whole bundle's figures.
        plan = nav_core.plan_trade_route(NAV, self._capped_pair(), 500,
                                         start_id=self.A, sort="profit",
                                         max_stops=2, cargo="mixed")
        s = plan["summary"]
        self.assertEqual(s["legs"], 1)
        self.assertEqual(s["total_profit"], 100 * 200 + 150 * 150 + 250 * 50)
        self.assertEqual(s["peak_capital"], 100 * 100 + 150 * 50 + 250 * 20)

    def test_route_may_still_pingpong_a_lane_with_single_fills(self):
        # Superset-pool property: in profit mode with stops to spare, three
        # separate hold-fills of the same lane move MORE total SCU than one
        # bundle (67,500 vs 57,500) — mixed mode must still find that, and the
        # used-keys must stop it from ALSO selling the bundled shelves twice.
        plan = nav_core.plan_trade_route(NAV, self._capped_pair(), 500,
                                         start_id=self.A, sort="profit",
                                         max_stops=12, cargo="mixed")
        self.assertEqual(plan["summary"]["total_profit"],
                         100 * 200 + 150 * 150 + 500 * 50)
        bought = [(lg["commodity"], lg["scu"]) for lg in plan["legs"]]
        self.assertEqual(sorted(bought),
                         [("Copper", 500), ("Gold", 100), ("Iron", 150)])

    def test_replan_continuation_can_bundle(self):
        posA = next(p for p in NAV.pois.values() if p.id == self.A).global_m
        prices = self._capped_pair() + [
            self._pt("Waste", 9, self.B, sell=40, scu_sell_stock=1000)]
        plan = nav_core.replan_trade_route(
            NAV, prices, 500, start_pos=posA, sort="profit", cargo="mixed",
            held={"commodity": "Waste", "scu": 200, "buy_price": 10})
        held = [lg for lg in plan["legs"] if lg.get("held")]
        cont = [lg for lg in plan["legs"] if not lg.get("held")]
        self.assertEqual(len(held), 1)
        self.assertFalse(held[0].get("lots"))          # held cargo never re-bundles
        self.assertTrue(cont and cont[0].get("lots"))  # continuation bundles


class TradeStockOverlayTests(unittest.TestCase):
    """The org stock overlay (2026-08-23): member-stated shelf maxima
    (`stock_supply_caps`/`stock_demand_caps` off `low` reports) replace the
    feed's supply/demand figures in every fill — the Baijini Hydrogen fix,
    where a 544 SCU shelf kept planning as a 1,888 SCU money-maker and won
    the ranking on volume that didn't exist."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:4]
        cls.A, cls.B, cls.C, cls.D = (p.id for p in spc)

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Stanton", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": None}

    def _report(self, poi, commodity, side="supply", kind="low", scu=544):
        return {"poi_id": poi, "commodity": commodity, "side": side,
                "kind": kind, "scu": scu, "created": time.time()}

    def _baijini(self):
        # Hydrogen A->B: UEX claims 1,888 supply; a member found 544. The
        # honest alternative Quartz C->D moves 800 at margin 30 = 24,000.
        return [self._pt("Hydrogen", 1, self.A, buy=100, scu_buy=1888),
                self._pt("Hydrogen", 2, self.B, sell=125),
                self._pt("Quartz", 3, self.C, buy=50, scu_buy=800),
                self._pt("Quartz", 4, self.D, sell=80)]

    def test_caps_come_only_from_low_reports_with_figures(self):
        reports = [self._report(self.A, "Hydrogen", scu=544),
                   self._report(self.B, "Waste", kind="out", scu=None),
                   self._report(self.C, "Gold", scu=None),
                   self._report(self.D, "Iron", side="demand", scu=90)]
        self.assertEqual(nav_core.stock_supply_caps(reports),
                         {(self.A, "hydrogen"): 544.0})
        self.assertEqual(nav_core.stock_demand_caps(reports),
                         {(self.D, "iron"): 90.0})

    def test_capped_shelf_sizes_and_reranks_the_plan(self):
        prices = self._baijini()
        caps = nav_core.stock_supply_caps([self._report(self.A, "Hydrogen")])
        # Uncapped: the phantom 1,888 SCU of Hydrogen wins (47,200 > 24,000).
        plan = nav_core.plan_trade_route(NAV, prices, 2200, start_id=self.A,
                                         max_stops=2, sort="profit")
        self.assertEqual(plan["legs"][0]["commodity"], "Hydrogen")
        self.assertEqual(plan["legs"][0]["scu"], 1888)
        # Capped: Hydrogen re-prices at its real 544 (13,600) and Quartz's
        # honest 24,000 wins the ranking on its own — no penalty, no avoid.
        plan = nav_core.plan_trade_route(NAV, prices, 2200, start_id=self.A,
                                         max_stops=2, sort="profit",
                                         supply_caps=caps)
        self.assertEqual(plan["legs"][0]["commodity"], "Quartz")
        # …and when Hydrogen still wins (profit mode, more stops), it plans
        # at the observed size with the org provenance flagged.
        plan = nav_core.plan_trade_route(NAV, prices, 2200, start_id=self.A,
                                         max_stops=6, sort="profit",
                                         supply_caps=caps)
        hy = next(lg for lg in plan["legs"] if lg["commodity"] == "Hydrogen")
        self.assertEqual((hy["scu"], hy["supply_scu"], hy["supply_src"]),
                         (544, 544.0, "org"))

    def test_demand_cap_sizes_the_sell_end(self):
        prices = [self._pt("Gold", 1, self.A, buy=100, scu_buy=1000),
                  self._pt("Gold", 2, self.B, sell=300)]
        caps = nav_core.stock_demand_caps(
            [self._report(self.B, "Gold", side="demand", scu=120)])
        plan = nav_core.plan_trade_route(NAV, prices, 500, start_id=self.A,
                                         sort="profit", demand_caps=caps)
        self.assertEqual(plan["legs"][0]["scu"], 120)
        self.assertEqual(plan["legs"][0]["demand_src"], "org")

    def test_board_and_manual_mode_agree_with_the_planner(self):
        prices = self._baijini()
        caps = nav_core.stock_supply_caps([self._report(self.A, "Hydrogen")])
        rows = nav_core.rank_trades(NAV, prices, capacity_scu=2200,
                                    sort="per_hour", supply_caps=caps)
        hy = next(r for r in rows if r["commodity"] == "Hydrogen")
        self.assertEqual((hy["max_scu"], hy["supply_src"]), (544, "org"))
        manual = nav_core.cost_trade_legs(
            NAV, prices, [{"commodity": "Hydrogen", "buy_terminal_id": 1,
                           "sell_terminal_id": 2}], 2200, start_id=self.A,
            supply_caps=caps)
        self.assertEqual(manual["legs"][0]["scu"], 544)   # sized, never dropped

    def test_held_sell_leg_is_never_capped(self):
        # Sunk cargo must offload; a soft market takes what it takes.
        posA = next(p for p in NAV.pois.values() if p.id == self.A).global_m
        prices = [self._pt("Gold", 2, self.B, sell=300, scu_sell_stock=1000)]
        caps = nav_core.stock_demand_caps(
            [self._report(self.B, "Gold", side="demand", scu=50)])
        plan = nav_core.replan_trade_route(
            NAV, prices, 500, start_pos=posA, sort="profit", demand_caps=caps,
            held={"commodity": "Gold", "scu": 400, "buy_price": 100})
        self.assertEqual(plan["legs"][0]["scu"], 400)     # the whole load plans

    def test_refit_stop_lots_spends_the_freed_capital(self):
        # The 1M-budget scenario: at plan time the primary was expected to eat
        # ~998k, so the co-loads were sized to crumbs. The primary really cost
        # a fraction — the re-fill packs the freed budget, wallet-sequenced
        # (richest margin first, remaining funds capping each lot).
        prices = [self._pt("Waste", 3, self.A, buy=10, scu_buy=400),
                  self._pt("Waste", 4, self.B, sell=30),
                  self._pt("Copper", 5, self.A, buy=100, scu_buy=5000),
                  self._pt("Copper", 6, self.B, sell=115)]
        tight = nav_core.refit_stop_lots(
            prices, 2000, buy_poi_id=self.A, sell_poi_id=self.B,
            budget=2_000, exclude={"hydrogen"})
        self.assertEqual([(x["commodity"], x["scu"]) for x in tight],
                         [("Waste", 200)])                 # 2k buys 200 Waste
        freed = nav_core.refit_stop_lots(
            prices, 2000, buy_poi_id=self.A, sell_poi_id=self.B,
            budget=716_000, exclude={"hydrogen"})
        by = {x["commodity"]: x for x in freed}
        self.assertEqual(by["Waste"]["scu"], 400)          # its supply cap
        self.assertEqual(by["Copper"]["scu"], 1600)        # the rest of the hold
        self.assertLessEqual(sum(x["buy_cost"] for x in freed), 716_000)

    def test_refit_honors_a_filtered_runs_commodity_pick(self):
        prices = [self._pt("Waste", 3, self.A, buy=10, scu_buy=400),
                  self._pt("Waste", 4, self.B, sell=30),
                  self._pt("Copper", 5, self.A, buy=100, scu_buy=5000),
                  self._pt("Copper", 6, self.B, sell=115)]
        lots = nav_core.refit_stop_lots(
            prices, 2000, buy_poi_id=self.A, sell_poi_id=self.B,
            commodities=["Waste"], exclude=frozenset())
        self.assertEqual([x["commodity"] for x in lots], ["Waste"])


class TradeHistoryStatsTests(unittest.TestCase):
    """nav_core trade history/statistics derivations (#21 step 6): realized totals,
    quick-picks, guild aggregates, and the top-traders board over trade_runs
    blobs. POIs 0..3 resolve; 999 never does (drops stale lanes)."""

    def setUp(self):
        self.nav = _line_nav([(0, 0, 0), (10, 0, 0), (20, 0, 0), (30, 0, 0)])

    def _leg(self, commodity, b_poi, s_poi, scu, buy, sell, **over):
        """A sold-leg record shaped like _cost_route emits (terminal id == poi id
        here for simplicity)."""
        leg = {
            "commodity": commodity,
            "buy_terminal_id": b_poi, "buy_terminal": f"T{b_poi}",
            "buy_poi_id": b_poi, "buy_system": "Test",
            "sell_terminal_id": s_poi, "sell_terminal": f"T{s_poi}",
            "sell_poi_id": s_poi, "sell_system": "Test",
            "buy_price": buy, "sell_price": sell, "scu": scu,
            "profit": (sell - buy) * scu,
        }
        leg.update(over)
        return leg

    def _run(self, did, ship, legs, dist=100.0, time_s=3600.0, **extra):
        return {"discord_id": did, "ship": ship, "legs": legs,
                "leg_states": ["sold"] * len(legs),
                "summary": {"total_distance_m": dist, "total_time_s": time_s}, **extra}

    def test_realized_prefers_actuals(self):
        # planned 8000, but actual sell price 320 on 40 SCU bought @110 -> 8400.
        leg = self._leg("Gold", 0, 1, 40, 100, 300,
                        actual_buy_price=110, actual_sell_price=320)
        run = self._run("a", "Caterpillar", [leg])
        self.assertEqual(nav_core.trade_run_realized(run), (320 - 110) * 40)
        self.assertEqual(nav_core.trade_run_scu(run), 40.0)

    def test_only_sold_legs_count(self):
        legs = [self._leg("Gold", 0, 1, 40, 100, 300),
                self._leg("Iron", 1, 2, 20, 50, 90)]
        run = self._run("a", "Cat", legs)
        run["leg_states"] = ["sold", "pending"]     # 2nd not transacted yet
        self.assertEqual(nav_core.trade_run_realized(run), (300 - 100) * 40)
        self.assertEqual(nav_core.trade_run_scu(run), 40.0)

    def test_skipped_legs_never_count_as_realized(self):
        # A bailed / stock-out leg parks in 'sold' to move the cursor but was
        # never transacted — planned profit and SCU must not leak into stats.
        legs = [self._leg("Gold", 0, 1, 40, 100, 300),
                self._leg("Iron", 1, 2, 20, 50, 90, skipped=True, stockout=True)]
        run = self._run("a", "Cat", legs)          # states: all 'sold'
        self.assertEqual(nav_core.trade_run_realized(run), (300 - 100) * 40)
        self.assertEqual(nav_core.trade_run_scu(run), 40.0)

    def test_skipped_legs_dropped_on_the_stateless_fallback_too(self):
        legs = [self._leg("Gold", 0, 1, 40, 100, 300),
                self._leg("Iron", 1, 2, 20, 50, 90, skipped=True)]
        run = self._run("a", "Cat", legs)
        run["leg_states"] = ["sold"]               # mis-sized -> fallback path
        self.assertEqual(nav_core.trade_run_realized(run), (300 - 100) * 40)

    def test_run_stats_headline_and_per_hour(self):
        runs = [
            self._run("a", "Cat", [self._leg("Gold", 0, 1, 40, 100, 300)],
                      dist=1000, time_s=3600),                      # profit 8000, 1h
            self._run("a", "Cat", [self._leg("Iron", 1, 2, 10, 50, 150)],
                      dist=500, time_s=3600),                       # profit 1000, 1h
        ]
        s = nav_core.derive_trade_run_stats(runs)
        self.assertEqual(s["num_runs"], 2)
        self.assertEqual(s["total_profit"], 9000)
        self.assertEqual(s["total_scu"], 50.0)
        self.assertEqual(s["total_distance_m"], 1500.0)
        self.assertEqual(s["auec_per_hour"], 4500.0)               # 9000 / 2h

    def test_run_stats_empty(self):
        s = nav_core.derive_trade_run_stats([])
        self.assertEqual(s["num_runs"], 0)
        self.assertEqual(s["total_profit"], 0)
        self.assertIsNone(s["auec_per_hour"])

    def test_quick_picks_lanes_commodities_ships(self):
        runs = [
            self._run("a", "Caterpillar", [self._leg("Gold", 0, 1, 40, 100, 300)]),
            self._run("a", "Caterpillar", [self._leg("Gold", 0, 1, 40, 100, 300)]),
            self._run("a", "Freelancer", [self._leg("Iron", 1, 2, 20, 50, 90)]),
        ]
        picks = nav_core.derive_trade_quick_picks(self.nav, runs)
        # Gold@0->1 run twice, so it leads; carries terminals for one-click re-entry.
        self.assertEqual(picks["lanes"][0]["commodity"], "Gold")
        self.assertEqual((picks["lanes"][0]["buy_terminal_id"],
                          picks["lanes"][0]["sell_terminal_id"]), (0, 1))
        self.assertEqual(picks["lanes"][0]["count"], 2)
        self.assertEqual([c["commodity"] for c in picks["commodities"]], ["Gold", "Iron"])
        self.assertEqual(picks["commodities"][0]["scu"], 40.0)     # most-moved amount
        self.assertEqual(picks["ships"][0]["ship"], "Caterpillar")

    def test_quick_picks_drop_unresolvable_lane(self):
        runs = [self._run("a", "Cat", [self._leg("x", 0, 999, 10, 10, 20)])]
        self.assertEqual(nav_core.derive_trade_quick_picks(self.nav, runs)["lanes"], [])

    def test_held_leg_counts_commodity_not_lane(self):
        # A carried-cargo leg (re-plan) has no real buy terminal.
        leg = self._leg("Gold", None, 1, 40, 100, 300, held=True,
                        buy_terminal_id=None, buy_terminal="carried cargo")
        picks = nav_core.derive_trade_quick_picks(self.nav, [self._run("a", "Cat", [leg])])
        self.assertEqual(picks["lanes"], [])
        self.assertEqual(picks["commodities"][0]["commodity"], "Gold")

    def test_guild_stats_totals_and_boards(self):
        runs = [
            self._run("a", "Cat", [self._leg("Gold", 0, 1, 30, 100, 300)]),
            self._run("b", "Freelancer", [self._leg("Iron", 1, 2, 80, 50, 90)]),
        ]
        s = nav_core.derive_guild_trade_stats(self.nav, runs)
        self.assertEqual(s["num_runs"], 2)
        self.assertEqual(s["num_traders"], 2)
        # Iron moved 80 SCU > Gold 30, so Iron leads the commodity board.
        self.assertEqual([c["commodity"] for c in s["top_commodities"]], ["Iron", "Gold"])
        self.assertEqual({l["commodity"] for l in s["top_lanes"]}, {"Gold", "Iron"})

    def test_leaderboard_one_row_per_member(self):
        runs = [
            self._run("a", "Cat", [self._leg("Gold", 0, 1, 40, 100, 300)],
                      display_name="Ana"),
            self._run("a", "Cat", [self._leg("Gold", 0, 1, 40, 100, 300)]),
            self._run("b", "Cat", [self._leg("Iron", 1, 2, 10, 50, 150)]),
        ]
        rows = {r["discord_id"]: r for r in nav_core.derive_trade_leaderboard(runs)}
        self.assertEqual(set(rows), {"a", "b"})
        self.assertEqual(rows["a"]["num_runs"], 2)
        self.assertEqual(rows["a"]["total_profit"], 16000)
        self.assertEqual(rows["a"]["display_name"], "Ana")


def _space_poi(pid, name, xyz, system="Test", qt=True):
    """A directly-QT-able space POI at a fixed global position — the minimal
    fixture for the snare-detour geometry tests (no rotating body involved)."""
    return nav_core.Poi(
        id=pid, name=name, system=system, container_name=None, type="Station",
        local_km=None, global_m=(float(xyz[0]), float(xyz[1]), float(xyz[2])),
        latitude=None, longitude=None, height_m=None, qt_marker=qt)


def _synthetic_nav(pois, system="Test"):
    nav = nav_core.NavData()
    for p in pois:
        nav.pois[p.id] = p
    nav.systems = [system]
    nav_core.index_qt_markers(nav)
    return nav


class SegmentGeometryTests(unittest.TestCase):
    """Closed-form segment distance primitives behind snare-detour hazard tests
    (#24 v2). Known-answer cases: parallel, crossing, skew, clamped, degenerate."""

    def test_seg_point_perpendicular(self):
        self.assertAlmostEqual(
            nav_core._seg_point_dist((0, 0, 0), (10, 0, 0), (5, 5, 0)), 5.0)

    def test_seg_point_on_segment_is_zero(self):
        self.assertAlmostEqual(
            nav_core._seg_point_dist((0, 0, 0), (10, 0, 0), (5, 0, 0)), 0.0)

    def test_seg_point_clamps_past_each_end(self):
        self.assertAlmostEqual(
            nav_core._seg_point_dist((0, 0, 0), (10, 0, 0), (-5, 0, 0)), 5.0)
        self.assertAlmostEqual(
            nav_core._seg_point_dist((0, 0, 0), (10, 0, 0), (15, 0, 0)), 5.0)

    def test_seg_point_degenerate_segment(self):
        self.assertAlmostEqual(
            nav_core._seg_point_dist((0, 0, 0), (0, 0, 0), (3, 4, 0)), 5.0)

    def test_seg_seg_parallel(self):
        self.assertAlmostEqual(
            nav_core._seg_seg_dist((0, 0, 0), (10, 0, 0), (0, 5, 0), (10, 5, 0)), 5.0)

    def test_seg_seg_crossing_is_zero(self):
        self.assertAlmostEqual(
            nav_core._seg_seg_dist((0, 0, 0), (10, 0, 0), (5, -5, 0), (5, 5, 0)), 0.0)

    def test_seg_seg_skew(self):
        # seg1 along x at z=0, seg2 along y at z=4 crossing over x=5 -> gap is 4.
        self.assertAlmostEqual(
            nav_core._seg_seg_dist((0, 0, 0), (10, 0, 0), (5, -5, 4), (5, 5, 4)), 4.0)

    def test_seg_seg_clamped_endpoints(self):
        self.assertAlmostEqual(
            nav_core._seg_seg_dist((0, 0, 0), (10, 0, 0), (20, 0, 0), (20, 10, 0)), 10.0)

    def test_seg_seg_both_degenerate(self):
        self.assertAlmostEqual(
            nav_core._seg_seg_dist((0, 0, 0), (0, 0, 0), (3, 4, 0), (3, 4, 0)), 5.0)


class HazardVolumeTests(unittest.TestCase):
    """nav_core.hazard_volumes — danger warnings + personal blacklist -> the
    sphere/capsule volumes the detour engine tests against (#24 v2)."""

    def setUp(self):
        self.A = _space_poi(1, "A", (0, 0, 0))
        self.B = _space_poi(2, "B", (20e6, 0, 0))
        self.nav = _synthetic_nav([self.A, self.B])

    def test_point_warning_is_a_sphere(self):
        w = {"id": 7, "kind": "point", "severity": "active",
             "anchor_a_poi": 1, "anchor_b_poi": None}
        vols = nav_core.hazard_volumes(self.nav, [w], 0.0, radius_m=1e6)
        self.assertEqual(len(vols), 1)
        v = vols[0]
        self.assertEqual(v["kind"], "sphere")
        self.assertEqual(v["a"], (0.0, 0.0, 0.0))
        self.assertIsNone(v["b"])
        self.assertEqual(v["r"], 1e6)                  # active -> ×1.0
        self.assertEqual(v["warning_id"], 7)
        self.assertEqual(v["system"], "Test")

    def test_lane_warning_is_a_capsule(self):
        w = {"id": 8, "kind": "lane", "severity": "deadly",
             "anchor_a_poi": 1, "anchor_b_poi": 2}
        vols = nav_core.hazard_volumes(self.nav, [w], 0.0, radius_m=1e6)
        v = vols[0]
        self.assertEqual(v["kind"], "capsule")
        self.assertEqual(v["a"], (0.0, 0.0, 0.0))
        self.assertEqual(v["b"], (20e6, 0.0, 0.0))
        self.assertEqual(v["r"], 1.5e6)                # deadly -> ×1.5

    def test_severity_scaling(self):
        def r(sev):
            w = {"id": 1, "kind": "point", "severity": sev, "anchor_a_poi": 1}
            return nav_core.hazard_volumes(self.nav, [w], 0.0, radius_m=1000.0)[0]["r"]
        self.assertEqual(r("sighted"), 500.0)
        self.assertEqual(r("active"), 1000.0)
        self.assertEqual(r("deadly"), 1500.0)

    def test_unanchored_and_unknown_contribute_nothing(self):
        ws = [{"id": 1, "kind": "point", "severity": "active", "anchor_a_poi": None},
              {"id": 2, "kind": "lane", "severity": "active",
               "anchor_a_poi": 1, "anchor_b_poi": None},
              {"id": 3, "kind": "point", "severity": "active", "anchor_a_poi": 999}]
        self.assertEqual(nav_core.hazard_volumes(self.nav, ws, 0.0), [])

    def test_blacklist_ids_become_spheres(self):
        vols = nav_core.hazard_volumes(self.nav, [], 0.0, radius_m=1e6,
                                       extra_point_ids=[2])
        self.assertEqual(len(vols), 1)
        self.assertEqual(vols[0]["kind"], "sphere")
        self.assertEqual(vols[0]["a"], (20e6, 0.0, 0.0))
        self.assertEqual(vols[0]["r"], 1e6)            # blacklist -> ×1.0
        self.assertIsNone(vols[0]["warning_id"])


class TravelCostAvoidTests(unittest.TestCase):
    """travel_cost(avoid=, memo=) + _detour_via — the snare-detour engine (#24 v2).
    Uses a synthetic 3-marker system so the geometry is exact and controllable."""

    def setUp(self):
        # A --- (capsule across the middle) --- B ; W is off to the side.
        self.A = _space_poi(1, "A", (0, 0, 0))
        self.B = _space_poi(2, "B", (20e6, 0, 0))
        self.W = _space_poi(3, "W-marker", (10e6, 10e6, 0))
        self.nav = _synthetic_nav([self.A, self.B, self.W])
        # A vertical capsule at x=10e6 spanning y∈[-5e6,5e6], radius 2e6 — the
        # direct A->B line pierces it; the A->W->B dogleg clears it.
        self.capsule = {"kind": "capsule", "a": (10e6, -5e6, 0), "b": (10e6, 5e6, 0),
                        "r": 2e6, "warning_id": 42, "system": "Test"}

    def test_avoid_none_is_byte_identical(self):
        base = nav_core._base_travel_cost(self.nav, self.A, self.B, 0.0)
        self.assertEqual(nav_core.travel_cost(self.nav, self.A, self.B, 0.0), base)
        self.assertEqual(
            nav_core.travel_cost(self.nav, self.A, self.B, 0.0, avoid=[]), base)
        # No detour keys leak onto the fast path.
        for k in ("waypoints", "detour_m", "dodged", "blocked"):
            self.assertNotIn(k, nav_core.travel_cost(self.nav, self.A, self.B, 0.0))

    def test_avoid_none_matches_on_real_data(self):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:5]
        for a in spc:
            for b in spc:
                if a is b:
                    continue
                self.assertEqual(
                    nav_core.travel_cost(NAV, a, b, avoid=None),
                    nav_core._base_travel_cost(NAV, a, b))

    def test_detour_inserts_waypoint(self):
        leg = nav_core.travel_cost(self.nav, self.A, self.B, 0.0, avoid=[self.capsule])
        self.assertEqual([w["id"] for w in leg["waypoints"]], [3])
        self.assertGreater(leg["detour_m"], 0)
        self.assertEqual(leg["dodged"], [42])
        self.assertNotIn("blocked", leg)
        # distance_m folds in the honest detour distance.
        direct = nav_core._base_travel_cost(self.nav, self.A, self.B, 0.0)["distance_m"]
        self.assertAlmostEqual(leg["distance_m"], direct + leg["detour_m"])

    def test_clear_leg_gets_no_detour(self):
        far = {"kind": "sphere", "a": (0, -50e6, 0), "b": None, "r": 1e6,
               "warning_id": 9, "system": "Test"}
        leg = nav_core.travel_cost(self.nav, self.A, self.B, 0.0, avoid=[far])
        for k in ("waypoints", "detour_m", "dodged", "blocked"):
            self.assertNotIn(k, leg)

    def test_endpoint_inside_volume_is_blocked(self):
        camped = {"kind": "sphere", "a": (20e6, 0, 0), "b": None, "r": 3e6,
                  "warning_id": 5, "system": "Test"}
        leg = nav_core.travel_cost(self.nav, self.A, self.B, 0.0, avoid=[camped])
        self.assertEqual(leg["blocked"], [5])
        self.assertNotIn("waypoints", leg)
        self.assertNotIn("dodged", leg)

    def test_no_clearing_marker_is_blocked(self):
        # Drop W: only A and B remain, and neither clears the capsule.
        nav = _synthetic_nav([self.A, self.B])
        leg = nav_core.travel_cost(nav, self.A, self.B, 0.0, avoid=[self.capsule])
        self.assertEqual(leg["blocked"], [42])
        self.assertNotIn("waypoints", leg)

    def test_other_system_volumes_are_ignored(self):
        elsewhere = dict(self.capsule, system="Pyro")
        leg = nav_core.travel_cost(self.nav, self.A, self.B, 0.0, avoid=[elsewhere])
        self.assertNotIn("blocked", leg)
        self.assertNotIn("waypoints", leg)

    def test_leg_hazards_flags_flypast_without_rerouting(self):
        ids = nav_core.leg_hazards(self.nav, self.A, self.B, [self.capsule], 0.0)
        self.assertEqual(ids, [42])
        # blacklist volume (warning_id None) contributes no id.
        anon = dict(self.capsule, warning_id=None)
        self.assertEqual(nav_core.leg_hazards(self.nav, self.A, self.B, [anon], 0.0), [])


class SnareDetourSolverTests(unittest.TestCase):
    """Solver-level snare-detour behavior (#24 v2): trade legs detoured not
    dropped, camped endpoints still dropped, manual/cargo blocked-badging, and
    the avoid_volumes=None fast path staying byte-identical."""

    def setUp(self):
        self.A = _space_poi(1, "A", (0, 0, 0))
        self.B = _space_poi(2, "B", (20e6, 0, 0))
        self.W = _space_poi(3, "W-marker", (10e6, 10e6, 0))
        self.nav = _synthetic_nav([self.A, self.B, self.W])
        self.capsule = {"kind": "capsule", "a": (10e6, -5e6, 0), "b": (10e6, 5e6, 0),
                        "r": 2e6, "warning_id": 42, "system": "Test"}

    def _pt(self, commodity, terminal_id, poi_id, buy=None, sell=None,
            scu_buy=0, scu_sell_stock=0):
        return {"commodity": commodity, "terminal_id": terminal_id,
                "terminal": f"T{terminal_id}", "system": "Test", "poi_id": poi_id,
                "buy": buy, "sell": sell, "scu_buy": scu_buy,
                "scu_sell_stock": scu_sell_stock, "updated_at": None}

    def _prices(self):
        # Gold: buy @A -> sell @B (the snared lane).
        return [self._pt("Gold", 1, 1, buy=100, scu_buy=500),
                self._pt("Gold", 2, 2, sell=300, scu_sell_stock=500)]

    def test_snared_lane_detoured_not_dropped(self):
        plan = nav_core.plan_trade_route(
            self.nav, self._prices(), 100, start_id=1, sort="profit",
            avoid_volumes=[self.capsule])
        self.assertEqual([lg["commodity"] for lg in plan["legs"]], ["Gold"])
        haul = plan["legs"][0]["haul"]
        self.assertEqual([w["id"] for w in haul["waypoints"]], [3])
        self.assertEqual(haul["dodged"], [42])

    def test_camped_sell_endpoint_still_dropped(self):
        # Sphere on B (the sell terminal) — no detour saves a camped destination,
        # so the blocked haul is skipped and the plan is empty.
        camped = {"kind": "sphere", "a": (20e6, 0, 0), "b": None, "r": 3e6,
                  "warning_id": 5, "system": "Test"}
        plan = nav_core.plan_trade_route(
            self.nav, self._prices(), 100, start_id=1, sort="profit",
            avoid_volumes=[camped])
        self.assertEqual(plan["legs"], [])

    def test_manual_leg_blocked_but_never_dropped(self):
        camped = {"kind": "sphere", "a": (20e6, 0, 0), "b": None, "r": 3e6,
                  "warning_id": 5, "system": "Test"}
        legs = [{"commodity": "Gold", "buy_terminal_id": 1, "sell_terminal_id": 2}]
        plan = nav_core.cost_trade_legs(
            self.nav, self._prices(), legs, 100, start_id=1, avoid_volumes=[camped])
        self.assertEqual(len(plan["legs"]), 1)               # never dropped
        self.assertEqual(plan["legs"][0]["haul"]["blocked"], [5])

    def test_cargo_plan_detours_and_flags(self):
        pkgs = [{"id": 1, "commodity": "Gold", "scu": 10, "from_id": 1, "to_id": 2}]
        plan = nav_core.plan_route(self.nav, pkgs, 100, start_id=1,
                                   avoid_volumes=[self.capsule])
        self.assertTrue(plan["summary"]["feasible"])
        arrival = plan["stops"][-1]["leg"]                   # the A->B haul
        self.assertEqual([w["id"] for w in arrival["waypoints"]], [3])
        self.assertEqual(arrival["dodged"], [42])

    def test_cargo_avoid_none_is_identical(self):
        pkgs = [{"id": 1, "commodity": "Gold", "scu": 10, "from_id": 1, "to_id": 2}]
        base = nav_core.plan_route(self.nav, pkgs, 100, start_id=1)
        same = nav_core.plan_route(self.nav, pkgs, 100, start_id=1, avoid_volumes=None)
        self.assertEqual(same, base)


class QuantumFuelRangeTests(unittest.TestCase):
    """#27 — quantum fuel burn + max-range annotation/constraint in both planners.
    Distances use a toy line system (1 Gm = 1e9 m) so fuel math is exact."""

    def _nav3(self):
        return _line_nav([(0, 0, 0), (1e9, 0, 0), (2e9, 0, 0)])

    # --- helper ---
    def test_leg_fuel_scu_unit_conversion(self):
        # fuel_req is SCU/Gm; 1 Gm at 0.5 -> 0.5 SCU
        self.assertAlmostEqual(nav_core.leg_fuel_scu(1e9, 0.5), 0.5)
        self.assertAlmostEqual(nav_core.leg_fuel_scu(2e9, 0.0098), 0.0196)
        self.assertIsNone(nav_core.leg_fuel_scu(1e9, None))   # unknown ship
        self.assertIsNone(nav_core.leg_fuel_scu(None, 0.5))   # unroutable leg

    # --- cargo ---
    def test_cargo_leg_annotation_and_over_range_boundary(self):
        nav = _line_nav([(0, 0, 0), (1e9, 0, 0)])
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 1}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0,
                                  fuel_req=0.5, max_range_m=2e9)
        leg = next(s["leg"] for s in res["stops"] if s["stop_id"] == 1)
        self.assertAlmostEqual(leg["fuel_scu"], 0.5)          # 1 Gm @ 0.5
        self.assertFalse(leg["over_range"])                   # 1 Gm < 2 Gm tank
        tight = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0,
                                    fuel_req=0.5, max_range_m=0.5e9)
        leg = next(s["leg"] for s in tight["stops"] if s["stop_id"] == 1)
        self.assertTrue(leg["over_range"])                    # 1 Gm > 0.5 Gm tank

    def test_cargo_summary_fuel_totals(self):
        nav = self._nav3()
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 1},
                {"id": "B", "commodity": "y", "scu": 10, "from_id": 0, "to_id": 2}]
        res = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0,
                                  fuel_req=0.5, max_range_m=2e9)
        s = res["summary"]
        self.assertAlmostEqual(s["total_fuel_scu"], 1.0)      # two 1-Gm legs @ 0.5
        self.assertEqual(s["over_range_count"], 0)
        self.assertAlmostEqual(s["worst_leg_m"], 1e9)

    def test_cargo_in_range_only_infeasible_flags_range(self):
        nav = self._nav3()
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 2}]
        blocked = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0,
                                      fuel_req=0.5, max_range_m=1e9, in_range_only=True)
        self.assertFalse(blocked["summary"]["feasible"])      # only hop is 2 Gm
        self.assertTrue(blocked["summary"]["range_infeasible"])
        ok = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0,
                                 fuel_req=0.5, max_range_m=3e9, in_range_only=True)
        self.assertTrue(ok["summary"]["feasible"])

    def test_cargo_unknown_ship_adds_no_fuel_fields(self):
        nav = self._nav3()
        pkgs = [{"id": "A", "commodity": "x", "scu": 10, "from_id": 0, "to_id": 1}]
        base = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        withq = nav_core.plan_route(nav, pkgs, usable_scu=100, start_id=0)
        self.assertEqual(base, withq)
        self.assertNotIn("total_fuel_scu", base["summary"])
        for st in base["stops"]:
            if st["leg"]:
                self.assertNotIn("fuel_scu", st["leg"])

    # --- trade ---
    def _trade_setup(self):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        A, B, C = (p.id for p in spc)

        def pt(commodity, tid, poi, buy=None, sell=None, scu_buy=0, scu_sell_stock=0):
            return {"commodity": commodity, "terminal_id": tid, "terminal": f"T{tid}",
                    "system": "Stanton", "poi_id": poi, "buy": buy, "sell": sell,
                    "scu_buy": scu_buy, "scu_sell_stock": scu_sell_stock, "updated_at": None}
        prices = [pt("Gold", 1, A, buy=100, scu_buy=500),
                  pt("Gold", 2, B, sell=300, scu_sell_stock=500)]
        return A, B, C, prices

    def test_trade_leg_gets_fuel_annotation(self):
        A, B, C, prices = self._trade_setup()
        plan = nav_core.plan_trade_route(NAV, prices, 100, start_id=A, sort="profit",
                                         fuel_req=0.01)
        self.assertTrue(plan["summary"]["feasible"])
        haul = plan["legs"][0]["haul"]
        self.assertIsNotNone(haul["fuel_scu"])
        self.assertAlmostEqual(haul["fuel_scu"],
                               nav_core.leg_fuel_scu(haul["distance_m"], 0.01))
        self.assertIn("total_fuel_scu", plan["summary"])

    def test_trade_in_range_only_drops_over_range_trade(self):
        A, B, C, prices = self._trade_setup()
        # measure the real haul distance with no drive, then squeeze the tank under it
        base = nav_core.plan_trade_route(NAV, prices, 100, start_id=A, sort="profit")
        haul_m = base["legs"][0]["haul"]["distance_m"]
        dropped = nav_core.plan_trade_route(NAV, prices, 100, start_id=A, sort="profit",
                                            fuel_req=0.01, max_range_m=haul_m / 2,
                                            in_range_only=True)
        self.assertEqual(dropped["legs"], [])                 # over-range trade unusable
        kept = nav_core.plan_trade_route(NAV, prices, 100, start_id=A, sort="profit",
                                         fuel_req=0.01, max_range_m=haul_m / 2)
        self.assertEqual(len(kept["legs"]), 1)                # off: kept but flagged
        self.assertTrue(kept["legs"][0]["haul"]["over_range"])

    def test_trade_manual_annotates_but_never_drops(self):
        A, B, C, prices = self._trade_setup()
        legs = [{"commodity": "Gold", "buy_terminal_id": 1, "sell_terminal_id": 2}]
        base = nav_core.cost_trade_legs(NAV, prices, legs, 100, start_id=A)
        haul_m = base["legs"][0]["haul"]["distance_m"]
        plan = nav_core.cost_trade_legs(NAV, prices, legs, 100, start_id=A,
                                        fuel_req=0.01, max_range_m=haul_m / 2)
        self.assertEqual(len(plan["legs"]), 1)                # manual legs never dropped
        self.assertTrue(plan["legs"][0]["haul"]["over_range"])


class QuantumDataArtifactTest(unittest.TestCase):
    """Backlog #26 — keep the committed poi/quantum_*.json artifacts honest.

    These files are distilled offline by tools/sync_quantum.py from the SC Wiki
    API and committed; this guards them against silent corruption on refresh.
    """

    @classmethod
    def setUpClass(cls):
        import json
        cls.drives = json.loads((DATA_DIR / "quantum_drives.json").read_text())
        cls.profiles = json.loads((DATA_DIR / "quantum_profiles.json").read_text())

    def test_meta_stamped_with_game_version(self):
        for doc in (self.drives, self.profiles):
            self.assertIn("game_version", doc["_meta"])
            self.assertEqual(doc["_meta"]["license"], "CC BY-SA 4.0")

    def test_drive_catalog_wellformed(self):
        cat = self.drives["drives"]
        self.assertGreater(len(cat), 40)
        for cn, d in cat.items():
            self.assertGreater(d["fuel_req"], 0, cn)      # SCU/Gm, must be positive
            self.assertIn(d["size"], (1, 2, 3, 4), cn)

    def test_every_profile_has_exactly_one_default_drive(self):
        for slug, p in self.profiles["profiles"].items():
            self.assertTrue(p["drives"], f"{slug} has no drives")
            defaults = [d for d in p["drives"] if d["is_default"]]
            self.assertEqual(len(defaults), 1, f"{slug} default count {len(defaults)}")

    def test_default_drive_range_matches_wiki_range(self):
        # the identity fuel_capacity / fuel_req == max_range_Gm, within rounding
        for slug, p in self.profiles["profiles"].items():
            dfl = next(d for d in p["drives"] if d["is_default"])
            self.assertAlmostEqual(dfl["range_m"], p["wiki_range_m"],
                                   delta=p["wiki_range_m"] * 0.01, msg=slug)

    def test_per_drive_range_identity(self):
        for slug, p in self.profiles["profiles"].items():
            cap = p["fuel_scu"]
            for d in p["drives"]:
                expect = round(cap / d["fuel_req"] * 1e9)
                # synthetic stock drives carry the wiki range verbatim; both agree to rounding
                self.assertAlmostEqual(d["range_m"], expect, delta=max(expect * 1e-6, 2),
                                       msg=f"{slug}/{d['name']}")

    def test_uexcorp_map_points_at_real_profiles(self):
        slugs = set(self.profiles["profiles"])
        self.assertGreater(len(self.profiles["uexcorp"]), 80)
        for name_full, slug in self.profiles["uexcorp"].items():
            self.assertIn(slug, slugs, name_full)


class BlueprintCommissionTests(unittest.TestCase):
    """Pure blueprint helpers for craft commissions (#25) — manifest math,
    stat-driver inversion, quality interpolation, and the board quote state.
    Fixtures mirror real feed records (Omnisky III / LumaCore shapes)."""

    # An Omnisky-shaped weapon: one resource aspect + two gem aspects, the two
    # gems both driving the same stat (cross-aspect stacking).
    WEAPON = {
        "name": "Omnisky III Cannon", "cat": "Weapon Gun", "time_s": 540,
        "default": False,
        "aspects": [
            {"slot": "Frame", "kind": "resource", "input": "Agricium",
             "scu": 0.36, "min_q": 1,
             "mods": [{"prop": "Integrity", "dir": "higher", "mode": "multiplier",
                       "ranges": [{"q0": 0, "q1": 1000, "v0": 0.9, "v1": 1.1}]}]},
            {"slot": "Emitter", "kind": "item", "input": "Hadanite", "qty": 7,
             "mods": [{"prop": "Impact Force", "dir": "higher", "mode": "multiplier",
                       "ranges": [{"q0": 0, "q1": 1000, "v0": 0.95, "v1": 1.05}]}]},
            {"slot": "Aperture Iris", "kind": "item", "input": "Dolivine", "qty": 7,
             "mods": [{"prop": "Impact Force", "dir": "higher", "mode": "multiplier",
                       "ranges": [{"q0": 0, "q1": 1000, "v0": 0.95, "v1": 1.05}]}]},
        ],
    }

    # A LumaCore-shaped power plant: piecewise segmented multiplier + an
    # additive (Power Pips) modifier, plus a duplicated resource across slots
    # with different min qualities.
    PLANT = {
        "name": "LumaCore", "cat": "Power Plant", "time_s": 1200, "default": True,
        "aspects": [
            {"slot": "Shell", "kind": "resource", "input": "Borase", "scu": 1.5,
             "min_q": 500,
             "mods": [{"prop": "Integrity", "dir": "higher", "mode": "multiplier",
                       "ranges": [{"q0": 0, "q1": 500, "v0": 0.8, "v1": 1.0},
                                  {"q0": 501, "q1": 1000, "v0": 1.0, "v1": 1.2}]}]},
            {"slot": "Stator Cores", "kind": "resource", "input": "Borase",
             "scu": 0.5,
             "mods": [{"prop": "Power Pips", "dir": "higher", "mode": "additive",
                       "ranges": [{"q0": 0, "q1": 399, "v0": 1, "v1": 1},
                                  {"q0": 400, "q1": 899, "v0": 2, "v1": 2},
                                  {"q0": 900, "q1": 1000, "v0": 3, "v1": 3}]}]},
        ],
    }

    # -- manifest --

    def test_manifest_aggregates_both_kinds(self):
        m = nav_core.blueprint_manifest(self.WEAPON, qty=1)
        self.assertEqual([r["input"] for r in m["resources"]], ["Agricium"])
        self.assertAlmostEqual(m["resources"][0]["scu"], 0.36)
        gems = {r["input"]: r["qty"] for r in m["items"]}
        self.assertEqual(gems, {"Hadanite": 7, "Dolivine": 7})
        self.assertEqual(m["time_s"], 540)
        self.assertEqual(m["total_time_s"], 540)

    def test_manifest_multiplies_by_qty(self):
        m = nav_core.blueprint_manifest(self.WEAPON, qty=4)
        self.assertAlmostEqual(m["resources"][0]["scu"], 1.44)
        self.assertEqual(m["items"][0]["qty"], 28)
        self.assertEqual(m["total_time_s"], 2160)

    def test_manifest_sums_duplicate_resource_and_max_wins_min_quality(self):
        m = nav_core.blueprint_manifest(self.PLANT, qty=1)
        self.assertEqual(len(m["resources"]), 1)
        row = m["resources"][0]
        self.assertAlmostEqual(row["scu"], 2.0)
        self.assertEqual(sorted(row["slots"]), ["Shell", "Stator Cores"])
        self.assertEqual(row["min_q"], 500)     # strictest slot wins
        self.assertEqual(m["max_min_q"], 500)

    # -- stat drivers --

    def test_stat_drivers_invert_and_stack_across_aspects(self):
        drivers = {d["prop"]: d for d in nav_core.blueprint_stat_drivers(self.WEAPON)}
        self.assertEqual(set(drivers), {"Integrity", "Impact Force"})
        imp = drivers["Impact Force"]
        self.assertEqual(len(imp["drivers"]), 2)
        # two independent ×0.95–×1.05 sliders compose multiplicatively
        self.assertAlmostEqual(imp["combined_min"], 0.9025)
        self.assertAlmostEqual(imp["combined_max"], 1.1025)
        integ = drivers["Integrity"]
        self.assertEqual(integ["drivers"][0]["slot"], "Frame")
        self.assertAlmostEqual(integ["combined_min"], 0.9)
        self.assertAlmostEqual(integ["combined_max"], 1.1)

    def test_stat_drivers_multi_range_extremes(self):
        drivers = {d["prop"]: d for d in nav_core.blueprint_stat_drivers(self.PLANT)}
        integ = drivers["Integrity"]
        self.assertAlmostEqual(integ["combined_min"], 0.8)
        self.assertAlmostEqual(integ["combined_max"], 1.2)
        pips = drivers["Power Pips"]
        self.assertEqual(pips["mode"], "additive")
        self.assertEqual(pips["combined_min"], 1)
        self.assertEqual(pips["combined_max"], 3)

    # -- quality interpolation --

    def test_quality_effect_linear_midpoint_and_bounds(self):
        mod = self.WEAPON["aspects"][0]["mods"][0]
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, 500), 1.0)
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, 0), 0.9)
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, 1000), 1.1)
        # out-of-span clamps
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, -50), 0.9)
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, 2000), 1.1)

    def test_quality_effect_piecewise_segments(self):
        mod = self.PLANT["aspects"][0]["mods"][0]
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, 250), 0.9)
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, 500), 1.0)
        # second segment interpolates 1.0→1.2 over 501→1000
        v = nav_core.blueprint_quality_effect(mod, 750)
        self.assertAlmostEqual(v, 1.0 + 0.2 * (750 - 501) / (1000 - 501), places=6)
        self.assertAlmostEqual(nav_core.blueprint_quality_effect(mod, 1000), 1.2)

    def test_quality_effect_additive_steps(self):
        mod = self.PLANT["aspects"][1]["mods"][0]
        self.assertEqual(nav_core.blueprint_quality_effect(mod, 0), 1)
        self.assertEqual(nav_core.blueprint_quality_effect(mod, 399), 1)
        self.assertEqual(nav_core.blueprint_quality_effect(mod, 400), 2)
        self.assertEqual(nav_core.blueprint_quality_effect(mod, 950), 3)

    def test_craftable_from_holdings_fills_best_first_and_counts_crafts(self):
        # Library page: free stock per input, filled best quality first; the
        # fill's weighted quality per slot; crafts = the scarcest input.
        resolve = lambda name: {"item_id": f"commodity:{name.lower()}"}
        w = self.WEAPON
        frame, gem1, gem2 = (a for a in w["aspects"])
        need_scu, need_gem = frame["scu"], gem1["qty"]
        rows = [
            {"item_id": f"commodity:{frame['input'].lower()}", "available": need_scu * 0.6, "quality": 800},
            {"item_id": f"commodity:{frame['input'].lower()}", "available": need_scu * 2, "quality": 400},
            {"item_id": f"commodity:{frame['input'].lower()}", "available": 5, "quality": None},
            {"item_id": f"commodity:{gem1['input'].lower()}", "available": need_gem * 3, "quality": None},
            # gem2: nothing held
        ]
        c = nav_core.craftable_from_holdings(w, rows, resolve)
        by = {sl["slot"]: sl for sl in c["slots"]}
        f = by[frame["slot"]]
        self.assertTrue(f["ok"])
        self.assertEqual(f["q"], 640)                 # 0.6×800 + 0.4×400, best first
        self.assertEqual(f["unrated"], 0)
        g1 = by[gem1["slot"]]
        self.assertTrue(g1["ok"]); self.assertTrue(g1["assumed"]); self.assertEqual(g1["unrated"], need_gem)
        g2 = by[gem2["slot"]]
        self.assertFalse(g2["ok"]); self.assertEqual(g2["have"], 0)
        self.assertFalse(c["ok"]); self.assertEqual(c["crafts"], 0)
        self.assertEqual(c["quality"], 640)           # the only rated slot
        # Stock the missing gem → craftable; the scarcest input (gem1 ×3) caps it.
        rows.append({"item_id": f"commodity:{gem2['input'].lower()}", "available": need_gem * 10, "quality": 900})
        c = nav_core.craftable_from_holdings(w, rows, resolve)
        self.assertTrue(c["ok"]); self.assertEqual(c["crafts"], 3)
        self.assertEqual(c["quality"], 640)           # weakest input rule
        self.assertTrue(any(s["value"] is not None for s in c["stat_preview"]))

    def test_derive_unlock_progress_counts_scope_members(self):
        # Unlock goal: recipes as lines, members as the count, over a scope.
        spec = {"blueprints": ["A", "B"], "target": {"mode": "pct", "value": 50}, "playstyle": "mining"}
        holders = {"A": ["1", "2", "9"], "B": ["1"]}       # "9" is out of scope
        scope = ["1", "2", "3", "4"]                          # 4 miners → 50% = 2
        p = nav_core.derive_unlock_progress(spec, holders, scope, {"A": "Alpha", "B": "Beta"})
        self.assertEqual(p["needed"], 2); self.assertEqual(p["scope_size"], 4)
        a, b = p["lines"]
        self.assertEqual((a["name"], a["have"], a["needed"], a["pct"]), ("Alpha", 2, 2, 100.0))
        self.assertEqual(a["missing"], ["3", "4"])
        self.assertEqual((b["have"], b["short"]), (1, 1))
        self.assertFalse(p["is_met"]); self.assertEqual(p["overall_pct"], 75.0)
        self.assertEqual(p["per_contributor"][0], {"owner_id": "1", "qty": 2, "promised": 0})
        # count mode, met
        spec2 = {"blueprints": ["A"], "target": {"mode": "count", "value": 2}, "playstyle": None}
        p2 = nav_core.derive_unlock_progress(spec2, holders, scope, {})
        self.assertTrue(p2["is_met"]); self.assertEqual(p2["lines"][0]["name"], "A")
        # pct rounds UP and never below 1; empty scope → needed 1
        self.assertEqual(nav_core.derive_unlock_progress({"blueprints": ["A"], "target": {"mode": "pct", "value": 51}}, holders, ["1", "2", "3"])["needed"], 2)
        self.assertEqual(nav_core.derive_unlock_progress({"blueprints": ["A"], "target": {"mode": "pct", "value": 10}}, holders, [])["needed"], 1)

    def test_craftable_respects_slot_quality_floor(self):
        # Clearcut-shaped: the slot demands Q800; a Q520 lot doesn't count,
        # an unrated one does (flagged), a Q900 one does.
        bp = {"aspects": [{"slot": "Case", "kind": "resource", "input": "Iron", "scu": 0.2, "min_q": 800}]}
        resolve = lambda name: {"item_id": "commodity:iron"}
        c = nav_core.craftable_from_holdings(bp, [{"item_id": "commodity:iron", "available": 2, "quality": 520}], resolve)
        self.assertFalse(c["ok"]); self.assertEqual(c["slots"][0]["have"], 0); self.assertEqual(c["slots"][0]["min_q"], 800)
        c = nav_core.craftable_from_holdings(bp, [{"item_id": "commodity:iron", "available": 2, "quality": None}], resolve)
        self.assertTrue(c["ok"]); self.assertTrue(c["slots"][0]["assumed"])
        c = nav_core.craftable_from_holdings(bp, [{"item_id": "commodity:iron", "available": 1, "quality": 900},
                                                  {"item_id": "commodity:iron", "available": 5, "quality": 100}], resolve)
        self.assertTrue(c["ok"]); self.assertEqual((c["crafts"], c["quality"]), (5, 900))

    def test_pledged_slot_qualities_weight_rated_lots_by_qty(self):
        # #151 step 3: a slot's fed quality = qty-weighted average of the RATED
        # pledges of its input; unrated qty rides along; a slot with no rated
        # pledge is absent so the caller falls back to the ask.
        resolve = lambda name: {"item_id": f"commodity:{name.lower()}"}
        rows = [
            {"item_id": "commodity:agricium", "qty": 30, "quality": 900},
            {"item_id": "commodity:agricium", "qty": 10, "quality": 500},
            {"item_id": "commodity:agricium", "qty": 7, "quality": None},
            {"item_id": "commodity:dolivine", "qty": 3, "quality": None},
            {"item_id": "commodity:agricium", "qty": 0, "quality": 1},     # empty shell ignored
        ]
        out = nav_core.pledged_slot_qualities(self.WEAPON, rows, resolve)
        frame = out[self.WEAPON["aspects"][0]["slot"]]
        self.assertEqual((frame["q"], frame["qty"], frame["lots"], frame["unrated_qty"]), (800, 40, 2, 7))
        self.assertEqual(len(out), 1)                     # gem slots: nothing rated

    def test_stat_preview_defaults_to_base_and_combines(self):
        base = {s["prop"]: s["value"] for s in nav_core.blueprint_stat_preview(self.WEAPON)}
        self.assertAlmostEqual(base["Integrity"], 1.0)
        self.assertAlmostEqual(base["Impact Force"], 1.0)   # 1.0 × 1.0
        boosted = {s["prop"]: s["value"] for s in nav_core.blueprint_stat_preview(
            self.WEAPON, {"Emitter": 1000, "Aperture Iris": 1000})}
        self.assertAlmostEqual(boosted["Impact Force"], 1.1025)
        self.assertAlmostEqual(boosted["Integrity"], 1.0)   # Frame untouched

    # -- board quote state --

    def test_commission_board_state_best_quote(self):
        listing = {"mode": "commission", "status": "open", "price_auec": 45000,
                   "ends_at": None}
        offers = [
            {"amount_auec": 50000, "status": "active"},
            {"amount_auec": 42000, "status": "active"},
            {"amount_auec": 30000, "status": "withdrawn"},   # gone — not a quote
            {"amount_auec": None, "status": "active"},        # note-only, no amount
        ]
        st = nav_core.commission_board_state(listing, offers)
        self.assertEqual(st["quote_count"], 2)
        self.assertEqual(st["best_quote"], 42000)
        self.assertEqual(st["budget"], 45000)

    def test_commission_board_state_empty(self):
        st = nav_core.commission_board_state(
            {"mode": "commission", "status": "open", "price_auec": None}, [])
        self.assertEqual(st["quote_count"], 0)
        self.assertIsNone(st["best_quote"])
        self.assertIsNone(st["budget"])

    # -- goal seeding (Resource Manager craft goals) --

    @staticmethod
    def _resolver(known):
        """A stand-in catalog resolver: known names → a commodity item, else None."""
        def resolve(name):
            if name in known:
                return {"item_id": f"commodity:{name.lower()}", "name": name}
            return None
        return resolve

    def test_goal_lines_maps_both_kinds_and_scales_qty(self):
        resolve = self._resolver({"Agricium", "Hadanite", "Dolivine"})
        out = nav_core.blueprint_goal_lines(self.WEAPON, 2, resolve)
        self.assertEqual(out["unmapped"], [])
        by_id = {l["item_id"]: l for l in out["lines"]}
        agri = by_id["commodity:agricium"]
        self.assertEqual(agri["unit"], "SCU")
        self.assertAlmostEqual(agri["qty_needed"], 0.72)     # 0.36 SCU × 2
        hada = by_id["commodity:hadanite"]
        self.assertEqual(hada["unit"], "each")               # gem count, not SCU
        self.assertEqual(hada["qty_needed"], 14)             # 7 × 2
        self.assertEqual(agri["item_name"], "Agricium")

    def test_goal_lines_surfaces_min_quality_and_dedups_resource(self):
        resolve = self._resolver({"Borase"})
        out = nav_core.blueprint_goal_lines(self.PLANT, 1, resolve)
        self.assertEqual(len(out["lines"]), 1)               # Borase summed across slots
        line = out["lines"][0]
        self.assertAlmostEqual(line["qty_needed"], 2.0)      # 1.5 + 0.5 SCU
        self.assertEqual(line["min_q"], 500)                 # strictest slot wins

    def test_goal_lines_reports_unmapped_inputs(self):
        resolve = self._resolver({"Agricium"})               # gems unresolved
        out = nav_core.blueprint_goal_lines(self.WEAPON, 1, resolve)
        self.assertEqual([l["item_id"] for l in out["lines"]], ["commodity:agricium"])
        self.assertEqual(sorted(out["unmapped"]), ["Dolivine", "Hadanite"])

    def test_goal_lines_input_qs_raise_target_quality(self):
        # Spec-builder sliders ({slot: q}) lift each line above the recipe minimum.
        resolve = self._resolver({"Agricium", "Hadanite", "Dolivine"})
        out = nav_core.blueprint_goal_lines(
            self.WEAPON, 1, resolve, {"Frame": 800, "Emitter": 650})
        by_id = {l["item_id"]: l for l in out["lines"]}
        self.assertEqual(by_id["commodity:agricium"]["min_q"], 800)   # ask > recipe's 1
        self.assertEqual(by_id["commodity:hadanite"]["min_q"], 650)
        self.assertEqual(by_id["commodity:dolivine"]["min_q"], 0)     # slot not asked

    # -- estimated material cost (#25.1 §12) --

    def test_material_cost_prices_resources_only(self):
        # Resource (SCU) inputs price out; gem/item counts have no per-unit price
        # source and land in unpriced alongside unknown resources.
        prices = {"Agricium": 2000}
        cost = nav_core.blueprint_material_cost(self.WEAPON, lambda n: prices.get(n))
        self.assertEqual(cost["total"], 720)                 # 0.36 SCU × 2,000
        self.assertEqual(sorted(cost["unpriced"]), ["Dolivine", "Hadanite"])

    def test_material_cost_none_when_nothing_priced(self):
        cost = nav_core.blueprint_material_cost(self.WEAPON, lambda n: None)
        self.assertIsNone(cost["total"])
        self.assertEqual(sorted(cost["unpriced"]),
                         ["Agricium", "Dolivine", "Hadanite"])

    def test_goal_lines_recipe_minimum_wins_over_lower_ask(self):
        # A slider below the recipe's own demand never lowers the target; a shared
        # input takes the strictest ask across its slots.
        resolve = self._resolver({"Borase"})
        out = nav_core.blueprint_goal_lines(
            self.PLANT, 1, resolve, {"Shell": 200, "Stator Cores": 700})
        self.assertEqual(out["lines"][0]["min_q"], 700)   # max(recipe 500, asks 200/700)


class WikiCatalogArtifactTests(unittest.TestCase):
    """Backlog #28 — keep the committed poi/locations.json artifact honest.

    Distilled offline by tools/sync_locations.py from the SC Wiki API; this
    guards it against silent corruption on a per-patch re-run.
    """

    @classmethod
    def setUpClass(cls):
        import json
        cls.doc = json.loads((DATA_DIR / "locations.json").read_text())
        cls.records = cls.doc["locations"]

    def test_meta_stamped_with_game_version(self):
        self.assertIn("game_version", self.doc["_meta"])
        self.assertEqual(self.doc["_meta"]["license"], "CC BY-SA 4.0")

    def test_records_wellformed(self):
        self.assertGreater(len(self.records), 500)
        self.assertGreater(sum(1 for r in self.records if r["qt_valid"]), 400)
        for r in self.records:
            # exactly one frame: body-local (with a resolvable container) or
            # static system-global — never both, never neither.
            self.assertNotEqual(r["local_km"] is None, r["global_m"] is None, r["name"])
            if r["local_km"] is not None:
                self.assertIn((r["system"], r["container"]), NAV.containers, r["name"])
            self.assertIn(r["system"], ("Stanton", "Pyro", "Nyx"), r["name"])

    def test_names_unique_within_system(self):
        keys = [(r["system"], nav_core.wiki_name_key(r["name"])) for r in self.records]
        self.assertEqual(len(keys), len(set(keys)))


class GamefileLocationTests(unittest.TestCase):
    """poi/gamefile_locations.json: Nyx I's surface sites, read from the game's
    object container by tools/sync_gamefile_locations.py. The file is in the
    body-local frame the server computes in, which is what the first test
    holds it to."""

    @classmethod
    def setUpClass(cls):
        import json
        cls.records = json.loads(
            (DATA_DIR / "gamefile_locations.json").read_text(encoding="utf-8"))["locations"]

    def test_a_site_we_stood_on_is_where_the_fixes_put_it(self):
        # Covalex Main Site J6IT41 against the three fixes taken there (ship on
        # the site, then a corner of the guild hall, before and after a wipe).
        site = next(r for r in self.records if r["name"] == "Covalex Main Site J6IT41")
        self.assertEqual((site["system"], site["container"]), ("Nyx", "Nyx1"))
        c = NAV.containers[("Nyx", "Nyx1")]
        K = Nyx1MeasuredRecordTests
        for t, *pos in (K.ANCHOR_SHIP, K.ANCHOR_FOOT, K.ANCHOR_FOOT_AFTER_WIPE):
            got = nav_core.global_to_local_km(c, pos, t)
            self.assertLess(math.dist(got, site["local_km"]), 0.1, got)

    def test_every_record_sits_on_the_planet_under_its_own_name(self):
        c = NAV.containers[("Nyx", "Nyx1")]
        self.assertGreater(len(self.records), 1300)
        for r in self.records:
            self.assertIn((r["system"], r["container"]), NAV.containers, r["name"])
            # ground runs from the 1,000 km datum to ~6 km above it
            r_km = math.dist(r["local_km"], (0, 0, 0))
            self.assertAlmostEqual(r_km, c.body_radius / 1000.0 + 3.0, delta=3.5, msg=r["name"])
            self.assertNotEqual(r["name"], "Unoccupied Territory")
        # the importer dedups by name key: a repeat would silently drop a site
        keys = [(r["system"], nav_core.wiki_name_key(r["name"])) for r in self.records]
        self.assertEqual(len(keys), len(set(keys)))
        self.assertEqual(len({r["uuid"] for r in self.records}), len(self.records))

    def test_import_adds_them_as_gamefile_pois_on_the_body(self):
        import json
        nav = load_data(DATA_DIR)
        wiki = json.loads((DATA_DIR / "locations.json").read_text())["locations"]
        nav_core.add_wiki_pois(nav, wiki)
        added = nav_core.add_wiki_pois(nav, self.records, source="gamefile")
        got = [p for p in nav.pois.values() if p.source == "gamefile"]
        self.assertEqual(added, len(got))
        self.assertGreater(added, 1300)
        site = next(p for p in got if p.name == "Covalex Main Site J6IT41")
        self.assertEqual(site.container_name, "Nyx1")
        self.assertEqual(site.type, "Logistics Site")
        self.assertFalse(site.qt_marker)
        self.assertGreaterEqual(site.id, nav_core.WIKI_POI_START)
        # a second pass adds nothing
        self.assertEqual(nav_core.add_wiki_pois(nav, self.records, source="gamefile"), 0)

    def test_every_site_gives_a_bearing_from_the_surface(self):
        # Field report 2026-12-25 (Nyx I): distance filled in, bearing never
        # did, because catalog POIs were imported without a lat/lon.
        nav = load_data(DATA_DIR)
        nav_core.add_wiki_pois(nav, self.records, source="gamefile")
        got = [p for p in nav.pois.values() if p.source == "gamefile"]
        for p in got:
            self.assertIsNotNone(p.latitude, p.name)
            self.assertIsNotNone(p.longitude, p.name)
            self.assertLess(abs(p.height_m), 10_000, p.name)
        t, *pos = Nyx1MeasuredRecordTests.ANCHOR_FOOT
        dest = next(p for p in got if p.name == "Addington's Outpost")
        d = nav_core.compute_state(nav, tuple(pos), t, destination_id=dest.id)["destination"]
        self.assertIsNotNone(d["surface_distance_m"])
        self.assertTrue(0 <= d["bearing_deg"] < 360)


class WikiPoiImportTests(unittest.TestCase):
    """Backlog #28a/b — wiki-catalog POI import (dedup, id namespace, frames)
    and the always-on arrival-radius enrichment, against the real artifacts."""

    @classmethod
    def setUpClass(cls):
        import json
        cls.locations = json.loads((DATA_DIR / "locations.json").read_text())["locations"]

    def setUp(self):
        # A fresh NavData per test: add_wiki_pois mutates, and NAV is shared.
        self.nav = load_data(DATA_DIR)

    def test_import_adds_wiki_only_pois_in_reserved_id_range(self):
        added = nav_core.add_wiki_pois(self.nav, self.locations)
        # ~186 as of the 2026-08-07 starmap sync — the catalog grew 52 records
        # (stations moved in from the container catalog), deduping more wiki rows.
        self.assertGreater(added, 150)
        wiki = [p for p in self.nav.pois.values() if p.source == "wiki"]
        self.assertEqual(len(wiki), added)
        self.assertTrue(all(p.id >= nav_core.WIKI_POI_START for p in wiki))
        # A known wiki-only Pyro asteroid cluster landed as a routable space POI.
        cluster = next(p for p in wiki if p.name == "Cluster BGR-560")
        self.assertTrue(cluster.qt_marker)
        self.assertIsNotNone(cluster.global_m)
        # A known wiki-only Stanton surface entity landed on its body.
        comm = next(p for p in wiki if p.local_km is not None and p.system == "Stanton")
        self.assertIn((comm.system, comm.container_name), self.nav.containers)

    def test_dedup_never_doubles_a_known_place(self):
        # The starmap catalog already repeats generic names (numbered caves,
        # 'Derelict Outpost') — the invariant is that the wiki import never
        # ADDS to an existing name: every name it had before keeps its exact
        # count, and every new name appears exactly once.
        from collections import Counter
        key = lambda p: (p.system.lower(), nav_core.wiki_name_key(p.name))
        before = Counter(key(p) for p in self.nav.pois.values())
        nav_core.add_wiki_pois(self.nav, self.locations)
        after = Counter(key(p) for p in self.nav.pois.values())
        for k, n in after.items():
            self.assertEqual(n, before.get(k, 0) or 1, k)
        # e.g. Everus Harbor (a synthesized container-station) stayed single.
        ek = ("stanton", nav_core.wiki_name_key("Everus Harbor"))
        self.assertEqual(before[ek], 1)
        self.assertEqual(after[ek], 1)

    def test_import_is_idempotent(self):
        nav_core.add_wiki_pois(self.nav, self.locations)
        self.assertEqual(nav_core.add_wiki_pois(self.nav, self.locations), 0)

    def test_surface_frame_is_body_local(self):
        # An imported surface outpost sits at ~body radius in the rotating
        # frame — the same convention every starmap surface POI uses. (Comm
        # arrays are deliberately high above their body, so outposts only.)
        nav_core.add_wiki_pois(self.nav, self.locations)
        checked = 0
        for p in self.nav.pois.values():
            if p.source != "wiki" or p.local_km is None or p.type != "Outpost":
                continue
            c = self.nav.containers[(p.system, p.container_name)]
            if not c.is_body:
                continue
            r_km = math.dist((0, 0, 0), p.local_km)
            self.assertLess(abs(r_km - c.body_radius / 1000), c.body_radius / 1000 * 0.2,
                            p.name)
            checked += 1
        self.assertGreater(checked, 5)

    def test_qt_upgrade_promotes_matched_starmap_pois(self):
        # Places both catalogs know (deduped away as POIs) still gain the
        # game's QT flag — e.g. Ghost Hollow, a starmap derelict outpost that
        # 4.8 made a QT destination. Generic repeated names never upgrade.
        ghost = next(p for p in self.nav.pois.values()
                     if p.name == "Ghost Hollow" and p.system == "Stanton")
        self.assertFalse(ghost.qt_marker)
        nav_core.add_wiki_pois(self.nav, self.locations)
        promoted = nav_core.upgrade_qt_markers(self.nav, self.locations)
        self.assertGreater(promoted, 50)
        self.assertTrue(ghost.qt_marker)
        derelicts = [p for p in self.nav.pois.values()
                     if nav_core.wiki_name_key(p.name) == ("derelict", "outpost")]
        self.assertTrue(all(not p.qt_marker for p in derelicts))

    def test_arrival_radii_annotate_without_import(self):
        # Enrichment is independent of the POI toggle: the synthesized Everus
        # Harbor station gets its wiki QT arrival radius by name.
        hit = nav_core.annotate_arrival_radii(self.nav, self.locations)
        self.assertGreater(hit, 0)
        everus = next(p for p in self.nav.pois.values() if p.name == "Everus Harbor")
        self.assertEqual(everus.arrival_radius_m, 24000)
        # POIs the wiki doesn't know keep None and the flat threshold applies.
        self.assertTrue(any(p.arrival_radius_m is None for p in self.nav.pois.values()))




# ---------------------------------------------------------------------------
# Halo Finder (#31) — Aaron Halo band geometry, classifier, drop planner.
# ---------------------------------------------------------------------------

def _halo_marker(nav, code):
    return next(p for p in nav.pois.values()
                if code in p.name and p.qt_marker and p.system == "Stanton")


class HaloFinderTests(unittest.TestCase):
    """Band model + chord geometry golden-tested against CaptSheppard /
    Cornerstone's published ARC-L1<->CRU-L4 route-chart values (cstone.space,
    3.16.1 survey, unchanged through 4.x). Published numbers are photo-survey
    measurements against the live game; ours are exact marker geometry — they
    agree within ~0.013%% of the route, so tolerance is 5,000 km."""

    GOLDEN_TOL_M = 5_000e3
    # Published chart values (km -> m): drops to the destination, both
    # directions, band 5 (densest) and band 1; the two directions of the same
    # crossing sum to the published route length.
    ROUTE_M = 24_001_764e3
    B5_FWD_M = 14_292_609e3      # ARC-L1 -> CRU-L4, band-5 densest point
    B5_REV_M = 9_709_155e3       # CRU-L4 -> ARC-L1, same point
    B1_FWD_M = 12_744_803e3
    B1_REV_M = 11_256_961e3

    @classmethod
    def setUpClass(cls):
        cls.nav = load_data(DATA_DIR)
        nav_core.assign_qt_markers(cls.nav)
        cls.t = nav_core.ROTATION_EPOCH
        # The ARC-L1 station moved from the container catalog to the POI
        # catalog in the 2026-08 upstream revision; it resolves through the
        # 'ARC L1' Lagrange container to the same physical position, so the
        # published route-chart numbers still anchor exactly.
        cls.arc = next(p for p in cls.nav.pois.values()
                       if p.name == "ARC-L1 Wide Forest Station")
        cls.cru = _halo_marker(cls.nav, "(CRU-L4)")
        cls.p_arc = poi_global_m(cls.nav, cls.arc, cls.t)
        cls.p_cru = poi_global_m(cls.nav, cls.cru, cls.t)

    # --- band table + primitives -------------------------------------------

    def test_band_table_shape(self):
        self.assertEqual([b["band"] for b in nav_core.HALO_BANDS], list(range(1, 11)))
        for b in nav_core.HALO_BANDS:
            self.assertLess(b["inner_m"], b["peak_m"])
            self.assertLess(b["peak_m"], b["outer_m"])
            self.assertLessEqual(b["half_height_m"], 5_000e3)
        radii = [x for b in nav_core.HALO_BANDS for x in (b["inner_m"], b["outer_m"])]
        self.assertEqual(radii, sorted(radii))     # bands ordered, never overlap

    def test_ring_crossings_known_answer(self):
        # Straight radial chord through the origin: crosses r=5 at t=0.25/0.75.
        ts = nav_core._ring_crossings((-10, 0, 0), (10, 0, 0), 5.0)
        self.assertEqual(len(ts), 2)
        self.assertAlmostEqual(ts[0], 0.25)
        self.assertAlmostEqual(ts[1], 0.75)
        # A chord entirely outside the radius misses.
        self.assertEqual(nav_core._ring_crossings((10, 10, 0), (10, -10, 0), 5.0), [])

    def test_body_volumes_star_not_at_origin(self):
        vols = nav_core.body_volumes(self.nav, "Stanton")
        star = next(v for v in vols if v["body"] == "Stanton Star")
        self.assertGreater(nav_core.dist3(star["a"], (0, 0, 0)), 1e9)
        self.assertAlmostEqual(star["r"], 696_000e3 * nav_core.HALO_BODY_MARGIN)

    # --- golden chart values ------------------------------------------------

    def test_golden_route_length(self):
        self.assertAlmostEqual(nav_core.dist3(self.p_arc, self.p_cru),
                               self.ROUTE_M, delta=self.GOLDEN_TOL_M)

    def _peak_drop(self, p0, p1, band_n):
        crossings = nav_core.halo_band_crossings(p0, p1, nav_core.halo_band(band_n))
        self.assertEqual(len(crossings), 1)     # endpoint inside the belt: one pass
        return crossings[0]

    def test_golden_band5_both_directions(self):
        fwd = self._peak_drop(self.p_arc, self.p_cru, 5)
        rev = self._peak_drop(self.p_cru, self.p_arc, 5)
        self.assertAlmostEqual(fwd["peak_m"], self.B5_FWD_M, delta=self.GOLDEN_TOL_M)
        self.assertAlmostEqual(rev["peak_m"], self.B5_REV_M, delta=self.GOLDEN_TOL_M)
        # window brackets the peak, in travel order
        self.assertGreater(fwd["enter_m"], fwd["peak_m"])
        self.assertGreater(fwd["peak_m"], fwd["exit_m"])

    def test_golden_band1_both_directions(self):
        fwd = self._peak_drop(self.p_arc, self.p_cru, 1)
        rev = self._peak_drop(self.p_cru, self.p_arc, 1)
        self.assertAlmostEqual(fwd["peak_m"], self.B1_FWD_M, delta=self.GOLDEN_TOL_M)
        self.assertAlmostEqual(rev["peak_m"], self.B1_REV_M, delta=self.GOLDEN_TOL_M)

    def test_sum_identity(self):
        # The two directions reference the same crossing point, so their drop
        # distances sum to the route length exactly (Cornerstone's own
        # validation identity for the published charts).
        route = nav_core.dist3(self.p_arc, self.p_cru)
        fwd = self._peak_drop(self.p_arc, self.p_cru, 5)
        rev = self._peak_drop(self.p_cru, self.p_arc, 5)
        self.assertAlmostEqual(fwd["peak_m"] + rev["peak_m"], route, delta=1e3)

    def test_star_fallback_reads_peak_radius(self):
        # At <= 5,000 km of z over ~20 Gm of radius, the 3D distance to the
        # origin marker and the cylindrical peak radius agree within meters.
        fwd = self._peak_drop(self.p_arc, self.p_cru, 5)
        self.assertAlmostEqual(fwd["star_dist_peak_m"],
                               nav_core.halo_band(5)["peak_m"], delta=1e3)

    def test_gateway_chords_never_touch_the_belt(self):
        # Jump-point stations sit Gm off-plane; their chords cross the band
        # radii far above the rocks — the z gate must reject every band.
        gate = _halo_marker(self.nav, "Jumppoint Pyro")
        p_gate = poi_global_m(self.nav, gate, self.t)
        for band in nav_core.HALO_BANDS:
            self.assertEqual(
                nav_core.halo_band_crossings(p_gate, self.p_cru, band), [],
                f"band {band['band']} should be crossed off-plane only")

    def test_z_gate_synthetic(self):
        band5 = nav_core.halo_band(5)
        flat = nav_core.halo_band_crossings(
            (-25e9, 0, 0), (25e9, 0, 0), band5)
        high = nav_core.halo_band_crossings(
            (-25e9, 0, 8_000e3), (25e9, 0, 8_000e3), band5)
        self.assertEqual(len(flat), 2)          # through the interior: two passes
        self.assertEqual(high, [])              # same chord 8,000 km up: none

    # --- halo_locate ----------------------------------------------------------

    def test_locate_band_and_offplane(self):
        peak = nav_core.halo_band(5)["peak_m"]
        hit = nav_core.halo_locate((peak, 0, 800e3))
        self.assertEqual((hit["status"], hit["band"]), ("band", 5))
        self.assertAlmostEqual(hit["off_peak_m"], 0.0, delta=1.0)
        lofted = nav_core.halo_locate((peak, 0, 8_000e3))
        self.assertEqual((lofted["status"], lofted["band"]), ("band_offplane", 5))

    def test_locate_void_and_outside(self):
        void = nav_core.halo_locate((0, 19_750_000e3, 0))
        self.assertEqual(void["status"], "void")
        self.assertEqual(void["between"], [1, 2])
        inside = nav_core.halo_locate((19_000_000e3, 0, 0))
        self.assertEqual((inside["status"], inside["side"]), ("outside", "inward"))
        beyond = nav_core.halo_locate((0, 22_000_000e3, 0))
        self.assertEqual((beyond["status"], beyond["side"]), ("outside", "outward"))

    # --- system disambiguation (#31 in-halo bug) ------------------------------

    def test_in_halo_resolves_to_stanton_every_angle(self):
        # Regression: a deep-space fix inside the belt used to resolve to
        # Pyro/Nyx at some bearings, because the nearest-container fallback
        # mixes per-system frames (Pyro/Nyx bodies sit at their own origin,
        # ~20 Gm from the Stanton-frame halo ring). It must be Stanton from
        # every angle around the ring — the halo is a Stanton landmark.
        peak = nav_core.halo_band(5)["peak_m"]
        for deg in range(0, 360, 15):
            a = math.radians(deg)
            pos = (peak * math.cos(a), peak * math.sin(a), 0.0)
            self.assertTrue(nav_core.halo_contains(pos))
            self.assertEqual(nav_core.system_at(self.nav, pos),
                             nav_core.HALO_SYSTEM, msg=f"bearing {deg}")

    def test_halo_contains_bounds(self):
        peak = nav_core.halo_band(5)["peak_m"]
        # off-plane but within tolerance -> still in the halo
        self.assertTrue(nav_core.halo_contains((peak, 0, 5e8)))
        # far off-plane -> not the halo (radius-only match is not enough)
        self.assertFalse(nav_core.halo_contains((peak, 0, 2e9)))
        # inside the inner edge / beyond the outer edge -> not the halo
        self.assertFalse(nav_core.halo_contains((10_000_000e3, 0, 0)))
        self.assertFalse(nav_core.halo_contains((30_000_000e3, 0, 0)))

    # --- plan_halo_drop -------------------------------------------------------

    def test_plan_validates_inputs(self):
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(self.nav, start=self.arc)          # neither
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(self.nav, start=self.arc, band=5,
                                    target=self.cru)                   # both
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(self.nav, start=self.arc, band=11)

    def test_plan_band_peak_aim(self):
        vols = nav_core.body_volumes(self.nav, "Stanton")
        plan = nav_core.plan_halo_drop(self.nav, start=self.arc, band=5,
                                       aim="peak", volumes=vols)
        drop = plan["drop"]
        # peak aim lands the drop point on the surveyed densest radius
        r = math.hypot(drop["crossing_xyz"][0], drop["crossing_xyz"][1])
        self.assertAlmostEqual(r, nav_core.halo_band(5)["peak_m"], delta=1_000e3)
        self.assertGreater(drop["steep_deg"], 45)
        self.assertGreater(drop["enter_m"], drop["peak_m"])
        self.assertGreater(drop["peak_m"], drop["exit_m"])
        self.assertGreaterEqual(drop["exit_m"], nav_core.HALO_DROP_MIN_M)
        self.assertEqual(plan["legs"][-1]["kind"], "drop")
        self.assertFalse(plan["staged"])
        self.assertNotIn(drop["marker_id"], nav_core.HALO_PLACEHOLDER_POI_IDS)
        # alternates are distinct markers, each a full drop+leg pair the
        # client can promote without a re-plan round trip
        ids = [drop["marker_id"]] + [a["drop"]["marker_id"] for a in plan["alternates"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(all(a["leg"]["kind"] == "drop" for a in plan["alternates"]))

    def test_plan_band_aim_stretches_window(self):
        vols = nav_core.body_volumes(self.nav, "Stanton")
        peak = nav_core.plan_halo_drop(self.nav, start=self.arc, band=5,
                                       aim="peak", volumes=vols)
        band = nav_core.plan_halo_drop(self.nav, start=self.arc, band=5,
                                       aim="band", volumes=vols)
        self.assertGreater(band["drop"]["window_s"], peak["drop"]["window_s"])

    def test_plan_poi_mode(self):
        rock = nav_core.Poi(
            id=1000001, name="Big Q Rock", system="Stanton", container_name=None,
            type="asteroid", local_km=None,
            global_m=(14_000_000e3, -14_800_000e3, 900e3),
            latitude=None, longitude=None, height_m=None, qt_marker=False,
            custom=True)
        vols = nav_core.body_volumes(self.nav, "Stanton")
        direct = nav_core.plan_halo_drop(self.nav, start=self.arc, target=rock,
                                         volumes=vols, allow_staging=False)
        best = nav_core.plan_halo_drop(self.nav, start=self.arc, target=rock,
                                       volumes=vols)
        self.assertIn("expected_miss_m", direct["drop"])
        # the staged (T, M) pair scan must materially beat the direct chord
        self.assertTrue(best["staged"])
        self.assertLess(best["drop"]["expected_miss_m"],
                        0.6 * direct["drop"]["expected_miss_m"])
        self.assertEqual(best["legs"][0]["kind"], "travel")
        self.assertEqual(best["legs"][1]["kind"], "drop")
        self.assertEqual(best["target"]["name"], "Big Q Rock")

    def test_plan_staging_synthetic(self):
        # Start lofted 50,000 km above the belt: every band radius is crossed
        # far off-plane, so no direct chord exists; the planner must stage
        # through the inner marker and drop on the way back out.
        m_in = _space_poi(11, "Inner", (19_000_000e3, 0, 0), system="Stanton")
        m_out = _space_poi(12, "Outer", (23_000_000e3, 0, 0), system="Stanton")
        nav2 = _synthetic_nav([m_in, m_out], system="Stanton")
        start = nav_core.Poi(
            id=-1, name="your location", system="Stanton", container_name=None,
            type="", local_km=None, global_m=(20_320_000e3, 0, 50_000e3),
            latitude=None, longitude=None, height_m=None, qt_marker=False)
        plan = nav_core.plan_halo_drop(nav2, start=start, band=5,
                                       markers=[m_in, m_out])
        self.assertTrue(plan["staged"])
        self.assertEqual(plan["legs"][0]["to"], "Inner")
        self.assertEqual(plan["drop"]["marker_name"], "Outer")
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(nav2, start=start, band=5,
                                    markers=[m_in, m_out], allow_staging=False)

    def test_second_crossing_reported(self):
        # A chord through the belt interior crosses the band twice; the far
        # pass is surfaced as the alternate window.
        a = _space_poi(21, "A", (23_000_000e3, 0, 0), system="Stanton")
        b = _space_poi(22, "B", (-23_000_000e3, 1_000_000e3, 0), system="Stanton")
        nav2 = _synthetic_nav([a, b], system="Stanton")
        plan = nav_core.plan_halo_drop(nav2, start=a, band=5, markers=[b])
        self.assertIn("second_crossing", plan["drop"])
        second = plan["drop"]["second_crossing"]
        self.assertLess(second["peak_m"], plan["drop"]["peak_m"])

    def test_plan_carries_map_coordinates(self):
        # The HALO MAP needs real positions: plan start, staging hop, and each
        # drop's marker. crossing_xyz was already there.
        vols = nav_core.body_volumes(self.nav, "Stanton")
        plan = nav_core.plan_halo_drop(self.nav, start=self.arc, band=5,
                                       volumes=vols)
        self.assertEqual(tuple(plan["start"]["xyz"]), tuple(self.p_arc))
        r = math.hypot(plan["drop"]["marker_xyz"][0], plan["drop"]["marker_xyz"][1])
        self.assertGreater(r, 1e9)          # a real system position, not a stub
        self.assertTrue(all("marker_xyz" in a["drop"] for a in plan["alternates"]))
        # staged plans position the hop too (synthetic staging fixture)
        m_in = _space_poi(11, "Inner", (19_000_000e3, 0, 0), system="Stanton")
        m_out = _space_poi(12, "Outer", (23_000_000e3, 0, 0), system="Stanton")
        nav2 = _synthetic_nav([m_in, m_out], system="Stanton")
        lofted = nav_core.Poi(
            id=-1, name="your location", system="Stanton", container_name=None,
            type="", local_km=None, global_m=(20_320_000e3, 0, 50_000e3),
            latitude=None, longitude=None, height_m=None, qt_marker=False)
        staged = nav_core.plan_halo_drop(nav2, start=lofted, band=5,
                                         markers=[m_in, m_out])
        self.assertEqual(tuple(staged["legs"][0]["to_xyz"]), (19_000_000e3, 0, 0))

    # --- obstruction: endpoint-in-volume rule (v0.51.1 regression) -----------

    def test_chord_obstructed_endpoint_in_margin(self):
        vols = [{"kind": "sphere", "a": (0, 0, 0), "b": None, "r": 960e3,
                 "body_r": 800e3, "warning_id": None, "system": "Stanton",
                 "body": "X"}]
        orbit = (910e3, 0, 0)          # inside the margin, outside the body
        self.assertFalse(nav_core.chord_obstructed(orbit, (5e9, 0, 0), vols))
        self.assertTrue(nav_core.chord_obstructed(orbit, (-5e9, 0, 0), vols))
        surface = (795e3, 0, 0)        # terrain sits under the body sphere
        self.assertFalse(nav_core.chord_obstructed(surface, (5e9, 0, 0), vols))
        self.assertTrue(nav_core.chord_obstructed(surface, (-5e9, 0, 0), vols))
        # the margin still applies unchanged to fly-past chords
        self.assertTrue(nav_core.chord_obstructed(
            (5e9, 900e3, 0), (-5e9, 900e3, 0), vols))
        self.assertFalse(nav_core.chord_obstructed(
            (5e9, 1_000e3, 0), (-5e9, 1_000e3, 0), vols))

    def test_plan_from_low_orbit_station(self):
        # Baijini Point orbits 910 km from ArcCorp's center — inside the 960 km
        # margin sphere. v0.51.0 rejected every chord from it ("no viable drop
        # route from here"); the endpoint rule must let departures through.
        vols = nav_core.body_volumes(self.nav, "Stanton")
        baijini = next(p for p in self.nav.pois.values()
                       if "Baijini" in p.name and p.system == "Stanton")
        plan = nav_core.plan_halo_drop(self.nav, start=baijini, band=5,
                                       volumes=vols)
        self.assertEqual(plan["legs"][-1]["kind"], "drop")

    def test_plan_from_every_stanton_marker(self):
        # The invariant the app promises: a band drop is plannable from any
        # marker in the system (orbital stations, surface outposts, all of it).
        vols = nav_core.body_volumes(self.nav, "Stanton")
        fails = []
        for p in self.nav.qt_markers:
            if p.system != "Stanton":
                continue
            try:
                nav_core.plan_halo_drop(self.nav, start=p, band=5, volumes=vols)
            except ValueError:
                fails.append(p.name)
        self.assertEqual(fails, [])

    def test_frame_at_system_hint_disambiguates_deep_space(self):
        # Every system's data centers on its own (0,0,0) in one numeric space,
        # so this genuine Stanton position sits NEARER a Pyro container than any
        # Stanton one — the raw heuristic names the wrong system. Lofted 3 Gm
        # off-plane so it's outside the Aaron Halo envelope (see
        # test_in_halo_resolves_to_stanton_every_angle) — this isolates the
        # system_hint mechanism, not the halo_contains geometric shortcut.
        ambiguous = (14_000_000e3, -14_800_000e3, 3_000_000e3)
        self.assertFalse(nav_core.halo_contains(ambiguous))
        self.assertNotEqual(nav_core.system_at(self.nav, ambiguous), "Stanton")
        poi = nav_core.custom_poi_from_position(
            self.nav, ambiguous, self.t, "Halo Rock", "asteroid", 1000010,
            system_hint="Stanton")
        self.assertEqual(poi.system, "Stanton")
        # near a container the detection wins — a hint can't mis-stamp it
        daymar = next(c for c in self.nav.containers.values()
                      if c.system == "Stanton" and c.name == "Daymar")
        surface = (daymar.pos[0] + daymar.body_radius + 1_000,
                   daymar.pos[1], daymar.pos[2])
        near = nav_core.custom_poi_from_position(
            self.nav, surface, self.t, "Camp", "outpost", 1000011,
            system_hint="Pyro")
        self.assertEqual(near.system, "Stanton")

    # --- deep-space capture regression (#31 prerequisite) ---------------------

    def test_frame_at_deep_space_resolves_system(self):
        # A capture 20 Gm out detects no container; it must still stamp the
        # nearest-container system (not "Unknown", which made travel_cost
        # treat the POI as cross-system and unroutable).
        pos = (20_320_000e3, 0.0, 0.0)
        poi = nav_core.custom_poi_from_position(
            self.nav, pos, self.t, "Halo Rock", "asteroid", 1000009)
        self.assertEqual(poi.system, "Stanton")
        self.assertIsNone(poi.container_name)
        self.assertEqual(poi.global_m, pos)


class ContainerDriftTests(unittest.TestCase):
    """Upstream feed revisions rename containers ('ARC-L1' -> 'ARC L1') and
    delete them outright ('Wide Forest Station', whose 70,000 km grid held the
    org's ARC-L1 cluster survey marks) — 2026-08-06. Stored custom POIs and
    observations reference their anchor by name, so resolve_container folds
    naming drift and register_ghost_containers recovers deleted anchors from
    the shipped snapshot."""

    STATION_POS = (16_729_220_034.0, -19_942_048_185.0, 2_239_765.0)

    def _row(self, name):
        x, y, z = self.STATION_POS
        return {"ObjectContainer": name, "System": "Stanton",
                "Type": "Refinery Station", "InternalName": "",
                "XCoord": x, "YCoord": y, "ZCoord": z,
                "BodyRadius": 0, "OrbitalMarkerRadius": 0,
                "GRIDRadius": 70_148_056, "RotationSpeedX": 0,
                "RotationAdjustmentX": 0}

    def _mark(self, cname):
        return nav_core.Poi(
            id=1_000_001, name="cluster mark", system="Stanton",
            container_name=cname, type="survey",
            local_km=(10.0, 0.0, 0.0), global_m=None,
            latitude=None, longitude=None, height_m=None,
            qt_marker=False, custom=True,
            survey={"rocks": "dense", "zone_id": 7},
        )

    def test_resolve_container_folds_naming_drift(self):
        nav = nav_core.parse_data([self._row("ARC L1")], [])
        cont = nav.containers[("Stanton", "ARC L1")]
        # old-spelling anchor, tab wart, case — all reach the renamed row
        self.assertIs(nav.resolve_container("Stanton", "ARC-L1"), cont)
        self.assertIs(nav.resolve_container("Stanton", "arc l1\t"), cont)
        self.assertIsNone(nav.resolve_container("Nyx", "ARC-L1"))     # system-scoped
        self.assertIsNone(nav.resolve_container("Stanton", "CRU-L1"))

    def test_ghost_recovers_deleted_anchor(self):
        nav = nav_core.parse_data([], [])          # feed lost the station
        mark = self._mark("Wide Forest Station")
        nav.pois[mark.id] = mark
        ghosted = nav_core.register_ghost_containers(
            nav, lambda: [self._row("Wide Forest Station\t")])   # snapshot's tab wart
        self.assertEqual(ghosted, ["Wide Forest Station (Stanton)"])
        g = poi_global_m(nav, mark, nav_core.ROTATION_EPOCH)
        self.assertIsNotNone(g)
        self.assertAlmostEqual(g[0], self.STATION_POS[0] + 10_000.0, delta=1.0)
        # the mark is back on the survey surfaces, zone tag intact
        marks = nav_core.survey_marks(nav, "Stanton")
        self.assertEqual([m["zone_id"] for m in marks], [7])
        # ghosts resolve stored anchors ONLY — a new capture at the old
        # station position must not detect a deleted container
        self.assertIsNone(nav_core.detect_container(nav, self.STATION_POS))

    def test_ghosts_not_loaded_when_anchors_resolve(self):
        nav = nav_core.parse_data([self._row("Wide Forest Station")], [])
        nav.pois[1_000_001] = self._mark("Wide Forest Station")

        def _boom():
            raise AssertionError("snapshot loaded with nothing missing")
        self.assertEqual(nav_core.register_ghost_containers(nav, _boom), [])

    def test_anchor_absent_from_snapshot_stays_dark(self):
        nav = nav_core.parse_data([], [])
        nav.pois[1_000_001] = self._mark("Never Existed Station")
        ghosted = nav_core.register_ghost_containers(
            nav, lambda: [self._row("Wide Forest Station")])
        self.assertEqual(ghosted, [])
        self.assertIsNone(poi_global_m(nav, nav.pois[1_000_001],
                                       nav_core.ROTATION_EPOCH))


class BeltRegistryTests(unittest.TestCase):
    """Multi-system expansion (#35): the per-system belt registry (Glaciem
    Ring pockets from the datamined containers, Pyro fields from the wiki
    locations feed), the Nyx/Pyro locate classifiers, system disambiguation,
    and pocket-mode drop planning. Registry counts/geometry are pinned against
    the committed feeds; solver fixtures are SELF-DERIVED from datamined
    coordinates (no community survey exists for these systems — the in-game
    verification pass is the external oracle, docs/halo-finder-expansion.md §7)."""

    @classmethod
    def setUpClass(cls):
        cls.nav = load_data(DATA_DIR)
        nav_core.assign_qt_markers(cls.nav)
        locs = json.loads((DATA_DIR / "locations.json").read_text())["locations"]
        cls.belts = nav_core.build_belt_registry(cls.nav, locs)

    # --- registry shape (pinned against the committed feeds) -----------------

    def test_glaciem_pocket_registry(self):
        nyx = self.belts["Nyx"]
        self.assertEqual(nyx["kind"], "ring")
        pockets = nyx["pockets"]
        kinds = {k: sum(1 for p in pockets if p["kind"] == k)
                 for k in ("general", "mission", "levski")}
        # 351 since the 2026-08-07 sync: upstream relocated 30 mission arcs to
        # the 48 Gm Keeger Belt (they're tombstoned, not Glaciem pockets).
        self.assertEqual(len(pockets), 351)
        self.assertEqual(kinds, {"general": 300, "mission": 50, "levski": 1})
        for p in pockets:
            r = math.hypot(p["xyz"][0], p["xyz"][1])
            self.assertAlmostEqual(r, nav_core.GLACIEM_R_M, delta=5e6)
            self.assertLessEqual(abs(p["xyz"][2]), 1e6)     # razor-thin plane
            self.assertGreater(p["grid_radius_m"], 0)
            self.assertNotIn("Fstreamable", p["key"])
        # sorted by ring angle (stable order for the UI's arc rendering)
        angles = [math.atan2(p["xyz"][1], p["xyz"][0]) for p in pockets]
        self.assertEqual(angles, sorted(angles))

    def test_keeger_segments_registry(self):
        """#36 phase 1: the datamined mission arcs (2026-08 upstream) claimed
        geometrically into the Nyx registry with belt-qualified KGR- keys —
        never as Glaciem pockets, never in any AUTO pool."""
        segs = self.belts["Nyx"]["segments"]
        self.assertEqual(len(segs), 30)
        for s in segs:
            self.assertTrue(s["key"].startswith("KGR-"), s["key"])
            self.assertEqual(s["kind"], "mission")
            r = math.hypot(s["xyz"][0], s["xyz"][1])
            self.assertAlmostEqual(r, nav_core.KEEGER_R_M, delta=nav_core.KEEGER_RADIAL_TOL_M)
            self.assertGreater(s["grid_radius_m"], 0)
        # belt-qualified on purpose: the SAME trailing key names a tombstoned
        # Glaciem pocket at 15 Gm — and no segment leaked into the ring pool
        self.assertIn("KGR-Mission_Genrl_001_001", {s["key"] for s in segs})
        self.assertFalse({s["key"] for s in segs}
                         & {p["key"] for p in self.belts["Nyx"]["pockets"]})

    def test_keeger_segment_key_fold(self):
        self.assertEqual(
            nav_core.keeger_segment_key("keeger_segment_mission_genrl_001_001"),
            "KGR-mission_genrl_001_001")
        self.assertEqual(nav_core.keeger_segment_key("Keeger_Segment_Wtn-004_Fstreamable"),
                         "KGR-Wtn-004")

    def test_keeger_locate_names_datamined_segment(self):
        segs = self.belts["Nyx"]["segments"]
        pos = segs[0]["xyz"]
        # No org pocket there: segment annotation carries the radar geometry.
        kg = nav_core.keeger_locate(pos, [], segs)
        self.assertEqual(kg["status"], "keeger")
        self.assertEqual(kg["segment"]["key"], segs[0]["key"])
        self.assertIn("center_xyz", kg["segment"])
        # An org surveyed pocket at the same spot stays the PRIMARY identity.
        pk = {"key": "SVY-9", "marks": 3, "xyz": pos,
              "grid_radius_m": nav_core.GLACIEM_POCKET_RADIUS_M}
        kg = nav_core.keeger_locate(pos, [pk], segs)
        self.assertEqual(kg["status"], "keeger_pocket")
        self.assertEqual(kg["pocket"]["key"], "SVY-9")
        self.assertEqual(kg["segment"]["key"], segs[0]["key"])

    def test_kgr_pin_rejects_with_contract_guidance(self):
        """No marker chord passes near any datamined arc (measured: best
        approach 0.59 Gm off with every station marker loaded) — a KGR pin
        must fail with the contract-access explanation, not a generic error."""
        segs = self.belts["Nyx"]["segments"]
        start = next(p for p in self.nav.pois.values()
                     if p.system == "Nyx" and p.qt_marker)
        with self.assertRaises(ValueError) as cm:
            nav_core.plan_halo_drop(self.nav, start=start, pockets=[segs[0]])
        self.assertIn("contract", str(cm.exception))
        self.assertIn("⛏", str(cm.exception))

    def test_glaciem_pockets_reject_off_ring_segments(self):
        """The 2026-08-06 starmap revision relocated 30 mission arcs to the
        48 Gm Keeger Belt while keeping them Nyx AsteroidBelt containers —
        ring membership must be geometric, not taxonomic, or the planner aims
        drops 33 Gm off the ring."""
        nav = nav_core.NavData()
        for name, pos in [
            ("Glaciemring_Segment_Wtn-001", (nav_core.GLACIEM_R_M, 0.0, 0.0)),
            ("keeger_segment_mission_genrl_001_001", (48.0e9, 0.0, 0.0)),
        ]:
            nav.containers[("Nyx", name)] = nav_core.Container(
                name=name, system="Nyx", type="AsteroidBelt",
                internal_name=name, pos=pos, body_radius=0, om_radius=0,
                grid_radius=nav_core.GLACIEM_POCKET_RADIUS_M,
                rotation_speed=0, rotation_adjustment=0,
            )
        keys = [p["key"] for p in nav_core.glaciem_pockets(nav)]
        self.assertEqual(keys, ["Wtn-001"])

    def test_pyro_field_registry(self):
        fields = self.belts["Pyro"]["fields"]
        self.assertEqual(len(fields), 102)                  # 16 L-points + 86 RMBs
        akiro = [f for f in fields if "Akiro" in f["name"]]
        self.assertEqual(len(akiro), 1)
        self.assertEqual(akiro[0]["shell"], "Pyro I")
        # a Terminus-shell field groups under the player-facing planet name
        pyr6 = next(f for f in fields if f["name"].startswith("PYR6"))
        self.assertEqual(pyr6["shell"], "Terminus (Pyro VI)")
        # only unmarked resource fields: every entry has coords + uuid
        for f in fields:
            self.assertTrue(f["uuid"])
            self.assertEqual(len(f["xyz"]), 3)

    def test_pyro_rmb_sites_are_jump_targets(self):
        """RMB-* sites are QT-able in-game though the wiki types them
        non-QT (2026-10-06: a zone built on RMB-SAIC was drop-planned via
        Terminus). Once the catalog is imported they are markers, leave the
        drop-field list, and anchor a survey zone built on them; the
        unconfirmed PYR L-point fields stay drop targets."""
        import copy
        locs = copy.deepcopy(json.loads(
            (DATA_DIR / "locations.json").read_text())["locations"])
        self.assertEqual(nav_core.correct_wiki_qt_valid(locs), 86)
        self.assertEqual(nav_core.correct_wiki_qt_valid(locs), 0)  # idempotent
        rec = next(r for r in locs if r["name"] == "RMB-SAIC")
        self.assertTrue(rec["qt_valid"])
        self.assertFalse(next(r for r in locs if r["name"] == "PYR1 L1")["qt_valid"])

        nav = load_data(DATA_DIR)
        nav_core.add_wiki_pois(nav, locs)
        nav_core.assign_qt_markers(nav)
        saic = next(p for p in nav.qt_markers
                    if p.system == "Pyro" and p.name == "RMB-SAIC")
        fields = nav_core.build_belt_registry(nav, locs)["Pyro"]["fields"]
        self.assertEqual(len(fields), 16)
        self.assertTrue(all(f["name"].startswith(("PYR", "Akiro")) for f in fields))

        # A mark ~12 km off the site anchors the zone to it.
        g = rec["global_m"]
        mark = _survey_mark(9_000_001, (g[0] + 12_000.0, g[1], g[2]),
                            ores=["Riccite (Ore)"], system="Pyro")
        name, d = nav_core.nearest_qt_marker(nav, mark, nav_core.ROTATION_EPOCH)
        self.assertEqual(name, "RMB-SAIC")
        anchor = nav_core.belt_zone_qt_anchor(
            nav, [{"nearest_qt": name, "nearest_qt_dist_m": d}], "Pyro")
        self.assertEqual(anchor["id"], saic.id)

    def test_stanton_row_unchanged(self):
        st = self.belts["Stanton"]
        self.assertEqual(st["kind"], "bands")
        self.assertIs(st["bands"], nav_core.HALO_BANDS)
        self.assertIn("Cornerstone", st["attribution"])

    # --- system disambiguation ------------------------------------------------

    def test_glaciem_contains_bounds(self):
        r = nav_core.GLACIEM_R_M
        self.assertTrue(nav_core.glaciem_contains((r, 0, 0)))
        self.assertTrue(nav_core.glaciem_contains((0, -r, 50e6)))
        # outside the deliberately razor-thin envelope
        self.assertFalse(nav_core.glaciem_contains((r + 200e6, 0, 0)))
        self.assertFalse(nav_core.glaciem_contains((r, 0, 200e6)))
        # the Aaron Halo is NOT the Glaciem Ring (non-overlapping radii)
        self.assertFalse(nav_core.glaciem_contains((20_320_000e3, 0, 0)))
        self.assertFalse(nav_core.halo_contains((r, 0, 0)))

    def test_system_at_resolves_all_belts(self):
        self.assertEqual(nav_core.system_at(self.nav, (20_320_000e3, 0, 0)),
                         "Stanton")
        self.assertEqual(
            nav_core.system_at(self.nav, (nav_core.GLACIEM_R_M, 0, 0)), "Nyx")
        # Keeger (#36): a hint-less fix at the 48 Gm ring must resolve Nyx —
        # the nearest-container guess names Stanton out here (whose outermost
        # body orbits 28.9 Gm), which stamped survey marks into the wrong
        # system and dropped them from the org's Nyx map.
        self.assertEqual(
            nav_core.system_at(self.nav, (nav_core.KEEGER_R_M, 1.0e9, 0)),
            "Nyx")

    # --- locate classifiers ---------------------------------------------------

    def test_glaciem_locate_verdicts(self):
        pockets = self.belts["Nyx"]["pockets"]
        pk = next(p for p in pockets if p["kind"] == "general")
        at = nav_core.glaciem_locate(pk["xyz"], pockets)
        self.assertEqual(at["status"], "pocket")
        self.assertEqual(at["pocket"]["key"], pk["key"])
        self.assertLess(at["pocket"]["center_off_m"], 1.0)
        # a ring point rotated half the typical gap sits in the void, with the
        # arc distance back to the nearest pocket reported
        a = math.atan2(pk["xyz"][1], pk["xyz"][0]) + math.radians(0.4)
        mid = (nav_core.GLACIEM_R_M * math.cos(a),
               nav_core.GLACIEM_R_M * math.sin(a), 0.0)
        void = nav_core.glaciem_locate(mid, pockets)
        self.assertEqual(void["status"], "ring_void")
        self.assertGreater(void["pocket"]["arc_m"], 10_000e3)
        off = nav_core.glaciem_locate((10.0e9, 0, 0), pockets)
        self.assertEqual(off["status"], "off_ring")
        self.assertAlmostEqual(off["to_ring_m"], 5.0e9, delta=1e7)

    def _survey_mark(self, xyz, rocks, ores=(), salvage=False, mid=1):
        return {"id": 1_000_000 + mid, "name": f"Survey {mid}", "xyz": tuple(xyz),
                "rocks": rocks, "positive": rocks != "none",
                "ores": list(ores), "salvage": salvage, "owner_handle": None}

    def test_annotate_glaciem_survey_barren_and_rich(self):
        pockets = self.belts["Nyx"]["pockets"]
        pk = next(p for p in pockets if p["kind"] == "general")
        other = next(p for p in pockets
                     if p["kind"] == "general" and p["key"] != pk["key"])
        c = pk["xyz"]
        # Three empty marks inside pk (nearest to center = 4 km); one dense
        # Iron mark inside `other`; one far mark that belongs to NEITHER pocket.
        marks = [
            self._survey_mark((c[0] + 4_000, c[1], c[2]), "none", mid=1),
            self._survey_mark((c[0], c[1] + 900_000, c[2]), "none", mid=2),
            self._survey_mark((c[0] - 2_000_000, c[1], c[2]), "none", mid=3),
            self._survey_mark((other["xyz"][0], other["xyz"][1] + 50_000,
                               other["xyz"][2]), "dense", ores=["Iron (Ore)"], mid=4),
            self._survey_mark((10.0e9, 0.0, 0.0), "dense", mid=5),  # off-ring
        ]
        ann = nav_core.annotate_glaciem_survey(pockets, marks)
        by = {p["key"]: p for p in ann}
        self.assertEqual(by[pk["key"]]["survey"]["status"], "barren")
        self.assertEqual(by[pk["key"]]["survey"]["marks"], 3)
        self.assertEqual(by[pk["key"]]["survey"]["positive"], 0)
        self.assertAlmostEqual(by[pk["key"]]["survey"]["closest_center_m"],
                               4_000, delta=1.0)
        self.assertEqual(by[other["key"]]["survey"]["status"], "dense")
        self.assertEqual(by[other["key"]]["survey"]["ores"], ["Iron (Ore)"])
        # unsurveyed pockets carry no overlay; the off-ring mark is unassigned
        self.assertEqual(sum(1 for p in ann if "survey" in p), 2)
        # originals never mutated
        self.assertNotIn("survey", pk)

    def test_glaciem_pocket_survey_lookup(self):
        pockets = self.belts["Nyx"]["pockets"]
        pk = next(p for p in pockets if p["kind"] == "general")
        marks = [self._survey_mark((pk["xyz"][0] + 3_000, pk["xyz"][1],
                                    pk["xyz"][2]), "none", mid=1)]
        ann = nav_core.annotate_glaciem_survey(pockets, marks)
        inside = nav_core.glaciem_pocket_survey(
            (pk["xyz"][0] + 1_000, pk["xyz"][1], pk["xyz"][2]), ann)
        self.assertEqual(inside["status"], "barren")
        # a ring-void point between pockets sees no verdict
        a = math.atan2(pk["xyz"][1], pk["xyz"][0]) + math.radians(0.4)
        mid = (nav_core.GLACIEM_R_M * math.cos(a),
               nav_core.GLACIEM_R_M * math.sin(a), 0.0)
        self.assertIsNone(nav_core.glaciem_pocket_survey(mid, ann))

    def test_barren_pocket_downranked_not_dropped(self):
        # Identical geometry, one pocket surveyed barren: the unsurveyed pocket
        # wins, but the barren one keeps a positive score (still selectable).
        barren = {"key": "Wtn-barren", "survey": {"status": "barren"}}
        cands = [
            {"hit": True, "miss_m": 1_000.0, "flown_m": 1e9, "pocket": barren},
            {"hit": True, "miss_m": 1_000.0, "flown_m": 1e9,
             "pocket": {"key": "Wtn-unknown"}},
        ]
        nav_core._score_halo_pocket_cands(cands)
        self.assertLess(cands[0]["score"], cands[1]["score"])
        self.assertGreater(cands[0]["score"], 0.0)
        self.assertAlmostEqual(
            cands[0]["score"], cands[1]["score"] * nav_core.GLACIEM_BARREN_PENALTY,
            delta=1e-9)

    def test_glaciem_locate_carries_radar_geometry(self):
        # The live in-pocket radar (#36) needs center + envelope + signed offset.
        pockets = self.belts["Nyx"]["pockets"]
        pk = next(p for p in pockets if p["kind"] == "general")
        c = pk["xyz"]
        pos = (c[0] + 300_000, c[1] - 120_000, c[2] - 8_000)
        v = nav_core.glaciem_locate(pos, pockets)
        self.assertEqual(v["status"], "pocket")
        rp = v["pocket"]
        self.assertAlmostEqual(rp["dx"], 300_000, delta=1.0)
        self.assertAlmostEqual(rp["dy"], -120_000, delta=1.0)
        self.assertAlmostEqual(rp["dz"], -8_000, delta=1.0)
        self.assertEqual([round(x) for x in rp["center_xyz"]],
                         [round(x) for x in c])
        self.assertGreater(rp["grid_radius_m"], 0)
        # radar geometry rides along even in the ring-void (nearest pocket)
        a = math.atan2(c[1], c[0]) + math.radians(0.4)
        void = nav_core.glaciem_locate(
            (nav_core.GLACIEM_R_M * math.cos(a),
             nav_core.GLACIEM_R_M * math.sin(a), 0.0), pockets)
        self.assertEqual(void["status"], "ring_void")
        self.assertIn("center_xyz", void["pocket"])

    def test_field_locate_verdicts(self):
        fields = self.belts["Pyro"]["fields"]
        akiro = next(f for f in fields if "Akiro" in f["name"])
        at = nav_core.field_locate(akiro["xyz"], fields)
        self.assertEqual(at["status"], "field")
        self.assertEqual(at["field"]["name"], akiro["name"])
        far = nav_core.field_locate((0.0, 0.0, 5.0e9), fields)
        self.assertEqual(far["status"], "space")
        self.assertIn("field", far)                     # nearest still reported

    # --- pocket-mode planning (synthetic: exact known-answer geometry) --------

    def _ring_fixture(self):
        # Radial chord Inner(13 Gm) -> Outer(17 Gm) passes dead through a
        # pocket on the ring; a second pocket a quarter-turn away is off-chord.
        inner = _space_poi(11, "Inner", (13.0e9, 0, 0), system="Nyx")
        outer = _space_poi(12, "Outer", (17.0e9, 0, 0), system="Nyx")
        on = {"key": "Wtn-001", "kind": "general",
              "xyz": (nav_core.GLACIEM_R_M, 0.0, 0.0),
              "grid_radius_m": nav_core.GLACIEM_POCKET_RADIUS_M}
        off = {"key": "Wtn-090", "kind": "general",
               "xyz": (0.0, nav_core.GLACIEM_R_M, 0.0),
               "grid_radius_m": nav_core.GLACIEM_POCKET_RADIUS_M}
        return _synthetic_nav([inner, outer], system="Nyx"), inner, outer, [on, off]

    def test_pocket_plan_hits_on_chord_pocket(self):
        nav2, inner, outer, pockets = self._ring_fixture()
        plan = nav_core.plan_halo_drop(nav2, start=inner, pockets=pockets,
                                       system="Nyx", markers=[outer])
        self.assertEqual((plan["system"], plan["mode"]), ("Nyx", "pocket"))
        d = plan["drop"]
        self.assertEqual(d["pocket"]["key"], "Wtn-001")
        self.assertTrue(d["pocket"]["hit"])
        self.assertLess(d["expected_miss_m"], 1.0)      # dead-on radial chord
        # drop number = distance from the ring crossing to Outer = 2 Gm
        self.assertAlmostEqual(d["peak_m"], 2.0e9, delta=1e6)
        self.assertIn("Star Citizen game data", plan["attribution"])

    def test_pocket_plan_stages_when_direct_chords_miss(self):
        # Lofted 1 Gm above the ring: the direct chord to Outer passes far
        # over every pocket, so the planner must stage through Inner and hit
        # the pocket on the flat Inner -> Outer chord.
        nav2, inner, outer, pockets = self._ring_fixture()
        start = nav_core.Poi(
            id=-1, name="your location", system="Nyx", container_name=None,
            type="", local_km=None, global_m=(nav_core.GLACIEM_R_M, 0, 1.0e9),
            latitude=None, longitude=None, height_m=None, qt_marker=False)
        plan = nav_core.plan_halo_drop(nav2, start=start, pockets=pockets,
                                       system="Nyx", markers=[inner, outer])
        self.assertTrue(plan["staged"])
        self.assertTrue(plan["drop"]["pocket"]["hit"])
        self.assertEqual(plan["legs"][0]["kind"], "travel")
        self.assertEqual(plan["legs"][1]["kind"], "drop")

    def test_pocket_plan_validates_inputs(self):
        nav2, inner, outer, pockets = self._ring_fixture()
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(nav2, start=inner, pockets=pockets, band=5,
                                    system="Nyx", markers=[outer])   # two goals
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(nav2, start=inner, pockets=[],
                                    system="Nyx", markers=[outer])   # no ring data

    # --- pocket-mode planning (real dataset, self-derived fixture) -----------

    def test_pocket_plan_from_gateway_real_data(self):
        # Raw dataset (wiki catalog off) has only ~5 Nyx markers, so a true
        # in-pocket hit isn't guaranteed — but the plan must exist, target a
        # real pocket near the ring radius, and miss by no more than a couple
        # of grid radii. (With the wiki markers folded in, the same start
        # yields sub-2,000 km in-pocket hits — exercised in test_app.)
        gate = next(p for p in self.nav.qt_markers
                    if p.system == "Nyx" and "Pyro" in p.name)
        gen = [p for p in self.belts["Nyx"]["pockets"] if p["kind"] == "general"]
        plan = nav_core.plan_halo_drop(
            self.nav, start=gate, pockets=gen, system="Nyx",
            volumes=nav_core.body_volumes(self.nav, "Nyx"))
        d = plan["drop"]
        r = math.hypot(d["crossing_xyz"][0], d["crossing_xyz"][1])
        self.assertAlmostEqual(r, nav_core.GLACIEM_R_M, delta=50e6)
        self.assertLess(d["expected_miss_m"], 3 * nav_core.GLACIEM_POCKET_RADIUS_M)
        # alternates offer distinct markers (pocket mode generates one
        # candidate per (marker, pocket) pair — no rescored twins)
        ids = [d["marker_id"]] + [a["drop"]["marker_id"] for a in plan["alternates"]]
        self.assertEqual(len(ids), len(set(ids)))

    def test_pyro_field_plan_real_data(self):
        # Single-point POI mode with a registry target: plannable from a real
        # Pyro station against the raw dataset's markers.
        fields = self.belts["Pyro"]["fields"]
        akiro = next(f for f in fields if "Akiro" in f["name"])
        target = nav_core.Poi(
            id=-2, name=akiro["name"], system="Pyro", container_name=None,
            type="Asteroid Field", local_km=None, global_m=akiro["xyz"],
            latitude=None, longitude=None, height_m=None, qt_marker=False)
        start = next(p for p in self.nav.qt_markers
                     if p.system == "Pyro" and "Ruin" in p.name)
        plan = nav_core.plan_halo_drop(
            self.nav, start=start, target=target, system="Pyro",
            volumes=nav_core.body_volumes(self.nav, "Pyro"))
        self.assertEqual((plan["system"], plan["mode"]), ("Pyro", "poi"))
        self.assertEqual(plan["target"]["name"], akiro["name"])
        self.assertIn("expected_miss_m", plan["drop"])
        self.assertIn("CC BY-SA", plan["attribution"])


def _survey_mark(pid, xyz, rocks="dense", ores=(), private=False,
                 system="Nyx", payload=True, created=None):
    return nav_core.Poi(
        id=pid, name=f"mark {pid}", system=system, container_name=None,
        type="survey", local_km=None,
        global_m=(float(xyz[0]), float(xyz[1]), float(xyz[2])),
        latitude=None, longitude=None, height_m=None, qt_marker=False,
        custom=True, private=private, created=created,
        survey=({"rocks": rocks, "ores": list(ores)} if payload else None))


class BeltSurveyTests(unittest.TestCase):
    """Belt survey (#36): the Keeger region, tier-1 surveyed pockets (live
    from the FIRST rock mark — a mark is ground truth), the tier-2 field
    model's sample gate, the keeger locate verdicts, and planning into a
    surveyed pocket. All synthetic fixtures — the survey exists precisely
    because no game data does."""

    KR = nav_core.KEEGER_R_M

    def _nav_with(self, marks, extra_pois=()):
        nav = _synthetic_nav(list(extra_pois), system="Nyx")
        for m in marks:
            nav.pois[m.id] = m
        return nav

    def test_keeger_contains_bounds(self):
        self.assertTrue(nav_core.keeger_contains((self.KR, 0, 0)))
        self.assertTrue(nav_core.keeger_contains((0, -self.KR - 2.0e9, 0.5e9)))
        self.assertFalse(nav_core.keeger_contains((self.KR + 3.0e9, 0, 0)))
        self.assertFalse(nav_core.keeger_contains((self.KR, 0, 1.5e9)))
        # the Glaciem Ring is not the Keeger Belt (and vice versa)
        self.assertFalse(nav_core.keeger_contains((nav_core.GLACIEM_R_M, 0, 0)))
        self.assertFalse(nav_core.glaciem_contains((self.KR, 0, 0)))

    def test_first_mark_is_a_live_pocket(self):
        nav = self._nav_with([_survey_mark(1_000_001, (self.KR, 0, 0))])
        pockets = nav_core.survey_pockets(nav, "Nyx")
        self.assertEqual(len(pockets), 1)
        pk = pockets[0]
        self.assertEqual(pk["key"], "SVY-1")
        self.assertEqual((pk["kind"], pk["marks"]), ("surveyed", 1))
        self.assertEqual(pk["xyz"], (self.KR, 0.0, 0.0))
        self.assertEqual(pk["grid_radius_m"], nav_core.GLACIEM_POCKET_RADIUS_M)

    def test_nearby_marks_merge_and_refine(self):
        off = nav_core.SURVEY_MERGE_M * 0.5
        nav = self._nav_with([
            _survey_mark(1_000_001, (self.KR, 0, 0), ores=("Aluminum",)),
            _survey_mark(1_000_002, (self.KR + off, 0, 0), rocks="sparse",
                         ores=("Gold",)),
            _survey_mark(1_000_003, (0, self.KR, 0)),        # far: own pocket
        ])
        pockets = nav_core.survey_pockets(nav, "Nyx")
        self.assertEqual(len(pockets), 2)
        merged = next(p for p in pockets if p["marks"] == 2)
        self.assertEqual(merged["key"], "SVY-1")             # anchor = lowest id
        self.assertAlmostEqual(merged["xyz"][0], self.KR + off / 2, delta=1.0)
        self.assertEqual(merged["density"], "dense")          # densest member
        self.assertEqual(merged["ores"], ["Aluminum", "Gold"])

    def test_negative_marks_bound_but_never_target(self):
        nav = self._nav_with([_survey_mark(1_000_001, (self.KR, 0, 0),
                                           rocks="none")])
        self.assertEqual(nav_core.survey_pockets(nav, "Nyx"), [])
        # a negative near a positive caps the pocket's envelope
        near = nav_core.GLACIEM_POCKET_RADIUS_M            # negative one pocket-radius out
        nav2 = self._nav_with([
            _survey_mark(1_000_001, (self.KR, 0, 0)),
            _survey_mark(1_000_002, (self.KR + near, 0, 0), rocks="none"),
        ])
        pk = nav_core.survey_pockets(nav2, "Nyx")[0]
        self.assertLess(pk["grid_radius_m"], nav_core.GLACIEM_POCKET_RADIUS_M)

    def test_private_glaciem_and_payloadless_marks(self):
        nav = self._nav_with([
            _survey_mark(1_000_001, (self.KR, 0, 0), private=True),   # excluded
            _survey_mark(1_000_002, (nav_core.GLACIEM_R_M, 0, 0)),    # glaciem: excluded
            _survey_mark(1_000_003, (0, self.KR, 0), payload=False),  # defaults +medium
        ])
        pockets = nav_core.survey_pockets(nav, "Nyx")
        self.assertEqual(len(pockets), 1)
        self.assertEqual((pockets[0]["key"], pockets[0]["density"]),
                         ("SVY-3", "medium"))

    def test_field_model_gate_and_stats(self):
        few = [_survey_mark(1_000_000 + i,
                            (self.KR * math.cos(i * 0.2),
                             self.KR * math.sin(i * 0.2), 0))
               for i in range(10)]
        nav = self._nav_with(few)
        self.assertIsNone(nav_core.survey_field_model(
            nav_core.survey_marks(nav, "Nyx")))
        many = [_survey_mark(
                    1_000_000 + i,
                    ((self.KR + (i % 5 - 2) * 1e8) * math.cos(i * 0.21),
                     (self.KR + (i % 5 - 2) * 1e8) * math.sin(i * 0.21),
                     (i % 3 - 1) * 2e8))
                for i in range(30)]
        nav2 = self._nav_with(many)
        model = nav_core.survey_field_model(nav_core.survey_marks(nav2, "Nyx"))
        self.assertEqual(model["samples"], 30)
        self.assertAlmostEqual(model["r_med_m"], self.KR, delta=3e8)
        self.assertLessEqual(model["half_height_m"], 2.1e8)
        self.assertGreater(model["coverage"], 0.05)

    def test_keeger_locate_verdicts(self):
        nav = self._nav_with([_survey_mark(1_000_001, (self.KR, 0, 0))])
        pockets = nav_core.survey_pockets(nav, "Nyx")
        at = nav_core.keeger_locate((self.KR, 0, 100e3), pockets)
        self.assertEqual(at["status"], "keeger_pocket")
        self.assertEqual(at["pocket"]["key"], "SVY-1")
        region = nav_core.keeger_locate((0, self.KR + 1.0e9, 0), pockets)
        self.assertEqual(region["status"], "keeger")
        self.assertAlmostEqual(region["to_ring_m"], 1.0e9, delta=1e6)
        self.assertIsNone(nav_core.keeger_locate((20e9, 0, 0), pockets))

    # --- arrival candidates + staging cost sanity (#37 routing fix) ----------

    def test_arrival_when_marker_sits_inside_pocket(self):
        # The QV-Breaker shape: cluster centroid slightly BEYOND the station
        # as seen from the start — the old early-exit-only solver t-clamped
        # every direct chord and staged across the system (or 400'd).
        start = _space_poi(11, "Levski-ish", (46.5e9, 0, 0), system="Nyx")
        stn = _space_poi(12, "BRK-320", (48.0e9, 0, 0), system="Nyx")
        far = _space_poi(13, "Far Stage", (48.0e9, 30.0e9, 0), system="Nyx")
        mark = _survey_mark(1_000_001, (48.003e9, 0, 0))   # 3,000 km past stn
        nav = self._nav_with([mark], extra_pois=[start, stn, far])
        plan = nav_core.plan_halo_drop(
            nav, start=start, pockets=nav_core.survey_pockets(nav, "Nyx"),
            system="Nyx", markers=[stn, far])
        self.assertFalse(plan["staged"])
        d = plan["drop"]
        self.assertTrue(d.get("arrival"))
        self.assertEqual(d["marker_name"], "BRK-320")
        self.assertEqual(d["peak_m"], 0.0)                 # complete the jump
        self.assertTrue(d["pocket"]["hit"])
        self.assertAlmostEqual(d["expected_miss_m"], 3.0e6, delta=1.0)
        self.assertEqual(len(plan["legs"]), 1)

    def test_arrival_creep_window(self):
        # The ARC-L2 shape (v0.71.0): marks ring the rocks but the fitted
        # envelope stops 300 km short of the station — arrival still wins
        # (arrive + creep), no cross-system staging hop.
        start = _space_poi(11, "Far Start", (40.0e9, 0, 0), system="Nyx")
        R = nav_core.GLACIEM_POCKET_RADIUS_M
        stn = _space_poi(12, "ARC-L2-ish", (48.0e9 + R + 300e3, 0, 0),
                         system="Nyx")
        stage = _space_poi(13, "Stage", (48.0e9, 30.0e9, 0), system="Nyx")
        mark = _survey_mark(1_000_001, (48.0e9, 0, 0))
        nav = self._nav_with([mark], extra_pois=[start, stn, stage])
        plan = nav_core.plan_halo_drop(
            nav, start=start, pockets=nav_core.survey_pockets(nav, "Nyx"),
            system="Nyx", markers=[stn, stage])
        d = plan["drop"]
        self.assertTrue(d.get("arrival"))
        self.assertFalse(plan["staged"])
        self.assertAlmostEqual(d["creep_m"], 300e3, delta=1e3)
        # …but a station 2,000 km outside is past the creep doctrine: no
        # arrival candidate, and with only that (too-close-to-drop) chord
        # available the plan honestly rejects instead of over-extending.
        stn2 = _space_poi(14, "Too Far", (48.0e9 + R + 2_000e3, 0, 0),
                          system="Nyx")
        nav2 = self._nav_with([_survey_mark(1_000_001, (48.0e9, 0, 0))],
                              extra_pois=[start, stn2])
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(
                nav2, start=start, pockets=nav_core.survey_pockets(nav2, "Nyx"),
                system="Nyx", markers=[stn2], allow_staging=False)

    def test_scan_lines_rollup_and_quality_stats(self):
        lines = nav_core.clean_scan_lines([
            {"ore": " Gold ", "pct": 30, "q": 650}, {"ore": "Gold", "pct": 50, "q": 325},
            {"ore": "Iron", "pct": 10},                     # Q unread: still comp
            {"ore": "", "pct": 5}, {"ore": "X", "pct": 0}, {"ore": "Y", "pct": "?"}])
        self.assertEqual([ln["ore"] for ln in lines], ["Gold", "Gold", "Iron"])
        comp, q = nav_core.scan_lines_rollup(lines)
        self.assertEqual(comp, {"Gold": 80.0, "Iron": 10.0})
        self.assertEqual(q, {"Gold": 447})   # (30·650 + 50·325) / 80 = 446.9 → 447

        def mk(mid, sq):
            return {"xyz": (self.KR, 0, 0), "positive": True, "rocks": "dense",
                    "ores": list(sq), "salvage": False, "id": mid,
                    "scan": {"comp": {o: 20.0 for o in sq}, "q": sq}}
        fit = nav_core.survey_cluster_fit(
            [mk(1, {"Gold": 900}), mk(2, {"Gold": 300, "Iron": 120}),
             mk(3, {"Iron": None})], [])
        self.assertEqual(fit["q_scans"], 2)
        self.assertEqual(fit["scan_q"]["Gold"],
                         {"n": 2, "q": 600, "q_min": 300, "q_max": 900, "band": 5.5})
        # bands B8 + B3 (gold) + B1 (iron) — the surface chart's exact shape
        self.assertEqual(fit["bands"], {"1": 1, "3": 1, "8": 1})
        self.assertEqual(fit["avg_band"], 4.0)
        # no Q anywhere → the keys are absent, not zeroed
        bare = nav_core.survey_cluster_fit([mk(4, {"Iron": None})], [])
        self.assertNotIn("bands", bare)

    def test_scan_line_may_carry_only_a_q(self):
        # The node form's single-Q case: quality read, share not.
        lines = nav_core.clean_scan_lines([
            {"ore": "Gold", "q": 700}, {"ore": "Iron", "pct": 40},
            {"ore": "Tin"}])                                  # neither → dropped
        self.assertEqual(lines, [{"ore": "Gold", "q": 700}, {"ore": "Iron", "pct": 40.0}])
        comp, q = nav_core.scan_lines_rollup(lines)
        self.assertEqual((comp, q), ({"Iron": 40.0}, {"Gold": 700}))
        # …and a Q-only mark reaches the zone's quality rollup
        fit = nav_core.survey_cluster_fit([{
            "xyz": (self.KR, 0, 0), "positive": True, "rocks": "dense", "id": 1,
            "ores": ["Gold"], "salvage": False, "scan": {"q": {"Gold": 700}}}], [])
        self.assertEqual((fit["scans"], fit["scan_q"]["Gold"]["q"]), (1, 700))
        # a share-weighted Q wins over a bare one for the same ore
        _, q2 = nav_core.scan_lines_rollup(nav_core.clean_scan_lines([
            {"ore": "Gold", "q": 100}, {"ore": "Gold", "pct": 20, "q": 800}]))
        self.assertEqual(q2, {"Gold": 800})

    def test_belt_zone_qt_anchor_needs_a_majority(self):
        stn = _space_poi(12, "Arc Station", (self.KR, 0, 0), system="Nyx")
        stn.qt_marker = True
        nav = self._nav_with([], extra_pois=[stn])
        nav_core.index_qt_markers(nav)

        def m(name, d):
            return {"nearest_qt": name, "nearest_qt_dist_m": d}
        a = nav_core.belt_zone_qt_anchor(
            nav, [m("Arc Station", 20e3), m("Arc Station", 40e3),
                  m("Arc Station", 900e3)], "Nyx")
        self.assertEqual((a["id"], a["name"], a["marks"]), (12, "Arc Station", 2))
        self.assertIn(a["dist_m"], (20000, 40000))
        # one mark on the way out of the station doesn't anchor a deep field
        self.assertIsNone(nav_core.belt_zone_qt_anchor(
            nav, [m("Arc Station", 20e3), m("Arc Station", 5e6),
                  m(None, None)], "Nyx"))

    def test_scan_stats_rs_bases(self):
        def mk(mid, ores, rs):
            return {"xyz": (self.KR, 0, 0), "positive": True, "rocks": "dense",
                    "ores": ores, "salvage": False,
                    "scan": {"rs": rs} if rs else None, "id": mid}
        fit = nav_core.survey_cluster_fit(
            [mk(1, ["Gold (Raw)"], 3585), mk(2, ["Gold (Raw)"], 7170),
             mk(3, ["Gold (Raw)", "Quartz (Raw)"], 10755),   # multi-ore: no base math
             mk(4, ["Quartz (Raw)"], None)], [])
        self.assertEqual(fit["rs_bases"], {"Gold (Raw)": 3585})   # gcd(3585,7170)
        self.assertEqual(fit["rs_seen"], [3585, 7170, 10755])
        self.assertEqual(fit["scans"], 3)      # rs-only rocks count as scans

    def test_arrival_bypasses_drop_floor_for_close_markers(self):
        # Marker 45,000 km away (well under the 200,000 km early-exit
        # run-up): arrival is still a plan — the old solver had nothing.
        start = _space_poi(11, "Close Start", (self.KR - 45e6, 0, 0), system="Nyx")
        stn = _space_poi(12, "Arc Station", (self.KR, 0, 0), system="Nyx")
        mark = _survey_mark(1_000_001, (self.KR + 2e6, 0, 0))
        nav = self._nav_with([mark], extra_pois=[start, stn])
        plan = nav_core.plan_halo_drop(
            nav, start=start, pockets=nav_core.survey_pockets(nav, "Nyx"),
            system="Nyx", markers=[stn])
        self.assertTrue(plan["drop"].get("arrival"))
        self.assertFalse(plan["staged"])

    def test_arrival_respects_obstruction(self):
        # A body dead between start and the in-pocket marker: no arrival, no
        # other chord → the honest 400 (the mark still lives on the map).
        start = _space_poi(11, "Blocked Start", (44.0e9, 0, 0), system="Nyx")
        stn = _space_poi(12, "Far Side Station", (48.0e9, 0, 0), system="Nyx")
        mark = _survey_mark(1_000_001, (48.002e9, 0, 0))
        nav = self._nav_with([mark], extra_pois=[start, stn])
        vols = [{"a": (46.0e9, 0, 0), "r": 1.0e9, "body_r": 0.8e9}]
        with self.assertRaises(ValueError):
            nav_core.plan_halo_drop(
                nav, start=start, pockets=nav_core.survey_pockets(nav, "Nyx"),
                system="Nyx", markers=[stn], volumes=vols,
                allow_staging=False)

    def test_poi_mode_arrival(self):
        # POI mode: a marker within the good-miss threshold of the target is
        # an arrival, beating any early-exit geometry.
        start = _space_poi(11, "Start", (44.0e9, 0, 0), system="Nyx")
        stn = _space_poi(12, "Near Station", (48.0e9, 0, 0), system="Nyx")
        target = _space_poi(99, "Wreck", (48.0e9, 20e6, 0), system="Nyx",
                            qt=False)
        nav = self._nav_with([], extra_pois=[start, stn, target])
        plan = nav_core.plan_halo_drop(
            nav, start=start, target=target, system="Nyx", markers=[stn])
        self.assertTrue(plan["drop"].get("arrival"))
        self.assertAlmostEqual(plan["drop"]["expected_miss_m"], 20e6, delta=1.0)

    def test_staging_cost_sanity_prefers_cheap_near_miss(self):
        # Direct chord near-misses the pocket by ~2.3 radii on a 4 Gm flight;
        # the only staged hit crosses ~60 Gm of system. The old rule took the
        # staged hit unconditionally; the sanity rule says creep the last
        # 12,000 km instead.
        start = _space_poi(11, "S", (44.0e9, 0, 0), system="Nyx")
        m1 = _space_poi(12, "Ahead", (52.0e9, 0, 0), system="Nyx")
        stage = _space_poi(13, "Detour Stage", (44.0e9, 30.0e9, 0), system="Nyx")
        # aim marker for the staged hit: the stage→m2 chord passes dead
        # through the pocket center
        m2 = _space_poi(14, "Across", (52.0e9, -30.0e9, 0), system="Nyx")
        mark = _survey_mark(1_000_001, (48.0e9, 12e6, 0))   # 12,000 km off-chord
        nav = self._nav_with([mark], extra_pois=[start, m1, stage, m2])
        pockets = nav_core.survey_pockets(nav, "Nyx")
        plan = nav_core.plan_halo_drop(
            nav, start=start, pockets=pockets, system="Nyx",
            markers=[m1, stage, m2])
        self.assertFalse(plan["staged"])                    # sanity rule fired
        d = plan["drop"]
        self.assertFalse(d["pocket"]["hit"])                # honest near-miss
        self.assertLessEqual(d["expected_miss_m"],
                             3.0 * d["pocket"]["grid_radius_m"])
        # ...but a WIDE direct miss (beyond 3× the envelope) still stages:
        far_mark = _survey_mark(1_000_002, (48.0e9, 30e6, 0))  # ~5.8 radii off
        nav2 = self._nav_with([far_mark], extra_pois=[start, m1, stage, m2])
        plan2 = nav_core.plan_halo_drop(
            nav2, start=start, pockets=nav_core.survey_pockets(nav2, "Nyx"),
            system="Nyx", markers=[m1, stage, m2])
        self.assertTrue(plan2["staged"])
        self.assertTrue(plan2["drop"]["pocket"]["hit"])

    def test_plan_into_surveyed_pocket(self):
        # Radial chord Inner(44 Gm) -> Outer(52 Gm) passes dead through the
        # org's first surveyed pocket at 48 Gm: plannable from mark #1.
        inner = _space_poi(11, "Inner", (44.0e9, 0, 0), system="Nyx")
        outer = _space_poi(12, "Outer", (52.0e9, 0, 0), system="Nyx")
        mark = _survey_mark(1_000_001, (self.KR, 0, 0), ores=("Aluminum",))
        nav = self._nav_with([mark], extra_pois=[inner, outer])
        plan = nav_core.plan_halo_drop(
            nav, start=inner, pockets=nav_core.survey_pockets(nav, "Nyx"),
            system="Nyx", markers=[outer])
        d = plan["drop"]
        self.assertTrue(d["pocket"]["hit"])
        self.assertEqual(d["pocket"]["kind"], "surveyed")
        self.assertEqual(d["pocket"]["marks"], 1)          # confidence badge
        self.assertEqual(d["pocket"]["ores"], ["Aluminum"])
        self.assertAlmostEqual(d["peak_m"], 4.0e9, delta=1e6)


class RadarLayerTests(unittest.TestCase):
    """Radar reference layers (#37 slice 0): landmark POIs near a pocket
    (radar_ref_pois) and the pocket-plane survey heatmap (survey_heat_cells).
    Synthetic fixtures throughout."""

    C = (48.0e9, 0.0, 0.0)   # pocket center on the Keeger ring
    R = nav_core.GLACIEM_POCKET_RADIUS_M

    # --- radar_ref_pois -----------------------------------------------------

    def _ref_nav(self):
        near = _space_poi(11, "Near Station", (self.C[0] + 2e6, 0, 0), system="Nyx")
        far = _space_poi(12, "Far Station", (self.C[0] + 9e12, 0, 0), system="Nyx")
        noqt = _space_poi(13, "Wreck Marker", (self.C[0], 3e6, 0), system="Nyx", qt=False)
        alien = _space_poi(14, "Phantom", (self.C[0] + 2e6, 0, 0), system="Stanton")
        mark = _survey_mark(1_000_001, (self.C[0], -1e6, 0))
        mine = nav_core.Poi(
            id=1_000_002, name="My Pin", system="Nyx", container_name=None,
            type="Custom", local_km=None, global_m=(self.C[0], 0, 4e6),
            latitude=None, longitude=None, height_m=None, qt_marker=False,
            custom=True, owner_id=77, private=True)
        bad = _space_poi(15, "Bogus Import", (self.C[0] - 2e6, 0, 0), system="Nyx")
        bad.disabled = True
        return _synthetic_nav([near, far, noqt, alien, mark, mine, bad],
                              system="Nyx")

    def test_ref_pois_filters(self):
        nav = self._ref_nav()
        rows = nav_core.radar_ref_pois(nav, "Nyx", self.C, 10e6)
        names = [r["name"] for r in rows]
        # in: the near landmarks; out: far (radius), Phantom (same coords but
        # ANOTHER system's frame), the survey mark (heatmap's layer), the
        # private pin (not my viewer), the admin-disabled import
        self.assertEqual(names, ["Near Station", "Wreck Marker"])
        self.assertTrue(rows[0]["qt"])
        self.assertFalse(rows[1]["qt"])
        self.assertLess(rows[0]["dist_m"], rows[1]["dist_m"])

    def test_ref_pois_private_visible_to_owner_and_cap(self):
        nav = self._ref_nav()
        rows = nav_core.radar_ref_pois(nav, "Nyx", self.C, 10e6,
                                       viewer_owner_ids={77})
        self.assertIn("My Pin", [r["name"] for r in rows])
        self.assertTrue(next(r for r in rows if r["name"] == "My Pin")["custom"])
        capped = nav_core.radar_ref_pois(nav, "Nyx", self.C, 10e6,
                                         viewer_owner_ids={77}, cap=1)
        self.assertEqual([r["name"] for r in capped], ["Near Station"])

    # --- survey_heat_cells ----------------------------------------------------

    def _marks(self):
        cx = self.C[0]
        return nav_core.survey_marks(_synthetic_nav([
            # cluster A: two dense Gold marks in one spot
            _survey_mark(1_000_001, (cx + 1e6, 1e6, 0), ores=("Gold",),
                         created=1000.0),
            _survey_mark(1_000_002, (cx + 1.1e6, 1.1e6, 0), ores=("Gold", "Quartz"),
                         created=2000.0),
            # cluster B: a sparse Aluminum find on the far side, age unknown
            _survey_mark(1_000_003, (cx - 3e6, -3e6, 0), rocks="sparse",
                         ores=("Aluminum",)),
            # cluster C: surveyed empty
            _survey_mark(1_000_004, (cx, -4e6, 1e5), rocks="none",
                         created=3000.0),
            # far away: another pocket entirely — must not leak in
            _survey_mark(1_000_005, (0.0, 48.0e9, 0), ores=("Bexalite",),
                         created=3000.0),
        ], system="Nyx"), "Nyx")

    def test_heat_cells_bucketing_and_composition(self):
        heat = nav_core.survey_heat_cells(self._marks(), self.C, self.R)
        self.assertEqual(heat["n_marks"], 4)              # far mark excluded
        # nice-rounded cell edge ≈ R/8 (5,196 km / 8 → 500 km bucket)
        self.assertEqual(heat["cell_m"], 500e3)
        cells = heat["cells"]
        gold = next(c for c in cells if c["top"] == "Gold")
        self.assertEqual((gold["n"], gold["pos_n"], gold["barren"]), (2, 2, False))
        self.assertEqual(gold["density"], 5.0)            # both dense
        self.assertEqual(gold["last_t"], 2000.0)
        # comp: shrunk probabilities, Gold dominant over Quartz in this cell
        self.assertGreater(gold["comp"]["Gold"], gold["comp"]["Quartz"])
        barren = next(c for c in cells if c["barren"])
        self.assertEqual((barren["pos_n"], barren["top"], barren["density"]),
                         (0, None, 0.0))
        sparse = next(c for c in cells if c["top"] == "Aluminum")
        self.assertEqual(sparse["density"], 1.0)
        self.assertIsNone(sparse["last_t"])               # created unknown

    def test_heat_cells_age_window(self):
        marks = self._marks()
        # window ending at t_ref=2500 spanning 1000s: keeps created>=1500 —
        # the t=2000 Gold mark and the t=3000 barren mark, nothing else
        heat = nav_core.survey_heat_cells(marks, self.C, self.R,
                                          window_s=1000.0, t_ref=2500.0)
        self.assertEqual(heat["n_marks"], 2)
        self.assertEqual({c["top"] for c in heat["cells"]}, {"Gold", None})
        gold = next(c for c in heat["cells"] if c["top"] == "Gold")
        self.assertEqual(gold["n"], 1)                    # t=1000 twin windowed out
        # the created-less mark appears ONLY with no window (unknown ≠ fresh)
        tops = {c["top"] for c in
                nav_core.survey_heat_cells(marks, self.C, self.R)["cells"]}
        self.assertIn("Aluminum", tops)
        wide = nav_core.survey_heat_cells(marks, self.C, self.R,
                                          window_s=1e9, t_ref=2500.0)
        self.assertNotIn("Aluminum", {c["top"] for c in wide["cells"]})

    def test_heat_cells_empty_and_top_tiebreak(self):
        empty = nav_core.survey_heat_cells([], self.C, self.R)
        self.assertEqual((empty["n_marks"], empty["cells"]), (0, []))
        # equal counts → alphabetical winner, deterministic across runs
        tie = nav_core.survey_marks(_synthetic_nav([
            _survey_mark(1_000_001, (self.C[0], 0, 0), ores=("Zirconium", "Agricium")),
        ], system="Nyx"), "Nyx")
        cell = nav_core.survey_heat_cells(tie, self.C, self.R)["cells"][0]
        self.assertEqual(cell["top"], "Agricium")

    def test_survey_marks_carry_created(self):
        marks = self._marks()
        self.assertEqual(next(m for m in marks if m["id"] == 1_000_001)["created"],
                         1000.0)
        self.assertIsNone(next(m for m in marks if m["id"] == 1_000_003)["created"])


class SurveyValueTests(unittest.TestCase):
    """Survey value layer (#37 slice 1): survey_value bases (ores/density/
    salvage lane) and the per-pool tercile annotation. Prices are the
    build_resource_values 'resource' category shape."""

    PRICES = {
        "Gold (Raw)": {"sell": 6000, "tier": "high"},
        "Quartz (Raw)": {"sell": 400, "tier": "low"},
        "Aluminum (Ore)": {"sell": 300, "tier": "low", "refined": True},
    }   # median sell = 400

    @staticmethod
    def _cluster(key="SVY-1", positive=2, density="dense", ores=(),
                 salvage=False, **kw):
        return {"key": key, "positive": positive, "density": density,
                "ores": list(ores), "salvage": salvage, "marks": positive,
                **kw}

    def test_ores_basis(self):
        v = nav_core.survey_value(
            self._cluster(ores=["Gold (Raw)", "Quartz (Raw)"]), self.PRICES)
        # dense (w=5) × mean(6000, 400)
        self.assertEqual((v["score"], v["basis"], v["tier"], v["salvage"]),
                         (16000, "ores", None, False))

    def test_suffix_and_case_tolerant_lookup(self):
        v = nav_core.survey_value(self._cluster(ores=["gold"]), self.PRICES)
        self.assertEqual((v["score"], v["basis"]), (30000, "ores"))
        v2 = nav_core.survey_value(self._cluster(ores=["ALUMINUM (ORE)"]),
                                   self.PRICES)
        self.assertEqual(v2["score"], 1500)     # 5 × 300

    def test_density_basis_when_no_priced_ores(self):
        v = nav_core.survey_value(
            self._cluster(density="medium", ores=["Unobtanium"]), self.PRICES)
        # medium (w=2.5) × median sell 400
        self.assertEqual((v["score"], v["basis"]), (1000, "density"))
        # no prices at all → nothing honest to say
        self.assertIsNone(nav_core.survey_value(self._cluster(ores=[]), {}))

    def test_barren_and_salvage_lanes(self):
        self.assertIsNone(nav_core.survey_value(
            self._cluster(positive=0, density=None), self.PRICES))
        v = nav_core.survey_value(
            self._cluster(positive=0, density=None, salvage=True), self.PRICES)
        self.assertEqual((v["score"], v["tier"], v["basis"], v["salvage"]),
                         (None, None, "salvage", True))
        # mixed: rocks + a wreck → ore economics stand, ⚙ rides along
        mixed = nav_core.survey_value(
            self._cluster(ores=["Gold (Raw)"], salvage=True), self.PRICES)
        self.assertEqual((mixed["basis"], mixed["salvage"]), ("ores", True))
        self.assertEqual(mixed["score"], 30000)

    def test_scanned_basis_quality_weight_is_gated_and_per_ore(self):
        base = dict(ores=["Gold (Raw)", "Quartz (Raw)"],
                    scan_comp={"Gold (Raw)": 10.0, "Quartz (Raw)": 50.0}, scans=3)
        plain = nav_core.survey_value(self._cluster(**base), self.PRICES)
        # dense 5 × (0.10·6000 + 0.50·400) = 4000, no quality yet
        self.assertEqual((plain["score"], plain["quality"]), (4000, False))
        # Gold rated B8 on 3 rocks → gold term ×2; quartz unrated stays ×1
        q = dict(base, q_scans=3, avg_band=8.0,
                 scan_q={"Gold (Raw)": {"n": 3, "q": 1000, "band": 8.0}})
        v = nav_core.survey_value(self._cluster(**q), self.PRICES)
        self.assertEqual((v["score"], v["quality"], v["avg_band"]),
                         (5 * (0.10 * 6000 * 2 + 0.50 * 400), True, 8.0))
        # below BELT_QUALITY_MIN_SCANS the rating is shown, never weighted
        thin = nav_core.survey_value(self._cluster(**dict(q, q_scans=2)), self.PRICES)
        self.assertEqual((thin["score"], thin["quality"]), (4000, False))

    def test_glaciem_overlay_shape(self):
        pk = {"key": "Wtn-042", "kind": "general",
              "survey": {"positive": 1, "status": "sparse",
                         "ores": ["Quartz (Raw)"], "salvage": False,
                         "marks": 1}}
        v = nav_core.survey_value(pk, self.PRICES)
        self.assertEqual((v["score"], v["basis"]), (400, "ores"))   # 1 × 400

    def test_scanned_basis_outranks_presence(self):
        # Scan comp × price is the strongest signal (#37 slice 3): a 20%
        # Gold + 30% Quartz rock at dense (w=5) = 5 × (0.2×6000 + 0.3×400).
        c = self._cluster(ores=["Gold (Raw)"], scans=2,
                          scan_comp={"Gold (Raw)": 20.0, "Quartz (Raw)": 30.0})
        v = nav_core.survey_value(c, self.PRICES)
        self.assertEqual((v["basis"], v["scans"], v["score"]),
                         ("scanned", 2, 6600))
        # unpriced-only scan falls back to the ore-presence basis
        v2 = nav_core.survey_value(
            self._cluster(ores=["Gold (Raw)"], scans=1,
                          scan_comp={"Unobtanium": 50.0}), self.PRICES)
        self.assertEqual(v2["basis"], "ores")

    def test_annotate_pool_terciles_and_purity(self):
        clusters = [
            self._cluster("A", ores=["Gold (Raw)"]),                # 30000
            self._cluster("B", density="medium", ores=["Unobtanium"]),  # 1000
            self._cluster("C", density="sparse", ores=["Quartz (Raw)"]),  # 400
            self._cluster("D", positive=0, density=None),           # no value
            self._cluster("E", positive=0, density=None, salvage=True),  # ⚙
        ]
        out = nav_core.annotate_survey_values(clusters, self.PRICES)
        tiers = {c["key"]: (c.get("value") or {}).get("tier") for c in out}
        self.assertEqual(tiers,
                         {"A": "high", "B": "medium", "C": "low",
                          "D": None, "E": None})
        self.assertNotIn("value", out[3])                  # barren: no key
        self.assertEqual(out[4]["value"]["basis"], "salvage")
        # inputs never mutated (they may come from the survey_state cache)
        self.assertTrue(all("value" not in c for c in clusters))

    def test_annotate_single_and_empty_pools(self):
        one = nav_core.annotate_survey_values(
            [self._cluster("A", ores=["Gold (Raw)"])], self.PRICES)
        self.assertEqual(one[0]["value"]["tier"], "medium")   # flat pool
        self.assertEqual(nav_core.annotate_survey_values([], self.PRICES), [])


class SurveyGapTests(unittest.TestCase):
    """Coverage gaps (#37 slice 4): the exact angle-interval union, wrap
    handling, radial filtering, plannability probe and survey_state cache."""

    KR = nav_core.KEEGER_R_M
    TWO_PI = 2.0 * math.pi

    @staticmethod
    def _mk(angle, r=None, mid=1_000_001):
        r = nav_core.KEEGER_R_M if r is None else r
        return {"id": mid, "xyz": (r * math.cos(angle), r * math.sin(angle), 0.0),
                "positive": True, "rocks": "dense", "ores": [], "salvage": False,
                "zone_id": None, "created": None, "scan": None,
                "name": "m", "owner_handle": None}

    def test_empty_survey_is_one_full_gap(self):
        nav = _synthetic_nav([], system="Nyx")
        g = nav_core.survey_gaps(nav, "Nyx", [], [])
        self.assertEqual(g["coverage"], 0.0)
        self.assertEqual(len(g["arcs"]), 1)
        self.assertAlmostEqual(g["arcs"][0]["arc_m"], self.TWO_PI * self.KR,
                               delta=1.0)
        self.assertAlmostEqual(g["total_gap_m"], self.TWO_PI * self.KR, delta=1.0)

    def test_single_cluster_wraps_to_one_gap(self):
        nav = _synthetic_nav([], system="Nyx")
        g = nav_core.survey_gaps(nav, "Nyx", [self._mk(0.0)], [])
        w = nav_core.SURVEY_MERGE_M / self.KR
        self.assertAlmostEqual(g["coverage"], (2 * w) / self.TWO_PI, places=9)
        self.assertEqual(len(g["arcs"]), 1)          # wraps the seam: ONE arc
        self.assertAlmostEqual(g["arcs"][0]["arc_m"],
                               (self.TWO_PI - 2 * w) * self.KR, delta=1.0)

    def test_two_clusters_two_gaps_with_near_keys(self):
        nav = _synthetic_nav([], system="Nyx")
        marks = [self._mk(0.0, mid=1_000_001), self._mk(math.pi / 2, mid=1_000_002)]
        pockets = [
            {"key": "SVY-1", "xyz": marks[0]["xyz"]},
            {"key": "SVY-2", "xyz": marks[1]["xyz"]},
        ]
        g = nav_core.survey_gaps(nav, "Nyx", marks, pockets)
        self.assertEqual(len(g["arcs"]), 2)
        # the short gap (0 → π/2) hugs both clusters; the long one wraps
        short, long_ = sorted(g["arcs"], key=lambda a: a["arc_m"])
        self.assertAlmostEqual(short["arc_m"] + long_["arc_m"]
                               + 4 * nav_core.SURVEY_MERGE_M,
                               self.TWO_PI * self.KR, delta=1.0)
        self.assertIn(short["near_key"], ("SVY-1", "SVY-2"))

    def test_off_ring_marks_cover_nothing(self):
        nav = _synthetic_nav([], system="Nyx")
        far = self._mk(0.0, r=self.KR + nav_core.KEEGER_RADIAL_TOL_M
                       + nav_core.SURVEY_MERGE_M + 1e6)
        g = nav_core.survey_gaps(nav, "Nyx", [far], [])
        self.assertEqual(g["coverage"], 0.0)

    def test_plannability_probe_against_marker_chords(self):
        # A marker-pair chord passes EXACTLY through the big gap's midpoint
        # → plannable; strip the markers → expedition (creep = probe miss).
        marks = [self._mk(math.pi)]      # covered at π → gap mid lands at 0
        mid_xyz = (self.KR, 0.0, 0.0)
        a = _space_poi(11, "A", (self.KR - 4e9, -8e9, 0), system="Nyx")
        b = _space_poi(12, "B", (self.KR + 4e9, 8e9, 0), system="Nyx")
        nav = _synthetic_nav([a, b], system="Nyx")
        g = nav_core.survey_gaps(nav, "Nyx", marks, [])
        arc = g["arcs"][0]
        self.assertAlmostEqual(arc["mid_xyz"][0], mid_xyz[0], delta=2e6)
        self.assertTrue(arc["plannable"])
        self.assertLess(arc["probe_miss_m"], nav_core.POCKET_MISS_CEILING_M)
        g2 = nav_core.survey_gaps(_synthetic_nav([], system="Nyx"),
                                  "Nyx", marks, [])
        self.assertFalse(g2["arcs"][0]["plannable"])
        self.assertIsNone(g2["arcs"][0]["creep_m"])   # no chords at all

    def test_pocket_reach_classification(self):
        # A marker-pair chord through pocket A → reachable (flight 0); B
        # sits 2 Gm off every chord → unreachable; no markers → unreachable.
        a = _space_poi(11, "A", (self.KR - 4e9, -8e9, 0), system="Nyx")
        b = _space_poi(12, "B", (self.KR + 4e9, 8e9, 0), system="Nyx")
        nav = _synthetic_nav([a, b], system="Nyx")
        R = nav_core.GLACIEM_POCKET_RADIUS_M
        pockets = [
            {"key": "ON", "xyz": (self.KR, 0.0, 0.0), "grid_radius_m": R},
            {"key": "OFF", "xyz": (self.KR, 2.0e9, 0.0), "grid_radius_m": R},
        ]
        out = nav_core.pocket_reach(nav, "Nyx", pockets)
        by = {p["key"]: p for p in out}
        self.assertTrue(by["ON"]["reachable"])
        self.assertEqual(by["ON"]["reach_m"], 0.0)     # chord hits the envelope
        self.assertFalse(by["OFF"]["reachable"])
        self.assertGreater(by["OFF"]["reach_m"], nav_core.POCKET_REACH_MAX_M)
        # inputs never mutated (registry rows)
        self.assertNotIn("reachable", pockets[0])
        none = nav_core.pocket_reach(_synthetic_nav([], system="Nyx"),
                                     "Nyx", pockets)
        self.assertFalse(none[0]["reachable"])
        self.assertIsNone(none[0]["reach_m"])

    def test_survey_state_carries_and_refreshes_gaps(self):
        nav = _synthetic_nav([], system="Nyx")
        nav.belts = {"Nyx": {"kind": "ring", "pockets": [],
                             "attribution": "t"}}
        g0 = nav_core.survey_state(nav, "Nyx")["gaps"]
        self.assertEqual(g0["coverage"], 0.0)
        nav.pois[1_000_001] = _survey_mark(1_000_001, (self.KR, 0, 0))
        nav.touch()
        g1 = nav_core.survey_state(nav, "Nyx")["gaps"]
        self.assertGreater(g1["coverage"], 0.0)


class DeriveSurveyStatsTests(unittest.TestCase):
    """Survey activity stats (#37 §5.2): sessions derived from the mark
    stream (gap bridge + zone split), NULL-created honesty, tallies."""

    @staticmethod
    def _mk(who, created, zone_id=None, positive=True, scan=None,
            system="Nyx"):
        return {"owner_handle": who, "created": created, "zone_id": zone_id,
                "positive": positive, "scan": scan, "system": system,
                "rocks": "dense" if positive else "none", "ores": [],
                "salvage": False, "id": 0, "name": "m", "xyz": (0, 0, 0)}

    def test_gap_bridging_splits_sessions(self):
        gap = nav_core.SURVEY_SESSION_GAP_S
        marks = [self._mk("Ash", 1000.0), self._mk("Ash", 1000.0 + gap - 1),
                 self._mk("Ash", 1000.0 + 2 * gap + 10)]   # >gap after #2
        s = nav_core.derive_survey_stats(marks)
        self.assertEqual(s["members"][0]["sessions"], 2)
        self.assertEqual(s["totals"]["sessions"], 2)

    def test_zone_change_splits_a_session(self):
        marks = [self._mk("Ash", 1000.0, zone_id=1),
                 self._mk("Ash", 1060.0, zone_id=2)]       # 1 min apart
        s = nav_core.derive_survey_stats(marks)
        self.assertEqual(s["members"][0]["sessions"], 2)

    def test_null_created_counts_but_never_sessions(self):
        marks = [self._mk("Ash", None), self._mk("Ash", None)]
        s = nav_core.derive_survey_stats(marks)
        row = s["members"][0]
        self.assertEqual(row["marks"], 2)
        self.assertEqual(row["sessions"], 0)
        self.assertIsNone(row["first"])
        self.assertIsNone(row["latest"])

    def test_tallies_and_ranking(self):
        marks = [
            self._mk("Ash", 100.0, zone_id=7, scan={"mass_kg": 1}),
            self._mk("Ash", 200.0, zone_id=7, positive=False),
            self._mk("Bel", 150.0, system="Stanton"),
        ]
        s = nav_core.derive_survey_stats(marks)
        self.assertEqual(s["totals"],
                         {"marks": 3, "positives": 2, "scans": 1,
                          "sessions": 2, "members": 2, "zones": 1})
        ash = s["members"][0]                 # ranked by marks desc
        self.assertEqual(ash["handle"], "Ash")
        self.assertEqual((ash["marks"], ash["positives"], ash["scans"]), (2, 1, 1))
        self.assertEqual((ash["first"], ash["latest"]), (100.0, 200.0))
        self.assertEqual(ash["zones"], 1)
        self.assertEqual(ash["systems"], ["Nyx"])
        z = s["zones"][7]
        self.assertEqual((z["marks"], z["positives"], z["scans"]), (2, 1, 1))
        self.assertEqual(z["latest"], 200.0)
        self.assertEqual(z["surveyors"], 1)

    def test_anonymous_owner_buckets_as_unknown(self):
        s = nav_core.derive_survey_stats([self._mk(None, 10.0)])
        self.assertEqual(s["members"][0]["handle"], "unknown")

    def test_empty_marks(self):
        s = nav_core.derive_survey_stats([])
        self.assertEqual(s["totals"]["marks"], 0)
        self.assertEqual(s["members"], [])
        self.assertEqual(s["zones"], {})


class OreRoutingTests(unittest.TestCase):
    """Ore-first routing (#37 slice 2): find_ore_in_space likelihood
    shrinkage, plannability gating, sort modes, depletion down-rank, and the
    §4.3 honesty rules. Synthetic cluster dicts in survey_cluster_fit shape."""

    KR = nav_core.KEEGER_R_M

    @staticmethod
    def _cluster(key, xyz, n_pos, ore_counts, density="dense", **kw):
        return {"key": key, "kind": "surveyed", "xyz": xyz,
                "grid_radius_m": nav_core.GLACIEM_POCKET_RADIUS_M,
                "marks": n_pos, "positive": n_pos, "density": density,
                "ores": sorted(ore_counts), "ore_counts": dict(ore_counts),
                "salvage": False, **kw}

    def _pool(self):
        # proven: 16/20 marks list Gold · fluke: 2/2 · counterweight: 20
        # positive marks, no Gold — pulls the pool prior low enough that the
        # fluke can't win on two lucky marks.
        return [
            self._cluster("PROVEN", (self.KR, 0, 0), 20, {"Gold (Raw)": 16}),
            self._cluster("FLUKE", (0, self.KR, 0), 2, {"Gold (Raw)": 2}),
            self._cluster("OTHER", (-self.KR, 0, 0), 20, {"Quartz (Raw)": 12}),
        ]

    def test_shrinkage_proven_beats_fluke(self):
        rows = nav_core.find_ore_in_space(_synthetic_nav([], system="Nyx"),
                                          "Gold (Raw)", self._pool())
        self.assertEqual([r["key"] for r in rows], ["PROVEN", "FLUKE"])
        self.assertGreater(rows[0]["score"], rows[1]["score"])
        # OTHER has zero Gold evidence — not a "mapped source", never listed
        self.assertNotIn("OTHER", [r["key"] for r in rows])

    def test_ore_name_normalization_and_honesty_gate(self):
        rows = nav_core.find_ore_in_space(_synthetic_nav([], system="Nyx"),
                                          "gold", self._pool())
        self.assertEqual(rows[0]["key"], "PROVEN")
        self.assertIsNotNone(rows[0]["p"])          # 20 marks → a real pct
        fluke = next(r for r in rows if r["key"] == "FLUKE")
        self.assertIsNone(fluke["p"])               # 2 marks → count, not pct
        self.assertEqual((fluke["n_ore"], fluke["n_pos"]), (2, 2))

    def test_qt_anchor_rides_through(self):
        # A zone anchored to a marker (RMB-SAIC, 2026-10-08) must reach the
        # finder row so it can offer "jump there" instead of a drop plan.
        anchor = {"id": 4000123, "name": "RMB-SAIC", "dist_m": 12000, "marks": 27}
        pool = [*self._pool(),
                self._cluster("rmb-saic", (0, -self.KR, 0), 27,
                              {"Gold (Raw)": 8}, kind="zone", qt_anchor=anchor)]
        rows = {r["key"]: r for r in nav_core.find_ore_in_space(
            _synthetic_nav([], system="Nyx"), "Gold (Raw)", pool)}
        self.assertEqual(rows["rmb-saic"]["qt_anchor"], anchor)
        self.assertIsNone(rows["PROVEN"]["qt_anchor"])

    # --- merged element finder (2026-10-08) ---------------------------------

    @staticmethod
    def _cell(n_ore, n, travel=None):
        return {"system": "Pyro", "body": "Terminus", "p": n_ore / n,
                "score": 0.0, "n": n, "n_ore": n_ore, "travel_m": travel}

    @staticmethod
    def _belt(key, n_ore, n_pos, **kw):
        return {"key": key, "kind": "zone", "system": "Pyro", "n_ore": n_ore,
                "n_pos": n_pos, "p": n_ore / n_pos, "reach": None,
                "depleted": False, "dist_m": None, **kw}

    def test_merged_finder_ranks_evidence_over_single_nodes(self):
        # The screenshot: six single Riccite nodes on Terminus read "100%"
        # above RMB-SAIC, where 8 of 27 belt marks were Riccite.
        rows = nav_core.merge_finder_rows(
            [self._cell(1, 1) for _ in range(6)],
            [self._belt("rmb-saic", 8, 27), self._belt("cluster-mnk-833", 1, 1)])
        self.assertEqual(rows[0]["key"], "rmb-saic")
        self.assertEqual(rows[0]["kind"], "belt")
        self.assertAlmostEqual(rows[0]["p"], 8 / 27)
        self.assertEqual([r["tier"] for r in rows], [0] + [1] * 7)
        # under the gate: a count, never a percentage
        for r in rows[1:]:
            self.assertIsNone(r["p"])
            self.assertEqual((r["n_ore"], r["samples"]), (1, 1))
        self.assertEqual({r["kind"] for r in rows[1:]}, {"surface", "belt"})

    def test_merged_finder_keeps_each_sides_order_and_interleaves(self):
        surf = [self._cell(8, 10), self._cell(2, 9)]     # Wilson ~.49, ~.06
        belt = [self._belt("a", 5, 20), self._belt("b", 9, 10)]  # ~.11, ~.6
        rows = nav_core.merge_finder_rows(surf, belt)
        # belt "a" stays ahead of "b" (its own order is kept), so the strong
        # surface cell goes first, then a, b, then the weak surface cell
        self.assertEqual([(r["kind"], r.get("key"), r["n_ore"]) for r in rows],
                         [("surface", None, 8), ("belt", "a", 5),
                          ("belt", "b", 9), ("surface", None, 2)])

    def test_merged_finder_near_order_and_belt_buckets(self):
        surf = [self._cell(1, 1, travel=5e6), self._cell(4, 4, travel=9e9)]
        belt = [self._belt("close", 8, 27, dist_m=1e9),
                self._belt("far", 9, 10, reach="expedition", dist_m=1e6),
                self._belt("gone", 9, 10, depleted=True, dist_m=1e5)]
        rows = nav_core.merge_finder_rows(surf, belt, sort="near")
        # near: the gate doesn't reorder; expedition/mined-out still go last
        self.assertEqual([(r["kind"], r.get("key"), r["tier"]) for r in rows],
                         [("surface", None, 0), ("belt", "close", 0),
                          ("surface", None, 0), ("belt", "far", 2),
                          ("belt", "gone", 3)])
        self.assertIsNone(rows[0]["p"])      # still a count under the gate

    def test_no_evidence_is_the_honest_empty_answer(self):
        nav = _synthetic_nav([], system="Nyx")
        self.assertEqual(
            nav_core.find_ore_in_space(nav, "Bexalite", self._pool()), [])
        self.assertEqual(nav_core.find_ore_in_space(nav, "Gold (Raw)", []), [])

    def test_reach_classification_and_near_sort(self):
        # Start and one marker on the x-axis: HIT sits on the chord, NEARBY
        # misses by 50,000 km (plannable), FAR by 2 Gm (expedition).
        start = _space_poi(11, "Start", (44.0e9, 0, 0), system="Nyx")
        marker = _space_poi(12, "Gate", (52.0e9, 0, 0), system="Nyx")
        pool = [
            self._cluster("HIT", (48.0e9, 0.0, 0), 5, {"Gold (Raw)": 4}),
            self._cluster("NEARBY", (48.0e9, 50_000e3, 0), 5, {"Gold (Raw)": 4}),
            self._cluster("FAR", (48.0e9, 2.0e9, 0), 20, {"Gold (Raw)": 20}),
        ]
        nav = _synthetic_nav([start, marker], system="Nyx")
        rows = nav_core.find_ore_in_space(nav, "Gold (Raw)", pool,
                                          start=start, sort="near",
                                          markers=[marker])
        by = {r["key"]: r for r in rows}
        self.assertEqual(by["HIT"]["reach"], "hit")
        self.assertEqual(by["NEARBY"]["reach"], "plannable")
        self.assertEqual(by["FAR"]["reach"], "expedition")
        self.assertAlmostEqual(by["FAR"]["creep_m"], 2.0e9, delta=1e6)
        # near sort: expedition ranks LAST despite its perfect evidence
        self.assertEqual([r["key"] for r in rows], ["HIT", "NEARBY", "FAR"])
        self.assertAlmostEqual(by["HIT"]["dist_m"], 4.0e9, delta=1e6)

    def test_depleted_ranks_last_never_hidden(self):
        rows = nav_core.find_ore_in_space(
            _synthetic_nav([], system="Nyx"), "Gold (Raw)", self._pool(),
            depleted=frozenset({"PROVEN"}))
        self.assertEqual([r["key"] for r in rows], ["FLUKE", "PROVEN"])
        self.assertTrue(rows[1]["depleted"])

    def test_value_sort_prefers_valued_cluster(self):
        pool = self._pool()
        pool[1] = {**pool[1],
                   "value": {"score": 500_000, "tier": "high",
                             "basis": "ores", "salvage": False}}
        rows = nav_core.find_ore_in_space(_synthetic_nav([], system="Nyx"),
                                          "Gold (Raw)", pool, sort="value")
        self.assertEqual(rows[0]["key"], "FLUKE")   # value term dominates

    def test_cluster_fit_emits_ore_counts(self):
        fit = nav_core.survey_cluster_fit(
            [{"xyz": (self.KR, 0, 0), "positive": True, "rocks": "dense",
              "ores": ["Gold (Raw)", "Quartz (Raw)"], "salvage": False},
             {"xyz": (self.KR + 1e5, 0, 0), "positive": True, "rocks": "dense",
              "ores": ["Gold (Raw)"], "salvage": False}], [])
        self.assertEqual(fit["ore_counts"],
                         {"Gold (Raw)": 2, "Quartz (Raw)": 1})
        self.assertNotIn("scans", fit)          # nothing scanned → field absent
        # …and the sample-size-honest form of the same fraction, so a belt
        # zone's ores can be ranked with the statistic a surface area's are
        # (ATLAS orders its ORES column by this × price). Both are Wilson
        # LOWER bounds, so both sit below their raw share — 2/2 is not 100%.
        likely = fit["ore_likely"]
        self.assertEqual(set(likely), {"Gold (Raw)", "Quartz (Raw)"})
        self.assertGreater(likely["Gold (Raw)"], likely["Quartz (Raw)"])
        self.assertLess(likely["Gold (Raw)"], 1.0)
        self.assertEqual(
            likely["Gold (Raw)"], round(nav_core._wilson_lower_bound(2, 2), 4))
        # A wholly-negative cluster has no positives to divide by: no ores, so
        # no bounds, and nothing that could divide by zero.
        barren = nav_core.survey_cluster_fit(
            [{"xyz": (self.KR, 0, 0), "positive": False, "rocks": "none",
              "ores": [], "salvage": False}], [])
        self.assertEqual(barren["ore_likely"], {})

    # --- scan detail (#37 slice 3) --------------------------------------------

    def test_cluster_fit_scan_stats(self):
        fit = nav_core.survey_cluster_fit(
            [{"xyz": (self.KR, 0, 0), "positive": True, "rocks": "dense",
              "ores": ["Gold (Raw)"], "salvage": False,
              "scan": {"mass_kg": 3000, "comp": {"Gold (Raw)": 20.0}}},
             {"xyz": (self.KR + 1e5, 0, 0), "positive": True, "rocks": "dense",
              "ores": ["Gold (Raw)"], "salvage": False,
              "scan": {"comp": {"Gold (Raw)": 40.0, "Quartz (Raw)": 10.0}}},
             # unscanned mark says nothing about percentages — not averaged in
             {"xyz": (self.KR + 2e5, 0, 0), "positive": True, "rocks": "dense",
              "ores": ["Gold (Raw)"], "salvage": False}], [])
        self.assertEqual(fit["scans"], 2)
        self.assertEqual(fit["scan_comp"],
                         {"Gold (Raw)": 30.0, "Quartz (Raw)": 10.0})

    def test_scan_comp_sharpens_ranking_pool_relative(self):
        def cluster(key, xyz, pct=None):
            c = {"key": key, "kind": "surveyed", "xyz": xyz,
                 "grid_radius_m": nav_core.GLACIEM_POCKET_RADIUS_M,
                 "ores": ["Gold (Raw)"], "ore_counts": {"Gold (Raw)": 4},
                 "positive": 5, "density": "dense", "salvage": False,
                 "marks": 5}
            if pct is not None:
                c.update(scans=1, scan_comp={"Gold (Raw)": pct})
            return c
        nav = _synthetic_nav([], system="Nyx")
        rich = cluster("RICH60", (self.KR, 0, 0), 60.0)
        lean = cluster("LEAN10", (0, self.KR, 0), 10.0)
        unknown = cluster("UNKNOWN", (-self.KR, 0, 0))
        rows = nav_core.find_ore_in_space(nav, "gold", [lean, unknown, rich])
        # pool-relative: rich scan up-ranks, lean down-ranks, the unscanned
        # cluster sits at the pool mean (35%) between them — scanning above
        # the mean is rewarded, never punished for existing.
        self.assertEqual([r["key"] for r in rows],
                         ["RICH60", "UNKNOWN", "LEAN10"])
        by = {r["key"]: r for r in rows}
        self.assertEqual(by["RICH60"]["scan_pct"], 60.0)
        self.assertIsNone(by["UNKNOWN"]["scan_pct"])
        # no scans anywhere → multiplier is neutral, scores match presence
        plain = nav_core.find_ore_in_space(nav, "gold",
                                           [cluster("A", (self.KR, 0, 0)),
                                            cluster("B", (0, self.KR, 0))])
        self.assertAlmostEqual(plain[0]["score"], plain[1]["score"], places=9)


class ResourceValueTierTests(unittest.TestCase):
    """resource_value_tiers: the mining-value badge buckets (#32)."""

    def test_terciles_split_a_nine_price_spread(self):
        prices = {f"ore{i}": float(i) for i in range(1, 10)}  # 1..9
        tiers = nav_core.resource_value_tiers(prices)
        self.assertEqual({n for n, v in tiers.items() if v["tier"] == "low"},
                         {"ore1", "ore2", "ore3"})
        self.assertEqual({n for n, v in tiers.items() if v["tier"] == "medium"},
                         {"ore4", "ore5", "ore6"})
        self.assertEqual({n for n, v in tiers.items() if v["tier"] == "high"},
                         {"ore7", "ore8", "ore9"})

    def test_rank_based_so_outliers_cannot_squash_the_scale(self):
        # A 23M outlier (Jaclium) must not push everything else into "low".
        prices = {"Jaclium": 23_000_000, "A": 30_000, "B": 20_000,
                  "C": 10_000, "D": 5_000, "E": 1_200}
        tiers = nav_core.resource_value_tiers(prices)
        self.assertEqual(tiers["Jaclium"]["tier"], "high")
        self.assertEqual(tiers["A"]["tier"], "high")
        self.assertEqual(tiers["E"]["tier"], "low")

    def test_unpriced_and_nonpositive_names_are_omitted(self):
        tiers = nav_core.resource_value_tiers(
            {"priced": 100.0, "zero": 0, "none": None, "bogus": "n/a"})
        self.assertEqual(set(tiers), {"priced"})

    def test_flat_or_single_price_is_medium_not_high(self):
        # No contrast -> no verdict; everything reads "medium".
        self.assertEqual(
            nav_core.resource_value_tiers({"a": 5.0, "b": 5.0, "c": 5.0}),
            {"a": {"sell": 5, "tier": "medium"}, "b": {"sell": 5, "tier": "medium"},
             "c": {"sell": 5, "tier": "medium"}})
        self.assertEqual(nav_core.resource_value_tiers({"only": 9.0}),
                         {"only": {"sell": 9, "tier": "medium"}})

    def test_empty_input(self):
        self.assertEqual(nav_core.resource_value_tiers({}), {})

    def test_sell_reference_is_rounded_to_whole_auec(self):
        self.assertEqual(nav_core.resource_value_tiers({"a": 10.6})["a"]["sell"], 11)


class ScopeIndexTests(unittest.TestCase):
    """compute_state pulls candidates from a cached per-container index instead of
    scanning the whole dataset every call (the per-recompute cost that a 50-player
    mapping party multiplies). The index must scope exactly like the old
    _in_scope filter did AND self-invalidate when the dataset changes."""

    R = 295_000.0

    def _nav(self):
        nav = nav_core.NavData()
        # Two bodies, far apart so a fix at one isn't within the other's radius.
        for name, pos in [("Yela", (0.0, 0.0, 0.0)), ("Daymar", (5e9, 0.0, 0.0))]:
            nav.containers[("Stanton", name)] = nav_core.Container(
                name=name, system="Stanton", type="Moon", internal_name="",
                pos=pos, body_radius=self.R, om_radius=0, grid_radius=0,
                rotation_speed=0, rotation_adjustment=0,
            )
        return nav

    def _obs(self, nav, oid, body, gm):
        # Explicit global_m so distance resolves; container_name drives scoping.
        nav.observations[oid] = nav_core.Observation(
            id=oid, category="resource", system="Stanton", container_name=body,
            local_km=None, global_m=gm, latitude=None, longitude=None, height_m=0.0,
            biome=None, note=None, owner_id=None, owner_handle=None,
            observed_at="2026-01-01", data={"ore": "Quantanium"},
        )

    def test_build_scope_index_buckets_by_container(self):
        nav = self._nav()
        self._obs(nav, 1, "Yela", (0.0, 0.0, 0.0))
        self._obs(nav, 2, "Yela", (0.0, 0.0, 0.0))
        self._obs(nav, 3, "Daymar", (5e9, 0.0, 0.0))
        _pois, obs = nav_core.build_scope_index(nav)
        self.assertEqual({o.id for o in obs[("Stanton", "Yela")]["resource"]}, {1, 2})
        self.assertEqual({o.id for o in obs[("Stanton", "Daymar")]["resource"]}, {3})

    def test_scope_index_caches_and_rebuilds_on_count_change(self):
        nav = self._nav()
        self._obs(nav, 1, "Yela", (0.0, 0.0, 0.0))
        _, obs_a = nav_core.scope_index(nav)
        _, obs_a2 = nav_core.scope_index(nav)
        self.assertIs(obs_a, obs_a2)                 # same count -> cached object
        self._obs(nav, 2, "Yela", (0.0, 0.0, 0.0))   # count changed
        _, obs_b = nav_core.scope_index(nav)
        self.assertIsNot(obs_a, obs_b)               # rebuilt, not stale
        self.assertEqual({o.id for o in obs_b[("Stanton", "Yela")]["resource"]}, {1, 2})

    def test_obs_by_category_caches_and_invalidates_on_touch(self):
        # The whole-dataset per-category pool (deep-space fixes + the element
        # finder) shares scope_index's invalidation: same-version reads are
        # the cached object; a touch()'d mutation rebuilds it.
        nav = self._nav()
        self._obs(nav, 1, "Yela", (0.0, 0.0, 0.0))
        a = nav_core.obs_by_category(nav)
        self.assertIs(a, nav_core.obs_by_category(nav))       # cached
        self.assertEqual({o.id for o in a["resource"]}, {1})
        self._obs(nav, 2, "Daymar", (5e9, 0.0, 0.0))
        nav.touch()
        b = nav_core.obs_by_category(nav)
        self.assertEqual({o.id for o in b["resource"]}, {1, 2})

    def test_obs_on_body_reads_scope_index(self):
        # _obs_on_body used to scan every observation the org ever recorded
        # (×4 per on-body fix via resource_forecast); it must now resolve from
        # the scoped buckets — and still exclude lat/lon-less sightings.
        nav = self._nav()
        self._obs(nav, 1, "Yela", (0.0, 0.0, 0.0))
        nav.observations[1].latitude, nav.observations[1].longitude = 1.0, 2.0
        self._obs(nav, 2, "Yela", (0.0, 0.0, 0.0))            # no lat/lon
        self._obs(nav, 3, "Daymar", (5e9, 0.0, 0.0))
        nav.observations[3].latitude, nav.observations[3].longitude = 3.0, 4.0
        got = nav_core._obs_on_body(nav, "Stanton", "Yela")
        self.assertEqual({o.id for o in got}, {1})

    def test_compute_state_scopes_to_current_body(self):
        nav = self._nav()
        self._obs(nav, 1, "Yela", (100_000.0, 0.0, 0.0))
        self._obs(nav, 2, "Daymar", (5e9, 0.0, 0.0))
        at_yela = (100_000.0, 0.0, 0.0)   # inside Yela's detection radius
        self.assertEqual(detect_container(nav, at_yela).name, "Yela")
        ids = {o["id"] for o in compute_state(nav, at_yela, time.time())["nearest_observations"]}
        self.assertIn(1, ids)          # this body's node surfaces
        self.assertNotIn(2, ids)       # the other body's node is scoped out entirely
        # Cache invalidation end-to-end: a freshly-added node on this body appears
        # on the next recompute (no stale index).
        self._obs(nav, 3, "Yela", (100_000.0, 0.0, 0.0))
        ids2 = {o["id"] for o in compute_state(nav, at_yela, time.time())["nearest_observations"]}
        self.assertIn(3, ids2)

    def test_deep_space_considers_all_systems(self):
        nav = self._nav()
        self._obs(nav, 1, "Yela", (100_000.0, 0.0, 0.0))
        self._obs(nav, 2, "Daymar", (5e9, 0.0, 0.0))
        # No container in deep space -> everything is in scope (matches old behavior).
        deep = (9e12, 9e12, 9e12)
        self.assertIsNone(detect_container(nav, deep))
        ids = {o["id"] for o in compute_state(nav, deep, time.time())["nearest_observations"]}
        self.assertEqual(ids, {1, 2})


class OrgPriceSideFieldsTests(unittest.TestCase):
    """#39 slice 0 plumbing in nav_core: per-side freshness stamps + `org`
    provenance ride trade rows, and _price_fresh judges each side by its own
    stamp so an org-refreshed side can outlive a stale scrape."""

    def _point(self, **over):
        p = {"commodity": "Gold", "terminal_id": 1, "terminal": "A",
             "system": "Stanton", "poi_id": 11, "buy": 100, "sell": 300,
             "scu_buy": 0, "scu_sell_stock": 0, "updated_at": 1000.0}
        p.update(over)
        return p

    def test_trade_row_passes_side_stamps_and_src(self):
        src = self._point(buy_updated_at=5000.0, buy_src="org")
        dst = self._point(terminal_id=2, poi_id=12)
        row = nav_core._trade_row("Gold", src, dst, 200, None)
        self.assertEqual(row["buy_updated_at"], 5000.0)   # org stamp wins
        self.assertEqual(row["sell_updated_at"], 1000.0)  # scrape fallback
        self.assertEqual(row["buy_src"], "org")
        self.assertIsNone(row["sell_src"])

    def test_price_fresh_is_side_aware(self):
        now = 10_000.0
        max_age = 3600.0
        p = self._point(updated_at=now - 7200, buy_updated_at=now - 60)
        # The org-refreshed buy side is fresh; the sell side (scrape-stamped)
        # is not — and side=None keeps the old row-level behavior.
        self.assertTrue(nav_core._price_fresh(p, max_age, now, side="buy"))
        self.assertFalse(nav_core._price_fresh(p, max_age, now, side="sell"))
        self.assertFalse(nav_core._price_fresh(p, max_age, now))
        self.assertTrue(nav_core._price_fresh(p, None, now, side="sell"))


class ContainerPackingTests(unittest.TestCase):
    """Cargo container sizing (#46): a kiosk sells boxes, so a fill is a multiple
    of the container size. Pure arithmetic — no fixture needed."""

    def test_box_fit_rounds_down(self):
        self.assertEqual(nav_core.box_fit(505, 32), (15, 480))
        self.assertEqual(nav_core.box_fit(505, 24), (21, 504))
        self.assertEqual(nav_core.box_fit(96, 32), (3, 96))
        self.assertEqual(nav_core.box_fit(31, 32), (0, 0))    # can't buy a part box
        self.assertEqual(nav_core.box_fit(0, 32), (0, 0))

    def test_greedy_exact_pack_is_optimal(self):
        # pack_exact leans on greedy being optimal for {1,2,4,8,16,24,32}. By
        # Kozen-Zaks a counterexample would sit below 24+32; check well past it
        # against a DP so a future size change can't silently break the claim.
        sizes = nav_core.CONTAINER_SIZES
        dp = [0] + [10**9] * 200
        for n in range(1, 201):
            dp[n] = min(dp[n - s] + 1 for s in sizes if s <= n)
        for n in range(1, 201):
            mix = nav_core.pack_exact(n)
            self.assertEqual(sum(m["size"] * m["count"] for m in mix), n, n)
            self.assertEqual(sum(m["count"] for m in mix), dp[n], n)

    def test_pick_gives_up_one_scu_for_484_fewer_boxes(self):
        # The run that prompted this: 505 SCU of Waste bought as 505 × 1 SCU.
        pick = nav_core.best_box_size(505)
        self.assertEqual((pick["size"], pick["boxes"], pick["scu"], pick["short"]),
                         (24, 21, 504, 1))

    def test_pick_does_not_throw_away_25_scu_to_save_six_boxes(self):
        # 32 SCU boxes would cut 21 boxes to 15 but cost 25 SCU of the load —
        # the step a percentage fill floor gets wrong in this direction.
        self.assertNotEqual(nav_core.best_box_size(505)["size"], 32)

    def test_pick_takes_a_small_short_for_a_huge_box_saving(self):
        # ...and the opposite direction: 100 SCU is 25 × 4 for a full hold or
        # 3 × 32 for four SCU less. Four SCU is not worth 22 boxes.
        pick = nav_core.best_box_size(100)
        self.assertEqual((pick["size"], pick["boxes"], pick["scu"]), (32, 3, 96))

    def test_exact_multiples_never_give_anything_up(self):
        for scu in (32, 96, 4608):        # 4608 = a Hull-C, 144 × 32
            pick = nav_core.best_box_size(scu)
            self.assertEqual(pick["scu"], scu, scu)
            self.assertEqual(pick["short"], 0, scu)

    def test_box_plan_shape(self):
        plan = nav_core.box_plan(505)
        self.assertEqual(plan["size"], 24)
        self.assertEqual({o["size"] for o in plan["options"]},
                         set(nav_core.CONTAINER_SIZES))
        # The mixed purchase reaches the target exactly, in more boxes than the
        # single-size pick but far fewer than 1 SCU boxes.
        self.assertEqual(plan["exact"]["boxes"], 17)
        self.assertEqual(sum(m["size"] * m["count"] for m in plan["exact"]["mix"]), 505)

    def test_box_plan_omits_exact_when_the_pick_is_exact(self):
        self.assertNotIn("exact", nav_core.box_plan(96))

    def test_loading_method_only_picks_the_default_mode(self):
        # Sizing applies under BOTH methods: every fill is bought in boxes of
        # some size. Auto just defaults to the fullest fill — exactly what it
        # planned before it stated the breakdown at all.
        self.assertEqual(nav_core.box_policy("auto")["mode"], "fill")
        self.assertEqual(nav_core.box_policy("hand")["mode"], "best")
        self.assertEqual(nav_core.plan_box_load(505, nav_core.box_policy("auto"))["scu"], 505)
        self.assertEqual(nav_core.plan_box_load(505, nav_core.box_policy("hand"))["scu"], 504)
        self.assertIsNone(nav_core.plan_box_load(0, nav_core.box_policy("hand")))

    def test_an_explicit_mode_beats_the_loading_default(self):
        # The gap this closed: auto-load at the pickup, hand-unload at a surface
        # outpost. Box count still matters, so auto must accept 'fewest'.
        pol = nav_core.box_policy("auto", mode="fewest")
        self.assertEqual(nav_core.plan_box_load(505, pol)["size"], 32)


class ContainerModeTests(unittest.TestCase):
    """Box strategy (#46 follow-up): the two extremes the balanced rule sits
    between, plus an exact pinned size."""

    def test_the_three_modes_are_genuinely_different(self):
        best = nav_core.best_box_size(505)
        fill = nav_core.best_box_size(505, mode="fill")
        fewest = nav_core.best_box_size(505, mode="fewest")
        self.assertEqual((best["size"], best["boxes"], best["scu"]), (24, 21, 504))
        self.assertEqual((fill["size"], fill["boxes"], fill["scu"]), (1, 505, 505))
        self.assertEqual((fewest["size"], fewest["boxes"], fewest["scu"]), (32, 15, 480))

    def test_fill_never_gives_up_scu_and_fewest_never_adds_boxes(self):
        for scu in (7, 100, 505, 4608):
            fill = nav_core.best_box_size(scu, mode="fill")
            fewest = nav_core.best_box_size(scu, mode="fewest")
            best = nav_core.best_box_size(scu)
            self.assertGreaterEqual(fill["scu"], best["scu"], scu)
            self.assertLessEqual(fewest["boxes"], best["boxes"], scu)

    def test_pin_overrides_the_mode(self):
        plan = nav_core.box_plan(505, mode="fewest", pin=8)
        self.assertEqual((plan["size"], plan["boxes"], plan["scu"]), (8, 63, 504))
        self.assertEqual(plan["pin"], 8)
        self.assertNotIn("pin_unfit", plan)

    def test_pin_too_big_for_the_load_falls_back_and_says_so(self):
        # Refusing to plan would be worse than planning a size that fits; the
        # flag is what lets the UI explain the substitution.
        plan = nav_core.box_plan(20, pin=32)
        self.assertTrue(plan["pin_unfit"])
        self.assertLessEqual(plan["size"], 20)

    def test_plan_records_the_pre_container_target(self):
        # A mid-run resize re-fits against this, not against the snapped SCU.
        self.assertEqual(nav_core.box_plan(505)["target"], 505)


class ContainerAvailabilityTests(unittest.TestCase):
    """Reported availability (#46 follow-up) — the only evidence that can rule a
    container size out."""

    def _rep(self, commodity, size, available, created):
        return {"commodity": commodity, "size": size,
                "available": available, "created": created}

    def test_newest_report_per_size_wins(self):
        av = nav_core.container_availability([
            self._rep("Waste", 24, False, 100),
            self._rep("Waste", 24, True, 200),      # someone saw it after all
            self._rep("Waste", 32, False, 150)])
        self.assertEqual(av["waste"], {24: True, 32: False})

    def test_unknown_sizes_stay_allowed(self):
        # Absence of evidence is not evidence of absence: a commodity nobody has
        # reported must keep every size, or reporting gaps shrink loads.
        av = nav_core.container_availability([self._rep("Waste", 24, False, 1)])
        self.assertEqual(nav_core.allowed_container_sizes(av, "Gold"),
                         nav_core.CONTAINER_SIZES)
        self.assertNotIn(24, nav_core.allowed_container_sizes(av, "Waste"))
        self.assertIn(32, nav_core.allowed_container_sizes(av, "waste"))   # case-blind

    def test_absent_size_drops_out_of_the_pick(self):
        av = nav_core.container_availability([self._rep("Waste", 24, False, 1)])
        plan = nav_core.box_plan(505, availability=av, commodity="Waste")
        self.assertNotEqual(plan["size"], 24)

    def test_absent_size_still_appears_in_the_options(self):
        # The player standing at the terminal outranks a report that may predate
        # a patch — so we never hide a size, we only decline to pick it.
        av = nav_core.container_availability([
            self._rep("Waste", 24, False, 1), self._rep("Waste", 32, True, 1)])
        plan = nav_core.box_plan(505, availability=av, commodity="Waste")
        by_size = {o["size"]: o for o in plan["options"]}
        self.assertEqual(set(by_size), set(nav_core.CONTAINER_SIZES))
        self.assertIs(by_size[24]["known"], False)
        self.assertIs(by_size[32]["known"], True)
        self.assertNotIn("known", by_size[16])          # nobody has looked

    def test_falls_back_when_every_allowed_size_is_too_big(self):
        # 20 SCU with only 32 believed available: the kiosk still sells 1 SCU
        # boxes, so plan those rather than return nothing.
        av = nav_core.container_availability(
            [self._rep("Waste", s, False, 1) for s in (1, 2, 4, 8, 16, 24)])
        plan = nav_core.box_plan(20, availability=av, commodity="Waste")
        self.assertIsNotNone(plan)
        self.assertGreater(plan["scu"], 0)

    def test_policy_carries_mode_and_pin_under_either_method(self):
        for loading in ("auto", "hand"):
            pol = nav_core.box_policy(loading, mode="fewest", pin=8)
            self.assertEqual((pol["mode"], pol["pin"]), ("fewest", 8), loading)

    def test_policy_rejects_a_size_that_does_not_exist(self):
        self.assertIsNone(nav_core.box_policy("hand", pin=7)["pin"])


class TradeLoadingModeTests(unittest.TestCase):
    """The loading preference (#46) threaded through the planners: hand mode
    re-prices every fill to whole containers, auto leaves the plan untouched."""

    @classmethod
    def setUpClass(cls):
        spc = [p for p in NAV.pois.values() if p.system == "Stanton" and p.global_m][:3]
        cls.A, cls.B, cls.C = (p.id for p in spc)

    def _prices(self, supply=505, demand=505):
        return [
            {"commodity": "Waste", "terminal_id": 1, "terminal": "T1",
             "system": "Stanton", "poi_id": self.A, "buy": 10, "sell": None,
             "scu_buy": supply, "scu_sell_stock": 0, "updated_at": None},
            {"commodity": "Waste", "terminal_id": 2, "terminal": "T2",
             "system": "Stanton", "poi_id": self.B, "buy": None, "sell": 30,
             "scu_buy": 0, "scu_sell_stock": demand, "updated_at": None},
        ]

    def _leg(self, **kw):
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 505, start_id=self.A, max_stops=2, sort="profit", **kw)
        return plan["legs"][0]

    def test_no_policy_leaves_the_load_unboxed(self):
        # No box policy at all = the load stands, with no box plan. The app never
        # takes this path (`_trade_box_policy` always returns a policy); auto-load
        # is a policy too — the same full fill, with its boxes stated.
        leg = self._leg()
        self.assertEqual(leg["scu"], 505)
        self.assertIsNone(leg["box"])
        auto = self._leg(box=nav_core.box_policy("auto"))
        self.assertEqual(auto["scu"], 505)
        self.assertIsNotNone(auto["box"])

    def test_hand_snaps_the_load_and_reprices_it(self):
        leg = self._leg(box=nav_core.box_policy("hand"))
        self.assertEqual(leg["scu"], 504)
        self.assertEqual(leg["box"]["size"], 24)
        self.assertEqual(leg["box"]["boxes"], 21)
        # Everything that scales with the load follows it — a plan that quotes
        # 504 SCU of profit on a 505 SCU fill is the bug this guards.
        self.assertEqual(leg["profit"], 20 * 504)
        self.assertEqual(leg["buy_cost"], 10 * 504)

    def test_snap_is_judged_after_supply_and_budget_caps(self):
        # The shelf holds 70, so the containers must fit 70 — not the 505 hold.
        leg = self._leg(box=nav_core.box_policy("hand"))           # sanity: unrestricted pick
        self.assertEqual(leg["scu"], 504)
        plan = nav_core.plan_trade_route(
            NAV, self._prices(supply=70), 505, start_id=self.A, max_stops=2,
            sort="profit", box=nav_core.box_policy("hand"))
        self.assertLessEqual(plan["legs"][0]["scu"], 70)
        plan = nav_core.plan_trade_route(
            NAV, self._prices(), 505, start_id=self.A, max_stops=2, sort="profit",
            box=nav_core.box_policy("hand"), budget=1000)          # 100 SCU of capital at 10/SCU
        self.assertLessEqual(plan["legs"][0]["buy_cost"], 1000)

    def test_manual_legs_snap_too(self):
        legs = [{"commodity": "Waste", "buy_terminal_id": 1, "sell_terminal_id": 2,
                 "scu": 505}]
        plan = nav_core.cost_trade_legs(NAV, self._prices(), legs, 505,
                                        start_id=self.A, box=nav_core.box_policy("hand"))
        self.assertEqual(plan["legs"][0]["scu"], 504)
        plan = nav_core.cost_trade_legs(NAV, self._prices(), legs, 505, start_id=self.A)
        self.assertEqual(plan["legs"][0]["scu"], 505)

    def test_held_cargo_is_never_reboxed(self):
        # Sunk cargo is already aboard in whatever boxes it was bought in;
        # re-sizing it mid-run would invent SCU the player doesn't have.
        held = {"commodity": "Waste", "scu": 505, "buy_price": 10}
        plan = nav_core.replan_trade_route(
            NAV, self._prices(), 505, start_id=self.A, held=held, max_stops=2,
            box=nav_core.box_policy("hand"))
        self.assertTrue(plan["legs"][0]["held"])
        self.assertEqual(plan["legs"][0]["scu"], 505)
        self.assertIsNone(plan["legs"][0]["box"])

    def test_board_rows_size_to_containers_too(self):
        rows = nav_core.rank_trades(NAV, self._prices(), capacity_scu=505,
                                    sort="margin", box=nav_core.box_policy("hand"))
        self.assertEqual(rows[0]["max_scu"], 504)
        self.assertEqual(rows[0]["box"]["boxes"], 21)


class SurfaceSurveyZoneTests(unittest.TestCase):
    """#37.1 — named mining areas on a body. Membership is a pure geometric
    predicate over the observations already in the log: no tag, no backfill, no
    capture-flow change, and a circle drawn today owns every node the org ever
    logged inside it."""

    R = 295_000.0        # Daymar

    def _nav(self):
        nav = nav_core.NavData()
        for name in ("Daymar", "Yela"):
            nav.containers[("Stanton", name)] = nav_core.Container(
                name=name, system="Stanton", type="Moon", internal_name="",
                pos=(0.0, 0.0, 0.0), body_radius=self.R, om_radius=0, grid_radius=0,
                rotation_speed=0, rotation_adjustment=0,
            )
        return nav

    def _obs(self, nav, oid, lat, lon, ore="Quantanium", body="Daymar",
             height_m=0.0, category="resource", handle="pilot", band=5,
             observed_at="2026-01-01T00:00:00+00:00", data=None):
        payload = {"ore": ore, "band": band} if data is None else data
        nav.observations[oid] = nav_core.Observation(
            id=oid, category=category, system="Stanton", container_name=body,
            local_km=None, global_m=None, latitude=lat, longitude=lon,
            height_m=height_m, biome=None, note=None, owner_id=None,
            owner_handle=handle, observed_at=observed_at, data=payload,
        )

    def _zone(self, zid=1, lat=0.0, lon=0.0, radius_m=50_000.0, body="Daymar",
              name="Iron Ridge", slug="daymar-iron-ridge"):
        return {"id": zid, "slug": slug, "name": name, "system": "Stanton",
                "body": body, "center_lat": lat, "center_lon": lon,
                "radius_m": radius_m, "closed": 0, "owner_handle": "pilot"}

    # -- the predicate ------------------------------------------------------
    def test_membership_at_the_boundary(self):
        z = self._zone(radius_m=50_000.0)
        # A degree of latitude on Daymar is ~5,149 m, so ~9.71 deg is the 50 km
        # edge. Test just inside, just outside, and (as close as float allows)
        # exactly on it.
        deg = math.degrees(50_000.0 / self.R)
        self.assertTrue(nav_core.surface_zone_contains(z, deg * 0.99, 0.0, self.R, 0.0))
        self.assertFalse(nav_core.surface_zone_contains(z, deg * 1.01, 0.0, self.R, 0.0))
        # Right ON the edge is a float coin-toss and deliberately not asserted:
        # great_circle's acos round-trips a nominal 50,000 m to 50,000.000000000007,
        # so `<=` excludes it by 7 picometres. What matters is that the edge is
        # in the right PLACE — anything else is a tolerance nobody can fly.
        d, _bearing = nav_core.great_circle(deg, 0.0, 0.0, 0.0, self.R)
        self.assertAlmostEqual(d, 50_000.0, delta=1.0)

    def test_a_deep_space_zone_is_never_a_surface_member(self):
        deep = {"id": 9, "slug": "svy", "name": "Belt", "system": "Nyx",
                "body": None, "center_lat": None, "center_lon": None,
                "radius_m": None}
        self.assertIsNone(nav_core.surface_zone_anchor(deep))
        self.assertFalse(nav_core.surface_zone_contains(deep, 0.0, 0.0, self.R, 0.0))

    def test_null_coordinates_are_guarded(self):
        z = self._zone()
        self.assertFalse(nav_core.surface_zone_contains(z, None, 0.0, self.R, 0.0))
        self.assertFalse(nav_core.surface_zone_contains(z, 0.0, None, self.R, 0.0))

    def test_an_orbital_fix_with_a_valid_ground_track_is_not_a_member(self):
        # The trap this ceiling exists for: _frame_at stamps lat/lon whenever
        # body_radius > 0, checking neither is_body nor altitude, and
        # detection_radius is body_radius * 1.5 — so a fix ~442 km over Daymar
        # carries a perfectly good ground track.
        z = self._zone()
        self.assertTrue(nav_core.surface_zone_contains(z, 0.0, 0.0, self.R, 9_000.0))
        self.assertFalse(nav_core.surface_zone_contains(z, 0.0, 0.0, self.R, 11_000.0))
        self.assertFalse(nav_core.surface_zone_contains(z, 0.0, 0.0, self.R, 442_000.0))

    def test_an_unknown_height_counts_as_ground(self):
        # height_m is auto-captured, so None is a legacy row, not an orbit.
        z = self._zone()
        self.assertTrue(nav_core.surface_zone_contains(z, 0.0, 0.0, self.R, None))

    def test_a_zone_spanning_the_antimeridian_wraps_correctly(self):
        z = self._zone(lon=179.9)
        # 0.2 deg of longitude at the equator is ~1.0 km — well inside.
        self.assertTrue(nav_core.surface_zone_contains(z, 0.0, -179.9, self.R, 0.0))

    def test_a_polar_zone_wraps_in_longitude(self):
        z = self._zone(lat=89.9, radius_m=50_000.0)
        # Opposite side of the pole in longitude, but metres away on the sphere.
        self.assertTrue(nav_core.surface_zone_contains(z, 89.9, 180.0, self.R, 0.0))

    # -- member selection ---------------------------------------------------
    def test_members_are_retroactive_and_body_scoped(self):
        nav = self._nav()
        self._obs(nav, 1, 0.0, 0.0)                       # dead centre
        self._obs(nav, 2, 0.05, 0.05)                     # a few km out
        self._obs(nav, 3, 45.0, 45.0)                     # far side of Daymar
        self._obs(nav, 4, 0.0, 0.0, body="Yela")          # another moon
        members = nav_core.surface_zone_members(nav, self._zone(), self.R)
        self.assertEqual({o.id for o in members}, {1, 2})

    def test_only_resource_sightings_count(self):
        # observations also holds wildlife/harvestable; without the category
        # filter a fauna sighting would inflate a mining rollup.
        nav = self._nav()
        self._obs(nav, 1, 0.0, 0.0)
        self._obs(nav, 2, 0.0, 0.0, category="wildlife",
                  data={"species": "Marok"})
        members = nav_core.surface_zone_members(nav, self._zone(), self.R)
        self.assertEqual({o.id for o in members}, {1})

    def test_overlapping_zones_both_own_the_node(self):
        # Deliberate (#37.1 section 2.2): a per-zone predicate with no
        # tie-break, so editing one zone's radius can never rewrite another's
        # history. The cost is that anything summing ACROSS zones must de-dup.
        nav = self._nav()
        self._obs(nav, 1, 0.0, 0.0)
        a = self._zone(zid=1, lat=0.0, lon=0.0)
        b = self._zone(zid=2, lat=0.1, lon=0.1, slug="daymar-west")
        self.assertEqual([o.id for o in nav_core.surface_zone_members(nav, a, self.R)], [1])
        self.assertEqual([o.id for o in nav_core.surface_zone_members(nav, b, self.R)], [1])

    # -- the rollup ---------------------------------------------------------
    def test_fit_counts_sightings_and_reports_composition_in_percent(self):
        nav = self._nav()
        for i in range(3):
            self._obs(nav, i + 1, 0.0, 0.0, ore="Quantanium", handle="ana")
        self._obs(nav, 4, 0.0, 0.0, ore="Taranite", handle="bo")
        members = nav_core.surface_zone_members(nav, self._zone(), self.R)
        fit = nav_core.surface_zone_fit(members, self.R, 50_000.0)
        self.assertEqual(fit["sightings"], 4)
        self.assertEqual(fit["surveyor_count"], 2)
        self.assertEqual(fit["ores"], ["Quantanium", "Taranite"])
        # PERCENT, matching what the chart prints literally (it applies no x100).
        self.assertEqual(fit["ore_comp"]["Quantanium"], 75.0)
        self.assertEqual(fit["ore_counts"], {"Quantanium": 3, "Taranite": 1})

    def test_wilson_keeps_a_lucky_streak_from_outranking_a_solid_one(self):
        # The same statistic resource_hotspots ranks the anonymous grid with,
        # so a named zone and an unnamed cell over the same ground agree.
        lucky = nav_core.surface_zone_fit(
            [], self.R, 50_000.0)          # empty is the degenerate case
        self.assertEqual(lucky["ore_likely"], {})
        nav = self._nav()
        for i in range(3):
            self._obs(nav, i + 1, 0.0, 0.0, ore="Quantanium")
        few = nav_core.surface_zone_fit(
            nav_core.surface_zone_members(nav, self._zone(), self.R), self.R, 50_000.0)
        for i in range(20):
            self._obs(nav, 100 + i, 0.0, 0.0, ore="Quantanium")
        many = nav_core.surface_zone_fit(
            nav_core.surface_zone_members(nav, self._zone(), self.R), self.R, 50_000.0)
        self.assertLess(few["ore_likely"]["Quantanium"], many["ore_likely"]["Quantanium"])

    def test_fit_reads_bands_worked_nodes_and_freshness(self):
        nav = self._nav()
        self._obs(nav, 1, 0.0, 0.0, band=8, observed_at="2026-01-02T00:00:00+00:00")
        self._obs(nav, 2, 0.0, 0.0, band=2, observed_at="2026-01-01T00:00:00+00:00",
                  data={"ore": "Iron", "band": 2, "mined_at": "2026-01-01T01:00:00Z"})
        fit = nav_core.surface_zone_fit(
            nav_core.surface_zone_members(nav, self._zone(), self.R), self.R, 50_000.0)
        self.assertEqual(fit["bands"], {"2": 1, "8": 1})
        self.assertEqual(fit["avg_band"], 5.0)
        self.assertEqual(fit["worked"], 1)           # counted, never hidden
        self.assertGreater(fit["freshest"], fit["oldest"])

    def test_an_empty_zone_is_honest_rather_than_absent(self):
        fit = nav_core.surface_zone_fit([], self.R, 50_000.0)
        self.assertEqual(fit["sightings"], 0)
        self.assertEqual(fit["status"], "empty")
        self.assertEqual(fit["ore_comp"], {})
        self.assertIsNone(fit["freshest"])

    # -- area + coverage ----------------------------------------------------
    def test_cap_area_matches_the_spherical_cap(self):
        # A maximum 50 km zone on Daymar is ~7,840 km2 — 0.72% of the body,
        # which is why coverage is reported as area and never as a percentage.
        km2 = nav_core.surface_cap_area_m2(50_000.0, self.R) / 1e6
        self.assertAlmostEqual(km2, 7_840.0, delta=20.0)
        body_km2 = 4 * math.pi * self.R * self.R / 1e6
        self.assertLess(km2 / body_km2, 0.01)

    def test_coverage_unions_rather_than_sums(self):
        one = nav_core.body_coverage([self._zone(zid=1)], self.R)
        twin = nav_core.body_coverage(
            [self._zone(zid=1), self._zone(zid=2, slug="twin")], self.R)
        # Two zones on the same centre cover the same ground, not twice it.
        self.assertEqual(one["cells"], twin["cells"])
        self.assertEqual(twin["zones"], 2)
        apart = nav_core.body_coverage(
            [self._zone(zid=1, lat=0.0), self._zone(zid=2, lat=40.0, slug="far")], self.R)
        self.assertGreater(apart["cells"], one["cells"])

    def test_coverage_of_no_zones_is_zero(self):
        self.assertEqual(nav_core.body_coverage([], self.R)["area_m2"], 0.0)

    # -- the state row ------------------------------------------------------
    def test_state_rows_carry_the_anchor_and_never_pocket_geometry(self):
        nav = self._nav()
        self._obs(nav, 1, 0.0, 0.0, handle="ana")
        rows = nav_core.surface_zones_state(nav, "Stanton", [self._zone()])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["kind"], "surface")
        self.assertEqual(row["body"], "Daymar")
        self.assertEqual(row["sightings"], 1)
        self.assertEqual(row["contributors"], ["ana"])
        # Never plannable: no #35 pocket dict keys, so plan_halo_drop cannot
        # mistake one of these for a drop target.
        self.assertNotIn("xyz", row)
        self.assertNotIn("grid_radius_m", row)

    def test_state_skips_a_deep_space_row_handed_to_it_by_mistake(self):
        nav = self._nav()
        deep = {"id": 9, "slug": "belt", "name": "Belt", "system": "Stanton",
                "body": None, "center_lat": None, "center_lon": None,
                "radius_m": None}
        self.assertEqual(nav_core.surface_zones_state(nav, "Stanton", [deep]), [])



class SurfaceValueAndStatsTests(unittest.TestCase):
    """#37.1 — the two things that look like they carry over from the belt side
    and don't: the value basis and the Org Intel activity adapter."""

    R = 295_000.0
    PRICES = {"Quantanium": {"sell": 1000.0, "tier": "high"},
              "Taranite": {"sell": 200.0, "tier": "medium"},
              "Iron": {"sell": 10.0, "tier": "low"}}

    def _fit(self, counts, n=None, avg_band=4.0):
        n = n if n is not None else sum(counts.values())
        return {"sightings": n, "avg_band": avg_band,
                "ore_likely": {k: round(nav_core._wilson_lower_bound(v, n), 4)
                               for k, v in counts.items()}}

    def _idx(self):
        return nav_core._ore_price_index(self.PRICES)

    # -- the basis ----------------------------------------------------------
    def test_an_empty_zone_scores_nothing_rather_than_zero(self):
        idx, median = self._idx()
        self.assertIsNone(nav_core.surface_value({"sightings": 0}, idx, median))

    def test_sample_size_discounts_a_lucky_streak(self):
        # Raw composition calls 3/3 and 20/20 both "100% Quantanium". The
        # Wilson lower bound is what stops the first outranking the second.
        idx, median = self._idx()
        few = nav_core.surface_value(self._fit({"Quantanium": 3}), idx, median)
        many = nav_core.surface_value(self._fit({"Quantanium": 20}), idx, median)
        self.assertLess(few["score"], many["score"])
        self.assertEqual(few["basis"], "surface")
        self.assertTrue(few["priced"])

    def test_band_weights_the_score(self):
        idx, median = self._idx()
        lo = nav_core.surface_value(self._fit({"Quantanium": 20}, avg_band=2.0), idx, median)
        hi = nav_core.surface_value(self._fit({"Quantanium": 20}, avg_band=8.0), idx, median)
        # Linear in band, pivot 4 — compared as a ratio because each score is
        # rounded independently, so 4x a rounded value isn't the rounded 4x.
        self.assertAlmostEqual(hi["score"] / lo["score"], 4.0, places=2)

    def test_a_richer_ore_outscores_a_poorer_one(self):
        idx, median = self._idx()
        q = nav_core.surface_value(self._fit({"Quantanium": 20}), idx, median)
        fe = nav_core.surface_value(self._fit({"Iron": 20}), idx, median)
        self.assertGreater(q["score"], fe["score"])

    def test_an_unpriced_ore_falls_back_to_the_median_and_says_so(self):
        idx, median = self._idx()
        v = nav_core.surface_value(self._fit({"Unobtainium": 10}), idx, median)
        self.assertIsNotNone(v)
        self.assertFalse(v["priced"])

    def test_no_price_at_all_scores_nothing(self):
        v = nav_core.surface_value(self._fit({"Unobtainium": 10}), {}, None)
        self.assertIsNone(v)

    # -- the pool -----------------------------------------------------------
    def test_surface_zones_tier_in_their_own_pool(self):
        zones = [
            {"key": "a", **self._fit({"Quantanium": 20})},
            {"key": "b", **self._fit({"Taranite": 20})},
            {"key": "c", **self._fit({"Iron": 20})},
        ]
        out = nav_core.annotate_surface_values(zones, self.PRICES)
        tiers = {z["key"]: z["value"]["tier"] for z in out}
        # "$$$" means "the best SURFACE area we know here" — cut across surface
        # zones only, never against belt pockets.
        self.assertEqual(tiers["a"], "high")
        self.assertEqual(tiers["c"], "low")

    def test_an_unscoreable_zone_passes_through_without_a_badge(self):
        out = nav_core.annotate_surface_values(
            [{"key": "empty", "sightings": 0}], self.PRICES)
        self.assertNotIn("value", out[0])

    # -- the activity adapter ----------------------------------------------
    def _nav_with(self, obs_specs, zones):
        nav = nav_core.NavData()
        nav.containers[("Stanton", "Daymar")] = nav_core.Container(
            name="Daymar", system="Stanton", type="Moon", internal_name="",
            pos=(0.0, 0.0, 0.0), body_radius=self.R, om_radius=0, grid_radius=0,
            rotation_speed=0, rotation_adjustment=0)
        for oid, lat, lon, handle, when in obs_specs:
            nav.observations[oid] = nav_core.Observation(
                id=oid, category="resource", system="Stanton",
                container_name="Daymar", local_km=None, global_m=None,
                latitude=lat, longitude=lon, height_m=0.0, biome=None, note=None,
                owner_id=None, owner_handle=handle, observed_at=when,
                data={"ore": "Quantanium", "band": 5})
        return nav

    def _zone(self, zid, lat=0.0, lon=0.0, radius_m=50_000.0):
        return {"id": zid, "slug": f"z{zid}", "name": f"Zone {zid}",
                "system": "Stanton", "body": "Daymar", "center_lat": lat,
                "center_lon": lon, "radius_m": radius_m, "closed": 0}

    def test_overlapping_zones_do_not_inflate_a_members_total(self):
        # The sharpest edge of the overlap rule: both cards legitimately count
        # the node, but the org's totals and that member's rank must not.
        zones = [self._zone(1), self._zone(2, lat=0.05)]
        nav = self._nav_with([(1, 0.0, 0.0, "ana", "2026-01-01T00:00:00+00:00")], zones)
        per_zone, unique = nav_core.surface_stats_marks(nav, zones)
        self.assertEqual(len(per_zone), 2)      # one row per (zone, obs) pair
        self.assertEqual(len(unique), 1)        # one row per observation
        stats = nav_core.derive_surface_survey_stats(nav, zones)
        self.assertEqual(stats["totals"]["sightings"], 1)
        self.assertEqual([m["sightings"] for m in stats["members"]], [1])
        # ...while BOTH zones still credit it.
        self.assertEqual(stats["zones"][1]["sightings"], 1)
        self.assertEqual(stats["zones"][2]["sightings"], 1)
        self.assertEqual(stats["members"][0]["zones"], 2)

    def test_crossing_a_zone_boundary_does_not_start_a_new_session(self):
        # derive_survey_stats splits a session when the zone tag changes, which
        # is right for a belt (you deliberately switched targets) and wrong
        # here: the circles are invisible and you were just mining.
        zones = [self._zone(1), self._zone(2, lat=0.05)]
        nav = self._nav_with([
            (1, 0.0, 0.0, "ana", "2026-01-01T00:00:00+00:00"),
            (2, 0.05, 0.0, "ana", "2026-01-01T00:05:00+00:00"),
        ], zones)
        stats = nav_core.derive_surface_survey_stats(nav, zones)
        self.assertEqual(stats["members"][0]["sessions"], 1)

    def test_a_long_gap_does_start_a_new_session(self):
        zones = [self._zone(1)]
        nav = self._nav_with([
            (1, 0.0, 0.0, "ana", "2026-01-01T00:00:00+00:00"),
            (2, 0.0, 0.0, "ana", "2026-01-01T09:00:00+00:00"),
        ], zones)
        stats = nav_core.derive_surface_survey_stats(nav, zones)
        self.assertEqual(stats["members"][0]["sessions"], 2)

    def test_a_passive_contributor_is_credited_without_any_tagging(self):
        # The payoff claim of "mining is surveying": nobody tagged anything.
        zones = [self._zone(1)]
        nav = self._nav_with([
            (1, 0.0, 0.0, "ana", "2026-01-01T00:00:00+00:00"),
            (2, 0.01, 0.0, "bo", "2026-01-01T00:10:00+00:00"),
        ], zones)
        stats = nav_core.derive_surface_survey_stats(nav, zones)
        self.assertEqual({m["handle"] for m in stats["members"]}, {"ana", "bo"})
        self.assertEqual(stats["zones"][1]["surveyors"], 2)
        self.assertIsNotNone(stats["zones"][1]["latest"])

    def test_no_zones_is_an_empty_block_not_a_crash(self):
        nav = self._nav_with([], [])
        stats = nav_core.derive_surface_survey_stats(nav, [])
        self.assertEqual(stats["totals"]["sightings"], 0)
        self.assertEqual(stats["members"], [])


class SurveyHealthTests(unittest.TestCase):
    """#37.2 — "can I trust these numbers yet?"

    Every test here pins a property the prototype corpus found the hard way;
    each one was a real wrong answer in an earlier cut of the model.
    """

    BODY_R = 293_000.0
    ZONE = {"body": "Wala", "center_lat": 0.0, "center_lon": 0.0,
            "radius_m": 25_000.0}

    def _obs(self, bearing_deg, frac, ore="Iron (Ore)", band=5, age_d=1.0):
        """One sighting at `frac` of the radius along `bearing_deg`."""
        d = self.ZONE["radius_m"] * frac / self.BODY_R
        p0, l0, b = 0.0, 0.0, math.radians(bearing_deg)
        lat = math.asin(math.sin(p0) * math.cos(d) + math.cos(p0) * math.sin(d) * math.cos(b))
        lon = l0 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p0),
                              math.cos(d) - math.sin(p0) * math.sin(lat))
        when = datetime.fromtimestamp(time.time() - age_d * 86400, timezone.utc)
        return nav_core.Observation(
            id=0, category="resource", system="Stanton", container_name="Wala",
            local_km=None, global_m=None, latitude=math.degrees(lat),
            longitude=math.degrees(lon), height_m=0.0, biome=None, note=None,
            owner_id=None, owner_handle="ana", observed_at=when.isoformat(),
            data={"ore": ore, "band": band})

    def _spread(self, n, wedges=12, **kw):
        # +15 deg: land in the MIDDLE of each wedge. On the boundary the
        # bearing rounds either way and some wedges come back empty, which is
        # a fixture artefact, not the model noticing anything.
        return [self._obs((i % wedges) * (360.0 / wedges) + 15.0,
                          0.35 if (i // wedges) % 2 == 0 else 0.9, **kw)
                for i in range(n)]

    def _clumped(self, n, **kw):
        return [self._obs(3.0, 0.5, **kw) for _ in range(n)]

    def _h(self, members):
        return nav_core.surface_zone_health(self.ZONE, members, self.BODY_R)

    def test_clumping_is_what_health_notices(self):
        """THE property. Same evidence count, same ores, same freshness — the
        only difference is whether it represents the zone. An earlier cut
        summed the components and scored the clump 46%, because convergence,
        scan depth and freshness are all high for a big biased sample."""
        clump, spread = self._h(self._clumped(80)), self._h(self._spread(80))
        self.assertLess(clump["score"], 0.2)
        self.assertGreater(spread["score"], 0.6)
        self.assertGreater(spread["score"], clump["score"] * 3)
        self.assertEqual(clump["next"], "coverage")

    def test_a_hundred_percent_is_reachable(self):
        """Scoring convergence as lower-bound-over-raw-share only reached 1.0 in
        the low thousands of marks, so the bar asymptoted near 80% and never
        retired. Against a stated tolerance a real survey gets there."""
        h = self._h(self._spread(260))
        self.assertGreater(h["score"], 0.9)
        self.assertEqual(h["next"], "settled")

    def test_a_thorough_barren_survey_is_healthy(self):
        """No ore is not "unmeasurable" — the claim is "there is nothing here",
        and it converges through the Wilson UPPER bound. Scored 0 before."""
        h = self._h(self._spread(120, ore=None, band=None))
        self.assertGreater(h["convergence"], 0.7)
        self.assertGreater(h["score"], 0.5)

    def test_modifiers_attenuate_but_never_decide(self):
        """Scan depth and freshness describe sample QUALITY, so they trim a
        good survey; they must not rescue a bad one or sink a good one."""
        full = self._h(self._spread(260))
        no_scan = self._h(self._spread(260, band=None))
        stale = self._h(self._spread(260, age_d=400))
        self.assertLess(no_scan["score"], full["score"])
        self.assertGreater(no_scan["score"], full["score"] * nav_core._HEALTH_MOD_FLOOR)
        self.assertLess(stale["score"], full["score"])
        # …and no modifier can lift a zone nobody has covered.
        self.assertLess(self._h(self._clumped(260))["score"], 0.25)

    def test_empty_and_degenerate_zones_score_zero_not_crash(self):
        self.assertEqual(self._h([])["score"], 0.0)
        self.assertEqual(
            nav_core.surface_zone_health({"body": None}, [], self.BODY_R)["score"], 0.0)
        # a sighting outside the circle is not evidence about the circle
        far = [self._obs(0, 4.0) for _ in range(40)]
        self.assertEqual(self._h(far)["sectors_seen"], 0)

    def test_belt_zones_use_volume_buckets_not_a_cap(self):
        """A pocket is a 3D scatter, so spread is octants x equal-volume shells.
        Same four components, same combining rule, different geometry."""
        c, R = (0.0, 0.0, 0.0), 1_000_000.0
        fit = {"xyz": c, "grid_radius_m": R, "scans": 0}
        def mark(x, y, z, ores=("Iron (Ore)",)):
            return {"xyz": (x, y, z), "positive": True, "ores": list(ores),
                    "created": time.time(), "rocks": "medium"}
        corner = [mark(R * .5, R * .5, R * .5) for _ in range(40)]
        spread = [mark(R * .5 * sx, R * .5 * sy, R * .5 * sz)
                  for sx in (-1, 1) for sy in (-1, 1) for sz in (-1, 1)
                  for _ in range(5)]
        hc = nav_core.belt_zone_health(fit, corner)
        hs = nav_core.belt_zone_health(fit, spread)
        self.assertEqual(hc["sectors"], nav_core.BELT_HEALTH_BUCKETS)
        self.assertEqual(hc["sectors_seen"], 1)
        self.assertEqual(hs["sectors_seen"], 8)
        self.assertGreater(hs["score"], hc["score"] * 3)
        self.assertEqual(nav_core.belt_zone_health({}, [])["score"], 0.0)

    def test_health_is_orthogonal_to_value(self):
        """The pairing the whole feature exists for: thoroughly surveyed and
        worth nothing is a real, useful answer, so health must not read value
        and value must not read health."""
        barren = self._h(self._spread(200, ore=None, band=None))
        rich_but_clumped = self._h(self._clumped(200, ore="Quantainium (Raw)"))
        self.assertGreater(barren["score"], rich_but_clumped["score"])


class SurveyGoalProgressTests(unittest.TestCase):
    """#37.1 §11.2: a survey goal counts only evidence logged after `since`."""

    ZONE = {"name": "Iron Ridge", "kind": "surface"}

    def test_the_baseline_keeps_old_ground_from_starting_complete(self):
        ev = [("ana", 50.0), ("bo", 60.0), ("ana", 150.0), ("cy", 160.0), (None, 170.0)]
        p = nav_core.derive_survey_goal_progress(
            {"zone_id": 3, "since": 100.0, "target": {"mode": "sightings", "value": 3}},
            self.ZONE, ev)
        ln = p["lines"][0]
        self.assertEqual((ln["have"], ln["needed"], ln["unit"]), (3, 3, "sightings"))
        self.assertEqual((p["counted"], p["before"], p["is_met"]), (3, 2, True))
        # an anonymous sighting counts as work, but credits nobody
        self.assertEqual([c["owner_id"] for c in p["per_contributor"]], ["ana", "cy"])

    def test_surveyors_counts_distinct_people(self):
        ev = [("ana", 150.0), ("ana", 151.0), ("bo", 152.0)]
        p = nav_core.derive_survey_goal_progress(
            {"since": 100.0, "target": {"mode": "surveyors", "value": 3}}, self.ZONE, ev)
        self.assertEqual((p["lines"][0]["have"], p["lines"][0]["unit"], p["is_met"]),
                         (2, "surveyors", False))

    def test_a_belt_zone_counts_marks_and_a_deleted_zone_counts_nothing(self):
        spec = {"since": 0.0, "target": {"mode": "sightings", "value": 1}}
        p = nav_core.derive_survey_goal_progress(spec, {"name": "K", "kind": "deep"}, [("a", 1.0)])
        self.assertEqual(p["lines"][0]["unit"], "marks")
        gone = nav_core.derive_survey_goal_progress(spec, None, [("a", 1.0)])
        self.assertEqual((gone["lines"][0]["have"], gone["is_met"]), (0, False))
        self.assertEqual(gone["lines"][0]["name"], "(deleted area)")

    def test_undated_evidence_never_counts(self):
        p = nav_core.derive_survey_goal_progress(
            {"since": 0.0, "target": {"value": 1}}, self.ZONE, [("a", None)])
        self.assertEqual((p["counted"], p["before"]), (0, 1))


class PatchStalenessTests(unittest.TestCase):
    """#37 §6.1: a zone is stale when none of its evidence is from the org's
    current patch. Derived, never stored."""

    def test_patch_is_the_branch_version_not_the_changelist(self):
        self.assertEqual(nav_core.patch_of("sc-alpha-4.9.0/12344265"), "4.9.0")
        self.assertEqual(nav_core.patch_of("sc-alpha-4.8.0-hotfix/11875683"), "4.8.0")
        self.assertEqual(nav_core.patch_of("sc-alpha-4.10/1"), "4.10.0")
        self.assertIsNone(nav_core.patch_of(None))
        self.assertIsNone(nav_core.patch_of("garbage/123"))

    def test_current_patch_is_a_member_majority_inside_the_window(self):
        now = 1_000_000.0
        seen = {"a": {"patch": "4.9.0", "t": now}, "b": {"patch": "4.9.0", "t": now},
                "c": {"patch": "4.10.0", "t": now}}
        self.assertEqual(nav_core.current_patch(seen, now), "4.9.0")
        # a tie goes to the newer patch (4.10 > 4.9 numerically, not lexically)
        seen["d"] = {"patch": "4.10.0", "t": now}
        self.assertEqual(nav_core.current_patch(seen, now), "4.10.0")
        # reports outside the window don't vote
        old = now - nav_core.PATCH_WINDOW_S - 1
        seen = {"a": {"patch": "4.9.0", "t": old}, "b": {"patch": "4.9.0", "t": old},
                "c": {"patch": "4.10.0", "t": now}}
        self.assertEqual(nav_core.current_patch(seen, now), "4.10.0")
        self.assertIsNone(nav_core.current_patch({}, now))

    def test_verdicts(self):
        ev = nav_core.patch_evidence([("sc-alpha-4.9.0/1", 100.0),
                                      ("sc-alpha-4.9.0/2", 200.0),
                                      (None, 50.0)])
        self.assertEqual(ev["by_patch"]["4.9.0"], {"n": 2, "last": 200.0})
        self.assertEqual(ev["unstamped"], {"n": 1, "last": 50.0})
        state = nav_core.zone_patch_state
        self.assertEqual(state(ev, {"current": "4.9.0", "since": None})["state"],
                         "current")
        stale = state(ev, {"current": "4.10.0", "since": 300.0})
        self.assertEqual((stale["state"], stale["last_patch"], stale["last"]),
                         ("stale", "4.9.0", 200.0))
        # an older watcher's sighting AFTER the org moved was made on the new
        # patch: live players can't stay behind
        ev2 = nav_core.patch_evidence([("sc-alpha-4.9.0/1", 100.0), (None, 400.0)])
        cur = state(ev2, {"current": "4.10.0", "since": 300.0})
        self.assertEqual((cur["state"], cur.get("inferred")), ("current", True))
        # undated evidence and no observed change: say nothing definite
        ev3 = nav_core.patch_evidence([(None, 50.0)])
        self.assertEqual(state(ev3, {"current": "4.9.0", "since": None})["state"],
                         "unknown")
        self.assertIsNone(state(ev3, {"current": None, "since": None}))
        self.assertIsNone(state(nav_core.patch_evidence([]),
                                {"current": "4.9.0", "since": None}))

    def test_belt_zone_rows_summarize_positive_marks_only(self):
        nav = nav_core.NavData(pois={}, containers={}, systems=[])
        base = dict(name="m", system="Nyx", container_name=None, type="survey",
                    local_km=None, latitude=None, longitude=None, height_m=None,
                    qt_marker=False, custom=True)
        xyz = (2.0e10, 0.0, 0.0)
        nav.pois[1] = nav_core.Poi(id=1, global_m=xyz, created=100.0, **base,
            survey={"rocks": "dense", "zone_id": 7, "build": "sc-alpha-4.9.0/1"})
        nav.pois[2] = nav_core.Poi(id=2, global_m=(2.0e10, 1e6, 0.0), created=200.0,
            **base, survey={"rocks": "none", "zone_id": 7, "build": "sc-alpha-4.10.0/2"})
        rows = nav_core.survey_zones_state(
            nav, "Nyx", [{"id": 7, "slug": "z", "name": "Z", "system": "Nyx"}],
            t_ref=0.0)
        self.assertEqual(rows[0]["patches"]["by_patch"],
                         {"4.9.0": {"n": 1, "last": 100.0}})



class NodeQualityLineTests(unittest.TestCase):
    """A scan can list the node's own ore at several Q; the headline Q is
    derived from those lines so nobody has to pick one."""

    def test_lines_derive_the_headline_q_and_band(self):
        d = nav_core._normalize_resource({"ore": "Gold", "lines": [
            {"pct": 30, "q": 650}, {"pct": 50, "q": 325}]})
        # (30*650 + 50*325) / 80 = 446.875 -> 447
        self.assertEqual((d["q"], d["q_min"], d["q_max"], d["share"]),
                         (447, 325, 650, 80.0))
        self.assertEqual(d["band"], nav_core.quality_band(447))
        self.assertEqual(len(d["lines"]), 2)

    def test_lines_win_over_a_typed_q_and_band(self):
        d = nav_core._normalize_resource({"ore": "Gold", "q": 900, "band": 8,
                                          "lines": [{"pct": 40, "q": 200}]})
        self.assertEqual((d["q"], d["band"]), (200, 2))

    def test_half_rounds_up_to_match_the_form_preview(self):
        d = nav_core._normalize_resource({"ore": "Gold", "lines": [
            {"pct": 50, "q": 100}, {"pct": 50, "q": 101}]})
        self.assertEqual(d["q"], 101)          # 100.5 -> 101 (Math.round), not 100

    def test_renormalizing_is_idempotent(self):
        once = nav_core._normalize_resource({"ore": "Gold", "lines": [
            {"pct": 12.345, "q": 500}, {"pct": 20, "q": 700}]})
        self.assertEqual(nav_core._normalize_resource(once), once)

    def test_unusable_lines_are_dropped_and_old_records_untouched(self):
        d = nav_core._normalize_resource({"ore": "Gold", "q": 344, "lines": [
            {"pct": 0, "q": 500}, {"pct": "x", "q": 1}, {"pct": float("nan"), "q": 2},
            {"pct": 10}, "junk"]})
        self.assertEqual(d["q"], 344)
        for k in ("lines", "q_min", "q_max", "share"):
            self.assertNotIn(k, d)
        plain = nav_core._normalize_resource({"ore": "Gold", "band": 5})
        self.assertNotIn("lines", plain)
        self.assertEqual((plain["q"], plain["band"]), (None, 5))

    def test_line_count_is_capped(self):
        lines = [{"pct": 1, "q": i} for i in range(20)]
        d = nav_core._normalize_resource({"ore": "Gold", "lines": lines})
        self.assertEqual(len(d["lines"]), nav_core.QUALITY_LINES_MAX)


class EventTemplateDiffTests(unittest.TestCase):
    """docs/event-operations.md §14.3: an event vs the template copy it was
    created from."""

    TPL = {"types": ["Raid"], "categories": ["PvP"], "duration_min": 120,
           "min_players": 0, "max_players": None, "location": "", "description": "",
           "roles": [{"role": "Medical", "needed": 2}],
           "details": {"loadout": "Heavy armour"}}

    def _ev(self, **over):
        ev = {"type": ["Raid"], "category": ["PvP"], "duration_min": 120,
              "min_players": 0, "max_players": None, "location": "Port Tressler",
              "description": "Bring snacks",
              "roles": [{"role": "Medical", "needed": 2}],
              "details": {"loadout": "Heavy armour", "comms": "Ops 1"}}
        ev.update(over)
        return ev

    def test_unchanged_event_has_no_diffs(self):
        # Its own rally point, description and extra details are NOT deviations:
        # the template didn't state them.
        self.assertEqual(nav_core.event_template_diffs(self._ev(), self.TPL), [])

    def test_changes_reported_in_display_form(self):
        d = nav_core.event_template_diffs(self._ev(
            type=["Raid", "Training"], roles=[{"role": "Medical", "needed": 1}],
            details={"loadout": ""}, max_players=8), self.TPL)
        by = {x["field"]: x for x in d}
        self.assertEqual(by["types"]["to"], "Raid, Training")
        self.assertEqual(by["roles"]["from"], "Medical ×2")
        self.assertEqual(by["max_players"]["from"], "—")
        self.assertEqual(by["details.loadout"]["to"], "—")

    def test_order_insensitive_lists(self):
        tpl = {**self.TPL, "types": ["Raid", "Training"]}
        self.assertEqual(nav_core.event_template_diffs(
            self._ev(type=["Training", "Raid"]), tpl), [])

    def test_stated_description_edit_is_flagged_without_text(self):
        tpl = {**self.TPL, "description": "Standard brief"}
        d = nav_core.event_template_diffs(self._ev(), tpl)
        self.assertEqual(d, [{"field": "description", "label": "Description",
                              "from": None, "to": None, "edited": True}])


class OpRulesTests(unittest.TestCase):
    """docs/event-operations.md §3.1/§5: op phase transitions + attendance tallies."""

    def test_transitions(self):
        self.assertEqual(nav_core.op_transition("setup", "live"), "start")
        self.assertEqual(nav_core.op_transition("closed", "settle"), "reopen")
        self.assertIsNone(nav_core.op_transition("setup", "closed"))
        self.assertIsNone(nav_core.op_transition("closed", "live"))
        self.assertEqual(set(nav_core.OP_REASON_ACTIONS), {"resume", "reopen"})

    def test_counts(self):
        c = nav_core.op_attendance_counts([
            {"discord_id": "1", "attendance": "present"},
            {"discord_id": "2", "attendance": "left_early"},
            {"discord_id": None, "guest_name": "g", "attendance": "excused"},
            {"discord_id": "3", "attendance": None}])
        self.assertEqual((c["present"], c["left_early"], c["excused"]), (1, 1, 1))
        self.assertEqual((c["took_part"], c["unmarked"], c["guests"], c["total"]), (2, 1, 1, 4))


class RepeatRunTests(unittest.TestCase):
    """docs/mission-profit-tracker.md §4.2/§4.4 (#51): stint taps, bounce
    merge, "Earlier…" re-times, and who earned a share of a run."""

    T0 = 1_000_000.0

    def test_tap_on_then_off(self):
        p = nav_core.plan_stint_tap([], "on", self.T0 + 10, self.T0 + 10, self.T0)
        self.assertEqual(p, {"op": "insert", "in_at": self.T0 + 10})
        s = [{"id": 1, "in_at": self.T0 + 10, "out_at": None}]
        self.assertEqual(nav_core.plan_stint_tap(s, "on", self.T0 + 20, self.T0 + 20, self.T0),
                         {"error": "already_on"})
        p = nav_core.plan_stint_tap(s, "off", self.T0 + 900, self.T0 + 900, self.T0)
        self.assertEqual(p, {"op": "close", "stint_id": 1, "out_at": self.T0 + 900})

    def test_off_needs_an_open_stint_and_a_positive_length(self):
        self.assertEqual(nav_core.plan_stint_tap([], "off", self.T0, self.T0, self.T0)["error"],
                         "not_on")
        s = [{"id": 1, "in_at": self.T0 + 600, "out_at": None}]
        # "Earlier… 15 min ago" can't put the off before the on.
        p = nav_core.plan_stint_tap(s, "off", self.T0 + 300, self.T0 + 700, self.T0)
        self.assertEqual(p, {"error": "before_in", "in_at": self.T0 + 600})

    def test_bounce_merges_within_two_minutes_only(self):
        s = [{"id": 1, "in_at": self.T0, "out_at": self.T0 + 600}]
        p = nav_core.plan_stint_tap(s, "on", self.T0 + 600 + 120, self.T0 + 720, self.T0)
        self.assertEqual(p, {"op": "reopen", "stint_id": 1, "prev_out": self.T0 + 600})
        p = nav_core.plan_stint_tap(s, "on", self.T0 + 600 + 121, self.T0 + 721, self.T0)
        self.assertEqual(p["op"], "insert")

    def test_back_dated_on_cannot_overlap_or_precede_the_session(self):
        s = [{"id": 1, "in_at": self.T0, "out_at": self.T0 + 600}]
        p = nav_core.plan_stint_tap(s, "on", self.T0 + 300, self.T0 + 3600, self.T0)
        self.assertEqual(p, {"error": "overlap", "until": self.T0 + 600})
        p = nav_core.plan_stint_tap([], "on", self.T0 - 5, self.T0 + 10, self.T0)
        self.assertEqual(p, {"error": "before_session"})

    def test_future_taps_refused_small_skew_clamped(self):
        self.assertEqual(nav_core.plan_stint_tap([], "on", self.T0 + 500, self.T0 + 100,
                                                 self.T0)["error"], "future")
        p = nav_core.plan_stint_tap([], "on", self.T0 + 130, self.T0 + 100, self.T0)
        self.assertEqual(p, {"op": "insert", "in_at": self.T0 + 100})

    def test_retime_respects_neighbours(self):
        s = [{"id": 1, "in_at": self.T0, "out_at": self.T0 + 600},
             {"id": 2, "in_at": self.T0 + 1200, "out_at": self.T0 + 1800}]
        now = self.T0 + 2000
        self.assertEqual(nav_core.plan_stint_retime(s, 2, "in", self.T0 + 900, now, self.T0),
                         {"ok": True, "at": self.T0 + 900})
        self.assertEqual(nav_core.plan_stint_retime(s, 2, "in", self.T0 + 500, now, self.T0),
                         {"error": "overlap", "until": self.T0 + 600})
        self.assertEqual(nav_core.plan_stint_retime(s, 1, "out", self.T0 + 1300, now, self.T0),
                         {"error": "overlap", "until": self.T0 + 1200})
        self.assertEqual(nav_core.plan_stint_retime(s, 2, "out", self.T0 + 1100, now,
                                                    self.T0)["error"], "before_in")
        self.assertEqual(nav_core.plan_stint_retime(s, 9, "in", self.T0, now, self.T0)["error"],
                         "unknown")

    def test_check_stint_for_the_timeline(self):
        T = self.T0
        s = [{"id": 1, "in_at": T, "out_at": T + 600},
             {"id": 2, "in_at": T + 1200, "out_at": None}]
        ok = {"ok": True}
        # Moving the first stretch inside its gap is fine; into the next isn't.
        self.assertEqual(nav_core.check_stint(s, 1, T, T + 1000, T, T + 3000, True), ok)
        self.assertEqual(nav_core.check_stint(s, 1, T, T + 1300, T, T + 3000, True)["error"],
                         "overlap")
        # A forgotten stretch added between them.
        self.assertEqual(nav_core.check_stint(s, None, T + 700, T + 1100, T, T + 3000, True), ok)
        self.assertEqual(nav_core.check_stint(s, None, T + 500, T + 700, T, T + 3000, True)["error"],
                         "overlap")
        # Only the latest stretch may stay open, and only while the session runs.
        self.assertEqual(nav_core.check_stint(s, 1, T, None, T, T + 3000, True)["error"],
                         "not_latest")
        self.assertEqual(nav_core.check_stint(s, 2, T + 1200, None, T, T + 3000, False)["error"],
                         "needs_out")
        self.assertEqual(nav_core.check_stint(s, 2, T + 1200, None, T, T + 3000, True), ok)
        # Bounds: before the session, after the limit, inside out.
        self.assertEqual(nav_core.check_stint(s, None, T - 1, T + 5, T, T + 3000, True)["error"],
                         "before_session")
        self.assertEqual(nav_core.check_stint(s, 2, T + 1200, T + 9000, T, T + 3000, True)["error"],
                         "future")
        self.assertEqual(nav_core.check_stint(s, 1, T + 600, T + 600, T, T + 3000, True)["error"],
                         "before_in")

    def test_anyone_present_is_paid_however_short(self):
        # Session 18 on dev: a 36 s run logged after the fact, two people
        # tapped on 8 and 11 s in. All three were on it.
        st = [{"person_id": "a", "in_at": 0, "out_at": None},
              {"person_id": "b", "in_at": 8, "out_at": 49},
              {"person_id": "c", "in_at": 11, "out_at": None}]
        self.assertEqual({r["person_id"]: r["share"] for r in nav_core.run_crew(st, 0, 36)},
                         {"a": 1, "b": 1, "c": 1})
        # A 5 s stretch mid-run is still being there.
        st = [{"person_id": "a", "in_at": 100, "out_at": 105}]
        self.assertEqual(nav_core.run_crew(st, 0, 600)[0]["share"], 1)

    def test_edge_slivers_are_not_on_the_run_at_all(self):
        # Run 2 of session 18: carried over from run 1, checked off 13 s into
        # run 2. Not on run 2 (not listed), still on run 1.
        st = [{"person_id": "a", "in_at": 0, "out_at": None},
              {"person_id": "b", "in_at": 8, "out_at": 49}]
        self.assertEqual([r["person_id"] for r in nav_core.run_crew(st, 36, 69)], ["a"])
        self.assertEqual([r["person_id"] for r in nav_core.run_crew(st, 0, 36)], ["a", "b"])
        # Checked off 31 s in: that's on the run.
        st = [{"person_id": "b", "in_at": 0, "out_at": 131}]
        self.assertEqual(len(nav_core.run_crew(st, 100, 700)), 1)
        # Tapped on 20 s before Run done and carried on: next run's, not this one's.
        st = [{"person_id": "d", "in_at": 580, "out_at": None}]
        self.assertEqual(nav_core.run_crew(st, 0, 600), [])
        # ...but on the CURRENT run (no Run done yet) they're on it.
        self.assertEqual(len(nav_core.run_crew(st, 0, 600, ended=False)), 1)
        # A short run: tapped on 10 s in is the start, not the end.
        st = [{"person_id": "d", "in_at": 10, "out_at": None}]
        self.assertEqual(len(nav_core.run_crew(st, 0, 25)), 1)

    def test_run_crew_equal_shares_and_labels(self):
        start, end = self.T0, self.T0 + 3600
        stints = [
            {"person_id": "a", "in_at": self.T0 - 600, "out_at": None},          # whole run
            {"person_id": "b", "in_at": self.T0 + 1200, "out_at": None},         # joined late
            {"person_id": "c", "in_at": self.T0, "out_at": self.T0 + 1800},      # left early
            {"person_id": "d", "in_at": end - 20, "out_at": None},               # tapped on at Run done
            {"person_id": "e", "in_at": self.T0 + 600, "out_at": self.T0 + 615},  # two short stints
            {"person_id": "e", "in_at": self.T0 + 900, "out_at": self.T0 + 920},  # add up to 35 s
            {"person_id": "f", "in_at": self.T0 - 900, "out_at": self.T0 - 10},  # before the run
        ]
        crew = {c["person_id"]: c for c in nav_core.run_crew(stints, start, end)}
        self.assertNotIn("f", crew)
        self.assertNotIn("d", crew)
        self.assertEqual({k: v["share"] for k, v in crew.items()},
                         {"a": 1, "b": 1, "c": 1, "e": 1})
        self.assertEqual(crew["a"]["attendance"], "present")
        self.assertEqual(crew["b"]["attendance"], "late")
        self.assertEqual(crew["c"]["attendance"], "left_early")
        self.assertEqual(crew["a"]["seconds"], 3600)
        self.assertEqual(crew["e"]["seconds"], 35)
        # Rows come in order of first arrival on the run.
        self.assertEqual([c["person_id"] for c in nav_core.run_crew(stints, start, end)],
                         ["a", "c", "e", "b"])


class SessionSplitTests(unittest.TestCase):
    """docs/mission-profit-tracker.md §4.3/§4.5 (#51 slice 2): sales across
    runs, equal shares per run, expenses first, one rounding per person."""

    def _sum0(self, s):
        self.assertEqual(sum(r["balance"] for r in s["rows"].values()), 0)

    def test_sale_divided_evenly_across_runs_then_per_crew(self):
        crews = {1: ["L", "a", "b"], 2: ["L", "a"]}
        s = nav_core.session_split(crews, [
            {"id": 1, "kind": "income", "amount": 900, "holder": "L", "covers": {1: 1, 2: 1}}])
        r = s["rows"]
        self.assertEqual((r["L"]["share"], r["a"]["share"], r["b"]["share"]), (375, 375, 150))
        # The leader holds it all: they keep their own share, send the rest.
        self.assertEqual(r["L"]["balance"], 900 - 375)
        self.assertEqual(r["b"]["balance"], -150)
        self.assertEqual(s["runs"][1]["pot"], 450)
        self.assertEqual((r["L"]["runs"], r["b"]["runs"]), (2, 1))
        self._sum0(s)

    def test_rounds_once_per_person_not_per_step(self):
        crews = {1: ["a", "b", "c"], 2: ["a", "b", "c"], 3: ["a", "b", "c"], 4: ["a", "b", "c"]}
        s = nav_core.session_split(crews, [
            {"id": 1, "kind": "income", "amount": 1000, "holder": "a",
             "covers": {1: 1, 2: 1, 3: 1, 4: 1}}])
        shares = sorted(r["share"] for r in s["rows"].values())
        self.assertEqual(shares, [333, 333, 334])
        self._sum0(s)

    def test_expenses_come_off_first_and_are_paid_back(self):
        crews = {1: ["L", "a"]}
        s = nav_core.session_split(crews, [
            {"id": 1, "kind": "income", "amount": 1000, "holder": "L", "covers": {1: 1}},
            {"id": 2, "kind": "expense", "amount": 200, "holder": "a", "covers": {1: 1}}])
        r = s["rows"]
        self.assertEqual((r["L"]["share"], r["a"]["share"]), (400, 400))
        self.assertEqual(r["a"]["owed"], 600)            # share + the fuel they paid
        self.assertEqual(r["a"]["balance"], -600)
        self.assertEqual(s["totals"]["pot"], 800)
        self._sum0(s)

    def test_loot_carried_weights(self):
        lines = [{"run_id": 3, "qty": 32, "unit": "scu"}, {"run_id": 3, "qty": 4, "unit": "scu"},
                 {"run_id": 4, "qty": 14, "unit": "scu"}]
        w = nav_core.loot_carried_weights(lines)
        self.assertEqual(w, {3: 36.0, 4: 14.0})
        # 1,450,000 split 36:14 across the runs, then each run's crew.
        s = nav_core.session_split({3: ["a"], 4: ["b"]}, [
            {"id": 1, "kind": "income", "amount": 1_450_000, "holder": "a", "covers": w}])
        self.assertEqual(s["runs"][3]["pot"], 1_044_000)
        self.assertEqual(s["runs"][4]["pot"], 406_000)
        self.assertIsNone(nav_core.loot_carried_weights(lines + [{"run_id": 4, "qty": 6, "unit": "pcs"}]))
        self.assertIsNone(nav_core.loot_carried_weights([]))

    def test_expense_on_an_unsold_run_is_held_until_it_sells(self):
        crews = {1: ["L", "a"], 2: ["L", "a", "b"]}
        fuel = {"id": 2, "kind": "expense", "amount": 600, "holder": "a", "covers": {1: 1, 2: 1}}
        sale1 = {"id": 1, "kind": "income", "amount": 1000, "holder": "L", "covers": {1: 1}}
        s = nav_core.session_split(crews, [sale1, fuel])
        # Run 1 sold: its 300 of fuel comes off and is paid back to a. Run 2
        # hasn't sold: b is charged nothing, and a waits for the other 300.
        self.assertEqual(s["held_expenses"], 300)
        self.assertNotIn("b", s["rows"])                      # nothing in play for b yet
        self.assertEqual((s["rows"]["L"]["share"], s["rows"]["a"]["share"]), (350, 350))
        self.assertEqual(s["rows"]["a"]["owed"], 650)
        self._sum0(s)
        sale2 = {"id": 3, "kind": "income", "amount": 900, "holder": "L", "covers": {2: 1}}
        s = nav_core.session_split(crews, [sale1, fuel, sale2])
        self.assertEqual(s["held_expenses"], 0)
        self.assertEqual(s["rows"]["b"]["share"], 200)        # (900 − 300) ÷ 3
        self.assertEqual(s["rows"]["a"]["owed"], 350 + 200 + 600)
        self._sum0(s)

    def test_uneven_split_by_typed_amounts(self):
        crews = {1: ["a"], 2: ["b"]}
        s = nav_core.session_split(crews, [
            {"id": 1, "kind": "income", "amount": 1000, "holder": "a", "covers": {1: 700, 2: 300}}])
        self.assertEqual((s["rows"]["a"]["share"], s["rows"]["b"]["share"]), (700, 300))
        self._sum0(s)

    def test_money_on_a_run_with_no_crew_stays_with_the_holder(self):
        crews = {1: ["a", "b"], 2: []}
        s = nav_core.session_split(crews, [
            {"id": 1, "kind": "income", "amount": 600, "holder": "a", "covers": {1: 1, 2: 1}}])
        self.assertEqual(s["unplaced"], 300)
        self.assertEqual((s["rows"]["a"]["share"], s["rows"]["a"]["kept"]), (150, 300))
        self.assertEqual(s["rows"]["b"]["balance"], -150)
        self._sum0(s)


class OpMoneyTests(unittest.TestCase):
    """docs/event-operations.md §4/§6: rules, the split, and transfers."""

    R = [{"id": 1, "attendance": "present"}, {"id": 2, "attendance": "present"},
         {"id": 3, "attendance": "left_early"}, {"id": 4, "attendance": "absent"}]

    def _split(self, ledger, rules=None, roster=None):
        return nav_core.derive_op_split(roster or self.R, ledger, rules or {})

    def test_rules_normalize_and_reject_junk(self):
        r = nav_core.normalize_op_rules({"shares": {"late": 0.5, "absent": 0.7, "bogus": 1},
                                         "bonuses": "steal", "expenses_first": "yes", "x": 1})
        self.assertEqual(r["shares"]["late"], 0.5)
        self.assertEqual(r["shares"]["absent"], 0.0)          # 0.7 isn't offered
        self.assertEqual(r["bonuses"], "pool")
        self.assertTrue(r["expenses_first"])
        self.assertEqual(set(r), {"shares", "expenses_first", "bonuses", "loot"})

    def test_rules_diff_labels(self):
        d = nav_core.op_rules_diff({}, {"shares": {"left_early": 1.0}, "bonuses": "keep"})
        self.assertEqual([(x["label"], x["from"], x["to"]) for x in d],
                         [("Left early share", "Half", "Full"),
                          ("Bonuses", "pooled", "kept by earner")])

    def test_split_sums_exactly_and_follows_shares(self):
        # 1,000,001 over weights 1 / 1 / 0.5 → 2.5 shares.
        sp = self._split([{"kind": "income", "amount": 1_000_001, "roster_id": 1}])
        sh = {r["roster_id"]: r["share"] for r in sp["rows"]}
        self.assertEqual(sum(sh.values()), 1_000_001)
        self.assertEqual(sh[4], 0)
        self.assertEqual((sh[1], sh[2], sh[3]), (400_001, 400_000, 200_000))  # tie → earlier row
        self.assertEqual(sp["totals"]["per_full_share"], 400_000)

    def test_expenses_paid_back_first(self):
        sp = self._split([{"kind": "income", "amount": 100_000, "roster_id": 1},
                          {"kind": "expense", "amount": 20_000, "roster_id": 2}],
                         roster=self.R[:2])
        by = {r["roster_id"]: r for r in sp["rows"]}
        self.assertEqual(sp["totals"]["pot"], 80_000)
        self.assertEqual(by[1]["balance"], 60_000)            # holds 100k, owed 40k
        self.assertEqual(by[2]["balance"], -60_000)           # 40k share + 20k payback
        sp = self._split([{"kind": "income", "amount": 100_000, "roster_id": 1},
                          {"kind": "expense", "amount": 20_000, "roster_id": 2}],
                         rules={"expenses_first": False}, roster=self.R[:2])
        self.assertEqual(sp["totals"]["pot"], 100_000)
        self.assertEqual({r["roster_id"]: r["balance"] for r in sp["rows"]}, {1: 50_000, 2: -50_000})

    def test_bonus_pool_vs_keep_and_voided_ignored(self):
        led = [{"kind": "income", "amount": 90_000, "roster_id": 1},
               {"kind": "income", "amount": 30_000, "roster_id": 2, "bonus": True},
               {"kind": "income", "amount": 999_999, "roster_id": 2, "voided_at": "x"}]
        roster = self.R[:3]
        self.assertEqual(self._split(led, roster=roster)["totals"]["pot"], 120_000)
        sp = self._split(led, {"bonuses": "keep"}, roster=roster)
        self.assertEqual(sp["totals"]["pot"], 90_000)
        self.assertEqual(sp["totals"]["bonus_kept"], 30_000)
        by = {r["roster_id"]: r for r in sp["rows"]}
        self.assertEqual(by[2]["bonus_kept"], 30_000)
        self.assertEqual(by[2]["held"], 0)                     # kept bonus never moves

    def test_override_beats_attendance_and_unmarked_warns(self):
        roster = [{"id": 1, "attendance": "present"},
                  {"id": 2, "attendance": "present", "share_override": 0.0},
                  {"id": 3, "attendance": None}]
        sp = self._split([{"kind": "income", "amount": 10, "roster_id": 2}], roster=roster)
        self.assertEqual({r["roster_id"]: r["share"] for r in sp["rows"]}, {1: 10, 2: 0, 3: 0})
        self.assertIn({"key": "unmarked", "n": 1}, sp["warnings"])

    def test_loss_is_shared(self):
        sp = self._split([{"kind": "expense", "amount": 30_001, "roster_id": 1}],
                         roster=self.R[:2])
        self.assertEqual(sp["totals"]["pot"], -30_001)
        self.assertEqual(sorted(r["share"] for r in sp["rows"]), [-15_001, -15_000])
        self.assertIn("loss", [w["key"] for w in sp["warnings"]])

    def test_transfers_settle_everything_in_few_moves(self):
        bal = {1: 300, 2: -100, 3: -100, 4: -100, 5: 0}
        plan = nav_core.plan_op_transfers(bal, order=[1, 2, 3, 4, 5])
        self.assertEqual(plan, [{"from_roster": 1, "to_roster": 2, "amount": 100},
                                {"from_roster": 1, "to_roster": 3, "amount": 100},
                                {"from_roster": 1, "to_roster": 4, "amount": 100}])
        net = dict(bal)
        for t in plan:
            net[t["from_roster"]] -= t["amount"]; net[t["to_roster"]] += t["amount"]
        self.assertTrue(all(v == 0 for v in net.values()))

    def test_residual_after_committed_transfers(self):
        bal = {1: 300, 2: -150, 3: -150}
        res = nav_core.op_residual_balances(bal, [{"from_roster": 1, "to_roster": 2, "amount": 150}])
        self.assertEqual(res, {1: 150, 2: 0, 3: -150})
        self.assertEqual(nav_core.plan_op_transfers(res, [1, 2, 3]),
                         [{"from_roster": 1, "to_roster": 3, "amount": 150}])

    def test_template_diffs_include_rules_only_when_stated(self):
        ev = {"type": [], "category": [], "rules": {"bonuses": "keep"}}
        self.assertEqual(nav_core.event_template_diffs(ev, {}, None, None), [])
        d = nav_core.event_template_diffs(ev, {}, None, {"bonuses": "pool"})
        self.assertEqual([x["field"] for x in d], ["bonuses"])


class LootTests(unittest.TestCase):
    """docs/event-operations.md §7: loot rules, weights, verifiable picks and
    the round-robin rotation."""

    SEED = "00" * 31 + "01"

    def test_rules_loot_normalized(self):
        r = nav_core.normalize_op_rules({"loot": {"mode": "weighted", "need_weight": 1.25,
                                                  "eligible": ["late", "absent", "present"],
                                                  "rotation": "  Friday bunkers "}})
        self.assertEqual(r["loot"], {"mode": "weighted", "need_weight": 1.25,
                                     "eligible": ["present", "late"], "rotation": "Friday bunkers"})
        bad = nav_core.normalize_op_rules({"loot": {"mode": "auction", "need_weight": 9, "eligible": []}})
        self.assertEqual(bad["loot"], nav_core.OP_DEFAULT_RULES["loot"])
        d = nav_core.op_rules_diff({}, {"loot": {"mode": "round_robin"}})
        self.assertEqual([(x["label"], x["from"], x["to"]) for x in d], [("Loot", "Random", "Round robin")])

    def test_attendance_factor_capped(self):
        self.assertEqual(nav_core.loot_attendance_factor(0), 1.0)
        self.assertEqual(nav_core.loot_attendance_factor(3), 1.3)
        self.assertEqual(nav_core.loot_attendance_factor(40), 2.0)

    def _c(self, rid, intent=None, ops=0):
        return {"roster_id": rid, "name": f"p{rid}", "intent": intent, "ops_attended": ops}

    def test_random_ignores_need_and_history(self):
        t = nav_core.loot_weight_table([self._c(1, "need", 30), self._c(2, "want"), self._c(3, "pass"),
                                        self._c(4)], "random", 1.5)
        self.assertEqual([r["weight"] for r in t], [1000, 1000, 0, 1000])
        self.assertEqual(t[3]["intent"], "want")           # silence = Want
        self.assertFalse(t[3]["answered"])

    def test_weighted_best_case_is_three_to_one(self):
        t = nav_core.loot_weight_table([self._c(1, "need", 40), self._c(2, "want", 0)], "weighted", 1.5)
        self.assertEqual([r["weight"] for r in t], [3000, 1000])
        self.assertAlmostEqual(t[0]["odds"], 0.75)

    def test_pick_is_deterministic_and_matches_hmac(self):
        t = nav_core.loot_weight_table([self._c(1), self._c(2), self._c(3)], "random", 1.5)
        a = nav_core.loot_pick(self.SEED, 7, 1, t)
        self.assertEqual(a, nav_core.loot_pick(self.SEED, 7, 1, t))
        h = nav_core.loot_hmac(self.SEED, "7:1")
        self.assertEqual(a["pick"], int(h[:16], 16) % 3000)
        self.assertEqual(a["index"], a["pick"] // 1000)
        # Pinned vector: the browser's Verify (index.html lootVerify) must agree.
        self.assertEqual(h, nav_core.loot_hmac(self.SEED, "7:1"))
        self.assertEqual(nav_core.loot_seed_hash(self.SEED),
                         __import__("hashlib").sha256(bytes.fromhex(self.SEED)).hexdigest())
        self.assertIsNone(nav_core.loot_pick(self.SEED, 7, 2, [{"weight": 0}]))

    def test_rotation_pass_keeps_place_and_winner_goes_back(self):
        order = [1, 2, 3]
        w, order = nav_core.loot_rotation_next(order, [self._c(1, "pass"), self._c(2), self._c(3)])
        self.assertEqual((w, order), (2, [1, 3, 2]))
        w, order = nav_core.loot_rotation_next(order, [self._c(1), self._c(2), self._c(3), self._c(4)])
        self.assertEqual((w, order), (1, [3, 2, 4, 1]))      # newcomer 4 joined at the back
        self.assertEqual(nav_core.loot_rotation_next([1], [self._c(1, "pass")]), (None, [1]))

    def test_rotation_init_named_first_then_seeded(self):
        a = nav_core.loot_rotation_init([1, 2, 3, 4], self.SEED, 9, first=[3, 99])
        self.assertEqual(a[0], 3)
        self.assertEqual(sorted(a), [1, 2, 3, 4])
        self.assertEqual(a, nav_core.loot_rotation_init([1, 2, 3, 4], self.SEED, 9, first=[3]))


class SyncLocationsResourceCarryTests(unittest.TestCase):
    """tools/sync_locations.carry_forward_resources: the wiki's 4.9.0 and
    4.10.1 data report has_resources=false on EVERY location, and a sync that
    took that at face value would empty Prospector's Pyro drop-field list."""

    @classmethod
    def setUpClass(cls):
        import importlib
        import sys
        tools = str(Path(__file__).resolve().parent.parent / "tools")
        if tools not in sys.path:
            sys.path.insert(0, tools)
        cls.sync = importlib.import_module("sync_locations")

    @staticmethod
    def _rec(uuid, name, res=False, system="Pyro"):
        return {"uuid": uuid, "name": name, "system": system, "has_resources": res}

    def _prev(self, meta=None):
        return {"_meta": meta or {"game_version": "4.8.2-LIVE.12030094"},
                "locations": [self._rec("u1", "RMB-SAIC", True),
                              self._rec("u2", "PYR1 L1", True),
                              self._rec("u3", "Ruin Station", False)]}

    def test_all_false_feed_carries_flags_forward(self):
        fresh = [self._rec("u1", "RMB-SAIC"),
                 self._rec("u9", "PYR1  L1"),      # new uuid: matched by name
                 self._rec("u3", "Ruin Station"),
                 self._rec("u4", "New Place")]
        report = []
        src = self.sync.carry_forward_resources(fresh, self._prev(), report)
        self.assertEqual(src, "4.8.2-LIVE.12030094")
        self.assertEqual([r["has_resources"] for r in fresh],
                         [True, True, False, False])
        self.assertIn("carried 2 forward", report[-1])
        self.assertIn("1 new records left false", report[-1])

    def test_feed_with_real_flags_is_left_alone(self):
        fresh = [self._rec("u1", "RMB-SAIC", False),
                 self._rec("u3", "Ruin Station", True)]
        self.assertIsNone(self.sync.carry_forward_resources(fresh, self._prev(), []))
        self.assertEqual([r["has_resources"] for r in fresh], [False, True])

    def test_chained_carry_keeps_the_true_source_version(self):
        prev = self._prev({"game_version": "4.10.1-LIVE.12660092",
                           "resources_from": "4.8.2-LIVE.12030094"})
        fresh = [self._rec("u1", "RMB-SAIC")]
        self.assertEqual(self.sync.carry_forward_resources(fresh, prev, []),
                         "4.8.2-LIVE.12030094")

    def test_nothing_to_carry_says_so(self):
        report = []
        self.assertIsNone(self.sync.carry_forward_resources(
            [self._rec("u1", "RMB-SAIC")], None, report))
        self.assertIn("no previous snapshot", report[-1])


class WikiFrameAlignmentTests(unittest.TestCase):
    """The committed wiki catalog's static (system-frame) positions must share
    the starmap's axes. Until 2026-10-04 every Pyro static record sat 85.23°
    around the star from where the game puts it — Cluster MNK-833's QT anchor
    never formed, and Prospector's Pyro drop targets were off by tens of Gm.
    tools/sync_locations.py now fits + applies the rotation on every sync."""

    POI_DIR = Path(__file__).resolve().parent.parent / "poi"

    @classmethod
    def setUpClass(cls):
        cls.locs = json.loads((cls.POI_DIR / "locations.json").read_text())["locations"]
        cls.conts = json.loads((cls.POI_DIR / "containers.json").read_text())

    def test_pyro_lagrange_records_sit_on_their_starmap_containers(self):
        by = {c["ObjectContainer"]: c for c in self.conts if c["System"] == "Pyro"}
        checked = 0
        for r in self.locs:
            if r["system"] != "Pyro" or not r.get("global_m"):
                continue
            parts = r["name"].replace("PYR", "").split(" L")
            if len(parts) != 2 or not (parts[0].isdigit() and parts[1].isdigit()):
                continue
            c = by.get(f"P{parts[0]}_L{parts[1]}")
            if c is None:
                continue
            d = math.dist(r["global_m"][:2], (float(c["XCoord"]), float(c["YCoord"])))
            self.assertLess(d, 1000e3, f"{r['name']} is {d / 1e9:.2f} Gm off its starmap container")
            checked += 1
        self.assertGreaterEqual(checked, 10)

    def test_mnk_833_lands_on_a_real_in_game_fix(self):
        # Ground truth: a member's /showlocation inside the field, 2026-10-03.
        fix = (-41385512835.1, 35305910636.4, 608398100.9)
        mnk = next(r for r in self.locs if r["name"] == "Cluster MNK-833")
        self.assertLess(math.dist(mnk["global_m"], fix), 100e3)


class Nyx1MeasuredRecordTests(unittest.TestCase):
    """Nyx I is the first Genesis planet (Alpha 5.0). The upstream starmap
    record was a placeholder (300 km body, no rotation, 51,000 km off), so the
    committed record is OUR measurement: /showlocation fixes taken in 5.0 PTU
    build 13284307 on 2026-11-28 UTC. These are those readings; a container
    re-sync that brings the placeholder back fails here.

    The rotation PHASE started as our own zero (RotationAdjustmentX 0). The
    5.0 game files hold no offset, but they do hold planet-local positions for
    the named sites, and one we stood on fixes it: 117.37874734 degrees, the
    figure starmap.space also carries. Body-local coordinates now match the
    datamined planet-local ones, and the phase has held across one patch and
    wipe (the anchor tests at the end)."""

    # (unix time, x, y, z): one player standing still on the surface.
    STATIONARY = [
        (1795830794.889, 6469208710.856346, -3795416748.927982, -18673.737969),
        (1795831084.861, 6469412298.875607, -3795422628.924774, -18673.737969),
        (1795831380.895, 6469617007.741691, -3795385938.832348, -18673.737969),
        (1795831737.043, 6469846438.421578, -3795287094.010782, -18673.737969),
        (1795832041.076, 6470017860.609659, -3795159713.508232, -18673.738681),
    ]
    # Other surface spots (on foot or landed), incl. one from an earlier session.
    SURFACE = [
        (6468525529.140924, -3794198701.784891, 535942.686817),
        (6468349333.838957, -3794568824.278853, 41119.358195),
        (6470196418.376353, -3793910350.473234, 3192.565222),
        (6468339737.042166, -3794398970.470498, -18678.769640),
    ]
    # Flown to by hand, so each is within a kilometre or so of its marker.
    OM = {
        "OM-1": (6469339454.634105, -3794425107.989141, 1435461.26318),
        "OM-2": (6469338885.093396, -3794426078.34357, -1435575.709036),
        "OM-3": (6468419965.409999, -3795527891.987016, -4.530455),
        "OM-4": (6470111475.516999, -3793214981.206448, -446.325246),
        "OM-5": (6468275526.20744, -3793461271.516226, -258.808792),
        "OM-6": (6470358296.998767, -3795437264.506822, -968.089662),
    }

    def setUp(self):
        self.c = NAV.containers[("Nyx", "Nyx1")]

    def test_every_reading_resolves_to_the_planet(self):
        fixes = [f[1:] for f in self.STATIONARY] + self.SURFACE + list(self.OM.values())
        for pos in fixes:
            got = nav_core.detect_container(NAV, pos)
            self.assertIsNotNone(got, pos)
            self.assertEqual(got.name, "Nyx1", pos)

    def test_surface_readings_sit_on_the_body_radius(self):
        for pos in [f[1:] for f in self.STATIONARY] + self.SURFACE:
            r_km = math.dist(pos, self.c.pos) / 1000.0
            # terrain: measured spots run 1,000.0 to 1,001.0 km
            self.assertAlmostEqual(r_km, self.c.body_radius / 1000.0, delta=1.5, msg=pos)

    def test_orbital_markers_sit_on_the_om_radius(self):
        for name, pos in self.OM.items():
            r_km = math.dist(pos, self.c.pos) / 1000.0
            self.assertAlmostEqual(r_km, self.c.om_radius / 1000.0, delta=1.5, msg=name)

    def test_a_player_standing_still_stays_put_in_the_rotating_frame(self):
        # 21 minutes = 50 degrees of rotation = 850 km of travel in the system
        # frame. The surface moves 0.70 km/s and a reading's clock is good to
        # ~0.3 s, so 0.5 km is the honest tolerance; a wrong period fails by far
        # more (2.47 h instead of 2.48 h drifts 3.5 km over this span).
        local = [nav_core.global_to_local_km(self.c, f[1:], f[0]) for f in self.STATIONARY]
        for got in local[1:]:
            self.assertLess(math.dist(got, local[0]), 0.5, got)
        span_km = math.dist(self.STATIONARY[0][1:], self.STATIONARY[-1][1:]) / 1000.0
        self.assertGreater(span_km, 800)       # the readings really did move

    # (unix time, x, y, z): one parked ship, read from the cockpit across two
    # bed logouts and a third (2026-11-28 18:38 UTC to 2026-11-29 18:48 UTC).
    # z holds to 5 m and the distance from the spin axis to 0.7 m, so the ship
    # never moved: everything else is the planet turning 9.7 times. The first
    # five are shard ptu_use1b_13284307_070 and the last is _060, which lands
    # 0.5 km from the 070 readings of that morning: the rotation phase is the
    # same on every shard (per-shard phase would put it anywhere on a 6,270 km
    # circle). Only the last is corrected for the PC clock (+0.039 s).
    PARKED = [
        (1795891111.953, 6468736057.43836, -3795221161.769263, -69425.137692),
        (1795908566.962, 6468537659.475676, -3795020811.489474, -69426.000327),
        (1795968374.68, 6469026890.697721, -3793477111.726416, -69426.551723),
        (1795969020.786, 6468642158.732418, -3793710600.811037, -69429.77041),
        (1795969654.306, 6468402038.765065, -3794081053.40731, -69430.249335),
        (1795978109.133, 6468566413.705564, -3793793249.900956, -69430.334794),
    ]

    def test_a_parked_ship_stays_put_over_a_day(self):
        # The long baseline pins the period: the 070 readings fit 8,928.06 s (2.48002 h),
        # so the round 2.48 h holds. The readings scatter up to ~1.5 s against
        # each other (more than the ~0.3 s clipboard clock), which is 1.1 km of
        # surface, hence 1.5 km. The likely cause is the PC clock: these stamps
        # are uncorrected, and the same PC was later measured drifting 0.02 s
        # to 3.0 s in two days; the clock-corrected sets below scatter ~0.1 s
        # and fit 8,928.00 s. The first two readings alone say 2.48023 h,
        # which the next morning's put 3.7 km out: don't refine the period
        # from one pair.
        local = [nav_core.global_to_local_km(self.c, f[1:], f[0]) for f in self.PARKED]
        for got in local[1:]:
            self.assertLess(math.dist(got, local[0]), 1.5, got)
        for wrong in (2.4798, 2.4802):
            c = dataclasses.replace(self.c, rotation_speed=wrong)
            far = [nav_core.global_to_local_km(c, f[1:], f[0]) for f in self.PARKED]
            self.assertGreater(math.dist(far[-1], far[0]), 3.0, wrong)

    # (unix time, x, y, z): a parked ship read from the cockpit after the PTU
    # patch to build 13350365 (shard ptu_use1b_13350365_010, 2026-12-03 23:23
    # to 2026-12-04 01:30 UTC, two sessions), all corrected for the PC clock.
    # The patch moved the player to the station, so this is a NEW spot, not the
    # PARKED one: it shows the planet's position, size and period survived the
    # patch, and says nothing about whether the rotation phase did. z holds to
    # 4.3 m and the distance from the spin axis to 0.08 m.
    AFTER_PATCH = [
        (1796340192.84, 6468672462.119615, -3795174290.4345, -45913.345375),
        (1796340416.76, 6468798161.658173, -3795269599.011747, -45914.591208),
        (1796347195.63, 6468464943.218703, -3793934613.189373, -45914.852113),
        (1796347805.211, 6468339992.367388, -3794342742.274381, -45917.68731),
    ]

    def test_the_record_still_fits_after_a_patch(self):
        local = []
        for t, *pos in self.AFTER_PATCH:
            self.assertEqual(nav_core.detect_container(NAV, pos).name, "Nyx1")
            # high ground: 3.7 km above the 1,000 km datum (the spots before
            # the patch run 0.0 to 1.0 km)
            r_km = math.dist(pos, self.c.pos) / 1000.0
            self.assertAlmostEqual(r_km, 1003.7, delta=0.1)
            local.append(nav_core.global_to_local_km(self.c, pos, t))
        # 2.1 h = 0.85 of a turn. Against the first reading the others land
        # 93 m, 2 m and 19 m away: with clock-corrected stamps the scatter is
        # ~0.1 s, not the ~1.5 s of the uncorrected PARKED set. The two-hour
        # pairs fit 8,928.00 and 8,928.03 s, so the round 2.48 h holds on this
        # build; 0.0002 h either way is 0.4 km out.
        for got in local[1:]:
            self.assertLess(math.dist(got, local[0]), 0.2, got)
        for wrong in (2.4798, 2.4802):
            c = dataclasses.replace(self.c, rotation_speed=wrong)
            far = [nav_core.global_to_local_km(c, f[1:], f[0]) for f in self.AFTER_PATCH]
            self.assertGreater(math.dist(far[-1], far[0]), 0.35, wrong)

    # (unix time, x, y, z): a parked ship read from the cockpit after the next
    # PTU patch, build 13359551 (shard ptu_use1b_13359551_010, 2026-12-05 01:33
    # and 14:51 UTC, two sessions), corrected for the PC clock. The reset moved
    # the ship again, so this is a third spot, in the northern hemisphere this
    # time. z holds to 0.5 m and the distance from the spin axis to 0.15 m. The
    # PC clock was 1.488 s slow for the first and 2.986 s slow for the second
    # (0.02 s two days before): uncorrected, the pair lands 2.1 km apart.
    AFTER_SECOND_PATCH = [
        (1796434433.912, 6468771270.27525, -3795252526.123496, 61152.595677),
        (1796482309.569, 6470337023.808481, -3794320698.701996, 61153.127459),
    ]

    def test_the_record_still_fits_after_a_second_patch(self):
        local = []
        for t, *pos in self.AFTER_SECOND_PATCH:
            self.assertEqual(nav_core.detect_container(NAV, pos).name, "Nyx1")
            # 5.2 km above the 1,000 km datum, the tallest spot measured
            r_km = math.dist(pos, self.c.pos) / 1000.0
            self.assertAlmostEqual(r_km, 1005.15, delta=0.1)
            local.append(nav_core.global_to_local_km(self.c, pos, t))
        # 13.3 h = 5.36 turns, and the two readings land 34 m apart. The pair
        # fits 8,927.99 s, so the round 2.48 h holds on this build too, now
        # over the longest clock-corrected span: 0.00005 h either way is
        # 0.65 km out.
        self.assertLess(math.dist(local[1], local[0]), 0.2)
        for wrong in (2.47995, 2.48005):
            c = dataclasses.replace(self.c, rotation_speed=wrong)
            far = [nav_core.global_to_local_km(c, f[1:], f[0]) for f in self.AFTER_SECOND_PATCH]
            self.assertGreater(math.dist(far[1], far[0]), 0.5, wrong)

    # (unix time, x, y, z): the anchor for the question the sets above left
    # open, whether the rotation PHASE survives a patch. Every parked-ship set so far sits at a
    # spot the next reset took away. This one can be found again: Covalex Main
    # Site J6IT41 (as Game.log spells it; location_ht_a_logistics_xl_hub_002),
    # build 13359551, 2026-12-05 15:19 UTC, clock-corrected. First the ship on
    # the site, then on foot wedged into the front left corner of the guild
    # hall's side entrance. After a patch, stand in that corner and compare:
    # z (662,040.8 m) and the distance from the spin axis (749.530 km) do not
    # depend on time, so they say whether it is the same corner; the body-local
    # point then says whether the phase moved. At 41.45 N the ground moves
    # 0.53 km/s, so one reading is good to ~50 m against a 4,710 km circle.
    ANCHOR_SHIP = (1796483948.275, 6468922770.568325, -3793802246.122333, 662015.151545)
    ANCHOR_FOOT = (1796484039.871, 6468883512.445232, -3793830384.288086, 662040.844492)

    def test_the_phase_anchor_is_one_place_on_the_ground(self):
        local = []
        for t, *pos in (self.ANCHOR_SHIP, self.ANCHOR_FOOT):
            self.assertEqual(nav_core.detect_container(NAV, pos).name, "Nyx1")
            r_km = math.dist(pos, self.c.pos) / 1000.0
            self.assertAlmostEqual(r_km, 1000.05, delta=0.05)     # low ground
            local.append(nav_core.global_to_local_km(self.c, pos, t))
        # 92 s apart the two fixes are 48 km apart in the system frame and
        # 39 m apart on the ground: pad to doorway.
        self.assertLess(math.dist(local[1], local[0]), 0.1)
        span_km = math.dist(self.ANCHOR_SHIP[1:], self.ANCHOR_FOOT[1:]) / 1000.0
        self.assertGreater(span_km, 40)
        for got, want in zip(local[1], (736.015, -141.693, 662.041)):
            self.assertAlmostEqual(got, want, delta=0.01)

    # Planet-local metres of the same site in the game's own files: nyx1.socpak
    # from the 5.0 PTU Data.p4k (build 13371922), the location's pos composed
    # down sector > cluster > location ("Eastern Expanse" > "Winter Junction" >
    # "Covalex Main Site J6IT41"). This is the site's origin, not the corner.
    COVALEX_SITE_GAME_M = (736003.3402259353, -141744.75652262787, 662039.980449011)

    def test_body_local_is_the_games_surface_frame(self):
        # The record's rotation offset is what makes these agree. With the old
        # zero the anchor sat 1,281 km (117.38 degrees of longitude) from the
        # site; with it the ship on the site is 72 m from the origin and the
        # corner 53 m, on a hub hundreds of metres across. A re-sync or edit
        # that drops the offset fails here.
        self.assertAlmostEqual(self.c.rotation_adjustment, 117.37874734, places=6)
        site_km = [v / 1000.0 for v in self.COVALEX_SITE_GAME_M]
        for t, *pos in (self.ANCHOR_SHIP, self.ANCHOR_FOOT, self.ANCHOR_FOOT_AFTER_WIPE):
            got = nav_core.global_to_local_km(self.c, pos, t)
            self.assertLess(math.dist(got, site_km), 0.1, got)
        zero = dataclasses.replace(self.c, rotation_adjustment=0.0)
        old = nav_core.global_to_local_km(zero, self.ANCHOR_FOOT[1:], self.ANCHOR_FOOT[0])
        self.assertGreater(math.dist(old, site_km), 1000)

    # (unix time, x, y, z): the same corner, stood in again after the patch to
    # build 13371922, which wiped (shard ptu_use1b_13371922_020, 2026-12-08
    # 03:01 UTC, clock-corrected, PC clock 0.011 s off). z differs from
    # ANCHOR_FOOT by 1.8 mm and the distance from the spin axis by 15 mm, so it
    # is the same corner.
    ANCHOR_FOOT_AFTER_WIPE = (1796698906.231, 6468681080.269045, -3794066794.510149, 662040.842739)

    def test_the_rotation_phase_survives_a_patch_and_wipe(self):
        before, after = self.ANCHOR_FOOT, self.ANCHOR_FOOT_AFTER_WIPE
        self.assertEqual(nav_core.detect_container(NAV, after[1:]).name, "Nyx1")
        self.assertAlmostEqual(after[3], before[3], delta=0.01)
        axis = [math.hypot(f[1] - self.c.pos[0], f[2] - self.c.pos[1]) for f in (before, after)]
        self.assertAlmostEqual(axis[1], axis[0], delta=0.05)
        # 59.7 h = 24.07 turns across a new build and a wipe, and the two
        # readings land 1.5 m apart on the ground: the phase carried over, so a
        # body-local point saved on one build is still that place on the next.
        # (1.5 m is 3 ms of rotation, better than the stamps; ~50 m would have
        # been as good an answer.) The pair fits 8,928.0001 s, the tightest
        # period check so far: 0.00001 h either way is 0.46 km out.
        local = [nav_core.global_to_local_km(self.c, f[1:], f[0]) for f in (before, after)]
        self.assertLess(math.dist(local[1], local[0]), 0.1)
        for wrong in (2.47999, 2.48001):
            c = dataclasses.replace(self.c, rotation_speed=wrong)
            far = [nav_core.global_to_local_km(c, f[1:], f[0]) for f in (before, after)]
            self.assertGreater(math.dist(far[1], far[0]), 0.3, wrong)


class SessionSplitFixedTests(unittest.TestCase):
    """A leader types what someone gets; everyone else shares the rest
    (user's call 2026-12-05)."""

    def _split(self, fixed):
        crews = {1: ["a", "b", "c"]}
        sale = {"id": 1, "kind": "income", "amount": 10_000, "holder": "a", "covers": {1: 1}}
        return nav_core.session_split(crews, [sale], fixed)

    def test_typed_amount_and_the_rest_shared(self):
        out = self._split({"b": 5_000})
        rows = out["rows"]
        self.assertEqual({p: r["share"] for p, r in rows.items()}, {"a": 2_500, "b": 5_000, "c": 2_500})
        self.assertTrue(rows["b"]["fixed"]); self.assertFalse(rows["a"]["fixed"])
        self.assertEqual(sum(r["balance"] for r in rows.values()), 0)
        self.assertFalse(out["fixed_ignored"])

    def test_someone_with_no_share_can_be_paid(self):
        rows = self._split({"d": 1_000})["rows"]
        self.assertEqual(rows["d"]["share"], 1_000)
        self.assertEqual(rows["a"]["share"] + rows["b"]["share"] + rows["c"]["share"], 9_000)

    def test_zero_takes_someone_off(self):
        rows = self._split({"c": 0})["rows"]
        self.assertEqual({p: r["share"] for p, r in rows.items()}, {"a": 5_000, "b": 5_000, "c": 0})

    def test_amounts_that_dont_fit_fall_back_to_the_split(self):
        for fixed in ({"a": 11_000}, {"a": 3_000, "b": 3_000, "c": 3_000}):
            out = self._split(fixed)
            self.assertTrue(out["fixed_ignored"])
            self.assertEqual(out["rows"]["a"]["share"], 3_334)
        # Everyone typed AND it adds up exactly: fine.
        out = self._split({"a": 4_000, "b": 3_000, "c": 3_000})
        self.assertFalse(out["fixed_ignored"])
        self.assertEqual(out["rows"]["a"]["share"], 4_000)


class SuiteEntryPointTests(unittest.TestCase):
    """CI runs each suite as a script, and unittest.main() exits the process, so
    any test class below it never runs. By 2026-12-25 that had silently dropped
    tests from all three suites while pytest still ran them."""

    def test_main_guard_is_the_last_statement(self):
        import ast
        root = Path(__file__).resolve().parent.parent
        for rel in ("server/test_nav_core.py", "server/test_app.py", "watcher/test_parse.py"):
            with self.subTest(rel):
                body = ast.parse((root / rel).read_text(encoding="utf-8")).body
                guards = [n for n in body if isinstance(n, ast.If)
                          and ast.unparse(n.test) == "__name__ == '__main__'"]
                self.assertEqual(len(guards), 1)
                self.assertIs(body[-1], guards[0], "move new tests above the __main__ guard")


if __name__ == "__main__":
    unittest.main(verbosity=1)
