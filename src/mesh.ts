import { execFile } from "node:child_process";
import { existsSync, readdirSync } from "node:fs";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, isAbsolute, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import sharp from "sharp";

const execFileAsync = promisify(execFile);

export type MeshSpace = "world" | "local";
export type MeshAxisRemap = "identity" | "unity-ba";
export type MeshScaleMode = "native" | "landmarks" | "icp";
export type MeshAlignMode = "none" | "centroid";
export type MeshDiffMode = "surface" | "mass" | "both";
export type MeshViewPreset = "standard" | "head";
export type MeshUnit = "mm" | "pct";

export interface MeshSelector {
  path: string;
  objects?: string[];
  objectSubstr?: string;
  collections?: string[];
  materialSubstr?: string;
  xRange?: [number, number];
  yRange?: [number, number];
  zRange?: [number, number];
  space?: MeshSpace;
  restPose?: boolean;
  axisRemap?: MeshAxisRemap;
  stripOutlineShells?: boolean;
  landmarks?: Record<string, [number, number, number] | string>;
}

export interface SlicePlaneSpec {
  axis: "x" | "y" | "z";
  value: number;
  isPercent: boolean;
  label?: string;
}

export interface MeshInspectInput {
  path: string;
  blenderPath?: string;
}

export interface MeshDiffInput {
  ref: MeshSelector;
  target: MeshSelector;
  outDir: string;
  mode?: MeshDiffMode;
  scaleMode?: MeshScaleMode;
  alignMode?: MeshAlignMode;
  scaleLock?: [string, string];
  unit?: MeshUnit;
  clamp?: number;
  threshold?: number;
  overlapMask?: boolean;
  views?: MeshViewPreset;
  resolution?: number;
  exportObj?: boolean;
  blenderPath?: string;
}

export interface MeshSliceInput {
  ref: MeshSelector;
  target: MeshSelector;
  outDir: string;
  planes?: SlicePlaneSpec[];
  scaleMode?: MeshScaleMode;
  alignMode?: MeshAlignMode;
  scaleLock?: [string, string];
  blenderPath?: string;
}

function parseNumericRange(raw: string, key: string): [number, number] {
  const parts = raw.split(",");
  if (parts.length !== 2) {
    throw new Error(`Invalid ${key} range "${raw}"; expected min,max (either bound may be empty)`);
  }
  const lo = parts[0].trim() === "" ? -1e18 : Number(parts[0]);
  const hi = parts[1].trim() === "" ? 1e18 : Number(parts[1]);
  if (!Number.isFinite(lo) || !Number.isFinite(hi)) {
    throw new Error(`Invalid numeric values in ${key} range "${raw}"`);
  }
  if (lo > hi) {
    throw new Error(`Invalid ${key} range "${raw}": min (${lo}) > max (${hi})`);
  }
  return [lo, hi];
}

export function parseMeshSelector(rawSpec: string, cwd = process.cwd()): MeshSelector {
  if (!rawSpec || !rawSpec.trim()) {
    throw new Error("Mesh selector cannot be empty");
  }
  const hashIdx = rawSpec.indexOf("#");
  const rawPath = hashIdx === -1 ? rawSpec : rawSpec.slice(0, hashIdx);
  const query = hashIdx === -1 ? "" : rawSpec.slice(hashIdx + 1);
  if (!rawPath.trim()) {
    throw new Error(`Missing file path in mesh selector "${rawSpec}"`);
  }
  const resolvedPath = isAbsolute(rawPath) ? rawPath : resolve(cwd, rawPath);
  const selector: MeshSelector = { path: resolvedPath };

  if (!query) return selector;

  const params = new URLSearchParams(query);
  for (const [key, val] of params.entries()) {
    switch (key) {
      case "obj":
        selector.objects = val.split(",").map((s) => s.trim()).filter(Boolean);
        break;
      case "obj_sub":
        selector.objectSubstr = val;
        break;
      case "col":
        selector.collections = val.split(",").map((s) => s.trim()).filter(Boolean);
        break;
      case "mat":
        selector.materialSubstr = val;
        break;
      case "x":
        selector.xRange = parseNumericRange(val, "x");
        break;
      case "y":
        selector.yRange = parseNumericRange(val, "y");
        break;
      case "z":
        selector.zRange = parseNumericRange(val, "z");
        break;
      case "space":
        if (val !== "world" && val !== "local") {
          throw new Error(`Invalid space "${val}" in selector; expected "world" or "local"`);
        }
        selector.space = val;
        break;
      case "rest":
        selector.restPose = val === "1" || val.toLowerCase() === "true";
        break;
      case "axis":
        if (val !== "identity" && val !== "unity-ba") {
          throw new Error(`Invalid axis "${val}" in selector; expected "identity" or "unity-ba"`);
        }
        selector.axisRemap = val;
        break;
      case "outline":
        if (val !== "strip" && val !== "keep") {
          throw new Error(`Invalid outline "${val}" in selector; expected "strip" or "keep"`);
        }
        selector.stripOutlineShells = val === "strip";
        break;
      default:
        throw new Error(`Unknown selector key "${key}" in "${rawSpec}"`);
    }
  }
  return selector;
}

