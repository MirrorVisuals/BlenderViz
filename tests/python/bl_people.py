# SPDX-License-Identifier: GPL-2.0-or-later
"""BlenderViz people: Anima .y reading, import, motion clips, baked cycles and crowds.

Uses Anima files when they are installed (paths below, or BLENDERVIZ_ANIMA_MODEL /
BLENDERVIZ_ANIMA_CLIPS); the tests are skipped otherwise.
  blender -b --factory-startup --python tests/python/bl_people.py
"""
import os
import sys
import unittest

import bpy
import anima_y
import viz_people

MODEL = os.environ.get("BLENDERVIZ_ANIMA_MODEL", r"C:\Users\User\Documents\anima\Purchases\models\cman0204m4_ANI.y")
CLIPS = os.environ.get("BLENDERVIZ_ANIMA_CLIPS", r"C:\Program Files\AXYZ design\anima\data\libraries\clips")
HAVE = os.path.exists(MODEL) and os.path.isdir(CLIPS)


@unittest.skipUnless(HAVE, "Anima files not installed")
class AnimaReaderTest(unittest.TestCase):
    def test_model(self):
        y = anima_y.YFile(MODEL)
        self.assertEqual(y.kind, "Model")
        m = y.mesh()
        self.assertTrue(m.submeshes and m.shared and m.shared.count > 1000)
        self.assertTrue(m.shared_weights)
        k = y.skeleton()
        self.assertGreater(len(k.bones), 20)
        self.assertEqual(sum(1 for b in k.bones.values() if b.parent is None), 1)

    def test_clip(self):
        k = anima_y.YFile(os.path.join(CLIPS, "Walk_Default.y")).skeleton()
        self.assertEqual(len(k.animations), 1)
        a = k.animations[0]
        self.assertGreater(a.length, 1.0)
        self.assertGreater(sum(len(t) for t in a.tracks.values()), 1000)


@unittest.skipUnless(HAVE, "Anima files not installed")
class PeopleBlenderTest(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)

    def test_import_and_crowd(self):
        ob, arm, sk = viz_people.import_y(MODEL, "512")
        self.assertIsNotNone(arm)
        self.assertAlmostEqual(ob.dimensions.z, 1.78, delta=0.15)   # standing, Z up, metres
        self.assertGreater(len(ob.vertex_groups), 20)
        for m in ob.data.materials:
            self.assertTrue(m.name.lower().startswith(ob.name.lower()[:7]))
        act = viz_people.import_clip(os.path.join(CLIPS, "Walk_Default.y"), arm, sk)
        self.assertGreater(act.frame_range[1], 60)
        col, n, speed = viz_people.bake_cycle(ob, arm, act, "walk")
        self.assertEqual(len(col.objects), n)
        self.assertGreater(speed, 0.6)
        self.assertLess(speed, 2.0)
        self.assertIn("velocity", col.objects[0].data.attributes)
        crowd = viz_people.build_crowd([(col, n, speed)], count=50, width=10, length=20)
        bpy.context.scene.frame_set(12)
        dg = bpy.context.evaluated_depsgraph_get()
        inst = sum(1 for i in dg.object_instances if i.is_instance and i.parent and i.parent.name == crowd.name)
        self.assertEqual(inst, 50)


class RetargetTest(unittest.TestCase):
    def test_bone_names(self):
        import viz_people_retarget as RT
        cases = {"LeftForeArm": ("forearm", "L"), "mixamorig:RightUpLeg": ("thigh", "R"), "lowerarm_l": ("forearm", "L"),
                 "calf_r": ("shin", "R"), "DEF-upper_arm.L": ("upperarm", "L"), "upperleg01.R": ("thigh", "R"),
                 "Hips": ("hips", ""), "hip": ("hips", ""), "spine_02": ("spine", ""), "LeftHandIndex2": ("index2", "L"),
                 "ball_l": ("toe", "L"), "lowerarm_twist_l": None, "HeadNub": None, "eyelid_r": None}
        for name, want in cases.items():
            self.assertEqual(RT.canon(name), want, name)

    @unittest.skipUnless(HAVE, "Anima files not installed")
    def test_identity_and_cross(self):
        import viz_people_retarget as RT
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        k = anima_y.YFile(os.path.join(CLIPS, "Walk_Default.y")).skeleton()
        src = viz_people._build_armature("src", k, sc.collection)
        viz_people.apply_clip(src, k, "walk", k)
        twin = src.copy(); twin.data = src.data.copy(); twin.animation_data_clear(); sc.collection.objects.link(twin)
        RT.retarget(src, twin)
        sc.frame_set(40)
        err = max(((twin.matrix_world @ pb.head) - (src.matrix_world @ src.pose.bones[pb.name].head)).length
                  for pb in twin.pose.bones)
        self.assertLess(err, 1e-4)
        ob, arm, sk = viz_people.import_y(MODEL, "512")
        RT.retarget(src, arm)
        self.assertLess(RT.direction_error(src, arm, 40), 0.5)

    @unittest.skipUnless(HAVE, "Anima files not installed")
    def test_heels_keep_their_angle(self):
        """A person whose feet stand steeper than the clip's (heels) keeps that angle while walking:
        the foot is not turned flat, which pointed the shoe's toe up."""
        import math
        from mathutils import Matrix, Vector
        import viz_people_retarget as RT
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        k = anima_y.YFile(os.path.join(CLIPS, "Walk_Default.y")).skeleton()
        src = viz_people._build_armature("src", k, sc.collection)
        viz_people.apply_clip(src, k, "walk", k)
        heel = src.copy(); heel.data = src.data.copy(); heel.animation_data_clear(); sc.collection.objects.link(heel)
        m = RT.rig_map(heel)
        # tip the feet 30 degrees toe-down around the ankle in the rest pose, as a heeled shoe stands
        bpy.context.view_layer.objects.active = heel
        bpy.ops.object.mode_set(mode='EDIT')
        eb = heel.data.edit_bones
        for side in ("L", "R"):
            foot, toe = eb[m[("foot", side)]], eb[m[("toe", side)]]
            pivot = foot.head.copy()
            fwd = (toe.head - foot.head); fwd.z = 0; fwd.normalize()
            axis = Vector((0, 0, 1)).cross(fwd)
            rot = Matrix.Translation(pivot) @ Matrix.Rotation(math.radians(30), 4, axis) @ Matrix.Translation(-pivot)
            bones = [foot] + [b for b in foot.children_recursive]
            for b in bones:
                b.head, b.tail = rot @ b.head, rot @ b.tail
            if (toe.head.z - pivot.z) > -1e-4:
                raise AssertionError("the toe should have gone down")
        bpy.ops.object.mode_set(mode='OBJECT')

        def foot_dir(arm, side):
            mm = RT.rig_map(arm)
            a = arm.matrix_world @ arm.pose.bones[mm[("foot", side)]].head
            b = arm.matrix_world @ arm.pose.bones[mm[("toe", side)]].head
            return b - a
        RT.retarget(src, heel)
        # the foot moves exactly as the clip's foot, from its own steeper rest angle: the two stay
        # 30 degrees apart all through the walk (before, the heeled foot was turned to the clip's)
        for f in (5, 20, 35, 50):
            sc.frame_set(f)
            for side in ("L", "R"):
                ang = math.degrees(foot_dir(heel, side).angle(foot_dir(src, side)))
                self.assertAlmostEqual(ang, 30.0, delta=2.0, msg="frame %d %s: %.1f" % (f, side, ang))


