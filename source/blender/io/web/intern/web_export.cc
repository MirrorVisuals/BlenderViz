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
#include <optional>
#include <sstream>

#include "BKE_attribute.hh"
#include "BKE_camera.h"
#include "BKE_context.hh"
#include "BKE_idprop.hh"
#include "BKE_image.hh"
#include "BKE_image_format.hh"
#include "BKE_appdir.hh"
#include "BKE_light.h"
#include "BKE_main.hh"
#include "BKE_material.hh"
#include "BKE_mesh.hh"
#include "BKE_node.hh"
#include "BKE_node_legacy_types.hh"
#include "BKE_object.hh"
#include "BKE_report.hh"
#include "BKE_scene.hh"

#include "BLI_array.hh"
#include "BLI_fileops.h"
#include "BLI_fileops.hh"
#include "BLI_listbase_iterator.hh"
#include "BLI_map.hh"
#include "BLI_math_color.h"
#include "BLI_math_matrix.hh"
#include "BLI_math_quaternion.hh"
#include "BLI_math_vector.hh"
#include "BLI_path_utils.hh"
#include "BLI_string.h"
#include "BLI_utildefines.h"

#include "DEG_depsgraph.hh"
#include "DEG_depsgraph_build.hh"
#include "DEG_depsgraph_query.hh"

#include "DNA_camera_types.h"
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
#include "web_export.hh"
#include "web_glb.hh"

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

enum class ImageKind { Unknown, Png, Jpeg, Hdr, Exr };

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
  return ImageKind::Unknown;
}

/** Encode an image buffer as PNG (or Radiance HDR) bytes, through a temporary file. */
static ImageKind save_ibuf(ImBuf *ibuf, const bool hdr, Vector<uint8_t> &r_data)
{
  char temp_path[FILE_MAX];
  BLI_path_join(
      temp_path, sizeof(temp_path), BKE_tempdir_session(), hdr ? "web_tmp.hdr" : "web_tmp.png");

  ImageFormatData imf;
  BKE_image_format_init(&imf);
  imf.imtype = hdr ? R_IMF_IMTYPE_RADHDR : R_IMF_IMTYPE_PNG;
  imf.depth = hdr ? R_IMF_CHAN_DEPTH_32 : R_IMF_CHAN_DEPTH_8;
  imf.color_mode = hdr ? ImColorMode::RGB : ImColorMode::RGBA;
  const bool saved = BKE_imbuf_write_as(ibuf, temp_path, &imf, true);
  BKE_image_format_free(&imf);

  ImageKind kind = ImageKind::Unknown;
  if (saved && read_file(temp_path, r_data)) {
    kind = sniff_image(r_data);
  }
  BLI_delete(temp_path, false, false);
  return kind;
}

/**
 * Get the bytes of an image in a format the browser can load: the packed or original file when it
 * already is one, otherwise the pixels saved again (PNG, or Radiance HDR for `want_hdr`).
 */
