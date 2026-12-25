# SPDX-FileCopyrightText: 2026 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""
Interactive render in the render window, as the IPR of a frame buffer.

While it is on, the scene is rendered into the Render Result as with Render Image, and rendered
again whenever something that shows in the render changes: objects, materials, lights, the
camera, the frame, the render resolution or the render region. So it uses the final render
settings, the resolution percentage and the region, and the result can be saved as any render.

Persistent Data is turned on meanwhile, so engines that support it (Cycles) keep the scene
between renders and only update what changed. Lock Interface is turned off, as the scene has to
be edited while it renders. Both are put back when the interactive render is stopped.

Pause (`RenderSettings.render_pause`) holds the render in progress; changes made meanwhile are
rendered when it is resumed.
"""

import time

import bpy
from bpy.types import Operator

# How often changes are looked for, in seconds. Also the delay before a render starts again, so
# that dragging a value does not restart the render for every step.
_INTERVAL = 0.02
# A value is still being dragged when the last change is not older than this (seconds).
_DRAG_TIME = 0.25
# Engines that report the first pixels, see `render_has_pixels`.
_ENGINES_WITH_PIXELS = {'CYCLES'}

# Settings with no dependency graph update, that show in the render.
_RENDER_PROPS = (
    "resolution_x", "resolution_y", "resolution_percentage", "pixel_aspect_x", "pixel_aspect_y",
    "use_border", "use_crop_to_border",
    "border_min_x", "border_max_x", "border_min_y", "border_max_y",
    "engine", "film_transparent", "filter_size", "use_motion_blur", "motion_blur_shutter",
    "motion_blur_position", "use_simplify", "simplify_subdivision_render",
    "simplify_child_particles_render", "simplify_volumes",
)
# Settings of the engine for the viewport or the interface only.
_ENGINE_PROPS_SKIP = {"name", "rna_type", "texture_limit", "texture_resolution", "ao_bounces"}
_LAYER_PROPS_SKIP = {"name", "rna_type", "use_light_mix", "use_light_mix_denoise"}


class _State:
    scene_name = ""
    # A change was seen: render again.
    dirty = False
    # The render in progress was asked to stop, to start the next one.
    stop_requested = False
    # The change was made before the pause: it is still rendered.
    before_pause = False
    # The render that starts next pauses at its first pixels.
    pause_next = False
    # Settings of the scene that have no dependency graph update, to see them change.
    signature = None
    # Names of the simple properties of a type, see `_values`.
    names = {}
    # Time of the last change.
    change_time = 0.0
    # Options to put back when stopped.
    restore = {}


def is_active():
    """True while the interactive render is on (the timer is gone after loading a file)."""
    return bool(_State.scene_name) and bpy.app.timers.is_registered(_tick)


def _scene():
    return bpy.data.scenes.get(_State.scene_name)


def _values(data, skip):
    """Values of the simple properties of a data-block's settings."""
    if data is None:
        return ()
    names = _State.names.get(data.rna_type.identifier)
    if names is None:
        names = _State.names[data.rna_type.identifier] = tuple(
            prop.identifier for prop in data.rna_type.properties
            if prop.type in {'BOOLEAN', 'INT', 'FLOAT', 'ENUM'} and not getattr(prop, "is_array", False) and
            prop.identifier not in skip and
            not prop.identifier.startswith(("preview_", "use_preview_", "light_mix_", "active_"))
        )
    return tuple(getattr(data, name) for name in names)


def _signature(scene):
    render = scene.render
    layers = tuple(
        (
            layer.name,
            layer.material_override.name if layer.material_override else "",
            layer.world_override.name if layer.world_override else "",
            _values(layer, _LAYER_PROPS_SKIP),
            _values(getattr(layer, "cycles", None), _LAYER_PROPS_SKIP),
        )
        for layer in scene.view_layers
    )
    return (
        tuple(getattr(render, name) for name in _RENDER_PROPS),
        scene.camera.name if scene.camera else "",
        _values(getattr(scene, "cycles", None), _ENGINE_PROPS_SKIP) if render.engine == 'CYCLES' else (),
        layers,
    )


def _window(scene):
    for window in bpy.context.window_manager.windows:
        if window.scene == scene:
            return window
    return None


def _ensure_light_groups(scene, *, only_new=False):
    """Light groups for the Light Mix, so that every light can be mixed in the frame buffer."""
    if scene.render.engine != 'CYCLES':
        return
    try:
        from cycles import light_mix
    except ImportError:
        return
    window = _window(scene)
    view_layer = window.view_layer if window is not None else scene.view_layers[0]
    if not only_new or light_mix.has_light_without_group(scene, view_layer):
        if light_mix.ensure_light_groups(scene, view_layer):
            # Evaluate them now: seen later, they would start the render again right away.
            view_layer.update()


def _set_dirty(scene):
    _State.dirty = True
    _State.change_time = time.monotonic()
    if not scene.render.render_pause:
        _State.before_pause = True


