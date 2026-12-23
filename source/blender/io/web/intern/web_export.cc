/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 *
 * Scene to web page export. The scene goes into a glTF binary with real-time lights, the page is
 * the embedded viewer template with the settings filled in.
 *
 * Coordinates: every node gets `C * object_to_world`, where `C` turns Blender's Z-up into glTF's
 * Y-up, so mesh data can stay in Blender's local space. Lights and cameras point along their local
 * -Z axis in both conventions, so they need no extra correction.
 */

#include <cfloat>
#include <cmath>
#include <array>
#include <optional>
#include <sstream>

#include "BKE_attribute.hh"
#include "BKE_bvhutils.hh"
#include "BLI_color_types.hh"
#include "BLI_vector_set.hh"
#include "BKE_collection.hh"
#include "BKE_lib_id.hh"
#include "BKE_camera.h"
#include "BKE_context.hh"
#include "BKE_idprop.hh"
#include "BKE_image.hh"
#include "BKE_image_format.hh"
#include "BKE_appdir.hh"
#include "BKE_light.h"
#include "BKE_main.hh"
#include "BKE_material.hh"
#include "BKE_mesh.h"
#include "BKE_mesh.hh"
#include "BKE_node.hh"
#include "BKE_node_legacy_types.hh"
#include "BKE_object.hh"
#include "BKE_report.hh"
#include "BKE_scene.hh"

#include "BLI_array.hh"
#include "BLI_fileops.hh"
#include "BLI_listbase_iterator.hh"
#include "BLI_map.hh"
#include "BLI_math_color_c.hh"
#include "BLI_math_matrix.hh"
#include "BLI_math_quaternion.hh"
#include "BLI_math_vector.hh"
#include "BLI_ordered_edge.hh"
#include "BLI_kdopbvh.hh"
#include "BLI_path_utils.hh"
#include "BLI_rand.hh"
#include "BLI_string.hh"
#include "BLI_function_ref.hh"
#include "BLI_task.hh"
#include "BLI_utildefines.hh"

#include "DEG_depsgraph.hh"
#include "RE_pipeline.h"
#include "RNA_access.hh"
#include "RNA_path.hh"
#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "DNA_camera_types.h"
#include "DNA_curves_types.h"
#include "DNA_image_types.h"
#include "DNA_layer_types.h"
#include "DNA_light_types.h"
#include "DNA_material_types.h"
#include "DNA_mesh_types.h"
#include "DNA_node_types.h"
#include "DNA_object_types.h"
#include "DNA_packedFile_types.h"
#include "DNA_scene_types.h"
#include "DNA_world_types.h"

#include "ED_util.hh"

#include "IMB_colormanagement.hh"
#include "IMB_imbuf.hh"
#include "IMB_imbuf_types.hh"

#include "IO_web.hh"
#include "meshoptimizer.h"

#include <zlib.h>

#include "web_bake.hh"
#include "web_export.hh"
#include "web_glb.hh"
#include "web_lightmap.hh"

#include "CLG_log.h"

extern "C" {
extern int datatoc_viewer_html_size;
extern const char datatoc_viewer_html[];
}

