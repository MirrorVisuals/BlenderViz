# SPDX-FileCopyrightText: 2026 Mirror Visuals
#
# SPDX-License-Identifier: GPL-3.0-or-later

"""BlenderViz: Import AutoCAD DWG (was the "Import AutoCAD DWG" extension).

File > Import > AutoCAD DWG (.dwg, .dxf), and drag and drop into the 3D Viewport.

DWG is a closed format, so the decoding is done by the ODA File Converter, a free program from the
Open Design Alliance that each user installs once (it may not be redistributed). This module finds
it, drives it in the background, and builds Blender geometry from the DXF it writes, with ezdxf.
Its location is kept in Preferences > File Paths > Applications. The first time someone imports
without it, a window explains where to get it.

Bundled libraries (``_vendor``): ezdxf (MIT), fontTools (MIT), pyparsing (MIT),
typing_extensions (PSF-2.0).
"""

import os
import sys

import bpy

_VENDOR = os.path.join(os.path.dirname(__file__), "_vendor")
if _VENDOR not in sys.path:
    # After Blender's own modules, so anything Blender ships wins.
    sys.path.append(_VENDOR)

from . import ops, setup, settings  # noqa: E402

_classes = settings.classes + setup.classes + ops.classes


def register():
    for cls in _classes:
        bpy.utils.register_class(cls)
    bpy.types.TOPBAR_MT_file_import.append(ops.menu_func_import)


def unregister():
    bpy.types.TOPBAR_MT_file_import.remove(ops.menu_func_import)
    for cls in reversed(_classes):
        bpy.utils.unregister_class(cls)
