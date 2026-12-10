/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 *
 * BlenderViz traffic: the car simulation of `viz_traffic.py` (`simulate()`) in C++.
 * The Python add-on describes the road network as plain data and passes its random number
 * generator, which is called in the same order as in Python, so the result is the same.
 */

#include <Python.h>

#include <algorithm>
#include <array>
#include <cmath>
#include <string>
#include <vector>

#include "bpy_viz_traffic.hh"

namespace blender {

namespace {

struct V3 {
  double x = 0, y = 0, z = 0;
  V3 operator+(const V3 &o) const { return {x + o.x, y + o.y, z + o.z}; }
  V3 operator-(const V3 &o) const { return {x - o.x, y - o.y, z - o.z}; }
  V3 operator*(double f) const { return {x * f, y * f, z * f}; }
  double dot(const V3 &o) const { return x * o.x + y * o.y + z * o.z; }
  double length() const { return std::sqrt(x * x + y * y + z * z); }
};

static V3 lerp(const V3 &a, const V3 &b, double f)
{
  return a + (b - a) * f;
}

/** Python's float `%`. */
static double pymod(double x, double m)
{
  double r = std::fmod(x, m);
  if (r != 0.0 && ((r < 0.0) != (m < 0.0))) {
    r += m;
  }
  return r;
}

static int bisect_right(const std::vector<double> &a, double x)
{
  return int(std::upper_bound(a.begin(), a.end(), x) - a.begin());
}

struct Consts {
  double ACC, DEC, GAP0, HEADWAY, AMBER, ALL_RED, PED_CLEAR, LC_SIGNAL, LC_MOVE, BLINK;
};

struct Line {
  bool cyclic = false;
  double length = 0;
  std::vector<double> S;
  std::vector<V3> P, T, N;

  void at(double s, V3 &p, V3 &t, V3 &n) const
  {
    if (cyclic) {
      s = pymod(s, length);
    }
    else if (s < 0.0 || s > length) {
      const size_t e = s < 0.0 ? 0 : T.size() - 1;
      t = T[e];
      p = P[e] + t * (s < 0.0 ? s : s - length);
      n = N[e];
      return;
    }
    const int i = std::min(int(S.size()) - 2, std::max(0, bisect_right(S, s) - 1));
    const double f = (s - S[i]) / (S[i + 1] - S[i]);
    t = lerp(T[i], T[i + 1], f);
    const double l = t.length();
    t = l > 1e-9 ? t * (1.0 / l) : T[i];
    p = lerp(P[i], P[i + 1], f);
    n = {-t.y, t.x, 0.0};
  }
};

enum { END_NONE = 0, END_OPEN = 1, END_JUNCTION = 2 };
enum { STOP_SIGNAL = 0, STOP_ZEBRA = 1, STOP_JSIGNAL = 2, STOP_GIVEWAY = 3 };

struct Stop {
  double ss = 0;
  int kind = 0;
  /* Signal: the crossing's lights. */
  double green = 0, walk = 0, offset = 0;
  /* Junction stops. */
  int junction = -1, arm = -1, n = 0, g = 0;
};

struct Track {
  bool lane = true;
  double length = 0, vmax = 99;
  bool cyclic = false;
  /* Lane. */
  int line = -1, d = 1, k = 0;
  double a = 0, b = 0, off = 0, flow = 0;
  int start_kind = END_NONE, start_j = -1, start_arm = -1;
  int end_kind = END_NONE, end_j = -1, end_arm = -1;
  std::vector<int> turns;
  std::vector<Stop> stops;
  std::vector<std::pair<int, int>> siblings; /* (k, track), in the Python dict's order. */
  /* Turn. */
  char turn = 0;
  int junction = -1, arm_in = -1, exit = -1, yield_to = -1;
  std::vector<V3> pts;
  std::vector<double> acc;

  int sibling(int k2) const
  {
    for (const auto &[k_, t] : siblings) {
      if (k_ == k2) {
        return t;
      }
    }
    return -1;
  }
};

struct Junction {
  bool signals = false;
  double left = 0, right = 0, green = 0, arrow = 0, walk = 0, offset = 0;
  std::vector<int> group_of, opposite;
  int holder = -1, banned = -1;
  double since = 0.0, ban_until = -1e9;
};

struct LaneChange {
  bool active = false;
  int from = -1, to = -1;
  double t0 = 0, s0 = 0, dist = 0, done = 0;
  bool moving = false, has_done = false;
};

struct Car {
  int id = 0, track = -1, next = -1, kind = 0, colour = 0;
  double s = 0, v = 0, a = 0, v0 = 0, L = 0, W = 0, next_check = 0, stuck = 0;
  char want = 0;
  bool brake = false;
  LaneChange lc;
  std::vector<std::array<double, 9>> frames;
};

/* -------------------------------------------------------------------- */
/** \name Reading the description
 * \{ */

struct Reader {
  bool failed = false;

