# SPDX-FileCopyrightText: 2027 Blender Authors
#
# SPDX-License-Identifier: GPL-2.0-or-later

"""Clean a folder of rendered frames with DEYES. Runs in the Python of DEYES, without Blender:

    python run.py DEYES_FOLDER FRAMES_FOLDER OUTPUT_FOLDER [default|interactive]

FRAMES_FOLDER holds for every frame

    frame_0001.exr   linear float layers: Color, Albedo, Normal (world space), Position (world space),
                     Depth (1e9 and more: sky), Motion (previous minus current position in pixels, x right
                     and y up), Object (index of the object, 0: none)
    frame_0001.json  "camera": name, "matrix": camera to world, "projection": 4 x 4, "samples",
                     "moves": {index: matrix from the place of the object now to the one a frame before}
"""

import json
import os
import re
import sys
import threading

import numpy as np

TAG = "VIZ_DEYES "
SKY = 1e9


def say(**data):
    print(TAG + json.dumps(data), flush=True)


def frame_numbers(folder):
    found = (re.fullmatch(r"frame_(\d+)\.exr", name) for name in os.listdir(folder))
    return sorted(
        int(m[1]) for m in found if m and os.path.exists(os.path.join(folder, "frame_%s.json" % m[1])))


def shots(frames, infos):
    """Split where the camera changes or frames are missing: no history across a cut."""
    result = []
    for f in frames:
        last = result[-1][-1] if result else None
        if last is None or f != last + 1 or infos[f]["camera"] != infos[last]["camera"]:
            result.append([])
        result[-1].append(f)
    return result


def _axes(info):
    m = np.array(info["matrix"], dtype=np.float64)
    return m, m[:3, :3] / np.linalg.norm(m[:3, :3], axis=0, keepdims=True)


def camera(info):
    m, r = _axes(info)
    return {
        "view_proj_mat": (np.array(info["projection"]) @ np.linalg.inv(m)).T,
        "camera_position": m[:3, 3], "camera_forward": -r[:, 2], "camera_up": r[:, 1], "camera_left": r[:, 0],
    }


def _project(info, points):
    """World space points [3, N] -> (row, column), from 0 to 1."""
    m = np.array(info["projection"]) @ np.linalg.inv(np.array(info["matrix"]))
    p = m[:, :3] @ points + m[:, 3:]
    return np.stack([(1 - p[1] / p[3]) / 2, (p[0] / p[3] + 1) / 2])


def _log_depth(points, info):
    distance = np.linalg.norm(points - np.array(info["matrix"])[:3, 3:], axis=0)
    return np.log1p(1 / np.maximum(distance, 1e-6))


def buffers(layers, info, before=None):
    """Layers of one frame -> what DEYES reads. `before`: the frame before it, None at the start of a shot."""
    h, w = layers["Depth"].shape[-2:]
    sky = ~(layers["Depth"].reshape(-1) < SKY)
    now = layers["Position"].reshape(3, -1).astype(np.float64)
    _m, r = _axes(info)
    normal = layers["Normal"] / np.maximum(np.linalg.norm(layers["Normal"], axis=0, keepdims=True), 1)
    depth = np.where(sky, 0, _log_depth(now, info))
    motion = np.zeros((2, h * w))
    depth_before = depth
    if before is not None:
        motion = np.stack([-layers["Motion"][1], layers["Motion"][0]]).reshape(2, -1).astype(np.float64)
        then = now.copy()
        index = np.rint(layers["Object"]).astype(np.int64).reshape(-1)
        for key, move in info["moves"].items():
            own = index == int(key)
            if own.any():
                move = np.array(move)
                then[:, own] = move[:3, :3] @ now[:, own] + move[:3, 3:]
        depth_before = np.where(sky, 0, _log_depth(then, before))
        if sky.any():      # the sky turns with the camera: a point far away along the view ray
            rows, columns = np.divmod(np.flatnonzero(sky), w)
            p = np.array(info["projection"])
            x, y = (columns + .5) / w * 2 - 1, 1 - (rows + .5) / h * 2
            ray = np.stack([(x + p[0, 2]) / p[0, 0], (y + p[1, 2]) / p[1, 1], -np.ones_like(x)])
            far = r @ ray * 1e6 + np.array(info["matrix"])[:3, 3:]
            motion[:, sky] = (_project(before, far) - _project(info, far)) * [[h], [w]]
    out = {
        "color": layers["Color"],
        "depth": depth.reshape(1, h, w),
        "normal": np.einsum("ij,jhw->ihw", np.stack([-r[:, 2], r[:, 0], r[:, 1]]), normal),
        "diffuse": np.clip(layers["Albedo"], 0, 1),
        "motion": motion.reshape(2, h, w),
        "prev_depth": depth_before.reshape(1, h, w),
    }
    return {k: np.ascontiguousarray(np.nan_to_num(v, posinf=0, neginf=0), dtype=np.float32) for k, v in out.items()}


