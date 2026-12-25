# 3D Mesh Primitives Specification (`vp mesh-*`)

This specification defines the 3D geometric evidence primitives for `@mapleluvr/visual-primitives`. They extend the package's core philosophy — deterministic transformation of explicit agent/user selections into inspectable visual artifacts and structured JSON metrics — from 2D image regions to 3D mesh volumes.

## Design Boundaries

- **Explicit selection, no automatic segmentation**: The primitives operate on explicit mesh selectors (`obj`, `col`, `mat`, `crop`) provided by the caller.
- **Zero lighting/sampling guesswork**: Visual evidence is rendered via deterministic orthographic Blender Workbench passes with cavity shading and vertex colors.
- **Direct visual inspection remains the interpreter**: Agents inspect the generated sheets (`surface_sheet.png`, `delta_mass_sheet.png`, `slices_sheet.png`) alongside `metrics.json` before making sculpting or modeling decisions.
- **Zero extra Python dependencies**: The Blender backend uses only Blender's built-in Python (`bpy`, `bmesh`, `mathutils`, `numpy`). All 2D sheet composition, colorbars, legends, and vector cross-section plots are rendered in Node using `sharp` + SVG.

## Commands

### 1. `vp mesh-inspect <file>`

Inspects a 3D asset (`.blend`, `.glb`, `.gltf`, `.fbx`, `.obj`, `.stl`, `.ply`) and returns a JSON inventory of:

- Mesh objects (name, vertex/face counts, world bounding box, collections, material slots, shape keys, vertex groups)
- Detected inverted-hull outline modifiers (`SOLIDIFY` with `use_flip_normals = true`)
- Collections and armatures

### 2. `vp mesh-diff --ref <spec> --target <spec> [options]`

Computes bidirectional signed surface distances and optionally extracts standalone 3D positive/negative differential volumes (`+MASS` / `-MASS`).

#### Selector Format (`--ref` / `--target`)

Plain file paths or URI-style selectors with `#` query parameters:

```text
<file-path>[#key=value&key=value...]
```

Supported selector keys:
- `obj=Name1,Name2` — exact object names (comma-separated)
- `obj_sub=Substring` — case-insensitive object name substring match
- `col=Col1,Col2` — collection names (all mesh objects inside)
- `mat=MatSub` — filter polygons by material slot name substring
- `z=min,max` / `y=min,max` / `x=min,max` — spatial centroid crop in world meters (open bounds allowed, e.g. `y=,0.02`)
- `space=world|local` — evaluate in world space (default) or raw mesh local space (useful for rigged GLBs with animated bind transforms)
- `rest=1` — switch armatures to `REST` pose before evaluation
- `axis=identity|unity-ba` — optional canonical axis remap (`unity-ba` maps `(x,y,z) -> (z,-x,-y)` for Unity/Blue Archive local meshes)
- `outline=strip|keep` — default `strip` disables `SOLIDIFY` modifiers with `use_flip_normals=true`

#### Scale & Registration Modes (`--scale-mode`)

- `native` (default): 1:1 physical/scene units, no scaling. Use `--align none|centroid` (default `none`).
- `landmarks`: Umeyama similarity transform from paired 3D anchor points (`--ref-landmarks` and `--target-landmarks`, each a JSON map of `{ name: [x,y,z] }` or object-name centroids). Optional `--scale-lock <lmA,lmB>` locks scale strictly to the distance ratio between two named landmarks (e.g. `eye_L,eye_R` for Inter-Ocular Distance).
- `icp`: Bounding-box similarity initialization followed by trimmed similarity ICP (rotation + uniform scale + translation).

#### Diff Modes (`--mode`)

- `surface`: Renders 4-view signed surface heatmap (`surface_sheet.png`) with 4-color semantics:
  - Red = protruding (`Target` outside `Ref`)
  - White = matched (`~0`)
  - Blue = recessed (`Target` inside `Ref`)
  - Slate grey = out-of-coverage (`Overlap Mask` excluded)
- `mass` (**差分出体块**): Symmetrically extracts real 3D closed delta-prism volumes:
  - `+MASS` (`Target \ Ref > +threshold`): protruding / added volume, rendered both over neutral grey `Ref` base and isolated (no occlusion), colored amber → crimson by thickness.
  - `-MASS` (`Ref \ Target > +threshold`): recessed / removed volume, rendered both over neutral grey `Target` base and isolated, colored cyan → cobalt by thickness.
  - Computes exact tetrahedron-decomposed prism volumes (`volumeCm3`, optional `volumePctRefScale3`), surface areas (`areaCm2`), and thickness extrema. These prisms approximate the difference between the original meshes using nearest-surface projections and a per-triangle mean distance threshold.
  - Optional `--export-obj` writes `positive_delta_mass.obj` and `negative_delta_mass.obj`.
- `both` (default): Produces both `surface_sheet.png` and `delta_mass_sheet.png`.

#### Overlap / Coverage Mask

Enabled by default (`--overlap-mask`, disable with `--no-overlap-mask`). Excludes vertices whose closest hit on the reference mesh:
1. Has incompatible surface normal (`dot(n_tgt, n_ref) < 0.35`), or
2. Snaps tangentially to an open boundary edge of the reference shell (`dist > 2mm` and `|dot(dir, n_ref)| < 0.60`).

Metrics report both `overlapOnlyStats` and `unfilteredAllStats`, plus `coverage.validOverlapPct`.

### 3. `vp mesh-slice --ref <spec> --target <spec> [options]`

Computes exact plane-triangle intersections along specified planes (e.g. `--plane z:30% --plane z:52% --plane z:72% --plane x:50%`) and renders a vector-crisp `slices_sheet.png` (Ref in cyan, Target in coral) plus `slices.json` with per-slice bounding width/depth deltas.

## Blender Resolution Order

1. `--blender <path>` CLI flag
2. `VP_BLENDER_PATH` environment variable
3. Standard OS install locations (Windows `%LOCALAPPDATA%\Programs\Blender\*\blender.exe`, `C:\Program Files\Blender Foundation\Blender *\blender.exe`; macOS `/Applications/Blender.app/Contents/MacOS/Blender`)
4. `blender` on `PATH`
