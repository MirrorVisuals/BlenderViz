# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""BlenderViz: Blender closes without a crash after an interactive render.

Opens a window for a few seconds (not for background mode). The other frame buffer tests end the process, so they do not see a crash on exit.
blender --factory-startup --python tests/python/bl_viz_frame_buffer_quit.py
Passes when the exit code is 0 and there is no "Not freed memory blocks" in the output.
"""

import tempfile

import bpy

# Closing writes the session recovery file: not over the one of the user.
bpy.context.preferences.filepaths.temporary_directory = tempfile.mkdtemp(prefix="viz_frame_buffer_quit_")
bpy.context.preferences.use_preferences_save = False
scene = bpy.context.scene
window = bpy.context.window


def run():
    scene.render.engine = 'CYCLES'
    scene.cycles.samples = 8
    scene.render.resolution_percentage = 25
    # Many animated objects: the interactive render keeps a list of them, that was freed too late.
    for i in range(40):
        ob = bpy.data.objects.new("Animated", None)
        scene.collection.objects.link(ob)
        ob.keyframe_insert("location", frame=1)
    bpy.ops.render.interactive()
    yield 2.0
    for ob in scene.objects:
        ob.location.x += .1
    yield 2.0
    print("QUIT", flush=True)
    with bpy.context.temp_override(window=window):
        bpy.ops.wm.quit_blender()


steps = run()
bpy.app.timers.register(lambda: next(steps, None), first_interval=1.0)
