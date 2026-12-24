# SPDX-License-Identifier: GPL-2.0-or-later
"""BlenderViz traffic: roads, cars and traffic lights.
  blender -b --factory-startup --python tests/python/bl_traffic.py
"""
import math
import os
import sys
import unittest

import bpy
import viz_traffic as TR
from mathutils import Vector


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
        cars = TR.LAST["cars"]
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
        sc.frame_set(600)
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
        cars = TR.LAST["cars"]
        self.assertGreater(len(cars), 5)
        for c in cars:
            for fr in c.frames:
                rad = math.hypot(fr[1], fr[2])
                self.assertLess(abs(rad - 40.0), 3.25 + 0.2)


def overlap(a, fa, b, fb, margin=0.15):
    """Do two cars (as boxes in plan) overlap?"""
    if getattr(a, "tram_of", None) is not None and getattr(a, "tram_of", None) == getattr(b, "tram_of", None):
        return False                     # sections of one tram (joined by bellows)
    def axes(f):
        c, s_ = math.cos(f[4]), math.sin(f[4])
        return (c, s_), (-s_, c)
    def corners(car, f):
        (ux, uy), (vx, vy) = axes(f)
        hl, hw = car.L / 2 - margin, car.W / 2 - margin
        return [(f[1] + ux * x + vx * y, f[2] + uy * x + vy * y) for x in (-hl, hl) for y in (-hw, hw)]
    ca, cb = corners(a, fa), corners(b, fb)
    for ax in axes(fa) + axes(fb):
        pa = [x * ax[0] + y * ax[1] for x, y in ca]
        pb = [x * ax[0] + y * ax[1] for x, y in cb]
        if max(pa) < min(pb) or max(pb) < min(pa):
            return False
    return True


def cross_roads(signals=True, tee=False, frames=1800, lanes=1, flow=10.0, ring=0.0):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.fps = 30
    sc.frame_start, sc.frame_end = 1, frames
    TR._BUSY = True
    for name, a, b in (("A", (-100, 0), (100, 0)), ("B", (0, -100), (0, 0 if tee else 100))):
        cd = bpy.data.curves.new(name, 'CURVE'); cd.dimensions = '3D'
        sp = cd.splines.new('POLY'); sp.points.add(1)
        sp.points[0].co = (a[0], a[1], 0, 1); sp.points[1].co = (b[0], b[1], 0, 1)
        ob = bpy.data.objects.new(name, cd); sc.collection.objects.link(ob)
        r = ob.traffic_road
        r.enabled = True; r.lanes = lanes; r.flow = flow
    TR._BUSY = False
    from mathutils import Vector
    j = TR.add_junction(bpy.context, Vector((1.0, 1.0, 0.0)))
    if not signals:
        j.traffic_junction.signals = False       # rebuilds
    if ring:
        TR._BUSY = True
        j.traffic_junction.radius = ring
        TR._BUSY = False
        j.traffic_junction.kind = 'ROUNDABOUT'   # rebuilds
    return j


def expand_trams(cars):
    """The built-in trams as their sections (each a short body bending at the joints), for touch checks."""
    from types import SimpleNamespace
    out = []
    layout = TR.tram_layout(bpy.context.scene)
    for c in cars:
        if c.kind != "tram" or layout is None:
            out.append(c)
            continue
        secs = layout[0]
        for i, ((cx, sl), fr) in enumerate(zip(secs, TR.tram_section_frames(c.frames, secs))):
            out.append(SimpleNamespace(id=c.id * 100 + i, kind="tram", L=sl, W=c.W, frames=fr, tram_of=c.id))
    return out


