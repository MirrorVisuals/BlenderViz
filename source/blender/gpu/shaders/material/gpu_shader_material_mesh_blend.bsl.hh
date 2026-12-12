/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

#pragma once

#include "gpu_shader_material_interface.bsl.hh"
#include "gpu_shader_math_vector_safe.bsl.hh"

float mesh_blend_falloff_curve(float t, const float falloff_type)
{
  /* `t` is zero at the contact and one at the end of the transition.
   * Matches #SHD_MESH_BLEND_LINEAR..SHARP and the Cycles kernel. */
  float x = 1.0f - clamp(t, 0.0f, 1.0f);
  if (falloff_type == 0.0f) {
    return x;
  }
  if (falloff_type == 1.0f) {
    return x * x * (3.0f - 2.0f * x);
  }
  if (falloff_type == 2.0f) {
    return sqrt(max(0.0f, 1.0f - (1.0f - x) * (1.0f - x)));
  }
  return x * x;
}

[[node]]
void node_mesh_blend(float blend_distance,
                     float falloff,
                     float3 normal,
                     float3 position,
                     [[resource_table]] KernelGlobals &kg,
                     const ShadingData &sd,
                     const float sample_count,
                     const float falloff_type,
                     float &result_factor,
                     float &result_distance)
{
  blend_distance = max(blend_distance, 0.0f);
  falloff = clamp(falloff, 0.0f, 1.0f);

  float nearest = mesh_blend_eval(
      kg, sd, position, safe_normalize(normal), blend_distance, sample_count);
  result_distance = nearest;

  if (nearest >= blend_distance) {
    result_factor = 0.0f;
    return;
  }
  float transition = blend_distance * falloff;
  float inner = blend_distance - transition;
  if (nearest <= inner) {
    result_factor = 1.0f;
    return;
  }
  result_factor = mesh_blend_falloff_curve((nearest - inner) / transition, falloff_type);
}