  PyObject *item(PyObject *dict, const char *key)
  {
    PyObject *v = PyDict_GetItemString(dict, key);
    if (v == nullptr && !failed) {
      PyErr_Format(PyExc_KeyError, "viz traffic: missing '%s'", key);
      failed = true;
    }
    return v;
  }
  double num(PyObject *dict, const char *key, double def = 0.0)
  {
    PyObject *v = PyDict_GetItemString(dict, key);
    if (v == nullptr || v == Py_None) {
      return def;
    }
    return PyFloat_AsDouble(v);
  }
  int integer(PyObject *dict, const char *key, int def = -1)
  {
    PyObject *v = PyDict_GetItemString(dict, key);
    if (v == nullptr || v == Py_None) {
      return def;
    }
    return int(PyLong_AsLong(v));
  }
  std::vector<double> doubles(PyObject *seq)
  {
    std::vector<double> r;
    PyObject *fast = PySequence_Fast(seq, "expected a sequence");
    if (fast == nullptr) {
      failed = true;
      return r;
    }
    const Py_ssize_t n = PySequence_Fast_GET_SIZE(fast);
    r.reserve(n);
    for (Py_ssize_t i = 0; i < n; i++) {
      r.push_back(PyFloat_AsDouble(PySequence_Fast_GET_ITEM(fast, i)));
    }
    Py_DECREF(fast);
    return r;
  }
  std::vector<int> ints(PyObject *seq)
  {
    std::vector<int> r;
    for (double d : doubles(seq)) {
      r.push_back(int(d));
    }
    return r;
  }
  std::vector<V3> v3s(PyObject *seq)
  {
    const std::vector<double> f = doubles(seq);
    std::vector<V3> r(f.size() / 3);
    for (size_t i = 0; i < r.size(); i++) {
      r[i] = {f[i * 3], f[i * 3 + 1], f[i * 3 + 2]};
    }
    return r;
  }
};

/** \} */

/* -------------------------------------------------------------------- */
/** \name The simulation
 * \{ */

struct Sim {
  Consts K;
  std::vector<Line> lines;
  std::vector<Track> tracks;
  std::vector<Junction> juncs;
  std::vector<double> car_weights, car_L, car_W;
  int n_colours = 0;
  double fps = 30, t = -30.0;
  int f0 = 1, f1 = 250;
  PyObject *rng = nullptr;
  bool error = false;

  std::vector<Car> cars; /* Car storage; the lists below hold indices. */
  std::vector<int> alive, done;
  std::vector<std::vector<int>> on;
  std::vector<std::vector<int>> merging;

  /* Random numbers: the Python generator's own methods, in the same order as the add-on. */
  double rng_call(const char *method, const char *fmt, double a = 0, double b = 0)
  {
    if (error) {
      return 0.0;
    }
    PyObject *r = fmt ? PyObject_CallMethod(rng, method, fmt, a, b) :
                        PyObject_CallMethod(rng, method, nullptr);
    if (r == nullptr) {
      error = true;
      return 0.0;
    }
    const double v = PyFloat_AsDouble(r);
    Py_DECREF(r);
    return v;
  }
  double random() { return rng_call("random", nullptr); }
  double uniform(double a, double b) { return rng_call("uniform", "dd", a, b); }
  double expovariate(double l) { return rng_call("expovariate", "d", l); }
  int choice(int n)
  {
    if (error) {
      return 0;
    }
    PyObject *range = PyObject_CallFunction((PyObject *)&PyRange_Type, "n", Py_ssize_t(n));
    PyObject *r = range ? PyObject_CallMethod(rng, "choice", "O", range) : nullptr;
    Py_XDECREF(range);
    if (r == nullptr) {
      error = true;
      return 0;
    }
    const int v = int(PyLong_AsLong(r));
    Py_DECREF(r);
    return v;
  }
  int choices(const std::vector<double> &weights)
  {
    if (error) {
      return 0;
    }
    PyObject *range = PyObject_CallFunction((PyObject *)&PyRange_Type, "n", Py_ssize_t(weights.size()));
    PyObject *w = PyList_New(Py_ssize_t(weights.size()));
    for (size_t i = 0; i < weights.size(); i++) {
      PyList_SET_ITEM(w, i, PyFloat_FromDouble(weights[i]));
    }
    PyObject *r = range ? PyObject_CallMethod(rng, "choices", "OO", range, w) : nullptr;
    Py_XDECREF(range);
    Py_DECREF(w);
    if (r == nullptr) {
      error = true;
      return 0;
    }
    const int v = int(PyLong_AsLong(PyList_GetItem(r, 0)));
    Py_DECREF(r);
    return v;
  }

  /* -- Signals. */

  char signal_state(const Stop &st, double tt) const
  {
    const double cyc = st.green + K.AMBER + K.ALL_RED + st.walk + K.PED_CLEAR;
    const double x = pymod(tt + st.offset, cyc);
    return x < st.green ? 'G' : (x < st.green + K.AMBER ? 'A' : 'R');
  }

  char arm_state(const Junction &J, int n_groups, int g, double tt, bool far) const
  {
    const double arrow = J.arrow > 0 ? J.arrow + K.AMBER + K.ALL_RED : 0.0;
    const double slot = J.green + K.AMBER + K.ALL_RED + arrow;
    const bool own = n_groups < 2;
    const double walk = (J.walk > 0 && own) ? J.walk + K.PED_CLEAR : 0.0;
    const double cyc = n_groups * slot + walk;
    const double x = pymod(tt + J.offset, cyc);
    const double x0 = g * slot;
    auto phase = [&](double a, double length) {
      return (a <= x && x < a + length) ? 'G' :
             ((a + length <= x && x < a + length + K.AMBER) ? 'A' : 'R');
    };
    char car = phase(x0, J.green);
    if (far && J.arrow > 0 && car == 'R') {
      car = phase(x0 + J.green + K.AMBER + K.ALL_RED, J.arrow);
    }
    return car;
  }

  /* -- Tracks. */

