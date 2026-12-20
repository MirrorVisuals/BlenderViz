/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edcurve
 *
 * BlenderViz Bezier Line freehand: hold the mouse and draw; the stroke lands on the surfaces under
 * it (or the Empty Space plane) and is fitted to a smooth bezier curve when released.
 *
 * The fit is Schneider's (Graphics Gems, 1990): a cubic by least squares, the parameters refined
 * by Newton-Raphson, split at the worst sample while the error is too large. Sharp turns stay
 * corners. The last stroke is kept, so the redo panel refits it with other settings.
 */

#include <algorithm>
#include <cmath>

#include "MEM_guardedalloc.h"

#include "BLI_math_vector.hh"
#include "BLI_rect.hh"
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
#include "ED_undo.hh"
#include "ED_view3d.hh"

#include "GPU_immediate.hh"
#include "GPU_state.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "UI_interface_icons.hh"
#include "UI_resources.hh"

#include "curve_intern.hh"
#include "editcurve_bezier.hh"

namespace blender {

/* -------------------------------------------------------------------- */
/** \name Stroke fitting
 * \{ */

#define FIT_MAX_DEPTH 14
#define FIT_NEWTON_PASSES 4
/** Live previews fit at most this many samples, by striding. */
#define LIVE_FIT_MAX_POINTS 120
/** Samples between live refits. */
#define LIVE_FIT_EVERY 10

static Vector<float3> dedupe_points(const Span<float3> points)
{
  Vector<float3> out = {points[0]};
  for (const float3 &p : points.drop_front(1)) {
    if (math::distance_squared(p, out.last()) > 1e-9f) {
      out.append(p);
    }
  }
  return out;
}

/** A light moving average, to take the shake out of a hand-drawn stroke. */
static Vector<float3> smooth_stroke(Vector<float3> pts, const int iterations)
{
  for (int it = 0; it < iterations && pts.size() >= 3; it++) {
    Vector<float3> smoothed = {pts.first()};
    for (const int i : IndexRange(1, pts.size() - 2)) {
      smoothed.append((pts[i - 1] + pts[i] * 2.0f + pts[i + 1]) * 0.25f);
    }
    smoothed.append(pts.last());
    pts = std::move(smoothed);
  }
  return pts;
}

static Vector<float> chord_length_parameterize(const Span<float3> points)
{
  Vector<float> u = {0.0f};
  for (const int i : IndexRange(1, points.size() - 1)) {
    u.append(u.last() + math::distance(points[i], points[i - 1]));
  }
  const float total = u.last();
  for (const int i : u.index_range()) {
    u[i] = total <= 1e-12f ? float(i) / std::max<int>(1, points.size() - 1) : u[i] / total;
  }
  return u;
}

/** Least-squares cubic through the samples with the given end tangents. */
static Cubic fit_generate_bezier(const Span<float3> points,
                                 const Span<float> params,
                                 const float3 &t1,
                                 const float3 &t2)
{
  const float3 p0 = points.first(), p3 = points.last();
  float c00 = 0, c01 = 0, c11 = 0, x0 = 0, x1 = 0;
  for (const int i : points.index_range()) {
    const float u = params[i], s = 1.0f - u;
    const float3 a0 = t1 * (3.0f * u * s * s);
    const float3 a1 = t2 * (3.0f * u * u * s);
    c00 += math::dot(a0, a0);
    c01 += math::dot(a0, a1);
    c11 += math::dot(a1, a1);
    const float3 base = p0 * (s * s * s) + p0 * (3.0f * u * s * s) + p3 * (3.0f * u * u * s) +
                        p3 * (u * u * u);
    const float3 tmp = points[i] - base;
    x0 += math::dot(a0, tmp);
    x1 += math::dot(a1, tmp);
  }
  const float det = c00 * c11 - c01 * c01;
  const float seg_len = math::distance(p0, p3);
  const float epsilon = 1e-6f * seg_len;
  float alpha_l, alpha_r;
  if (std::abs(det) < 1e-12f) {
    alpha_l = alpha_r = seg_len / 3.0f;
  }
  else {
    alpha_l = (x0 * c11 - c01 * x1) / det;
    alpha_r = (c00 * x1 - c01 * x0) / det;
    if (alpha_l < epsilon || alpha_r < epsilon) {
      alpha_l = alpha_r = seg_len / 3.0f;
    }
  }
  return {p0, p0 + t1 * alpha_l, p3 + t2 * alpha_r, p3};
}

/** The largest squared distance from a sample to the curve, and where. */
static float fit_max_error(const Span<float3> points,
                           const Cubic &bez,
                           const Span<float> params,
                           int &r_split)
{
  float worst = 0.0f;
  r_split = points.size() / 2;
  for (const int i : IndexRange(1, points.size() - 2)) {
    const float dist = math::distance_squared(cubic_at(bez, params[i]), points[i]);
    if (dist >= worst) {
      worst = dist;
      r_split = i;
    }
  }
  return worst;
}

/** One Newton step toward the parameter closest to `point`. */
static float fit_newton_raphson(const Cubic &bez, const float3 &point, const float u)
{
  const float s = 1.0f - u;
  const float3 q1[3] = {(bez[1] - bez[0]) * 3.0f, (bez[2] - bez[1]) * 3.0f, (bez[3] - bez[2]) * 3.0f};
  const float3 q2[2] = {(q1[1] - q1[0]) * 2.0f, (q1[2] - q1[1]) * 2.0f};
  const float3 d = cubic_at(bez, u) - point;
  const float3 du = q1[0] * (s * s) + q1[1] * (2.0f * s * u) + q1[2] * (u * u);
  const float3 duu = q2[0] * s + q2[1] * u;
  const float denominator = math::dot(du, du) + math::dot(d, duu);
  if (std::abs(denominator) < 1e-12f) {
    return u;
  }
  return u - math::dot(d, du) / denominator;
}

static void fit_cubic(const Span<float3> points,
                      const float3 &t1,
                      const float3 &t2,
                      const float tolerance_sq,
                      const int depth,
                      Vector<Cubic> &r_segments)
{
  if (points.size() < 2) {
    return;
  }
  if (points.size() == 2) {
    const float dist = math::distance(points[0], points[1]) / 3.0f;
    r_segments.append({points[0], points[0] + t1 * dist, points[1] + t2 * dist, points[1]});
    return;
  }
  Vector<float> params = chord_length_parameterize(points);
  Cubic bez = fit_generate_bezier(points, params, t1, t2);
  int split;
  float worst = fit_max_error(points, bez, params, split);
  if (worst < tolerance_sq) {
    r_segments.append(bez);
    return;
  }
  /* Close enough to be worth improving the parameters before splitting. */
  if (worst < tolerance_sq * 4.0f) {
    for (int pass = 0; pass < FIT_NEWTON_PASSES; pass++) {
      for (const int i : points.index_range()) {
        params[i] = fit_newton_raphson(bez, points[i], params[i]);
      }
      bez = fit_generate_bezier(points, params, t1, t2);
      worst = fit_max_error(points, bez, params, split);
      if (worst < tolerance_sq) {
        r_segments.append(bez);
        return;
      }
    }
  }
  if (depth >= FIT_MAX_DEPTH || split <= 0 || split >= points.size() - 1) {
    r_segments.append(bez);
    return;
  }
  float3 centre = points[split - 1] - points[split + 1];
  if (math::length_squared(centre) < 1e-16f) {
    r_segments.append(bez);
    return;
  }
  centre = math::normalize(centre);
  fit_cubic(points.take_front(split + 1), t1, centre, tolerance_sq, depth + 1, r_segments);
  fit_cubic(points.drop_front(split), -centre, t2, tolerance_sq, depth + 1, r_segments);
}

/** Break the stroke where it really turns, so corners stay corners. The turn is measured over a
 * fixed arc length (`span`): between dense neighbouring samples, hand shake swamps the real
 * direction and invents corners. */
static Vector<Vector<float3>> split_at_corners(const Span<float3> points,
                                               const float angle_degrees,
                                               const float span)
{
  Vector<Vector<float3>> runs;
  const int n = points.size();
  if (angle_degrees <= 0.0f || n < 5 || span <= 0.0f) {
    runs.append(Vector<float3>(points));
    return runs;
  }
  Vector<float> acc = {0.0f};
  for (const int i : IndexRange(1, n - 1)) {
    acc.append(acc.last() + math::distance(points[i], points[i - 1]));
  }
  if (acc.last() <= span * 2.0f) {
    runs.append(Vector<float3>(points));
    return runs;
  }
  int start = 0, i = 1;
  while (i < n - 1) {
    int back = i;
    while (back > 0 && acc[i] - acc[back] < span) {
      back--;
    }
    int fwd = i;
    while (fwd < n - 1 && acc[fwd] - acc[i] < span) {
      fwd++;
    }
    /* Both arms must cover real distance: near the ends they cannot. */
    if (back < i && fwd > i && acc[i] - acc[back] >= span * 0.5f &&
        acc[fwd] - acc[i] >= span * 0.5f)
    {
      const float3 a = points[i] - points[back];
      const float3 b = points[fwd] - points[i];
      if (math::length_squared(a) > 1e-16f && math::length_squared(b) > 1e-16f) {
        const float dot = std::clamp(math::dot(math::normalize(a), math::normalize(b)), -1.0f, 1.0f);
        if (RAD2DEGF(std::acos(dot)) >= angle_degrees && i - start >= 2) {
          runs.append(Vector<float3>(points.slice(start, i - start + 1)));
          start = i;
          i = fwd; /* Clear of this corner before looking again. */
          continue;
        }
      }
    }
    i++;
  }
  runs.append(Vector<float3>(points.drop_front(start)));
  Vector<Vector<float3>> out;
  for (Vector<float3> &run : runs) {
    if (run.size() >= 2) {
      out.append(std::move(run));
    }
  }
  return out;
}

static Knot free_knot(const float3 &co, const float3 &hl, const float3 &hr)
{
  Knot k;
  k.co = co;
  k.hl = hl;
  k.hr = hr;
  k.hlt = k.hrt = HD_FREE;
  k.sel = true;
  return k;
}

/** Raw stroke samples to bezier knots. */
static bool fit_stroke(const Span<float3> points,
                       const float tolerance,
                       const int smoothing,
                       const float corner_angle,
                       const bool closed,
                       SplineKnots &r_out)
{
  if (points.size() < 2) {
    return false;
  }
  Vector<float3> pts = dedupe_points(points);
  if (pts.size() < 2) {
    return false;
  }
  pts = smooth_stroke(std::move(pts), smoothing);
  if (closed && math::distance_squared(pts.last(), pts.first()) > 1e-12f) {
    pts.append(pts.first());
  }
  const float tolerance_sq = std::max(1e-12f, tolerance * tolerance);
  float total = 0.0f;
  for (const int i : IndexRange(1, pts.size() - 1)) {
    total += math::distance(pts[i], pts[i - 1]);
  }
  const float span = std::max(tolerance * 6.0f, total * 0.02f);
  Vector<Cubic> segments;
  for (const Vector<float3> &run : split_at_corners(pts, corner_angle, span)) {
    float3 t1 = run[1] - run[0];
    float3 t2 = run[run.size() - 2] - run.last();
    if (math::length_squared(t1) < 1e-16f || math::length_squared(t2) < 1e-16f) {
      continue;
    }
    fit_cubic(run, math::normalize(t1), math::normalize(t2), tolerance_sq, 0, segments);
  }
  if (segments.is_empty()) {
    return false;
  }
  r_out.knots.clear();
  r_out.knots.append(free_knot(segments[0][0], segments[0][0], segments[0][1]));
  for (const int i : segments.index_range()) {
    const float3 right = i + 1 < segments.size() ? segments[i + 1][1] : segments[i][3];
    r_out.knots.append(free_knot(segments[i][3], segments[i][2], right));
  }
  r_out.cyclic = closed && r_out.knots.size() > 2;
  if (r_out.cyclic) {
    r_out.knots.first().hl = segments.last()[2];
    r_out.knots.remove_last();
  }
  else {
    Knot &first = r_out.knots.first();
    Knot &last = r_out.knots.last();
    first.hl = first.co * 2.0f - first.hr;
    last.hr = last.co * 2.0f - last.hl;
  }
  return r_out.knots.size() >= 2;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Drawing the stroke
 * \{ */

/** The last stroke, so the redo panel can fit it again with other settings. */
struct FreehandStroke {
  /** Raw allocator: this is freed at exit, after the guarded allocator is gone. */
  Vector<float3, 0, RawAllocator> points;
  std::string anchor;
  std::optional<float3> normal;
  /** World units per pixel where the stroke was drawn (the tolerance is in pixels). */
  float scale = 0.01f;
  bool closed = false;
};
static FreehandStroke last_stroke;

struct FreehandData {
  ARegion *region;
  void *draw_handle;
  bool drawing = false;
  bool continuous = false;
  int made = 0;
  int last_fit = 0;
  Vector<float3> samples;
  Vector<float2> screen;
  Vector<Object *> objects;
  Vector<std::optional<float3>> normals;
  Vector<Vector<float3>> preview;
};

static void freehand_draw(const bContext * /*C*/, ARegion *region, void *arg)
{
  FreehandData *fd = static_cast<FreehandData *>(arg);
  if (region != fd->region) {
    return;
  }
  GPU_blend(GPU_BLEND_ALPHA);
  GPU_depth_test(GPU_DEPTH_NONE);
  float viewport[4];
  GPU_viewport_size_get_f(viewport);
  GPUVertFormat *format = immVertexFormat();
  const uint pos = GPU_vertformat_attr_add(format, "pos", gpu::VertAttrType::SFLOAT_32_32_32);
  immBindBuiltinProgram(GPU_SHADER_3D_POLYLINE_UNIFORM_COLOR);
  immUniform2fv("viewportSize", &viewport[2]);
  immUniform1i("lineSmooth", 1);
  if (fd->samples.size() > 1) {
    immUniform1f("lineWidth", 1.5f * U.pixelsize);
    immUniformColor4f(0.75f, 0.45f, 0.95f, 0.9f);
    immBegin(GPU_PRIM_LINE_STRIP, fd->samples.size());
    for (const float3 &co : fd->samples) {
      immVertex3fv(pos, co);
    }
    immEnd();
  }
  immUniform1f("lineWidth", 3.0f * U.pixelsize);
  immUniformColor4f(0.10f, 0.85f, 1.0f, 1.0f);
  for (const Vector<float3> &line : fd->preview) {
    immBegin(GPU_PRIM_LINE_STRIP, line.size());
    for (const float3 &co : line) {
      immVertex3fv(pos, co);
    }
    immEnd();
  }
  immUnbindProgram();
  GPU_depth_test(GPU_DEPTH_LESS_EQUAL);
  GPU_blend(GPU_BLEND_NONE);
}

static float world_per_pixel(const ARegion *region, const float3 &co)
{
  return ED_view3d_pixel_size(static_cast<const RegionView3D *>(region->regiondata), co);
}

static bool freehand_closed(const FreehandData *fd, wmOperator *op)
{
  if (!RNA_boolean_get(op->ptr, "auto_close") || fd->screen.size() < 8) {
    return false;
  }
  return math::distance(fd->screen.first(), fd->screen.last()) <= 20.0f * UI_SCALE_FAC;
}

static void freehand_refit(FreehandData *fd, wmOperator *op)
{
  /* Live previews fit a strided subset, so the cost stays flat as the stroke grows. */
  Vector<float3> pts;
  const int stride = fd->samples.size() > LIVE_FIT_MAX_POINTS ?
                         fd->samples.size() / LIVE_FIT_MAX_POINTS + 1 :
                         1;
  for (int i = 0; i < fd->samples.size(); i += stride) {
    pts.append(fd->samples[i]);
  }
  if (math::distance_squared(pts.last(), fd->samples.last()) > 0.0f) {
    pts.append(fd->samples.last());
  }
  const float tolerance = RNA_float_get(op->ptr, "tolerance") *
                          world_per_pixel(fd->region, fd->samples.first());
  SplineKnots knots;
  fd->preview.clear();
  if (fit_stroke(pts,
                 tolerance,
                 RNA_int_get(op->ptr, "smoothing"),
                 RNA_float_get(op->ptr, "corner_angle"),
                 freehand_closed(fd, op),
                 knots))
  {
    tessellate_knots(knots.knots, knots.cyclic, 8, fd->preview);
  }
}

static void freehand_status(bContext *C, const FreehandData *fd)
{
  WorkspaceStatus status(C);
  status.item(IFACE_("Draw"), ICON_MOUSE_LMB_DRAG);
  status.item(IFACE_("Finish"), ICON_MOUSE_RMB, ICON_EVENT_RETURN);
  status.item(IFACE_("Cancel"), ICON_EVENT_ESC);
  UNUSED_VARS(fd);
}

static void freehand_exit(bContext *C, wmOperator *op)
{
  FreehandData *fd = static_cast<FreehandData *>(op->customdata);
  if (fd == nullptr) {
    return;
  }
  ED_region_draw_cb_exit(fd->region->runtime->type, fd->draw_handle);
  ED_region_tag_redraw(fd->region);
  WM_cursor_modal_restore(CTX_wm_window(C));
  ED_workspace_status_text(C, nullptr);
  MEM_delete(fd);
  op->customdata = nullptr;
}

static void freehand_reset(FreehandData *fd)
{
  fd->samples.clear();
  fd->screen.clear();
  fd->objects.clear();
  fd->normals.clear();
  fd->preview.clear();
  fd->last_fit = 0;
}

static bool freehand_add_sample(bContext *C,
                                wmOperator *op,
                                FreehandData *fd,
                                const float2 &mouse,
                                const bool force)
{
  if (!force && !fd->screen.is_empty() &&
      math::distance(mouse, fd->screen.last()) < RNA_int_get(op->ptr, "spacing"))
  {
    return false;
  }
  Object *ob;
  std::optional<float3> normal;
  fd->samples.append(bezier_line_point_at(C, fd->region, mouse, &ob, &normal));
  fd->screen.append(mouse);
  fd->objects.append(ob);
  fd->normals.append(normal);
  return true;
}

/** Keep the stroke, with the object most of it was drawn on and its average normal there. */
static void freehand_store(FreehandData *fd, wmOperator *op)
{
  Object *anchor = nullptr;
  int best = 0;
  for (Object *ob : fd->objects) {
    if (ob == nullptr) {
      continue;
    }
    const int count = std::count(fd->objects.begin(), fd->objects.end(), ob);
    if (count > best) {
      best = count;
      anchor = ob;
    }
  }
  float3 total(0.0f);
  bool any = false;
  for (const int i : fd->normals.index_range()) {
    if (fd->normals[i] && (anchor == nullptr || fd->objects[i] == anchor)) {
      total += *fd->normals[i];
      any = true;
    }
  }
  last_stroke.points.clear();
  last_stroke.points.extend(fd->samples);
  last_stroke.anchor = anchor ? anchor->id.name + 2 : "";
  last_stroke.normal.reset();
  if (any && math::length_squared(total) > 1e-12f) {
    last_stroke.normal = math::normalize(total);
  }
  last_stroke.scale = world_per_pixel(fd->region, fd->samples.first());
  last_stroke.closed = freehand_closed(fd, op);
}

/** Fit the kept stroke with the operator's settings and make the curve object. */
static bool freehand_apply(bContext *C, wmOperator *op)
{
  BezierLineSpline spline;
  if (!fit_stroke(last_stroke.points,
                  RNA_float_get(op->ptr, "tolerance") * last_stroke.scale,
                  RNA_int_get(op->ptr, "smoothing"),
                  RNA_float_get(op->ptr, "corner_angle"),
                  last_stroke.closed && RNA_boolean_get(op->ptr, "auto_close"),
                  spline.knots))
  {
    return false;
  }
  if (!last_stroke.anchor.empty()) {
    spline.anchor = id_cast<Object *>(
        BKE_libblock_find_name(CTX_data_main(C), ID_OB, last_stroke.anchor.c_str()));
  }
  spline.normal = last_stroke.normal;
  spline.name = "Curve";
  if (bezier_line_make_object(C, spline, op->reports) == nullptr) {
    return false;
  }
  BKE_reportf(op->reports,
              RPT_INFO,
              "Fitted %d samples to %d control points",
              int(last_stroke.points.size()),
              int(spline.knots.knots.size()));
  return true;
}

static wmOperatorStatus freehand_exec(bContext *C, wmOperator *op)
{
  if (last_stroke.points.size() < 3) {
    BKE_report(op->reports, RPT_WARNING, "No stroke to fit");
    return OPERATOR_CANCELLED;
  }
  if (!freehand_apply(C, op)) {
    BKE_report(op->reports, RPT_WARNING, "Could not fit that stroke");
    return OPERATOR_CANCELLED;
  }
  return OPERATOR_FINISHED;
}

static wmOperatorStatus freehand_finish_stroke(bContext *C, wmOperator *op, FreehandData *fd)
{
  if (fd->samples.size() < 3) {
    freehand_reset(fd);
    return OPERATOR_RUNNING_MODAL;
  }
  freehand_store(fd, op);
  if (fd->continuous) {
    /* Several strokes in one go: each its own undo step. */
    if (freehand_apply(C, op)) {
      fd->made++;
      ED_undo_push(C, op->type->name);
    }
    freehand_reset(fd);
    ED_region_tag_redraw(fd->region);
    return OPERATOR_RUNNING_MODAL;
  }
  freehand_exit(C, op);
  return freehand_exec(C, op);
}

static wmOperatorStatus freehand_modal(bContext *C, wmOperator *op, const wmEvent *event)
{
  FreehandData *fd = static_cast<FreehandData *>(op->customdata);
  const int2 mval = int2(event->xy) - int2(fd->region->winrct.xmin, fd->region->winrct.ymin);
  const bool inside = mval.x >= 0 && mval.y >= 0 &&
                      mval.x < BLI_rcti_size_x(&fd->region->winrct) &&
                      mval.y < BLI_rcti_size_y(&fd->region->winrct);
  const int type = event->type;

  if (type == EVT_ESCKEY && event->val == KM_PRESS) {
    const int made = fd->made;
    freehand_exit(C, op);
    return made ? OPERATOR_FINISHED : OPERATOR_CANCELLED;
  }
  if (!fd->drawing && (ISMOUSE_WHEEL(type) || ISMOUSE_GESTURE(type) || ISNDOF(type) ||
                       type == MIDDLEMOUSE || (type >= EVT_PAD0 && type <= EVT_PAD9) ||
                       ELEM(type, EVT_PADPERIOD, EVT_PADMINUS, EVT_PADPLUSKEY, EVT_HOMEKEY)))
  {
    return OPERATOR_PASS_THROUGH;
  }

  switch (type) {
    case LEFTMOUSE:
      if (event->val == KM_PRESS && inside) {
        freehand_reset(fd);
        fd->drawing = true;
        freehand_add_sample(C, op, fd, float2(mval), true);
      }
      else if (event->val == KM_RELEASE && fd->drawing) {
        fd->drawing = false;
        freehand_add_sample(C, op, fd, float2(mval), true);
        return freehand_finish_stroke(C, op, fd);
      }
      break;
    case MOUSEMOVE:
    case INBETWEEN_MOUSEMOVE:
      if (fd->drawing && inside && freehand_add_sample(C, op, fd, float2(mval), false)) {
        if (fd->samples.size() - fd->last_fit >= LIVE_FIT_EVERY) {
          freehand_refit(fd, op);
          fd->last_fit = fd->samples.size();
        }
        ED_region_tag_redraw(fd->region);
      }
      break;
    case EVT_RETKEY:
    case EVT_PADENTER:
    case RIGHTMOUSE:
      if (event->val == KM_PRESS) {
        const int made = fd->made;
        freehand_exit(C, op);
        return made ? OPERATOR_FINISHED : OPERATOR_CANCELLED;
      }
      break;
    default:
      break;
  }
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus freehand_invoke(bContext *C, wmOperator *op, const wmEvent *event)
{
  ARegion *region = CTX_wm_region(C);
  ScrArea *area = CTX_wm_area(C);
  if (region == nullptr || region->regiontype != RGN_TYPE_WINDOW) {
    region = area ? BKE_area_find_region_type(area, RGN_TYPE_WINDOW) : nullptr;
  }
  if (region == nullptr || region->regiondata == nullptr || CTX_wm_view3d(C) == nullptr) {
    BKE_report(op->reports, RPT_WARNING, "Draw Curve needs a 3D viewport");
    return OPERATOR_CANCELLED;
  }
  FreehandData *fd = MEM_new<FreehandData>(__func__);
  fd->region = region;
  fd->continuous = bezier_line_settings_get(C).continuous;
  fd->draw_handle = ED_region_draw_cb_activate(
      region->runtime->type, freehand_draw, fd, REGION_DRAW_POST_VIEW);
  op->customdata = fd;
  WM_cursor_modal_set(CTX_wm_window(C), WM_CURSOR_PAINT_BRUSH);
  freehand_status(C, fd);
  WM_event_add_modal_handler(C, op);
  if (RNA_boolean_get(op->ptr, "from_tool") && event->type == LEFTMOUSE &&
      event->val == KM_PRESS)
  {
    /* Started by a click with the tool: that click starts the stroke. */
    return freehand_modal(C, op, event);
  }
  return OPERATOR_RUNNING_MODAL;
}

static void freehand_cancel(bContext *C, wmOperator *op)
{
  freehand_exit(C, op);
}

static bool freehand_poll(bContext *C)
{
  if (CTX_data_mode_enum(C) != CTX_MODE_OBJECT) {
    CTX_wm_operator_poll_msg_set(C, "Only available in Object Mode");
    return false;
  }
  return true;
}

void CURVE_OT_bezier_line_freehand(wmOperatorType *ot)
{
  ot->name = "Draw Curve";
  ot->idname = "CURVE_OT_bezier_line_freehand";
  ot->description = "Draw a freehand stroke, fitted to a smooth curve";
  ot->invoke = freehand_invoke;
  ot->modal = freehand_modal;
  ot->exec = freehand_exec;
  ot->cancel = freehand_cancel;
  ot->poll = freehand_poll;
  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_BLOCKING;

  PropertyRNA *prop;
  prop = RNA_def_float(ot->srna,
                       "tolerance",
                       6.0f,
                       0.5f,
                       FLT_MAX,
                       "Tolerance",
                       "How far the fitted curve may stray from your stroke. Larger values give "
                       "fewer, smoother control points",
                       0.5f,
                       60.0f);
  RNA_def_property_subtype(prop, PROP_PIXEL);
  prop = RNA_def_int(ot->srna,
                     "spacing",
                     3,
                     1,
                     40,
                     "Sample Spacing",
                     "Minimum distance between recorded stroke samples",
                     1,
                     40);
  RNA_def_property_subtype(prop, PROP_PIXEL);
  RNA_def_int(ot->srna,
              "smoothing",
              2,
              0,
              10,
              "Smoothing",
              "Moving-average passes over the raw stroke before fitting",
              0,
              10);
  RNA_def_float(ot->srna,
                "corner_angle",
                60.0f,
                0.0f,
                180.0f,
                "Corner Angle",
                "Turns sharper than this stay as corners instead of being smoothed through. Set "
                "to 0 to smooth everything",
                0.0f,
                180.0f);
  RNA_def_boolean(ot->srna,
                  "auto_close",
                  true,
                  "Auto Close",
                  "Close the curve when the stroke ends near where it began");
  prop = RNA_def_boolean(ot->srna,
                         "from_tool",
                         false,
                         "From Tool",
                         "Started by a click with the tool: the click starts the drawing");
  RNA_def_property_flag(prop, PROP_HIDDEN | PROP_SKIP_SAVE);
}

/** \} */

}  // namespace blender
