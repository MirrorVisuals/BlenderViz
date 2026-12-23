/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup shdnodes
 */

#include "node_shader_tex_sky_extras.hh"

#include <cstdio>
#include <memory>
#include <optional>
#include <string>

#include "sky_nishita.h"

#include "BLI_array.hh"
#include "BLI_fileops.hh"
#include "BLI_math_rotation_c.hh"
#include "BLI_math_vector.hh"
#include "BLI_mutex.hh"
#include "BLI_noise.hh"
#include "BLI_path_utils.hh"
#include "BLI_task.hh"
#include "BLI_vector.hh"

#include "BKE_appdir.hh"

#include "DNA_color_types.h"
#include "DNA_image_types.h"
#include "DNA_node_types.h"

#include "GPU_capabilities.hh"

#include "IMB_colormanagement.hh"
#include "IMB_imbuf.hh"
#include "IMB_imbuf_types.hh"

#include "NOD_shader.h"

namespace blender::nodes {

/* -------------------------------------------------------------------- */
/** \name Data that comes with BlenderViz
 * \{ */

static std::string sky_data_file(const char *folder, const char *name)
{
  const std::optional<std::string> dir = BKE_appdir_folder_id(BLENDER_SYSTEM_SCRIPTS, folder);
  if (!dir) {
    return "";
  }
  char path[FILE_MAX];
  BLI_path_join(path, sizeof(path), dir->c_str(), name);
  return BLI_exists(path) ? path : "";
}

/** A map, its numbers as they are in the file; black if it is not there. `shrink` halves its
 * size that many times (averaging the pixels). */
static gpu::Texture *sky_map_create(const char *name, const std::string &path, const int shrink = 0)
{
  ImBuf *ibuf = nullptr;
  if (!path.empty()) {
    ColorManagedColorspaceSettings colorspace = {};
    IMB_colormanagement_colorspace_settings_set(
        &colorspace, IMB_colormanagement_role_colorspace_name_get(COLOR_ROLE_DATA));
    ibuf = IMB_load_image_from_filepath(
        path.c_str(), ImBufFlags::ByteData | ImBufFlags::FloatData, &colorspace);
  }
  int2 size(1, 1);
  Array<float4> pixels(1, float4(0.0f));
  if (ibuf && (ibuf->float_data() || ibuf->byte_data())) {
    size = int2(ibuf->x, ibuf->y);
    pixels.reinitialize(int64_t(size.x) * size.y);
    const int channels = ibuf->channels ? ibuf->channels : 4;
    threading::parallel_for(pixels.index_range(), 65536, [&](const IndexRange range) {
      for (const int64_t i : range) {
        float4 &pixel = pixels[i];
        if (const float *data = ibuf->float_data()) {
          for (int c = 0; c < 3; c++) {
            pixel[c] = data[i * channels + std::min(c, channels - 1)];
          }
        }
        else {
          for (int c = 0; c < 3; c++) {
            pixel[c] = ibuf->byte_data()[i * 4 + c] / 255.0f;
          }
        }
        pixel.w = 1.0f;
      }
    });
  }
  if (ibuf) {
    IMB_freeImBuf(ibuf);
  }
  /* Also as often as the graphics card needs: not all take the full 16K map. */
  const int max_size = GPU_max_texture_size();
  for (int step = 0; (step < shrink || std::max(size.x, size.y) > max_size) && size.x >= 2 &&
                     size.y >= 2;
       step++)
  {
    const int2 half = size / 2;
    Array<float4> smaller(int64_t(half.x) * half.y);
    threading::parallel_for(IndexRange(half.y), 64, [&](const IndexRange rows) {
      for (const int64_t y : rows) {
        for (int x = 0; x < half.x; x++) {
          const int64_t a = (2 * y) * size.x + 2 * x;
          const int64_t b = a + size.x;
          smaller[y * half.x + x] = (pixels[a] + pixels[a + 1] + pixels[b] + pixels[b + 1]) *
                                    0.25f;
        }
      }
    });
    pixels = std::move(smaller);
    size = half;
  }
  return GPU_texture_create_2d(name,
                               size.x,
                               size.y,
                               1,
                               gpu::TextureFormat::SFLOAT_16_16_16_16,
                               GPU_TEXTURE_USAGE_SHADER_READ,
                               &pixels[0].x);
}

/**
 * Where the simulated cumulus stand and how tall they grow, at two moments of the simulation: two
 * maps at the end of each moment in `cumulus_les.bin` (see `scene/image_cloud_noise.h` in Cycles).
 */
static gpu::Texture *sky_cumulus_field_create(const std::string &path)
{
  constexpr int size = 256, levels = 72;
  Array<float4> pixels(size * size, float4(0.0f));
  if (FILE *file = BLI_fopen(path.c_str(), "rb")) {
    char magic[4];
    int dims[4];
    Array<uint8_t> slice(size * size);
    if (fread(magic, 1, 4, file) == 4 && memcmp(magic, "LESC", 4) == 0 &&
        fread(dims, sizeof(int), 4, file) == 4 && dims[0] == size && dims[1] == size &&
        dims[2] == levels && dims[3] == 4)
    {
      const int moments[2] = {1, 3};
      for (int i = 0; i < 4; i++) {
        const int64_t index = int64_t(moments[i % 2]) * levels + ((i < 2) ? 70 : 71);
        BLI_fseek(file, 20 + index * size * size, SEEK_SET);
        if (fread(slice.data(), 1, slice.size(), file) != size_t(slice.size())) {
          break;
        }
        for (const int64_t j : slice.index_range()) {
          const float v = slice[j] / 255.0f;
          pixels[j][i] = v * v;
        }
      }
    }
    fclose(file);
  }
  return GPU_texture_create_2d("sky_cumulus_field",
                               size,
                               size,
                               1,
                               gpu::TextureFormat::SFLOAT_16_16_16_16,
                               GPU_TEXTURE_USAGE_SHADER_READ,
                               &pixels[0].x);
}

/* The tiling noise volume the cumulus are carved from, the same as `scene/image_cloud_noise.cpp`
 * in Cycles. */
namespace cloud_noise {

constexpr int RES = 96;

static int wrap(const int i, const int n)
{
  const int r = i % n;
  return (r < 0) ? r + n : r;
}

static float random(const int x, const int y, const int z, const uint32_t seed)
{
  return float(noise::hash(uint32_t(x), uint32_t(y), uint32_t(z), seed)) / float(0xFFFFFFFFu);
}

/** Inverted Worley noise (1 at the feature points), tiling with `cells` cells across. */
static float worley(const int3 voxel, const int cells, const uint32_t seed)
{
  const float3 p = (float3(voxel) + 0.5f) / float(RES) * float(cells);
  const int3 base = int3(math::floor(p));
  float best = 1e10f;
  for (int dz = -1; dz <= 1; dz++) {
    for (int dy = -1; dy <= 1; dy++) {
      for (int dx = -1; dx <= 1; dx++) {
        const int3 cell = base + int3(dx, dy, dz);
        const int x = wrap(cell.x, cells), y = wrap(cell.y, cells), z = wrap(cell.z, cells);
        const float3 point = float3(cell) + float3(random(x, y, z, seed),
                                                   random(x, y, z, seed + 1),
                                                   random(x, y, z, seed + 2));
        best = std::min(best, math::distance_squared(point, p));
      }
    }
  }
  return 1.0f - std::min(sqrtf(best), 1.0f);
}

static float fade(const float t)
{
  return t * t * t * (t * (t * 6.0f - 15.0f) + 10.0f);
}

/** Gradient noise tiling with `period` lattice cells across. */
static float perlin(const float3 p, const int period, const uint32_t seed)
{
  const int3 base = int3(math::floor(p));
  const float3 f = p - float3(base);
  const float3 w(fade(f.x), fade(f.y), fade(f.z));
  float out = 0.0f;
  for (int dz = 0; dz <= 1; dz++) {
    for (int dy = 0; dy <= 1; dy++) {
      for (int dx = 0; dx <= 1; dx++) {
        const int x = wrap(base.x + dx, period);
        const int y = wrap(base.y + dy, period);
        const int z = wrap(base.z + dz, period);
        const float angle = random(x, y, z, seed) * float(M_PI * 2.0);
        const float gz = random(x, y, z, seed + 7) * 2.0f - 1.0f;
        const float r = sqrtf(std::max(1.0f - gz * gz, 0.0f));
        const float d = r * cosf(angle) * (f.x - dx) + r * sinf(angle) * (f.y - dy) +
                        gz * (f.z - dz);
        out += d * (dx ? w.x : 1.0f - w.x) * (dy ? w.y : 1.0f - w.y) * (dz ? w.z : 1.0f - w.z);
      }
    }
  }
  return out;
}

static gpu::Texture *create()
{
  Array<float4> pixels(RES * RES * RES);
  threading::parallel_for(IndexRange(RES), 1, [&](const IndexRange range) {
    for (const int z : range) {
      for (int y = 0; y < RES; y++) {
        for (int x = 0; x < RES; x++) {
          const int3 voxel(x, y, z);
          float p = 0.0f, amp = 1.0f;
          for (int octave = 0; octave < 3; octave++) {
            const int period = 4 << octave;
            p += amp *
                 perlin(float3(voxel) / float(RES) * float(period), period, 11u + uint(octave));
            amp *= 0.5f;
          }
          p = std::clamp(p * 0.7f + 0.5f, 0.0f, 1.0f);
          const float w8 = worley(voxel, 8, 2u);
          const float w16 = worley(voxel, 16, 3u);
          const float low = worley(voxel, 4, 1u) * 0.625f + w8 * 0.25f + w16 * 0.125f;
          pixels[(int64_t(z) * RES + y) * RES + x] = float4(
              /* Perlin-Worley: the Perlin noise remapped by the Worley, billowy and connected. */
              std::clamp((p - (low - 1.0f)) / (1.0f - (low - 1.0f)), 0.0f, 1.0f),
              low,
              w8 * 0.625f + w16 * 0.25f + worley(voxel, 32, 4u) * 0.125f,
              worley(voxel, 4, 21u) * 0.625f + worley(voxel, 8, 22u) * 0.25f +
                  worley(voxel, 16, 23u) * 0.125f);
        }
      }
    }
  });
  return GPU_texture_create_3d("sky_cloud_noise",
                               RES,
                               RES,
                               RES,
                               1,
                               gpu::TextureFormat::SFLOAT_16_16_16_16,
                               GPU_TEXTURE_USAGE_SHADER_READ,
                               pixels.data());
}

}  // namespace cloud_noise

/** \} */

/* -------------------------------------------------------------------- */
/** \name Sky
 * \{ */

/** The table of the clear sky (XYZ) with a light at an elevation. */
struct SkyTable {
  int model;
  float elevation, altitude, air, aerosol, ozone;
  Array<float> pixels;