class JunctionTest(unittest.TestCase):
    def check(self, cars, tracks, name):
        cars = expand_trams(cars)
        byf = {}
        for c in cars:
            for fr in c.frames:
                if fr[0] % 3 == 0:
                    byf.setdefault(fr[0], []).append((c, fr))
        for f, lst in byf.items():
            for i, (a, fa) in enumerate(lst):
                for b, fb in lst[i + 1:]:
                    near = max(6.0, (a.L + b.L) / 2 + 1.0)
                    if abs(fa[1] - fb[1]) < near and abs(fa[2] - fb[2]) < near:
                        def what(fr):
                            tr = tracks[fr[8]]
                            return "%s %s arm %s s?" % (tr.kind, tr.turn or tr.k, tr.arm_in)
                        self.assertFalse(overlap(a, fa, b, fb), "%s: cars %d and %d touch at frame %d (%.1f %.1f): %s / %s"
                                         % (name, a.id, b.id, f, fa[1], fa[2], what(fa), what(fb)))
        turns = {}
        for c in cars:
            seen = {fr[8] for fr in c.frames}
            for tid in seen:
                tr = tracks[tid]
                if tr.kind == "turn":
                    turns[tr.turn] = turns.get(tr.turn, 0) + 1
                    # signalling before and while turning left or right
                    if tr.turn in "LR":
                        idx = 6 if tr.turn == "L" else 7
                        before = [fr for fr in c.frames if fr[8] == tr.src.id][-30:]
                        if len(before) >= 30:
                            self.assertTrue(any(fr[idx] for fr in before), "%s: car %d turns without signalling"
                                            % (name, c.id))
        print("TRAFFIC %s turns %s, cars %d" % (name, turns, len(cars)))
        return turns

    def test_crossroads(self):
        j = cross_roads(frames=3600)
        road = bpy.data.objects["A Road"]
        R = TR.LAST["juncs"][0].R
        self.assertEqual(len(TR.LAST["juncs"][0].arms), 4)
        self.assertFalse(any(abs(v.co.x) < R - 0.1 for v in road.data.vertices))
        self.assertIsNotNone(bpy.data.objects.get("Junction Surface"))
        sig = [o for o in bpy.data.objects if o.get("traffic_kind") == "Signals"]
        self.assertEqual(len(sig), 4)
        for o in sig:     # every arm shows the turn arrow at some point of the cycle, never with its own green
            act = o.animation_data.action
            ar, g = (act.fcurve_ensure_for_datablock(o, '["%s"]' % k) for k in ("ar", "g"))
            on = [k.co.x for k in ar.keyframe_points if k.co.y > 0.5]
            self.assertTrue(on, "%s has no arrow phase" % o.name)
            for x in on:
                self.assertLess(g.evaluate(x + 0.5), 0.5)
        turns = self.check(TR.LAST["cars"], TR.LAST["tracks"], "crossroads")
        for k in "LRS":
            self.assertGreater(turns.get(k, 0), 1)

    def test_tee_without_lights(self):
        cross_roads(signals=False, tee=True)
        self.assertEqual(len(TR.LAST["juncs"][0].arms), 3)
        turns = self.check(TR.LAST["cars"], TR.LAST["tracks"], "tee")
        self.assertGreater(turns.get("L", 0), 2)
        self.assertGreater(turns.get("R", 0), 2)
        out = sum(1 for c in TR.LAST["cars"] if c.frames[-1][0] < bpy.context.scene.frame_end)
        print("TRAFFIC tee: %d cars drove through and away" % out)
        self.assertGreater(out, 12)

    def test_roundabout(self):
        cross_roads(frames=3000, ring=14.0)
        J = TR.LAST["juncs"][0]
        self.assertTrue(J.ring)
        self.assertFalse(J.signals)
        self.assertFalse([o for o in bpy.data.objects if o.get("traffic_kind") == "Signals"])
        self.assertIsNotNone(bpy.data.objects.get("Junction Surface"))
        turns = self.check(TR.LAST["cars"], TR.LAST["tracks"], "roundabout")
        for k in "LRS":
            self.assertGreater(turns.get(k, 0), 2)
        # everyone on a path through goes round the island the right way, never inside it
        tracks = TR.LAST["tracks"]
        for c in TR.LAST["cars"]:
            for a, b in zip(c.frames, c.frames[1:]):
                if tracks[b[8]].kind == "turn" and tracks[b[8]].ring_in is not None:
                    r = math.hypot(b[1] - J.at.x, b[2] - J.at.y)
                    self.assertGreater(r, J.Ri + 0.5, "car %d inside the island at frame %d" % (c.id, b[0]))
                    cross = (a[1] - J.at.x) * (b[2] - J.at.y) - (a[2] - J.at.y) * (b[1] - J.at.x)
                    self.assertGreaterEqual(cross * J.dir, -1e-3, "car %d goes round the wrong way" % c.id)
        out = sum(1 for c in TR.LAST["cars"] if c.frames[-1][0] < bpy.context.scene.frame_end)
        print("TRAFFIC roundabout: %d cars drove through and away" % out)
        self.assertGreater(out, 20)

    def test_roundabout_compact(self):
        cross_roads(frames=2400, tee=True, ring=9.0)
        self.assertEqual(len(TR.LAST["juncs"][0].arms), 3)
        turns = self.check(TR.LAST["cars"], TR.LAST["tracks"], "compact roundabout")
        self.assertGreater(turns.get("L", 0), 2)
        self.assertGreater(turns.get("R", 0), 2)

    def bikes(self, kind, signals, ring=0.0, tee=False, band=False):
        j = cross_roads(signals=signals, frames=2400, ring=ring, tee=tee)
        TR._BUSY = True
        if band:
            j.traffic_junction.ring_bikes = 'LANE'
        for n in ("A", "B"):
            r = bpy.data.objects[n].traffic_road
            r.bike, r.bikes = kind, 4.0
        TR._BUSY = False
        TR.rebuild_all(bpy.context.scene)
        cars, tracks = TR.LAST["cars"], TR.LAST["tracks"]
        name = "%s bikes%s" % (kind.lower(), " ring" if ring else (" lights" if signals else ""))
        self.check(cars, tracks, name)
        bikes = [c for c in cars if c.kind == "bike"]
        self.assertGreater(len(bikes), 10)
        for c in bikes:                              # bikes keep to their own lanes and paths
            for fr in c.frames[::15]:
                self.assertTrue(tracks[fr[8]].bike, "bike %d off its lane at frame %d" % (c.id, fr[0]))
        for c in cars:
            if c.kind != "bike":
                self.assertFalse(any(tracks[fr[8]].bike for fr in c.frames[::15]), "car %d on a cycle lane" % c.id)
        turns = {}
        for c in bikes:
            for tid in {fr[8] for fr in c.frames}:
                if tracks[tid].kind == "turn":
                    turns[tracks[tid].turn] = turns.get(tracks[tid].turn, 0) + 1
        print("TRAFFIC %s: %d bikes, turns %s" % (name, len(bikes), turns))
        return turns

    def test_cycle_lanes(self):
        turns = self.bikes('LANE', True)
        self.assertGreater(turns.get("S", 0), 3)
        self.assertGreater(turns.get("R", 0), 3)
        r = bpy.data.objects["A"].traffic_road
        self.assertAlmostEqual(TR.half_width(r), TR.car_half(r) + r.bike_width)

    def test_red_bike_crossings(self):
        for tee, ways in ((False, 4), (True, 1)):
            j = cross_roads(signals=True, frames=60, tee=tee)
            TR._BUSY = True
            for n in ("A", "B"):
                r = bpy.data.objects[n].traffic_road
                r.bike, r.bikes = 'LANE', 4.0
            TR._BUSY = False
            TR.rebuild_all(bpy.context.scene)
            name = j.name + " Bike Crossings"
            self.assertIsNone(bpy.data.objects.get(name))        # off as it comes
            j.traffic_junction.bike_cross = True
            TR.rebuild_all(bpy.context.scene)
            me = bpy.data.objects[name].data
            straight = [t for t in TR.LAST["tracks"] if t.kind == "turn" and t.bike and t.turn == 'S']
            self.assertGreaterEqual(len(straight), ways)
            red = sum(p.area for p in me.polygons if me.materials[p.material_index].name == "Traffic Cycle Lane")
            w = bpy.data.objects["A"].traffic_road.bike_width
            self.assertAlmostEqual(red, sum(t.length for t in straight) * w, delta=0.03 * red)
            self.assertGreater(sum(1 for p in me.polygons if p.material_index == 1), 8 * ways)
            self.assertTrue(all(p.normal.z > 0.99 for p in me.polygons))
            j.traffic_junction.bike_cross = False
            TR.rebuild_all(bpy.context.scene)
            self.assertIsNone(bpy.data.objects.get(name))        # and gone again when switched off

    def test_cycle_paths(self):
        self.bikes('PATH', False)
        self.bikes('PATH', False, tee=True)

    def test_cycle_lanes_roundabout(self):
        self.bikes('LANE', False, ring=14.0)

    def test_cycle_lane_round_the_ring(self):
        turns = self.bikes('LANE', False, ring=14.0, band=True)
        tracks = TR.LAST["tracks"]
        band = [t for t in tracks if t.kind == "turn" and t.band]
        self.assertTrue(band)
        used = sum(1 for c in TR.LAST["cars"] if c.kind == "bike"
                   and any(tracks[f[8]].band for f in c.frames))
        self.assertGreater(used, 5)
        # cars coming in and going out give way to the bikes on it
        self.assertTrue(any(t.bike_conf for t in tracks if t.kind == "turn" and not t.bike and t.junction is band[0].junction))
        # the red lane round the ring: more cycle lane paint on the roundabout than without it
        surf = next(o for o in bpy.data.objects if o.name.endswith(" Surface") and o.data.polygons
                    and any(m and m.name == "Traffic Cycle Lane" for m in o.data.materials))
        red = sum(1 for p in surf.data.polygons if surf.data.materials[p.material_index].name == "Traffic Cycle Lane")
        self.assertGreater(red, 100)

    def buses(self, signals, lanes):
        cross_roads(signals=signals, frames=3600, lanes=lanes)
        TR._BUSY = True
        r = bpy.data.objects["A"].traffic_road
        r.bus = True
        r.buses = 20.0
        for s in (40.0, 160.0):
            r.bus_stops.add().s = s
        TR._BUSY = False
        TR.rebuild_all(bpy.context.scene)
        cars, tracks = TR.LAST["cars"], TR.LAST["tracks"]
        self.check(cars, tracks, "buses")
        buses = [c for c in cars if c.kind == "bus"]
        self.assertGreater(len(buses), 0)
        stood = 0
        for c in buses:
            still = 0
            for fa, fb in zip(c.frames, c.frames[1:]):
                still = still + 1 if math.dist(fa[1:3], fb[1:3]) < 0.002 else 0
                if still == 30 * 15:
                    stood += 1          # stood at least 15 s: at a stop (a red light is shorter)
            self.assertFalse({tracks[f[8]].turn for f in c.frames if tracks[f[8]].kind == "turn"} - {"S"})
            self.assertEqual(len({tracks[f[8]].k for f in c.frames if tracks[f[8]].kind == "lane"}), 1)  # no lane changes
        self.assertGreater(stood, 0)
        self.assertTrue(any(o.name.endswith("Bus Stops") for o in bpy.data.objects))

    def trams(self, signals=True, lanes=1, ring=0.0, place='MIDDLE', way='ACROSS'):
        j = cross_roads(signals=signals, frames=3600, lanes=lanes, ring=ring)
        TR._BUSY = True
        r = bpy.data.objects["A"].traffic_road
        r.tram = True
        r.trams = 40.0
        r.tram_place = place
        for s in (40.0, 160.0):
            r.tram_stops.add().s = s
        j.traffic_junction.tram_way = way
        TR._BUSY = False
        TR.rebuild_all(bpy.context.scene)
        cars, tracks = TR.LAST["cars"], TR.LAST["tracks"]
        name = "trams %s %s %s" % (place, way, "ring" if ring else "lights" if signals else "give way")
        self.check(cars, tracks, name)
        trams = [c for c in cars if c.kind == "tram"]
        self.assertGreater(len(trams), 0)
        stood, crossed = 0, 0
        for c in trams:
            still = 0
            for fa, fb in zip(c.frames, c.frames[1:]):
                still = still + 1 if math.dist(fa[1:3], fb[1:3]) < 0.002 else 0
                if still == 30 * 15:
                    stood += 1
            turns = {tracks[f[8]].turn for f in c.frames if tracks[f[8]].kind == "turn"}
            self.assertFalse(turns - {"S"})
            crossed += bool(turns)
        self.assertGreater(stood, 0, name)
        self.assertGreater(crossed, 0, name)
        rails = bpy.data.objects.get("A Tram Rails")
        self.assertTrue(rails is not None and len(rails.data.polygons) > 100)
        wires = bpy.data.objects.get("A Tram Wires")
        self.assertTrue(wires is not None and len(wires.data.polygons) > 100)
        top = max(v.co.z for v in wires.data.vertices)
        self.assertLess(top, 7.0)
        print("TRAFFIC %s: %d trams, %d crossed, %d cars" % (name, len(trams), crossed, len(cars) - len(trams)))
        return r

    def test_trams(self):
        r = self.trams()
        if r.tram_place == 'MIDDLE':
            # the car lanes moved out past the tram bed and its platforms
            self.assertAlmostEqual(TR.car_half(r), TR.TRAM_BED + r.tram_platform + r.lane_width)
            # a zebra out to the platforms just past each stop's
            zs = TR.platform_zebras(r)
            self.assertEqual(len(zs), len(r.tram_stops))
            self.assertTrue(all(any(abs(cr.s - z) < 0.01 for cr in TR.road_crossings(r)) for z in zs))
        self.trams(signals=False)
        self.trams(lanes=2)
        self.trams(place='KERB')
        r = bpy.data.objects["A"].traffic_road
        r.tram_wires = False
        self.assertIsNone(bpy.data.objects.get("A Tram Wires"))

    def test_trams_roundabout(self):
        self.trams(ring=14.0)
        # warning lights on the island where the trams cross the ring, flashing while one comes
        lights = [o for o in bpy.data.objects if o.name.endswith("Tram Lights")]
        self.assertEqual(len(lights), 2)
        sc = bpy.context.scene
        on = 0
        for f in range(sc.frame_start, sc.frame_end, 5):
            sc.frame_set(f)
            on += any(o["r"] > 0.5 or o["pr"] > 0.5 for o in lights)
        self.assertGreater(on, 10)
        self.trams(ring=14.0, way='ROUND')
        self.assertFalse([o for o in bpy.data.objects if o.name.endswith("Tram Lights")])

    def test_buses(self):
        self.buses(True, 1)
        self.buses(False, 1)
        self.buses(True, 2)

    def test_two_lanes(self):
        cross_roads(lanes=2, flow=14.0, frames=3000)
        turns = self.check(TR.LAST["cars"], TR.LAST["tracks"], "two lanes")
        self.assertGreater(turns.get("L", 0), 2)


