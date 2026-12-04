"""Writes the built-in scatter setups (the .json files next to this script). Run it with any Python."""
import json, math, os

OUT = os.path.dirname(os.path.abspath(__file__))
TAU = math.tau


def base(**kw):
    s = {"rotate_min": [0, 0, 0], "rotate_max": [0, 0, TAU], "use_lock_scale": True,
         "scale_min": [0.8, 0.8, 0.8], "scale_max": [1.25, 1.25, 1.25], "randomness": 1.0}
    s.update(kw)
    for k in ("scale_min", "scale_max"):
        if isinstance(s[k], (int, float)):
            s[k] = [s[k]] * 3
    return s


def item(model, variants="*", p=1.0, shadows=True, **kw):
    """p: how often this model is picked, relative to the others of its layer (1: as often)."""
    d = {"model": model, "variants": variants, "probability": p * 100.0, "cast_shadows": shadows}
    d.update(kw)
    return d


def noise(target, size, i0, i1, v0, v1):
    return {"input": "NOISE", "target": target, "noise_size": size, "input_from": i0,
            "input_to": i1, "value_from": v0, "value_to": v1, "enabled": True}


GRASS_01 = ["mid_a", "mid_b", "mid_c", "large_a", "large_b", "large_c", "small_a", "small_b",
            "tall_a", "tall_b", "tall_c"]
# Dense layers: shadows only near the camera, and a part of the items in the viewport.
GRASS = dict(direction=0.4, use_shadow_distance=True, shadow_distance=20.0, max_items=6000000,
             display_percent=25.0)

