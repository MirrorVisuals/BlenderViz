/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 *
 * Baked lighting for the web page: the large, still surfaces of the scene (walls, floors,
 * ceilings, cabinets) get a second UV set laid out in one shared atlas, and Cycles bakes the
 * diffuse light falling on them (sun, lamps, sky and all bounces) into it in a single pass. The
 * viewer then shows those surfaces as their textures times the baked light, which is what makes
 * interiors look like the render; reflections stay real-time.
 */

#pragma once

#include "BLI_array.hh"
#include "BLI_map.hh"
#include "BLI_math_vector_types.hh"

namespace blender {

struct Depsgraph;
struct ImBuf;
struct Main;
struct Object;
struct Scene;
struct ViewLayer;
struct WebExportParams;

namespace io::web {

struct Lightmap {
  /**
   * The atlas UV of every corner of each baked object's evaluated mesh (as the export depsgraph
   * evaluates it), keyed by the original object. Blender convention, V up.
   */
  Map<const Object *, Array<float2>> corner_uvs;
  /**
   * The baked light: the radiance a white diffuse surface would send back, scene linear, float
   * RGBA. Null when nothing was baked.
   */
  ImBuf *ibuf = nullptr;
  int surfaces = 0;
  double seconds = 0.0;

  Lightmap() = default;
  Lightmap(const Lightmap &) = delete;
  Lightmap &operator=(const Lightmap &) = delete;
  ~Lightmap();
};

/**
 * Pick the surfaces worth baking from `depsgraph` (the export's own), lay out their atlas, bake
 * it with Cycles and denoise it. Leaves the file as it was.
 * \return False when nothing could be baked (reported).
 */
bool bake_lightmap(Main *bmain,
                   Scene *scene,
                   ViewLayer *view_layer,
                   Depsgraph *depsgraph,
                   const WebExportParams &params,
                   Lightmap &r_lightmap);

}  // namespace io::web
}  // namespace blender