class PeopleTest(unittest.TestCase):
    def people_scene(self):
        """An empty scene with one test person (walking and waiting); skips without the people files."""
        import os
        sys.path.insert(0, os.path.dirname(__file__))
        import bl_people as T
        if not T.HAVE:
            self.skipTest("Anima files not installed")
        import viz_people_browser as B
        import viz_people_library as L
        import viz_people_paths as PP
        import viz_people_places as PL
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        sc.render.fps = 30
        sc.frame_start, sc.frame_end = 1, 1800
        entry = {"id": "traffic_test_man", "key": "cman_traffic", "kind": "rigged", "format": "y", "source": "Test",
                 "root": os.path.dirname(T.MODEL), "folder": os.path.dirname(T.MODEL), "files": {"render": T.MODEL}}
        walk = {"id": "clip:test_walk", "name": "Walk_Default", "kind": "anima",
                "path": os.path.join(T.CLIPS, "Walk_Default.y"), "group": "Anima"}
        wait = {"id": "clip:test_wait", "name": "Waiting idle_Male", "kind": "anima",
                "path": os.path.join(T.CLIPS, "emo0002-Waiting idle_Male.y"), "group": "Anima"}
        B.convert(bpy.context, entry)
        os.remove(os.path.join(L.library_dir(), entry["id"] + ".blend"))
        PP.make_walker(bpy.context, entry, walk)
        PL.make_actor(bpy.context, entry, wait, "STAND", frames=40, step=3)
        types = TR.ped_types()
        self.assertEqual(len(types), 1)
        self.assertIsNotNone(types[0]["idle"])
        return sc

    def test_people(self):
        sc = self.people_scene()
        # a street with a crossing with lights and a zebra without
        cd = bpy.data.curves.new("street", 'CURVE'); cd.dimensions = '3D'
        sp = cd.splines.new('POLY'); sp.points.add(1)
        sp.points[0].co = (0, 0, 0, 1); sp.points[1].co = (200, 0, 0, 1)
        curve = bpy.data.objects.new("Street", cd); sc.collection.objects.link(curve)
        r = curve.traffic_road
        TR._BUSY = True
        r.enabled = True; r.lanes = 1; r.flow = 10; r.people = 10; r.cross = 0.8
        c1 = r.crossings.add(); c1.s = 60.0; c1.green = 15.0; c1.walk = 8.0
        c2 = r.crossings.add(); c2.s = 140.0; c2.signals = False
        TR._BUSY = False
        TR.rebuild_all(sc)
        peds, cars = TR.LAST["peds"], TR.LAST["cars"]
        print("TRAFFIC people", len(peds))
        self.assertGreater(len(peds), 20)
        half = 3.25
        crossed = waited = 0
        byf = {}
        for p in peds:
            ys = [f[2] for f in p.frames]
            if min(ys) < -half and max(ys) > half:
                crossed += 1
            if any(f[5] == 1 for f in p.frames):
                waited += 1
            for f in p.frames:
                byf.setdefault(f[0], []).append(f)
        print("TRAFFIC people crossing %d, waiting %d" % (crossed, waited))
        self.assertGreater(crossed, 8)
        self.assertGreater(waited, 3)
        cars_at = {}
        for c in cars:
            for f in c.frames:
                cars_at.setdefault(f[0], []).append((c, f))
        on_road_green = hits = 0
        for fr, lst in byf.items():
            car_st, walk_st = TR.signal_state(c1, (fr - 1) / 30.0)
            for f in lst:
                if abs(f[2]) < half - 0.2 and f[3] < 0.05:           # on the road
                    if abs(f[1] - 60.0) < 3 and car_st == "G":
                        on_road_green += 1
                    for c, cf in cars_at.get(fr, ()):
                        if abs(cf[1] - f[1]) < c.L / 2 + 0.3 and abs(cf[2] - f[2]) < c.W / 2 + 0.3:
                            hits += 1
                            if hits < 6:
                                print("TRAFFIC HIT frame %d person %.1f %.1f car %d at %.1f %.1f brake %d light %s" % (
                                    fr, f[1], f[2], c.id, cf[1], cf[2], cf[5], car_st))
        print("TRAFFIC people on the road at car green: %d frames, touched by cars: %d" % (on_road_green, hits))
        self.assertEqual(on_road_green, 0)
        self.assertEqual(hits, 0)
        # people do not walk through each other on the pavements
        close = total = 0
        kinds = {}
        for fr, lst in byf.items():
            walking = [f for f in lst if f[3] > 0.05]
            total += len(walking)
            for i, f in enumerate(walking):
                for g in walking[i + 1:]:
                    if (f[1] - g[1]) ** 2 + (f[2] - g[2]) ** 2 < 0.4 ** 2:
                        close += 1
                        k = tuple(sorted(((f[7], f[5]), (g[7], g[5]))))
                        kinds[k] = kinds.get(k, 0) + 1
                        if k == ((1, 1), (1, 1)) and kinds[k] < 4:
                            print("TRAFFIC CLOSE", fr, [round(x, 2) for x in f[:4]], [round(x, 2) for x in g[:4]])
        print("TRAFFIC people too close: %d of %d person-frames %s" % (close, total, kinds))
        self.assertLess(close / max(1, total), 0.003)
        obs = [o for o in bpy.data.objects if o.get("traffic_kind") == "Person"]
        self.assertEqual(len(obs), len(peds))
        sc.frame_set(300)
        dg = bpy.context.evaluated_depsgraph_get()
        n_inst = sum(1 for i in dg.object_instances if i.is_instance and i.parent and i.parent.get("traffic_kind") == "Person")
        self.assertGreater(n_inst, 5)
        # a crossroads with lights: people get the green man and cross every arm, cars give way
        TR._BUSY = True
        curve.traffic_road.crossings.clear()
        cd2 = bpy.data.curves.new("side", 'CURVE'); cd2.dimensions = '3D'
        sp = cd2.splines.new('POLY'); sp.points.add(1)
        sp.points[0].co = (100, -100, 0, 1); sp.points[1].co = (100, 100, 0, 1)
        side = bpy.data.objects.new("Side", cd2); sc.collection.objects.link(side)
        r2 = side.traffic_road
        r2.enabled = True; r2.lanes = 1; r2.flow = 8; r2.people = 10; r2.cross = 0.8
        TR._BUSY = False
        from mathutils import Vector
        TR.add_junction(bpy.context, Vector((100, 0, 0)))
        J = TR.LAST["juncs"][0]
        greens = sum(1 for k in range(0, 1200) if TR.arm_state(J.jp, len(J.groups), J.group_of[0], k * 0.05, False)[1] == "G")
        self.assertGreater(greens, 50)                  # the green man shows within the first minute
        peds, cars = TR.LAST["peds"], TR.LAST["cars"]
        cars_at = {}
        for c in cars:
            for f in c.frames:
                cars_at.setdefault(f[0], []).append((c, f))
        crossed = hits = 0
        for p in peds:
            on = False
            for f in p.frames:
                if f[3] < 0.05 and abs(f[1] - 100) < 25 and abs(f[2]) < 25:
                    on = True
                    for c, cf in cars_at.get(f[0], ()):
                        if abs(cf[1] - f[1]) < 3 and abs(cf[2] - f[2]) < 3:
                            ca, sa = math.cos(cf[4]), math.sin(cf[4])
                            dx, dy = f[1] - cf[1], f[2] - cf[2]
                            if abs(dx * ca + dy * sa) < c.L / 2 + 0.2 and abs(-dx * sa + dy * ca) < c.W / 2 + 0.2:
                                hits += 1
            crossed += on
        print("TRAFFIC junction: %d people crossed, touched by cars %d" % (crossed, hits))
        self.assertGreater(crossed, 5)
        self.assertEqual(hits, 0)


