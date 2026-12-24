/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup bke
 *
 * Stable IDs of the base mesh of objects with Edit Mode levels (modifiers or nodes).
 *
 * Levels find their elements by ID. A base mesh without IDs gets them from its indices, which
 * change as soon as something is deleted from it, so the IDs are stored in the base mesh before a
 * level is edited. Tools copy the IDs of the elements they duplicate (extrude, join...) and add
 * elements without one (primitives); those get IDs of their own. The original
 * element keeps its ID.
 */

#include "DNA_mesh_types.h"
#include "DNA_modifier_types.h"
#include "DNA_object_types.h"

#include <algorithm>

#include "BLI_function_ref.hh"
#include "BLI_listbase.hh"
#include "BLI_map.hh"
#include "BLI_set.hh"
#include "BLI_sort.hh"
#include "BLI_task.hh"
#include "BLI_utildefines.hh"
#include "BLI_vector.hh"

#include "BKE_attribute.hh"
#include "BKE_lib_id.hh"
#include "BKE_library.hh"
#include "BKE_main.hh"
#include "BKE_mesh.hh"
#include "BKE_mesh_types.hh"
#include "BKE_mesh_wrapper.hh"
#include "BKE_modifier.hh"
#include "BKE_stable_id_mesh.hh"

#include "DEG_depsgraph.hh"

