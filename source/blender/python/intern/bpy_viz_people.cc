/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 *
 * BlenderViz people: the per-frame math of `viz_people_retarget.retarget()` and the reading of
 * Anima (OGRE) skeleton files, in C++. Uses the same Blender math functions as `mathutils`.
 */

#include <Python.h>

#include <cmath>
#include <cstring>
#include <string>
#include <vector>

#include "BLI_math_matrix_c.hh"
#include "BLI_math_rotation_c.hh"
#include "BLI_math_vector_c.hh"
#include "BLI_task.hh"

#include "IMB_imbuf.hh"
#include "IMB_imbuf_types.hh"

#include "bpy_viz_people.hh"

namespace blender {

namespace {

static bool floats(PyObject *seq, std::vector<float> &out)
{
  Py_buffer view;
  if (PyObject_CheckBuffer(seq) && PyObject_GetBuffer(seq, &view, PyBUF_C_CONTIGUOUS | PyBUF_FORMAT) == 0) {
    const bool ok = view.itemsize == 4 && view.format && (view.format[0] == 'f' || view.format[0] == '<');
    if (ok) {
      out.resize(size_t(view.len / 4));
      memcpy(out.data(), view.buf, size_t(view.len));
    }
    PyBuffer_Release(&view);
    if (ok) {
      return true;
    }
  }
  PyErr_Clear();
  PyObject *fast = PySequence_Fast(seq, "expected a sequence of numbers");
  if (fast == nullptr) {
    return false;
  }
  const Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
  out.resize(size_t(n));
  for (Py_ssize_t i = 0; i < n; i++) {
    out[size_t(i)] = float(PyFloat_AsDouble(PySequence_Fast_GET_ITEM(fast, i)));
  }
  Py_DECREF(fast);
  return !PyErr_Occurred();
}

static PyObject *bytes_of(const std::vector<float> &v)
{
  return PyBytes_FromStringAndSize(reinterpret_cast<const char *>(v.data()),
                                   Py_ssize_t(v.size() * sizeof(float)));
}

/** `_rot(m)` of the add-on: the rotation of a 4x4 matrix (columns normalized). */
static void rot_of(const float m[4][4], float r_q[4])
{
  float m3[3][3];
  copy_m3_m4(m3, m);
  normalize_m3(m3);
  mat3_to_quat(r_q, m3);
}

/**
 * retarget_keys(bones, frames, params) -> [(write, has_loc, rot (4 bytes), loc (3 bytes))]
 *
 * bones: per target bone, in depth order: dict with parent (index or -1), rest (16 floats,
 * matrix_local in memory order), src (index into the source pose bones or -1), s_rest_inv,
 * align, t_rest (quaternions w x y z), hips (bool).
 * frames: (frame numbers, source pose matrices: 16 floats per source bone per frame).
 * params: sw (16), sw_rot (4), yaw (4), yaw_inv (4), tw_inv (16), tw_rot_inv (4), rest_hips_s (3),
 * rest_hips_t (3), scale, n_src.
 */
static PyObject *viz_people_retarget_keys(PyObject * /*self*/, PyObject *args)
{
  PyObject *bones, *frame_nums, *poses, *params;
  if (!PyArg_ParseTuple(args, "OOOO!:retarget_keys", &bones, &frame_nums, &poses, &PyDict_Type, &params)) {
    return nullptr;
  }
  auto get = [&](PyObject *d, const char *k, std::vector<float> &out) {
    PyObject *v = PyDict_GetItemString(d, k);
    if (v == nullptr) {
      PyErr_Format(PyExc_KeyError, "retarget_keys: missing '%s'", k);
      return false;
    }
    return floats(v, out);
  };
  std::vector<float> sw, sw_rot, yaw, yaw_inv, tw_inv, tw_rot_inv, rhs, rht, fnums, pose;
  if (!get(params, "sw", sw) || !get(params, "sw_rot", sw_rot) || !get(params, "yaw", yaw) ||
      !get(params, "yaw_inv", yaw_inv) || !get(params, "tw_inv", tw_inv) ||
      !get(params, "tw_rot_inv", tw_rot_inv) || !get(params, "rest_hips_s", rhs) ||
      !get(params, "rest_hips_t", rht) || !floats(frame_nums, fnums) || !floats(poses, pose))
  {
    return nullptr;
  }
  const float scale = float(PyFloat_AsDouble(PyDict_GetItemString(params, "scale")));
  const int n_src = int(PyLong_AsLong(PyDict_GetItemString(params, "n_src")));

  struct Bone {
    int parent = -1, src = -1;
    bool hips = false;
    float rest[4][4], base[4][4];
    float s_rest_inv[4], align[4], t_rest[4];
  };
  std::vector<Bone> bs;
  PyObject *fast = PySequence_Fast(bones, "bones must be a sequence");
  if (fast == nullptr) {
    return nullptr;
  }
  for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(fast); i++) {
    PyObject *d = PySequence_Fast_GET_ITEM(fast, i);
    Bone b;
    b.parent = int(PyLong_AsLong(PyDict_GetItemString(d, "parent")));
    b.src = int(PyLong_AsLong(PyDict_GetItemString(d, "src")));
    b.hips = PyObject_IsTrue(PyDict_GetItemString(d, "hips")) == 1;
    std::vector<float> rest, q1, q2, q3;
    if (!get(d, "rest", rest) || !get(d, "s_rest_inv", q1) || !get(d, "align", q2) || !get(d, "t_rest", q3) ||
        rest.size() != 16 || q1.size() != 4 || q2.size() != 4 || q3.size() != 4)
    {
      Py_DECREF(fast);
      if (!PyErr_Occurred()) {
        PyErr_SetString(PyExc_ValueError, "retarget_keys: bad bone");
      }
      return nullptr;
    }
    memcpy(b.rest, rest.data(), sizeof(b.rest));
    copy_v4_v4(b.s_rest_inv, q1.data());
    copy_v4_v4(b.align, q2.data());
    copy_v4_v4(b.t_rest, q3.data());
    bs.push_back(b);
  }
  Py_DECREF(fast);
  /* base = parent.matrix_local.inverted() @ rest (or rest). */
  for (Bone &b : bs) {
    if (b.parent >= 0) {
      float pinv[4][4];
      invert_m4_m4(pinv, bs[b.parent].rest);
      mul_m4_m4m4(b.base, pinv, b.rest);
    }
    else {
      copy_m4_m4(b.base, b.rest);
    }
  }
  const size_t nb = bs.size(), nf = fnums.size();
  if (pose.size() != nf * size_t(n_src) * 16) {
    PyErr_SetString(PyExc_ValueError, "retarget_keys: pose matrices do not match the frames");
    return nullptr;
  }
  float swm[4][4], twi[4][4];
  memcpy(swm, sw.data(), sizeof(swm));
  memcpy(twi, tw_inv.data(), sizeof(twi));