def make_test_people(frames=1800):
    """A fresh scene with the test man baked as a walker and a waiting actor; False without Anima files."""
    import os
    sys.path.insert(0, os.path.dirname(__file__))
    import bl_people as T
    if not T.HAVE:
        return False
    import viz_people_browser as B
    import viz_people_library as L
    import viz_people_paths as PP
    import viz_people_places as PL
    bpy.ops.wm.read_factory_settings(use_empty=True)
    sc = bpy.context.scene
    sc.render.fps = 30
    sc.frame_start, sc.frame_end = 1, frames
    entry = {"id": "traffic_test_man", "key": "cman_traffic", "kind": "rigged", "format": "y", "source": "Test",
             "root": os.path.dirname(T.MODEL), "folder": os.path.dirname(T.MODEL), "files": {"render": T.MODEL}}
    walk = {"id": "clip:test_walk", "name": "Walk_Default", "kind": "anima",
            "path": os.path.join(T.CLIPS, "Walk_Default.y"), "group": "Anima"}
    wait = {"id": "clip:test_wait", "name": "Waiting idle_Male", "kind": "anima",
            "path": os.path.join(T.CLIPS, "emo0002-Waiting idle_Male.y"), "group": "Anima"}
    B.convert(bpy.context, entry)
    os.remove(os.path.join(L.library_dir(), entry["id"] + ".blend"))
    PP.make_walker(bpy.context, entry, walk)
    PL.make_actor(bpy.context, entry, wait, "STAND", frames=40, step=3)
    return True


