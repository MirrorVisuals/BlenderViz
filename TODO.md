# BlenderViz TODO

Keep this short. Move items to "Done" with the commit id when finished.

## Next
- **Car turning behaviour** (traffic): how cars take corners at junctions (path, speed, lane).
- **Waiting pedestrians:** in shot 4 of the traffic video, the couple at the zebra crossing still stand very close. Maybe make them a walking pair.

## Later
- **Cirrus overhead looks soft.** The cloud-map photos have little detail at the zenith.
  - Already tried and reverted: noise wisps, and fibres generated in code ("Sharp Detail"). Both looked fake.
  - The real fix is better photos: fisheye shots taken straight up, or HDRIs with a sharp zenith.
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
- `8a9508ccf89` Revert of the cirrus overhead wisps.
- `480870fdc85` Cumulus sunlight colour changes with height (redder bases at sunset).
- `f8719f907f6` Far cumulus melt into the horizon glow (no more black clouds at sunset).
- `b926cd10056` Car paint covers every colour layer of the iMeshh paint.
- `080495219e1` People step round each other, more room while waiting, 24 car paints.
- `cf0d390668b` Dropped kerbs, people follow the pavement height, junction-corner fix.
- `b970e20d17e` / `c8b02f479a2` / `b8e8759bdb6` Smooth steering, no wobble, turning wheels.
- `8ecff9bcf90` Traffic uses the user's iMeshh car library (not shipped).
