# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: Apache-2.0

# Sky Loop (BlenderViz): after Loop Length frames the clouds and the aurora are back where they
# were, in Cycles and EEVEE, and the step into the next loop is no bigger than any other.
# EEVEE needs a GPU:
# ./blender.bin --background --factory-startup --python tests/python/bl_sky_loop.py -- [CYCLES|EEVEE]
import math
import os
import sys
import bpy

args = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
ENGINES = [e for e in ("CYCLES", "EEVEE") if not args or e in args]
# Optional "part=i/n": only every n-th case, to run parts at the same time.
PART = next((tuple(int(x) for x in a[5:].split("/")) for a in args if a.startswith("part=")), (0, 1))
failures = []


def check(cond, msg):
    print(("  ok    " if cond else "  FAIL  ") + msg, flush=True)
    if not cond:
        failures.append(msg)


bpy.ops.wm.read_factory_settings(use_empty=True)
scene = bpy.context.scene
scene.render.resolution_x = 96
scene.render.resolution_y = 64
scene.render.image_settings.file_format = 'OPEN_EXR'
scene.render.image_settings.color_depth = '32'
scene.render.use_compositing = False
scene.cycles.device = 'CPU'
scene.cycles.samples = 4
scene.cycles.use_denoising = False
scene.cycles.use_adaptive_sampling = False
scene.eevee.taa_render_samples = 4
scene.render.fps = 24
cam = bpy.data.objects.new("Cam", bpy.data.cameras.new("Cam"))
scene.collection.objects.link(cam)
scene.camera = cam
cam.location = (0, 0, 1.7)
cam.data.lens = 18
scene.world = bpy.data.worlds.new("World")
tree = scene.world.node_tree
background = next(n for n in tree.nodes if n.type == 'BACKGROUND')
sky = None
LOOP = 48


def setup(pitch, **settings):
    global sky
    if sky:
        tree.nodes.remove(sky)
    sky = tree.nodes.new('ShaderNodeTexSky')
    tree.links.new(sky.outputs[0], background.inputs[0])
    sky.use_loop = True
    sky.loop_frames = LOOP
    for name, value in settings.items():
        setattr(sky, name, value)
    cam.rotation_euler = (math.radians(90 + pitch), 0, 0)


def render(engine, frame):
    scene.render.engine = 'BLENDER_EEVEE' if engine == "EEVEE" else 'CYCLES'
    scene.frame_set(frame)
    render.count += 1
    path = os.path.join(bpy.app.tempdir, "sky_loop_%d.exr" % render.count)
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    image = bpy.data.images.load(path)
    px = list(image.pixels)
    bpy.data.images.remove(image)
    return px


render.count = 0


def difference(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / max(sum(a), 1e-9)


R = math.radians
day = dict(sun_elevation=R(35), sun_rotation=R(120))
cases = (
    ("aurora", 30, dict(use_night=True, use_moon=False, use_aurora=True, aurora_speed=20.0)),
    ("cumulus, wind, cross-fade", 20,
     dict(use_cumulus=True, cloud_wind_speed=15.0, cloud_time_lapse=30.0, **day)),
    ("cumulus, wind, repeating sky", 20,
     dict(use_cumulus=True, cloud_wind_speed=15.0, cloud_time_lapse=300.0, loop_wind='REPEAT', **day)),
    ("cumulus, evolution, long loop", 20,
     dict(use_cumulus=True, cumulus_evolution=1.0, cloud_time_lapse=1000.0, **day)),
    ("cumulus, evolution, short loop", 20,
     dict(use_cumulus=True, cumulus_evolution=1.0, cloud_time_lapse=20.0, **day)),
    ("cirrus, wind, cross-fade", 35,
     dict(use_clouds=True, cirrus_wind_speed=30.0, cloud_time_lapse=150.0, **day)),
    ("cirrus, wind, repeating sky", 35,
     dict(use_clouds=True, cirrus_wind_speed=30.0, cloud_time_lapse=100.0, loop_wind='REPEAT', **day)),
)
for engine in ENGINES:
    for name, pitch, settings in cases[PART[0]::PART[1]]:
        print(engine, name, flush=True)
        setup(pitch, **settings)
        first = render(engine, 1)
        second = render(engine, 2)
        middle = render(engine, 1 + LOOP // 2)
        last = render(engine, LOOP)
        again = render(engine, 1 + LOOP)
        d_loop = difference(first, again)
        check(d_loop < 1e-4, "frame %d is frame 1 again (%.6f)" % (1 + LOOP, d_loop))
        check(difference(first, middle) > 0.01, "it moves (%.4f)" % difference(first, middle))
        step = difference(first, second)
        jump = difference(last, again)
        check(jump < 3.0 * step + 1e-3, "no jump into the next loop (%.4f, a step is %.4f)" % (jump, step))

print("Cloud map (Cycles)")
if "CYCLES" in ENGINES and PART[0] == 0:
    maps = os.path.join(os.path.dirname(bpy.app.binary_path), "%d.%d" % bpy.app.version[:2],
                        "scripts", "presets", "cycles", "cloud_maps")
    files = sorted(f for f in os.listdir(maps) if f.endswith(".png")) if os.path.isdir(maps) else []
    if files:
        setup(35, use_clouds=True, cirrus_wind_speed=30.0, cloud_time_lapse=30.0, loop_wind='REPEAT', **day)
        image = bpy.data.images.load(os.path.join(maps, files[0]))
        image.colorspace_settings.is_data = True
        sky.cloud_map = image
        check(difference(render("CYCLES", 1), render("CYCLES", 1 + LOOP)) < 1e-4, "a map loops too")

print("Without a loop nothing changes")
setup(20, use_cumulus=True, cloud_wind_speed=15.0, cloud_time_lapse=30.0, **day)
sky.use_loop = False
for engine in (ENGINES if PART[0] == 0 else ()):
    check(difference(render(engine, 1), render(engine, 1 + LOOP)) > 0.01, engine + ": the clouds go on")

print("RESULT: " + ("ALL PASSED" if not failures else "%d FAILED" % len(failures)))
if failures:
    raise SystemExit(1)