  void pos(const Track &tr, double s, V3 &p, V3 &fwd) const
  {
    if (tr.lane) {
      const double sr = tr.d > 0 ? tr.a + s : tr.b - s;
      V3 t_, n_;
      lines[tr.line].at(sr, p, t_, n_);
      p = p + n_ * tr.off;
      fwd = t_ * double(tr.d);
      return;
    }
    if (s <= 0.0) {
      V3 d = tr.pts[1] - tr.pts[0];
      const double l = d.length();
      d = l > 0 ? d * (1.0 / l) : V3{0, 0, 0};
      p = tr.pts[0] + d * s;
      fwd = d;
      return;
    }
    const int i = std::min(int(tr.acc.size()) - 2, std::max(0, bisect_right(tr.acc, s) - 1));
    const double seg = tr.acc[i + 1] - tr.acc[i];
    const double f = seg > 1e-9 ? (s - tr.acc[i]) / seg : 0.0;
    V3 d = tr.pts[i + 1] - tr.pts[i];
    const double l = d.length();
    d = l > 1e-9 ? d * (1.0 / l) : V3{1, 0, 0};
    if (s > tr.acc.back()) {
      p = tr.pts.back() + d * (s - tr.acc.back());
      fwd = d;
      return;
    }
    p = lerp(tr.pts[i], tr.pts[i + 1], f);
    fwd = d;
  }

  int match(int tin, char want) const
  {
    for (int t2 : tracks[tin].turns) {
      if (tracks[t2].turn == want) {
        return t2;
      }
    }
    return -1;
  }

  char want_of(int tin)
  {
    const Track &tr = tracks[tin];
    std::vector<int> lanes;
    if (tr.siblings.empty()) {
      lanes.push_back(tin);
    }
    else {
      for (const auto &[k_, t2] : tr.siblings) {
        lanes.push_back(t2);
      }
    }
    std::vector<char> kinds;
    for (int l : lanes) {
      for (int t2 : tracks[l].turns) {
        if (std::find(kinds.begin(), kinds.end(), tracks[t2].turn) == kinds.end()) {
          kinds.push_back(tracks[t2].turn);
        }
      }
    }
    if (kinds.empty()) {
      return 0;
    }
    std::sort(kinds.begin(), kinds.end());
    int first_turn = tr.turns.empty() ? -1 : tr.turns[0];
    if (first_turn < 0) {
      for (const auto &[k_, t2] : tr.siblings) {
        if (!tracks[t2].turns.empty()) {
          first_turn = tracks[t2].turns[0];
          break;
        }
      }
    }
    const Junction &J = juncs[tracks[first_turn].junction];
    std::vector<double> w;
    for (char k : kinds) {
      const double x = k == 'L' ? J.left : (k == 'R' ? J.right : std::max(0.0, 1.0 - J.left - J.right));
      w.push_back(x + 1e-6);
    }
    return kinds[choices(w)];
  }

  void choose(Car &c)
  {
    c.want = want_of(c.track);
    c.next = c.want ? match(c.track, c.want) : -1;
    c.stuck = 0.0;
  }

  int new_car(int track, double s, double v)
  {
    Car c;
    c.id = int(cars.size());
    c.kind = choices(car_weights);
    c.L = car_L[c.kind];
    c.W = car_W[c.kind];
    c.track = track;
    c.s = s;
    c.v = v;
    c.a = 0.0;
    c.v0 = tracks[track].vmax * uniform(0.88, 1.06);
    c.colour = choice(n_colours);
    c.next_check = t + uniform(0.0, 1.0);
    cars.push_back(c);
    choose(cars.back());
    return c.id;
  }

  /* -- Neighbours. */

  void sort_tracks()
  {
    for (auto &l : on) {
      l.clear();
    }
    for (int ci : alive) {
      const Car &c = cars[ci];
      on[c.track].push_back(ci);
      if (c.lc.active && c.lc.moving && c.lc.from != c.track) {
        on[c.lc.from].push_back(ci);
      }
    }
  }

  int ahead_on(int track, int ci, double base, double s_from, double &r_d) const
  {
    const Track &tr = tracks[track];
    const Car &c = cars[ci];
    int best = -1;
    double bd = 1e9;
    for (int oi : on[track]) {
      if (oi == ci) {
        continue;
      }
      const Car &o = cars[oi];
      double ds = o.s - s_from;
      if (tr.cyclic) {
        ds = pymod(ds, tr.length);
      }
      else if (ds < 0.0 || (ds == 0.0 && o.id < c.id)) {
        continue;
      }
      if (base + ds < bd) {
        best = oi;
        bd = base + ds;
      }
    }
    r_d = bd;
    return best;
  }

  int leader(int ci, int track, double s, double &r_gap) const
  {
    const Car &c = cars[ci];
    const Track &tr = tracks[track];
    double bd;
    int best = ahead_on(track, ci, 0.0, s, bd);
    const double rem = tr.length - s;
    if (best < 0 && !tr.cyclic && rem < 120.0) {
      const int nxt = tr.lane ? c.next : tr.exit;
      if (nxt >= 0) {
        std::vector<int> group = tr.lane ? tr.turns : std::vector<int>{nxt};
        for (int g : group) {
          for (int oi : on[g]) {
            if (oi == ci || (g != nxt && cars[oi].s > 8.0)) {
              continue;
            }
            if (rem + cars[oi].s < bd) {
              best = oi;
              bd = rem + cars[oi].s;
            }
          }
        }
        if (best < 0 && tr.lane && tracks[nxt].exit >= 0) {
          double d_;
          const int o = ahead_on(tracks[nxt].exit, ci, rem + tracks[nxt].length, 0.0, d_);
          if (o >= 0) {
            best = o;
            bd = d_;
          }
        }
      }
    }
    if (!tr.lane) {
      const double mine = tr.length - s;
      for (int g : merging[tr.exit]) {
        if (g == track) {
          continue;
        }
        for (int oi : on[g]) {
          const double d_ = mine - (tracks[g].length - cars[oi].s);
          if (0.0 <= d_ && d_ < bd) {
            best = oi;
            bd = d_;
          }
        }
      }
    }
    if (best < 0) {
      r_gap = 1e9;
      return -1;
    }
    r_gap = bd - (c.L + cars[best].L) / 2;
    return best;
  }