def poly(name, pts):
    cd = bpy.data.curves.new(name, 'CURVE'); cd.dimensions = '3D'
    sp = cd.splines.new('POLY'); sp.points.add(len(pts) - 1)
    for q, (x, y) in zip(sp.points, pts):
        q.co = (x, y, 0, 1)
    ob = bpy.data.objects.new(name, cd); bpy.context.scene.collection.objects.link(ob)
    return ob


class LinesTest(unittest.TestCase):
    def test_tram_platform_people(self):
        """People go over the platform zebras to wait on the platforms, get on the trams that stop there,
        and get off them and walk back over the zebra; none are touched by a car or a tram."""
        sc = PeopleTest.people_scene(self)
        sc.frame_end = 3600
        cd = bpy.data.curves.new("street", 'CURVE'); cd.dimensions = '3D'
        sp = cd.splines.new('POLY'); sp.points.add(1)
        sp.points[0].co = (0, 0, 0, 1); sp.points[1].co = (200, 0, 0, 1)
        curve = bpy.data.objects.new("Street", cd); sc.collection.objects.link(curve)
        r = curve.traffic_road
        TR._BUSY = True
        r.enabled = True; r.lanes = 1; r.flow = 10; r.people = 10; r.cross = 0.8
        r.tram = True; r.trams = 60.0
        for x in (50.0, 130.0):
            r.tram_stops.add().s = x
        TR._BUSY = False
        TR.rebuild_all(sc)
        peds, cars = TR.LAST["peds"], TR.LAST["cars"]
        med = TR.median_half(r)
        stops = [st.s for st in r.tram_stops]
        hl = TR.TRAM_TYPE[1] / 2 + 1.0

        def on_platform(f):
            return TR.TRAM_BED - 0.1 < abs(f[2]) < med + 0.1 and any(abs(f[1] - x) < hl + 0.5 for x in stops)
        waited = boarded = alighted = 0
        for p in peds:
            fs = p.frames
            if any(f[5] == 1 and on_platform(f) for f in fs):
                waited += 1
            if fs[-1][0] < sc.frame_end - 2 and on_platform(fs[-1]):
                boarded += 1
            if fs[0][0] > sc.frame_start + 2 and on_platform(fs[0]):
                alighted += 1
                if fs[-1][0] < sc.frame_end - 2:      # gone before the end: off along the pavement
                    self.assertGreater(abs(fs[-1][2]), med + 1.0, "got off and vanished in the street")
        print("TRAFFIC platforms: %d waited, %d got on, %d got off" % (waited, boarded, alighted))
        self.assertGreater(waited, 5)
        self.assertGreater(boarded, 0)
        self.assertGreater(alighted, 0)
        # nobody touched by a car or a tram (the trams as their sections)
        at = {}
        for c in expand_trams(cars):
            for f in c.frames:
                at.setdefault(f[0], []).append((c, f))
        hits = 0
        for p in peds:
            for f in p.frames:
                for c, cf in at.get(f[0], ()):
                    ca, sa = math.cos(cf[4]), math.sin(cf[4])
                    dx, dy = f[1] - cf[1], f[2] - cf[2]
                    if abs(dx * ca + dy * sa) < c.L / 2 + 0.2 and abs(-dx * sa + dy * ca) < c.W / 2 + 0.2:
                        hits += 1
        self.assertEqual(hits, 0)

    def test_lines(self):
        if not make_test_people():
            self.skipTest("Anima files not installed")
        sc = bpy.context.scene
        from mathutils import Vector
        car = poly("Cars", [(0, 0), (200, 0)])
        w1 = poly("Walk1", [(60, -14), (60, 14)])
        w2 = poly("Walk2", [(140, -14), (140, 14)])
        w3 = poly("Walk3", [(60, -14), (140, -14)])            # joins the two crossings on one side
        for o in bpy.data.objects:
            o.select_set(o.name in ("Cars",))
        bpy.context.view_layer.objects.active = car
        bpy.ops.traffic.car_line()
        self.assertTrue(car.traffic_road.enabled)
        self.assertEqual(car.traffic_road.pavement, 0.0)
        TR._BUSY = True
        car.traffic_road.flow = 12
        for w in (w1, w2, w3):
            w.traffic_walk.enabled = True
            w.traffic_walk.people = 14
        TR._BUSY = False
        light = TR.add_light(bpy.context, Vector((61, 3, 0)))
        self.assertIsNotNone(light)
        lines, wcross = TR.LAST["lines"], TR.LAST["wcross"]
        self.assertEqual(len(lines), 3)
        self.assertEqual(len(wcross), 2)
        lit = [cx for cx in wcross if cx["light"] is not None]
        self.assertEqual(len(lit), 1)
        self.assertAlmostEqual(lit[0]["point"].x, 60.0, delta=0.1)
        sig = [o for o in bpy.data.objects if o.get("traffic_kind") == "Signals"]
        self.assertEqual(len(sig), 1)
        peds, cars = TR.LAST["peds"], TR.LAST["cars"]
        print("TRAFFIC lines: %d people, %d cars" % (len(peds), len(cars)))
        lp = light.traffic_light
        cars_at = {}
        for c in cars:
            for f in c.frames:
                cars_at.setdefault(f[0], []).append((c, f))
        crossed = {60: 0, 140: 0}
        waited = hits = red_walk = 0
        for p in peds:
            ys = [f[2] for f in p.frames]
            xs = [f[1] for f in p.frames]
            if min(ys) < -4 and max(ys) > 4:
                crossed[60 if abs(sum(xs) / len(xs) - 60) < abs(sum(xs) / len(xs) - 140) else 140] += 1
            waited += any(f[5] == 1 for f in p.frames)
            for f in p.frames:
                if abs(f[2]) < 3.0:
                    if abs(f[1] - 60) < 2 and TR.light_state(lp, (f[0] - 1) / 30.0)[0] == "G":
                        red_walk += 1
                    for c, cf in cars_at.get(f[0], ()):
                        if abs(cf[1] - f[1]) < c.L / 2 + 0.3 and abs(cf[2] - f[2]) < c.W / 2 + 0.3:
                            hits += 1
        print("TRAFFIC lines: crossed %s, waited %d, on the road at car green %d, touched %d" % (
            crossed, waited, red_walk, hits))
        self.assertGreater(crossed[60], 5)
        self.assertGreater(crossed[140], 5)
        self.assertGreater(waited, 3)
        self.assertEqual(red_walk, 0)
        self.assertEqual(hits, 0)
        # a second car line across the first: a junction appears by itself
        TR._BUSY = True
        car2 = poly("Cars2", [(100, -80), (100, 80)])
        car2.traffic_road.enabled = True
        car2.traffic_road.pavement = 0.0
        TR._BUSY = False
        TR.rebuild_all(sc)
        self.assertEqual(len(TR.LAST["juncs"]), 1)
        self.assertEqual(len(TR.LAST["juncs"][0].arms), 4)


