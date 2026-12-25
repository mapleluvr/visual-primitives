"""
mesh_backend.py — Blender headless geometry engine for @mapleluvr/visual-primitives.

Invoked via:
  blender -b --factory-startup --disable-autoexec --python-exit-code 1 -P mesh_backend.py -- <request.json>

Uses only Blender's built-in Python (bpy, bmesh, mathutils, numpy).
Writes structured JSON to request["resultPath"] and raw orthographic Workbench PNGs to request["outDir"].
"""

import json
import math
import os
import sys
import numpy as np
import bpy
import bmesh
from mathutils import Vector
from mathutils.bvhtree import BVHTree


# Axis remap presets (right-handed, det = +1)
AXIS_REMAPS = {
    "identity": np.eye(3, dtype=np.float64),
    # Unity/Blue Archive GLB local frame (x=front, -y=up, z=left/right) -> Blender canonical (X=L/R, -Y=front, +Z=up)
    "unity-ba": np.array([
        [0.0,  0.0, 1.0],
        [-1.0, 0.0, 0.0],
        [0.0, -1.0, 0.0],
    ], dtype=np.float64),
}


def load_asset_into_blender(filepath):
    ext = os.path.splitext(filepath)[1].lower()
    if ext == ".blend":
        bpy.ops.wm.open_mainfile(filepath=filepath)
    else:
        bpy.ops.wm.read_factory_settings(use_empty=True)
        if ext in (".glb", ".gltf"):
            bpy.ops.import_scene.gltf(filepath=filepath)
        elif ext == ".fbx":
            bpy.ops.import_scene.fbx(filepath=filepath)
        elif ext == ".obj":
            bpy.ops.wm.obj_import(filepath=filepath)
        elif ext == ".stl":
            bpy.ops.wm.stl_import(filepath=filepath)
        elif ext == ".ply":
            bpy.ops.wm.ply_import(filepath=filepath)
        else:
            raise ValueError(f"Unsupported 3D file format: {ext} ({filepath})")


def parse_range_str(val):
    if not val:
        return None
    parts = val.split(",")
    if len(parts) != 2:
        raise ValueError(f"Invalid range '{val}', expected min,max")
    lo = float(parts[0]) if parts[0].strip() != "" else -1e18
    hi = float(parts[1]) if parts[1].strip() != "" else 1e18
    return (lo, hi)