namespace blender::bke::stable_id {

static constexpr AttrDomain ID_DOMAINS[] = {AttrDomain::Point, AttrDomain::Edge, AttrDomain::Face};

/** An ID that several elements have, or an element without one. */
static bool domain_ids_need_repair(const Mesh &mesh, const AttrDomain domain)
{
  if (!has_ids(mesh, domain)) {
    return false;
  }
  const Array<StableID> ids = read_or_make_root_ids(mesh, domain);
  Array<uint64_t> keys(ids.size());
  threading::parallel_for(ids.index_range(), 8192, [&](const IndexRange range) {
    for (const int64_t i : range) {
      keys[i] = ids[i].as_u64();
    }
  });
  parallel_sort(keys.begin(), keys.end());
  if (!keys.is_empty() && keys[0] == 0) {
    return true;
  }
  return std::adjacent_find(keys.begin(), keys.end()) != keys.end();
}

bool ids_need_repair(const Mesh &mesh)
{
  for (const AttrDomain domain : ID_DOMAINS) {
    if (domain_ids_need_repair(mesh, domain)) {
      return true;
    }
  }
  return false;
}

/**
 * Of the elements with the same ID, the one with the highest score is the original (or the first
 * one of those). True for the originals; false for copies and elements without an ID.
 */
static Array<bool> find_originals(const Span<StableID> ids, const Span<int> score)
{
  Map<uint64_t, int64_t> original;
  original.reserve(ids.size());
  for (const int64_t i : ids.index_range()) {
    if (!ids[i].is_valid()) {
      continue;
    }
    int64_t &best = original.lookup_or_add(ids[i].as_u64(), i);
    if (score[i] > score[best]) {
      best = i;
    }
  }
  Array<bool> is_original(ids.size(), false);
  for (const int64_t i : original.values()) {
    is_original[i] = true;
  }
  return is_original;
}

/**
 * Tools that add geometry give the new elements the IDs of the ones they are made from, in any
 * order: the walls of an extrusion have the ID of the face next to them, the inner corners of an
 * inset that of the outer ones. The original face is the one with the most vertices that nothing
 * was made from; the original vertex or edge the one with the most original faces around it.
 */
static Array<bool> find_original_faces(const Mesh &mesh)
{
  const Array<StableID> vert_ids = read_or_make_root_ids(mesh, AttrDomain::Point);
  Map<uint64_t, int> uses;
  uses.reserve(vert_ids.size());
  for (const StableID &id : vert_ids) {
    uses.lookup_or_add(id.as_u64(), 0)++;
  }
  const OffsetIndices<int> faces = mesh.faces();
  const Span<int> corner_verts = mesh.corner_verts();
  Array<int> score(faces.size(), 0);
  threading::parallel_for(faces.index_range(), 4096, [&](const IndexRange range) {
    for (const int f : range) {
      for (const int v : corner_verts.slice(faces[f])) {
        score[f] += uses.lookup(vert_ids[v].as_u64()) == 1;
      }
    }
  });
  return find_originals(read_or_make_root_ids(mesh, AttrDomain::Face), score);
}

static Array<bool> find_original_elements(const Mesh &mesh,
                                          const AttrDomain domain,
                                          const Span<StableID> ids,
                                          const Span<bool> original_faces)
{
  Array<int> score(ids.size(), 0);
  const Span<int> corner_elems = domain == AttrDomain::Point ? mesh.corner_verts() :
                                                               mesh.corner_edges();
  const OffsetIndices<int> faces = mesh.faces();
  for (const int f : faces.index_range()) {
    if (original_faces[f]) {
      for (const int elem : corner_elems.slice(faces[f])) {
        score[elem]++;
      }
    }
  }
  return find_originals(ids, score);
}

bool make_ids_unique(Mesh &mesh)
{
  if (!ids_need_repair(mesh)) {
    return false;
  }
  bool changed = false;
  const Array<bool> original_faces = find_original_faces(mesh);
  for (const AttrDomain domain : ID_DOMAINS) {
    if (!domain_ids_need_repair(mesh, domain)) {
      continue;
    }
    Array<StableID> ids = read_or_make_root_ids(mesh, domain);
    const Array<bool> is_original = domain == AttrDomain::Face ?
                                        original_faces :
                                        find_original_elements(mesh, domain, ids, original_faces);
    /* The IDs in use come first, so a new ID never takes one that an element has already. */
    Set<uint64_t> used;
    used.reserve(ids.size());
    Vector<int64_t> repair;
    for (const int64_t i : ids.index_range()) {
      if (is_original[i]) {
        used.add(ids[i].as_u64());
      }
      else {
        repair.append(i);
      }
    }
    Map<uint64_t, uint32_t> attempts; /* Per source: many elements may have no ID at all. */
    for (const int64_t i : repair) {
      const StableID source = ids[i];
      uint32_t &attempt = attempts.lookup_or_add(source.as_u64(), 0);
      do {
        ids[i] = derive(Derivation::Generated, source, 0xBA5E, ++attempt);
      } while (!used.add(ids[i].as_u64()));
    }
    MutableAttributeAccessor attributes = mesh.attributes_for_write();
    SpanAttributeWriter<int2> writer = attributes.lookup_for_write_span<int2>(
        id_attribute_name(domain));
    if (writer) {
      writer.span.copy_from(Span<int2>(reinterpret_cast<const int2 *>(ids.data()), ids.size()));
      writer.finish();
      changed = true;
    }
  }
  return changed;
}

/* -------------------------------------------------------------------- */
/** \name Levels of an object
 * \{ */

static bool level_has_edits(const EditModeModifierData &emd)
{
  return emd.moves_num != 0 || emd.patch_ints_num != 0 || emd.attr_ints_num != 0 ||
         emd.layer_ints_num != 0 || (emd.flag & MOD_EDITMODE_HAS_SELECTION);
}

/** Call `fn` for every level of the object (modifier or node) that stores edits. */
static void foreach_stored_level(
    const Object &object,
    const FunctionRef<void(EditModeModifierData &emd, const ModifierData &md)> fn)
{
  for (const ModifierData &md : object.modifiers) {
    if (md.type == eModifierType_EditMode) {
      auto &emd = const_cast<EditModeModifierData &>(
          reinterpret_cast<const EditModeModifierData &>(md));
      if (level_has_edits(emd)) {
        fn(emd, md);
      }
    }
    else if (md.type == eModifierType_Nodes) {
      const auto &nmd = reinterpret_cast<const NodesModifierData &>(md);
      for (const NodesModifierEditMode &item : Span(nmd.edit_modes, nmd.edit_modes_num)) {
        if (item.data && level_has_edits(*item.data)) {
          fn(*item.data, md);
        }
      }
    }
  }
}

/** Call `fn` for every Unwrap modifier of the object that stores UVs. */
static void foreach_stored_unwrap(
    const Object &object,
    const FunctionRef<void(UnwrapModifierData &umd, const ModifierData &md)> fn)
{
  for (const ModifierData &md : object.modifiers) {
    if (md.type == eModifierType_Unwrap) {
      auto &umd = const_cast<UnwrapModifierData &>(
          reinterpret_cast<const UnwrapModifierData &>(md));
      if (umd.faces_num > 0) {
        fn(umd, md);
      }
    }
  }
}

static bool is_session_mesh(const Mesh &mesh)
{
  return mesh.attributes().contains("edit_mode_vertex_id_lo");
}

/**
 * Storing root IDs in the base mesh must not change what a level with edits already does: the
 * modifiers below it have to give the same IDs with and without them, and edits that are paused
 * because the number of elements changed must stay paused. `emd` is null for an Unwrap with UVs.
 */
static bool level_allows_root_ids(const EditModeModifierData *emd,
                                  const ModifierData &level,
                                  const Mesh &mesh)
{
  if (!ELEM(level.type, eModifierType_EditMode, eModifierType_Unwrap)) {
    return false; /* Anything can come before an Edit Mode node. */
  }
  if (emd && emd->base_verts_num > 0 && emd->base_verts_num != mesh.verts_num) {
    return false;
  }
  bool makes_ids = false;
  for (const ModifierData *md = level.prev; md; md = md->prev) {
    if (ELEM(md->type,
             eModifierType_Subsurf,
             eModifierType_Mirror,
             eModifierType_Array,
             eModifierType_EditMode,
             eModifierType_Unwrap))
    {
      makes_ids = true;
      continue;
    }
    const ModifierTypeInfo *mti = BKE_modifier_get_info(md->type);
    if (mti == nullptr || mti->type != ModifierTypeType::OnlyDeform) {
      return false;
    }
  }
  if (makes_ids || emd == nullptr || emd->input_verts_num == 0) {
    return true;
  }
  return emd->input_verts_num == mesh.verts_num && emd->input_faces_num == mesh.faces_num;
}

static bool has_all_ids(const Mesh &mesh)
{
  return has_ids(mesh, AttrDomain::Point) && has_ids(mesh, AttrDomain::Edge) &&
         has_ids(mesh, AttrDomain::Face);
}

static bool prepare_base_ids(Main &bmain, Object &object)
{
  if (object.type != OB_MESH || object.data == nullptr) {
    return false;
  }
  Mesh &mesh = *id_cast<Mesh *>(object.data);
  if (!ID_IS_EDITABLE(&mesh.id) || ID_IS_OVERRIDE_LIBRARY(&mesh.id) ||
      mesh.runtime->edit_mesh != nullptr || is_session_mesh(mesh))
  {
    return false;
  }
  const bool missing = !has_all_ids(mesh);
  const bool repair = ids_need_repair(mesh);
  if (!missing && !repair) {
    return false;
  }
  /* The mesh may be shared by several objects, with levels of their own. */
  bool allowed = true;
  for (const Object &user : bmain.objects) {
    if (user.data != object.data) {
      continue;
    }
    foreach_stored_level(user, [&](const EditModeModifierData &emd, const ModifierData &md) {
      allowed &= !missing || level_allows_root_ids(&emd, md, mesh);
      allowed &= !repair || (emd.flag & MOD_EDITMODE_BASE_IDS_UNIQUE) != 0;
    });
    foreach_stored_unwrap(user, [&](const UnwrapModifierData &umd, const ModifierData &md) {
      allowed &= !missing || level_allows_root_ids(nullptr, md, mesh);
      allowed &= !repair || (umd.flag & MOD_UNWRAP_BASE_IDS_UNIQUE) != 0;
    });
  }
  if (!allowed) {
    return false;
  }
  if (missing) {
    ensure_root_ids(mesh);
  }
  make_ids_unique(mesh);
  return true;
}

bool object_prepare_base_ids(Main &bmain, Object &object)
{
  if (!prepare_base_ids(bmain, object)) {
    return false;
  }
  DEG_id_tag_update(static_cast<ID *>(object.data), ID_RECALC_GEOMETRY);
  return true;
}

void object_base_replaced(Object &object, const int old_verts_num)
{
  if (object.type != OB_MESH || object.data == nullptr) {
    return;
  }
  const Mesh &mesh = *id_cast<const Mesh *>(object.data);
  const bool repair = ids_need_repair(mesh);
  const bool has_point_ids = has_ids(mesh, AttrDomain::Point);
  foreach_stored_level(object, [&](EditModeModifierData &emd, const ModifierData & /*md*/) {
    if (repair) {
      /* The levels did not see these IDs before either: they find their elements by index. */
      emd.flag &= ~MOD_EDITMODE_BASE_IDS_UNIQUE;
    }
    if (has_point_ids) {
      emd.base_verts_num = 0;
    }
    else if (emd.base_verts_num == old_verts_num) {
      emd.base_verts_num = mesh.verts_num;
    }
  });
  if (repair) {
    foreach_stored_unwrap(object, [&](UnwrapModifierData &umd, const ModifierData & /*md*/) {
      umd.flag &= ~MOD_UNWRAP_BASE_IDS_UNIQUE;
    });
  }
}

void level_store_base(EditModeModifierData &emd, const Mesh &base)
{
  SET_FLAG_FROM_TEST(emd.flag, !ids_need_repair(base), MOD_EDITMODE_BASE_IDS_UNIQUE);
  emd.base_verts_num = has_ids(base, AttrDomain::Point) ? 0 : base.verts_num;
}

void make_base_ids_unique_for_levels(const Object &object, Mesh &mesh)
{
  bool any = false;
  bool all = true;
  foreach_stored_level(object, [&](const EditModeModifierData &emd, const ModifierData & /*md*/) {
    any = true;
    all &= (emd.flag & MOD_EDITMODE_BASE_IDS_UNIQUE) != 0;
  });
  foreach_stored_unwrap(object, [&](const UnwrapModifierData &umd, const ModifierData & /*md*/) {
    any = true;
    all &= (umd.flag & MOD_UNWRAP_BASE_IDS_UNIQUE) != 0;
  });
  if (any && all) {
    BKE_mesh_wrapper_ensure_mdata(&mesh);
    make_ids_unique(mesh);
  }
}

void main_upgrade_levels_after_read(Main &bmain)
{
  for (Object &object : bmain.objects) {
    if (object.type != OB_MESH || object.data == nullptr || ID_MISSING(object.data)) {
      continue;
    }
    bool any_level = false;
    bool any_unwrap = false;
    foreach_stored_level(object, [&](EditModeModifierData & /*emd*/, const ModifierData & /*md*/) {
      any_level = true;
    });
    foreach_stored_unwrap(object, [&](UnwrapModifierData & /*umd*/, const ModifierData & /*md*/) {
      any_unwrap = true;
    });
    if (!any_level && !any_unwrap) {
      continue;
    }
    const Mesh &mesh = *id_cast<const Mesh *>(object.data);
    if (is_session_mesh(mesh)) {
      continue;
    }
    if (!ID_IS_LINKED(&object.id) && !has_all_ids(mesh)) {
      prepare_base_ids(bmain, object);
    }
    /* While the IDs of the base mesh are unique, both ways to treat repeated ones agree. */
    const bool unique = !ids_need_repair(mesh);
    const bool has_point_ids = has_ids(mesh, AttrDomain::Point);
    foreach_stored_unwrap(object, [&](UnwrapModifierData &umd, const ModifierData & /*md*/) {
      if (unique) {
        umd.flag |= MOD_UNWRAP_BASE_IDS_UNIQUE;
      }
    });
    foreach_stored_level(object, [&](EditModeModifierData &emd, const ModifierData & /*md*/) {
      if (unique) {
        emd.flag |= MOD_EDITMODE_BASE_IDS_UNIQUE;
      }
      if (has_point_ids) {
        /* Stored in the mesh above: indices are not used anymore. */
        emd.base_verts_num = 0;
      }
      else if (emd.base_verts_num == 0) {
        emd.base_verts_num = mesh.verts_num;
      }
    });
  }
}

/** \} */

}  // namespace blender::bke::stable_id
