/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 *
 * BlenderViz 360 tour: the geometry behind `viz_tour` in C++.
 *
 * - `solve()`: navigation hotspots between panorama cameras (distance and line of sight),
 *   info points and highlight outlines, as yaw / pitch in world-aligned panoramas
 *   (yaw 0 looks along +Y, positive yaw turns towards +X, pitch positive is up).
 * - `section()`: solid fills where closed meshes cross a horizontal plane (walls on the plan).
 *
 * Geometry comes in as plain float32 / int32 buffers made by the Python side.
 */

#include <Python.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <unordered_map>
#include <vector>

#include "BLI_kdopbvh.hh"
#include "BLI_listbase_iterator.hh"
#include "BLI_math_geom.h"
#include "BLI_math_vector.h"
#include "BLI_scanfill.h"

#include "bpy_viz_tour.hh"

namespace blender {

namespace {

struct Scene3 {
  const float *tris = nullptr; /* 9 floats per triangle. */
  int tri_num = 0;
  BVHTree *tree = nullptr;

  Scene3(const float *t, int n) : tris(t), tri_num(n)
  {
    if (n == 0) {
      return;
    }
    tree = BLI_bvhtree_new(n, 0.0f, 4, 6);
    for (int i = 0; i < n; i++) {
      BLI_bvhtree_insert(tree, i, tris + i * 9, 3);
    }
    BLI_bvhtree_balance(tree);
  }
  ~Scene3()
  {
    if (tree) {
      BLI_bvhtree_free(tree);
    }
  }

  static void ray_cb(void *userdata, int index, const BVHTreeRay *ray, BVHTreeRayHit *hit)
  {
    const float *t = static_cast<const Scene3 *>(userdata)->tris + index * 9;
    float dist;
    if (isect_ray_tri_v3(ray->origin, ray->direction, t, t + 3, t + 6, &dist, nullptr) &&
        dist < hit->dist)
    {
      hit->index = index;
      hit->dist = dist;
      madd_v3_v3v3fl(hit->co, ray->origin, ray->direction, dist);
    }
  }

  /** Distance to the first surface along `dir` (normalized), or `max_dist` if none. */
  float cast(const float origin[3], const float dir[3], float max_dist) const
  {
    if (tree == nullptr) {
      return max_dist;
    }
    BVHTreeRayHit hit;
    hit.index = -1;
    hit.dist = max_dist;
    BLI_bvhtree_ray_cast(tree, origin, dir, 0.0f, &hit, ray_cb, const_cast<Scene3 *>(this));
    return hit.index == -1 ? max_dist : hit.dist;
  }

