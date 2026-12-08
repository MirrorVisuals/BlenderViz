/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edcurve
 *
 * BlenderViz Bezier Line: turn a finished spline into a curve object, with the Bezier Line
 * settings for its origin, axes and parent (Scene.bezier_line_settings).
 */

#include "MEM_guardedalloc.h"

#include "BLI_kdopbvh.hh"
#include "BLI_listbase.h"
#include "BLI_math_geom.h"
#include "BLI_math_matrix.h"
#include "BLI_math_matrix.hh"
#include "BLI_math_vector.h"
#include "BLI_math_vector.hh"

#include "BKE_context.hh"
#include "BKE_curve.hh"
#include "BKE_layer.hh"
#include "BKE_object.hh"
#include "BKE_object_types.hh"
#include "BKE_report.hh"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "DNA_curve_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_view3d_types.h"

#include "ED_object.hh"
#include "ED_transform_snap_object_context.hh"
#include "ED_view3d.hh"

#include "RNA_access.hh"
#include "RNA_prototypes.hh"

#include "WM_api.hh"
#include "WM_types.hh"

#include "editcurve_bezier.hh"

namespace blender {

BezierLineSettings bezier_line_settings_get(bContext *C)
{
  BezierLineSettings s;
  Scene *scene = CTX_data_scene(C);
  if (scene == nullptr) {
    return s;
  }
  PointerRNA scene_ptr = RNA_id_pointer_create(&scene->id);
  PropertyRNA *group = RNA_struct_find_property(&scene_ptr, "bezier_line_settings");
  if (group == nullptr) {
    return s;
  }
  PointerRNA ptr = RNA_property_pointer_get(&scene_ptr, group);
  if (ptr.data == nullptr) {
    return s;
  }
  auto enum_id = [&](const char *name, std::string &r_value) {
    PropertyRNA *prop = RNA_struct_find_property(&ptr, name);
    const char *id = nullptr;
    if (prop &&
        RNA_property_enum_identifier(C, &ptr, prop, RNA_property_enum_get(&ptr, prop), &id) && id)
    {
      r_value = id;
    }
  };
  auto get_bool = [&](const char *name, bool &r_value) {
    if (PropertyRNA *prop = RNA_struct_find_property(&ptr, name)) {
      r_value = RNA_property_boolean_get(&ptr, prop);
    }
  };
  auto get_int = [&](const char *name, int &r_value) {
    if (PropertyRNA *prop = RNA_struct_find_property(&ptr, name)) {
      r_value = RNA_property_int_get(&ptr, prop);
    }
  };
  auto get_float = [&](const char *name, float &r_value) {
    if (PropertyRNA *prop = RNA_struct_find_property(&ptr, name)) {
      r_value = RNA_property_float_get(&ptr, prop);
    }
  };
  enum_id("origin_mode", s.origin_mode);
  enum_id("align_mode", s.align_mode);
  enum_id("fallback_plane", s.fallback_plane);
  enum_id("arc_method", s.arc_method);
  get_bool("parent_to_surface", s.parent_to_surface);
  get_bool("attach_to_active", s.attach_to_active);
  get_bool("continuous", s.continuous);
  get_bool("ngon_inscribed", s.ngon_inscribed);
  get_bool("arc_pie", s.arc_pie);
  get_bool("rect_from_center", s.rect_from_center);
  get_int("curve_resolution", s.curve_resolution);
  get_int("ngon_sides", s.ngon_sides);
  get_float("shape_corner_radius", s.shape_corner_radius);
  get_float("surface_offset", s.surface_offset);
  return s;
}

static PointerRNA settings_ptr(bContext *C)
{
  Scene *scene = CTX_data_scene(C);
  PointerRNA scene_ptr = RNA_id_pointer_create(&scene->id);
  PropertyRNA *group = RNA_struct_find_property(&scene_ptr, "bezier_line_settings");
  return group ? RNA_property_pointer_get(&scene_ptr, group) : PointerRNA();
}

void bezier_line_settings_set_int(bContext *C, const char *name, const int value)
{
  PointerRNA ptr = settings_ptr(C);
  if (ptr.data && RNA_struct_find_property(&ptr, name)) {
    RNA_int_set(&ptr, name, value);
  }
}

void bezier_line_settings_set_bool(bContext *C, const char *name, const bool value)
{
  PointerRNA ptr = settings_ptr(C);
  if (ptr.data && RNA_struct_find_property(&ptr, name)) {
    RNA_boolean_set(&ptr, name, value);
  }
}

void bezier_line_settings_set_float(bContext *C, const char *name, const float value)
{
  PointerRNA ptr = settings_ptr(C);
  if (ptr.data && RNA_struct_find_property(&ptr, name)) {
    RNA_float_set(&ptr, name, value);
  }
}

void bezier_line_settings_set_enum(bContext *C, const char *name, const char *identifier)
{
  PointerRNA ptr = settings_ptr(C);
  if (ptr.data && RNA_struct_find_property(&ptr, name)) {
    RNA_enum_set_identifier(C, &ptr, name, identifier);
  }
}

bool bezier_line_surface_at(bContext *C,
                            ARegion *region,
                            const float2 &mval,
                            Object **r_object,
                            float3 *r_normal,
                            float3 *r_location)
{
  *r_object = nullptr;
  Depsgraph *depsgraph = CTX_data_ensure_evaluated_depsgraph(C);
  View3D *v3d = CTX_wm_view3d(C);
  Scene *scene = CTX_data_scene(C);
  float ray_start[3], ray_normal[3];
  if (v3d == nullptr ||
      !ED_view3d_win_to_ray_clipped(depsgraph, region, v3d, mval, ray_start, ray_normal, true))
  {
    return false;
  }
  ed::transform::SnapObjectContext *sctx = ED_view3d_cursor_snap_context_ensure(scene);
  ed::transform::SnapObjectParams params{};
  params.snap_target_select = SCE_SNAP_TARGET_ALL;
  params.edit_mode_type = ed::transform::SNAP_GEOM_FINAL;
  params.occlusion_test = ed::transform::SNAP_OCCLUSION_AS_SEEM;
  float ray_depth = BVH_RAYCAST_DIST_MAX;
  float loc[3], nor[3], obmat[4][4];
  int index;
  const Object *ob_eval = nullptr;
  if (!ed::transform::snap_object_project_ray_ex(sctx,
                                                 depsgraph,
                                                 v3d,
                                                 &params,
                                                 ray_start,
                                                 ray_normal,
                                                 &ray_depth,
                                                 loc,
                                                 nor,
                                                 &index,
                                                 &ob_eval,
                                                 obmat) ||
      ob_eval == nullptr)
  {
    return false;
  }
  *r_object = const_cast<Object *>(DEG_get_original(ob_eval));
  if (r_location) {
    *r_location = float3(loc);
  }
  if (normalize_v3(nor) > 0.0f) {
    *r_normal = float3(nor);
    return true;
  }
  return false;
}

float3 bezier_line_point_at(bContext *C,
                            ARegion *region,
                            const float2 &mval,
                            Object **r_object,
                            std::optional<float3> *r_normal)
{
  const BezierLineSettings cfg = bezier_line_settings_get(C);
  Object *ob = nullptr;
  float3 normal, loc;
  const bool has_normal = bezier_line_surface_at(C, region, mval, &ob, &normal, &loc);
  *r_object = ob;
  r_normal->reset();
  if (ob) {
    if (has_normal) {
      *r_normal = normal;
      if (cfg.surface_offset > 0.0f) {
        loc += normal * cfg.surface_offset;
      }
    }
    return loc;
  }
  /* Empty space: the plane of the settings. */
  const RegionView3D *rv3d = static_cast<const RegionView3D *>(region->regiondata);
  const float3 cursor(CTX_data_scene(C)->cursor.location);
  const float3 view_normal = math::normalize(float3(rv3d->viewinv[2]));
  float3 plane_co(0.0f), plane_no(0.0f, 0.0f, 1.0f);
  if (cfg.fallback_plane == "CURSOR_Z") {
    plane_co = cursor;
  }
  else if (cfg.fallback_plane == "VIEW") {
    plane_co = cursor;
    plane_no = view_normal;
  }
  float3 origin, dir;
  ED_view3d_win_to_origin(region, mval, origin);
  ED_view3d_win_to_vector(region, mval, dir);
  float lambda;
  if (isect_ray_plane_v3_factor(origin, dir, plane_co, plane_no, &lambda) && lambda > 0.0f) {
    return origin + dir * lambda;
  }
  /* The plane is edge-on or behind the viewer: a view-facing plane through the cursor. */
  if (isect_ray_plane_v3_factor(origin, dir, cursor, view_normal, &lambda)) {
    return origin + dir * lambda;
  }
  return cursor;
}

/** Two in-plane axes for a normal, keeping world X and Y when the plane is flat. */
static float3x3 basis_from_normal(float3 normal)
{
  normal = math::length_squared(normal) > 1e-12f ? math::normalize(normal) :
                                                   float3(0.0f, 0.0f, 1.0f);
  float3 x = math::cross(float3(0.0f, 0.0f, 1.0f), normal);
  if (math::length_squared(x) < 1e-12f) {
    x = float3(1.0f, 0.0f, 0.0f);
  }
  x = math::normalize(x);
  const float3 y = math::normalize(math::cross(normal, x));
  float3x3 m;
  m.x_axis() = x;
  m.y_axis() = y;
  m.z_axis() = normal;
  return m;
}

/** Where a new object's origin sits. */
static float3 resolve_origin(bContext *C,
                             const BezierLineSettings &cfg,
                             const SplineKnots &spline,
                             const Object *anchor)
{
  const Span<Knot> knots = spline.knots;
  if (cfg.origin_mode == "SURFACE" && anchor) {
    return anchor->object_to_world().location();
  }
  if (cfg.origin_mode == "CURSOR") {
    return float3(CTX_data_scene(C)->cursor.location);
  }
  if (cfg.origin_mode == "WORLD") {
    return float3(0.0f);
  }
  if (cfg.origin_mode == "MEDIAN") {
    float3 total(0.0f);
    for (const Knot &k : knots) {
      total += k.co;
    }
    return total / float(knots.size());
  }
  if (cfg.origin_mode == "BBOX") {
    float3 lo(FLT_MAX), hi(-FLT_MAX);
    auto add = [&](const float3 &co) {
      lo = math::min(lo, co);
      hi = math::max(hi, co);
    };
    for (const Segment &seg : knot_segments(knots, spline.cyclic)) {
      add(seg.p[0]);
      if (knots[seg.i].hrt != HD_VECT) {
        add(seg.p[1]);
      }
      if (knots[seg.j].hlt != HD_VECT) {
        add(seg.p[2]);
      }
      add(seg.p[3]);
    }
    for (const Knot &k : knots) {
      add(k.co);
    }
    return (lo + hi) * 0.5f;
  }
  return knots.first().co;
}

static Nurb *new_bezier_nurb(const SplineKnots &spline, const int resolution)
{
  const int n = spline.knots.size();
  Nurb *nu = MEM_new<Nurb>(__func__);
  nu->type = CU_BEZIER;
  nu->resolu = resolution;
  nu->resolv = resolution;
  nu->orderu = nu->orderv = 4;
  nu->pntsu = n;
  nu->pntsv = 1;
  nu->flag = CU_SMOOTH;
  SET_FLAG_FROM_TEST(nu->flagu, spline.cyclic, CU_NURB_CYCLIC);
  nu->bezt = MEM_new_array_zeroed<BezTriple>(n, __func__);
  for (const int i : IndexRange(n)) {
    const Knot &k = spline.knots[i];
    BezTriple &b = nu->bezt[i];
    copy_v3_v3(b.vec[0], k.hl);
    copy_v3_v3(b.vec[1], k.co);
    copy_v3_v3(b.vec[2], k.hr);
    b.h1 = eBezTriple_Handle(k.hlt);
    b.h2 = eBezTriple_Handle(k.hrt);
    b.radius = k.radius;
    b.tilt = k.tilt;
    b.weight = k.weight;
    b.f1 = b.f2 = b.f3 = eBezTriple_Flag(SELECT);
  }
  BKE_nurb_handles_calc(nu);
  return nu;
}

Object *bezier_line_make_object(bContext *C, const BezierLineSpline &spline, ReportList *reports)
{
  if (spline.knots.knots.size() < 2) {
    return nullptr;
  }
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  const BezierLineSettings cfg = bezier_line_settings_get(C);

  /* Resolve vector handles in world space: they would come out the same, but the spline may be
   * moved into another object's space below. */
  SplineKnots world = spline.knots;
  for (const Segment &seg : knot_segments(spline.knots.knots, spline.knots.cyclic)) {
    world.knots[seg.i].hr = seg.p[1];
    world.knots[seg.j].hl = seg.p[2];
  }

  Object *target = nullptr;
  if (cfg.attach_to_active) {
    BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
    Object *active = BKE_view_layer_active_object_get(view_layer);
    if (active && active->type == OB_CURVES_LEGACY && active->mode == OB_MODE_OBJECT) {
      target = active;
    }
  }

  float4x4 matrix_inv;
  if (target) {
    matrix_inv = math::invert(target->object_to_world());
  }
  else {
    const float3 origin = spline.origin ? *spline.origin :
                                          resolve_origin(C, cfg, world, spline.anchor);
    float3x3 basis = float3x3::identity();
    if (cfg.align_mode == "OBJECT" && spline.anchor) {
      /* The anchor's axes and scale: its local coordinates come out identical. */
      basis = float3x3(spline.anchor->object_to_world());
    }
    else if (cfg.align_mode == "NORMAL" && spline.normal) {
      basis = basis_from_normal(*spline.normal);
    }
    float4x4 matrix_world = float4x4(basis);
    matrix_world.location() = origin;

    View3D *v3d = CTX_wm_view3d(C);
    const ushort local_view_bits = (v3d && v3d->localvd) ? v3d->local_view_uid : 0;
    const float zero[3] = {0.0f, 0.0f, 0.0f};
    target = ed::object::add_type(
        C, OB_CURVES_LEGACY, spline.name.c_str(), zero, zero, false, local_view_bits);
    Curve *cu = id_cast<Curve *>(target->data);
    /* An empty curve: `add_type` gives the object new data without splines. */
    cu->flag |= CU_3D;
    cu->resolu = cfg.curve_resolution;

    if (cfg.parent_to_surface && spline.anchor && spline.anchor != target) {
      target->parent = spline.anchor;
      invert_m4_m4(target->parentinv, spline.anchor->object_to_world().ptr());
      DEG_relations_tag_update(bmain);
    }
    /* As setting `matrix_world` from Python: the world matrix is right at once, before the
     * depsgraph evaluates. */
    target->runtime->object_to_world = matrix_world;
    BKE_object_apply_mat4(target, matrix_world.ptr(), false, true);
    matrix_inv = math::invert(matrix_world);
  }

  SplineKnots local = world;
  for (Knot &k : local.knots) {
    k.co = math::transform_point(matrix_inv, k.co);
    k.hl = math::transform_point(matrix_inv, k.hl);
    k.hr = math::transform_point(matrix_inv, k.hr);
    k.sel = true;
  }
  Curve *cu = id_cast<Curve *>(target->data);
  BLI_addtail(&cu->nurb, new_bezier_nurb(local, cfg.curve_resolution));

  /* The new spline's object is the selected, active one. */
  BKE_view_layer_base_deselect_all(*bmain, scene, view_layer);
  BKE_view_layer_synced_ensure(*bmain, scene, view_layer);
  if (Base *base = BKE_view_layer_base_find(view_layer, target)) {
    ed::object::base_select(base, ed::object::BA_SELECT);
    ed::object::base_activate(C, base);
  }

  DEG_id_tag_update(&cu->id, ID_RECALC_GEOMETRY);
  DEG_id_tag_update(&target->id, ID_RECALC_TRANSFORM);
  DEG_id_tag_update(&scene->id, ID_RECALC_SELECT);
  WM_event_add_notifier(C, NC_OBJECT | ND_DRAW, target);
  WM_event_add_notifier(C, NC_SCENE | ND_OB_SELECT, scene);
  UNUSED_VARS(reports);
  return target;
}

}  // namespace blender