def layers_of(channels):
    """{"Color.R": [H, W], ...} -> {"Color": [3, H, W], ...}"""
    out = {}
    for name, size in (("Color", 3), ("Albedo", 3), ("Normal", 3), ("Position", 3), ("Depth", 1), ("Motion", 2), ("Object", 1)):
        found = {k.rsplit(".", 1)[-1].upper(): v for k, v in channels.items() if k.rsplit(".", 1)[0] == name}
        if not found:
            raise ValueError("The frames have no layer " + name)
        order = next((o for o in ("RGBA", "XYZW", "VY") if o[0] in found), None)
        if size == 1:
            out[name] = next(iter(found.values())) if order is None else found[order[0]]
        else:
            out[name] = np.stack([found[c] for c in order[:size]])
    return out


def main(deyes, folder, output, model="default"):
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor

    sys.path.insert(0, deyes)
    import torch
    from deyes.denoiser import Denoiser
    from deyes.io import read_exr_channels, write_exr_rgb

    def tensors(f, before):
        layers = layers_of(read_exr_channels(os.path.join(folder, "frame_%04d.exr" % f)))
        out = {k: torch.from_numpy(v)[None] for k, v in buffers(layers, infos[f], before and infos[before]).items()}

        def views(info):
            c = {k: torch.tensor(v, dtype=torch.float32)[None] for k, v in camera(info).items()}
            return {**c, "crop_offset": torch.zeros(1, 2, dtype=torch.int32)}
        return {**out, **views(infos[f]), "prev_camera": views(infos[f if before is None else before])}

    def feed(shot, pool):
        """A few frames read ahead, never the whole shot in memory."""
        waiting, todo = deque(), deque(zip(shot, [None] + shot[:-1]))
        while waiting or todo:
            while todo and len(waiting) < 4:
                waiting.append(pool.submit(tensors, *todo.popleft()))
            yield waiting.popleft().result()

    frames = frame_numbers(folder)
    if not frames:
        raise ValueError("No rendered frames in " + folder)
    infos = {}
    for f in frames:
        with open(os.path.join(folder, "frame_%04d.json" % f), encoding="utf-8") as fh:
            infos[f] = json.load(fh)
    os.makedirs(output, exist_ok=True)
    device = "cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu"
    say(text="Loading DEYES", done=0, total=len(frames))
    if device == "cuda":      # Windows would go on in the memory of the PC, a hundred times slower. Better an error.
        free, full = torch.cuda.mem_get_info()
        torch.cuda.set_per_process_memory_fraction(min(0.95, free / full))
    denoiser = Denoiser(
        os.path.join(deyes, "weights", "deyes_%s.pt" % model), device=device,
        amp={"cuda": "bf16", "mps": "fp16"}.get(device))
    done = 0
    with ThreadPoolExecutor(3) as pool:
        for shot in shots(frames, infos):
            size = layers_of(read_exr_channels(os.path.join(folder, "frame_%04d.exr" % shot[0])))["Color"].shape[-2:]
            for i, picture in denoiser.denoise_sequence(feed(shot, pool), infos[shot[0]]["samples"], render_hw=size):
                write_exr_rgb(os.path.join(output, "deyes_%04d.exr" % shot[i]), picture)
                done += 1
                say(text="Denoising", done=done, total=len(frames))
    memory = torch.cuda.max_memory_allocated() / 2 ** 30 if device == "cuda" else 0
    say(finished=len(frames), device=device, memory=round(memory, 1))


def _end_with_parent():
    """Blender holds the other end of stdin. It closes when Blender is stopped."""
    sys.stdin.buffer.read()
    os._exit(2)


if __name__ == "__main__":
    if os.environ.get("VIZ_DEYES_PIPE"):
        threading.Thread(target=_end_with_parent, daemon=True).start()
    try:
        main(*sys.argv[1:])
    except Exception as ex:
        import traceback
        traceback.print_exc()
        text = str(ex) or type(ex).__name__
        if "out of memory" in text:
            text = "Not enough graphics memory. Try the Light model or a smaller resolution"
        say(error=text.splitlines()[0])
        os._exit(1)