  /* keys[bone][frame] = (quaternion, location). */
  std::vector<float> kq(nb * nf * 4), kl(nb * nf * 3);
  std::vector<float> pose_arm(nb * 16);
  for (size_t f = 0; f < nf; f++) {
    const float *frame_pose = pose.data() + f * size_t(n_src) * 16;
    for (size_t i = 0; i < nb; i++) {
      const Bone &b = bs[i];
      float(*pa)[4] = reinterpret_cast<float(*)[4]>(&pose_arm[i * 16]);
      float chain[4][4];
      if (b.parent >= 0) {
        mul_m4_m4m4(chain, reinterpret_cast<float(*)[4]>(&pose_arm[size_t(b.parent) * 16]), b.base);
      }
      else {
        copy_m4_m4(chain, b.rest);
      }
      if (b.src >= 0) {
        float src_m[4][4];
        memcpy(src_m, frame_pose + size_t(b.src) * 16, sizeof(src_m));
        float q_src[4], sw_pose[4], t1[4], delta[4], world[4], rot_arm[4];
        rot_of(src_m, q_src);
        mul_qt_qtqt(sw_pose, sw_rot.data(), q_src);
        mul_qt_qtqt(t1, sw_pose, b.s_rest_inv);
        mul_qt_qtqt(delta, yaw.data(), t1);
        mul_qt_qtqt(delta, delta, yaw_inv.data());
        mul_qt_qtqt(world, delta, b.align);
        mul_qt_qtqt(world, world, b.t_rest);
        mul_qt_qtqt(rot_arm, tw_rot_inv.data(), world);
        float head[3];
        copy_v3_v3(head, chain[3]);
        if (b.hips) {
          float d[3];
          mul_v3_m4v3(d, swm, src_m[3]);
          sub_v3_v3(d, rhs.data());
          mul_qt_v3(yaw.data(), d);
          float pos_w[3];
          madd_v3_v3v3fl(pos_w, rht.data(), d, scale);
          mul_v3_m4v3(head, twi, pos_w);
        }
        float m3[3][3];
        quat_to_mat3(m3, rot_arm);
        copy_m4_m3(pa, m3);
        copy_v3_v3(pa[3], head);
      }
      else {
        copy_m4_m4(pa, chain);
      }
      /* basis = ref.inverted() @ pose, ref = chain. */
      float ref_inv[4][4], basis[4][4];
      invert_m4_m4(ref_inv, chain);
      mul_m4_m4m4(basis, ref_inv, pa);
      mat4_to_quat(&kq[(i * nf + f) * 4], basis);
      copy_v3_v3(&kl[(i * nf + f) * 3], basis[3]);
    }
  }