class JunctionLinesTest(unittest.TestCase):
    def test_junction_lines(self):
        if not make_test_people(frames=2400):
            self.skipTest("Anima files not installed")
        sc = bpy.context.scene
        TR._BUSY = True
        for name, pts in (("A", [(-100, 0), (100, 0)]), ("B", [(0, -100), (0, 100)])):
            ob = poly(name, pts)
            r = ob.traffic_road
            r.enabled = True; r.pavement = 0.0; r.people = 0.0; r.flow = 10
        d = 7.75                                        # on the zebras of the four arms
        for name, pts in (("W1", [(d, -22), (d, 22)]), ("W2", [(-d, -22), (-d, 22)]),
                          ("W3", [(-22, d), (22, d)]), ("W4", [(-22, -d), (22, -d)])):
            ob = poly(name, pts)
            ob.traffic_walk.enabled = True
            ob.traffic_walk.people = 20
        TR._BUSY = False
        TR.rebuild_all(sc)
        juncs = TR.LAST["juncs"]
        self.assertEqual(len(juncs), 1)
        J = juncs[0]
        print("TRAFFIC junction lines: R %.2f, crossings %s" % (J.R, [cx["key"][0] for cx in TR.LAST["wcross"]]))
        self.assertTrue(all(cx["junction"] is not None for cx in TR.LAST["wcross"]))
        cars, peds, tracks = TR.LAST["cars"], TR.LAST["peds"], TR.LAST["tracks"]
        turns = {}
        for c in cars:
            for tid in {fr[8] for fr in c.frames}:
                if tracks[tid].kind == "turn":
                    turns[tracks[tid].turn] = turns.get(tracks[tid].turn, 0) + 1
        cars_at = {}
        for c in cars:
            for f in c.frames:
                cars_at.setdefault(f[0], []).append((c, f))
        crossed = hits = 0
        for p in peds:
            on = False
            for f in p.frames:
                if (abs(f[2]) < 3.2 and abs(f[1]) > 6) or (abs(f[1]) < 3.2 and abs(f[2]) > 6):
                    on = True
                    for c, cf in cars_at.get(f[0], ()):
                        if abs(cf[1] - f[1]) < 3 and abs(cf[2] - f[2]) < 3:
                            ca, sa = math.cos(cf[4]), math.sin(cf[4])
                            dx, dy = f[1] - cf[1], f[2] - cf[2]
                            if abs(dx * ca + dy * sa) < c.L / 2 + 0.2 and abs(-dx * sa + dy * ca) < c.W / 2 + 0.2:
                                hits += 1
            crossed += on
        print("TRAFFIC junction lines: turns %s, %d people crossed, touched %d" % (turns, crossed, hits))
        for k in "LRS":
            self.assertGreater(turns.get(k, 0), 1)
        self.assertGreater(crossed, 8)
        self.assertEqual(hits, 0)