SETUPS = {
    "meadow": {
        "name": "Meadow",
        "description": "Thick grass in uneven clumps with dandelions, celandine and periwinkle in "
                       "small groups, and a few stones.",
        "layers": [
            {"name": "Stones",
             "items": [item("rock_07"), item("rock_09", scale=2.0), item("stone_01", p=0.5, scale=2.0)],
             "settings": base(density=0.08, direction=0.0, scale_min=1.0, scale_max=3.0,
                              use_collisions=True)},
            {"name": "Grass",
             "items": [item("grass_medium_01", GRASS_01, p=2.0, shadows=False),
                       item("grass_medium_02", p=1.0, shadows=False)],
             "settings": base(density=110.0, scale_min=0.9, scale_max=1.4, **GRASS),
             "rules": [noise("SCALE", 8.0, 0.3, 0.7, 0.7, 1.3),
                       noise("DENSITY", 14.0, 0.25, 0.55, 0.6, 1.0)],
             "avoid": [{"layer": "Stones", "margin": 0.03}]},
            {"name": "Flowers",
             "items": [item("dandelion_01"), item("celandine_01"), item("periwinkle_plant", p=0.6)],
             "settings": base(density=6.0, direction=0.5, diversity="CLUSTERS", cluster_size=2.0,
                              cluster_roughness=0.6, cluster_noise=0.15),
             "pattern": "GROUPS",
             "avoid": [{"layer": "Stones", "margin": 0.03}]},
        ]},
    "lawn": {
        "name": "Lawn",
        "description": "Short, even Bermuda grass for gardens and parks. Many small pieces: a "
                       "large lawn gets millions of items.",
        "layers": [
            {"name": "Grass",
             "items": [item("grass_bermuda_01", shadows=False)],
             "settings": base(density=900.0, scale_min=1.0, scale_max=1.4,
                              **dict(GRASS, display_percent=10.0)),
             "rules": [noise("SCALE", 6.0, 0.3, 0.7, 0.85, 1.2)]},
        ]},
    "wildflowers": {
        "name": "Wildflower Field",
        "description": "Patches of dandelions, celandine and periwinkle in tall grass.",
        "layers": [
            {"name": "Grass",
             "items": [item("grass_medium_02", shadows=False),
                       item("grass_medium_01", ["tall_a", "tall_b", "tall_c"], p=0.5, shadows=False)],
             "settings": base(density=45.0, scale_min=0.9, scale_max=1.5, **GRASS)},
            {"name": "Flowers",
             "items": [item("dandelion_01"), item("celandine_01"), item("periwinkle_plant")],
             "settings": base(density=14.0, direction=0.5, diversity="CLUSTERS", cluster_size=2.5,
                              cluster_roughness=0.7, cluster_blur=0.4, cluster_noise=0.1),
             "rules": [noise("DENSITY", 10.0, 0.3, 0.6, 0.35, 1.0)]},
        ]},
    "forest_floor": {
        "name": "Forest Floor",
        "description": "Ferns and small plants with fallen branches, bark, stumps and mossy "
                       "rocks. Scatter it under trees.",
        "layers": [
            {"name": "Stumps and Rocks",
             "items": [item("tree_stump_01"), item("tree_stump_02"), item("dead_tree_trunk", p=0.5),
                       item("rock_moss_set_01", scale=0.6), item("rock_moss_set_02", scale=0.6)],
             "settings": base(density=0.02, direction=0.0, use_collisions=True,
                              scale_min=0.7, scale_max=1.2)},
            {"name": "Debris",
             "items": [item("dry_branches_medium_01"), item("bark_debris_01")],
             "settings": base(density=0.6, direction=0.0, diversity="CLUSTERS", cluster_size=3.0),
             "avoid": [{"layer": "Stumps and Rocks", "margin": 0.1}]},
            {"name": "Ferns",
             "items": [item("fern_02")],
             "settings": base(density=0.9, direction=0.3, scale_min=0.8, scale_max=1.5,
                              use_collisions=True, collision_scale=0.6),
             "pattern": "PATCHES",
             "avoid": [{"layer": "Stumps and Rocks", "margin": 0.1}]},
            {"name": "Small Plants",
             "items": [item("shrub_03"), item("shrub_04"), item("weed_plant_02"),
                       item("nettle_plant", p=0.5)],
             "settings": base(density=8.0, direction=0.4, diversity="CLUSTERS", cluster_size=2.0,
                              scale_min=0.9, scale_max=1.4),
             "rules": [noise("DENSITY", 6.0, 0.35, 0.65, 0.2, 1.0)],
             "avoid": [{"layer": "Stumps and Rocks", "margin": 0.1}, {"layer": "Ferns", "margin": 0.0}]},
        ]},
    "young_forest": {
        "name": "Young Forest",
        "description": "Young firs in natural groups with fir and pine saplings, shrubs and ferns "
                       "between them, and grass in the clearings.",
        "layers": [
            {"name": "Trees",
             "items": [item("fir_sapling_medium"), item("tree_small_02", p=0.4)],
             "settings": base(density=0.025, direction=1.0, use_collisions=True,
                              diversity="CLUSTERS", cluster_size=15.0, scale_min=0.7,
                              scale_max=1.2, display_mode="PROXY")},
            {"name": "Understory",
             "items": [item("fir_sapling"), item("pine_sapling_small"), item("shrub_02"),
                       item("fern_02", p=1.5)],
             "settings": base(density=0.4, direction=0.7, diversity="CLUSTERS", cluster_size=5.0,
                              scale_min=0.8, scale_max=1.6, use_collisions=True),
             "avoid": [{"layer": "Trees", "margin": 0.2}]},
            {"name": "Grass",
             "items": [item("grass_medium_02", shadows=False),
                       item("grass_medium_01", GRASS_01, shadows=False)],
             "settings": base(density=50.0, scale_min=0.9, scale_max=1.4, **GRASS),
             "pattern": "CLEARINGS",
             "avoid": [{"layer": "Trees", "margin": 0.3}, {"layer": "Understory", "margin": 0.05}]},
        ]},
    "shrub_border": {
        "name": "Shrub Border",
        "description": "Two rows of shrubs and young firs and pines along a curve, with small "
                       "plants in front. Select the curve and the ground, then click Scatter Setup.",
        "layers": [
            {"name": "Shrubs",
             "items": [item("shrub_02", p=2.0), item("fir_sapling"), item("pine_sapling_small")],
             "settings": base(distribution_mode="PATH", path_spacing=1.1, path_rows=2,
                              path_row_spacing=0.9, path_spacing_random=0.4,
                              translate_min=[-0.2, -0.2, 0], translate_max=[0.2, 0.2, 0],
                              scale_min=0.9, scale_max=1.4, direction=1.0, use_on_surfaces=True)},
            {"name": "Small Plants",
             "items": [item("shrub_01"), item("shrub_03"), item("shrub_04"), item("nettle_plant"),
                       item("fern_02", p=0.5)],
             "settings": base(distribution_mode="PATH", path_spacing=0.25, path_rows=3,
                              path_row_spacing=0.25, path_lateral=-1.2, path_spacing_random=0.6,
                              translate_min=[-0.1, -0.1, 0], translate_max=[0.1, 0.1, 0],
                              scale_min=1.0, scale_max=1.6, direction=0.8, use_on_surfaces=True)},
        ]},
    "rocky_ground": {
        "name": "Rocky Ground",
        "description": "Mossy boulders and stones in groups, with grass between them.",
        "layers": [
            {"name": "Boulders",
             "items": [item("rock_moss_set_01"), item("rock_moss_set_02"), item("boulder_01", p=0.5)],
             "settings": base(density=0.04, direction=0.0, use_collisions=True,
                              diversity="CLUSTERS", cluster_size=8.0, scale_min=0.4,
                              scale_max=1.2, rotate_max=[0.3, 0.3, TAU])},
            {"name": "Stones",
             "items": [item("rock_07"), item("rock_09", scale=2.0), item("stone_01", scale=2.0),
                       item("namaqualand_stones_01", p=0.6, scale=2.0)],
             "settings": base(density=3.0, direction=0.0, diversity="CLUSTERS", cluster_size=3.0,
                              scale_min=0.6, scale_max=2.5, rotate_max=[0.5, 0.5, TAU],
                              use_collisions=True),
             "pattern": "GROUPS",
             "avoid": [{"layer": "Boulders", "margin": 0.05}]},
            {"name": "Grass",
             "items": [item("grass_medium_02", shadows=False),
                       item("grass_medium_01", GRASS_01, shadows=False)],
             "settings": base(density=40.0, scale_min=0.9, scale_max=1.4, **GRASS),
             "pattern": "SCATTERED",
             "avoid": [{"layer": "Boulders", "margin": 0.05}, {"layer": "Stones", "margin": 0.02}]},
        ]},
    "orchard": {
        "name": "Orchard",
        "description": "Small trees on a staggered grid 5 m apart, with grass between the rows.",
        "layers": [
            {"name": "Trees",
             "items": [item("tree_small_02")],
             "settings": base(area_layout="GRID", grid_spacing=[5.0, 5.0], grid_row_offset=0.5,
                              grid_jitter=0.05, direction=1.0, scale_min=0.9, scale_max=1.1,
                              display_mode="PROXY")},
            {"name": "Grass",
             "items": [item("grass_medium_01", GRASS_01, shadows=False),
                       item("grass_medium_02", shadows=False)],
             "settings": base(density=90.0, scale_min=0.9, scale_max=1.4, **GRASS),
             "rules": [noise("DENSITY", 12.0, 0.3, 0.6, 0.6, 1.0)],
             "avoid": [{"layer": "Trees", "margin": 0.4}]},
        ]},
}

os.makedirs(OUT, exist_ok=True)
for slug, s in SETUPS.items():
    s = dict(s, version=1)
    with open(os.path.join(OUT, slug + ".json"), "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1)
print("wrote", len(SETUPS))
