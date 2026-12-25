/* SPDX-FileCopyrightText: 2006 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup render
 */

#include <algorithm>
#include <cerrno>
#include <cstdio>
#include <cstdlib>
#include <cstring>

#include "MEM_guardedalloc.h"

#include "BLI_hash_md5.hh"
#include "BLI_listbase.hh"
#include "BLI_math_half.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_math_vector_types.hh"
#include "BLI_path_utils.hh"
#include "BLI_rect.hh"
#include "BLI_string.hh"
#include "BLI_string_utf8.hh"
#include "BLI_string_utils.hh"
#include "BLI_task.hh"
#include "BLI_utildefines.hh"
#include "BLI_vector.hh"
#include "BLI_vector_set.hh"

#include "DNA_layer_types.h"
#include "DNA_userdef_types.h"

#include "BKE_appdir.hh"
#include "BKE_image.hh"
#include "BKE_image_format.hh"
#include "BKE_image_save.hh"
#include "BKE_layer.hh"
#include "BKE_main.hh"
#include "BKE_report.hh"
#include "BKE_scene.hh"

#include "IMB_colormanagement.hh"
#include "IMB_imbuf.hh"
#include "IMB_imbuf_types.hh"
#include "IMB_openexr.hh"
#include "IMB_partial_update.hh"

#include "CLG_log.h"

#ifdef WITH_OPENIMAGEDENOISE
#  include <OpenImageDenoise/oidn.hpp>
#endif

#include "render_result.h"
#include "render_types.h"

