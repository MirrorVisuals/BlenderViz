# BlenderViz TODO

Keep this short. Move items to "Done" with the commit id when finished.

## Next
- **Dome light, later:** EEVEE support for the projection, a viewport preview of the hemisphere and ground disc instead of the sphere empty.
- **Roundabouts, later:** two-lane rings; option for a grass island; faster paths on large rings (now about 15 km/h on every size).
- **Cycle lanes, later:** a separate cycle ring round roundabouts (bikes now share the car ring, slow under heavy traffic); red bike crossings with block markings through junctions; two-stage left turns for bikes; pedalling; riders from the user's library if they get some (now a built-in stand-in).
- **Trams, later:** trams waiting for people still getting on; turning trams; a tram model of the user's bending at its joints (only the built-in tram bends now).
- **Buses, later:** bus bays (pull in out of the lane); bus lanes; buses turning along a route; people getting on and off.
- **360 Tour Editor, later:** comments on tours for clients; private tours (password or a private host); hotspot icons per hotspot; drag hotspots straight from a node link onto the 360 view; a tour-wide music / narration track; test the Publish and Switch buttons end to end with a second GitHub account.
- **Waiting pedestrians:** in shot 4 of the traffic video, the couple at the zebra crossing still stand very close. Maybe make them a walking pair.

- **Web Page export, later:** an offline option that ships the renderer library inside the page (it loads from a CDN now); faster collision on heavy scenes (a BVH, now plain raycasts); armature and shape-key animation (only object movement now); test walk mode with a touch screen.

## Later
- **Cirrus overhead looks soft.** The cloud-map photos have little detail at the zenith.
  - Already tried and reverted: noise wisps, and fibres generated in code ("Sharp Detail"). Both looked fake.
  - The real fix is better photos: fisheye shots taken straight up, or HDRIs with a sharp zenith.
  - 2026-12-11 test (`check_logs\cirrus_ai`): the maps are satellite data (visible bands at 20 m, native 10 m). SeedVR2 7B upscale: barely sharper. SDXL img2img (denoise 0.35, large scales kept from the data): real-looking fibres in the map, but they hardly show in the render. Inside the clouds the render has almost no tonal contrast, so the shading (and edge softness 0.2 = about 50 m overhead) is now the bottleneck, not the map.
  - Reference photos (look only, some are stock, never ship): `cloud_sources\reference`. Compared with them, the renders overhead lack: contrast against a deep blue sky, striated fibres inside (ours are lumpy, maybe Detail noise), and at sunset the overhead cirrus is too dark and brown (real: bright pink while the sun is a few degrees below the horizon).
  - New sky builder `cloud_sources\sky_build.py`: Sentinel-2 .SAFE zips (several tiles, about 210 km), opacity from band 10 (cirrus) or the visible bands (cells), optional Z-Image repaint (whole scene at 20 m plus 5 m overhead), optional shading from thickness (green channel). Tiles also come without a login from Google's public archive (`cloud_sources\candidates\fetch_gcs.py`).
  - Z-Image repaint (strength 0.5) of the Streaks scene: fibrous overhead, user liked it ("Test Streaks Painted", not shipped). Check the Z-Image licence before shipping any painted map. For cloudlets it makes spiky frost, so the Mackerel Sky is the data unpainted.
  - Tried: the cirrus layer of 2026-07-24 (`check_logs\cirrus210`). Band 10 runs strong there (gain 0.25 needed), the visible sharpening pulls in the low cells below (`--no_sharpen`), and what is left is an even cirrostratus veil: flat haze in the render; the Z-Image repaint lost the veil and drew arcs. Not usable.
  - Biscay 2026-05-30 works (`check_logs\biscay`): band 10 gain 0.35, floor at the 45th percentile (else overcast), overhead at a partly cloudy spot (4430, 3630). Shipped as Cirrus Wide. Its overhead is still soft (band 10 is 60 m); the Z-Image repaint did not help (soft, plus a few drawn-looking hooks).
  - The 2026 products read band 10 about 0.1 above zero everywhere; the old Browser exports did not. Worth checking before more scenes.
  - True cirrocumulus is too small for 20 m data; the mackerel cells are low cloud shrunk 3x (about 3 degrees).
- **Cumulus:** crisper shapes up close. The low parts of tall clouds could be darker (shadow from the clouds below).
- **Groups:**
  - An appended group brings only its box.
  - An open group looks the same as a closed one.
  - Box select picks members of a closed group.
- **Housekeeping:**
  - Move the loose test scripts and bats in `D:\Blender_Experimental` into `tools/`.
  - Delete the `StabilityMatrix-win-x64.old` folder (ask first).
- **Upstream:** contributor agreement and devtalk post.
- **Push:** the local commits are not pushed. Ask the user before pushing.

