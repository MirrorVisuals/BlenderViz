# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: the interactive render of the frame buffer in Cycles, checked on screenshots of the
Image Editor: Light Mix, pause, percentage, region, dragging and settings.

Opens a window for about a minute (not for background mode):
blender --factory-startup --window-geometry 100 100 1300 900 --python tests/python/bl_viz_frame_buffer.py
In a large window the screenshots are too slow for the checks while dragging.
Ends with "RESULT: ALL PASSED".
"""

import math
import os
import sys
import tempfile
import time
import traceback

import bpy
import numpy as np

TMP = tempfile.mkdtemp(prefix="viz_frame_buffer_")
failed = []

scene = bpy.context.scene
render = scene.render
layer = bpy.context.view_layer
window = bpy.context.window
area = max(window.screen.areas, key=lambda a: a.width * a.height)
cube = bpy.data.objects["Cube"]
# Now, it is opened before the first timer.
bpy.context.preferences.view.show_splash = False


def check(name, ok, info=""):
    print("%s: %s (%s)" % ("PASS" if ok else "FAIL", name, info), flush=True)
    if not ok:
        failed.append(name)


def setup():
    prefs = bpy.context.preferences
    cycles_prefs = prefs.addons["cycles"].preferences
    for device_type in (os.environ.get("GPU_TYPE", 'CUDA'), 'HIP', 'METAL', 'ONEAPI'):
        try:
            cycles_prefs.compute_device_type = device_type
        except TypeError:
            continue
        cycles_prefs.get_devices()
        devices = [d for d in cycles_prefs.devices if d.type == device_type]
        if devices:
            for d in cycles_prefs.devices:
                d.use = d.type == device_type
            scene.cycles.device = 'GPU'
            break

    render.engine = 'CYCLES'
    render.resolution_x, render.resolution_y = 1280, 720
    scene.cycles.samples = 16384
    scene.cycles.use_adaptive_sampling = False
    scene.cycles.use_denoising = False
    scene.world.node_tree.nodes["Background"].inputs[1].default_value = 0.0
    bpy.ops.mesh.primitive_plane_add(size=30)
    for ob in list(bpy.data.objects):
        if ob.type == 'LIGHT':
            bpy.data.objects.remove(ob)
    for name, color, x in (("Red", (1, .05, .05), -4), ("Blue", (.05, .05, 1), 4)):
        light = bpy.data.lights.new(name, 'POINT')
        light.energy = 1500
        light.color = color
        ob = bpy.data.objects.new(name, light)
        ob.location = (x, -3, 5)
        scene.collection.objects.link(ob)
        layer.lightgroups.add(name=name)
        ob.lightgroup = name
    layer.use_light_mix = True
    layer.use_light_mix_denoise = False
    area.type = 'IMAGE_EDITOR'


def picture():
    """Mean colour in the middle of the Image Editor, as shown on screen."""
    filepath = os.path.join(TMP, "shot_%d.png" % time.perf_counter_ns())
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.screen.screenshot_area(filepath=filepath)
    image = bpy.data.images.load(filepath)
    w, h = image.size
    pixels = np.empty(w * h * 4, dtype=np.float32)
    image.pixels.foreach_get(pixels)
    bpy.data.images.remove(image)
    if not os.environ.get("KEEP_SHOTS"):
        os.remove(filepath)
    return pixels.reshape(h, w, 4)[int(h * .45):int(h * .55), int(w * .45):int(w * .55), :3].mean((0, 1))


def toggle():
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.interactive()


def is_rendering():
    return bpy.app.is_job_running('RENDER')


def mix(name, value):
    layer.lightgroups[name].mix_value = value


def until(name, condition, limit=3.0):
    start = time.perf_counter()
    while True:
        done = condition(picture())
        seconds = time.perf_counter() - start
        if done or seconds > limit:
            check(name, done, "%.2f s" % seconds)
            return
        yield .02


def darkest(seconds, step=None):
    """The darkest picture seen for a while, an empty one is dark."""
    start = time.perf_counter()
    lowest = 1.0
    while time.perf_counter() - start < seconds:
        if step:
            step()
        lowest = min(lowest, picture()[2])
        yield .02
    return lowest


def test_settings():
    toggle()
    yield 2.5
    area.spaces.active.image = bpy.data.images["Render Result"]
    yield 2.5
    base = picture()
    check("render shows", base[0] > .2 and base[2] > .4, base)

    def red_is_off(color):
        return color[0] < base[0] * .7

    def red_is_on(color):
        return color[0] > base[0] * .9

    mix("Red", 0.0)
    yield from until("Light Mix while rendering", red_is_off)
    mix("Red", 1.0)
    yield from until("Light Mix while rendering, back", red_is_on)

    render.render_pause = True
    yield 1.5
    # It can have few samples: compare with itself, not with the first picture.
    paused = picture()
    mix("Red", 0.0)
    yield from until("Light Mix while paused", lambda color: color[0] < paused[0] * .7)
    mix("Red", 1.0)
    yield from until("Light Mix while paused, back", lambda color: abs(color - paused).max() < .005)
    render.render_pause = False
    yield .5
    check("goes on after the pause", is_rendering())

    for percentage in (50, 37, 200, 100):
        render.resolution_percentage = percentage
        lowest = yield from darkest(.8)
        check("picture stays at %d%%" % percentage, lowest > .4, "darkest %.2f" % lowest)

    render.border_min_x, render.border_max_x = .35, .65
    render.border_min_y, render.border_max_y = .3, .7
    render.use_border = True
    lowest = yield from darkest(.8)
    check("picture stays with a region", lowest > .4, "darkest %.2f" % lowest)
    mix("Red", 0.0)
    yield from until("Light Mix in a region", red_is_off)
    mix("Red", 1.0)
    render.resolution_percentage = 50
    lowest = yield from darkest(.8)
    check("picture stays in a region at 50%", lowest > .4, "darkest %.2f" % lowest)
    render.resolution_percentage = 100
    render.use_border = False
    yield 1.0
    color = picture()
    check("full frame again", abs(color - base).max() < .08, color - base)

    restarts = []

    def on_init(*_args):
        restarts.append(1)

    bpy.app.handlers.render_init.append(on_init)
    for name, data, prop, value, expected in (
            ("samples", scene.cycles, "samples", 8192, 1),
            ("exposure", scene.cycles, "film_exposure", 1.2, 1),
            ("viewport samples", scene.cycles, "preview_samples", 77, 0),
            ("output path", render, "filepath", "//other", 0),
    ):
        restarts.clear()
        setattr(data, prop, value)
        yield .8
        check("%s: %s" % (name, "renders again" if expected else "does not render again"),
              len(restarts) == expected, "%d renders" % len(restarts))
    bpy.app.handlers.render_init.remove(on_init)
    scene.cycles.film_exposure = 1.0
    scene.cycles.samples = 16384
    yield .5

    toggle()
    yield .5
    check("stops", not is_rendering() and not render.render_keep_result)
    mix("Red", 0.0)
    yield from until("Light Mix on the stopped picture", red_is_off)
    mix("Red", 1.0)
    yield .3


def test_case(name, first=2.0):
    toggle()
    yield first
    area.spaces.active.image = bpy.data.images["Render Result"]
    yield .2
    start = time.perf_counter()
    pictures = set()

    def step():
        cube.location.z = math.sin((time.perf_counter() - start) * 4.0) * .5
        pictures.add(tuple(np.round(picture(), 3)))

    lowest = yield from darkest(1.5, step)
    check("%s: picture stays while dragging" % name, lowest > .3, "darkest %.2f" % lowest)
    check("%s: picture follows while dragging" % name, len(pictures) > 3, "%d pictures" % len(pictures))
    toggle()
    start = time.perf_counter()
    while is_rendering() and time.perf_counter() - start < 5.0:
        yield .02
    lowest = picture()[2]
    check("%s: picture stays when stopped" % name, not is_rendering() and lowest > .3, "%.2f" % lowest)


def run():
    setup()
    yield .3
    yield from test_settings()
    yield from test_case("full frame")
    scene.cycles.use_denoising = True
    # On the CPU the first picture takes about a second.
    scene.cycles.denoising_use_gpu = True
    yield from test_case("denoised", 3.0)
    scene.cycles.use_denoising = False
    render.use_border = render.use_crop_to_border = True
    yield from test_case("cropped region")
    render.use_border = render.use_crop_to_border = False
    second = scene.view_layers.new("Second")
    yield from test_case("two view layers")
    scene.view_layers.remove(second)
    render.resolution_x, render.resolution_y = 5200, 2924
    yield from test_case("larger than a tile", 3.0)
    render.resolution_x, render.resolution_y = 1280, 720
    scene.cycles.samples = 32
    render.use_multiview = True
    yield from test_case("stereo")
    render.use_multiview = False


steps = run()


def tick():
    try:
        return next(steps)
    except StopIteration:
        pass
    except Exception:
        traceback.print_exc()
        failed.append("exception")
    print("RESULT: %s" % ("FAILED: " + ", ".join(failed) if failed else "ALL PASSED"), flush=True)
    sys.stdout.flush()
    # No session recovery file: it would replace the one of the user.
    os._exit(1 if failed else 0)


if bpy.app.background:
    print("RESULT: needs a window, not run")
    sys.exit(1)
bpy.app.timers.register(tick, first_interval=1.5)
