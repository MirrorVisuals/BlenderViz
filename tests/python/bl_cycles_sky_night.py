# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Sky Texture night sky (BlenderViz): stars, Milky Way, moon and aurora.
# ./blender.bin --background --factory-startup --python tests/python/bl_cycles_sky_night.py
import math
import os
import sys
import bpy

failures = []


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg)
    if not cond:
        failures.append(msg)


bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.engine = 'CYCLES'
scene.cycles.device = 'CPU'
scene.cycles.use_denoising = False
scene.cycles.use_adaptive_sampling = False
scene.render.resolution_x = WIDTH = 96
scene.render.resolution_y = HEIGHT = 72
scene.render.image_settings.file_format = 'OPEN_EXR'
scene.render.image_settings.color_depth = '32'
scene.render.use_compositing = False
cam = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
scene.collection.objects.link(cam)
scene.camera = cam

bpy.ops.mesh.primitive_plane_add(size=1000)
ground = bpy.context.object
material = bpy.data.materials.new("White")
bsdf = material.node_tree.nodes['Principled BSDF']
bsdf.inputs['Base Color'].default_value = (0.8, 0.8, 0.8, 1.0)
bsdf.inputs['Roughness'].default_value = 1.0
bsdf.inputs['Specular IOR Level'].default_value = 0.0
ground.data.materials.append(material)


def render(pitch, samples=4, lens=24, yaw=0.0):
    cam.location = (0, 0, 1.7)
    cam.rotation_euler = (math.radians(90 + pitch), 0, math.radians(-yaw))
    cam.data.lens = lens
    scene.cycles.samples = samples
    path = os.path.join(bpy.app.tempdir, "sky_night_%d.exr" % render.count)
    render.count += 1
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(path)
    px = list(image.pixels)
    bpy.data.images.remove(image)
    return px


render.count = 0


