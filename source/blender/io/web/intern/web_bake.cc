/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 */

#include <algorithm>
#include <cfloat>
#include <cmath>

#include "BKE_colorband.hh"
#include "BKE_colortools.hh"
#include "BKE_global.hh"
#include "BKE_image.hh"
#include "BKE_main.hh"
#include "BKE_material.hh"
#include "BKE_node.hh"
#include "BKE_node_legacy_types.hh"
#include "BKE_text.h"

#include "BLI_fileops.hh"
#include "BLI_function_ref.hh"
#include "BLI_hash.hh"
#include "BLI_listbase.hh"
#include "BLI_listbase_iterator.hh"
#include "BLI_math_color_c.hh"
#include "BLI_math_euler.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_vector.hh"
#include "BLI_path_utils.hh"
#include "BLI_string.hh"
#include "BLI_task.hh"

#include "DNA_color_types.h"
#include "DNA_customdata_types.h"
#include "DNA_image_types.h"
#include "DNA_light_types.h"
#include "DNA_material_types.h"
#include "DNA_node_types.h"
#include "DNA_text_types.h"

#include "IMB_colormanagement.hh"
#include "IMB_imbuf.hh"
#include "IMB_imbuf_types.hh"

#include "RNA_access.hh"

#include "web_bake.hh"