export function parseSlicePlane(raw: string): SlicePlaneSpec {
  // Format: [label=]axis:value[%]  e.g. "z:52%", "x:0", "cheek=z:45%"
  let label: string | undefined;
  let body = raw.trim();
  const eqIdx = body.indexOf("=");
  if (eqIdx !== -1) {
    label = body.slice(0, eqIdx).trim();
    body = body.slice(eqIdx + 1).trim();
  }
  const colonIdx = body.indexOf(":");
  if (colonIdx === -1) {
    throw new Error(`Invalid plane "${raw}"; expected <axis>:<value>[%], e.g. z:52% or x:0`);
  }
  const axis = body.slice(0, colonIdx).trim().toLowerCase();
  if (axis !== "x" && axis !== "y" && axis !== "z") {
    throw new Error(`Invalid plane axis "${axis}" in "${raw}"; expected x, y, or z`);
  }
  const valStr = body.slice(colonIdx + 1).trim();
  const isPercent = valStr.endsWith("%");
  const numStr = isPercent ? valStr.slice(0, -1).trim() : valStr;
  const value = Number(numStr);
  if (!Number.isFinite(value)) {
    throw new Error(`Invalid plane value "${valStr}" in "${raw}"`);
  }
  return {
    axis,
    value,
    isPercent,
    label: label || `${axis.toUpperCase()} ${valStr}`,
  };
}

export function resolveBlenderExecutable(explicitPath?: string): string {
  if (explicitPath) {
    if (!existsSync(explicitPath)) {
      throw new Error(`Specified Blender executable not found: ${explicitPath}`);
    }
    return explicitPath;
  }
  if (process.env.VP_BLENDER_PATH) {
    if (!existsSync(process.env.VP_BLENDER_PATH)) {
      throw new Error(`VP_BLENDER_PATH points to a missing file: ${process.env.VP_BLENDER_PATH}`);
    }
    return process.env.VP_BLENDER_PATH;
  }

  // Search OS standard locations on Windows / macOS
  if (process.platform === "win32") {
    const candidates: string[] = [];
    const localAppData = process.env.LOCALAPPDATA;
    if (localAppData) {
      const base = join(localAppData, "Programs", "Blender");
      if (existsSync(base)) {
        for (const d of readdirSync(base).sort().reverse()) {
          candidates.push(join(base, d, "blender.exe"));
        }
      }
    }
    const progFiles = process.env.ProgramFiles || "C:\\Program Files";
    const bfBase = join(progFiles, "Blender Foundation");
    if (existsSync(bfBase)) {
      for (const d of readdirSync(bfBase).sort().reverse()) {
        candidates.push(join(bfBase, d, "blender.exe"));
      }
    }
    for (const c of candidates) {
      if (existsSync(c)) return c;
    }
  } else if (process.platform === "darwin") {
    const macApp = "/Applications/Blender.app/Contents/MacOS/Blender";
    if (existsSync(macApp)) return macApp;
  }

  // Fallback to PATH lookup ("blender")
  return "blender";
}

function resolveBackendScriptPath(): string {
  const here = dirname(fileURLToPath(import.meta.url));
  const candidates = [
    join(here, "mesh_backend.py"),
    join(here, "..", "src", "mesh_backend.py"),
    join(here, "..", "dist", "mesh_backend.py"),
  ];
  for (const c of candidates) {
    if (existsSync(c)) return c;
  }
  throw new Error(`mesh_backend.py not found near ${here}`);
}

