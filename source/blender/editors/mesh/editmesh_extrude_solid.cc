/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup edmesh
 *
 * Extrude Manifold, solid version (as in other DCCs).
 *
 * On a closed part of the mesh the extrude is a solid operation:
 * - Pushing faces in removes the volume they sweep through: side walls that end up against
 *   existing faces disappear, and pushing through the mesh opens a hole.
 * - Pulling faces out adds the swept volume, merging with any closed part it runs into.
 * On an open part, or with Solid turned off, it is Blender's Extrude Manifold as before
 * (dissolve flat side edges, then merge and split where the moved geometry lands).
 *
 * #MESH_OT_extrude_manifold is a macro of three steps:
 * - #MESH_OT_extrude_manifold_region extrudes, without dissolving side edges for a solid.
 * - #TRANSFORM_OT_translate moves the result, interactively.
 * - #MESH_OT_extrude_manifold_resolve finishes. For a solid it puts the mesh back as it was,
 *   calculates the volume with the swept faces added and cut (#geometry::solid_sweep) and then
 *   replaces only the faces that changed. All other elements stay the same ones, with their data.
 *   Otherwise it merges and splits, as the move used to.
 *
 * Words used below:
 * - Shell: faces connected by edges. Closed when every edge has two faces.
 * - Solid: a closed shell with the shells of the empty spaces inside it (cavities).
 * - Caps: the faces that are extruded. Top: where they end up. Wall: a side of the sweep.
 */

#include <algorithm>
#include <array>
#include <cfloat>
#include <cmath>
#include <memory>
#include <optional>
#include <string>

#include "CLG_log.h"

#include "DNA_mesh_types.h"
#include "DNA_object_types.h"
#include "DNA_scene_types.h"

#include "BLI_array.hh"
#include "BLI_disjoint_set.hh"
#include "BLI_map.hh"
#include "BLI_math_geom_c.hh"
#include "BLI_math_matrix_c.hh"
#include "BLI_math_vector.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_ordered_edge.hh"
#include "BLI_set.hh"
#include "BLI_string.hh"
#include "BLI_time.hh"
#include "BLI_vector.hh"
#include "BLI_vector_set.hh"

#include "BKE_context.hh"
#include "BKE_customdata.hh"
#include "BKE_editmesh.hh"
#include "BKE_layer.hh"
#include "BKE_report.hh"

#include "RNA_access.hh"
#include "RNA_define.hh"

#include "WM_api.hh"
#include "WM_types.hh"

#include "ED_mesh.hh"
#include "ED_screen.hh"
#include "ED_transform.hh"

#include "mesh_intern.hh" /* own include */

#include "GEO_solid_sweep.hh"

namespace blender {

struct PendingSolid {
  bool dissolve_ortho_edges = true;
  /** Some selected faces are on an open part, which is not a solid. */
  bool some_open = false;
};

/**
 * Meshes whose extrude was started as a solid, between the first and the last step of the
 * macro. (The move between them is a translation, so where the faces started is found from the
 * mesh itself: nothing is stored on the elements.)
 */
static Map<const Mesh *, PendingSolid> &solid_pending()
{
  static Map<const Mesh *, PendingSolid> meshes;
  return meshes;
}

static CLG_LogRef LOG = {"mesh.extrude"};

/**
 * With debug logging of `mesh.extrude` (`--log "mesh.extrude" --log-level debug`), log how long
 * each stage takes.
 */
struct StageTimer {
  bool on = CLOG_CHECK(&LOG, CLG_LEVEL_DEBUG);
  double last = on ? BLI_time_now_seconds() : 0.0;
  std::string line;

  void mark(const char *stage)
  {
    if (!on) {
      return;
    }
    const double now = BLI_time_now_seconds();
    char buf[96];
    SNPRINTF(buf, "  %s %.1f", stage, (now - last) * 1000.0);
    line += buf;
    last = now;
  }
  void print(const char *title) const
  {
    if (on) {
      CLOG_DEBUG(&LOG, "Extrude Manifold %s (ms):%s", title, line.c_str());
    }
  }
};

/* -------------------------------------------------------------------- */
/** \name Shells
 * \{ */

static Vector<BMLoop *, 8> face_loops(BMFace *f, const bool reverse = false)
{
  Vector<BMLoop *, 8> loops;
  BMLoop *l_iter, *l_first;
  l_iter = l_first = BM_FACE_FIRST_LOOP(f);
  do {
    loops.append(l_iter);
  } while ((l_iter = reverse ? l_iter->prev : l_iter->next) != l_first);
  return loops;
}

struct Box3 {
  float3 min = float3(FLT_MAX);
  float3 max = float3(-FLT_MAX);

  void add(const float3 &co)
  {
    math::min_max(co, min, max);
  }
  void pad(const float distance)
  {
    min -= float3(distance);
    max += float3(distance);
  }
  bool overlaps(const Box3 &other) const
  {
    for (const int axis : IndexRange(3)) {
      if (min[axis] > other.max[axis] || max[axis] < other.min[axis]) {
        return false;
      }
    }
    return true;
  }
};

struct Shell {
  Vector<BMFace *> faces;
  /** Every edge has two faces, and the faces can all be made to point to the same side. */
  bool closed = true;
  /** No edge is on a border. Unlike `closed`, true for the plain extrude of faces that only touch
   * at a corner, where four side walls meet in one edge. */
  bool no_border = true;
};

/** Finds shells, each once. Uses face indices: don't change the faces while in use. */
struct ShellFinder {
  Vector<Shell> shells;
  /** Shell of each face, -1 when not known yet. */
  Array<int> shell_of_face;
  /** The face has to be turned around for its shell to point to one side (the outside). */
  Array<bool> flip;

  ShellFinder(BMesh *bm) : shell_of_face(bm->totface, -1), flip(bm->totface, false)
  {
    BM_mesh_elem_index_ensure(bm, BM_VERT | BM_FACE);
  }

  int find(BMFace *f_start)
  {
    if (const int known = shell_of_face[BM_elem_index_get(f_start)]; known != -1) {
      return known;
    }
    const int index = int(shells.size());
    Shell shell;
    shell.faces.append(f_start);
    shell_of_face[BM_elem_index_get(f_start)] = index;
    int flipped = 0;
    for (int i = 0; i < shell.faces.size(); i++) {
      BMFace *f = shell.faces[i];
      const bool f_flip = flip[BM_elem_index_get(f)];
      BMLoop *l_iter, *l_first;
      l_iter = l_first = BM_FACE_FIRST_LOOP(f);
      do {
        BMLoop *l_other = l_iter->radial_next;
        if (l_other == l_iter || l_other->radial_next != l_iter || l_other->f == f) {
          shell.closed = false;
        }
        BMLoop *l_radial = l_other;
        int radial_num = 1;
        while (l_radial != l_iter) {
          radial_num++;
          const int other = BM_elem_index_get(l_radial->f);
          const bool other_flip = f_flip != (l_radial->v == l_iter->v);
          if (shell_of_face[other] == -1) {
            shell_of_face[other] = index;
            flip[other] = other_flip;
            flipped += other_flip;
            shell.faces.append(l_radial->f);
          }
          else if (flip[other] != other_flip) {
            shell.closed = false;
          }
          l_radial = l_radial->radial_next;
        }
        shell.no_border &= radial_num % 2 == 0;
      } while ((l_iter = l_iter->next) != l_first);
    }
    if (flipped * 2 > shell.faces.size()) {
      this->flip_shell(shell);
    }
    shells.append(std::move(shell));
    return index;
  }

  void flip_shell(const Shell &shell)
  {
    for (BMFace *f : shell.faces) {
      bool &value = flip[BM_elem_index_get(f)];
      value = !value;
    }
  }
};

/** The edges of the faces, each once. */
static VectorSet<BMEdge *> edges_of_faces(const Span<BMFace *> faces)
{
  VectorSet<BMEdge *> edges;
  edges.reserve(faces.size() * 2);
  for (BMFace *f : faces) {
    BMLoop *l_iter, *l_first;
    l_iter = l_first = BM_FACE_FIRST_LOOP(f);
    do {
      edges.add(l_iter->e);
    } while ((l_iter = l_iter->next) != l_first);
  }
  return edges;
}

static Vector<BMFace *> selected_faces(BMesh *bm)
{
  Vector<BMFace *> faces;
  BMIter iter;
  BMFace *f;
  BM_ITER_MESH (f, &iter, bm, BM_FACES_OF_MESH) {
    if (BM_elem_flag_test(f, BM_ELEM_SELECT) && !BM_elem_flag_test(f, BM_ELEM_HIDDEN)) {
      faces.append(f);
    }
  }
  return faces;
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name First step: extrude
 * \{ */

/** What the solid extrude does with each selected face. */
struct SelectionParts {
  /** On a closed shell. */
  Vector<BMFace *> solid;
  /** On a closed shell that is selected as a whole: it is simply moved. */
  Vector<BMFace *> whole;
  /** Something else is selected as well: extruded as Blender does. */
  bool other = false;
};

static SelectionParts split_selection(BMesh *bm)
{
  SelectionParts parts;
  const Vector<BMFace *> faces = selected_faces(bm);
  ShellFinder finder(bm);
  Map<int, int> selected_num;
  for (BMFace *f : faces) {
    selected_num.lookup_or_add(finder.find(f), 0)++;
  }
  Set<int> solid_shells;
  int edges_in_solids = 0;
  for (const auto item : selected_num.items()) {
    const Shell &shell = finder.shells[item.key];
    if (!shell.closed) {
      continue;
    }
    /* Edges selected on their own are extruded into loose walls: that is not a solid. */
    int selected_edges = 0;
    bool loose_edge = false;
    for (BMEdge *e : edges_of_faces(shell.faces)) {
      if (BM_elem_flag_test(e, BM_ELEM_SELECT)) {
        selected_edges++;
        loose_edge |= !BM_edge_is_any_face_flag_test(e, BM_ELEM_SELECT);
      }
    }
    if (!loose_edge) {
      solid_shells.add(item.key);
      edges_in_solids += selected_edges;
    }
  }
  for (BMFace *f : faces) {
    const int shell = finder.find(f);
    if (!solid_shells.contains(shell)) {
      parts.other = true;
    }
    else if (selected_num.lookup(shell) == finder.shells[shell].faces.size()) {
      parts.whole.append(f);
    }
    else {
      parts.solid.append(f);
    }
  }
  parts.other |= bm->totedgesel > edges_in_solids;
  return parts;
}

static void select_only(BMesh *bm, const Span<BMFace *> faces)
{
  BM_mesh_elem_hflag_disable_all(bm, BM_VERT | BM_EDGE | BM_FACE, BM_ELEM_SELECT, false);
  for (BMFace *f : faces) {
    BM_face_select_set(bm, f, true);
  }
}

static wmOperatorStatus edbm_extrude_manifold_region_exec(bContext *C, wmOperator *op)
{
  const bool use_solid = RNA_boolean_get(op->ptr, "use_solid") &&
                         geometry::solid_sweep_is_supported();
  const bool use_normal_flip = RNA_boolean_get(op->ptr, "use_normal_flip");
  const bool use_dissolve_ortho_edges = RNA_boolean_get(op->ptr, "use_dissolve_ortho_edges");

  const Main *bmain = CTX_data_main(C);
  const Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Vector<Object *> objects = BKE_view_layer_array_from_objects_in_edit_mode_unique_data(
      *bmain, scene, view_layer, CTX_wm_view3d(C));

  for (Object *obedit : objects) {
    BMEditMesh *em = BKE_editmesh_from_object(obedit);
    BMesh *bm = em->bm;
    const Mesh *mesh = id_cast<const Mesh *>(obedit->data);
    solid_pending().remove(mesh);
    if (bm->totvertsel == 0) {
      continue;
    }

    StageTimer timer;
    SelectionParts parts;
    if (use_solid && bm->totfacesel > 0) {
      parts = split_selection(bm);
    }
    timer.mark("closed check");
    const bool solid = !parts.solid.is_empty() || !parts.whole.is_empty();

    if (!solid) {
      if (!edbm_extrude_mesh_ex(obedit, em, op, use_normal_flip, use_dissolve_ortho_edges)) {
        continue;
      }
    }
    else {
      solid_pending().add(mesh, {use_dissolve_ortho_edges, parts.other});
      Vector<BMVert *> other_verts;
      Vector<BMEdge *> other_edges;
      Vector<BMFace *> other_faces;
      if (parts.other) {
        for (const Span<BMFace *> faces : {parts.solid.as_span(), parts.whole.as_span()}) {
          for (BMFace *f : faces) {
            BM_face_select_set(bm, f, false);
          }
        }
        EDBM_selectmode_flush(bm, em->selectmode);
        if (bm->totvertsel != 0) {
          edbm_extrude_mesh_ex(obedit, em, op, use_normal_flip, use_dissolve_ortho_edges);
        }
        BMIter iter;
        BMVert *v;
        BMEdge *e;
        BMFace *f;
        BM_ITER_MESH (v, &iter, bm, BM_VERTS_OF_MESH) {
          if (BM_elem_flag_test(v, BM_ELEM_SELECT)) {
            other_verts.append(v);
          }
        }
        BM_ITER_MESH (e, &iter, bm, BM_EDGES_OF_MESH) {
          if (BM_elem_flag_test(e, BM_ELEM_SELECT)) {
            other_edges.append(e);
          }
        }
        BM_ITER_MESH (f, &iter, bm, BM_FACES_OF_MESH) {
          if (BM_elem_flag_test(f, BM_ELEM_SELECT)) {
            other_faces.append(f);
          }
        }
      }
      if (!parts.solid.is_empty()) {
        if (parts.other || !parts.whole.is_empty()) {
          select_only(bm, parts.solid);
        }
        /* The solid is rebuilt from the plain extrude, so side edges must not be dissolved. */
        edbm_extrude_mesh_ex(obedit, em, op, use_normal_flip, false);
      }
      else {
        select_only(bm, {});
      }
      for (BMFace *f : parts.whole) {
        BM_face_select_set(bm, f, true);
      }
      for (BMFace *f : other_faces) {
        BM_face_select_set(bm, f, true);
      }
      for (BMEdge *e : other_edges) {
        BM_edge_select_set(bm, e, true);
      }
      for (BMVert *v : other_verts) {
        BM_vert_select_set(bm, v, true);
      }
    }
    timer.mark("extrude");

    EDBMUpdate_Params params{};
    params.calc_looptris = true;
    params.calc_normals = true;
    params.is_destructive = true;
    EDBM_update(id_cast<Mesh *>(obedit->data), &params);
    timer.mark("update");
    timer.print("extrude step");
  }
  return OPERATOR_FINISHED;
}

void MESH_OT_extrude_manifold_region(wmOperatorType *ot)
{
  ot->name = "Extrude Manifold Region";
  ot->idname = "MESH_OT_extrude_manifold_region";
  ot->description = "Extrude region of faces (first step of Extrude Manifold)";

  ot->exec = edbm_extrude_manifold_region_exec;
  ot->poll = ED_operator_editmesh;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_INTERNAL;

  RNA_def_boolean(ot->srna,
                  "use_solid",
                  true,
                  "Solid",
                  "On a closed mesh, pushing faces in cuts away the volume they pass through "
                  "(opening a hole when they go through) and pulling them out adds it, as in "
                  "other DCCs. Open meshes extrude as before");
  RNA_def_boolean(ot->srna, "use_normal_flip", false, "Flip Normals", "");
  RNA_def_boolean(ot->srna,
                  "use_dissolve_ortho_edges",
                  true,
                  "Dissolve Orthogonal Edges",
                  "Dissolve side edges that end up flat with the faces around them");
  ed::transform::properties_register(ot, P_NO_DEFAULTS | P_MIRROR_DUMMY);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Swept volumes
 * \{ */

/** Where a face of the result comes from. */
struct FaceSource {
  enum Type : int8_t {
    /** A face of the mesh. */
    Original,
    /** A cap at its new place. */
    Top,
    /** A side of the sweep, from the edge between `l_a` and `l_b` of a cap. */
    Wall,
  };
  Type type;
  /** The points on the outside are in the opposite order of the face (inside-out meshes). */
  bool flip;
  BMFace *f;
  BMLoop *l_a = nullptr;
  BMLoop *l_b = nullptr;
};

/** A cap, or a triangle of a cap that is not flat. Loops and triangles in outward order. */
struct CapPiece {
  BMFace *f;
  bool flip;
  Vector<BMLoop *, 4> loops;
  Vector<int3, 2> tris;
  /** 1: moves outward, -1: inward, 0: within its own plane. */
  int side = 0;
};

struct SweepInput {
  const ShellFinder &finder;
  /** New place of every vertex of the caps. */
  const Map<BMVert *, float3> &top;
  float3 direction;
};

static Vector<int3, 2> face_tris(BMFace *f, const Span<BMLoop *> loops)
{
  /* Triangles as indices into `loops`. The same loops always give the same triangles, so a cap
   * and the start of its sweep match exactly. */
  const int len = f->len;
  Array<BMLoop *, 16> tess_loops(len);
  Array<std::array<uint, 3>, 16> index(len - 2);
  BM_face_calc_tessellation(
      f, false, tess_loops.data(), reinterpret_cast<uint(*)[3]>(index.data()));
  Vector<int3, 2> tris;
  const bool reverse = len > 2 && loops[1] == loops[0]->prev && loops[1] != loops[0]->next;
  for (const std::array<uint, 3> &tri : index) {
    int3 result;
    for (const int i : IndexRange(3)) {
      result[i] = int(loops.first_index(tess_loops[tri[i]]));
    }
    if (reverse) {
      std::swap(result.x, result.z);
    }
    tris.append(result);
  }
  return tris;
}

static int side_of_tri(const float3 &a, const float3 &b, const float3 &c, const float3 &direction)
{
  const float3 cross = math::cross(b - a, c - a);
  const float length = math::length(cross);
  const float along = math::dot(cross, direction);
  if (length <= 0.0f || math::abs(along) < length * 2e-5f) {
    return 0;
  }
  return along > 0.0f ? 1 : -1;
}

static void cap_to_pieces(BMFace *f, const SweepInput &input, Vector<CapPiece> &r_pieces)
{
  CapPiece piece;
  piece.f = f;
  piece.flip = input.finder.flip[BM_elem_index_get(f)];
  piece.loops.extend(face_loops(f, piece.flip));
  piece.tris = face_tris(f, piece.loops);
  Vector<int, 2> sides;
  for (const int3 &tri : piece.tris) {
    sides.append(side_of_tri(float3(piece.loops[tri.x]->v->co),
                             float3(piece.loops[tri.y]->v->co),
                             float3(piece.loops[tri.z]->v->co),
                             input.direction));
  }
  if (sides.contains(1) && sides.contains(-1)) {
    /* A bent face seen from the side: a part of it moves in, another part out. */
    for (const int i : piece.tris.index_range()) {
      CapPiece part;
      part.f = f;
      part.flip = piece.flip;
      for (const int corner : IndexRange(3)) {
        part.loops.append(piece.loops[piece.tris[i][corner]]);
      }
      part.tris.append(int3(0, 1, 2));
      part.side = sides[i];
      r_pieces.append(std::move(part));
    }
    return;
  }
  piece.side = sides.contains(1) ? 1 : (sides.contains(-1) ? -1 : 0);
  r_pieces.append(std::move(piece));
}

/**
 * The volumes swept by the pieces that move to one side, one for each connected region (regions
 * that touch at a vertex are separate).
 */
static Vector<geometry::SolidTris> build_sweeps(const Span<CapPiece> pieces,
                                                const int side,
                                                const SweepInput &input,
                                                Vector<FaceSource> &sources)
{
  Vector<int> used;
  Vector<int> corner_start;
  int corners_num = 0;
  for (const int i : pieces.index_range()) {
    if (pieces[i].side == side) {
      used.append(i);
      corner_start.append(corners_num);
      corners_num += int(pieces[i].loops.size());
    }
  }
  if (used.is_empty()) {
    return {};
  }
  /* Join corners across the edges inside a region. An edge with one piece is on its border. */
  struct EdgeUse {
    int corner_a[2] = {-1, -1};
    int corner_b[2] = {-1, -1};
    int piece[2] = {-1, -1};
    int num = 0;
  };
  Map<OrderedEdge, EdgeUse> edge_uses;
  DisjointSet<int> same_vert(corners_num);
  DisjointSet<int> same_region(used.size());
  for (const int i : used.index_range()) {
    const CapPiece &piece = pieces[used[i]];
    const int len = int(piece.loops.size());
    for (const int a : IndexRange(len)) {
      const int b = (a + 1) % len;
      EdgeUse &use = edge_uses.lookup_or_add_default(
          OrderedEdge(BM_elem_index_get(piece.loops[a]->v), BM_elem_index_get(piece.loops[b]->v)));
      if (use.num < 2) {
        use.corner_a[use.num] = corner_start[i] + a;
        use.corner_b[use.num] = corner_start[i] + b;
        use.piece[use.num] = i;
      }
      use.num++;
    }
  }
  for (const EdgeUse &use : edge_uses.values()) {
    if (use.num == 2) {
      same_vert.join(use.corner_a[0], use.corner_b[1]);
      same_vert.join(use.corner_b[0], use.corner_a[1]);
      same_region.join(use.piece[0], use.piece[1]);
    }
  }

  Vector<geometry::SolidTris> sweeps;
  Map<int, int> sweep_of_region;
  Array<int> vert_of_corner(corners_num, -1);
  auto add_tri = [](geometry::SolidTris &sweep, const int3 &tri, const int source) {
    sweep.tris.append(tri);
    sweep.tri_ids.append(source);
  };
  for (const int i : used.index_range()) {
    const CapPiece &piece = pieces[used[i]];
    const int sweep_index = sweep_of_region.lookup_or_add_cb(same_region.find_root(i), [&]() {
      sweeps.append({});
      return int(sweeps.size() - 1);
    });
    geometry::SolidTris &sweep = sweeps[sweep_index];
    /* Every corner has a vertex where the cap is, followed by the one where it goes. */
    auto vert = [&](const int corner) {
      const int root = same_vert.find_root(corner_start[i] + corner);
      if (vert_of_corner[root] == -1) {
        vert_of_corner[root] = int(sweep.positions.size());
        BMVert *v = piece.loops[corner]->v;
        sweep.positions.append(float3(v->co));
        sweep.positions.append(input.top.lookup(v));
      }
      return vert_of_corner[root];
    };
    const int source_top = int(sources.size());
    sources.append({FaceSource::Top, piece.flip, piece.f});
    /* The start of the sweep lies on the cap, and disappears with it. */
    const int source_start = int(sources.size());
    sources.append({FaceSource::Original, piece.flip, piece.f});
    for (const int3 &tri : piece.tris) {
      int3 low(vert(tri.x), vert(tri.y), vert(tri.z));
      int3 high = low + int3(1);
      std::swap(side > 0 ? low.x : high.x, side > 0 ? low.z : high.z);
      add_tri(sweep, low, source_start);
      add_tri(sweep, high, source_top);
    }
    const int len = int(piece.loops.size());
    for (const int a : IndexRange(len)) {
      const int b = (a + 1) % len;
      const EdgeUse &use = edge_uses.lookup(
          OrderedEdge(BM_elem_index_get(piece.loops[a]->v), BM_elem_index_get(piece.loops[b]->v)));
      if (use.num == 2) {
        continue;
      }
      const int source = int(sources.size());
      sources.append({FaceSource::Wall, piece.flip, piece.f, piece.loops[a], piece.loops[b]});
      const int va = vert(a), vb = vert(b);
      if (side > 0) {
        add_tri(sweep, int3(va, vb, vb + 1), source);
        add_tri(sweep, int3(va, vb + 1, va + 1), source);
      }
      else {
        add_tri(sweep, int3(va, vb + 1, vb), source);
        add_tri(sweep, int3(va, va + 1, vb + 1), source);
      }
    }
  }
  return sweeps;
}

/** The triangles of shells, pointing outward. */
static geometry::SolidTris shells_to_tris(const ShellFinder &finder,
                                          const Span<int> shells,
                                          Vector<FaceSource> *sources)
{
  geometry::SolidTris solid;
  Map<BMVert *, int> verts;
  for (const int shell : shells) {
    verts.reserve(verts.size() + finder.shells[shell].faces.size());
    for (BMFace *f : finder.shells[shell].faces) {
      const bool flip = finder.flip[BM_elem_index_get(f)];
      const Vector<BMLoop *, 8> loops = face_loops(f, flip);
      Array<int, 16> index(loops.size());
      for (const int i : loops.index_range()) {
        index[i] = verts.lookup_or_add_cb(loops[i]->v, [&]() {
          solid.positions.append(float3(loops[i]->v->co));
          return int(solid.positions.size() - 1);
        });
      }
      int source = 0;
      if (sources) {
        source = int(sources->size());
        sources->append({FaceSource::Original, flip, f});
      }
      for (const int3 &tri : face_tris(f, loops)) {
        solid.tris.append(int3(index[tri.x], index[tri.y], index[tri.z]));
        solid.tri_ids.append(source);
      }
    }
  }
  return solid;
}

static double solid_volume(const geometry::SolidTris &solid)
{
  if (solid.positions.is_empty()) {
    return 0.0;
  }
  const double3 origin(solid.positions[0]);
  double volume = 0.0;
  for (const int3 &tri : solid.tris) {
    const double3 a = double3(solid.positions[tri.x]) - origin;
    const double3 b = double3(solid.positions[tri.y]) - origin;
    const double3 c = double3(solid.positions[tri.z]) - origin;
    volume += math::dot(a, math::cross(b, c));
  }
  return volume / 6.0;
}

/** How many times the solid goes round the point: 1 inside, 0 outside. */
static double winding_number(const geometry::SolidTris &solid, const float3 &point)
{
  double angle = 0.0;
  for (const int3 &tri : solid.tris) {
    const double3 a = double3(solid.positions[tri.x]) - double3(point);
    const double3 b = double3(solid.positions[tri.y]) - double3(point);
    const double3 c = double3(solid.positions[tri.z]) - double3(point);
    const double la = math::length(a), lb = math::length(b), lc = math::length(c);
    angle += 2.0 * std::atan2(math::dot(a, math::cross(b, c)),
                              la * lb * lc + math::dot(a, b) * lc + math::dot(b, c) * la +
                                  math::dot(c, a) * lb);
  }
  return angle / (4.0 * M_PI);
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Polygons of the result
 * \{ */

struct PolyCorner {
  int vert;
  /** The corner data comes from here (joined faces keep the data of each part). */
  int source;
};

struct Poly {
  Vector<PolyCorner, 4> corners;
  int source;

  bool is_removed() const
  {
    return corners.is_empty();
  }
};

/** A vertex of the mesh, or its new place at the end of the sweep. */
struct VertSource {
  BMVert *v = nullptr;
  bool is_top = false;

  bool is_original() const
  {
    return v != nullptr && !is_top;
  }
};

/** The faces of the result as polygons, before they are put into the mesh. */
struct PolySoup {
  Vector<float3> positions;
  Vector<VertSource> vert_sources;
  Vector<Poly> polys;
  const Vector<FaceSource> &sources;
  const Map<BMVert *, float3> &top;
  float tolerance;
  /** Polygon on the left side of each directed edge. */
  Map<int2, int> edge_poly;

  void build_edge_map()
  {
    edge_poly.clear();
    edge_poly.reserve(polys.size() * 4);
    for (const int i : polys.index_range()) {
      this->map_edges(i);
    }
  }
  void map_edges(const int poly)
  {
    const Span<PolyCorner> corners = polys[poly].corners;
    for (const int i : corners.index_range()) {
      edge_poly.add_overwrite(int2(corners[i].vert, corners[(i + 1) % corners.size()].vert), poly);
    }
  }
  void unmap_edges(const int poly)
  {
    const Span<PolyCorner> corners = polys[poly].corners;
    for (const int i : corners.index_range()) {
      const int2 edge(corners[i].vert, corners[(i + 1) % corners.size()].vert);
      if (edge_poly.lookup_default(edge, -1) == poly) {
        edge_poly.remove(edge);
      }
    }
  }

  void from_tris(const geometry::SolidTris &solid);
  void find_vert_sources();
  bool is_thin(const Poly &poly) const;
  bool is_flat(const Poly &poly, float3 &r_start, float3 &r_axis) const;
  void remove_noise();
  void remove_repeated();
  void remove_back_to_back();
  void restore_verts(const Span<BMVert *> verts);
  bool join(int poly_a, int poly_b);
  void join_parts();
  void join_flat_walls();
  void dissolve_straight_verts(const Set<BMVert *> &border);
  float3 normal(const Poly &poly) const;
};

float3 PolySoup::normal(const Poly &poly) const
{
  float3 sum(0.0f);
  const float3 origin = positions[poly.corners[0].vert];
  for (const int i : IndexRange(1, poly.corners.size() - 1)) {
    sum += math::cross(positions[poly.corners[i].vert] - origin,
                       positions[poly.corners[(i + 1) % poly.corners.size()].vert] - origin);
  }
  return math::normalize(sum);
}

/**
 * Rarely, a solid stays separate from the one it lies against: then both have a triangle in the
 * same place, facing opposite ways. Take those away and join the solids there.
 */
static void join_touching_tris(geometry::SolidTris &solid)
{
  Map<float3, int> vert_by_position;
  vert_by_position.reserve(solid.positions.size());
  Array<int> same_vert(solid.positions.size());
  for (const int i : solid.positions.index_range()) {
    same_vert[i] = vert_by_position.lookup_or_add(solid.positions[i], i);
  }
  if (vert_by_position.size() == solid.positions.size()) {
    return;
  }
  /* Triangles with the lowest vertex first. */
  auto key_of = [&](const int3 &tri) {
    const int3 key(same_vert[tri.x], same_vert[tri.y], same_vert[tri.z]);
    if (key.x < key.y && key.x < key.z) {
      return key;
    }
    return key.y < key.z ? int3(key.y, key.z, key.x) : int3(key.z, key.x, key.y);
  };
  Map<int3, Vector<int, 1>> tris_by_verts;
  Array<bool> remove(solid.tris.size(), false);
  bool any_removed = false;
  for (const int i : solid.tris.index_range()) {
    const int3 key = key_of(solid.tris[i]);
    if (key.x == key.y || key.y == key.z || key.z == key.x) {
      /* Only a line once the vertices are joined. */
      remove[i] = true;
      continue;
    }
    Vector<int, 1> *others = tris_by_verts.lookup_ptr(int3(key.x, key.z, key.y));
    if (others && !others->is_empty()) {
      remove[others->pop_last()] = true;
      remove[i] = true;
      any_removed = true;
      continue;
    }
    tris_by_verts.lookup_or_add_default(key).append(i);
  }
  if (!any_removed) {
    return;
  }
  Vector<int3> tris;
  Vector<int> tri_ids;
  for (const int i : solid.tris.index_range()) {
    if (!remove[i]) {
      const int3 &tri = solid.tris[i];
      tris.append(int3(same_vert[tri.x], same_vert[tri.y], same_vert[tri.z]));
      tri_ids.append(solid.tri_ids[i]);
    }
  }
  solid.tris = std::move(tris);
  solid.tri_ids = std::move(tri_ids);
}

/**
 * Where two parts of the volume only touch along an edge, that edge has four faces. Give each
 * part its own vertices there, so every edge has two.
 */
static void split_touching_edges(geometry::SolidTris &solid)
{
  /* Corners of triangles by directed edge: corner `i` is the start of the edge. */
  Map<int2, Vector<int, 1>> edge_corners;
  edge_corners.reserve(solid.tris.size() * 3);
  VectorSet<OrderedEdge> touching;
  for (const int t : solid.tris.index_range()) {
    for (const int i : IndexRange(3)) {
      const int2 edge(solid.tris[t][i], solid.tris[t][(i + 1) % 3]);
      Vector<int, 1> &corners = edge_corners.lookup_or_add_default(edge);
      corners.append(t * 3 + i);
      if (corners.size() > 1) {
        touching.add(OrderedEdge(edge.x, edge.y));
      }
    }
  }
  if (touching.is_empty()) {
    return;
  }
  auto next = [](const int corner) { return corner % 3 == 2 ? corner - 2 : corner + 1; };
  auto vert_of = [&](const int corner) { return solid.tris[corner / 3][corner % 3]; };
  /* Corners that stay one vertex: joined through the pairs of triangles at each edge. */
  DisjointSet<int> same_vert(solid.tris.size() * 3);
  auto join_pair = [&](const int corner, const int corner_reverse) {
    same_vert.join(corner, next(corner_reverse));
    same_vert.join(next(corner), corner_reverse);
  };
  Set<int> verts;
  for (const OrderedEdge &edge : touching) {
    verts.add(edge.v_low);
    verts.add(edge.v_high);
  }
  for (const auto item : edge_corners.items()) {
    const int2 edge = item.key;
    if (edge.x > edge.y || !(verts.contains(edge.x) || verts.contains(edge.y))) {
      continue;
    }
    const Vector<int, 1> *reverse = edge_corners.lookup_ptr(int2(edge.y, edge.x));
    if (reverse == nullptr) {
      continue;
    }
    if (item.value.size() == 1 && reverse->size() == 1) {
      join_pair(item.value[0], (*reverse)[0]);
      continue;
    }
    /* Pair the triangles that have the volume between them: going round the edge, the volume is
     * behind a triangle with the edge in this direction, and before one with it reversed. */
    const float3 origin = solid.positions[edge.x];
    const float3 axis = math::normalize(solid.positions[edge.y] - origin);
    float3 side_x, side_y;
    ortho_basis_v3v3_v3(side_x, side_y, axis);
    auto angle_of = [&](const int corner) {
      const float3 d = solid.positions[vert_of(next(next(corner)))] - origin;
      return std::atan2(math::dot(d, math::cross(axis, side_x)), math::dot(d, side_x));
    };
    Vector<int, 4> left(reverse->as_span());
    for (const int corner : item.value) {
      const float angle = angle_of(corner);
      int best = -1;
      float best_turn = FLT_MAX;
      for (const int i : left.index_range()) {
        float turn = angle - angle_of(left[i]);
        if (turn <= 0.0f) {
          turn += float(2.0 * M_PI);
        }
        if (turn < best_turn) {
          best_turn = turn;
          best = i;
        }
      }
      if (best != -1) {
        join_pair(corner, left[best]);
        left.remove_and_reorder(best);
      }
    }
  }
  Map<int, int> vert_of_group;
  Set<int> used;
  for (const int t : solid.tris.index_range()) {
    for (const int i : IndexRange(3)) {
      const int v = solid.tris[t][i];
      if (!verts.contains(v)) {
        continue;
      }
      solid.tris[t][i] = vert_of_group.lookup_or_add_cb(same_vert.find_root(t * 3 + i), [&]() {
        if (used.add(v)) {
          return v;
        }
        solid.positions.append(float3(solid.positions[v]));
        return int(solid.positions.size() - 1);
      });
    }
  }
}

/** One polygon for each connected area with the same source, when it has no holes. */
void PolySoup::from_tris(const geometry::SolidTris &solid)
{
  positions = solid.positions;
  vert_sources.resize(positions.size());
  Array<int> tris_num(sources.size() + 1, 0);
  for (const int id : solid.tri_ids) {
    tris_num[id + 1]++;
  }
  for (const int i : sources.index_range()) {
    tris_num[i + 1] += tris_num[i];
  }
  Array<int> order(solid.tris.size());
  {
    Array<int> next = tris_num;
    for (const int i : solid.tris.index_range()) {
      order[next[solid.tri_ids[i]]++] = i;
    }
  }
  Map<int2, int> edge_tri;
  Vector<int> stack;
  for (const int source : sources.index_range()) {
    const Span<int> group = order.as_span().slice(
        IndexRange::from_begin_end(tris_num[source], tris_num[source + 1]));
    if (group.is_empty()) {
      continue;
    }
    edge_tri.clear();
    for (const int i : group.index_range()) {
      const int3 &tri = solid.tris[group[i]];
      for (const int corner : IndexRange(3)) {
        edge_tri.add(int2(tri[corner], tri[(corner + 1) % 3]), i);
      }
    }
    Array<bool, 16> done(group.size(), false);
    for (const int first : group.index_range()) {
      if (done[first]) {
        continue;
      }
      Vector<int, 16> area;
      Map<int, int> next_vert;
      bool simple = true;
      int border_num = 0;
      int start = -1;
      stack.append(first);
      done[first] = true;
      while (!stack.is_empty()) {
        const int i = stack.pop_last();
        area.append(i);
        const int3 &tri = solid.tris[group[i]];
        for (const int corner : IndexRange(3)) {
          const int a = tri[corner], b = tri[(corner + 1) % 3];
          const int other = edge_tri.lookup_default(int2(b, a), -1);
          if (other == -1) {
            simple &= next_vert.add(a, b);
            border_num++;
            start = a;
          }
          else if (!done[other]) {
            done[other] = true;
            stack.append(other);
          }
        }
      }
      if (simple && start != -1) {
        Poly poly;
        poly.source = source;
        int v = start;
        do {
          poly.corners.append({v, source});
          v = next_vert.lookup_default(v, start);
        } while (v != start && poly.corners.size() <= border_num);
        if (poly.corners.size() == border_num) {
          polys.append(std::move(poly));
          continue;
        }
      }
      for (const int i : area) {
        const int3 &tri = solid.tris[group[i]];
        Poly poly;
        poly.source = source;
        for (const int corner : IndexRange(3)) {
          poly.corners.append({tri[corner], source});
        }
        polys.append(std::move(poly));
      }
    }
  }
}

/** Positions of the input come back exactly, so vertices are recognized by their position. */
void PolySoup::find_vert_sources()
{
  for (const Poly &poly : polys) {
    const FaceSource &source = sources[poly.source];
    for (const PolyCorner &corner : poly.corners) {
      VertSource &vert = vert_sources[corner.vert];
      if (vert.is_original()) {
        continue;
      }
      const float3 &co = positions[corner.vert];
      BMLoop *l_iter, *l_first;
      l_iter = l_first = BM_FACE_FIRST_LOOP(source.f);
      do {
        if (source.type == FaceSource::Wall && !ELEM(l_iter, source.l_a, source.l_b)) {
          continue;
        }
        if (source.type != FaceSource::Top && co == float3(l_iter->v->co)) {
          vert = {l_iter->v, false};
          break;
        }
        if (source.type != FaceSource::Original && co == top.lookup(l_iter->v)) {
          vert = {l_iter->v, true};
          break;
        }
      } while ((l_iter = l_iter->next) != l_first);
    }
  }
}

/** Clean loops that touch themselves, and faces that only have another one on their back. */
void PolySoup::remove_repeated()
{
  for (int i = 0; i < polys.size(); i++) {
    /* Same vertex twice in a row, and spikes (there and back again). */
    Vector<PolyCorner, 4> &corners = polys[i].corners;
    bool again = true;
    while (again && !corners.is_empty()) {
      again = false;
      for (int c = 0; c < corners.size(); c++) {
        const int size = int(corners.size());
        const int next = (c + 1) % size;
        if (corners[c].vert == corners[next].vert) {
          corners.remove(next);
          again = true;
          break;
        }
        if (size > 2 && corners[c].vert == corners[(c + 2) % size].vert) {
          corners.remove(next);
          again = true;
          break;
        }
      }
      if (corners.size() < 3) {
        corners.clear();
      }
    }
    /* A vertex that comes back later: two polygons. */
    for (int a = 0; a < corners.size(); a++) {
      int b = -1;
      for (int c = a + 1; c < corners.size(); c++) {
        if (corners[c].vert == corners[a].vert) {
          b = c;
          break;
        }
      }
      if (b != -1) {
        Poly part;
        part.source = polys[i].source;
        for (const int c : IndexRange(a, b - a)) {
          part.corners.append(corners[c]);
        }
        for (int c = b - 1; c >= a; c--) {
          corners.remove(c);
        }
        polys.append(std::move(part));
        /* (The new polygon can have moved the array.) */
        i--;
        break;
      }
    }
  }
  this->remove_back_to_back();
}

/** Two faces back to back enclose nothing. */
void PolySoup::remove_back_to_back()
{
  /* By the lowest vertex, the one after it and the size. More than one polygon can have the same
   * edge, where parts touch. */
  auto lowest_corner = [](const Span<PolyCorner> corners) {
    int lowest = 0;
    for (const int c : corners.index_range()) {
      if (corners[c].vert < corners[lowest].vert) {
        lowest = c;
      }
    }
    return lowest;
  };
  Map<int3, Vector<int, 1>> polys_by_start;
  for (const int i : polys.index_range()) {
    const Span<PolyCorner> corners = polys[i].corners;
    if (corners.is_empty()) {
      continue;
    }
    const int size = corners.size();
    const int start = lowest_corner(corners);
    const int vert = corners[start].vert;

    /* A polygon with the same vertices the other way around. */
    Vector<int, 1> *others = polys_by_start.lookup_ptr(
        int3(vert, corners[(start + size - 1) % size].vert, size));
    bool found = false;
    if (others) {
      for (const int k : others->index_range()) {
        const Span<PolyCorner> other = polys[(*others)[k]].corners;
        const int other_start = lowest_corner(other);
        bool same = true;
        for (const int c : corners.index_range()) {
          same &= corners[(start + size - c) % size].vert == other[(other_start + c) % size].vert;
        }
        if (same) {
          polys[(*others)[k]].corners.clear();
          polys[i].corners.clear();
          others->remove_and_reorder(k);
          found = true;
          break;
        }
      }
    }
    if (!found) {
      polys_by_start.lookup_or_add_default(int3(vert, corners[(start + 1) % size].vert, size))
          .append(i);
    }
  }
}

/** The area is no more than what rounding gives for its size. */
bool PolySoup::is_thin(const Poly &poly) const
{
  float3 area(0.0f);
  float length = 0.0f;
  const float3 origin = positions[poly.corners[0].vert];
  for (const int i : poly.corners.index_range()) {
    const float3 &a = positions[poly.corners[i].vert];
    const float3 &b = positions[poly.corners[(i + 1) % poly.corners.size()].vert];
    area += math::cross(a - origin, b - origin);
    length += math::distance(a, b);
  }
  return math::length(area) <= length * tolerance;
}

/** All vertices are on one line. */
bool PolySoup::is_flat(const Poly &poly, float3 &r_start, float3 &r_axis) const
{
  /* The two vertices that are the furthest apart. For many vertices, about the furthest. */
  int far_a = 0, far_b = 0;
  float far_distance = -1.0f;
  const IndexRange corners = poly.corners.index_range();
  for (const int c : corners.size() > 12 ? corners.take_front(1) : corners) {
    for (const int d : corners.drop_front(c + 1)) {
      const float distance = math::distance_squared(positions[poly.corners[c].vert],
                                                    positions[poly.corners[d].vert]);
      if (distance > far_distance) {
        far_distance = distance;
        far_a = c;
        far_b = d;
      }
    }
  }
  r_start = positions[poly.corners[far_a].vert];
  r_axis = math::normalize(positions[poly.corners[far_b].vert] - r_start);
  for (const PolyCorner &corner : poly.corners) {
    const float3 offset = positions[corner.vert] - r_start;
    if (math::length(offset - r_axis * math::dot(offset, r_axis)) > tolerance) {
      return false;
    }
  }
  return true;
}

/**
 * Faces in one plane never have exactly the same coordinates, unless the plane is straight along
 * the axes. What is left between them (no thicker than the rounding of the coordinates) is
 * removed here.
 */
void PolySoup::remove_noise()
{
  for ([[maybe_unused]] const int pass : IndexRange(16)) {
    bool changed = false;
    /* Merge the ends of very short edges, into the vertex that has to stay where it is. */
    Array<int> merged(positions.size());
    for (const int i : merged.index_range()) {
      merged[i] = i;
    }
    auto find = [&](int v) {
      while (merged[v] != v) {
        v = merged[v];
      }
      return v;
    };
    auto importance = [&](const int v) {
      return vert_sources[v].v == nullptr ? 0 : (vert_sources[v].is_top ? 1 : 2);
    };
    auto merge = [&](const int vert_a, const int vert_b) {
      const int a = find(vert_a);
      const int b = find(vert_b);
      if (a == b || math::distance(positions[a], positions[b]) > tolerance) {
        return false;
      }
      if (importance(a) >= importance(b)) {
        merged[b] = a;
      }
      else {
        merged[a] = b;
      }
      return true;
    };
    auto apply_merged = [&]() {
      for (Poly &poly : polys) {
        for (PolyCorner &corner : poly.corners) {
          corner.vert = find(corner.vert);
        }
      }
      this->remove_repeated();
    };
    for (const Poly &poly : polys) {
      for (const int i : poly.corners.index_range()) {
        changed |= merge(poly.corners[i].vert, poly.corners[(i + 1) % poly.corners.size()].vert);
      }
    }
    for (const Poly &poly : polys) {
      /* Two sides of a polygon without area meet there. */
      if (poly.is_removed() || !this->is_thin(poly)) {
        continue;
      }
      for (const int c : poly.corners.index_range()) {
        for (const int d : poly.corners.index_range().drop_front(c + 1)) {
          changed |= merge(poly.corners[c].vert, poly.corners[d].vert);
        }
      }
    }
    if (changed) {
      apply_merged();
    }

    /* Polygons without a height: the faces on both sides get all of its vertices instead. */
    struct Flat {
      int poly;
      float3 start;
      float3 axis;
    };
    Vector<Flat> flat_polys;
    for (const int i : polys.index_range()) {
      Flat flat{i};
      if (!polys[i].is_removed() && this->is_flat(polys[i], flat.start, flat.axis)) {
        flat_polys.append(flat);
      }
    }
    if (flat_polys.is_empty()) {
      if (!changed) {
        return;
      }
      continue;
    }

    /* First merge vertices on both sides that are in the same place. */
    for (const int i : merged.index_range()) {
      merged[i] = i;
    }
    bool any_merged = false;
    for (const Flat &flat : flat_polys) {
      const Span<PolyCorner> corners = polys[flat.poly].corners;
      for (const int c : corners.index_range()) {
        for (const int d : corners.index_range().drop_front(c + 1)) {
          any_merged |= merge(corners[c].vert, corners[d].vert);
        }
      }
    }
    if (any_merged) {
      apply_merged();
      continue;
    }

    this->build_edge_map();
    for (const Flat &flat : flat_polys) {
      const int i = flat.poly;
      const Poly &poly = polys[i];
      const float3 &start = flat.start;
      const float3 &axis = flat.axis;
      Vector<std::pair<float, int>> along;
      for (const PolyCorner &corner : poly.corners) {
        along.append({math::dot(positions[corner.vert] - start, axis), corner.vert});
      }
      std::sort(along.begin(), along.end());
      const Vector<PolyCorner, 4> corners = poly.corners;
      this->unmap_edges(i);
      polys[i].corners.clear();
      auto param = [&](const int v) { return math::dot(positions[v] - start, axis); };
      for (const int c : corners.index_range()) {
        const int a = corners[c].vert, b = corners[(c + 1) % corners.size()].vert;
        const int other = edge_poly.lookup_default(int2(b, a), -1);
        if (other == -1) {
          continue;
        }
        /* The vertices between `b` and `a`, in that order. */
        const float pa = param(a), pb = param(b);
        Vector<int> between;
        for (const std::pair<float, int> &item : along) {
          if (!ELEM(item.second, a, b) && item.first > std::min(pa, pb) &&
              item.first < std::max(pa, pb))
          {
            between.append(item.second);
          }
        }
        if (between.is_empty()) {
          continue;
        }
        if (pb > pa) {
          std::reverse(between.begin(), between.end());
        }
        Vector<PolyCorner, 4> &other_corners = polys[other].corners;
        for (const int k : other_corners.index_range()) {
          if (other_corners[k].vert == b &&
              other_corners[(k + 1) % other_corners.size()].vert == a)
          {
            this->unmap_edges(other);
            const int source = other_corners[k].source;
            for (const int n : between.index_range()) {
              other_corners.insert(k + 1 + n, PolyCorner{between[n], source});
            }
            this->map_edges(other);
            break;
          }
        }
      }
    }
    this->remove_repeated();
  }
}

/** The library drops vertices in the middle of straight edges: put those of the mesh back. */
void PolySoup::restore_verts(const Span<BMVert *> verts)
{
  Set<BMVert *> present;
  present.reserve(verts.size());
  for (const Poly &poly : polys) {
    for (const PolyCorner &corner : poly.corners) {
      if (vert_sources[corner.vert].is_original()) {
        present.add(vert_sources[corner.vert].v);
      }
    }
  }
  Map<BMFace *, Vector<int, 2>> polys_of_face;
  for (BMVert *v : verts) {
    if (present.contains(v)) {
      continue;
    }
    if (polys_of_face.is_empty()) {
      for (const int i : polys.index_range()) {
        if (!polys[i].is_removed() && sources[polys[i].source].type == FaceSource::Original) {
          polys_of_face.lookup_or_add_default(sources[polys[i].source].f).append(i);
        }
      }
      this->build_edge_map();
    }
    const float3 co(v->co);
    int2 edge(-1);
    BMIter iter;
    BMFace *f;
    BM_ITER_ELEM (f, &iter, v, BM_FACES_OF_VERT) {
      const Vector<int, 2> *candidates = polys_of_face.lookup_ptr(f);
      if (candidates == nullptr || edge.x != -1) {
        continue;
      }
      for (const int poly : *candidates) {
        const Span<PolyCorner> corners = polys[poly].corners;
        for (const int i : corners.index_range()) {
          const int a = corners[i].vert, b = corners[(i + 1) % corners.size()].vert;
          const float3 along = positions[b] - positions[a];
          const float length = math::length(along);
          const float distance = math::dot(co - positions[a], along) / std::max(length, 1e-20f);
          if (distance > tolerance && distance < length - tolerance &&
              math::distance(co, positions[a] + along * (distance / length)) <= tolerance)
          {
            edge = int2(a, b);
          }
        }
      }
    }
    if (edge.x == -1) {
      continue;
    }
    const int vert_new = int(positions.size());
    positions.append(co);
    vert_sources.append({v, false});
    for (const int2 &side : {edge, int2(edge.y, edge.x)}) {
      const int poly = edge_poly.lookup_default(side, -1);
      if (poly == -1) {
        continue;
      }
      this->unmap_edges(poly);
      Vector<PolyCorner, 4> &corners = polys[poly].corners;
      for (const int i : corners.index_range()) {
        if (corners[i].vert == side.x && corners[(i + 1) % corners.size()].vert == side.y) {
          corners.insert(i + 1, PolyCorner{vert_new, corners[i].source});
          break;
        }
      }
      this->map_edges(poly);
    }
  }
}

/** Join `poly_b` into `poly_a` when they share one row of edges and nothing else. */
bool PolySoup::join(const int poly_a, const int poly_b)
{
  const Vector<PolyCorner, 4> a = polys[poly_a].corners;
  const Vector<PolyCorner, 4> b = polys[poly_b].corners;
  const int size_a = int(a.size()), size_b = int(b.size());
  Map<int, int> index_b;
  for (const int i : b.index_range()) {
    index_b.add(b[i].vert, i);
  }
  int shared = 0;
  int start = -1;
  for (const int i : a.index_range()) {
    const bool here = index_b.contains(a[i].vert);
    shared += here;
    if (here && !index_b.contains(a[(i + size_a - 1) % size_a].vert)) {
      start = i;
    }
  }
  if (start == -1 || shared < 2 || shared == size_b) {
    return false;
  }
  /* From `start` on, `a` goes forward and `b` backward along the shared edges. */
  const int start_b = index_b.lookup(a[start].vert);
  for (const int i : IndexRange(shared)) {
    if (a[(start + i) % size_a].vert != b[(start_b - i + size_b) % size_b].vert) {
      return false;
    }
  }
  this->unmap_edges(poly_a);
  this->unmap_edges(poly_b);
  Vector<PolyCorner, 4> joined;
  for (const int i : IndexRange(size_a - shared + 2)) {
    joined.append(a[(start + shared - 1 + i) % size_a]);
  }
  for (const int i : IndexRange(1, size_b - shared)) {
    joined.append(b[(start_b + i) % size_b]);
  }
  polys[poly_a].corners = std::move(joined);
  polys[poly_b].corners.clear();
  this->map_edges(poly_a);
  return true;
}

/** Join the triangles of faces that got a hole, as far as possible. */
void PolySoup::join_parts()
{
  Map<int, int> polys_num;
  for (const Poly &poly : polys) {
    if (!poly.is_removed()) {
      polys_num.lookup_or_add(poly.source, 0)++;
    }
  }
  struct Shared {
    float length;
    int2 edge;
  };
  Vector<Shared> edges;
  for (const int i : polys.index_range()) {
    if (polys[i].is_removed() || polys_num.lookup(polys[i].source) < 2) {
      continue;
    }
    const Span<PolyCorner> corners = polys[i].corners;
    for (const int c : corners.index_range()) {
      const int2 edge(corners[c].vert, corners[(c + 1) % corners.size()].vert);
      const int other = edge_poly.lookup_default(int2(edge.y, edge.x), -1);
      if (other > i && polys[other].source == polys[i].source) {
        edges.append({math::distance(positions[edge.x], positions[edge.y]), edge});
      }
    }
  }
  std::stable_sort(edges.begin(), edges.end(), [](const Shared &a, const Shared &b) {
    return a.length > b.length;
  });
  for (const Shared &item : edges) {
    const int a = edge_poly.lookup_default(item.edge, -1);
    const int b = edge_poly.lookup_default(int2(item.edge.y, item.edge.x), -1);
    if (a != -1 && b != -1 && a != b) {
      this->join(a, b);
    }
  }
}

/** Walls that continue the face next to the cap become a part of it. */
void PolySoup::join_flat_walls()
{
  for (const int i : polys.index_range()) {
    if (polys[i].is_removed() || sources[polys[i].source].type != FaceSource::Wall) {
      continue;
    }
    const FaceSource &wall = sources[polys[i].source];
    const float3 wall_no = this->normal(polys[i]);
    for (const int c : polys[i].corners.index_range()) {
      const int a = polys[i].corners[c].vert;
      const int b = polys[i].corners[(c + 1) % polys[i].corners.size()].vert;
      /* On the edge that the wall starts from. */
      const float3 co_a(wall.l_a->v->co), co_b(wall.l_b->v->co);
      if (dist_to_line_v3(positions[a], co_a, co_b) > tolerance ||
          dist_to_line_v3(positions[b], co_a, co_b) > tolerance)
      {
        continue;
      }
      const int other = edge_poly.lookup_default(int2(b, a), -1);
      if (other == -1 || other == i || sources[polys[other].source].type != FaceSource::Original ||
          math::dot(this->normal(polys[other]), wall_no) < 1.0f - 1e-6f)
      {
        continue;
      }
      if (this->join(other, i)) {
        break;
      }
    }
  }
}

/**
 * Remove vertices that only are in the middle of a straight edge: new ones, and those on the
 * `border` of the caps, where joined walls leave them.
 */
void PolySoup::dissolve_straight_verts(const Set<BMVert *> &border)
{
  struct Use {
    int num = 0;
    int prev = -1;
    int next = -1;
    int poly[2] = {-1, -1};
    bool straight = false;
  };
  Array<Use> uses(positions.size());
  for (const int i : polys.index_range()) {
    const Span<PolyCorner> corners = polys[i].corners;
    const int size = int(corners.size());
    for (const int c : corners.index_range()) {
      Use &use = uses[corners[c].vert];
      const int prev = corners[(c + size - 1) % size].vert;
      const int next = corners[(c + 1) % size].vert;
      if (use.num == 0) {
        use.prev = prev;
        use.next = next;
        use.poly[0] = i;
      }
      else if (use.num == 1) {
        use.straight = use.prev == next && use.next == prev;
        use.poly[1] = i;
      }
      use.num++;
    }
  }
  for (const int v : uses.index_range()) {
    const Use &use = uses[v];
    if (use.num != 2 || !use.straight || use.poly[0] == use.poly[1]) {
      continue;
    }
    const VertSource &source = vert_sources[v];
    if (source.v != nullptr && (source.is_top || !border.contains(source.v))) {
      continue;
    }
    if (polys[use.poly[0]].corners.size() <= 3 || polys[use.poly[1]].corners.size() <= 3) {
      continue;
    }
    /* (The neighbors found above can be dissolved already: any point on the line will do.) */
    const float3 along = math::normalize(positions[use.next] - positions[use.prev]);
    const float3 offset = positions[v] - positions[use.prev];
    if (math::length(offset - along * math::dot(offset, along)) > tolerance * 2.0f) {
      continue;
    }
    /* The neighbors now: some can be dissolved already. */
    const Span<PolyCorner> corners = polys[use.poly[0]].corners;
    int2 edge(-1);
    for (const int c : corners.index_range()) {
      if (corners[c].vert == v) {
        edge = int2(corners[(c + corners.size() - 1) % corners.size()].vert,
                    corners[(c + 1) % corners.size()].vert);
      }
    }
    if (edge_poly.contains(edge) || edge_poly.contains(int2(edge.y, edge.x))) {
      /* Another edge is there already. */
      continue;
    }
    for (const int poly : use.poly) {
      this->unmap_edges(poly);
      polys[poly].corners.remove_if([&](const PolyCorner &corner) { return corner.vert == v; });
      this->map_edges(poly);
    }
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Putting the result into the mesh
 * \{ */

struct MeshWriter {
  BMesh *bm;
  const PolySoup &soup;
  float3 move;

  /** Position of a loop's vertex on the face the data comes from. */
  float3 loop_co(const FaceSource &source, const BMLoop *l) const
  {
    return source.type == FaceSource::Top ? soup.top.lookup(l->v) : float3(l->v->co);
  }

  /** The loops around a point, with their weights. */
  void weights(const FaceSource &source,
               const float3 &co,
               Vector<BMLoop *, 8> &r_loops,
               Vector<float, 8> &r_weights) const
  {
    if (source.type == FaceSource::Wall) {
      const float3 a(source.l_a->v->co);
      const float3 b(source.l_b->v->co);
      /* Along the edge, not counting how far the point has moved. */
      const float3 direction = math::normalize(move);
      auto flat = [&](const float3 &p) { return p - direction * math::dot(p, direction); };
      const float3 edge = flat(b - a);
      const float t = std::clamp(math::dot(flat(co - a), edge) /
                                     std::max(math::length_squared(edge), 1e-20f),
                                 0.0f,
                                 1.0f);
      r_loops = {source.l_a, source.l_b};
      r_weights = {1.0f - t, t};
      return;
    }
    r_loops = face_loops(source.f);
    float3 no(0.0f);
    const float3 origin = this->loop_co(source, r_loops[0]);
    for (const int i : IndexRange(1, r_loops.size() - 2)) {
      no += math::cross(this->loop_co(source, r_loops[i]) - origin,
                        this->loop_co(source, r_loops[i + 1]) - origin);
    }
    float axis_mat[3][3];
    no = math::normalize(no);
    axis_dominant_v3_to_m3(axis_mat, no);
    Array<float2, 16> flat(r_loops.size());
    for (const int i : r_loops.index_range()) {
      mul_v2_m3v3(flat[i], axis_mat, this->loop_co(source, r_loops[i]) - origin);
    }
    float2 point;
    mul_v2_m3v3(point, axis_mat, co - origin);
    r_weights.resize(r_loops.size());
    interp_weights_poly_v2(
        r_weights.data(), reinterpret_cast<float (*)[2]>(flat.data()), int(r_loops.size()), point);
  }

  static int heaviest(const Span<float> weights)
  {
    return int(std::max_element(weights.begin(), weights.end()) - weights.begin());
  }

  void write_loop(BMLoop *l_dst, const PolyCorner &corner) const
  {
    const FaceSource &source = soup.sources[corner.source];
    const VertSource &vert = soup.vert_sources[corner.vert];
    if (vert.v != nullptr) {
      for (BMLoop *l : face_loops(source.f)) {
        const bool side_matches = source.type == FaceSource::Wall ?
                                      ELEM(l, source.l_a, source.l_b) :
                                      vert.is_top == (source.type == FaceSource::Top);
        if (l->v == vert.v && side_matches) {
          BM_elem_attrs_copy(bm, l, l_dst);
          return;
        }
      }
    }
    Vector<BMLoop *, 8> loops;
    Vector<float, 8> factors;
    this->weights(source, soup.positions[corner.vert], loops, factors);
    BM_elem_attrs_copy(bm, loops[heaviest(factors)], l_dst);
    Vector<const void *, 8> blocks;
    for (const BMLoop *l : loops) {
      blocks.append(l->head.data);
    }
    CustomData_bmesh_interp(
        &bm->ldata, blocks.data(), factors.data(), int(blocks.size()), l_dst->head.data);
  }

  BMVert *new_vert(const int vert, const int source_index) const
  {
    const float3 &co = soup.positions[vert];
    BMVert *v_dst = BM_vert_create(bm, co, nullptr, BM_CREATE_NOP);
    /* (Shape keys: the copied original index makes the keys follow the edit of the basis.) */
    if (soup.vert_sources[vert].v != nullptr) {
      BM_elem_attrs_copy(bm, soup.vert_sources[vert].v, v_dst);
    }
    else {
      Vector<BMLoop *, 8> loops;
      Vector<float, 8> factors;
      this->weights(soup.sources[source_index], co, loops, factors);
      BM_elem_attrs_copy(bm, loops[heaviest(factors)]->v, v_dst);
      Vector<const void *, 8> blocks;
      for (const BMLoop *l : loops) {
        blocks.append(l->v->head.data);
      }
      CustomData_bmesh_interp(
          &bm->vdata, blocks.data(), factors.data(), int(blocks.size()), v_dst->head.data);
    }
    copy_v3_v3(v_dst->co, co);
    BM_elem_flag_disable(v_dst, BM_ELEM_HIDDEN | BM_ELEM_TAG);
    return v_dst;
  }

  /** The edge of the source face that this new edge is a part of. */
  BMEdge *edge_source(const FaceSource &source, const float3 &a, const float3 &b) const
  {
    auto lies_on = [&](const float3 &start, const float3 &end) {
      if (dist_to_line_v3(a, start, end) > soup.tolerance * 2.0f ||
          dist_to_line_v3(b, start, end) > soup.tolerance * 2.0f)
      {
        return false;
      }
      const float3 along = end - start;
      const float length_sq = math::length_squared(along);
      const float ta = math::dot(a - start, along) / length_sq;
      const float tb = math::dot(b - start, along) / length_sq;
      return std::min(ta, tb) < 0.999f && std::max(ta, tb) > 0.001f;
    };
    if (source.type == FaceSource::Wall) {
      BMEdge *e = BM_edge_exists(source.l_a->v, source.l_b->v);
      if (lies_on(float3(source.l_a->v->co), float3(source.l_b->v->co)) ||
          lies_on(soup.top.lookup(source.l_a->v), soup.top.lookup(source.l_b->v)))
      {
        return e;
      }
      return nullptr;
    }
    for (const BMLoop *l : face_loops(source.f)) {
      if (lies_on(this->loop_co(source, l), this->loop_co(source, l->next))) {
        return l->e;
      }
    }
    return nullptr;
  }
};

/**
 * Replace the faces of the shells by the polygons. Faces that did not change stay as they are.
 * \param r_selected: Faces to select: the moved caps.
 */
static void write_result(BMesh *bm,
                         const PolySoup &soup,
                         const Span<BMFace *> faces_old,
                         const Set<BMFace *> &caps,
                         const float3 &move,
                         Vector<BMFace *> &r_selected)
{
  const MeshWriter writer{bm, soup, move};
  Array<BMVert *> verts(soup.positions.size(), nullptr);
  Set<BMFace *> kept;
  Vector<int> polys_new;
  Array<bool> is_kept(soup.polys.size(), false);
  for (const int i : soup.polys.index_range()) {
    const Poly &poly = soup.polys[i];
    if (poly.is_removed()) {
      continue;
    }
    const FaceSource &source = soup.sources[poly.source];
    bool same = source.type == FaceSource::Original && source.f->len == poly.corners.size() &&
                !kept.contains(source.f);
    if (same) {
      const Vector<BMLoop *, 8> loops = face_loops(source.f, source.flip);
      int offset = -1;
      const VertSource &first = soup.vert_sources[poly.corners[0].vert];
      for (const int k : loops.index_range()) {
        if (first.is_original() && loops[k]->v == first.v) {
          offset = k;
        }
      }
      same = offset != -1;
      for (const int k : poly.corners.index_range()) {
        const VertSource &vert = soup.vert_sources[poly.corners[k].vert];
        same = same && vert.is_original() && vert.v == loops[(k + offset) % loops.size()]->v;
      }
    }
    if (same) {
      is_kept[i] = true;
      kept.add(source.f);
    }
  }

  /* A vertex of the mesh can be more than one in the result, where parts only touch now. The
   * first one next to a changed face stays that vertex. The others are new, and with them the
   * faces around. */
  Map<BMVert *, int> claimed;
  for (bool changed = true; changed;) {
    changed = false;
    Array<bool> touched(soup.positions.size(), false);
    for (const int i : soup.polys.index_range()) {
      if (!is_kept[i]) {
        for (const PolyCorner &corner : soup.polys[i].corners) {
          touched[corner.vert] = true;
        }
      }
    }
    for (const int i : touched.index_range()) {
      if (touched[i] && soup.vert_sources[i].is_original()) {
        claimed.add(soup.vert_sources[i].v, i);
      }
    }
    for (const int i : soup.polys.index_range()) {
      if (!is_kept[i]) {
        continue;
      }
      for (const PolyCorner &corner : soup.polys[i].corners) {
        if (touched[corner.vert] &&
            claimed.lookup(soup.vert_sources[corner.vert].v) != corner.vert)
        {
          is_kept[i] = false;
          kept.remove(soup.sources[soup.polys[i].source].f);
          changed = true;
          break;
        }
      }
    }
  }
  for (const auto item : claimed.items()) {
    verts[item.value] = item.key;
  }
  for (const int i : soup.polys.index_range()) {
    const Poly &poly = soup.polys[i];
    if (poly.is_removed()) {
      continue;
    }
    if (!is_kept[i]) {
      polys_new.append(i);
      continue;
    }
    for (const PolyCorner &corner : poly.corners) {
      verts[corner.vert] = soup.vert_sources[corner.vert].v;
    }
    BMFace *f = soup.sources[poly.source].f;
    if (caps.contains(f)) {
      /* A cap that moved within its own plane. */
      r_selected.append(f);
    }
  }

  const VectorSet<BMEdge *> edges_old = edges_of_faces(faces_old);

  /* New vertices. */
  for (const bool original_source : {true, false}) {
    for (const int i : polys_new) {
      for (const PolyCorner &corner : soup.polys[i].corners) {
        if (verts[corner.vert] != nullptr) {
          continue;
        }
        const VertSource &vert = soup.vert_sources[corner.vert];
        /* Data of the mesh rather than of the sweep, when the vertex is on both. */
        const bool is_original = soup.sources[corner.source].type == FaceSource::Original;
        if (is_original == original_source || vert.v != nullptr) {
          verts[corner.vert] = writer.new_vert(corner.vert, corner.source);
        }
      }
    }
  }

  /* Edges. */
  for (const bool original_source : {true, false}) {
    for (const int i : polys_new) {
      const Span<PolyCorner> corners = soup.polys[i].corners;
      const FaceSource &source = soup.sources[soup.polys[i].source];
      if ((source.type == FaceSource::Original) != original_source) {
        continue;
      }
      for (const int c : corners.index_range()) {
        const int a = corners[c].vert, b = corners[(c + 1) % corners.size()].vert;
        if (BM_edge_exists(verts[a], verts[b])) {
          continue;
        }
        BMEdge *e_source = writer.edge_source(source, soup.positions[a], soup.positions[b]);
        if (e_source == nullptr) {
          const int other = soup.edge_poly.lookup_default(int2(b, a), -1);
          if (other != -1) {
            e_source = writer.edge_source(
                soup.sources[soup.polys[other].source], soup.positions[a], soup.positions[b]);
          }
        }
        BMEdge *e_new = BM_edge_create(bm, verts[a], verts[b], e_source, BM_CREATE_NOP);
        BM_elem_flag_disable(e_new, BM_ELEM_HIDDEN | BM_ELEM_TAG);
      }
    }
  }

  /* Faces. */
  Vector<BMFace *> faces_new;
  Vector<BMVert *, 16> face_verts;
  for (const int i : polys_new) {
    const Poly &poly = soup.polys[i];
    const FaceSource &source = soup.sources[poly.source];
    Vector<PolyCorner, 16> corners;
    corners.extend(poly.corners.as_span());
    if (source.flip) {
      std::reverse(corners.begin(), corners.end());
    }
    if (source.type != FaceSource::Wall) {
      /* Start where the source starts: a face that is not flat is then divided the same way. */
      for (const BMLoop *l : face_loops(source.f)) {
        const auto start = std::find_if(
            corners.begin(), corners.end(), [&](const PolyCorner &corner) {
              const VertSource &vert = soup.vert_sources[corner.vert];
              return vert.v == l->v && vert.is_top == (source.type == FaceSource::Top);
            });
        if (start != corners.end()) {
          std::rotate(corners.begin(), start, corners.end());
          break;
        }
      }
    }
    face_verts.clear();
    for (const PolyCorner &corner : corners) {
      face_verts.append(verts[corner.vert]);
    }
    BMFace *f_new = BM_face_create_verts(
        bm, face_verts.data(), int(face_verts.size()), source.f, BM_CREATE_NOP, true);
    if (f_new == nullptr) {
      continue;
    }
    BM_elem_flag_disable(f_new, BM_ELEM_TAG);
    BMLoop *l_new = BM_FACE_FIRST_LOOP(f_new);
    for (const PolyCorner &corner : corners) {
      writer.write_loop(l_new, corner);
      l_new = l_new->next;
    }
    BM_face_normal_update(f_new);
    faces_new.append(f_new);
    if (source.type == FaceSource::Top ||
        (source.type == FaceSource::Original && caps.contains(source.f)))
    {
      r_selected.append(f_new);
    }
  }

  /* Remove what is not used any more. */
  for (BMFace *f : faces_old) {
    if (!kept.contains(f)) {
      BM_face_kill(bm, f);
    }
  }
  Set<BMVert *> verts_check;
  for (BMEdge *e : edges_old) {
    if (e->l == nullptr) {
      verts_check.add(e->v1);
      verts_check.add(e->v2);
      BM_edge_kill(bm, e);
    }
  }
  for (BMVert *v : verts_check) {
    if (v->e == nullptr) {
      BM_vert_kill(bm, v);
    }
  }
  /* Everything around a visible face is visible. */
  for (BMFace *f : faces_new) {
    const bool hidden = BM_elem_flag_test(f, BM_ELEM_HIDDEN);
    for (BMLoop *l : face_loops(f)) {
      if (!hidden) {
        BM_elem_flag_disable(l->v, BM_ELEM_HIDDEN);
        BM_elem_flag_disable(l->e, BM_ELEM_HIDDEN);
      }
      else if (BM_edge_is_all_face_flag_test(l->e, BM_ELEM_HIDDEN, false)) {
        BM_elem_flag_enable(l->e, BM_ELEM_HIDDEN);
      }
    }
  }
}

/** \} */

/* -------------------------------------------------------------------- */
/** \name Last step: resolve
 * \{ */

/** Closed shells that are one volume, and what is swept by the caps on them. */
struct Solid {
  Vector<int> shells;
  Vector<CapPiece> pieces;
  bool edited = false;
  /** Merged into this other solid. */
  int merged_into = -1;
};

struct SolidExtrude {
  BMesh *bm;
  float3 move;
  bool dissolve_ortho_edges;
  Vector<BMFace *> caps;
  Map<BMVert *, float3> top;

  float tolerance = 0.0f;
  bool failed = false;
  Vector<BMFace *> selected;

  void restore_mesh();
  void snap_to_mesh(const ShellFinder &finder, Span<int> shells);
  void calculate(StageTimer &timer);
};

/**
 * Put the mesh back as it was before the extrude: remove the side walls and join the caps to the
 * faces around them again. Remembers where the caps were moved to.
 */
void SolidExtrude::restore_mesh()
{
  VectorSet<BMVert *> cap_verts;
  for (BMFace *f : caps) {
    BMLoop *l_iter, *l_first;
    l_iter = l_first = BM_FACE_FIRST_LOOP(f);
    do {
      cap_verts.add(l_iter->v);
    } while ((l_iter = l_iter->next) != l_first);
  }

  /* Each vertex on the border of the caps is joined by a side edge to the vertex it was
   * extruded from, which did not move. */
  Map<BMVert *, BMVert *> source_of;
  Vector<BMEdge *> side_edges;
  for (BMVert *v : cap_verts) {
    BMIter iter;
    BMEdge *e;
    BM_ITER_ELEM (e, &iter, v, BM_EDGES_OF_VERT) {
      BMVert *v_other = BM_edge_other_vert(e, v);
      if (!cap_verts.contains(v_other)) {
        source_of.add(v, v_other);
        side_edges.append(e);
        break;
      }
    }
  }
  if (source_of.is_empty()) {
    caps.clear();
    return;
  }
  /* The move is a translation: every vertex moved as far as the border ones. */
  {
    double3 sum(0.0);
    for (const auto item : source_of.items()) {
      sum += double3(item.key->co) - double3(item.value->co);
    }
    move = float3(sum / double(source_of.size()));
  }

  VectorSet<BMFace *> side_faces;
  for (BMEdge *e : side_edges) {
    BMIter iter;
    BMFace *f;
    BM_ITER_ELEM (f, &iter, e, BM_FACES_OF_EDGE) {
      side_faces.add(f);
    }
  }
  for (BMFace *f : side_faces) {
    BM_face_kill(bm, f);
  }
  for (BMEdge *e : side_edges) {
    BM_edge_kill(bm, e);
  }
  /* Cap border edges and the edges they were extruded from. */
  Vector<std::pair<BMEdge *, BMEdge *>> edge_pairs;
  for (BMFace *f : caps) {
    BMLoop *l_iter, *l_first;
    l_iter = l_first = BM_FACE_FIRST_LOOP(f);
    do {
      BMVert *a = source_of.lookup_default(l_iter->v, nullptr);
      BMVert *b = source_of.lookup_default(l_iter->next->v, nullptr);
      if (a && b) {
        if (BMEdge *e_source = BM_edge_exists(a, b)) {
          edge_pairs.append({e_source, l_iter->e});
        }
      }
    } while ((l_iter = l_iter->next) != l_first);
  }
  for (BMVert *v : cap_verts) {
    BMVert *source = source_of.lookup_default(v, nullptr);
    top.add(source ? source : v, float3(v->co));
    if (!source) {
      sub_v3_v3(v->co, move);
    }
  }
  for (const auto item : source_of.items()) {
    BM_vert_splice(bm, item.value, item.key);
  }
  for (const auto &[e_dst, e_src] : edge_pairs) {
    if (e_dst != e_src && BM_vert_in_edge(e_src, e_dst->v1) && BM_vert_in_edge(e_src, e_dst->v2)) {
      BM_edge_splice(bm, e_dst, e_src);
    }
  }
}

/** Where a cap lands on a vertex of the mesh, give it exactly the same position. */
void SolidExtrude::snap_to_mesh(const ShellFinder &finder, const Span<int> shells)
{
  const float cell = tolerance * 4.0f;
  Box3 box;
  for (const float3 &co : top.values()) {
    box.add(co);
  }
  box.pad(cell);
  auto cell_of = [&](const float3 &co) {
    return int3(math::floor((co - box.min) / std::max(cell, 1e-20f)));
  };
  /* (Cells of a box that is very big for its precision overlap: then nothing is snapped.) */
  if (math::reduce_max(box.max - box.min) / std::max(cell, 1e-20f) > 1e9f) {
    return;
  }
  Map<int3, BMVert *> mesh_verts;
  for (const int shell : shells) {
    for (BMFace *f : finder.shells[shell].faces) {
      for (BMLoop *l : face_loops(f)) {
        const float3 co(l->v->co);
        if (co.x >= box.min.x && co.y >= box.min.y && co.z >= box.min.z && co.x <= box.max.x &&
            co.y <= box.max.y && co.z <= box.max.z)
        {
          mesh_verts.add(cell_of(co), l->v);
        }
      }
    }
  }
  if (mesh_verts.is_empty()) {
    return;
  }
  for (float3 &co : top.values()) {
    const int3 center = cell_of(co);
    for (const int i : IndexRange(27)) {
      const int3 offset(i % 3 - 1, (i / 3) % 3 - 1, i / 9 - 1);
      const BMVert *v = mesh_verts.lookup_default(center + offset, nullptr);
      if (v && math::distance(float3(v->co), co) <= tolerance) {
        co = float3(v->co);
        break;
      }
    }
  }
}

void SolidExtrude::calculate(StageTimer &timer)
{
  ShellFinder finder(bm);
  VectorSet<int> cap_shells;
  for (BMFace *f : caps) {
    cap_shells.add(finder.find(f));
  }
  const Set<BMFace *> caps_set(caps);

  float max_coord = math::reduce_max(math::abs(move));
  Box3 swept;
  for (const auto item : top.items()) {
    swept.add(float3(item.key->co));
    swept.add(item.value);
  }
  for (const int shell : cap_shells) {
    for (BMFace *f : finder.shells[shell].faces) {
      BMLoop *l_iter, *l_first;
      l_iter = l_first = BM_FACE_FIRST_LOOP(f);
      do {
        max_coord = std::max(max_coord, math::reduce_max(math::abs(float3(l_iter->v->co))));
      } while ((l_iter = l_iter->next) != l_first);
    }
  }
  tolerance = max_coord * 2e-6f;
  swept.pad(tolerance);
  if (math::length(move) <= tolerance * 0.5f) {
    /* Not moved: the mesh is back as it was. */
    selected.extend(caps);
    return;
  }
  this->snap_to_mesh(finder, cap_shells);

  /* Other shells that the sweeps can reach. */
  {
    BMIter iter;
    BMFace *f;
    BM_ITER_MESH (f, &iter, bm, BM_FACES_OF_MESH) {
      if (finder.shell_of_face[BM_elem_index_get(f)] != -1) {
        continue;
      }
      Box3 box;
      BMLoop *l_iter, *l_first;
      l_iter = l_first = BM_FACE_FIRST_LOOP(f);
      do {
        box.add(float3(l_iter->v->co));
      } while ((l_iter = l_iter->next) != l_first);
      if (box.overlaps(swept)) {
        finder.find(f);
      }
    }
  }
  timer.mark("shells");

  /* Which shells are cavities, and of what. */
  Map<int, geometry::SolidTris> tris_cache;
  auto shell_tris = [&](const int shell) -> const geometry::SolidTris & {
    return tris_cache.lookup_or_add_cb(shell,
                                       [&]() { return shells_to_tris(finder, {shell}, nullptr); });
  };
  auto is_inside = [&](const int shell, const int container) {
    const float3 point(BM_FACE_FIRST_LOOP(finder.shells[shell].faces[0])->v->co);
    return winding_number(shell_tris(container), point) > 0.5;
  };
  Vector<int> outer, inverted;
  auto sort_shell = [&](const int shell) {
    if (finder.shells[shell].closed) {
      (solid_volume(shell_tris(shell)) < 0.0 ? inverted : outer).append(shell);
    }
  };
  for (const int shell : finder.shells.index_range()) {
    sort_shell(shell);
  }
  if (std::any_of(
          inverted.begin(), inverted.end(), [&](int shell) { return cap_shells.contains(shell); }))
  {
    /* Faces of a cavity are extruded: the solid around it can be anywhere. */
    const int known = int(finder.shells.size());
    BMIter iter;
    BMFace *f;
    BM_ITER_MESH (f, &iter, bm, BM_FACES_OF_MESH) {
      finder.find(f);
    }
    for (const int shell : finder.shells.index_range().drop_front(known)) {
      sort_shell(shell);
    }
  }
  Vector<Solid> solids;
  Map<int, int> solid_of_shell;
  for (const int shell : outer) {
    solid_of_shell.add(shell, int(solids.size()));
    solids.append({{shell}});
  }
  for (const int shell : inverted) {
    int container = -1;
    double container_volume = 0.0;
    for (const int other : outer) {
      const double volume = solid_volume(shell_tris(other));
      if ((container == -1 || volume < container_volume) && is_inside(shell, other)) {
        container = other;
        container_volume = volume;
      }
    }
    if (container != -1) {
      const int solid = solid_of_shell.lookup(container);
      solid_of_shell.add(shell, solid);
      solids[solid].shells.append(shell);
    }
    else {
      /* Not a cavity: a mesh that is inside out. */
      finder.flip_shell(finder.shells[shell]);
      tris_cache.remove(shell);
      solid_of_shell.add(shell, int(solids.size()));
      solids.append({{shell}});
    }
  }
  timer.mark("solids");

  /* The swept volumes. */
  const SweepInput input{finder, top, math::normalize(move)};
  for (BMFace *f : caps) {
    const int *solid = solid_of_shell.lookup_ptr(finder.find(f));
    if (solid) {
      solids[*solid].edited = true;
      cap_to_pieces(f, input, solids[*solid].pieces);
    }
    else {
      failed = true;
      selected.append(f);
    }
  }

  /* Pulled faces merge with other solids they run into. */
  auto root_of = [&](int solid) {
    while (solids[solid].merged_into != -1) {
      solid = solids[solid].merged_into;
    }
    return solid;
  };
  if (solids.size() > 1) {
    Vector<geometry::SolidTris> solid_tris;
    for (const Solid &solid : solids) {
      solid_tris.append(shells_to_tris(finder, solid.shells, nullptr));
    }
    for (const int i : solids.index_range()) {
      Vector<FaceSource> unused;
      for (const geometry::SolidTris &sweep : build_sweeps(solids[i].pieces, 1, input, unused)) {
        for (const int other : solids.index_range()) {
          const int root = root_of(i), root_other = root_of(other);
          if (root != root_other && geometry::solids_overlap(sweep, solid_tris[other], tolerance))
          {
            solids[root_other].merged_into = root;
            solids[root].edited |= solids[root_other].edited;
          }
        }
      }
    }
  }

  struct Result {
    Vector<FaceSource> sources;
    std::unique_ptr<PolySoup> soup;
    Vector<BMFace *> faces_old;
  };
  Vector<std::unique_ptr<Result>> results;
  for (const int root : solids.index_range()) {
    if (solids[root].merged_into != -1 || !solids[root].edited) {
      continue;
    }
    std::unique_ptr<Result> result = std::make_unique<Result>();
    Vector<CapPiece> pieces;
    Vector<geometry::SolidTris> operands;
    for (const int i : solids.index_range()) {
      if (root_of(i) != root) {
        continue;
      }
      operands.append(shells_to_tris(finder, solids[i].shells, &result->sources));
      pieces.extend(solids[i].pieces);
      for (const int shell : solids[i].shells) {
        result->faces_old.extend(finder.shells[shell].faces);
      }
    }
    const Vector<geometry::SolidTris> add = build_sweeps(pieces, 1, input, result->sources);
    const Vector<geometry::SolidTris> cut = build_sweeps(pieces, -1, input, result->sources);
    if (add.is_empty() && cut.is_empty()) {
      /* Moved within their own plane: nothing changes. */
      for (const CapPiece &piece : pieces) {
        selected.append_non_duplicates(piece.f);
      }
      continue;
    }
    timer.mark("sweeps");
    geometry::SolidTris tris;
    const bool ok = geometry::solid_sweep(operands, add, cut, tolerance, tris);
    if (!ok) {
      failed = true;
      for (const CapPiece &piece : pieces) {
        selected.append_non_duplicates(piece.f);
      }
      continue;
    }
    timer.mark("boolean");
    join_touching_tris(tris);
    split_touching_edges(tris);
    result->soup = std::make_unique<PolySoup>(
        PolySoup{{}, {}, {}, result->sources, top, tolerance, {}});
    PolySoup &soup = *result->soup;
    soup.from_tris(tris);
    soup.find_vert_sources();
    soup.remove_noise();
    Set<BMVert *> verts;
    Set<BMVert *> border;
    for (BMFace *f : result->faces_old) {
      BMLoop *l_iter, *l_first;
      l_iter = l_first = BM_FACE_FIRST_LOOP(f);
      do {
        verts.add(l_iter->v);
      } while ((l_iter = l_iter->next) != l_first);
    }
    if (dissolve_ortho_edges) {
      for (const CapPiece &piece : pieces) {
        for (const BMLoop *l : piece.loops) {
          border.add(l->v);
        }
      }
    }
    Vector<BMVert *> verts_list;
    verts_list.extend(verts.begin(), verts.end());
    soup.restore_verts(verts_list);
    soup.build_edge_map();
    soup.join_parts();
    if (dissolve_ortho_edges) {
      soup.join_flat_walls();
    }
    soup.dissolve_straight_verts(border);
    soup.remove_back_to_back();
    soup.build_edge_map();
    timer.mark("polygons");
    results.append(std::move(result));
  }

  /* From here on the mesh changes. */
  for (const std::unique_ptr<Result> &result : results) {
    write_result(bm, *result->soup, result->faces_old, caps_set, move, selected);
  }
  timer.mark("write");
}

/** \return false when it could not be calculated for a part, which is then as before. */
static bool extrude_solid_resolve(BMEditMesh *em, const PendingSolid &pending, StageTimer &timer)
{
  BMesh *bm = em->bm;

  SolidExtrude extrude{bm};
  extrude.dissolve_ortho_edges = pending.dissolve_ortho_edges;
  {
    /* The extruded caps are the selected faces on closed shells, unless a whole shell is
     * selected: then it was only moved. */
    const Vector<BMFace *> faces = selected_faces(bm);
    ShellFinder finder(bm);
    Map<int, int> selected_num;
    for (BMFace *f : faces) {
      selected_num.lookup_or_add(finder.find(f), 0)++;
    }
    for (BMFace *f : faces) {
      const int shell = finder.find(f);
      if (finder.shells[shell].no_border &&
          selected_num.lookup(shell) < finder.shells[shell].faces.size())
      {
        extrude.caps.append(f);
      }
    }
  }
  if (extrude.caps.is_empty()) {
    return true;
  }
  for (BMFace *f : extrude.caps) {
    BM_face_select_set(bm, f, false);
  }
  extrude.restore_mesh();
  timer.mark("restore");
  if (!extrude.caps.is_empty()) {
    extrude.calculate(timer);
  }
  for (BMFace *f : extrude.selected) {
    if (!BM_elem_flag_test(f, BM_ELEM_HIDDEN)) {
      BM_face_select_set(bm, f, true);
    }
  }
  BM_select_history_validate(bm);
  return !extrude.failed;
}

/** Blender's Extrude Manifold: merge and split where the moved geometry lands. */
static void merge_and_split(Object *obedit, BMEditMesh *em, const Scene *scene)
{
  if (em->bm->totvertsel == 0) {
    return;
  }
  const bool has_face_sel = em->bm->totfacesel != 0;
  EDBM_automerge_and_split(
      obedit, true, true, true, BM_ELEM_SELECT, scene->toolsettings->doublimit);
  if (has_face_sel && (em->selectmode == SCE_SELECT_FACE)) {
    EDBM_selectmode_flush_ex(em->bm, SCE_SELECT_EDGE);
  }
}

/** Merge and split only for the selection that is not on a closed part. */
static void merge_and_split_open(Object *obedit, BMEditMesh *em, const Scene *scene)
{
  BMesh *bm = em->bm;
  Set<BMFace *> closed;
  {
    ShellFinder finder(bm);
    for (BMFace *f : selected_faces(bm)) {
      if (finder.shells[finder.find(f)].no_border) {
        closed.add(f);
      }
    }
  }
  for (BMFace *f : closed) {
    BM_face_select_set(bm, f, false);
  }
  EDBM_selectmode_flush(bm, em->selectmode);
  merge_and_split(obedit, em, scene);
  BMIter iter;
  BMFace *f;
  BM_ITER_MESH (f, &iter, bm, BM_FACES_OF_MESH) {
    if (closed.contains(f)) {
      BM_face_select_set(bm, f, true);
    }
  }
}

static wmOperatorStatus edbm_extrude_manifold_resolve_exec(bContext *C, wmOperator *op)
{
  const bool use_automerge_and_split = RNA_boolean_get(op->ptr, "use_automerge_and_split");
  const Main *bmain = CTX_data_main(C);
  const Scene *scene = CTX_data_scene(C);
  ViewLayer *view_layer = CTX_data_view_layer(C);
  Vector<Object *> objects = BKE_view_layer_array_from_objects_in_edit_mode_unique_data(
      *bmain, scene, view_layer, CTX_wm_view3d(C));

  bool some_open = false, some_failed = false;
  for (Object *obedit : objects) {
    BMEditMesh *em = BKE_editmesh_from_object(obedit);
    const std::optional<PendingSolid> pending = solid_pending().pop_try(
        id_cast<const Mesh *>(obedit->data));
    StageTimer timer;
    if (pending) {
      some_failed |= !extrude_solid_resolve(em, *pending, timer);
      if (pending->some_open) {
        some_open = true;
        if (use_automerge_and_split) {
          merge_and_split_open(obedit, em, scene);
        }
      }
      EDBM_selectmode_flush(em->bm, em->selectmode);
    }
    else if (use_automerge_and_split) {
      merge_and_split(obedit, em, scene);
    }
    timer.mark("merge/flush");
    EDBMUpdate_Params params{};
    params.calc_looptris = true;
    params.calc_normals = true;
    params.is_destructive = true;
    EDBM_update(id_cast<Mesh *>(obedit->data), &params);
    timer.mark("update");
    timer.print("finish step");
  }
  if (some_failed) {
    BKE_report(op->reports,
               RPT_WARNING,
               "The solid could not be calculated here, so nothing was extruded (turn off Solid "
               "for a plain extrude)");
  }
  else if (some_open) {
    BKE_report(op->reports,
               RPT_INFO,
               "A part of the selection is not on a closed mesh: extruded there without Solid");
  }
  return OPERATOR_FINISHED;
}

void MESH_OT_extrude_manifold_resolve(wmOperatorType *ot)
{
  ot->name = "Extrude Manifold Resolve";
  ot->idname = "MESH_OT_extrude_manifold_resolve";
  ot->description =
      "Finish Extrude Manifold: solid cut or add on closed meshes, otherwise merge and split "
      "(last step of Extrude Manifold)";

  ot->exec = edbm_extrude_manifold_resolve_exec;
  ot->poll = ED_operator_editmesh;

  ot->flag = OPTYPE_REGISTER | OPTYPE_UNDO | OPTYPE_INTERNAL;

  RNA_def_boolean(ot->srna,
                  "use_automerge_and_split",
                  true,
                  "Merge and Split",
                  "When not solid, merge and split where the moved geometry lands on the mesh");
}

/** \} */

}  // namespace blender
