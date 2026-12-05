# SPDX-License-Identifier: GPL-2.0-or-later
"""BlenderViz traffic: roads, cars and traffic lights.
  blender -b --factory-startup --python tests/python/bl_traffic.py
"""
import math
import sys
import unittest

import bpy
import viz_traffic as TR


def straight_road(length=220.0, lanes=2, flow=14.0, crossing=110.0, frames=900, one_way=False):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.fps = 30
    sc.frame_start, sc.frame_end = 1, frames
    cd = bpy.data.curves.new("street", 'CURVE'); cd.dimensions = '3D'
    sp = cd.splines.new('POLY'); sp.points.add(1)
    sp.points[0].co = (0, 0, 0, 1); sp.points[1].co = (length, 0, 0, 1)
    curve = bpy.data.objects.new("Street", cd); sc.collection.objects.link(curve)
    r = curve.traffic_road
    TR._BUSY = True
    r.enabled = True
    r.lanes, r.flow, r.one_way = lanes, flow, one_way
    if crossing is not None:
        cr = r.crossings.add(); cr.s = crossing; cr.green = 15.0; cr.walk = 8.0
    TR._BUSY = False
    TR.rebuild(curve)
    return curve


class RoadTest(unittest.TestCase):
    def test_road(self):
        curve = straight_road(frames=700, flow=4.0)
        road = next(o for o in bpy.data.objects if o.get("traffic_kind") == "Road")
        ys = [v.co.y for v in road.data.vertices]
        self.assertAlmostEqual(max(ys) - min(ys), 2 * (2 * 3.25 + 2.5), delta=0.01)
        zs = [v.co.z for v in road.data.vertices]
        self.assertAlmostEqual(max(zs), 0.12, delta=0.01)
        mats = {p.material_index for p in road.data.polygons}
        self.assertEqual(mats, {0, 1, 2, 3})
        sig = next(o for o in bpy.data.objects if o.get("traffic_kind") == "Signals")
        self.assertFalse(sig.hide_render)
        self.assertGreater(len(sig.data.polygons), 40)
        # light cycle: green, amber, red; walkers green only while cars have red
        cr = curve.traffic_road.crossings[0]
        seen = set()
        for i in range(0, 800):
            car, walk = TR.signal_state(cr, i * 0.1)
            seen.add(car)
            if walk == "G":
                self.assertEqual(car, "R")
        self.assertEqual(seen, {"G", "A", "R"})
        sc = bpy.context.scene
        for f, want in ((10, 1.0), (int(30 * 20) + 1, 0.0)):
            sc.frame_set(f)
            self.assertEqual(sig["g"], want)


class CarsTest(unittest.TestCase):
    def test_cars(self):
        curve = straight_road()
        cars = TR.LAST[curve.name]
        print("TRAFFIC cars", len(cars))
        self.assertGreater(len(cars), 15)
        cr = curve.traffic_road.crossings[0]
        fps = 30.0
        byf = {}
        for c in cars:
            prev = None
            for fr in c.frames:
                byf.setdefault(fr[0], []).append((c, fr))
                if prev is not None:
                    self.assertLess(math.hypot(fr[1] - prev[1], fr[2] - prev[2]), 0.8, "car %d jumps" % c.id)
                    v = math.hypot(fr[1] - prev[1], fr[2] - prev[2]) * fps
                    if v < 0.05:
                        self.assertEqual(fr[5], 1.0, "car %d stands without brake lights" % c.id)
                prev = fr
        # nobody drives into the car ahead
        worst = 1e9
        for f, lst in byf.items():
            for i, (a, fa) in enumerate(lst):
                for b, fb in lst[i + 1:]:
                    if abs(fa[2] - fb[2]) < 1.6:
                        g = abs(fa[1] - fb[1]) - (a.L + b.L) / 2
                        worst = min(worst, g)
                        self.assertGreater(g, 0.3, "cars %d and %d touch at frame %d" % (a.id, b.id, f))
        print("TRAFFIC closest gap %.2f m" % worst)
        # at red the zebra stays clear, and cars wait at the stop line with brake lights on
        red_for = 0.0
        waiting = 0
        for f in sorted(byf):
            car, _ = TR.signal_state(cr, (f - 1) / fps)
            red_for = red_for + 1 / fps if car == "R" else 0.0
            if red_for < 4.0:
                continue
            for c, fr in byf[f]:
                lo, hi = fr[1] - c.L / 2, fr[1] + c.L / 2
                self.assertFalse(hi > cr.s - TR.ZEBRA / 2 and lo < cr.s + TR.ZEBRA / 2,
                                 "car %d on the zebra at red, frame %d" % (c.id, f))
                if fr[5] == 1.0 and abs(fr[1] - cr.s) < 12:
                    waiting += 1
        print("TRAFFIC waiting car-frames", waiting)
        self.assertGreater(waiting, 30)
        # overtaking: indicators flash before and while a car changes lanes
        flashes = sum(1 for c in cars for a, b in zip(c.frames, c.frames[1:]) if b[6] + b[7] > 0 and a[6] + a[7] == 0)
        print("TRAFFIC indicator flashes", flashes)
        self.assertGreater(flashes, 3)
        # objects: keyed and lit
        sc = bpy.context.scene
        obs = [o for o in bpy.data.objects if o.get("traffic_kind") == "Car"]
        self.assertEqual(len(obs), len(cars))
        sc.frame_set(450)
        self.assertTrue(any(o["brake"] == 1.0 for o in obs if not o.hide_render))

    def test_one_way_and_curved(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        sc.render.fps = 30; sc.frame_start, sc.frame_end = 1, 300
        bpy.ops.curve.primitive_bezier_circle_add(radius=40.0)
        curve = bpy.context.active_object
        r = curve.traffic_road
        TR._BUSY = True
        r.enabled = True; r.lanes = 2; r.one_way = True; r.flow = 10
        TR._BUSY = False
        TR.rebuild(curve)
        cars = TR.LAST[curve.name]
        self.assertGreater(len(cars), 5)
        for c in cars:
            for fr in c.frames:
                rad = math.hypot(fr[1], fr[2])
                self.assertLess(abs(rad - 40.0), 3.25 + 0.2)


if __name__ == "__main__":
    sys.argv = [sys.argv[0]] + (sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    r = unittest.main(exit=False).result
    print("TRAFFIC_TESTS", "OK" if r.wasSuccessful() else "FAILED", len(r.failures), len(r.errors), len(r.skipped))