  bool matches(const NodeTexSky &sky, const float light_elevation) const
  {
    return model == sky.sky_model && elevation == light_elevation && altitude == sky.altitude &&
           air == sky.air_density && aerosol == sky.aerosol_density && ozone == sky.ozone_density;
  }

  float3 sample(const float x, const float y) const
  {
    const float u = std::clamp(x * GPU_SKY_WIDTH - 0.5f, 0.0f, GPU_SKY_WIDTH - 1.001f);
    const float v = std::clamp(y * GPU_SKY_HEIGHT - 0.5f, 0.0f, GPU_SKY_HEIGHT - 1.001f);
    const int2 i = int2(int(u), int(v));
    const float2 f(u - i.x, v - i.y);
    auto at = [&](const int px, const int py) {
      return float3(&pixels[(int64_t(py) * GPU_SKY_WIDTH + px) * 4]);
    };
    return math::interpolate(math::interpolate(at(i.x, i.y), at(i.x + 1, i.y), f.x),
                             math::interpolate(at(i.x, i.y + 1), at(i.x + 1, i.y + 1), f.x),
                             f.y);
  }
};

/** The last few tables are kept, for they take a while, and most settings do not change them. */
static std::shared_ptr<const SkyTable> sky_table_get(const NodeTexSky &sky, const float elevation)
{
  static Mutex mutex;
  static Vector<std::shared_ptr<const SkyTable>> tables;
  {
    std::scoped_lock lock(mutex);
    for (const std::shared_ptr<const SkyTable> &table : tables) {
      if (table->matches(sky, elevation)) {
        return table;
      }
    }
  }
  std::shared_ptr<SkyTable> table = std::make_shared<SkyTable>(
      SkyTable{sky.sky_model,
               elevation,
               sky.altitude,
               sky.air_density,
               sky.aerosol_density,
               sky.ozone_density,
               Array<float>(4 * GPU_SKY_WIDTH * GPU_SKY_HEIGHT, 0.0f)});
  if (sky.sky_model == SHD_SKY_SINGLE_SCATTERING) {
    SKY_single_scattering_precompute_texture(table->pixels.data(),
                                             4,
                                             GPU_SKY_WIDTH,
                                             GPU_SKY_HEIGHT,
                                             elevation,
                                             sky.altitude,
                                             sky.air_density,
                                             sky.aerosol_density,
                                             sky.ozone_density);
  }
  else {
    SKY_multiple_scattering_precompute_texture(table->pixels.data(),
                                               4,
                                               GPU_SKY_WIDTH,
                                               GPU_SKY_HEIGHT,
                                               elevation,
                                               sky.altitude,
                                               sky.air_density,
                                               sky.aerosol_density,
                                               sky.ozone_density);
  }
  std::scoped_lock lock(mutex);
  if (tables.size() >= 8) {
    tables.remove(0);
  }
  tables.append(table);
  return table;
}

static void sun_pixels(const NodeTexSky &sky,
                       const float elevation,
                       const float size,
                       const float altitude,
                       float3 &r_bottom,
                       float3 &r_top)
{
  if (sky.sky_model == SHD_SKY_SINGLE_SCATTERING) {
    SKY_single_scattering_precompute_sun(
        elevation, size, altitude, sky.air_density, sky.aerosol_density, r_bottom, r_top);
  }
  else {
    SKY_multiple_scattering_precompute_sun(elevation,
                                           size,
                                           altitude,
                                           sky.air_density,
                                           sky.aerosol_density,
                                           sky.ozone_density,
                                           r_bottom,
                                           r_top);
  }
}

static float disc_solid_angle(const float diameter)
{
  return float(M_PI * 2.0) * (1.0f - cosf(diameter * 0.5f));
}

static float sun_diameter(const NodeTexSky &sky)
{
  return std::max(sky.sun_size, 0.0005f);
}

static float moon_diameter(const NodeTexSky &sky)
{
  return std::max(sky.moon_size, 0.0005f);
}

static bool has_moon(const NodeTexSky &sky)
{
  return sky.use_night && sky.use_moon && sky.moon_elevation > -moon_diameter(sky);
}

/**
 * Moonlight compared to sunlight. A thin crescent gives far less light than its width: the moon
 * reflects best straight back.
 */
static float moon_scale(const NodeTexSky &sky)
{
  const float lit = 0.5f - 0.5f * cosf(float(M_PI * 2.0) * sky.moon_phase);
  return std::max(sky.moon_strength, 0.0f) / 300.0f * powf(std::max(lit, 0.0f), 1.5f);
}

/** The light of a sun in the place of the moon. */
static float3 moon_irradiance(const NodeTexSky &sky, const float altitude)
{
  const float size = 0.0095f;
  float3 bottom, top;
  sun_pixels(sky, sky.moon_elevation, size, altitude, bottom, top);
  return (bottom + top) * (0.5f * disc_solid_angle(size));
}

static float3 sun_irradiance(const NodeTexSky &sky, const float elevation, const float altitude)
{
  const float size = sun_diameter(sky);
  float3 bottom, top;
  sun_pixels(sky, elevation, size, altitude, bottom, top);
  return (bottom + top) * (0.5f * disc_solid_angle(size) * sky.sun_intensity);
}

static float3 direction_get(const float elevation, const float rotation)
{
  return float3(
      -cosf(elevation) * sinf(rotation), cosf(elevation) * cosf(rotation), sinf(elevation));
}

/** What the parts of the sky share. */
struct SkyState {
  const NodeTexSky &sky;
  const SkyXYZToRGB &to_rgb;
  float3 sun_direction;
  float sun_elevation;
  float3 moon_direction;
  /** Clouds are lit by the sun, or at night by the moon. */
  bool moon_lights_clouds;
  float3 ambient_above;
  float3 ambient_below;

