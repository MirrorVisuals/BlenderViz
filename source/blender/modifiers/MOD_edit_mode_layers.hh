/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup modifiers
 *
 * Edit Mode: vertex groups and attributes (weights, colors, any other attribute) edited in a
 * session, stored by stable ID and written on the mesh that arrives.
 *
 * Only what differs from the mesh with just the topology edits applied is stored. Vertices and
 * faces are found by their stable ID, edges by the IDs of their two vertices, face corners by the
 * IDs of their face and vertex. The data that has a meaning of its own (creases, sharp edges...)
 * is in MOD_edit_mode_attrs.hh; UV maps are not stored, the Unwrap modifier does that.
 */

#pragma once

#include "BLI_map.hh"
#include "BLI_span.hh"
#include "BLI_vector.hh"

#include "BKE_stable_id.hh"

namespace blender {

struct Mesh;

namespace edit_mode {

using bke::stable_id::StableID;

/**
 * Vertex groups and attributes of `edited` (a session mesh) that differ from `baseline`, the input
 * of the session with the topology edits applied. Items of `old_ints` whose elements or layers
 * were not in the session are kept (paused).
 * \param before: the mesh the session started with (only its elements are used).
 * \param edited_vert_ids, edited_face_ids: resulting stable ID of every element of `edited`.
 * \param base: the object's own mesh, null if it is not known.
 */
Vector<int> layers_compute(const Mesh &baseline,
                           const Mesh &before,
                           const Mesh &edited,
                           Span<StableID> edited_vert_ids,
                           Span<StableID> edited_face_ids,
                           const Mesh *base,
                           Span<int> old_ints);

/**
 * Write the stored data on `mesh`, whose element IDs are `vert_ids` and `face_ids`. Returns the
 * number of values whose element or layer is missing.
 */
int layers_apply(Span<int> ints,
                 Mesh &mesh,
                 Span<StableID> vert_ids,
                 Span<StableID> face_ids,
                 const Mesh *base);

/**
 * Custom normals are stored relative to the fan of faces around a vertex, and that depends on the
 * order of the elements, which is not the same in a session and in the result of the level. Stores
 * the values that give the normals of the session.
 * \param result: what the level gives for the input of the session with `ints`.
 */
Vector<int> layers_correct_custom_normals(Span<int> ints,
                                          const Mesh &result,
                                          const Mesh &edited,
                                          Span<StableID> edited_vert_ids,
                                          Span<StableID> edited_face_ids);

/** Replace the IDs of vertices and faces in stored data. */
void layers_rename_ids(MutableSpan<int> ints,
                       const Map<uint64_t, StableID> &verts,
                       const Map<uint64_t, StableID> &faces);

/** Number of stored values, and of layers added or removed. */
int layers_count(Span<int> ints);

/** Vertex groups added in a session are put in the list of the object as well (without weights),
 * so modifiers can use them. */
void layers_add_groups_to_base(const Mesh &input, const Mesh &edited, Mesh &base);

/** Vertex groups removed in a session leave the list of the object too, unless the mesh of the
 * object or the modifiers below have weights in them. */
void layers_remove_groups_from_base(const Mesh &input, const Mesh &edited, Mesh &base);

}  // namespace edit_mode
}  // namespace blender
