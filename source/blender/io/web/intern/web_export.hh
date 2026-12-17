/* SPDX-FileCopyrightText: 2026 Blender Authors
 *
 * SPDX-License-Identifier: GPL-2.0-or-later */

/** \file
 * \ingroup web
 */

#pragma once

#include "IO_web.hh"

namespace blender::io::web {

bool export_web(bContext *C, const WebExportParams &params);

}  // namespace blender::io::web