def own_person(name="Test Person"):
    """A small person as in the online library: skin and clothes as separate meshes, a fold in the
    clothes driven by the pose, and its own Walk, Stand and Sit as NLA tracks. Faces -Y."""
    import math
    col = bpy.data.collections.new(name)
    ad = bpy.data.armatures.new(name + " Rig"); rig = bpy.data.objects.new(name + " Rig", ad)
    bpy.context.scene.collection.objects.link(rig); bpy.context.view_layer.objects.active = rig
    bpy.ops.object.mode_set(mode='EDIT')
    for b, h, t, p in (("Hips", (0, 0, 1), (0, 0, 1.2), None), ("Spine", (0, 0, 1.2), (0, 0, 1.5), "Hips"),
                       ("Head", (0, 0, 1.5), (0, 0, 1.75), "Spine"),
                       ("LeftUpLeg", (.1, 0, 1), (.1, 0, .5), "Hips"), ("LeftLeg", (.1, 0, .5), (.1, 0, .08), "LeftUpLeg"),
                       ("LeftFoot", (.1, 0, .08), (.1, -.15, .02), "LeftLeg"),
                       ("RightUpLeg", (-.1, 0, 1), (-.1, 0, .5), "Hips"), ("RightLeg", (-.1, 0, .5), (-.1, 0, .08), "RightUpLeg"),
                       ("RightFoot", (-.1, 0, .08), (-.1, -.15, .02), "RightLeg")):
        e = ad.edit_bones.new(b); e.head, e.tail = h, t
        e.parent = ad.edit_bones[p] if p else None
    bpy.ops.object.mode_set(mode='OBJECT')

    def boxes(nm, spec, mat):
        me = bpy.data.meshes.new(nm); vs, fs, gr = [], [], []
        for bone, lo, hi in spec:
            n = len(vs)
            vs += [(x, y, z) for x in (lo[0], hi[0]) for y in (lo[1], hi[1]) for z in (lo[2], hi[2])]
            fs += [tuple(n + i for i in f) for f in ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3))]
            gr.append((bone, range(n, n + 8)))
        me.from_pydata(vs, [], fs); me.uv_layers.new(name="UVMap"); me.materials.append(bpy.data.materials.new(mat))
        o = bpy.data.objects.new(nm, me); bpy.context.scene.collection.objects.link(o)
        for bone, ix in gr:
            (o.vertex_groups.get(bone) or o.vertex_groups.new(name=bone)).add(list(ix), 1.0, 'REPLACE')
        o.parent = rig; m = o.modifiers.new("Armature", 'ARMATURE'); m.object = rig
        return o
    body = boxes(name + " Body", [("Head", (-.1, -.1, 1.5), (.1, .1, 1.75)), ("LeftFoot", (.05, -.2, 0), (.15, .08, .08)),
                                  ("RightFoot", (-.15, -.2, 0), (-.05, .08, .08))], "Skin")
    clothes = boxes(name + " Clothes", [("Spine", (-.2, -.12, .95), (.2, .12, 1.5)), ("LeftUpLeg", (.02, -.08, .5), (.18, .08, 1)),
                                        ("LeftLeg", (.03, -.07, .08), (.17, .07, .5)), ("RightUpLeg", (-.18, -.08, .5), (-.02, .08, 1)),
                                        ("RightLeg", (-.17, -.07, .08), (-.03, .07, .5))], "Cloth")
    clothes.shape_key_add(name="Basis"); k = clothes.shape_key_add(name="Fold"); k.slider_min = -2
    for i in range(8):
        k.data[i].co.y += .1
    d = k.driver_add("value").driver; d.type = 'SCRIPTED'; d.expression = "a"
    v = d.variables.new(); v.name = "a"; v.type = 'TRANSFORMS'
    v.targets[0].id = rig; v.targets[0].bone_target = "LeftUpLeg"; v.targets[0].transform_type = 'ROT_X'
    v.targets[0].transform_space = 'LOCAL_SPACE'
    rig.animation_data_create()
    for pb in rig.pose.bones:
        pb.rotation_mode = 'XYZ'
    for nm, end, amp in (("Walk", 25, .4), ("Stand", 61, .0), ("Sit", 61, None)):
        act = bpy.data.actions.new(name + " " + nm); rig.animation_data.action = act
        for f in range(1, end + 1, 4):
            a = math.sin((f - 1) / (end - 1) * 2 * math.pi)
            for side, s in (("Left", 1), ("Right", -1)):
                th = rig.pose.bones[side + "UpLeg"]; sh = rig.pose.bones[side + "Leg"]
                th.rotation_euler.x = 1.5 if amp is None else amp * a * s
                sh.rotation_euler.x = -1.5 if amp is None else -.1
                th.keyframe_insert("rotation_euler", frame=f); sh.keyframe_insert("rotation_euler", frame=f)
        rig.animation_data.action = None
        t = rig.animation_data.nla_tracks.new(); t.name = nm; t.strips.new(nm, 1, act); t.mute = nm != "Stand"
    for o in (rig, body, clothes):
        bpy.context.scene.collection.objects.unlink(o); col.objects.link(o)
    return col


