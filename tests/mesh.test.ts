import test from "node:test";
import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";
import sharp from "sharp";
import {
  meshDiff,
  meshInspect,
  meshSlice,
  parseMeshSelector,
  parseSlicePlane,
  resolveBlenderExecutable,
} from "../src/mesh.ts";

const execFileAsync = promisify(execFile);
const packageRoot = new URL("..", import.meta.url);
const packageRootPath = decodeURIComponent(packageRoot.pathname).replace(/^\/(?:([A-Za-z]:))/, "$1");
const cliPath = join(packageRootPath, "dist", "cli.js");

function hasBlender(): boolean {
  try {
    const exe = resolveBlenderExecutable();
    return exe === "blender" ? false : existsSync(exe);
  } catch {
    return false;
  }
}

function makeBoxObj(cx: number, cy: number, cz: number, sx: number, sy: number, sz: number): string {
  const hx = sx / 2;
  const hy = sy / 2;
  const hz = sz / 2;
  const verts = [
    [cx - hx, cy - hy, cz - hz],
    [cx + hx, cy - hy, cz - hz],
    [cx + hx, cy + hy, cz - hz],
    [cx - hx, cy + hy, cz - hz],
    [cx - hx, cy - hy, cz + hz],
    [cx + hx, cy - hy, cz + hz],
    [cx + hx, cy + hy, cz + hz],
    [cx - hx, cy + hy, cz + hz],
  ];
  // Outward-facing triangles
  const faces = [
    [1, 3, 2], [1, 4, 3], // bottom (-Z)
    [5, 6, 7], [5, 7, 8], // top (+Z)
    [1, 2, 6], [1, 6, 5], // front (-Y)
    [3, 4, 8], [3, 8, 7], // back (+Y)
    [2, 3, 7], [2, 7, 6], // right (+X)
    [4, 1, 5], [4, 5, 8], // left (-X)
  ];
  return [
    ...verts.map((v) => `v ${v[0]} ${v[1]} ${v[2]}`),
    ...faces.map((f) => `f ${f[0]} ${f[1]} ${f[2]}`),
  ].join("\n") + "\n";
}

test("parseMeshSelector parses URI selector parameters and validates bounds", () => {
  const sel = parseMeshSelector(
    "model.blend#obj=Head,Neck&col=Hair&mat=Face&z=-0.025,0.23&y=,0.015&space=local&rest=1&axis=unity-ba&outline=strip",
    "D:\\work",
  );
  assert.deepEqual(sel.objects, ["Head", "Neck"]);
  assert.deepEqual(sel.collections, ["Hair"]);
  assert.equal(sel.materialSubstr, "Face");
  assert.deepEqual(sel.zRange, [-0.025, 0.23]);
  assert.equal(sel.yRange?.[1], 0.015);
  assert.equal(sel.space, "local");
  assert.equal(sel.restPose, true);
  assert.equal(sel.axisRemap, "unity-ba");
  assert.equal(sel.stripOutlineShells, true);

  assert.throws(() => parseMeshSelector("model.blend#unknown=1"), /Unknown selector key/);
  assert.throws(() => parseMeshSelector("model.blend#z=0.5,0.1"), /min .* > max/);
  assert.throws(() => parseMeshSelector("model.blend#axis=bad"), /Invalid axis/);
});

test("parseSlicePlane parses percentage and millimeter plane specs", () => {
  assert.deepEqual(parseSlicePlane("cheek=z:52%"), {
    axis: "z",
    value: 52,
    isPercent: true,
    label: "cheek",
  });
  assert.deepEqual(parseSlicePlane("x:0"), {
    axis: "x",
    value: 0,
    isPercent: false,
    label: "X 0",
  });
  assert.throws(() => parseSlicePlane("w:50%"), /Invalid plane axis/);
  assert.throws(() => parseSlicePlane("z50"), /Invalid plane/);
});

test("comparing-3d-masses Skill documents mesh commands and workflows", async () => {
  const skill = await readFile(join(packageRootPath, "skills", "comparing-3d-masses", "SKILL.md"), "utf8");
  assert.match(skill, /vp mesh-inspect/);
  assert.match(skill, /vp mesh-diff/);
  assert.match(skill, /vp mesh-slice/);
  assert.match(skill, /\+MASS/);
  assert.match(skill, /-MASS/);
  assert.match(skill, /skills\/_shared\/run-vp\.mjs/);
  assert.match(skill, /overlap/i);
});

