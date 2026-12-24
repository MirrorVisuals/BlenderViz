/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup modifiers
 *
 * BlenderViz: Scatter modifier. Places instances of objects and collections over areas
 * (curves, objects) and surfaces, as scatter tools in other DCCs do. The settings are edited in
 * the Scatter tab of the 3D Viewport sidebar (`viz_scatter.py`); this file does the placement.
 *
 * Positions come from a grid anchored at the scatter object's origin, one candidate per cell,
 * each with its own random numbers taken from its cell: adding or moving an area does not shuffle
 * the items elsewhere. A candidate is kept when it is inside the include areas and outside the
 * exclude areas, passes the distribution map, lands on a surface within the altitude and slope
 * limits, and (with collisions) does not overlap an item kept before it.
 */

#include <algorithm>
#include <cmath>
#include <cstring>
#include <memory>
#include <optional>

#include "MEM_guardedalloc.h"

#include "BLI_bounds.hh"
#include "BLI_index_mask.hh"
#include "BLI_kdopbvh.hh"
#include "BLI_kdtree.hh"
#include "BLI_listbase_iterator.hh"
#include "BLI_map.hh"
#include "BLI_math_color_c.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_vector.hh"
#include "BLI_noise.hh"
#include "BLI_set.hh"
#include "BLI_task.hh"
#include "BLI_vector.hh"

#include "BLT_translation.hh"

#include "DNA_collection_types.h"
#include "DNA_color_types.h"
#include "DNA_curve_types.h"
#include "DNA_image_types.h"
#include "DNA_layer_types.h"
#include "DNA_light_types.h"
#include "DNA_mesh_types.h"
#include "DNA_object_types.h"
#include "DNA_pointcloud_types.h"
#include "DNA_scene_types.h"
#include "DNA_screen_types.h"

#include "BKE_attribute.hh"
#include "BKE_bvh.hh"
#include "BKE_bvhutils.hh"
#include "BKE_camera.h"
#include "BKE_collection.hh"
#include "BKE_colortools.hh"
#include "BKE_curve_legacy_convert.hh"
#include "BKE_curves.hh"
#include "BKE_customdata.hh"
#include "BKE_geometry_set.hh"
#include "BKE_geometry_set_instances.hh"
#include "BKE_image.hh"
#include "BKE_instances.hh"
#include "BKE_lib_id.hh"
#include "BKE_lib_query.hh"
#include "BKE_mesh.hh"
#include "BKE_mesh_wrapper.hh"
#include "BKE_modifier.hh"
#include "BKE_object.hh"
#include "BKE_pointcloud.hh"
#include "BKE_scene.hh"

#include "BLO_read_write.hh"

#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "IMB_imbuf_types.hh"

#include "UI_interface_layout.hh"
#include "UI_resources.hh"

#include "RNA_access.hh"
#include "RNA_prototypes.hh"

#include "GEO_mesh_primitive_cuboid.hh"

#include "MOD_modifiertypes.hh"
#include "MOD_ui_common.hh"