class OwnPeopleTest(unittest.TestCase):
    """People that are in the file and bring their own motions (the online library): no people folder needed."""

    def setUp(self):
        import viz_people_library as L
        bpy.ops.wm.read_factory_settings(use_empty=True)
        bpy.context.scene.render.fps = 24
        self.load, L.load_settings = L.load_settings, lambda: {}
        self.col = own_person()

    def tearDown(self):
        import viz_people_library as L
        L.load_settings = self.load

    def test_listed(self):
        import viz_people_browser as B
        import viz_people_retarget as RT
        self.assertEqual([e["key"] for e in B.own_people()], ["Test Person"])
        self.assertIn("own_test_person", B._state["by_id"] if B.people() else {})
        self.assertIn("own:Walk", [m[0] for m in RT._motion_items(None, bpy.context)])
        bpy.data.collections.remove(self.col)
        self.assertEqual(B.own_people(), [])

    def test_real_person_has_its_own_folds(self):
        import viz_people_browser as B
        import viz_people_retarget as RT
        made = {}
        for k in ("Stand", "Sit"):
            arm = RT.person_armature(bpy.context, B.place(bpy.context, self.col, 'SCENE'))
            RT.apply_motion(bpy.context, arm, RT.own_motion(k))
            made[k] = arm
        inst = bpy.data.collections.new("Street"); bpy.context.scene.collection.children.link(inst)
        for o in (made["Sit"], *made["Sit"].children):
            inst.objects.link(o)
        self.assertEqual([e["key"] for e in B.own_people()], ["Test Person"])           # not the collection it stands in
        bpy.context.scene.frame_set(9)
        fold = {k: next(o for o in a.children if "Clothes" in o.name).data.shape_keys.key_blocks["Fold"].value for k, a in made.items()}
        self.assertAlmostEqual(fold["Stand"], 0.0, places=3)
        self.assertGreater(abs(fold["Sit"]), 1.0 - 1e-4)

    def test_walkers_and_actors(self):
        import viz_people_browser as B
        import viz_people_paths as PP
        import viz_people_places as PL
        meshes = len(bpy.data.meshes)
        cd = bpy.data.curves.new("p", 'CURVE'); cd.dimensions = '3D'
        sp = cd.splines.new('POLY'); sp.points.add(1); sp.points[0].co = (-10, 0, 0, 1); sp.points[1].co = (10, 0, 0, 1)
        curve = bpy.data.objects.new("p", cd); bpy.context.scene.collection.objects.link(curve)
        msgs = []
        ob = PP.new_path(bpy.context, curve, None, report=msgs.append)
        self.assertEqual(msgs, [])
        self.assertGreater(ob["people_count"], 0)
        w = PP.walker_types()[0]
        self.assertEqual(w["people_frames"], 24)
        me = w.objects[0].data
        self.assertEqual(len(me.polygons), 8 * 6)                                       # skin and clothes
        self.assertEqual({m.name for m in me.materials}, {"Skin", "Cloth"})
        self.assertAlmostEqual(max(v.co.z for v in me.vertices), 1.75, delta=0.05)
        acts = PL.auto_actors(bpy.context, report=msgs.append)
        self.assertEqual(msgs, [])
        self.assertEqual({a["people_role"] for a in acts}, {"STAND", "TALK", "SIT"})
        stand, talk, sit = (next(a for a in acts if a["people_role"] == r) for r in ("STAND", "TALK", "SIT"))
        self.assertEqual(set(stand.objects), set(talk.objects))                         # shared, not baked twice
        # nothing is left behind but the frames and the walker's tables
        self.assertLessEqual(len(bpy.data.meshes) - meshes, 24 + len(stand.objects) + len(sit.objects) + 3)
        self.assertEqual(len([a for a in bpy.data.armatures]), 1)