class PresetTest(unittest.TestCase):
    def build(self, kind):
        have = make_test_people(frames=2400)
        if not have:
            bpy.ops.wm.read_factory_settings(use_empty=True)
            sc = bpy.context.scene
            sc.render.fps = 30
            sc.frame_start, sc.frame_end = 1, 2400
        from mathutils import Vector
        made = TR.add_preset(bpy.context, kind, Vector((0, 0, 0)))
        self.assertTrue(made)
        return have

    def test_street(self):
        have = self.build('STREET')
        lights = [o for o in bpy.data.objects if o.traffic_light.enabled]
        self.assertEqual(len(lights), 1)
        self.assertEqual(len(TR.LAST["juncs"]), 0)
        self.assertGreaterEqual(len(TR.LAST["wcross"]), 2)
        self.assertGreater(len(TR.LAST["cars"]), 5)
        if have:
            self.stops(TR.LAST["peds"])

    def test_crossroads(self):
        have = self.build('CROSSROADS')
        self.assertEqual(len(TR.LAST["juncs"]), 1)
        self.assertEqual(len(TR.LAST["juncs"][0].arms), 4)
        self.assertTrue(TR.LAST["wcross"] and all(cx["junction"] is not None for cx in TR.LAST["wcross"]))
        if have:
            self.stops(TR.LAST["peds"])

    def test_tee(self):
        self.build('TEE')
        self.assertEqual(len(TR.LAST["juncs"]), 1)
        self.assertEqual(len(TR.LAST["juncs"][0].arms), 3)
        self.assertTrue(TR.LAST["wcross"] and all(cx["junction"] is not None for cx in TR.LAST["wcross"]))

    def test_walk_lines_follow_the_road_width(self):
        """Widening the road of a ready street moves its walk lines out, and narrowing it back."""
        for kind in ('STREET', 'CROSSROADS', 'TEE'):
            bpy.ops.wm.read_factory_settings(use_empty=True)
            from mathutils import Vector
            made = TR.add_preset(bpy.context, kind, Vector((0, 0, 0)))
            walks = [o for o in made if o.traffic_walk.enabled]

            def points():
                return [q.co.xyz for o in walks for q in o.data.splines[0].points]
            before = points()
            for lanes in (3, 1):
                for o in made:
                    if o.traffic_road.enabled:
                        o.traffic_road.lanes = lanes
                TR.rebuild_all(bpy.context.scene)
                far = max((a - b).length for a, b in zip(before, points()))
                if lanes == 3:
                    self.assertGreater(far, 5.0, kind)
                else:
                    self.assertLess(far, 0.01, kind)

    def test_roundabout(self):
        have = self.build('ROUNDABOUT')
        self.assertEqual(len(TR.LAST["juncs"]), 1)
        self.assertTrue(TR.LAST["juncs"][0].ring)
        self.assertGreater(len(TR.LAST["cars"]), 5)
        if have:
            self.assertGreater(len(TR.LAST["peds"]), 5)

    def stops(self, peds):
        """People stop to wait on a step with their feet together, and set off from it."""
        ty = TR.ped_types()[0]
        n = ty["n"]
        tog = [ty["prog"].index(x) for x in ty["together"]]
        stops = off = 0
        for p in peds:
            for a, b in zip(p.frames, p.frames[1:]):
                if a[5] == 0 and b[5] == 1:
                    stops += 1
                    gap = min(min((a[6] - i) % n, (i - a[6]) % n) for i in tog)
                    if gap > 2:
                        off += 1
                        print("TRAFFIC out of step: person %d frame %d walk frame %d state %d" % (p.id, a[0], a[6], a[7]))
        print("TRAFFIC stops %d, out of step %d, together frames %s of %d" % (stops, off, tog, n))
        self.assertGreater(stops, 3)
        self.assertLessEqual(off, stops // 10)


class StreetModelsTest(unittest.TestCase):
    """The detailed traffic lights, stops, street lamps and bus (made by _viz_street)."""

    def test_parts(self):
        import _viz_street
        import array
        parts = [("signal", 0, 0, 1, 0), ("signal", 5, 1, 1, 0), ("signal", 4, -1, -1, 1), ("walk", 0, 0, 0, 0),
                 ("shelter", 4.4, 1.5, 0, 1), ("shelter", 8, 0.7, 1, 0), ("stop", 0, 0, 0, 0), ("stop", 1, 0, 0, 0),
                 ("bin", 0, 0, 0, 0), ("tactile", 12, 0, 0, 0), ("railing", 6, 0, 0, 0), ("tickets", 0, 0, 0, 0),
                 ("lamp", 8, 2.5, 0, 0), ("bus", 0, 0, 0, 0), ("bus", 1, 0, 0, 0)]
        slots = {"signal": 11, "walk": 11, "lamp": 3, "bus": 18}
        for kind, *a in parts:
            me = TR.street_mesh("t", [(kind, a, (3, 4, 0), (0, 1, 0))], [])
            self.assertGreater(len(me.polygons), 40, kind)
            self.assertFalse(me.validate(), "%s %s: faces twice or broken" % (kind, a))
            mi = array.array('i', _viz_street.part(kind, *a)[3])
            self.assertLess(max(mi), slots.get(kind, 12), kind)
            self.assertGreater(min(v.co.z for v in me.vertices), -0.02, kind)
        bus = TR.street_mesh("bus", [("bus", (0, 0, 0, 0), (0, 0, 0), (1, 0, 0))], [])
        x, y = [v.co.x for v in bus.vertices], [v.co.y for v in bus.vertices]
        self.assertAlmostEqual(max(x) - min(x), 12.15, delta=0.2)      # 12 m and its mirrors
        self.assertLess(max(y), 1.6)
        self.assertRaises(ValueError, _viz_street.part, "nothing")
        self.assertRaises(TypeError, _viz_street.build, [("bus",)])

    def street(self, style, drive='RIGHT'):
        cross_roads(frames=600)
        sc = bpy.context.scene
        TR._BUSY = True
        sc.traffic_street_style = style
        for n in ("A", "B"):
            r = bpy.data.objects[n].traffic_road
            r.drive, r.overhead, r.lamps = drive, True, True
        r = bpy.data.objects["A"].traffic_road
        r.bus, r.buses = True, 40.0
        r.bus_stops.add().s = 50.0
        r = bpy.data.objects["B"].traffic_road
        r.tram, r.trams = True, 40.0
        r.tram_stops.add().s = 50.0
        TR._BUSY = False
        TR.rebuild_all(sc)
        return sc

    def test_signals(self):
        for drive in ('RIGHT', 'LEFT'):
            self.street('DETAILED', drive)
            sig = [o for o in bpy.data.objects if o.get("traffic_kind") == "Signals"]
            self.assertEqual(len(sig), 4)
            for o in sig:
                me = o.data
                mats = [m.name for m in me.materials]
                for name in ("Traffic Walk Red", "Traffic Walk Green", "Traffic Signal Arrow"):
                    self.assertTrue(any(p.material_index == mats.index(name) for p in me.polygons), name)
                # The red lamp over the road hangs above the lane the cars come in on, and looks at them.
                red = [p for p in me.polygons if p.material_index == mats.index("Traffic Signal Red")]
                top = [p for p in red if p.center.z > 5.0]
                self.assertTrue(top)
                c = sum((p.center for p in top), Vector()) / len(top)
                n = sum((p.normal * p.area for p in top), Vector()).normalized()
                along, across = (c.x, c.y) if abs(c.x) > abs(c.y) else (c.y, c.x)
                road = "A" if abs(c.x) > abs(c.y) else "B"
                r = bpy.data.objects[road].traffic_road
                inner = TR.median_half(r)
                self.assertTrue(inner < abs(across) < inner + r.lane_width, "%s %s" % (o.name, c))
                self.assertGreater(n.dot(Vector((c.x, 0, 0) if road == "A" else (0, c.y, 0)).normalized()), 0.9)

    def test_lamps_and_night(self):
        sc = self.street('DETAILED')
        lamps = [o for o in bpy.data.objects if o.type == 'LIGHT']
        self.assertGreater(len(lamps), 8)
        self.assertEqual(len({o.data for o in lamps}), 1)
        for v in (0.0, 1.0):
            sc.traffic_night = v
            sc.update_tag()
            sc.frame_set(2)
            dg = bpy.context.evaluated_depsgraph_get()
            e = lamps[0].data.evaluated_get(dg).energy
            self.assertAlmostEqual(e, v * lamps[0].data["watts"], delta=0.01)
        buses = [o for o in bpy.data.objects if o.name.startswith("bus ")]
        self.assertTrue(buses and all(o.data.name.startswith("Traffic City Bus R") for o in buses))
        self.assertEqual(sum(o.get("traffic_kind") == "Bus Stops" for o in bpy.data.objects), 2)
        TR._BUSY = True
        for n in ("A", "B"):
            bpy.data.objects[n].traffic_road.lamps = False
        TR._BUSY = False
        TR.rebuild_all(sc)
        self.assertFalse([o for o in bpy.data.objects if o.type == 'LIGHT'])      # taken away again
        sc.traffic_beams = True
        self.assertTrue([o for o in bpy.data.objects if o.type == 'LIGHT' and o.parent is not None])

    def test_lamps_keep_apart(self):
        """Close lamps on a street with stops: none twice in one place, none in a stop."""
        for length, spacing, stops in ((150, 8, (131,)), (80, 10, (60, 69)), (20, 12, (17, 10)), (40, 80, (18, 1, 24)),
                                       (220, 28, (110,)), (24, 28, ())):
            curve = straight_road(length=length, crossing=None, flow=0.0, frames=3)
            r = curve.traffic_road
            TR._BUSY = True
            r.lamps, r.lamp_spacing, r.bus, r.buses = True, spacing, True, 0.0
            for s in stops:
                r.bus_stops.add().s = s
            TR._BUSY = False
            TR.rebuild_all(bpy.context.scene)
            lamps = [o.location for o in bpy.data.objects if o.type == 'LIGHT']
            for sg in (1, -1):
                xs = sorted(p.x for p in lamps if p.y * sg > 0)
                self.assertTrue(all(b - a > 0.45 * spacing for a, b in zip(xs, xs[1:])), (length, spacing, stops, xs))
                self.assertFalse([x for x in xs if any(abs(x - s) < 8.4 for s in stops)], (length, spacing, stops))
            if length > 200:
                self.assertGreaterEqual(len(lamps), 14)

    def test_night_of_each_scene(self):
        """Two scenes in one file: the lamps of each follow its own Night Lights."""
        first = self.street('DETAILED')
        other = first.copy()
        first.traffic_night, other.traffic_night = 0.0, 1.0
        for sc, night in ((first, 0.0), (other, 1.0), (first, 0.0)):
            bpy.context.window.scene = sc
            sc.frame_set(2)
            dg = bpy.context.evaluated_depsgraph_get()
            la = next(o for o in sc.collection.all_objects if o.type == 'LIGHT')
            self.assertAlmostEqual(la.evaluated_get(dg).data.energy, night * la.data["watts"], delta=0.01)

    def test_nothing_piles_up(self):
        """Building again leaves no old keys, meshes or lamps in the file."""
        sc = self.street('DETAILED')
        sc.traffic_beams = True
        TR.rebuild_all(sc)

        def count():
            return [len(getattr(bpy.data, k)) for k in ("objects", "meshes", "lights", "actions", "materials")]
        before = count()
        for _ in range(3):
            TR.rebuild_all(sc)
        self.assertEqual(count(), before)

    def test_simple_stays(self):
        cross_roads(frames=60)
        sc = bpy.context.scene
        self.assertEqual(sc.traffic_street_style, 'SIMPLE')
        sig = next(o for o in bpy.data.objects if o.get("traffic_kind") == "Signals")
        self.assertLess(len(sig.data.polygons), 100)

    def test_turn_signals_added(self):
        """A car model without indicators gets them, at all four corners."""
        import viz_traffic_models as VM
        from mathutils import Matrix
        bpy.ops.wm.read_factory_settings(use_empty=True)
        coll = bpy.data.collections.new("car")
        bpy.context.scene.collection.children.link(coll)
        for name, x in (("headlight", 2.2), ("taillight", -2.2)):
            m = bpy.data.materials.new(name)
            m.use_nodes = True
            me = bpy.data.meshes.new(name)
            v, f = [], []
            for sg in (1, -1):
                for i in range(6):
                    y = sg * (0.4 + 0.08 * i)
                    k = len(v)
                    v += [(x, y, 0.6), (x, y + sg * 0.08, 0.6), (x, y + sg * 0.08, 0.75), (x, y, 0.75)]
                    f.append((k, k + 1, k + 2, k + 3) if sg * x > 0 else (k + 3, k + 2, k + 1, k))
            me.from_pydata(v, [], f)
            me.materials.append(m)
            coll.objects.link(bpy.data.objects.new(name, me))
        bpy.context.view_layer.update()
        VM._patch_materials(coll, Matrix())
        self.assertEqual(VM._add_indicators(coll, Matrix()), 4)
        for o in coll.objects:
            if o.name.startswith("Viz Indicator"):
                left = o.name.split()[3].startswith("L")
                self.assertTrue(all((v.co.y > 0.55) if left else (v.co.y < -0.55) for v in o.data.vertices), o.name)

    def test_only_cars_as_cars(self):
        """A library folder with more than cars in it: only the cars drive."""
        import tempfile
        import viz_traffic_models as VM
        things = {"vehicles/saloon": (1.9, 4.6, 1.45), "vehicles/old_bicycle": (0.45, 1.85, 1.0),
                  "vehicles/city_bus": (2.55, 12.0, 3.1), "people/man": (0.6, 0.4, 1.8),
                  "street/shelter": (1.6, 4.2, 2.5)}
        with tempfile.TemporaryDirectory() as root:
            for path, (x, y, z) in things.items():
                bpy.ops.wm.read_factory_settings(use_empty=True)
                name = os.path.basename(path)
                me = bpy.data.meshes.new(name)
                me.from_pydata([(a * x / 2, b * y / 2, c * z) for a in (-1, 1) for b in (-1, 1) for c in (0, 1)], [],
                               [(0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)])
                coll = bpy.data.collections.new(name)
                coll.objects.link(bpy.data.objects.new(name, me))
                os.makedirs(os.path.join(root, os.path.dirname(path)), exist_ok=True)
                bpy.data.libraries.write(os.path.join(root, path + ".blend"), {coll})
            # (a file with an object in it and no collection)
            bpy.data.libraries.write(os.path.join(root, "vehicles", "tram.blend"), {bpy.data.objects["shelter"]})
            bpy.ops.wm.read_factory_settings(use_empty=True)
            sc = bpy.context.scene
            sc.viz_car_models_path = root
            bpy.ops.traffic.find_car_models()
            self.assertEqual({e.name for e in sc.viz_car_models}, {"saloon", "old bicycle", "city bus", "tram"})
            bpy.ops.traffic.load_car_models()
            self.assertEqual([e.name for e in sc.viz_car_models if e.use], ["saloon"])
            self.assertEqual([t[0] for t in VM.model_types(sc)], [VM.PREFIX + "saloon"])
            self.assertFalse([o.name for o in bpy.data.objects if "bicycle" in o.name or "bus" in o.name])


if __name__ == "__main__":
    sys.argv = [sys.argv[0]] + (sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    r = unittest.main(exit=False).result
    print("TRAFFIC_TESTS", "OK" if r.wasSuccessful() else "FAILED", len(r.failures), len(r.errors), len(r.skipped))
