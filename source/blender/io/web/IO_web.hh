/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 *
 * Export the scene as a real-time web page: a glTF 2.0 binary scene plus a WebGPU viewer page
 * (with a WebGL 2 fallback), orbit and walk controls and an on-screen toolbar.
 */

#pragma once

#include "BLI_path_utils.hh"

#include "DEG_depsgraph.hh"

namespace blender {

struct bContext;
struct ReportList;

enum class eWebControls : int {
  Orbit = 0,
  Walk = 1,
  Fly = 2,
};

struct WebExportParams {
  /** Full path of the `.html` page to write. The scene files are written next to it. */
  char filepath[FILE_MAX] = "";
  bool export_selected_objects = false;
  /** Put the scene and the world image inside the page, so it opens straight from disk. */
  bool single_file = true;
  bool use_shadows = true;
  /** Screen-space ambient occlusion in the viewer. */
  bool use_ambient_occlusion = true;
  /** Sample object movement over the scene's frame range and play it in the viewer. */
  bool export_animation = true;
  /** Longest side of exported textures in pixels, 0 for no limit. */
  int max_texture_size = 2048;
  /** Pixels per metre in the scene textures may be scaled down to, 0 to keep their size. */
  float texture_density = 1500.0f;
  /** Draw scattered copies with GPU instancing. */
  bool use_instancing = true;
  /** Render the world with Cycles into the page's environment image. */
  bool render_world = true;
  /** Meshes with more triangles than this are simplified; 0 keeps every mesh as it is. */
  int max_triangles = 100000;
  /** Leave out triangles that change surfaces by less than this (metres), 0 to keep them all. */
  float simplify_deviation = 0.0005f;
  /** Pack meshes for a smaller download. */
  bool compress = true;
  /**
   * Bake the light on large still surfaces (walls, floors, ceilings) with Cycles into one atlas,
   * so the page shows the render's lighting there. Off: everything is lit in real time.
   */
  bool bake_lighting = false;
  /** Side of the square lightmap atlas in texels. */
  int lightmap_size = 2048;
  int lightmap_samples = 256;
  /** Surfaces smaller than this (square metres) stay lit in real time. */
  float lightmap_min_area = 0.5f;
  eWebControls controls = eWebControls::Orbit;
  bool open_in_browser = true;
  eEvaluationMode evaluation_mode = DAG_EVAL_VIEWPORT;

  ReportList *reports = nullptr;
};

/** \return True when the page was written. */
bool WEB_export(bContext *C, const WebExportParams *params);

}  // namespace blender