  int behind_on(int track, int ci, double s, double &r_gap) const
  {
    const Track &tr = tracks[track];
    const Car &c = cars[ci];
    int best = -1;
    double bd = 1e9;
    for (int oi : on[track]) {
      if (oi == ci) {
        continue;
      }
      double ds = s - cars[oi].s;
      if (tr.cyclic) {
        ds = pymod(ds, tr.length);
      }
      else if (ds < 0.0) {
        continue;
      }
      if (ds < bd) {
        best = oi;
        bd = ds;
      }
    }
    if (best < 0) {
      r_gap = 1e9;
      return -1;
    }
    r_gap = bd - (c.L + cars[best].L) / 2;
    return best;
  }

  double idm(double v, double v0, double gap, double dv) const
  {
    const double ss = K.GAP0 + std::max(0.0, v * K.HEADWAY + v * dv / (2 * std::sqrt(K.ACC * K.DEC)));
    return K.ACC * (1 - std::pow(v / std::max(0.1, v0), 4) - std::pow(ss / std::max(0.1, gap), 2));
  }

  /* -- Run. */

  void run()
  {
    const int sub = 2;
    const double dt = 1.0 / fps / sub;
    const double t_end = (f1 - f0) / fps;
    std::vector<int> lanes, entries;
    for (int i = 0; i < int(tracks.size()); i++) {
      if (tracks[i].lane) {
        lanes.push_back(i);
        if (tracks[i].start_kind == END_OPEN) {
          entries.push_back(i);
        }
      }
    }
    on.assign(tracks.size(), {});
    merging.assign(tracks.size(), {});
    for (int i = 0; i < int(tracks.size()); i++) {
      if (!tracks[i].lane) {
        merging[tracks[i].exit].push_back(i);
      }
    }

    /* The roads start with cars on them. */
    for (int tr : lanes) {
      const double flow = tracks[tr].flow;
      if (flow <= 0) {
        continue;
      }
      const double spacing = std::max(14.0, 0.5 * tracks[tr].vmax * 60.0 / flow);
      double s = uniform(2.0, spacing);
      while (s < tracks[tr].length - 8.0 && !error) {
        alive.push_back(new_car(tr, s, tracks[tr].vmax * 0.7));
        s += spacing * uniform(0.7, 1.3);
      }
    }
    std::vector<double> arrive(tracks.size(), 0.0);
    std::vector<char> has_arrive(tracks.size(), 0);
    for (int tr : entries) {
      if (tracks[tr].flow > 0) {
        arrive[tr] = t + expovariate(tracks[tr].flow / 60.0);
        has_arrive[tr] = 1;
      }
    }

    const int nj = int(juncs.size());
    auto key = [&](int j, int arm) { return j * 64 + arm; };
    std::vector<std::vector<char>> inside(nj);
    std::vector<int> crossing(nj * 64), coming(nj * 64), far_in(nj * 64), far_wait(nj * 64);

    int step = 0;
    while (t <= t_end + 1e-9 && !error) {
      sort_tracks();
      /* Arrivals at open road ends. */
      for (int tr : entries) {
        if (!has_arrive[tr] || t < arrive[tr]) {
          continue;
        }
        int last = -1;
        for (int oi : on[tr]) {
          if (last < 0 || cars[oi].s < cars[last].s) {
            last = oi;
          }
        }
        if (last < 0 || cars[last].s - cars[last].L / 2 > 12.0 + cars[last].v * 1.0) {
          const double v = last < 0 ? tracks[tr].vmax : std::min(tracks[tr].vmax, cars[last].v + 1.0);
          alive.push_back(new_car(tr, -2.5, v));
          arrive[tr] = t + std::max(1.5, expovariate(tracks[tr].flow / 60.0));
        }
      }
      sort_tracks();
      /* Which arms have cars in each junction. */
      for (auto &s_ : inside) {
        s_.clear();
      }
      std::fill(crossing.begin(), crossing.end(), 0);
      std::fill(coming.begin(), coming.end(), 0);
      std::fill(far_in.begin(), far_in.end(), 0);
      std::fill(far_wait.begin(), far_wait.end(), 0);
      for (int ci : alive) {
        const Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        if (!tr.lane) {
          auto &in = inside[tr.junction];
          if (std::find(in.begin(), in.end(), char(tr.arm_in)) == in.end()) {
            in.push_back(char(tr.arm_in));
          }
          if (tr.yield_to < 0) {
            crossing[key(tr.junction, tr.arm_in)]++;
          }
          else if (c.s < 0.8 * tr.length) {
            far_in[key(tr.junction, tr.arm_in)]++;
          }
        }
        else if (tr.end_kind == END_JUNCTION) {
          const double rem = tr.length - (c.s + c.L / 2);
          if (c.next >= 0 && tracks[c.next].yield_to < 0 && rem < c.v * 6.0 + 10.0 &&
              (c.v > 1.0 || rem < 2.0) && c.a > -1.0)
          {
            coming[key(tr.end_j, tr.end_arm)]++;
          }
          if (c.next >= 0 && tracks[c.next].yield_to >= 0 && rem < 3.0) {
            far_wait[key(tr.end_j, tr.end_arm)]++;
          }
        }
      }
      for (int j = 0; j < nj; j++) {
        Junction &J = juncs[j];
        if (J.signals || J.holder < 0) {
          continue;
        }
        std::vector<int> near;
        for (int ci : alive) {
          const Car &c = cars[ci];
          const Track &tr = tracks[c.track];
          if (tr.lane && tr.end_kind == END_JUNCTION && tr.end_j == j &&
              tr.length - (c.s + c.L / 2) < 6.0)
          {
            if (std::find(near.begin(), near.end(), tr.end_arm) == near.end()) {
              near.push_back(tr.end_arm);
            }
          }
        }
        const auto &in = inside[j];
        if (std::find(in.begin(), in.end(), char(J.holder)) == in.end()) {
          const bool holder_near = std::find(near.begin(), near.end(), J.holder) != near.end();
          const bool others = int(near.size()) > (holder_near ? 1 : 0);
          if (!holder_near || (others && t - J.since > 8.0)) {
            if (holder_near) {
              J.banned = J.holder;
              J.ban_until = t + 4.0;
            }
            J.holder = -1;
          }
        }
      }
      std::vector<int> changing;
      for (int ci : alive) {
        if (cars[ci].lc.active) {
          changing.push_back(ci);
        }
      }
      auto lc_clash = [&](int ci, int tr, int t2) {
        for (int oi : changing) {
          const Car &o = cars[oi];
          if (oi != ci &&
              (o.lc.to == tr || o.lc.to == t2 || o.lc.from == tr || o.lc.from == t2) &&
              std::abs(o.s - cars[ci].s) < 15.0)
          {
            return true;
          }
        }
        return false;
      };
      auto start_lc = [&](int ci, int from, int to) {
        LaneChange &lc = cars[ci].lc;
        lc = LaneChange();
        lc.active = true;
        lc.from = from;
        lc.to = to;
        lc.t0 = t;
        changing.push_back(ci);
      };

      /* Lane changes to the lane that turns where the car wants to go. */
      for (int ci : alive) {
        Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        if (!tr.lane || c.lc.active || !c.want || c.next >= 0 || t < c.next_check) {
          continue;
        }
        const double rem = tr.length - c.s;
        if (rem > 250.0 || rem < 10.0) {
          continue;
        }
        c.next_check = t + 0.5;
        int best_k = 0;
        bool any = false;
        for (const auto &[k2, t2] : tr.siblings) {
          if (match(t2, c.want) >= 0) {
            if (!any || std::abs(k2 - tr.k) < std::abs(best_k - tr.k)) {
              best_k = k2;
            }
            any = true;
          }
        }
        if (!any) {
          continue;
        }
        const int k2 = tr.k + (best_k > tr.k ? 1 : -1);
        const int t2 = tr.sibling(k2);
        if (t2 < 0) {
          continue;
        }
        double ng, fg;
        leader(ci, t2, c.s, ng);
        const int fo = behind_on(t2, ci, c.s, fg);
        if (ng < std::max(6.0, c.v * 0.8) || fg < std::max(5.0, (fo >= 0 ? cars[fo].v : 0.0) * 0.9) ||
            lc_clash(ci, c.track, t2))
        {
          continue;
        }
        start_lc(ci, c.track, t2);
      }
      sort_tracks();
      /* Lane changes: pass a slow car, then move back towards the kerb. */
      for (int ci : alive) {
        Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        if (!tr.lane || c.lc.active || t < c.next_check || tr.siblings.size() < 2) {
          continue;
        }
        c.next_check = t + 1.0;
        const double rem = tr.length - c.s;
        if ((!tr.cyclic && tr.end_kind != END_OPEN && rem < 70.0) || c.v < 3.0) {
          continue;
        }
        bool stop_near = false;
        for (const Stop &st : tr.stops) {
          if (0.0 < st.ss - c.s && st.ss - c.s < 45.0) {
            stop_near = true;
          }
        }
        if (stop_near) {
          continue;
        }
        const int nl = int(tr.siblings.size());
        double lg;
        const int ld = leader(ci, c.track, c.s, lg);
        std::vector<int> options;
        if (ld >= 0 && lg < 35.0 && cars[ld].v < 0.9 * c.v0 && tr.k > 0) {
          options.push_back(tr.k - 1);
        }
        if (tr.k < nl - 1 && (ld < 0 || lg > 50.0 || cars[ld].v > c.v0 * 0.95)) {
          options.push_back(tr.k + 1);
        }
        if (c.want) {
          std::vector<int> keep;
          for (int k2 : options) {
            const int t2 = tr.sibling(k2);
            if (t2 >= 0 && match(t2, c.want) >= 0) {
              keep.push_back(k2);
            }
          }
          options = keep;
          if (c.next >= 0 && rem < 150.0) {
            options.clear();
          }
        }
        for (int k2 : options) {
          const int t2 = tr.sibling(k2);
          if (t2 < 0) {
            continue;
          }
          double ng, fg;
          const int nd = leader(ci, t2, c.s, ng);
          const int fo = behind_on(t2, ci, c.s, fg);
          if (ng < std::max(12.0, c.v * 1.2) ||
              fg < std::max(9.0, (fo >= 0 ? cars[fo].v : 0.0) * 1.2))
          {
            continue;
          }
          if (k2 < tr.k && nd >= 0 && cars[nd].v < (ld >= 0 ? cars[ld].v : 99.0) + 1.0) {
            continue;
          }
          if (lc_clash(ci, c.track, t2)) {
            continue;
          }
          if (random() < 0.5) {
            start_lc(ci, c.track, t2);
            break;
          }
        }
      }
      sort_tracks();
      /* Accelerations. */
      for (int ci : alive) {
        Car &c = cars[ci];
        const Track &tr = tracks[c.track];
        double v0 = tr.lane ? c.v0 : std::min(c.v0, tr.vmax);
        if (tr.lane && c.next >= 0 && tracks[c.next].turn != 'S') {
          v0 = std::min(v0, std::sqrt(tracks[c.next].vmax * tracks[c.next].vmax +
                                      2 * 1.6 * std::max(0.0, tr.length - c.s)));
        }
        double acc = idm(c.v, v0, 1e9, 0.0);
        if (tr.lane && c.next < 0 && tr.end_kind == END_JUNCTION) {
          if (c.v < 0.3 && tr.length - (c.s + c.L / 2) < 30.0 && !c.lc.active) {
            c.stuck += 1.0 / fps / sub;
            if (c.stuck > 4.0 && !tr.turns.empty()) {
              c.next = tr.turns[choice(int(tr.turns.size()))];
              c.want = tracks[c.next].turn;
            }
          }
          if (c.next < 0) {
            acc = std::min(acc, idm(c.v, v0, std::max(0.05, tr.length - 1.0 - (c.s + c.L / 2)), c.v));
          }
        }
        int tracks_now[2] = {c.track, -1};
        if (c.lc.active && c.lc.moving && c.lc.from != c.track) {
          tracks_now[1] = c.lc.from;
        }
        for (int tk : tracks_now) {
          if (tk < 0) {
            continue;
          }
          double g;
          const int o = leader(ci, tk, c.s, g);
          if (o >= 0) {
            acc = std::min(acc, idm(c.v, v0, g, c.v - cars[o].v));
          }
        }
        for (const Stop &st : tr.stops) {
          double gap = st.ss - (c.s + c.L / 2);
          if (gap > 120.0) {
            continue;
          }
          if (st.kind == STOP_SIGNAL) {
            if (gap < -0.5) {
              continue;
            }
            const char s_ = signal_state(st, t);
            if (s_ == 'G' || (s_ == 'A' && c.v * c.v / (2 * 3.5) > gap + 1.0)) {
              continue;
            }
          }
          else if (st.kind == STOP_ZEBRA) {
            continue; /* Only stops for people, and there are none here. */
          }
          else if (st.kind == STOP_JSIGNAL) {
            Junction &J = juncs[st.junction];
            const double to_box = tr.length - (c.s + c.L / 2);
            if (to_box < -0.2) {
              continue;
            }
            const bool past = gap < -0.5;
            const bool far = c.next >= 0 && tracks[c.next].yield_to >= 0;
            const char s_ = arm_state(J, st.n, st.g, t, far);
            bool go = past || s_ == 'G' || (s_ == 'A' && c.v * c.v / (2 * 3.5) > gap + 1.0);
            const int mine = J.group_of[st.arm];
            bool wait = false;
            for (char x : inside[st.junction]) {
              if (J.group_of[int(x)] != mine) {
                wait = true;
              }
            }
            const int opp_arm = J.opposite[st.arm];
            if (!far && opp_arm >= 0 && far_in[key(st.junction, opp_arm)] && !past) {
              wait = true;
            }
            if (far) {
              const int y = tracks[c.next].yield_to;
              const int opp = key(st.junction, y);
              const bool clear = !coming[opp] && !crossing[opp] && !far_in[opp] &&
                                 !(far_wait[opp] && y < st.arm);
              if (!clear) {
                wait = true;
              }
              else if (s_ == 'A' && gap < 3.0) {
                go = true;
              }
            }
            if (c.next >= 0) {
              double d_;
              const int o = ahead_on(tracks[c.next].exit, ci, 0.0, 0.0, d_);
              if (o >= 0 && cars[o].s - cars[o].L / 2 < c.L + 2.5 && cars[o].v < 2.0) {
                wait = true;
              }
            }
            if (go && !wait) {
              continue;
            }
            if (past) {
              gap = to_box - 0.3;
            }
          }
          else {
            const double to_box = tr.length - (c.s + c.L / 2);
            if (to_box < -0.2) {
              continue;
            }
            Junction &J = juncs[st.junction];
            if (J.holder == st.arm) {
              continue;
            }
            if (J.holder < 0 && (J.banned != st.arm || t >= J.ban_until)) {
              bool others_inside = false;
              for (char x : inside[st.junction]) {
                if (int(x) != st.arm) {
                  others_inside = true;
                }
              }
              if (!others_inside && gap < 25.0) {
                J.holder = st.arm;
                J.since = t;
                continue;
              }
            }
            gap = gap < -0.5 ? std::min(gap, to_box - 0.3) : gap;
          }
          acc = std::min(acc, idm(c.v, v0, std::max(0.05, gap + K.GAP0 - 0.3), c.v));
        }
        c.a = std::max(-8.0, acc);
      }
      /* Move. */
      std::vector<int> gone;
      for (int ci : alive) {
        Car &c = cars[ci];
        const double v = std::max(0.0, c.v + c.a * dt);
        c.s += (c.v + v) / 2 * dt;
        c.v = v;
        if (c.lc.active) {
          LaneChange &lc = c.lc;
          if (!lc.moving && t >= lc.t0 + K.LC_SIGNAL) {
            lc.moving = true;
            lc.s0 = c.s;
            lc.dist = std::max(12.0, c.v * K.LC_MOVE);
            c.track = lc.to;
            c.next = c.want ? match(c.track, c.want) : -1;
          }
          if (lc.moving && !lc.has_done && c.s - lc.s0 >= lc.dist) {
            lc.has_done = true;
            lc.done = t;
          }
          if (lc.has_done && t >= lc.done + 0.6) {
            lc.active = false;
          }
        }
        const Track &tr = tracks[c.track];
        if (tr.cyclic) {
          c.s = pymod(c.s, tr.length);
        }
        else if (c.s > tr.length) {
          if (tr.lane && c.next >= 0) {
            c.s -= tr.length;
            c.track = c.next;
            c.next = -1;
            c.lc.active = false;
          }
          else if (!tr.lane) {
            c.s -= tr.length;
            c.track = tr.exit;
            choose(c);
          }
          else if (tr.end_kind == END_OPEN && c.s - c.L / 2 > tr.length + 1.0) {
            gone.push_back(ci);
          }
        }
        const bool on_ = c.a < -0.6 || c.v < 0.5;
        const bool off = c.a > -0.15 && c.v > 0.8;
        c.brake = on_ ? true : (off ? false : c.brake);
      }
      for (int ci : gone) {
        alive.erase(std::find(alive.begin(), alive.end(), ci));
        done.push_back(ci);
      }
      /* Record at frames. */
      if (step % sub == 0 && t >= -1e-9) {
        const double frame = f0 + std::nearbyint(t * fps);
        for (int ci : alive) {
          Car &c = cars[ci];
          V3 p, fwd;
          pos(tracks[c.track], c.s, p, fwd);
          double il = 0, ir = 0;
          const double blink = pymod(t * K.BLINK * 2, 2) < 1 ? 1.0 : 0.0;
          double yaw_extra = 0.0;
          if (c.lc.active) {
            V3 pa, pb, f_;
            pos(tracks[c.lc.from], c.s, pa, f_);
            pos(tracks[c.lc.to], c.s, pb, f_);
            const double x = c.lc.moving ? (c.s - c.lc.s0) / c.lc.dist : -1.0;
            const double e = x < 0 ? 0.0 : (x > 1 ? 1.0 : x * x * (3 - 2 * x));
            p = lerp(pa, pb, e);
            const V3 left{-fwd.y, fwd.x, 0.0};
            if (0.0 <= x && x <= 1.0) {
              const double de = 6 * x * (1 - x) / c.lc.dist;
              yaw_extra = std::atan((pb - pa).dot(left) * de);
            }
            const bool side_left = (pb - pa).dot(left) > 0;
            il = side_left ? blink : 0.0;
            ir = side_left ? 0.0 : blink;
          }
          const Track &tr = tracks[c.track];
          char turn = 0;
          if (!tr.lane && tr.turn != 'S' && c.s < 0.85 * tr.length) {
            turn = tr.turn;
          }
          else if (tr.lane && c.next >= 0 && tracks[c.next].turn != 'S' && tr.length - c.s < 45.0) {
            turn = tracks[c.next].turn;
          }
          if (turn == 'L') {
            il = blink;
            ir = 0.0;
          }
          else if (turn == 'R') {
            il = 0.0;
            ir = blink;
          }
          const double yaw = std::atan2(fwd.y, fwd.x) + yaw_extra;
          c.frames.push_back({frame, p.x, p.y, p.z, yaw, c.brake ? 1.0 : 0.0, il, ir, double(c.track)});
        }
      }
      t += dt;
      step++;
    }
  }
};

static bool read_sim(PyObject *desc, Sim &sim)
{
  Reader R;
  sim.fps = R.num(desc, "fps");
  sim.f0 = R.integer(desc, "f0");
  sim.f1 = R.integer(desc, "f1");
  PyObject *k = R.item(desc, "consts");
  if (R.failed) {
    return false;
  }
  sim.K = {R.num(k, "ACC"),
           R.num(k, "DEC"),
           R.num(k, "GAP0"),
           R.num(k, "HEADWAY"),
           R.num(k, "AMBER"),
           R.num(k, "ALL_RED"),
           R.num(k, "PED_CLEAR"),
           R.num(k, "LC_SIGNAL"),
           R.num(k, "LC_MOVE"),
           R.num(k, "BLINK")};
  sim.car_weights = R.doubles(R.item(desc, "car_weights"));
  sim.car_L = R.doubles(R.item(desc, "car_L"));
  sim.car_W = R.doubles(R.item(desc, "car_W"));
  sim.n_colours = R.integer(desc, "n_colours", 1);
  if (R.failed) {
    return false;
  }

  PyObject *lines = R.item(desc, "lines");
  if (R.failed) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(lines); i++) {
    PyObject *d = PyList_GetItem(lines, i);
    Line l;
    l.cyclic = R.integer(d, "cyclic", 0) != 0;
    l.length = R.num(d, "length");
    l.S = R.doubles(R.item(d, "S"));
    l.P = R.v3s(R.item(d, "P"));
    l.T = R.v3s(R.item(d, "T"));
    l.N = R.v3s(R.item(d, "N"));
    sim.lines.push_back(std::move(l));
  }
  PyObject *juncs = R.item(desc, "juncs");
  if (R.failed) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(juncs); i++) {
    PyObject *d = PyList_GetItem(juncs, i);
    Junction J;
    J.signals = R.integer(d, "signals", 0) != 0;
    J.left = R.num(d, "left");
    J.right = R.num(d, "right");
    J.green = R.num(d, "green");
    J.arrow = R.num(d, "arrow");
    J.walk = R.num(d, "walk");
    J.offset = R.num(d, "offset");
    J.group_of = R.ints(R.item(d, "group_of"));
    J.opposite = R.ints(R.item(d, "opposite"));
    sim.juncs.push_back(std::move(J));
  }
  PyObject *tracks = R.item(desc, "tracks");
  if (R.failed) {
    return false;
  }
  for (Py_ssize_t i = 0; i < PyList_Size(tracks); i++) {
    PyObject *d = PyList_GetItem(tracks, i);
    Track t;
    t.lane = R.integer(d, "lane", 1) != 0;
    t.length = R.num(d, "length");
    t.vmax = R.num(d, "vmax", 99.0);
    t.cyclic = R.integer(d, "cyclic", 0) != 0;
    t.turns = R.ints(R.item(d, "turns"));
    t.exit = R.integer(d, "exit");
    if (t.lane) {
      t.line = R.integer(d, "line");
      t.a = R.num(d, "a");
      t.b = R.num(d, "b");
      t.d = R.integer(d, "d");
      t.k = R.integer(d, "k");
      t.off = R.num(d, "off");
      t.flow = R.num(d, "flow");
      t.start_kind = R.integer(d, "start_kind", 0);
      t.start_j = R.integer(d, "start_j");
      t.start_arm = R.integer(d, "start_arm");
      t.end_kind = R.integer(d, "end_kind", 0);
      t.end_j = R.integer(d, "end_j");
      t.end_arm = R.integer(d, "end_arm");
      const std::vector<int> sib = R.ints(R.item(d, "siblings"));
      for (size_t j = 0; j + 1 < sib.size(); j += 2) {
        t.siblings.emplace_back(sib[j], sib[j + 1]);
      }
      PyObject *stops = R.item(d, "stops");
      if (R.failed) {
        return false;
      }
      for (Py_ssize_t j = 0; j < PyList_Size(stops); j++) {
        PyObject *sd = PyList_GetItem(stops, j);
        Stop st;
        st.ss = R.num(sd, "ss");
        st.kind = R.integer(sd, "kind", 0);
        st.green = R.num(sd, "green");
        st.walk = R.num(sd, "walk");
        st.offset = R.num(sd, "offset");
        st.junction = R.integer(sd, "junction");
        st.arm = R.integer(sd, "arm");
        st.n = R.integer(sd, "n", 0);
        st.g = R.integer(sd, "g", 0);
        t.stops.push_back(st);
      }
    }
    else {
      const std::string turn = [&]() {
        PyObject *s = PyDict_GetItemString(d, "turn");
        return s ? std::string(PyUnicode_AsUTF8(s)) : std::string("S");
      }();
      t.turn = turn.empty() ? 'S' : turn[0];
      t.junction = R.integer(d, "junction");
      t.arm_in = R.integer(d, "arm_in");
      t.yield_to = R.integer(d, "yield_to");
      t.pts = R.v3s(R.item(d, "pts"));
      t.acc = R.doubles(R.item(d, "acc"));
    }
    sim.tracks.push_back(std::move(t));
  }
  return !R.failed && !PyErr_Occurred();
}