namespace blender {

/* -------------------------------------------------------------------- */
/** \name Free
 * \{ */

static void render_result_views_free(RenderResult *rr)
{
  while (rr->views.first()) {
    RenderView *rv = rr->views.first();
    BLI_remlink(&rr->views, rv);

    IMB_freeImBuf(rv->ibuf);

    MEM_delete(rv);
  }

  rr->have_combined = false;
}

void render_result_free(RenderResult *rr)
{
  if (rr == nullptr) {
    return;
  }

  /* Only actually free when RenderResult when the render result has zero users which is its
   * default state.
   * There is no need to lock as the user-counted render results are protected by mutex at the
   * higher call stack level. */
  if (rr->user_counter > 0) {
    --rr->user_counter;
    return;
  }

  while (rr->layers.first()) {
    RenderLayer *rl = rr->layers.first();

    while (rl->passes.first()) {
      RenderPass *rpass = rl->passes.first();

      IMB_freeImBuf(rpass->ibuf);
      MEM_SAFE_DELETE(rpass->light_mix_base);

      BLI_freelinkN(&rl->passes, rpass);
    }
    BLI_remlink(&rr->layers, rl);
    MEM_delete(rl);
  }

  render_result_views_free(rr);

  IMB_freeImBuf(rr->ibuf);

  if (rr->text) {
    MEM_delete(rr->text);
  }
  if (rr->error) {
    MEM_delete(rr->error);
  }

  BKE_stamp_data_free(rr->stamp_data);

  MEM_delete(rr);
}

void render_result_free_list(ListBaseT<RenderResult> *lb, RenderResult *rr)
{
  RenderResult *rrnext;

  for (; rr; rr = rrnext) {
    rrnext = rr->next;

    if (lb && lb->first_) {
      BLI_remlink(lb, rr);
    }

    render_result_free(rr);
  }
}

void render_result_free_gpu_texture_caches(RenderResult *rr)
{
  for (RenderLayer &rl : rr->layers) {
    for (RenderPass &rpass : rl.passes) {
      IMB_free_gpu_textures(rpass.ibuf);
    }
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Multi-View
 * \{ */

void render_result_views_shallowcopy(RenderResult *dst, RenderResult *src)
{
  if (dst == nullptr || src == nullptr) {
    return;
  }

  for (RenderView &rview : src->views) {
    RenderView *rv;

    rv = MEM_new<RenderView>("new render view");
    BLI_addtail(&dst->views, rv);

    STRNCPY_UTF8(rv->name, rview.name);

    rv->ibuf = rview.ibuf;
  }
}

void render_result_views_shallowdelete(RenderResult *rr)
{
  if (rr == nullptr) {
    return;
  }

  while (rr->views.first()) {
    RenderView *rv = rr->views.first();
    BLI_remlink(&rr->views, rv);
    MEM_delete(rv);
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name New
 * \{ */

static void assign_render_pass_ibuf_colorspace(RenderPass &render_pass)
{
  if (RE_RenderPassIsColor(&render_pass)) {
    return;
  }

  const char *data_colorspace = IMB_colormanagement_role_colorspace_name_get(COLOR_ROLE_DATA);
  IMB_colormanagement_assign_float_colorspace(render_pass.ibuf, data_colorspace);
}

static void render_layer_allocate_pass(RenderResult *rr, RenderPass *rp)
{
  if (rp->ibuf && rp->ibuf->float_data()) {
    return;
  }

  /* NOTE: In-lined manual allocation to support floating point buffers of an arbitrary number of
   * channels. */

  const size_t rectsize = size_t(rr->rectx) * rr->recty * rp->channels;
  float *buffer_data = MEM_new_array_zeroed<float>(rectsize, rp->name);

  rp->ibuf = IMB_allocImBuf(rr->rectx, rr->recty, ImBufFlags::Zero);
  rp->ibuf->color_mode = IMB_color_mode_from_channels(rp->channels);
  rp->ibuf->channels = rp->channels;
  copy_v2_v2_db(rp->ibuf->ppm, rr->ppm);
  rp->ibuf->assign_float_data(buffer_data);
  assign_render_pass_ibuf_colorspace(*rp);

  if (STREQ(rp->name, RE_PASSNAME_VECTOR)) {
    /* initialize to max speed */
    for (int x = rectsize - 1; x >= 0; x--) {
      buffer_data[x] = PASS_VECTOR_MAX;
    }
  }
  else if (STREQ(rp->name, RE_PASSNAME_DEPTH)) {
    for (int x = rectsize - 1; x >= 0; x--) {
      buffer_data[x] = 1e10f;
    }
  }
}

RenderPass *render_layer_add_pass(RenderResult *rr,
                                  RenderLayer *rl,
                                  int channels,
                                  const char *name,
                                  const char *viewname,
                                  const char *chan_id,
                                  const bool allocate)
{
  const int view_id = BLI_findstringindex(&rr->views, viewname, offsetof(RenderView, name));
  RenderPass *rpass = MEM_new<RenderPass>(name);

  rpass->channels = channels;
  rpass->rectx = rl->rectx;
  rpass->recty = rl->recty;
  rpass->view_id = view_id;

  STRNCPY(rpass->name, name);
  STRNCPY(rpass->chan_id, chan_id);
  STRNCPY(rpass->view, viewname);
  RE_render_result_full_channel_name(
      rpass->fullname, nullptr, rpass->name, rpass->view, rpass->chan_id, -1);

  BLI_addtail(&rl->passes, rpass);

  if (allocate) {
    render_layer_allocate_pass(rr, rpass);
  }
  else {
    /* The result contains non-allocated pass now, so tag it as such. */
    rr->passes_allocated = false;
  }

  return rpass;
}

RenderResult *render_result_new(Render *re,
                                const rcti *partrct,
                                const char *layername,
                                const char *viewname)
{
  RenderResult *rr;
  RenderLayer *rl;
  int rectx, recty;

  rectx = BLI_rcti_size_x(partrct);
  recty = BLI_rcti_size_y(partrct);

  if (rectx <= 0 || recty <= 0) {
    return nullptr;
  }

  rr = MEM_new<RenderResult>("new render result");
  rr->rectx = rectx;
  rr->recty = recty;

  BKE_scene_ppm_get(&re->r, rr->ppm);

  /* tilerect is relative coordinates within render disprect. do not subtract crop yet */
  rr->tilerect.xmin = partrct->xmin - re->disprect.xmin;
  rr->tilerect.xmax = partrct->xmax - re->disprect.xmin;
  rr->tilerect.ymin = partrct->ymin - re->disprect.ymin;
  rr->tilerect.ymax = partrct->ymax - re->disprect.ymin;

  rr->passes_allocated = false;

  render_result_views_new(rr, &re->r);

  /* Check render-data for amount of layers. */
  FOREACH_VIEW_LAYER_TO_RENDER_BEGIN (re, view_layer) {
    if (layername && layername[0]) {
      if (!STREQ(view_layer->name, layername)) {
        continue;
      }
    }

    rl = MEM_new<RenderLayer>("new render layer");
    BLI_addtail(&rr->layers, rl);

    STRNCPY_UTF8(rl->name, view_layer->name);
    rl->layflag = view_layer->layflag;

    rl->passflag = view_layer->passflag;

    rl->rectx = rectx;
    rl->recty = recty;

    for (RenderView &rv : rr->views) {
      const char *view = rv.name;

      if (viewname && viewname[0]) {
        if (!STREQ(view, viewname)) {
          continue;
        }
      }

      /* A render-layer should always have a "Combined" pass. */
      render_layer_add_pass(rr, rl, 4, "Combined", view, "RGBA", false);
    }
  }
  FOREACH_VIEW_LAYER_TO_RENDER_END;

  /* Preview-render doesn't do layers, so we make a default one. */
  if (rr->layers.is_empty() && !(layername && layername[0])) {
    rl = MEM_new<RenderLayer>("new render layer");
    BLI_addtail(&rr->layers, rl);

    rl->rectx = rectx;
    rl->recty = recty;

    for (RenderView &rv : rr->views) {
      const char *view = rv.name;

      if (viewname && viewname[0]) {
        if (!STREQ(view, viewname)) {
          continue;
        }
      }

      /* A render-layer should always have a "Combined" pass. */
      render_layer_add_pass(rr, rl, 4, RE_PASSNAME_COMBINED, view, "RGBA", false);
    }

    /* NOTE: this has to be in sync with `scene.cc`. */
    rl->layflag = SCE_LAY_FLAG_DEFAULT;
    rl->passflag = SCE_PASS_COMBINED;

    re->single_view_layer[0] = '\0';
  }

  return rr;
}

bool render_result_is_kept_uncropped(const Render *re)
{
  if (!RE_render_keep_result_get() || re->result == nullptr) {
    return false;
  }
  if ((re->r.mode & R_BORDER) == 0 || (re->r.mode & R_CROP) != 0) {
    return false;
  }
  if (re->rectx == re->winx && re->recty == re->winy) {
    /* The region is the whole frame. */
    return false;
  }
  return re->result->rectx == re->winx && re->result->recty == re->winy &&
         re->result->layers.first() != nullptr;
}

static float *render_pass_scaled_pixels(
    const float *src, const int channels, const int2 src_size, const int2 size, const char *name)
{
  float *dst = MEM_new_array_uninitialized<float>(size_t(size.x) * size.y * channels, name);
  const float2 scale = float2(src_size) / float2(size);
  threading::parallel_for(IndexRange(size.y), 32, [&](const IndexRange rows) {
    for (const int64_t y : rows) {
      const float fy = std::clamp((y + 0.5f) * scale.y - 0.5f, 0.0f, float(src_size.y - 1));
      const int y0 = int(fy);
      const float ty = fy - y0;
      const float *row0 = src + size_t(y0) * src_size.x * channels;
      const float *row1 = src + size_t(std::min(y0 + 1, src_size.y - 1)) * src_size.x * channels;
      float *out = dst + size_t(y) * size.x * channels;
      for (int x = 0; x < size.x; x++) {
        const float fx = std::clamp((x + 0.5f) * scale.x - 0.5f, 0.0f, float(src_size.x - 1));
        const int x0 = int(fx) * channels;
        const int x1 = std::min(int(fx) + 1, src_size.x - 1) * channels;
        const float tx = fx - int(fx);
        for (int c = 0; c < channels; c++) {
          const float bottom = row0[x0 + c] + (row0[x1 + c] - row0[x0 + c]) * tx;
          const float top = row1[x0 + c] + (row1[x1 + c] - row1[x0 + c]) * tx;
          *(out++) = bottom + (top - bottom) * ty;
        }
      }
    }
  });
  return dst;
}

void render_result_scale_combined(RenderResult *rr, const int rectx, const int recty)
{
  const int2 src_size(rr->rectx, rr->recty);
  const int2 size(rectx, recty);
  rr->rectx = rectx;
  rr->recty = recty;

  for (RenderView &rv : rr->views) {
    /* The composited image, it is made again when the render ends. */
    IMB_freeImBuf(rv.ibuf);
    rv.ibuf = nullptr;
  }

  for (RenderLayer &rl : rr->layers) {
    rl.rectx = rectx;
    rl.recty = recty;
    for (RenderPass &rp : rl.passes) {
      const bool use_pixels = STREQ(rp.name, RE_PASSNAME_COMBINED) && rp.ibuf &&
                              rp.ibuf->float_data() && int2(rp.rectx, rp.recty) == src_size;
      ImBuf *ibuf_src = rp.ibuf;
      float *base_src = rp.light_mix_base;
      rp.ibuf = nullptr;
      rp.light_mix_base = nullptr;
      rp.light_mix_denoised = false;
      rp.light_mix_complete = false;
      rp.rectx = rectx;
      rp.recty = recty;
      render_layer_allocate_pass(rr, &rp);
      if (use_pixels) {
        rp.ibuf->assign_float_data(render_pass_scaled_pixels(
            ibuf_src->float_data(), rp.channels, src_size, size, rp.name));
        if (base_src) {
          rp.light_mix_base = render_pass_scaled_pixels(
              base_src, rp.channels, src_size, size, "light mix base");
        }
      }
      IMB_freeImBuf(ibuf_src);
      MEM_SAFE_DELETE(base_src);
    }
  }
  rr->passes_allocated = true;
}

void render_result_passes_allocated_ensure(RenderResult *rr)
{
  if (rr == nullptr) {
    /* Happens when the result was not yet allocated for the current scene or slot configuration.
     */
    return;
  }

  for (RenderLayer &rl : rr->layers) {
    for (RenderPass &rp : rl.passes) {
      render_layer_allocate_pass(rr, &rp);
    }
  }

  rr->passes_allocated = true;
}

void render_result_clone_passes(Render *re, RenderResult *rr, const char *viewname)
{
  for (RenderLayer &rl : rr->layers) {
    RenderLayer *main_rl = RE_GetRenderLayer(re->result, rl.name);
    if (!main_rl) {
      continue;
    }

    for (RenderPass &main_rp : main_rl->passes) {
      if (viewname && viewname[0] && !STREQ(main_rp.view, viewname)) {
        continue;
      }

      /* Compare `fullname` to make sure that the view also is equal. */
      const RenderPass *rp = static_cast<const RenderPass *>(
          BLI_findstring(&rl.passes, main_rp.fullname, offsetof(RenderPass, fullname)));
      if (!rp) {
        render_layer_add_pass(
            rr, &rl, main_rp.channels, main_rp.name, main_rp.view, main_rp.chan_id, false);
      }
    }
  }
}

void RE_create_render_pass(RenderResult *rr,
                           const char *name,
                           int channels,
                           const char *chan_id,
                           const char *layername,
                           const char *viewname,
                           const bool allocate)
{
  for (RenderLayer &rl : rr->layers) {
    if (layername && layername[0] && !STREQ(rl.name, layername)) {
      continue;
    }

    for (RenderView &rv : rr->views) {
      const char *view = rv.name;

      if (viewname && viewname[0] && !STREQ(view, viewname)) {
        continue;
      }

      /* Ensure that the pass doesn't exist yet. */
      bool pass_exists = false;
      for (RenderPass &rp : rl.passes) {
        if (STREQ(rp.name, name) && STREQ(rp.view, view)) {
          pass_exists = true;
          break;
        }
      }

      if (!pass_exists) {
        render_layer_add_pass(rr, &rl, channels, name, view, chan_id, allocate);
      }
    }
  }
}

void RE_pass_set_buffer_data(RenderPass *pass, float *data)
{
  ImBuf *ibuf = RE_RenderPassEnsureImBuf(pass);

  ibuf->assign_float_data(data);
  IMB_partial_update_mark_full(ibuf);
}

void RE_render_result_full_channel_name(char *fullname,
                                        const char *layname,
                                        const char *passname,
                                        const char *viewname,
                                        const char *chan_id,
                                        const int channel)
{
  /* OpenEXR compatible full channel name. */
  const char *strings[4];
  int strings_len = 0;

  if (layname && layname[0]) {
    strings[strings_len++] = layname;
  }
  if (passname && passname[0]) {
    strings[strings_len++] = passname;
  }
  if (viewname && viewname[0]) {
    strings[strings_len++] = viewname;
  }

  char token[2];
  if (channel >= 0) {
    ARRAY_SET_ITEMS(token, chan_id[channel], '\0');
    strings[strings_len++] = token;
  }

  BLI_string_join_array_by_sep_char(fullname, EXR_PASS_MAXNAME, '.', strings, strings_len);
}

static int passtype_from_name(const char *name)
{
  const char delim[] = {'.', '\0'};
  const char *sep, *suf;
  int len = BLI_str_partition(name, delim, &sep, &suf);

#define CHECK_PASS(NAME) \
  if (STREQLEN(name, RE_PASSNAME_##NAME, len)) { \
    return SCE_PASS_##NAME; \
  } \
  ((void)0)

  CHECK_PASS(COMBINED);
  CHECK_PASS(DEPTH);
  CHECK_PASS(VECTOR);
  CHECK_PASS(NORMAL);
  CHECK_PASS(UV);
  CHECK_PASS(EMIT);
  CHECK_PASS(SHADOW);
  CHECK_PASS(AO);
  CHECK_PASS(ENVIRONMENT);
  CHECK_PASS(INDEXOB);
  CHECK_PASS(INDEXMA);
  CHECK_PASS(MIST);
  CHECK_PASS(DIFFUSE_DIRECT);
  CHECK_PASS(DIFFUSE_INDIRECT);
  CHECK_PASS(DIFFUSE_COLOR);
  CHECK_PASS(GLOSSY_DIRECT);
  CHECK_PASS(GLOSSY_INDIRECT);
  CHECK_PASS(GLOSSY_COLOR);
  CHECK_PASS(TRANSM_DIRECT);
  CHECK_PASS(TRANSM_INDIRECT);
  CHECK_PASS(TRANSM_COLOR);
  CHECK_PASS(SUBSURFACE_DIRECT);
  CHECK_PASS(SUBSURFACE_INDIRECT);
  CHECK_PASS(SUBSURFACE_COLOR);

#undef CHECK_PASS
  return 0;
}

static void render_result_add_view(RenderResult *rr, const char *name)
{
  RenderView *rv = MEM_new<RenderView>("new render view");
  STRNCPY_UTF8(rv->name, name);

  /* For stereo drawing we need to ensure:
   * STEREO_LEFT_NAME  == STEREO_LEFT_ID and
   * STEREO_RIGHT_NAME == STEREO_RIGHT_ID */

  if (STREQ(name, STEREO_LEFT_NAME)) {
    BLI_addhead(&rr->views, rv);
  }
  else if (STREQ(name, STEREO_RIGHT_NAME)) {
    RenderView *left_rv = static_cast<RenderView *>(
        BLI_findstring(&rr->views, STEREO_LEFT_NAME, offsetof(RenderView, name)));

    if (left_rv == nullptr) {
      BLI_addhead(&rr->views, rv);
    }
    else {
      BLI_insertlinkafter(&rr->views, left_rv, rv);
    }
  }
  else {
    BLI_addtail(&rr->views, rv);
  }
}

static int order_render_passes(const void *a, const void *b)
{
  /* 1 if `a` is after `b`. */
  const RenderPass *rpa = static_cast<const RenderPass *>(a);
  const RenderPass *rpb = static_cast<const RenderPass *>(b);
  uint passtype_a = passtype_from_name(rpa->name);
  uint passtype_b = passtype_from_name(rpb->name);

  /* Render passes with default type always go first. */
  if (passtype_b && !passtype_a) {
    return 1;
  }
  if (passtype_a && !passtype_b) {
    return 0;
  }

  if (passtype_a && passtype_b) {
    if (passtype_a > passtype_b) {
      return 1;
    }
    if (passtype_a < passtype_b) {
      return 0;
    }
  }
  else {
    int cmp = strncmp(rpa->name, rpb->name, EXR_PASS_MAXNAME);
    if (cmp > 0) {
      return 1;
    }
    if (cmp < 0) {
      return 0;
    }
  }

  /* they have the same type */
  /* left first */
  if (STREQ(rpa->view, STEREO_LEFT_NAME)) {
    return 0;
  }
  if (STREQ(rpb->view, STEREO_LEFT_NAME)) {
    return 1;
  }

  /* right second */
  if (STREQ(rpa->view, STEREO_RIGHT_NAME)) {
    return 0;
  }
  if (STREQ(rpb->view, STEREO_RIGHT_NAME)) {
    return 1;
  }

  /* remaining in ascending id order */
  return (rpa->view_id < rpb->view_id);
}

RenderResult *render_result_new_from_exr(
    ExrReadHandle *exrhandle, const char *colorspace, bool predivide, int rectx, int recty)
{
  RenderResult *rr = MEM_new<RenderResult>(__func__);

  rr->rectx = rectx;
  rr->recty = recty;
  IMB_exr_get_ppm(exrhandle, rr->ppm);

  Vector<ExrPassInfo> entries = IMB_exr_get_passes(exrhandle);

  /* Create views. */
  VectorSet<std::string> view_names;
  for (const StringRefNull &view : IMB_exr_get_views(exrhandle)) {
    view_names.add(std::string(view));
  }
  if (view_names.is_empty()) {
    view_names.add("");
  }
  for (const std::string &name : view_names) {
    render_result_add_view(rr, name.c_str());
  }

  /* Read all passes. */
  IMB_exr_read_passes(exrhandle, entries, colorspace, predivide);

  /* Create corresponding render layers and render passes. */
  for (ExrPassInfo &entry : entries) {
    if (entry.ibuf == nullptr) {
      continue;
    }

    /* Find or create render layer. */
    RenderLayer *rl = static_cast<RenderLayer *>(
        BLI_findstring(&rr->layers, entry.layer.c_str(), offsetof(RenderLayer, name)));

    if (rl == nullptr) {
      rl = MEM_new<RenderLayer>(__func__);
      BLI_addtail(&rr->layers, rl);
      BLI_strncpy(rl->name, entry.layer.c_str(), EXR_LAY_MAXNAME);
      rl->rectx = rectx;
      rl->recty = recty;
    }

    /* Create render pass. */
    RenderPass *rpass = MEM_new<RenderPass>(__func__);
    BLI_addtail(&rl->passes, rpass);
    rpass->rectx = rectx;
    rpass->recty = recty;
    rpass->channels = entry.ibuf->channels;
    STRNCPY(rpass->chan_id, entry.chan_id.c_str());
    STRNCPY(rpass->name, entry.pass.c_str());
    STRNCPY(rpass->view, entry.view.c_str());
    rl->passflag |= passtype_from_name(rpass->name);
    RE_render_result_full_channel_name(
        rpass->fullname, nullptr, rpass->name, rpass->view, rpass->chan_id, -1);
    rpass->view_id = (rpass->view[0] != '\0') ?
                         BLI_findstringindex(&rr->views, rpass->view, offsetof(RenderView, name)) :
                         0;

    /* Transfer image buffer. */
    rpass->ibuf = entry.ibuf;
  }

  /* Render result passes are sorted within a layer. */
  for (RenderLayer &rl : rr->layers) {
    BLI_listbase_sort(&rl.passes, order_render_passes);
  }

  return rr;
}

void render_result_view_new(RenderResult *rr, const char *viewname)
{
  RenderView *rv = MEM_new<RenderView>("new render view");
  BLI_addtail(&rr->views, rv);
  STRNCPY_UTF8(rv->name, viewname);
}

void render_result_views_new(RenderResult *rr, const RenderData *rd)
{
  /* clear previously existing views - for sequencer */
  render_result_views_free(rr);

  /* check renderdata for amount of views */
  if (rd->scemode & R_MULTIVIEW) {
    for (SceneRenderView &srv : rd->views) {
      if (BKE_scene_multiview_is_render_view_active(rd, &srv) == false) {
        continue;
      }
      render_result_view_new(rr, srv.name);
    }
  }

  /* we always need at least one view */
  if (rr->views.is_empty()) {
    render_result_view_new(rr, "");
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Merge
 * \{ */

/** A copy of the pixels of a pass, as Combined pass as rendered of the Light Mix. */
static float *render_pass_light_mix_base_copy(const RenderPass &rpass)
{
  const size_t size = size_t(rpass.rectx) * size_t(rpass.recty) * size_t(rpass.channels);
  float *base = MEM_new_array_uninitialized<float>(size, "Light Mix base");
  memcpy(base, rpass.ibuf->float_data(), sizeof(float) * size);
  return base;
}

void render_pass_set_displayed(RenderPass &rpass, const uint16_t *pixels, const int2 size)
{
  if (rpass.channels != 4 || rpass.ibuf == nullptr || rpass.ibuf->float_data() == nullptr) {
    return;
  }
  float *dst = rpass.ibuf->float_data_for_write();
  const int2 dst_size(rpass.rectx, rpass.recty);
  const bool use_scale = size != dst_size;
  float *src = use_scale ? MEM_new_array_uninitialized<float>(
                               size_t(size.x) * size.y * 4, "displayed pixels") :
                           dst;
  threading::parallel_for(IndexRange(size.y), 32, [&](const IndexRange rows) {
    const size_t offset = size_t(rows.first()) * size.x * 4;
    math::half_to_float_array(pixels + offset, src + offset, size_t(rows.size()) * size.x * 4);
  });
  if (use_scale) {
    float *scaled = render_pass_scaled_pixels(src, 4, size, dst_size, "displayed pixels scaled");
    memcpy(dst, scaled, sizeof(float) * 4 * size_t(dst_size.x) * dst_size.y);
    MEM_delete(scaled);
    MEM_delete(src);
  }
  MEM_SAFE_DELETE(rpass.light_mix_base);
  rpass.light_mix_complete = false;
  rpass.light_mix_displayed = true;
  IMB_partial_update_mark_full(rpass.ibuf);
}

static void do_merge_tile(
    RenderResult *rr, RenderResult *rrpart, float *target, float *tile, int pixsize)
{
  int y, tilex, tiley;
  size_t ofs, copylen;

  copylen = tilex = rrpart->rectx;
  tiley = rrpart->recty;

  ofs = (size_t(rrpart->tilerect.ymin) * rr->rectx + rrpart->tilerect.xmin);
  target += pixsize * ofs;

  copylen *= sizeof(float) * pixsize;
  tilex *= pixsize;
  ofs = pixsize * rr->rectx;

  for (y = 0; y < tiley; y++) {
    memcpy(target, tile, copylen);
    target += ofs;
    tile += tilex;
  }
}

void render_result_merge(RenderResult *rr, RenderResult *rrpart)
{
  rcti tile_region;
  BLI_rcti_init(&tile_region,
                rrpart->tilerect.xmin,
                rrpart->tilerect.xmin + rrpart->rectx,
                rrpart->tilerect.ymin,
                rrpart->tilerect.ymin + rrpart->recty);

  for (RenderLayer &rl : rr->layers) {
    RenderLayer *rlp = RE_GetRenderLayer(rrpart, rl.name);

    if (rlp) {
      /* Passes are allocated in sync. */
      for (RenderPass *rpass = rl.passes.first(), *rpassp = rlp->passes.first(); rpass && rpassp;
           rpass = rpass->next)
      {
        /* For save buffers, skip any passes that are only saved to disk. */
        if (rpass->ibuf == nullptr || rpassp->ibuf == nullptr) {
          continue;
        }
        if (rpass->ibuf->float_data() == nullptr || rpassp->ibuf->float_data() == nullptr) {
          continue;
        }
        /* Render-result have all passes, render-part only the active view's passes. */
        if (!STREQ(rpassp->fullname, rpass->fullname)) {
          continue;
        }

        do_merge_tile(rr,
                      rrpart,
                      rpass->ibuf->float_data_for_write(),
                      rpassp->ibuf->float_data_for_write(),
                      rpass->channels);
        /* New pixels as rendered: denoise them again for the Light Mix. */
        rpass->light_mix_denoised = false;
        rpass->light_mix_complete = false;
        rpass->light_mix_displayed = false;

        IMB_partial_update_mark_region(rpass->ibuf, tile_region);

        /* Light Mix: keep the Combined pass as rendered up to date. Where neither has it, the
         * Combined pass itself is as rendered. */
        if (rpass->light_mix_base || rpassp->light_mix_base) {
          if (rpass->light_mix_base == nullptr) {
            /* The rest of the pass has no mix (it had no Combined pass as rendered). */
            rpass->light_mix_base = render_pass_light_mix_base_copy(*rpass);
          }
          do_merge_tile(rr,
                        rrpart,
                        rpass->light_mix_base,
                        rpassp->light_mix_base ? rpassp->light_mix_base :
                                                 rpassp->ibuf->float_data_for_write(),
                        rpass->channels);
        }

        /* manually get next render pass */
        rpassp = rpassp->next;
      }
    }
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Single Layer Rendering
 * \{ */

void render_result_single_layer_begin(Render *re)
{
  /* all layers except the active one get temporally pushed away */

  /* officially pushed result should be nullptr... error can happen with do_seq */
  RE_FreeRenderResult(re->pushedresult);

  re->pushedresult = re->result;
  re->result = nullptr;
}

void render_result_single_layer_end(Render *re)
{
  if (re->result == nullptr) {
    printf("pop render result error; no current result!\n");
    return;
  }

  if (!re->pushedresult) {
    return;
  }

  if (re->pushedresult->rectx == re->result->rectx && re->pushedresult->recty == re->result->recty)
  {
    /* find which layer in re->pushedresult should be replaced */
    RenderLayer *rl = re->result->layers.first();

    /* render result should be empty after this */
    BLI_remlink(&re->result->layers, rl);

    /* reconstruct render result layers */
    for (ViewLayer &view_layer : re->scene->view_layers) {
      if (STREQ(view_layer.name, re->single_view_layer)) {
        BLI_addtail(&re->result->layers, rl);
      }
      else {
        RenderLayer *rlpush = RE_GetRenderLayer(re->pushedresult, view_layer.name);
        if (rlpush) {
          BLI_remlink(&re->pushedresult->layers, rlpush);
          BLI_addtail(&re->result->layers, rlpush);
        }
      }
    }
  }

  RE_FreeRenderResult(re->pushedresult);
  re->pushedresult = nullptr;
}

bool render_result_exr_file_read_path(RenderResult *rr,
                                      RenderLayer *rl_single,
                                      ReportList *reports,
                                      const char *filepath)
{
  ExrReadHandle *exrhandle = IMB_exr_open(filepath);
  if (exrhandle == nullptr) {
    return false;
  }

  const int2 size = IMB_exr_get_size(exrhandle);
  const int rectx = size.x;
  const int recty = size.y;

  ListBaseT<RenderLayer> layers = (rr) ? rr->layers : ListBaseT<RenderLayer>{rl_single, rl_single};
  const int expected_rectx = (rr) ? rr->rectx : rl_single->rectx;
  const int expected_recty = (rr) ? rr->recty : rl_single->recty;

  if (rectx != expected_rectx || recty != expected_recty) {
    BKE_reportf(reports,
                RPT_ERROR,
                "Reading render result: dimensions don't match, expected %dx%d",
                expected_rectx,
                expected_recty);
    IMB_exr_close(exrhandle);
    return true;
  }

  /* Build vector of passes to read. */
  const Vector<ExrPassInfo> file_passes = IMB_exr_get_passes(exrhandle);
  Vector<ExrPassInfo> requests;

  for (RenderLayer &rl : layers) {
    if (rl_single && rl_single != &rl) {
      continue;
    }
    for (RenderPass &rpass : rl.passes) {
      const ExrPassInfo *layer_match = nullptr;
      const ExrPassInfo *single_layer_match = nullptr;
      for (const ExrPassInfo &info : file_passes) {
        if (info.pass != rpass.name || info.view != rpass.view) {
          continue;
        }

        if (info.layer == rl.name) {
          layer_match = &info;
        }
        else if (rl_single && info.layer.is_empty()) {
          single_layer_match = &info;
        }
      }

      RE_render_result_full_channel_name(
          rpass.fullname, nullptr, rpass.name, rpass.view, rpass.chan_id, -1);

      /* Prefer with layer name included, otherwise read without layer name. */
      const ExrPassInfo *match = layer_match ? layer_match : single_layer_match;
      if (match == nullptr) {
        BKE_reportf(nullptr,
                    RPT_WARNING,
                    "Reading render result: expected pass \"%s.%s\" not found",
                    rl.name,
                    rpass.name);
        continue;
      }

      if (rpass.ibuf == nullptr) {
        BKE_reportf(nullptr,
                    RPT_WARNING,
                    "Reading render result: pass \"%s.%s\" has no buffer, skipping",
                    rl.name,
                    rpass.name);
        continue;
      }

      if (match->channels != rpass.channels) {
        /* Only a non-fatal warning, IMB_exr_read_passes will accept this
         * and leave missing channels 0. */
        BKE_reportf(nullptr,
                    RPT_WARNING,
                    "Reading render result: pass \"%s.%s\" has %d channels, expected %d",
                    rl.name,
                    rpass.name,
                    match->channels,
                    rpass.channels);
      }

      requests.append({.layer = match->layer,
                       .pass = match->pass,
                       .view = match->view,
                       .chan_id = match->chan_id,
                       .ibuf = rpass.ibuf});
    }
  }

  IMB_exr_read_passes(exrhandle, requests);
  for (const auto &request : requests) {
    IMB_partial_update_mark_full(request.ibuf);
  }
  IMB_exr_close(exrhandle);

  return true;
}

#define FILE_CACHE_MAX (FILE_MAXDIR + FILE_MAXFILE + MAX_ID_NAME + 100)

static void render_result_exr_file_cache_path(Scene *sce,
                                              const char *root,
                                              char r_path[FILE_CACHE_MAX])
{
  char filename_full[FILE_MAXFILE + MAX_ID_NAME + 100];
  char filename[FILE_MAXFILE];
  char dirname[FILE_MAXDIR];
  char path_digest[16] = {0};
  char path_hexdigest[33];

  /* If root is relative, use either current .blend file dir, or temp one if not saved. */
  const char *blendfile_path = BKE_main_blendfile_path_from_global();
  if (blendfile_path[0] != '\0') {
    BLI_path_split_dir_file(blendfile_path, dirname, sizeof(dirname), filename, sizeof(filename));
    BLI_path_extension_strip(filename); /* Strip `.blend`. */
    BLI_hash_md5_buffer(blendfile_path, strlen(blendfile_path), path_digest);
  }
  else {
    STRNCPY(dirname, BKE_tempdir_base());
    STRNCPY(filename, "UNSAVED");
  }
  BLI_hash_md5_to_hexdigest(path_digest, path_hexdigest);

  /* Default to *non-volatile* temp dir. */
  char root_buf[FILE_MAX];
  if (*root == '\0') {
    root = BKE_tempdir_base();
  }
  else if (BLI_path_is_rel(root)) {
    STRNCPY(root_buf, root);
    BLI_path_abs(root_buf, dirname);
    root = root_buf;
  }

  /* FIXME: MAX_ID_NAME & FILE_MAXFILE
   *
   * If #filename is already long (it is initialized from the blend-file name itself), adding the
   * scene name can cause the file name to be truncated.
   */
  SNPRINTF(filename_full, "cached_RR_%s_%s_%s.exr", filename, sce->id.name + 2, path_hexdigest);

  BLI_path_join(r_path, FILE_CACHE_MAX, root, filename_full);
}

void render_result_exr_file_cache_write(Render *re)
{
  RenderResult *rr = re->result;
  char str[FILE_CACHE_MAX];
  const char *root = U.render_cachedir;

  render_result_passes_allocated_ensure(rr);

  render_result_exr_file_cache_path(re->scene, root, str);
  printf("Caching exr file, %dx%d, %s\n", rr->rectx, rr->recty, str);

  BKE_image_render_write_exr(nullptr, rr, str, nullptr, true, nullptr, -1);
}

bool render_result_exr_file_cache_read(Render *re)
{
  /* File path to cache. */
  char filepath[FILE_CACHE_MAX] = "";
  const char *root = U.render_cachedir;
  render_result_exr_file_cache_path(re->scene, root, filepath);

  printf("read exr cache file: %s\n", filepath);

  /* Try opening the file. */
  ExrReadHandle *exrhandle = IMB_exr_open(filepath);
  if (exrhandle == nullptr) {
    printf("cannot read: %s\n", filepath);
    return false;
  }

  const int2 size = IMB_exr_get_size(exrhandle);

  /* Read file contents into render result. */
  const char *colorspace = IMB_colormanagement_role_colorspace_name_get(COLOR_ROLE_SCENE_LINEAR);
  RE_FreeRenderResult(re->result);

  re->result = render_result_new_from_exr(exrhandle, colorspace, false, size.x, size.y);

  IMB_exr_close(exrhandle);

  return true;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Combined Pixel Rect
 * \{ */

ImBuf *RE_render_result_rect_to_ibuf(RenderResult *rr,
                                     const ImageFormatData *imf,
                                     const float dither,
                                     const int view_id)
{
  ImBuf *ibuf = IMB_allocImBuf(rr->rectx, rr->recty, ImBufFlags::Zero);
  ibuf->color_mode = imf->color_mode;
  RenderView *rv = RE_RenderViewGetById(rr, view_id);

  /* if not exists, BKE_imbuf_write makes one */
  if (rv->ibuf) {
    ibuf->byte_buffer = rv->ibuf->byte_buffer;
    ibuf->float_buffer = rv->ibuf->float_buffer;
    ibuf->channels = rv->ibuf->channels;
  }

  IMB_colormanagement_assign_float_colorspace(
      ibuf, IMB_colormanagement_role_colorspace_name_get(COLOR_ROLE_SCENE_LINEAR));

  /* float factor for random dither, imbuf takes care of it */
  ibuf->dither = dither;

  copy_v2_v2_db(ibuf->ppm, rr->ppm);

  /* prepare to gamma correct to sRGB color space
   * note that sequence editor can generate 8bpc render buffers
   */
  if (ibuf->byte_data()) {
    if (BKE_imtype_valid_depths(imf->imtype) &
        (R_IMF_CHAN_DEPTH_12 | R_IMF_CHAN_DEPTH_16 | R_IMF_CHAN_DEPTH_32))
    {
      if (imf->depth == R_IMF_CHAN_DEPTH_8) {
        ibuf->float_buffer = {};
      }
      else {
        IMB_float_from_byte(ibuf);
      }
    }
    else {
      ibuf->float_buffer = {};
    }
  }

  /* Color -> gray-scale. */
  /* editing directly would alter the render view */
  if (imf->color_mode == ImColorMode::BW && imf->imtype != R_IMF_IMTYPE_MULTILAYER &&
      !(ibuf->float_data() && !ibuf->byte_data() && ibuf->channels == 1))
  {
    ImBuf *ibuf_bw = IMB_dupImBuf(ibuf);
    IMB_color_to_bw(ibuf_bw);
    IMB_freeImBuf(ibuf);
    ibuf = ibuf_bw;
  }

  return ibuf;
}

void RE_render_result_rect_from_ibuf(RenderResult *rr, const ImBuf *ibuf, const int view_id)
{
  RenderView *rv = RE_RenderViewGetById(rr, view_id);

  ImBuf *rv_ibuf = RE_RenderViewEnsureImBuf(rr, rv);

  if (ibuf->float_data()) {
    rr->have_combined = true;

    rv_ibuf->float_buffer = ibuf->float_buffer;

    /* TSK! Since sequence render doesn't free the *rr render result, the old rect32
     * can hang around when sequence render has rendered a 32 bits one before */
    IMB_free_byte_pixels(rv_ibuf);
  }
  else if (ibuf->byte_data()) {
    rr->have_combined = true;

    rv_ibuf->byte_buffer = ibuf->byte_buffer;

    /* Same things as above, old rectf can hang around from previous render. */
    IMB_free_float_pixels(rv_ibuf);
  }

  IMB_partial_update_mark_full(rv_ibuf);
}

void render_result_rect_fill_zero(RenderResult *rr, const int view_id)
{
  RenderView *rv = RE_RenderViewGetById(rr, view_id);

  ImBuf *ibuf = RE_RenderViewEnsureImBuf(rr, rv);

  if (!ibuf->float_data() && !ibuf->byte_data()) {
    ibuf->assign_byte_data(
        MEM_new_array_zeroed<uint8_t>(4 * size_t(rr->rectx) * size_t(rr->recty), __func__));
    IMB_partial_update_mark_full(ibuf);
    return;
  }

  if (ibuf->float_data()) {
    memset(ibuf->float_data_for_write(), 0, sizeof(float[4]) * rr->rectx * rr->recty);
  }

  if (ibuf->byte_data()) {
    memset(ibuf->byte_data_for_write(), 0, 4 * rr->rectx * rr->recty);
  }

  IMB_partial_update_mark_full(ibuf);
}

void render_result_rect_get_pixels(RenderResult *rr,
                                   uint8_t *rect,
                                   int rectx,
                                   int recty,
                                   const ColorManagedViewSettings *view_settings,
                                   const ColorManagedDisplaySettings *display_settings,
                                   const int view_id)
{
  const RenderView *rv = RE_RenderViewGetById(rr, view_id);
  if (const ImBuf *ibuf = rv ? rv->ibuf : nullptr) {
    if (ibuf->byte_data()) {
      memcpy(rect, ibuf->byte_data(), sizeof(int) * rr->rectx * rr->recty);
      return;
    }
    if (ibuf->float_data()) {
      IMB_colormanagement_scene_linear_to_display_buffer(
          rect, ibuf->float_data(), rr->rectx, rr->recty, view_settings, display_settings);
      return;
    }
  }

  /* Fill with black as a fallback. */
  memset(rect, 0, sizeof(int) * rectx * recty);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Multi-View Functions
 * \{ */

bool RE_HasCombinedLayer(const RenderResult *result)
{
  if (result == nullptr) {
    return false;
  }

  const RenderView *rv = result->views.first();
  if (rv == nullptr) {
    return false;
  }

  return (rv->ibuf);
}

bool RE_HasFloatPixels(const RenderResult *result)
{
  for (const RenderView &rview : result->views) {
    ImBuf *ibuf = rview.ibuf;
    if (!ibuf) {
      continue;
    }
    if (ibuf->byte_data() && !ibuf->float_data()) {
      return false;
    }
  }

  return true;
}

bool RE_RenderResult_is_stereo(const RenderResult *result)
{
  if (!BLI_findstring(&result->views, STEREO_LEFT_NAME, offsetof(RenderView, name))) {
    return false;
  }

  if (!BLI_findstring(&result->views, STEREO_RIGHT_NAME, offsetof(RenderView, name))) {
    return false;
  }

  return true;
}

RenderView *RE_RenderViewGetById(RenderResult *rr, const int view_id)
{
  RenderView *rv = static_cast<RenderView *>(BLI_findlink(&rr->views, view_id));
  BLI_assert(rr->views.first());
  return rv ? rv : rr->views.first();
}

RenderView *RE_RenderViewGetByName(RenderResult *rr, const char *viewname)
{
  RenderView *rv = static_cast<RenderView *>(
      BLI_findstring(&rr->views, viewname, offsetof(RenderView, name)));
  BLI_assert(rr->views.first());
  return rv ? rv : rr->views.first();
}

static RenderPass *duplicate_render_pass(RenderPass *rpass)
{
  RenderPass *new_rpass = MEM_new<RenderPass>("new render pass", *rpass);
  new_rpass->next = new_rpass->prev = nullptr;

  new_rpass->ibuf = IMB_dupImBuf(rpass->ibuf);
  if (rpass->light_mix_base) {
    new_rpass->light_mix_base = MEM_dupalloc(rpass->light_mix_base);
  }

  return new_rpass;
}

static RenderLayer *duplicate_render_layer(RenderLayer *rl)
{
  RenderLayer *new_rl = MEM_new<RenderLayer>("new render layer", *rl);
  new_rl->next = new_rl->prev = nullptr;
  new_rl->passes.first_ = new_rl->passes.last_ = nullptr;
  for (RenderPass &rpass : rl->passes) {
    RenderPass *new_rpass = duplicate_render_pass(&rpass);
    BLI_addtail(&new_rl->passes, new_rpass);
  }
  return new_rl;
}

static RenderView *duplicate_render_view(RenderView *rview)
{
  RenderView *new_rview = MEM_new<RenderView>("new render view", *rview);

  new_rview->ibuf = IMB_dupImBuf(rview->ibuf);

  return new_rview;
}

RenderResult *RE_DuplicateRenderResult(RenderResult *rr)
{
  RenderResult *new_rr = MEM_new<RenderResult>("new duplicated render result", *rr);
  new_rr->next = new_rr->prev = nullptr;
  new_rr->layers.first_ = new_rr->layers.last_ = nullptr;
  new_rr->views.first_ = new_rr->views.last_ = nullptr;
  for (RenderLayer &rl : rr->layers) {
    RenderLayer *new_rl = duplicate_render_layer(&rl);
    BLI_addtail(&new_rr->layers, new_rl);
  }
  for (RenderView &rview : rr->views) {
    RenderView *new_rview = duplicate_render_view(&rview);
    BLI_addtail(&new_rr->views, new_rview);
  }

  new_rr->ibuf = IMB_dupImBuf(rr->ibuf);

  new_rr->stamp_data = BKE_stamp_data_copy(new_rr->stamp_data);

  copy_v2_v2_db(new_rr->ppm, rr->ppm);

  return new_rr;
}

ImBuf *RE_RenderPassEnsureImBuf(RenderPass *render_pass)
{
  if (!render_pass->ibuf) {
    render_pass->ibuf = IMB_allocImBuf(render_pass->rectx, render_pass->recty, ImBufFlags::Zero);
    render_pass->ibuf->color_mode = IMB_color_mode_from_channels(render_pass->channels);
    render_pass->ibuf->channels = render_pass->channels;
    assign_render_pass_ibuf_colorspace(*render_pass);
  }

  return render_pass->ibuf;
}

ImBuf *RE_RenderViewEnsureImBuf(const RenderResult *render_result, RenderView *render_view)
{
  if (!render_view->ibuf) {
    render_view->ibuf = IMB_allocImBuf(
        render_result->rectx, render_result->recty, ImBufFlags::Zero);
  }

  return render_view->ibuf;
}

bool RE_RenderPassIsColor(const RenderPass *render_pass)
{
  return IMB_chan_id_is_color(render_pass->chan_id);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Light Mix
 * \{ */

static CLG_LogRef LOG = {"render.light_mix"};

#ifdef WITH_OPENIMAGEDENOISE
/** Denoise a light group pass in place, guided by the albedo and normal passes when given. */
static bool light_mix_denoise_pass(RenderPass &pass,
                                   const RenderPass *albedo,
                                   const RenderPass *normal)
{
  oidn::DeviceRef device = oidn::newDevice(oidn::DeviceType::CPU);
  device.commit();

  float *pixels = pass.ibuf->float_data_for_write();
  const size_t width = size_t(pass.rectx);
  const size_t height = size_t(pass.recty);
  oidn::FilterRef filter = device.newFilter("RT");
  filter.setImage(
      "color", pixels, oidn::Format::Float3, width, height, 0, sizeof(float) * pass.channels);
  filter.setImage(
      "output", pixels, oidn::Format::Float3, width, height, 0, sizeof(float) * pass.channels);
  if (albedo) {
    filter.setImage("albedo",
                    const_cast<float *>(albedo->ibuf->float_data()),
                    oidn::Format::Float3,
                    width,
                    height,
                    0,
                    sizeof(float) * albedo->channels);
    /* OIDN does not support the normal guide without the albedo one. */
    if (normal) {
      filter.setImage("normal",
                      const_cast<float *>(normal->ibuf->float_data()),
                      oidn::Format::Float3,
                      width,
                      height,
                      0,
                      sizeof(float) * normal->channels);
    }
  }
  filter.set("hdr", true);
  filter.commit();
  filter.execute();

  const char *message = nullptr;
  if (device.getError(message) != oidn::Error::None) {
    CLOG_WARN(&LOG, "Light Mix: could not denoise %s: %s", pass.fullname, message);
    return false;
  }
  return true;
}
#endif

/** A pass of the layer usable as denoising guide of `pass`, or null. */
static const RenderPass *light_mix_guide_pass(RenderLayer &rl,
                                              const RenderPass &pass,
                                              const char *name)
{
  const RenderPass *guide = RE_pass_find_by_name(&rl, name, pass.view);
  if (guide == nullptr || guide->ibuf == nullptr || guide->ibuf->float_data() == nullptr ||
      guide->channels < 3 || guide->rectx != pass.rectx || guide->recty != pass.recty)
  {
    return nullptr;
  }
  return guide;
}

/**
 * True when the light groups add up to the image before it was denoised, so that every light is in
 * one of them. Only known while the light groups are as rendered.
 */
static bool light_mix_is_complete(RenderLayer &rl, const RenderPass &combined)
{
  const RenderPass *noisy = light_mix_guide_pass(rl, combined, "Noisy Image");
  if (noisy == nullptr) {
    return false;
  }
  Vector<const RenderPass *> groups;
  for (const RenderPass &pass : rl.passes) {
    if (STRPREFIX(pass.name, "Combined_") && STREQ(pass.view, combined.view)) {
      if (pass.light_mix_denoised || light_mix_guide_pass(rl, combined, pass.name) != &pass) {
        return false;
      }
      groups.append(&pass);
    }
  }
  if (groups.is_empty()) {
    return false;
  }
  const int64_t num_pixels = int64_t(combined.rectx) * int64_t(combined.recty);
  const double2 sum = threading::parallel_reduce(
      IndexRange(num_pixels),
      4096,
      double2(0.0),
      [&](const IndexRange range, double2 value) {
        for (const int64_t i : range) {
          for (int c = 0; c < 3; c++) {
            const float light = noisy->ibuf->float_data()[i * noisy->channels + c];
            float rest = light;
            for (const RenderPass *group : groups) {
              rest -= group->ibuf->float_data()[i * group->channels + c];
            }
            value += double2(std::abs(rest), std::abs(light));
          }
        }
        return value;
      },
      [](const double2 &a, const double2 &b) { return a + b; });
  return sum.x <= sum.y * 1e-3;
}

bool RE_render_result_light_mix(RenderResult *rr, const Scene *scene, const bool allow_denoise)
{
  if (rr == nullptr || scene == nullptr) {
    return false;
  }

  struct Group {
    const float *pixels;
    int channels;
    float weight[3];
  };

  bool changed = false;
  for (RenderLayer &rl : rr->layers) {
    const ViewLayer *view_layer = BKE_view_layer_find(scene, rl.name);
    const bool use_light_mix = view_layer && (view_layer->flag & VIEW_LAYER_USE_LIGHT_MIX);

    for (RenderPass &rpass : rl.passes) {
      if (!STREQ(rpass.name, RE_PASSNAME_COMBINED) || rpass.channels != 4 ||
          rpass.ibuf == nullptr || rpass.ibuf->float_data() == nullptr || rpass.light_mix_displayed)
      {
        continue;
      }

      Vector<Group> groups;
      Vector<Group> all_groups;
      if (use_light_mix) {
        if (!rpass.light_mix_complete) {
          rpass.light_mix_complete = light_mix_is_complete(rl, rpass);
        }
        const bool use_denoise = allow_denoise &&
                                 (view_layer->light_mix_flag & VIEW_LAYER_LIGHT_MIX_DENOISE);
        for (const ViewLayerLightgroup &lightgroup : view_layer->lightgroups) {
          char name[sizeof(RenderPass::name)];
          SNPRINTF(name, "%s_%s", RE_PASSNAME_COMBINED, lightgroup.name);
          RenderPass *group_pass = RE_pass_find_by_name(&rl, name, rpass.view);
          if (group_pass == nullptr || group_pass->ibuf == nullptr ||
              group_pass->ibuf->float_data() == nullptr || group_pass->channels < 3 ||
              group_pass->rectx != rpass.rectx || group_pass->recty != rpass.recty)
          {
            continue;
          }
#ifdef WITH_OPENIMAGEDENOISE
          if (use_denoise && !group_pass->light_mix_denoised) {
            const RenderPass *albedo = light_mix_guide_pass(rl, *group_pass, "Denoising Albedo");
            const RenderPass *normal = light_mix_guide_pass(rl, *group_pass, "Denoising Normal");
            light_mix_denoise_pass(*group_pass, albedo, normal);
            group_pass->light_mix_denoised = true;
            IMB_partial_update_mark_full(group_pass->ibuf);
          }
#else
          UNUSED_VARS(use_denoise);
#endif
          /* Every light group is denoised (above), so that changing the mix later is quick, but
           * only the ones that change the image are mixed. */
          Group group;
          BKE_view_layer_lightgroup_mix_weight(view_layer, &lightgroup, group.weight);
          group.pixels = group_pass->ibuf->float_data();
          group.channels = group_pass->channels;
          all_groups.append(group);
          if (group.weight[0] == 1.0f && group.weight[1] == 1.0f && group.weight[2] == 1.0f) {
            continue;
          }
          groups.append(group);
        }
      }

      if (groups.is_empty() && rpass.light_mix_base == nullptr) {
        /* No mix, and none applied before: the pass is as rendered already. */
        continue;
      }
      if (rpass.light_mix_base == nullptr) {
        rpass.light_mix_base = render_pass_light_mix_base_copy(rpass);
      }

      const float *base = rpass.light_mix_base;
      float *pixels = rpass.ibuf->float_data_for_write();
      const int64_t num_pixels = int64_t(rpass.rectx) * int64_t(rpass.recty);

      if (rpass.light_mix_complete && !groups.is_empty()) {
        /* All the light is in the light groups, but the denoised Combined pass does not match them
         * exactly. Scale it by what the mix does to the groups: adding the difference instead
         * leaves some light when every group is off. */
        /* For pixels without any light in the groups: what the mix does to the whole image. */
        float3 average(0.0f);
        for (int c = 0; c < 3; c++) {
          const double2 sum = threading::parallel_reduce(
              IndexRange(num_pixels),
              4096,
              double2(0.0),
              [&](const IndexRange range, double2 value) {
                for (const int64_t i : range) {
                  for (const Group &group : all_groups) {
                    const double in = std::max(group.pixels[i * group.channels + c], 0.0f);
                    value += double2(in, in * group.weight[c]);
                  }
                }
                return value;
              },
              [](const double2 &a, const double2 &b) { return a + b; });
          average[c] = sum.x > 0.0 ? float(sum.y / sum.x) : 0.0f;
        }
        threading::parallel_for(IndexRange(num_pixels), 4096, [&](const IndexRange range) {
          for (const int64_t i : range) {
            float *out = pixels + i * 4;
            copy_v4_v4(out, base + i * 4);
            for (int c = 0; c < 3; c++) {
              float groups_sum = 0.0f;
              float mixed = 0.0f;
              for (const Group &group : all_groups) {
                const float in = std::max(group.pixels[i * group.channels + c], 0.0f);
                groups_sum += in;
                mixed += group.weight[c] * in;
              }
              out[c] *= groups_sum > 0.0f ? mixed / groups_sum : average[c];
            }
          }
        });
        IMB_partial_update_mark_full(rpass.ibuf);
        changed = true;
        continue;
      }

      threading::parallel_for(IndexRange(num_pixels), 4096, [&](const IndexRange range) {
        for (const int64_t i : range) {
          float *out = pixels + i * 4;
          copy_v4_v4(out, base + i * 4);
          /* The light groups are denoised on their own (or not at all), so they do not match the
           * denoised Combined pass exactly: it can have less light than the groups. Then scale
           * the groups down to it, or dimming a strong light leaves black or colored pixels
           * (negative light). */
          for (int c = 0; c < 3; c++) {
            const float combined = out[c];
            float groups_sum = 0.0f;
            float mixed = 0.0f;
            for (const Group &group : groups) {
              const float in = group.pixels[i * group.channels + c];
              groups_sum += in;
              mixed += group.weight[c] * in;
            }
            if (combined >= 0.0f && groups_sum > combined) {
              out[c] = mixed * (combined / groups_sum);
            }
            else {
              out[c] = combined + (mixed - groups_sum);
            }
          }
        }
      });
      IMB_partial_update_mark_full(rpass.ibuf);
      changed = true;
    }
  }
  return changed;
}

/** \} */

}  // namespace blender