  float3 rgb(const float3 &xyz) const
  {
    return math::max(float3(math::dot(float3(to_rgb.r), xyz),
                            math::dot(float3(to_rgb.g), xyz),
                            math::dot(float3(to_rgb.b), xyz)),
                     float3(0.0f));
  }

  float3 cloud_light(const float altitude) const
  {
    return moon_lights_clouds ? moon_irradiance(sky, altitude) * moon_scale(sky) :
                                sun_irradiance(sky, sun_elevation, altitude);
  }
};

static float sky_loop_frames(const NodeTexSky &sky);

static bool link_night(GPUMaterial *mat,
                       const SkyState &state,
                       GPUNodeLink *co,
                       GPUNodeLink **color)
{
  const NodeTexSky &sky = state.sky;
  /* 0 by day to 1 at night. */
  const float down = std::clamp((-RAD2DEGF(state.sun_elevation) - 3.0f) / 11.0f, 0.0f, 1.0f);
  const float night = down * down * (3.0f - 2.0f * down);

  const float4 stars(night,
                     float(sky.night_seed),
                     sky.use_stars ? std::max(sky.star_strength, 0.0f) : 0.0f,
                     std::clamp(sky.star_amount, 0.0f, 1.0f));
  const float4 settings(0.0004f * std::max(sky.star_size, 0.01f),
                        sky.use_milky_way ? 0.13f * std::max(sky.milky_way_strength, 0.0f) : 0.0f,
                        6360.0f + sky.altitude / 1000.0f,
                        -SKY_earth_intersection_angle(sky.altitude));

  /* The core is 12 degrees up, in the direction of the rotation; the band rises from it. */
  const float azimuth = float(M_PI_2) - sky.star_rotation;
  const float up = DEG2RADF(12.0f);
  const float3 center(cosf(up) * cosf(azimuth), cosf(up) * sinf(azimuth), sinf(up));
  const float3 side(-sinf(azimuth), cosf(azimuth), 0.0f);
  const float3 pole = math::cross(center, side) * cosf(sky.star_tilt) + side * sinf(sky.star_tilt);

  float radius = 0.0f, halo = 0.0f, guided = 0.0f;
  float3 disc(0.0f), face(0.0f);
  const float phase = float(M_PI * 2.0) * sky.moon_phase;
  if (has_moon(sky)) {
    radius = moon_diameter(sky) * 0.5f;
    const float3 light = state.rgb(moon_irradiance(sky, sky.altitude));
    /* An even disc: the same light whatever its size. */
    disc = light * (moon_scale(sky) / disc_solid_angle(radius * 2.0f));
    /* Seen through the same air as the sun: low down it is dimmer and redder (a sun high up in
     * clear air gives about 130). */
    face = light * (0.9f * std::max(sky.moon_brightness, 0.0f) / 130.0f);
    halo = 0.5f * (0.5f - 0.5f * cosf(phase)) * night *
           std::clamp(sky.aerosol_density, 0.0f, 4.0f);
    /* With the sun up the moonlight does not count. */
    guided = (moon_scale(sky) > 0.0f && state.sun_elevation < DEG2RADF(-4.0f)) ? 1.0f : 0.0f;
    if (guided > 0.0f) {
      GPU_material_moonlight_set(mat, float2(math::reduce_max(light) * moon_scale(sky), radius));
    }
  }

  const float glow = 0.0035f * std::max(sky.night_glow, 0.0f);
  const float4 pole_halo(pole, halo);
  const float4 center_radius(center, radius);
  const float4 glow_light(0.45f * glow, 0.62f * glow, glow, guided);
  const float aurora = sky.use_aurora ? std::max(sky.aurora_strength, 0.0f) : 0.0f;
  const float4 phase_aurora(
      sinf(phase), -cosf(phase), aurora, std::clamp(sky.aurora_amount, 0.0f, 1.0f));
  const float4 aurora_settings(sky.aurora_direction,
                               std::clamp(sky.aurora_red, 0.0f, 1.0f),
                               std::max(sky.aurora_speed, 0.0f),
                               sky_loop_frames(sky));
  if (night > 0.0f && aurora > 0.0f && aurora_settings.z > 0.0f) {
    GPU_material_flag_set(mat, GPU_MATFLAG_SCENE_TIME);
  }

  /* The Milky Way at the chosen size: each its own texture. */
  static const char *milky_names[3] = {"sky_milky_way", "sky_milky_way_8k", "sky_milky_way_4k"};
  const int milky_shrink = std::clamp(int(sky.milky_way_resolution), 0, 2);

  /* Only loaded once they are used. */
  auto map = [&](const bool use, const char *name, const char *file, const int shrink = 0) {
    gpu::Texture **texture = use ?
                                 GPU_material_shared_texture(
                                     name,
                                     [&]() {
                                       return sky_map_create(
                                           name,
                                           sky_data_file("presets/cycles/night_sky", file),
                                           shrink);
                                     }) :
                                 GPU_material_shared_texture("sky_no_map", []() {
                                   return sky_map_create("sky_no_map", "");
                                 });
    return GPU_image_shared(mat,
                            texture,
                            false,
                            {GPU_SAMPLER_FILTERING_LINEAR,
                             GPU_SAMPLER_EXTEND_MODE_REPEAT,
                             GPU_SAMPLER_EXTEND_MODE_EXTEND});
  };

  return GPU_link(mat,
                  "node_tex_sky_night",
                  co,
                  *color,
                  GPU_uniform(stars),
                  GPU_uniform(settings),
                  GPU_uniform(pole_halo),
                  GPU_uniform(center_radius),
                  GPU_uniform(glow_light),
                  GPU_uniform(disc),
                  GPU_uniform(face),
                  GPU_uniform(state.moon_direction),
                  GPU_uniform(phase_aurora),
                  GPU_uniform(aurora_settings),
                  map(sky.use_milky_way,
                      milky_names[milky_shrink],
                      "milky_way.exr",
                      milky_shrink),
                  map(sky.use_moon, "sky_moon", "moon.jpg"),
                  GPU_kernel_globals(),
                  GPU_shading_data(),
                  color);
}

/** Sky Loop: its length in frames, 0 without. */
static float sky_loop_frames(const NodeTexSky &sky)
{
  return sky.use_loop ? float(std::max(sky.loop_frames, 2)) : 0.0f;
}

/** Sky Loop: its length (frames) and 1 for a Repeating Sky. */
static float4 sky_loop(const NodeTexSky &sky, const bool can_repeat)
{
  return float4(sky_loop_frames(sky), (can_repeat && sky.loop_wind == 1) ? 1.0f : 0.0f, 0, 0);
}

/** Position of a cloud layer in xy and how far the wind moves it per second in zw (km). */
static float4 cloud_offset(const NodeTexSky &sky, const float wind_speed)
{
  const float speed = std::max(wind_speed, 0.0f) * std::max(sky.cloud_time_lapse, 1.0f);
  return float4(sky.cloud_offset[0],
                sky.cloud_offset[1],
                speed * cosf(sky.cloud_direction),
                speed * sinf(sky.cloud_direction)) /
         1000.0f;
}

static bool link_cirrus(GPUMaterial *mat,
                        const bNode &node,
                        const SkyState &state,
                        GPUNodeLink *co,
                        GPUNodeLink **color)
{
  const NodeTexSky &sky = state.sky;
  const float eye = sky.altitude / 1000.0f;
  const float h = std::max(sky.cloud_altitude / 1000.0f - eye, 0.0f);
  if (h <= 0.0f) {
    return true;
  }
  /* Rayleigh (8 km scale height) and aerosols (1.2 km) between the eye and the clouds. */
  const float rayleigh = sky.air_density * 8.0f * (1.0f - expf(-h / 8.0f));
  const float mie = sky.aerosol_density * 0.0233f * 1.2f * (1.0f - expf(-h / 1.2f));

  const float3 light_dir = state.moon_lights_clouds ? state.moon_direction : state.sun_direction;
  const float4 sun(state.cloud_light(sky.cloud_altitude), h);
  const float4 shape1(6360.0f + eye, sky.cloud_amount, sky.cloud_density, sky.cloud_direction);
  const float4 shape2(std::max(sky.cloud_scale, 0.01f),
                      sky.cloud_turbulence,
                      std::clamp(sky.cloud_dapple, 0.0f, 1.0f),
                      sky.cloud_comb);
  const float4 offset = cloud_offset(sky, sky.cirrus_wind_speed);
  const float4 air(0.0058f * rayleigh + mie,
                   0.0135f * rayleigh + mie,
                   0.0331f * rayleigh + mie,
                   1.0f - expf(-h / 8.0f));
  const float4 map1(float(sky.cloud_seed),
                    std::clamp(sky.cloud_map_shading, 0.0f, 1.0f),
                    std::clamp(sky.cloud_detail, 0.0f, 1.0f),
                    std::clamp(sky.cloud_edge_softness, 0.0f, 1.0f));
  const float edge_detail = std::clamp(sky.cloud_edge_detail, 0.0f, 1.0f);
  if (sky.cirrus_wind_speed > 0.0f) {
    GPU_material_flag_set(mat, GPU_MATFLAG_SCENE_TIME);
  }

  if (node.id) {
    /* Clouds from a photo. */
    return GPU_link(mat,
                    "node_tex_sky_cirrus_map",
                    co,
                    *color,
                    GPU_uniform(light_dir),
                    GPU_uniform(sun),
                    GPU_uniform(shape1),
                    GPU_uniform(shape2),
                    GPU_uniform(offset),
                    GPU_uniform(air),
                    GPU_uniform(map1),
                    GPU_uniform(&edge_detail),
                    GPU_uniform(sky_loop(sky, false)),
                    GPU_uniform(state.ambient_above),
                    GPU_uniform(state.ambient_below),
                    GPU_uniform(state.to_rgb.r),
                    GPU_uniform(state.to_rgb.g),
                    GPU_uniform(state.to_rgb.b),
                    GPU_image(mat,
                              reinterpret_cast<Image *>(node.id),
                              nullptr,
                              {GPU_SAMPLER_FILTERING_LINEAR,
                               GPU_SAMPLER_EXTEND_MODE_EXTEND,
                               GPU_SAMPLER_EXTEND_MODE_EXTEND}),
                    GPU_kernel_globals(),
                    color);
  }
  float4 loop = sky_loop(sky, true);
  loop.z = float(sky.cloud_style);
  return GPU_link(mat,
                  "node_tex_sky_cirrus",
                  co,
                  *color,
                  GPU_uniform(light_dir),
                  GPU_uniform(sun),
                  GPU_uniform(shape1),
                  GPU_uniform(shape2),
                  GPU_uniform(offset),
                  GPU_uniform(air),
                  GPU_uniform(map1),
                  GPU_uniform(&edge_detail),
                  GPU_uniform(loop),
                  GPU_uniform(state.ambient_above),
                  GPU_uniform(state.ambient_below),
                  GPU_uniform(state.to_rgb.r),
                  GPU_uniform(state.to_rgb.g),
                  GPU_uniform(state.to_rgb.b),
                  GPU_kernel_globals(),
                  color);
}

static bool link_cumulus(GPUMaterial *mat,
                         const SkyState &state,
                         GPUNodeLink *co,
                         GPUNodeLink *clear_sky,
                         GPUNodeLink **color)
{
  const std::string field_path = sky_data_file("presets/cycles/cumulus", "cumulus_les.bin");
  if (field_path.empty()) {
    return true;
  }
  const NodeTexSky &sky = state.sky;
  const float base = std::max(sky.cumulus_altitude - sky.altitude, 100.0f);
  const float thickness = std::max(sky.cumulus_thickness, 100.0f);
  const float size = std::max(sky.cumulus_size, 0.05f);

  const float3 light_dir = state.moon_lights_clouds ? state.moon_direction : state.sun_direction;
  /* Low sunlight crosses more air to reach the base, so at sunset the bottoms of tall clouds glow
   * redder than their tops. */
  const float4 sun(state.cloud_light(sky.altitude + base), 6360.0f + sky.altitude / 1000.0f);
  const float4 sun_top(state.cloud_light(sky.altitude + base + thickness),
                       std::clamp(sky.cumulus_coverage, 0.0f, 1.0f));
  const float4 shape1(base / 1000.0f,
                      thickness / 1000.0f,
                      60.0f * std::max(sky.cumulus_density, 0.0f),
                      6.4f * size);
  const float4 offset = cloud_offset(sky, sky.cloud_wind_speed);
  const float4 air(0.0058f * sky.air_density,
                   0.0135f * sky.air_density,
                   0.0331f * sky.air_density,
                   0.0233f * sky.aerosol_density);
  const float evolution = std::max(sky.cumulus_evolution, 0.0f);
  const float4 shape2(float(sky.cloud_seed),
                      std::clamp(sky.cumulus_clusters, 0.0f, 1.0f),
                      evolution * std::max(sky.cloud_time_lapse, 1.0f) / 1200.0f,
                      (evolution > 0.0f) ? 1.0f : 0.0f);
  if (sky.cloud_wind_speed > 0.0f || evolution > 0.0f) {
    GPU_material_flag_set(mat, GPU_MATFLAG_SCENE_TIME);
  }

  const GPUSamplerState tiling = {GPU_SAMPLER_FILTERING_LINEAR,
                                  GPU_SAMPLER_EXTEND_MODE_REPEAT,
                                  GPU_SAMPLER_EXTEND_MODE_REPEAT};
  return GPU_link(
      mat,
      "node_tex_sky_cumulus",
      co,
      *color,
      clear_sky,
      GPU_uniform(light_dir),
      GPU_uniform(sun),
      GPU_uniform(sun_top),
      GPU_uniform(shape1),
      GPU_uniform(offset),
      GPU_uniform(air),
      GPU_uniform(shape2),
      GPU_uniform(sky_loop(sky, true)),
      GPU_uniform(state.ambient_above),
      GPU_uniform(state.ambient_below),
      GPU_uniform(state.to_rgb.r),
      GPU_uniform(state.to_rgb.g),
      GPU_uniform(state.to_rgb.b),
      GPU_image_shared(
          mat, GPU_material_shared_texture("sky_cloud_noise", cloud_noise::create), true, tiling),
      GPU_image_shared(
          mat,
          GPU_material_shared_texture("sky_cumulus_field",
                                      [&]() { return sky_cumulus_field_create(field_path); }),
          false,
          tiling),
      GPU_kernel_globals(),
      GPU_shading_data(),
      color);
}

static bool use_cirrus(const NodeTexSky &sky)
{
  return sky.use_clouds && sky.cloud_density > 0.0f;
}

static bool use_cumulus(const NodeTexSky &sky)
{
  return sky.use_cumulus && sky.cumulus_density > 0.0f && sky.cumulus_coverage > 0.0f;
}

bool tex_sky_has_extras(const NodeTexSky &sky)
{
  return ELEM(sky.sky_model, SHD_SKY_SINGLE_SCATTERING, SHD_SKY_MULTIPLE_SCATTERING) &&
         (sky.use_night || use_cirrus(sky) || use_cumulus(sky));
}

bool tex_sky_gpu_link_extras(GPUMaterial *mat,
                             const bNode &node,
                             const float sun_elevation,
                             const float sun_rotation,
                             const SkyXYZToRGB &to_rgb,
                             GPUNodeStack *in,
                             GPUNodeStack *out)
{
  const NodeTexSky &sky = *static_cast<const NodeTexSky *>(node.storage);

  /* The moon turns the same way around as the sun. */
  const float turn = float(M_PI * 2.0);
  const float moon_rotation = turn - (sky.moon_rotation - turn * floorf(sky.moon_rotation / turn));
  const float moonlight = has_moon(sky) ? moon_scale(sky) : 0.0f;

  const std::shared_ptr<const SkyTable> sun_table = sky_table_get(sky, sun_elevation);
  const std::shared_ptr<const SkyTable> moon_table = (moonlight > 0.0f) ?
                                                         sky_table_get(sky, sky.moon_elevation) :
                                                         nullptr;

  SkyState state{sky, to_rgb};
  state.sun_direction = direction_get(sun_elevation, sun_rotation);
  state.sun_elevation = sun_elevation;
  state.moon_direction = direction_get(sky.moon_elevation, moon_rotation);
  state.moon_lights_clouds = has_moon(sky) &&
                             moon_irradiance(sky, sky.cloud_altitude).y * moonlight >
                                 sun_irradiance(sky, sun_elevation, sky.cloud_altitude).y;

  /* Light around the clouds, from the same tables as the sky itself (their y is
   * sqrt(elevation / 90 degrees) / 2 + 1/2; x goes around, so a ring averages). */
  auto table = [&](const float x, const float y) {
    float3 xyz = sun_table->sample(x, y);
    if (moon_table) {
      xyz += moon_table->sample(x, y) * moonlight;
    }
    return xyz;
  };
  float3 above = table(0.5f, 1.0f) * 2.0f;
  float3 horizon(0.0f);
  for (int k = 0; k < 6; k++) {
    const float x = (k + 0.5f) / 6.0f;
    above += table(x, 0.8118f);   /* 35 degrees */
    horizon += table(x, 0.5913f); /* 3 degrees */
  }
  state.ambient_above = above / 8.0f;
  state.ambient_below = horizon / 6.0f;

  /* The clear sky and the sun. */
  const bool sun_disc = sky.sun_disc && !(sky.use_night && sky.use_night_sun_down);
  float3 pixel_bottom, pixel_top;
  sun_pixels(sky, sun_elevation, sun_diameter(sky), sky.altitude, pixel_bottom, pixel_top);
  const float4 sun_params(sun_elevation,
                          sun_disc ? sun_diameter(sky) : -1.0f,
                          sky.sun_intensity,
                          -SKY_earth_intersection_angle(sky.altitude));
  const float2 moon(moon_rotation, moonlight);
  /* To fix pole issue we clamp the v coordinate. */
  const GPUSamplerState sampler = {GPU_SAMPLER_FILTERING_LINEAR,
                                   GPU_SAMPLER_EXTEND_MODE_REPEAT,
                                   GPU_SAMPLER_EXTEND_MODE_EXTEND};
  float layer, moon_layer;
  /* Always two, so that the shader stays the same when the moon is turned on or off. */
  GPUNodeLink *sky_texture = GPU_image_sky(
      mat, GPU_SKY_WIDTH, GPU_SKY_HEIGHT, sun_table->pixels.data(), &layer, sampler);
  GPU_image_sky_add_layer(mat, (moon_table ? moon_table : sun_table)->pixels.data(), &moon_layer);

  GPUNodeLink *co = in[0].link;
  GPUNodeLink *color, *clear_sky;
  if (!GPU_link(mat,
                "node_tex_sky_nishita_moonlit",
                co,
                GPU_uniform(&sun_rotation),
                GPU_uniform(to_rgb.r),
                GPU_uniform(to_rgb.g),
                GPU_uniform(to_rgb.b),
                GPU_uniform(pixel_bottom),
                GPU_uniform(pixel_top),
                GPU_uniform(sun_params),
                GPU_uniform(moon),
                sky_texture,
                GPU_constant(&layer),
                GPU_constant(&moon_layer),
                &color,
                &clear_sky))
  {
    return false;
  }

  bool ok = true;
  if (sky.use_night) {
    ok = ok && link_night(mat, state, co, &color);
  }
  if (use_cirrus(sky)) {
    ok = ok && link_cirrus(mat, node, state, co, &color);
  }
  if (use_cumulus(sky)) {
    ok = ok && link_cumulus(mat, state, co, clear_sky, &color);
  }
  out[0].link = color;
  return ok;
}

/** \} */

}  // namespace blender::nodes
