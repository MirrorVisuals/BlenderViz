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


if __name__ == "__main__":
    sys.argv = [__file__] + (sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    r = unittest.main(exit=False).result
    print("PEOPLE_TESTS", "OK" if r.wasSuccessful() else "FAILED", len(r.failures), len(r.errors), len(r.skipped))