def extract_selected_mesh(spec):
    """Load asset according to spec dict and return:
    (verts_np, faces_np, normals_np, boundary_v_np, metadata_dict).
    """
    filepath = spec["path"]
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"3D asset not found: {filepath}")

    load_asset_into_blender(filepath)

    if spec.get("restPose", False):
        for o in bpy.data.objects:
            if o.animation_data:
                o.animation_data_clear()
            if o.type == 'ARMATURE':
                o.data.pose_position = 'REST'
        bpy.context.view_layer.update()

    obj_names = spec.get("objects") or []
    obj_sub = spec.get("objectSubstr")
    col_names = spec.get("collections") or []
    mat_filter = spec.get("materialSubstr")
    use_local = spec.get("space", "world") == "local"
    strip_outline = spec.get("stripOutlineShells", True)
    axis_name = spec.get("axisRemap", "identity")
    if axis_name not in AXIS_REMAPS:
        raise ValueError(f"Unknown axisRemap '{axis_name}'. Supported: {list(AXIS_REMAPS.keys())}")
    R_axis = AXIS_REMAPS[axis_name]

    x_range = spec.get("xRange")
    y_range = spec.get("yRange")
    z_range = spec.get("zRange")

    targets = []
    seen = set()

    if obj_names:
        for name in obj_names:
            o = bpy.data.objects.get(name)
            if o is None or o.type != 'MESH':
                raise ValueError(f"Mesh object '{name}' not found in {filepath}")
            if o.name not in seen:
                targets.append(o)
                seen.add(o.name)

    if col_names:
        for cname in col_names:
            col = bpy.data.collections.get(cname)
            if col is None:
                raise ValueError(f"Collection '{cname}' not found in {filepath}")
            for o in col.all_objects:
                if o.type == 'MESH' and o.name not in seen:
                    targets.append(o)
                    seen.add(o.name)

    if obj_sub:
        for o in bpy.data.objects:
            if o.type == 'MESH' and obj_sub.lower() in o.name.lower() and o.name not in seen:
                targets.append(o)
                seen.add(o.name)

    # Default: all visible mesh objects in scene
    if not obj_names and not col_names and not obj_sub:
        for o in bpy.data.objects:
            if o.type == 'MESH' and not o.hide_viewport and o.name not in seen:
                targets.append(o)
                seen.add(o.name)
        if not targets:
            targets = [o for o in bpy.data.objects if o.type == 'MESH']

    if not targets:
        raise ValueError(f"No mesh objects matched selector in {filepath}")

    # Disable inverted-hull outline SOLIDIFY modifiers if requested
    disabled_mods = []
    if strip_outline and not use_local:
        for o in targets:
            for mod in o.modifiers:
                if mod.type == 'SOLIDIFY' and getattr(mod, 'use_flip_normals', False) and mod.show_viewport:
                    mod.show_viewport = False
                    disabled_mods.append(mod)
        if disabled_mods:
            bpy.context.view_layer.update()

    deps = bpy.context.evaluated_depsgraph_get()
    all_v, all_f, all_n, all_bnd = [], [], [], []
    offset = 0
    matched_names = []

    for o in targets:
        if use_local:
            me = o.data
            bm = bmesh.new()
            bm.from_mesh(me)
            bmesh.ops.triangulate(bm, faces=bm.faces[:])
            mat_names = [m.name if m else "" for m in me.materials]
            ev = None
        else:
            ev = o.evaluated_get(deps)
            me = ev.to_mesh()
            bm = bmesh.new()
            bm.from_mesh(me)
            bmesh.ops.triangulate(bm, faces=bm.faces[:])
            bm.transform(ev.matrix_world)
            mat_names = [m.name if m else "" for m in me.materials]

        if mat_filter is not None or x_range or y_range or z_range:
            keep = []
            for f in bm.faces:
                if mat_filter is not None:
                    mname = mat_names[f.material_index] if f.material_index < len(mat_names) else ""
                    if mat_filter.lower() not in mname.lower():
                        continue
                if x_range or y_range or z_range:
                    c = f.calc_center_median()
                    if x_range and not (x_range[0] <= c.x <= x_range[1]):
                        continue
                    if y_range and not (y_range[0] <= c.y <= y_range[1]):
                        continue
                    if z_range and not (z_range[0] <= c.z <= z_range[1]):
                        continue
                keep.append(f)
            del_f = list(set(bm.faces) - set(keep))
            if del_f:
                bmesh.ops.delete(bm, geom=del_f, context='FACES')
            loose = [v for v in bm.verts if not v.link_faces]
            if loose:
                bmesh.ops.delete(bm, geom=loose, context='VERTS')

        bm.verts.ensure_lookup_table()
        bm.faces.ensure_lookup_table()
        bm.normal_update()

        if len(bm.verts) > 0 and len(bm.faces) > 0:
            v = np.array([[vt.co.x, vt.co.y, vt.co.z] for vt in bm.verts], dtype=np.float64) @ R_axis.T
            n = np.array([[vt.normal.x, vt.normal.y, vt.normal.z] for vt in bm.verts], dtype=np.float64) @ R_axis.T
            f = np.array([[vt.index for vt in fc.verts] for fc in bm.faces], dtype=np.int32) + offset
            bnd = np.array([vt.is_boundary for vt in bm.verts], dtype=bool)
            all_v.append(v)
            all_f.append(f)
            all_n.append(n)
            all_bnd.append(bnd)
            offset += len(v)
            matched_names.append(o.name)

        bm.free()
        if ev is not None:
            ev.to_mesh_clear()

    # Resolve any object-name landmarks while the blend/glb is still loaded
    resolved_landmarks = {}
    raw_lms = spec.get("landmarks") or {}
    for k, val in raw_lms.items():
        if isinstance(val, list) and len(val) == 3:
            resolved_landmarks[k] = [float(val[0]), float(val[1]), float(val[2])]
        elif isinstance(val, str):
            ob = bpy.data.objects.get(val)
            if ob is None or ob.type != 'MESH':
                raise ValueError(f"Landmark object '{val}' not found in {filepath}")
            if use_local:
                pts = np.array([[vt.co.x, vt.co.y, vt.co.z] for vt in ob.data.vertices], dtype=np.float64) @ R_axis.T
            else:
                ev_lm = ob.evaluated_get(deps)
                me_lm = ev_lm.to_mesh()
                pts = np.array([ev_lm.matrix_world @ vt.co for vt in me_lm.vertices], dtype=np.float64) @ R_axis.T
                ev_lm.to_mesh_clear()
            resolved_landmarks[k] = pts.mean(axis=0).tolist()

    for mod in disabled_mods:
        mod.show_viewport = True

    if not all_v:
        raise ValueError(f"Selector yielded 0 faces in {filepath} (objects checked: {[o.name for o in targets]})")

    verts = np.vstack(all_v)
    faces = np.vstack(all_f)
    normals = np.vstack(all_n)
    boundary = np.concatenate(all_bnd)

    meta = {
        "path": filepath,
        "matchedObjects": matched_names,
        "strippedOutlineModifiers": len(disabled_mods),
        "vertices": int(len(verts)),
        "triangles": int(len(faces)),
        "bboxMinM": [round(float(x), 5) for x in verts.min(axis=0)],
        "bboxMaxM": [round(float(x), 5) for x in verts.max(axis=0)],
        "landmarks": resolved_landmarks,
    }
    return (verts, faces, normals, boundary), meta


# ---------------------------------------------------------------------------
# Command 1: INSPECT
# ---------------------------------------------------------------------------

