/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 */

#include <cmath>
#include <cstring>
#include <sstream>
#include <string_view>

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

int GlbBuilder::add_accessor(const Span<uint8_t> data,
                             const GltfComponent component,
                             const int count,
                             const char *type,
                             const GltfTarget target,
                             const Span<float> min,
                             const Span<float> max,
                             const bool normalized,
                             const int byte_stride)
{
  const int view = this->add_buffer_view(data, target, byte_stride);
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
  texture->append_int("source", int(images->elements().size()) - 1);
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
  if (!extensions_used_.is_empty()) {
    std::shared_ptr<ArrayValue> used = root->append_array("extensionsUsed");
    for (const std::string &name : extensions_used_) {
      used->append_str(name);
    }
  }
  if (extensions_used_.contains("KHR_mesh_quantization")) {
    /* Byte normals can't be read without it. */
    root->append_array("extensionsRequired")->append_str("KHR_mesh_quantization");
  }

  pad_to_4(bin_, 0);
  if (!bin_.is_empty()) {
    std::shared_ptr<DictionaryValue> buffer = root->append_array("buffers")->append_dict();
    buffer->append_int("byteLength", bin_.size());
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
