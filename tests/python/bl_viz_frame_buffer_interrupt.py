# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: changes at random moments while the interactive render prepares a heavy scene.
Stopping while the BVH was built crashed the next render.

Opens a window for about a minute (not for background mode):
blender --factory-startup --python tests/python/bl_viz_frame_buffer_interrupt.py
Ends with "RESULT: ALL PASSED". A crash or no result is a failure.
"""

import os
import random
import sys
import time
import traceback

import bpy
import numpy as np

random.seed(int(os.environ.get("SEED", "1")))
scene = bpy.context.scene
window = bpy.context.window
bpy.context.preferences.view.show_splash = False
area = max(window.screen.areas, key=lambda a: a.width * a.height)
objects = []


def setup():
    prefs = bpy.context.preferences.addons["cycles"].preferences
    for device_type in (os.environ.get("GPU_TYPE", 'CUDA'), 'HIP', 'METAL', 'ONEAPI'):
        try:
            prefs.compute_device_type = device_type
        except TypeError:
            continue
        prefs.get_devices()
        if any(d.type == device_type for d in prefs.devices):
            for d in prefs.devices:
                d.use = d.type == device_type
            scene.cycles.device = 'GPU'
            break
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 4096

    n = 350
    line = np.linspace(-.6, .6, n, dtype=np.float32)
    x, y = np.meshgrid(line, line)
    verts = np.stack([x, y, .1 * np.sin(x * 40) * np.cos(y * 40)], -1).reshape(-1, 3)
    index = np.arange(n * n).reshape(n, n)
    faces = np.stack([index[:-1, :-1], index[:-1, 1:], index[1:, 1:], index[1:, :-1]], -1).reshape(-1, 4)
    base = bpy.data.meshes.new("grid")
    base.from_pydata(verts, [], faces)
    for i in range(24):
        ob = bpy.data.objects.new("grid %d" % i, base.copy())
        ob.location = (i % 6 * 1.3 - 3, i // 6 * 1.3 - 2, 0)
        scene.collection.objects.link(ob)
        objects.append(ob)
    area.type = 'IMAGE_EDITOR'


def toggle():
    with bpy.context.temp_override(window=window, area=area):
        bpy.ops.render.interactive()


def run():
    setup()
    yield .5
    changes = 0
    start = time.perf_counter()
    while time.perf_counter() - start < 40:
        toggle()
        yield random.uniform(.02, .6)
        for _ in range(8):
            if random.random() < .5:
                scene.camera.location.x += random.uniform(-.05, .05)
            else:
                mesh = random.choice(objects).data
                mesh.vertices[0].co.z += .01
                mesh.update()
            changes += 1
            yield random.uniform(.01, .5)
        toggle()
        yield random.uniform(.05, .3)
    toggle()
    yield 4
    ok = bpy.app.is_job_running('RENDER')
    toggle()
    yield 1
    print("RESULT: %s (%d changes)" % ("ALL PASSED" if ok else "FAILED: not rendering", changes), flush=True)
    return ok


steps = run()


def tick():
    ok = False
    try:
        return next(steps)
    except StopIteration as ex:
        ok = ex.value
    except Exception:
        traceback.print_exc()
        print("RESULT: FAILED", flush=True)
    sys.stdout.flush()
    # No session recovery file: it would replace the one of the user.
    os._exit(0 if ok else 1)


if bpy.app.background:
    print("RESULT: needs a window, not run")
    sys.exit(1)
bpy.app.timers.register(tick, first_interval=1.0)
