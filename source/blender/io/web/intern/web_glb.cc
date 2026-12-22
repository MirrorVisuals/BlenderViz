/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 */

#include <algorithm>
#include <cmath>
#include <cstring>
#include <sstream>
#include <string_view>

#include "meshoptimizer.h"

#include "BLI_array.hh"

#include "web_glb.hh"

namespace blender::io::web {

static void pad_to_4(Vector<uint8_t> &data, const uint8_t fill)
{
  while (data.size() % 4 != 0) {
    data.append(fill);
  }
}

int GlbBuilder::add_buffer_view(const Span<uint8_t> data,
                                const GltfTarget target,
                                const int byte_stride)
{
  pad_to_4(bin_, 0);
  const int64_t offset = bin_.size();
  bin_.extend(data);

  std::shared_ptr<DictionaryValue> view = buffer_views->append_dict();
  view->append_int("buffer", 0);
  view->append_int("byteOffset", offset);
  view->append_int("byteLength", data.size());
  if (byte_stride > 0) {
    view->append_int("byteStride", byte_stride);
  }
  if (target != GltfTarget::None) {
    view->append_int("target", int(target));
  }
  return int(buffer_views->elements().size()) - 1;
}

int GlbBuilder::add_packed_view(const Span<uint8_t> data,
                                const int count,
                                const GltfTarget target,
                                const GltfPacking packing,
                                const float step)
{
  const int stride = count > 0 ? int(data.size() / count) : 0;
  Vector<uint8_t> packed;
  size_t size = 0;
  int final_stride = stride;
  const char *mode = "ATTRIBUTES";
  const char *filter = nullptr;

  if (packing == GltfPacking::Triangles) {
    if (count == 0 || count % 3 != 0 || !ELEM(stride, 2, 4)) {
      return -1;
    }
    mode = "TRIANGLES";
    Array<uint> indices(count);
    uint max = 0;
    for (const int i : IndexRange(count)) {
      indices[i] = stride == 2 ? reinterpret_cast<const uint16_t *>(data.data())[i] :
                                 reinterpret_cast<const uint32_t *>(data.data())[i];
      max = std::max(max, indices[i]);
    }
    packed.resize(int64_t(meshopt_encodeIndexBufferBound(count, size_t(max) + 1)));
    size = meshopt_encodeIndexBuffer(packed.data(), packed.size(), indices.data(), count);
  }
  else if (packing == GltfPacking::Normals) {
    if (count == 0 || stride != 16) {
      return -1;
    }
    filter = "OCTAHEDRAL";
    final_stride = 4;
    Array<uint8_t> filtered(int64_t(count) * 4);
    meshopt_encodeFilterOct(
        filtered.data(), count, 4, 8, reinterpret_cast<const float *>(data.data()));
    packed.resize(int64_t(meshopt_encodeVertexBufferBound(count, 4)));
    size = meshopt_encodeVertexBufferLevel(
        packed.data(), packed.size(), filtered.data(), count, 4, 2, 0);
  }
  else {
    const Span<float> values(reinterpret_cast<const float *>(data.data()), data.size() / 4);
    float max = 0.0f;
    for (const float v : values) {
      if (!std::isfinite(v)) {
        return -1;
      }
      max = std::max(max, std::abs(v));
    }
    if (count == 0 || stride % 4 != 0 || step <= 0.0f) {
      return -1;
    }
    /* Whole numbers of a shared exponent. */
    int exponent;
    std::frexp(max, &exponent);
    const int bits = std::clamp(exponent + 1 - int(std::floor(std::log2(step))), 2, 24);
    filter = "EXPONENTIAL";
    Array<uint8_t> filtered(data.size());
    meshopt_encodeFilterExp(
        filtered.data(), count, stride, bits, values.data(), meshopt_EncodeExpSharedComponent);
    packed.resize(int64_t(meshopt_encodeVertexBufferBound(count, stride)));
    size = meshopt_encodeVertexBufferLevel(
        packed.data(), packed.size(), filtered.data(), count, stride, 2, 0);
  }
  if (size == 0) {
    return -1;
  }

  pad_to_4(bin_, 0);
  const int64_t offset = bin_.size();
  bin_.extend(packed.as_span().take_front(int64_t(size)));

  unpacked_size_ = (unpacked_size_ + 3) & ~int64_t(3);
  const int64_t unpacked = int64_t(count) * final_stride;
  std::shared_ptr<DictionaryValue> view = buffer_views->append_dict();
  view->append_int("buffer", 1);
  view->append_int("byteOffset", unpacked_size_);
  view->append_int("byteLength", unpacked);
  if (packing != GltfPacking::Triangles) {
    view->append_int("byteStride", final_stride);
  }
  if (target != GltfTarget::None) {
    view->append_int("target", int(target));
  }
  std::shared_ptr<DictionaryValue> extension =
      view->append_dict("extensions")->append_dict("EXT_meshopt_compression");
  extension->append_int("buffer", 0);
  extension->append_int("byteOffset", offset);
  extension->append_int("byteLength", int64_t(size));
  extension->append_int("byteStride", final_stride);
  extension->append_int("count", count);
  extension->append_str("mode", mode);
  if (filter) {
    extension->append_str("filter", filter);
  }
  unpacked_size_ += unpacked;
  return int(buffer_views->elements().size()) - 1;
}

int GlbBuilder::add_accessor(const Span<uint8_t> data,
                             const GltfComponent component,
                             const int count,
                             const char *type,
                             const GltfTarget target,
                             const Span<float> min,
                             const Span<float> max,
                             const bool normalized,
                             const int byte_stride,
                             const GltfPacking packing,
                             const float step)
{
  int view = -1;
  if (compress && packing != GltfPacking::None) {
    view = this->add_packed_view(data, count, target, packing, step);
  }
  if (view == -1) {
    if (packing == GltfPacking::Normals) {
      /* Four normalized bytes, here without the packing. */
      const Span<float> values(reinterpret_cast<const float *>(data.data()), data.size() / 4);
      Array<int8_t> bytes(values.size());
      for (const int64_t i : values.index_range()) {
        bytes[i] = int8_t(std::lround(std::clamp(values[i], -1.0f, 1.0f) * 127.0f));
      }
      view = this->add_buffer_view(
          Span<uint8_t>(reinterpret_cast<const uint8_t *>(bytes.data()), bytes.size()), target, 4);
    }
    else {
      view = this->add_buffer_view(data, target, byte_stride);
    }
  }
  std::shared_ptr<DictionaryValue> accessor = accessors->append_dict();
  accessor->append_int("bufferView", view);
  accessor->append_int("componentType", int(component));
  accessor->append_int("count", count);
  accessor->append_str("type", type);
  if (normalized) {
    accessor->append_bool("normalized", true);
  }
  if (!min.is_empty()) {
    append_floats(*accessor, "min", min);
    append_floats(*accessor, "max", max);
  }
  return int(accessors->elements().size()) - 1;
}

int GlbBuilder::add_texture(const Span<uint8_t> data,
                            const char *mime_type,
                            const std::string &name)
{
  if (samplers->elements().is_empty()) {
    std::shared_ptr<DictionaryValue> sampler = samplers->append_dict();
    sampler->append_int("magFilter", 9729);  /* LINEAR */
    sampler->append_int("minFilter", 9987);  /* LINEAR_MIPMAP_LINEAR */
    sampler->append_int("wrapS", 10497);     /* REPEAT */
    sampler->append_int("wrapT", 10497);
  }
  /* Key on the size and a hash of the bytes. */
  const std::string key = std::to_string(data.size()) + ":" +
                          std::to_string(std::hash<std::string_view>{}(std::string_view(
                              reinterpret_cast<const char *>(data.data()), data.size())));
  if (const int *existing = texture_by_content_.lookup_ptr(key)) {
    return *existing;
  }
  const int view = this->add_buffer_view(data, GltfTarget::None);
  std::shared_ptr<DictionaryValue> image = images->append_dict();
  image->append_str("name", name);
  image->append_int("bufferView", view);
  image->append_str("mimeType", mime_type);

  std::shared_ptr<DictionaryValue> texture = textures->append_dict();
  texture->append_int("sampler", 0);
  const int source = int(images->elements().size()) - 1;
  if (StringRef(mime_type) == "image/webp") {
    texture->append_dict("extensions")->append_dict("EXT_texture_webp")->append_int("source", source);
    extensions_used_.add("EXT_texture_webp");
  }
  else {
    texture->append_int("source", source);
  }
  const int index = int(textures->elements().size()) - 1;
  texture_by_content_.add(key, index);
  return index;
}

void GlbBuilder::use_extension(const std::string &name)
{
  extensions_used_.add(name);
}

Vector<uint8_t> GlbBuilder::finish()
{
  std::shared_ptr<DictionaryValue> asset = root->append_dict("asset");
  asset->append_str("version", "2.0");
  asset->append_str("generator", "Web Export");

  root->append_int("scene", 0);
  std::shared_ptr<DictionaryValue> scene = root->append_array("scenes")->append_dict();
  std::shared_ptr<ArrayValue> scene_nodes = scene->append_array("nodes");
  for (const int i : nodes->elements().index_range()) {
    scene_nodes->append_int(i);
  }

  auto append_if_used = [&](const char *key, const std::shared_ptr<ArrayValue> &array) {
    if (!array->elements().is_empty()) {
      root->append(key, array);
    }
  };
  append_if_used("nodes", nodes);
  append_if_used("meshes", meshes);
  append_if_used("materials", materials);
  append_if_used("textures", textures);
  append_if_used("images", images);
  append_if_used("samplers", samplers);
  append_if_used("cameras", cameras);
  append_if_used("animations", animations);
  append_if_used("accessors", accessors);
  append_if_used("bufferViews", buffer_views);

  if (!lights->elements().is_empty()) {
    root->append_dict("extensions")->append_dict("KHR_lights_punctual")->append("lights", lights);
    extensions_used_.add("KHR_lights_punctual");
  }
  if (unpacked_size_ > 0) {
    extensions_used_.add("EXT_meshopt_compression");
  }
  if (!extensions_used_.is_empty()) {
    std::shared_ptr<ArrayValue> used = root->append_array("extensionsUsed");
    for (const std::string &name : extensions_used_) {
      used->append_str(name);
    }
  }
  {
    /* Byte normals and packed meshes can't be read without these. */
    std::shared_ptr<ArrayValue> required;
    for (const char *name : {"KHR_mesh_quantization", "EXT_meshopt_compression", "EXT_texture_webp"}) {
      if (extensions_used_.contains(name)) {
        if (!required) {
          required = root->append_array("extensionsRequired");
        }
        required->append_str(name);
      }
    }
  }

  pad_to_4(bin_, 0);
  if (!bin_.is_empty()) {
    std::shared_ptr<ArrayValue> buffers = root->append_array("buffers");
    buffers->append_dict()->append_int("byteLength", bin_.size());
    if (unpacked_size_ > 0) {
      /* Never loaded, only there for the packed views to refer to. */
      std::shared_ptr<DictionaryValue> unpacked = buffers->append_dict();
      unpacked->append_int("byteLength", unpacked_size_);
      unpacked->append_dict("extensions")
          ->append_dict("EXT_meshopt_compression")
          ->append_bool("fallback", true);
    }
  }

  std::stringstream json_stream;
  serialize::JsonFormatter formatter;
  formatter.serialize(json_stream, *root);
  const std::string json_str = json_stream.str();
  Vector<uint8_t> json(Span<uint8_t>(reinterpret_cast<const uint8_t *>(json_str.data()),
                                     json_str.size()));
  pad_to_4(json, ' ');

  Vector<uint8_t> out;
  auto append_u32 = [&](const uint32_t value) {
    uint8_t buf[4];
    memcpy(buf, &value, 4); /* GLB is little-endian, like every platform Blender runs on. */
    out.extend(Span<uint8_t>(buf, 4));
  };
  const uint32_t total = 12 + 8 + uint32_t(json.size()) +
                         (bin_.is_empty() ? 0 : 8 + uint32_t(bin_.size()));
  append_u32(0x46546C67); /* "glTF" */
  append_u32(2);
  append_u32(total);
  append_u32(uint32_t(json.size()));
  append_u32(0x4E4F534A); /* "JSON" */
  out.extend(json);
  if (!bin_.is_empty()) {
    append_u32(uint32_t(bin_.size()));
    append_u32(0x004E4942); /* "BIN" */
    out.extend(bin_);
  }
  return out;
}

std::string base64_encode(const Span<uint8_t> data)
{
  static const char table[] =
      "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
  std::string out;
  out.reserve(((data.size() + 2) / 3) * 4);
  int64_t i = 0;
  for (; i + 2 < data.size(); i += 3) {
    const uint32_t v = (uint32_t(data[i]) << 16) | (uint32_t(data[i + 1]) << 8) | data[i + 2];
    out += table[(v >> 18) & 63];
    out += table[(v >> 12) & 63];
    out += table[(v >> 6) & 63];
    out += table[v & 63];
  }
  if (i < data.size()) {
    uint32_t v = uint32_t(data[i]) << 16;
    if (i + 1 < data.size()) {
      v |= uint32_t(data[i + 1]) << 8;
    }
    out += table[(v >> 18) & 63];
    out += table[(v >> 12) & 63];
    out += (i + 1 < data.size()) ? table[(v >> 6) & 63] : '=';
    out += '=';
  }
  return out;
}

void append_floats(DictionaryValue &dict, const char *key, const Span<float> values)
{
  std::shared_ptr<ArrayValue> array = dict.append_array(key);
  for (const float v : values) {
    array->append_double(std::isfinite(v) ? double(v) : 0.0);
  }
}

}  // namespace blender::io::web
