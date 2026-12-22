/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edscene
 *
 * Units Setup dialog: display units and system unit in one place, with a readout of the
 * floating point precision the chosen system unit gives at a distance from the origin.
 */

#include <algorithm>
#include <cmath>

#include "DNA_scene_types.h"

#include "BLI_string.hh"
#include "BLI_utildefines.hh"

#include <fmt/format.h>

#include "BKE_context.hh"
#include "BKE_unit.hh"

#include "BLT_translation.hh"

#include "DEG_depsgraph.hh"

#include "ED_screen.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"
#include "RNA_enum_types.hh"

#include "UI_interface_layout.hh"
#include "UI_resources.hh"

#include "WM_api.hh"
#include "WM_types.hh"


namespace blender {

static const EnumPropertyItem units_setup_system_items[] = {
    {USER_UNIT_NONE, "NONE", 0, "None", "Plain internal units, no conversion"},
    {USER_UNIT_METRIC, "METRIC", 0, "Metric", ""},
    {USER_UNIT_IMPERIAL, "IMPERIAL", 0, "Imperial", ""},
    {0, nullptr, 0, nullptr, nullptr},
};

static const EnumPropertyItem units_setup_rotation_items[] = {
    {USER_UNIT_ROT_DEGREES, "DEGREES", 0, "Degrees", ""},
    {USER_UNIT_ROT_RADIANS, "RADIANS", 0, "Radians", ""},
    {0, nullptr, 0, nullptr, nullptr},
};

/** Length units of the dialog's unit system, plus "Adaptive" (value #USER_UNIT_ADAPTIVE). */
static const EnumPropertyItem *units_setup_length_unit_itemf(bContext * /*C*/,
                                                             PointerRNA *ptr,
                                                             PropertyRNA * /*prop*/,
                                                             bool *r_free)
{
  const int system = RNA_enum_get(ptr, "system");
  EnumPropertyItem *items = nullptr;
  int totitem = 0;

  EnumPropertyItem adaptive = {
      USER_UNIT_ADAPTIVE, "ADAPTIVE", 0, "Adaptive", "Pick the unit from the value's size"};
  RNA_enum_item_add(&items, &totitem, &adaptive);

  const void *usys;
  int len;
  BKE_unit_system_get(system, B_UNIT_LENGTH, &usys, &len);
  if (usys) {
    for (int i = 0; i < len; i++) {
      if (BKE_unit_is_suppressed(usys, i)) {
        continue;
      }
      EnumPropertyItem item = {i,
                               BKE_unit_identifier_get(usys, i),
                               ICON_NONE,
                               BKE_unit_display_name_get(usys, i),
                               ""};
      RNA_enum_item_add(&items, &totitem, &item);
    }
  }

  RNA_enum_item_end(&items, &totitem);
  *r_free = true;
  return items;
}

static void units_setup_system_update(Main * /*bmain*/, Scene * /*scene*/, PointerRNA *ptr)
{
  /* Unit indices differ between systems, start from the new system's base unit. */
  const int system = RNA_enum_get(ptr, "system");
  RNA_enum_set(ptr,
               "length_unit",
               system == USER_UNIT_NONE ? USER_UNIT_ADAPTIVE :
                                          BKE_unit_base_of_type_get(system, B_UNIT_LENGTH));
}

/** Unit settings as the dialog currently has them, for formatting the precision readout. */
static UnitSettings units_setup_settings_from_props(PointerRNA *ptr)
{
  UnitSettings unit{};
  unit.system = char(RNA_enum_get(ptr, "system"));
  unit.system_unit = char(RNA_enum_get(ptr, "system_unit"));
  unit.length_unit = char(RNA_enum_get(ptr, "length_unit"));
  unit.scale_length = float(std::clamp(double(RNA_float_get(ptr, "system_unit_value")) *
                                           BKE_unit_system_unit_scalar(unit.system_unit),
                                       1e-9,
                                       1e+9));
  if (RNA_boolean_get(ptr, "use_separate")) {
    unit.flag |= USER_UNIT_OPT_SPLIT;
  }
  return unit;
}

static void units_setup_format_length(char *str,
                                      const int str_maxncpy,
                                      const double internal_value,
                                      const UnitSettings &unit)
{
  if (unit.system == USER_UNIT_NONE) {
    BLI_snprintf(str, str_maxncpy, "%.10g", internal_value);
    return;
  }
  /* Adaptive so very small values stay readable. */
  UnitSettings adaptive = unit;
  adaptive.length_unit = USER_UNIT_ADAPTIVE;
  adaptive.flag &= ~USER_UNIT_OPT_SPLIT;
  BKE_unit_value_as_string(str,
                           str_maxncpy,
                           internal_value * double(unit.scale_length),
                           7,
                           B_UNIT_LENGTH,
                           adaptive,
                           false,
                           true);
}

static wmOperatorStatus units_setup_invoke(bContext *C, wmOperator *op, const wmEvent * /*event*/)
{
  const Scene *scene = CTX_data_scene(C);
  const UnitSettings &unit = scene->unit;

  RNA_enum_set(op->ptr, "system", unit.system);
  RNA_enum_set(op->ptr, "length_unit", unit.length_unit);
  RNA_boolean_set(op->ptr, "use_separate", (unit.flag & USER_UNIT_OPT_SPLIT) != 0);
  RNA_enum_set(op->ptr, "rotation", unit.system_rotation);
  RNA_enum_set(op->ptr, "system_unit", unit.system_unit);
  RNA_float_set(op->ptr,
                "system_unit_value",
                float(double(unit.scale_length) / BKE_unit_system_unit_scalar(unit.system_unit)));

  return WM_operator_props_dialog_popup(C, op, 360, IFACE_("Units Setup"), IFACE_("OK"));
}

static wmOperatorStatus units_setup_exec(bContext *C, wmOperator *op)
{
  Scene *scene = CTX_data_scene(C);
  UnitSettings &unit = scene->unit;
  const UnitSettings dialog = units_setup_settings_from_props(op->ptr);

  const bool system_changed = unit.system != dialog.system;
  unit.system = dialog.system;
  unit.system_unit = dialog.system_unit;
  unit.scale_length = dialog.scale_length;
  unit.system_rotation = char(RNA_enum_get(op->ptr, "rotation"));
  SET_FLAG_FROM_TEST(unit.flag, RNA_boolean_get(op->ptr, "use_separate"), USER_UNIT_OPT_SPLIT);

  const void *usys;
  int len;
  BKE_unit_system_get(unit.system, B_UNIT_LENGTH, &usys, &len);
  const int length_unit = uchar(dialog.length_unit);
  if (usys == nullptr) {
    unit.length_unit = char(USER_UNIT_ADAPTIVE);
    unit.mass_unit = char(USER_UNIT_ADAPTIVE);
  }
  else {
    unit.length_unit = char((length_unit == USER_UNIT_ADAPTIVE || length_unit < len) ?
                                length_unit :
                                BKE_unit_base_get(usys));
    /* Units are stored by index, which means another unit in another system. */
    if (system_changed || !BKE_unit_is_valid(unit.system, B_UNIT_MASS)) {
      unit.mass_unit = char(BKE_unit_base_of_type_get(unit.system, B_UNIT_MASS));
    }
  }

  DEG_id_tag_update(&scene->id, ID_RECALC_SYNC_TO_EVAL);
  WM_event_add_notifier(C, NC_WINDOW, nullptr);
  WM_event_add_notifier(C, NC_SCENE | ND_TRANSFORM, scene);
  return OPERATOR_FINISHED;
}

static void units_setup_ui(bContext * /*C*/, wmOperator *op)
{
  ui::Layout &layout = *op->layout;
  PointerRNA *ptr = op->ptr;
  layout.use_property_split_set(true);
  layout.use_property_decorate_set(false);

  const bool has_units = RNA_enum_get(ptr, "system") != USER_UNIT_NONE;

  /* Display units: how values are shown and typed. */
  {
    ui::Layout &box = layout.box();
    box.label(IFACE_("Display Units"), ICON_NONE);
    box.prop(ptr, "system", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    ui::Layout &col = box.column(false);
    col.active_set(has_units);
    col.prop(ptr, "length_unit", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    col.prop(ptr, "use_separate", UI_ITEM_NONE, std::nullopt, ICON_NONE);
    box.prop(ptr, "rotation", UI_ITEM_NONE, std::nullopt, ICON_NONE);
  }

  /* System unit: what one internal unit is. */
  {
    ui::Layout &box = layout.box();
    box.label(IFACE_("System Unit"), ICON_NONE);
    ui::Layout &row = box.row(true);
    row.use_property_split_set(false);
    row.active_set(has_units);
    row.label(IFACE_("1 Unit ="), ICON_NONE);
    row.prop(ptr, "system_unit_value", UI_ITEM_NONE, "", ICON_NONE);
    row.prop(ptr, "system_unit", UI_ITEM_NONE, "", ICON_NONE);
  }

  /* Precision readout: floats lose detail far from the origin. */
  {
    const UnitSettings unit = units_setup_settings_from_props(ptr);
    const int exponent = RNA_int_get(ptr, "precision_exponent");
    const float distance = ldexpf(1.0f, exponent);
    const double step = double(nextafterf(distance, INFINITY)) - double(distance);

    char distance_str[64], step_str[64];
    units_setup_format_length(distance_str, sizeof(distance_str), distance, unit);
    units_setup_format_length(step_str, sizeof(step_str), step, unit);

    ui::Layout &box = layout.box();
    box.label(IFACE_("Precision"), ICON_NONE);
    box.prop(ptr, "precision_exponent", ui::ITEM_R_SLIDER, IFACE_("Origin Offset"), ICON_NONE);
    ui::Layout &col = box.column(true);
    col.use_property_split_set(false);
    col.label(fmt::format("{}: {}", IFACE_("Distance from origin"), distance_str), ICON_NONE);
    col.label(fmt::format("{}: {}", IFACE_("Smallest step there"), step_str), ICON_NONE);
  }
}

void SCENE_OT_units_setup(wmOperatorType *ot)
{
  ot->name = "Units Setup";
  ot->description =
      "Set the display units and the system unit (the real-world length of one internal "
      "unit). The viewport grid follows both";
  ot->idname = "SCENE_OT_units_setup";

  ot->invoke = units_setup_invoke;
  ot->exec = units_setup_exec;
  ot->poll = ED_operator_scene_editable;
  ot->ui = units_setup_ui;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO;

  PropertyRNA *prop;
  prop = RNA_def_enum(ot->srna,
                      "system",
                      units_setup_system_items,
                      USER_UNIT_METRIC,
                      "Unit System",
                      "Unit system used to display and type values");
  RNA_def_property_update_runtime(prop, units_setup_system_update);
  RNA_def_property_flag(prop, PROP_SKIP_SAVE);

  prop = RNA_def_enum(ot->srna,
                      "length_unit",
                      rna_enum_dummy_DEFAULT_items,
                      0,
                      "Length",
                      "Unit used to display lengths; the grid is built on it");
  RNA_def_enum_funcs(prop, units_setup_length_unit_itemf);
  RNA_def_property_flag(prop, PROP_SKIP_SAVE | PROP_ENUM_NO_TRANSLATE);

  prop = RNA_def_boolean(
      ot->srna, "use_separate", false, "Separate Units", "Display units in pairs (e.g. 1m 0cm)");
  RNA_def_property_flag(prop, PROP_SKIP_SAVE);

  prop = RNA_def_enum(ot->srna,
                      "rotation",
                      units_setup_rotation_items,
                      USER_UNIT_ROT_DEGREES,
                      "Rotation",
                      "Unit used to display rotations");
  RNA_def_property_flag(prop, PROP_SKIP_SAVE);

  prop = RNA_def_float(ot->srna,
                       "system_unit_value",
                       1.0f,
                       1e-9f,
                       1e+9f,
                       "1 Unit",
                       "How many system units one internal unit is",
                       0.001f,
                       1000.0f);
  RNA_def_property_float_default(prop, 1.0f);
  RNA_def_property_ui_range(prop, 0.001, 1000.0, 0.1, 6);
  RNA_def_property_flag(prop, PROP_SKIP_SAVE);

  prop = RNA_def_enum(ot->srna,
                      "system_unit",
                      rna_enum_unit_system_length_items,
                      USER_SYSTEM_UNIT_METERS,
                      "System Unit",
                      "Real-world length one internal unit represents");
  RNA_def_property_flag(prop, PROP_SKIP_SAVE);

  RNA_def_int(ot->srna,
              "precision_exponent",
              24,
              0,
              40,
              "Origin Offset",
              "Distance from the origin to check precision at, as a power of two of "
              "internal units",
              0,
              40);
}

}  // namespace blender
