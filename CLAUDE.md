# BlenderViz: notes for Claude

BlenderViz is a fork of Blender 5.2.5 aimed at architectural visualisation.
- Repo: `D:\Blender_Experimental\blender`, branch `edit-poly-stack`, remote `fork` (MirrorVisuals/BlenderViz).
- Build: `D:\Blender_Experimental\build_windows_x64_vc17_Release`.

## How to answer
- **Answer TLDR.** Keep it short: the result first, a few bullets at most, no recaps of the steps.
- Show screenshots or renders when they help (before/after sheets for visual changes).
- Say plainly when something doesn't work or looks fake. Don't oversell a result.

## Rules
- **Commits:** commit locally only. Never push unless the user says so. End every commit message with:
  ```
  Co-Authored-By: Claude <noreply@anthropic.com>
  ```
- **No brand names** in the UI, code names or the web page (no logos, no car makes).
- **Never ship purchased assets.** For example, the iMeshh car library is used from the user's own install and is never copied into the repo.
- **C++ first:** new features are written in C++. Python only for UI panels and menus. Don't keep a Python copy once a C++ version exists.
- **Colour management:** the user works in ACES (their own OCIO config at `D:\3D_Max_Materials\Lut_Library\build\5.2\config.ocio`). Don't change colour management. No Khronos PBR Neutral, no "Sky Look".
- Don't delete existing features when adding an alternative. Add it as an option and keep the current look as the default.
- Ask before anything hard to undo: deleting files, pushing, rewriting history.

## Build and test (from `D:\Blender_Experimental`)
- `QUICK_BUILD.bat`: incremental build plus install, log in `check_logs\quick_build.txt` (ends with `BUILD OK` / `BUILD FAILED`).
  - A Cycles kernel change rebuilds the CUDA kernel (about 6 min).
  - A change in `DNA_*.h` rebuilds most of Blender (about 12 min).
- Run Blender: `build_windows_x64_vc17_Release\bin\Release\blender.exe -b --factory-startup --python <script>`.
- The GPU is CUDA (not OptiX): `prefs.compute_device_type = 'CUDA'`.
- Tests (in `blender\tests\python`):
  - `bl_cycles_sky_clouds.py`: sky, cirrus, cumulus. Run with `CHECK_SKY_ONLY.bat`; must end with `RESULT: ALL PASSED`.
  - `bl_traffic.py`: traffic and people. Run with `TRAFFIC_CHECK.bat`. `test_people` has a known old failure.
  - `bl_viz_roundtrip.py`.
- Test renders: `cumulus_renders.py` writes `check_logs\cumulus\*.png`, `cirrus_up.py` writes `check_logs\cirrus_up\*.png`, `vshots.py`/`vrender.py` render traffic video shots.
- Overwriting PNGs on this drive sometimes fails silently, so use new file names per run.
- The `RUNNER2.bat` / `check_logs\run_request.txt` runner is only needed when Claude works from the cloud chat. In Claude Code on this PC, run the bats directly.

## Where things are
- **Sky / clouds (Cycles):**
  - `intern/cycles/kernel/svm/sky.h`
  - `sky_clouds.h` (cirrus: photo cloud maps and procedural)
  - `sky_cumulus.h` (3D cumulus: Perlin-Worley noise, multiple scattering, sun colour by height)
  - `intern/cycles/scene/shader_nodes.cpp` (`cumulus_data`, `sun_irradiance_at`)
  - UI: `intern/cycles/blender/addon/ui.py`
  - Cloud map photos: `scripts/presets/cycles/cloud_maps`
- **Traffic and people:**
  - C++ module `_viz_traffic`: `source/blender/python/intern/bpy_viz_traffic.cc` (wheel keys, simplifier, ground grid, pedestrians)
  - `scripts/startup/viz_traffic.py` (roads, junctions, kerb ramps, cars)
  - `scripts/startup/viz_traffic_models.py` (car models from the user's iMeshh library: stand-ins, wheels, paint, lights)
- **Blender 5.2 API notes:**
  - Geometry Nodes modifier inputs: `md.properties.inputs.<Socket_N>.value`.
  - Video output: set `image_settings.media_type = 'VIDEO'` before `file_format = 'FFMPEG'`.
  - Iterate `list(coll.all_objects)` when removing objects.

## Working style
- Start a new session per topic. Read `TODO.md` first and update it when a task is done.
- For visual changes, render before and after, look at them, and show the user one comparison sheet.