namespace blender::io::web {

bool UvTransform::is_identity() const
{
  return math::is_equal(matrix, float2x2::identity(), 1e-6f) &&
         math::is_zero(offset, 1e-6f);
}

UvTransform UvTransform::inverted() const
{
  UvTransform r;
  r.matrix = math::invert(matrix);
  r.offset = -(r.matrix * offset);
  return r;
}

/* -------------------------------------------------------------------- */
/** \name Graph helpers
 * \{ */

bool is_socket_named(const bNodeSocket &socket, const StringRef name)
{
  const StringRef own = socket.name;
  return own == name || (name == "Fac" && own == "Factor") ||
         (name == "Bright" && own == "Brightness");
}

static const bNodeSocket *socket_by_name(const ListBaseT<bNodeSocket> &sockets, const StringRef name)
{
  for (const bNodeSocket &socket : sockets) {
    if (is_socket_named(socket, name) && !(socket.flag & SOCK_UNAVAIL)) {
      return &socket;
    }
  }
  for (const bNodeSocket &socket : sockets) {
    if (is_socket_named(socket, name)) {
      return &socket;
    }
  }
  return nullptr;
}

static const bNodeSocket *socket_by_identifier(const ListBaseT<bNodeSocket> &sockets, const StringRef id)
{
  for (const bNodeSocket &socket : sockets) {
    if (id == socket.identifier) {
      return &socket;
    }
  }
  return nullptr;
}

static const bNodeSocket *input_at(const bNode &node, const int index)
{
  return static_cast<const bNodeSocket *>(BLI_findlink(&node.inputs, index));
}

static int output_index(const bNode &node, const bNodeSocket &socket)
{
  int i = 0;
  for (const bNodeSocket &out : node.outputs) {
    if (&out == &socket) {
      return i;
    }
    i++;
  }
  return 0;
}

/** The link feeding an input, through reroutes; null when unlinked or muted. */
static const bNodeLink *feeding_link(const bNodeSocket *socket)
{
  while (socket && socket->link && !(socket->link->flag & NODE_LINK_MUTED)) {
    const bNodeLink *link = socket->link;
    if (link->fromnode->type_legacy != NODE_REROUTE) {
      return link;
    }
    socket = static_cast<const bNodeSocket *>(link->fromnode->inputs.first());
  }
  return nullptr;
}

static const bNode *group_output_node(const bNodeTree &tree)
{
  const bNode *fallback = nullptr;
  for (const bNode &node : tree.nodes) {
    if (node.type_legacy == NODE_GROUP_OUTPUT) {
      if (node.flag & NODE_DO_OUTPUT) {
        return &node;
      }
      fallback = fallback ? fallback : &node;
    }
  }
  return fallback;
}

static float3 socket_vector_default(const bNodeSocket &socket)
{
  return float3(socket.default_value_typed<bNodeSocketValueVector>()->value);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name UV transforms
 * \{ */

static UvTransform mapping_transform(const bNode &mapping)
{
  UvTransform r;
  const bNodeSocket *loc_s = socket_by_name(mapping.inputs, "Location");
  const bNodeSocket *rot_s = socket_by_name(mapping.inputs, "Rotation");
  const bNodeSocket *scale_s = socket_by_name(mapping.inputs, "Scale");
  const float3 loc = loc_s && loc_s->type == SOCK_VECTOR ? socket_vector_default(*loc_s) :
                                                             float3(0.0f);
  const float3 rot = rot_s && rot_s->type == SOCK_VECTOR ? socket_vector_default(*rot_s) :
                                                             float3(0.0f);
  const float3 scale = scale_s && scale_s->type == SOCK_VECTOR ? socket_vector_default(*scale_s) :
                                                                   float3(1.0f);
  const float c = std::cos(rot.z), s = std::sin(rot.z);
  const float2x2 rotation(float2(c, s), float2(-s, c));
  const float2x2 scaling(float2(scale.x, 0.0f), float2(0.0f, scale.y));
  switch (mapping.custom1) {
    case NODE_MAPPING_TYPE_POINT:
      r.matrix = rotation * scaling;
      r.offset = loc.xy();
      break;
    case NODE_MAPPING_TYPE_TEXTURE: {
      /* The inverse of the point mapping. */
      UvTransform point;
      point.matrix = rotation * scaling;
      point.offset = loc.xy();
      if (std::abs(scale.x) > 1e-8f && std::abs(scale.y) > 1e-8f) {
        r = point.inverted();
      }
      break;
    }
    default:
      break;
  }
  return r;
}

/** Follow Mapping nodes on an Image Texture's Vector input; anything else counts as the UV. */
UvTransform image_node_uv_transform(const bNode &image_node)
{
  UvTransform total;
  const bNodeSocket *vector = socket_by_name(image_node.inputs, "Vector");
  for (int depth = 0; depth < 16; depth++) {
    const bNodeLink *link = feeding_link(vector);
    if (link == nullptr || link->fromnode->type_legacy != SH_NODE_MAPPING ||
        (link->fromnode->flag & NODE_MUTED))
    {
      break;
    }
    const UvTransform m = mapping_transform(*link->fromnode);
    /* `total` is applied after this mapping. */
    total.offset = total.matrix * m.offset + total.offset;
    total.matrix = total.matrix * m.matrix;
    vector = socket_by_name(link->fromnode->inputs, "Vector");
  }
  return total;
}

/** Which coordinates an Image Texture node uses, looking through Mapping nodes. */
struct ImageCoordinates {
  /** Attribute or UV map; empty for the active UV map. */
  std::string name;
  /** Not a UV map at all: Generated, Object, Window... */
  bool projected = false;
};

static ImageCoordinates image_node_coordinates(const bNode &image_node)
{
  ImageCoordinates r;
  const bNodeLink *link = feeding_link(socket_by_name(image_node.inputs, "Vector"));
  for (int hops = 0; link && hops < 16; hops++) {
    const bNode &from = *link->fromnode;
    if (from.type_legacy == SH_NODE_MAPPING) {
      link = feeding_link(socket_by_name(from.inputs, "Vector"));
      continue;
    }
    if (from.type_legacy == SH_NODE_ATTRIBUTE && from.storage) {
      const NodeShaderAttribute &data = *static_cast<const NodeShaderAttribute *>(from.storage);
      if (data.type == SHD_ATTRIBUTE_GEOMETRY) {
        r.name = data.name;
      }
    }
    else if (from.type_legacy == SH_NODE_UVMAP && from.storage) {
      r.name = static_cast<const NodeShaderUVMap *>(from.storage)->uv_map;
    }
    else if (from.type_legacy == SH_NODE_TEX_COORD) {
      r.projected = !STREQ(link->fromsock->name, "UV");
    }
    else if (from.type_legacy == SH_NODE_NEW_GEOMETRY) {
      r.projected = true;
    }
    break;
  }
  return r;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Image sampling
 * \{ */

class ImageSampler {
  Image *image_;
  ImBuf *ibuf_ = nullptr;
  void *lock_ = nullptr;
  bool is_data_ = false;
  float srgb_lut_[256];

 public:
  explicit ImageSampler(Image *image) : image_(image)
  {
    ImageUser iuser{};
    BKE_imageuser_default(&iuser);
    if (const ImageTile *tile = static_cast<const ImageTile *>(image->tiles.first())) {
      iuser.tile = tile->tile_number;
    }
    ibuf_ = BKE_image_acquire_ibuf(image, &iuser, &lock_);
    if (ibuf_ && !ibuf_->float_buffer.data && !ibuf_->byte_buffer.data) {
      BKE_image_release_ibuf(image_, ibuf_, lock_);
      ibuf_ = nullptr;
    }
    is_data_ = IMB_colormanagement_space_name_is_data(image->colorspace_settings.name);
    for (int i = 0; i < 256; i++) {
      srgb_lut_[i] = is_data_ ? i / 255.0f : srgb_to_linearrgb(i / 255.0f);
    }
  }
  ~ImageSampler()
  {
    if (ibuf_) {
      BKE_image_release_ibuf(image_, ibuf_, lock_);
    }
  }
  bool valid() const
  {
    return ibuf_ != nullptr;
  }
  int2 size() const
  {
    return ibuf_ ? int2(ibuf_->x, ibuf_->y) : int2(0);
  }

  float4 texel(int x, int y) const
  {
    const int w = ibuf_->x, h = ibuf_->y;
    x = ((x % w) + w) % w;
    y = ((y % h) + h) % h;
    const int64_t i = int64_t(y) * w + x;
    if (ibuf_->float_buffer.data) {
      const int ch = ibuf_->channels ? ibuf_->channels : 4;
      const float *p = ibuf_->float_buffer.data + i * ch;
      if (ch == 1) {
        return float4(p[0], p[0], p[0], 1.0f);
      }
      if (ch == 3) {
        return float4(p[0], p[1], p[2], 1.0f);
      }
      return float4(p[0], p[1], p[2], p[3]);
    }
    const uint8_t *p = ibuf_->byte_buffer.data + i * 4;
    return float4(srgb_lut_[p[0]], srgb_lut_[p[1]], srgb_lut_[p[2]], p[3] / 255.0f);
  }

  /** Bilinear, repeating. */
  float4 sample(const float2 uv) const
  {
    const float fx = uv.x * ibuf_->x - 0.5f, fy = uv.y * ibuf_->y - 0.5f;
    const float x0 = std::floor(fx), y0 = std::floor(fy);
    const float tx = fx - x0, ty = fy - y0;
    const int ix = int(x0), iy = int(y0);
    const float4 a = math::interpolate(texel(ix, iy), texel(ix + 1, iy), tx);
    const float4 b = math::interpolate(texel(ix, iy + 1), texel(ix + 1, iy + 1), tx);
    return math::interpolate(a, b, ty);
  }

  /** The average over a parallelogram around `uv`, for texels wider than the image's own. */
  float4 sample_area(const float2 uv, const float2x2 &extent, const int steps) const
  {
    if (steps <= 1) {
      return this->sample(uv);
    }
    float4 sum(0.0f);
    for (int y = 0; y < steps; y++) {
      for (int x = 0; x < steps; x++) {
        const float2 at((x + 0.5f) / steps - 0.5f, (y + 0.5f) / steps - 0.5f);
        sum += this->sample(uv + extent * at);
      }
    }
    return sum / float(steps * steps);
  }

  /** The whole image's average colour. */
  float4 average() const
  {
    const int step_x = std::max(ibuf_->x / 256, 1), step_y = std::max(ibuf_->y / 256, 1);
    float4 sum(0.0f);
    int64_t num = 0;
    for (int y = step_y / 2; y < ibuf_->y; y += step_y) {
      for (int x = step_x / 2; x < ibuf_->x; x += step_x) {
        sum += this->texel(x, y);
        num++;
      }
    }
    return num ? sum / float(num) : float4(0.5f, 0.5f, 0.5f, 1.0f);
  }
};

/** \} */

/* -------------------------------------------------------------------- */
/** \name Light profiles
 * \{ */

/** The brightness of a lamp by angle from its axis (0 down, pi up), the same all around it. */
struct LightProfile {
  Vector<float> angles;
  Vector<float> values;

  float at(const float angle) const
  {
    if (angles.is_empty() || angle < angles.first() || angle > angles.last()) {
      return 0.0f;
    }
    for (int64_t i = 1; i < angles.size(); i++) {
      if (angle <= angles[i]) {
        const float t = (angle - angles[i - 1]) / std::max(angles[i] - angles[i - 1], 1e-6f);
        return math::interpolate(values[i - 1], values[i], t);
      }
    }
    return values.last();
  }
};

/** Read an IES file, in the renderer's units. Empty when it can't be read. */
static LightProfile parse_light_profile(std::string text)
{
  std::replace(text.begin(), text.end(), ',', ' ');
  size_t start = text.find("\nTILT=");
  if (start == std::string::npos) {
    return {};
  }
  const bool tilt = text.compare(start, 13, "\nTILT=INCLUDE") == 0;
  start = text.find('\n', start + 1);
  if (start == std::string::npos) {
    return {};
  }
  const char *data = text.c_str() + start;
  bool failed = false;
  const auto next = [&]() {
    char *end;
    const double value = std::strtod(data, &end);
    failed |= end == data;
    data = end;
    return value;
  };
  if (tilt) {
    next();
    const int num = int(next());
    for (int i = 0; i < num * 2 && !failed; i++) {
      next();
    }
  }
  /* Lamps, lumens, multiplier, numbers of angles, type; unit, width, length, height, ballast twice,
   * watts. Candela to the watts lamps are set in: 4 pi / 177.83. */
  double head[13];
  for (double &value : head) {
    value = next();
  }
  const int v_num = int(head[3]), h_num = int(head[4]), type = int(head[5]);
  if (failed || v_num < 2 || h_num < 1 || v_num > 10000 || h_num > 10000) {
    return {};
  }
  const double factor = head[2] * head[10] * head[11] * 0.0706650768394;
  LightProfile profile;
  /* Types A and B count from the horizon. */
  for (int i = 0; i < v_num; i++) {
    profile.angles.append(float((next() + (type == 1 ? 0.0 : 90.0)) * M_PI / 180.0));
  }
  for (int i = 0; i < h_num; i++) {
    next();
  }
  profile.values.append_n_times(0.0f, v_num);
  for (int h = 0; h < h_num; h++) {
    for (int v = 0; v < v_num && !failed; v++) {
      profile.values[v] += float(next() * factor / h_num);
    }
  }
  return failed ? LightProfile() : profile;
}

static LightProfile read_light_profile(const bNode &node)
{
  const NodeShaderTexIES *data = static_cast<const NodeShaderTexIES *>(node.storage);
  std::string text;
  size_t size = 0;
  char *buffer = nullptr;
  if (data && data->mode == NODE_IES_EXTERNAL) {
    char path[FILE_MAX];
    STRNCPY(path, data->filepath);
    BLI_path_abs(path, BKE_main_blendfile_path_from_global());
    buffer = BLI_file_read_text_as_mem(path, 0, &size);
  }
  else if (node.id) {
    buffer = txt_to_buf(reinterpret_cast<Text *>(node.id), &size);
  }
  if (buffer) {
    text.assign(buffer, size);
    MEM_delete(buffer);
  }
  return parse_light_profile(std::move(text));
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Evaluation
 * \{ */

using Field = BakedField;

static float luminance(const float4 &c)
{
  return IMB_colormanagement_get_luminance(&c.x);
}

/** Surfaces are seen from all sides; this angle stands for the average. */
constexpr float seen_cosine = 0.7f;

static float seen_fresnel(const float ior)
{
  const float eta = std::max(ior, 1e-5f);
  const float c = seen_cosine;
  const float square = eta * eta - 1.0f + c * c;
  if (square <= 0.0f) {
    return 1.0f;
  }
  const float g = std::sqrt(square);
  const float a = (g - c) / (g + c), b = (c * (g + c) - 1.0f) / (c * (g - c) + 1.0f);
  return 0.5f * a * a * (1.0f + b * b);
}

class Evaluator {
 public:
  /** Collecting: only find the images, everything evaluates to constants. */
  bool collect = true;
  struct FoundImage {
    Image *image;
    UvTransform transform;
    int64_t pixels;
    int2 size;
    /** On other coordinates than the texture being baked. */
    bool elsewhere;
  };
  Vector<FoundImage> images;
  /** The coordinates the mesh is exported with (an attribute or UV map); empty: the active map. */
  std::string uv_source;
  /** Images on other coordinates can't line up with the texture: they give their average. */
  bool average_elsewhere = false;

  /* Grid, once collected. */
  int64_t count = 0;
  Array<float2> mesh_uv;
  /** What one texel of the grid covers in mesh UVs. */
  float2x2 mesh_uv_texel = float2x2::zero();

  /** The points in the object's own space, when evaluating on a mesh instead of a grid. */
  Span<float3> positions;
  bool used_positions = false;

  const AttributeValues *attributes = nullptr;
  /** Values carry which images (bits, by index into `traced`) feed them. */
  bool trace = false;
  Vector<const bNode *> traced;

  /** The nodes of a lamp, as the room it lights sees it. */
  bool lamp = false;
  LampShader profile_shape;

  /** The nodes of a surface as the camera sees it, from about 45 degrees. */
  bool seen = false;
  /** The colour of what #mix found to reflect light, times its share; the share in `w`. */
  float4 r_base = float4(0.0f);

 private:
  Vector<const bNode *> group_stack_;
  int depth_ = 0;

  static Field constant(const float4 v)
  {
    Field f;
    f.constant = v;
    return f;
  }

  template<typename Fn, typename... Fs> Field map(Fn fn, const Fs &...fs) const
  {
    const uint64_t sources = (fs.sources | ... | 0);
    if ((fs.is_constant() && ...)) {
      Field c = constant(fn(fs.constant...));
      c.sources = sources;
      return c;
    }
    Field r;
    r.sources = sources;
    r.pixels.reinitialize(count);
    threading::parallel_for(IndexRange(count), 8192, [&](const IndexRange range) {
      for (const int64_t i : range) {
        r.pixels[i] = fn((fs.is_constant() ? fs.constant : fs.pixels[i])...);
      }
    });
    return r;
  }

  static Field convert(Field f, const int from, const int to)
  {
    if (from == to) {
      return f;
    }
    auto conv = [&](const float4 v) -> float4 {
      const bool from_scalar = ELEM(from, SOCK_FLOAT, SOCK_INT, SOCK_BOOLEAN);
      const bool to_scalar = ELEM(to, SOCK_FLOAT, SOCK_INT, SOCK_BOOLEAN);
      if (from_scalar && !to_scalar) {
        return float4(v.x, v.x, v.x, 1.0f);
      }
      if (!from_scalar && to_scalar) {
        const float s = from == SOCK_RGBA ? luminance(v) : (v.x + v.y + v.z) / 3.0f;
        return float4(s, s, s, 1.0f);
      }
      return float4(v.x, v.y, v.z, 1.0f);
    };
    if (f.is_constant()) {
      f.constant = conv(f.constant);
      return f;
    }
    for (float4 &v : f.pixels) {
      v = conv(v);
    }
    return f;
  }

  static Field socket_default(const bNodeSocket &socket)
  {
    switch (socket.type) {
      case SOCK_FLOAT:
        return constant(float4(socket.default_value_typed<bNodeSocketValueFloat>()->value));
      case SOCK_INT:
        return constant(float4(float(socket.default_value_typed<bNodeSocketValueInt>()->value)));
      case SOCK_BOOLEAN:
        return constant(
            float4(socket.default_value_typed<bNodeSocketValueBoolean>()->value ? 1.0f : 0.0f));
      case SOCK_RGBA:
        return constant(float4(socket.default_value_typed<bNodeSocketValueRGBA>()->value));
      case SOCK_VECTOR:
        return constant(float4(socket_vector_default(socket), 1.0f));
      default:
        return constant(float4(0.0f));
    }
  }

 public:
  void set_group_path(const Span<const bNode *> path)
  {
    group_stack_ = Vector<const bNode *>(path);
  }

  Field input(const bNodeSocket *socket)
  {
    if (socket == nullptr) {
      return constant(float4(0.0f));
    }
    const bNodeLink *link = feeding_link(socket);
    if (link == nullptr) {
      return socket_default(*socket);
    }
    if (depth_ > 96) {
      return constant(float4(0.5f, 0.5f, 0.5f, 1.0f));
    }
    depth_++;
    Field f = this->output(*link->fromnode, *link->fromsock);
    depth_--;
    return convert(std::move(f), link->fromsock->type, socket->type);
  }

  Field input(const bNode &node, const StringRef name)
  {
    return this->input(socket_by_name(node.inputs, name));
  }

 private:
  /** Only when certain: a UV map named one way here and another there may be the same one. */
  bool is_elsewhere(const bNode &image_node) const
  {
    const ImageCoordinates coordinates = image_node_coordinates(image_node);
    return coordinates.projected || (!uv_source.empty() && !coordinates.name.empty() &&
                                     coordinates.name != uv_source);
  }

  Field image_output(const bNode &node, const bNodeSocket &socket)
  {
    Image *image = reinterpret_cast<Image *>(node.id);
    const bool alpha = STREQ(socket.name, "Alpha");
    if (image == nullptr) {
      return constant(alpha ? float4(1.0f) : float4(0.0f, 0.0f, 0.0f, 1.0f));
    }
    if (trace) {
      int64_t index = traced.first_index_of_try(&node);
      if (index == -1) {
        index = traced.append_and_get_index(&node);
      }
      Field f = constant(float4(0.5f, 0.5f, 0.5f, 1.0f));
      f.sources = uint64_t(1) << std::min<int64_t>(index, 63);
      return f;
    }
    const UvTransform transform = image_node_uv_transform(node);
    if (collect) {
      ImageSampler sampler(image);
      if (sampler.valid()) {
        const int2 size = sampler.size();
        images.append({image,
                       transform,
                       int64_t(size.x) * size.y,
                       size,
                       this->is_elsewhere(node)});
      }
      return constant(float4(0.5f, 0.5f, 0.5f, 1.0f));
    }
    ImageSampler sampler(image);
    if (!sampler.valid()) {
      return constant(float4(1.0f, 0.0f, 1.0f, 1.0f));
    }
    if (lamp || seen || (average_elsewhere && this->is_elsewhere(node))) {
      const float4 c = sampler.average();
      return constant(alpha ? float4(c.w, c.w, c.w, 1.0f) : float4(c.x, c.y, c.z, 1.0f));
    }
    const float2x2 extent = transform.matrix * mesh_uv_texel;
    const float2 image_size(sampler.size());
    const float covered = std::max(math::length(extent[0] * image_size),
                                   math::length(extent[1] * image_size));
    const int steps = covered > 1.5f ? std::min(int(std::ceil(covered)), 8) : 1;
    Field r;
    r.pixels.reinitialize(count);
    threading::parallel_for(IndexRange(count), 4096, [&](const IndexRange range) {
      for (const int64_t i : range) {
        const float4 c = sampler.sample_area(transform.apply(mesh_uv[i]), extent, steps);
        r.pixels[i] = alpha ? float4(c.w, c.w, c.w, 1.0f) : float4(c.x, c.y, c.z, 1.0f);
      }
    });
    return r;
  }

  Field group_output(const bNode &node, const bNodeSocket &socket)
  {
    const bNodeTree *tree = reinterpret_cast<const bNodeTree *>(node.id);
    const bNode *out = tree ? group_output_node(*tree) : nullptr;
    const bNodeSocket *in = out ? socket_by_identifier(out->inputs, socket.identifier) : nullptr;
    if (in == nullptr || group_stack_.size() > 16) {
      return constant(float4(0.5f, 0.5f, 0.5f, 1.0f));
    }
    group_stack_.append(&node);
    Field f = this->input(in);
    group_stack_.pop_last();
    return f;
  }

  Field group_input(const bNodeSocket &socket)
  {
    if (group_stack_.is_empty()) {
      return constant(float4(0.5f, 0.5f, 0.5f, 1.0f));
    }
    const bNode *group = group_stack_.pop_last();
    const bNodeSocket *in = socket_by_identifier(group->inputs, socket.identifier);
    Field f = in ? this->input(in) : constant(float4(0.5f, 0.5f, 0.5f, 1.0f));
    group_stack_.append(group);
    return f;
  }

  /** The brightness of a light profile, and in `profile_shape` where it points. */
  float light_profile(const bNode &node)
  {
    const LightProfile profile = read_light_profile(node);
    if (profile.angles.is_empty()) {
      /* What the renderer makes of a missing file. */
      return 100.0f;
    }
    const int steps = 720;
    float peak = 0.0f;
    for (int i = 0; i <= steps; i++) {
      peak = std::max(peak, profile.at(float(M_PI) * i / steps));
    }
    if (peak <= 0.0f) {
      return 0.0f;
    }
    /* Full where it falls below 80% of its peak, over where nearly all its light is inside. */
    float inner = 0.0f, outer = 0.0f;
    double flux = 0.0, inside = 0.0;
    const auto ring = [&](const float angle) {
      return std::sin(angle) * M_PI / steps * 2.0 * M_PI;
    };
    for (int i = 0; i < steps; i++) {
      const float angle = float(M_PI) * (i + 0.5f) / steps;
      flux += profile.at(angle) * ring(angle);
    }
    bool full = profile.at(0.0f) >= peak * 0.5f;
    for (int i = 0; i < steps; i++) {
      const float angle = float(M_PI) * (i + 0.5f) / steps;
      full = full && profile.at(angle) >= peak * 0.8f;
      inner = full ? angle : inner;
      inside += profile.at(angle) * ring(angle);
      if (inside >= flux * 0.97) {
        outer = angle;
        break;
      }
    }
    if (outer <= 0.0f || outer > 80.0f * float(M_PI) / 180.0f) {
      return float(flux / (4.0 * M_PI));
    }
    /* As much light in all as the profile sends out. */
    double spot = 0.0;
    for (int i = 0; i < steps; i++) {
      const float angle = float(M_PI) * (i + 0.5f) / steps;
      const float t = std::clamp((std::cos(angle) - std::cos(outer)) /
                                     std::max(std::cos(inner) - std::cos(outer), 1e-4f),
                                 0.0f,
                                 1.0f);
      spot += t * t * (3.0f - 2.0f * t) * ring(angle);
    }
    profile_shape.inner_angle = inner;
    profile_shape.outer_angle = outer;
    return float(flux / std::max(spot, 1e-6));
  }

 public:
  /** All the light a lamp's shader sends out. */
  float3 emission(const bNodeSocket *surface, const int depth = 0)
  {
    const bNodeLink *link = feeding_link(surface);
    if (link == nullptr || depth > 32) {
      return float3(0.0f);
    }
    const bNode &node = *link->fromnode;
    if (node.flag & NODE_MUTED) {
      for (const bNodeSocket &in : node.inputs) {
        if (in.type == SOCK_SHADER) {
          return this->emission(&in, depth + 1);
        }
      }
      return float3(0.0f);
    }
    switch (node.type_legacy) {
      case SH_NODE_EMISSION: {
        const float strength = this->input(node, "Strength").constant.x;
        return strength == 0.0f ? float3(0.0f) :
                                  this->input(node, "Color").constant.xyz() * strength;
      }
      case SH_NODE_ADD_SHADER:
        return this->emission(input_at(node, 0), depth + 1) +
               this->emission(input_at(node, 1), depth + 1);
      case SH_NODE_MIX_SHADER: {
        const float t = std::clamp(this->input(input_at(node, 0)).constant.x, 0.0f, 1.0f);
        float3 sum(0.0f);
        if (t < 1.0f) {
          sum += this->emission(input_at(node, 1), depth + 1) * (1.0f - t);
        }
        if (t > 0.0f) {
          sum += this->emission(input_at(node, 2), depth + 1) * t;
        }
        return sum;
      }
      case NODE_GROUP:
      case NODE_CUSTOM_GROUP: {
        const bNodeTree *tree = reinterpret_cast<const bNodeTree *>(node.id);
        const bNode *out = tree ? group_output_node(*tree) : nullptr;
        const bNodeSocket *in =
            out ? socket_by_identifier(out->inputs, link->fromsock->identifier) : nullptr;
        if (in == nullptr || group_stack_.size() > 16) {
          return float3(0.0f);
        }
        group_stack_.append(&node);
        const float3 sum = this->emission(in, depth + 1);
        group_stack_.pop_last();
        return sum;
      }
      case NODE_GROUP_INPUT: {
        if (group_stack_.is_empty()) {
          return float3(0.0f);
        }
        const bNode *group = group_stack_.pop_last();
        const bNodeSocket *in = socket_by_identifier(group->inputs, link->fromsock->identifier);
        const float3 sum = this->emission(in, depth + 1);
        group_stack_.append(group);
        return sum;
      }
      default:
        return float3(0.0f);
    }
  }

  /** Add up the shaders behind `surface`. `even`: no image decides where on the surface it is. */
  void mix(const bNodeSocket *surface,
           const float weight,
           const bool even,
           SurfaceMix &r_mix,
           float &r_transparent,
           const int depth = 0)
  {
    const bNodeLink *link = feeding_link(surface);
    if (link == nullptr || depth > 32 || weight <= 0.0f) {
      return;
    }
    const bNode &node = *link->fromnode;
    if (node.flag & NODE_MUTED) {
      for (const bNodeSocket &in : node.inputs) {
        if (in.type == SOCK_SHADER) {
          this->mix(&in, weight, even, r_mix, r_transparent, depth + 1);
          return;
        }
      }
      return;
    }
    const auto average = [](const Field &f) {
      if (f.is_constant()) {
        return f.constant;
      }
      float4 sum(0.0f);
      for (const float4 &v : f.pixels) {
        sum += v;
      }
      return sum / float(f.pixels.size());
    };
    switch (node.type_legacy) {
      case SH_NODE_EMISSION:
        r_mix.emission_share += weight;
        if (even) {
          r_mix.emission += average(this->input(node, "Color")).xyz() *
                            (average(this->input(node, "Strength")).x * weight);
        }
        return;
      case SH_NODE_BSDF_TRANSLUCENT:
        r_mix.translucent_share += weight;
        r_mix.translucent += average(this->input(node, "Color")).xyz() * weight;
        return;
      case SH_NODE_BSDF_TRANSPARENT:
        r_transparent += weight;
        return;
      case SH_NODE_BSDF_DIFFUSE:
        r_base += float4(average(this->input(node, "Color")).xyz(), 1.0f) * weight;
        return;
      case SH_NODE_BSDF_PRINCIPLED:
        r_base += float4(average(this->input(node, "Base Color")).xyz(), 1.0f) * weight;
        if (even) {
          r_mix.emission += average(this->input(node, "Emission Color")).xyz() *
                            (average(this->input(node, "Emission Strength")).x * weight);
        }
        return;
      case SH_NODE_ADD_SHADER:
        r_mix.is_mix = true;
        this->mix(input_at(node, 0), weight, even, r_mix, r_transparent, depth + 1);
        this->mix(input_at(node, 1), weight, even, r_mix, r_transparent, depth + 1);
        return;
      case SH_NODE_MIX_SHADER: {
        r_mix.is_mix = true;
        const bNodeSocket *factor = input_at(node, 0);
        const bool masked = feeding_link(factor) && find_upstream_image_node(factor);
        const float t = std::clamp(average(this->input(factor)).x, 0.0f, 1.0f);
        this->mix(input_at(node, 1), weight * (1.0f - t), even && !masked, r_mix, r_transparent, depth + 1);
        this->mix(input_at(node, 2), weight * t, even && !masked, r_mix, r_transparent, depth + 1);
        return;
      }
      case NODE_GROUP:
      case NODE_CUSTOM_GROUP: {
        const bNodeTree *tree = reinterpret_cast<const bNodeTree *>(node.id);
        const bNode *out = tree ? group_output_node(*tree) : nullptr;
        const bNodeSocket *in =
            out ? socket_by_identifier(out->inputs, link->fromsock->identifier) : nullptr;
        if (in == nullptr || group_stack_.size() > 16) {
          return;
        }
        group_stack_.append(&node);
        this->mix(in, weight, even, r_mix, r_transparent, depth + 1);
        group_stack_.pop_last();
        return;
      }
      case NODE_GROUP_INPUT: {
        if (group_stack_.is_empty()) {
          return;
        }
        const bNode *group = group_stack_.pop_last();
        this->mix(socket_by_identifier(group->inputs, link->fromsock->identifier),
                  weight,
                  even,
                  r_mix,
                  r_transparent,
                  depth + 1);
        group_stack_.append(group);
        return;
      }
      default:
        return;
    }
  }

 private:
  static float math_op(const int op, const float a, const float b, const float c)
  {
    switch (op) {
      case NODE_MATH_ADD:
        return a + b;
      case NODE_MATH_SUBTRACT:
        return a - b;
      case NODE_MATH_MULTIPLY:
        return a * b;
      case NODE_MATH_DIVIDE:
        return b != 0.0f ? a / b : 0.0f;
      case NODE_MATH_MULTIPLY_ADD:
        return a * b + c;
      case NODE_MATH_POWER:
        return (a >= 0.0f || b == std::floor(b)) ? std::pow(a, b) : 0.0f;
      case NODE_MATH_MINIMUM:
        return std::min(a, b);
      case NODE_MATH_MAXIMUM:
        return std::max(a, b);
      case NODE_MATH_LESS_THAN:
        return a < b ? 1.0f : 0.0f;
      case NODE_MATH_GREATER_THAN:
        return a > b ? 1.0f : 0.0f;
      case NODE_MATH_ABSOLUTE:
        return std::abs(a);
      case NODE_MATH_ROUND:
        return std::floor(a + 0.5f);
      case NODE_MATH_FLOOR:
        return std::floor(a);
      case NODE_MATH_CEIL:
        return std::ceil(a);
      case NODE_MATH_FRACTION:
        return a - std::floor(a);
      case NODE_MATH_SQRT:
        return a > 0.0f ? std::sqrt(a) : 0.0f;
      case NODE_MATH_SINE:
        return std::sin(a);
      case NODE_MATH_COSINE:
        return std::cos(a);
      case NODE_MATH_SIGN:
        return a > 0.0f ? 1.0f : (a < 0.0f ? -1.0f : 0.0f);
      case NODE_MATH_MODULO:
        return b != 0.0f ? std::fmod(a, b) : 0.0f;
      case NODE_MATH_EXPONENT:
        return std::exp(a);
      case NODE_MATH_LOGARITHM:
        return (a > 0.0f && b > 0.0f && b != 1.0f) ? std::log(a) / std::log(b) : 0.0f;
      case NODE_MATH_RADIANS:
        return a * float(M_PI) / 180.0f;
      case NODE_MATH_DEGREES:
        return a * 180.0f / float(M_PI);
      case NODE_MATH_SMOOTH_MIN:
        return std::min(a, b);
      case NODE_MATH_SMOOTH_MAX:
        return std::max(a, b);
      default:
        return a;
    }
  }

  Field output(const bNode &node, const bNodeSocket &socket)
  {
    const float4 grey(0.5f, 0.5f, 0.5f, 1.0f);
    if (node.flag & NODE_MUTED) {
      /* Muted: the first input of the output's type passes through. */
      for (const bNodeSocket &in : node.inputs) {
        if (in.type == socket.type) {
          return this->input(&in);
        }
      }
      return constant(grey);
    }
    switch (node.type_legacy) {
      case NODE_GROUP:
      case NODE_CUSTOM_GROUP:
        return this->group_output(node, socket);
      case NODE_GROUP_INPUT:
        return this->group_input(socket);
      case NODE_REROUTE:
        return this->input(input_at(node, 0));
      case SH_NODE_TEX_IMAGE:
        return this->image_output(node, socket);
      case SH_NODE_RGB:
        return socket_default(socket);
      case SH_NODE_VALUE:
        return socket_default(socket);

      case SH_NODE_MIX: {
        const NodeShaderMix *data = static_cast<const NodeShaderMix *>(node.storage);
        const int type = data ? int(data->data_type) : int(SOCK_FLOAT);
        Field fac = this->input(socket_by_identifier(node.inputs, "Factor_Float"));
        const bool clamp_fac = data && data->clamp_factor;
        const int blend = data ? data->blend_type : MA_RAMP_BLEND;
        /* A switch (factor 0 or 1): only the side picked counts. */
        if (!collect && fac.is_constant() && (type != SOCK_RGBA || blend == MA_RAMP_BLEND) &&
            data && !(type == SOCK_VECTOR && data->factor_mode != NODE_MIX_MODE_UNIFORM))
        {
          const float t = fac.constant.x;
          const bool a_side = clamp_fac ? t <= 0.0f : t == 0.0f;
          const bool b_side = clamp_fac ? t >= 1.0f : t == 1.0f;
          if (a_side || b_side) {
            const char *id = type == SOCK_RGBA ? (a_side ? "A_Color" : "B_Color") :
                             type == SOCK_VECTOR ? (a_side ? "A_Vector" : "B_Vector") :
                                                   (a_side ? "A_Float" : "B_Float");
            Field f = this->input(socket_by_identifier(node.inputs, id));
            if (type == SOCK_RGBA && data->clamp_result && !trace) {
              f = map([](float4 v) { v = math::clamp(v, 0.0f, 1.0f); v.w = 1.0f; return v; }, f);
            }
            return f;
          }
        }
        if (type == SOCK_RGBA) {
          Field a = this->input(socket_by_identifier(node.inputs, "A_Color"));
          Field b = this->input(socket_by_identifier(node.inputs, "B_Color"));
          const bool clamp_result = data && data->clamp_result;
          return map(
              [&](const float4 f, const float4 ca, const float4 cb) {
                float4 r = ca;
                const float t = clamp_fac ? std::clamp(f.x, 0.0f, 1.0f) : f.x;
                ramp_blend(blend, &r.x, t, &cb.x);
                if (clamp_result) {
                  r = math::clamp(r, 0.0f, 1.0f);
                }
                r.w = 1.0f;
                return r;
              },
              fac,
              a,
              b);
        }
        const char *a_id = type == SOCK_VECTOR ? "A_Vector" : "A_Float";
        const char *b_id = type == SOCK_VECTOR ? "B_Vector" : "B_Float";
        Field a = this->input(socket_by_identifier(node.inputs, a_id));
        Field b = this->input(socket_by_identifier(node.inputs, b_id));
        return map(
            [&](const float4 f, const float4 va, const float4 vb) {
              const float t = clamp_fac ? std::clamp(f.x, 0.0f, 1.0f) : f.x;
              return math::interpolate(va, vb, t);
            },
            fac,
            a,
            b);
      }
      case SH_NODE_MIX_RGB_LEGACY: {
        Field fac = this->input(input_at(node, 0));
        Field a = this->input(input_at(node, 1));
        Field b = this->input(input_at(node, 2));
        const int blend = node.custom1;
        const bool clamp_result = node.custom2 & SHD_MIXRGB_CLAMP;
        return map(
            [&](const float4 f, const float4 ca, const float4 cb) {
              float4 r = ca;
              ramp_blend(blend, &r.x, std::clamp(f.x, 0.0f, 1.0f), &cb.x);
              if (clamp_result) {
                r = math::clamp(r, 0.0f, 1.0f);
              }
              r.w = 1.0f;
              return r;
            },
            fac,
            a,
            b);
      }
      case SH_NODE_HUE_SAT: {
        Field hue = this->input(node, "Hue");
        Field sat = this->input(node, "Saturation");
        Field val = this->input(node, "Value");
        Field fac = this->input(node, "Fac");
        Field col = this->input(node, "Color");
        return map(
            [](const float4 h, const float4 s, const float4 v, const float4 f, const float4 c) {
              float hsv[3];
              rgb_to_hsv_v(&c.x, hsv);
              hsv[0] = hsv[0] + h.x + 0.5f;
              hsv[0] -= std::floor(hsv[0]);
              hsv[1] = std::clamp(hsv[1] * s.x, 0.0f, 1.0f);
              hsv[2] *= v.x;
              float4 r(0.0f, 0.0f, 0.0f, 1.0f);
              hsv_to_rgb_v(hsv, &r.x);
              r = math::interpolate(c, r, f.x);
              r.w = 1.0f;
              return r;
            },
            hue,
            sat,
            val,
            fac,
            col);
      }
      case SH_NODE_VALTORGB: {
        const ColorBand *coba = static_cast<const ColorBand *>(node.storage);
        Field fac = this->input(node, "Fac");
        const bool alpha = STREQ(socket.name, "Alpha");
        return map(
            [&](const float4 f) {
              float4 r(f.x, f.x, f.x, 1.0f);
              if (coba) {
                BKE_colorband_evaluate(coba, f.x, &r.x);
              }
              return alpha ? float4(r.w, r.w, r.w, 1.0f) : float4(r.x, r.y, r.z, 1.0f);
            },
            fac);
      }
      case SH_NODE_INVERT: {
        Field fac = this->input(node, "Fac");
        Field col = this->input(node, "Color");
        return map(
            [](const float4 f, const float4 c) {
              const float4 inv(1.0f - c.x, 1.0f - c.y, 1.0f - c.z, 1.0f);
              float4 r = math::interpolate(c, inv, f.x);
              r.w = 1.0f;
              return r;
            },
            fac,
            col);
      }
      case SH_NODE_MATH: {
        Field a = this->input(input_at(node, 0));
        Field b = this->input(input_at(node, 1));
        Field c = this->input(input_at(node, 2));
        const int op = node.custom1;
        const bool clamp = node.custom2 & SHD_MATH_CLAMP;
        return map(
            [&](const float4 va, const float4 vb, const float4 vc) {
              float v = math_op(op, va.x, vb.x, vc.x);
              v = clamp ? std::clamp(v, 0.0f, 1.0f) : v;
              return float4(v, v, v, 1.0f);
            },
            a,
            b,
            c);
      }
      case SH_NODE_GAMMA: {
        Field col = this->input(node, "Color");
        Field gamma = this->input(node, "Gamma");
        return map(
            [](const float4 c, const float4 g) {
              float4 r = c;
              for (int i = 0; i < 3; i++) {
                r[i] = c[i] > 0.0f ? std::pow(c[i], g.x) : c[i];
              }
              r.w = 1.0f;
              return r;
            },
            col,
            gamma);
      }
      case SH_NODE_BRIGHTCONTRAST: {
        Field col = this->input(node, "Color");
        Field bright = this->input(node, "Bright");
        Field contrast = this->input(node, "Contrast");
        return map(
            [](const float4 c, const float4 br, const float4 ct) {
              const float a = 1.0f + ct.x, b = br.x - ct.x * 0.5f;
              float4 r;
              for (int i = 0; i < 3; i++) {
                r[i] = std::max(a * c[i] + b, 0.0f);
              }
              r.w = 1.0f;
              return r;
            },
            col,
            bright,
            contrast);
      }
      case SH_NODE_CURVE_RGB: {
        CurveMapping *curves = static_cast<CurveMapping *>(node.storage);
        Field fac = this->input(node, "Fac");
        Field col = this->input(node, "Color");
        if (curves == nullptr) {
          return col;
        }
        BKE_curvemapping_init(curves);
        return map(
            [&](const float4 f, const float4 c) {
              float4 r(0.0f, 0.0f, 0.0f, 1.0f);
              BKE_curvemapping_evaluate_premulRGBF(curves, &r.x, &c.x);
              r = math::interpolate(c, r, f.x);
              r.w = 1.0f;
              return r;
            },
            fac,
            col);
      }
      case SH_NODE_SEPARATE_COLOR:
      case SH_NODE_SEPRGB_LEGACY: {
        Field col = this->input(input_at(node, 0));
        const int channel = std::min(output_index(node, socket), 2);
        int mode = NODE_COMBSEP_COLOR_RGB;
        if (node.type_legacy == SH_NODE_SEPARATE_COLOR && node.storage) {
          mode = static_cast<const NodeCombSepColor *>(node.storage)->mode;
        }
        return map(
            [&](const float4 c) {
              float v[3] = {c.x, c.y, c.z};
              if (mode == NODE_COMBSEP_COLOR_HSV) {
                rgb_to_hsv_v(&c.x, v);
              }
              else if (mode == NODE_COMBSEP_COLOR_HSL) {
                rgb_to_hsl_v(&c.x, v);
              }
              return float4(v[channel], v[channel], v[channel], 1.0f);
            },
            col);
      }
      case SH_NODE_COMBINE_COLOR:
      case SH_NODE_COMBRGB_LEGACY: {
        Field r = this->input(input_at(node, 0));
        Field g = this->input(input_at(node, 1));
        Field b = this->input(input_at(node, 2));
        int mode = NODE_COMBSEP_COLOR_RGB;
        if (node.type_legacy == SH_NODE_COMBINE_COLOR && node.storage) {
          mode = static_cast<const NodeCombSepColor *>(node.storage)->mode;
        }
        return map(
            [&](const float4 vr, const float4 vg, const float4 vb) {
              const float in[3] = {vr.x, vg.x, vb.x};
              float4 out(in[0], in[1], in[2], 1.0f);
              if (mode == NODE_COMBSEP_COLOR_HSV) {
                hsv_to_rgb_v(in, &out.x);
              }
              else if (mode == NODE_COMBSEP_COLOR_HSL) {
                hsl_to_rgb_v(in, &out.x);
              }
              return out;
            },
            r,
            g,
            b);
      }
      case SH_NODE_RGBTOBW: {
        Field col = this->input(input_at(node, 0));
        return map(
            [](const float4 c) {
              const float v = luminance(c);
              return float4(v, v, v, 1.0f);
            },
            col);
      }
      case SH_NODE_CLAMP: {
        Field v = this->input(node, "Value");
        Field lo = this->input(node, "Min");
        Field hi = this->input(node, "Max");
        const bool range = node.custom1 == NODE_CLAMP_RANGE;
        return map(
            [&](const float4 x, const float4 a, const float4 b) {
              const float mn = range ? std::min(a.x, b.x) : a.x;
              const float mx = range ? std::max(a.x, b.x) : b.x;
              const float r = std::clamp(x.x, std::min(mn, mx), std::max(mn, mx));
              return float4(r, r, r, 1.0f);
            },
            v,
            lo,
            hi);
      }
      case SH_NODE_MAP_RANGE: {
        const NodeMapRange *data = static_cast<const NodeMapRange *>(node.storage);
        if (data && data->data_type != CD_PROP_FLOAT) {
          return constant(grey);
        }
        Field v = this->input(socket_by_identifier(node.inputs, "Value"));
        Field fmin = this->input(socket_by_identifier(node.inputs, "From Min"));
        Field fmax = this->input(socket_by_identifier(node.inputs, "From Max"));
        Field tmin = this->input(socket_by_identifier(node.inputs, "To Min"));
        Field tmax = this->input(socket_by_identifier(node.inputs, "To Max"));
        const bool clamp = data && data->clamp;
        return map(
            [&](const float4 x, const float4 a, const float4 b, const float4 c, const float4 d) {
              const float span = b.x - a.x;
              float t = span != 0.0f ? (x.x - a.x) / span : 0.0f;
              if (clamp) {
                t = std::clamp(t, 0.0f, 1.0f);
              }
              const float r = c.x + t * (d.x - c.x);
              return float4(r, r, r, 1.0f);
            },
            v,
            fmin,
            fmax,
            tmin,
            tmax);
      }
      case SH_NODE_ATTRIBUTE: {
        const NodeShaderAttribute *data = static_cast<const NodeShaderAttribute *>(node.storage);
        const float4 *v = (attributes && data && data->type == SHD_ATTRIBUTE_GEOMETRY) ?
                              attributes->lookup_ptr(data->name) :
                              nullptr;
        if (v == nullptr) {
          return constant(grey);
        }
        if (is_socket_named(socket, "Fac")) {
          return constant(float4((v->x + v->y + v->z) / 3.0f));
        }
        if (STREQ(socket.name, "Alpha")) {
          return constant(float4(v->w));
        }
        return constant(float4(v->x, v->y, v->z, 1.0f));
      }
      case SH_NODE_TEX_GRADIENT: {
        const NodeTexGradient *data = static_cast<const NodeTexGradient *>(node.storage);
        const bNodeSocket *vector = socket_by_name(node.inputs, "Vector");
        if (data == nullptr || positions.is_empty() || feeding_link(vector) == nullptr) {
          return constant(grey);
        }
        const int type = data->gradient_type;
        const bool color = STREQ(socket.name, "Color");
        return map(
            [type, color](const float4 v) {
              float f = v.x;
              if (type == SHD_BLEND_QUADRATIC) {
                f = std::max(v.x, 0.0f);
                f *= f;
              }
              else if (type == SHD_BLEND_EASING) {
                const float r = std::clamp(v.x, 0.0f, 1.0f);
                f = r * r * (3.0f - 2.0f * r);
              }
              else if (type == SHD_BLEND_DIAGONAL) {
                f = (v.x + v.y) * 0.5f;
              }
              else if (type == SHD_BLEND_RADIAL) {
                f = std::atan2(v.y, v.x) / float(2.0 * M_PI) + 0.5f;
              }
              else if (ELEM(type, SHD_BLEND_SPHERICAL, SHD_BLEND_QUADRATIC_SPHERE)) {
                const float r = std::max(0.999999f - math::length(v.xyz()), 0.0f);
                f = type == SHD_BLEND_SPHERICAL ? r : r * r;
              }
              f = std::clamp(f, 0.0f, 1.0f);
              return color ? float4(f, f, f, 1.0f) : float4(f);
            },
            this->input(vector));
      }
      case SH_NODE_NEW_GEOMETRY:
        /* The side that faces the viewer. */
        return constant(STREQ(socket.name, "Backfacing") ? float4(0.0f) : grey);
      case SH_NODE_TEX_COORD: {
        const bool generated = STREQ(socket.name, "Generated");
        if (positions.is_empty() || !(generated || STREQ(socket.name, "Object")) || node.id) {
          return constant(grey);
        }
        used_positions = true;
        float3 min(FLT_MAX), max(-FLT_MAX);
        for (const float3 &p : positions) {
          math::min_max(p, min, max);
        }
        const float3 size = math::max(max - min, float3(1e-8f));
        Field r;
        r.pixels.reinitialize(count);
        for (const int64_t i : positions.index_range()) {
          r.pixels[i] = float4(generated ? (positions[i] - min) / size : positions[i], 1.0f);
        }
        return r;
      }
      case SH_NODE_MAPPING: {
        if (positions.is_empty() || node.custom1 != NODE_MAPPING_TYPE_POINT) {
          return constant(grey);
        }
        const Field vector = this->input(node, "Vector");
        const Field loc = this->input(node, "Location");
        const Field rot = this->input(node, "Rotation");
        const Field scale = this->input(node, "Scale");
        return map(
            [](const float4 v, const float4 l, const float4 r, const float4 s) {
              const float3x3 turn = math::from_rotation<float3x3>(
                  math::EulerXYZ(r.x, r.y, r.z));
              return float4(turn * (v.xyz() * s.xyz()) + l.xyz(), 1.0f);
            },
            vector,
            loc,
            rot,
            scale);
      }
      case SH_NODE_SEPXYZ: {
        const int axis = std::min(output_index(node, socket), 2);
        return map([axis](const float4 v) { return float4(v[axis]); },
                   this->input(node, "Vector"));
      }
      case SH_NODE_BLACKBODY:
        return map(
            [](const float4 v) {
              float4 c(1.0f);
              IMB_colormanagement_blackbody_temperature_to_rgb(&c.x, v.x);
              return float4(math::max(c.xyz(), float3(0.0f)), 1.0f);
            },
            this->input(node, "Temperature"));
      case SH_NODE_FRESNEL:
        if (seen) {
          return constant(float4(seen_fresnel(this->input(node, "IOR").constant.x)));
        }
        return constant(grey);
      case SH_NODE_LAYER_WEIGHT:
        if (seen) {
          const float blend = std::clamp(this->input(node, "Blend").constant.x, 0.0f, 0.99999f);
          if (STREQ(socket.name, "Fresnel")) {
            return constant(float4(seen_fresnel(1.0f / std::max(1.0f - blend, 1e-5f))));
          }
          const float power = blend < 0.5f ? 2.0f * blend : 0.5f / (1.0f - blend);
          return constant(float4(1.0f - std::pow(seen_cosine, power)));
        }
        return constant(grey);
      case SH_NODE_LIGHT_PATH:
        if (seen) {
          return constant(float4(STREQ(socket.name, "Is Camera Ray") ? 1.0f : 0.0f));
        }
        if (!positions.is_empty() && STREQ(socket.name, "Ray Length")) {
          /* Glass that gets darker inside: its colour where the light enters. */
          return constant(float4(0.0f));
        }
        if (lamp) {
          /* Light that lands on a surface, and is seen from there. */
          const StringRef name = socket.name;
          return constant(float4(
              ELEM(name, "Is Diffuse Ray", "Is Reflection Ray", "Ray Length", "Ray Depth") ? 1.0f :
                                                                                            0.0f));
        }
        return constant(grey);
      case SH_NODE_LIGHT_FALLOFF:
        if (lamp) {
          /* Falloffs a page has no lamp for: right at two metres. */
          const float at = 2.0f;
          const float gain = STREQ(socket.name, "Linear")   ? at :
                             STREQ(socket.name, "Constant") ? at * at :
                                                              1.0f;
          return map([gain](const float4 v) { return float4(v.x * gain); },
                     this->input(node, "Strength"));
        }
        return constant(grey);
      case SH_NODE_TEX_IES:
        if (lamp) {
          const float gain = this->light_profile(node);
          return map([gain](const float4 v) { return float4(v.x * gain); },
                     this->input(node, "Strength"));
        }
        return constant(grey);
      default:
        /* Depends on more than the UV (noise, geometry, light paths, randomness): neutral. */
        return constant(grey);
    }
  }
};

/** \} */

Array<float3> bake_position_colors(const bNodeSocket *socket,
                                   const Span<const bNode *> group_path,
                                   const Span<float3> positions)
{
  if (socket == nullptr || positions.is_empty() || feeding_link(socket) == nullptr) {
    return {};
  }
  Evaluator eval;
  eval.set_group_path(group_path);
  eval.positions = positions;
  eval.count = positions.size();
  const BakedField f = eval.input(socket);
  if (!eval.used_positions || !eval.images.is_empty() || f.is_constant()) {
    return {};
  }
  Array<float3> colors(positions.size());
  for (const int64_t i : colors.index_range()) {
    colors[i] = math::clamp(f.pixels[i].xyz(), 0.0f, 1.0f);
  }
  return colors;
}

LampShader lamp_shader(const Light &light)
{
  LampShader result;
  if (light.energy == 0.0f) {
    result.factor = float3(0.0f);
    return result;
  }
  if (light.type == LA_AREA) {
    /* Portals only show the renderer where the sky comes in. */
    PointerRNA ptr = RNA_id_pointer_create(const_cast<ID *>(&light.id));
    PropertyRNA *prop = RNA_struct_find_property(&ptr, "cycles");
    if (prop && RNA_property_type(prop) == PROP_POINTER) {
      PointerRNA settings = RNA_property_pointer_get(&ptr, prop);
      PropertyRNA *portal = settings.data ? RNA_struct_find_property(&settings, "is_portal") :
                                            nullptr;
      if (portal && RNA_property_boolean_get(&settings, portal)) {
        result.factor = float3(0.0f);
        return result;
      }
    }
  }
  if (light.nodetree == nullptr) {
    return result;
  }
  const bNode *output = nullptr;
  for (const bNode &node : light.nodetree->nodes) {
    if (node.type_legacy == SH_NODE_OUTPUT_LIGHT && (!output || (node.flag & NODE_DO_OUTPUT))) {
      output = &node;
    }
  }
  if (output == nullptr) {
    return result;
  }
  Evaluator eval;
  eval.collect = false;
  eval.lamp = true;
  const float3 factor = eval.emission(socket_by_name(output->inputs, "Surface"));
  result = eval.profile_shape;
  result.factor = factor;
  return result;
}

SurfaceMix surface_mix(const Material *ma)
{
  SurfaceMix result;
  if (ma == nullptr || ma->nodetree == nullptr) {
    return result;
  }
  for (const bNode &node : ma->nodetree->nodes) {
    if (node.type_legacy == SH_NODE_OUTPUT_MATERIAL && (node.flag & NODE_DO_OUTPUT)) {
      Evaluator eval;
      eval.collect = false;
      eval.seen = true;
      float transparent = 0.0f;
      eval.mix(socket_by_name(node.inputs, "Surface"), 1.0f, true, result, transparent);
      /* See-through parts are drawn by other means: what is left counts as the whole surface. */
      if (transparent > 0.0f && transparent < 0.99f) {
        const float rest = 1.0f / (1.0f - transparent);
        result.translucent *= rest;
        result.translucent_share *= rest;
      }
      result.translucent_share = std::min(result.translucent_share, 1.0f);
      result.transparent_share = transparent;
      result.base = eval.r_base.xyz() / std::max(eval.r_base.w, 1e-6f);
      result.emission_share = std::min(result.emission_share, 1.0f);
      break;
    }
  }
  return result;
}

const bNodeSocket *resolve_group_input(const bNodeSocket *socket,
                                       Span<const bNode *> group_path)
{
  while (const bNodeLink *link = feeding_link(socket)) {
    if (link->fromnode->type_legacy == NODE_REROUTE) {
      socket = input_at(*link->fromnode, 0);
      continue;
    }
    if (link->fromnode->type_legacy != NODE_GROUP_INPUT || group_path.is_empty()) {
      break;
    }
    socket = socket_by_identifier(group_path.last()->inputs, link->fromsock->identifier);
    group_path = group_path.drop_back(1);
  }
  return socket;
}

TracedInputs trace_inputs(const Span<const bNodeSocket *> sockets,
                          const Span<const bNode *> group_path,
                          const AttributeValues &attributes)
{
  TracedInputs result;
  Evaluator eval;
  eval.set_group_path(group_path);
  eval.collect = false;
  eval.trace = true;
  eval.attributes = &attributes;
  uint64_t key = 0x9e3779b97f4a7c15ull;
  for (const bNodeSocket *socket : sockets) {
    const BakedField f = eval.input(socket);
    /* The first image found feeding it (the main one, ahead of overlays such as scratches). */
    const bNode *first = nullptr;
    key = get_default_hash(key, uint64_t(0x51));
    for (const int64_t i : eval.traced.index_range()) {
      if (i < 64 && (f.sources & (uint64_t(1) << i))) {
        first = first ? first : eval.traced[i];
        key = get_default_hash(key, eval.traced[i]);
      }
    }
    result.images.append(first);
  }
  result.key = key;
  return result;
}

static void walk_tree(const bNodeTree &tree,
                      Vector<const bNodeTree *> &visited,
                      FunctionRef<void(const bNode &)> fn)
{
  if (visited.contains(&tree) || visited.size() > 64) {
    return;
  }
  visited.append(&tree);
  for (const bNode &node : tree.nodes) {
    if (node.flag & NODE_MUTED) {
      continue;
    }
    fn(node);
    if (ELEM(node.type_legacy, NODE_GROUP, NODE_CUSTOM_GROUP) && node.id) {
      walk_tree(*reinterpret_cast<const bNodeTree *>(node.id), visited, fn);
    }
  }
}

void material_attribute_names(const bNodeTree &tree,
                              const StringRef skip,
                              VectorSet<std::string> &r_names)
{
  Vector<const bNodeTree *> visited;
  walk_tree(tree, visited, [&](const bNode &node) {
    if (node.type_legacy != SH_NODE_ATTRIBUTE || node.storage == nullptr) {
      return;
    }
    const NodeShaderAttribute &data = *static_cast<const NodeShaderAttribute *>(node.storage);
    if (data.type != SHD_ATTRIBUTE_GEOMETRY || data.name[0] == '\0' || skip == data.name) {
      return;
    }
    r_names.add(data.name);
  });
}

std::string material_uv_source(const bNodeTree &tree)
{
  Map<std::string, int> votes;
  int total = 0;
  Vector<const bNodeTree *> visited;
  walk_tree(tree, visited, [&](const bNode &node) {
    if (node.type_legacy != SH_NODE_TEX_IMAGE || node.id == nullptr) {
      return;
    }
    votes.lookup_or_add(image_node_coordinates(node).name, 0)++;
    total++;
  });
  for (const auto item : votes.items()) {
    if (!item.key.empty() && item.value * 2 > total) {
      return item.key;
    }
  }
  return {};
}

/**
 * The scale at which images repeating at these scales all repeat as well: 1 for 2 and 3. The
 * smallest one when they don't share any.
 */
static float common_scale(const Span<float> scales)
{
  float smallest = FLT_MAX;
  for (const float scale : scales) {
    smallest = std::min(smallest, std::abs(scale));
  }
  for (int part = 1; part <= 5; part++) {
    const float common = smallest / float(part);
    if (std::all_of(scales.begin(), scales.end(), [&](const float scale) {
          const float times = std::abs(scale) / common;
          return std::abs(times - std::round(times)) < 1e-3f * times;
        }))
    {
      return common;
    }
  }
  return smallest;
}

BakedInputs bake_inputs(const Span<const bNodeSocket *> sockets,
                        const int max_size,
                        const Span<const bNode *> group_path,
                        const AttributeValues *attributes,
                        const StringRef uv_source)
{
  BakedInputs result;
  Evaluator eval;
  eval.uv_source = uv_source;
  eval.attributes = attributes;
  eval.set_group_path(group_path);
  eval.collect = true;
  for (const bNodeSocket *socket : sockets) {
    eval.input(socket);
  }

  if (eval.images.is_empty()) {
    /* Only constants: no texture needed. */
    eval.collect = false;
    eval.count = 0;
    for (const bNodeSocket *socket : sockets) {
      BakedField f = eval.input(socket);
      if (!f.is_constant()) {
        f.constant = f.pixels.is_empty() ? f.constant : float4(0.5f);
        f.pixels = {};
      }
      result.values.append(std::move(f));
    }
    return result;
  }

  /* Images on the mesh's own coordinates decide, when there are any. */
  Vector<const Evaluator::FoundImage *> found;
  for (const Evaluator::FoundImage &image : eval.images) {
    if (!image.elsewhere) {
      found.append(&image);
    }
  }
  eval.average_elsewhere = !found.is_empty();
  if (found.is_empty()) {
    for (const Evaluator::FoundImage &image : eval.images) {
      found.append(&image);
    }
  }

  /* The grid follows the largest image. */
  const Evaluator::FoundImage *main = found[0];
  bool same_transform = true, only_scaled = true;
  for (const Evaluator::FoundImage *image : found) {
    if (image->pixels > main->pixels) {
      main = image;
    }
  }
  for (const Evaluator::FoundImage *image : found) {
    const float2x2 &m = image->transform.matrix;
    same_transform &= math::is_equal(m, main->transform.matrix, 1e-5f);
    only_scaled &= std::abs(m[0][1]) < 1e-5f && std::abs(m[1][0]) < 1e-5f &&
                   std::abs(m[0][0]) > 1e-5f && std::abs(m[1][1]) > 1e-5f;
  }
  int2 size = main->size;
  UvTransform grid = main->transform;
  int longest = std::max(size.x, size.y);
  if (!same_transform && only_scaled) {
    /* Images at different scales: the texture has to hold a stretch after which all of them
     * repeat, or the coarser ones are cut off and shown too large. */
    Vector<float> scales_x, scales_y;
    for (const Evaluator::FoundImage *image : found) {
      scales_x.append(image->transform.matrix[0][0]);
      scales_y.append(image->transform.matrix[1][1]);
    }
    const float2 scale(common_scale(scales_x), common_scale(scales_y));
    grid = {};
    grid.matrix[0][0] = scale.x;
    grid.matrix[1][1] = scale.y;
    float2 wanted(1.0f);
    for (const int64_t i : found.index_range()) {
      const float2 times(std::abs(scales_x[i]) / scale.x, std::abs(scales_y[i]) / scale.y);
      wanted = math::max(wanted, float2(found[i]->size) * times);
      longest = std::max({longest, found[i]->size.x, found[i]->size.y});
    }
    const float fit = std::min(1.0f, float(longest) / std::max(wanted.x, wanted.y));
    size = math::max(int2(wanted * fit + 0.5f), int2(1));
  }
  if (max_size > 0 && std::max(size.x, size.y) > max_size) {
    const float scale = float(max_size) / float(std::max(size.x, size.y));
    size = math::max(int2(float2(size) * scale + 0.5f), int2(1));
  }
  result.size = size;
  result.uv_transform = grid;

  const UvTransform to_mesh = grid.inverted();
  eval.mesh_uv_texel = to_mesh.matrix;
  eval.mesh_uv_texel[0] /= float(size.x);
  eval.mesh_uv_texel[1] /= float(size.y);
  eval.collect = false;
  eval.count = int64_t(size.x) * size.y;
  eval.mesh_uv.reinitialize(eval.count);
  threading::parallel_for(IndexRange(size.y), 64, [&](const IndexRange rows) {
    for (const int64_t y : rows) {
      for (int x = 0; x < size.x; x++) {
        const float2 t((x + 0.5f) / size.x, (y + 0.5f) / size.y);
        eval.mesh_uv[y * size.x + x] = to_mesh.apply(t);
      }
    }
  });
  for (const bNodeSocket *socket : sockets) {
    result.values.append(eval.input(socket));
  }
  return result;
}

bool is_metal_bsdf(const bNode &node)
{
  return ELEM(node.type_legacy, SH_NODE_BSDF_GLOSSY, SH_NODE_BSDF_METALLIC);
}

/** Which shaders to look for, the ones that say most about a surface first. */
enum class Bsdfs {
  Principled,
  Body,
  /** Only when nothing else is there: often just the shine over a diffuse body. */
  Metal,
};

static bool is_bsdf(const bNode &node, const Bsdfs wanted)
{
  switch (wanted) {
    case Bsdfs::Principled:
      return node.type_legacy == SH_NODE_BSDF_PRINCIPLED;
    case Bsdfs::Body:
      return ELEM(node.type_legacy,
                  SH_NODE_BSDF_DIFFUSE,
                  SH_NODE_BSDF_GLASS,
                  SH_NODE_BSDF_HAIR_PRINCIPLED,
                  SH_NODE_EMISSION);
    case Bsdfs::Metal:
      return is_metal_bsdf(node);
  }
  return false;
}

/** The value of a socket when it is the same all over, through groups and switched-off mixes. */
static std::optional<float> constant_value(const bNodeSocket *socket,
                                           Vector<const bNode *> path,
                                           const int depth = 0)
{
  while (const bNodeLink *link = feeding_link(socket)) {
    const bNode *node = link->fromnode;
    if (depth > 16) {
      return std::nullopt;
    }
    if (node->type_legacy == NODE_GROUP_INPUT && !path.is_empty()) {
      socket = socket_by_identifier(path.pop_last()->inputs, link->fromsock->identifier);
      continue;
    }
    if (ELEM(node->type_legacy, SH_NODE_MIX, SH_NODE_MIX_RGB_LEGACY)) {
      /* Only the inputs of the node's own data type count. */
      Vector<const bNodeSocket *> inputs;
      for (const bNodeSocket &in : node->inputs) {
        if (!(in.flag & SOCK_UNAVAIL)) {
          inputs.append(&in);
        }
      }
      if (inputs.size() != 3) {
        return std::nullopt;
      }
      const std::optional<float> factor = constant_value(inputs[0], path, depth + 1);
      if (factor && *factor <= 0.0f) {
        return constant_value(inputs[1], path, depth + 1);
      }
    }
    return std::nullopt;
  }
  if (socket == nullptr) {
    return std::nullopt;
  }
  if (socket->type == SOCK_FLOAT) {
    return socket->default_value_typed<bNodeSocketValueFloat>()->value;
  }
  if (socket->type == SOCK_RGBA) {
    const float *color = socket->default_value_typed<bNodeSocketValueRGBA>()->value;
    return (color[0] + color[1] + color[2]) / 3.0f;
  }
  return std::nullopt;
}

/** The average of the image that alone feeds a socket. */
static std::optional<float> image_average(const bNodeSocket *socket, Vector<const bNode *> path)
{
  const bNodeLink *link = feeding_link(socket);
  while (link && link->fromnode->type_legacy == NODE_GROUP_INPUT && !path.is_empty()) {
    link = feeding_link(socket_by_identifier(path.pop_last()->inputs, link->fromsock->identifier));
  }
  if (link == nullptr || link->fromnode->type_legacy != SH_NODE_TEX_IMAGE ||
      link->fromnode->id == nullptr)
  {
    return std::nullopt;
  }
  const ImageSampler sampler(reinterpret_cast<Image *>(link->fromnode->id));
  if (!sampler.valid()) {
    return std::nullopt;
  }
  const float4 color = sampler.average();
  return STREQ(link->fromsock->name, "Alpha") ? color.w : luminance(color);
}

static const bNode *find_bsdf(const bNodeSocket *socket,
                              Vector<const bNode *> &path,
                              const Bsdfs wanted,
                              const int depth)
{
  const bNodeLink *link = feeding_link(socket);
  if (link == nullptr || depth > 32) {
    return nullptr;
  }
  const bNode *node = link->fromnode;
  if (is_bsdf(*node, wanted)) {
    return node;
  }
  if (ELEM(node->type_legacy, NODE_GROUP, NODE_CUSTOM_GROUP) && node->id) {
    const bNode *out = group_output_node(*reinterpret_cast<const bNodeTree *>(node->id));
    const bNodeSocket *in = out ? socket_by_identifier(out->inputs, link->fromsock->identifier) :
                                  nullptr;
    path.append(node);
    if (const bNode *found = find_bsdf(in, path, wanted, depth + 1)) {
      return found;
    }
    path.pop_last();
    return nullptr;
  }
  if (node->type_legacy == NODE_GROUP_INPUT && !path.is_empty()) {
    const bNode *group = path.pop_last();
    const bNodeSocket *in = socket_by_identifier(group->inputs, link->fromsock->identifier);
    const bNode *found = find_bsdf(in, path, wanted, depth + 1);
    if (found) {
      /* The BSDF lives outside this group, the path no longer includes it. */
      return found;
    }
    path.append(group);
    return nullptr;
  }
  if (ELEM(node->type_legacy, SH_NODE_MIX_SHADER, SH_NODE_ADD_SHADER)) {
    /* Mix Shader: the second shader usually carries the surface, the first the variation. */
    Vector<const bNodeSocket *> shaders;
    for (const bNodeSocket &in : node->inputs) {
      if (in.type == SOCK_SHADER) {
        shaders.append(&in);
      }
    }
    if (node->type_legacy == SH_NODE_MIX_SHADER) {
      std::reverse(shaders.begin(), shaders.end());
      /* Layers that are switched off (no dust, no dirt) don't show at all. */
      const std::optional<float> factor = constant_value(input_at(*node, 0), path);
      if (factor && shaders.size() == 2 && (*factor <= 0.0f || *factor >= 1.0f)) {
        shaders.remove(*factor <= 0.0f ? 0 : 1);
      }
      else if (!factor && image_average(input_at(*node, 0), path).value_or(1.0f) < 0.5f) {
        /* An image that mostly shows the first: glass with a printed pattern. */
        std::reverse(shaders.begin(), shaders.end());
      }
      else if (const bNodeLink *view = feeding_link(input_at(*node, 0));
               !factor && view && view->fromnode->type_legacy == SH_NODE_FRESNEL &&
               !feeding_link(input_at(*view->fromnode, 0)))
      {
        /* A coat that only shows at the rim: the surface is what is under it. */
        const float ior = input_at(*view->fromnode, 0)
                              ->default_value_typed<bNodeSocketValueFloat>()
                              ->value;
        if (seen_fresnel(ior) < 0.5f) {
          std::reverse(shaders.begin(), shaders.end());
        }
      }
    }
    for (const bNodeSocket *in : shaders) {
      const int64_t size = path.size();
      if (const bNode *found = find_bsdf(in, path, wanted, depth + 1)) {
        return found;
      }
      path.resize(size);
    }
  }
  return nullptr;
}

const bNode *find_surface_bsdf(const bNodeSocket *surface, Vector<const bNode *> &r_group_path)
{
  for (const Bsdfs wanted : {Bsdfs::Principled, Bsdfs::Body, Bsdfs::Metal}) {
    r_group_path.clear();
    if (const bNode *found = find_bsdf(surface, r_group_path, wanted, 0)) {
      return found;
    }
  }
  r_group_path.clear();
  return nullptr;
}

const bNode *find_upstream_image_node(const bNodeSocket *socket)
{
  Vector<const bNodeSocket *> stack = {socket};
  Vector<const bNode *> visited;
  while (!stack.is_empty() && visited.size() < 256) {
    const bNodeLink *link = feeding_link(stack.pop_last());
    if (link == nullptr) {
      continue;
    }
    const bNode *node = link->fromnode;
    if (visited.contains(node)) {
      continue;
    }
    visited.append(node);
    if (node->type_legacy == SH_NODE_TEX_IMAGE && node->id) {
      return node;
    }
    if (ELEM(node->type_legacy, NODE_GROUP, NODE_CUSTOM_GROUP) && node->id) {
      const bNode *out = group_output_node(*reinterpret_cast<const bNodeTree *>(node->id));
      if (out) {
        if (const bNodeSocket *in = socket_by_identifier(out->inputs,
                                                         link->fromsock->identifier))
        {
          stack.append(in);
        }
      }
      continue;
    }
    for (const bNodeSocket &in : node->inputs) {
      stack.append(&in);
    }
  }
  return nullptr;
}

}  // namespace blender::io::web