class PathTest(unittest.TestCase):
    @unittest.skipUnless(HAVE, "Anima files not installed")
    def test_path(self):
        import math
        import viz_people_paths as PP
        import viz_people_retarget as RT
        from mathutils import Vector
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        sc.render.fps = 30
        bpy.ops.mesh.primitive_grid_add(x_subdivisions=40, y_subdivisions=40, size=40)
        ground = bpy.context.object
        for v in ground.data.vertices:
            v.co.z = 1.5 * math.sin(v.co.x * 0.15)
        cd = bpy.data.curves.new("p", 'CURVE'); cd.dimensions = '3D'
        sp = cd.splines.new('POLY'); sp.points.add(1)
        sp.points[0].co = (-15, 0, 0, 1); sp.points[1].co = (15, 0, 0, 1)
        curve = bpy.data.objects.new("p", cd); sc.collection.objects.link(curve)
        entry = {"id": "test_anima_man", "key": "cman_test", "kind": "rigged", "format": "y", "source": "Test",
                 "root": os.path.dirname(MODEL), "folder": os.path.dirname(MODEL), "files": {"render": MODEL}}
        walk = {"id": "clip:test_walk", "name": "Walk_Default", "kind": "anima", "path": os.path.join(CLIPS, "Walk_Default.y"),
                "group": "Anima"}
        import viz_people_browser as B
        import viz_people_library as L
        col_person = B.convert(bpy.context, entry)
        os.remove(os.path.join(L.library_dir(), entry["id"] + ".blend"))
        walker = PP.make_walker(bpy.context, entry, walk)
        self.assertGreater(walker["people_speed"], 0.6)
        ob = PP.new_path(bpy.context, curve, ground, auto_walkers=False)
        w = ob.people_path.walkers.add(); w.collection = walker
        ob.people_path.spacing = 3.0     # rebuilds
        self.assertEqual(ob["people_count"], 2 * 2 * 10)
        sc.frame_set(17)
        dg = bpy.context.evaluated_depsgraph_get()
        gi = ground.matrix_world.inverted()
        n = 0
        spots = [i.matrix_world.translation.copy() for i in dg.object_instances
                 if i.is_instance and i.parent and i.parent.name == ob.name]
        del dg
        for p in spots:
            if True:
                ok, loc, *_ = ground.ray_cast(gi @ (p + Vector((0, 0, 20))), Vector((0, 0, -1)))
                self.assertTrue(ok)
                self.assertLess(abs((ground.matrix_world @ loc).z - p.z), 0.02)
                n += 1
        self.assertEqual(n, 40)

        # a second walker: nobody may change body while walking
        entry2 = dict(entry, id="test_anima_woman", key="cwom_test",
                      files={"render": os.path.join(os.path.dirname(MODEL), "cwom0400m4_ANI.y")})
        if os.path.exists(entry2["files"]["render"]):
            B.convert(bpy.context, entry2)
            os.remove(os.path.join(L.library_dir(), entry2["id"] + ".blend"))
            walker2 = PP.make_walker(bpy.context, entry2, walk)
            w = ob.people_path.walkers.add(); w.collection = walker2
            PP.rebuild(ob)
            import gc

            def bodies():
                # plain strings only: evaluated copies are freed when the frame changes, so no
                # reference to them may outlive this function
                dg = bpy.context.evaluated_depsgraph_get()
                out = [(tuple(i.persistent_id), i.object.name.rsplit("_", 1)[0]) for i in dg.object_instances
                       if i.is_instance and i.parent and i.parent.name == ob.name]
                del dg
                return out
            who = {}
            for f in range(1, 61, 3):
                sc.frame_set(f)
                for key, body in bodies():
                    self.assertEqual(who.setdefault(key, body), body, "a person changed body at frame %d" % f)
                gc.collect()
            self.assertEqual(len(set(who.values())), 2)
            self.assertEqual(len(who), ob["people_count"])     # every person tracked once

        # everybody faces the way they walk, in both directions, with obstacles in the way
        bpy.ops.mesh.primitive_cylinder_add(radius=0.5, location=(2, 0, 0.5))
        obst = bpy.data.collections.new("obst"); sc.collection.children.link(obst)
        cyl = bpy.context.object
        for c in list(cyl.users_collection):
            c.objects.unlink(cyl)
        obst.objects.link(cyl)
        ob.people_path.obstacles = obst

        def moves(f):
            out = {}
            for f2 in (f, f + 1):
                sc.frame_set(f2)
                dg = bpy.context.evaluated_depsgraph_get()
                for i in dg.object_instances:
                    if i.is_instance and i.parent and i.parent.name == ob.name:
                        out.setdefault(tuple(i.persistent_id), []).append(
                            (i.matrix_world.translation.copy(), i.matrix_world.to_3x3().col[1].normalized()))
                del dg
            # leave out anyone wrapping round from one end of the street to the other
            return [(v[1][0] - v[0][0], v[0][1]) for v in out.values()
                    if len(v) == 2 and (v[1][0] - v[0][0]).length < 1.0]

        def check_facing():
            n = 0
            for mv, face in moves(20):
                if mv.length > 1e-4 and abs(mv.y) < abs(mv.x):     # walking along the street
                    self.assertGreater(face.dot(mv.normalized()), 0.5, "someone walks backwards")
                    n += 1
            return n
        self.assertGreater(check_facing(), 20)
        p = ob.people_path
        p.direction = 'ALONG'
        along = sum(1 for mv, _ in moves(20) if mv.x > 1e-4)
        self.assertGreaterEqual(along, ob["people_count"] - 2)       # all walk +X (the curve's way)
        self.assertGreater(check_facing(), 10)
        p.direction = 'AGAINST'
        self.assertGreaterEqual(sum(1 for mv, _ in moves(20) if mv.x < -1e-4), ob["people_count"] - 2)
        p.direction = 'BOTH'
        p.share_along = 0.8
        d = [v.value for v in ob.data.attributes["dir"].data]
        self.assertEqual(d.count(1.0), 2 * 10)                       # one way full
        self.assertEqual(d.count(-1.0), 2 * 4)                       # the other 40 %

        # oncoming walkers make room: one narrow lane each way, so without it they pass 30 cm apart
        p.share_along = 0.5; p.obstacles = None; p.avoid_people = False
        p.lanes = 1; p.lane_width = 0.3; p.side_jitter = 0.0; p.personal_space = 0.9

        def pass_gap():
            gaps = []
            for f in range(1, 120, 2):
                sc.frame_set(f)
                dg = bpy.context.evaluated_depsgraph_get()
                pts = [(i.matrix_world.translation.copy(), i.matrix_world.to_3x3().col[1].x) for i in dg.object_instances
                       if i.is_instance and i.parent and i.parent.name == ob.name]
                del dg
                a = [q for q, fx in pts if fx > 0]
                b = [q for q, fx in pts if fx < 0]
                gaps += [abs(qa.y - qb.y) for qa in a for qb in b if abs(qa.x - qb.x) < 0.25]
            return min(gaps)
        p.avoid_walkers = False
        self.assertLess(pass_gap(), 0.4)
        p.avoid_walkers = True
        self.assertGreater(pass_gap(), 0.6)

        # an open path: people walk past the end, then come back in past the other end
        p.past_ends = 2.0
        xs = []
        for f in range(1, 240, 4):
            sc.frame_set(f)
            dg = bpy.context.evaluated_depsgraph_get()
            xs += [i.matrix_world.translation.x for i in dg.object_instances
                   if i.is_instance and i.parent and i.parent.name == ob.name]
            del dg
        self.assertGreater(max(xs), 15.5)
        self.assertLess(max(xs), 17.1)
        self.assertLess(min(xs), -15.5)
        self.assertGreater(min(xs), -17.1)


