# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""BlenderViz: Import and Export 3D Studio (.3ds).

File > Import / Export > 3D Studio (.3ds), and drag and drop into the 3D Viewport.

Written from the public description of the format, without other libraries than numpy (which
Blender ships): ``reader`` and ``writer`` handle the file, ``importer`` and ``exporter`` Blender's
side.
"""

import bpy

from . import ops


def register():
    for cls in ops.classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(ops.menu_func_import)
    bpy.types.TOPBAR_MT_file_export.append(ops.menu_func_export)


def unregister():
    bpy.types.TOPBAR_MT_file_export.remove(ops.menu_func_export)
    bpy.types.TOPBAR_MT_file_import.remove(ops.menu_func_import)
    for cls in reversed(ops.classes):
        bpy.utils.unregister_class(cls)
