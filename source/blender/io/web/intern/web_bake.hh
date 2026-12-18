/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 *
 * Bakes what feeds shader inputs (images through Mix, Hue/Saturation, Color Ramp, Invert, Math,
 * Gamma, curves, node groups and Mapping nodes) into textures a real-time material can use.
 * Everything is evaluated per texel in the texture space of the largest image involved; nodes
 * that depend on more than the UV (noise, geometry, light paths) count as a neutral middle grey.
 */

#pragma once

#include <string>

#include "BLI_array.hh"
#include "BLI_map.hh"
#include "BLI_vector_set.hh"
#include "BLI_math_matrix_types.hh"
#include "BLI_math_vector_types.hh"
#include "BLI_span.hh"
#include "BLI_vector.hh"

struct Image;
struct bNode;
struct bNodeSocket;

namespace blender::io::web {

/** `tex = matrix * uv + offset`, from mesh UVs (Blender convention, V up) to texture space. */
struct UvTransform {
  float2x2 matrix = float2x2::identity();
  float2 offset = float2(0.0f);

  float2 apply(const float2 uv) const
  {
    return matrix * uv + offset;
  }
  bool is_identity() const;
  UvTransform inverted() const;
};

/** A baked value: one constant, or one value per texel. Scalars sit in `x`. */
struct BakedField {
  float4 constant = float4(0.0f);
  Array<float4> pixels;
  /** Only when tracing: which images feed this value. */
  uint64_t sources = 0;

  bool is_constant() const
  {
    return pixels.is_empty();
  }
};

struct BakedInputs {
  /** Texture size; zero when every value came out constant. */
  int2 size = int2(0);
  /** Mesh UV to baked texture space. */
  UvTransform uv_transform;
  /** One per socket given, in order. */
  Vector<BakedField> values;
};

/**
 * Values of geometry attributes read by Attribute nodes, for one part of a mesh (one plank of a
 * floor, say). Scalars sit in all three of xyz. Attributes not given count as neutral grey.
 */
using AttributeValues = Map<std::string, float4>;

/**
 * Evaluate the values feeding `sockets` (inputs of one node of a material tree) on one shared
 * texel grid, at most `max_size` texels on the long side (0: the largest image's own size).
 */
BakedInputs bake_inputs(Span<const bNodeSocket *> sockets,
                        int max_size,
                        Span<const bNode *> group_path = {},
                        const AttributeValues *attributes = nullptr);

struct TracedInputs {
  /** Equal for attribute values that give the same result (the same image picked, say). */
  uint64_t key = 0;
  /** Per socket: the first Image Texture node feeding it, or null. */
  Vector<const bNode *> images;
};

/** Which images reach `sockets`, and how, for these attribute values; no texels evaluated. */
TracedInputs trace_inputs(Span<const bNodeSocket *> sockets,
                          Span<const bNode *> group_path,
                          const AttributeValues &attributes);

/**
 * Geometry attributes the tree's Attribute nodes read (into node groups too), except `skip`.
 */
void material_attribute_names(const bNodeTree &tree,
                              StringRef skip,
                              VectorSet<std::string> &r_names);

/**
 * The texture coordinates most of the tree's images use, when that isn't the mesh's active UV
 * map: the attribute or UV map named on their Vector input (through Mapping nodes). Empty when
 * they use the active UV map.
 */
std::string material_uv_source(const bNodeTree &tree);

/**
 * The BSDF a material's surface comes from: the Principled BSDF (or else a Diffuse, Glass or
 * Emission shader) found first behind `surface`, looking through Mix and Add Shader nodes and into
 * node groups. `r_group_path` gets the group nodes entered on the way.
 */
const bNode *find_surface_bsdf(const bNodeSocket *surface, Vector<const bNode *> &r_group_path);

/** The UV transform of an Image Texture node, from the Mapping nodes on its Vector input. */
UvTransform image_node_uv_transform(const bNode &image_node);

/** The first Image Texture node feeding `socket`, searching upstream through any nodes. */
const bNode *find_upstream_image_node(const bNodeSocket *socket);

}  // namespace blender::io::web