async function runBlenderBackend<T>(requestPayload: Record<string, unknown>, blenderPath?: string): Promise<T> {
  const blenderExe = resolveBlenderExecutable(blenderPath);
  const backendPy = resolveBackendScriptPath();
  const workDir = await mkdtemp(join(tmpdir(), "vp-mesh-"));
  const reqPath = join(workDir, "request.json");
  const resultPath = join(workDir, "result.json");

  try {
    await writeFile(reqPath, JSON.stringify({ ...requestPayload, resultPath }, null, 2), "utf8");
    try {
      await execFileAsync(
        blenderExe,
        ["-b", "--factory-startup", "--disable-autoexec", "--python-exit-code", "1", "-P", backendPy, "--", reqPath],
        { maxBuffer: 32 * 1024 * 1024 },
      );
    } catch (err) {
      const e = err as { code?: string; stderr?: string; stdout?: string; message?: string };
      if (e.code === "ENOENT") {
        throw new Error(
          `Blender executable "${blenderExe}" not found. Install Blender 4.x or pass --blender <path> / set VP_BLENDER_PATH.`,
        );
      }
      const details = [e.stderr, e.stdout].filter(Boolean).join("\n").trim();
      throw new Error(`Blender geometry backend failed: ${details || e.message || String(err)}`);
    }
    const raw = await readFile(resultPath, "utf8");
    return JSON.parse(raw) as T;
  } finally {
    await rm(workDir, { recursive: true, force: true });
  }
}