static PyObject *viz_traffic_simulate(PyObject * /*self*/, PyObject *args)
{
  PyObject *desc, *rng;
  if (!PyArg_ParseTuple(args, "O!O:simulate", &PyDict_Type, &desc, &rng)) {
    return nullptr;
  }
  Sim sim;
  sim.rng = rng;
  if (!read_sim(desc, sim)) {
    if (!PyErr_Occurred()) {
      PyErr_SetString(PyExc_ValueError, "viz traffic: bad description");
    }
    return nullptr;
  }
  sim.run();
  if (sim.error) {
    return nullptr;
  }
  /* [(id, type index, colour index, [(frame, x, y, z, yaw, brake, ind_l, ind_r, track), ...])] */
  std::vector<int> order = sim.done;
  order.insert(order.end(), sim.alive.begin(), sim.alive.end());
  PyObject *result = PyList_New(0);
  for (int ci : order) {
    const Car &c = sim.cars[ci];
    if (c.frames.empty()) {
      continue;
    }
    PyObject *frames = PyList_New(Py_ssize_t(c.frames.size()));
    for (size_t i = 0; i < c.frames.size(); i++) {
      const auto &f = c.frames[i];
      PyList_SET_ITEM(frames,
                      i,
                      Py_BuildValue("(idddddddi)",
                                    int(f[0]),
                                    f[1],
                                    f[2],
                                    f[3],
                                    f[4],
                                    f[5],
                                    f[6],
                                    f[7],
                                    int(f[8])));
    }
    PyObject *item = Py_BuildValue("(iiiN)", c.id, c.kind, c.colour, frames);
    PyList_Append(result, item);
    Py_DECREF(item);
  }
  return result;
}

static PyMethodDef viz_traffic_methods[] = {
    {"simulate",
     viz_traffic_simulate,
     METH_VARARGS,
     "simulate(description, rng) -> cars\n\nThe car simulation of viz_traffic, in C++."},
    {nullptr, nullptr, 0, nullptr},
};

static PyModuleDef viz_traffic_module = {
    PyModuleDef_HEAD_INIT,
    "_viz_traffic",
    "BlenderViz traffic simulation, in C++.",
    -1,
    viz_traffic_methods,
    nullptr,
    nullptr,
    nullptr,
    nullptr,
};

}  // namespace

PyObject *BPyInit__viz_traffic()
{
  return PyModule_Create(&viz_traffic_module);
}

}  // namespace blender
