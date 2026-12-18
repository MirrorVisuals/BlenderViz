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

class GlbBuilder {
  Vector<uint8_t> bin_;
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

  /** Add raw bytes to the binary chunk. \return The buffer view index. */
  int add_buffer_view(Span<uint8_t> data, GltfTarget target, int byte_stride = 0);

  /**
   * Add an accessor over a new buffer view.
   * \param type: "SCALAR", "VEC2", "VEC3" ...
   * \param min_max: optional bounds, written for positions as the specification requires.
   */
  int add_accessor(Span<uint8_t> data,
                   GltfComponent component,
                   int count,
                   const char *type,
                   GltfTarget target,
                   Span<float> min = {},
                   Span<float> max = {},
                   bool normalized = false,
                   int byte_stride = 0);

  /** Add an image (PNG or JPEG bytes) and a texture using it. \return The texture index. */
  int add_texture(Span<uint8_t> data, const char *mime_type, const std::string &name);

  void use_extension(const std::string &name);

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