def cmd_inspect(req):
    filepath = req["path"]
    if not os.path.exists(filepath):
        raise FileNotFoundError(f"3D asset not found: {filepath}")
    load_asset_into_blender(filepath)
    deps = bpy.context.evaluated_depsgraph_get()

    meshes = []
    for o in bpy.data.objects:
        if o.type != 'MESH':
            continue
        outline_mods = [
            m.name for m in o.modifiers
            if m.type == 'SOLIDIFY' and getattr(m, 'use_flip_normals', False)
        ]
        ev = o.evaluated_get(deps)
        me = ev.to_mesh()
        if len(me.vertices) > 0:
            pts = np.array([ev.matrix_world @ v.co for v in me.vertices], dtype=np.float64)
            bmin = [round(float(x), 4) for x in pts.min(axis=0)]
            bmax = [round(float(x), 4) for x in pts.max(axis=0)]
            ext_mm = [round(float(x * 1000.0), 2) for x in (pts.max(axis=0) - pts.min(axis=0))]
        else:
            bmin, bmax, ext_mm = [0, 0, 0], [0, 0, 0], [0, 0, 0]
        vcount = len(me.vertices)
        fcount = len(me.polygons)
        mats = [m.name for m in me.materials if m]
        ev.to_mesh_clear()

        sk = [k.name for k in o.data.shape_keys.key_blocks] if o.data.shape_keys else []
        vgroups = [g.name for g in o.vertex_groups]
        cols = [c.name for c in o.users_collection]

        meshes.append({
            "name": o.name,
            "vertices": vcount,
            "faces": fcount,
            "collections": cols,
            "materials": mats,
            "shapeKeys": sk,
            "vertexGroups": vgroups,
            "outlineModifiers": outline_mods,
            "bboxMinM": bmin,
            "bboxMaxM": bmax,
            "extentMm": ext_mm,
            "hidden": bool(o.hide_viewport),
        })

    collections = [
        {"name": c.name, "meshCount": sum(1 for o in c.all_objects if o.type == 'MESH')}
        for c in bpy.data.collections
    ]
    armatures = [
        {"name": o.name, "bones": len(o.data.bones), "posePosition": o.data.pose_position}
        for o in bpy.data.objects if o.type == 'ARMATURE'
    ]

    return {
        "command": "mesh-inspect",
        "path": filepath,
        "meshCount": len(meshes),
        "collections": collections,
        "armatures": armatures,
        "meshes": meshes,
    }


# ---------------------------------------------------------------------------
# Registration & Distance Helpers
# ---------------------------------------------------------------------------

def umeyama_similarity(src_pts, dst_pts, allow_scale=True):
    P = np.asarray(src_pts, dtype=np.float64)
    Q = np.asarray(dst_pts, dtype=np.float64)
    pm = P.mean(axis=0)
    qm = Q.mean(axis=0)
    P0 = P - pm
    Q0 = Q - qm
    H = P0.T @ Q0
    U, _, Vt = np.linalg.svd(H)
    R = Vt.T @ U.T
    if np.linalg.det(R) < 0:
        Vt[-1, :] *= -1
        R = Vt.T @ U.T
    if allow_scale:
        var_p = float(np.sum(P0 ** 2))
        s = float(np.sum((P0 @ R.T) * Q0) / max(var_p, 1e-12))
    else:
        s = 1.0
    t = qm - s * (R @ pm)
    return R, s, t


