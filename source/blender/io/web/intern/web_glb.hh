/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 *
 * A small glTF 2.0 binary (GLB) builder: the JSON is held in #io::serialize values and every
 * buffer goes into the single binary chunk.
 */

#pragma once

#include <memory>
#include <string>

#include "BLI_map.hh"
#include "BLI_serialize.hh"
#include "BLI_set.hh"
#include "BLI_span.hh"
#include "BLI_vector.hh"

namespace blender::io::web {

using serialize::ArrayValue;
using serialize::DictionaryValue;

/** glTF accessor component types. */
enum class GltfComponent : int {
  Byte = 5120,
  UnsignedShort = 5123,
  UnsignedInt = 5125,
  Float = 5126,
};

/** glTF buffer view targets. */
enum class GltfTarget : int {
  None = 0,
  ArrayBuffer = 34962,
  ElementArrayBuffer = 34963,
};

/** How the data of an accessor is packed when compressing. */
enum class GltfPacking : int8_t {
  /** As it is. */
  None,
  /** Triangle indices. */
  Triangles,
  /** Floats, rounded to a step (#GlbBuilder::add_accessor). */
  Floats,
  /** Unit vectors in four normalized bytes, given as four floats each. */
  Normals,
};

class GlbBuilder {
  Vector<uint8_t> bin_;
  /** Where packed buffer views would be if they weren't packed. */
  int64_t unpacked_size_ = 0;
  Set<std::string> extensions_used_;
  /** Identical image bytes share one texture (the same file loaded under several names). */
  Map<std::string, int> texture_by_content_;

 public:
  std::shared_ptr<DictionaryValue> root = std::make_shared<DictionaryValue>();
  std::shared_ptr<ArrayValue> nodes = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> meshes = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> materials = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> textures = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> images = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> samplers = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> cameras = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> lights = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> animations = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> accessors = std::make_shared<ArrayValue>();
  std::shared_ptr<ArrayValue> buffer_views = std::make_shared<ArrayValue>();

  /** Pack meshes (EXT_meshopt_compression). */
  bool compress = false;

  /** Add raw bytes to the binary chunk. \return The buffer view index. */
  int add_buffer_view(Span<uint8_t> data, GltfTarget target, int byte_stride = 0);

  /**
   * Add an accessor over a new buffer view.
   * \param type: "SCALAR", "VEC2", "VEC3" ...
   * \param min_max: optional bounds, written for positions as the specification requires.
   * \param packing: how to pack the data when compressing, `step` is what floats may be rounded to.
   */
  int add_accessor(Span<uint8_t> data,
                   GltfComponent component,
                   int count,
                   const char *type,
                   GltfTarget target,
                   Span<float> min = {},
                   Span<float> max = {},
                   bool normalized = false,
                   int byte_stride = 0,
                   GltfPacking packing = GltfPacking::None,
                   float step = 0.0f);

  /** Add an image (PNG or JPEG bytes) and a texture using it. \return The texture index. */
  int add_texture(Span<uint8_t> data, const char *mime_type, const std::string &name);

  void use_extension(const std::string &name);

 private:
  /** \return The buffer view index, or -1 when the data can't be packed. */
  int add_packed_view(Span<uint8_t> data,
                      int count,
                      GltfTarget target,
                      GltfPacking packing,
                      float step);

 public:

  /** Encode the finished file. */
  Vector<uint8_t> finish();

  template<typename T> static Span<uint8_t> bytes(Span<T> values)
  {
    return Span<uint8_t>(reinterpret_cast<const uint8_t *>(values.data()), values.size_in_bytes());
  }
};

std::string base64_encode(Span<uint8_t> data);

/** Append a float array to a JSON dictionary. */
void append_floats(DictionaryValue &dict, const char *key, Span<float> values);

}  // namespace blender::io::web
