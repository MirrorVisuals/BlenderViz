/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

#pragma once

/** \file
 * \ingroup bke
 *
 * Reading and writing stable element IDs (see BKE_stable_id.hh) on a #Mesh.
 */

#include "BLI_array.hh"
#include "BLI_span.hh"

#include "BKE_attribute_enums.hh"
#include "BKE_stable_id.hh"

struct EditModeModifierData;
struct Main;
struct Mesh;
struct Object;

namespace blender::bke::stable_id {

/** Name of the ID attribute for a domain (point, edge or face). */
const char *id_attribute_name(AttrDomain domain);
/** Name of the parent ID attribute for a domain (point, edge or face). */
const char *parent_attribute_name(AttrDomain domain);

/** Number of elements of `mesh` in a domain (point, edge or face). */
int domain_size(const Mesh &mesh, AttrDomain domain);

/**
 * IDs of the elements of a domain. If the mesh has no IDs for the domain, root IDs are made from
 * element indices. That is the right answer for a base mesh with no history: in the Edit Mode
 * design the base mesh is never edited directly, so its indices do not change.
 */
Array<StableID> read_or_make_root_ids(const Mesh &mesh, AttrDomain domain);

/** True if the mesh stores IDs for the domain. */
bool has_ids(const Mesh &mesh, AttrDomain domain);

/**
 * Write IDs, and optionally parent IDs, for a domain. `parents` may be empty, in which case an
 * existing parent attribute is removed. Sizes must match the domain size.
 */
void write_ids(Mesh &mesh, AttrDomain domain, Span<StableID> ids, Span<StableID> parents);

/** Store root IDs for every domain that has none yet. */
void ensure_root_ids(Mesh &mesh);

/**
 * A block of a mesh that a modifier built by copying another mesh element by element (same
 * order), e.g. the mirrored half of Mirror or one copy of Array.
 */
struct IDPart {
  const Mesh *source = nullptr;
  int vert_start = 0;
  int edge_start = 0;
  int face_start = 0;
  /** The block keeps the source IDs (the original half / first copy). */
  bool keep = false;
  /** Otherwise: IDs are `derive(kind, source ID, a, b)` and the source ID is the parent. */
  Derivation kind = Derivation::Generated;
  uint64_t a = 0;
  uint64_t b = 0;
};

/**
 * Write IDs for vertices, edges and faces of `result` from the parts it was built from. Elements
 * outside every part get IDs from their index; duplicates are resolved (the first keeps its ID).
 */
void write_part_ids(Mesh &result, Span<IDPart> parts);

/** True if elements share an ID or have none, in a domain that stores IDs. */
bool ids_need_repair(const Mesh &mesh);

/**
 * Give elements that repeat an ID, or have none, an ID of their own (the first element with an ID
 * keeps it). Domains that store no IDs are left alone. Returns true if any ID changed.
 */
bool make_ids_unique(Mesh &mesh);

/**
 * Store unique IDs in the object's own mesh, before an Edit Mode level (modifier or node) is
 * edited, so that the level finds its elements after the mesh is edited. Does nothing when that
 * is not possible (linked mesh) or when it would change the result of levels with edits. Returns
 * true if the mesh changed.
 */
bool object_prepare_base_ids(Main &bmain, Object &object);

/**
 * After the object's own mesh was replaced by the result of modifiers (Apply, Collapse): keep its
 * levels working as they did before. `old_verts_num` is the size of the mesh before.
 */
void object_base_replaced(Object &object, int old_verts_num);

/** Remember the state of the IDs of the object's own mesh in a level that was just edited. */
void level_store_base(EditModeModifierData &emd, const Mesh &base);

/** Evaluation: #make_ids_unique on the mesh that enters the modifier stack, if levels need it. */
void make_base_ids_unique_for_levels(const Object &object, Mesh &mesh);

/** After reading a file: bring levels stored by earlier versions up to date, where that is known
 * not to change their result. */
void main_upgrade_levels_after_read(Main &bmain);

}  // namespace blender::bke::stable_id
