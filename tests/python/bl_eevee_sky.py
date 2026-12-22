# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# The night sky and the clouds of the Sky Texture in EEVEE against Cycles (BlenderViz).
# Needs a GPU, so it is not a part of the automatic tests.
# ./blender.bin --background --factory-startup --python tests/python/bl_eevee_sky.py
import math
import os
import bpy

failures = []


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg, flush=True)
    if not cond:
        failures.append(msg)


bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.resolution_x = 160
scene.render.resolution_y = 120
scene.render.image_settings.file_format = 'OPEN_EXR'
scene.render.image_settings.color_depth = '32'
scene.render.use_compositing = False
scene.cycles.device = 'CPU'
scene.cycles.samples = 32
scene.cycles.use_denoising = False
scene.eevee.taa_render_samples = 32
cam = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
scene.collection.objects.link(cam)
scene.camera = cam

bpy.ops.mesh.primitive_plane_add(size=1000)
material = bpy.data.materials.new("White")
bsdf = material.node_tree.nodes['Principled BSDF']
bsdf.inputs['Base Color'].default_value = (0.8, 0.8, 0.8, 1.0)
bsdf.inputs['Roughness'].default_value = 1.0
bsdf.inputs['Specular IOR Level'].default_value = 0.0
bpy.context.object.data.materials.append(material)

scene.world = bpy.data.worlds.new("World")
tree = scene.world.node_tree
background = next(n for n in tree.nodes if n.type == 'BACKGROUND')
sky = None


def setup(**settings):
    global sky
    if sky:
        tree.nodes.remove(sky)
    sky = tree.nodes.new('ShaderNodeTexSky')
    tree.links.new(sky.outputs[0], background.inputs[0])
    for name, value in settings.items():
        setattr(sky, name, value)


def render(engine, pitch=20, lens=20, frame=1):
    cam.location = (0, 0, 1.7)
    cam.rotation_euler = (math.radians(90 + pitch), 0, 0)
    cam.data.lens = lens
    scene.render.engine = engine
    scene.frame_set(frame)
    render.count += 1
    path = os.path.join(bpy.app.tempdir, "eevee_sky_%d.exr" % render.count)
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(path)
    px = list(image.pixels)
    bpy.data.images.remove(image)
    return px


render.count = 0


def mean(px):
    return [sum(px[c::4]) / (len(px) // 4) for c in range(3)]


def difference(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / max(sum(a), 1e-9)


def blocks(px, width=160, height=120, size=10):
    """Average of blocks of pixels: noise and single stars do not count."""
    out = []
    for by in range(0, height, size):
        for bx in range(0, width, size):
            for c in range(3):
                out.append(sum(px[(y * width + x) * 4 + c]
                               for y in range(by, by + size) for x in range(bx, bx + size)) / size ** 2)
    return out


R = math.radians
night = dict(use_night=True)
day = dict(sun_elevation=R(30), sun_rotation=R(100))
cases = (
    ("Clear sky by day", day, 25, 0.03),
    ("Milky Way and stars", dict(use_moon=False, use_milky_way=True, **night), 35, 0.12),
    ("Moon", dict(moon_elevation=R(30), moon_rotation=R(70), **night), 35, 0.06),
    ("Aurora", dict(use_moon=False, use_aurora=True, **night), 35, 0.12),
    ("Combed cirrus", dict(use_clouds=True, cloud_style='COMBED', **day), 35, 0.05),
    ("Natural cirrus", dict(use_clouds=True, cloud_style='NATURAL', **day), 35, 0.05),
    ("Natural cirrus, cloudlets", dict(use_clouds=True, cloud_style='NATURAL', cloud_dapple=1.0, **day), 35, 0.05),
    ("Cumulus", dict(use_cumulus=True, **day), 25, 0.06),
    ("Cumulus in moonlight", dict(use_cumulus=True, moon_elevation=R(30), moon_rotation=R(70), **night), 25, 0.10),
)
for name, settings, pitch, limit in cases:
    print(name)
    setup(**settings)
    eevee = render('BLENDER_EEVEE', pitch)
    cycles = render('CYCLES', pitch)
    check(all(math.isfinite(x) for x in eevee), "finite")
    d = difference(blocks(cycles), blocks(eevee))
    check(d < limit, "the sky is the same as in Cycles (%.3f < %.2f)" % (d, limit))

print("Light on the ground")
for name, settings, strength in (
        ("sun", day, 1.0),
        ("sun and clouds", dict(use_clouds=True, use_cumulus=True, **day), 1.0),
        ("full moon", dict(moon_elevation=R(40), moon_rotation=R(70), **night), 1.0),
        ("full moon, brighter background", dict(moon_elevation=R(40), moon_rotation=R(70), **night), 30.0),
        ("half moon", dict(moon_elevation=R(40), moon_rotation=R(70), moon_phase=0.25, **night), 1.0),
        ("large moon", dict(moon_elevation=R(40), moon_rotation=R(70), moon_size=R(5), **night), 1.0)):
    setup(**settings)
    background.inputs['Strength'].default_value = strength
    a, b = mean(render('CYCLES', -60)), mean(render('BLENDER_EEVEE', -60))
    ratio = sum(b) / sum(a)
    check(0.85 < ratio < 1.15, "%s: %.3f of Cycles" % (name, ratio))
background.inputs['Strength'].default_value = 1.0

print("Animation")
setup(use_moon=False, use_aurora=True, **night)
check(difference(blocks(render('BLENDER_EEVEE', 35, frame=1)), blocks(render('BLENDER_EEVEE', 35, frame=250))) > 0.02,
      "the aurora moves")
setup(use_cumulus=True, cloud_wind_speed=40.0, cloud_time_lapse=20.0, **day)
check(difference(blocks(render('BLENDER_EEVEE', 25, frame=1)), blocks(render('BLENDER_EEVEE', 25, frame=250))) > 0.02,
      "the clouds move")

print("RESULT: " + ("ALL PASSED" if not failures else "%d FAILED" % len(failures)))
if failures:
    raise SystemExit(1)