test("CLI help and usage validation for mesh commands", async () => {
  const { stdout } = await execFileAsync(process.execPath, [cliPath, "mesh-diff", "--help"], {
    cwd: packageRootPath,
  });
  assert.match(stdout, /--mode <mode>/);
  assert.match(stdout, /--scale-mode <mode>/);
  assert.match(stdout, /--export-obj/);

  await assert.rejects(
    execFileAsync(process.execPath, [cliPath, "mesh-diff", "--ref", "a.obj"], { cwd: packageRootPath }),
    (err: any) => err.code === 2 && /missing --target/.test(err.stderr),
  );
});

test("end-to-end Blender mesh-inspect, mesh-diff (+MASS/-MASS + obj), and mesh-slice on synthetic boxes", {
  skip: !hasBlender(),
}, async () => {
  const work = await mkdtemp(join(tmpdir(), "vp-mesh-e2e-"));
  try {
    // Ref: 100mm cube (0.10m). Target: 120mm wide (X protrudes +10mm each side), 80mm tall (Z recessed -10mm each side)
    const refObj = join(work, "ref.obj");
    const tgtObj = join(work, "tgt.obj");
    await writeFile(refObj, makeBoxObj(0, 0, 0, 0.10, 0.10, 0.10), "utf8");
    await writeFile(tgtObj, makeBoxObj(0, 0, 0, 0.12, 0.10, 0.08), "utf8");

    // 1. mesh-inspect
    const inv = await meshInspect({ path: refObj });
    assert.equal(inv.command, "mesh-inspect");
    assert.equal(inv.meshCount, 1);

    // 2. mesh-diff (--mode both + --export-obj)
    const diffOut = join(work, "diff");
    const diffRes = await meshDiff({
      ref: parseMeshSelector(refObj),
      target: parseMeshSelector(tgtObj),
      outDir: diffOut,
      mode: "both",
      threshold: 1.0,
      clamp: 12.0,
      resolution: 256,
      exportObj: true,
    });
    assert.equal(diffRes.command, "mesh-diff");
    const artifacts = diffRes.artifacts as Record<string, string>;
    assert.ok(existsSync(artifacts.surfaceSheet), "surface_sheet.png should exist");
    assert.ok(existsSync(artifacts.deltaMassSheet), "delta_mass_sheet.png should exist");
    assert.ok(existsSync(artifacts.metricsJson), "metrics.json should exist");
    assert.ok(existsSync(artifacts.positiveObj), "positive_delta_mass.obj should exist");
    assert.ok(existsSync(artifacts.negativeObj), "negative_delta_mass.obj should exist");

    // Verify PNG readability via sharp
    const surfaceMeta = await sharp(artifacts.surfaceSheet).metadata();
    const massMeta = await sharp(artifacts.deltaMassSheet).metadata();
    assert.ok((surfaceMeta.width ?? 0) > 500);
    assert.ok((massMeta.height ?? 0) > 1000);

    // Verify positive & negative delta volumes are both > 0 (since X expanded and Z shrank)
    const dm = diffRes.deltaMass as { positive: { volumeCm3: number }; negative: { volumeCm3: number } };
    assert.ok(dm.positive.volumeCm3 > 50, `Expected positive volume > 50 cm^3, got ${dm.positive.volumeCm3}`);
    assert.ok(dm.negative.volumeCm3 > 50, `Expected negative volume > 50 cm^3, got ${dm.negative.volumeCm3}`);

    // 3. mesh-slice
    const sliceOut = join(work, "slice");
    const sliceRes = await meshSlice({
      ref: parseMeshSelector(refObj),
      target: parseMeshSelector(tgtObj),
      outDir: sliceOut,
      planes: [parseSlicePlane("midZ=z:50%"), parseSlicePlane("midX=x:50%")],
    });
    assert.equal(sliceRes.command, "mesh-slice");
    const sliceArtifacts = sliceRes.artifacts as Record<string, string>;
    assert.ok(existsSync(sliceArtifacts.slicesSheet), "slices_sheet.png should exist");
    assert.ok(existsSync(sliceArtifacts.slicesJson), "slices.json should exist");
    const slices = sliceRes.slices as Array<{ label: string; spanDeltaMm: [number, number] | null }>;
    assert.equal(slices.length, 2);
    // midZ slice cuts X-Y plane: Target X is +20mm wider, Y is 0mm delta
    assert.ok(Math.abs((slices[0].spanDeltaMm?.[0] ?? 0) - 20) < 0.5);
  } finally {
    await rm(work, { recursive: true, force: true });
  }
});
