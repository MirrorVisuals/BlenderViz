/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edcurve
 *
 * BlenderViz Bezier Line shapes: Circle, Rectangle, NGon and Arc, dragged out in the viewport with
 * the snapping cursor of the Add tools. The first click sets where the shape starts and its plane
 * (the surface under the mouse, or the placement plane); the drag sets its size (Shift: uniform
 * rectangle, Up/Down: NGon sides); an arc takes a third click for its bulge or sweep. The result
 * is a curve object made with the Bezier Line settings, sitting on the shape's own centre.
 */

#include <algorithm>
#include <cmath>

#include "MEM_guardedalloc.h"

#include "BLI_math_geom_c.hh"
#include "BLI_rect.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_math_vector.hh"
#include "BLI_string.hh"
#include "BLI_vector.hh"

#include "BLT_translation.hh"

#include "BKE_context.hh"
#include "BKE_lib_id.hh"
#include "BKE_report.hh"
#include "BKE_screen.hh"

#include "DNA_object_types.h"
#include "DNA_scene_types.h"
#include "DNA_screen_types.h"
#include "DNA_userdef_types.h"

#include "WM_api.hh"
#include "WM_types.hh"

#include "ED_screen.hh"
#include "ED_space_api.hh"
#include "ED_view3d.hh"

#include "GPU_immediate.hh"
#include "GPU_state.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "UI_interface.hh"
#include "UI_interface_icons.hh"
#include "UI_interface_layout.hh"
#include "UI_resources.hh"

#include "curve_intern.hh"
#include "editcurve_bezier.hh"

