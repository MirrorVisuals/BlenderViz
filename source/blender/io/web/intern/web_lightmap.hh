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

#include <string>

#include "BLI_array.hh"
#include "BLI_map.hh"
#include "BLI_math_vector_types.hh"
#include "BLI_vector.hh"

namespace blender {

struct Depsgraph;
struct ImBuf;
struct Main;
struct Material;
struct Object;
struct Scene;
struct ViewLayer;
struct WebExportParams;

namespace io::web {

/**
 * The light groups the page can mix. A scene with light groups on its lamps or world uses those;
 * otherwise the light is split into sky, sun and lamps.
 */
struct LightGroups {
  struct Group {
    std::string name;
    /** The scene's own Light Mix setting for it, where the page starts. */
    float3 gain = float3(1.0f);
    /**
     * The baked light of this group alone: the radiance a white diffuse surface would send back,
     * scene linear, float RGBA. Null when not baked.
     */
    ImBuf *ibuf = nullptr;
  };
  Vector<Group> groups;
  /** The group the world belongs to, -1 without a world. */
  int world = -1;
  /** The group glowing materials belong to, -1 when no group has them. */
  int glow = -1;

  LightGroups() = default;
  LightGroups(const LightGroups &) = delete;
  LightGroups &operator=(const LightGroups &) = delete;
  ~LightGroups();

  /** Index of the group of a lamp. */
  int of_lamp(const Object &lamp) const;

 private:
  bool automatic_ = true;
  friend void find_light_groups(const Scene &, const ViewLayer &, Depsgraph *, LightGroups &);
};

void find_light_groups(const Scene &scene,
                       const ViewLayer &view_layer,
                       Depsgraph *depsgraph,
                       LightGroups &r_groups);

/** Curtains and lampshades: enough light from behind shines through to change how they look. */
bool is_lit_through(const Material *ma);

/** Glass, cut-outs and see-through surfaces: light passes them, so they stay real-time. */
bool is_see_through(const Material *ma);

/**
 * The light on a large object too detailed for the atlas (sofas, rugs, plants), measured by Cycles
 * at points all over it. Direct sunlight is only in it with #Lightmap::surface_has_suns.
 */
struct SurfaceLight {
  /** World space. */
  Vector<float3> positions;
  Vector<float3> normals;
  /** The points' values, one light group after the other. */
  Array<float3> values;
  /** Where light from behind shines through (curtains), how much of either side's light counts. */
  Vector<float> front;
  Vector<float3> back;
  /** The mean distance between points. */
  float spacing = 0.01f;

  /** The light at other places of the surface, one light group after the other. */
  Array<float3> sample(Span<float3> at, Span<float3> at_normals) const;
};

struct Lightmap {
  /**
   * The atlas UV of every corner of each baked object's evaluated mesh (as the export depsgraph
   * evaluates it), keyed by the original object. Blender convention, V up.
   */
  Map<const Object *, Array<float2>> corner_uvs;
  /**
   * The light around each object that is not in the atlas, measured by Cycles on its outside. Four
   * colours per light group: the mean, and how it changes with the X, Y and Z of the normal
   * (Blender's world axes). Same unit as the layers. Direct sunlight is left out: the page adds
   * that live, with its shadows. Keyed by the original object.
   *
   * Objects in the atlas have it too when they have bumps, sunlight included: how the light changes
   * with the normal is all that counts there.
   */
  Map<const Object *, Array<float3>> prop_light;
  /**
   * For objects with a translucent material (lampshades, frosted globes, curtains): the light on
   * the other side of that surface, sunlight included, by the normal of the side it is seen from.
   */
  Map<const Object *, Array<float3>> back_light;
  /** For the large ones among those, their light in detail. */
  Map<const Object *, SurfaceLight> surface_light;
  bool surface_has_suns = false;
  int surfaces = 0;
  double seconds = 0.0;
};

/**
 * Pick the surfaces worth baking from `depsgraph` (the export's own), lay out their atlas, bake
 * it with Cycles, one layer per light group, and denoise it. Leaves the file as it was.
 * \return False when nothing could be baked (reported).
 */
bool bake_lightmap(Main *bmain,
                   Scene *scene,
                   ViewLayer *view_layer,
                   Depsgraph *depsgraph,
                   const WebExportParams &params,
                   LightGroups &light_groups,
                   Lightmap &r_lightmap);

}  // namespace io::web
}  // namespace blender
