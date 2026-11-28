/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: Apache-2.0 */

/* BlenderViz: the tileable 3D noise the cumulus clouds of the Sky Texture are carved from
 * (kernel/svm/sky_cumulus.h). */

#pragma once

#include "scene/image_loader.h"

CCL_NAMESPACE_BEGIN

/* A RES^3 volume stored as GRID x GRID slices of TILE x TILE pixels (one pixel of wrapped border
 * around each slice, so filtering within a slice tiles seamlessly). Channels: R Perlin-Worley
 * (the billowy base shape), G and B Worley at two frequencies (to carve it), A fine Worley (the
 * erosion detail). */
#define CLOUD_NOISE_RES 96
#define CLOUD_NOISE_TILE 98
#define CLOUD_NOISE_GRID 10

class CloudNoiseLoader : public ImageLoader {
 public:
  CloudNoiseLoader() = default;
  ~CloudNoiseLoader() override = default;

  bool load_metadata(ImageMetaData &metadata,
                     const ImageLoaderParams &params,
                     Progress &progress) override;

  bool load_pixels(const ImageMetaData &metadata, void *pixels) override;

  string name() const override;

  bool equals(const ImageLoader &other) const override;
};

/* Cumulus from a large-eddy simulation (scene/image_cloud_noise.cpp reads cumulus_les.bin): up to
 * four moments of a simulated cumulus field, one per channel, as NZ slices of NX x NY in a grid of
 * tiles with a wrapped border (the simulation is periodic, so it tiles). Must match
 * kernel/svm/sky_cumulus.h. */
#define CLOUD_LES_RES 256
#define CLOUD_LES_TILE 258
#define CLOUD_LES_NZ 72
#define CLOUD_LES_COLS 9

class CloudLESLoader : public ImageLoader {
 public:
  explicit CloudLESLoader(const string &path) : path_(path) {}
  ~CloudLESLoader() override = default;

  bool load_metadata(ImageMetaData &metadata,
                     const ImageLoaderParams &params,
                     Progress &progress) override;

  bool load_pixels(const ImageMetaData &metadata, void *pixels) override;

  string name() const override;

  bool equals(const ImageLoader &other) const override;

 private:
  string path_;
};

/* A library of single simulated cumulus (cumulus_stamps.bin) for the scattered cumulus: N clouds,
 * each NXY x NXY x NZ, four per pixel (one per channel), slices in a grid of tiles with a 1 pixel
 * border. Must match kernel/svm/sky_cumulus.h. */
#define CLOUD_STAMP_RES 96
#define CLOUD_STAMP_TILE 98
#define CLOUD_STAMP_NZ 72
#define CLOUD_STAMP_N 32
#define CLOUD_STAMP_COLS 24

class CloudStampLoader : public ImageLoader {
 public:
  explicit CloudStampLoader(const string &path) : path_(path) {}
  ~CloudStampLoader() override = default;

  bool load_metadata(ImageMetaData &metadata,
                     const ImageLoaderParams &params,
                     Progress &progress) override;

  bool load_pixels(const ImageMetaData &metadata, void *pixels) override;

  string name() const override;

  bool equals(const ImageLoader &other) const override;

 private:
  string path_;
};

CCL_NAMESPACE_END
