# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""BlenderViz: Import SketchUp (.skp).

File > Import > SketchUp (.skp), and drag and drop into the 3D Viewport.

The file is read with openskp, an open-source reader of the .skp format (MIT), so neither
SketchUp nor its SDK is needed. Faces become triangulated meshes with their materials, textures
and texture placement; components share one mesh between their copies; tags become
collections; scenes become cameras.

Bundled libraries (``_vendor``): openskp (MIT), defusedxml (PSF-2.0). openskp also uses numpy,
which Blender ships.
"""

import os
import sys

import bpy

_VENDOR = os.path.join(os.path.dirname(__file__), "_vendor")
if _VENDOR not in sys.path:
    # After Blender's own modules, so anything Blender ships wins.
    sys.path.append(_VENDOR)

from . import ops  # noqa: E402

_classes = ops.classes


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(ops.menu_func_import)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(ops.menu_func_import)
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