def _on_depsgraph_update(scene, depsgraph):
    if not _State.scene_name or scene.name != _State.scene_name:
        return
    # Renders evaluate their own dependency graph: only edits in the interface count.
    if depsgraph.mode != 'VIEWPORT':
        return
    for update in depsgraph.updates:
        # Selecting, the Render Result itself or the compositor (which the Light Mix runs again)
        # change nothing in the render.
        if isinstance(update.id, bpy.types.Image):
            continue
        if isinstance(update.id, bpy.types.NodeTree) and update.id.bl_idname == 'CompositorNodeTree':
            continue
        if update.is_updated_transform or update.is_updated_geometry or update.is_updated_shading:
            _set_dirty(scene)
            return


def _render(scene):
    window = _window(scene)
    if window is None:
        return False
    view = bpy.context.preferences.view
    display_type = view.render_display_type
    # Do not open or raise the render window for every change.
    view.render_display_type = 'NONE'
    try:
        with bpy.context.temp_override(window=window):
            bpy.ops.render.render('INVOKE_DEFAULT')
    finally:
        view.render_display_type = display_type
    return True


def _tick():
    scene = _scene()
    if scene is None:
        _State.scene_name = ""
        return None

    signature = _signature(scene)
    if signature != _State.signature:
        _State.signature = signature
        _set_dirty(scene)

    # While paused, changes wait for the render to be resumed. Not the ones from before the pause:
    # they are rendered, up to the first pixels.
    is_paused = scene.render.render_pause
    if _State.dirty and (not is_paused or _State.stop_requested or _State.before_pause):
        if bpy.app.is_job_running('RENDER'):
            # Ask the render in progress to stop, and start the next one once it has. Waiting
            # for it here would freeze the whole interface for every change.
            if not _State.stop_requested:
                # While a value is dragged there is a change all the time: let the renders show
                # their first pixels, or the picture would not change until the end.
                has_pixels = (
                    scene.render.render_has_pixels or
                    scene.render.engine not in _ENGINES_WITH_PIXELS
                )
                is_dragging = time.monotonic() - _State.change_time < _DRAG_TIME
                if is_dragging and not has_pixels:
                    return _INTERVAL
                _State.stop_requested = True
                # Stopping ends the pause.
                _State.pause_next = is_paused
                window = _window(scene)
                if window is not None:
                    with bpy.context.temp_override(window=window):
                        bpy.ops.render.render_stop(wait=False, restart=True)
            return _INTERVAL
        _State.stop_requested = False
        _State.before_pause = False
        is_paused = is_paused or _State.pause_next
        _State.pause_next = False
        _ensure_light_groups(scene, only_new=True)
        _State.signature = _signature(scene)
        _State.dirty = False
        if not _render(scene):
            # No window shows this scene any more. Returning None ends this timer.
            _stop(scene, from_timer=True)
            return None
        if is_paused:
            # Starting a render ends the pause.
            scene.render.render_pause = True
    return _INTERVAL


def _start(scene):
    render = scene.render
    _State.restore = {
        "use_persistent_data": render.use_persistent_data,
        "use_lock_interface": render.use_lock_interface,
    }
    render.use_persistent_data = True
    render.use_lock_interface = False
    render.render_pause = False
    # No empty image between one render and the next.
    render.render_keep_result = True

    _ensure_light_groups(scene)
    _State.scene_name = scene.name
    _State.signature = _signature(scene)
    _State.dirty = True
    _State.stop_requested = _State.before_pause = _State.pause_next = False

    handlers = bpy.app.handlers.depsgraph_update_post
    if _on_depsgraph_update not in handlers:
        handlers.append(_on_depsgraph_update)
    if not bpy.app.timers.is_registered(_tick):
        bpy.app.timers.register(_tick, first_interval=0.0)


def _stop(scene, *, from_timer=False):
    _State.scene_name = ""
    _State.dirty = False

    handlers = bpy.app.handlers.depsgraph_update_post
    if _on_depsgraph_update in handlers:
        handlers.remove(_on_depsgraph_update)
    if not from_timer and bpy.app.timers.is_registered(_tick):
        bpy.app.timers.unregister(_tick)

    if scene is not None:
        render = scene.render
        render.render_pause = False
        render.render_keep_result = False
        for attr, value in _State.restore.items():
            setattr(render, attr, value)
    _State.restore = {}


class RENDER_OT_interactive(Operator):
    """Render interactively: the Render Result is rendered again whenever the scene, """ \
        """the render resolution or the render region changes. Click again to stop"""
    bl_idname = "render.interactive"
    bl_label = "Interactive Render"
    bl_options = {'REGISTER'}

    def execute(self, context):
        if is_active():
            scene = _scene()
            if bpy.app.is_job_running('RENDER'):
                bpy.ops.render.render_stop()
            _stop(scene)
            return {'FINISHED'}

        scene = context.scene
        if scene.camera is None:
            self.report({'ERROR'}, "The scene has no camera to render from")
            return {'CANCELLED'}
        _start(scene)
        return {'FINISHED'}


classes = (
    RENDER_OT_interactive,
)
