/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup shdnodes
 *
 * BlenderViz: the night sky and the clouds of the Sky Texture for the GPU engines (EEVEE). The
 * numbers are worked out as Cycles does in `SkyTextureNode` (`intern/cycles/scene`), the shaders
 * are `gpu_shader_material_tex_sky_*.bsl.hh`.
 */

#pragma once

#include "GPU_material.hh"

namespace blender {

struct bNode;
struct NodeTexSky;

namespace nodes {

/** Rows of the matrix from XYZ to the working color space. */
struct SkyXYZToRGB {
  float r[3], g[3], b[3];
};

/** Whether the sky has anything more than the clear sky and the sun. */
bool tex_sky_has_extras(const NodeTexSky &sky);

/** Link the whole sky: clear sky, sun, night sky and clouds. */
bool tex_sky_gpu_link_extras(GPUMaterial *mat,
                             const bNode &node,
                             float sun_elevation,
                             float sun_rotation,
                             const SkyXYZToRGB &to_rgb,
                             GPUNodeStack *in,
                             GPUNodeStack *out);

}  // namespace nodes
}  // namespace blender