def foot_slide(ob, frames):
    """Median sideways slip (metres per frame) of vertices touching the ground, over all walkers."""
    import numpy as np
    sc = bpy.context.scene
    last, slips = {}, []
    for f in frames:
        sc.frame_set(f)
        dg = bpy.context.evaluated_depsgraph_get()
        now = {}
        for i in dg.object_instances:
            if i.is_instance and i.parent and i.parent.name == ob.name:
                me = i.object.original.data
                co = np.empty(len(me.vertices) * 3, np.float32); me.vertices.foreach_get("co", co)
                co = co.reshape(-1, 3)
                m = np.array(i.matrix_world)
                w = co @ m[:3, :3].T + m[:3, 3]
                now[tuple(i.persistent_id)] = w
        del dg
        for k, w in now.items():
            if k in last and len(last[k]) == len(w):
                low = (w[:, 2] < 0.025) & (last[k][:, 2] < 0.025)
                if low.sum() > 10:
                    d = np.linalg.norm((w[low] - last[k][low])[:, :2], axis=1)
                    slips.append(float(np.median(d)))
        last = now
    return float(np.median(slips)) if slips else None


class FootTest(unittest.TestCase):
    @unittest.skipUnless(HAVE, "Anima files not installed")
    def test_feet_stay_planted(self):
        import viz_people_browser as B
        import viz_people_library as L
        import viz_people_paths as PP
        import viz_people
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        sc.render.fps = 30
        cd = bpy.data.curves.new("p", 'CURVE'); cd.dimensions = '3D'
        sp = cd.splines.new('POLY'); sp.points.add(1)
        sp.points[0].co = (-20, 0, 0, 1); sp.points[1].co = (20, 0, 0, 1)
        curve = bpy.data.objects.new("p", cd); sc.collection.objects.link(curve)
        entry = {"id": "test_foot_man", "key": "cman_foot", "kind": "rigged", "format": "y", "source": "Test",
                 "root": os.path.dirname(MODEL), "folder": os.path.dirname(MODEL), "files": {"render": MODEL}}
        walk = {"id": "clip:test_walk", "name": "Walk_Default", "kind": "anima", "path": os.path.join(CLIPS, "Walk_Default.y"),
                "group": "Anima"}
        B.convert(bpy.context, entry)
        os.remove(os.path.join(L.library_dir(), entry["id"] + ".blend"))
        walker = PP.make_walker(bpy.context, entry, walk)
        prog = bpy.data.objects.get(walker.get("people_progress", ""))
        self.assertIsNotNone(prog)
        xs = [v.co.x for v in prog.data.vertices]
        self.assertTrue(all(b >= a for a, b in zip(xs, xs[1:])))           # never walks backwards
        self.assertAlmostEqual(walker["people_stride"], xs[-1], places=4)
        ob = PP.new_path(bpy.context, curve, None, auto_walkers=False)
        p = ob.people_path
        w = p.walkers.add(); w.collection = walker
        p.direction = 'ALONG'; p.lanes = 1; p.spacing = 4.0; p.side_jitter = 0.0; p.speed = walker["people_speed"] * 1.15
        PP.rebuild(ob)
        locked = foot_slide(ob, range(10, 50))
        # the old way: a steady speed (an even progress table)
        n = int(walker["people_frames"])
        even = [xs[-1] * i / n for i in range(n + 1)]
        prog.data.vertices.foreach_set("co", [c for v in even for c in (v, 0.0, 0.0)]); prog.data.update()
        PP.rebuild(ob)
        steady = foot_slide(ob, range(10, 50))
        print("FOOT SLIDE per frame: locked %.4f m, steady %.4f m" % (locked, steady))
        self.assertLess(locked, 0.004)
        self.assertLess(locked, steady * 0.5)