  PyObject *out = PyList_New(Py_ssize_t(nb));
  for (size_t i = 0; i < nb; i++) {
    bool rest_only = true, moves = bs[i].hips;
    for (size_t f = 0; f < nf; f++) {
      const float *q = &kq[(i * nf + f) * 4];
      const float l = len_v3(&kl[(i * nf + f) * 3]);
      if (!(std::abs(q[0] - 1) < 1e-6f && l < 1e-6f)) {
        rest_only = false;
      }
      if (l > 1e-5f) {
        moves = true;
      }
    }
    std::vector<float> rot[4], loc[3];
    float prev[4] = {0, 0, 0, 0};
    for (size_t f = 0; f < nf; f++) {
      float q[4];
      copy_v4_v4(q, &kq[(i * nf + f) * 4]);
      if (f > 0 && dot_qtqt(q, prev) < 0.0f) {
        negate_v4(q); /* Keep to one hemisphere. */
      }
      copy_v4_v4(prev, q);
      for (int c = 0; c < 4; c++) {
        rot[c].insert(rot[c].end(), {fnums[f], q[c]});
      }
      for (int c = 0; c < 3; c++) {
        loc[c].insert(loc[c].end(), {fnums[f], kl[(i * nf + f) * 3 + c]});
      }
    }
    PyObject *rots = Py_BuildValue("(NNNN)", bytes_of(rot[0]), bytes_of(rot[1]), bytes_of(rot[2]), bytes_of(rot[3]));
    PyObject *locs = Py_BuildValue("(NNN)", bytes_of(loc[0]), bytes_of(loc[1]), bytes_of(loc[2]));
    PyList_SET_ITEM(out, Py_ssize_t(i), Py_BuildValue("(OONN)", rest_only ? Py_False : Py_True,
                                                      moves ? Py_True : Py_False, rots, locs));
  }
  return out;
}

/* -------------------------------------------------------------------- */
/** \name Anima (OGRE) skeleton files
 * \{ */

struct OgreReader {
  const unsigned char *b;
  size_t n, i = 0;
  bool bad = false;

