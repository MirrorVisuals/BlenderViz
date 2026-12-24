/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup geo
 */

#include "GEO_solid_sweep.hh"

#ifdef WITH_MANIFOLD
#  include <exception>
#  include <vector>

#  include "BLI_array.hh"
#  include "BLI_index_range.hh"

#  include "manifold/manifold.h"
#endif

namespace blender::geometry {

#ifdef WITH_MANIFOLD

using manifold::Manifold;
using manifold::MeshGL;
using manifold::OpType;

static Manifold to_manifold(const SolidTris &solid)
{
  MeshGL mesh;
  mesh.numProp = 3;
  mesh.vertProperties.resize(size_t(solid.positions.size()) * 3);
  for (const int64_t i : solid.positions.index_range()) {
    for (const int axis : IndexRange(3)) {
      mesh.vertProperties[size_t(i) * 3 + axis] = solid.positions[i][axis];
    }
  }
  mesh.triVerts.resize(size_t(solid.tris.size()) * 3);
  mesh.faceID.resize(solid.tris.size());
  for (const int64_t i : solid.tris.index_range()) {
    for (const int corner : IndexRange(3)) {
      mesh.triVerts[size_t(i) * 3 + corner] = uint32_t(solid.tris[i][corner]);
    }
    mesh.faceID[i] = uint32_t(solid.tri_ids[i]);
  }
  return Manifold(mesh);
}

static bool to_manifolds(const Span<SolidTris> solids, std::vector<Manifold> &r_manifolds)
{
  for (const SolidTris &solid : solids) {
    r_manifolds.push_back(to_manifold(solid));
    if (r_manifolds.back().Status() != Manifold::Error::NoError) {
      return false;
    }
  }
  return true;
}

static void from_manifold(const Manifold &manifold, SolidTris &r_solid)
{
  const MeshGL mesh = manifold.GetMeshGL();
  const int verts_num = int(mesh.NumVert());
  r_solid.positions.resize(verts_num);
  for (const int i : IndexRange(verts_num)) {
    const size_t start = size_t(i) * mesh.numProp;
    r_solid.positions[i] = float3(mesh.vertProperties[start],
                                  mesh.vertProperties[start + 1],
                                  mesh.vertProperties[start + 2]);
  }
  /* Vertices that are one point of the surface. */
  Array<int> merged(verts_num);
  for (const int i : IndexRange(verts_num)) {
    merged[i] = i;
  }
  for (const size_t i : IndexRange(mesh.mergeFromVert.size())) {
    merged[mesh.mergeFromVert[i]] = int(mesh.mergeToVert[i]);
  }
  for (const int i : IndexRange(int(mesh.NumTri()))) {
    int3 tri;
    for (const int corner : IndexRange(3)) {
      const uint32_t v = mesh.triVerts[size_t(i) * 3 + corner];
      tri[corner] = v < uint32_t(verts_num) ? merged[v] : -1;
    }
    /* The library sometimes returns broken triangles, see #155657. */
    if (tri.x == -1 || tri.y == -1 || tri.z == -1 || tri.x == tri.y || tri.y == tri.z ||
        tri.z == tri.x)
    {
      continue;
    }
    r_solid.tris.append(tri);
    r_solid.tri_ids.append(int(mesh.faceID[i]));
  }
}

bool solid_sweep_is_supported()
{
  return true;
}

bool solid_sweep(const Span<SolidTris> solids,
                 const Span<SolidTris> add,
                 const Span<SolidTris> cut,
                 const float tolerance,
                 SolidTris &r_result)
{
  try {
    std::vector<Manifold> solids_m, add_m, cut_m;
    if (!to_manifolds(solids, solids_m) || !to_manifolds(add, add_m) || !to_manifolds(cut, cut_m))
    {
      return false;
    }
    std::vector<Manifold> all = solids_m;
    all.insert(all.end(), add_m.begin(), add_m.end());
    Manifold result = all.size() == 1 ? all[0] : Manifold::BatchBoolean(all, OpType::Add);
    if (!cut_m.empty()) {
      cut_m.insert(cut_m.begin(), result);
      result = Manifold::BatchBoolean(cut_m, OpType::Subtract);
      if (!add_m.empty()) {
        const Manifold both = Manifold::BatchBoolean(solids_m, OpType::Add) ^
                              Manifold::BatchBoolean(add_m, OpType::Add);
        if (both.Volume() > double(tolerance) * both.SurfaceArea()) {
          result = result + both;
        }
      }
    }
    if (result.Status() != Manifold::Error::NoError) {
      return false;
    }
    from_manifold(result, r_result);
    return true;
  }
  catch (const std::exception & /*ex*/) {
    return false;
  }
}

bool solids_overlap(const SolidTris &a, const SolidTris &b, const float tolerance)
{
  try {
    const Manifold both = to_manifold(a) ^ to_manifold(b);
    return both.Status() == Manifold::Error::NoError &&
           both.Volume() > double(tolerance) * both.SurfaceArea();
  }
  catch (const std::exception & /*ex*/) {
    return false;
  }
}

#else

bool solid_sweep_is_supported()
{
  return false;
}

bool solid_sweep(const Span<SolidTris> /*solids*/,
                 const Span<SolidTris> /*add*/,
                 const Span<SolidTris> /*cut*/,
                 const float /*tolerance*/,
                 SolidTris & /*r_result*/)
{
  return false;
}

bool solids_overlap(const SolidTris & /*a*/, const SolidTris & /*b*/, const float /*tolerance*/)
{
  return false;
}

#endif

}  // namespace blender::geometry
