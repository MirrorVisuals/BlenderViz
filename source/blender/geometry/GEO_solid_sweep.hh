/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup geo
 *
 * Adding swept volumes to a solid and cutting them from it (Extrude Manifold).
 */

#pragma once

#include "BLI_math_vector_types.hh"
#include "BLI_span.hh"
#include "BLI_vector.hh"

namespace blender::geometry {

/** A closed triangle mesh, with the caller's own number for each triangle. */
struct SolidTris {
  Vector<float3> positions;
  Vector<int3> tris;
  Vector<int> tri_ids;
};

/** False when Blender is built without the Manifold library. */
bool solid_sweep_is_supported();

/**
 * Add the volumes `add` to `solids` and cut `cut` from them. Where both an added and a cut volume
 * pass through the solid, it stays (one takes away what the other brings).
 *
 * Positions that do not change are returned exactly as they were given, and the triangles keep
 * the numbers of the input triangles they are a part of.
 *
 * \return false when it could not be calculated.
 */
bool solid_sweep(Span<SolidTris> solids,
                 Span<SolidTris> add,
                 Span<SolidTris> cut,
                 float tolerance,
                 SolidTris &r_result);

/** True when the two solids have some volume in common. */
bool solids_overlap(const SolidTris &a, const SolidTris &b, float tolerance);

}  // namespace blender::geometry
