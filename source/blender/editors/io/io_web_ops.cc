/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup editor/io
 */

#ifdef WITH_IO_WEB

#include "BKE_context.hh"
#include "BKE_report.hh"

#include "BLI_path_utils.hh"

#include "WM_api.hh"
#include "WM_types.hh"

#include "DNA_space_types.h"

#include "ED_fileselect.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "BLT_translation.hh"

#include "UI_interface.hh"
#include "UI_interface_layout.hh"
#include "UI_resources.hh"

#include "IO_web.hh"
#include "io_web_ops.hh"

namespace blender {

static const EnumPropertyItem web_controls_items[] = {
    {int(eWebControls::Orbit),
     "ORBIT",
     0,
     "Orbit",
     "Start by turning around the scene with the mouse"},
    {int(eWebControls::Walk),
     "WALK",
     0,
     "Walk",
     "Start walking at eye height, with collision and gravity (drag to look, W, A, S, D)"},
    {int(eWebControls::Fly),
     "FLY",
     0,
     "Fly",
     "Start flying freely through the scene, without collision"},
    {0, nullptr, 0, nullptr, nullptr}};

static const EnumPropertyItem web_texture_size_items[] = {
    {512, "512", 0, "512 px", ""},
    {1024, "1024", 0, "1024 px", ""},
    {2048, "2048", 0, "2048 px", "Good for most pages"},
    {4096, "4096", 0, "4096 px", "Sharper, four times the download"},
    {0, "ORIGINAL", 0, "Original", "Keep every texture at its own size (pages can get very large)"},
    {0, nullptr, 0, nullptr, nullptr}};

static wmOperatorStatus wm_web_export_invoke(bContext *C, wmOperator *op, const wmEvent * /*event*/)
{
  ED_fileselect_ensure_default_filepath(C, op, ".html");
  WM_event_add_fileselect(C, op);
  return OPERATOR_RUNNING_MODAL;
}

static wmOperatorStatus wm_web_export_exec(bContext *C, wmOperator *op)
{
  if (!RNA_struct_property_is_set_ex(op->ptr, "filepath", false)) {
    BKE_report(op->reports, RPT_ERROR, "No filename given");
    return OPERATOR_CANCELLED;
  }
  WebExportParams params;
  RNA_string_get(op->ptr, "filepath", params.filepath);
  params.export_selected_objects = RNA_boolean_get(op->ptr, "export_selected_objects");
  params.single_file = RNA_boolean_get(op->ptr, "single_file");
  params.use_shadows = RNA_boolean_get(op->ptr, "use_shadows");
  params.use_ambient_occlusion = RNA_boolean_get(op->ptr, "use_ambient_occlusion");
  params.export_animation = RNA_boolean_get(op->ptr, "export_animation");
  params.max_texture_size = RNA_enum_get(op->ptr, "max_texture_size");
  params.texture_density = RNA_float_get(op->ptr, "texture_density");
  params.use_instancing = RNA_boolean_get(op->ptr, "use_instancing");
  params.render_world = RNA_boolean_get(op->ptr, "render_world");
  params.max_triangles = RNA_int_get(op->ptr, "max_triangles");
  params.simplify_deviation = RNA_float_get(op->ptr, "simplify_deviation");
  params.compress = RNA_boolean_get(op->ptr, "compress");
  params.bake_lighting = RNA_boolean_get(op->ptr, "bake_lighting");
  params.lightmap_size = RNA_enum_get(op->ptr, "lightmap_size");
  params.lightmap_samples = RNA_int_get(op->ptr, "lightmap_samples");
  params.controls = eWebControls(RNA_enum_get(op->ptr, "controls"));
  params.open_in_browser = RNA_boolean_get(op->ptr, "open_in_browser");
  params.reports = op->reports;

  if (!WEB_export(C, &params)) {
    return OPERATOR_CANCELLED;
  }
  return OPERATOR_FINISHED;
}

static bool wm_web_export_check(bContext * /*C*/, wmOperator *op)
{
  char filepath[FILE_MAX];
  RNA_string_get(op->ptr, "filepath", filepath);
  if (!BLI_path_extension_check(filepath, ".html")) {
    BLI_path_extension_ensure(filepath, FILE_MAX, ".html");
    RNA_string_set(op->ptr, "filepath", filepath);
    return true;
  }
  return false;
}

static void wm_web_export_draw(bContext *C, wmOperator *op)
{
  ui::Layout &layout = *op->layout;
  PointerRNA *ptr = op->ptr;
  layout.use_property_split_set(true);
  layout.use_property_decorate_set(false);

  if (ui::Layout *panel = layout.panel(C, "WEB_export_general", false, IFACE_("General"))) {
    ui::Layout &col = panel->column(false);
    col.prop(ptr, "single_file", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "export_selected_objects", UI_ITEM_NONE, IFACE_("Selection Only"), ICON_NONE);
    col.prop(ptr, "export_animation", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "max_texture_size", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "texture_density", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "use_instancing", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "render_world", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "max_triangles", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "simplify_deviation", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "compress", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "open_in_browser", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  }
  if (ui::Layout *panel = layout.panel(C, "WEB_export_lighting", false, IFACE_("Baked Lighting"))) {
    ui::Layout &col = panel->column(false);
    col.prop(ptr, "bake_lighting", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    ui::Layout &sub = col.column(false);
    sub.active_set(RNA_boolean_get(ptr, "bake_lighting"));
    sub.prop(ptr, "lightmap_size", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    sub.prop(ptr, "lightmap_samples", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  }
  if (ui::Layout *panel = layout.panel(C, "WEB_export_viewer", false, IFACE_("Viewer"))) {
    ui::Layout &col = panel->column(false);
    col.prop(ptr, "controls", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "use_shadows", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "use_ambient_occlusion", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  }
}

void WM_OT_web_export(wmOperatorType *ot)
{
  PropertyRNA *prop;

  ot->name = "Export Web Page";
  ot->description =
      "Save the scene as a real-time web page with lights, shadows, controls and a toolbar";
  ot->idname = "WM_OT_web_export";

  ot->invoke = wm_web_export_invoke;
  ot->exec = wm_web_export_exec;
  ot->poll = WM_operator_winactive;
  ot->check = wm_web_export_check;
  ot->ui = wm_web_export_draw;
  ot->flag = OPTYPE_PRESET;

  WM_operator_properties_filesel(ot,
                                 FILE_TYPE_FOLDER,
                                 FILE_BLENDER,
                                 FILE_SAVE,
                                 WM_FILESEL_FILEPATH | WM_FILESEL_SHOW_PROPS,
                                 FILE_DEFAULTDISPLAY,
                                 FILE_SORT_DEFAULT);

  RNA_def_boolean(ot->srna,
                  "single_file",
                  true,
                  "Single File",
                  "Put the scene inside the page so it opens straight from disk. When off, the "
                  "scene is written next to the page and needs a web server");
  RNA_def_boolean(ot->srna,
                  "export_selected_objects",
                  false,
                  "Export Selected Objects",
                  "Export only the selected objects");
  RNA_def_boolean(ot->srna,
                  "open_in_browser",
                  true,
                  "Open in Browser",
                  "Open the page in the default browser after exporting");
  RNA_def_enum(ot->srna,
               "controls",
               web_controls_items,
               int(eWebControls::Orbit),
               "Start Controls",
               "How the viewer starts (both can be switched in the page)");
  RNA_def_boolean(
      ot->srna, "use_shadows", true, "Shadows", "Real-time shadows from lights that cast them");

  RNA_def_boolean(ot->srna,
                  "use_ambient_occlusion",
                  true,
                  "Ambient Occlusion",
                  "Darken creases and contact areas (screen-space), like EEVEE's horizon scan");
  RNA_def_boolean(ot->srna,
                  "export_animation",
                  true,
                  "Animation",
                  "Sample moving objects, lights and the camera over the scene's frame range and "
                  "play them in a loop");

  RNA_def_enum(ot->srna,
               "max_texture_size",
               web_texture_size_items,
               2048,
               "Max Texture Size",
               "Textures larger than this are scaled down; colour and other opaque textures are "
               "saved as JPEG");
  RNA_def_float(ot->srna,
                "texture_density",
                1500.0f,
                0.0f,
                100000.0f,
                "Pixels per Metre",
                "Scale textures down on objects too small to show all of it, to at least this many "
                "pixels per metre in the scene; 0 keeps their size",
                0.0f,
                8000.0f);
  RNA_def_boolean(ot->srna,
                  "use_instancing",
                  true,
                  "GPU Instancing",
                  "Draw scattered copies of a mesh (geometry nodes, particles, collection "
                  "instances) in one go instead of as separate objects");

  RNA_def_boolean(ot->srna,
                  "render_world",
                  true,
                  "Render World",
                  "Render the world with Cycles into the page's environment image, so any world "
                  "setup (sky texture, node groups) lights and backs the page. Off: use the "
                  "world's environment image or colour");

  RNA_def_int(ot->srna,
              "max_triangles",
              100000,
              0,
              INT_MAX,
              "Max Triangles per Mesh",
              "Simplify meshes with more triangles than this (scans, sculpts, dense plants) so "
              "the page stays light; 0 keeps every mesh as it is",
              0,
              2000000);
  RNA_def_float_distance(ot->srna,
                         "simplify_deviation",
                         0.0005f,
                         0.0f,
                         1.0f,
                         "Simplify Within",
                         "Leave out triangles where surfaces stay within this distance of the "
                         "original, too little to see; 0 keeps them all",
                         0.0f,
                         0.01f);
  RNA_def_boolean(ot->srna,
                  "compress",
                  true,
                  "Compress",
                  "Pack meshes for a much smaller download. Off: files other programs can read "
                  "without unpacking support");

  RNA_def_boolean(ot->srna,
                  "bake_lighting",
                  false,
                  "Bake Lighting",
                  "Bake the light on large still surfaces (walls, floors, ceilings) with Cycles into "
                  "one lightmap per light group, so the page shows the render's lighting there "
                  "(sun, lamps, sky and bounced light) and can mix the groups. Reflections and "
                  "smaller objects stay real-time");
  static const EnumPropertyItem lightmap_size_items[] = {
      {1024, "1024", 0, "1024", ""},
      {2048, "2048", 0, "2048", ""},
      {4096, "4096", 0, "4096", ""},
      {8192, "8192", 0, "8192", ""},
      {0, nullptr, 0, nullptr, nullptr},
  };
  RNA_def_enum(ot->srna,
               "lightmap_size",
               lightmap_size_items,
               2048,
               "Lightmap Size",
               "Side of the lightmap in pixels; larger is sharper but heavier to load");
  RNA_def_int(ot->srna,
              "lightmap_samples",
              256,
              1,
              65536,
              "Bake Samples",
              "Cycles samples per lightmap pixel; the result is denoised",
              16,
              4096);

  prop = RNA_def_string(ot->srna, "filter_glob", "*.html", 0, "Extension Filter", "");
  RNA_def_property_flag(prop, PROP_HIDDEN);
}

}  // namespace blender

#endif /* WITH_IO_WEB */