  /** True when nothing blocks the segment a -> b (a small margin at the end for surfaces). */
  bool clear(const float a[3], const float b[3]) const
  {
    float d[3];
    sub_v3_v3v3(d, b, a);
    const float len = normalize_v3(d);
    if (len < 1e-5f) {
      return true;
    }
    const float limit = std::max(len - 0.05f, 0.0f);
    return cast(a, d, limit) >= limit;
  }
};

void yaw_pitch(const float from[3], const float to[3], double *yaw, double *pitch)
{
  const double dx = to[0] - from[0], dy = to[1] - from[1], dz = to[2] - from[2];
  *yaw = std::atan2(dx, dy);
  *pitch = std::atan2(dz, std::hypot(dx, dy));
}

PyObject *pos_tuple(double yaw, double pitch)
{
  return Py_BuildValue("(dd)", std::round(yaw * 1e5) / 1e5, std::round(pitch * 1e5) / 1e5);
}

PyObject *viz_tour_solve(PyObject * /*self*/, PyObject *args)
{
  Py_buffer btri, beye, binfo, bhco, bhsize, bhobj;
  float link_dist, info_dist;
  int los, floor_spots;
  if (!PyArg_ParseTuple(args,
                        "y*y*y*y*y*y*ffpp:solve",
                        &btri,
                        &beye,
                        &binfo,
                        &bhco,
                        &bhsize,
                        &bhobj,
                        &link_dist,
                        &info_dist,
                        &los,
                        &floor_spots))
  {
    return nullptr;
  }
  const float *tris = static_cast<const float *>(btri.buf);
  const float *eyes = static_cast<const float *>(beye.buf);
  const float *infos = static_cast<const float *>(binfo.buf);
  const float *hco = static_cast<const float *>(bhco.buf);
  const int *hsize = static_cast<const int *>(bhsize.buf);
  const int *hobj = static_cast<const int *>(bhobj.buf);
  const int tri_num = int(btri.len / (9 * sizeof(float)));
  const int n = int(beye.len / (3 * sizeof(float)));
  const int info_num = int(binfo.len / (3 * sizeof(float)));
  const int face_num = int(bhsize.len / sizeof(int));

  std::vector<std::vector<int>> links(size_t(std::max(n, 0)));
  std::vector<float> floors(size_t(std::max(n, 0)) * 3);
  /* Per node: (info index, yaw, pitch). */
  std::vector<std::vector<std::pair<int, std::pair<double, double>>>> node_infos(static_cast<size_t>(std::max(n, 0)));
  /* Per node: per face that shows, (object index, face index). */
  std::vector<std::vector<std::pair<int, int>>> node_faces(static_cast<size_t>(std::max(n, 0)));
  std::vector<int> face_start(size_t(face_num) + 1, 0);
  for (int f = 0; f < face_num; f++) {
    face_start[f + 1] = face_start[f] + hsize[f];
  }

  Py_BEGIN_ALLOW_THREADS;
  {
    Scene3 scene(tris, tri_num);
    const float down[3] = {0.0f, 0.0f, -1.0f};
    for (int i = 0; i < n; i++) {
      const float *e = eyes + i * 3;
      const float d = scene.cast(e, down, 10.0f);
      floors[i * 3] = e[0];
      floors[i * 3 + 1] = e[1];
      floors[i * 3 + 2] = d < 10.0f ? e[2] - d + 0.02f : e[2] - 1.5f;
    }
    for (int i = 0; i < n; i++) {
      for (int j = i + 1; j < n; j++) {
        if (len_v3v3(eyes + i * 3, eyes + j * 3) > link_dist) {
          continue;
        }
        if (los && !scene.clear(eyes + i * 3, eyes + j * 3)) {
          continue;
        }
        links[i].push_back(j);
        links[j].push_back(i);
      }
    }
    /* Never leave a panorama without a way out: link it to its nearest neighbour. */
    for (int i = 0; i < n && n > 1; i++) {
      if (!links[i].empty()) {
        continue;
      }
      int best = -1;
      float best_d = 0.0f;
      for (int j = 0; j < n; j++) {
        const float dj = len_v3v3(eyes + i * 3, eyes + j * 3);
        if (j != i && (best < 0 || dj < best_d)) {
          best = j;
          best_d = dj;
        }
      }
      links[i].push_back(best);
      links[best].push_back(i);
    }
    for (int i = 0; i < n; i++) {
      std::sort(links[i].begin(), links[i].end());
      links[i].erase(std::unique(links[i].begin(), links[i].end()), links[i].end());
      const float *e = eyes + i * 3;
      for (int k = 0; k < info_num; k++) {
        const float *p = infos + k * 3;
        if (len_v3v3(e, p) > info_dist || (los && !scene.clear(e, p))) {
          continue;
        }
        double yaw, pitch;
        yaw_pitch(e, p, &yaw, &pitch);
        node_infos[i].push_back({k, {yaw, pitch}});
      }
      for (int f = 0; f < face_num; f++) {
        float c[3] = {0, 0, 0};
        for (int v = face_start[f]; v < face_start[f + 1]; v++) {
          add_v3_v3(c, hco + v * 3);
        }
        mul_v3_fl(c, 1.0f / float(std::max(hsize[f], 1)));
        if (len_v3v3(e, c) > info_dist || (los && !scene.clear(e, c))) {
          continue;
        }
        node_faces[i].push_back({hobj[f], f});
      }
    }
  }
  Py_END_ALLOW_THREADS;

  PyObject *py_links = PyList_New(n);
  PyObject *py_infos = PyList_New(n);
  PyObject *py_hl = PyList_New(n);
  for (int i = 0; i < n; i++) {
    const float *e = eyes + i * 3;
    PyObject *l = PyList_New(Py_ssize_t(links[i].size()));
    for (size_t k = 0; k < links[i].size(); k++) {
      const int j = links[i][k];
      double yaw, pitch;
      yaw_pitch(e, floor_spots ? &floors[j * 3] : eyes + j * 3, &yaw, &pitch);
      PyList_SET_ITEM(l, Py_ssize_t(k), Py_BuildValue("(iN)", j, pos_tuple(yaw, pitch)));
    }
    PyList_SET_ITEM(py_links, i, l);

    PyObject *inf = PyList_New(Py_ssize_t(node_infos[i].size()));
    for (size_t k = 0; k < node_infos[i].size(); k++) {
      const auto &it = node_infos[i][k];
      PyList_SET_ITEM(inf,
                      Py_ssize_t(k),
                      Py_BuildValue("(iN)", it.first, pos_tuple(it.second.first, it.second.second)));
    }
    PyList_SET_ITEM(py_infos, i, inf);

    /* {object index: [face outline as [(yaw, pitch), ...], ...]} */
    PyObject *hl = PyDict_New();
    for (const auto &[obj, f] : node_faces[i]) {
      PyObject *key = PyLong_FromLong(obj);
      PyObject *shapes = PyDict_GetItem(hl, key);
      if (shapes == nullptr) {
        shapes = PyList_New(0);
        PyDict_SetItem(hl, key, shapes);
        Py_DECREF(shapes);
      }
      PyObject *outline = PyList_New(hsize[f]);
      for (int v = face_start[f]; v < face_start[f + 1]; v++) {
        double yaw, pitch;
        yaw_pitch(e, hco + v * 3, &yaw, &pitch);
        PyList_SET_ITEM(outline, v - face_start[f], pos_tuple(yaw, pitch));
      }
      PyList_Append(shapes, outline);
      Py_DECREF(outline);
      Py_DECREF(key);
    }
    PyList_SET_ITEM(py_hl, i, hl);
  }

  PyBuffer_Release(&btri);
  PyBuffer_Release(&beye);
  PyBuffer_Release(&binfo);
  PyBuffer_Release(&bhco);
  PyBuffer_Release(&bhsize);
  PyBuffer_Release(&bhobj);
  return Py_BuildValue("(NNN)", py_links, py_infos, py_hl);
}

/** Cut segments of one object's triangles, joined into closed loops (empty if any loop is open). */
std::vector<std::vector<std::array<float, 2>>> cut_loops(const float *tris,
                                                       const std::vector<int> &tri_ids,
                                                       float cut)
{
  constexpr double grid = 1e-5;
  std::unordered_map<uint64_t, int> index;
  std::vector<std::array<float, 2>> pts;
  std::vector<std::vector<int>> adj;
  auto point = [&](const float *a, const float *b) {
    /* Same edge from both neighbouring triangles gives the same point: order the ends. */
    if (a[0] > b[0] || (a[0] == b[0] && (a[1] > b[1] || (a[1] == b[1] && a[2] > b[2])))) {
      std::swap(a, b);
    }
    const float t = (cut - a[2]) / (b[2] - a[2]);
    const float x = a[0] + (b[0] - a[0]) * t, y = a[1] + (b[1] - a[1]) * t;
    const uint64_t kx = uint64_t(int64_t(std::llround(x / grid))) & 0xFFFFFFFF;
    const uint64_t ky = uint64_t(int64_t(std::llround(y / grid))) & 0xFFFFFFFF;
    const uint64_t key = (kx << 32) | ky;
    auto it = index.find(key);
    if (it != index.end()) {
      return it->second;
    }
    const int id = int(pts.size());
    index[key] = id;
    pts.push_back({x, y});
    adj.emplace_back();
    return id;
  };
  for (const int t : tri_ids) {
    const float *v[3] = {tris + t * 9, tris + t * 9 + 3, tris + t * 9 + 6};
    int ends[2], m = 0;
    for (int k = 0; k < 3 && m < 2; k++) {
      const float *a = v[k], *b = v[(k + 1) % 3];
      if ((a[2] >= cut) != (b[2] >= cut)) {
        ends[m++] = point(a, b);
      }
    }
    if (m == 2 && ends[0] != ends[1]) {
      adj[ends[0]].push_back(ends[1]);
      adj[ends[1]].push_back(ends[0]);
    }
  }
  std::vector<std::vector<std::array<float, 2>>> loops;
  for (const auto &a : adj) {
    if (a.size() != 2) {
      return {};
    }
  }
  std::vector<bool> used(pts.size(), false);
  for (int s = 0; s < int(pts.size()); s++) {
    if (used[s]) {
      continue;
    }
    std::vector<std::array<float, 2>> loop;
    int prev = -1, cur = s;
    while (!used[cur]) {
      used[cur] = true;
      loop.push_back(pts[cur]);
      const int next = adj[cur][0] != prev ? adj[cur][0] : adj[cur][1];
      prev = cur;
      cur = next;
    }
    if (loop.size() >= 3) {
      loops.push_back(std::move(loop));
    }
  }
  return loops;
}

PyObject *viz_tour_section(PyObject * /*self*/, PyObject *args)
{
  Py_buffer btri, bobj;
  float cut;
  if (!PyArg_ParseTuple(args, "y*y*f:section", &btri, &bobj, &cut)) {
    return nullptr;
  }
  const float *tris = static_cast<const float *>(btri.buf);
  const int *tobj = static_cast<const int *>(bobj.buf);
  const int tri_num = int(std::min(btri.len / (9 * sizeof(float)), bobj.len / sizeof(int)));
  std::vector<float> out;

  Py_BEGIN_ALLOW_THREADS;
  std::unordered_map<int, std::vector<int>> by_obj;
  for (int t = 0; t < tri_num; t++) {
    const float z0 = tris[t * 9 + 2], z1 = tris[t * 9 + 5], z2 = tris[t * 9 + 8];
    const bool above0 = z0 >= cut, above1 = z1 >= cut, above2 = z2 >= cut;
    if (above0 != above1 || above1 != above2) {
      by_obj[tobj[t]].push_back(t);
    }
  }
  const float nor[3] = {0.0f, 0.0f, 1.0f};
  for (const auto &[obj, ids] : by_obj) {
    const auto loops = cut_loops(tris, ids, cut);
    if (loops.empty()) {
      continue;
    }
    ScanFillContext sf;
    BLI_scanfill_begin(&sf);
    for (const auto &loop : loops) {
      sf.poly_nr++;
      ScanFillVert *first = nullptr, *last = nullptr;
      for (const auto &p : loop) {
        const float co[3] = {p[0], p[1], cut};
        ScanFillVert *v = BLI_scanfill_vert_add(&sf, co);
        if (last) {
          BLI_scanfill_edge_add(&sf, last, v);
        }
        else {
          first = v;
        }
        last = v;
      }
      BLI_scanfill_edge_add(&sf, last, first);
    }
    BLI_scanfill_calc_ex(&sf, BLI_SCANFILL_CALC_HOLES, nor);
    for (const ScanFillFace &f : sf.fillfacebase) {
      for (const ScanFillVert *v : {f.v1, f.v2, f.v3}) {
        out.push_back(v->co[0]);
        out.push_back(v->co[1]);
      }
    }
    BLI_scanfill_end(&sf);
  }
  Py_END_ALLOW_THREADS;

  PyBuffer_Release(&btri);
  PyBuffer_Release(&bobj);
  return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(out.data()),
                                   Py_ssize_t(out.size() * sizeof(float)));
}

PyMethodDef viz_tour_methods[] = {
    {"solve",
     viz_tour_solve,
     METH_VARARGS,
     "solve(tris, eyes, infos, hl_co, hl_sizes, hl_obj, link_distance, info_distance, "
     "line_of_sight, floor_hotspots) -> (links, infos, highlights)\n\n"
     "Per panorama: links as [(node, (yaw, pitch))], info points as [(info, (yaw, pitch))] and "
     "highlights as {object: [[(yaw, pitch), ...] per face]}. Buffers are float32 / int32: "
     "occluder triangles (9 floats each), camera positions, info positions, highlight face "
     "vertices, vertex count per face and object index per face."},
    {"section",
     viz_tour_section,
     METH_VARARGS,
     "section(tris, tri_obj, cut_z) -> bytes\n\n"
     "Fills where closed objects cross the plane z = cut_z, as float32 2D triangles (6 floats "
     "each). tri_obj gives the object index of each triangle; open objects are skipped."},
    {nullptr, nullptr, 0, nullptr},
};

PyModuleDef viz_tour_module = {
    PyModuleDef_HEAD_INIT,
    "_viz_tour",
    "BlenderViz 360 tour geometry, in C++.",
    -1,
    viz_tour_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

}  // namespace

PyObject *BPyInit__viz_tour()
{
  return PyModule_Create(&viz_tour_module);
}

}  // namespace blender