namespace blender {

enum class ShapeKind { Circle, Rectangle, NGon, Arc };

/* -------------------------------------------------------------------- */
/** \name Shape geometry
 * \{ */

static Knot plain_knot(const float3 &co)
{
  Knot k;
  k.co = k.hl = k.hr = co;
  k.hlt = k.hrt = HD_VECT;
  k.sel = true;
  return k;
}

static bool circle_knots(const float3 &center,
                         const float3 &ax,
                         const float3 &ay,
                         const float radius,
                         SplineKnots &r_out)
{
  if (radius <= 1e-9f) {
    return false;
  }
  const int segments = 4;
  const float step = 2.0f * float(M_PI) / segments;
  const float handle = (4.0f / 3.0f) * std::tan(step / 4.0f) * radius;
  r_out.cyclic = true;
  r_out.knots.clear();
  for (const int i : IndexRange(segments)) {
    const float angle = i * step;
    const float3 radial = ax * std::cos(angle) + ay * std::sin(angle);
    const float3 tangent = ay * std::cos(angle) - ax * std::sin(angle);
    Knot k;
    k.co = center + radial * radius;
    k.hl = k.co - tangent * handle;
    k.hr = k.co + tangent * handle;
    k.hlt = k.hrt = HD_ALIGN;
    k.sel = true;
    r_out.knots.append(k);
  }
  return true;
}

static void round_corners(SplineKnots &knots, const float corner_radius)
{
  if (corner_radius <= 1e-9f) {
    return;
  }
  SplineKnots result;
  FilletInfo info;
  if (fillet_knots(knots, corner_radius, false, true, result, info)) {
    knots = std::move(result);
  }
}

static bool rectangle_knots(const float3 &center,
                            const float3 &ax,
                            const float3 &ay,
                            const float half_w,
                            const float half_h,
                            const float corner_radius,
                            SplineKnots &r_out)
{
  if (half_w <= 1e-9f || half_h <= 1e-9f) {
    return false;
  }
  r_out.cyclic = true;
  r_out.knots = {plain_knot(center - ax * half_w - ay * half_h),
                 plain_knot(center + ax * half_w - ay * half_h),
                 plain_knot(center + ax * half_w + ay * half_h),
                 plain_knot(center - ax * half_w + ay * half_h)};
  round_corners(r_out, corner_radius);
  return true;
}

static bool ngon_knots(const float3 &center,
                       const float3 &ax,
                       const float3 &ay,
                       const float radius,
                       const int sides,
                       const bool inscribed,
                       const float corner_radius,
                       SplineKnots &r_out)
{
  if (radius <= 1e-9f || sides < 3) {
    return false;
  }
  /* Inscribed puts the corners on the radius; circumscribed puts the edges there. */
  const float outer = inscribed ? radius : radius / std::cos(float(M_PI) / sides);
  r_out.cyclic = true;
  r_out.knots.clear();
  for (const int i : IndexRange(sides)) {
    const float angle = float(M_PI) * 0.5f + i * 2.0f * float(M_PI) / sides;
    r_out.knots.append(plain_knot(center + (ax * std::cos(angle) + ay * std::sin(angle)) * outer));
  }
  round_corners(r_out, corner_radius);
  return true;
}

/** A bezier arc of `sweep` radians from `start` (sweep may be negative), split so no piece exceeds
 * 90 degrees. A pie slice closes back through the centre. */
static bool arc_span_knots(const float3 &centre,
                           const float3 &ax,
                           const float3 &ay,
                           const float radius,
                           const float start,
                           float sweep,
                           const bool pie,
                           SplineKnots &r_out)
{
  if (radius <= 1e-9f || std::abs(sweep) < 1e-6f) {
    return false;
  }
  /* Not more than once around. */
  sweep = std::clamp(sweep, -2.0f * float(M_PI), 2.0f * float(M_PI));
  const int count = std::max(1, int(std::ceil(std::abs(sweep) / (float(M_PI) * 0.5f) - 1e-6f)));
  const float step = sweep / count;
  const float handle = (4.0f / 3.0f) * std::tan(step / 4.0f) * radius;
  r_out.cyclic = pie;
  r_out.knots.clear();
  for (const int i : IndexRange(count + 1)) {
    const float angle = start + step * i;
    const float3 radial = ax * std::cos(angle) + ay * std::sin(angle);
    const float3 tangent = ay * std::cos(angle) - ax * std::sin(angle);
    Knot k;
    k.co = centre + radial * radius;
    k.hl = k.co - tangent * handle;
    k.hr = k.co + tangent * handle;
    k.hlt = k.hrt = HD_ALIGN;
    k.sel = true;
    r_out.knots.append(k);
  }
  Knot &first = r_out.knots.first();
  Knot &last = r_out.knots.last();
  if (pie) {
    first.hl = first.co;
    first.hlt = HD_VECT;
    last.hr = last.co;
    last.hrt = HD_VECT;
    r_out.knots.append(plain_knot(centre));
  }
  else {
    first.hl = first.co * 2.0f - first.hr;
    last.hr = last.co * 2.0f - last.hl;
  }
  return true;
}

/** Circumcircle of three 2D points; false when they are collinear. */
static bool circle_from_three(const float2 &a,
                              const float2 &b,
                              const float2 &c,
                              float2 &r_center,
                              float &r_radius)
{
  const float d = 2.0f * (a.x * (b.y - c.y) + b.x * (c.y - a.y) + c.x * (a.y - b.y));
  if (std::abs(d) < 1e-12f) {
    return false;
  }
  const float sa = math::length_squared(a), sb = math::length_squared(b),
              sc = math::length_squared(c);
  r_center.x = (sa * (b.y - c.y) + sb * (c.y - a.y) + sc * (a.y - b.y)) / d;
  r_center.y = (sa * (c.x - b.x) + sb * (a.x - c.x) + sc * (b.x - a.x)) / d;
  r_radius = math::distance(a, r_center);
  return true;
}

static float wrap_angle(float angle)
{
  while (angle > float(M_PI)) {
    angle -= 2.0f * float(M_PI);
  }
  while (angle < -float(M_PI)) {
    angle += 2.0f * float(M_PI);
  }
  return angle;
}

static ShapeKind shape_kind(const wmOperator *op)
{
  const StringRef id = op->type->idname;
  if (id == "CURVE_OT_bezier_line_circle") {
    return ShapeKind::Circle;
  }
  if (id == "CURVE_OT_bezier_line_rectangle") {
    return ShapeKind::Rectangle;
  }
  if (id == "CURVE_OT_bezier_line_ngon") {
    return ShapeKind::NGon;
  }
  return ShapeKind::Arc;
}

/** An arc's circle in plane coordinates: centre, radius, start angle and sweep. */
static bool arc_solve(PointerRNA *ptr, float2 &r_centre, float &r_radius, float &r_start, float &r_sweep)
{
  if (RNA_enum_get(ptr, "method") == 1) { /* Center-End-End. */
    r_centre = float2(0.0f);
    r_radius = RNA_float_get(ptr, "radius");
    r_start = RNA_float_get(ptr, "start_angle");
    r_sweep = RNA_float_get(ptr, "sweep");
    return true;
  }
  const float2 end(RNA_float_get(ptr, "end_x"), RNA_float_get(ptr, "end_y"));
  const float2 bulge(RNA_float_get(ptr, "bulge_x"), RNA_float_get(ptr, "bulge_y"));
  if (!circle_from_three(float2(0.0f), end, bulge, r_centre, r_radius)) {
    return false;
  }
  const float two_pi = 2.0f * float(M_PI);
  const float a1 = std::atan2(-r_centre.y, -r_centre.x);
  const float a2 = std::atan2(end.y - r_centre.y, end.x - r_centre.x);
  const float a3 = std::atan2(bulge.y - r_centre.y, bulge.x - r_centre.x);
  auto mod = [&](const float v) { return v - two_pi * std::floor(v / two_pi); };
  const float ccw = mod(a2 - a1);
  const float via = mod(a3 - a1);
  r_start = a1;
  r_sweep = via <= ccw ? ccw : ccw - two_pi;
  return true;
}

/** The shape from the operator's properties, in world space. */
static bool shape_build(PointerRNA *ptr, const ShapeKind kind, SplineKnots &r_out)
{
  float3 center, ax, ay;
  RNA_float_get_array(ptr, "center", center);
  RNA_float_get_array(ptr, "axis_x", ax);
  RNA_float_get_array(ptr, "axis_y", ay);
  const float corner_radius = RNA_float_get(ptr, "corner_radius");
  switch (kind) {
    case ShapeKind::Circle:
      return circle_knots(center, ax, ay, RNA_float_get(ptr, "radius"), r_out);
    case ShapeKind::Rectangle:
      return rectangle_knots(center,
                             ax,
                             ay,
                             RNA_float_get(ptr, "width") * 0.5f,
                             RNA_float_get(ptr, "height") * 0.5f,
                             corner_radius,
                             r_out);
    case ShapeKind::NGon:
      return ngon_knots(center,
                        ax,
                        ay,
                        RNA_float_get(ptr, "radius"),
                        RNA_int_get(ptr, "sides"),
                        RNA_boolean_get(ptr, "inscribed"),
                        corner_radius,
                        r_out);
    case ShapeKind::Arc: {
      float2 c;
      float radius, start, sweep;
      if (!arc_solve(ptr, c, radius, start, sweep)) {
        /* Collinear: a straight chord is the honest answer. */
        const float3 end = center + ax * RNA_float_get(ptr, "end_x") +
                           ay * RNA_float_get(ptr, "end_y");
        if (math::distance_squared(end, center) < 1e-18f) {
          return false;
        }
        r_out.cyclic = false;
        r_out.knots = {plain_knot(center), plain_knot(end)};
        return true;
      }
      return arc_span_knots(center + ax * c.x + ay * c.y,
                            ax,
                            ay,
                            radius,
                            start,
                            sweep,
                            RNA_boolean_get(ptr, "pie_slice"),
                            r_out);
    }
  }
  return false;
}

static bool shape_has_size(PointerRNA *ptr, const ShapeKind kind)
{
  switch (kind) {
    case ShapeKind::Circle:
    case ShapeKind::NGon:
      return RNA_float_get(ptr, "radius") > 1e-9f;
    case ShapeKind::Rectangle:
      return RNA_float_get(ptr, "width") > 1e-9f && RNA_float_get(ptr, "height") > 1e-9f;
    case ShapeKind::Arc:
      if (RNA_enum_get(ptr, "method") == 0) {
        return std::hypot(RNA_float_get(ptr, "end_x"), RNA_float_get(ptr, "end_y")) > 1e-9f;
      }
      return RNA_float_get(ptr, "radius") > 1e-9f && std::abs(RNA_float_get(ptr, "sweep")) > 1e-6f;
  }
  return false;
}

/** Shapes sit on their own centre (an arc on its circle's centre). */
static float3 shape_origin(PointerRNA *ptr, const ShapeKind kind)
{
  float3 center;
  RNA_float_get_array(ptr, "center", center);
  if (kind != ShapeKind::Arc) {
    return center;
  }
  float3 ax, ay;
  RNA_float_get_array(ptr, "axis_x", ax);
  RNA_float_get_array(ptr, "axis_y", ay);
  float2 c;
  float radius, start, sweep;
  if (!arc_solve(ptr, c, radius, start, sweep)) {
    return center;
  }
  return center + ax * c.x + ay * c.y;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Interactive drag-out
 * \{ */

enum class ShapeStage { Start, Size, Extra };

struct ShapeData {
  ARegion *region;
  void *draw_handle;
  V3DSnapCursorState *snap_state;
  ShapeKind kind;
  ShapeStage stage = ShapeStage::Start;
  /** The first click, and the shape's plane. */
  float3 origin_point, normal, ax, ay;
  Object *anchor = nullptr;
  float2 mouse, press_mouse;
  /** The arc's sweep so far, to pass 180 degrees and keep going. */
  std::optional<float> last_angle;
  Vector<Vector<float3>> preview;
};

static void shape_draw(const bContext * /*C*/, ARegion *region, void *arg)
{
  ShapeData *sd = static_cast<ShapeData *>(arg);
  if (region != sd->region) {
    return;
  }
  GPU_blend(GPU_BLEND_ALPHA);
  GPU_depth_test(GPU_DEPTH_NONE);
  float viewport[4];
  GPU_viewport_size_get_f(viewport);
  GPUVertFormat *format = immVertexFormat();
  const uint pos = GPU_vertformat_attr_add(format, "pos", gpu::VertAttrType::SFLOAT_32_32_32);
  if (!sd->preview.is_empty()) {
    immBindBuiltinProgram(GPU_SHADER_3D_POLYLINE_UNIFORM_COLOR);
    immUniform2fv("viewportSize", &viewport[2]);
    immUniform1f("lineWidth", 3.0f * U.pixelsize);
    immUniform1i("lineSmooth", 1);
    immUniformColor4f(0.10f, 0.85f, 1.0f, 1.0f);
    for (const Vector<float3> &line : sd->preview) {
      immBegin(GPU_PRIM_LINE_STRIP, line.size());
      for (const float3 &co : line) {
        immVertex3fv(pos, co);
      }
      immEnd();
    }
    immUnbindProgram();
  }
  if (sd->stage != ShapeStage::Start) {
    /* Where the shape started. */
    GPU_program_point_size(true);
    immBindBuiltinProgram(GPU_SHADER_3D_POINT_UNIFORM_SIZE_UNIFORM_COLOR_AA);
    immUniform1f("size", 8.0f * U.pixelsize);
    immUniformColor4f(1.0f, 0.35f, 0.35f, 1.0f);
    immBegin(GPU_PRIM_POINTS, 1);
    immVertex3fv(pos, sd->origin_point);
    immEnd();
    immUnbindProgram();
    GPU_program_point_size(false);
  }
  GPU_depth_test(GPU_DEPTH_LESS_EQUAL);
  GPU_blend(GPU_BLEND_NONE);
}

static void shape_rebuild(ShapeData *sd, wmOperator *op)
{
  sd->preview.clear();
  SplineKnots knots;
  if (shape_build(op->ptr, sd->kind, knots)) {
    tessellate_knots(knots.knots, knots.cyclic, 12, sd->preview);
  }
  ED_region_tag_redraw(sd->region);
}

static void shape_status(bContext *C, wmOperator *op, ShapeData *sd)
{
  WorkspaceStatus status(C);
  if (sd->stage == ShapeStage::Start) {
    status.item(IFACE_("Start"), ICON_MOUSE_LMB_DRAG);
  }
  else {
    status.item(IFACE_("Confirm"), ICON_MOUSE_LMB, ICON_EVENT_RETURN);
  }
  status.item(IFACE_("Cancel"), ICON_MOUSE_RMB, ICON_EVENT_ESC);
  status.item(IFACE_("Snap Toggle"), ICON_EVENT_CTRL);
  if (sd->kind == ShapeKind::Rectangle) {
    status.item(IFACE_("Square"), ICON_EVENT_SHIFT);
  }
  if (sd->kind == ShapeKind::NGon) {
    status.item(IFACE_("Sides"), ICON_EVENT_UP_ARROW, ICON_EVENT_DOWN_ARROW);
  }

  if (sd->stage == ShapeStage::Start) {
    ED_area_status_text(CTX_wm_area(C), nullptr);
    return;
  }
  char header[256];
  switch (sd->kind) {
    case ShapeKind::Circle:
      SNPRINTF(header, IFACE_("Radius: %.4f"), RNA_float_get(op->ptr, "radius"));
      break;
    case ShapeKind::Rectangle:
      SNPRINTF(header,
               IFACE_("Width: %.4f   Height: %.4f"),
               RNA_float_get(op->ptr, "width"),
               RNA_float_get(op->ptr, "height"));
      break;
    case ShapeKind::NGon:
      SNPRINTF(header,
               IFACE_("Radius: %.4f   Sides: %d"),
               RNA_float_get(op->ptr, "radius"),
               RNA_int_get(op->ptr, "sides"));
      break;
    case ShapeKind::Arc:
      if (RNA_enum_get(op->ptr, "method") == 0) {
        SNPRINTF(header,
                 IFACE_("Chord: %.4f"),
                 std::hypot(RNA_float_get(op->ptr, "end_x"), RNA_float_get(op->ptr, "end_y")));
      }
      else {
        SNPRINTF(header,
                 IFACE_("Radius: %.4f   Sweep: %.1f"),
                 RNA_float_get(op->ptr, "radius"),
                 RAD2DEGF(RNA_float_get(op->ptr, "sweep")));
      }
      break;
  }
  ED_area_status_text(CTX_wm_area(C), header);
}

static void shape_exit(bContext *C, wmOperator *op)
{
  ShapeData *sd = static_cast<ShapeData *>(op->customdata);
  if (sd == nullptr) {
    return;
  }
  ED_region_draw_cb_exit(sd->region->runtime->type, sd->draw_handle);
  ED_view3d_cursor_snap_state_free(sd->snap_state);
  ED_region_tag_redraw(sd->region);
  ED_area_status_text(CTX_wm_area(C), nullptr);
  ED_workspace_status_text(C, nullptr);
  WM_cursor_modal_restore(CTX_wm_window(C));
  MEM_delete(sd);
  op->customdata = nullptr;
}

/** Two in-plane axes for a normal, keeping world X and Y when the plane is flat. */
static void plane_basis(float3 normal, float3 &r_x, float3 &r_y, float3 &r_n)
{
  r_n = math::length_squared(normal) > 1e-12f ? math::normalize(normal) : float3(0, 0, 1);
  r_x = math::cross(float3(0, 0, 1), r_n);
  if (math::length_squared(r_x) < 1e-12f) {
    r_x = float3(1, 0, 0);
  }
  r_x = math::normalize(r_x);
  r_y = math::normalize(math::cross(r_n, r_x));
}

/** The snapping cursor's point under the mouse (snapped when snapping is on). */
static float3 shape_cursor(bContext *C, ShapeData *sd, const int2 &mval, bool *r_snapped = nullptr)
{
  ED_view3d_cursor_snap_data_update(sd->snap_state, C, sd->region, mval);
  const V3DSnapCursorData *snap = ED_view3d_cursor_snap_data_get();
  if (r_snapped) {
    *r_snapped = snap->type_target != SCE_SNAP_TO_NONE;
  }
  return float3(snap->loc);
}

/** A point in the shape's plane: the snapped point projected on it, or the mouse ray hitting it. */
static float3 shape_on_plane(bContext *C, ShapeData *sd, const int2 &mval)
{
  bool snapped;
  const float3 cursor = shape_cursor(C, sd, mval, &snapped);
  if (snapped) {
    return cursor - sd->normal * math::dot(cursor - sd->origin_point, sd->normal);
  }
  const RegionView3D *rv3d = static_cast<const RegionView3D *>(sd->region->regiondata);
  float3 ray_origin, ray_dir;
  ED_view3d_win_to_origin(sd->region, float2(mval), ray_origin);
  ED_view3d_win_to_vector(sd->region, float2(mval), ray_dir);
  UNUSED_VARS(rv3d);
  float lambda;
  if (isect_ray_plane_v3_factor(ray_origin, ray_dir, sd->origin_point, sd->normal, &lambda)) {
    return ray_origin + ray_dir * lambda;
  }
  return sd->origin_point;
}

static void shape_begin(bContext *C, wmOperator *op, ShapeData *sd, const int2 &mval)
{
  sd->origin_point = shape_cursor(C, sd, mval);
  Object *ob = nullptr;
  float3 normal;
  const bool has_normal = bezier_line_surface_at(C, sd->region, float2(mval), &ob, &normal);
  sd->anchor = ob;
  if (!has_normal) {
    const BezierLineSettings cfg = bezier_line_settings_get(C);
    const RegionView3D *rv3d = static_cast<const RegionView3D *>(sd->region->regiondata);
    normal = cfg.fallback_plane == "VIEW" ? math::normalize(float3(rv3d->viewinv[2])) :
                                            float3(0, 0, 1);
  }
  plane_basis(normal, sd->ax, sd->ay, sd->normal);
  if (has_normal) {
    sd->origin_point += sd->normal * bezier_line_settings_get(C).surface_offset;
  }
  RNA_float_set_array(op->ptr, "axis_x", sd->ax);
  RNA_float_set_array(op->ptr, "axis_y", sd->ay);
  RNA_float_set_array(op->ptr, "center", sd->origin_point);
  RNA_string_set(op->ptr, "anchor_name", ob ? ob->id.name + 2 : "");
  sd->press_mouse = float2(mval);
  sd->stage = ShapeStage::Size;
}

static void shape_set_size(wmOperator *op, ShapeData *sd, float dx, float dy, const bool uniform)
{
  PointerRNA *ptr = op->ptr;
  switch (sd->kind) {
    case ShapeKind::Circle:
    case ShapeKind::NGon:
      RNA_float_set(ptr, "radius", std::hypot(dx, dy));
      break;
    case ShapeKind::Rectangle: {
      if (uniform) {
        const float size = std::max(std::abs(dx), std::abs(dy));
        dx = std::copysign(size, dx != 0.0f ? dx : 1.0f);
        dy = std::copysign(size, dy != 0.0f ? dy : 1.0f);
      }
      if (RNA_boolean_get(ptr, "from_center")) {
        RNA_float_set(ptr, "width", std::abs(dx) * 2.0f);
        RNA_float_set(ptr, "height", std::abs(dy) * 2.0f);
        RNA_float_set_array(ptr, "center", sd->origin_point);
      }
      else {
        RNA_float_set(ptr, "width", std::abs(dx));
        RNA_float_set(ptr, "height", std::abs(dy));
        const float3 center = sd->origin_point + sd->ax * (dx * 0.5f) + sd->ay * (dy * 0.5f);
        RNA_float_set_array(ptr, "center", center);
      }
      break;
    }
    case ShapeKind::Arc:
      if (RNA_enum_get(ptr, "method") == 0) {
        RNA_float_set(ptr, "end_x", dx);
        RNA_float_set(ptr, "end_y", dy);
        /* A quarter-chord bulge, so the preview is already an arc and confirming without
         * sweeping still gives something sensible. */
        const bool tiny = std::hypot(dx, dy) < 1e-9f;
        RNA_float_set(ptr, "bulge_x", tiny ? 0.0f : dx * 0.5f - dy * 0.25f);
        RNA_float_set(ptr, "bulge_y", tiny ? 0.0f : dy * 0.5f + dx * 0.25f);
      }
      else {
        const float radius = std::hypot(dx, dy);
        RNA_float_set(ptr, "radius", radius);
        RNA_float_set(ptr, "start_angle", radius > 1e-9f ? std::atan2(dy, dx) : 0.0f);
        RNA_float_set(ptr, "sweep", 2.0f * float(M_PI));
      }
      break;
  }
}

static void shape_set_extra(wmOperator *op, ShapeData *sd, const float dx, const float dy)
{
  PointerRNA *ptr = op->ptr;
  if (RNA_enum_get(ptr, "method") == 0) {
    RNA_float_set(ptr, "bulge_x", dx);
    RNA_float_set(ptr, "bulge_y", dy);
    return;
  }
  if (dx * dx + dy * dy < 1e-12f) {
    return;
  }
  const float angle = std::atan2(dy, dx);
  if (!sd->last_angle) {
    RNA_float_set(ptr, "sweep", wrap_angle(angle - RNA_float_get(ptr, "start_angle")));
  }
  else {
    RNA_float_set(ptr, "sweep", RNA_float_get(ptr, "sweep") + wrap_angle(angle - *sd->last_angle));
  }
  sd->last_angle = angle;
}

static wmOperatorStatus shape_exec(bContext *C, wmOperator *op)
{
  const ShapeKind kind = shape_kind(op);
  BezierLineSpline spline;
  if (!shape_build(op->ptr, kind, spline.knots)) {
    BKE_reportf(op->reports, RPT_WARNING, "%s has no size", op->type->name);
    return OPERATOR_CANCELLED;
  }
  char anchor_name[MAX_ID_NAME - 2];
  RNA_string_get(op->ptr, "anchor_name", anchor_name);
  if (anchor_name[0]) {
    spline.anchor = id_cast<Object *>(
        BKE_libblock_find_name(CTX_data_main(C), ID_OB, anchor_name));
  }
  spline.name = op->type->name;
  spline.origin = shape_origin(op->ptr, kind);
  float3 ax, ay;
  RNA_float_get_array(op->ptr, "axis_x", ax);
  RNA_float_get_array(op->ptr, "axis_y", ay);
  spline.normal = math::cross(ax, ay);
  if (bezier_line_make_object(C, spline, op->reports) == nullptr) {
    return OPERATOR_CANCELLED;
  }
  /* The shape settings remember what was used last. */
  switch (kind) {
    case ShapeKind::Rectangle:
      bezier_line_settings_set_corner_radius(C, RNA_float_get(op->ptr, "corner_radius"));
      break;
    case ShapeKind::NGon:
      bezier_line_settings_set_ngon(
          C, RNA_int_get(op->ptr, "sides"), RNA_boolean_get(op->ptr, "inscribed"));
      bezier_line_settings_set_corner_radius(C, RNA_float_get(op->ptr, "corner_radius"));
      break;
    case ShapeKind::Arc:
      bezier_line_settings_set_arc(
          C, RNA_enum_get(op->ptr, "method") == 1, RNA_boolean_get(op->ptr, "pie_slice"));
      break;
    case ShapeKind::Circle:
      break;
  }
  return OPERATOR_FINISHED;
}

static wmOperatorStatus shape_confirm(bContext *C, wmOperator *op)
{
  ShapeData *sd = static_cast<ShapeData *>(op->customdata);
  const bool has_size = shape_has_size(op->ptr, sd->kind);
  shape_exit(C, op);
  if (!has_size) {
    return OPERATOR_CANCELLED;
  }
  return shape_exec(C, op);
}

/** After the size: an arc's third click, or done. */
static wmOperatorStatus shape_advance(bContext *C, wmOperator *op)
{
  ShapeData *sd = static_cast<ShapeData *>(op->customdata);
  if (sd->stage == ShapeStage::Size && sd->kind == ShapeKind::Arc &&
      shape_has_size(op->ptr, sd->kind))
  {
    sd->stage = ShapeStage::Extra;
    sd->last_angle.reset();
    sd->press_mouse = sd->mouse;
    shape_status(C, op, sd);
    return OPERATOR_RUNNING_MODAL;
  }
  return shape_confirm(C, op);
}

static wmOperatorStatus shape_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  ShapeData *sd = static_cast<ShapeData *>(op->customdata);
  const int2 mval = int2(event->xy) - int2(sd->region->winrct.xmin, sd->region->winrct.ymin);
  const bool inside = mval.x >= 0 && mval.y >= 0 && mval.x < BLI_rcti_size_x(&sd->region->winrct) &&
                      mval.y < BLI_rcti_size_y(&sd->region->winrct);
  const int type = event->type;

  if (type == EVT_ESCKEY && event->val == KM_PRESS) {
    shape_exit(C, op);
    return OPERATOR_CANCELLED;
  }
  if (ISMOUSE_WHEEL(type) || ISMOUSE_GESTURE(type) || ISNDOF(type) || type == MIDDLEMOUSE ||
      (type >= EVT_PAD0 && type <= EVT_PAD9) ||
      ELEM(type, EVT_PADPERIOD, EVT_PADSLASHKEY, EVT_PADMINUS, EVT_PADPLUSKEY, EVT_HOMEKEY))
  {
    return OPERATOR_PASS_THROUGH;
  }

  switch (type) {
    case MOUSEMOVE:
    case INBETWEEN_MOUSEMOVE: {
      if (!inside) {
        break;
      }
      sd->mouse = float2(mval);
      if (sd->stage == ShapeStage::Start) {
        shape_cursor(C, sd, mval);
        ED_region_tag_redraw(sd->region);
        break;
      }
      const float3 point = shape_on_plane(C, sd, mval);
      const float3 delta = point - sd->origin_point;
      const float dx = math::dot(delta, sd->ax), dy = math::dot(delta, sd->ay);
      if (sd->stage == ShapeStage::Size) {
        shape_set_size(op, sd, dx, dy, (event->modifier & KM_SHIFT) != 0);
      }
      else {
        shape_set_extra(op, sd, dx, dy);
      }
      shape_rebuild(sd, op);
      shape_status(C, op, sd);
      break;
    }
    case LEFTMOUSE:
      if (!inside) {
        break;
      }
      if (event->val == KM_PRESS) {
        sd->mouse = float2(mval);
        if (sd->stage == ShapeStage::Start) {
          shape_begin(C, op, sd, mval);
          shape_status(C, op, sd);
        }
        else if (sd->stage == ShapeStage::Size) {
          return shape_advance(C, op);
        }
        else {
          return shape_confirm(C, op);
        }
      }
      else if (event->val == KM_RELEASE && sd->stage == ShapeStage::Size) {
        /* A release without travel was a click: stay live and wait for a second click. */
        if (math::distance(sd->mouse, sd->press_mouse) >= 4.0f &&
            shape_has_size(op->ptr, sd->kind))
        {
          return shape_advance(C, op);
        }
      }
      break;
    case EVT_UPARROWKEY:
    case EVT_DOWNARROWKEY:
    case EVT_PAGEUPKEY:
    case EVT_PAGEDOWNKEY:
      if (event->val == KM_PRESS && sd->kind == ShapeKind::NGon) {
        const int step = ELEM(type, EVT_UPARROWKEY, EVT_PAGEUPKEY) ? 1 : -1;
        RNA_int_set(op->ptr, "sides", std::clamp(RNA_int_get(op->ptr, "sides") + step, 3, 64));
        shape_rebuild(sd, op);
        shape_status(C, op, sd);
      }
      break;
    case EVT_RETKEY:
    case EVT_PADENTER:
    case EVT_SPACEKEY:
      if (event->val == KM_PRESS && sd->stage != ShapeStage::Start &&
          shape_has_size(op->ptr, sd->kind))
      {
        return shape_confirm(C, op);
      }
      break;
    case RIGHTMOUSE:
      if (event->val == KM_PRESS) {
        shape_exit(C, op);
        return OPERATOR_CANCELLED;
      }
      break;
    default:
      break;
  }
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus shape_invoke(bContext *C, wmOperator *op, const wmEvent *event)
{
  ARegion *region = CTX_wm_region(C);
  ScrArea *area = CTX_wm_area(C);
  if (region == nullptr || region->regiontype != RGN_TYPE_WINDOW) {
    region = area ? BKE_area_find_region_type(area, RGN_TYPE_WINDOW) : nullptr;
  }
  if (region == nullptr || region->regiondata == nullptr || CTX_wm_view3d(C) == nullptr) {
    BKE_reportf(op->reports, RPT_WARNING, "%s needs a 3D viewport", op->type->name);
    return OPERATOR_CANCELLED;
  }
  ShapeData *sd = MEM_new<ShapeData>(__func__);
  sd->region = region;
  sd->kind = shape_kind(op);
  sd->snap_state = ED_view3d_cursor_snap_state_create();
  sd->snap_state->draw_point = true;
  sd->snap_state->draw_plane = true;
  sd->draw_handle = ED_region_draw_cb_activate(
      region->runtime->type, shape_draw, sd, REGION_DRAW_POST_VIEW);
  op->customdata = sd;

  if (RNA_boolean_get(op->ptr, "from_tool")) {
    /* The tool's settings are the Bezier Line settings. */
    const BezierLineSettings cfg = bezier_line_settings_get(C);
    RNA_float_set(op->ptr, "corner_radius", cfg.shape_corner_radius);
    if (sd->kind == ShapeKind::Rectangle) {
      RNA_boolean_set(op->ptr, "from_center", cfg.rect_from_center);
    }
    if (sd->kind == ShapeKind::NGon) {
      RNA_int_set(op->ptr, "sides", cfg.ngon_sides);
      RNA_boolean_set(op->ptr, "inscribed", cfg.ngon_inscribed);
    }
    if (sd->kind == ShapeKind::Arc) {
      RNA_enum_set(op->ptr, "method", cfg.arc_method == "CENTER" ? 1 : 0);
      RNA_boolean_set(op->ptr, "pie_slice", cfg.arc_pie);
    }
  }

  const int2 mval = int2(event->xy) - int2(region->winrct.xmin, region->winrct.ymin);
  sd->mouse = float2(mval);
  shape_cursor(C, sd, mval);
  WM_cursor_modal_set(CTX_wm_window(C), WM_CURSOR_CROSS);
  shape_status(C, op, sd);
  WM_event_add_modal_handler(C, op);
  if (RNA_boolean_get(op->ptr, "from_tool") && event->type == LEFTMOUSE && event->val == KM_PRESS)
  {
    /* Started by a click with the tool: that click starts the shape. */
    shape_begin(C, op, sd, mval);
    shape_status(C, op, sd);
  }
  ED_region_tag_redraw(region);
  return OPERATOR_RUNNING_MODAL;
}

static void shape_cancel(bContext *C, wmOperator *op)
{
  shape_exit(C, op);
}

static bool shape_poll(bContext *C)
{
  if (CTX_data_mode_enum(C) != CTX_MODE_OBJECT) {
    CTX_wm_operator_poll_msg_set(C, "Only available in Object Mode");
    return false;
  }
  return true;
}

static void shape_ui(bContext * /*C*/, wmOperator *op)
{
  ui::Layout *layout = op->layout;
  layout->use_property_split_set(true);
  layout->use_property_decorate_set(false);
  switch (shape_kind(op)) {
    case ShapeKind::Circle:
      layout->prop(op->ptr, "radius", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      break;
    case ShapeKind::Rectangle:
      layout->prop(op->ptr, "width", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      layout->prop(op->ptr, "height", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      layout->prop(op->ptr, "corner_radius", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      break;
    case ShapeKind::NGon:
      layout->prop(op->ptr, "radius", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      layout->prop(op->ptr, "sides", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      layout->prop(op->ptr, "corner_radius", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      layout->prop(op->ptr, "inscribed", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      break;
    case ShapeKind::Arc:
      if (RNA_enum_get(op->ptr, "method") == 1) {
        layout->prop(op->ptr, "radius", UI_ITEM_NONE, std::nullopt, ICON_NONE);
        layout->prop(op->ptr, "start_angle", UI_ITEM_NONE, std::nullopt, ICON_NONE);
        layout->prop(op->ptr, "sweep", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      }
      layout->prop(op->ptr, "pie_slice", UI_ITEM_NONE, std::nullopt, ICON_NONE);
      break;
  }
}

static void shape_common(wmOperatorType *ot)
{
  ot->invoke = shape_invoke;
  ot->modal = shape_modal;
  ot->exec = shape_exec;
  ot->cancel = shape_cancel;
  ot->poll = shape_poll;
  ot->ui = shape_ui;
  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_BLOCKING;

  /* RNA keeps pointers to the defaults. */
  static const float zero[3] = {0.0f, 0.0f, 0.0f}, x[3] = {1.0f, 0.0f, 0.0f},
                     y[3] = {0.0f, 1.0f, 0.0f};
  PropertyRNA *prop;
  prop = RNA_def_float_vector_xyz(
      ot->srna, "center", 3, zero, -FLT_MAX, FLT_MAX, "Center", "", -FLT_MAX, FLT_MAX);
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
  prop = RNA_def_float_vector(ot->srna, "axis_x", 3, x, -FLT_MAX, FLT_MAX, "Axis X", "", -1, 1);
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
  prop = RNA_def_float_vector(ot->srna, "axis_y", 3, y, -FLT_MAX, FLT_MAX, "Axis Y", "", -1, 1);
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
  prop = RNA_def_string(ot->srna, "anchor_name", nullptr, MAX_ID_NAME - 2, "Anchor", "");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
  RNA_def_float_distance(ot->srna,
                         "corner_radius",
                         0.0f,
                         0.0f,
                         FLT_MAX,
                         "Corner Radius",
                         "Round the corners by this radius",
                         0.0f,
                         100.0f);
  prop = RNA_def_boolean(ot->srna,
                         "from_tool",
                         false,
                         "From Tool",
                         "Started by a click with the tool: the click starts the drawing");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
}

void CURVE_OT_bezier_line_circle(wmOperatorType *ot)
{
  ot->name = "Circle";
  ot->idname = "CURVE_OT_bezier_line_circle";
  ot->description = "Drag out a circle from its centre";
  shape_common(ot);
  RNA_def_float_distance(ot->srna, "radius", 1.0f, 0.0f, FLT_MAX, "Radius", "", 0.0f, 100.0f);
}

void CURVE_OT_bezier_line_rectangle(wmOperatorType *ot)
{
  ot->name = "Rectangle";
  ot->idname = "CURVE_OT_bezier_line_rectangle";
  ot->description = "Drag out a rectangle";
  shape_common(ot);
  RNA_def_float_distance(ot->srna, "width", 2.0f, 0.0f, FLT_MAX, "Width", "", 0.0f, 100.0f);
  RNA_def_float_distance(ot->srna, "height", 2.0f, 0.0f, FLT_MAX, "Height", "", 0.0f, 100.0f);
  RNA_def_boolean(ot->srna,
                  "from_center",
                  false,
                  "From Center",
                  "Drag out from the middle instead of from a corner");
}

void CURVE_OT_bezier_line_ngon(wmOperatorType *ot)
{
  ot->name = "NGon";
  ot->idname = "CURVE_OT_bezier_line_ngon";
  ot->description = "Drag out a regular polygon from its centre";
  shape_common(ot);
  RNA_def_float_distance(ot->srna, "radius", 1.0f, 0.0f, FLT_MAX, "Radius", "", 0.0f, 100.0f);
  RNA_def_int(ot->srna, "sides", 6, 3, 64, "Sides", "", 3, 64);
  RNA_def_boolean(ot->srna,
                  "inscribed",
                  true,
                  "Inscribed",
                  "Corners sit on the radius. Off puts the edges there instead, as "
                  "Circumscribed does in other DCCs");
}

void CURVE_OT_bezier_line_arc(wmOperatorType *ot)
{
  static const EnumPropertyItem method_items[] = {
      {0, "ENDS", 0, "End-End-Middle", "Drag the two ends, then move to set the bulge"},
      {1, "CENTER", 0, "Center-End-End", "Click the centre, drag the radius, then sweep the angle"},
      {0, nullptr, 0, nullptr, nullptr},
  };
  ot->name = "Arc";
  ot->idname = "CURVE_OT_bezier_line_arc";
  ot->description = "Drag out an arc";
  shape_common(ot);
  RNA_def_enum(ot->srna, "method", method_items, 0, "Method", "How the arc is dragged out");
  RNA_def_boolean(
      ot->srna, "pie_slice", false, "Pie Slice", "Close the arc back through its centre");
  PropertyRNA *prop;
  for (const char *name : {"end_x", "end_y", "bulge_x", "bulge_y"}) {
    prop = RNA_def_float(ot->srna, name, 0.0f, -FLT_MAX, FLT_MAX, name, "", -FLT_MAX, FLT_MAX);
    RNA_def_property_flag(prop, PROP_HIDDEN);
  }
  RNA_def_float_distance(ot->srna, "radius", 1.0f, 0.0f, FLT_MAX, "Radius", "", 0.0f, 100.0f);
  RNA_def_float_rotation(
      ot->srna, "start_angle", 0, nullptr, -FLT_MAX, FLT_MAX, "From", "", -FLT_MAX, FLT_MAX);
  prop = RNA_def_float_rotation(ot->srna,
                         "sweep",
                         0,
                         nullptr,
                         -FLT_MAX,
                         FLT_MAX,
                         "Sweep",
                         "",
                         -FLT_MAX,
                         FLT_MAX);
  RNA_def_property_float_default(prop, float(M_PI));
}

/** \} */

}  // namespace blender
