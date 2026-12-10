/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup pythonintern
 */

#pragma once

#include <Python.h>

namespace blender {

/** The `_viz_people` module: BlenderViz people in C++. */
PyObject *BPyInit__viz_people();

}  // namespace blender