  bool need(size_t k)
  {
    if (i + k > n) {
      bad = true;
      return false;
    }
    return true;
  }
  unsigned u16()
  {
    if (!need(2)) {
      return 0;
    }
    const unsigned v = unsigned(b[i]) | (unsigned(b[i + 1]) << 8);
    i += 2;
    return v;
  }
  unsigned u32()
  {
    if (!need(4)) {
      return 0;
    }
    unsigned v;
    memcpy(&v, b + i, 4);
    i += 4;
    return v;
  }
  float f32()
  {
    if (!need(4)) {
      return 0.0f;
    }
    float v;
    memcpy(&v, b + i, 4);
    i += 4;
    return v;
  }
  std::string str()
  {
    const void *nl = memchr(b + i, '\n', n - i);
    if (nl == nullptr) {
      bad = true;
      return "";
    }
    const size_t j = size_t(static_cast<const unsigned char *>(nl) - b);
    std::string s(reinterpret_cast<const char *>(b + i), j - i);
    i = j + 1;
    return s;
  }
};

static PyObject *str_obj(const std::string &s)
{
  return PyUnicode_DecodeUTF8(s.data(), Py_ssize_t(s.size()), "replace");
}

/**
 * parse_skeleton(data) -> (bones, parents, animations)
 * bones: [(name, handle, pos, rot (w x y z), scale)], parents: [(child, parent)],
 * animations: [(name, length, {handle: [(time, rot (w x y z), translation, scale)]})].
 * The same reading as anima_y.Skeleton.parse().
 */
static PyObject *viz_people_parse_skeleton(PyObject * /*self*/, PyObject *args)
{
  Py_buffer view;
  if (!PyArg_ParseTuple(args, "y*:parse_skeleton", &view)) {
    return nullptr;
  }
  OgreReader r{static_cast<const unsigned char *>(view.buf), size_t(view.len)};
  PyObject *bones = PyList_New(0), *parents = PyList_New(0), *anims = PyList_New(0);
  PyObject *track = nullptr; /* Borrowed from the current animation's dict. */
  PyObject *tracks = nullptr;
  auto fail = [&](const char *msg) {
    PyBuffer_Release(&view);
    Py_DECREF(bones);
    Py_DECREF(parents);
    Py_DECREF(anims);
    PyErr_SetString(PyExc_ValueError, msg);
    return nullptr;
  };
  if (r.u16() != 0x1000) {
    return fail("not an OGRE file");
  }
  r.str();
  while (!r.bad) {
    if (r.i + 6 > r.n) {
      break;
    }
    const unsigned cid = r.u16();
    const unsigned ln = r.u32();
    if (cid == 0x1010) {
      r.u16();
    }
    else if (cid == 0x2000) {
      const std::string name = r.str();
      const unsigned h = r.u16();
      float pos[3], q[4], sc[3] = {1, 1, 1};
      for (float &x : pos) {
        x = r.f32();
      }
      for (float &x : q) {
        x = r.f32();
      }
      if (ln >= 48) {
        for (float &x : sc) {
          x = r.f32();
        }
      }
      PyObject *item = Py_BuildValue("(NI(fff)(ffff)(fff))",
                                     str_obj(name),
                                     h,
                                     pos[0],
                                     pos[1],
                                     pos[2],
                                     q[3],
                                     q[0],
                                     q[1],
                                     q[2],
                                     sc[0],
                                     sc[1],
                                     sc[2]);
      PyList_Append(bones, item);
      Py_DECREF(item);
    }
    else if (cid == 0x3000) {
      const unsigned child = r.u16(), parent = r.u16();
      PyObject *item = Py_BuildValue("(II)", child, parent);
      PyList_Append(parents, item);
      Py_DECREF(item);
    }
    else if (cid == 0x4000) {
      const std::string name = r.str();
      const float length = r.f32();
      tracks = PyDict_New();
      PyObject *item = Py_BuildValue("(NfN)", str_obj(name), length, tracks);
      PyList_Append(anims, item);
      Py_DECREF(item);
      track = nullptr;
    }
    else if (cid == 0x4010) {
      r.str();
      r.f32();
    }
    else if (cid == 0x4100) {
      const unsigned h = r.u16();
      if (tracks == nullptr) {
        return fail("track outside an animation");
      }
      PyObject *key = PyLong_FromUnsignedLong(h);
      track = PyDict_GetItem(tracks, key);
      if (track == nullptr) {
        track = PyList_New(0);
        PyDict_SetItem(tracks, key, track);
        Py_DECREF(track);
      }
      Py_DECREF(key);
    }
    else if (cid == 0x4110) {
      const float t = r.f32();
      float q[4], tr[3], sc[3] = {1, 1, 1};
      for (float &x : q) {
        x = r.f32();
      }
      for (float &x : tr) {
        x = r.f32();
      }
      if (ln >= 50) {
        for (float &x : sc) {
          x = r.f32();
        }
      }
      if (track == nullptr) {
        return fail("key outside a track");
      }
      PyObject *item = Py_BuildValue("(f(ffff)(fff)(fff))",
                                     t,
                                     q[3],
                                     q[0],
                                     q[1],
                                     q[2],
                                     tr[0],
                                     tr[1],
                                     tr[2],
                                     sc[0],
                                     sc[1],
                                     sc[2]);
      PyList_Append(track, item);
      Py_DECREF(item);
    }
    else if (cid == 0x5000) {
      r.str();
      r.f32();
    }
    else {
      if (ln < 6) {
        break;
      }
      r.i += ln - 6;
    }
  }
  PyBuffer_Release(&view);
  return Py_BuildValue("(NNN)", bones, parents, anims);
}

/** \} */

/**
 * clip_channels(keys, rest_rotation, fps) -> (rotation w x y z, location x y z) as float32
 * (frame, value) buffers: the keys of one bone of an Anima clip, as viz_people.apply_clip() makes
 * them (quaternions kept on one hemisphere, translations into the bone's rest rotation).
 */
static PyObject *viz_people_clip_channels(PyObject * /*self*/, PyObject *args)
{
  PyObject *keys;
  float rest[4];
  double fps;
  if (!PyArg_ParseTuple(args, "O(ffff)d:clip_channels", &keys, &rest[0], &rest[1], &rest[2], &rest[3], &fps)) {
    return nullptr;
  }
  PyObject *fast = PySequence_Fast(keys, "keys must be a sequence");
  if (fast == nullptr) {
    return nullptr;
  }
  float inv[4];
  copy_qt_qt(inv, rest);
  invert_qt(inv);
  std::vector<float> rot[4], loc[3];
  float prev[4] = {0, 0, 0, 0};
  const Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
  for (Py_ssize_t i = 0; i < n; i++) {
    PyObject *k = PySequence_Fast_GET_ITEM(fast, i);
    double t;
    float q[4], tr[3];
    PyObject *qo, *to, *so;
    if (!PyArg_ParseTuple(k, "dOO|O", &t, &qo, &to, &so) ||
        !PyArg_ParseTuple(qo, "ffff", &q[0], &q[1], &q[2], &q[3]) ||
        !PyArg_ParseTuple(to, "fff", &tr[0], &tr[1], &tr[2]))
    {
      Py_DECREF(fast);
      return nullptr;
    }
    const float frame = float(1.0 + t * fps);
    if (i > 0 && dot_qtqt(q, prev) < 0.0f) {
      negate_v4(q);
    }
    copy_v4_v4(prev, q);
    mul_qt_v3(inv, tr);
    for (int c = 0; c < 4; c++) {
      rot[c].insert(rot[c].end(), {frame, q[c]});
    }
    for (int c = 0; c < 3; c++) {
      loc[c].insert(loc[c].end(), {frame, tr[c]});
    }
  }
  Py_DECREF(fast);
  return Py_BuildValue("((NNNN)(NNN))",
                       bytes_of(rot[0]),
                       bytes_of(rot[1]),
                       bytes_of(rot[2]),
                       bytes_of(rot[3]),
                       bytes_of(loc[0]),
                       bytes_of(loc[1]),
                       bytes_of(loc[2]));
}

/**
 * resize_images([(source, target, size, png)]) -> [0: resized, 1: already small, 2: not done]
 * Copies of images no larger than `size` pixels on the long side, made in parallel (as
 * viz_people_library.sized_texture() makes them one by one). Float and high bit depth images are
 * left to the add-on (2).
 */
static PyObject *viz_people_resize_images(PyObject * /*self*/, PyObject *args)
{
  PyObject *jobs;
  if (!PyArg_ParseTuple(args, "O:resize_images", &jobs)) {
    return nullptr;
  }
  struct Job {
    std::string src, dst;
    int px = 0;
    bool png = false;
    int status = 2;
  };
  std::vector<Job> list;
  PyObject *fast = PySequence_Fast(jobs, "expected a list of jobs");
  if (fast == nullptr) {
    return nullptr;
  }
  for (Py_ssize_t i = 0; i < PySequence_Fast_GET_SIZE(fast); i++) {
    const char *src, *dst;
    int px, png;
    if (!PyArg_ParseTuple(PySequence_Fast_GET_ITEM(fast, i), "ssip", &src, &dst, &px, &png)) {
      Py_DECREF(fast);
      return nullptr;
    }
    list.push_back({src, dst, px, png != 0});
  }
  Py_DECREF(fast);

  Py_BEGIN_ALLOW_THREADS;
  threading::parallel_for(IndexRange(int64_t(list.size())), 1, [&](const IndexRange range) {
    for (const int64_t i : range) {
      Job &job = list[size_t(i)];
      ImBuf *ibuf = IMB_load_image_from_filepath(job.src.c_str(), ImBufFlags::ByteData);
      if (ibuf == nullptr) {
        continue;
      }
      if (ibuf->float_data() || ibuf->byte_data() == nullptr) {
        IMB_freeImBuf(ibuf);
        continue;
      }
      const int w = ibuf->x, h = ibuf->y;
      if (std::max(w, h) <= job.px || w == 0) {
        job.status = 1;
        IMB_freeImBuf(ibuf);
        continue;
      }
      const double f = double(job.px) / std::max(w, h);
      const int nw = std::max(1, int(std::nearbyint(w * f)));
      const int nh = std::max(1, int(std::nearbyint(h * f)));
      IMB_scale(ibuf, int2(nw, nh), IMBScaleFilter::Box, false);
      ibuf->ftype = job.png ? IMB_FTYPE_PNG : IMB_FTYPE_JPG;
      ibuf->foptions.quality = 92;
      if (IMB_save_image(ibuf, job.dst.c_str(), ImBufFlags::ByteData)) {
        job.status = 0;
      }
      IMB_freeImBuf(ibuf);
    }
  });
  Py_END_ALLOW_THREADS;

  PyObject *out = PyList_New(Py_ssize_t(list.size()));
  for (size_t i = 0; i < list.size(); i++) {
    PyList_SET_ITEM(out, Py_ssize_t(i), PyLong_FromLong(list[i].status));
  }
  return out;
}

static PyMethodDef viz_people_methods[] = {
    {"retarget_keys",
     viz_people_retarget_keys,
     METH_VARARGS,
     "retarget_keys(bones, frames, poses, params) -> [(write, has_location, rotation, location)]\n\n"
     "The per-frame math of viz_people_retarget.retarget(), in C++."},
    {"parse_skeleton",
     viz_people_parse_skeleton,
     METH_VARARGS,
     "parse_skeleton(data) -> (bones, parents, animations)\n\nRead an OGRE .skeleton (Anima)."},
    {"clip_channels",
     viz_people_clip_channels,
     METH_VARARGS,
     "clip_channels(keys, rest_rotation, fps) -> (rotation, location)\n\nKeys of one bone of a clip."},
    {"resize_images",
     viz_people_resize_images,
     METH_VARARGS,
     "resize_images([(source, target, size, png)]) -> [status]\n\nSmaller copies of images, in parallel."},
    {nullptr, nullptr, 0, nullptr},
};

static PyModuleDef viz_people_module = {
    PyModuleDef_HEAD_INIT,
    "_viz_people",
    "BlenderViz people, in C++.",
    -1,
    viz_people_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

}  // namespace

PyObject *BPyInit__viz_people()
{
  return PyModule_Create(&viz_people_module);
}

}  // namespace blender