def make_stairs(n=8, rise=0.17, going=0.28, y0=2.0, width=2.0):
    """One mesh: a floor in front, n - 1 treads and a top landing, climbing along +Y from y0."""
    import bmesh
    bm = bmesh.new()

    def box(x0, x1, y0_, y1, z0, z1):
        vs = [bm.verts.new((x, y, z)) for x in (x0, x1) for y in (y0_, y1) for z in (z0, z1)]
        for f in ((0, 1, 3, 2), (4, 6, 7, 5), (0, 4, 5, 1), (2, 3, 7, 6), (0, 2, 6, 4), (1, 5, 7, 3)):
            bm.faces.new([vs[i] for i in f])
    w = width / 2
    box(-3, 3, y0 - 8, y0, -0.1, 0.0)                                   # floor
    for j in range(1, n):
        box(-w, w, y0 + (j - 1) * going, y0 + j * going, 0.0, j * rise)  # treads
    box(-w, w, y0 + (n - 1) * going, y0 + (n - 1) * going + 2.0, 0.0, n * rise)   # landing
    bm.normal_update()
    me = bpy.data.meshes.new("Stairs"); bm.to_mesh(me); bm.free()
    ob = bpy.data.objects.new("Stairs", me); bpy.context.scene.collection.objects.link(ob)
    return ob


