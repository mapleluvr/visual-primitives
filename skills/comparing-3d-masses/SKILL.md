---
name: comparing-3d-masses
description: Use when comparing 3D models, meshes, sculpt variants, game assets, or Blender scenes to inspect volume and mass differences, signed surface distance heatmaps, positive/negative delta volumes, or cross-section contours.
---

# Comparing 3D Masses

## Overview

Use `vp mesh-inspect`, `vp mesh-diff`, and `vp mesh-slice` when you have a real 3D reference model (an earlier version, a sculpt variant, or an official game asset) and need direct geometric evidence of **mass and volume differences** instead of repeatedly adjusting lighting, camera sampling, and comparing shaded 2D renders.

The three commands transform explicit mesh selections into deterministic orthographic Workbench sheets (`surface_sheet.png`, `delta_mass_sheet.png`, `slices_sheet.png`), optional standalone 3D delta `.obj` volumes, and structured JSON metrics. Direct visual inspection of the generated sheets remains the interpreter: always inspect the output PNGs before making sculpting or modeling decisions.

## Invocation

Resolve the package root from this Skill's installed location and invoke the package-local launcher:

```bash
node <package-root>/skills/_shared/run-vp.mjs <command> [arguments]
```

Users with a global install may use `vp` directly. Every command prints JSON to stdout and a one-line summary to stderr.

## Command Selection

| Need | Command | Primary Artifacts |
| --- | --- | --- |
| Inventory objects, collections, materials, shape keys, and outline shells | `vp mesh-inspect` | JSON inventory on stdout |
| Measure signed surface distance and/or extract `+MASS` / `-MASS` 3D delta volumes | `vp mesh-diff` | `surface_sheet.png`, `delta_mass_sheet.png`, `metrics.json`, optional `.obj` |
| Compare exact cross-section contour overlays along explicit planes | `vp mesh-slice` | `slices_sheet.png`, `slices.json` |

## Standard Evidence Workflow

1. **Inspect both assets first.**
   Run `vp mesh-inspect` on the reference and target files to obtain exact object names, collection names, material slot names, bounding boxes, and whether inverted-hull outline modifiers (`SOLIDIFY` with flipped normals) are present.
2. **Construct semantically matched selectors.**
   Select only the comparable anatomy or sub-assembly on each side (for example, head contour vs face shell, or fringe/face-frame hair collections).
   Selector syntax:
   ```text
   <file>[#obj=A,B&col=C&mat=Sub&x=min,max&y=min,max&z=min,max&space=world|local&rest=1&axis=identity|unity-ba&outline=strip|keep]
   ```
   - Keep `outline=strip` (the default) so stylized inverted-hull ink shells do not invert surface normals or corrupt signed distances.
   - For rigged game GLBs whose armature bind pose rotates or offsets the mesh, add `space=local` (and `axis=unity-ba` for Unity/Blue Archive assets where local axes are `Z=L/R, -Y=up, +X=front`).
   - When comparing a full head against an open face mask, crop the full head with `y=,max` and `z=min,max` so both sides cover a comparable region.
3. **Choose an explicit scale and registration mode.**
   - Same scene / same physical scale (sculpt variants, version iterations): `--scale-mode native --align none` (or `--align centroid`).
   - Different native scales or proportions (e.g., SD game model vs standard-proportion custom model): `--scale-mode landmarks` with `--ref-landmarks`, `--target-landmarks`, and `--scale-lock eye_L,eye_R` (plus `--unit pct` to read distances as `%` of the locked anatomical baseline).
   - Different native scales without known landmarks: `--scale-mode icp` (trimmed similarity ICP).