static ImageKind image_file_bytes(Main *bmain,
                                  Image *image,
                                  const bool want_hdr,
                                  Vector<uint8_t> &r_data)
{
  auto usable = [&](const ImageKind kind) {
    return want_hdr ? kind != ImageKind::Unknown : ELEM(kind, ImageKind::Png, ImageKind::Jpeg);
  };

  if (const ImagePackedFile *ipf = static_cast<const ImagePackedFile *>(image->packedfiles.first)) {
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
  const ImageKind kind = ibuf ? save_ibuf(ibuf, want_hdr, r_data) : ImageKind::Unknown;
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
    if (name == socket.name) {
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
    socket = static_cast<const bNodeSocket *>(link->fromnode->inputs.first);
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

  uint64_t hash() const
  {
    return get_default_hash(vert, normal.x, normal.y, normal.z, uv.x, uv.y);
  }
  friend bool operator==(const CornerKey &a, const CornerKey &b)
  {
    return a.vert == b.vert && a.normal == b.normal && a.uv == b.uv;
  }
};

class SceneExporter {
  Main *bmain_;
  Scene *scene_;
  Depsgraph *depsgraph_;
  const WebExportParams &params_;
  GlbBuilder glb_;
  const float4x4 to_gltf_ = axis_conversion();

  Map<std::string, int> mesh_cache_;
  Map<const Material *, int> material_cache_;
  Map<const Image *, int> texture_cache_;
  Map<std::string, int> packed_cache_;
  Map<const Object *, AnimTrack> tracks_;
  int default_material_ = -1;

 public:
  int mesh_count = 0;
  int light_count = 0;
  bool has_camera = false;
  int animated_count = 0;

  SceneExporter(Main *bmain, Scene *scene, Depsgraph *depsgraph, const WebExportParams &params)
      : bmain_(bmain), scene_(scene), depsgraph_(depsgraph), params_(params)
  {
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

    DEG_OBJECT_ITER_BEGIN (&settings, object) {
      if (params_.export_selected_objects && !(object->base_flag & BASE_SELECTED)) {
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
    const IDProperty *info = object.id.properties ? IDP_GetPropertyTypeFromGroup(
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
    const float3 color = BKE_light_color(light);
    const float exposure = std::pow(2.0f, light.exposure);

    std::shared_ptr<DictionaryValue> node = this->add_node(object, true);
    std::shared_ptr<DictionaryValue> extras = add_extras(*node, object);
    extras->append_bool("castShadow", (light.mode & LA_SHADOW) != 0);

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
    add_extras(*node, object);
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

    const int mat_count = std::max(BKE_object_material_count_eval(ob_eval), 1);
    Vector<const Material *> materials;
    for (int i = 0; i < mat_count; i++) {
      materials.append(BKE_object_material_get_eval(ob_eval, short(i + 1)));
    }

    /* Instances share their glTF mesh. */
    std::stringstream key;
    key << static_cast<const void *>(mesh);
    for (const Material *ma : materials) {
      key << ":" << static_cast<const void *>(ma);
    }
    int mesh_index = mesh_cache_.lookup_default(key.str(), -1);
    if (mesh_index == -1) {
      mesh_index = this->add_mesh(*mesh, materials, object.id.name + 2);
      if (mesh_index == -1) {
        return;
      }
      mesh_cache_.add(key.str(), mesh_index);
    }

    std::shared_ptr<DictionaryValue> node = this->add_node(object, false);
    node->append_int("mesh", mesh_index);
    std::shared_ptr<DictionaryValue> extras = add_extras(*node, object);
    extras->append_bool("castShadow", !(object.visibility_flag & OB_HIDE_SHADOW));
    mesh_count++;
  }

  int add_mesh(const Mesh &mesh, const Span<const Material *> materials, const char *name)
  {
    const Span<float3> positions = mesh.vert_positions();
    const Span<int> corner_verts = mesh.corner_verts();
    const Span<float3> corner_normals = mesh.corner_normals();
    const Span<int3> tris = mesh.corner_tris();
    const Span<int> tri_faces = mesh.corner_tri_faces();

    const bke::AttributeAccessor attributes = mesh.attributes();
    VArraySpan<float2> uv_map;
    const StringRef uv_name = mesh.active_uv_map_name();
    if (!uv_name.is_empty()) {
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
    Array<int> corner_to_vertex(mesh.corners_num);
    for (const int corner : corner_verts.index_range()) {
      const int vert = corner_verts[corner];
      const float2 uv = has_uv ? uv_map[corner] : float2(0.0f);
      const CornerKey ckey{vert, corner_normals[corner], uv};
      corner_to_vertex[corner] = vertex_map.lookup_or_add_cb(ckey, [&]() {
        out_positions.append(positions[vert]);
        out_normals.append(corner_normals[corner]);
        out_uvs.append(float2(uv.x, 1.0f - uv.y)); /* glTF's V runs down. */
        return int(out_positions.size()) - 1;
      });
    }

    /* Split the triangles by material slot. */
    const int slots = int(materials.size());
    Array<Vector<uint32_t>> indices(slots);
    for (const int tri : tris.index_range()) {
      const int slot = std::clamp(material_indices[tri_faces[tri]], 0, slots - 1);
      for (int i = 0; i < 3; i++) {
        indices[slot].append(uint32_t(corner_to_vertex[tris[tri][i]]));
      }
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
                                          Span<float>(&max.x, 3));
    const int nor_acc = glb_.add_accessor(GlbBuilder::bytes(out_normals.as_span()),
                                          GltfComponent::Float,
                                          count,
                                          "VEC3",
                                          GltfTarget::ArrayBuffer);
    const int uv_acc = has_uv ? glb_.add_accessor(GlbBuilder::bytes(out_uvs.as_span()),
                                                  GltfComponent::Float,
                                                  count,
                                                  "VEC2",
                                                  GltfTarget::ArrayBuffer) :
                                -1;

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
      attrs->append_int("NORMAL", nor_acc);
      if (uv_acc != -1) {
        attrs->append_int("TEXCOORD_0", uv_acc);
      }
      prim->append_int("indices",
                       glb_.add_accessor(GlbBuilder::bytes(indices[slot].as_span()),
                                         GltfComponent::UnsignedInt,
                                         int(indices[slot].size()),
                                         "SCALAR",
                                         GltfTarget::ElementArrayBuffer));
      prim->append_int("material", this->material_index(materials[slot]));
    }
    return int(glb_.meshes->elements().size()) - 1;
  }

  int texture_index(Image *image)
  {
    if (const int *index = texture_cache_.lookup_ptr(image)) {
      return *index;
    }
    Vector<uint8_t> data;
    int index = -1;
    const ImageKind kind = image_file_bytes(bmain_, image, false, data);
    if (ELEM(kind, ImageKind::Png, ImageKind::Jpeg)) {
      index = glb_.add_texture(
          data, kind == ImageKind::Png ? "image/png" : "image/jpeg", image->id.name + 2);
    }
    else {
      BKE_reportf(params_.reports,
                  RPT_WARNING,
                  "Web Export: could not read image '%s', it is left out",
                  image->id.name + 2);
    }
    texture_cache_.add(image, index);
    return index;
  }

  /**
   * glTF wants roughness in the green and metalness in the blue channel of one texture. Build it
   * from the images feeding the two inputs; an input without an image fills its channel with its
   * slider value.
   */
  int metal_rough_texture(const std::optional<ChannelSource> &rough,
                          const float rough_value,
                          const std::optional<ChannelSource> &metal,
                          const float metal_value,
                          const char *name)
  {
    std::stringstream key;
    auto key_part = [&](const std::optional<ChannelSource> &src, const float value) {
      if (src) {
        key << static_cast<const void *>(src->image) << "/" << src->channel << ";";
      }
      else {
        key << value << ";";
      }
    };
    key_part(rough, rough_value);
    key_part(metal, metal_value);
    if (const int *index = packed_cache_.lookup_ptr(key.str())) {
      return *index;
    }

    int2 rough_size(1), metal_size(1);
    Array<float> rough_px, metal_px;
    const bool has_rough = rough && read_channel(rough->image, rough->channel, rough_size, rough_px);
    const bool has_metal = metal && read_channel(metal->image, metal->channel, metal_size, metal_px);
    int index = -1;
    if (has_rough || has_metal) {
      const int2 size = math::max(has_rough ? rough_size : int2(1), has_metal ? metal_size : int2(1));
      auto sample = [&](const bool has, const Array<float> &px, const int2 src, const int x,
                        const int y, const float fallback) {
        if (!has) {
          return fallback;
        }
        const int sx = std::min(int(int64_t(x) * src.x / size.x), src.x - 1);
        const int sy = std::min(int(int64_t(y) * src.y / size.y), src.y - 1);
        return px[int64_t(sy) * src.x + sx];
      };
      ImBuf *ibuf = IMB_allocImBuf(size.x, size.y, ImBufFlags::ByteData);
      uint8_t *out = ibuf->byte_data_for_write();
      for (int y = 0; y < size.y; y++) {
        for (int x = 0; x < size.x; x++) {
          uint8_t *p = out + (int64_t(y) * size.x + x) * 4;
          p[0] = 255;
          p[1] = uint8_t(std::lround(sample(has_rough, rough_px, rough_size, x, y, rough_value) * 255.0f));
          p[2] = uint8_t(std::lround(sample(has_metal, metal_px, metal_size, x, y, metal_value) * 255.0f));
          p[3] = 255;
        }
      }
      Vector<uint8_t> png;
      if (save_ibuf(ibuf, false, png) == ImageKind::Png) {
        index = glb_.add_texture(png, "image/png", std::string(name) + " metal-rough");
      }
      IMB_freeImBuf(ibuf);
    }
    packed_cache_.add(key.str(), index);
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

  int add_material(const Material &ma)
  {
    float4 base(ma.r, ma.g, ma.b, ma.a);
    float metallic = ma.metallic;
    float roughness = ma.roughness;
    float3 emission(0.0f);
    float transmission = 0.0f;
    float ior = 1.5f;
    Image *base_image = nullptr;
    Image *normal_image = nullptr;
    float normal_strength = 1.0f;
    bool alpha_from_image = false;
    std::optional<ChannelSource> rough_src, metal_src;

    if (ma.nodetree) {
      const bNode *shader = surface_shader(*ma.nodetree, SH_NODE_OUTPUT_MATERIAL);
      if (shader == nullptr || shader->type_legacy != SH_NODE_BSDF_PRINCIPLED) {
        /* Mixes and the like: use the first Principled BSDF in the tree, if any. */
        if (const bNode *principled = find_node(*ma.nodetree, SH_NODE_BSDF_PRINCIPLED)) {
          shader = principled;
        }
      }
      if (shader && shader->type_legacy == SH_NODE_BSDF_PRINCIPLED) {
        base = input_color(*shader, "Base Color", base);
        base.w = input_float(*shader, "Alpha", 1.0f);
        metallic = input_float(*shader, "Metallic", metallic);
        roughness = input_float(*shader, "Roughness", roughness);
        ior = input_float(*shader, "IOR", ior);
        transmission = input_float(*shader, "Transmission Weight", 0.0f);
        emission = input_color(*shader, "Emission Color", float4(0.0f)).xyz() *
                   input_float(*shader, "Emission Strength", 0.0f);
        base_image = input_image(*shader, "Base Color");
        rough_src = input_channel(*shader, "Roughness");
        metal_src = input_channel(*shader, "Metallic");
        if (const bNode *alpha_node = linked_node(find_input(*shader, "Alpha"))) {
          alpha_from_image = alpha_node->type_legacy == SH_NODE_TEX_IMAGE;
        }
        const bNode *normal_map = linked_node(find_input(*shader, "Normal"));
        if (normal_map && normal_map->type_legacy == SH_NODE_NORMAL_MAP) {
          normal_image = input_image(*normal_map, "Color");
          normal_strength = input_float(*normal_map, "Strength", 1.0f);
        }
      }
      else if (shader && shader->type_legacy == SH_NODE_BSDF_DIFFUSE) {
        base = input_color(*shader, "Color", base);
        base_image = input_image(*shader, "Color");
        metallic = 0.0f;
        roughness = 1.0f;
      }
      else if (shader && shader->type_legacy == SH_NODE_EMISSION) {
        emission = input_color(*shader, "Color", float4(1.0f)).xyz() *
                   input_float(*shader, "Strength", 1.0f);
        base = float4(0.0f, 0.0f, 0.0f, 1.0f);
      }
    }

    std::shared_ptr<DictionaryValue> mat = glb_.materials->append_dict();
    mat->append_str("name", ma.id.name + 2);
    std::shared_ptr<DictionaryValue> pbr = mat->append_dict("pbrMetallicRoughness");
    append_floats(*pbr, "baseColorFactor", Span<float>(&base.x, 4));
    metallic = std::clamp(metallic, 0.0f, 1.0f);
    roughness = std::clamp(roughness, 0.0f, 1.0f);
    const int metal_rough = (rough_src || metal_src) ?
                                this->metal_rough_texture(
                                    rough_src, roughness, metal_src, metallic, ma.id.name + 2) :
                                -1;
    if (metal_rough != -1) {
      /* The texture holds the values, the factors only scale them. */
      pbr->append_dict("metallicRoughnessTexture")->append_int("index", metal_rough);
      pbr->append_double("metallicFactor", 1.0);
      pbr->append_double("roughnessFactor", 1.0);
    }
    else {
      pbr->append_double("metallicFactor", metallic);
      pbr->append_double("roughnessFactor", roughness);
    }
    if (base_image) {
      const int tex = this->texture_index(base_image);
      if (tex != -1) {
        pbr->append_dict("baseColorTexture")->append_int("index", tex);
      }
    }
    if (normal_image) {
      const int tex = this->texture_index(normal_image);
      if (tex != -1) {
        std::shared_ptr<DictionaryValue> normal = mat->append_dict("normalTexture");
        normal->append_int("index", tex);
        normal->append_double("scale", normal_strength);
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
    if (transmission > 0.0f) {
      extension("KHR_materials_transmission")->append_double("transmissionFactor", transmission);
      extension("KHR_materials_ior")->append_double("ior", ior);
    }
    if (base.w < 1.0f || alpha_from_image) {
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
static void add_world(Main *bmain,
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
        r_env_kind = image_file_bytes(
            bmain, reinterpret_cast<Image *>(env->id), true, r_env_data);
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
    case ImageKind::Unknown: break;
  }
  return "";
}

static const char *image_kind_mime(const ImageKind kind)
{
  switch (kind) {
    case ImageKind::Png: return "image/png";
    case ImageKind::Jpeg: return "image/jpeg";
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

  SceneExporter exporter(bmain, scene, depsgraph, params);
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
  config->append_bool("shadows", params.use_shadows);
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
  add_world(bmain, *scene, *config, env_data, env_kind);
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
            "Wrote %s: %d objects, %d lights, %.1f MB",
            params.filepath,
            exporter.mesh_count,
            exporter.light_count,
            page.size() / 1e6);
  BKE_reportf(params.reports,
              RPT_INFO,
              "Web Export: %d objects, %d lights, %d animated%s",
              exporter.mesh_count,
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
