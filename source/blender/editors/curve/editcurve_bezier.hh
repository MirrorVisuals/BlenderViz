/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edcurve
 *
 * BlenderViz Bezier Line: what the drawing tools (`editcurve_bezier_line.cc`,
 * `editcurve_bezier_shapes.cc`) and the edit tools (`editcurve_bezier_tools.cc`) share.
 */

#pragma once

#include <array>
#include <optional>
#include <string>

#include "BLI_math_vector_types.hh"
#include "BLI_span.hh"
#include "BLI_vector.hh"

#include "DNA_curve_types.h"

struct ARegion;
struct bContext;
struct Object;
struct ReportList;

namespace blender {

/** One bezier point, as plain values. */
struct Knot {
  float3 co, hl, hr;
  char hlt = HD_FREE, hrt = HD_FREE;
  bool sel = false;
  float radius = 1.0f, tilt = 0.0f, weight = 1.0f;
};

using Cubic = std::array<float3, 4>;

struct SplineKnots {
  Vector<Knot> knots;
  bool cyclic = false;
};

/** Segment `i` goes from knot `i` to knot `j`. */
struct Segment {
  int i, j;
  Cubic p;
};

struct FilletInfo {
  int selected = 0, endpoints = 0, straight = 0, tiny = 0, filleted = 0, clamped = 0;
  bool zero_amount = false;

  void add(const FilletInfo &o);
};

float3 cubic_at(const Cubic &p, float t);
/** The control points of every segment; vector handles resolved the way Blender computes them. */
Vector<Segment> knot_segments(Span<Knot> knots, bool cyclic);
void tessellate_knots(Span<Knot> knots,
                      bool cyclic,
                      int resolution,
                      Vector<Vector<float3>> &r_lines);
/** Round (or cut) every selected corner. Returns false when nothing changed. */
bool fillet_knots(const SplineKnots &in,
                  float amount,
                  bool chamfer,
                  bool use_radius,
                  SplineKnots &r_out,
                  FilletInfo &r_info,
                  int samples = 64);

/** A finished spline, in world space, to become a curve object with the Bezier Line settings. */
struct BezierLineSpline {
  SplineKnots knots;
  /** The object it was drawn on (its origin, axes and parent, as the settings say). */
  Object *anchor = nullptr;
  std::string name = "BezierLine";
  /** Shapes sit on their own centre, whatever the Origin setting says. */
  std::optional<float3> origin;
  /** The surface normal drawn on, for Align: Surface Normal. */
  std::optional<float3> normal;
};

/** Make (or, with "Add to Active Curve", extend) a curve object. Returns the object. */
Object *bezier_line_make_object(bContext *C, const BezierLineSpline &spline, ReportList *reports);

/** The Bezier Line settings (Scene.bezier_line_settings), with their defaults when missing. */
struct BezierLineSettings {
  std::string origin_mode = "SURFACE";
  std::string align_mode = "OBJECT";
  std::string fallback_plane = "GROUND";
  float surface_offset = 0.0f;
  bool parent_to_surface = false;
  bool attach_to_active = false;
  bool continuous = false;
  int curve_resolution = 12;
  /* Shapes. */
  int ngon_sides = 6;
  bool ngon_inscribed = true;
  float shape_corner_radius = 0.0f;
  std::string arc_method = "ENDS";
  bool arc_pie = false;
  bool rect_from_center = false;
};

BezierLineSettings bezier_line_settings_get(bContext *C);
/** Store a value back into Scene.bezier_line_settings (shapes remember what was last used). */
void bezier_line_settings_set_int(bContext *C, const char *name, int value);
void bezier_line_settings_set_bool(bContext *C, const char *name, bool value);
void bezier_line_settings_set_float(bContext *C, const char *name, float value);
void bezier_line_settings_set_enum(bContext *C, const char *name, const char *identifier);

/** The object under the mouse (original, not evaluated) and its surface normal there. */
bool bezier_line_surface_at(bContext *C,
                            ARegion *region,
                            const float2 &mval,
                            Object **r_object,
                            float3 *r_normal,
                            float3 *r_location = nullptr);

/** A point under the mouse: on the surface there (lifted by Surface Offset), else on the Empty
 * Space plane of the settings. */
float3 bezier_line_point_at(bContext *C,
                            ARegion *region,
                            const float2 &mval,
                            Object **r_object,
                            std::optional<float3> *r_normal);

}  // namespace blender