namespace blender {

/* -------------------------------------------------------------------- */
/** \name Data
 * \{ */

static void init_data(ModifierData *md)
{
  ScatterModifierData *smd = reinterpret_cast<ScatterModifierData *>(md);
  INIT_DEFAULT_STRUCT_AFTER(smd, modifier);
  smd->falloff_density_curve = BKE_curvemapping_add(1, 0.0f, 0.0f, 1.0f, 1.0f);
  smd->falloff_scale_curve = BKE_curvemapping_add(1, 0.0f, 0.0f, 1.0f, 1.0f);
}

template<typename T> static T *dup_array(const T *src)
{
  return src ? static_cast<T *>(MEM_dupalloc(src)) : nullptr;
}

static void copy_data(const ModifierData *md, ModifierData *target, const int flag)
{
  const ScatterModifierData *smd = reinterpret_cast<const ScatterModifierData *>(md);
  ScatterModifierData *tsmd = reinterpret_cast<ScatterModifierData *>(target);
  BKE_modifier_copydata_generic(md, target, flag);
  tsmd->items = dup_array(smd->items);
  tsmd->areas = dup_array(smd->areas);
  for (const int i : IndexRange(tsmd->areas ? smd->areas_num : 0)) {
    tsmd->areas[i].dabs = smd->areas[i].dabs ? static_cast<float *>(
                                                   MEM_dupalloc(smd->areas[i].dabs)) :
                                               nullptr;
  }
  tsmd->surfaces = dup_array(smd->surfaces);
  tsmd->custom_items = dup_array(smd->custom_items);
  tsmd->rules = dup_array(smd->rules);
  tsmd->avoids = dup_array(smd->avoids);
  tsmd->falloff_density_curve = smd->falloff_density_curve ?
                                    BKE_curvemapping_copy(smd->falloff_density_curve) :
                                    nullptr;
  tsmd->falloff_scale_curve = smd->falloff_scale_curve ?
                                  BKE_curvemapping_copy(smd->falloff_scale_curve) :
                                  nullptr;
}

static void free_data(ModifierData *md)
{
  ScatterModifierData *smd = reinterpret_cast<ScatterModifierData *>(md);
  MEM_SAFE_DELETE(smd->items);
  for (ScatterArea &area : MutableSpan(smd->areas, smd->areas_num)) {
    MEM_SAFE_DELETE(area.dabs);
  }
  MEM_SAFE_DELETE(smd->areas);
  MEM_SAFE_DELETE(smd->surfaces);
  MEM_SAFE_DELETE(smd->custom_items);
  smd->custom_items_num = 0;
  MEM_SAFE_DELETE(smd->rules);
  smd->rules_num = 0;
  MEM_SAFE_DELETE(smd->avoids);
  smd->avoids_num = 0;
  smd->items_num = smd->areas_num = smd->surfaces_num = 0;
  if (smd->falloff_density_curve) {
    BKE_curvemapping_free(smd->falloff_density_curve);
    smd->falloff_density_curve = nullptr;
  }
  if (smd->falloff_scale_curve) {
    BKE_curvemapping_free(smd->falloff_scale_curve);
    smd->falloff_scale_curve = nullptr;
  }
}

static void foreach_ID_link(ModifierData *md, Object *ob, IDWalkFunc walk, void *user_data)
{
  ScatterModifierData *smd = reinterpret_cast<ScatterModifierData *>(md);
  for (ScatterItem &item : MutableSpan(smd->items, smd->items_num)) {
    walk(user_data, ob, reinterpret_cast<ID **>(&item.object), IDWALK_CB_NOP);
    walk(user_data, ob, reinterpret_cast<ID **>(&item.collection), IDWALK_CB_USER);
    walk(user_data, ob, reinterpret_cast<ID **>(&item.lod_object), IDWALK_CB_NOP);
  }
  walk(user_data, ob, reinterpret_cast<ID **>(&smd->camera), IDWALK_CB_NOP);
  walk(user_data, ob, reinterpret_cast<ID **>(&smd->reference_collection), IDWALK_CB_USER);
  for (ScatterArea &area : MutableSpan(smd->areas, smd->areas_num)) {
    walk(user_data, ob, reinterpret_cast<ID **>(&area.object), IDWALK_CB_NOP);
  }
  for (ScatterSurface &surface : MutableSpan(smd->surfaces, smd->surfaces_num)) {
    walk(user_data, ob, reinterpret_cast<ID **>(&surface.object), IDWALK_CB_NOP);
  }
  walk(user_data, ob, reinterpret_cast<ID **>(&smd->distribution_map), IDWALK_CB_USER);
  for (ScatterRule &rule : MutableSpan(smd->rules, smd->rules_num)) {
    walk(user_data, ob, reinterpret_cast<ID **>(&rule.object), IDWALK_CB_NOP);
  }
  for (ScatterAvoid &avoid : MutableSpan(smd->avoids, smd->avoids_num)) {
    walk(user_data, ob, reinterpret_cast<ID **>(&avoid.object), IDWALK_CB_NOP);
  }
  walk(user_data, ob, reinterpret_cast<ID **>(&smd->look_at_object), IDWALK_CB_NOP);
}

static void blend_write(BlendWriter *writer, const ID * /*id_owner*/, const ModifierData *md)
{
  const ScatterModifierData *smd = reinterpret_cast<const ScatterModifierData *>(md);
  writer->write_struct(smd);
  writer->write_struct_array(smd->items_num, smd->items);
  writer->write_struct_array(smd->areas_num, smd->areas);
  for (const ScatterArea &area : Span(smd->areas, smd->areas_num)) {
    if (area.dabs) {
      writer->write_float_array(int64_t(area.dabs_num) * 4, area.dabs);
    }
  }
  writer->write_struct_array(smd->surfaces_num, smd->surfaces);
  writer->write_struct_array(smd->custom_items_num, smd->custom_items);
  writer->write_struct_array(smd->rules_num, smd->rules);
  writer->write_struct_array(smd->avoids_num, smd->avoids);
  if (smd->falloff_density_curve) {
    BKE_curvemapping_blend_write(writer, smd->falloff_density_curve);
  }
  if (smd->falloff_scale_curve) {
    BKE_curvemapping_blend_write(writer, smd->falloff_scale_curve);
  }
}

static void blend_read(BlendDataReader *reader, ModifierData *md)
{
  ScatterModifierData *smd = reinterpret_cast<ScatterModifierData *>(md);
  BLO_read_array_and_validate_size(reader, &smd->items, &smd->items_num);
  BLO_read_array_and_validate_size(reader, &smd->areas, &smd->areas_num);
  for (ScatterArea &area : MutableSpan(smd->areas, smd->areas_num)) {
    BLO_read_array_and_validate_size(reader, &area.dabs, &area.dabs_num, 4);
  }
  BLO_read_array_and_validate_size(reader, &smd->surfaces, &smd->surfaces_num);
  BLO_read_array_and_validate_size(reader, &smd->custom_items, &smd->custom_items_num);
  BLO_read_array_and_validate_size(reader, &smd->rules, &smd->rules_num);
  BLO_read_array_and_validate_size(reader, &smd->avoids, &smd->avoids_num);
  for (CurveMapping **curve : {&smd->falloff_density_curve, &smd->falloff_scale_curve}) {
    BLO_read_struct(reader, CurveMapping, curve);
    if (*curve) {
      BKE_curvemapping_blend_read(reader, *curve);
    }
    else {
      /* Files from before the falloff. */
      *curve = BKE_curvemapping_add(1, 0.0f, 0.0f, 1.0f, 1.0f);
    }
  }
}

static bool is_disabled(const Scene * /*scene*/, ModifierData *md, bool /*use_render_params*/)
{
  const ScatterModifierData *smd = reinterpret_cast<const ScatterModifierData *>(md);
  return smd->items_num == 0;
}

/** A relation to an object's geometry, or to its transform when it has none (lights, cameras). */
static void add_geometry_relation(const ModifierUpdateDepsgraphContext *ctx,
                                  Object *ob,
                                  const char *name)
{
  if (OB_TYPE_IS_GEOMETRY(ob->type)) {
    DEG_add_object_relation(ctx->node, ob, DEG_OB_COMP_GEOMETRY, name);
  }
  else {
    DEG_add_object_relation(ctx->node, ob, DEG_OB_COMP_TRANSFORM, name);
  }
}

static void update_depsgraph(ModifierData *md, const ModifierUpdateDepsgraphContext *ctx)
{
  ScatterModifierData *smd = reinterpret_cast<ScatterModifierData *>(md);
  for (const ScatterItem &item : Span(smd->items, smd->items_num)) {
    if (item.object && item.object != ctx->object) {
      add_geometry_relation(ctx, item.object, "Scatter Item");
    }
    if (item.collection) {
      DEG_add_collection_geometry_relation(ctx->node, item.collection, "Scatter Item");
    }
    if (item.lod_object && item.lod_object != ctx->object) {
      add_geometry_relation(ctx, item.lod_object, "Scatter LOD");
    }
  }
  bool camera_rule = false;
  for (const ScatterRule &rule : Span(smd->rules, smd->rules_num)) {
    if (rule.flag & MOD_SCATTER_RULE_DISABLED) {
      continue;
    }
    camera_rule |= rule.input == MOD_SCATTER_RULE_CAMERA;
    if (rule.input == MOD_SCATTER_RULE_OBJECT && rule.object && rule.object != ctx->object) {
      add_geometry_relation(ctx, rule.object, "Scatter Effect");
      DEG_add_object_relation(ctx->node, rule.object, DEG_OB_COMP_TRANSFORM, "Scatter Effect");
    }
  }
  for (const ScatterAvoid &avoid : Span(smd->avoids, smd->avoids_num)) {
    if (avoid.object && avoid.object != ctx->object &&
        !(avoid.flag & MOD_SCATTER_AVOID_DISABLED))
    {
      add_geometry_relation(ctx, avoid.object, "Scatter Avoid");
      DEG_add_object_relation(ctx->node, avoid.object, DEG_OB_COMP_TRANSFORM, "Scatter Avoid");
    }
  }
  if (smd->look_at == MOD_SCATTER_LOOK_AT_OBJECT && smd->look_at_object &&
      smd->look_at_object != ctx->object)
  {
    DEG_add_object_relation(
        ctx->node, smd->look_at_object, DEG_OB_COMP_TRANSFORM, "Scatter Look At");
  }
  camera_rule |= smd->look_at == MOD_SCATTER_LOOK_AT_CAMERA;
  if (camera_rule ||
      (smd->flag & (MOD_SCATTER_CAMERA_CLIP | MOD_SCATTER_CAMERA_FAR | MOD_SCATTER_DISTANCE_DENSITY |
                    MOD_SCATTER_DISTANCE_SCALE | MOD_SCATTER_LOD | MOD_SCATTER_SHADOW_DISTANCE)))
  {
    if (smd->camera) {
      DEG_add_object_relation(ctx->node, smd->camera, DEG_OB_COMP_TRANSFORM, "Scatter Camera");
      DEG_add_object_relation(ctx->node, smd->camera, DEG_OB_COMP_PARAMETERS, "Scatter Camera");
    }
    else {
      DEG_add_scene_camera_relation(
          ctx->node, ctx->scene, DEG_OB_COMP_TRANSFORM, "Scatter Camera");
      DEG_add_scene_camera_relation(
          ctx->node, ctx->scene, DEG_OB_COMP_PARAMETERS, "Scatter Camera");
    }
    DEG_add_scene_relation(ctx->node, ctx->scene, DEG_SCENE_COMP_PARAMETERS, "Scatter Camera");
  }
  for (const ScatterArea &area : Span(smd->areas, smd->areas_num)) {
    if (area.object && area.object != ctx->object) {
      add_geometry_relation(ctx, area.object, "Scatter Area");
      DEG_add_object_relation(ctx->node, area.object, DEG_OB_COMP_TRANSFORM, "Scatter Area");
    }
  }
  for (const ScatterSurface &surface : Span(smd->surfaces, smd->surfaces_num)) {
    if (surface.object && surface.object != ctx->object) {
      add_geometry_relation(ctx, surface.object, "Scatter Surface");
      DEG_add_object_relation(
          ctx->node, surface.object, DEG_OB_COMP_TRANSFORM, "Scatter Surface");
    }
  }
  if (smd->distribution_map) {
    DEG_add_generic_id_relation(ctx->node, &smd->distribution_map->id, "Scatter Map");
  }
  if (smd->reference_collection) {
    DEG_add_collection_geometry_relation(ctx->node, smd->reference_collection, "Scatter Markers");
    FOREACH_COLLECTION_OBJECT_RECURSIVE_BEGIN (smd->reference_collection, marker) {
      if (marker != ctx->object) {
        DEG_add_object_relation(ctx->node, marker, DEG_OB_COMP_TRANSFORM, "Scatter Marker");
      }
    }
    FOREACH_COLLECTION_OBJECT_RECURSIVE_END;
  }
  DEG_add_depends_on_transform_relation(ctx->node, "Scatter Modifier");
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Random numbers per grid cell
 * \{ */

struct CellRandom {
  uint32_t a, b, c;
  float get(const uint32_t channel) const
  {
    return noise::hash_to_float(a ^ (channel * 0x9E3779B9u), b, c + channel * 7919u);
  }
};

static float lerp(const float a, const float b, const float t)
{
  return a + (b - a) * t;
}

/** \} */

/**
 * The evaluated mesh of another object, ready to read. In Edit Mode the evaluated mesh can be a
 * wrapper around the edit-mesh whose arrays are only made on request.
 */
static const Mesh *evaluated_mesh(const Object *ob)
{
  Mesh *mesh = BKE_modifier_get_evaluated_mesh_from_evaluated_object(const_cast<Object *>(ob));
  if (mesh != nullptr) {
    BKE_mesh_wrapper_ensure_mdata(mesh);
  }
  return mesh;
}

/* -------------------------------------------------------------------- */
/** \name Areas
 * \{ */

/** An area in the scatter object's XY plane. */
struct Area2D {
  bool exclude = false;
  /** Open curves: the band's offset to the right of the curve, as a fraction of its half width. */
  float side = 0.0f;
  /** #MOD_SCATTER_AREA_OVERRIDE: this area's own density, scale and items. */
  bool override = false;
  float density = 1.0f;
  float scale = 1.0f;
  uint32_t items_mask = 0;
  /** Closed rings: the inside, by even-odd, so rings inside rings are holes. */
  Vector<Vector<float2>> rings;
  /** Open lines: a band of #half_width on both sides. */
  Vector<Vector<float2>> lines;
  float half_width = 0.5f;
  /** Mesh objects: the footprint seen from above (a vertical ray hits it). */
  const BVHTree *tree = nullptr;
  bke::BVHTreeFromMesh tree_data;
  float4x4 local_from_scatter;
  /** The edges of the mesh seen from above, for the distance to its footprint. Only when that
   * distance is used. */
  std::unique_ptr<Array<float3>> flat_positions;
  bke::BVHTreeFromMesh flat_edges;
  float margin = 0.0f;
  Bounds<float2> bounds = {float2(FLT_MAX), float2(-FLT_MAX)};
  /** Painted areas: x, y, radius, erase. Looked up in a grid of #paint_cell. */
  Vector<float4> dabs;
  Map<std::pair<int, int>, Vector<int>> paint_grid;
  float paint_cell = 1.0f;
};

static std::pair<int, int> paint_key(const Area2D &area, const float2 &p)
{
  return {int(std::floor(p.x / area.paint_cell)), int(std::floor(p.y / area.paint_cell))};
}

/** Paint, then erase, in the order of the strokes: a signed distance to the painted edge. */
static float paint_depth(const Area2D &area, const float2 &p)
{
  const Vector<int> *list = area.paint_grid.lookup_ptr(paint_key(area, p));
  if (list == nullptr) {
    return -1.0e6f;
  }
  float v = -1.0e6f;
  for (const int i : *list) {
    const float4 &dab = area.dabs[i];
    const float d = math::distance(p, float2(dab.x, dab.y));
    if (dab.w > 0.5f) {
      v = std::min(v, d - dab.z);
    }
    else {
      v = std::max(v, dab.z - d);
    }
  }
  return v;
}

/** Make the dab grid; a dab is listed in every cell within its radius plus #reach. */
static void build_paint_grid(Area2D &area, const float reach)
{
  float max_r = 0.0f;
  for (const float4 &dab : area.dabs) {
    max_r = std::max(max_r, dab.z);
  }
  area.paint_cell = std::max(max_r + reach, 1e-3f);
  for (const int i : area.dabs.index_range()) {
    const float4 &dab = area.dabs[i];
    const float r = dab.z + reach;
    const std::pair<int, int> lo = paint_key(area, float2(dab.x - r, dab.y - r));
    const std::pair<int, int> hi = paint_key(area, float2(dab.x + r, dab.y + r));
    for (int x = lo.first; x <= hi.first; x++) {
      for (int y = lo.second; y <= hi.second; y++) {
        area.paint_grid.lookup_or_add_default({x, y}).append(i);
      }
    }
  }
}

static float dist_to_segment(const float2 &p, const float2 &a, const float2 &b)
{
  const float2 ab = b - a;
  const float len2 = math::dot(ab, ab);
  const float t = len2 > 0.0f ? std::clamp(math::dot(p - a, ab) / len2, 0.0f, 1.0f) : 0.0f;
  return math::distance(p, a + ab * t);
}

static bool ring_contains(const Span<float2> ring, const float2 &p)
{
  bool inside = false;
  for (int i = 0, j = ring.size() - 1; i < ring.size(); j = i++) {
    const float2 &a = ring[i];
    const float2 &b = ring[j];
    if (((a.y > p.y) != (b.y > p.y)) && (p.x < (b.x - a.x) * (p.y - a.y) / (b.y - a.y) + a.x)) {
      inside = !inside;
    }
  }
  return inside;
}

static float ring_edge_distance(const Span<float2> ring, const float2 &p)
{
  float d = FLT_MAX;
  for (int i = 0, j = ring.size() - 1; i < ring.size(); j = i++) {
    d = std::min(d, dist_to_segment(p, ring[j], ring[i]));
  }
  return d;
}

static float line_distance(const Span<float2> line, const float2 &p)
{
  float d = FLT_MAX;
  for (int i = 1; i < line.size(); i++) {
    d = std::min(d, dist_to_segment(p, line[i - 1], line[i]));
  }
  return d;
}

/** Distance to the nearest segment, positive on the left of the line (its direction), negative
 * on the right. */
static float line_signed_distance(const Span<float2> line, const float2 &p)
{
  float best = FLT_MAX;
  float best_side = 0.0f;
  for (int i = 1; i < line.size(); i++) {
    const float2 dir = line[i] - line[i - 1];
    const float length = math::length(dir);
    if (length < 1e-12f) {
      continue;
    }
    const float d = dist_to_segment(p, line[i - 1], line[i]);
    const float2 rel = p - line[i - 1];
    /* Distance to the endless line through the segment. */
    const float side = (dir.x * rel.y - dir.y * rel.x) / length;
    const float same = best < FLT_MAX ? best * 1e-5f : 0.0f;
    /* Outside of a corner both segments are as near: the one the point is most beside knows the
     * side, the other one can be wrong at sharp corners. */
    if (d < best - same || (d <= best + same && std::abs(side) > std::abs(best_side))) {
      best = std::min(best, d);
      best_side = side;
    }
  }
  return best_side >= 0.0f ? best : -best;
}

static bool footprint_hit(const Area2D &area, const float2 &p)
{
  const float3 origin = math::transform_point(area.local_from_scatter, float3(p, 1.0e5f));
  float3 dir = math::transform_direction(area.local_from_scatter, float3(0.0f, 0.0f, -1.0f));
  const float len = math::length(dir);
  if (len < 1e-12f) {
    return false;
  }
  dir /= len;
  BVHTreeRayHit hit;
  hit.index = -1;
  hit.dist = FLT_MAX;
  BLI_bvhtree_ray_cast(area.tree,
                       origin,
                       dir,
                       0.0f,
                       &hit,
                       area.tree_data.raycast_callback,
                       const_cast<bke::BVHTreeFromMesh *>(&area.tree_data));
  return hit.index != -1;
}

/** Distance to the footprint of a mesh area, for points outside of it. */
static float footprint_distance(const Area2D &area, const float2 &p)
{
  const float3 co(p, 0.0f);
  BVHTreeNearest nearest;
  nearest.index = -1;
  nearest.dist_sq = FLT_MAX;
  BLI_bvhtree_find_nearest(area.flat_edges.tree,
                           co,
                           &nearest,
                           area.flat_edges.nearest_callback,
                           const_cast<bke::BVHTreeFromMesh *>(&area.flat_edges));
  return nearest.index == -1 ? 1.0e6f : std::sqrt(nearest.dist_sq);
}

/**
 * How far inside the area the point is: > 0 inside (the distance to its edge), <= 0 outside.
 * Inside of mesh objects the distance is not known: a large value.
 */
static float area_depth(const Area2D &area, const float2 &p)
{
  if (!area.dabs.is_empty()) {
    return paint_depth(area, p);
  }
  if (area.tree) {
    if (footprint_hit(area, p)) {
      return 1.0e6f;
    }
    return area.flat_edges.tree ? area.margin - footprint_distance(area, p) : -1.0e6f;
  }
  float depth = -FLT_MAX;
  if (!area.rings.is_empty()) {
    bool inside = false;
    float edge = FLT_MAX;
    for (const Vector<float2> &ring : area.rings) {
      if (ring_contains(ring, p)) {
        inside = !inside;
      }
      edge = std::min(edge, ring_edge_distance(ring, p));
    }
    depth = inside ? edge : -edge;
  }
  for (const Vector<float2> &line : area.lines) {
    if (area.side == 0.0f) {
      depth = std::max(depth, area.half_width - line_distance(line, p));
    }
    else {
      /* The band moved to one side: its middle lies `side` half widths to the right. */
      const float middle = -area.side * area.half_width;
      depth = std::max(depth, area.half_width - std::abs(line_signed_distance(line, p) - middle));
    }
  }
  return depth;
}

static void add_polylines(Area2D &area,
                          const bke::CurvesGeometry &curves,
                          const float4x4 &scatter_from_local,
                          const bool force_open)
{
  const Span<float3> positions = curves.evaluated_positions();
  const OffsetIndices<int> points_by_curve = curves.evaluated_points_by_curve();
  const VArray<bool> cyclic = curves.cyclic();
  for (const int curve : curves.curves_range()) {
    const IndexRange points = points_by_curve[curve];
    if (points.size() < 2) {
      continue;
    }
    Vector<float2> poly;
    for (const int i : points) {
      const float2 p = math::transform_point(scatter_from_local, positions[i]).xy();
      poly.append(p);
      math::min_max(p, area.bounds.min, area.bounds.max);
    }
    if (cyclic[curve] && !force_open && points.size() >= 3) {
      area.rings.append(std::move(poly));
    }
    else {
      if (cyclic[curve]) {
        poly.append(poly.first());
      }
      area.lines.append(std::move(poly));
    }
  }
  if (!area.lines.is_empty()) {
    const float reach = area.half_width * (1.0f + std::abs(area.side));
    area.bounds.min -= float2(reach);
    area.bounds.max += float2(reach);
  }
}

/**
 * A painted area is a paint layer: each dab paints include or exclude, or erases (the 4th value:
 * 0 paints the area's own mode, 1 erases, 2 paints the other mode). The latest stroke wins, so it
 * makes two areas: where include paint is on top, and where exclude paint is on top.
 * \param exclude_layer: which of the two to build.
 * \param exclude_distance: the distance to exclude areas is used (size check, falloff).
 */
static std::optional<Area2D> build_area(const ScatterArea &src,
                                       const float4x4 &scatter_from_world,
                                       const float reach,
                                       const bool exclude_distance,
                                       const bool exclude_layer = false)
{
  Object *ob = src.object;
  if (src.flag & MOD_SCATTER_AREA_DISABLED) {
    return std::nullopt;
  }
  Area2D area;
  area.exclude = src.mode == MOD_SCATTER_AREA_EXCLUDE;
  area.override = (src.flag & MOD_SCATTER_AREA_OVERRIDE) != 0;
  area.density = std::clamp(src.density, 0.0f, 1.0f);
  area.scale = std::max(src.scale, 0.0f);
  area.items_mask = uint32_t(src.items_mask);
  if (ob == nullptr) {
    if (src.dabs == nullptr || src.dabs_num == 0) {
      return std::nullopt;
    }
    area.exclude = exclude_layer;
    const bool own_exclude = src.mode == MOD_SCATTER_AREA_EXCLUDE;
    bool painted = false;
    for (const int i : IndexRange(src.dabs_num)) {
      const float kind = src.dabs[i * 4 + 3];
      bool paints = false;
      if (kind < 0.5f) {
        paints = own_exclude == exclude_layer;
      }
      else if (kind > 1.5f) {
        paints = own_exclude != exclude_layer;
      }
      painted |= paints;
      /* In this layer, paint of the other kind takes the spot away, like erasing. */
      const float4 dab(src.dabs[i * 4],
                       src.dabs[i * 4 + 1],
                       std::max(src.dabs[i * 4 + 2], 1e-4f),
                       paints ? 0.0f : 1.0f);
      area.dabs.append(dab);
      if (dab.w <= 0.5f) {
        math::min_max(float2(dab.x, dab.y) - float2(dab.z), area.bounds.min, area.bounds.max);
        math::min_max(float2(dab.x, dab.y) + float2(dab.z), area.bounds.min, area.bounds.max);
      }
    }
    if (!painted || area.bounds.min.x > area.bounds.max.x) {
      return std::nullopt;
    }
    build_paint_grid(area, reach);
    return area;
  }
  area.half_width = std::max(src.thickness, 0.0f) * 0.5f;
  area.side = std::clamp(src.side, -1.0f, 1.0f);
  area.margin = std::max(src.margin, 0.0f);
  const float4x4 scatter_from_local = scatter_from_world * ob->object_to_world();
  const bool force_open = src.flag & MOD_SCATTER_AREA_FORCE_OPEN;
  if (ob->type == OB_CURVES_LEGACY && ob->data) {
    Curves *curves_id = bke::curve_legacy_to_curves(*reinterpret_cast<const Curve *>(ob->data));
    if (curves_id) {
      add_polylines(area, curves_id->geometry.wrap(), scatter_from_local, force_open);
      BKE_id_free(nullptr, &curves_id->id);
    }
  }
  else if (ob->type == OB_CURVES) {
    const bke::GeometrySet geometry = bke::object_get_evaluated_geometry_set(*ob);
    if (const Curves *curves_id = geometry.get_curves()) {
      add_polylines(area, curves_id->geometry.wrap(), scatter_from_local, force_open);
    }
  }
  else if (ob->type == OB_MESH) {
    const Mesh *mesh = evaluated_mesh(ob);
    if (mesh == nullptr || mesh->faces_num == 0) {
      return std::nullopt;
    }
    area.tree_data = mesh->bvh_corner_tris();
    area.tree = area.tree_data.tree;
    if (area.tree == nullptr) {
      return std::nullopt;
    }
    area.local_from_scatter = math::invert(scatter_from_local);
    if (area.margin > 0.0f || (area.exclude && exclude_distance)) {
      const Span<float3> positions = mesh->vert_positions();
      area.flat_positions = std::make_unique<Array<float3>>(positions.size());
      MutableSpan<float3> flat = *area.flat_positions;
      threading::parallel_for(positions.index_range(), 4096, [&](const IndexRange range) {
        for (const int i : range) {
          flat[i] = math::transform_point(scatter_from_local, positions[i]);
          flat[i].z = 0.0f;
        }
      });
      LinearAllocator<> memory;
      const IndexMask edges = mesh->loose_edges().complement(IndexMask(mesh->edges_num), memory);
      area.flat_edges = bke::bvhtree_from_mesh_edges_ex(flat, mesh->edges(), edges);
    }
    if (const std::optional<Bounds<float3>> b = mesh->bounds_min_max()) {
      for (const int k : IndexRange(8)) {
        const float3 corner((k & 1) ? b->max.x : b->min.x,
                            (k & 2) ? b->max.y : b->min.y,
                            (k & 4) ? b->max.z : b->min.z);
        math::min_max(math::transform_point(scatter_from_local, corner).xy(),
                      area.bounds.min,
                      area.bounds.max);
      }
      area.bounds.min -= float2(area.margin);
      area.bounds.max += float2(area.margin);
    }
  }
  else {
    return std::nullopt;
  }
  if (area.rings.is_empty() && area.lines.is_empty() && area.tree == nullptr) {
    return std::nullopt;
  }
  return area;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Surfaces
 * \{ */

struct Surface {
  bke::BVHTreeFromMesh tree_data;
  float4x4 local_from_scatter;
  float4x4 scatter_from_local;
  float3x3 normal_to_scatter;
  Bounds<float3> bounds;
};

struct SurfaceHit {
  float3 position;
  float3 normal;
};

static std::optional<SurfaceHit> drop_on_surfaces(const Span<Surface> surfaces,
                                                  const float2 &p,
                                                  const float top)
{
  std::optional<SurfaceHit> best;
  for (const Surface &surface : surfaces) {
    if (p.x < surface.bounds.min.x || p.x > surface.bounds.max.x || p.y < surface.bounds.min.y ||
        p.y > surface.bounds.max.y)
    {
      continue;
    }
    const float3 origin = math::transform_point(surface.local_from_scatter, float3(p, top));
    float3 dir = math::transform_direction(surface.local_from_scatter, float3(0, 0, -1));
    const float len = math::length(dir);
    if (len < 1e-12f) {
      continue;
    }
    dir /= len;
    BVHTreeRayHit hit;
    hit.index = -1;
    hit.dist = FLT_MAX;
    BLI_bvhtree_ray_cast(surface.tree_data.tree,
                         origin,
                         dir,
                         0.0f,
                         &hit,
                         surface.tree_data.raycast_callback,
                         const_cast<bke::BVHTreeFromMesh *>(&surface.tree_data));
    if (hit.index == -1) {
      continue;
    }
    const float3 position = math::transform_point(surface.scatter_from_local, float3(hit.co));
    if (best && best->position.z >= position.z) {
      continue;
    }
    float3 normal = math::normalize(surface.normal_to_scatter * float3(hit.no));
    if (normal.z < 0.0f) {
      normal = -normal;
    }
    best = SurfaceHit{position, normal};
  }
  return best;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Items
 * \{ */

struct ItemInfo {
  bool valid = false;
  bool disabled = false;
  /** Bounds of the item's geometry, in its own space. */
  Bounds<float3> bounds = {float3(-0.5f), float3(0.5f)};
  float radius = 0.5f;
  float weight = 0.0f;
  int reference = -1;
  int lod_reference = -1;
  /** The objects to use of a collection that also holds the scatter itself. */
  std::optional<Vector<Object *>> collection_objects;
};

static bool instances_object(const Object &ob, const Object &target, Set<const Object *> &visited);

static bool is_or_instances_object(const Object *ob,
                                   const Object &target,
                                   Set<const Object *> &visited)
{
  return ob != nullptr && (ob == &target || instances_object(*ob, target, visited));
}

static bool collection_instances_object(Collection *collection,
                                        const Object &target,
                                        Set<const Object *> &visited)
{
  if (collection == nullptr) {
    return false;
  }
  FOREACH_COLLECTION_OBJECT_RECURSIVE_BEGIN (collection, ob) {
    if (is_or_instances_object(ob, target, visited)) {
      return true;
    }
  }
  FOREACH_COLLECTION_OBJECT_RECURSIVE_END;
  return false;
}

/** True when \a ob shows \a target through scatters or collection instances. Takes original
 * objects: with a dependency cycle the evaluated ones may not be there yet. */
static bool instances_object(const Object &ob, const Object &target, Set<const Object *> &visited)
{
  if (ob.modifiers.is_empty() && ob.instance_collection == nullptr) {
    return false;
  }
  if (!visited.add(&ob)) {
    return false;
  }
  if ((ob.transflag & OB_DUPLICOLLECTION) &&
      collection_instances_object(ob.instance_collection, target, visited))
  {
    return true;
  }
  for (const ModifierData &md : ob.modifiers) {
    if (md.type != eModifierType_Scatter) {
      continue;
    }
    const ScatterModifierData &smd = reinterpret_cast<const ScatterModifierData &>(md);
    for (const ScatterItem &item : Span(smd.items, smd.items_num)) {
      if (is_or_instances_object(item.object, target, visited) ||
          is_or_instances_object(item.lod_object, target, visited) ||
          collection_instances_object(item.collection, target, visited))
      {
        return true;
      }
    }
  }
  return false;
}

/** True when scattering \a ob on \a self would never end: it is \a self, or it shows it. */
static bool leads_back_to(const Object *ob, const Object *self)
{
  Set<const Object *> visited;
  return is_or_instances_object(DEG_get_original(ob), *DEG_get_original(self), visited);
}

/** The visible objects of the collection that can be scattered, when some of them lead back to the
 * scatter itself. Nothing when the whole collection can be used. */
static std::optional<Vector<Object *>> collection_without_self(Collection *collection,
                                                               const Object *self,
                                                               const eEvaluationMode mode)
{
  Set<const Object *> excluded;
  FOREACH_COLLECTION_OBJECT_RECURSIVE_BEGIN (collection, ob) {
    if (leads_back_to(ob, self)) {
      excluded.add(ob);
    }
  }
  FOREACH_COLLECTION_OBJECT_RECURSIVE_END;
  if (excluded.is_empty()) {
    return std::nullopt;
  }
  Vector<Object *> objects;
  FOREACH_COLLECTION_VISIBLE_OBJECT_RECURSIVE_BEGIN (collection, ob, mode) {
    if (!excluded.contains(ob)) {
      objects.append(ob);
    }
  }
  FOREACH_COLLECTION_VISIBLE_OBJECT_RECURSIVE_END;
  return objects;
}

static std::optional<Bounds<float3>> collection_bounds(
    Collection *collection, const std::optional<Vector<Object *>> &only)
{
  std::optional<Bounds<float3>> result;
  FOREACH_COLLECTION_OBJECT_RECURSIVE_BEGIN (collection, ob) {
    if (only && !only->contains(ob)) {
      continue;
    }
    if (const std::optional<Bounds<float3>> b = BKE_object_boundbox_get(ob)) {
      for (const int k : IndexRange(8)) {
        const float3 corner((k & 1) ? b->max.x : b->min.x,
                            (k & 2) ? b->max.y : b->min.y,
                            (k & 4) ? b->max.z : b->min.z);
        const float3 p = math::transform_point(ob->object_to_world(), corner) -
                         float3(collection->instance_offset);
        if (result) {
          math::min_max(p, result->min, result->max);
        }
        else {
          result = Bounds<float3>{p, p};
        }
      }
    }
  }
  FOREACH_COLLECTION_OBJECT_RECURSIVE_END;
  return result;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Effects (rules)
 * \{ */

/** A rule, ready to be read at every item (in the scatter object's space). */
struct RuleEval {
  int input = MOD_SCATTER_RULE_ALTITUDE;
  int target = MOD_SCATTER_RULE_DENSITY;
  float input_from = 0.0f, input_to = 1.0f;
  float value_from = 1.0f, value_to = 1.0f;
  float noise_size = 10.0f;
  float noise_seed = 0.0f;
  /** Object distance: a mesh's surface, a curve's points, or the origin. */
  const bke::bvh::Tree *tree = nullptr;
  float4x4 local_from_scatter;
  float4x4 scatter_from_local;
  struct KDTreeFree {
    void operator()(KDTree<float3> *tree) const
    {
      kdtree_free(tree);
    }
  };
  std::unique_ptr<KDTree<float3>, KDTreeFree> kdtree;
  float3 origin;

  float object_distance(const float3 &p) const
  {
    if (tree) {
      const float3 co = math::transform_point(local_from_scatter, p);
      if (const std::optional<bke::bvh::ClosestPointResult> nearest = tree->closest_point(co)) {
        return math::distance(p, math::transform_point(scatter_from_local, nearest->position));
      }
    }
    if (kdtree) {
      KDTreeNearest<float3> nearest;
      if (kdtree_find_nearest(kdtree.get(), p, &nearest) != -1) {
        return nearest.dist;
      }
    }
    return math::distance(p, origin);
  }
};

/** Points along a curve object, in the scatter's space, at most #step apart. */
static void curve_points(const Object &ob, const float4x4 &scatter_from_local, Vector<float3> &r)
{
  auto add = [&](const bke::CurvesGeometry &curves) {
    const Span<float3> positions = curves.evaluated_positions();
    const OffsetIndices<int> points_by_curve = curves.evaluated_points_by_curve();
    const VArray<bool> cyclic = curves.cyclic();
    for (const int c : curves.curves_range()) {
      const IndexRange points = points_by_curve[c];
      const int segments = int(points.size()) - (cyclic[c] ? 0 : 1);
      for (int k = 0; k < std::max(segments, 1); k++) {
        const float3 a = math::transform_point(scatter_from_local, positions[points[k]]);
        const float3 b = math::transform_point(
            scatter_from_local, positions[points[(k + 1) % points.size()]]);
        const int steps = std::clamp(int(math::distance(a, b) / 0.1f), 1, 1000);
        for (int s = 0; s < steps; s++) {
          r.append(math::interpolate(a, b, float(s) / steps));
        }
      }
      if (!points.is_empty()) {
        r.append(math::transform_point(scatter_from_local, positions[points.last()]));
      }
    }
  };
  if (ob.type == OB_CURVES_LEGACY && ob.data) {
    Curves *curves_id = bke::curve_legacy_to_curves(*reinterpret_cast<const Curve *>(ob.data));
    if (curves_id) {
      add(curves_id->geometry.wrap());
      BKE_id_free(nullptr, &curves_id->id);
    }
  }
  else if (ob.type == OB_CURVES) {
    const bke::GeometrySet geometry = bke::object_get_evaluated_geometry_set(ob);
    if (const Curves *curves_id = geometry.get_curves()) {
      add(curves_id->geometry.wrap());
    }
  }
}

static Vector<RuleEval> build_rules(const ScatterModifierData &smd,
                                    const Object *self,
                                    const float4x4 &scatter_from_world,
                                    const bool have_camera)
{
  Vector<RuleEval> rules;
  for (const int r : IndexRange(smd.rules_num)) {
    const ScatterRule &src = smd.rules[r];
    if (src.flag & MOD_SCATTER_RULE_DISABLED) {
      continue;
    }
    if (src.input == MOD_SCATTER_RULE_CAMERA && !have_camera) {
      continue;
    }
    RuleEval rule;
    rule.input = src.input;
    rule.target = src.target;
    rule.input_from = src.input_from;
    rule.input_to = src.input_to;
    rule.value_from = src.value_from;
    rule.value_to = src.value_to;
    rule.noise_size = std::max(src.noise_size, 1e-3f);
    rule.noise_seed = float(r) * 7.31f + float(smd.seed % 1000) * 0.137f;
    if (src.input == MOD_SCATTER_RULE_OBJECT) {
      const Object *ob = src.object;
      if (ob == nullptr || ob == self) {
        continue;
      }
      rule.scatter_from_local = scatter_from_world * ob->object_to_world();
      rule.local_from_scatter = math::invert(rule.scatter_from_local);
      rule.origin = rule.scatter_from_local.location();
      if (ob->type == OB_MESH) {
        if (const Mesh *mesh = evaluated_mesh(ob)) {
          if (mesh->faces_num > 0) {
            rule.tree = &mesh->bvh_tris();
          }
          else if (mesh->verts_num > 0) {
            rule.tree = &mesh->bvh_verts();
          }
        }
      }
      else if (ELEM(ob->type, OB_CURVES_LEGACY, OB_CURVES)) {
        Vector<float3> points;
        curve_points(*ob, rule.scatter_from_local, points);
        if (!points.is_empty()) {
          rule.kdtree.reset(kdtree_new<float3>(uint(points.size())));
          for (const int i : points.index_range()) {
            kdtree_insert(rule.kdtree.get(), i, points[i]);
          }
          kdtree_balance(rule.kdtree.get());
        }
      }
    }
    rules.append(std::move(rule));
  }
  return rules;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Viewport proxies
 * \{ */

/** Points of an item's geometry in its own space (every n-th vertex of big meshes). */
static void gather_item_points(const ScatterItem &src, Vector<float3> &r_points)
{
  constexpr int max_points = 200000;
  auto add_mesh = [&](const Object *ob, const float4x4 &transform) {
    if (ob->type != OB_MESH) {
      return;
    }
    const Mesh *mesh = evaluated_mesh(ob);
    if (mesh == nullptr) {
      return;
    }
    const Span<float3> positions = mesh->vert_positions();
    const int step = std::max<int>(1, int(positions.size() / max_points));
    for (int i = 0; i < positions.size(); i += step) {
      r_points.append(math::transform_point(transform, positions[i]));
    }
  };
  if (src.object) {
    add_mesh(src.object, float4x4::identity());
  }
  else if (src.collection) {
    FOREACH_COLLECTION_OBJECT_RECURSIVE_BEGIN (src.collection, ob) {
      float4x4 transform = ob->object_to_world();
      transform.location() -= float3(src.collection->instance_offset);
      add_mesh(ob, transform);
    }
    FOREACH_COLLECTION_OBJECT_RECURSIVE_END;
  }
}

/**
 * A light stand-in with the item's silhouette: 12 sides around its vertical axis, whose width
 * follows the item's own outline in 8 height bands (about 100 faces, whatever the item has).
 */
static Mesh *proxy_mesh(const Span<float3> points, const Bounds<float3> &bounds)
{
  constexpr int S = 12, B = 8;
  const float2 center = ((bounds.min + bounds.max) * 0.5f).xy();
  const float z0 = bounds.min.z;
  const float height = std::max(bounds.max.z - bounds.min.z, 1e-4f);
  float radius[B][S] = {};
  for (const float3 &p : points) {
    const int b = std::clamp(int((p.z - z0) / height * B), 0, B - 1);
    const float2 d = p.xy() - center;
    const float angle = std::atan2(d.y, d.x);
    const int s = std::clamp(int((angle + float(M_PI)) / float(2.0 * M_PI) * S), 0, S - 1);
    radius[b][s] = std::max(radius[b][s], math::length(d));
  }
  const float fallback = std::max(
      math::reduce_max(float2(bounds.max - bounds.min).xy()) * 0.5f, 1e-3f);
  for (int b = 0; b < B; b++) {
    float widest = 0.0f;
    for (int s = 0; s < S; s++) {
      widest = std::max(widest, radius[b][s]);
    }
    if (points.is_empty()) {
      widest = fallback;
    }
    /* Sides without vertices (a sparse branch) are filled in, so the stand-in stays round. */
    for (int s = 0; s < S; s++) {
      radius[b][s] = std::max({radius[b][s], widest * 0.55f, 1e-3f});
    }
  }

  const int rings = B + 1;
  const int verts_num = rings * S + 2;
  const int faces_num = B * S + 2 * S;
  const int corners_num = B * S * 4 + 2 * S * 3;
  Mesh *mesh = BKE_mesh_new_nomain(verts_num, 0, faces_num, corners_num);
  MutableSpan<float3> positions = mesh->vert_positions_for_write();
  for (int k = 0; k < rings; k++) {
    const float z = z0 + height * float(k) / B;
    for (int s = 0; s < S; s++) {
      float r = std::max(radius[std::max(k - 1, 0)][s], radius[std::min(k, B - 1)][s]);
      if (k == 0 || k == B) {
        r *= 0.6f; /* Rounded top and bottom instead of a flat cut. */
      }
      const float angle = -float(M_PI) + (float(s) + 0.5f) * float(2.0 * M_PI) / S;
      positions[k * S + s] = float3(
          center.x + r * std::cos(angle), center.y + r * std::sin(angle), z);
    }
  }
  const int bottom = rings * S, top = rings * S + 1;
  positions[bottom] = float3(center, z0);
  positions[top] = float3(center, z0 + height);

  MutableSpan<int> offsets = mesh->face_offsets_for_write();
  MutableSpan<int> corner_verts = mesh->corner_verts_for_write();
  int face = 0, corner = 0;
  auto add_face = [&](const std::initializer_list<int> verts) {
    offsets[face++] = corner;
    for (const int v : verts) {
      corner_verts[corner++] = v;
    }
  };
  for (int k = 0; k < B; k++) {
    for (int s = 0; s < S; s++) {
      const int s1 = (s + 1) % S;
      add_face({k * S + s, k * S + s1, (k + 1) * S + s1, (k + 1) * S + s});
    }
  }
  for (int s = 0; s < S; s++) {
    const int s1 = (s + 1) % S;
    add_face({bottom, s1, s});
    add_face({top, B * S + s, B * S + s1});
  }
  offsets[face] = corner;
  bke::mesh_calc_edges(*mesh, false, false);
  return mesh;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Placement
 * \{ */

/** Pick an item by its weight, from a random number in [0, 1). */
static int pick_item(const Span<ItemInfo> items, const float weight_total, const float r)
{
  float pick = r * weight_total;
  int item = -1;
  for (const int i : items.index_range()) {
    if (items[i].weight <= 0.0f || !items[i].valid) {
      continue;
    }
    item = i;
    if (pick < items[i].weight) {
      break;
    }
    pick -= items[i].weight;
  }
  return item;
}

/** #pick_item among the items of `mask` only (a bit per item, 0: all). */
static int pick_item_masked(const Span<ItemInfo> items, const uint32_t mask, const float r)
{
  float total = 0.0f;
  for (const int i : items.index_range()) {
    if (items[i].valid && items[i].weight > 0.0f && i < 31 && (mask >> i) & 1u) {
      total += items[i].weight;
    }
  }
  if (total <= 0.0f) {
    return -1;
  }
  float pick = r * total;
  int item = -1;
  for (const int i : items.index_range()) {
    if (!(items[i].valid && items[i].weight > 0.0f && i < 31 && (mask >> i) & 1u)) {
      continue;
    }
    item = i;
    if (pick < items[i].weight) {
      break;
    }
    pick -= items[i].weight;
  }
  return item;
}

/**
 * Clusters: the plane is split in patches (Voronoi cells of the cluster size), each with one
 * item. Roughness bends the patch borders with noise, the blur mixes the two nearest patches
 * near their border, and the noise mixes in items picked at random.
 */
static int pick_clustered(const ScatterModifierData &smd,
                          const Span<ItemInfo> items,
                          const float weight_total,
                          const float2 &p,
                          const CellRandom &rnd,
                          const uint32_t seed)
{
  if (rnd.get(15) < smd.cluster_noise) {
    return pick_item(items, weight_total, rnd.get(3));
  }
  const float size = std::max(smd.cluster_size, 1e-3f);
  float2 q = p / size;
  if (smd.cluster_roughness > 0.0f) {
    const float z = float(seed % 1024u) * 0.37f;
    const float2 warp(noise::perlin_signed(float3(q * 2.0f, z)),
                      noise::perlin_signed(float3(q * 2.0f + float2(17.3f, 5.1f), z)));
    q += warp * (0.6f * smd.cluster_roughness);
  }
  const int cx = int(std::floor(q.x)), cy = int(std::floor(q.y));
  float d1 = FLT_MAX, d2 = FLT_MAX;
  uint32_t h1 = 0, h2 = 0;
  for (int ox = -1; ox <= 1; ox++) {
    for (int oy = -1; oy <= 1; oy++) {
      const uint32_t h = noise::hash(uint32_t(cx + ox), uint32_t(cy + oy), seed ^ 0x5bd1e995u);
      const float2 center(float(cx + ox) + noise::hash_to_float(h, 1u, 2u),
                          float(cy + oy) + noise::hash_to_float(h, 3u, 4u));
      const float d = math::distance(q, center);
      if (d < d1) {
        d2 = d1;
        h2 = h1;
        d1 = d;
        h1 = h;
      }
      else if (d < d2) {
        d2 = d;
        h2 = h;
      }
    }
  }
  uint32_t cell = h1;
  const float blur = std::clamp(smd.cluster_blur, 0.0f, 1.0f) * 0.5f;
  if (blur > 0.0f && d2 - d1 < blur) {
    const float mix = 0.5f * (1.0f - (d2 - d1) / blur);
    if (rnd.get(14) < mix) {
      cell = h2;
    }
  }
  return pick_item(items, weight_total, noise::hash_to_float(cell, 7u, 11u));
}

/** The camera, in the scatter object's space. */
struct CameraView {
  float4x4 camera_from_scatter;
  float3 position;
  bool ortho = false;
  rctf plane;
  float clip_start = 0.1f;
};

static std::optional<CameraView> camera_view(const ScatterModifierData &smd,
                                             const ModifierEvalContext &ctx,
                                             const float4x4 &world_from_scatter)
{
  const Scene *scene = DEG_get_evaluated_scene(ctx.depsgraph);
  const Object *camera = smd.camera ? smd.camera : (scene ? scene->camera : nullptr);
  if (camera == nullptr) {
    return std::nullopt;
  }
  CameraView view;
  /* The scale of a camera object does not change what it sees. */
  float4x4 world_from_camera = camera->object_to_world();
  for (const int axis : IndexRange(3)) {
    const float3 dir = world_from_camera[axis].xyz();
    const float len = math::length(dir);
    if (len > 1e-12f) {
      world_from_camera[axis] = float4(dir / len, 0.0f);
    }
  }
  view.camera_from_scatter = math::invert(world_from_camera) * world_from_scatter;
  view.position = math::transform_point(math::invert(world_from_scatter),
                                        camera->object_to_world().location());
  if (camera->type == OB_CAMERA) {
    CameraParams params;
    BKE_camera_params_init(&params);
    BKE_camera_params_from_object(&params, camera);
    int width = 1920, height = 1080;
    float aspx = 1.0f, aspy = 1.0f;
    if (scene) {
      BKE_render_resolution(&scene->r, false, &width, &height);
      aspx = scene->r.xasp;
      aspy = scene->r.yasp;
    }
    BKE_camera_params_compute_viewplane(&params, width, height, aspx, aspy);
    view.ortho = params.is_ortho;
    view.plane = params.viewplane;
    view.clip_start = params.clip_start;
  }
  else {
    /* Not a camera: a 90 degree view. */
    view.plane = {-0.1f, 0.1f, -0.1f, 0.1f};
    view.clip_start = 0.1f;
  }
  const float ex = (view.plane.xmax - view.plane.xmin) * 0.5f * std::max(smd.camera_expand, 0.0f);
  const float ey = (view.plane.ymax - view.plane.ymin) * 0.5f * std::max(smd.camera_expand, 0.0f);
  view.plane.xmin -= ex;
  view.plane.xmax += ex;
  view.plane.ymin -= ey;
  view.plane.ymax += ey;
  return view;
}

/** Whether the camera sees a sphere at #p (with #radius), or it is just behind the camera. */
static bool camera_sees(const CameraView &view,
                        const ScatterModifierData &smd,
                        const float3 &p,
                        const float radius)
{
  const float3 c = math::transform_point(view.camera_from_scatter, p);
  const float depth = -c.z;
  if (depth <= radius) {
    /* Behind (or at) the camera: kept close by, for shadows and reflections. */
    return math::length(c) <= std::max(smd.camera_back_offset, 0.0f) + radius;
  }
  float x = c.x, y = c.y, r = radius;
  if (!view.ortho) {
    const float k = view.clip_start / depth;
    x *= k;
    y *= k;
    r *= k;
  }
  return x + r >= view.plane.xmin && x - r <= view.plane.xmax && y + r >= view.plane.ymin &&
         y - r <= view.plane.ymax;
}

struct Placed {
  float4x4 transform;
  int item;
  bool lod = false;
  float radius;
  float random;
  uint32_t order;
  float4 color;
};

/** The tint of one item: a color between the two tints, jittered in HSV, towards white. */
static float4 item_tint(const ScatterModifierData &smd, const CellRandom &rnd)
{
  const float t = rnd.get(18);
  float3 rgb = float3(smd.tint_color_a) * (1.0f - t) + float3(smd.tint_color_b) * t;
  float h, s, v;
  rgb_to_hsv(rgb.x, rgb.y, rgb.z, &h, &s, &v);
  h += (rnd.get(19) - 0.5f) * 2.0f * smd.tint_hue;
  h -= std::floor(h);
  s = std::clamp(s * (1.0f + (rnd.get(20) - 0.5f) * 2.0f * smd.tint_saturation), 0.0f, 1.0f);
  v = std::max(v * (1.0f + (rnd.get(21) - 0.5f) * 2.0f * smd.tint_value), 0.0f);
  hsv_to_rgb(h, s, v, &rgb.x, &rgb.y, &rgb.z);
  const float k = std::clamp(smd.tint_strength, 0.0f, 1.0f);
  rgb = float3(1.0f) * (1.0f - k) + rgb * k;
  /* Alpha 1 marks a tinted instance: materials mix by it, so objects outside the scatter (with
   * no such attribute, read as 0) keep their color. */
  return float4(rgb, 1.0f);
}

static float map_sample(const ImBuf *ibuf, const ScatterModifierData &smd, float u, float v);

static float map_value(const ImBuf *ibuf, const ScatterModifierData &smd, const float2 &p)
{
  const float c = std::cos(-smd.map_rotation), s = std::sin(-smd.map_rotation);
  const float2 q = p - float2(smd.map_offset);
  const float2 r(q.x * c - q.y * s, q.x * s + q.y * c);
  return map_sample(ibuf,
                    smd,
                    r.x / std::max(smd.map_size[0], 1e-6f) + 0.5f,
                    r.y / std::max(smd.map_size[1], 1e-6f) + 0.5f);
}

/** UV mode: the map covers one UV tile, repeated. */
static float map_value_uv(const ImBuf *ibuf, const ScatterModifierData &smd, const float2 &uv)
{
  return map_sample(ibuf, smd, uv.x, uv.y);
}

static float map_sample(const ImBuf *ibuf, const ScatterModifierData &smd, float u, float v)
{
  u -= std::floor(u);
  v -= std::floor(v);
  const int x = std::clamp(int(u * ibuf->x), 0, ibuf->x - 1);
  const int y = std::clamp(int(v * ibuf->y), 0, ibuf->y - 1);
  float value;
  if (ibuf->float_buffer.data) {
    const float *px = ibuf->float_buffer.data + (size_t(y) * ibuf->x + x) * ibuf->channels;
    value = ibuf->channels >= 3 ? (px[0] * 0.2126f + px[1] * 0.7152f + px[2] * 0.0722f) : px[0];
  }
  else if (ibuf->byte_buffer.data) {
    const uchar *px = ibuf->byte_buffer.data + (size_t(y) * ibuf->x + x) * 4;
    value = (px[0] * 0.2126f + px[1] * 0.7152f + px[2] * 0.0722f) / 255.0f;
  }
  else {
    value = 1.0f;
  }
  value = std::clamp(value, 0.0f, 1.0f);
  return (smd.flag & MOD_SCATTER_MAP_INVERT) ? 1.0f - value : value;
}

static float curve_value(const CurveMapping *curve, const float t)
{
  return curve ? BKE_curvemapping_evaluateF(curve, 0, t) : t;
}

static float4x4 item_frame(const float3 &up_in,
                           const float3 &translate,
                           const std::optional<float3> x_hint)
{
  const float3 z = math::normalize(up_in);
  float3 x = x_hint ? *x_hint - z * math::dot(*x_hint, z) : float3(1, 0, 0) - z * z.x;
  if (math::length_squared(x) < 1e-8f) {
    x = float3(0, 1, 0) - z * z.y;
  }
  x = math::normalize(x);
  const float3 y = math::cross(z, x);
  float4x4 m = float4x4::identity();
  m.x_axis() = x;
  m.y_axis() = y;
  m.z_axis() = z;
  m.location() = translate;
  return m;
}

static float3x3 euler_xyz(const float3 &r)
{
  const float cx = std::cos(r.x), sx = std::sin(r.x);
  const float cy = std::cos(r.y), sy = std::sin(r.y);
  const float cz = std::cos(r.z), sz = std::sin(r.z);
  float3x3 rx = float3x3::identity(), ry = float3x3::identity(), rz = float3x3::identity();
  rx.y_axis() = float3(0, cx, sx);
  rx.z_axis() = float3(0, -sx, cx);
  ry.x_axis() = float3(cy, 0, -sy);
  ry.z_axis() = float3(sy, 0, cy);
  rz.x_axis() = float3(cz, sz, 0);
  rz.y_axis() = float3(-sz, cz, 0);
  return rz * ry * rx;
}

/* -------------------------------------------------------------------- */
/** \name Candidates
 *
 * Every mode makes candidate positions; they all go through the same checks and transforms.
 * \{ */

struct Candidate {
  CellRandom rnd{0, 0, 0};
  /** Position in the scatter's XY plane, and the height when it is not dropped. */
  float2 p = float2(0.0f);
  float z = 0.0f;
  /** Size factor (Reference mode: the marker's scale). */
  float scale = 1.0f;
  /** Drop onto the surfaces (when there are any). */
  bool drop = true;
  bool skip_areas = false;
  bool skip_includes = false;
  /** Path mode: the X axis follows this direction. */
  bool has_tangent = false;
  float3 tangent = float3(1.0f, 0.0f, 0.0f);
  /** Reference mode: the marker's rotation. */
  bool has_basis = false;
  float3x3 basis = float3x3::identity();
  /** UV mode: already on the surface. */
  bool has_point = false;
  float3 point = float3(0.0f);
  float3 normal = float3(0.0f, 0.0f, 1.0f);
  bool has_uv = false;
  float2 uv = float2(0.0f);
};

static uint32_t name_hash(const char *name)
{
  uint32_t h = 2166136261u;
  for (const char *c = name; *c; c++) {
    h = (h ^ uint32_t(uchar(*c))) * 16777619u;
  }
  return h;
}

/** Parallel rows on both sides of a point of a path. */
static void path_emit(Vector<Candidate> &out,
                      const ScatterModifierData &smd,
                      const float3 &point,
                      float3 tangent,
                      const uint32_t a,
                      const uint32_t b,
                      const uint32_t seed)
{
  const int rows = std::max(smd.path_rows, 1);
  if (math::length_squared(tangent) < 1e-12f) {
    tangent = float3(1.0f, 0.0f, 0.0f);
  }
  tangent = math::normalize(tangent);
  float3 side = math::cross(float3(0.0f, 0.0f, 1.0f), tangent);
  side = math::length_squared(side) > 1e-10f ? math::normalize(side) : float3(0, 1, 0);
  for (int r = 0; r < rows; r++) {
    if (out.size() >= std::max(smd.max_items, 1)) {
      return;
    }
    /* `side` points to the left of the path. Side: -1 the rows go from the path to its left,
     * 0 they are centred on it, 1 they go to its right. */
    const float half_width = float(rows - 1) * 0.5f * smd.path_row_spacing;
    const float lateral = smd.path_lateral + (float(r) * smd.path_row_spacing - half_width) -
                          std::clamp(smd.path_side, -1.0f, 1.0f) * half_width;
    const float3 p = point + side * lateral;
    Candidate c;
    c.rnd = CellRandom{a, b, seed + uint32_t(r) * 101u};
    c.p = p.xy();
    c.z = p.z;
    c.drop = smd.flag & MOD_SCATTER_ON_SURFACES;
    c.skip_includes = true;
    c.has_tangent = smd.flag & MOD_SCATTER_PATH_ALIGN;
    c.tangent = tangent;
    out.append(c);
  }
}

static void path_from_curves(Vector<Candidate> &out,
                             const ScatterModifierData &smd,
                             const bke::CurvesGeometry &curves,
                             const float4x4 &scatter_from_local,
                             const uint32_t area_index,
                             const uint32_t seed)
{
  const VArray<bool> cyclic = curves.cyclic();
  if (smd.flag & MOD_SCATTER_PATH_VERTICES) {
    /* One item on every point of the curve. */
    const Span<float3> positions = curves.positions();
    const OffsetIndices<int> points_by_curve = curves.points_by_curve();
    for (const int curve : curves.curves_range()) {
      const IndexRange points = points_by_curve[curve];
      const int n = points.size();
      for (const int k : IndexRange(n)) {
        const float3 p = math::transform_point(scatter_from_local, positions[points[k]]);
        const int prev = (k > 0) ? k - 1 : (cyclic[curve] ? n - 1 : k);
        const int next = (k < n - 1) ? k + 1 : (cyclic[curve] ? 0 : k);
        const float3 tangent = math::transform_point(scatter_from_local,
                                                     positions[points[next]]) -
                               math::transform_point(scatter_from_local, positions[points[prev]]);
        path_emit(out,
                  smd,
                  p,
                  tangent,
                  area_index * 7919u + uint32_t(curve),
                  uint32_t(k),
                  seed);
      }
    }
    return;
  }
  /* Items at the spacing along the evaluated curve. */
  const Span<float3> positions = curves.evaluated_positions();
  const OffsetIndices<int> points_by_curve = curves.evaluated_points_by_curve();
  const float spacing = std::max(smd.path_spacing, 1e-3f);
  for (const int curve : curves.curves_range()) {
    const IndexRange points = points_by_curve[curve];
    if (points.size() < 2) {
      continue;
    }
    Vector<float3> line;
    for (const int i : points) {
      line.append(math::transform_point(scatter_from_local, positions[i]));
    }
    if (cyclic[curve]) {
      line.append(line.first());
    }
    Vector<float> length(line.size(), 0.0f);
    for (const int i : line.index_range().drop_front(1)) {
      length[i] = length[i - 1] + math::distance(line[i - 1], line[i]);
    }
    const float total = length.last();
    const bool closed = cyclic[curve] && total > 1e-6f;
    int seg = 1;
    /* Positions before the start of an open path are skipped at once. */
    const int first = closed ? 0 : int(std::clamp(-smd.path_offset / spacing - 1.0f, 0.0f, 1e9f));
    for (int k = first;; k++) {
      const CellRandom rnd{area_index * 7919u + uint32_t(curve), uint32_t(k), seed ^ 0x2545F491u};
      float s = smd.path_offset + float(k) * spacing +
                (rnd.get(0) - 0.5f) * spacing * std::clamp(smd.path_spacing_random, 0.0f, 1.0f);
      if (out.size() >= std::max(smd.max_items, 1)) {
        break;
      }
      if (closed) {
        /* Once around: the last item keeps at least half the spacing from the first one. */
        if (k > 0 && float(k) * spacing > total - 0.5f * spacing) {
          break;
        }
        s -= std::floor(s / total) * total;
        if (length[seg - 1] > s) {
          seg = 1;
        }
      }
      else {
        if (s > total + 1e-5f) {
          break;
        }
        if (s < 0.0f) {
          continue;
        }
      }
      s = std::min(s, total);
      while (seg < line.size() - 1 && length[seg] < s) {
        seg++;
      }
      const float seg_len = length[seg] - length[seg - 1];
      const float t = seg_len > 1e-9f ? (s - length[seg - 1]) / seg_len : 0.0f;
      const float3 p = line[seg - 1] + (line[seg] - line[seg - 1]) * t;
      path_emit(out,
                smd,
                p,
                line[seg] - line[seg - 1],
                area_index * 7919u + uint32_t(curve),
                uint32_t(k),
                seed);
    }
  }
}

/** Path mode: items along the include curves. */
static Vector<Candidate> path_candidates(const ScatterModifierData &smd,
                                         const float4x4 &scatter_from_world,
                                         const Object *self,
                                         const uint32_t seed)
{
  Vector<Candidate> out;
  for (const int i : IndexRange(smd.areas_num)) {
    const ScatterArea &src = smd.areas[i];
    Object *ob = src.object;
    if (ob == nullptr || ob == self || (src.flag & MOD_SCATTER_AREA_DISABLED) ||
        src.mode != MOD_SCATTER_AREA_INCLUDE)
    {
      continue;
    }
    const float4x4 scatter_from_local = scatter_from_world * ob->object_to_world();
    if (ob->type == OB_CURVES_LEGACY && ob->data) {
      Curves *curves_id = bke::curve_legacy_to_curves(*reinterpret_cast<const Curve *>(ob->data));
      if (curves_id) {
        path_from_curves(out, smd, curves_id->geometry.wrap(), scatter_from_local, i, seed);
        BKE_id_free(nullptr, &curves_id->id);
      }
    }
    else if (ob->type == OB_CURVES) {
      const bke::GeometrySet geometry = bke::object_get_evaluated_geometry_set(*ob);
      if (const Curves *curves_id = geometry.get_curves()) {
        path_from_curves(out, smd, curves_id->geometry.wrap(), scatter_from_local, i, seed);
      }
    }
  }
  return out;
}

/** Reference mode: one item on every object of the reference collection. */
static Vector<Candidate> reference_candidates(const ScatterModifierData &smd,
                                              const float4x4 &scatter_from_world,
                                              const Object *self,
                                              const uint32_t seed)
{
  Vector<Candidate> out;
  if (smd.reference_collection == nullptr) {
    return out;
  }
  FOREACH_COLLECTION_OBJECT_RECURSIVE_BEGIN (smd.reference_collection, ob) {
    if (ob != self) {
      const float4x4 m = scatter_from_world * ob->object_to_world();
      Candidate c;
      c.rnd = CellRandom{name_hash(ob->id.name + 2), 0x9E37u, seed};
      c.p = m.location().xy();
      c.z = m.location().z;
      c.drop = smd.flag & MOD_SCATTER_ON_SURFACES;
      c.skip_includes = true;
      const float3 lengths(math::length(m.x_axis()), math::length(m.y_axis()), math::length(m.z_axis()));
      if ((smd.flag & MOD_SCATTER_REFERENCE_ROTATION) && lengths.x > 1e-9f && lengths.y > 1e-9f &&
          lengths.z > 1e-9f)
      {
        c.has_basis = true;
        c.basis.x_axis() = m.x_axis() / lengths.x;
        c.basis.y_axis() = m.y_axis() / lengths.y;
        c.basis.z_axis() = m.z_axis() / lengths.z;
      }
      if (smd.flag & MOD_SCATTER_REFERENCE_SCALE) {
        c.scale = (lengths.x + lengths.y + lengths.z) / 3.0f;
      }
      out.append(c);
    }
  }
  FOREACH_COLLECTION_OBJECT_RECURSIVE_END;
  return out;
}

/**
 * UV mode: positions on a grid in the surfaces' UV space, each on the face whose UVs hold it.
 * The grid cell follows the ratio of UV to real area, so the density stays per square meter.
 */
static Vector<Candidate> uv_candidates(const ScatterModifierData &smd,
                                       const float4x4 &scatter_from_world,
                                       const Object *self,
                                       const uint32_t seed,
                                       ModifierData *md)
{
  Vector<Candidate> out;
  const float jitter = std::clamp(smd.randomness, 0.0f, 1.0f);
  for (const int si : IndexRange(smd.surfaces_num)) {
    const ScatterSurface &src = smd.surfaces[si];
    Object *ob = src.object;
    if (ob == nullptr || ob == self || ob->type != OB_MESH ||
        (src.flag & MOD_SCATTER_SURFACE_DISABLED))
    {
      continue;
    }
    const Mesh *mesh = evaluated_mesh(ob);
    if (mesh == nullptr || mesh->faces_num == 0) {
      continue;
    }
    const StringRefNull uv_name = mesh->active_or_default_uv_map_name();
    if (uv_name.is_empty()) {
      BKE_modifier_set_warning(self, md, "UV mode: a surface has no UV map");
      continue;
    }
    const VArraySpan<float2> uvs = *mesh->attributes().lookup<float2>(uv_name,
                                                                      bke::AttrDomain::Corner);
    if (uvs.is_empty()) {
      continue;
    }
    const float4x4 m = scatter_from_world * ob->object_to_world();
    /* Mirrored objects: the corners run the other way round, the outside stays the outside. */
    const float outwards = math::determinant(float3x3(m)) < 0.0f ? -1.0f : 1.0f;
    const Span<float3> positions = mesh->vert_positions();
    const Span<int> corner_verts = mesh->corner_verts();
    const Span<int3> tris = mesh->corner_tris();
    double area3 = 0.0, area_uv = 0.0;
    for (const int3 &tri : tris) {
      const float3 a = math::transform_point(m, positions[corner_verts[tri[0]]]);
      const float3 b = math::transform_point(m, positions[corner_verts[tri[1]]]);
      const float3 c = math::transform_point(m, positions[corner_verts[tri[2]]]);
      area3 += 0.5 * math::length(math::cross(b - a, c - a));
      const float2 ua = uvs[tri[0]], ub = uvs[tri[1]], uc = uvs[tri[2]];
      area_uv += 0.5 * std::abs((ub.x - ua.x) * (uc.y - ua.y) - (uc.x - ua.x) * (ub.y - ua.y));
    }
    if (area3 <= 1e-12 || area_uv <= 1e-12) {
      continue;
    }
    double wanted = area3 * std::max(smd.density, 1e-6f);
    const double limit = double(std::max(smd.max_items, 1));
    float cell_uv = float(std::sqrt(area_uv / std::min(wanted, limit)));
    if (wanted > limit) {
      BKE_modifier_set_warning(self, md, "Density limited by Max Items");
    }
    /* A position on the edge between two triangles is found in both: it counts once. */
    Map<std::pair<int, int>, Vector<float3>> edge_points;
    const float same_point_sq = float(area3 / std::max(std::min(wanted, limit), 1.0)) * 1e-6f;
    for (const int ti : tris.index_range()) {
      const int3 &tri = tris[ti];
      const float2 ua = uvs[tri[0]], ub = uvs[tri[1]], uc = uvs[tri[2]];
      const float det = (ub.x - ua.x) * (uc.y - ua.y) - (uc.x - ua.x) * (ub.y - ua.y);
      if (std::abs(det) < 1e-14f) {
        continue;
      }
      const float2 lo = math::min(ua, math::min(ub, uc)), hi = math::max(ua, math::max(ub, uc));
      const int ix0 = int(std::floor(lo.x / cell_uv)), ix1 = int(std::floor(hi.x / cell_uv));
      const int iy0 = int(std::floor(lo.y / cell_uv)), iy1 = int(std::floor(hi.y / cell_uv));
      const float3 pa = math::transform_point(m, positions[corner_verts[tri[0]]]);
      const float3 pb = math::transform_point(m, positions[corner_verts[tri[1]]]);
      const float3 pc = math::transform_point(m, positions[corner_verts[tri[2]]]);
      const float3 face_normal = math::normalize(math::cross(pb - pa, pc - pa)) * outwards;
      for (int ix = ix0; ix <= ix1; ix++) {
        for (int iy = iy0; iy <= iy1; iy++) {
          const CellRandom rnd{uint32_t(ix), uint32_t(iy), seed ^ (uint32_t(si) * 2654435761u)};
          const float2 q((float(ix) + 0.5f + (rnd.get(0) - 0.5f) * jitter) * cell_uv,
                         (float(iy) + 0.5f + (rnd.get(1) - 0.5f) * jitter) * cell_uv);
          const float w1 = ((q.x - ua.x) * (uc.y - ua.y) - (uc.x - ua.x) * (q.y - ua.y)) / det;
          const float w2 = ((ub.x - ua.x) * (q.y - ua.y) - (q.x - ua.x) * (ub.y - ua.y)) / det;
          const float w0 = 1.0f - w1 - w2;
          const float w_min = std::min({w0, w1, w2});
          if (w_min < -1e-5f) {
            continue;
          }
          const float3 point = pa * w0 + pb * w1 + pc * w2;
          if (w_min < 1e-5f) {
            Vector<float3> &found = edge_points.lookup_or_add_default({ix, iy});
            if (std::any_of(found.begin(), found.end(), [&](const float3 &other) {
                  return math::distance_squared(other, point) <= same_point_sq;
                }))
            {
              continue;
            }
            found.append(point);
          }
          Candidate c;
          c.rnd = rnd;
          c.has_point = true;
          c.point = point;
          c.normal = face_normal;
          c.p = c.point.xy();
          c.z = c.point.z;
          c.skip_areas = true;
          c.has_uv = true;
          c.uv = q;
          out.append(c);
          if (out.size() >= limit) {
            return out;
          }
        }
      }
    }
  }
  return out;
}

/** \} */

static void modify_geometry_set(ModifierData *md,
                                const ModifierEvalContext *ctx,
                                bke::GeometrySet *geometry_set)
{
  ScatterModifierData *smd = reinterpret_cast<ScatterModifierData *>(md);
  Object *self = ctx->object;
  const bool for_render = ctx->flag & MOD_APPLY_RENDER;
  const float4x4 scatter_from_world = math::invert(self->object_to_world());

  /* Items. */
  Array<ItemInfo> items(smd->items_num);
  float weight_total = 0.0f;
  float max_radius = 0.0f;
  for (const int i : items.index_range()) {
    const ScatterItem &src = smd->items[i];
    ItemInfo &info = items[i];
    std::optional<Bounds<float3>> bounds;
    if (src.object && src.object != self && leads_back_to(src.object, self)) {
      /* Two scatters with each other as items. */
      continue;
    }
    if (src.object && src.object != self) {
      bounds = BKE_object_boundbox_get(src.object);
      /* Sun lamps light the whole scene from a direction: copies of one only add up, and Cycles
       * takes at most 32 of them. Point, spot and area lights scatter fine (lamps along a path). */
      info.valid = !(src.object->type == OB_LAMP && src.object->data &&
                     reinterpret_cast<const Light *>(src.object->data)->type == LA_SUN);
    }
    else if (src.collection) {
      info.collection_objects = collection_without_self(
          src.collection, self, DEG_get_mode(ctx->depsgraph));
      bounds = collection_bounds(src.collection, info.collection_objects);
      info.valid = !info.collection_objects || !info.collection_objects->is_empty();
    }
    if (!info.valid) {
      continue;
    }
    if (bounds) {
      info.bounds = *bounds;
    }
    const float3 size = info.bounds.max - info.bounds.min;
    info.radius = src.collision_radius > 0.0f ? src.collision_radius :
                                                 0.5f * std::max(size.x, size.y);
    info.weight = std::max(src.probability, 0.0f);
    info.disabled = src.flag & MOD_SCATTER_ITEM_DISABLED;
    weight_total += info.weight;
    max_radius = std::max(max_radius, info.radius * std::max(src.scale, 0.0f));
  }
  if (smd->flag & MOD_SCATTER_EDITING) {
    /* The items are being edited as objects. */
    return;
  }
  const bool custom = smd->flag & MOD_SCATTER_CUSTOM;
  if (weight_total <= 0.0f && !custom) {
    return;
  }

  /* Areas and surfaces, in the scatter object's space. Painted areas look up their dabs this far
   * around them (item radius and falloff). */
  const float largest_scale = std::max({std::abs(smd->scale_min[0]),
                                        std::abs(smd->scale_max[0]),
                                        std::abs(smd->scale_min[1]),
                                        std::abs(smd->scale_max[1])}) *
                              smd->global_scale;
  const float area_reach = max_radius * largest_scale +
                           ((smd->flag & (MOD_SCATTER_FALLOFF_DENSITY | MOD_SCATTER_FALLOFF_SCALE)) ?
                                std::max(smd->falloff_include, smd->falloff_exclude) :
                                0.0f);
  const bool exclude_distance =
      smd->boundary == MOD_SCATTER_BOUNDARY_SIZE ||
      ((smd->flag & (MOD_SCATTER_FALLOFF_DENSITY | MOD_SCATTER_FALLOFF_SCALE)) &&
       smd->falloff_exclude > 0.0f);
  Vector<Area2D> includes, excludes;
  for (const ScatterArea &src : Span(smd->areas, smd->areas_num)) {
    if (src.object == self) {
      continue;
    }
    if (std::optional<Area2D> area = build_area(
            src, scatter_from_world, area_reach, exclude_distance))
    {
      (area->exclude ? excludes : includes).append(std::move(*area));
    }
    if (src.object == nullptr) {
      /* The paint layer's other half. */
      if (std::optional<Area2D> area = build_area(
              src, scatter_from_world, area_reach, exclude_distance, true))
      {
        excludes.append(std::move(*area));
      }
    }
  }
  const bool has_overrides = std::any_of(
      includes.begin(), includes.end(), [](const Area2D &area) { return area.override; });
  Vector<Surface> surfaces;
  float top = -FLT_MAX;
  for (const ScatterSurface &src : Span(smd->surfaces, smd->surfaces_num)) {
    Object *ob = src.object;
    if (ob == nullptr || ob == self || ob->type != OB_MESH ||
        (src.flag & MOD_SCATTER_SURFACE_DISABLED))
    {
      continue;
    }
    const Mesh *mesh = evaluated_mesh(ob);
    if (mesh == nullptr || mesh->faces_num == 0) {
      continue;
    }
    Surface surface;
    surface.tree_data = mesh->bvh_corner_tris();
    if (surface.tree_data.tree == nullptr) {
      continue;
    }
    surface.scatter_from_local = scatter_from_world * ob->object_to_world();
    surface.local_from_scatter = math::invert(surface.scatter_from_local);
    surface.normal_to_scatter = math::transpose(
        math::invert(float3x3(surface.scatter_from_local)));
    std::optional<Bounds<float3>> b = mesh->bounds_min_max();
    if (!b) {
      continue;
    }
    surface.bounds = {float3(FLT_MAX), float3(-FLT_MAX)};
    for (const int k : IndexRange(8)) {
      const float3 corner((k & 1) ? b->max.x : b->min.x,
                          (k & 2) ? b->max.y : b->min.y,
                          (k & 4) ? b->max.z : b->min.z);
      math::min_max(math::transform_point(surface.scatter_from_local, corner),
                    surface.bounds.min,
                    surface.bounds.max);
    }
    top = std::max(top, surface.bounds.max.z + 1.0f);
    surfaces.append(std::move(surface));
  }

  /* The distribution map. */
  ImBuf *ibuf = nullptr;
  void *lock = nullptr;
  if (smd->distribution_map) {
    ibuf = BKE_image_acquire_ibuf(smd->distribution_map, nullptr, &lock);
  }

  const uint32_t seed = uint32_t(smd->seed) * 2654435761u + 17u;
  const bool use_falloff = smd->flag & (MOD_SCATTER_FALLOFF_DENSITY | MOD_SCATTER_FALLOFF_SCALE);
  const float falloff_include = use_falloff ? std::max(smd->falloff_include, 0.0f) : 0.0f;
  const float falloff_exclude = use_falloff ? std::max(smd->falloff_exclude, 0.0f) : 0.0f;
  const float falloff_strength = std::clamp(smd->falloff_strength, 0.0f, 1.0f);
  const CurveMapping *density_curve = smd->falloff_density_curve;
  const CurveMapping *scale_curve = smd->falloff_scale_curve;
  if (use_falloff) {
    /* Before the threads read them. */
    if (smd->falloff_density_curve) {
      BKE_curvemapping_init(smd->falloff_density_curve);
    }
    if (smd->falloff_scale_curve) {
      BKE_curvemapping_init(smd->falloff_scale_curve);
    }
  }
  const bool size_check = smd->boundary == MOD_SCATTER_BOUNDARY_SIZE;
  const float slope_min = smd->slope_min, slope_max = smd->slope_max;

  /* The camera. */
  const bool camera_active = for_render || (smd->flag & MOD_SCATTER_CAMERA_VIEWPORT);
  const int camera_flags = smd->flag &
                           (MOD_SCATTER_CAMERA_CLIP | MOD_SCATTER_CAMERA_FAR |
                            MOD_SCATTER_DISTANCE_DENSITY | MOD_SCATTER_DISTANCE_SCALE |
                            MOD_SCATTER_LOD);
  std::optional<CameraView> camera;
  if (camera_active && camera_flags) {
    camera = camera_view(*smd, *ctx, self->object_to_world());
  }
  /* Shadows and effects by distance use the camera in the viewport too (rendered view). */
  bool camera_rule = false;
  for (const ScatterRule &rule : Span(smd->rules, smd->rules_num)) {
    camera_rule |= !(rule.flag & MOD_SCATTER_RULE_DISABLED) &&
                   rule.input == MOD_SCATTER_RULE_CAMERA;
  }
  camera_rule |= smd->look_at == MOD_SCATTER_LOOK_AT_CAMERA;
  std::optional<CameraView> any_camera = camera;
  if (!any_camera && (camera_rule || (smd->flag & MOD_SCATTER_SHADOW_DISTANCE))) {
    any_camera = camera_view(*smd, *ctx, self->object_to_world());
  }
  const Vector<RuleEval> rules = build_rules(
      *smd, self, scatter_from_world, any_camera.has_value());

  /* Look At: the point the items face, in the scatter's space. */
  std::optional<float3> look_target;
  if (smd->look_at == MOD_SCATTER_LOOK_AT_CAMERA && any_camera) {
    look_target = any_camera->position;
  }
  else if (smd->look_at == MOD_SCATTER_LOOK_AT_OBJECT && smd->look_at_object &&
           smd->look_at_object != self)
  {
    look_target = math::transform_point(scatter_from_world,
                                        smd->look_at_object->object_to_world().location());
  }

  /* Avoid: the items of other scatters, with their radius, that these keep clear of. */
  struct AvoidSet {
    struct KDTreeFree {
      void operator()(KDTree<float3> *tree) const
      {
        kdtree_free(tree);
      }
    };
    std::unique_ptr<KDTree<float3>, KDTreeFree> tree;
    Vector<float> radii;
    float max_radius = 0.0f;
    float margin = 0.0f;
  };
  Vector<AvoidSet> avoid_sets;
  for (const ScatterAvoid &avoid : Span(smd->avoids, smd->avoids_num)) {
    const Object *other = avoid.object;
    if (other == nullptr || other == self || (avoid.flag & MOD_SCATTER_AVOID_DISABLED)) {
      continue;
    }
    const bke::GeometrySet other_geometry = bke::object_get_evaluated_geometry_set(*other);
    const float4x4 to_scatter = scatter_from_world * other->object_to_world();
    Vector<float3> points;
    AvoidSet set;
    set.margin = std::max(avoid.margin, 0.0f);
    if (const bke::Instances *instances = other_geometry.get_instances()) {
      const VArray<float> radius = *instances->attributes().lookup_or_default<float>(
          "scatter_radius", bke::AttrDomain::Instance, 0.0f);
      const Span<float4x4> transforms = instances->transforms();
      for (const int i : transforms.index_range()) {
        points.append(math::transform_point(to_scatter, transforms[i].location()));
        set.radii.append(radius[i]);
      }
    }
    else if (const PointCloud *cloud = other_geometry.get_pointcloud()) {
      /* The other scatter shows points in the viewport. */
      const VArray<float> radius = *cloud->attributes().lookup_or_default<float>(
          "scatter_radius", bke::AttrDomain::Point, 0.0f);
      const Span<float3> positions = cloud->positions();
      for (const int i : positions.index_range()) {
        points.append(math::transform_point(to_scatter, positions[i]));
        set.radii.append(radius[i]);
      }
    }
    if (points.is_empty()) {
      continue;
    }
    set.tree.reset(kdtree_new<float3>(uint(points.size())));
    for (const int i : points.index_range()) {
      kdtree_insert(set.tree.get(), i, points[i]);
      set.max_radius = std::max(set.max_radius, set.radii[i]);
    }
    kdtree_balance(set.tree.get());
    avoid_sets.append(std::move(set));
  }

  const int mode = smd->distribution_mode;
  const bool uv_mode = mode == MOD_SCATTER_MODE_AREA && smd->surface_mode == MOD_SCATTER_SURFACE_UV;

  /* One candidate position: kept when it passes the map, the areas, the surfaces and the limits,
   * then given its item and transform. */
  auto process = [&](const Candidate &c) -> std::optional<Placed> {
    const CellRandom &rnd = c.rnd;
    float2 p = c.p;

    /* Distribution map. */
    if (ibuf) {
      const float value = c.has_uv ? map_value_uv(ibuf, *smd, c.uv) : map_value(ibuf, *smd, p);
      if (smd->flag & MOD_SCATTER_MAP_DENSITY) {
        if (rnd.get(2) >= value) {
          return std::nullopt;
        }
      }
      else if (value <= smd->map_threshold) {
        return std::nullopt;
      }
    }

    /* An include area with its own density, scale or items: the last one the point is in. */
    const Area2D *override_area = nullptr;
    if (has_overrides && !c.skip_areas && !c.skip_includes) {
      for (const Area2D &area : includes) {
        if (area.override && p.x >= area.bounds.min.x && p.x <= area.bounds.max.x &&
            p.y >= area.bounds.min.y && p.y <= area.bounds.max.y && area_depth(area, p) > 0.0f)
        {
          override_area = &area;
        }
      }
      if (override_area && override_area->density < 1.0f &&
          rnd.get(41) >= override_area->density)
      {
        return std::nullopt;
      }
    }

    /* Which item. */
    int item = smd->diversity == MOD_SCATTER_DIVERSITY_CLUSTERS ?
                   pick_clustered(*smd, items, weight_total, p, rnd, seed) :
                   pick_item(items, weight_total, rnd.get(3));
    if (override_area && override_area->items_mask != 0 &&
        (item < 0 || item >= 31 || !((override_area->items_mask >> item) & 1u)))
    {
      item = pick_item_masked(items, override_area->items_mask, rnd.get(42));
    }
    if (item < 0 || items[item].disabled) {
      return std::nullopt;
    }
    const ScatterItem &src = smd->items[item];

    /* Random scale (needed for the size check). */
    float3 scale;
    if (smd->flag & MOD_SCATTER_LOCK_SCALE) {
      scale = float3(lerp(smd->scale_min[0], smd->scale_max[0], rnd.get(4)));
    }
    else {
      scale = float3(lerp(smd->scale_min[0], smd->scale_max[0], rnd.get(4)),
                     lerp(smd->scale_min[1], smd->scale_max[1], rnd.get(5)),
                     lerp(smd->scale_min[2], smd->scale_max[2], rnd.get(6)));
    }
    scale *= src.scale * smd->global_scale * c.scale;
    if (override_area) {
      scale *= override_area->scale;
    }
    const float radius = items[item].radius * std::max(std::abs(scale.x), std::abs(scale.y));
    const float need = size_check ? radius : 0.0f;

    /* Areas: how deep inside the includes, how far from the excludes. */
    float inside_depth = FLT_MAX;
    float outside_distance = FLT_MAX;
    if (!c.skip_areas) {
      if (!includes.is_empty() && !c.skip_includes) {
        inside_depth = -FLT_MAX;
        for (const Area2D &area : includes) {
          if (p.x < area.bounds.min.x || p.x > area.bounds.max.x || p.y < area.bounds.min.y ||
              p.y > area.bounds.max.y)
          {
            continue;
          }
          inside_depth = std::max(inside_depth, area_depth(area, p));
          if (inside_depth > need + falloff_include) {
            break;
          }
        }
        if (inside_depth <= need) {
          return std::nullopt;
        }
      }
      const float reach = std::max(need, falloff_exclude);
      for (const Area2D &area : excludes) {
        if (p.x < area.bounds.min.x - reach || p.x > area.bounds.max.x + reach ||
            p.y < area.bounds.min.y - reach || p.y > area.bounds.max.y + reach)
        {
          continue;
        }
        outside_distance = std::min(outside_distance, -area_depth(area, p));
        if (outside_distance < need) {
          break;
        }
      }
      if (outside_distance < need) {
        return std::nullopt;
      }
    }

    /* Falloff: 0 at the edge, 1 at the falloff distance and beyond. */
    if (use_falloff) {
      float t = 1.0f;
      if (falloff_include > 0.0f && inside_depth < FLT_MAX) {
        t = std::min(t, std::clamp((inside_depth - need) / falloff_include, 0.0f, 1.0f));
      }
      if (falloff_exclude > 0.0f && outside_distance < FLT_MAX) {
        t = std::min(t, std::clamp((outside_distance - need) / falloff_exclude, 0.0f, 1.0f));
      }
      if (t < 1.0f) {
        if (smd->flag & MOD_SCATTER_FALLOFF_DENSITY) {
          const float f = lerp(1.0f, curve_value(density_curve, t), falloff_strength);
          if (rnd.get(16) >= f) {
            return std::nullopt;
          }
        }
        if (smd->flag & MOD_SCATTER_FALLOFF_SCALE) {
          const float f = std::max(lerp(1.0f, curve_value(scale_curve, t), falloff_strength),
                                   0.0f);
          if (smd->flag & MOD_SCATTER_FALLOFF_HEIGHT_ONLY) {
            scale.z *= f;
          }
          else {
            scale *= f;
          }
        }
      }
    }

    /* Random translation. */
    const float3 translate(lerp(smd->translate_min[0], smd->translate_max[0], rnd.get(7)),
                           lerp(smd->translate_min[1], smd->translate_max[1], rnd.get(8)),
                           lerp(smd->translate_min[2], smd->translate_max[2], rnd.get(9)));

    /* Where it stands. */
    float3 position;
    float3 normal(0.0f, 0.0f, 1.0f);
    if (c.has_point) {
      /* On the surface already (UV mode): move along the surface. */
      const float4x4 tangent_frame = item_frame(c.normal, c.point, std::nullopt);
      position = c.point + tangent_frame.x_axis() * translate.x +
                 tangent_frame.y_axis() * translate.y;
      normal = c.normal;
    }
    else {
      p += translate.xy();
      position = float3(p, c.z);
      if (!surfaces.is_empty() && c.drop) {
        const std::optional<SurfaceHit> hit = drop_on_surfaces(surfaces, p, top);
        if (!hit) {
          return std::nullopt;
        }
        position = hit->position;
        normal = hit->normal;
      }
    }
    if ((smd->flag & MOD_SCATTER_LIMIT_ALTITUDE) &&
        (position.z < smd->altitude_min || position.z > smd->altitude_max))
    {
      return std::nullopt;
    }
    if (smd->flag & MOD_SCATTER_LIMIT_SLOPE) {
      const float slope = std::acos(std::clamp(normal.z, -1.0f, 1.0f));
      if (slope < slope_min || slope > slope_max) {
        return std::nullopt;
      }
    }

    /* Orientation: a marker's own, or between the surface normal and straight up (or down). */
    float4x4 frame;
    float3 up;
    if (c.has_basis) {
      frame = float4x4(c.basis);
      frame.location() = position;
      up = c.basis.z_axis();
    }
    else if (c.has_point) {
      /* UV mode: along the surface normal (walls, round shapes). */
      up = normal;
      frame = item_frame(up, position, std::nullopt);
    }
    else {
      const float d = std::clamp(
          (src.flag & MOD_SCATTER_ITEM_OWN_DIRECTION) ? src.direction : smd->direction, -1.0f, 1.0f);
      const float3 target = d >= 0.0f ? float3(0, 0, 1) : float3(0, 0, -1);
      up = normal * (1.0f - std::abs(d)) + target * std::abs(d);
      if (math::length_squared(up) < 1e-10f) {
        up = normal;
      }
      frame = item_frame(up, position, c.has_tangent ? std::optional<float3>(c.tangent) :
                                                       std::nullopt);
    }
    frame.location() += math::normalize(up) * (translate.z + src.z_offset * scale.z);
    float3 rotation(lerp(smd->rotate_min[0], smd->rotate_max[0], rnd.get(10)),
                    lerp(smd->rotate_min[1], smd->rotate_max[1], rnd.get(11)),
                    lerp(smd->rotate_min[2], smd->rotate_max[2], rnd.get(12)));
    if (look_target) {
      /* Look At: turn around the up axis so the item's front (-Y) faces the target. */
      const float3 z = math::normalize(frame.z_axis());
      float3 to_target = *look_target - frame.location();
      to_target -= z * math::dot(to_target, z);
      if (math::length_squared(to_target) > 1e-10f) {
        const float3 y = -math::normalize(to_target);
        const float3 x = math::cross(y, z);
        frame.x_axis() = x;
        frame.y_axis() = y;
        frame.z_axis() = z;
        rotation.z = 0.0f;
      }
    }
    float3x3 basis = float3x3(frame) * euler_xyz(rotation);
    basis.x_axis() *= scale.x;
    basis.y_axis() *= scale.y;
    basis.z_axis() *= scale.z;
    float4x4 transform(basis);
    transform.location() = frame.location();

    bool use_lod = false;
    if (camera) {
      const float distance = math::distance(frame.location(), camera->position);
      if ((smd->flag & MOD_SCATTER_CAMERA_FAR) && distance > smd->camera_far + radius) {
        return std::nullopt;
      }
      if ((smd->flag & MOD_SCATTER_CAMERA_CLIP) &&
          !camera_sees(*camera, *smd, frame.location(), radius))
      {
        return std::nullopt;
      }
      const float span = smd->distance_max - smd->distance_min;
      const float t = span > 1e-6f ? std::clamp((distance - smd->distance_min) / span, 0.0f, 1.0f) :
                                     float(distance >= smd->distance_max);
      if ((smd->flag & MOD_SCATTER_DISTANCE_DENSITY) &&
          rnd.get(17) >= lerp(1.0f, std::clamp(smd->distance_density, 0.0f, 1.0f), t))
      {
        return std::nullopt;
      }
      if (smd->flag & MOD_SCATTER_DISTANCE_SCALE) {
        const float f = std::max(lerp(1.0f, smd->distance_scale, t), 0.0f);
        transform.x_axis() *= f;
        transform.y_axis() *= f;
        transform.z_axis() *= f;
      }
      use_lod = (smd->flag & MOD_SCATTER_LOD) && src.lod_object && src.lod_object != self &&
                distance > smd->lod_distance;
    }

    /* Effects: each rule maps what it reads at the item to a density or a size. */
    float rule_scale = 1.0f;
    if (!rules.is_empty()) {
      float rule_density = 1.0f;
      const float3 at = transform.location();
      for (const RuleEval &rule : rules) {
        float v;
        switch (rule.input) {
          case MOD_SCATTER_RULE_ALTITUDE:
            v = position.z;
            break;
          case MOD_SCATTER_RULE_SLOPE:
            v = std::acos(std::clamp(normal.z, -1.0f, 1.0f)) * float(180.0 / M_PI);
            break;
          case MOD_SCATTER_RULE_OBJECT:
            v = rule.object_distance(at);
            break;
          case MOD_SCATTER_RULE_CAMERA:
            v = math::distance(at, any_camera->position);
            break;
          case MOD_SCATTER_RULE_EDGE: {
            v = std::min(inside_depth, outside_distance);
            if (v >= FLT_MAX) {
              continue;
            }
            break;
          }
          case MOD_SCATTER_RULE_NOISE:
            v = noise::perlin(float3(position.xy() / rule.noise_size, rule.noise_seed));
            break;
          default:
            continue;
        }
        const float span = rule.input_to - rule.input_from;
        const float t = std::abs(span) > 1e-9f ?
                            std::clamp((v - rule.input_from) / span, 0.0f, 1.0f) :
                            float(v >= rule.input_to);
        const float value = std::max(lerp(rule.value_from, rule.value_to, t), 0.0f);
        if (rule.target == MOD_SCATTER_RULE_SCALE) {
          rule_scale *= value;
        }
        else {
          rule_density *= value;
        }
      }
      if (rule_density < 1.0f && rnd.get(40) >= rule_density) {
        return std::nullopt;
      }
      if (rule_scale <= 1e-6f) {
        return std::nullopt;
      }
      if (rule_scale != 1.0f) {
        transform.x_axis() *= rule_scale;
        transform.y_axis() *= rule_scale;
        transform.z_axis() *= rule_scale;
      }
    }

    /* Avoid: keep clear of the items of the other scatters. */
    if (!avoid_sets.is_empty()) {
      const float my_radius = radius * smd->collision_scale * rule_scale;
      const float3 at = transform.location();
      for (const AvoidSet &set : avoid_sets) {
        bool blocked = false;
        kdtree_range_search_cb(
            set.tree.get(),
            at,
            my_radius + set.max_radius + set.margin,
            [&](const int index, const float3 & /*co*/, const float dist_sq) {
              const float clear = my_radius + set.radii[index] + set.margin;
              if (dist_sq < clear * clear) {
                blocked = true;
                return false;
              }
              return true;
            });
        if (blocked) {
          return std::nullopt;
        }
      }
    }

    Placed placed;
    placed.transform = transform;
    placed.lod = use_lod;
    placed.item = item;
    placed.radius = radius * smd->collision_scale * rule_scale;
    placed.random = rnd.get(13);
    placed.order = noise::hash(rnd.a, rnd.b, rnd.c ^ 0xA511E9B3u);
    placed.color = item_tint(*smd, rnd);
    return placed;
  };

  Array<std::optional<Placed>> candidates;
  if (custom) {
    /* Placed by hand: as they are. */
    candidates.reinitialize(smd->custom_items_num);
    for (const int i : IndexRange(smd->custom_items_num)) {
      const ScatterCustomItem &src = smd->custom_items[i];
      if (src.item < 0 || src.item >= items.size() || !items[src.item].valid ||
          items[src.item].disabled)
      {
        continue;
      }
      const CellRandom rnd{uint32_t(i), 0x51u, seed};
      Placed placed;
      std::memcpy(&placed.transform, src.transform, sizeof(float[4][4]));
      placed.item = src.item;
      placed.radius = items[src.item].radius;
      placed.random = rnd.get(13);
      placed.order = uint32_t(i);
      placed.color = item_tint(*smd, rnd);
      if (camera && (smd->flag & MOD_SCATTER_LOD)) {
        const ScatterItem &it = smd->items[src.item];
        placed.lod = it.lod_object && it.lod_object != self &&
                     math::distance(placed.transform.location(), camera->position) >
                         smd->lod_distance;
      }
      candidates[i] = placed;
    }
  }
  else if (mode == MOD_SCATTER_MODE_PATH) {
    const Vector<Candidate> list = path_candidates(*smd, scatter_from_world, self, seed);
    candidates.reinitialize(list.size());
    threading::parallel_for(list.index_range(), 256, [&](const IndexRange range) {
      for (const int64_t i : range) {
        candidates[i] = process(list[i]);
      }
    });
  }
  else if (mode == MOD_SCATTER_MODE_REFERENCE) {
    const Vector<Candidate> list = reference_candidates(*smd, scatter_from_world, self, seed);
    candidates.reinitialize(list.size());
    threading::parallel_for(list.index_range(), 256, [&](const IndexRange range) {
      for (const int64_t i : range) {
        candidates[i] = process(list[i]);
      }
    });
  }
  else if (uv_mode) {
    const Vector<Candidate> list = uv_candidates(*smd, scatter_from_world, self, seed, md);
    candidates.reinitialize(list.size());
    threading::parallel_for(list.index_range(), 1024, [&](const IndexRange range) {
      for (const int64_t i : range) {
        candidates[i] = process(list[i]);
      }
    });
  }
  else {
    /* Where to try positions. */
    Bounds<float2> domain = {float2(FLT_MAX), float2(-FLT_MAX)};
    for (const Area2D &area : includes) {
      math::min_max(area.bounds.min, domain.min, domain.max);
      math::min_max(area.bounds.max, domain.min, domain.max);
    }
    const bool surfaces_are_area = includes.is_empty() &&
                                   (smd->flag & MOD_SCATTER_SURFACES_AS_AREA);
    if (surfaces_are_area) {
      for (const Surface &surface : surfaces) {
        math::min_max(surface.bounds.min.xy(), domain.min, domain.max);
        math::min_max(surface.bounds.max.xy(), domain.min, domain.max);
      }
    }
    if (domain.min.x > domain.max.x) {
      if (includes.is_empty() && surfaces.is_empty()) {
        BKE_modifier_set_warning(self, md, "Add a surface or an area to scatter on");
      }
      if (ibuf) {
        BKE_image_release_ibuf(smd->distribution_map, ibuf, lock);
      }
      return;
    }
    if (smd->area_layout == MOD_SCATTER_LAYOUT_GRID) {
      /* Rows and columns at a set spacing, turned by the grid angle. The domain is taken into
       * the grid's frame to find the rows and columns that can reach it. */
      float2 spacing = math::max(float2(smd->grid_spacing), float2(1e-3f));
      const float2 offset(smd->grid_offset);
      const float cos_a = std::cos(smd->grid_angle), sin_a = std::sin(smd->grid_angle);
      const float shift = std::clamp(smd->grid_row_offset, 0.0f, 1.0f);
      Bounds<float2> local = {float2(FLT_MAX), float2(-FLT_MAX)};
      for (const float2 corner : {domain.min,
                                  float2(domain.max.x, domain.min.y),
                                  domain.max,
                                  float2(domain.min.x, domain.max.y)})
      {
        const float2 d = corner - offset;
        math::min_max(float2(cos_a * d.x + sin_a * d.y, -sin_a * d.x + cos_a * d.y),
                      local.min,
                      local.max);
      }
      /* One extra column on the left for the shifted rows. */
      local.min.x -= spacing.x;
      const float2 extent = local.max - local.min;
      const double cells_wanted = double(extent.x / spacing.x + 1.0) *
                                  double(extent.y / spacing.y + 1.0);
      if (cells_wanted > double(std::max(smd->max_items, 1))) {
        spacing *= float(std::sqrt(cells_wanted / double(std::max(smd->max_items, 1))));
        BKE_modifier_set_warning(self, md, "Spacing widened to stay under Max Items");
      }
      const int x0 = int(std::floor(local.min.x / spacing.x));
      const int x1 = int(std::ceil(local.max.x / spacing.x));
      const int y0 = int(std::floor(local.min.y / spacing.y));
      const int y1 = int(std::ceil(local.max.y / spacing.y));
      const int nx = x1 - x0 + 1, ny = y1 - y0 + 1;
      const float jitter = std::clamp(smd->grid_jitter, 0.0f, 1.0f);

      candidates.reinitialize(int64_t(nx) * ny);
      threading::parallel_for(IndexRange(int64_t(nx) * ny), 4096, [&](const IndexRange range) {
        for (const int64_t index : range) {
          const int gx = x0 + int(index % nx);
          const int gy = y0 + int(index / nx);
          Candidate c;
          c.rnd = CellRandom{uint32_t(gx), uint32_t(gy), seed};
          const float row_shift = shift * float(gy) - std::floor(shift * float(gy));
          const float2 g((float(gx) + row_shift + (c.rnd.get(0) - 0.5f) * jitter) * spacing.x,
                         (float(gy) + (c.rnd.get(1) - 0.5f) * jitter) * spacing.y);
          c.p = offset + float2(cos_a * g.x - sin_a * g.y, sin_a * g.x + cos_a * g.y);
          candidates[index] = process(c);
        }
      });
    }
    else {
      float cell = 1.0f / std::sqrt(std::max(smd->density, 1e-6f));
      const float2 extent = domain.max - domain.min;
      const double cells_wanted = double(extent.x / cell + 1.0) * double(extent.y / cell + 1.0);
      if (cells_wanted > double(std::max(smd->max_items, 1))) {
        cell *= float(std::sqrt(cells_wanted / double(std::max(smd->max_items, 1))));
        BKE_modifier_set_warning(self, md, "Density limited by Max Items");
      }
      const int x0 = int(std::floor(domain.min.x / cell)), x1 = int(std::floor(domain.max.x / cell));
      const int y0 = int(std::floor(domain.min.y / cell)), y1 = int(std::floor(domain.max.y / cell));
      const int nx = x1 - x0 + 1, ny = y1 - y0 + 1;
      const float jitter = std::clamp(smd->randomness, 0.0f, 1.0f);

      /* Every cell is tried independently, then the kept ones are gathered in grid order. */
      candidates.reinitialize(int64_t(nx) * ny);
      threading::parallel_for(IndexRange(int64_t(nx) * ny), 4096, [&](const IndexRange range) {
        for (const int64_t index : range) {
          const int gx = x0 + int(index % nx);
          const int gy = y0 + int(index / nx);
          Candidate c;
          c.rnd = CellRandom{uint32_t(gx), uint32_t(gy), seed};
          c.p = float2((float(gx) + 0.5f + (c.rnd.get(0) - 0.5f) * jitter) * cell,
                       (float(gy) + 0.5f + (c.rnd.get(1) - 0.5f) * jitter) * cell);
          candidates[index] = process(c);
        }
      });
    }
  }
  if (ibuf) {
    BKE_image_release_ibuf(smd->distribution_map, ibuf, lock);
  }

  Vector<Placed> kept;
  for (const std::optional<Placed> &c : candidates) {
    if (c) {
      kept.append(*c);
    }
  }

  /* Collisions: in a random order, an item stays when it does not overlap one kept before. */
  if ((smd->flag & MOD_SCATTER_COLLISIONS) && kept.size() > 1 && !custom) {
    std::sort(kept.begin(), kept.end(), [](const Placed &a, const Placed &b) {
      return a.order < b.order;
    });
    float cell_size = 0.0f;
    for (const Placed &p : kept) {
      cell_size = std::max(cell_size, p.radius);
    }
    cell_size = std::max(cell_size * 2.0f, 1e-4f);
    Map<std::pair<int, int>, Vector<int>> grid;
    Vector<Placed> result;
    for (const Placed &p : kept) {
      const float3 c = p.transform.location();
      const int cx = int(std::floor(c.x / cell_size)), cy = int(std::floor(c.y / cell_size));
      bool hit = false;
      for (int ox = -1; ox <= 1 && !hit; ox++) {
        for (int oy = -1; oy <= 1 && !hit; oy++) {
          if (const Vector<int> *list = grid.lookup_ptr({cx + ox, cy + oy})) {
            for (const int j : *list) {
              const Placed &q = result[j];
              if (math::distance(q.transform.location(), c) < q.radius + p.radius) {
                hit = true;
                break;
              }
            }
          }
        }
      }
      if (!hit) {
        grid.lookup_or_add_default({cx, cy}).append(result.size());
        result.append(p);
      }
    }
    kept = std::move(result);
  }

  /* The viewport shows a part of them. */
  if (!for_render) {
    const float keep = std::clamp(smd->display_percent, 0.0f, 100.0f) / 100.0f;
    if (keep < 1.0f) {
      Vector<Placed> shown;
      for (const Placed &p : kept) {
        if (p.random < keep) {
          shown.append(p);
        }
      }
      kept = std::move(shown);
    }
    if (kept.size() > smd->display_max) {
      kept.resize(std::max(smd->display_max, 0));
    }
  }

  const int display = for_render ? MOD_SCATTER_DISPLAY_FULL : smd->display_mode;
  if (display == MOD_SCATTER_DISPLAY_POINTS) {
    PointCloud *points = BKE_pointcloud_new_nomain(PointCloudType::Points, kept.size());
    MutableSpan<float3> positions = points->positions_for_write();
    bke::SpanAttributeWriter<float> radii =
        points->attributes_for_write().lookup_or_add_for_write_only_span<float>(
            "radius", bke::AttrDomain::Point);
    for (const int i : kept.index_range()) {
      positions[i] = kept[i].transform.location();
      radii.span[i] = std::max(kept[i].radius * 0.15f, 0.02f);
    }
    radii.finish();
    bke::SpanAttributeWriter<float> item_radii =
        points->attributes_for_write().lookup_or_add_for_write_only_span<float>(
            "scatter_radius", bke::AttrDomain::Point);
    for (const int i : kept.index_range()) {
      item_radii.span[i] = kept[i].radius;
    }
    item_radii.finish();
    geometry_set->replace_pointcloud(points);
    return;
  }

  std::unique_ptr<bke::Instances> instances = std::make_unique<bke::Instances>();
  for (const int i : items.index_range()) {
    if (!items[i].valid) {
      continue;
    }
    const ScatterItem &src = smd->items[i];
    if (display == MOD_SCATTER_DISPLAY_BOUNDS) {
      const float3 size = math::max(items[i].bounds.max - items[i].bounds.min, float3(1e-3f));
      Mesh *box = geometry::create_cuboid_mesh(size, 2, 2, 2);
      const float3 center = (items[i].bounds.min + items[i].bounds.max) * 0.5f;
      for (float3 &co : box->vert_positions_for_write()) {
        co += center;
      }
      box->tag_positions_changed();
      items[i].reference = instances->add_reference(
          bke::InstanceReference(bke::GeometrySet::from_mesh(box)));
    }
    else if (display == MOD_SCATTER_DISPLAY_PROXY) {
      if (src.lod_object && !leads_back_to(src.lod_object, self)) {
        /* The item's own low version is the best stand-in. */
        items[i].reference = instances->add_reference(bke::InstanceReference(*src.lod_object));
      }
      else {
        Vector<float3> points;
        gather_item_points(src, points);
        items[i].reference = instances->add_reference(bke::InstanceReference(
            bke::GeometrySet::from_mesh(proxy_mesh(points, items[i].bounds))));
      }
    }
    else if (src.object && src.object != self) {
      items[i].reference = instances->add_reference(bke::InstanceReference(*src.object));
    }
    else if (src.collection && items[i].collection_objects) {
      const Span<Object *> objects = *items[i].collection_objects;
      std::unique_ptr<bke::Instances> parts = std::make_unique<bke::Instances>();
      parts->resize(objects.size());
      MutableSpan<int> part_handles = parts->reference_handles_for_write();
      MutableSpan<float4x4> part_transforms = parts->transforms_for_write();
      for (const int k : objects.index_range()) {
        part_handles[k] = parts->add_reference(bke::InstanceReference(*objects[k]));
        part_transforms[k] = objects[k]->object_to_world();
        part_transforms[k].location() -= float3(src.collection->instance_offset);
      }
      items[i].reference = instances->add_reference(
          bke::InstanceReference(bke::GeometrySet::from_instances(std::move(parts))));
    }
    else if (src.collection) {
      items[i].reference = instances->add_reference(bke::InstanceReference(*src.collection));
    }
    if (display == MOD_SCATTER_DISPLAY_FULL && src.lod_object &&
        !leads_back_to(src.lod_object, self))
    {
      items[i].lod_reference = instances->add_reference(bke::InstanceReference(*src.lod_object));
    }
  }
  instances->resize(kept.size());
  MutableSpan<int> handles = instances->reference_handles_for_write();
  MutableSpan<float4x4> transforms = instances->transforms_for_write();
  bke::MutableAttributeAccessor attributes = instances->attributes_for_write();
  bke::SpanAttributeWriter<int> item_ids =
      attributes.lookup_or_add_for_write_only_span<int>("scatter_item", bke::AttrDomain::Instance);
  bke::SpanAttributeWriter<float> randoms = attributes.lookup_or_add_for_write_only_span<float>(
      "scatter_random", bke::AttrDomain::Instance);
  bke::SpanAttributeWriter<ColorGeometry4f> colors =
      attributes.lookup_or_add_for_write_only_span<ColorGeometry4f>("scatter_color",
                                                                   bke::AttrDomain::Instance);
  for (const int i : kept.index_range()) {
    const ItemInfo &info = items[kept[i].item];
    handles[i] = (kept[i].lod && info.lod_reference >= 0) ? info.lod_reference : info.reference;
    transforms[i] = kept[i].transform;
    item_ids.span[i] = kept[i].item;
    randoms.span[i] = kept[i].random;
    colors.span[i] = ColorGeometry4f(static_cast<const float *>(kept[i].color));
  }
  colors.finish();
  item_ids.finish();
  randoms.finish();
  /* Each item's collision radius, for other scatters that avoid these items. */
  bke::SpanAttributeWriter<float> radii_out = attributes.lookup_or_add_for_write_only_span<float>(
      "scatter_radius", bke::AttrDomain::Instance);
  for (const int i : kept.index_range()) {
    radii_out.span[i] = kept[i].radius;
  }
  radii_out.finish();

  /* Shadows (Cycles): items set to cast none, and items beyond the shadow distance. */
  const bool shadow_by_distance = (smd->flag & MOD_SCATTER_SHADOW_DISTANCE) && any_camera;
  bool any_no_shadow_item = false;
  for (const ScatterItem &item : Span(smd->items, smd->items_num)) {
    any_no_shadow_item |= (item.flag & MOD_SCATTER_ITEM_NO_SHADOW) != 0;
  }
  if (shadow_by_distance || any_no_shadow_item) {
    bke::SpanAttributeWriter<float> shadows = attributes.lookup_or_add_for_write_only_span<float>(
        "scatter_shadow", bke::AttrDomain::Instance);
    const float limit = std::max(smd->shadow_distance, 0.0f);
    threading::parallel_for(kept.index_range(), 4096, [&](const IndexRange range) {
      for (const int64_t i : range) {
        bool casts = !(smd->items[kept[i].item].flag & MOD_SCATTER_ITEM_NO_SHADOW);
        if (casts && shadow_by_distance) {
          casts = math::distance(kept[i].transform.location(), any_camera->position) <= limit;
        }
        shadows.span[i] = casts ? 1.0f : 0.0f;
      }
    });
    shadows.finish();
  }
  geometry_set->replace_instances(instances.release());
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Panel
 * \{ */

static void panel_draw(const bContext * /*C*/, Panel *panel)
{
  ui::Layout &layout = *panel->layout;
  PointerRNA *ptr = modifier_panel_get_property_pointers(panel, nullptr);
  layout.use_property_split_set(true);
  ui::Layout &col = layout.column(false);
  col.label(IFACE_("Edit it in the Scatter tab of the 3D Viewport sidebar (N)"), ICON_INFO);
  layout.prop(ptr, "density", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  layout.prop(ptr, "seed", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  layout.prop(ptr, "display_mode", UI_ITEM_NONE, IFACE_("Viewport"), ICON_NONE);
  modifier_error_message_draw(layout, ptr);
}

static void panel_register(ARegionType *region_type)
{
  modifier_panel_register(region_type, eModifierType_Scatter, panel_draw);
}

/** \} */

ModifierTypeInfo modifierType_Scatter = {
    /*idname*/ "Scatter",
    /*name*/ N_("Scatter"),
    /*struct_name*/ "ScatterModifierData",
    /*struct_size*/ sizeof(ScatterModifierData),
    /*srna*/ &RNA_ScatterModifier,
    /*type*/ ModifierTypeType::Constructive,
    /*flags*/ (eModifierTypeFlag_AcceptsMesh | eModifierTypeFlag_AcceptsCVs),
    /*icon*/ ICON_OUTLINER_OB_POINTCLOUD,

    /*copy_data*/ copy_data,

    /*deform_verts*/ nullptr,
    /*deform_matrices*/ nullptr,
    /*deform_verts_EM*/ nullptr,
    /*deform_matrices_EM*/ nullptr,
    /*modify_mesh*/ nullptr,
    /*modify_geometry_set*/ modify_geometry_set,

    /*init_data*/ init_data,
    /*required_data_mask*/ nullptr,
    /*free_data*/ free_data,
    /*is_disabled*/ is_disabled,
    /*update_depsgraph*/ update_depsgraph,
    /*depends_on_time*/ nullptr,
    /*depends_on_normals*/ nullptr,
    /*foreach_ID_link*/ foreach_ID_link,
    /*foreach_tex_link*/ nullptr,
    /*free_runtime_data*/ nullptr,
    /*panel_register*/ panel_register,
    /*blend_write*/ blend_write,
    /*blend_read*/ blend_read,
    /*foreach_cache*/ nullptr,
    /*foreach_working_space_color*/ nullptr,
};

}  // namespace blender