## Done (recent)
- `1c8a1572bbc` Web Page export (File > Export > Web Page, `wm.web_export`, C++ in `source/blender/io/web`): glTF scene + real-time WebGPU page (WebGL 2 fallback); lights and shadows, Principled materials, HDRI world, scene camera; orbit and walk, toolbar, click-for-info (`web_info` property). Test: `check_logs\web_export_check.py`.
- Clone and Align (Object menu, `object.clone_align`, C++): select sources, click destinations, Enter; redo panel aligns position (pivot/center, local offset), orientation (per axis, offset), scale, Copy/Instance, link to destination, keep/hide/delete destinations. Test: `clone_align_check.py`. Later: try the click-to-pick mode in the GUI more, a pick-by-name list.
- Lighting toolbar (header + Lighting tab): Camera from View, a button per light and area shape, Light Lister, Camera Lister (`30bc2f23207`); Dome Light with Infinite / Finite / Ground Projection in the Cycles kernel (`f605aa3aa5c`), Shadow Catcher Ground (`b0f9791a83b`); Material Preset dropdown (34 presets, C++ node setups).
- `d897624f64e` CI builds (`.github/workflows/build-release.yml`): Windows x64 + Linux x64 with CUDA (sm_75-sm_120), macOS arm64; push to `ci-build` or run by hand = artifacts, push a `v*` tag = draft release. Fork LFS files moved to normal git (GitHub takes no LFS uploads to a public fork). Later: OptiX/HIP, signed macOS app, ccache.
- `f0b5a6efa3d` 360 Tour (Tour tab): camera-based first version, since replaced by the 360 Tour Editor.
- `4fb46ba8f6a`..`24504a6ad38` 360 Tour Editor (Editor Type menu), replacing the camera-based Tour tab and `_viz_tour`:
  - Node-based tours from a folder of panoramas; a socket per connection, two-way or one-way; hotspots and info points placed in a 360 view; panorama switching from the sidebar; floor-plan pins with north.
  - Preview in the browser; Export; one-click Publish Online to GitHub Pages (sign-in, repository and Pages made for you).
  - Client sites with a home page each, organisations and invited repositories, Use Existing Repository, Replace Online Tour, account area.
  - Share / Embed (sidebar and home page cards); Modern, Classic and Minimal styles.
- `d4a0b3cfd2b` Mesh Blend nodes: blend materials where meshes meet (Geometry Nodes: Add > Geometry > Sample; Shader: Add > Input, Cycles ray-traced, EEVEE screen-space). Later: test the OSL path.
- `295d1f67b08` Physics drop (Scatter tab): selected objects fall and settle on the scene; Spray Copies drops linked copies under the cursor (C++ on a temporary Bullet world).
- `f66c1dd2ed9` Trams in the middle of the street with platforms; through roundabouts (across the island or round the ring); the tram bends at its joints.
- `8816ba3f137` Unsignalled junctions: no touches (cars past stopping keep their right of way; 0 in 46 seeded runs).
- `341797080cf` Trams: tram lines per street, rails, tram stops, 30 m stand-in tram or the user's model.
- `4f63e93d794` Buses: routes per street, bus stops with shelters, dwell at stops; bus model from the user's file or a stand-in.
- `ceffbc4225c` Cycle lanes (painted or separate path, per street) with cyclists; roundabout zebras and shark teeth.
- `0d5de0295f2` Roundabouts: single lane, radius 9-40 m, give way on entry, island and kerbed corners, preset.
- `67e363843d1` People: no foot sliding when standing or stepping round each other (body turns into the sidestep).
- `b5aac7adf3e` Junction turns: eased entry (steering winds on), speed from the tightest point (right turns 0.42 g -> 0.26 g), turning-across cars hold oncoming lanes until clear.
- `707cd241b59` Body lean on the suspension (bends, braking), smooth heading through turns (48-point paths).
- `83d63cf33e8` Cirrus Wide cloud map: 160 x 210 km of Sentinel-2 cirrus (Bay of Biscay 2026-05-30), so far less repetition toward the horizon.
- `d7224c0ce59` Mackerel Sky cloud map (Sentinel-2 2026-07-24, west of Ireland), shaded cells; a preset .json can set the cloud height and map shading.
- `abe059ec81f` Cirrus glow pink at sunset (sunlight taken at the cloud height, not half of it).
- `8a9508ccf89` Revert of the cirrus overhead wisps.
- `480870fdc85` Cumulus sunlight colour changes with height (redder bases at sunset).
- `f8719f907f6` Far cumulus melt into the horizon glow (no more black clouds at sunset).
- `b926cd10056` Car paint covers every colour layer of the iMeshh paint.
- `080495219e1` People step round each other, more room while waiting, 24 car paints.
- `cf0d390668b` Dropped kerbs, people follow the pavement height, junction-corner fix.
- `b970e20d17e` / `c8b02f479a2` / `b8e8759bdb6` Smooth steering, no wobble, turning wheels.
- `8ecff9bcf90` Traffic uses the user's iMeshh car library (not shipped).