4. **Run `vp mesh-diff --mode both` (or `--mode mass`).**
   - `surface_sheet.png` shows the 4-color signed heatmap: **Red** = Target protrudes outside Ref, **White** = matched, **Blue** = Target recesses inside Ref, **Slate Grey** = out-of-coverage (`Overlap Mask` excluded).
   - `delta_mass_sheet.png` shows estimated 3D volumes from nearest-surface projections. Treat them as sculpting guides; the method does not compute an exact Boolean difference:
     - **`+MASS` (Red, `Target \ Ref`)**: protruding / added volume, shown both over the neutral Ref base and isolated with zero occlusion.
     - **`-MASS` (Blue, `Ref \ Target`)**: recessed / removed volume, shown both over the neutral Target base and isolated.
   - Add `--export-obj` when you want `positive_delta_mass.obj` and `negative_delta_mass.obj` to load directly into Blender as sculpting guides.
5. **Inspect the rendered sheets directly.**
   Read `delta_mass_sheet.png` and `surface_sheet.png` (and use `vp crop` from `using-visual-primitives` if a local region needs magnification). Pair visual observation with `metrics.json`:
   - `coverage.validOverlapPct` — verify the overlap is meaningful before trusting summary numbers.
   - `overlapOnlyStats` — use P50/P90/mean on the valid overlap region rather than `unfilteredAllStats`.
   - `alignment.landmarkResidualsMm` — residual distances on unlocked landmarks can indicate proportional differences (for example, longer chin-to-eye ratio after eye distance is locked).
   - `deltaMass.positive` / `deltaMass.negative` — compare `volumeCm3` (or `volumePctRefScale3`), `areaCm2`, and `maxThickness`.
6. **Add `vp mesh-slice` when silhouette/curvature depth is ambiguous.**
   Slice along horizontal (`z:30%`, `z:52%`, `z:72%`) and sagittal (`x:50%`) planes to inspect exact Ref (cyan) vs Target (coral) contour profiles and span deltas in `slices_sheet.png`.

## Common Invocations

Use the package-local launcher prefix for agent runs. Short `vp` form:

```bash
# 1. Inspect assets
vp mesh-inspect Heads.blend
vp mesh-inspect Natsu.glb

# 2. Same-scale sculpt variant comparison (surface heatmap + +/- delta mass)
vp mesh-diff \
  --ref "Heads.blend#obj=Contour • Plum" \
  --target "Heads.blend#obj=Contour • Mallow" \
  --mode both --views head --export-obj --out-dir diff-mallow

# 3. Cross-scale comparison locked to Inter-Ocular Distance (IOD)
vp mesh-diff \
  --ref "Natsu.glb#obj_sub=CH0155_Body&mat=Face&space=local&axis=unity-ba" \
  --target "Natsu-Parfait.blend#obj=Contour&z=-0.025,0.23&y=,0.015" \
  --scale-mode landmarks --scale-lock eye_L,eye_R --unit pct \
  --ref-landmarks '{"eye_L":[-0.0617,-0.028,0.361],"eye_R":[0.0617,-0.028,0.361],"brow_mid":[0,-0.065,0.431],"chin":[0,-0.055,0.245]}' \
  --target-landmarks '{"eye_L":"Raspberry","eye_R":"Raspberry.001","brow_mid":"Brow","chin":[0,-0.092,0.003]}' \
  --mode both --views head --out-dir diff-parfait-vs-glb

# 4. Exact cross-section contour overlay
vp mesh-slice \
  --ref "Heads.blend#obj=Contour • Plum" \
  --target "Heads.blend#obj=Contour • Mallow" \
  --plane "forehead=z:72%" --plane "cheek=z:52%" --plane "jaw=z:30%" --plane "midline=x:50%" \
  --out-dir slices-mallow
```

## Common Mistakes

- Leaving inverted-hull outline modifiers enabled (`outline=keep`), which flips half of the evaluated normals and corrupts the sign of `+MASS` / `-MASS`.
- Comparing assets with different native scales under `--scale-mode native` and misreading a global scale ratio as a shape defect.
- Disabling `--overlap-mask` on open reference shells (such as face-only masks), which turns non-overlapping forehead/neck boundaries into false high-magnitude errors.
- Reporting sculpting recommendations from `metrics.json` alone without inspecting `delta_mass_sheet.png` or `surface_sheet.png`.
- Claiming the commands automatically segment anatomy or infer landmarks; selections and landmarks must be explicitly provided.