function escapeXml(str: string): string {
  return str
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// ---------------------------------------------------------------------------
// Sheet Composers (Pure Node + sharp + SVG — Zero Pillow/Font Dependencies)
// ---------------------------------------------------------------------------

interface RenderedView {
  view: string;
  path: string;
}

async function composeSurfaceSheet(
  views: RenderedView[],
  meta: {
    title: string;
    subtitle: string;
    clamp: number;
    unit: string;
    footer: string;
  },
  outPath: string,
): Promise<string> {
  const tile = 380;
  const pad = 16;
  const headerH = 96;
  const footerH = 44;
  const cols = views.length;
  const W = cols * tile + (cols + 1) * pad;
  const H = headerH + tile + pad + footerH;

  // Build SVG background + header + colorbar + labels + footer
  const cbW = 360;
  const cbH = 14;
  const cbX = W - cbW - 150 - pad;
  const cbY = 18;

  const viewLabels = views
    .map((v, i) => {
      const x = pad + i * (tile + pad);
      return `<rect x="${x}" y="${headerH}" width="${tile}" height="${tile}" fill="none" stroke="#373c48" stroke-width="1"/>
      <text x="${x + 10}" y="${headerH + 22}" fill="#ebf0f8" font-family="sans-serif" font-size="14" font-weight="600">${escapeXml(v.view)}</text>`;
    })
    .join("\n");

  const svg = `<svg width="${W}" height="${H}" xmlns="http://www.w3.org/2000/svg">
    <defs>
      <linearGradient id="divGrad" x1="0%" y1="0%" x2="100%" y2="0%">
        <stop offset="0%" stop-color="#1f4de0"/>
        <stop offset="50%" stop-color="#f0f0f0"/>
        <stop offset="100%" stop-color="#d91f24"/>
      </linearGradient>
    </defs>
    <rect width="${W}" height="${H}" fill="#121419"/>
    <text x="${pad}" y="30" fill="#f2f5fa" font-family="sans-serif" font-size="20" font-weight="700">${escapeXml(meta.title)}</text>
    <text x="${pad}" y="58" fill="#b8c4d8" font-family="sans-serif" font-size="14">${escapeXml(meta.subtitle)}</text>
    <rect x="${cbX}" y="${cbY}" width="${cbW}" height="${cbH}" fill="url(#divGrad)" stroke="#9aa3b2" stroke-width="1"/>
    <text x="${cbX}" y="${cbY + cbH + 15}" fill="#8ab8ff" font-family="sans-serif" font-size="12">-${meta.clamp}${escapeXml(meta.unit)} (Recessed)</text>
    <text x="${cbX + cbW / 2}" y="${cbY + cbH + 15}" text-anchor="middle" fill="#e6eaf0" font-family="sans-serif" font-size="12">0</text>
    <text x="${cbX + cbW}" y="${cbY + cbH + 15}" text-anchor="end" fill="#ff9696" font-family="sans-serif" font-size="12">+${meta.clamp}${escapeXml(meta.unit)} (Protruding)</text>
    <rect x="${cbX + cbW + 18}" y="${cbY}" width="16" height="${cbH}" fill="#474c57" stroke="#9aa3b2" stroke-width="1"/>
    <text x="${cbX + cbW + 40}" y="${cbY + 12}" fill="#adb6c6" font-family="sans-serif" font-size="12">Masked</text>
    <text x="${pad}" y="${headerH + tile + pad + 24}" fill="#9aa6ba" font-family="sans-serif" font-size="13">${escapeXml(meta.footer)}</text>
  </svg>`;

  const overlaysSvg = `<svg width="${W}" height="${H}" xmlns="http://www.w3.org/2000/svg">${viewLabels}</svg>`;

  const composites: sharp.OverlayOptions[] = [];
  for (let i = 0; i < views.length; i += 1) {
    const buf = await sharp(views[i].path).resize(tile, tile, { fit: "cover" }).png().toBuffer();
    composites.push({ input: buf, left: pad + i * (tile + pad), top: headerH });
  }
  composites.push({ input: Buffer.from(overlaysSvg), left: 0, top: 0 });

  await sharp(Buffer.from(svg)).composite(composites).png().toFile(outPath);
  return outPath;
}

async function composeDeltaMassSheet(
  rows: Array<{ label: string; accent: string; views: RenderedView[] }>,
  title: string,
  subtitle: string,
  outPath: string,
): Promise<string> {
  const tile = 340;
  const pad = 14;
  const headerH = 68;
  const rowHdrH = 30;
  const cols = rows[0]?.views.length ?? 4;
  const W = cols * tile + (cols + 1) * pad;
  const H = headerH + rows.length * (rowHdrH + tile + pad) + pad;

  const rowHeaderParts: string[] = [];
  const labelOverlays: string[] = [];
  const composites: sharp.OverlayOptions[] = [];

  let y = headerH;
  for (const row of rows) {
    rowHeaderParts.push(
      `<rect x="${pad}" y="${y + 4}" width="6" height="20" fill="${row.accent}"/>
       <text x="${pad + 14}" y="${y + 20}" fill="${row.accent}" font-family="sans-serif" font-size="15" font-weight="600">${escapeXml(row.label)}</text>`,
    );
    y += rowHdrH;
    for (let i = 0; i < row.views.length; i += 1) {
      const x = pad + i * (tile + pad);
      const buf = await sharp(row.views[i].path).resize(tile, tile, { fit: "cover" }).png().toBuffer();
      composites.push({ input: buf, left: x, top: y });
      labelOverlays.push(
        `<rect x="${x}" y="${y}" width="${tile}" height="${tile}" fill="none" stroke="#323742" stroke-width="1"/>
         <text x="${x + 10}" y="${y + 22}" fill="#ebf0f8" font-family="sans-serif" font-size="13" font-weight="600">${escapeXml(row.views[i].view)}</text>`,
      );
    }
    y += tile + pad;
  }

  const bgSvg = `<svg width="${W}" height="${H}" xmlns="http://www.w3.org/2000/svg">
    <rect width="${W}" height="${H}" fill="#101216"/>
    <text x="${pad}" y="28" fill="#f4f7fc" font-family="sans-serif" font-size="20" font-weight="700">${escapeXml(title)}</text>
    <text x="${pad}" y="52" fill="#aab2c0" font-family="sans-serif" font-size="13">${escapeXml(subtitle)}</text>
    ${rowHeaderParts.join("\n")}
  </svg>`;

  const fgSvg = `<svg width="${W}" height="${H}" xmlns="http://www.w3.org/2000/svg">${labelOverlays.join("\n")}</svg>`;
  composites.push({ input: Buffer.from(fgSvg), left: 0, top: 0 });

  await sharp(Buffer.from(bgSvg)).composite(composites).png().toFile(outPath);
  return outPath;
}

interface SliceEntry {
  label: string;
  axis: string;
  axisIndex: number;
  valueMm: number;
  refSpanMm: [number, number] | null;
  targetSpanMm: [number, number] | null;
  spanDeltaMm: [number, number] | null;
  refSegments: Array<[[number, number], [number, number]]>;
  targetSegments: Array<[[number, number], [number, number]]>;
}

async function composeSlicesSheet(slices: SliceEntry[], title: string, outPath: string): Promise<string> {
  const panelSize = 380;
  const pad = 16;
  const headerH = 60;
  const cols = Math.min(4, Math.max(1, slices.length));
  const rowCount = Math.ceil(slices.length / cols);
  const W = cols * panelSize + (cols + 1) * pad;
  const H = headerH + rowCount * (panelSize + pad) + pad;

  const panelSvgs: string[] = [];
  for (let idx = 0; idx < slices.length; idx += 1) {
    const s = slices[idx];
    const col = idx % cols;
    const row = Math.floor(idx / cols);
    const ox = pad + col * (panelSize + pad);
    const oy = headerH + row * (panelSize + pad);

    const allPts: Array<[number, number]> = [];
    for (const seg of s.refSegments) allPts.push(seg[0], seg[1]);
    for (const seg of s.targetSegments) allPts.push(seg[0], seg[1]);

    let linesSvg = "";
    if (allPts.length > 0) {
      let xmin = Infinity, xmax = -Infinity, ymin = Infinity, ymax = -Infinity;
      for (const [px, py] of allPts) {
        if (px < xmin) xmin = px;
        if (px > xmax) xmax = px;
        if (py < ymin) ymin = py;
        if (py > ymax) ymax = py;
      }
      const span = Math.max(xmax - xmin, ymax - ymin, 1e-6);
      const cx = 0.5 * (xmin + xmax);
      const cy = 0.5 * (ymin + ymax);
      const margin = 46;
      const scale = (panelSize - 2 * margin) / span;

      const mapPt = (p: [number, number]): [number, number] => {
        const x = ox + panelSize * 0.5 + (p[0] - cx) * scale;
        const y = s.axisIndex === 0
          ? oy + panelSize * 0.5 - (p[1] - cy) * scale
          : oy + panelSize * 0.5 + (p[1] - cy) * scale;
        return [x, y];
      };

      const refPath = s.refSegments
        .map(([a, b]) => {
          const [x0, y0] = mapPt(a);
          const [x1, y1] = mapPt(b);
          return `M${x0.toFixed(1)},${y0.toFixed(1)}L${x1.toFixed(1)},${y1.toFixed(1)}`;
        })
        .join(" ");

      const tgtPath = s.targetSegments
        .map(([a, b]) => {
          const [x0, y0] = mapPt(a);
          const [x1, y1] = mapPt(b);
          return `M${x0.toFixed(1)},${y0.toFixed(1)}L${x1.toFixed(1)},${y1.toFixed(1)}`;
        })
        .join(" ");

      linesSvg = `
        <path d="${refPath}" stroke="#50d7ff" stroke-width="2" fill="none" stroke-linecap="round"/>
        <path d="${tgtPath}" stroke="#ff6e5f" stroke-width="2" fill="none" stroke-linecap="round"/>`;
    }

    const deltaTxt = s.spanDeltaMm
      ? `Delta span: (${s.spanDeltaMm[0] >= 0 ? "+" : ""}${s.spanDeltaMm[0]}, ${s.spanDeltaMm[1] >= 0 ? "+" : ""}${s.spanDeltaMm[1]}) mm`
      : "No overlap segments";

    panelSvgs.push(`
      <rect x="${ox}" y="${oy}" width="${panelSize}" height="${panelSize}" fill="#181a20" stroke="#373c48" stroke-width="1"/>
      <line x1="${ox + panelSize / 2}" y1="${oy + 24}" x2="${ox + panelSize / 2}" y2="${oy + panelSize - 24}" stroke="#2d303a" stroke-width="1"/>
      <line x1="${ox + 24}" y1="${oy + panelSize / 2}" x2="${ox + panelSize - 24}" y2="${oy + panelSize / 2}" stroke="#2d303a" stroke-width="1"/>
      ${linesSvg}
      <text x="${ox + 12}" y="${oy + 22}" fill="#e8ecf2" font-family="sans-serif" font-size="13" font-weight="600">${escapeXml(s.label)} (${s.valueMm}mm)</text>
      <text x="${ox + 12}" y="${oy + panelSize - 12}" fill="#b4bcc8" font-family="sans-serif" font-size="12">${escapeXml(deltaTxt)}</text>
    `);
  }

  const svg = `<svg width="${W}" height="${H}" xmlns="http://www.w3.org/2000/svg">
    <rect width="${W}" height="${H}" fill="#101216"/>
    <text x="${pad}" y="28" fill="#f4f7fc" font-family="sans-serif" font-size="20" font-weight="700">${escapeXml(title)}</text>
    <text x="${pad}" y="48" fill="#aeb8c8" font-family="sans-serif" font-size="13">Cyan = Ref contour   |   Coral = Target contour</text>
    ${panelSvgs.join("\n")}
  </svg>`;

  await sharp(Buffer.from(svg)).png().toFile(outPath);
  return outPath;
}

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

export async function meshInspect(input: MeshInspectInput): Promise<Record<string, unknown>> {
  const resolvedPath = isAbsolute(input.path) ? input.path : resolve(process.cwd(), input.path);
  return runBlenderBackend<Record<string, unknown>>({ command: "inspect", path: resolvedPath }, input.blenderPath);
}

export async function meshDiff(input: MeshDiffInput): Promise<Record<string, unknown>> {
  const outDir = isAbsolute(input.outDir) ? input.outDir : resolve(process.cwd(), input.outDir);
  await mkdir(outDir, { recursive: true });

  const backendResult = await runBlenderBackend<Record<string, unknown>>(
    {
      command: "diff",
      ref: input.ref,
      target: input.target,
      outDir,
      mode: input.mode ?? "both",
      scaleMode: input.scaleMode ?? "native",
      alignMode: input.alignMode ?? "none",
      scaleLock: input.scaleLock ?? null,
      unit: input.unit ?? "mm",
      clamp: input.clamp ?? null,
      threshold: input.threshold ?? null,
      overlapMask: input.overlapMask ?? true,
      views: input.views ?? "standard",
      resolution: input.resolution ?? 512,
      exportObj: input.exportObj ?? false,
    },
    input.blenderPath,
  );

  const rendered = (backendResult.renderedViews ?? {}) as Record<string, RenderedView[]>;
  const unit = String(backendResult.unit ?? "mm");
  const clamp = Number(backendResult.clamp ?? 5);
  const threshold = Number(backendResult.threshold ?? 0.5);
  const cov = backendResult.coverage as { validOverlapPct: number };
  const ov = (backendResult.overlapOnlyStats ?? backendResult.unfilteredAllStats) as {
    meanSigned: number;
    p50Abs: number;
    p90Abs: number;
    maxOutward: number;
    maxInward: number;
  } | null;
  const align = backendResult.alignment as { scaleMode: string; appliedScale: number };

  const artifacts: Record<string, string> = {};

  if (rendered.surface && rendered.surface.length > 0) {
    const surfaceSheet = join(outDir, "surface_sheet.png");
    const subtitle = ov
      ? `Scale: ${align.scaleMode} (${align.appliedScale}x) | Valid Overlap: ${cov.validOverlapPct}% | P50: ${ov.p50Abs}${unit}, P90: ${ov.p90Abs}${unit}, Mean: ${ov.meanSigned >= 0 ? "+" : ""}${ov.meanSigned}${unit}`
      : `Scale: ${align.scaleMode} (${align.appliedScale}x)`;
    const footer = ov
      ? `Range: [${ov.maxInward}, +${ov.maxOutward}]${unit}  |  Symmetric Chamfer: ${backendResult.symmetricChamferMean}${unit}`
      : "";
    await composeSurfaceSheet(
      rendered.surface,
      { title: "3D Signed Surface Diff (Target vs Ref)", subtitle, clamp, unit, footer },
      surfaceSheet,
    );
    artifacts.surfaceSheet = surfaceSheet;
  }

  const dm = backendResult.deltaMass as {
    positive: { volumeCm3: number; areaCm2: number; maxThickness: number; volumePctRefScale3?: number | null };
    negative: { volumeCm3: number; areaCm2: number; maxThickness: number; volumePctRefScale3?: number | null };
    netVolumeDeltaCm3: number;
  } | null;

  if (dm && rendered.posOnBase && rendered.posIsolated && rendered.negOnBase && rendered.negIsolated) {
    const massSheet = join(outDir, "delta_mass_sheet.png");
    const pVolPct = dm.positive.volumePctRefScale3 != null ? ` (${dm.positive.volumePctRefScale3}% scale^3)` : "";
    const nVolPct = dm.negative.volumePctRefScale3 != null ? ` (${dm.negative.volumePctRefScale3}% scale^3)` : "";
    await composeDeltaMassSheet(
      [
        {
          label: `+MASS ON BASE (Target \\ Ref > +${threshold}${unit}) — Vol: ${dm.positive.volumeCm3} cm^3${pVolPct} | Area: ${dm.positive.areaCm2} cm^2 | Max: +${dm.positive.maxThickness}${unit}`,
          accent: "#ff8278",
          views: rendered.posOnBase,
        },
        {
          label: "+MASS ISOLATED SOLID (Standalone positive delta slabs, zero base occlusion)",
          accent: "#ffa587",
          views: rendered.posIsolated,
        },
        {
          label: `-MASS ON BASE (Ref \\ Target > +${threshold}${unit}) — Vol: ${dm.negative.volumeCm3} cm^3${nVolPct} | Area: ${dm.negative.areaCm2} cm^2 | Max: -${dm.negative.maxThickness}${unit}`,
          accent: "#73beff",
          views: rendered.negOnBase,
        },
        {
          label: "-MASS ISOLATED SOLID (Standalone negative delta slabs, zero base occlusion)",
          accent: "#91d2ff",
          views: rendered.negIsolated,
        },
      ],
      `3D Delta Mass Extraction (+MASS / -MASS)  [Threshold ±${threshold}${unit}]`,
      `Scale: ${align.scaleMode} (${align.appliedScale}x) | Valid Overlap: ${cov.validOverlapPct}% | Net Volume Delta: ${dm.netVolumeDeltaCm3 >= 0 ? "+" : ""}${dm.netVolumeDeltaCm3} cm^3`,
      massSheet,
    );
    artifacts.deltaMassSheet = massSheet;
  }

  const exportedObjs = (backendResult.exportedObjs ?? {}) as Record<string, string>;
  if (exportedObjs.positiveObj) artifacts.positiveObj = exportedObjs.positiveObj;
  if (exportedObjs.negativeObj) artifacts.negativeObj = exportedObjs.negativeObj;

  // Remove intermediate _views dir to keep output clean
  await rm(join(outDir, "_views"), { recursive: true, force: true });

  const metricsPath = join(outDir, "metrics.json");
  const finalResult = {
    ...backendResult,
    renderedViews: undefined,
    artifacts: { ...artifacts, metricsJson: metricsPath },
  };
  await writeFile(metricsPath, JSON.stringify(finalResult, null, 2), "utf8");
  return finalResult;
}

export async function meshSlice(input: MeshSliceInput): Promise<Record<string, unknown>> {
  const outDir = isAbsolute(input.outDir) ? input.outDir : resolve(process.cwd(), input.outDir);
  await mkdir(outDir, { recursive: true });

  const backendResult = await runBlenderBackend<{
    command: string;
    ref: unknown;
    target: unknown;
    alignment: unknown;
    slices: SliceEntry[];
  }>(
    {
      command: "slice",
      ref: input.ref,
      target: input.target,
      outDir,
      planes: input.planes ?? null,
      scaleMode: input.scaleMode ?? "native",
      alignMode: input.alignMode ?? "none",
      scaleLock: input.scaleLock ?? null,
    },
    input.blenderPath,
  );

  const slicesSheet = join(outDir, "slices_sheet.png");
  await composeSlicesSheet(backendResult.slices, "3D Cross-Section Contour Overlay (Ref vs Target)", slicesSheet);

  const slicesJson = join(outDir, "slices.json");
  await writeFile(slicesJson, JSON.stringify(backendResult, null, 2), "utf8");

  // Return compact summary (strip raw segment arrays from stdout JSON to keep agent context clean)
  return {
    command: "mesh-slice",
    ref: backendResult.ref,
    target: backendResult.target,
    alignment: backendResult.alignment,
    slices: backendResult.slices.map((s) => ({
      label: s.label,
      axis: s.axis,
      valueMm: s.valueMm,
      refSegmentCount: s.refSegmentCount,
      targetSegmentCount: s.targetSegmentCount,
      refSpanMm: s.refSpanMm,
      targetSpanMm: s.targetSpanMm,
      spanDeltaMm: s.spanDeltaMm,
    })),
    artifacts: {
      slicesSheet,
      slicesJson,
    },
  };
}