def mean(px, channel=None):
    if channel is None:
        return sum(mean(px, c) for c in range(3)) / 3
    return sum(px[channel::4]) / (len(px) // 4)


def difference(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def finite(px):
    return all(math.isfinite(v) and v >= 0.0 for v in px)


print("Settings")
check(bpy.ops.cycles.world_night_sky_add.poll(), "Add Night Sky is available")
bpy.ops.cycles.world_night_sky_add()
sky = next(n for n in scene.world.node_tree.nodes if n.bl_idname == "ShaderNodeTexSky")
check(sky.use_night and sky.use_stars and sky.use_moon, "night with stars and a moon")
check(not sky.use_milky_way and not sky.use_aurora, "Milky Way and aurora are optional")
check(not scene.world.node_tree.nodes.new("ShaderNodeTexSky").use_night, "a new sky has no night")

print("Off: the sky is as before")
sky.sun_elevation = math.radians(30.0)
sky.use_night = False
day = render(35)
sky.use_aurora = sky.use_milky_way = True
check(difference(day, render(35)) == 0.0, "its settings change nothing while it is off")
sky.use_aurora = sky.use_milky_way = False

print("Night and dusk")
sky.use_night = True
sky.use_moon = False
dark = render(35)
check(finite(dark) and mean(dark) < 0.01 * mean(day), "Hide Sun: dark with the sun setting at 30 degrees")
check(max(dark) > 20.0 * mean(dark), "stars stand out")
sky.use_night_sun_down = False
check(difference(day, render(35)) < 1e-4 * mean(day), "without Hide Sun no stars by day")
sky.sun_elevation = math.radians(-20.0)
check(max(render(35)) > 0.2, "stars when the sun is 20 degrees down")
sky.use_night_sun_down = True

print("Stars are sharp, and do not add noise to the light")
sky.night_glow = 0.0
ground_light = mean(render(-60, 16))
check(ground_light < 1e-6, "stars alone do not light the ground (%g)" % ground_light)
sky.night_glow = 1.0

print("Moon")
sky.use_stars = False
no_moon = mean(render(-60, 32))
sky.use_moon = True
sky.moon_elevation = math.radians(45.0)
sky.moon_rotation = math.radians(90.0)
lit = render(-60, 32)
full = mean(lit)
check(full > 10.0 * no_moon, "the moon lights the ground (%.4f, without %.4f)" % (full, no_moon))
spread = max(lit[1::4]) / (sum(lit[1::4]) / (len(lit) // 4))
check(spread < 1.6, "evenly, without fireflies (brightest pixel %.2f x the mean)" % spread)
sky.moon_size = math.radians(4.0)
check(abs(mean(render(-60, 32)) / full - 1.0) < 0.04, "a larger moon gives the same light")
sky.moon_phase = 0.25
half = mean(render(-60, 32))
check(0.2 < half / full < 0.6, "a half moon gives less (%.2f)" % (half / full))
sky.moon_phase = 0.5
face = render(45, 16, lens=400, yaw=90)
check(finite(face) and 0.2 < max(face) < 6.0, "the moon itself is not blown out (%.2f)" % max(face))
def patch(px, u, v, size=3):
    """Average green around a point of the disc (-1..1, v up); the disc is 4 degrees wide."""
    radius = math.tan(math.radians(2.0)) * 400 / 36 * WIDTH
    cx, cy = WIDTH / 2 + u * radius, HEIGHT / 2 + v * radius
    return sum(px[(int(cy + j) * WIDTH + int(cx + i)) * 4 + 1]
               for j in range(-size, size + 1) for i in range(-size, size + 1)) / (2 * size + 1) ** 2


check(patch(face, -0.23, 0.53) < 0.75 * patch(face, 0.1, -0.6),
      "its dark seas are in the north-west, bright highlands in the south")
sky.moon_phase = 0.25
quarter = render(45, 16, lens=400, yaw=90)
left = right = 0.0
for y in range(HEIGHT):
    for x in range(WIDTH):
        value = quarter[(y * WIDTH + x) * 4 + 1]
        if x < WIDTH // 2:
            left += value
        else:
            right += value
check(right > 3.0 * left, "first quarter: lit on the right")
def around(px, x0, y0, size=6):
    return sum(px[(y * WIDTH + x) * 4 + 1]
               for y in range(y0, y0 + size) for x in range(x0, x0 + size)) / size ** 2
dark_side, corner = patch(quarter, -0.5, 0.0), around(quarter, 0, HEIGHT - 6)
check(corner > 0.0 and dark_side > 0.95 * corner,
      "its dark side is not darker than the sky around it (%.5f, %.5f)" % (dark_side, corner))
sky.moon_phase = 0.5
sky.moon_size = math.radians(0.53)

print("The moon's shadow falls away from it")
bpy.ops.mesh.primitive_cube_add(size=2, location=(0, 8, 1))
cube = bpy.context.object
ground.hide_render = False
cam.data.type = 'ORTHO'
cam.data.ortho_scale = 12


def light_at(x):
    cam.location = (x, 8, 50)
    cam.rotation_euler = (0, 0, 0)
    cam.data.ortho_scale = 0.4
    scene.cycles.samples = 16
    path = os.path.join(bpy.app.tempdir, "sky_night_spot_%d.exr" % render.count)
    render.count += 1
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(path)
    px = list(image.pixels)
    bpy.data.images.remove(image)
    return mean(px)


east, west = light_at(1.8), light_at(-1.8)
check(east > 2.0 * west, "moon in the east (+X): shadow to the west (%.4f, %.4f)" % (east, west))
cam.data.type = 'PERSP'
bpy.data.objects.remove(cube)

print("Clouds in moonlight")
sky.use_stars = True
sky.use_cumulus = True
sky.cumulus_coverage = 1.0
cloudy = render(35, 4)
check(finite(cloudy) and mean(cloudy) > 0.005, "cumulus are lit by the moon (%.4f)" % mean(cloudy))
sky.moon_strength = 0.0
check(mean(render(35, 4)) < 0.2 * mean(cloudy), "and dark without it")
sky.moon_strength = 1.0
sky.use_cumulus = False

print("Milky Way and aurora")
sky.use_moon = False
sky.use_stars = False
plain = render(35)
sky.use_milky_way = True
milky = render(35)
check(finite(milky) and mean(milky) > 1.3 * mean(plain), "the Milky Way shows")
sky.use_milky_way = False
sky.use_aurora = True
sky.aurora_amount = 0.8
sky.aurora_red = 0.0
scene.frame_set(1)
aurora = render(35, 16)
check(finite(aurora) and mean(aurora) > 2.0 * mean(plain), "the aurora shows")
check(mean(aurora, 1) > 1.5 * mean(aurora, 0), "it is green")
check(mean(render(-60, 32)) > 1.2 * no_moon, "it lights the ground")
scene.frame_set(241)
check(difference(aurora, render(35, 16)) > 0.1 * mean(aurora), "it moves with the scene time")
sky.aurora_speed = 0.0
still = render(35, 16)
scene.frame_set(1)
check(difference(still, render(35, 16)) == 0.0, "Speed 0: still")

print("Save and load")
sky.moon_phase = 0.3
path = os.path.join(bpy.app.tempdir, "night.blend")
name = sky.name
bpy.ops.wm.save_as_mainfile(filepath=path)
bpy.ops.wm.open_mainfile(filepath=path)
sky = bpy.context.scene.world.node_tree.nodes[name]
check(sky.use_night and sky.use_aurora and abs(sky.moon_phase - 0.3) < 1e-6, "settings are kept")

print("RESULT: " + ("ALL PASSED" if not failures else "%d FAILED" % len(failures)))
sys.exit(1 if failures else 0)