def stair_surface(y, n=8, rise=0.17, going=0.28, y0=2.0, up=True):
    c = y - y0
    if c < 0:
        return 0.0
    j = min(n, int(c // going) + 1)
    return j * rise if up else -j * rise


def stair_surface_np(y, n=8, rise=0.17, going=0.28, y0=2.0):
    import numpy as np
    c = y - y0
    j = np.clip(np.floor(c / going) + 1, 0, n)
    return np.where(c < 0, 0.0, j * rise)


class StairsTest(unittest.TestCase):
    @unittest.skipUnless(HAVE, "Anima files not installed")
    def test_stairs(self):
        import numpy as np
        import viz_people_browser as B
        import viz_people_library as L
        import viz_people_paths as PP
        import viz_people_stairs as ST
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        sc.render.fps = 30
        st = make_stairs()
        bpy.context.view_layer.update()
        info = ST.measure(st)
        self.assertIsNotNone(info)
        self.assertAlmostEqual(info["rise"], 0.17, delta=0.005)
        self.assertAlmostEqual(info["going"], 0.28, delta=0.005)
        self.assertEqual(info["risers"], 8)
        self.assertAlmostEqual(info["floor"], 0.0, delta=0.005)
        self.assertAlmostEqual(info["top"], 7 * 0.28, delta=0.01)
        self.assertAlmostEqual(info["axis"][1], 1.0, delta=0.01)
        st["people_stairs"] = True

        entry = {"id": "test_stairs_man", "key": "cman_stairs", "kind": "rigged", "format": "y", "source": "Test",
                 "root": os.path.dirname(MODEL), "folder": os.path.dirname(MODEL), "files": {"render": MODEL}}
        walk = {"id": "clip:test_walk", "name": "Walk_Default", "kind": "anima", "path": os.path.join(CLIPS, "Walk_Default.y"),
                "group": "Anima"}
        B.convert(bpy.context, entry)
        os.remove(os.path.join(L.library_dir(), entry["id"] + ".blend"))
        walker = PP.make_walker(bpy.context, entry, walk)

        # the stair walks: something rests on a tread at every frame, next to nothing sinks into
        # the stairs, and the walk starts and ends as the person's plain walk (no jump)
        walk_frames = sorted(walker.objects, key=lambda o: o.name)

        def co_of(o):
            c = np.empty(len(o.data.vertices) * 3, np.float32); o.data.vertices.foreach_get("co", c)
            return c.reshape(-1, 3)
        for up in (True, False):
            col = ST.bake_stair_cycle(bpy.context, walker, 0.17, 0.28, up, 8)
            Ps = [v.co.x for v in bpy.data.objects[col["people_P"]].data.vertices]
            obs = sorted(col.objects, key=lambda o: o.name)
            self.assertEqual(len(Ps), len(obs))
            back = [(i, round(a_, 3), round(b_, 3)) for i, (a_, b_) in enumerate(zip(Ps, Ps[1:])) if b_ < a_ - 1e-6]
            self.assertFalse(back, "walks backwards (%s): %s, P object %s, %d values" % (
                "up" if up else "down", back[:6], col["people_P"], len(Ps)))
            sg = 1.0 if up else -1.0
            sunk, total, bad = 0, 0, []
            # the walk clip itself dips a little into flat ground at some frames: allow as much
            tol = max(0.04, 0.01 + max(abs(float(co_of(o)[:, 2].min())) for o in walk_frames))
            for i, o in enumerate(obs):
                co = co_of(o) + np.array([0.0, Ps[i], sg * 0.17 / 0.28 * Ps[i]], np.float32)
                surf = np.array([min(stair_surface(y - 0.015, n=8, y0=0.0, up=up), stair_surface(y + 0.015, n=8, y0=0.0, up=up))
                                 for y in co[:, 1]], np.float32)
                gap = co[:, 2] - surf
                sunk += int((gap < -0.03).sum()); total += len(gap)
                if abs(float(gap.min())) >= tol:
                    bad.append((i, round(float(gap.min()), 3), round(float(co[int(gap.argmin()), 1]), 2)))
            print("STAIRS BAD", "up" if up else "down", bad)
            self.assertFalse(bad, "frames float or sink (%s)" % ("up" if up else "down"))
            for which, i, ph in (("start", 0, col["people_phase_in"]), ("end", len(obs) - 1, col["people_phase_out"])):
                if which == "end" and "people_periodic" in col and False:
                    continue
                flat = co_of(walk_frames[int(round(ph)) % len(walk_frames)])
                mine = co_of(obs[i]) + np.array([0.0, 0.0, sg * 0.17 / 0.28 * Ps[i] - (8 * 0.17 * sg if which == "end" else 0.0)], np.float32)
                off = float(np.abs(mine - flat).max())
                print("STAIRS %s %s: %.3f m from the plain walk" % ("up" if up else "down", which, off))
                self.assertLess(off, 0.06)
            print("STAIRS %s: %d frames, %.2f m/s, sunk %.3f%%" % ("up" if up else "down", len(obs), col["people_speed"],
                                                              100.0 * sunk / total))
            self.assertLess(sunk / total, 0.01)

        # a path over the stairs: people climb and descend, feet on the treads
        cd = bpy.data.curves.new("p", 'CURVE'); cd.dimensions = '3D'
        sp = cd.splines.new('POLY'); sp.points.add(1)
        sp.points[0].co = (0, -4, 0, 1); sp.points[1].co = (0, 5.5, 0, 1)
        curve = bpy.data.objects.new("p", cd); sc.collection.objects.link(curve)
        ob = PP.new_path(bpy.context, curve, st, auto_walkers=False)
        p = ob.people_path
        w = p.walkers.add(); w.collection = walker
        p.lanes = 1; p.lane_width = 0.5; p.spacing = 2.5; p.side_jitter = 0.0
        PP.rebuild(ob)
        self.assertEqual(ob["people_stairs_n"], 1)
        seen = {"up": 0, "down": 0}
        for f in range(1, 120, 3):
            sc.frame_set(f)
            dg = bpy.context.evaluated_depsgraph_get()
            for inst in dg.object_instances:
                if not (inst.is_instance and inst.parent and inst.parent.name == ob.name):
                    continue
                name = inst.object.original.name
                me = inst.object.original.data
                co = np.empty(len(me.vertices) * 3, np.float32); me.vertices.foreach_get("co", co)
                mw = np.array(inst.matrix_world)
                wco = co.reshape(-1, 3) @ mw[:3, :3].T + mw[:3, 3]
                surf = np.minimum(stair_surface_np(wco[:, 1] - 0.015), stair_surface_np(wco[:, 1] + 0.015))
                gap = float((wco[:, 2] - surf).min())        # something touches the stairs, nothing sinks in
                if "stairs up" in name or "stairs down" in name:
                    seen["up" if "stairs up" in name else "down"] += 1
                self.assertLess(abs(gap), max(0.05, tol + 0.005), "%s at frame %d: closest point %.3f from the stairs" % (name, f, gap))
            del dg
        print("STAIRS on the path:", seen)
        self.assertGreater(seen["up"], 3)
        self.assertGreater(seen["down"], 3)


class AreaTest(unittest.TestCase):
    @unittest.skipUnless(HAVE, "Anima files not installed")
    def test_area(self):
        import viz_people_browser as B
        import viz_people_library as L
        import viz_people_places as A
        from mathutils import Vector
        bpy.ops.wm.read_factory_settings(use_empty=True)
        sc = bpy.context.scene
        sc.render.fps = 30
        bpy.ops.mesh.primitive_plane_add(size=12)
        area = bpy.context.object
        bpy.ops.mesh.primitive_cube_add(size=1, location=(3, 3, 0.25))
        box = bpy.context.object
        clear = bpy.data.collections.new("clear"); clear.objects.link(box)
        seats = bpy.data.collections.new("seats"); sc.collection.children.link(seats)
        for i in range(2):
            e = bpy.data.objects.new("seat", None); e.location = (-3 + i, -4, 0.45); seats.objects.link(e)
        bpy.context.view_layer.update()
        entry = {"id": "test_area_man", "key": "cman_area_test", "kind": "rigged", "format": "y", "source": "Test",
                 "root": os.path.dirname(MODEL), "folder": os.path.dirname(MODEL), "files": {"render": MODEL}}
        clip = lambda n: {"id": "clip:" + n, "name": n, "kind": "anima", "path": os.path.join(CLIPS, n + ".y"), "group": "Anima"}
        B.convert(bpy.context, entry)
        os.remove(os.path.join(L.library_dir(), entry["id"] + ".blend"))
        stand = A.make_actor(bpy.context, entry, clip("emo0001-Idle_01"), "STAND", frames=20, step=2)
        sit = A.make_actor(bpy.context, entry, clip("emo0005-Sit_Loop_Male"), "SIT", frames=20, step=2)
        self.assertEqual(stand["people_frames"], 20)
        self.assertLess(sit["people_hip_z"], 0.75)            # sitting hips are low
        ob = A.new_area(bpy.context, area, seats=seats, auto=False)
        for c in (stand, sit):
            a = ob.people_area.actors.add(); a.collection = c
        ob.people_area.keep_clear = clear
        ob.people_area.density = 20.0                          # rebuilds: 144 m2 -> 28 people + 2 seated
        self.assertEqual(ob["people_count"], 30)
        me = ob.data
        snap = [d.value for d in me.attributes["snap"].data]
        zoff = [d.value for d in me.attributes["zoff"].data]
        self.assertEqual(snap.count(0.0), 2)
        for i, v in enumerate(me.vertices):
            if snap[i] > 0.5:
                self.assertFalse(2.3 <= v.co.x <= 3.7 and 2.3 <= v.co.y <= 3.7, "someone stands in the box")
            else:
                # the seated person's seat (hips minus a little) is at the seat marker's height
                self.assertAlmostEqual(zoff[i] + sit["people_hip_z"] - 0.09, 0.45, delta=0.01)
        sc.frame_set(33)
        dg = bpy.context.evaluated_depsgraph_get()
        n = sum(1 for i in dg.object_instances if i.is_instance and i.parent and i.parent.name == ob.name)
        del dg
        self.assertEqual(n, 30)


class LibraryTest(unittest.TestCase):
    """Scanning, pairing, texture finding, unit fixing and building, on a generated test person."""

    def setUp(self):
        import tempfile
        bpy.ops.wm.read_factory_settings(use_empty=True)
        self.tmp = tempfile.mkdtemp(prefix="bvz_people_")
        d = os.path.join(self.tmp, "Vendor", "rp_test_posed_001_MAX")
        os.makedirs(os.path.join(d, "tex"))
        # a 180 cm tall box person saved in centimetres, Y up, in two detail levels
        for k in ("100k", "30k"):
            with open(os.path.join(d, "rp_test_posed_001_%s.obj" % k), "w") as f:
                for x in (-20, 20):
                    for y in (0, 180):
                        for z in (-10, 10):
                            f.write("v %d %d %d\n" % (x, y, z))
                f.write("vt 0 0\nvt 1 0\nvt 1 1\nvt 0 1\n")
                for a, b, c, e in ((1, 2, 4, 3), (5, 7, 8, 6), (1, 5, 6, 2), (3, 4, 8, 7), (1, 3, 7, 5), (2, 6, 8, 4)):
                    f.write("f %d/1 %d/2 %d/3 %d/4\n" % (a, b, c, e))
        img = bpy.data.images.new("t", 8, 8)
        for name in ("rp_test_posed_001_dif.png", "rp_test_posed_001_norm.png", "other_person_dif.png"):
            img.filepath_raw = os.path.join(d, "tex", name); img.file_format = 'PNG'; img.save()
        with open(os.path.join(d, "not_a_person_grill_100k.obj"), "w") as f:
            f.write("v 0 0 0\nv 0 30000 0\nv 100 0 0\nf 1 2 3\n")
        self.root = os.path.join(self.tmp, "Vendor")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_build(self):
        import viz_people_library as L
        people, clips, skipped = L.scan([self.root])
        keys = {e["key"]: e for e in people}
        self.assertIn("rp_test_posed_001", keys)
        e = keys["rp_test_posed_001"]
        self.assertTrue(e["files"]["render"].endswith("_100k.obj"))
        self.assertTrue(e["files"]["proxy"].endswith("_30k.obj"))
        tex = L.find_textures(e)
        self.assertTrue(tex["D"].endswith("rp_test_posed_001_dif.png"))
        self.assertTrue(tex["N"].endswith("rp_test_posed_001_norm.png"))
        lib = os.path.join(self.tmp, "lib")
        os.makedirs(lib)
        rep = L.build_library([self.root], lib, only_new=False)
        built = {b["id"]: b for b in rep["built"]}
        b = built["vendor_rp_test_posed_001"]
        self.assertAlmostEqual(b["height"], 1.8, delta=0.02)       # centimetres and Y-up fixed
        self.assertTrue(os.path.exists(os.path.join(lib, "vendor_rp_test_posed_001.blend")))
        self.assertTrue(os.path.exists(os.path.join(lib, "blender_assets.cats.txt")))
        self.assertIn("vendor_not_a_person_grill", [f[0] for f in rep["failed"]])
        bpy.ops.wm.read_factory_settings(use_empty=True)
        with bpy.data.libraries.load(os.path.join(lib, "vendor_rp_test_posed_001.blend"), assets_only=True) as (src, dst):
            self.assertEqual(list(src.collections), ["rp_test_posed_001"])

    def test_texture_size(self):
        """Big textures get a smaller copy once (kept in a cache); Full points back at the original."""
        import viz_people_library as L
        src = os.path.join(self.tmp, "big_dif.jpg")
        img = bpy.data.images.new("big", 512, 256)
        img.filepath_raw = src; img.file_format = 'JPEG'; img.save()
        bpy.data.images.remove(img)
        small = L.sized_texture(src, 128)
        try:
            self.assertNotEqual(small, src)
            self.assertTrue(small.endswith(".jpg"))
            chk = bpy.data.images.load(small, check_existing=False)
            self.assertEqual(tuple(chk.size), (128, 64))
            bpy.data.images.remove(chk)
            self.assertEqual(L.sized_texture(src, 128), small)          # made once, then reused
            self.assertEqual(L.sized_texture(src, 1024), src)           # already small enough
            im = bpy.data.images.load(src)
            self.assertEqual(L.fit_images([im], "128"), 1)
            self.assertEqual(os.path.normcase(bpy.path.abspath(im.filepath)), os.path.normcase(small))
            self.assertEqual(L.fit_images([im], "128"), 0)
            self.assertEqual(L.fit_images([im], "FULL"), 1)
            self.assertEqual(os.path.normcase(bpy.path.abspath(im.filepath)), os.path.normcase(os.path.normpath(src)))
        finally:
            if os.path.exists(small) and small != src:
                os.remove(small)

    def test_max_listing(self):
        """.max people are listed once (versions and renderer copies folded), with their picture."""
        import viz_people_library as L
        d = os.path.join(self.root, "Max people")
        os.makedirs(d)
        for n in ("10001_w_Ann.max", "10001_w_Ann-2.max", "10001_w_Ann-V-Ray-2.max", "Ann_scene_all.max",
                  "rp_test_posed_001_100k.max"):
            open(os.path.join(d, n), "w").close()
        img = bpy.data.images.new("t", 8, 8)
        img.filepath_raw = os.path.join(d, "10001_w_Ann.max.jpg"); img.file_format = 'JPEG'; img.save()
        people, clips, skipped = L.scan([self.root])
        maxes = [e for e in people if e["format"] == "max"]
        self.assertEqual([e["key"] for e in maxes], ["10001_w_Ann"])     # the OBJ person is not listed again
        self.assertTrue(L.find_thumbnail(maxes[0]).endswith("10001_w_Ann.max.jpg"))


if __name__ == "__main__":
    sys.argv = [__file__] + (sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    r = unittest.main(exit=False).result
    print("PEOPLE_TESTS", "OK" if r.wasSuccessful() else "FAILED", len(r.failures), len(r.errors), len(r.skipped))