namespace blender {

static CLG_LogRef LOG = {"io.web"};

namespace io::web {

/** The viewer page loads this release of its renderer from a public CDN. */
static const char *RENDERER_VERSION = "0.175.0";

/* -------------------------------------------------------------------- */
/** \name Files and images
 * \{ */

static bool read_file(const char *filepath, Vector<uint8_t> &r_data)
{
  if (!BLI_is_file(filepath)) {
    return false;
  }
  blender::fstream stream(filepath, std::ios::in | std::ios::binary);
  if (!stream) {
    return false;
  }
  std::stringstream buffer;
  buffer << stream.rdbuf();
  const std::string str = buffer.str();
  r_data = Vector<uint8_t>(
      Span<uint8_t>(reinterpret_cast<const uint8_t *>(str.data()), int64_t(str.size())));
  return true;
}

static bool write_file(const char *filepath, const Span<char> data)
{
  blender::fstream stream(filepath, std::ios::out | std::ios::binary | std::ios::trunc);
  if (!stream) {
    return false;
  }
  stream.write(data.data(), data.size());
  return bool(stream);
}

enum class ImageKind { Unknown, Png, Jpeg, Webp, Hdr, Exr, Light };

static ImageKind sniff_image(const Span<uint8_t> data)
{
  auto starts_with = [&](const char *magic, const int len) {
    return data.size() >= len && memcmp(data.data(), magic, len) == 0;
  };
  if (starts_with("\x89PNG", 4)) {
    return ImageKind::Png;
  }
  if (starts_with("\xFF\xD8\xFF", 3)) {
    return ImageKind::Jpeg;
  }
  if (starts_with("#?RADIANCE", 10) || starts_with("#?RGBE", 6)) {
    return ImageKind::Hdr;
  }
  if (starts_with("\x76\x2F\x31\x01", 4)) {
    return ImageKind::Exr;
  }
  if (starts_with("RIFF", 4) && data.size() > 12 && memcmp(data.data() + 8, "WEBP", 4) == 0) {
    return ImageKind::Webp;
  }
  if (starts_with("WLIT", 4)) {
    return ImageKind::Light;
  }
  return ImageKind::Unknown;
}

/** What each value in one plane adds to a guess from its neighbours, small numbers near zero. */
static void append_residuals(const Span<int> values, const int width, const bool two_bytes, Vector<uint8_t> &r_data)
{
  const int height = int(values.size() / width);
  const int64_t start = r_data.size();
  r_data.resize(start + values.size() * (two_bytes ? 2 : 1));
  uint8_t *low = r_data.data() + start;
  uint8_t *high = low + values.size();
  threading::parallel_for(IndexRange(height), 64, [&](const IndexRange rows) {
    for (const int64_t y : rows) {
      const int *row = &values[y * width];
      const int *above = y > 0 ? row - width : nullptr;
      for (int x = 0; x < width; x++) {
        const int left = x > 0 ? row[x - 1] : 0;
        const int up = above ? above[x] : 0;
        const int corner = above && x > 0 ? above[x - 1] : 0;
        const int guess = std::max(std::min(left, up),
                                   std::min(std::max(left, up), left + up - corner));
        const int d = row[x] - guess;
        const uint zigzag = (uint(d) << 1) ^ uint(d >> 31);
        low[y * width + x] = uint8_t(zigzag & 255);
        if (two_bytes) {
          high[y * width + x] = uint8_t((zigzag >> 8) & 255);
        }
      }
    }
  });
}

/**
 * Light for the page, about a fifth of a Radiance HDR: brightness in steps of 0.7% (a hundred to
 * the stop), red and blue relative to it at half the resolution, each as the difference from its
 * neighbours, and all of it deflated. `decodeLight` in the page reads it.
 */
static bool pack_light(const ImBuf &ibuf, Vector<uint8_t> &r_data)
{
  const float *px = ibuf.float_data();
  const int channels = ibuf.channels == 0 ? 4 : ibuf.channels;
  if (px == nullptr || channels < 3) {
    return false;
  }
  const int width = ibuf.x, height = ibuf.y;
  const auto color = [&](const int x, const int y) {
    const float *p = px + (int64_t(height - 1 - y) * width + x) * channels;
    return float3(std::max(p[0], 0.0f), std::max(p[1], 0.0f), std::max(p[2], 0.0f));
  };
  const float3 weights(0.2126f, 0.7152f, 0.0722f);
  Array<int> light(int64_t(width) * height);
  threading::parallel_for(IndexRange(height), 64, [&](const IndexRange rows) {
    for (const int64_t y : rows) {
      for (int x = 0; x < width; x++) {
        const float v = math::dot(color(x, int(y)), weights);
        light[y * width + x] = !(v > 6.2e-5f) ?
                                   0 :
                                   int(std::lround((std::log2(std::min(v, 60000.0f)) + 14.0f) *
                                                   100.0f));
      }
    }
  });
  const int half_width = (width + 1) / 2, half_height = (height + 1) / 2;
  Array<int> red(int64_t(half_width) * half_height), blue(red.size());
  threading::parallel_for(IndexRange(half_height), 32, [&](const IndexRange rows) {
    for (const int64_t y : rows) {
      for (int x = 0; x < half_width; x++) {
        float3 sum(0.0f);
        for (int v = int(y) * 2; v < std::min(int(y) * 2 + 2, height); v++) {
          for (int u = x * 2; u < std::min(x * 2 + 2, width); u++) {
            sum += color(u, v);
          }
        }
        const float total = math::dot(sum, weights);
        const auto share = [&](const float value) {
          const float s = total > 1e-7f ? value / total : 1.0f;
          return int(std::lround(std::sqrt(std::clamp(s / 16.0f, 0.0f, 1.0f)) * 255.0f));
        };
        red[y * half_width + x] = share(sum.x);
        blue[y * half_width + x] = share(sum.z);
      }
    }
  });

  Vector<uint8_t> raw;
  append_residuals(light, width, true, raw);
  append_residuals(red, half_width, true, raw);
  append_residuals(blue, half_width, true, raw);

  uLongf size = compressBound(uLong(raw.size()));
  r_data.resize(16 + int64_t(size));
  const uint32_t header[3] = {1, uint32_t(width), uint32_t(height)};
  memcpy(r_data.data(), "WLIT", 4);
  memcpy(r_data.data() + 4, header, 12);
  if (compress2(r_data.data() + 16, &size, raw.data(), uLong(raw.size()), 6) != Z_OK) {
    r_data.clear();
    return false;
  }
  r_data.resize(16 + int64_t(size));
  return true;
}

/** Encode an image buffer as PNG, JPEG, WebP or Radiance HDR bytes, through a temporary file. */
static ImageKind save_ibuf(ImBuf *ibuf, const ImageKind format, Vector<uint8_t> &r_data)
{
  if (format == ImageKind::Light) {
    return pack_light(*ibuf, r_data) ? ImageKind::Light : ImageKind::Unknown;
  }
  const bool webp = format == ImageKind::Webp;
  const bool hdr = format == ImageKind::Hdr;
  const bool jpeg = format == ImageKind::Jpeg;
  char temp_path[FILE_MAX];
  BLI_path_join(temp_path,
                sizeof(temp_path),
                BKE_tempdir_session(),
                hdr ? "web_tmp.hdr" : (jpeg ? "web_tmp.jpg" : (webp ? "web_tmp.webp" : "web_tmp.png")));

  ImageFormatData imf;
  BKE_image_format_init(&imf);
  imf.imtype = hdr ? R_IMF_IMTYPE_RADHDR : (jpeg ? R_IMF_IMTYPE_JPEG90 :
                                                (webp ? R_IMF_IMTYPE_WEBP : R_IMF_IMTYPE_PNG));
  imf.depth = hdr ? R_IMF_CHAN_DEPTH_32 : R_IMF_CHAN_DEPTH_8;
  imf.color_mode = (hdr || jpeg) ? ImColorMode::RGB : ImColorMode::RGBA;
  imf.quality = webp ? 84 : 88;
  const bool saved = BKE_imbuf_write_as(ibuf, temp_path, &imf, true);
  BKE_image_format_free(&imf);

  ImageKind kind = ImageKind::Unknown;
  if (saved && read_file(temp_path, r_data)) {
    kind = sniff_image(r_data);
  }
  BLI_delete(temp_path, false, false);
  return kind;
}

static const char *image_kind_mime(ImageKind kind);

/** The image's own file bytes (packed or on disk), when it has any. */
static ImageKind original_bytes(Main *bmain, Image *image, Vector<uint8_t> &r_data)
{
  if (const ImagePackedFile *ipf = static_cast<const ImagePackedFile *>(image->packedfiles.first())) {
    if (ipf->packedfile && ipf->packedfile->data) {
      r_data = Vector<uint8_t>(Span<uint8_t>(static_cast<const uint8_t *>(ipf->packedfile->data),
                                             ipf->packedfile->size));
      return sniff_image(r_data);
    }
  }
  else if (image->source == IMA_SRC_FILE) {
    char filepath[FILE_MAX];
    STRNCPY(filepath, image->filepath);
    BLI_path_abs(filepath, ID_BLEND_PATH(bmain, &image->id));
    if (read_file(filepath, r_data)) {
      return sniff_image(r_data);
    }
  }
  r_data.clear();
  return ImageKind::Unknown;
}

/**
 * Shallow bumps (wood grain) use a few of the 256 steps of a normal map, which compression takes for
 * noise and wipes out. Stretch them over the whole range.
 * \return how much steeper they are now.
 */
static float steepen_normals(ImBuf &ibuf, const bool is_data)
{
  const int64_t size = int64_t(ibuf.x) * ibuf.y;
  Array<float2> slopes(size);
  if (ibuf.float_data() && is_data && ibuf.channels >= 3) {
    const float *in = ibuf.float_data();
    for (const int64_t i : slopes.index_range()) {
      slopes[i] = float2(in[i * ibuf.channels], in[i * ibuf.channels + 1]) * 2.0f - 1.0f;
    }
  }
  if (ibuf.byte_data() == nullptr) {
    IMB_byte_from_float(&ibuf);
  }
  if (ibuf.byte_data() == nullptr) {
    return 1.0f;
  }
  if (!(ibuf.float_data() && is_data && ibuf.channels >= 3)) {
    const uint8_t *in = ibuf.byte_data();
    for (const int64_t i : slopes.index_range()) {
      slopes[i] = float2(in[i * 4], in[i * 4 + 1]) / 127.5f - 1.0f;
    }
  }
  Array<int64_t> counts(1024, 0);
  for (const float2 &slope : slopes) {
    counts[std::min(int(math::reduce_max(math::abs(slope)) * 1023.0f), 1023)]++;
  }
  /* The steepest bumps, without a few stray pixels. */
  int steepest = 1023;
  for (int64_t above = counts[1023]; steepest > 0 && above <= size / 10000; above += counts[steepest])
  {
    steepest--;
  }
  const float steeper = std::min(0.8f / (float(steepest + 1) / 1023.0f), 8.0f);
  if (steeper < 1.3f || steepest < 8) {
    return 1.0f;
  }
  uint8_t *out = ibuf.byte_data_for_write();
  for (const int64_t i : slopes.index_range()) {
    float2 slope = slopes[i] * steeper;
    const float length = math::length(slope);
    if (length > 0.99f) {
      slope *= 0.99f / length;
    }
    /* What is kept is x and y over z as it was; z was as good as 1. */
    const float z = std::sqrt(std::max(1.0f - math::length_squared(slope), 0.0f));
    out[i * 4] = uint8_t(std::clamp((slope.x * 0.5f + 0.5f) * 255.0f + 0.5f, 0.0f, 255.0f));
    out[i * 4 + 1] = uint8_t(std::clamp((slope.y * 0.5f + 0.5f) * 255.0f + 0.5f, 0.0f, 255.0f));
    out[i * 4 + 2] = uint8_t(std::clamp((z * 0.5f + 0.5f) * 255.0f + 0.5f, 0.0f, 255.0f));
  }
  IMB_free_float_pixels(&ibuf);
  return steeper;
}

/**
 * Bytes of an image made for the web: at most `max_size` pixels on its long side (0: no limit),
 * JPEG, or PNG when `keep_alpha`. A file already in that shape is used as it is; anything else is
 * scaled down and saved again. `hdr` keeps high dynamic range (Radiance HDR, or the original HDR
 * or EXR file) for world images. With `r_steeper` it is a normal map, see `steepen_normals`.
 */
static ImageKind web_image_bytes(Main *bmain,
                                 Image *image,
                                 const int max_size,
                                 const bool keep_alpha,
                                 const bool hdr,
                                 const bool compress,
                                 Vector<uint8_t> &r_data,
                                 float *r_steeper = nullptr)
{
  void *lock;
  ImBuf *ibuf = BKE_image_acquire_ibuf(image, nullptr, &lock);
  if (ibuf == nullptr) {
    BKE_image_release_ibuf(image, ibuf, lock);
    /* No pixels Blender can load: the file might still be one the browser reads. */
    const ImageKind kind = original_bytes(bmain, image, r_data);
    return (hdr || ELEM(kind, ImageKind::Png, ImageKind::Jpeg)) ? kind : ImageKind::Unknown;
  }
  const int long_side = std::max(ibuf->x, ibuf->y);
  const bool fits = max_size <= 0 || long_side <= max_size;

  if (fits) {
    const ImageKind kind = original_bytes(bmain, image, r_data);
    /* A PNG can be 16 bit and several times bigger than its pixels need: only keep small ones. */
    /* PNGs only where alpha needs them (and not 16 bit ones); everything else becomes JPEG. */
    const bool lean_png = kind == ImageKind::Png && keep_alpha &&
                          r_data.size() <= int64_t(ibuf->x) * ibuf->y * 4;
    /* JPEGs saved at top quality are several times bigger than the web needs: save them again. */
    const bool lean_jpeg = kind == ImageKind::Jpeg && !keep_alpha &&
                           r_data.size() <= int64_t(ibuf->x) * ibuf->y / 3;
    const bool lean = r_data.size() <= int64_t(ibuf->x) * ibuf->y / 8;
    const bool usable = hdr ? kind != ImageKind::Unknown && !compress :
                              (lean_jpeg || lean_png) && (lean || !compress);
    if (usable) {
      BKE_image_release_ibuf(image, ibuf, lock);
      return kind;
    }
  }

  ImBuf *copy = IMB_dupImBuf(ibuf);
  BKE_image_release_ibuf(image, ibuf, lock);
  if (copy == nullptr) {
    return ImageKind::Unknown;
  }
  if (!fits) {
    const float scale = float(max_size) / float(long_side);
    IMB_scale(copy,
              int2(std::max(1, int(copy->x * scale + 0.5f)), std::max(1, int(copy->y * scale + 0.5f))),
              IMBScaleFilter::Box,
              true);
  }
  if (r_steeper && compress) {
    *r_steeper = steepen_normals(
        *copy, IMB_colormanagement_space_name_is_data(image->colorspace_settings.name));
  }
  ImageKind kind = ImageKind::Unknown;
  if (compress) {
    if (hdr && copy->float_data() == nullptr) {
      IMB_float_from_byte(copy);
    }
    kind = save_ibuf(copy, hdr ? ImageKind::Light : ImageKind::Webp, r_data);
  }
  if (kind == ImageKind::Unknown) {
    kind = save_ibuf(
        copy, hdr ? ImageKind::Hdr : (keep_alpha ? ImageKind::Png : ImageKind::Jpeg), r_data);
  }
  IMB_freeImBuf(copy);
  return kind;
}

/**
 * Get the bytes of an image in a format the browser can load: the packed or original file when it
 * already is one, otherwise the pixels saved again (PNG, or Radiance HDR for `want_hdr`).
 */
[[maybe_unused]] static ImageKind image_file_bytes(Main *bmain,
                                  Image *image,
                                  const bool want_hdr,
                                  Vector<uint8_t> &r_data)
{
  auto usable = [&](const ImageKind kind) {
    return want_hdr ? kind != ImageKind::Unknown : ELEM(kind, ImageKind::Png, ImageKind::Jpeg);
  };

  if (const ImagePackedFile *ipf = static_cast<const ImagePackedFile *>(image->packedfiles.first())) {
    if (ipf->packedfile && ipf->packedfile->data) {
      const Span<uint8_t> data(static_cast<const uint8_t *>(ipf->packedfile->data),
                               ipf->packedfile->size);
      if (usable(sniff_image(data))) {
        r_data = Vector<uint8_t>(data);
        return sniff_image(data);
      }
    }
  }
  else if (image->source == IMA_SRC_FILE) {
    char filepath[FILE_MAX];
    STRNCPY(filepath, image->filepath);
    BLI_path_abs(filepath, ID_BLEND_PATH(bmain, &image->id));
    if (read_file(filepath, r_data) && usable(sniff_image(r_data))) {
      return sniff_image(r_data);
    }
  }

  /* Save the pixels again. */
  void *lock;
  ImBuf *ibuf = BKE_image_acquire_ibuf(image, nullptr, &lock);
  const ImageKind kind = ibuf ? save_ibuf(ibuf, want_hdr ? ImageKind::Hdr : ImageKind::Png, r_data) :
                               ImageKind::Unknown;
  BKE_image_release_ibuf(image, ibuf, lock);
  return kind;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Shader nodes
 * \{ */

static const bNodeSocket *find_input(const bNode &node, const StringRef name)
{
  for (const bNodeSocket &socket : node.inputs) {
    if (is_socket_named(socket, name)) {
      return &socket;
    }
  }
  return nullptr;
}

/** The link feeding an input, looking through reroutes. Null when unlinked or muted. */
static const bNodeLink *resolve_link(const bNodeSocket *socket)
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

/** The node feeding an input, looking through reroutes. Null when unlinked or muted. */
static const bNode *linked_node(const bNodeSocket *socket)
{
  const bNodeLink *link = resolve_link(socket);
  return link ? link->fromnode : nullptr;
}

static float input_float(const bNode &node, const StringRef name, const float fallback)
{
  const bNodeSocket *socket = find_input(node, name);
  if (socket == nullptr || socket->type != SOCK_FLOAT) {
    return fallback;
  }
  return socket->default_value_typed<bNodeSocketValueFloat>()->value;
}

static float4 input_color(const bNode &node, const StringRef name, const float4 fallback)
{
  const bNodeSocket *socket = find_input(node, name);
  if (socket == nullptr || socket->type != SOCK_RGBA) {
    return fallback;
  }
  return float4(socket->default_value_typed<bNodeSocketValueRGBA>()->value);
}

/** The Normal Map node of a shader; where normal maps are mixed, the one that counts most. */
static const bNode *normal_map_node(const bNode &shader)
{
  const bNode *node = linked_node(find_input(shader, "Normal"));
  if (node && node->type_legacy == SH_NODE_MIX) {
    const bNode *maps[2] = {nullptr, nullptr};
    for (const bNodeSocket &socket : node->inputs) {
      const bNode *from = linked_node(&socket);
      if (from && from->type_legacy == SH_NODE_NORMAL_MAP && !(socket.flag & SOCK_UNAVAIL)) {
        maps[STREQ(socket.name, "B") ? 1 : 0] = from;
      }
    }
    const bool second = maps[1] && (!maps[0] || input_float(*node, "Factor", 0.5f) > 0.5f);
    node = maps[second ? 1 : 0];
  }
  return node && node->type_legacy == SH_NODE_NORMAL_MAP ? node : nullptr;
}

/** The image of an Image Texture node feeding `name`, if any. */
static Image *input_image(const bNode &node, const StringRef name)
{
  const bNode *from = linked_node(find_input(node, name));
  if (from && from->type_legacy == SH_NODE_TEX_IMAGE && from->id) {
    return reinterpret_cast<Image *>(from->id);
  }
  return nullptr;
}

/** One channel of an image, feeding a float input. */
struct ChannelSource {
  Image *image = nullptr;
  int channel = 0;
  /** Through an Invert Color node: one minus the value. */
  bool invert = false;
};

/**
 * The image channel feeding a float input: an Image Texture's Color (its red channel) or Alpha,
 * or one output of a Separate Color (or old Separate RGB) node fed by an Image Texture.
 */
static std::optional<ChannelSource> input_channel(const bNode &node, const StringRef name)
{
  const bNodeLink *link = resolve_link(find_input(node, name));
  if (link == nullptr) {
    return std::nullopt;
  }
  const bNode *from = link->fromnode;
  if (from->type_legacy == SH_NODE_TEX_IMAGE && from->id) {
    return ChannelSource{reinterpret_cast<Image *>(from->id),
                         STREQ(link->fromsock->name, "Alpha") ? 3 : 0};
  }
  if (from->type_legacy == SH_NODE_INVERT && input_float(*from, "Fac", 1.0f) >= 0.999f) {
    std::optional<ChannelSource> inner = input_channel(*from, "Color");
    if (inner) {
      inner->invert = !inner->invert;
    }
    return inner;
  }
  if (ELEM(from->type_legacy, SH_NODE_SEPARATE_COLOR, SH_NODE_SEPRGB_LEGACY)) {
    int index = 0;
    for (const bNodeSocket &out : from->outputs) {
      if (&out == link->fromsock) {
        break;
      }
      index++;
    }
    const char *input = from->type_legacy == SH_NODE_SEPRGB_LEGACY ? "Image" : "Color";
    if (Image *image = input_image(*from, input)) {
      return ChannelSource{image, std::min(index, 2)};
    }
  }
  return std::nullopt;
}

/**
 * Read one channel of an image as linear 0..1 values. Colour (non-data) byte images are turned
 * from sRGB to linear, the way the renderer reads them.
 */
static bool read_channel(Image *image, const int channel, int2 &r_size, Array<float> &r_values)
{
  void *lock;
  ImBuf *ibuf = BKE_image_acquire_ibuf(image, nullptr, &lock);
  if (ibuf == nullptr || (!ibuf->float_buffer.data && !ibuf->byte_buffer.data)) {
    BKE_image_release_ibuf(image, ibuf, lock);
    return false;
  }
  r_size = int2(ibuf->x, ibuf->y);
  const int64_t count = int64_t(ibuf->x) * ibuf->y;
  r_values.reinitialize(count);
  if (ibuf->float_buffer.data) {
    const int channels = ibuf->channels ? ibuf->channels : 4;
    const int ch = std::min(channel, channels - 1);
    for (int64_t i = 0; i < count; i++) {
      r_values[i] = std::clamp(ibuf->float_buffer.data[i * channels + ch], 0.0f, 1.0f);
    }
  }
  else {
    const bool is_data = IMB_colormanagement_space_name_is_data(image->colorspace_settings.name);
    for (int64_t i = 0; i < count; i++) {
      const float v = ibuf->byte_buffer.data[i * 4 + channel] / 255.0f;
      r_values[i] = (is_data || channel == 3) ? v : srgb_to_linearrgb(v);
    }
  }
  BKE_image_release_ibuf(image, ibuf, lock);
  return true;
}

static const bNode *find_node(const bNodeTree &tree, const int type)
{
  for (const bNode &node : tree.nodes) {
    if (node.type_legacy == type && !(node.flag & NODE_MUTED)) {
      return &node;
    }
  }
  return nullptr;
}

/** The shader plugged into the active output's Surface, or else the first of `type` found. */
static const bNode *surface_shader(const bNodeTree &tree, const int output_type)
{
  for (const bNode &node : tree.nodes) {
    if (node.type_legacy == output_type && (node.flag & NODE_DO_OUTPUT)) {
      if (const bNode *shader = linked_node(find_input(node, "Surface"))) {
        return shader;
      }
    }
  }
  return nullptr;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Exporter
 * \{ */

/** Blender Z-up to glTF Y-up: (x, y, z) -> (x, z, -y). */
static float4x4 axis_conversion()
{
  float4x4 m = float4x4::identity();
  m[1] = float4(0.0f, 0.0f, -1.0f, 0.0f);
  m[2] = float4(0.0f, 1.0f, 0.0f, 0.0f);
  return m;
}

static float4x4 without_scale(float4x4 m)
{
  for (int i = 0; i < 3; i++) {
    const float3 axis = math::normalize(m[i].xyz());
    m[i] = float4(axis, 0.0f);
  }
  return m;
}

/** glTF node transform as translation, rotation and scale (animated nodes must not use a matrix). */
static void append_trs(DictionaryValue &node, const float4x4 &m)
{
  float3 loc, scale;
  math::Quaternion rot;
  math::to_loc_rot_scale<true>(m, loc, rot, scale);
  const float4 r(rot.x, rot.y, rot.z, rot.w);
  append_floats(node, "translation", Span<float>(&loc.x, 3));
  append_floats(node, "rotation", Span<float>(&r.x, 4));
  append_floats(node, "scale", Span<float>(&scale.x, 3));
}

/**
 * One material slot's faces, or the part of them where geometry attributes make the material
 * pick the same thing (one of several plank images, say).
 */
struct MaterialPart {
  const Material *material = nullptr;
  /** Empty for a whole slot. */
  AttributeValues values;
  uint64_t key = 0;
  int number = 0;
};

/**
 * The inputs of a material's surface shader that make its look: base colour, alpha, roughness,
 * metallic and the normal map's colour (null where missing), and the node groups entered.
 */
static const bNode *shader_inputs(const Material &ma,
                                  Vector<const bNodeSocket *> &r_sockets,
                                  Vector<const bNode *> &r_group_path)
{
  if (ma.nodetree == nullptr) {
    return nullptr;
  }
  const bNodeSocket *surface = nullptr;
  for (const bNode &node : ma.nodetree->nodes) {
    if (node.type_legacy == SH_NODE_OUTPUT_MATERIAL && (node.flag & NODE_DO_OUTPUT)) {
      surface = find_input(node, "Surface");
    }
  }
  const bNode *shader = find_surface_bsdf(surface, r_group_path);
  if (shader == nullptr) {
    return nullptr;
  }
  if (shader->type_legacy == SH_NODE_BSDF_PRINCIPLED) {
    for (const char *name : {"Base Color", "Alpha", "Roughness", "Metallic"}) {
      r_sockets.append(find_input(*shader, name));
    }
    const bNode *normal_map = normal_map_node(*shader);
    r_sockets.append(normal_map ? find_input(*normal_map, "Color") : nullptr);
    return shader;
  }
  if (shader->type_legacy == SH_NODE_BSDF_DIFFUSE) {
    r_sockets.append(find_input(*shader, "Color"));
    return shader;
  }
  if (is_metal_bsdf(*shader)) {
    r_sockets.append(find_input(
        *shader, shader->type_legacy == SH_NODE_BSDF_METALLIC ? "Base Color" : "Color"));
    r_sockets.append(find_input(*shader, "Roughness"));
    return shader;
  }
  if (shader->type_legacy == SH_NODE_BSDF_HAIR_PRINCIPLED) {
    r_sockets.append(find_input(*shader, "Color"));
    r_sockets.append(find_input(*shader, "Tint"));
    return shader;
  }
  if (shader->type_legacy == SH_NODE_BSDF_GLASS) {
    r_sockets.append(find_input(*shader, "Color"));
    r_sockets.append(find_input(*shader, "Roughness"));
    return shader;
  }
  return nullptr;
}

/**
 * The colour Cycles gives hair (Principled Hair BSDF): its absorption from melanin and tint, or
 * from a colour, turned back into the colour it reflects. A surface covered in fur looks this.
 */
struct HairColor {
  bool from_melanin = true;
  float3 melanin_sigma = float3(0.0f);
  float scale = 5.969f;

  float4 operator()(const float4 tint_or_color) const
  {
    float4 r(0.0f, 0.0f, 0.0f, 1.0f);
    for (int k = 0; k < 3; k++) {
      const float t = std::log(std::max(tint_or_color[k], 1e-4f)) / scale;
      const float sigma = (from_melanin ? melanin_sigma[k] : 0.0f) + t * t;
      r[k] = std::exp(-std::sqrt(sigma) * scale);
    }
    return r;
  }
};

static HairColor hair_color(const bNode &hair)
{
  HairColor h;
  const float x = std::clamp(input_float(hair, "Radial Roughness", 0.3f), 0.0f, 1.0f);
  h.scale = (((((0.245f * x) + 5.574f) * x - 10.73f) * x + 2.532f) * x - 0.215f) * x + 5.969f;
  const NodeShaderHairPrincipled *data = static_cast<const NodeShaderHairPrincipled *>(
      hair.storage);
  h.from_melanin = !data || data->parametrization != SHD_PRINCIPLED_HAIR_REFLECTANCE;
  const float melanin = -std::log(
      std::max(1.0f - std::clamp(input_float(hair, "Melanin", 0.8f), 0.0f, 1.0f), 1e-4f));
  const float redness = std::clamp(input_float(hair, "Melanin Redness", 1.0f), 0.0f, 1.0f);
  h.melanin_sigma = melanin * (1.0f - redness) * float3(0.506f, 0.841f, 1.653f) +
                    melanin * redness * float3(0.343f, 0.733f, 1.924f);
  return h;
}

/** An exported object whose transform is sampled over the frame range. */
struct AnimTrack {
  int node;
  bool unscaled;
  Vector<float4x4> samples;
};

struct CornerKey {
  int vert;
  float3 normal;
  float2 uv;
  float2 light_uv;

  uint64_t hash() const
  {
    return get_default_hash(
        get_default_hash(vert, normal.x, normal.y, normal.z, uv.x, uv.y), light_uv.x, light_uv.y);
  }
  friend bool operator==(const CornerKey &a, const CornerKey &b)
  {
    return a.vert == b.vert && a.normal == b.normal && a.uv == b.uv && a.light_uv == b.light_uv;
  }
};

class SceneExporter {
  Main *bmain_;
  Scene *scene_;
  Depsgraph *depsgraph_;
  const WebExportParams &params_;
  const Lightmap *lightmap_;
  const LightGroups &light_groups_;
  GlbBuilder glb_;
  const float4x4 to_gltf_ = axis_conversion();

  Map<std::string, int> mesh_cache_;
  Map<const Material *, int> material_cache_;
  Map<std::pair<const Material *, uint64_t>, int> material_part_cache_;
  /** Surfaces with fur on them (hair curves deformed onto them): the fur's material. */
  Map<const Object *, const Material *> fur_;
  /** Where each object that isn't a copy was written. */
  Map<const Object *, float4x4> written_;
  /** Keyed by image pointer, with the lowest bit set when the alpha is kept. */
  Map<std::pair<uintptr_t, int>, int> texture_cache_;
  /** How much steeper than the original the bumps of a normal map were saved. */
  Map<int, float> texture_steeper_;
  /** How many metres one unit of a material's texture coordinates covers, where it covers most. */
  Map<const Material *, float> material_metres_;
  /** The same for the material being written, 0 when not known. */
  float metres_ = 0.0f;
  /** Scattered copies of one mesh, drawn with GPU instancing: mesh index and shadow flag. */
  Map<std::pair<int, bool>, Vector<float4x4>> instance_groups_;
  Map<std::string, int> packed_cache_;
  Map<const Object *, AnimTrack> tracks_;
  int default_material_ = -1;

 public:
  int mesh_count = 0;
  int light_count = 0;
  bool has_camera = false;
  int animated_count = 0;
  int instance_count = 0;
  int simplified_count = 0;
  int64_t triangles_before = 0;
  int64_t triangles_after = 0;
  int shrunk_textures = 0;

  SceneExporter(Main *bmain,
                Scene *scene,
                Depsgraph *depsgraph,
                const WebExportParams &params,
                const Lightmap *lightmap,
                const LightGroups &light_groups)
      : bmain_(bmain), scene_(scene), depsgraph_(depsgraph), params_(params), lightmap_(lightmap), light_groups_(light_groups)
  {
    glb_.compress = params.compress;
  }

  DEGObjectIterSettings iter_settings() const
  {
    DEGObjectIterSettings settings{};
    settings.depsgraph = depsgraph_;
    settings.flags = DEG_ITER_OBJECT_FLAG_LINKED_DIRECTLY | DEG_ITER_OBJECT_FLAG_LINKED_VIA_SET |
                     DEG_ITER_OBJECT_FLAG_VISIBLE | DEG_ITER_OBJECT_FLAG_DUPLI;
    return settings;
  }

  Vector<uint8_t> export_scene()
  {
    DEGObjectIterSettings settings = this->iter_settings();

    /* Hair curves are too many to draw; the surface they grow on takes their colour. */
    DEG_OBJECT_ITER_BEGIN (&settings, object) {
      /* The original data: the evaluated one may be a mesh made from the curves. */
      const Object *orig = DEG_get_original(object);
      if (orig->type == OB_CURVES && orig->data) {
        const Curves *curves = reinterpret_cast<const Curves *>(orig->data);
        const Material *ma = BKE_object_material_get(const_cast<Object *>(orig), 1);
        if (curves->surface && ma) {
          fur_.add(curves->surface, ma);
        }
      }
    }
    DEG_OBJECT_ITER_END;

    if (params_.texture_density > 0.0f) {
      Map<const Mesh *, float> measured;
      DEG_OBJECT_ITER_BEGIN (&settings, object) {
        if (!ELEM(object->type, OB_LAMP, OB_CAMERA)) {
          this->measure_textures(*object, measured);
        }
      }
      DEG_OBJECT_ITER_END;
    }

    DEG_OBJECT_ITER_BEGIN (&settings, object) {
      if (params_.export_selected_objects &&
          !BKE_object_is_selected_with_group(object, data_.dupli_parent))
      {
        continue;
      }
      switch (object->type) {
        case OB_LAMP:
          this->add_light(*object);
          break;
        case OB_CAMERA:
          this->add_camera(*object);
          break;
        default:
          this->add_mesh_object(*object);
          break;
      }
    }
    DEG_OBJECT_ITER_END;

    this->write_instances();
    if (params_.export_animation) {
      this->sample_animation();
    }
    return glb_.finish();
  }

 private:
  /** \param unscaled: for lights and cameras, whose scale means nothing in glTF. */
  float4x4 node_matrix(const Object &object, const bool unscaled) const
  {
    const float4x4 &world = object.object_to_world();
    return to_gltf_ * (unscaled ? without_scale(world) : world);
  }

  std::shared_ptr<DictionaryValue> add_node(const Object &object, const bool unscaled)
  {
    std::shared_ptr<DictionaryValue> node = glb_.nodes->append_dict();
    node->append_str("name", object.id.name + 2);
    append_trs(*node, this->node_matrix(object, unscaled));
    /* Instances are not sampled for animation (they have no stable identity). */
    if (!(object.base_flag & BASE_FROM_DUPLI)) {
      tracks_.add(DEG_get_original(&object),
                  AnimTrack{int(glb_.nodes->elements().size()) - 1, unscaled, {}});
    }
    return node;
  }

  /**
   * Evaluate every frame of the scene range, record the objects' transforms and write a glTF
   * animation for the ones that move. Keyframes, constraints, parents and drivers all count, as
   * the evaluated transform is sampled.
   */
  void sample_animation()
  {
    const int start = scene_->r.sfra;
    const int end = std::min(scene_->r.efra, start + 3000);
    if (tracks_.is_empty() || end <= start) {
      return;
    }
    const float fps = float(scene_->r.frs_sec) / scene_->r.frs_sec_base;
    const float current = float(scene_->r.cfra);
    DEGObjectIterSettings settings = this->iter_settings();

    Vector<float> times;
    for (int frame = start; frame <= end; frame++) {
      DEG_evaluate_on_framechange(depsgraph_, float(frame));
      times.append(float(frame - start) / fps);
      DEG_OBJECT_ITER_BEGIN (&settings, object) {
        if (object->base_flag & BASE_FROM_DUPLI) {
          continue;
        }
        if (AnimTrack *track = tracks_.lookup_ptr(DEG_get_original(object))) {
          track->samples.append(this->node_matrix(*object, track->unscaled));
        }
      }
      DEG_OBJECT_ITER_END;
    }
    DEG_evaluate_on_framechange(depsgraph_, current);

    std::shared_ptr<ArrayValue> samplers = std::make_shared<ArrayValue>();
    std::shared_ptr<ArrayValue> channels = std::make_shared<ArrayValue>();
    int time_accessor = -1;

    for (const AnimTrack &track : tracks_.values()) {
      if (track.samples.size() != times.size()) {
        continue; /* Hidden on some frames. */
      }
      bool moves = false;
      for (const float4x4 &m : track.samples) {
        for (int i = 0; i < 16 && !moves; i++) {
          moves = std::abs(m.base_ptr()[i] - track.samples[0].base_ptr()[i]) > 1e-5f;
        }
      }
      if (!moves) {
        continue;
      }
      if (time_accessor == -1) {
        time_accessor = glb_.add_accessor(GlbBuilder::bytes(times.as_span()),
                                          GltfComponent::Float,
                                          int(times.size()),
                                          "SCALAR",
                                          GltfTarget::None,
                                          Span<float>(&times.first(), 1),
                                          Span<float>(&times.last(), 1));
      }
      Vector<float3> locs, scales;
      Vector<float4> rots;
      for (const float4x4 &m : track.samples) {
        float3 loc, scale;
        math::Quaternion q;
        math::to_loc_rot_scale<true>(m, loc, q, scale);
        float4 r(q.x, q.y, q.z, q.w);
        /* Stay in one hemisphere so the interpolation takes the short way round. */
        if (!rots.is_empty() && math::dot(rots.last(), r) < 0.0f) {
          r = -r;
        }
        locs.append(loc);
        rots.append(r);
        scales.append(scale);
      }
      auto add_channel = [&](const char *path, const Span<uint8_t> data, const char *type) {
        const int output = glb_.add_accessor(
            data, GltfComponent::Float, int(times.size()), type, GltfTarget::None);
        std::shared_ptr<DictionaryValue> sampler = samplers->append_dict();
        sampler->append_int("input", time_accessor);
        sampler->append_int("output", output);
        sampler->append_str("interpolation", "LINEAR");
        std::shared_ptr<DictionaryValue> channel = channels->append_dict();
        channel->append_int("sampler", int(samplers->elements().size()) - 1);
        std::shared_ptr<DictionaryValue> target = channel->append_dict("target");
        target->append_int("node", track.node);
        target->append_str("path", path);
      };
      add_channel("translation", GlbBuilder::bytes(locs.as_span()), "VEC3");
      add_channel("rotation", GlbBuilder::bytes(rots.as_span()), "VEC4");
      add_channel("scale", GlbBuilder::bytes(scales.as_span()), "VEC3");
      animated_count++;
    }

    if (!channels->elements().is_empty()) {
      std::shared_ptr<DictionaryValue> animation = glb_.animations->append_dict();
      animation->append_str("name", scene_->id.name + 2);
      animation->append("samplers", samplers);
      animation->append("channels", channels);
    }
  }

  /** Extras shared by every node: the object name and the "web_info" text for the info card. */
  static std::shared_ptr<DictionaryValue> add_extras(DictionaryValue &node, const Object &object)
  {
    std::shared_ptr<DictionaryValue> extras = node.append_dict("extras");
    extras->append_str("blenderName", object.id.name + 2);
    /* Only a real property group: copies made for instancing may carry none. */
    const IDProperty *info = (object.id.properties && object.id.properties->type == IDP_GROUP) ?
                                 IDP_GetPropertyTypeFromGroup(
                                                        object.id.properties, "web_info", IDP_STRING) :
                                                    nullptr;
    if (info) {
      extras->append_str("info", IDP_string_get(info));
    }
    return extras;
  }

  void add_light(const Object &object)
  {
    const Light &light = *reinterpret_cast<const Light *>(object.data);
    const LampShader shader = lamp_shader(light);
    if (math::is_zero(shader.factor)) {
      return;
    }
    /* Colour up to 1, the rest is power. */
    float3 color = BKE_light_color(light) * shader.factor;
    float exposure = std::pow(2.0f, light.exposure);
    if (const float brightest = math::reduce_max(color); brightest > 1.0f) {
      color /= brightest;
      exposure *= brightest;
    }

    std::shared_ptr<DictionaryValue> node = this->add_node(object, true);
    std::shared_ptr<DictionaryValue> extras = add_extras(*node, object);
    extras->append_bool("castShadow", (light.mode & LA_SHADOW) != 0);
    if (ELEM(light.type, LA_LOCAL, LA_SPOT) && light.radius > 0.0f) {
      extras->append_double(
          "radius",
          light.radius * math::reduce_max(math::to_scale(object.object_to_world())));
    }
    extras->append_int("lightGroup", light_groups_.of_lamp(*DEG_get_original(&object)));
    if ((object.visibility_flag & OB_HIDE_GLOSSY) || light.spec_fac <= 0.0f) {
      extras->append_bool("reflected", false);
    }

    if (light.type == LA_AREA) {
      /* Not in glTF: the viewer makes a rectangular area light from these. Luminance is the
       * power over the emitting area and pi, for a one-sided Lambertian emitter. */
      const float3 scale = math::to_scale(object.object_to_world());
      const bool square = ELEM(light.area_shape, LA_AREA_SQUARE, LA_AREA_DISK);
      const float width = light.area_size * scale.x;
      const float height = (square ? light.area_size : light.area_sizey) * scale.y;
      float area = width * height;
      if (ELEM(light.area_shape, LA_AREA_DISK, LA_AREA_ELLIPSE)) {
        area *= float(M_PI) / 4.0f;
      }
      std::shared_ptr<DictionaryValue> area_light = extras->append_dict("areaLight");
      append_floats(*area_light, "color", Span<float>(&color.x, 3));
      area_light->append_double("intensity",
                                light.energy * exposure / (float(M_PI) * std::max(area, 1e-6f)));
      area_light->append_double("width", width);
      area_light->append_double("height", height);
      light_count++;
      return;
    }

    std::shared_ptr<DictionaryValue> gltf_light = glb_.lights->append_dict();
    gltf_light->append_str("name", object.id.name + 2);
    append_floats(*gltf_light, "color", Span<float>(&color.x, 3));
    if (light.type == LA_SUN) {
      gltf_light->append_str("type", "directional");
      /* Irradiance stays as is (W/m^2 read as lux, the scale the viewer expects). */
      gltf_light->append_double("intensity", light.energy * exposure);
    }
    else {
      /* Point and spot power spread over the sphere: W / (4 pi), the viewer's candela scale. */
      gltf_light->append_double("intensity", light.energy * exposure / (4.0f * float(M_PI)));
      if (light.type == LA_SPOT) {
        gltf_light->append_str("type", "spot");
        std::shared_ptr<DictionaryValue> spot = gltf_light->append_dict("spot");
        const float outer = light.spotsize * 0.5f;
        spot->append_double("outerConeAngle", outer);
        spot->append_double("innerConeAngle", outer * (1.0f - light.spotblend));
      }
      else if (shader.outer_angle > 0.0f) {
        gltf_light->append_str("type", "spot");
        std::shared_ptr<DictionaryValue> spot = gltf_light->append_dict("spot");
        spot->append_double("outerConeAngle", shader.outer_angle);
        spot->append_double("innerConeAngle", shader.inner_angle);
      }
      else {
        gltf_light->append_str("type", "point");
      }
    }
    node->append_dict("extensions")
        ->append_dict("KHR_lights_punctual")
        ->append_int("light", int(glb_.lights->elements().size()) - 1);
    light_count++;
  }

  void add_camera(const Object &object)
  {
    /* Only the scene camera: the viewer starts from it. */
    if (has_camera || scene_->camera == nullptr ||
        DEG_get_original(&object) != DEG_get_original(scene_->camera))
    {
      return;
    }
    const Camera &cam = *reinterpret_cast<const Camera *>(object.data);
    if (cam.type != CAM_PERSP) {
      return;
    }
    const RenderData &rd = scene_->r;
    const float size_x = rd.xsch * rd.xasp;
    const float size_y = rd.ysch * rd.yasp;
    const float aspect = size_x / std::max(size_y, 1.0f);
    const float sensor = BKE_camera_sensor_size(cam.sensor_fit, cam.sensor_x, cam.sensor_y);
    const int fit = BKE_camera_sensor_fit(cam.sensor_fit, size_x, size_y);
    float yfov = 2.0f * std::atan(sensor / (2.0f * cam.lens));
    if (fit == CAMERA_SENSOR_FIT_HOR) {
      yfov = 2.0f * std::atan(std::tan(yfov * 0.5f) / aspect);
    }

    std::shared_ptr<DictionaryValue> gltf_cam = glb_.cameras->append_dict();
    gltf_cam->append_str("type", "perspective");
    std::shared_ptr<DictionaryValue> persp = gltf_cam->append_dict("perspective");
    persp->append_double("yfov", yfov);
    persp->append_double("aspectRatio", aspect);
    persp->append_double("znear", std::max(cam.clip_start, 1e-4f));
    persp->append_double("zfar", std::max(cam.clip_end, cam.clip_start + 1.0f));

    std::shared_ptr<DictionaryValue> node = this->add_node(object, true);
    std::shared_ptr<DictionaryValue> extras = add_extras(*node, object);
    if (cam.shiftx != 0.0f || cam.shifty != 0.0f) {
      /* Lens shift as an offset in normalized device coordinates (-1..1 across the frame).
       * Blender measures it in the fitted sensor side. */
      const bool horizontal = fit == CAMERA_SENSOR_FIT_HOR;
      std::shared_ptr<ArrayValue> shift = extras->append_array("lensShift");
      shift->append_double(2.0f * cam.shiftx * (horizontal ? 1.0f : 1.0f / aspect));
      shift->append_double(2.0f * cam.shifty * (horizontal ? aspect : 1.0f));
    }
    node->append_int("camera", int(glb_.cameras->elements().size()) - 1);
    has_camera = true;
  }

  void add_mesh_object(Object &object)
  {
    Object *ob_eval = DEG_get_evaluated(depsgraph_, &object);
    const Mesh *mesh = BKE_object_get_evaluated_mesh(ob_eval);
    if (mesh == nullptr || mesh->corner_tris().is_empty()) {
      return;
    }
    /* Curves and text come twice: as themselves, and once more as the mesh made from them. */
    if (object.base_flag & BASE_FROM_DUPLI) {
      const float4x4 *written = written_.lookup_ptr(DEG_get_original(&object));
      if (written && math::is_equal(*written, object.object_to_world(), 1e-5f)) {
        return;
      }
    }
    else {
      written_.add_overwrite(DEG_get_original(&object), object.object_to_world());
    }

    const int mat_count = std::max(BKE_object_material_count_eval(ob_eval), 1);
    Vector<const Material *> materials;
    const Material *fur = fur_.lookup_default(DEG_get_original(&object), nullptr);
    for (int i = 0; i < mat_count; i++) {
      materials.append(fur ? fur : BKE_object_material_get_eval(ob_eval, short(i + 1)));
    }

    /* Baked surfaces have atlas UVs of their own. */
    Span<float2> light_uvs;
    if (lightmap_ && !(object.base_flag & BASE_FROM_DUPLI)) {
      if (const Array<float2> *uvs = lightmap_->corner_uvs.lookup_ptr(DEG_get_original(&object))) {
        if (uvs->size() == mesh->corners_num) {
          light_uvs = *uvs;
        }
      }
    }

    const SurfaceLight *surface_light =
        lightmap_ && light_uvs.is_empty() && !(object.base_flag & BASE_FROM_DUPLI) ?
            lightmap_->surface_light.lookup_ptr(DEG_get_original(&object)) :
            nullptr;

    /* Instances share their glTF mesh. */
    std::stringstream key;
    key << static_cast<const void *>(mesh);
    for (const Material *ma : materials) {
      key << ":" << static_cast<const void *>(ma);
    }
    if (!light_uvs.is_empty() || surface_light) {
      key << ":lightmap:" << static_cast<const void *>(&object);
    }
    int mesh_index = mesh_cache_.lookup_default(key.str(), -1);
    if (mesh_index == -1) {
      mesh_index = this->add_mesh(*mesh,
                                  materials,
                                  object.id.name + 2,
                                  math::reduce_max(math::to_scale(object.object_to_world())),
                                  light_uvs,
                                  surface_light,
                                  object.object_to_world());
      if (mesh_index == -1) {
        return;
      }
      mesh_cache_.add(key.str(), mesh_index);
    }

    const bool cast_shadow = !(object.visibility_flag & OB_HIDE_SHADOW);
    if (params_.use_instancing && (object.base_flag & BASE_FROM_DUPLI)) {
      /* Scattered copies (geometry nodes, particles, collection instances) become one instanced
       * draw per mesh instead of a node each. */
      instance_groups_.lookup_or_add_default({mesh_index, cast_shadow})
          .append(this->node_matrix(object, false));
      instance_count++;
      return;
    }

    std::shared_ptr<DictionaryValue> node = this->add_node(object, false);
    node->append_int("mesh", mesh_index);
    std::shared_ptr<DictionaryValue> extras = add_extras(*node, object);
    extras->append_bool("castShadow", cast_shadow);
    if (!light_uvs.is_empty()) {
      extras->append_bool("lightmap", true);
    }
    if (lightmap_) {
      if (surface_light && lightmap_->surface_has_suns) {
        extras->append_bool("sunBaked", true);
      }
      /* The measured light around it, with the normal in glTF's axes. */
      const auto append_light = [&](const char *name, const Array<float3> *light) {
        if (light == nullptr) {
          return;
        }
        Array<float3> turned = *light;
        for (int64_t i = 0; i + 3 < turned.size(); i += 4) {
          turned[i + 2] = (*light)[i + 3];
          turned[i + 3] = -(*light)[i + 2];
        }
        append_floats(*extras, name, Span<float>(&turned[0].x, turned.size() * 3));
      };
      const Object *original = DEG_get_original(&object);
      append_light("propLight", lightmap_->prop_light.lookup_ptr(original));
      append_light("backLight", lightmap_->back_light.lookup_ptr(original));
    }
    mesh_count++;
  }

  /** One node per instanced mesh, with every copy's transform (EXT_mesh_gpu_instancing). */
  void write_instances()
  {
    for (const auto item : instance_groups_.items()) {
      const int mesh_index = item.key.first;
      const Span<float4x4> matrices = item.value;
      std::shared_ptr<DictionaryValue> node = glb_.nodes->append_dict();
      node->append_int("mesh", mesh_index);
      node->append_dict("extras")->append_bool("castShadow", item.key.second);
      if (matrices.size() == 1) {
        append_trs(*node, matrices[0]);
        continue;
      }
      Vector<float3> locs, scales;
      Vector<float4> rots;
      for (const float4x4 &m : matrices) {
        float3 loc, scale;
        math::Quaternion q;
        math::to_loc_rot_scale<true>(m, loc, q, scale);
        locs.append(loc);
        rots.append(float4(q.x, q.y, q.z, q.w));
        scales.append(scale);
      }
      const int count = int(matrices.size());
      std::shared_ptr<DictionaryValue> attrs = node->append_dict("extensions")
                                                   ->append_dict("EXT_mesh_gpu_instancing")
                                                   ->append_dict("attributes");
      attrs->append_int("TRANSLATION",
                        glb_.add_accessor(GlbBuilder::bytes(locs.as_span()),
                                          GltfComponent::Float, count, "VEC3", GltfTarget::None));
      attrs->append_int("ROTATION",
                        glb_.add_accessor(GlbBuilder::bytes(rots.as_span()),
                                          GltfComponent::Float, count, "VEC4", GltfTarget::None));
      attrs->append_int("SCALE",
                        glb_.add_accessor(GlbBuilder::bytes(scales.as_span()),
                                          GltfComponent::Float, count, "VEC3", GltfTarget::None));
      glb_.use_extension("EXT_mesh_gpu_instancing");
    }
  }

  /** Hard edges give shapes their look and textures their seams: neither may go. */
  static Array<uint8_t> protected_vertices(const Span<float3> positions,
                                           const Span<float3> normals,
                                           const Span<float2> uvs,
                                           const Span<float2> light_uvs)
  {
    Array<uint8_t> flags(positions.size(), 0);
    Map<float3, int> first;
    for (const int i : positions.index_range()) {
      const int other = first.lookup_or_add(positions[i], i);
      if (other != i && (math::dot(normals[i], normals[other]) < 0.985f ||
                         (!uvs.is_empty() && uvs[i] != uvs[other]) ||
                         (!light_uvs.is_empty() && light_uvs[i] != light_uvs[other])))
      {
        flags[i] = flags[other] = meshopt_SimplifyVertex_Protect;
      }
    }
    return flags;
  }

  /**
   * How far the surface of each separate closed piece may move without ruining it, relative to
   * `extent`: a good third of its thickness. Wires, wicker and small screws are thinner than what
   * the mesh they are part of allows. Per vertex, steps of two; 0 for everything thick or open.
   */
  static Array<float> thin_piece_limits(const Span<Vector<uint32_t>> indices,
                                        const Span<float3> positions,
                                        const float extent,
                                        const float thick)
  {
    Array<int> parent(positions.size());
    Map<float3, int> first;
    for (const int i : positions.index_range()) {
      parent[i] = first.lookup_or_add(positions[i], i);
    }
    const auto root = [&](int i) {
      while (parent[i] != i) {
        parent[i] = parent[parent[i]];
        i = parent[i];
      }
      return i;
    };
    for (const Vector<uint32_t> &list : indices) {
      for (int64_t i = 0; i + 2 < list.size(); i += 3) {
        const int a = root(list[i]);
        parent[root(list[i + 1])] = a;
        parent[root(list[i + 2])] = a;
      }
    }
    struct Piece {
      double area = 0.0, volume = 0.0;
      /* All faces added up, which is nothing for a closed surface. */
      double3 facing = double3(0.0);
    };
    Map<int, Piece> pieces;
    for (const Vector<uint32_t> &list : indices) {
      for (int64_t i = 0; i + 2 < list.size(); i += 3) {
        const int piece = root(list[i]);
        const double3 from = double3(positions[piece]);
        const double3 a = double3(positions[list[i]]) - from;
        const double3 b = double3(positions[list[i + 1]]) - from;
        const double3 c = double3(positions[list[i + 2]]) - from;
        const double3 cross = math::cross(b - a, c - a);
        Piece &sum = pieces.lookup_or_add_default(piece);
        sum.area += math::length(cross) * 0.5;
        sum.facing += cross * 0.5;
        sum.volume += math::dot(a, cross) / 6.0;
      }
    }
    Array<float> limits(positions.size(), 0.0f);
    for (const int i : positions.index_range()) {
      const Piece *piece = pieces.lookup_ptr(root(i));
      if (piece == nullptr || piece->area <= 0.0 ||
          math::length(piece->facing) > piece->area * 0.01)
      {
        continue;
      }
      /* The radius of a wire, the thickness of a sheet. */
      const float radius = float(2.0 * std::abs(piece->volume) / piece->area) / extent;
      const float limit = std::max(radius * 0.6f, 1e-5f);
      if (limit < thick) {
        limits[i] = thick * std::exp2(std::floor(std::log2(limit / thick)));
      }
    }
    return limits;
  }

  /**
   * Simplify as far as nobody can tell: surfaces move by at most `deviation`, textures shift by a
   * pixel or two and normals turn by about `turns` (per list of indices, in radians) at most.
   * Above `max_triangles` in all it goes on, by up to 0.5% of the size of the mesh, so fine shapes
   * (grilles, lettering) stay. Where hard edges keep it far above that, they may go as well. Thin
   * pieces never move by more than they can take, even if that leaves more triangles.
   * \return whether it had to go on.
   */
  static bool simplify_unseen(MutableSpan<Vector<uint32_t>> indices,
                              const Span<float> turns,
                              const Span<float3> positions,
                              const Span<float3> normals,
                              const Span<float2> uvs,
                              const Span<float2> light_uvs,
                              const Span<Vector<float3>> lights,
                              const float deviation,
                              const int max_triangles)
  {
    const float extent = meshopt_simplifyScale(
        &positions[0].x, positions.size(), sizeof(float3));
    if (extent <= 0.0f) {
      return false;
    }
    /* Attributes count relative to the size of the mesh, like positions. */
    const float limit = deviation / extent;
    Vector<float> weights(3, 0.0f);
    if (!uvs.is_empty()) {
      weights.append_n_times(limit * 1024.0f, 2);
    }
    if (!light_uvs.is_empty()) {
      weights.append_n_times(limit * 4096.0f, 2);
    }
    /* Shadows on flat surfaces need vertices as well: a sixth of a stop. */
    weights.append_n_times(limit * 6.0f, lights.size());
    const int width = int(weights.size());
    Array<float> attributes(positions.size() * width);
    for (const int64_t i : positions.index_range()) {
      float *a = &attributes[i * width];
      for (int k = 0; k < 3; k++) {
        *a++ = normals[i][k];
      }
      if (!uvs.is_empty()) {
        *a++ = uvs[i].x;
        *a++ = uvs[i].y;
      }
      if (!light_uvs.is_empty()) {
        *a++ = light_uvs[i].x;
        *a++ = light_uvs[i].y;
      }
      for (const Vector<float3> &light : lights) {
        *a++ = light[i].y;
      }
    }
    Array<uint8_t> flags = protected_vertices(positions, normals, uvs, light_uvs);
    const float most = std::max(limit, 0.005f);
    const Array<float> thin = thin_piece_limits(indices, positions, extent, most);
    const auto simplify = [&](const double ratio, const float error) {
      /* Pieces that can take the same go together. */
      struct Part {
        int slot;
        float error;
        Vector<uint32_t> list;
      };
      Vector<Part> parts;
      for (const int slot : indices.index_range()) {
        if (indices[slot].size() < 300) {
          continue;
        }
        Map<float, int> known;
        for (int64_t i = 0; i + 2 < indices[slot].size(); i += 3) {
          const float own = thin[indices[slot][i]];
          const int part = known.lookup_or_add_cb(own > 0.0f ? std::min(own, error) : error, [&]() {
            parts.append({slot, own > 0.0f ? std::min(own, error) : error, {}});
            return int(parts.size()) - 1;
          });
          parts[part].list.extend(indices[slot].as_span().slice(i, 3));
        }
      }
      threading::parallel_for(parts.index_range(), 1, [&](const IndexRange range) {
        for (const int i : range) {
          Part &part = parts[i];
          Vector<float> part_weights = weights;
          /* Nobody sees the shading of a wire: with its shape, it may lose its roundness. */
          part_weights[0] = part_weights[1] = part_weights[2] = limit / turns[part.slot];
          for (float &weight : part_weights) {
            weight *= part.error / error;
          }
          if (error > limit && part.error < error) {
            part_weights[0] = part_weights[1] = part_weights[2] = part.error / 0.8f;
          }
          Vector<uint32_t> out(part.list.size());
          const size_t n = meshopt_simplifyWithAttributes(
              out.data(),
              part.list.data(),
              part.list.size(),
              &positions[0].x,
              positions.size(),
              sizeof(float3),
              attributes.data(),
              sizeof(float) * width,
              part_weights.data(),
              width,
              flags.data(),
              std::max<size_t>(size_t(part.list.size() * ratio) / 3 * 3, 3),
              part.error,
              meshopt_SimplifyPermissive | meshopt_SimplifyPrune,
              nullptr);
          if (n > 0) {
            out.resize(int64_t(n));
            part.list = std::move(out);
          }
        }
      });
      for (const int slot : indices.index_range()) {
        if (indices[slot].size() >= 300) {
          indices[slot].clear();
        }
      }
      for (const Part &part : parts) {
        indices[part.slot].extend(part.list);
      }
    };
    simplify(0.0, limit);

    int64_t total = 0;
    for (const Vector<uint32_t> &list : indices) {
      total += list.size() / 3;
    }
    if (max_triangles <= 0 || total <= max_triangles) {
      return false;
    }
    simplify(double(max_triangles) / double(total), most);
    total = 0;
    for (const Vector<uint32_t> &list : indices) {
      total += list.size() / 3;
    }
    if (total > int64_t(max_triangles) * 2) {
      flags.fill(0);
      simplify(double(max_triangles) / double(total), most);
    }
    return true;
  }

  /** A mesh as it may look from further away: other triangles between the same vertices. */
  struct CoarserTriangles {
    Vector<uint32_t> indices;
    /** How far surfaces moved, in the mesh's own space. */
    float deviation;
  };

  /**
   * How much of the surface is wide faces whose shading isn't their own, 0 to 1. It grows when small
   * bevels go: their soft shading then stretches over the flat faces next to them. On faces narrower
   * than `width` nobody can tell.
   */
  static float wrongly_shaded(const Span<uint32_t> triangles,
                              const Span<float3> positions,
                              const Span<float3> normals,
                              const float width)
  {
    double wrong = 0.0, total = 0.0;
    for (int64_t i = 0; i + 2 < triangles.size(); i += 3) {
      const float3 &a = positions[triangles[i]];
      const float3 &b = positions[triangles[i + 1]];
      const float3 &c = positions[triangles[i + 2]];
      const float3 cross = math::cross(b - a, c - a);
      const float area = math::length(cross);
      const float longest = std::max(
          {math::distance(a, b), math::distance(b, c), math::distance(c, a)});
      total += area;
      if (area <= width * longest) {
        continue;
      }
      float worst = 1.0f;
      for (int k = 0; k < 3; k++) {
        worst = std::min(worst, math::dot(cross, normals[triangles[i + k]]) / area);
      }
      if (worst < 0.94f) {
        wrong += area;
      }
    }
    return total > 0.0 ? float(wrong / total) : 0.0f;
  }

  /**
   * Coarser versions of dense triangles, for the page to pick from by how large things are on
   * screen. A version that saves little is left out.
   */
  static Vector<CoarserTriangles> coarser_triangles(const Span<uint32_t> triangles,
                                                    const Span<float3> positions,
                                                    const Span<float3> normals,
                                                    const Span<float2> uvs,
                                                    const Span<Vector<float3>> lights,
                                                    const Span<float> deviations)
  {
    Vector<CoarserTriangles> versions;
    const float extent = meshopt_simplifyScale(
        &positions[0].x, positions.size(), sizeof(float3));
    if (triangles.size() < 2000 * 3 || extent <= 0.0f) {
      return versions;
    }
    const int width = 3 + (uvs.is_empty() ? 0 : 2) + int(lights.size());
    Array<float> attributes(positions.size() * width);
    for (const int64_t i : positions.index_range()) {
      float *a = &attributes[i * width];
      for (int k = 0; k < 3; k++) {
        *a++ = normals[i][k];
      }
      if (!uvs.is_empty()) {
        *a++ = uvs[i].x;
        *a++ = uvs[i].y;
      }
      for (const Vector<float3> &light : lights) {
        *a++ = light[i].y;
      }
    }
    const Array<uint8_t> flags = protected_vertices(positions, normals, uvs, {});
    Span<uint32_t> last = triangles;
    for (const float deviation : deviations) {
      const float limit = deviation / extent;
      /* Up to about 6 degrees, 8 pixels of a texture and half a stop. */
      Vector<float> weights(3, limit * 10.0f);
      if (!uvs.is_empty()) {
        weights.append_n_times(limit * 128.0f, 2);
      }
      weights.append_n_times(limit * 2.0f, lights.size());
      Vector<uint32_t> out(last.size());
      const size_t n = meshopt_simplifyWithAttributes(
          out.data(),
          last.data(),
          last.size(),
          &positions[0].x,
          positions.size(),
          sizeof(float3),
          attributes.data(),
          sizeof(float) * width,
          weights.data(),
          width,
          flags.data(),
          /* Leaves, grass and wicker are all thin: they would be gone altogether. */
          last.size() / 12 * 3,
          limit,
          meshopt_SimplifyPermissive,
          nullptr);
      if (n == 0 || double(n) > double(last.size()) * 0.6) {
        continue;
      }
      out.resize(int64_t(n));
      const float width = deviation * 5.0f;
      if (wrongly_shaded(out, positions, normals, width) >
          wrongly_shaded(triangles, positions, normals, width) + 0.05f)
      {
        break;
      }
      meshopt_optimizeVertexCache(out.data(), out.data(), out.size(), positions.size());
      versions.append({std::move(out), deviation});
      last = versions.last().indices;
      if (last.size() < 500 * 3) {
        break;
      }
    }
    return versions;
  }

  /** How far normals may turn on a material: mirror-like ones show the slightest bend. */
  static float unseen_turn(const Material *ma)
  {
    const bNodeSocket *surface = nullptr;
    if (ma && ma->nodetree) {
      for (const bNode &node : ma->nodetree->nodes) {
        if (node.type_legacy == SH_NODE_OUTPUT_MATERIAL && (node.flag & NODE_DO_OUTPUT)) {
          surface = find_input(node, "Surface");
        }
      }
    }
    Vector<const bNode *> group_path;
    const bNode *shader = find_surface_bsdf(surface, group_path);
    if (shader == nullptr) {
      return 0.03f;
    }
    const bool glass = ELEM(shader->type_legacy, SH_NODE_BSDF_GLASS, SH_NODE_BSDF_REFRACTION) ||
                       input_float(*shader, "Transmission Weight", 0.0f) > 0.5f;
    const bNodeSocket *rough = find_input(*shader, "Roughness");
    const bool mirror = rough && linked_node(rough) == nullptr &&
                        input_float(*shader, "Roughness", 1.0f) < 0.2f;
    return glass || mirror ? 0.01f : 0.03f;
  }

  /**
   * Large flat faces have corners only where things meet, which is where it is dark. Halve edges
   * longer than `longest` (in the world), so their light is known in between too.
   */
  static void split_long_edges(MutableSpan<Vector<uint32_t>> indices,
                               const float4x4 &matrix,
                               const float longest,
                               Vector<float3> &positions,
                               Vector<float3> &normals,
                               Vector<float2> &uvs,
                               Vector<float2> &light_uvs)
  {
    const float3x3 to_world(matrix);
    Map<OrderedEdge, int> middles;
    /* Only the length counts, so faces that meet are split alike and no gaps open up. */
    const auto middle = [&](const uint32_t a, const uint32_t b) {
      if (math::length(to_world * (positions[a] - positions[b])) <= longest) {
        return -1;
      }
      return middles.lookup_or_add_cb(OrderedEdge(int(a), int(b)), [&]() {
        const float3 normal = normals[a] + normals[b];
        positions.append(float3((positions[a] + positions[b]) * 0.5f));
        normals.append(math::is_zero(normal) ? float3(normals[a]) : math::normalize(normal));
        uvs.append(float2((uvs[a] + uvs[b]) * 0.5f));
        light_uvs.append(float2((light_uvs[a] + light_uvs[b]) * 0.5f));
        return int(positions.size()) - 1;
      });
    };
    for (Vector<uint32_t> &list : indices) {
      for (int pass = 0; pass < 10; pass++) {
        Vector<uint32_t> split;
        split.reserve(list.size());
        for (int64_t t = 0; t + 2 < list.size(); t += 3) {
          uint32_t v[3] = {list[t], list[t + 1], list[t + 2]};
          int m[3] = {middle(v[0], v[1]), middle(v[1], v[2]), middle(v[2], v[0])};
          const int num = (m[0] != -1) + (m[1] != -1) + (m[2] != -1);
          /* Turn it so one split is on the first side, and two are on the first and second. */
          while ((num == 1 && m[0] == -1) || (num == 2 && m[2] != -1)) {
            std::rotate(v, v + 1, v + 3);
            std::rotate(m, m + 1, m + 3);
          }
          const uint32_t a = v[0], b = v[1], c = v[2];
          const uint32_t ab = uint32_t(m[0]), bc = uint32_t(m[1]), ca = uint32_t(m[2]);
          if (num == 0) {
            split.extend({a, b, c});
          }
          else if (num == 1) {
            split.extend({a, ab, c, ab, b, c});
          }
          else if (num == 2) {
            split.extend({ab, b, bc, a, ab, bc, a, bc, c});
          }
          else {
            split.extend({a, ab, ca, ab, b, bc, ca, bc, c, ab, bc, ca});
          }
        }
        const bool done = split.size() == list.size();
        list = std::move(split);
        if (done) {
          break;
        }
      }
    }
  }

  /** Added to light before taking its logarithm; the page takes it off again. */
  static constexpr float light_floor = 1.0f / 1024.0f;

  /** \param scale: the largest scale of the object, to know real sizes. */
  int add_mesh(const Mesh &mesh,
               const Span<const Material *> materials,
               const char *name,
               const float scale,
               const Span<float2> light_uvs = {},
               const SurfaceLight *surface_light = nullptr,
               const float4x4 &matrix = float4x4::identity())
  {
    const bool has_light_uv = !light_uvs.is_empty();
    const Span<float3> positions = mesh.vert_positions();
    const Span<int> corner_verts = mesh.corner_verts();
    const Span<float3> corner_normals = mesh.corner_normals();
    const Span<int3> tris = mesh.corner_tris();
    const Span<int> tri_faces = mesh.corner_tri_faces();

    const bke::AttributeAccessor attributes = mesh.attributes();
    VArraySpan<float2> uv_map;
    /* Texture coordinates: the attribute the materials' images use, else the active UV map. */
    std::string uv_name = mesh.active_uv_map_name();
    for (const Material *ma : materials) {
      if (ma && ma->nodetree) {
        const std::string source = material_uv_source(*ma->nodetree);
        if (!source.empty() && attributes.contains(source)) {
          uv_name = source;
          break;
        }
      }
    }
    if (!uv_name.empty()) {
      uv_map = *attributes.lookup<float2>(uv_name, bke::AttrDomain::Corner);
    }
    const bool has_uv = !uv_map.is_empty();
    const VArraySpan<int> material_indices = *attributes.lookup_or_default<int>(
        "material_index", bke::AttrDomain::Face, 0);

    /* Merge corners that share position, normal and UV into one vertex. */
    Map<CornerKey, int> vertex_map;
    Vector<float3> out_positions;
    Vector<float3> out_normals;
    Vector<float2> out_uvs;
    Vector<float2> out_light_uvs;
    Array<int> corner_to_vertex(mesh.corners_num);
    for (const int corner : corner_verts.index_range()) {
      const int vert = corner_verts[corner];
      const float2 uv = has_uv ? uv_map[corner] : float2(0.0f);
      const float2 light_uv = has_light_uv ? light_uvs[corner] : float2(0.0f);
      const CornerKey ckey{vert, corner_normals[corner], uv, light_uv};
      corner_to_vertex[corner] = vertex_map.lookup_or_add_cb(ckey, [&]() {
        out_positions.append(positions[vert]);
        out_normals.append(corner_normals[corner]);
        out_light_uvs.append(float2(light_uv.x, 1.0f - light_uv.y));
        out_uvs.append(float2(uv.x, 1.0f - uv.y)); /* glTF's V runs down. */
        return int(out_positions.size()) - 1;
      });
    }

    /* Split the triangles by material slot, and by what geometry attributes make a material
     * pick. */
    Vector<MaterialPart> parts;
    Array<int> face_part(mesh.faces_num);
    this->split_material_parts(mesh, materials, material_indices, parts, face_part);
    Array<Vector<uint32_t>> indices(parts.size());
    for (const int tri : tris.index_range()) {
      const int part = face_part[tri_faces[tri]];
      for (int i = 0; i < 3; i++) {
        indices[part].append(uint32_t(corner_to_vertex[tris[tri][i]]));
      }
    }

    /* The light on it, one list per light group. */
    Vector<Vector<float3>> out_lights;
    if (surface_light) {
      split_long_edges(indices,
                       matrix,
                       std::max(surface_light->spacing * 2.0f, 0.02f),
                       out_positions,
                       out_normals,
                       out_uvs,
                       out_light_uvs);
      const float3x3 normal_matrix = math::transpose(math::invert(float3x3(matrix)));
      Array<float3> at(out_positions.size()), at_normals(out_positions.size());
      for (const int64_t i : at.index_range()) {
        at[i] = math::transform_point(matrix, out_positions[i]);
        at_normals[i] = math::normalize(normal_matrix * out_normals[i]);
      }
      const Array<float3> light = surface_light->sample(at, at_normals);
      for (int64_t from = 0; from < light.size(); from += at.size()) {
        out_lights.append({});
        Vector<float3> &list = out_lights.last();
        list.reserve(at.size());
        /* In stops, as eyes see it: rounding is even over dark and bright. */
        for (const float3 &value : light.as_span().slice(from, at.size())) {
          list.append(float3(std::log2(value.x + light_floor),
                             std::log2(value.y + light_floor),
                             std::log2(value.z + light_floor)));
        }
      }
    }

    /* Leave out triangles too fine to see, then dense meshes (scans, sculpts, plants) down to the
     * triangle limit. */
    int64_t tri_total = 0;
    for (const Vector<uint32_t> &list : indices) {
      tri_total += list.size() / 3;
    }
    triangles_before += tri_total;
    if (params_.simplify_deviation > 0.0f && scale > 1e-6f) {
      Array<float> turns(indices.size());
      for (const int i : turns.index_range()) {
        turns[i] = unseen_turn(parts[i].material);
      }
      if (simplify_unseen(indices,
                            turns,
                            out_positions,
                            out_normals,
                            has_uv ? out_uvs.as_span() : Span<float2>(),
                            has_light_uv ? out_light_uvs.as_span() : Span<float2>(),
                            out_lights,
                            params_.simplify_deviation / scale,
                            params_.max_triangles))
      {
        simplified_count++;
      }
    }
    else if (params_.max_triangles > 0 && tri_total > params_.max_triangles) {
      const double ratio = double(params_.max_triangles) / double(tri_total);
      threading::parallel_for(indices.index_range(), 1, [&](const IndexRange range) {
        for (const int slot : range) {
          Vector<uint32_t> &list = indices[slot];
          if (list.size() < 300) {
            continue;
          }
          const size_t target = std::max<size_t>(size_t(list.size() * ratio) / 3 * 3, 3);
          Vector<uint32_t> out(list.size());
          const size_t n = meshopt_simplify(out.data(),
                                            list.data(),
                                            list.size(),
                                            &out_positions[0].x,
                                            out_positions.size(),
                                            sizeof(float3),
                                            target,
                                            /* At most 0.5% of the mesh size off, so fine shapes
                                             * (grilles, lettering) stay; seams and borders hold. */
                                            0.005f,
                                            0,
                                            nullptr);
          if (n > 0) {
            out.resize(int64_t(n));
            list = std::move(out);
          }
        }
      });
      simplified_count++;
    }

    /* Triangles in an order that draws and packs well, and vertices in the order they come up,
     * without the ones no longer used. */
    {
      Vector<uint32_t> all;
      for (Vector<uint32_t> &list : indices) {
        if (params_.compress && !list.is_empty()) {
          meshopt_optimizeVertexCache(
              list.data(), list.data(), list.size(), out_positions.size());
        }
        all.extend(list);
        triangles_after += list.size() / 3;
      }
      Array<uint32_t> remap(out_positions.size());
      const int64_t used = int64_t(meshopt_optimizeVertexFetchRemap(
          remap.data(), all.data(), all.size(), out_positions.size()));
      if (used < out_positions.size() || params_.compress) {
        const auto reorder = [&](auto &values) {
          auto moved = values;
          moved.resize(used);
          for (const int64_t i : values.index_range()) {
            if (remap[i] != ~uint32_t(0)) {
              moved[remap[i]] = values[i];
            }
          }
          values = std::move(moved);
        };
        reorder(out_positions);
        reorder(out_normals);
        reorder(out_uvs);
        reorder(out_light_uvs);
        for (Vector<float3> &light : out_lights) {
          reorder(light);
        }
        for (Vector<uint32_t> &list : indices) {
          for (uint32_t &i : list) {
            i = remap[i];
          }
        }
      }
    }

    /* Not for baked surfaces: their light is laid out over these very triangles. */
    Array<Vector<CoarserTriangles>> coarser(indices.size());
    if (params_.simplify_deviation > 0.0f && scale > 1e-6f && !has_light_uv) {
      const float deviations[2] = {params_.simplify_deviation * 4.0f / scale,
                                   params_.simplify_deviation * 16.0f / scale};
      threading::parallel_for(indices.index_range(), 1, [&](const IndexRange range) {
        for (const int slot : range) {
          if (!indices[slot].is_empty()) {
            coarser[slot] = coarser_triangles(indices[slot],
                                              out_positions,
                                              out_normals,
                                              has_uv ? out_uvs.as_span() : Span<float2>(),
                                              out_lights,
                                              Span<float>(deviations, 2));
          }
        }
      });
    }

    float3 min(FLT_MAX), max(-FLT_MAX);
    for (const float3 &p : out_positions) {
      min = math::min(min, p);
      max = math::max(max, p);
    }
    const int count = int(out_positions.size());
    const int pos_acc = glb_.add_accessor(GlbBuilder::bytes(out_positions.as_span()),
                                          GltfComponent::Float,
                                          count,
                                          "VEC3",
                                          GltfTarget::ArrayBuffer,
                                          Span<float>(&min.x, 3),
                                          Span<float>(&max.x, 3),
                                          false,
                                          0,
                                          GltfPacking::Floats,
                                          /* 0.06 mm. */
                                          0.00006f / std::max(scale, 1e-6f));
    /* Normals as normalized bytes, four per vertex (KHR_mesh_quantization). */
    Array<float4> normals4(count);
    for (const int i : IndexRange(count)) {
      normals4[i] = float4(math::normalize(out_normals[i]), 0.0f);
    }
    const int nor_acc = glb_.add_accessor(GlbBuilder::bytes(normals4.as_span()),
                                          GltfComponent::Byte,
                                          count,
                                          "VEC3",
                                          GltfTarget::ArrayBuffer,
                                          {},
                                          {},
                                          true,
                                          4,
                                          GltfPacking::Normals);
    glb_.use_extension("KHR_mesh_quantization");
    const auto add_uvs = [&](const Span<float2> uvs, const float step) {
      return glb_.add_accessor(GlbBuilder::bytes(uvs),
                               GltfComponent::Float,
                               count,
                               "VEC2",
                               GltfTarget::ArrayBuffer,
                               {},
                               {},
                               false,
                               0,
                               GltfPacking::Floats,
                               step);
    };
    /* A quarter of a pixel of a 2K texture, and a sixteenth of one of the lightmap. */
    const int uv_acc = has_uv ? add_uvs(out_uvs, 1.0f / 8192.0f) : -1;
    const int light_uv_acc = has_light_uv ? add_uvs(out_light_uvs, 1.0f / 65536.0f) : -1;

    Vector<int> light_accs;
    for (const Vector<float3> &light : out_lights) {
      light_accs.append(glb_.add_accessor(GlbBuilder::bytes(light.as_span()),
                                          GltfComponent::Float,
                                          count,
                                          "VEC3",
                                          GltfTarget::ArrayBuffer,
                                          {},
                                          {},
                                          false,
                                          0,
                                          GltfPacking::Floats,
                                          1.0f / 32.0f));
    }

    const auto add_indices = [&](const Span<uint32_t> list) {
      Array<uint16_t> small;
      if (count <= 65535) {
        /* Small meshes: 16-bit indices. */
        small.reinitialize(list.size());
        for (const int64_t i : list.index_range()) {
          small[i] = uint16_t(list[i]);
        }
      }
      return glb_.add_accessor(small.is_empty() ? GlbBuilder::bytes(list) :
                                                  GlbBuilder::bytes(small.as_span()),
                               small.is_empty() ? GltfComponent::UnsignedInt :
                                                  GltfComponent::UnsignedShort,
                               int(list.size()),
                               "SCALAR",
                               GltfTarget::ElementArrayBuffer,
                               {},
                               {},
                               false,
                               0,
                               GltfPacking::Triangles);
    };

    std::shared_ptr<DictionaryValue> gltf_mesh = glb_.meshes->append_dict();
    gltf_mesh->append_str("name", name);
    std::shared_ptr<ArrayValue> primitives = gltf_mesh->append_array("primitives");
    for (const int slot : indices.index_range()) {
      if (indices[slot].is_empty()) {
        continue;
      }
      std::shared_ptr<DictionaryValue> prim = primitives->append_dict();
      std::shared_ptr<DictionaryValue> attrs = prim->append_dict("attributes");
      attrs->append_int("POSITION", pos_acc);
      if (const Material *ma = parts[slot].material) {
        Vector<const bNodeSocket *> sockets;
        Vector<const bNode *> group_path;
        if (const bNode *shader = shader_inputs(*ma, sockets, group_path)) {
          Array<float3> colors = bake_position_colors(sockets[0], group_path, out_positions);
          if (!colors.is_empty()) {
            if (shader->type_legacy == SH_NODE_BSDF_GLASS) {
              /* The page draws glass as one layer, but light takes on its colour in every one. The
               * Principled BSDF's colour is already meant for the whole glass. */
              const float layers = glass_layers(mesh, materials, ma);
              for (float3 &color : colors) {
                color = float3(std::pow(color.x, layers),
                               std::pow(color.y, layers),
                               std::pow(color.z, layers));
              }
            }
            attrs->append_int("COLOR_0",
                              glb_.add_accessor(GlbBuilder::bytes(colors.as_span()),
                                                GltfComponent::Float,
                                                count,
                                                "VEC3",
                                                GltfTarget::ArrayBuffer,
                                                {},
                                                {},
                                                false,
                                                0,
                                                GltfPacking::Floats,
                                                1.0f / 1024.0f));
          }
        }
      }
      attrs->append_int("NORMAL", nor_acc);
      if (uv_acc != -1) {
        attrs->append_int("TEXCOORD_0", uv_acc);
      }
      /* The glass in a baked window frame gets its light like any other glass. */
      if (light_uv_acc != -1 && !is_see_through(parts[slot].material)) {
        /* A lightmap needs a first UV set before it, even an unused one. */
        if (uv_acc == -1) {
          attrs->append_int("TEXCOORD_0", light_uv_acc);
        }
        attrs->append_int("TEXCOORD_1", light_uv_acc);
      }
      if (!is_see_through(parts[slot].material)) {
        for (const int g : light_accs.index_range()) {
          attrs->append_int("_LIGHT_" + std::to_string(g), light_accs[g]);
        }
      }
      prim->append_int("indices", add_indices(indices[slot]));
      if (!coarser[slot].is_empty()) {
        std::shared_ptr<ArrayValue> versions = prim->append_dict("extras")->append_array("coarser");
        for (const CoarserTriangles &version : coarser[slot]) {
          std::shared_ptr<DictionaryValue> entry = versions->append_dict();
          entry->append_int("indices", add_indices(version.indices));
          entry->append_double("deviation", version.deviation);
        }
      }
      prim->append_int("material", this->material_index(parts[slot]));
    }
    return int(glb_.meshes->elements().size()) - 1;
  }

  /** Note how large the texture coordinates of an object's materials are in the scene. */
  void measure_textures(Object &object, Map<const Mesh *, float> &measured)
  {
    Object *ob_eval = DEG_get_evaluated(depsgraph_, &object);
    const Mesh *mesh = BKE_object_get_evaluated_mesh(ob_eval);
    if (mesh == nullptr || mesh->corner_tris().is_empty()) {
      return;
    }
    const float scale = math::reduce_max(math::to_scale(object.object_to_world()));
    float &known = measured.lookup_or_add(mesh, 0.0f);
    if (scale <= known * 1.01f) {
      return;
    }
    known = scale;

    const int slots = std::max(BKE_object_material_count_eval(ob_eval), 1);
    Vector<const Material *> materials;
    std::string uv_name = mesh->active_uv_map_name();
    for (const int i : IndexRange(slots)) {
      materials.append(BKE_object_material_get_eval(ob_eval, short(i + 1)));
    }
    const bke::AttributeAccessor attributes = mesh->attributes();
    for (const Material *ma : materials) {
      const std::string source = ma && ma->nodetree ? material_uv_source(*ma->nodetree) : "";
      if (!source.empty() && attributes.contains(source)) {
        uv_name = source;
        break;
      }
    }
    const VArraySpan<float2> uvs = *attributes.lookup<float2>(uv_name, bke::AttrDomain::Corner);
    if (uvs.is_empty()) {
      return;
    }
    const VArraySpan<int> material_indices = *attributes.lookup_or_default<int>(
        "material_index", bke::AttrDomain::Face, 0);
    const Span<float3> positions = mesh->vert_positions();
    const Span<int> corner_verts = mesh->corner_verts();
    const Span<int> tri_faces = mesh->corner_tri_faces();
    const Span<int3> tris = mesh->corner_tris();
    Array<Vector<std::pair<float, float>>> sizes(slots); /* Metres per unit, and area. */
    for (const int t : tris.index_range()) {
      const int3 &tri = tris[t];
      const float3 &a = positions[corner_verts[tri[0]]];
      const float area = 0.5f * math::length(math::cross(positions[corner_verts[tri[1]]] - a,
                                                         positions[corner_verts[tri[2]]] - a));
      const float2 u = uvs[tri[1]] - uvs[tri[0]], v = uvs[tri[2]] - uvs[tri[0]];
      const float uv_area = 0.5f * std::abs(u.x * v.y - u.y * v.x);
      if (area > 0.0f && uv_area > 1e-12f) {
        sizes[std::clamp(material_indices[tri_faces[t]], 0, slots - 1)].append(
            {std::sqrt(area / uv_area) * scale, area});
      }
    }
    for (const int i : IndexRange(slots)) {
      if (materials[i] == nullptr || sizes[i].is_empty()) {
        continue;
      }
      /* Leave out the largest twentieth: a few stretched triangles don't need a large texture. */
      std::sort(sizes[i].begin(), sizes[i].end());
      double total = 0.0, sum = 0.0;
      for (const std::pair<float, float> &size : sizes[i]) {
        total += size.second;
      }
      float metres = sizes[i].last().first;
      for (const std::pair<float, float> &size : sizes[i]) {
        sum += size.second;
        if (sum >= total * 0.95) {
          metres = size.first;
          break;
        }
      }
      float &most = material_metres_.lookup_or_add(materials[i], 0.0f);
      most = std::max(most, metres);
    }
  }

  /** How often a texture can be halved without showing on the material being written. */
  int texture_halvings(const int2 size, const UvTransform &uv) const
  {
    if (metres_ <= 0.0f || params_.texture_density <= 0.0f || size.x <= 0 || size.y <= 0) {
      return 0;
    }
    const float repeats = std::sqrt(std::abs(math::determinant(uv.matrix)));
    if (repeats < 1e-6f) {
      return 0;
    }
    const float needed = metres_ / repeats * params_.texture_density;
    float side = std::sqrt(float(size.x) * float(size.y));
    int halvings = 0;
    while (halvings < 6 && side * 0.5f >= needed && std::min(size.x, size.y) >> (halvings + 1) >= 16)
    {
      side *= 0.5f;
      halvings++;
    }
    return halvings;
  }

  int texture_index(Image *image,
                    const UvTransform &uv,
                    const bool keep_alpha = false,
                    float *r_steeper = nullptr)
  {
    int2 size(0);
    BKE_image_get_size(image, nullptr, &size.x, &size.y);
    if (params_.max_texture_size > 0 && math::reduce_max(size) > params_.max_texture_size) {
      const float fit = float(params_.max_texture_size) / float(math::reduce_max(size));
      size = int2(float2(size) * fit);
    }
    const int halvings = this->texture_halvings(size, uv);
    const int max_size = halvings > 0 ? std::max(math::reduce_max(size) >> halvings, 1) :
                                        params_.max_texture_size;
    const std::pair<uintptr_t, int> key{
        reinterpret_cast<uintptr_t>(image) | (keep_alpha ? 1 : 0) | (r_steeper ? 2 : 0), halvings};
    if (const int *index = texture_cache_.lookup_ptr(key)) {
      if (r_steeper) {
        *r_steeper = texture_steeper_.lookup_default(*index, 1.0f);
      }
      return *index;
    }
    Vector<uint8_t> data;
    int index = -1;
    const ImageKind kind = web_image_bytes(
        bmain_, image, max_size, keep_alpha, false, params_.compress, data, r_steeper);
    shrunk_textures += halvings > 0 ? 1 : 0;
    if (ELEM(kind, ImageKind::Png, ImageKind::Jpeg, ImageKind::Webp)) {
      index = glb_.add_texture(data, image_kind_mime(kind), image->id.name + 2);
    }
    else {
      BKE_reportf(params_.reports,
                  RPT_WARNING,
                  "Web Export: could not read image '%s', it is left out",
                  image->id.name + 2);
    }
    texture_cache_.add(key, index);
    if (r_steeper) {
      texture_steeper_.add_overwrite(index, *r_steeper);
    }
    return index;
  }

  /** Encode a baked texture (RGBA bytes per texel) as JPEG, or PNG when it has alpha. */
  int encode_texture(const int2 size,
                     const UvTransform &uv,
                     const FunctionRef<void(int64_t, uint8_t *)> texel,
                     const bool with_alpha,
                     const std::string &name)
  {
    ImBuf *ibuf = IMB_allocImBuf(size.x, size.y, ImBufFlags::ByteData);
    uint8_t *out = ibuf->byte_data_for_write();
    threading::parallel_for(IndexRange(int64_t(size.x) * size.y), 8192, [&](const IndexRange r) {
      for (const int64_t i : r) {
        texel(i, out + i * 4);
      }
    });
    if (const int halvings = this->texture_halvings(size, uv)) {
      IMB_scale(ibuf,
                int2(std::max(size.x >> halvings, 1), std::max(size.y >> halvings, 1)),
                IMBScaleFilter::Box,
                true);
      shrunk_textures++;
    }
    Vector<uint8_t> data;
    int index = -1;
    ImageKind kind = params_.compress ? save_ibuf(ibuf, ImageKind::Webp, data) :
                                        ImageKind::Unknown;
    if (kind == ImageKind::Unknown) {
      kind = save_ibuf(ibuf, with_alpha ? ImageKind::Png : ImageKind::Jpeg, data);
    }
    if (ELEM(kind, ImageKind::Png, ImageKind::Jpeg, ImageKind::Webp)) {
      index = glb_.add_texture(data, image_kind_mime(kind), name);
    }
    IMB_freeImBuf(ibuf);
    return index;
  }

  /** A texture reference, with its UV transform when it has one (KHR_texture_transform). */
  std::shared_ptr<DictionaryValue> add_texture_ref(DictionaryValue &parent,
                                                   const char *key,
                                                   const int texture,
                                                   const UvTransform &uv)
  {
    std::shared_ptr<DictionaryValue> ref = parent.append_dict(key);
    ref->append_int("index", texture);
    if (!uv.is_identity()) {
      /* Blender's UVs run up, glTF's down: flip V on both sides of the transform. */
      const float a = uv.matrix[0][0], c = uv.matrix[0][1];
      const float b = uv.matrix[1][0], d = uv.matrix[1][1];
      const float ga = a, gb = -b, gc = -c, gd = d;
      const float2 offset(b + uv.offset.x, 1.0f - d - uv.offset.y);
      /* glTF: uv' = T * R * S * uv, with R = [cos sin; -sin cos] (rows). */
      const float rotation = std::atan2(-gc, ga);
      const float sx = std::hypot(ga, gc);
      const float cr = std::cos(rotation), sr = std::sin(rotation);
      const float sy = std::abs(cr) > 1e-3f ? gd / cr : gb / sr;
      std::shared_ptr<DictionaryValue> tt = ref->append_dict("extensions")->append_dict(
          "KHR_texture_transform");
      append_floats(*tt, "offset", Span<float>(&offset.x, 2));
      const float2 scale(sx, sy);
      append_floats(*tt, "scale", Span<float>(&scale.x, 2));
      if (std::abs(rotation) > 1e-6f) {
        tt->append_double("rotation", rotation);
      }
      glb_.use_extension("KHR_texture_transform");
    }
    return ref;
  }

  struct BaseColorResult {
    float4 factor;
    int texture = -1;
    UvTransform uv;
    bool alpha_texture = false;
  };

  /** Base colour and alpha: an image used directly, or the node chain baked. */
  BaseColorResult base_color(const bNodeSocket *color,
                             const bNodeSocket *alpha,
                             const float4 fallback,
                             const char *name,
                             const Span<const bNode *> group_path,
                             const StringRef uv_source,
                             const AttributeValues *values = nullptr,
                             const std::optional<HairColor> &remap = std::nullopt)
  {
    BaseColorResult r;
    r.factor = fallback;
    const bNodeLink *color_link = color ? resolve_link(color) : nullptr;
    const bNodeLink *alpha_link = alpha ? resolve_link(alpha) : nullptr;
    if (color_link == nullptr && alpha_link == nullptr) {
      return r;
    }
    /* An image straight into Base Color, its own alpha (or none) into Alpha: use the file. */
    const bNode *image_node = color_link ? color_link->fromnode : nullptr;
    const bool direct = !remap && image_node && image_node->type_legacy == SH_NODE_TEX_IMAGE &&
                        image_node->id && STREQ(color_link->fromsock->name, "Color") &&
                        (alpha_link == nullptr ||
                         (alpha_link->fromnode == image_node &&
                          STREQ(alpha_link->fromsock->name, "Alpha")));
    if (direct) {
      r.texture = this->texture_index(reinterpret_cast<Image *>(image_node->id),
                                      image_node_uv_transform(*image_node),
                                      alpha_link != nullptr);
      if (r.texture != -1) {
        r.factor = float4(1.0f, 1.0f, 1.0f, alpha_link ? 1.0f : fallback.w);
        r.uv = image_node_uv_transform(*image_node);
        r.alpha_texture = alpha_link != nullptr;
      }
      return r;
    }
    const bNodeSocket *sockets[2] = {color, alpha};
    const BakedInputs baked = bake_inputs(Span<const bNodeSocket *>(sockets, 2),
                                          params_.max_texture_size,
                                          group_path,
                                          values,
                                          uv_source);
    BakedField col = std::move(const_cast<BakedField &>(baked.values[0]));
    const BakedField &alp = baked.values[1];
    if (remap) {
      col.constant = (*remap)(col.constant);
      threading::parallel_for(col.pixels.index_range(), 8192, [&](const IndexRange range) {
        for (const int64_t i : range) {
          col.pixels[i] = (*remap)(col.pixels[i]);
        }
      });
    }
    if (baked.size.x == 0) {
      r.factor = float4(col.constant.xyz(), alpha ? alp.constant.x : fallback.w);
      return r;
    }
    const bool has_alpha = alpha_link != nullptr && !(alp.is_constant() && alp.constant.x >= 1.0f);
    r.texture = this->encode_texture(
        baked.size,
        baked.uv_transform,
        [&](const int64_t i, uint8_t *p) {
          const float4 c = col.is_constant() ? col.constant : col.pixels[i];
          for (int k = 0; k < 3; k++) {
            p[k] = uint8_t(
                std::lround(std::clamp(linearrgb_to_srgb(std::max(c[k], 0.0f)), 0.0f, 1.0f) *
                            255.0f));
          }
          const float a = has_alpha ? (alp.is_constant() ? alp.constant.x : alp.pixels[i].x) :
                                      1.0f;
          p[3] = uint8_t(std::lround(std::clamp(a, 0.0f, 1.0f) * 255.0f));
        },
        has_alpha,
        std::string(name) + " base");
    if (r.texture != -1) {
      r.factor = float4(1.0f, 1.0f, 1.0f, has_alpha ? 1.0f : (alpha ? alp.constant.x : fallback.w));
      r.uv = baked.uv_transform;
      r.alpha_texture = has_alpha;
    }
    return r;
  }

  struct MetalRoughResult {
    float roughness, metallic;
    int texture = -1;
    UvTransform uv;
  };

  /** glTF wants roughness in green and metalness in blue of one texture: bake both. */
  MetalRoughResult metal_rough(const bNodeSocket *rough, const bNodeSocket *metal,
                               const float rough_value,
                               const float metal_value,
                               const char *name,
                               const Span<const bNode *> group_path,
                               const StringRef uv_source,
                               const AttributeValues *values = nullptr)
  {
    MetalRoughResult r{rough_value, metal_value};
    if (!(rough && resolve_link(rough)) && !(metal && resolve_link(metal))) {
      return r;
    }
    const bNodeSocket *sockets[2] = {rough, metal};
    const BakedInputs baked = bake_inputs(Span<const bNodeSocket *>(sockets, 2),
                                          params_.max_texture_size,
                                          group_path,
                                          values,
                                          uv_source);
    const BakedField &rf = baked.values[0];
    const BakedField &mf = baked.values[1];
    if (baked.size.x == 0) {
      r.roughness = rough ? rf.constant.x : rough_value;
      r.metallic = metal ? mf.constant.x : metal_value;
      return r;
    }
    r.texture = this->encode_texture(
        baked.size,
        baked.uv_transform,
        [&](const int64_t i, uint8_t *p) {
          const float rv = rough ? (rf.is_constant() ? rf.constant.x : rf.pixels[i].x) :
                                   rough_value;
          const float mv = metal ? (mf.is_constant() ? mf.constant.x : mf.pixels[i].x) :
                                   metal_value;
          p[0] = 255;
          p[1] = uint8_t(std::lround(std::clamp(rv, 0.0f, 1.0f) * 255.0f));
          p[2] = uint8_t(std::lround(std::clamp(mv, 0.0f, 1.0f) * 255.0f));
          p[3] = 255;
        },
        false,
        std::string(name) + " metal-rough");
    r.uv = baked.uv_transform;
    return r;
  }


  /**
   * Faces whose material reads geometry attributes (a random value per plank, say) are grouped
   * by what the material makes of those values, each group a material of its own. At most 32
   * groups per slot; more (a smooth gradient) keeps the slot whole.
   */
  void split_material_parts(const Mesh &mesh,
                            const Span<const Material *> materials,
                            const Span<int> material_indices,
                            Vector<MaterialPart> &parts,
                            MutableSpan<int> face_part)
  {
    const int slots = int(materials.size());
    for (const int s : IndexRange(slots)) {
      parts.append({materials[s]});
    }
    for (const int f : face_part.index_range()) {
      face_part[f] = std::clamp(material_indices[f], 0, slots - 1);
    }
    const bke::AttributeAccessor attributes = mesh.attributes();
    for (const int s : IndexRange(slots)) {
      const Material *ma = materials[s];
      if (ma == nullptr || ma->nodetree == nullptr) {
        continue;
      }
      VectorSet<std::string> names;
      material_attribute_names(*ma->nodetree, material_uv_source(*ma->nodetree), names);
      Vector<std::pair<std::string, VArraySpan<ColorGeometry4f>>> columns;
      for (const std::string &name : names) {
        if (!attributes.contains(name)) {
          continue;
        }
        VArray<ColorGeometry4f> values = *attributes.lookup<ColorGeometry4f>(name,
                                                                            bke::AttrDomain::Face);
        if (values) {
          columns.append({name, VArraySpan<ColorGeometry4f>(std::move(values))});
        }
      }
      Vector<const bNodeSocket *> sockets;
      Vector<const bNode *> group_path;
      if (columns.is_empty() || !shader_inputs(*ma, sockets, group_path)) {
        continue;
      }
      const int64_t first_part = parts.size();
      Map<uint64_t, uint64_t> key_by_values;
      Map<uint64_t, int> part_by_key;
      bool too_many = false;
      for (const int f : face_part.index_range()) {
        if (face_part[f] != s) {
          continue;
        }
        AttributeValues values;
        uint64_t values_hash = 0;
        for (const auto &column : columns) {
          const ColorGeometry4f c = column.second[f];
          values.add(column.first, float4(c.r, c.g, c.b, c.a));
          values_hash = get_default_hash(values_hash, c.r, c.g, c.b, c.a);
        }
        const uint64_t key = key_by_values.lookup_or_add_cb(
            values_hash, [&]() { return trace_inputs(sockets, group_path, values).key; });
        face_part[f] = part_by_key.lookup_or_add_cb(key, [&]() {
          MaterialPart part{ma, values, key, int(part_by_key.size()) + 1};
          parts.append(std::move(part));
          return int(parts.size()) - 1;
        });
        if (part_by_key.size() > 32) {
          too_many = true;
          break;
        }
      }
      if (too_many) {
        for (int &part : face_part) {
          if (part >= first_part) {
            part = s;
          }
        }
        parts.resize(first_part);
      }
    }
  }

  int material_index(const MaterialPart &part)
  {
    if (part.material == nullptr || part.values.is_empty()) {
      return this->material_index(part.material);
    }
    const std::pair<const Material *, uint64_t> key{part.material, part.key};
    if (const int *index = material_part_cache_.lookup_ptr(key)) {
      return *index;
    }
    const int index = this->add_material(*part.material, &part.values, part.number);
    material_part_cache_.add(key, index);
    return index;
  }

  int material_index(const Material *ma)
  {
    if (ma == nullptr) {
      if (default_material_ == -1) {
        std::shared_ptr<DictionaryValue> mat = glb_.materials->append_dict();
        mat->append_str("name", "Default");
        std::shared_ptr<DictionaryValue> pbr = mat->append_dict("pbrMetallicRoughness");
        const float4 grey(0.8f, 0.8f, 0.8f, 1.0f);
        append_floats(*pbr, "baseColorFactor", Span<float>(&grey.x, 4));
        pbr->append_double("metallicFactor", 0.0);
        pbr->append_double("roughnessFactor", 0.5);
        default_material_ = int(glb_.materials->elements().size()) - 1;
      }
      return default_material_;
    }
    if (const int *index = material_cache_.lookup_ptr(ma)) {
      return *index;
    }
    const int index = this->add_material(*ma);
    material_cache_.add(ma, index);
    return index;
  }

  /** How many surfaces of a material light passes on its way through a mesh. */
  static float glass_layers(const Mesh &mesh,
                            const Span<const Material *> materials,
                            const Material *ma)
  {
    bke::BVHTreeFromMesh bvh = mesh.bvh_corner_tris();
    const std::optional<Bounds<float3>> bounds = mesh.bounds_min_max();
    if (bvh.tree == nullptr || !bounds) {
      return 1.0f;
    }
    const Span<int> tri_faces = mesh.corner_tri_faces();
    const VArraySpan<int> face_material = *mesh.attributes().lookup_or_default<int>(
        "material_index", bke::AttrDomain::Face, 0);
    const Span<int3> tris = mesh.corner_tris();
    const Span<int> corner_verts = mesh.corner_verts();
    const Span<float3> positions = mesh.vert_positions();
    const auto is_own = [&](const int tri) {
      const int slot = face_material[tri_faces[tri]];
      return !materials.is_empty() &&
             materials[std::clamp(slot, 0, int(materials.size()) - 1)] == ma;
    };
    Vector<int> own;
    for (const int tri : tris.index_range()) {
      if (is_own(tri)) {
        own.append(tri);
      }
    }
    if (own.is_empty()) {
      return 1.0f;
    }
    const float size = math::distance(bounds->min, bounds->max);
    RandomNumberGenerator rng(7);
    Vector<int> counts;
    for (int i = 0; i < 128; i++) {
      /* Through a point on it, as seen from any side. */
      const int3 &tri = tris[own[rng.get_int32(int(own.size()))]];
      const float3 w = rng.get_barycentric_coordinates();
      const float3 at = positions[corner_verts[tri[0]]] * w.x +
                        positions[corner_verts[tri[1]]] * w.y +
                        positions[corner_verts[tri[2]]] * w.z;
      const float3 direction = rng.get_unit_float3();
      float3 from = at - direction * size * 1.01f;
      int count = 0;
      for (int step = 0; step < 64; step++) {
        BVHTreeRayHit hit;
        hit.index = -1;
        hit.dist = FLT_MAX;
        BLI_bvhtree_ray_cast(
            bvh.tree, from, direction, 0.0f, &hit, bvh.raycast_callback, &bvh);
        if (hit.index == -1) {
          break;
        }
        count += is_own(hit.index) ? 1 : 0;
        from += direction * (hit.dist + size * 1e-5f);
      }
      counts.append(std::max(count, 1));
    }
    std::nth_element(counts.begin(), counts.begin() + counts.size() / 2, counts.end());
    return float(std::min(counts[counts.size() / 2], 6));
  }

  int add_material(const Material &ma,
                   const AttributeValues *values = nullptr,
                   const int part_number = 0)
  {
    metres_ = material_metres_.lookup_default(&ma, 0.0f);
    float4 base(ma.r, ma.g, ma.b, ma.a);
    float metallic = ma.metallic;
    float roughness = ma.roughness;
    float3 emission(0.0f);
    float transmission = 0.0f;
    float ior = 1.5f;
    /* How strongly it mirrors: 0.5 is a normal surface, cloth is often far lower. */
    float specular = 0.5f;
    const bNodeSocket *base_socket = nullptr, *alpha_socket = nullptr;
    const bNodeSocket *rough_socket = nullptr, *metal_socket = nullptr;
    const bNodeSocket *normal_color = nullptr;
    float normal_strength = 1.0f;
    float3 sheen(0.0f);
    float sheen_roughness = 0.5f;
    Vector<const bNode *> group_path;
    std::optional<HairColor> hair;
    SurfaceMix mix;

    if (ma.nodetree) {
      const bNodeSocket *surface = nullptr;
      for (const bNode &node : ma.nodetree->nodes) {
        if (node.type_legacy == SH_NODE_OUTPUT_MATERIAL && (node.flag & NODE_DO_OUTPUT)) {
          surface = find_input(node, "Surface");
        }
      }
      const bNode *shader = find_surface_bsdf(surface, group_path);
      if (shader && shader->type_legacy == SH_NODE_BSDF_PRINCIPLED) {
        base = input_color(*shader, "Base Color", base);
        base.w = input_float(*shader, "Alpha", 1.0f);
        metallic = input_float(*shader, "Metallic", metallic);
        roughness = input_float(*shader, "Roughness", roughness);
        ior = input_float(*shader, "IOR", ior);
        transmission = input_float(*shader, "Transmission Weight", 0.0f);
        emission = input_color(*shader, "Emission Color", float4(0.0f)).xyz() *
                   input_float(*shader, "Emission Strength", 0.0f);
        base_socket = find_input(*shader, "Base Color");
        alpha_socket = find_input(*shader, "Alpha");
        rough_socket = find_input(*shader, "Roughness");
        metal_socket = find_input(*shader, "Metallic");
        specular = input_float(*shader, "Specular IOR Level", specular);
        sheen = input_color(*shader, "Sheen Tint", float4(1.0f)).xyz() *
                std::clamp(input_float(*shader, "Sheen Weight", 0.0f), 0.0f, 1.0f);
        sheen_roughness = input_float(*shader, "Sheen Roughness", sheen_roughness);
        if (const bNode *normal_map = normal_map_node(*shader)) {
          /* Image and strength may come from outside the node group the shader is in. */
          normal_color = resolve_group_input(find_input(*normal_map, "Color"), group_path);
          const bNodeSocket *strength = resolve_group_input(find_input(*normal_map, "Strength"),
                                                            group_path);
          if (strength && strength->type == SOCK_FLOAT) {
            normal_strength = strength->default_value_typed<bNodeSocketValueFloat>()->value;
          }
        }
      }
      else if (shader && shader->type_legacy == SH_NODE_BSDF_DIFFUSE) {
        base = input_color(*shader, "Color", base);
        base_socket = find_input(*shader, "Color");
        metallic = 0.0f;
        roughness = 1.0f;
      }
      else if (shader && is_metal_bsdf(*shader)) {
        const char *color = shader->type_legacy == SH_NODE_BSDF_METALLIC ? "Base Color" : "Color";
        base = input_color(*shader, color, base);
        base_socket = find_input(*shader, color);
        rough_socket = find_input(*shader, "Roughness");
        roughness = input_float(*shader, "Roughness", roughness);
        metallic = 1.0f;
      }
      else if (shader && shader->type_legacy == SH_NODE_BSDF_HAIR_PRINCIPLED) {
        /* Fur: matte, in the colour Cycles gives the hair. */
        hair = hair_color(*shader);
        base_socket = find_input(*shader, hair->from_melanin ? "Tint" : "Color");
        base = (*hair)(input_color(*shader, hair->from_melanin ? "Tint" : "Color", float4(1.0f)));
        metallic = 0.0f;
        roughness = 0.9f;
      }
      else if (shader && shader->type_legacy == SH_NODE_BSDF_GLASS) {
        base = input_color(*shader, "Color", float4(1.0f));
        roughness = input_float(*shader, "Roughness", 0.0f);
        ior = input_float(*shader, "IOR", 1.45f);
        metallic = 0.0f;
        transmission = 1.0f;
      }
      else if (shader && shader->type_legacy == SH_NODE_EMISSION) {
        emission = input_color(*shader, "Color", float4(1.0f)).xyz() *
                   input_float(*shader, "Strength", 1.0f);
        base = float4(0.0f, 0.0f, 0.0f, 1.0f);
      }
      if (shader && shader->type_legacy != SH_NODE_EMISSION) {
        mix = surface_mix(&ma);
        if (mix.is_mix) {
          emission = mix.emission;
          if (mix.translucent_share > 0.02f) {
            /* Milky bulbs: the glass is only the part that isn't translucent. */
            transmission *= 1.0f - mix.translucent_share;
            transmission = transmission < 0.1f ? 0.0f : transmission;
          }
        }
      }
    }

    std::shared_ptr<DictionaryValue> mat = glb_.materials->append_dict();
    mat->append_str("name",
                    part_number > 0 ? std::string(ma.id.name + 2) + " " + std::to_string(part_number) :
                                      std::string(ma.id.name + 2));
    std::shared_ptr<DictionaryValue> pbr = mat->append_dict("pbrMetallicRoughness");

    /* A colour that depends on the place on the object sits in the vertices. */
    const std::string uv_source = ma.nodetree ? material_uv_source(*ma.nodetree) : "";
    const float3 anywhere(0.0f);
    const bool in_vertices =
        !hair &&
        !bake_position_colors(base_socket, group_path, Span<float3>(&anywhere, 1)).is_empty();
    const BaseColorResult color = in_vertices ?
                                      BaseColorResult{float4(1.0f, 1.0f, 1.0f, base.w)} :
                                      this->base_color(base_socket,
                                                       alpha_socket,
                                                       base,
                                                       ma.id.name + 2,
                                                       group_path,
                                                       uv_source,
                                                       values,
                                                       hair);
    base = color.factor;
    if (transmission <= 0.0f && !math::is_zero(emission) && mix.emission_share > 0.0f) {
      /* The part that glows doesn't reflect. */
      base *= float4(float3(std::max(1.0f - mix.emission_share, 0.0f)), 1.0f);
    }
    if (transmission <= 0.0f && mix.translucent_share > 0.02f) {
      /* The page lights this part from behind, where that light was measured. */
      std::shared_ptr<DictionaryValue> extras = mat->append_dict("extras");
      append_floats(*extras, "translucent", Span<float>(&mix.translucent.x, 3));
      extras->append_double("translucentShare", mix.translucent_share);
      if (is_lit_through(&ma)) {
        extras->append_bool("litThrough", true);
      }
    }
    const bool alpha_from_image = color.alpha_texture;
    append_floats(*pbr, "baseColorFactor", Span<float>(&base.x, 4));
    if (color.texture != -1) {
      this->add_texture_ref(*pbr, "baseColorTexture", color.texture, color.uv);
    }

    const MetalRoughResult mr = this->metal_rough(rough_socket,
                                                  metal_socket,
                                                  std::clamp(roughness, 0.0f, 1.0f),
                                                  std::clamp(metallic, 0.0f, 1.0f),
                                                  ma.id.name + 2,
                                                  group_path,
                                                  uv_source,
                                                  values);
    if (mr.texture != -1) {
      /* The texture holds the values, the factors only scale them. */
      this->add_texture_ref(*pbr, "metallicRoughnessTexture", mr.texture, mr.uv);
      pbr->append_double("metallicFactor", 1.0);
      pbr->append_double("roughnessFactor", 1.0);
    }
    else {
      pbr->append_double("metallicFactor", std::clamp(mr.metallic, 0.0f, 1.0f));
      pbr->append_double("roughnessFactor", std::clamp(mr.roughness, 0.0f, 1.0f));
    }

    if (normal_color && normal_strength > 0.0f) {
      const bNodeLink *link = resolve_link(normal_color);
      const bNode *image_node = (link && link->fromnode->type_legacy == SH_NODE_TEX_IMAGE) ?
                                    link->fromnode :
                                    nullptr;
      if (image_node == nullptr && values) {
        /* The normal map this part's attribute values pick. */
        image_node = trace_inputs(Span<const bNodeSocket *>(&normal_color, 1), group_path, *values)
                         .images[0];
      }
      if (image_node == nullptr) {
        image_node = find_upstream_image_node(normal_color);
      }
      if (image_node && image_node->id) {
        float steeper = 1.0f;
        const int tex = this->texture_index(reinterpret_cast<Image *>(image_node->id),
                                            image_node_uv_transform(*image_node),
                                            false,
                                            &steeper);
        if (tex != -1) {
          this->add_texture_ref(*mat, "normalTexture", tex, image_node_uv_transform(*image_node))
              ->append_double("scale", normal_strength / steeper);
        }
      }
    }

    std::shared_ptr<DictionaryValue> extensions;
    auto extension = [&](const char *name) {
      if (!extensions) {
        extensions = mat->append_dict("extensions");
      }
      glb_.use_extension(name);
      return extensions->append_dict(name);
    };

    /* glTF keeps the emissive factor in 0..1 and puts the rest in a strength. */
    const float peak = math::reduce_max(emission);
    if (peak > 0.0f) {
      const float3 factor = peak > 1.0f ? emission / peak : emission;
      append_floats(*mat, "emissiveFactor", Span<float>(&factor.x, 3));
      if (peak > 1.0f) {
        extension("KHR_materials_emissive_strength")->append_double("emissiveStrength", peak);
      }
    }
    if (transmission <= 0.0f && std::abs(specular - 0.5f) > 0.02f) {
      extension("KHR_materials_specular")
          ->append_double("specularFactor", std::clamp(specular * 2.0f, 0.0f, 1.0f));
    }
    if (transmission <= 0.0f && math::reduce_max(sheen) > 0.01f) {
      sheen = math::clamp(sheen, 0.0f, 1.0f);
      std::shared_ptr<DictionaryValue> cloth = extension("KHR_materials_sheen");
      append_floats(*cloth, "sheenColorFactor", Span<float>(&sheen.x, 3));
      cloth->append_double("sheenRoughnessFactor", std::clamp(sheen_roughness, 0.0f, 1.0f));
    }
    if (transmission > 0.0f) {
      extension("KHR_materials_transmission")->append_double("transmissionFactor", transmission);
      extension("KHR_materials_ior")->append_double("ior", ior);
    }
    if (alpha_from_image && ma.surface_render_method == MA_SURFACE_METHOD_DEFERRED) {
      /* Dithered textured alpha (leaves, cut-outs, light gobos): a hard cut-out, which also
       * shapes the shadows. */
      mat->append_str("alphaMode", "MASK");
      mat->append_double("alphaCutoff", 0.5);
    }
    else if (base.w < 1.0f || alpha_from_image) {
      mat->append_str("alphaMode", "BLEND");
    }
    mat->append_bool("doubleSided", !(ma.blend_flag & MA_BL_CULL_BACKFACE));
    return int(glb_.materials->elements().size()) - 1;
  }
};

/** \} */

/* -------------------------------------------------------------------- */
/** \name Page
 * \{ */

static void replace_all(std::string &text, const StringRef from, const StringRef to)
{
  size_t pos = 0;
  while ((pos = text.find(from.data(), pos, from.size())) != std::string::npos) {
    text.replace(pos, from.size(), to.data(), to.size());
    pos += to.size();
  }
}

static std::string html_escape(const StringRef text)
{
  std::string out;
  for (const char c : text) {
    switch (c) {
      case '&': out += "&amp;"; break;
      case '<': out += "&lt;"; break;
      case '>': out += "&gt;"; break;
      case '"': out += "&quot;"; break;
      default: out += c;
    }
  }
  return out;
}

/** World settings for the viewer: a flat colour or an equirectangular image. */
/**
 * Render the scene's world with Cycles through an equirectangular camera, in a temporary scene
 * holding nothing but the world, so any world node setup (sky textures, groups, light path
 * tricks) ends up in one environment image. The image is laid out like an Environment Texture
 * lookup: the middle looks along -X, up is +Z.
 */
/** The sun taken out of a world image, as EEVEE does it. */
struct WorldSun {
  /** Unit vector towards the sun, Blender axes. */
  float3 direction = float3(0.0f);
  /** Irradiance it gives a surface facing it. */
  float3 irradiance = float3(0.0f);
  bool found = false;
};

/**
 * Light brighter than the world's sun threshold leaves the image and becomes one sun (with
 * shadows), which is how EEVEE lights such a world. Blurred into the environment it would wash
 * every surface out instead.
 */
static WorldSun extract_world_sun(ImBuf &ibuf, const float threshold)
{
  WorldSun sun;
  if (threshold <= 0.0f) {
    return sun;
  }
  const int w = ibuf.x, h = ibuf.y;
  float *pixels = const_cast<float *>(ibuf.float_buffer.data);
  const int channels = ibuf.channels;
  double3 sum_dir(0.0), sum_e(0.0);
  for (int y = 0; y < h; y++) {
    const double lat = (double(y) + 0.5) / h * M_PI - M_PI_2;
    const double solid_angle = (2.0 * M_PI / w) * (M_PI / h) * std::cos(lat);
    for (int x = 0; x < w; x++) {
      float *px = pixels + (int64_t(y) * w + x) * channels;
      const float lum = 0.2126f * px[0] + 0.7152f * px[1] + 0.0722f * px[2];
      if (!(lum > threshold)) {
        continue;
      }
      const float keep = threshold / lum;
      const double lon = (double(x) + 0.5) / w * 2.0 * M_PI - M_PI;
      /* Environment Texture layout: the middle looks along -X, up is +Z. */
      const double3 dir(-std::cos(lat) * std::cos(lon), -std::cos(lat) * std::sin(lon),
                        std::sin(lat));
      const double3 excess = double3(px[0], px[1], px[2]) * double(1.0f - keep) * solid_angle;
      sum_e += excess;
      sum_dir += dir * (0.2126 * excess.x + 0.7152 * excess.y + 0.0722 * excess.z);
      for (int c = 0; c < 3; c++) {
        px[c] *= keep;
      }
    }
  }
  /* A few bright speckles are not a sun. */
  if (math::length(sum_dir) > 1e-9 && std::max({sum_e.x, sum_e.y, sum_e.z}) > 0.1) {
    sun.direction = float3(math::normalize(sum_dir));
    sun.irradiance = float3(sum_e);
    sun.found = true;
  }
  return sun;
}

static bool render_world_hdr(Main *bmain,
                             const Scene &scene,
                             const int width,
                             const bool compress,
                             Vector<uint8_t> &r_hdr,
                             WorldSun &r_sun)
{
  if (scene.world == nullptr) {
    return false;
  }
  Scene *tmp = BKE_scene_add(bmain, "Web Export World");
  tmp->world = scene.world;
  id_us_plus(&scene.world->id);
  STRNCPY(tmp->r.engine, "CYCLES");
  tmp->r.xsch = width;
  tmp->r.ysch = width / 2;
  tmp->r.size = 100;
  tmp->r.xasp = tmp->r.yasp = 1.0f;
  tmp->r.mode &= ~R_BORDER;
  tmp->r.scemode &= ~R_DOCOMP;

  Camera *cam = BKE_camera_add(bmain, "Web Export World");
  cam->type = CAM_PANO;
  cam->panorama_type = CAM_PANORAMA_EQUIRECTANGULAR;
  cam->longitude_min = float(-M_PI);
  cam->longitude_max = float(M_PI);
  cam->latitude_min = float(-M_PI_2);
  cam->latitude_max = float(M_PI_2);
  Object *cam_ob = BKE_object_add_only_object(bmain, OB_CAMERA, "Web Export World");
  cam_ob->data = &cam->id;
  /* Look along -X with +Z up. */
  cam_ob->rot[0] = float(M_PI_2);
  cam_ob->rot[1] = 0.0f;
  cam_ob->rot[2] = float(M_PI_2);
  /* From where the scene is seen: worlds can depend on it (a picture projected on the ground). */
  if (scene.camera) {
    copy_v3_v3(cam_ob->loc, scene.camera->object_to_world().location());
  }
  BKE_collection_object_add(bmain, tmp->master_collection, cam_ob);
  tmp->camera = cam_ob;

  /* Few samples: the world alone converges fast. */
  PointerRNA scene_ptr = RNA_id_pointer_create(&tmp->id);
  auto set_int = [&](const char *path, const int value) {
    PointerRNA ptr;
    PropertyRNA *prop;
    if (RNA_path_resolve_property(&scene_ptr, path, &ptr, &prop)) {
      RNA_property_int_set(&ptr, prop, value);
    }
  };
  auto set_bool = [&](const char *path, const bool value) {
    PointerRNA ptr;
    PropertyRNA *prop;
    if (RNA_path_resolve_property(&scene_ptr, path, &ptr, &prop)) {
      RNA_property_boolean_set(&ptr, prop, value);
    }
  };
  set_int("cycles.samples", 48);
  set_bool("cycles.use_denoising", false);
  set_bool("cycles.use_adaptive_sampling", true);

  bool ok = false;
  Render *re = RE_NewSceneRender(tmp);
  RE_RenderFrame(re, bmain, tmp, nullptr, cam_ob, tmp->r.cfra, 0.0f, false);
  RenderResult rres;
  RE_AcquireResultImage(re, &rres, 0);
  if (rres.ibuf && rres.ibuf->float_buffer.data) {
    r_sun = extract_world_sun(*const_cast<ImBuf *>(rres.ibuf), scene.world->sun_threshold);
    ok = save_ibuf(rres.ibuf, compress ? ImageKind::Light : ImageKind::Hdr, r_hdr) !=
         ImageKind::Unknown;
  }
  RE_ReleaseResultImage(re);
  RE_FreeRender(re);

  BKE_id_delete(bmain, tmp);
  BKE_id_delete(bmain, cam_ob);
  BKE_id_delete(bmain, cam);
  return ok;
}

static void add_world(Main *bmain,
                      const int max_texture_size,
                      const bool render_world,
                      const bool compress,
                      const Scene &scene,
                      DictionaryValue &config,
                      Vector<uint8_t> &r_env_data,
                      ImageKind &r_env_kind)
{
  std::shared_ptr<DictionaryValue> world_cfg = config.append_dict("world");
  float3 color(0.05f);
  float strength = 1.0f;
  float rotation = 0.0f;
  r_env_kind = ImageKind::Unknown;

  WorldSun sun;
  if (render_world && scene.world &&
      render_world_hdr(bmain,
                       scene,
                       max_texture_size > 0 ? std::min(max_texture_size, 4096) : 4096,
                       compress,
                       r_env_data,
                       sun))
  {
    r_env_kind = sniff_image(r_env_data);
    const float3 white(1.0f);
    append_floats(*world_cfg, "color", Span<float>(&white.x, 3));
    world_cfg->append_double("strength", 1.0);
    world_cfg->append_double("rotation", 0.0);
    if (sun.found) {
      std::shared_ptr<DictionaryValue> sun_cfg = world_cfg->append_dict("sun");
      /* glTF axes; the light travels away from the sun. */
      const float3 towards(sun.direction.x, sun.direction.z, -sun.direction.y);
      append_floats(*sun_cfg, "direction", Span<float>(&towards.x, 3));
      const float peak = std::max({sun.irradiance.x, sun.irradiance.y, sun.irradiance.z});
      const float3 color = sun.irradiance / std::max(peak, 1e-6f);
      append_floats(*sun_cfg, "color", Span<float>(&color.x, 3));
      sun_cfg->append_double("intensity", peak);
      sun_cfg->append_bool("shadow", (scene.world->flag & WO_USE_SUN_SHADOW) != 0);
      sun_cfg->append_double("angle", scene.world->sun_angle);
    }
    return;
  }

  if (const World *world = scene.world) {
    color = float3(world->horr, world->horg, world->horb);
    const bNode *background = world->nodetree ?
                                  surface_shader(*world->nodetree, SH_NODE_OUTPUT_WORLD) :
                                  nullptr;
    if ((background == nullptr || background->type_legacy != SH_NODE_BACKGROUND) &&
        world->nodetree)
    {
      background = find_node(*world->nodetree, SH_NODE_BACKGROUND);
    }
    if (background && background->type_legacy == SH_NODE_BACKGROUND) {
      color = input_color(*background, "Color", float4(color, 1.0f)).xyz();
      strength = input_float(*background, "Strength", 1.0f);
      const bNode *env = linked_node(find_input(*background, "Color"));
      if (env && env->type_legacy == SH_NODE_TEX_ENVIRONMENT && env->id) {
        /* Worlds get twice the texture limit: they fill the whole background. */
        r_env_kind = web_image_bytes(bmain,
                                     reinterpret_cast<Image *>(env->id),
                                     max_texture_size > 0 ? max_texture_size * 2 : 0,
                                     false,
                                     true,
                                     compress,
                                     r_env_data);
        /* A Mapping node turning the lookup about Z turns the world the other way. */
        const bNode *mapping = linked_node(find_input(*env, "Vector"));
        if (mapping && mapping->type_legacy == SH_NODE_MAPPING) {
          const bNodeSocket *rot = find_input(*mapping, "Rotation");
          if (rot && rot->type == SOCK_VECTOR) {
            rotation = -rot->default_value_typed<bNodeSocketValueVector>()->value[2];
          }
        }
      }
    }
  }
  append_floats(*world_cfg, "color", Span<float>(&color.x, 3));
  world_cfg->append_double("strength", strength);
  world_cfg->append_double("rotation", rotation);
}

static const char *image_kind_name(const ImageKind kind)
{
  switch (kind) {
    case ImageKind::Png: return "png";
    case ImageKind::Jpeg: return "jpg";
    case ImageKind::Hdr: return "hdr";
    case ImageKind::Exr: return "exr";
    case ImageKind::Webp: return "webp";
    case ImageKind::Light: return "light";
    case ImageKind::Unknown: break;
  }
  return "";
}

static const char *image_kind_mime(const ImageKind kind)
{
  switch (kind) {
    case ImageKind::Png: return "image/png";
    case ImageKind::Jpeg: return "image/jpeg";
    case ImageKind::Webp: return "image/webp";
    default: return "application/octet-stream";
  }
}

bool export_web(bContext *C, const WebExportParams &params)
{
  Main *bmain = CTX_data_main(C);
  Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  ED_editors_flush_edits(bmain);

  Depsgraph *depsgraph = DEG_graph_new(bmain, scene, view_layer, params.evaluation_mode);
  DEG_graph_build_from_view_layer(depsgraph);
  BKE_scene_graph_update_tagged(depsgraph, bmain);

  /* Baked lighting first: it needs the evaluated meshes the export will write. */
  LightGroups light_groups;
  find_light_groups(*scene, *view_layer, depsgraph, light_groups);
  Lightmap lightmap;
  const bool baked =
      params.bake_lighting &&
      bake_lightmap(bmain, scene, view_layer, depsgraph, params, light_groups, lightmap);
  if (params.bake_lighting) {
    /* The bake added and removed a temporary object. */
    DEG_graph_relations_update(depsgraph);
    BKE_scene_graph_update_tagged(depsgraph, bmain);
  }

  SceneExporter exporter(bmain, scene, depsgraph, params, baked ? &lightmap : nullptr, light_groups);
  const Vector<uint8_t> glb = exporter.export_scene();

  /* File names next to the page. */
  char dir[FILE_MAX], stem[FILE_MAX];
  BLI_path_split_dir_part(params.filepath, dir, sizeof(dir));
  STRNCPY(stem, BLI_path_basename(params.filepath));
  BLI_path_extension_strip(stem);

  auto write_side_file = [&](const char *suffix, const Span<uint8_t> data) -> std::string {
    std::string name = std::string(stem) + suffix;
    char path[FILE_MAX];
    BLI_path_join(path, sizeof(path), dir, name.c_str());
    if (!write_file(path, Span<char>(reinterpret_cast<const char *>(data.data()), data.size()))) {
      BKE_reportf(params.reports, RPT_ERROR, "Web Export: cannot write '%s'", path);
    }
    return name;
  };

  std::shared_ptr<DictionaryValue> config = std::make_shared<DictionaryValue>();
  config->append_str("title", stem);
  config->append_str("viewTransform", scene->view_settings.view_transform);
  config->append_double("exposure", scene->view_settings.exposure);
  {
    /* The scene's own view transform and look, as a 3D table the page applies to its linear
     * output: the page then shows the colours the render shows. Exposure stays out of it (the
     * page applies it), so the table spans 2^-12 .. 2^10 on a log2 scale. */
    constexpr int n = 33;
    constexpr float lo = -12.0f, hi = 10.0f;
    ColorManagedViewSettings view = scene->view_settings;
    view.exposure = 0.0f;
    const ColormanageProcessor processor = ColormanageProcessor::display_processor_new(
        &view, &scene->display_settings, DISPLAY_SPACE_IMAGE_OUTPUT);
    Array<float> rgb(int64_t(n) * n * n * 3);
    const auto decode = [&](const int i) {
      return std::exp2(lo + (hi - lo) * float(i) / float(n - 1)) - std::exp2(lo);
    };
    for (int b = 0; b < n; b++) {
      for (int g = 0; g < n; g++) {
        for (int r = 0; r < n; r++) {
          const float lin[3] = {decode(r), decode(g), decode(b)};
          float *px = &rgb[((int64_t(b) * n + g) * n + r) * 3];
          IMB_colormanagement_rec709_to_scene_linear(px, lin);
        }
      }
    }
    processor.apply(rgb.data(), n * n, n, 3, false);
    Array<uint8_t> bytes(int64_t(n) * n * n * 4);
    for (const int64_t i : IndexRange(int64_t(n) * n * n)) {
      for (int k = 0; k < 3; k++) {
        bytes[i * 4 + k] = uint8_t(std::clamp(rgb[i * 3 + k], 0.0f, 1.0f) * 255.0f + 0.5f);
      }
      bytes[i * 4 + 3] = 255;
    }
    std::shared_ptr<DictionaryValue> lut = std::make_shared<DictionaryValue>();
    lut->append_int("size", n);
    lut->append_double("min", lo);
    lut->append_double("max", hi);
    lut->append_str("data", base64_encode(bytes));
    config->append("viewLut", lut);
  }
  config->append_bool("shadows", params.use_shadows);
  /* Animations start where the scene's current frame is, matching the home view. */
  config->append_double("startTime",
                        double(std::clamp(scene->r.cfra, scene->r.sfra, scene->r.efra) -
                               scene->r.sfra) /
                            (double(scene->r.frs_sec) / double(scene->r.frs_sec_base)));
  {
    std::shared_ptr<DictionaryValue> ao = config->append_dict("ao");
    ao->append_bool("enabled", params.use_ambient_occlusion);
    /* EEVEE's horizon scan distance, when set, else half a metre. */
    const float distance = scene->eevee.fast_gi_distance;
    ao->append_double("distance", distance > 0.0f ? distance : 0.5f);
  }
  config->append_str("controls", params.controls == eWebControls::Walk ? "walk" :
                      params.controls == eWebControls::Fly  ? "fly" :
                                                              "orbit");

  if (params.single_file) {
    config->append_str("scene", "data:model/gltf-binary;base64," + base64_encode(glb));
  }
  else {
    config->append_str("scene", write_side_file(".glb", glb));
  }

  Vector<uint8_t> env_data;
  ImageKind env_kind;
  add_world(bmain,
            params.max_texture_size,
            params.render_world,
            params.compress,
            *scene,
            *config,
            env_data,
            env_kind);
  if (env_kind != ImageKind::Unknown) {
    DictionaryValue &world_cfg = const_cast<DictionaryValue &>(*config->lookup_dict("world"));
    world_cfg.append_str("format", image_kind_name(env_kind));
    if (params.single_file) {
      world_cfg.append_str("image",
                           std::string("data:") + image_kind_mime(env_kind) + ";base64," +
                               base64_encode(env_data));
    }
    else {
      world_cfg.append_str("image",
                           write_side_file((std::string("_world.") + image_kind_name(env_kind)).c_str(),
                                           env_data));
    }
  }

  {
    /* The page's light mixer: a slider per group, for its lamps and its baked light. */
    std::shared_ptr<DictionaryValue> mix = config->append_dict("lightMix");
    mix->append_bool("baked", baked);
    mix->append_int("world", light_groups.world);
    mix->append_int("glow", light_groups.glow);
    std::shared_ptr<ArrayValue> groups = mix->append_array("groups");
    for (const int i : light_groups.groups.index_range()) {
      const LightGroups::Group &group = light_groups.groups[i];
      std::shared_ptr<DictionaryValue> group_cfg = groups->append_dict();
      group_cfg->append_str("name", group.name);
      append_floats(*group_cfg, "gain", Span<float>(&group.gain.x, 3));
      Vector<uint8_t> data;
      const ImageKind kind = baked && group.ibuf ?
                                 save_ibuf(group.ibuf,
                                           params.compress ? ImageKind::Light : ImageKind::Hdr,
                                           data) :
                                 ImageKind::Unknown;
      if (kind != ImageKind::Unknown) {
        const std::string suffix = "_light_" + std::to_string(i + 1) + "." + image_kind_name(kind);
        group_cfg->append_str("format", image_kind_name(kind));
        group_cfg->append_str("image",
                              params.single_file ?
                                  std::string("data:") + image_kind_mime(kind) + ";base64," +
                                      base64_encode(data) :
                                  write_side_file(suffix.c_str(), data));
      }
    }
  }
  if (baked) {
    BKE_reportf(params.reports,
                RPT_INFO,
                "Web Export: baked the light on %d surfaces in %.0f s",
                lightmap.surfaces,
                lightmap.seconds);
  }

  DEG_graph_free(depsgraph);

  std::stringstream config_stream;
  serialize::JsonFormatter formatter;
  formatter.serialize(config_stream, *config);
  std::string config_json = config_stream.str();
  /* The JSON sits inside a script element. */
  replace_all(config_json, "</", "<\\/");

  std::string page(datatoc_viewer_html, size_t(datatoc_viewer_html_size));
  replace_all(page, "__WEB_TITLE__", html_escape(stem));
  replace_all(page, "__WEB_THREE_VERSION__", RENDERER_VERSION);
  replace_all(page, "__WEB_CONFIG__", config_json);

  if (!write_file(params.filepath, Span<char>(page.data(), int64_t(page.size())))) {
    BKE_reportf(params.reports, RPT_ERROR, "Web Export: cannot write '%s'", params.filepath);
    return false;
  }
  if (BKE_reports_contain(params.reports, RPT_ERROR)) {
    return false;
  }

  CLOG_INFO(&LOG,
            "Meshes: %.2f of %.2f million triangles",
            exporter.triangles_after / 1e6,
            exporter.triangles_before / 1e6);
  CLOG_INFO(&LOG, "Textures: %d shrunk to what their size in the scene needs", exporter.shrunk_textures);
  CLOG_INFO(&LOG,
            "Wrote %s: %d objects, %d lights, %.1f MB",
            params.filepath,
            exporter.mesh_count,
            exporter.light_count,
            page.size() / 1e6);
  BKE_reportf(params.reports,
              RPT_INFO,
              "Web Export: %d objects, %d instances, %d simplified meshes, %d lights, %d animated%s",
              exporter.mesh_count,
              exporter.instance_count,
              exporter.simplified_count,
              exporter.light_count,
              exporter.animated_count,
              exporter.has_camera ? "" : " (no scene camera, the view is framed automatically)");
  if (!params.single_file) {
    BKE_report(params.reports,
               RPT_WARNING,
               "Web Export: separate files must be opened through a web server, not from disk");
  }
  if (params.open_in_browser) {
    BLI_file_external_operation_execute(params.filepath, FILE_EXTERNAL_OPERATION_OPEN);
  }
  return true;
}

/** \} */

}  // namespace io::web
}  // namespace blender
