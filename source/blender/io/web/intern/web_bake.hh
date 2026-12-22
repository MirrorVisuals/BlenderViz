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
struct Light;
struct Material;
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
 * \param uv_source: the coordinates the mesh is exported with, see #material_uv_source. Images on
 * others (dirt laid over a whole floor of planks) only give their average colour.
 */
BakedInputs bake_inputs(Span<const bNodeSocket *> sockets,
                        int max_size,
                        Span<const bNode *> group_path = {},
                        const AttributeValues *attributes = nullptr,
                        StringRef uv_source = {});

/**
 * The colour feeding `socket` at points of an object, when it depends on where on the object it is
 * (a colour ramp up the height of a glass, say) and on no image. Empty otherwise.
 * \param positions: in the object's own space.
 */
Array<float3> bake_position_colors(const bNodeSocket *socket,
                                   Span<const bNode *> group_path,
                                   Span<float3> positions);

/** The node output a socket gets its value from, followed out of node groups. Null: unlinked. */
const bNodeSocket *resolve_group_input(const bNodeSocket *socket, Span<const bNode *> group_path);

/** Whether a socket has this name, under the one it had before 5.3 (Fac, Bright) as well. */
bool is_socket_named(const bNodeSocket &socket, StringRef name);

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

/** What a lamp's shader nodes make of its power and colour, for the room it lights. */
struct LampShader {
  /** Times the lamp's own power and colour; zero when it lights nothing (a portal, no power). */
  float3 factor = float3(1.0f);
  /**
   * A light profile that points one way makes a bulb a spotlight, along the lamp's own -Z: half
   * angles where it is full and where it ends. Zero: the same all around.
   */
  float inner_angle = 0.0f, outer_angle = 0.0f;
};
LampShader lamp_shader(const Light &light);

/** What the shaders mixed into one surface add up to, seen from about 45 degrees. */
struct SurfaceMix {
  /** More than one shader; nothing else is filled in otherwise. */
  bool is_mix = false;
  /** The light it gives off. Parts masked by an image are left out. */
  float3 emission = float3(0.0f);
  /** The part that glows instead of reflecting. */
  float emission_share = 0.0f;
  /** The colour light from behind shines through in, and the part of the surface that does so. */
  float3 translucent = float3(0.0f);
  float translucent_share = 0.0f;
  /** The colour of the part that reflects light. */
  float3 base = float3(0.0f);
  /** How much of it is a hole. */
  float transparent_share = 0.0f;
};
SurfaceMix surface_mix(const Material *ma);

/** Glossy and Metallic: shaders that only mirror. */
bool is_metal_bsdf(const bNode &node);

/** The UV transform of an Image Texture node, from the Mapping nodes on its Vector input. */
UvTransform image_node_uv_transform(const bNode &image_node);

/** The first Image Texture node feeding `socket`, searching upstream through any nodes. */
const bNode *find_upstream_image_node(const bNodeSocket *socket);

}  // namespace blender::io::web
