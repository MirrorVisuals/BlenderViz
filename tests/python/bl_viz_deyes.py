# SPDX-FileCopyrightText: 2027 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
BlenderViz DEYES: the frames hold what DEYES reads, motion leads to where a surface was, scene unchanged.

./blender.bin --background --factory-startup --python tests/python/bl_viz_deyes.py

DEYES itself is a separate download. The test that runs it is skipped unless VIZ_DEYES_DIR is its folder.
"""

import json
import os
import sys
import tempfile
import unittest

import bpy
import numpy as np
import OpenImageIO as oiio

import viz_deyes
from viz_deyes import run


def read(path):
    image = oiio.ImageInput.open(path)
    channels = {}
    part = 0
    while image.seek_subimage(part, 0):
        spec = image.spec()
        pixels = image.read_image(part, 0, 0, spec.nchannels, "float").reshape(spec.height, spec.width, -1)
        names = spec.channelnames
        prefix = spec.getattribute("name") or ""
        for i, name in enumerate(names):
            channels[name if "." in name else prefix + "." + name] = pixels[..., i]
        part += 1
    image.close()
    return channels


def key(ob, path, frames):
    for frame, value in frames:
        setattr(ob, path, value)
        ob.keyframe_insert(path, frame=frame)
    for curve in ob.animation_data.action.layers[0].strips[0].channelbags[0].fcurves:
        for point in curve.keyframe_points:
            point.interpolation = 'LINEAR'


def scene_state():
    scene = bpy.context.scene
    return (
        sorted(ob.name for ob in bpy.data.objects), [ob.pass_index for ob in bpy.data.objects],
        len(bpy.data.node_groups), scene.cycles.samples, scene.cycles.use_denoising, scene.frame_current,
        scene.render.filepath, scene.render.use_compositing, bpy.context.view_layer.use_pass_vector, bpy.data.filepath)


class DeyesTest(unittest.TestCase):
    def setUp(self):
        bpy.ops.wm.read_factory_settings(use_empty=True)
        scene = self.scene = bpy.context.scene
        scene.render.engine = 'CYCLES'
        scene.cycles.device = 'CPU'
        scene.render.resolution_x, scene.render.resolution_y = 320, 192
        scene.frame_start, scene.frame_end = 1, 3
        scene.world = bpy.data.worlds.new("World")
        scene.world.color = (0.4, 0.5, 0.7)
        bpy.ops.mesh.primitive_plane_add(size=12)
        bpy.ops.mesh.primitive_cube_add(size=1.4, location=(0, 0, 0.8))
        self.cube = bpy.context.object
        key(self.cube, "location", ((0, (-0.6, 0, 0.8)), (4, (0.6, -0.8, 0.8))))
        key(self.cube, "rotation_euler", ((0, (0, 0, 0)), (4, (0, 0, 0.6))))
        bpy.ops.object.camera_add(location=(0, -7, 2.6), rotation=(1.3, 0, 0))
        scene.camera = camera = bpy.context.object
        camera.data.shift_x, camera.data.shift_y = 0.06, -0.04
        key(camera, "location", ((0, (-0.3, -7.2, 2.6)), (4, (0.3, -6.6, 2.7))))
        key(camera, "rotation_euler", ((0, (1.3, 0, -0.03)), (4, (1.32, 0, 0.05))))
        bpy.ops.object.light_add(type='SUN', rotation=(0.6, 0.3, 0))
        scene.frame_set(1)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        scene.viz_deyes.directory = self.temp.name

    def render(self, samples=4):
        folder = os.path.join(self.temp.name, "frames")
        viz_deyes._render(self.scene, bpy.context.view_layer, samples, folder, 3)
        infos, layers = {}, {}
        for f in run.frame_numbers(folder):
            with open(os.path.join(folder, "frame_%04d.json" % f), encoding="utf-8") as fh:
                infos[f] = json.load(fh)
            layers[f] = run.layers_of(read(os.path.join(folder, "frame_%04d.exr" % f)))
        return folder, infos, layers

    def test_motion(self):
        """Motion and depth against the real path of the surfaces, with a moving object and camera."""
        _folder, infos, layers = self.render()
        self.assertEqual(sorted(infos), [1, 2, 3])
        now, info, before = layers[2], infos[2], infos[1]
        out = run.buffers(now, info, before)
        h, w = now["Depth"].shape
        self.assertEqual((h, w), (192, 320))
        index = np.rint(now["Object"]).astype(int)
        cube = index == self.cube.pass_index
        ground = (index > 0) & ~cube
        sky = now["Depth"] >= run.SKY
        for name, mask in (("cube", cube), ("ground", ground), ("sky", sky)):
            self.assertGreater(mask.sum(), 1500, name)
        self.assertEqual(list(info["moves"]), [str(self.cube.pass_index)])

        place = now["Position"].reshape(3, -1).astype(float)
        move = np.array(info["moves"][str(self.cube.pass_index)])
        then = np.where(cube.reshape(-1), move[:3, :3] @ place + move[:3, 3:], place)
        size = np.array([[h], [w]])
        real = ((run._project(before, then) - run._project(info, place)) * size).reshape(2, h, w)
        rows, columns = np.mgrid[0:h, 0:w] + 0.5
        here = (run._project(info, place) * size).reshape(2, h, w)
        for mask in (cube, ground):      # The projection itself: a surface is seen where it is.
            self.assertLess(np.median(np.abs(here - np.stack([rows, columns]))[:, mask]), 0.5)
            self.assertGreater(np.abs(real[:, mask]).max(), 1.0)
            self.assertLess(np.median(np.abs(out["motion"] - real)[:, mask]), 0.02)
        # A wrong camera or object would be far away from that: the two move differently.
        self.assertGreater(abs(np.median(real[1][cube]) - np.median(real[1][ground])), 1.0)

        distance = np.linalg.norm(then - np.array(before["matrix"])[:3, 3:], axis=0).reshape(h, w)
        np.testing.assert_allclose(out["prev_depth"][0][~sky], np.log1p(1 / distance)[~sky], rtol=1e-4)
        self.assertEqual(float(np.abs(out["depth"][0][sky]).max()), 0.0)
        # The sky follows the turn of the camera, less than a pixel away from a far surface.
        self.assertGreater(np.abs(out["motion"][1][sky]).mean(), 1.0)
        self.assertLess(np.ptp(out["motion"][1][sky]), 3.0)

        self.assertEqual(float(np.abs(run.buffers(now, info)["motion"]).max()), 0.0)
        normal = out["normal"]
        self.assertLess(abs(np.median(np.linalg.norm(normal, axis=0)[ground]) - 1), 0.02)
        self.assertGreater(np.median(normal[2][ground]), 0.9)      # The ground looks up.
        self.assertGreater(np.median(out["diffuse"][:, ground]), 0.5)

    def test_shots_and_overwrite(self):
        folder, infos, _layers = self.render(1)
        self.assertEqual(run.shots([1, 2, 3], infos), [[1, 2, 3]])
        self.assertEqual(run.shots([1, 3], infos), [[1], [3]])
        cut = {**infos, 3: {**infos[3], "camera": "Other"}}
        self.assertEqual(run.shots([1, 2, 3], cut), [[1, 2], [3]])
        # Overwrite off: a missing frame is rendered, with the same motion as before. Frames out of range go.
        os.remove(os.path.join(folder, "frame_0002.json"))
        kept = os.path.join(folder, "frame_0001.exr")
        stamp = os.stat(kept).st_mtime_ns
        open(os.path.join(folder, "frame_0009.exr"), "w").close()
        self.scene.render.use_overwrite = False
        _folder, again, _layers = self.render(1)
        self.assertEqual(os.stat(kept).st_mtime_ns, stamp)
        self.assertFalse(os.path.exists(os.path.join(folder, "frame_0009.exr")))
        for a, b in zip(infos[2]["moves"].values(), again[2]["moves"].values(), strict=True):
            np.testing.assert_allclose(a, b, atol=1e-6)

    def test_checks(self):
        self.assertIsNone(viz_deyes.problem(self.scene))
        self.scene.camera.data.type = 'ORTHO'
        self.assertIn("perspective", viz_deyes.problem(self.scene))
        self.scene.camera.data.type = 'PERSP'
        self.scene.frame_step = 2
        self.assertIn("frame step", viz_deyes.problem(self.scene))
        self.scene.frame_step = 1
        self.scene.render.use_motion_blur = True
        self.assertEqual(len(viz_deyes.notes(self.scene)), 1)
        with self.assertRaises(viz_deyes.DeyesError):
            viz_deyes.find_deyes("", "default")
        with self.assertRaises(viz_deyes.DeyesError):
            viz_deyes.find_deyes(self.temp.name, "default")

    @unittest.skipUnless(os.environ.get("VIZ_DEYES_DIR"), "VIZ_DEYES_DIR is not set")
    def test_denoise(self):
        """The whole way: cleaner than the render, scene unchanged, and once more without rendering."""
        finder = viz_deyes.find_deyes
        viz_deyes.find_deyes = lambda _folder, model: finder(os.environ["VIZ_DEYES_DIR"], model)
        self.addCleanup(setattr, viz_deyes, "find_deyes", finder)
        self.scene.viz_deyes.samples = 4
        self.scene.viz_deyes.model = 'interactive'
        before = scene_state()
        self.assertEqual(bpy.ops.render.viz_deyes(), {'FINISHED'})
        self.assertEqual(scene_state(), before)
        out = self.temp.name
        for folder, name in (("denoised", "deyes_%04d.exr"), ("png", "deyes_%04d.png")):
            self.assertEqual(sorted(os.listdir(os.path.join(out, folder))), [name % f for f in (1, 2, 3)])

        def picture(path):
            image = bpy.data.images.load(path)
            image.colorspace_settings.name = 'Non-Color'
            pixels = np.array(image.pixels[:], dtype=np.float32).reshape(192, 320, -1)[..., :3]
            bpy.data.images.remove(image)
            return pixels

        noisy = run.layers_of(read(os.path.join(out, "frames", "frame_0003.exr")))["Color"].transpose(1, 2, 0)[::-1]
        clean = picture(os.path.join(out, "denoised", "deyes_0003.exr"))
        self.assertAlmostEqual(float(clean.mean() / noisy.mean()), 1.0, delta=0.05)
        rough = [float(np.abs(np.diff(p[10:40, 40:280], axis=1)).mean()) for p in (noisy, clean)]
        self.assertLess(rough[1], rough[0] * 0.5)
        os.remove(os.path.join(out, "denoised", "deyes_0002.exr"))
        self.assertEqual(bpy.ops.render.viz_deyes(render=False), {'FINISHED'})
        self.assertEqual(len(os.listdir(os.path.join(out, "denoised"))), 3)


if __name__ == "__main__":
    sys.argv = [__file__] + (sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])
    unittest.main()