def align_meshes(ref_data, tgt_data, ref_meta, tgt_meta, scale_mode, align_mode, scale_lock):
    ref_v, ref_f, ref_n, ref_bnd = ref_data
    tgt_v, tgt_f, tgt_n, tgt_bnd = tgt_data

    info = {
        "scaleMode": scale_mode,
        "alignMode": align_mode,
        "appliedScale": 1.0,
        "refScaleM": None,
        "targetNativeScaleM": None,
        "nativeScaleRatio": 1.0,
        "landmarkResidualsMm": None,
    }

    if scale_mode == "native":
        if align_mode == "centroid":
            rc = 0.5 * (ref_v.min(axis=0) + ref_v.max(axis=0))
            tc = 0.5 * (tgt_v.min(axis=0) + tgt_v.max(axis=0))
            tgt_v = tgt_v + (rc - tc)
        return (tgt_v, tgt_f, tgt_n, tgt_bnd), info

    if scale_mode == "landmarks":
        rlm = ref_meta.get("landmarks") or {}
        tlm = tgt_meta.get("landmarks") or {}
        common = [k for k in rlm.keys() if k in tlm]
        if len(common) < 2:
            raise ValueError(f"landmarks scaleMode requires >=2 shared landmark keys; got {common}")
        P = np.array([tlm[k] for k in common], dtype=np.float64)
        Q = np.array([rlm[k] for k in common], dtype=np.float64)

        if scale_lock and len(scale_lock) == 2 and scale_lock[0] in rlm and scale_lock[1] in rlm:
            a, b = scale_lock
            ref_d = float(np.linalg.norm(np.array(rlm[a]) - np.array(rlm[b])))
            tgt_d = float(np.linalg.norm(np.array(tlm[a]) - np.array(tlm[b])))
            s = ref_d / max(tgt_d, 1e-8)
            info["refScaleM"] = round(ref_d, 6)
            info["targetNativeScaleM"] = round(tgt_d, 6)
            info["nativeScaleRatio"] = round(s, 4)
            if len(common) >= 3:
                R, _, _ = umeyama_similarity(P, Q, allow_scale=False)
            else:
                R = np.eye(3)
            ref_mid = 0.5 * (np.array(rlm[a]) + np.array(rlm[b]))
            tgt_mid = 0.5 * (np.array(tlm[a]) + np.array(tlm[b]))
            t = ref_mid - s * (R @ tgt_mid)
        else:
            if len(common) >= 3:
                R, s, t = umeyama_similarity(P, Q, allow_scale=True)
            else:
                R = np.eye(3)
                ref_d = float(np.linalg.norm(Q[1] - Q[0]))
                tgt_d = float(np.linalg.norm(P[1] - P[0]))
                s = ref_d / max(tgt_d, 1e-8)
                t = Q.mean(axis=0) - s * P.mean(axis=0)
            info["nativeScaleRatio"] = round(float(s), 4)

        tgt_v = s * (tgt_v @ R.T) + t
        tgt_n = tgt_n @ R.T
        P_aligned = s * (P @ R.T) + t
        info["appliedScale"] = round(float(s), 4)
        info["landmarkResidualsMm"] = {
            k: round(float(np.linalg.norm(P_aligned[i] - Q[i]) * 1000.0), 2)
            for i, k in enumerate(common)
        }
        return (tgt_v, tgt_f, tgt_n, tgt_bnd), info

    if scale_mode == "icp":
        # Coarse bbox similarity + trimmed similarity ICP
        rmin, rmax = ref_v.min(axis=0), ref_v.max(axis=0)
        tmin, tmax = tgt_v.min(axis=0), tgt_v.max(axis=0)
        rc, tc = 0.5 * (rmin + rmax), 0.5 * (tmin + tmax)
        rext, text = rmax - rmin, tmax - tmin
        s0 = float(np.linalg.norm(rext) / max(np.linalg.norm(text), 1e-8))
        v = (tgt_v - tc) * s0 + rc
        n = tgt_n.copy()
        s_total = s0

        bvh = BVHTree.FromPolygons([Vector(p) for p in ref_v], [tuple(int(i) for i in tri) for tri in ref_f])
        step = max(1, len(v) // 3000)
        idx_sub = np.arange(0, len(v), step)
        for _ in range(20):
            pts = v[idx_sub]
            cpts = np.zeros_like(pts)
            dists = np.zeros(len(pts))
            for k, p in enumerate(pts):
                loc, _, _, d = bvh.find_nearest(Vector(p))
                cpts[k] = (loc.x, loc.y, loc.z)
                dists[k] = d
            thresh = np.percentile(dists, 75)
            mask = dists <= thresh
            if mask.sum() < 12:
                break
            R, s, t = umeyama_similarity(pts[mask], cpts[mask], allow_scale=True)
            s = max(0.90, min(1.10, s))
            v = s * (v @ R.T) + t
            n = n @ R.T
            s_total *= s

        info["appliedScale"] = round(float(s_total), 4)
        info["nativeScaleRatio"] = round(float(s_total), 4)
        return (v, tgt_f, n, tgt_bnd), info

    raise ValueError(f"Unknown scaleMode: {scale_mode}")


def compute_signed_with_closest(src_v, src_n, ref_v, ref_f, ref_bnd, use_overlap_mask=True, normal_cos_thresh=0.35):
    bvh = BVHTree.FromPolygons([Vector(p) for p in ref_v], [tuple(int(i) for i in tri) for tri in ref_f])
    tri_has_bnd = np.any(ref_bnd[ref_f], axis=1)
    n = len(src_v)
    signed = np.zeros(n, dtype=np.float64)
    closest = np.zeros((n, 3), dtype=np.float64)
    is_bnd = np.zeros(n, dtype=bool)
    is_norm = np.zeros(n, dtype=bool)

    for i in range(n):
        p = Vector(src_v[i])
        loc, rnorm, fidx, dist = bvh.find_nearest(p)
        if loc is None:
            is_bnd[i] = True
            closest[i] = src_v[i]
            continue
        diff = p - loc
        sign = 1.0 if diff.dot(rnorm) >= 0.0 else -1.0
        signed[i] = sign * dist
        closest[i] = (loc.x, loc.y, loc.z)
        if use_overlap_mask:
            if Vector(src_n[i]).dot(rnorm) < normal_cos_thresh:
                is_norm[i] = True
            if tri_has_bnd[fidx] and dist > 0.002:
                if abs(diff.normalized().dot(rnorm)) < 0.60:
                    is_bnd[i] = True

    valid = (~is_bnd) & (~is_norm) if use_overlap_mask else np.ones(n, dtype=bool)
    return signed, closest, valid, is_bnd, is_norm


def tet_volume(a, b, c, d):
    return np.abs(np.einsum('ij,ij->i', a - d, np.cross(b - d, c - d))) / 6.0


def build_delta_prism_mesh(base_v, base_f, closest_v, signed_m, valid_mask, threshold_m):
    """Build closed 3D delta prism volume where signed_m > +threshold_m."""
    f_valid = np.all(valid_mask[base_f], axis=1)
    f_signed = signed_m[base_f].mean(axis=1)
    sel = f_valid & (f_signed > threshold_m)
    sel_f = base_f[sel]
    if len(sel_f) == 0:
        return np.zeros((0, 3)), np.zeros((0, 3), dtype=np.int32), np.zeros(0), 0.0, 0.0, 0

    A0, B0, C0 = closest_v[sel_f[:, 0]], closest_v[sel_f[:, 1]], closest_v[sel_f[:, 2]]
    A1, B1, C1 = base_v[sel_f[:, 0]], base_v[sel_f[:, 1]], base_v[sel_f[:, 2]]
    vol = float(np.sum(
        tet_volume(A0, B0, C0, A1) +
        tet_volume(B0, C0, A1, B1) +
        tet_volume(C0, A1, B1, C1)
    ))
    area = float(0.5 * np.sum(np.linalg.norm(np.cross(B1 - A1, C1 - A1), axis=1)))

    used_idx, inv = np.unique(sel_f, return_inverse=True)
    local_f = inv.reshape(-1, 3)
    k = len(used_idx)

    top_v = base_v[used_idx]
    bot_v = closest_v[used_idx]
    mags = np.abs(signed_m[used_idx])
    verts = np.vstack([top_v, bot_v])
    vert_mags = np.concatenate([mags, mags])

    top_faces = local_f
    bot_faces = local_f[:, [0, 2, 1]] + k

    edges = np.vstack([local_f[:, [0, 1]], local_f[:, [1, 2]], local_f[:, [2, 0]]])
    edges_sorted = np.sort(edges, axis=1)
    edge_keys = edges_sorted[:, 0].astype(np.int64) * k + edges_sorted[:, 1].astype(np.int64)
    uniq_keys, counts = np.unique(edge_keys, return_counts=True)
    bnd_set = set(uniq_keys[counts == 1].tolist())

    side_faces = []
    for e0, e1 in edges:
        ek = int(min(e0, e1)) * k + int(max(e0, e1))
        if ek in bnd_set:
            side_faces.append([e0, e1, e1 + k])
            side_faces.append([e0, e1 + k, e0 + k])

    if side_faces:
        all_faces = np.vstack([top_faces, bot_faces, np.array(side_faces, dtype=np.int32)])
    else:
        all_faces = np.vstack([top_faces, bot_faces])
    return verts, all_faces, vert_mags, vol, area, int(len(sel_f))


# ---------------------------------------------------------------------------
# Workbench Rendering
# ---------------------------------------------------------------------------

def pos_color(mag, clamp):
    t = max(0.0, min(1.0, mag / max(clamp, 1e-8)))
    return (0.96 - 0.10 * t, 0.48 * (1.0 - t) ** 1.2 + 0.08 * t, 0.30 * (1.0 - t) ** 1.5 + 0.12 * t, 1.0)


def neg_color(mag, clamp):
    t = max(0.0, min(1.0, mag / max(clamp, 1e-8)))
    return (0.28 * (1.0 - t) ** 1.4 + 0.06 * t, 0.68 * (1.0 - t) ** 1.1 + 0.24 * t, 0.96 - 0.06 * t, 1.0)


def combined_color(val, clamp, valid=True):
    if not valid:
        return (0.28, 0.30, 0.34, 1.0)
    t = max(-1.0, min(1.0, val / max(clamp, 1e-8)))
    if t >= 0.0:
        return (0.94 + (0.85 - 0.94) * t, 0.94 * (1.0 - t) ** 1.15 + 0.12 * t, 0.94 * (1.0 - t) ** 1.4 + 0.14 * t, 1.0)
    u = -t
    return (0.94 * (1.0 - u) ** 1.4 + 0.12 * u, 0.94 * (1.0 - u) ** 1.1 + 0.30 * u, 0.94 + (0.88 - 0.94) * u, 1.0)


def setup_workbench(bmin, bmax, res=512):
    bpy.ops.wm.read_factory_settings(use_empty=True)
    scene = bpy.context.scene
    scene.render.engine = 'BLENDER_WORKBENCH'
    scene.display.shading.light = 'STUDIO'
    scene.display.shading.studio_light = 'studio.sl'
    scene.display.shading.color_type = 'VERTEX'
    scene.display.shading.show_cavity = True
    scene.display.shading.cavity_ridge_factor = 0.38
    scene.display.shading.cavity_valley_factor = 0.38
    scene.render.resolution_x = res
    scene.render.resolution_y = res
    scene.render.resolution_percentage = 100
    scene.world = bpy.data.worlds.new("W")
    scene.world.color = (0.12, 0.13, 0.16)
    scene.view_settings.view_transform = 'Standard'

    center = 0.5 * (bmin + bmax)
    extent = max(float(np.max(bmax - bmin)), 1e-4)
    cam_d = bpy.data.cameras.new("Cam")
    cam_d.type = 'ORTHO'
    cam_d.ortho_scale = extent * 1.24
    cam_d.clip_start = max(1e-4, extent * 0.01)
    cam_d.clip_end = extent * 20.0
    cam_o = bpy.data.objects.new("Cam", cam_d)
    scene.collection.objects.link(cam_o)
    scene.camera = cam_o
    return scene, cam_o, Vector(center.tolist()), extent * 3.0


def add_mesh_vcol(scene, name, verts, faces, colors_rgba, smooth=True):
    if len(verts) == 0 or len(faces) == 0:
        return None
    me = bpy.data.meshes.new(name)
    me.from_pydata(verts.tolist(), [], faces.tolist())
    me.update()
    if smooth:
        for p in me.polygons:
            p.use_smooth = True
    vcol = me.color_attributes.new(name="Col", type='BYTE_COLOR', domain='POINT')
    for i, c in enumerate(colors_rgba):
        vcol.data[i].color = c
    me.color_attributes.active_color = vcol
    obj = bpy.data.objects.new(name, me)
    scene.collection.objects.link(obj)
    return obj


def render_views(scene, cam_o, cvec, dist, out_dir, prefix, view_preset="standard"):
    if view_preset == "head":
        views = [
            ("Front", Vector((0.0, -1.0, 0.0))),
            ("ThreeQuarter", Vector((0.68, -0.73, 0.06)).normalized()),
            ("Side", Vector((1.0, 0.0, 0.0))),
            ("BottomThreeQuarter", Vector((0.45, -0.75, -0.48)).normalized()),
        ]
    else:
        views = [
            ("Front", Vector((0.0, -1.0, 0.0))),
            ("ThreeQuarter", Vector((0.707, -0.707, 0.08)).normalized()),
            ("Side", Vector((1.0, 0.0, 0.0))),
            ("Back", Vector((0.0, 1.0, 0.0))),
        ]
    out = []
    for vname, dvec in views:
        cam_o.location = cvec + dvec * dist
        cam_o.rotation_euler = (cvec - cam_o.location).to_track_quat('-Z', 'Y').to_euler()
        fp = os.path.join(out_dir, f"{prefix}_{vname}.png")
        scene.render.filepath = fp
        bpy.ops.render.render(write_still=True)
        out.append({"view": vname, "path": fp})
    return out


def write_obj(path, verts, faces):
    with open(path, "w", encoding="utf-8") as fo:
        for v in verts:
            fo.write(f"v {v[0]:.6f} {v[1]:.6f} {v[2]:.6f}\n")
        for f in faces:
            fo.write(f"f {int(f[0])+1} {int(f[1])+1} {int(f[2])+1}\n")


# ---------------------------------------------------------------------------
# Command 2: DIFF
# ---------------------------------------------------------------------------

def cmd_diff(req):
    out_dir = req["outDir"]
    os.makedirs(out_dir, exist_ok=True)
    raw_dir = os.path.join(out_dir, "_views")
    os.makedirs(raw_dir, exist_ok=True)

    ref_data, ref_meta = extract_selected_mesh(req["ref"])
    tgt_data, tgt_meta = extract_selected_mesh(req["target"])

    scale_mode = req.get("scaleMode", "native")
    align_mode = req.get("alignMode", "none")
    scale_lock = req.get("scaleLock")
    tgt_data, align_info = align_meshes(ref_data, tgt_data, ref_meta, tgt_meta, scale_mode, align_mode, scale_lock)

    ref_v, ref_f, ref_n, ref_bnd = ref_data
    tgt_v, tgt_f, tgt_n, tgt_bnd = tgt_data

    use_overlap = req.get("overlapMask", True)
    mode = req.get("mode", "both")
    view_preset = req.get("views", "standard")
    res = int(req.get("resolution", 512))
    export_obj = bool(req.get("exportObj", False))

    signed_t2r, closest_on_ref, valid_t2r, bnd_t2r, norm_t2r = compute_signed_with_closest(
        tgt_v, tgt_n, ref_v, ref_f, ref_bnd, use_overlap_mask=use_overlap
    )
    signed_r2t, closest_on_tgt, valid_r2t, _, _ = compute_signed_with_closest(
        ref_v, ref_n, tgt_v, tgt_f, tgt_bnd, use_overlap_mask=use_overlap
    )

    # Determine display unit (mm or %scale if scaleLock provided and unit == 'pct')
    unit_req = req.get("unit", "mm")
    ref_scale_m = align_info.get("refScaleM")
    if unit_req == "pct" and ref_scale_m:
        unit_label = "%scale"
        unit_factor = 100.0 / ref_scale_m
    else:
        unit_label = "mm"
        unit_factor = 1000.0

    vals_valid = signed_t2r[valid_t2r] * unit_factor
    vals_all = signed_t2r * unit_factor
    abs_valid = np.abs(vals_valid)
    abs_all = np.abs(vals_all)

    # Auto clamp & threshold if not explicitly specified
    if req.get("clamp") is not None:
        clamp_display = float(req["clamp"])
    else:
        p95 = float(np.percentile(abs_valid, 95)) if len(abs_valid) else float(np.percentile(abs_all, 95))
        clamp_display = max(1.0, round(p95 * 1.15, 2))
    clamp_m = clamp_display / unit_factor

    if req.get("threshold") is not None:
        threshold_display = float(req["threshold"])
    else:
        threshold_display = max(0.2, round(clamp_display * 0.15, 2))
    threshold_m = threshold_display / unit_factor

    bmin = np.minimum(tgt_v.min(axis=0), ref_v.min(axis=0))
    bmax = np.maximum(tgt_v.max(axis=0), ref_v.max(axis=0))

    rendered = {}
    mass_stats = None
    exported_objs = {}

    if mode in ("surface", "both"):
        scene, cam_o, cvec, dist = setup_workbench(bmin, bmax, res=res)
        cols = [combined_color(float(signed_t2r[i]), clamp_m, bool(valid_t2r[i])) for i in range(len(tgt_v))]
        add_mesh_vcol(scene, "SurfaceDiff", tgt_v, tgt_f, cols, smooth=True)
        rendered["surface"] = render_views(scene, cam_o, cvec, dist, raw_dir, "surface", view_preset=view_preset)

    if mode in ("mass", "both"):
        pos_v, pos_f, pos_mags, pos_vol_m3, pos_area_m2, pos_tris = build_delta_prism_mesh(
            tgt_v, tgt_f, closest_on_ref, signed_t2r, valid_t2r, threshold_m=threshold_m
        )
        neg_v, neg_f, neg_mags, neg_vol_m3, neg_area_m2, neg_tris = build_delta_prism_mesh(
            ref_v, ref_f, closest_on_tgt, signed_r2t, valid_r2t, threshold_m=threshold_m
        )
        base_grey = (0.76, 0.78, 0.81, 1.0)

        # +MASS on Ref base
        scene, cam_o, cvec, dist = setup_workbench(bmin, bmax, res=res)
        add_mesh_vcol(scene, "RefBase", ref_v, ref_f, [base_grey] * len(ref_v), smooth=True)
        if len(pos_v):
            add_mesh_vcol(scene, "PosMass", pos_v, pos_f, [pos_color(float(m), clamp_m) for m in pos_mags], smooth=False)
        rendered["posOnBase"] = render_views(scene, cam_o, cvec, dist, raw_dir, "pos_base", view_preset=view_preset)

        # +MASS isolated
        scene, cam_o, cvec, dist = setup_workbench(bmin, bmax, res=res)
        if len(pos_v):
            add_mesh_vcol(scene, "PosMassOnly", pos_v, pos_f, [pos_color(float(m), clamp_m) for m in pos_mags], smooth=False)
        rendered["posIsolated"] = render_views(scene, cam_o, cvec, dist, raw_dir, "pos_only", view_preset=view_preset)

        # -MASS on Target base
        scene, cam_o, cvec, dist = setup_workbench(bmin, bmax, res=res)
        add_mesh_vcol(scene, "TgtBase", tgt_v, tgt_f, [base_grey] * len(tgt_v), smooth=True)
        if len(neg_v):
            add_mesh_vcol(scene, "NegMass", neg_v, neg_f, [neg_color(float(m), clamp_m) for m in neg_mags], smooth=False)
        rendered["negOnBase"] = render_views(scene, cam_o, cvec, dist, raw_dir, "neg_base", view_preset=view_preset)

        # -MASS isolated
        scene, cam_o, cvec, dist = setup_workbench(bmin, bmax, res=res)
        if len(neg_v):
            add_mesh_vcol(scene, "NegMassOnly", neg_v, neg_f, [neg_color(float(m), clamp_m) for m in neg_mags], smooth=False)
        rendered["negIsolated"] = render_views(scene, cam_o, cvec, dist, raw_dir, "neg_only", view_preset=view_preset)

        if export_obj:
            if len(pos_v):
                p_obj = os.path.join(out_dir, "positive_delta_mass.obj")
                write_obj(p_obj, pos_v, pos_f)
                exported_objs["positiveObj"] = p_obj
            if len(neg_v):
                n_obj = os.path.join(out_dir, "negative_delta_mass.obj")
                write_obj(n_obj, neg_v, neg_f)
                exported_objs["negativeObj"] = n_obj

        pos_cm3 = pos_vol_m3 * 1e6
        neg_cm3 = neg_vol_m3 * 1e6
        mass_stats = {
            "threshold": round(threshold_display, 3),
            "positive": {
                "volumeCm3": round(pos_cm3, 3),
                "areaCm2": round(pos_area_m2 * 1e4, 3),
                "triangles": pos_tris,
                "maxThickness": round(float(pos_mags.max() * unit_factor), 3) if len(pos_mags) else 0.0,
                "meanThickness": round(float(pos_mags.mean() * unit_factor), 3) if len(pos_mags) else 0.0,
                "volumePctRefScale3": round(float(pos_vol_m3 / (ref_scale_m ** 3) * 100.0), 3) if ref_scale_m else None,
            },
            "negative": {
                "volumeCm3": round(neg_cm3, 3),
                "areaCm2": round(neg_area_m2 * 1e4, 3),
                "triangles": neg_tris,
                "maxThickness": round(float(neg_mags.max() * unit_factor), 3) if len(neg_mags) else 0.0,
                "meanThickness": round(float(neg_mags.mean() * unit_factor), 3) if len(neg_mags) else 0.0,
                "volumePctRefScale3": round(float(neg_vol_m3 / (ref_scale_m ** 3) * 100.0), 3) if ref_scale_m else None,
            },
            "netVolumeDeltaCm3": round(pos_cm3 - neg_cm3, 3),
        }

    def stats_block(arr):
        if len(arr) == 0:
            return None
        a = np.abs(arr)
        return {
            "meanSigned": round(float(np.mean(arr)), 3),
            "rms": round(float(np.sqrt(np.mean(arr ** 2))), 3),
            "p50Abs": round(float(np.percentile(a, 50)), 3),
            "p90Abs": round(float(np.percentile(a, 90)), 3),
            "p95Abs": round(float(np.percentile(a, 95)), 3),
            "maxOutward": round(float(np.max(arr)), 3),
            "maxInward": round(float(np.min(arr)), 3),
        }

    # Symmetric Chamfer in display unit
    r2t_abs = np.abs(signed_r2t[valid_r2t] * unit_factor) if valid_r2t.any() else np.abs(signed_r2t * unit_factor)
    chamfer = round(float(0.5 * ((np.mean(abs_valid) if len(abs_valid) else np.mean(abs_all)) + np.mean(r2t_abs))), 3)

    return {
        "command": "mesh-diff",
        "mode": mode,
        "unit": unit_label,
        "clamp": round(clamp_display, 3),
        "threshold": round(threshold_display, 3),
        "ref": ref_meta,
        "target": tgt_meta,
        "alignment": align_info,
        "coverage": {
            "overlapMaskEnabled": use_overlap,
            "totalTargetVertices": int(len(tgt_v)),
            "validOverlapVertices": int(valid_t2r.sum()),
            "validOverlapPct": round(float(valid_t2r.mean() * 100.0), 1),
            "excludedBoundaryPct": round(float(bnd_t2r.mean() * 100.0), 1),
            "excludedNormalPct": round(float(norm_t2r.mean() * 100.0), 1),
        },
        "overlapOnlyStats": stats_block(vals_valid),
        "unfilteredAllStats": stats_block(vals_all),
        "symmetricChamferMean": chamfer,
        "deltaMass": mass_stats,
        "exportedObjs": exported_objs,
        "renderedViews": rendered,
    }


# ---------------------------------------------------------------------------
# Command 3: SLICE
# ---------------------------------------------------------------------------

def slice_mesh_plane(verts, faces, axis, value):
    other = [i for i in range(3) if i != axis]
    c = verts[:, axis] - value
    fc = c[faces]
    cross = np.where(np.any(fc >= 0, axis=1) & np.any(fc <= 0, axis=1))[0]
    segs = []
    for fi in cross:
        tri = faces[fi]
        pts = []
        for a, b in ((0, 1), (1, 2), (2, 0)):
            ca, cb = fc[fi, a], fc[fi, b]
            if (ca >= 0 and cb < 0) or (ca < 0 and cb >= 0):
                t = ca / (ca - cb)
                p = verts[tri[a]] * (1.0 - t) + verts[tri[b]] * t
                pts.append([round(float(p[other[0]]), 5), round(float(p[other[1]]), 5)])
        if len(pts) == 2:
            segs.append(pts)
    return segs


def cmd_slice(req):
    out_dir = req["outDir"]
    os.makedirs(out_dir, exist_ok=True)

    ref_data, ref_meta = extract_selected_mesh(req["ref"])
    tgt_data, tgt_meta = extract_selected_mesh(req["target"])
    tgt_data, align_info = align_meshes(
        ref_data, tgt_data, ref_meta, tgt_meta,
        req.get("scaleMode", "native"),
        req.get("alignMode", "none"),
        req.get("scaleLock"),
    )
    ref_v, ref_f, _, _ = ref_data
    tgt_v, tgt_f, _, _ = tgt_data

    # Overlapping bounding box for percentage plane placement
    omin = np.maximum(ref_v.min(axis=0), tgt_v.min(axis=0))
    omax = np.minimum(ref_v.max(axis=0), tgt_v.max(axis=0))
    # Fallback to union if disjoint
    for ax in range(3):
        if omax[ax] <= omin[ax]:
            omin[ax] = min(ref_v[:, ax].min(), tgt_v[:, ax].min())
            omax[ax] = max(ref_v[:, ax].max(), tgt_v[:, ax].max())

    axis_map = {"x": 0, "y": 1, "z": 2}
    planes = req.get("planes") or [
        {"axis": "z", "value": 72, "isPercent": True, "label": "Z 72%"},
        {"axis": "z", "value": 52, "isPercent": True, "label": "Z 52%"},
        {"axis": "z", "value": 30, "isPercent": True, "label": "Z 30%"},
        {"axis": "x", "value": 50, "isPercent": True, "label": "X 50% (Midline)"},
    ]

    slices = []
    for pl in planes:
        ax = axis_map[pl["axis"].lower()]
        if pl.get("isPercent"):
            val_m = float(omin[ax] + (pl["value"] / 100.0) * (omax[ax] - omin[ax]))
        else:
            val_m = float(pl["value"]) / 1000.0  # input in mm -> meters
        r_segs = slice_mesh_plane(ref_v, ref_f, ax, val_m)
        t_segs = slice_mesh_plane(tgt_v, tgt_f, ax, val_m)

        def seg_span_mm(segs):
            if not segs:
                return None
            pts = np.array([p for s in segs for p in s], dtype=np.float64)
            span = (pts.max(axis=0) - pts.min(axis=0)) * 1000.0
            return [round(float(span[0]), 2), round(float(span[1]), 2)]

        r_span = seg_span_mm(r_segs)
        t_span = seg_span_mm(t_segs)
        delta_span = [round(t_span[0] - r_span[0], 2), round(t_span[1] - r_span[1], 2)] if (r_span and t_span) else None

        slices.append({
            "label": pl.get("label") or f"{pl['axis'].upper()}={round(val_m*1000,1)}mm",
            "axis": pl["axis"].lower(),
            "axisIndex": ax,
            "valueMm": round(val_m * 1000.0, 2),
            "refSegmentCount": len(r_segs),
            "targetSegmentCount": len(t_segs),
            "refSpanMm": r_span,
            "targetSpanMm": t_span,
            "spanDeltaMm": delta_span,
            "refSegments": r_segs,
            "targetSegments": t_segs,
        })

    return {
        "command": "mesh-slice",
        "ref": ref_meta,
        "target": tgt_meta,
        "alignment": align_info,
        "slices": slices,
    }


def main():
    argv = sys.argv
    if "--" not in argv:
        raise SystemExit("Usage: blender -b -P mesh_backend.py -- <request.json>")
    req_path = argv[argv.index("--") + 1]
    with open(req_path, "r", encoding="utf-8") as f:
        req = json.load(f)

    cmd = req["command"]
    if cmd == "inspect":
        result = cmd_inspect(req)
    elif cmd == "diff":
        result = cmd_diff(req)
    elif cmd == "slice":
        result = cmd_slice(req)
    else:
        raise ValueError(f"Unknown backend command: {cmd}")

    with open(req["resultPath"], "w", encoding="utf-8") as f:
        json.dump(result, f, indent=2, ensure_ascii=False)


if __name__ == "__main__":
    main()
