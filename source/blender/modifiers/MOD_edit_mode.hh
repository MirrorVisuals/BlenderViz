/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup modifiers
 *
 * Edit Mode sessions on an Edit Mode modifier (phases 3 and 4a of the Edit Mode stack).
 *
 * A session edits a copy of the modifier's current result. #session_prepare stamps that copy with
 * the stable IDs of its vertices and faces (as visible attributes, which survive the Edit Mode
 * round trip) and gives the input mesh IDs for every domain. After editing, #session_commit
 * compares the edited copy with the input: vertex moves become moves, topology changes become the
 * modifier's patch.
 */

#pragma once

#include <string>

struct BlendDataReader;
struct BlendWriter;
struct EditModeModifierData;
struct Mesh;

namespace blender::edit_mode {

/**
 * Session IDs as pairs of plain integer attributes (low and high 32 bits), so that Python can read
 * them from a BMesh in Edit Mode (it has no two-component integer layers).
 */
/** Vertex group that an Edit Mode level fills with its vertex selection (1 / 0), for modifiers
 * above that take a vertex group. Tab adds it to the object so it can be picked in them. */
constexpr const char *SELECTION_VERTEX_GROUP = "Edit Mode Selection";

constexpr const char *SESSION_ATTR_VERT_ID_LO = "edit_mode_vertex_id_lo";
constexpr const char *SESSION_ATTR_VERT_ID_HI = "edit_mode_vertex_id_hi";
constexpr const char *SESSION_ATTR_FACE_ID_LO = "edit_mode_face_id_lo";
constexpr const char *SESSION_ATTR_FACE_ID_HI = "edit_mode_face_id_hi";

/**
 * `input` is the mesh as it arrives at the modifier; `mesh` is the modifier's result that will be
 * edited. Both are copies owned by the session.
 */
void session_prepare(Mesh &input, Mesh &mesh);

/**
 * Check that the modifier's topology edits apply to `input` (the mesh as it arrives at the
 * modifier). Editing a level whose edits are paused would replace them, so sessions are refused
 * then. Returns the reason, or an empty string when editing is fine. `base` is the object's own
 * mesh, null if it is not known.
 */
std::string session_check(const EditModeModifierData &emd,
                          const Mesh &input,
                          const Mesh *base = nullptr);

/**
 * Record the edits of a session mesh in `emd`. Moves of input vertices replace earlier moves of
 * those vertices; moves of points that are not in the input (paused moves) are kept. The patch is
 * replaced.
 *
 * `operations` is the log of tools used in the session, in the text format of
 * MOD_edit_mode_ops.hh. It is appended to the modifier's operation log, which is kept only if
 * replaying it on `input` gives the topology of `mesh`. Returns an error message, or empty.
 *
 * `base` is the object's own mesh, null if it is not known.
 */
std::string session_commit(EditModeModifierData &emd,
                           const Mesh &input,
                           const Mesh &mesh,
                           const std::string &operations,
                           const Mesh *base = nullptr);

/**
 * Apply the edits stored in `emd` to `mesh` (the mesh as it arrives at the level): topology patch
 * (or re-run operations when it is paused), moves, element data and selection. Returns `mesh` or
 * a new mesh; `r_warning` gets a message about paused edits, if any. `r_selection_written` is set
 * when the level's stored selection was written to the mesh (`.select_vert`, `.select_edge`,
 * `.select_poly`). `base` is the object's own mesh, null if it is not known.
 */
Mesh *apply(const EditModeModifierData &emd,
            Mesh *mesh,
            std::string &r_warning,
            bool *r_selection_written = nullptr,
            const Mesh *base = nullptr);

/**
 * Remove stable IDs that are not unique (in any domain), e.g. after a node that copied elements
 * with their attributes. Elements are then found by index. Returns true if any were removed.
 */
bool remove_repeated_ids(Mesh &mesh);

/**
 * Edits stored outside a modifier stack (by Edit Mode nodes, in the Geometry Nodes modifier). The
 * modifier header of such data is unused.
 */
EditModeModifierData *data_new();
EditModeModifierData *data_copy(const EditModeModifierData &src);
void data_free(EditModeModifierData *emd);
/** Writes the struct and its arrays. */
void data_blend_write(BlendWriter *writer, const EditModeModifierData &emd);
/** Reads the struct a pointer refers to, and its arrays. */
void data_blend_read(BlendDataReader *reader, EditModeModifierData *&emd);

}  // namespace blender::edit_mode
