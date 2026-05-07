import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import type {
  ClipboardEvent,
  CSSProperties,
  PointerEvent as ReactPointerEvent,
  ReactNode,
  UIEvent,
} from "react";
import { createPortal } from "react-dom";
import type { Job, JobType, MjFollowupScaleOption, MjPanOptions, MjZoomQuickOptions, Provider } from "./api";
import {
  API_BASE,
  cancelJob,
  createJob,
  deleteJob,
  deleteStoredAsset,
  fetchMediaBlob,
  fetchMjFollowupScaleOptions,
  fetchMjPanOptions,
  fetchMjVaryStyleOptions,
  fetchMjZoomQuickOptions,
  fetchStoragePage,
  jobReferenceUploadFileUrl,
  listJobs,
  login,
  me,
  register,
  resubmitJob,
  resolveMediaUrl,
  setQueuePaused,
  type StorageImageItem,
  type StorageSummary,
  streamUrl,
  uploadFile,
} from "./api";

/** 仅界面展示；下拉第一项 `provider=nano`（Lite 在上） */
const NANO_BRAND_DISPLAY = "NanoBanana-Pro Lite";
/** 仅界面展示；下拉第二项 `provider=nano_max`（Max 在下） */
const NANO_MAX_BRAND_DISPLAY = "NanoBanana-Pro Max";
const GPT_IMAGE_2_LITE_BRAND_DISPLAY = "GPT-Image-2-Lite";
const GPT_IMAGE_2_MAX_BRAND_DISPLAY = "GPT-Image-2-Max";

/** GPT-Image-2：展示 Lcon 实测输出像素（``GPT-Image-2确认尺寸.txt`` 第五、六列）；请求 size 以后端为准，成图以任务返回为准 */
const GPT_IMAGE2_LAND = new Set(["16:9", "21:9", "3:2", "4:3", "5:4"]);
const GPT_IMAGE2_PORT = new Set(["9:16", "2:3", "3:4", "4:5"]);

const GPT_IMAGE2_OUT_1K_LAND: Record<string, string> = {
  "16:9": "1679×937",
  "21:9": "1926×817",
  "3:2": "1531×1027",
  "4:3": "1451×1084",
  "5:4": "1397×1126",
};
const GPT_IMAGE2_OUT_1K_PORT: Record<string, string> = {
  "9:16": "937×1678",
  "2:3": "1027×1531",
  "3:4": "1084×1451",
  "4:5": "1126×1397",
};
const GPT_IMAGE2_OUT_2K_LAND: Record<string, string> = {
  "16:9": "1678×937",
  "21:9": "1926×817",
  "3:2": "1532×1027",
  "4:3": "1451×1084",
  "5:4": "1397×1126",
};
const GPT_IMAGE2_OUT_2K_PORT: Record<string, string> = {
  "9:16": "937×1678",
  "2:3": "1027×1531",
  "3:4": "1084×1451",
  "4:5": "1126×1397",
};
const GPT_IMAGE2_OUT_4K_LAND: Record<string, string> = {
  "16:9": "3840×2160",
  "21:9": "1926×817",
  "3:2": "1532×1027",
  "4:3": "1451×1084",
  "5:4": "1397×1126",
};
const GPT_IMAGE2_OUT_4K_PORT: Record<string, string> = {
  "9:16": "2160×3840",
  "2:3": "1027×1531",
  "3:4": "1085×1450",
  "4:5": "1126×1397",
};

function gptImage2PlannedSizeString(aspect: string, tier: "1k" | "2k" | "4k"): string {
  const a = (aspect || "1:1").trim();
  if (a === "1:1") {
    return "1254×1254";
  }
  if (GPT_IMAGE2_LAND.has(a)) {
    if (tier === "1k") return GPT_IMAGE2_OUT_1K_LAND[a] ?? "1679×937";
    if (tier === "4k") return GPT_IMAGE2_OUT_4K_LAND[a] ?? "3840×2160";
    return GPT_IMAGE2_OUT_2K_LAND[a] ?? "1678×937";
  }
  if (GPT_IMAGE2_PORT.has(a)) {
    if (tier === "1k") return GPT_IMAGE2_OUT_1K_PORT[a] ?? "937×1678";
    if (tier === "4k") return GPT_IMAGE2_OUT_4K_PORT[a] ?? "2160×3840";
    return GPT_IMAGE2_OUT_2K_PORT[a] ?? "937×1678";
  }
  return "1254×1254";
}

function gptImage2PlannedSizeLabel(j: Job): string | null {
  if (j.provider !== "gpt_image_2" && j.provider !== "gpt_image_2_max") return null;
  const ar = (j.aspect_ratio ?? "1:1").trim();
  const raw = (j.resolution ?? "2k").toLowerCase();
  const tier: "1k" | "2k" | "4k" = raw === "1k" || raw === "4k" || raw === "2k" ? (raw as "1k" | "2k" | "4k") : "2k";
  return gptImage2PlannedSizeString(ar, tier);
}

function img2imgModeLabel(provider: Provider): string {
  return provider === "midjourney" ? "垫图" : "图生图";
}

function refUploadFieldLabel(
  provider: Provider,
  jobType: JobType,
  mjModalIntent: "inpaint" | "zoom" = "inpaint",
): string {
  if (provider === "midjourney" && jobType === "blend") return "参考图（2～5张）";
  if (provider === "midjourney" && jobType === "inpaint" && mjModalIntent === "zoom") return "参考图";
  if (provider === "midjourney" && jobType === "inpaint") return "参考图（底图 + 蒙版，2 张）";
  if (provider === "midjourney" && jobType === "reverse_image") return "参考图（1张）";
  if (provider === "midjourney") return "参考图（1～4张）";
  return "参考图";
}

function img2imgUploadRequiredMsg(provider: Provider, jobType: JobType): string {
  if (provider === "midjourney" && jobType === "blend") return "请上传 2～5 张参考图";
  return provider === "midjourney" ? "请至少上传 1 张参考图" : "图生图请至少上传 1 张参考图";
}

/** Describe 上游常把「Submit success / 提交成功」等单独成一段写入 result_text，展示与复制时剔除 */
function mjDescribeResultTextForDisplay(raw: string | null | undefined): string {
  if (!raw) return "";
  const junk = new Set(["submit success", "提交成功", "submission success", "queued", "queue", "排队中"]);
  return raw
    .split(/\n\n+/)
    .map((s) => s.trim())
    .filter((s) => {
      if (!s) return false;
      const k = s.replace(/[.!！?？]+$/g, "").trim().toLowerCase();
      if (junk.has(k)) return false;
      if (s.length < 64 && !s.includes("\n") && /^submit\s+success\.?$/i.test(s)) return false;
      return true;
    })
    .join("\n\n")
    .trim();
}

/**
 * Shorten 上游常在正文前附带「## Important tokens」等分析段；任务卡仅展示从首条序号起的精简列表（与图中「隐藏」红字一致）。
 */
function mjShortenStripAnalysisPrefix(displayCleaned: string): string {
  const t = displayCleaned.replace(/\r\n/g, "\n").trim();
  if (!t) return "";
  if (!/##\s*important\s+tokens/im.test(t)) return t;
  const fromTag = t.slice(t.search(/##\s*important\s+tokens/im));
  const listHead = /\n\s*(?:1[.)．、]\s+|1\uFE0F?\u20E3\s+)/m;
  const hit = fromTag.search(listHead);
  if (hit >= 0) return fromTag.slice(hit + 1).trimStart();
  const hit2 = fromTag.search(/\n(?:\n\s*)*(?:1[.)．、]\s+|1\uFE0F?\u20E3\s+)/m);
  if (hit2 >= 0) return fromTag.slice(hit2 + 1).trimStart();
  return t;
}

/** 反推 / 精简结果按段拆分（条数随正文；支持 ``1.`` / ``1)`` / 换行分段 / keycap 序号如 1️⃣～9️⃣） */
function splitDescribeResultVariants(raw: string): string[] {
  const t = raw.replace(/\r\n/g, "\n").trim();
  if (!t) return [];
  const stripLead = (s: string) =>
    s
      .replace(/^\s*[\u0030-\u0039]\uFE0F?\u20E3\s*/u, "")
      .replace(/^\s*\d+[.)．、]\s*/u, "")
      .trim();
  let chunks = t.split(/\n(?=\s*(?:[\u0030-\u0039]\uFE0F?\u20E3|\d+[.)．、])\s*)/u);
  if (chunks.length <= 1) chunks = t.split(/\n\n+/);
  let out = chunks.map(stripLead).filter(Boolean);
  if (out.length < 2 && /\n\s*\d+[.)．、]\s/u.test(t)) {
    out = t.split(/\n(?=\s*\d+[.)．、]\s*)/u).map(stripLead).filter(Boolean);
  }
  if (out.length === 0) return [t];
  return out;
}

/** 「复制」全部：无序号 emoji / 行首 ``1.`` 等，优先用拆分后的正文拼接 */
function mjDescribeClipboardAllCleaned(raw: string): string {
  const parts = splitDescribeResultVariants(raw);
  if (parts.length) return parts.join("\n\n");
  return raw
    .replace(/[\u0030-\u0039]\uFE0F?\u20E3/gu, "")
    .replace(/^\s*\d+[.)．、]\s*/gmu, "")
    .trim();
}

/** 从剪贴板事件中取出图片 File（截图 / 浏览器复制图片等多为 image/png） */
function imageFilesFromClipboardEvent(e: ClipboardEvent): File[] {
  const dt = e.clipboardData;
  if (!dt) return [];
  const out: File[] = [];
  const items = dt.items;
  if (items) {
    for (let i = 0; i < items.length; i++) {
      const it = items[i];
      if (it?.kind === "file" && (it.type || "").toLowerCase().startsWith("image/")) {
        const f = it.getAsFile();
        if (f) out.push(f);
      }
    }
  }
  if (out.length === 0 && dt.files?.length) {
    for (const f of Array.from(dt.files)) {
      if ((f.type || "").toLowerCase().startsWith("image/")) out.push(f);
    }
  }
  return out;
}

const NANO_ASPECTS = [
  "1:1",
  "16:9",
  "9:16",
  "4:3",
  "3:4",
  "3:2",
  "2:3",
  "5:4",
  "4:5",
  "21:9",
] as const;
const MJ_ASPECTS = ["2:1", "16:9", "3:2", "4:3", "1:1", "3:4", "5:6", "9:16", "2:3", "6:5", "1:2"] as const;

/** 与后端 `GET /jobs` 单次上限一致；列表按 id 从新到旧 */
const JOB_LIST_LIMIT = 200;
/** 「我的任务」面板展示条数（其余历史仍在列表数据中，存储管理见侧栏） */
const MY_TASKS_PANEL_LIMIT = 10;

/** 刷新首页后保留已「加载更早」、且 id 仍小于当前页最旧一条的记录 */
function mergeJobsAfterRefresh(first: Job[], prev: Job[]): Job[] {
  if (first.length === 0) return prev.length ? prev : [];
  const boundary = first[first.length - 1]!.id;
  const firstIds = new Set(first.map((j) => j.id));
  const olderKept = prev.filter((j) => j.id < boundary && !firstIds.has(j.id));
  olderKept.sort((a, b) => b.id - a.id);
  return [...first, ...olderKept];
}

/** 任务结果图 URL 需 JWT；<img> 无法带 Authorization，只能拼 ?token= */
function withAssetAuth(url: string | null): string | null {
  if (!url) return null;
  const u = resolveMediaUrl(url);
  if (!u) return u;
  const isJobAssetFile = u.includes("/assets/") && u.endsWith("/file");
  const isRefUploadFile = u.includes("/reference-uploads/") && u.endsWith("/file");
  if (!isJobAssetFile && !isRefUploadFile) return u;
  const jwt = localStorage.getItem("token");
  if (!jwt) return u;
  const sep = u.includes("?") ? "&" : "?";
  return `${u}${sep}token=${encodeURIComponent(jwt)}`;
}

function pickThumb(j: Job): string | null {
  const thumb = j.assets.find((a) => a.kind === "thumb");
  if (thumb?.download_url) return withAssetAuth(thumb.download_url);
  const res = j.assets.find((a) => a.kind === "result");
  return withAssetAuth(res?.download_url ?? null);
}

function pickResult(j: Job): string | null {
  const res = j.assets.find((a) => a.kind === "result");
  if (res?.download_url) return withAssetAuth(res.download_url);
  return pickThumb(j);
}

/** 单页横向一排最多 4 张；总张数超出则分页 */
const MJ_GALLERY_PAGE_SIZE = 4;

/** 任务大图灯箱：仅用 CSS transform 缩放/平移，避免改 img 尺寸触发重排，大图也尽量丝滑 */
const LB_ZOOM_MIN = 1;
const LB_ZOOM_MAX = 6;

/** 灯箱蒙版画笔：粗细 = max(底图像素宽高) 的比例；深浅 = 预览透明度与导出叠加强度（淡→浓） */
const LB_BRUSH_RADIUS_FRAC_MIN = 0.004;
const LB_BRUSH_RADIUS_FRAC_MAX = 0.14;
const LB_BRUSH_DEPTH_MIN = 0.12;
const LB_BRUSH_DEPTH_MAX = 1;
const LB_BRUSH_SIZE_SLIDER_DEFAULT = 35;
const LB_BRUSH_DEPTH_SLIDER_DEFAULT = 50;

function lbBrushSizeSliderToRadiusFrac(slider: number): number {
  const t = Math.min(1, Math.max(0, (slider - 1) / 99));
  return LB_BRUSH_RADIUS_FRAC_MIN + t * (LB_BRUSH_RADIUS_FRAC_MAX - LB_BRUSH_RADIUS_FRAC_MIN);
}

function lbBrushDepthSliderToStrength(slider: number): number {
  const t = Math.min(1, Math.max(0, slider / 100));
  return LB_BRUSH_DEPTH_MIN + t * (LB_BRUSH_DEPTH_MAX - LB_BRUSH_DEPTH_MIN);
}

/** 内联样式保证横排（不依赖 body.mj-pink-body 下的 CSS，避免 5176 dev 下样式未命中仍竖排） */
const MJ_ROW_VIEWPORT_BASE: CSSProperties = {
  position: "relative",
  width: "100%",
  maxWidth: "100%",
  overflow: "hidden",
  boxSizing: "border-box",
};

function mjRowStripGridStyle(columnCount: number): CSSProperties {
  const n = Math.max(1, columnCount);
  if (n === 4) {
    return {
      position: "absolute",
      inset: 0,
      display: "grid",
      gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
      gridTemplateRows: "repeat(2, minmax(0, 1fr))",
      width: "100%",
      height: "100%",
      gap: 0,
      boxSizing: "border-box",
    };
  }
  return {
    position: "absolute",
    inset: 0,
    display: "grid",
    gridTemplateColumns: `repeat(${n}, minmax(0, 1fr))`,
    gridTemplateRows: "minmax(0, 1fr)",
    width: "100%",
    height: "100%",
    gap: 0,
    boxSizing: "border-box",
  };
}

/** 视口宽高比：四张为 2×2 方阵用 1:1；其余为单行 n:1 */
function mjGalleryViewportAspectRatio(columnCount: number): string {
  const n = Math.max(1, columnCount);
  if (n === 4) return "1 / 1";
  return `${n} / 1`;
}

const MJ_TILE_CELL_STYLE: CSSProperties = {
  minWidth: 0,
  minHeight: 0,
  overflow: "hidden",
  position: "relative",
};

/** 任务画廊单格：缩略/原图 URL + 存储删除所需的 result asset id */
type MjGalleryCell = {
  thumb: string;
  full: string | null;
  assetId: number | null;
  mime: string;
};

/** 是否已有可下载的成图（`result` + `download_url`）；未完成时仅用此项区分「占位+删任务」与「仅 thumb 预览」。 */
function jobHasResultFile(j: Job): boolean {
  return j.assets.some((a) => a.kind === "result" && (a.download_url?.trim() ?? "").length > 0);
}

/** Midjourney 右侧：全部 result；无 result 时退回单张 thumb。 */
function mjGalleryItems(j: Job): MjGalleryCell[] {
  const sorted = j.assets.filter((a) => a.kind === "result" && a.download_url).sort((a, b) => a.id - b.id);
  const fromResults: MjGalleryCell[] = [];
  for (const a of sorted) {
    const u = withAssetAuth(a.download_url);
    if (u)
      fromResults.push({
        thumb: u,
        full: u,
        assetId: a.id,
        mime: a.mime || "image/png",
      });
  }
  if (fromResults.length > 0) return fromResults;
  const t = pickThumb(j);
  const f = pickResult(j);
  const tUrl = t ? withAssetAuth(t) : null;
  const fUrl = f ? withAssetAuth(f) : null;
  if (tUrl) return [{ thumb: tUrl, full: fUrl, assetId: null, mime: "image/png" }];
  return [];
}

const MJ_SIDEBAR_STORAGE_PREVIEW_LIMIT = 16;

const STORAGE_LOCAL_SUMMARY_KEY = "genimg:ssSum:v1:";
const STORAGE_LOCAL_MODAL_KEY = "genimg:ssModal:v1:";

function readStorageCacheJson<T>(key: string): T | null {
  try {
    const raw = localStorage.getItem(key);
    if (!raw) return null;
    return JSON.parse(raw) as T;
  } catch {
    return null;
  }
}

function writeStorageCacheJson(key: string, value: unknown): void {
  try {
    localStorage.setItem(key, JSON.stringify(value));
  } catch {
    /* 配额满等 */
  }
}

type PersistedModalStorage = {
  items: StorageImageItem[];
  quota_bytes: number;
  used_bytes: number;
  items_total: number;
  has_more: boolean;
  next_offset: number;
};

function readCachedStorageSummary(email: string): StorageSummary | null {
  return readStorageCacheJson<StorageSummary>(STORAGE_LOCAL_SUMMARY_KEY + email);
}

function writeCachedStorageSummary(email: string, s: StorageSummary): void {
  writeStorageCacheJson(STORAGE_LOCAL_SUMMARY_KEY + email, s);
}

function readPersistedModalStorage(email: string): PersistedModalStorage | null {
  return readStorageCacheJson<PersistedModalStorage>(STORAGE_LOCAL_MODAL_KEY + email);
}

function writePersistedModalStorage(email: string, p: PersistedModalStorage): void {
  writeStorageCacheJson(STORAGE_LOCAL_MODAL_KEY + email, p);
}

/** 从我的任务 / 存储缩略图拖到参考图区时携带的载荷（与 dropzone 解析一致） */
const GENIMG_REF_DRAG_MIME = "application/x-genimg-ref";

/** 侧栏：已写入用户存储的成图缩略图预览（点击进存储管理） */
function MjSidebarStoragePreview({
  items,
  itemsTotal,
  onManage,
  enableReferenceDrag,
}: {
  items: StorageImageItem[];
  itemsTotal: number;
  onManage: () => void;
  /** 为 true 时缩略图可拖到左侧参考图区 */
  enableReferenceDrag?: boolean;
}) {
  return (
    <div className="mj-sidebar-storage-preview">
      <div
        className="mj-sidebar-storage-preview__grid"
        role="list"
        aria-label="已存成图预览（Lite / Max / GPT-Image-2 / Midjourney 共用存储）"
      >
        {items.length === 0 ? (
          <div className="muted mj-sidebar-storage-preview__empty">
            暂无已存图；任一模型任务成功后写入存储即可在此预览（与顶部「存储空间」同一库）
          </div>
        ) : (
          items.map((it) => {
            const thumbPath = (it.thumb_download_url?.trim() || it.download_url).trim();
            const src = thumbPath ? withAssetAuth(resolveMediaUrl(thumbPath)) : null;
            return (
              <button
                key={it.asset_id}
                type="button"
                className="mj-sidebar-storage-preview__cell"
                onClick={onManage}
                title="打开存储管理"
                aria-label={`任务 ${it.job_id} 已存图`}
              >
                {src ? (
                  <img
                    src={src}
                    alt=""
                    loading="lazy"
                    decoding="async"
                    draggable={Boolean(enableReferenceDrag)}
                    onDragStart={(e) => {
                      if (!enableReferenceDrag) return;
                      e.stopPropagation();
                      const payload = {
                        kind: "storage_asset",
                        assetId: it.asset_id,
                        downloadUrl: it.download_url,
                      };
                      e.dataTransfer.setData(GENIMG_REF_DRAG_MIME, JSON.stringify(payload));
                      e.dataTransfer.setData("text/plain", "genimg-ref");
                      e.dataTransfer.effectAllowed = "copy";
                    }}
                  />
                ) : (
                  <span className="muted">—</span>
                )}
              </button>
            );
          })
        )}
      </div>
      {itemsTotal > items.length && items.length > 0 ? (
        <p className="muted mj-sidebar-storage-preview__hint">共 {itemsTotal} 张</p>
      ) : null}
    </div>
  );
}

function MjGalleryPagination({
  page,
  totalPages,
  totalItems,
  onPageChange,
}: {
  page: number;
  totalPages: number;
  totalItems: number;
  onPageChange: (p: number) => void;
}) {
  const [goDraft, setGoDraft] = useState(String(page));
  useEffect(() => setGoDraft(String(page)), [page]);

  if (totalPages <= 1) return null;

  function submitGo() {
    const n = Number.parseInt(goDraft, 10);
    if (Number.isFinite(n)) onPageChange(Math.min(totalPages, Math.max(1, n)));
    else setGoDraft(String(page));
  }

  return (
    <div className="mj-gallery-pagination" role="navigation" aria-label="结果图分页">
      <span className="mj-gallery-pagination__total">共 {totalItems} 张</span>
      <div className="mj-gallery-pagination__controls">
        <button
          type="button"
          className="mj-gallery-pagination__arrow"
          disabled={page <= 1}
          onClick={() => onPageChange(page - 1)}
          aria-label="上一页"
        >
          ‹
        </button>
        <span className="mj-gallery-pagination__page-indicator">
          <span className="mj-gallery-pagination__page-num mj-gallery-pagination__page-num--current">{page}</span>
          <span className="mj-gallery-pagination__slash">/</span>
          <span className="mj-gallery-pagination__page-num">{totalPages}</span>
        </span>
        <button
          type="button"
          className="mj-gallery-pagination__arrow"
          disabled={page >= totalPages}
          onClick={() => onPageChange(page + 1)}
          aria-label="下一页"
        >
          ›
        </button>
      </div>
      <label className="mj-gallery-pagination__goto">
        前往
        <input
          type="text"
          inputMode="numeric"
          className="mj-gallery-pagination__goto-input"
          value={goDraft}
          onChange={(e) => setGoDraft(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") submitGo();
          }}
          onBlur={submitGo}
          aria-label="跳转到页码"
        />
        页
      </label>
    </div>
  );
}

function IconTileTrash() {
  return (
    <svg className="mj-tile__btn-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#ffffff" strokeWidth="2" aria-hidden>
      <path
        strokeLinecap="round"
        strokeLinejoin="round"
        d="M19 7l-.867 12.142A2 2 0 0116.138 21H7.862a2 2 0 01-1.995-1.858L5 7m5 4v6m4-6v6m1-10V4a1 1 0 00-1-1h-4a1 1 0 00-1 1v3M4 7h16"
      />
    </svg>
  );
}

function IconTileRetry() {
  return (
    <svg className="mj-tile__btn-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#ffffff" strokeWidth="2" aria-hidden>
      <path strokeLinecap="round" strokeLinejoin="round" d="M21 12a9 9 0 0 0-9-9 9.75 9.75 0 0 0-6.74 2.74L3 8" />
      <path strokeLinecap="round" strokeLinejoin="round" d="M3 3v5h5" />
      <path strokeLinecap="round" strokeLinejoin="round" d="M3 12a9 9 0 0 0 9 9 9.75 9.75 0 0 0 6.74-2.74L21 16" />
      <path strokeLinecap="round" strokeLinejoin="round" d="M16 16h5v5" />
    </svg>
  );
}

function IconTileDownload() {
  return (
    <svg className="mj-tile__btn-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#ffffff" strokeWidth="2" aria-hidden>
      <path strokeLinecap="round" strokeLinejoin="round" d="M12 3v12m0 0l4-4m-4 4L8 11M5 21h14" />
    </svg>
  );
}

function IconTileCancel() {
  return (
    <svg className="mj-tile__btn-icon" width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#ffffff" strokeWidth="2" aria-hidden>
      <path strokeLinecap="round" strokeLinejoin="round" d="M18 6L6 18M6 6l12 12" />
    </svg>
  );
}

/** 任务结果预览（Nano / Midjourney 共用）：横向一排最多 4 张；多于 4 张底部分页 */
type MjLightboxInpaintFiles = { baseFile: File; maskPng: File };
type MjLightboxInpaintSubmitPayload = MjLightboxInpaintFiles & { prompt: string };

type MjJobImageLightboxState = {
  url: string;
  alt: string;
  allowInpaint?: boolean;
  /** 与「自定义缩放」类似：在灯箱内填提示词并直接提交任务，不切换侧栏「局部重绘」 */
  inlineSubmit?: boolean;
  defaultPrompt?: string;
};

function MjGalleryPreview({
  items,
  jobId,
  assetActions,
  emptyJobActions,
  thumbOnlyJobDelete,
  enableReferenceDrag,
  galleryPromptText,
  onGalleryUsePrompt,
  enableLightboxInpaintBrush,
  onLightboxInpaintApply,
  onLightboxInpaintSubmit,
  inpaintToolbarLaunch,
  onInpaintToolbarLightboxClose,
}: {
  items: MjGalleryCell[];
  jobId?: number;
  assetActions?: { onDeleted: () => void | Promise<void> };
  /** 无画廊条目（含 succeeded 但无 thumb/result URL）：占位区可悬停放大并「删除整条任务」；失败时可「重试」；排队/进行中可「取消」 */
  emptyJobActions?: {
    onDeleted: () => void | Promise<void>;
    onRetry?: () => void | Promise<void>;
    onCancel?: () => void | Promise<void>;
  };
  /** 仅有 thumb 回退、无 result asset id（如 mock / 旧数据）：整卡悬停显示删除整条任务 */
  thumbOnlyJobDelete?: { onDeleted: () => void | Promise<void> };
  /** 为 true 时带 assetId 的成图可拖到左侧参考图区 */
  enableReferenceDrag?: boolean;
  /** 有成图且传入回调时：悬停瓦片右下角「提示词 / 复制」。任务列表成图不传入（反推/精简仅用结果区按钮）。 */
  galleryPromptText?: string | null;
  onGalleryUsePrompt?: (text: string) => void;
  /** Midjourney 单图任务：灯箱内可开画笔涂抹蒙版，填入侧边栏局部重绘参考区 */
  enableLightboxInpaintBrush?: boolean;
  onLightboxInpaintApply?: (files: MjLightboxInpaintFiles) => void | Promise<void>;
  /** 任务卡「局部变化」：灯箱内填提示词后直接提交 inpaint，不走侧栏表单 */
  onLightboxInpaintSubmit?: (payload: MjLightboxInpaintSubmitPayload) => void | Promise<void>;
  /** 由父级在点击「局部变化」时传入，``launchKey`` 变化即打开灯箱并进入 ``inlineSubmit`` */
  inpaintToolbarLaunch?: { launchKey: number; url: string; alt: string; defaultPrompt: string } | null;
  onInpaintToolbarLightboxClose?: () => void;
}) {
  const [page, setPage] = useState(1);
  const [deletingAssetId, setDeletingAssetId] = useState<number | null>(null);
  const [deletingJob, setDeletingJob] = useState(false);
  const [retryingJob, setRetryingJob] = useState(false);
  const [cancellingJob, setCancellingJob] = useState(false);
  /** 我的任务：大图在页内灯箱打开，便于 Esc / 关闭退出（不再整页跳转到 /assets/.../file） */
  const [jobImageLightbox, setJobImageLightbox] = useState<MjJobImageLightboxState | null>(null);
  const [lbBrushOn, setLbBrushOn] = useState(false);
  const [lbMaskDirty, setLbMaskDirty] = useState(false);
  const [lbInpaintBusy, setLbInpaintBusy] = useState(false);
  const [lbInpaintPrompt, setLbInpaintPrompt] = useState("");
  /** 1–100：灯箱画笔粗细（映射为相对图像尺寸的半径比例） */
  const [lbBrushSizeSlider, setLbBrushSizeSlider] = useState(LB_BRUSH_SIZE_SLIDER_DEFAULT);
  /** 0–100：深浅（淡→浓：预览更透/更显；导出 PNG 单层叠加强度） */
  const [lbBrushDepthSlider, setLbBrushDepthSlider] = useState(LB_BRUSH_DEPTH_SLIDER_DEFAULT);
  const lbMaskCanvasRef = useRef<HTMLCanvasElement | null>(null);
  /** 与底图同尺寸的导出用蒙版（黑底白字），不叠在图上；屏上仅展示 ``lbMaskCanvasRef`` 半透明笔迹 */
  const lbMaskExportRef = useRef<HTMLCanvasElement | null>(null);
  const lbPaintDragRef = useRef<{ pid: number } | null>(null);
  const [lbView, setLbView] = useState({ scale: 1, tx: 0, ty: 0 });
  const lbStageRef = useRef<HTMLDivElement | null>(null);
  const lbViewRef = useRef(lbView);
  lbViewRef.current = lbView;
  const lbWheelAccumRef = useRef(0);
  const lbWheelRafRef = useRef<number | null>(null);
  const lbDragRef = useRef<{ pid: number; sx: number; sy: number; stx: number; sty: number } | null>(null);
  const galleryPromptTrimmed = (galleryPromptText ?? "").trim();
  const total = items.length;
  const totalPages = Math.max(1, Math.ceil(total / MJ_GALLERY_PAGE_SIZE));

  const closeJobImageLightbox = useCallback(() => {
    setJobImageLightbox(null);
    onInpaintToolbarLightboxClose?.();
  }, [onInpaintToolbarLightboxClose]);

  useEffect(() => {
    setPage(1);
  }, [items.length, items[0]?.thumb]);

  useEffect(() => {
    setPage((p) => Math.min(Math.max(1, p), totalPages));
  }, [totalPages]);

  useEffect(() => {
    if (!jobImageLightbox) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        closeJobImageLightbox();
      }
    };
    document.addEventListener("keydown", onKey, true);
    return () => document.removeEventListener("keydown", onKey, true);
  }, [jobImageLightbox, closeJobImageLightbox]);

  useEffect(() => {
    if (jobImageLightbox) setLbView({ scale: 1, tx: 0, ty: 0 });
  }, [jobImageLightbox?.url]);

  useEffect(() => {
    if (!jobImageLightbox) {
      setLbBrushOn(false);
      setLbMaskDirty(false);
      setLbInpaintBusy(false);
      setLbInpaintPrompt("");
      setLbBrushSizeSlider(LB_BRUSH_SIZE_SLIDER_DEFAULT);
      setLbBrushDepthSlider(LB_BRUSH_DEPTH_SLIDER_DEFAULT);
      lbPaintDragRef.current = null;
      return;
    }
    setLbMaskDirty(false);
    lbPaintDragRef.current = null;
    setLbBrushOn(Boolean(jobImageLightbox.inlineSubmit));
    if (jobImageLightbox.inlineSubmit) {
      setLbInpaintPrompt((jobImageLightbox.defaultPrompt ?? "").trim());
    } else {
      setLbInpaintPrompt("");
    }
  }, [jobImageLightbox?.url, jobImageLightbox?.inlineSubmit, jobImageLightbox == null]);

  useEffect(() => {
    if (!inpaintToolbarLaunch) return;
    const { url, alt, defaultPrompt } = inpaintToolbarLaunch;
    setJobImageLightbox({
      url,
      alt,
      allowInpaint: true,
      inlineSubmit: true,
      defaultPrompt,
    });
  }, [inpaintToolbarLaunch?.launchKey]);

  useEffect(() => {
    if (!jobImageLightbox) return;
    const stage = lbStageRef.current;
    if (!stage) return;
    const flushWheel = () => {
      lbWheelRafRef.current = null;
      const dy = lbWheelAccumRef.current;
      lbWheelAccumRef.current = 0;
      if (dy === 0) return;
      setLbView((prev) => {
        const factor = Math.exp(-dy * 0.00075);
        const nextScale = Math.min(LB_ZOOM_MAX, Math.max(LB_ZOOM_MIN, prev.scale * factor));
        if (nextScale <= LB_ZOOM_MIN) return { scale: 1, tx: 0, ty: 0 };
        return { ...prev, scale: nextScale };
      });
    };
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      e.stopPropagation();
      lbWheelAccumRef.current += e.deltaY;
      if (lbWheelRafRef.current == null) {
        lbWheelRafRef.current = requestAnimationFrame(flushWheel);
      }
    };
    stage.addEventListener("wheel", onWheel, { passive: false });
    return () => {
      stage.removeEventListener("wheel", onWheel);
      if (lbWheelRafRef.current != null) cancelAnimationFrame(lbWheelRafRef.current);
      lbWheelRafRef.current = null;
      lbWheelAccumRef.current = 0;
    };
  }, [jobImageLightbox]);

  const lbZoomBy = useCallback((factor: number) => {
    setLbView((prev) => {
      const nextScale = Math.min(LB_ZOOM_MAX, Math.max(LB_ZOOM_MIN, prev.scale * factor));
      if (nextScale <= LB_ZOOM_MIN) return { scale: 1, tx: 0, ty: 0 };
      return { ...prev, scale: nextScale };
    });
  }, []);

  const lbOnPointerDown = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    if (lbViewRef.current.scale <= LB_ZOOM_MIN) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    lbDragRef.current = {
      pid: e.pointerId,
      sx: e.clientX,
      sy: e.clientY,
      stx: lbViewRef.current.tx,
      sty: lbViewRef.current.ty,
    };
  }, []);

  const lbOnPointerMove = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    const d = lbDragRef.current;
    if (!d || d.pid !== e.pointerId) return;
    setLbView((v) => ({
      ...v,
      tx: d.stx + (e.clientX - d.sx),
      ty: d.sty + (e.clientY - d.sy),
    }));
  }, []);

  const lbOnPointerUp = useCallback((e: ReactPointerEvent<HTMLDivElement>) => {
    const d = lbDragRef.current;
    if (d && d.pid === e.pointerId) {
      lbDragRef.current = null;
      try {
        e.currentTarget.releasePointerCapture(e.pointerId);
      } catch {
        /* 已释放 */
      }
    }
  }, []);

  const paintMaskDot = useCallback(
    (clientX: number, clientY: number) => {
      const c = lbMaskCanvasRef.current;
      const ex = lbMaskExportRef.current;
      if (!c || !ex || c.width < 2 || c.height < 2 || ex.width !== c.width || ex.height !== c.height) return;
      const rect = c.getBoundingClientRect();
      if (rect.width < 1 || rect.height < 1) return;
      const x = ((clientX - rect.left) / rect.width) * c.width;
      const y = ((clientY - rect.top) / rect.height) * c.height;
      const rFrac = lbBrushSizeSliderToRadiusFrac(lbBrushSizeSlider);
      const r = Math.max(2, rFrac * Math.max(c.width, c.height));
      const depth = lbBrushDepthSliderToStrength(lbBrushDepthSlider);
      const previewAlpha = Math.min(0.78, Math.max(0.08, 0.1 + 0.62 * depth));
      const dctx = c.getContext("2d");
      if (dctx) {
        dctx.globalCompositeOperation = "source-over";
        dctx.fillStyle = `rgba(255, 255, 255, ${previewAlpha})`;
        dctx.beginPath();
        dctx.arc(x, y, r, 0, Math.PI * 2);
        dctx.fill();
      }
      const xctx = ex.getContext("2d");
      if (xctx) {
        xctx.save();
        xctx.globalCompositeOperation = "source-over";
        xctx.globalAlpha = depth;
        xctx.fillStyle = "#ffffff";
        xctx.beginPath();
        xctx.arc(x, y, r, 0, Math.PI * 2);
        xctx.fill();
        xctx.restore();
      }
      setLbMaskDirty(true);
    },
    [lbBrushSizeSlider, lbBrushDepthSlider],
  );

  const clearLbMask = useCallback(() => {
    const c = lbMaskCanvasRef.current;
    const ex = lbMaskExportRef.current;
    if (!c || c.width < 2) return;
    const dctx = c.getContext("2d");
    if (dctx) dctx.clearRect(0, 0, c.width, c.height);
    if (ex && ex.width === c.width && ex.height === c.height) {
      const xctx = ex.getContext("2d");
      if (xctx) {
        xctx.fillStyle = "#000000";
        xctx.fillRect(0, 0, ex.width, ex.height);
      }
    }
    setLbMaskDirty(false);
  }, []);

  const onLbMaskPointerDown = useCallback(
    (e: ReactPointerEvent<HTMLCanvasElement>) => {
      if (!lbBrushOn || e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      e.currentTarget.setPointerCapture(e.pointerId);
      lbPaintDragRef.current = { pid: e.pointerId };
      paintMaskDot(e.clientX, e.clientY);
    },
    [lbBrushOn, paintMaskDot],
  );

  const onLbMaskPointerMove = useCallback(
    (e: ReactPointerEvent<HTMLCanvasElement>) => {
      const d = lbPaintDragRef.current;
      if (!d || d.pid !== e.pointerId) return;
      e.preventDefault();
      e.stopPropagation();
      paintMaskDot(e.clientX, e.clientY);
    },
    [paintMaskDot],
  );

  const onLbMaskPointerUp = useCallback((e: ReactPointerEvent<HTMLCanvasElement>) => {
    const d = lbPaintDragRef.current;
    if (d && d.pid === e.pointerId) {
      lbPaintDragRef.current = null;
      try {
        e.currentTarget.releasePointerCapture(e.pointerId);
      } catch {
        /* noop */
      }
    }
  }, []);

  const applyLightboxInpaint = useCallback(async () => {
    if (!jobImageLightbox?.allowInpaint) return;
    const ex = lbMaskExportRef.current;
    if (!ex || ex.width < 2 || !lbMaskDirty) return;
    const inline = Boolean(jobImageLightbox.inlineSubmit && onLightboxInpaintSubmit);
    if (inline) {
      if (!lbInpaintPrompt.trim()) {
        window.alert("请填写局部重绘提示词");
        return;
      }
    } else if (!onLightboxInpaintApply) {
      return;
    }
    setLbInpaintBusy(true);
    try {
      const baseBlob = await fetchMediaBlob(jobImageLightbox.url);
      const maskBlob = await new Promise<Blob>((resolve, reject) => {
        ex.toBlob(
          (blob) => {
            if (!blob) reject(new Error("蒙版导出失败"));
            else resolve(blob);
          },
          "image/png",
          1,
        );
      });
      const baseFile = new File([baseBlob], "mj-inpaint-base.png", { type: baseBlob.type || "image/png" });
      const maskPng = new File([maskBlob], "mj-inpaint-mask.png", { type: "image/png" });
      if (inline && onLightboxInpaintSubmit) {
        await onLightboxInpaintSubmit({ baseFile, maskPng, prompt: lbInpaintPrompt.trim() });
      } else if (onLightboxInpaintApply) {
        await onLightboxInpaintApply({ baseFile, maskPng });
      }
      closeJobImageLightbox();
    } catch (err) {
      window.alert(err instanceof Error ? err.message : String(err));
    } finally {
      setLbInpaintBusy(false);
    }
  }, [
    jobImageLightbox,
    lbMaskDirty,
    lbInpaintPrompt,
    onLightboxInpaintApply,
    onLightboxInpaintSubmit,
    closeJobImageLightbox,
  ]);

  const onLbInpaintImgLoad = useCallback((e: React.SyntheticEvent<HTMLImageElement>) => {
    const img = e.currentTarget;
    const w = img.naturalWidth;
    const h = img.naturalHeight;
    if (w < 1 || h < 1) return;
    let ex = lbMaskExportRef.current;
    if (!ex) {
      ex = document.createElement("canvas");
      lbMaskExportRef.current = ex;
    }
    ex.width = w;
    ex.height = h;
    const xctx = ex.getContext("2d");
    if (xctx) {
      xctx.fillStyle = "#000000";
      xctx.fillRect(0, 0, w, h);
    }
    const c = lbMaskCanvasRef.current;
    if (!c) return;
    c.width = w;
    c.height = h;
    const dctx = c.getContext("2d");
    if (dctx) dctx.clearRect(0, 0, w, h);
    setLbMaskDirty(false);
  }, []);

  const safePage = Math.min(page, totalPages);
  const pageItems = items.slice((safePage - 1) * MJ_GALLERY_PAGE_SIZE, safePage * MJ_GALLERY_PAGE_SIZE);
  /** 当前任务下仅剩一张可删成图时，删图应同时移除整条任务，避免出现仅 thumb 占位、需再点一次删任务 */
  const storedResultTileCount = items.filter((c) => c.assetId != null).length;

  function tile(cell: MjGalleryCell, idx: number, alt: string, globalIndex: number) {
    const showDel = Boolean(assetActions && cell.assetId != null);
    const showDl = Boolean(cell.full?.trim());
    const showPromptBar = Boolean(galleryPromptTrimmed && onGalleryUsePrompt && cell.full?.trim());
    const hasOverlay = showDel || showDl || showPromptBar;
    const busy = deletingAssetId !== null || deletingJob;
    const canDragToRef = Boolean(enableReferenceDrag && jobId != null && cell.assetId != null);

    return (
      <div
        key={`${safePage}-${idx}`}
        className={`mj-tile${hasOverlay ? " mj-tile--actions" : ""}`}
        style={MJ_TILE_CELL_STYLE}
      >
        {cell.full?.trim() ? (
          <button
            type="button"
            className="mj-tile-link"
            draggable={false}
            title="查看大图（Esc 关闭）"
            onClick={(e) => {
              e.preventDefault();
              e.stopPropagation();
              const u = withAssetAuth(resolveMediaUrl(cell.full!.trim()));
              if (u)
                setJobImageLightbox({
                  url: u,
                  alt,
                  allowInpaint: Boolean(
                    enableLightboxInpaintBrush && (onLightboxInpaintApply || onLightboxInpaintSubmit),
                  ),
                });
            }}
          >
            <img
              src={cell.thumb}
              alt={alt}
              loading={globalIndex < 4 ? "eager" : "lazy"}
              decoding="async"
              className={`mj-tile-img${canDragToRef ? " mj-tile-img--draggable-ref" : ""}`}
              draggable={canDragToRef}
              onDragStart={(e) => {
                if (!canDragToRef) return;
                e.stopPropagation();
                const payload = { kind: "job_asset", jobId, assetId: cell.assetId };
                e.dataTransfer.setData(GENIMG_REF_DRAG_MIME, JSON.stringify(payload));
                e.dataTransfer.setData("text/plain", "genimg-ref");
                e.dataTransfer.effectAllowed = "copy";
              }}
              onError={(e) => {
                const el = e.currentTarget;
                const full = cell.full;
                if (full && el.src.split("?")[0] !== full.split("?")[0] && !el.dataset.fallback) {
                  el.dataset.fallback = "1";
                  el.src = withAssetAuth(resolveMediaUrl(full)) ?? full;
                }
              }}
            />
          </button>
        ) : (
          <div className="mj-tile-link">
            <img
              src={cell.thumb}
              alt={alt}
              loading={globalIndex < 4 ? "eager" : "lazy"}
              decoding="async"
              className={`mj-tile-img${canDragToRef ? " mj-tile-img--draggable-ref" : ""}`}
              draggable={canDragToRef}
              onDragStart={(e) => {
                if (!canDragToRef) return;
                e.stopPropagation();
                const payload = { kind: "job_asset", jobId, assetId: cell.assetId };
                e.dataTransfer.setData(GENIMG_REF_DRAG_MIME, JSON.stringify(payload));
                e.dataTransfer.setData("text/plain", "genimg-ref");
                e.dataTransfer.effectAllowed = "copy";
              }}
              onError={(e) => {
                const el = e.currentTarget;
                const full = cell.full;
                if (full && el.src.split("?")[0] !== full.split("?")[0] && !el.dataset.fallback) {
                  el.dataset.fallback = "1";
                  el.src = withAssetAuth(resolveMediaUrl(full)) ?? full;
                }
              }}
            />
          </div>
        )}
        {hasOverlay ? (
          <div className="mj-tile__actions">
            {showDel ? (
              <button
                type="button"
                className="mj-tile__btn mj-tile__btn--del"
                disabled={busy}
                aria-label="从存储中删除该成图"
                onClick={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  const aid = cell.assetId;
                  if (aid == null) return;
                  const removeWholeJob = jobId != null && storedResultTileCount === 1;
                  void (async () => {
                    if (
                      !window.confirm(
                        removeWholeJob
                          ? "确定删除该成图并移除这条任务吗？此操作不可恢复。"
                          : "确定从存储中删除这张成图吗？此操作不可恢复。",
                      )
                    )
                      return;
                    setDeletingAssetId(aid);
                    if (removeWholeJob) setDeletingJob(true);
                    try {
                      if (removeWholeJob) {
                        await deleteJob(jobId);
                      } else {
                        await deleteStoredAsset(aid);
                      }
                      await assetActions?.onDeleted();
                    } catch (err) {
                      window.alert(err instanceof Error ? err.message : String(err));
                    } finally {
                      setDeletingAssetId(null);
                      if (removeWholeJob) setDeletingJob(false);
                    }
                  })();
                }}
              >
                <IconTileTrash />
              </button>
            ) : null}
            {showDl ? (
              <button
                type="button"
                className="mj-tile__btn mj-tile__btn--dl"
                disabled={busy}
                aria-label="下载该图"
                onClick={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  void (async () => {
                    const raw = (cell.full ?? "").trim();
                    const u = withAssetAuth(resolveMediaUrl(raw));
                    if (!u) return;
                    try {
                      const blob = await fetchMediaBlob(u);
                      const obj = URL.createObjectURL(blob);
                      const a = document.createElement("a");
                      a.href = obj;
                      const ext = storageDownloadExt(cell.mime);
                      const aid = cell.assetId ?? "img";
                      a.download = `job-${jobId ?? "x"}-asset-${aid}.${ext}`;
                      document.body.appendChild(a);
                      a.click();
                      a.remove();
                      URL.revokeObjectURL(obj);
                    } catch (err) {
                      window.alert(err instanceof Error ? err.message : String(err));
                    }
                  })();
                }}
              >
                <IconTileDownload />
              </button>
            ) : null}
            {showPromptBar ? (
              <div className="mj-tile__prompt-bar">
                <button
                  type="button"
                  className="mj-task-prompt-copy-item mj-tile__prompt-bar-btn"
                  onClick={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    onGalleryUsePrompt?.(galleryPromptTrimmed);
                  }}
                >
                  <IconUsePrompt />
                  提示词
                </button>
                <button
                  type="button"
                  className="mj-task-prompt-copy-item mj-tile__prompt-bar-btn"
                  onClick={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                    void navigator.clipboard.writeText(galleryPromptTrimmed);
                  }}
                >
                  <IconCopy />
                  复制
                </button>
              </div>
            ) : null}
          </div>
        ) : null}
      </div>
    );
  }

  if (total === 0) {
    const showJobDelete = Boolean(emptyJobActions && jobId != null);
    const showRetry = Boolean(emptyJobActions?.onRetry);
    const showCancel = Boolean(emptyJobActions?.onCancel);
    const jobActionsBusy = deletingJob || retryingJob || cancellingJob;
    return (
      <div className="mj-preview-card mj-preview-card--empty">
        <div className="mj-preview-viewport mj-preview-viewport--single">
          <div className={`mj-tile mj-tile--placeholder${showJobDelete ? " mj-tile--actions" : ""}`}>
            {showJobDelete ? (
              <>
                <div className="mj-tile-link mj-tile-link--placeholder-cover">
                  <div className="mj-gallery-placeholder" />
                </div>
                <div className="mj-tile__actions">
                  <button
                    type="button"
                    className="mj-tile__btn mj-tile__btn--del"
                    disabled={jobActionsBusy}
                    aria-label="删除该任务记录"
                    onClick={(e) => {
                      e.preventDefault();
                      e.stopPropagation();
                      void (async () => {
                        if (
                        !window.confirm(
                          "确定删除这条任务吗？排队或进行中的任务将不再执行；若已有成图将一并从存储中移除。",
                        )
                      )
                        return;
                        setDeletingJob(true);
                        try {
                          await deleteJob(jobId!);
                          await emptyJobActions?.onDeleted();
                        } catch (err) {
                          window.alert(err instanceof Error ? err.message : String(err));
                        } finally {
                          setDeletingJob(false);
                        }
                      })();
                    }}
                  >
                    <IconTileTrash />
                  </button>
                  {showCancel ? (
                    <button
                      type="button"
                      className="mj-tile__btn mj-tile__btn--cancel"
                      disabled={jobActionsBusy}
                      aria-label="取消生成"
                      title="取消该任务（已进入上游的请求可能仍会完成）"
                      onClick={(e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        void (async () => {
                          if (!window.confirm("确定取消该生成任务吗？")) return;
                          setCancellingJob(true);
                          try {
                            await emptyJobActions?.onCancel?.();
                          } catch (err) {
                            window.alert(err instanceof Error ? err.message : String(err));
                          } finally {
                            setCancellingJob(false);
                          }
                        })();
                      }}
                    >
                      <IconTileCancel />
                    </button>
                  ) : showRetry ? (
                    <button
                      type="button"
                      className="mj-tile__btn mj-tile__btn--retry"
                      disabled={jobActionsBusy}
                      aria-label="重试该任务"
                      title="复制参数重新入队"
                      onClick={(e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        void (async () => {
                          setRetryingJob(true);
                          try {
                            await emptyJobActions?.onRetry?.();
                          } catch (err) {
                            window.alert(err instanceof Error ? err.message : String(err));
                          } finally {
                            setRetryingJob(false);
                          }
                        })();
                      }}
                    >
                      <IconTileRetry />
                    </button>
                  ) : null}
                </div>
              </>
            ) : (
              <div className="mj-gallery-placeholder" />
            )}
          </div>
        </div>
      </div>
    );
  }

  const baseOffset = (safePage - 1) * MJ_GALLERY_PAGE_SIZE;
  const rowCount = Math.max(1, pageItems.length);
  const rowAspect = mjGalleryViewportAspectRatio(rowCount);
  const showFloatingJobDelete =
    Boolean(thumbOnlyJobDelete && jobId != null) &&
    items.length > 0 &&
    items.every((c) => c.assetId == null);

  return (
    <div
      className={`mj-preview-card${totalPages > 1 ? " mj-preview-card--with-pager" : ""}${
        showFloatingJobDelete ? " mj-preview-card--thumb-only-job-del" : ""
      }`}
    >
      {showFloatingJobDelete ? (
        <div className="mj-preview-card__job-del-overlay">
          <div className="mj-preview-card__job-del-panel">
            <div className="mj-preview-card__job-del-panel__dim" aria-hidden />
            <button
              type="button"
              className="mj-preview-card__job-del-btn"
              disabled={deletingJob}
              aria-label="删除该任务记录"
              onClick={(e) => {
                e.preventDefault();
                e.stopPropagation();
                void (async () => {
                  if (
                    !window.confirm(
                      "确定删除这条任务吗？排队或进行中的任务将不再执行；若已有成图将一并从存储中移除。",
                    )
                  )
                    return;
                  setDeletingJob(true);
                  try {
                    await deleteJob(jobId!);
                    await thumbOnlyJobDelete?.onDeleted();
                  } catch (err) {
                    window.alert(err instanceof Error ? err.message : String(err));
                  } finally {
                    setDeletingJob(false);
                  }
                })();
              }}
            >
              <IconTileTrash />
            </button>
          </div>
        </div>
      ) : null}
      <div
        className="mj-preview-viewport mj-preview-viewport--row"
        style={{ ...MJ_ROW_VIEWPORT_BASE, aspectRatio: rowAspect }}
      >
        <div className="mj-preview-row-strip" style={mjRowStripGridStyle(pageItems.length)}>
          {pageItems.map((cell, idx) =>
            tile(cell, idx, `生成图 ${baseOffset + idx + 1}`, baseOffset + idx),
          )}
        </div>
      </div>
      <MjGalleryPagination
        page={safePage}
        totalPages={totalPages}
        totalItems={total}
        onPageChange={setPage}
      />
      {jobImageLightbox
        ? createPortal(
            <div className="mj-job-image-lightbox" role="dialog" aria-modal="true" aria-label="查看大图">
              <button
                type="button"
                className="mj-job-image-lightbox__backdrop-hit"
                aria-label="关闭预览"
                onClick={closeJobImageLightbox}
              />
              <div className="mj-job-image-lightbox__chrome">
                {jobImageLightbox.inlineSubmit && onLightboxInpaintSubmit ? (
                  <div className="mj-job-image-lightbox__prompt-panel" onMouseDown={(e) => e.stopPropagation()}>
                    <label htmlFor="mj-lb-inpaint-prompt" className="mj-job-image-lightbox__prompt-label">
                      提示词
                    </label>
                    <textarea
                      id="mj-lb-inpaint-prompt"
                      className="mj-job-image-lightbox__prompt-input"
                      rows={2}
                      value={lbInpaintPrompt}
                      onChange={(e) => setLbInpaintPrompt(e.target.value)}
                      placeholder="描述要在涂抹区域生成的内容…"
                    />
                  </div>
                ) : null}
                <div className="mj-job-image-lightbox__toolbar" onMouseDown={(e) => e.stopPropagation()}>
                  <div className="mj-job-image-lightbox__toolbar-start">
                    {jobImageLightbox.allowInpaint &&
                    (onLightboxInpaintApply || (jobImageLightbox.inlineSubmit && onLightboxInpaintSubmit)) ? (
                      <>
                        <button
                          type="button"
                          className={`mj-job-image-lightbox__text-btn${lbBrushOn ? " mj-job-image-lightbox__text-btn--on" : ""}`}
                          aria-pressed={lbBrushOn}
                          title="开启后在图上涂抹白色蒙版区域"
                          onClick={() => setLbBrushOn((v) => !v)}
                        >
                          画笔
                        </button>
                        <button
                          type="button"
                          className="mj-job-image-lightbox__text-btn"
                          disabled={!lbMaskDirty}
                          onClick={clearLbMask}
                        >
                          清除蒙版
                        </button>
                        {jobImageLightbox.inlineSubmit && onLightboxInpaintSubmit ? (
                          <button
                            type="button"
                            className="mj-job-image-lightbox__text-btn mj-job-image-lightbox__text-btn--primary"
                            disabled={
                              !lbMaskDirty ||
                              lbInpaintBusy ||
                              !lbInpaintPrompt.trim()
                            }
                            onClick={() => void applyLightboxInpaint()}
                          >
                            提交局部重绘
                          </button>
                        ) : onLightboxInpaintApply ? (
                          <button
                            type="button"
                            className="mj-job-image-lightbox__text-btn"
                            disabled={!lbMaskDirty || lbInpaintBusy}
                            onClick={() => void applyLightboxInpaint()}
                          >
                            填入参考
                          </button>
                        ) : null}
                        <div className="mj-job-image-lightbox__brush-sliders" aria-label="画笔粗细与深浅">
                          <label className="mj-job-image-lightbox__brush-slider">
                            <span className="mj-job-image-lightbox__brush-slider-label">粗细</span>
                            <input
                              type="range"
                              min={1}
                              max={100}
                              step={1}
                              value={lbBrushSizeSlider}
                              onChange={(e) => setLbBrushSizeSlider(parseInt(e.target.value, 10) || 1)}
                              aria-valuemin={1}
                              aria-valuemax={100}
                              aria-valuenow={lbBrushSizeSlider}
                            />
                          </label>
                          <label className="mj-job-image-lightbox__brush-slider">
                            <span className="mj-job-image-lightbox__brush-slider-label">深浅</span>
                            <input
                              type="range"
                              min={0}
                              max={100}
                              step={1}
                              value={lbBrushDepthSlider}
                              onChange={(e) => setLbBrushDepthSlider(parseInt(e.target.value, 10) || 0)}
                              aria-valuemin={0}
                              aria-valuemax={100}
                              aria-valuenow={lbBrushDepthSlider}
                            />
                          </label>
                        </div>
                      </>
                    ) : null}
                  </div>
                  <div className="mj-job-image-lightbox__toolbar-end">
                    <div className="mj-job-image-lightbox__zoom-btns">
                      <button type="button" className="mj-job-image-lightbox__icon-btn" aria-label="缩小" onClick={() => lbZoomBy(1 / 1.25)}>
                        −
                      </button>
                      <span className="mj-job-image-lightbox__zoom-pct" aria-live="polite">
                        {Math.round(lbView.scale * 100)}%
                      </span>
                      <button type="button" className="mj-job-image-lightbox__icon-btn" aria-label="放大" onClick={() => lbZoomBy(1.25)}>
                        +
                      </button>
                      <button type="button" className="mj-job-image-lightbox__text-btn" onClick={() => setLbView({ scale: 1, tx: 0, ty: 0 })}>
                        复位
                      </button>
                    </div>
                    <button
                      type="button"
                      className="mj-job-image-lightbox__close"
                      title="关闭（Esc）"
                      onClick={closeJobImageLightbox}
                    >
                      关闭
                    </button>
                  </div>
                </div>
                <div
                  ref={lbStageRef}
                  className={`mj-job-image-lightbox__stage${
                    lbView.scale > LB_ZOOM_MIN && !lbBrushOn ? " mj-job-image-lightbox__stage--pannable" : ""
                  }${lbBrushOn ? " mj-job-image-lightbox__stage--brush" : ""}`}
                  onPointerDown={lbBrushOn ? undefined : lbOnPointerDown}
                  onPointerMove={lbBrushOn ? undefined : lbOnPointerMove}
                  onPointerUp={lbBrushOn ? undefined : lbOnPointerUp}
                  onPointerCancel={lbBrushOn ? undefined : lbOnPointerUp}
                >
                  <div
                    className="mj-job-image-lightbox__transform"
                    style={{
                      transform: `translate3d(${lbView.tx}px, ${lbView.ty}px, 0) scale(${lbView.scale})`,
                    }}
                  >
                    {jobImageLightbox.allowInpaint ? (
                      <div className="mj-job-image-lightbox__img-stack">
                        <img
                          className="mj-job-image-lightbox__img"
                          src={jobImageLightbox.url}
                          alt={jobImageLightbox.alt}
                          draggable={false}
                          decoding="async"
                          onLoad={onLbInpaintImgLoad}
                          onDoubleClick={(e) => {
                            e.preventDefault();
                            e.stopPropagation();
                            setLbView({ scale: 1, tx: 0, ty: 0 });
                          }}
                        />
                        <canvas
                          ref={lbMaskCanvasRef}
                          className={`mj-job-image-lightbox__mask-canvas${lbBrushOn ? " mj-job-image-lightbox__mask-canvas--active" : ""}`}
                          aria-hidden
                          onPointerDown={onLbMaskPointerDown}
                          onPointerMove={onLbMaskPointerMove}
                          onPointerUp={onLbMaskPointerUp}
                          onPointerCancel={onLbMaskPointerUp}
                        />
                      </div>
                    ) : (
                      <img
                        className="mj-job-image-lightbox__img"
                        src={jobImageLightbox.url}
                        alt={jobImageLightbox.alt}
                        draggable={false}
                        decoding="async"
                        onDoubleClick={(e) => {
                          e.preventDefault();
                          e.stopPropagation();
                          setLbView({ scale: 1, tx: 0, ty: 0 });
                        }}
                      />
                    )}
                  </div>
                </div>
                <p className="mj-job-image-lightbox__hint">
                  {jobImageLightbox.allowInpaint
                    ? jobImageLightbox.inlineSubmit
                      ? "在上方填写提示词；工具栏可调画笔粗细与深浅；滚轮缩放 · 拖拽平移 · 画笔涂抹 · 白区为局部重绘范围 · 「提交局部重绘」直接入队"
                      : "工具栏可调画笔粗细与深浅；滚轮缩放 · 拖拽平移 · 双击图片复位 · 画笔开启时以涂抹代替拖拽 · 白区为局部重绘范围"
                    : "滚轮缩放 · 拖拽平移 · 双击图片复位"}
                </p>
              </div>
            </div>,
            document.body,
          )
        : null}
    </div>
  );
}

/** 单张结果图尺寸：优先任务级实际像素，否则取首张 result 资源的宽高 */
function jobImageDimensionsLabel(j: Job): string | null {
  if (j.actual_width != null && j.actual_height != null) {
    return `${j.actual_width}×${j.actual_height}`;
  }
  const results = j.assets.filter((a) => a.kind === "result").sort((a, b) => a.id - b.id);
  for (const a of results) {
    if (a.width != null && a.height != null) return `${a.width}×${a.height}`;
  }
  return null;
}

/** 任务卡「尺寸」粒：有成图时显示实像素；未完成时不展示具体尺寸（GPT-Image-2 与 Lite/Max 一致，不用目标 size 占位） */
function jobTaskSizePillLabel(j: Job): string | null {
  const act = jobImageDimensionsLabel(j);
  if (act) return act;
  if ((j.provider === "gpt_image_2" || j.provider === "gpt_image_2_max") && j.status !== "succeeded") {
    return null;
  }
  return gptImage2PlannedSizeLabel(j);
}

function IconUsePrompt() {
  return (
    <svg className="mj-task-prompt-icon" xmlns="http://www.w3.org/2000/svg" width="12" height="13" fill="none" aria-hidden>
      <path
        fill="currentColor"
        d="M9.5 1.5A1.5 1.5 0 0 1 11 3v7a1.5 1.5 0 0 1-1.423 1.498L9.5 11.5h-7l-.077-.002a1.5 1.5 0 0 1-1.421-1.42L1 10V3a1.5 1.5 0 0 1 1.5-1.5zm-7 .9a.6.6 0 0 0-.6.6v7a.6.6 0 0 0 .6.6h7c.331 0 .6-.269.6-.6V3a.6.6 0 0 0-.6-.6zm5.95 3.1h-.9v-.3h-1.1v2.85H7v.9H5v-.9h.55V5.2h-1.1v.3h-.9V4.3h4.9z"
      />
    </svg>
  );
}

function IconCopy() {
  return (
    <svg className="mj-task-prompt-icon" xmlns="http://www.w3.org/2000/svg" width="12" height="13" fill="none" aria-hidden>
      <path
        fill="currentColor"
        d="M6.577 4.502A1.5 1.5 0 0 1 8 6v4l-.002.077a1.5 1.5 0 0 1-1.42 1.421L6.5 11.5h-4a1.5 1.5 0 0 1-1.498-1.423L1 10V6a1.5 1.5 0 0 1 1.5-1.5h4zM2.5 5.4a.6.6 0 0 0-.6.6v4a.6.6 0 0 0 .6.6h4c.331 0 .6-.269.6-.6V6a.6.6 0 0 0-.6-.6zm7-3.9A1.5 1.5 0 0 1 11 3v5a1.5 1.5 0 0 1-1.5 1.5h-1v-.9h1c.331 0 .6-.269.6-.6V3a.6.6 0 0 0-.6-.6h-5a.6.6 0 0 0-.6.6v1H3V3a1.5 1.5 0 0 1 1.5-1.5z"
      />
    </svg>
  );
}

/** Midjourney 宫格角（1=左上 … 4=右下） */
const MJ_GRID_CORNER: Record<number, string> = {
  1: "左上",
  2: "右上",
  3: "左下",
  4: "右下",
};

/** 任务卡展示用：优先已提交/优化后的提示词（与 Worker 写入的 ``prompt_submitted`` 对齐） */
function mjJobCardPromptText(j: Job): string {
  const sub = (j.prompt_submitted ?? "").trim();
  if (sub) return sub;
  return (j.prompt_original ?? "").trim();
}

/** ``mj_change`` + ``mj_change_custom_id``：二阶 2K/4K 仍走单图快捷条，勿与扩图等「新宫格」混用 U/V 条 */
function mjJobIsMjChangeSecondScaleUpscale(j: Job): boolean {
  const raw = `${j.prompt_original ?? ""}\n${j.prompt_submitted ?? ""}`;
  return raw.includes("将图片放大到2K") || raw.includes("将图片放大到4K");
}

/** 仅 Midjourney 已成功成图、且持有上游 ``taskId`` 的任务显示 Change 工具条（文生图 / 垫图 / 混图 / 相似新宫格等） */
function jobSupportsMjChangeBar(j: Job): boolean {
  if (j.provider !== "midjourney") return false;
  if (j.job_type === "reverse_image" || j.job_type === "shorten") return false;
  if (j.job_type === "mj_change") {
    const n = j.assets.filter((a) => a.kind === "result").length;
    if (n < 1) return false;
    if (n >= 2) {
      /* 四张分开展示的常见宫格 */
    } else {
      const p = j.payload ?? {};
      if ((p.mj_change_custom_id as string | undefined)?.trim()) {
        if (mjJobIsMjChangeSecondScaleUpscale(j)) return false;
        /* 显式 ``customId`` 的 action：成图后仍应能 U/V/🔄；扩图已改走 ``/mj/submit/modal`` */
      } else {
        const act = (p.mj_change_action as string | undefined)?.trim().toUpperCase();
        if (act === "UPSCALE") return false;
        /* n===1：合成单图但为 V1～V4 相似 / 🔄 重Roll 等新宫格，仍应显示 U/V/🔄 */
      }
    }
  }
  if (j.status !== "succeeded") return false;
  if (!(j.external_job_id ?? "").trim()) return false;
  return j.assets.some((a) => a.kind === "result" || a.kind === "thumb");
}

/** U1～U4 等完成后：仅**单张**成图的 ``mj_change`` 上拉二阶 2K/4K（多图新宫格不显示） */
function jobSupportsMjSecondScale(j: Job): boolean {
  if (j.provider !== "midjourney") return false;
  if (j.job_type !== "mj_change") return false;
  if (j.status !== "succeeded") return false;
  if (!(j.external_job_id ?? "").trim()) return false;
  const n = j.assets.filter((a) => a.kind === "result").length;
  if (n !== 1) return false;
  if (jobSupportsMjChangeBar(j)) return false;
  return j.assets.some((a) => a.kind === "result" || a.kind === "thumb");
}

/** Midjourney 单张成图（U 放大 / 二阶单图等）：任务卡 meta 右侧「轻微/强烈变化、局部变化、扩图」+ 内嵌二阶条（需 ``external_job_id``） */
function jobSupportsMjSingleImageModalActions(j: Job): boolean {
  if (j.provider !== "midjourney" || j.job_type !== "mj_change") return false;
  if (j.status !== "succeeded") return false;
  if (!(j.external_job_id ?? "").trim()) return false;
  const n = j.assets.filter((a) => a.kind === "result").length;
  if (n !== 1) return false;
  if (jobSupportsMjChangeBar(j)) return false;
  return j.assets.some((a) => a.kind === "result" || a.kind === "thumb");
}

/** Midjourney ``/mj/submit/change``：U1～U4 放大、V1～V4 相似、重新生成（左上=1 … 右下=4） */
function MjMjChangeToolbar({
  disabled,
  onUpscale,
  onVariation,
  onReroll,
}: {
  disabled: boolean;
  onUpscale: (index: number) => void;
  onVariation: (index: number) => void;
  onReroll: () => void;
}) {
  return (
    <div className="mj-mj-change-toolbar" role="toolbar" aria-label="Midjourney 宫格后续操作">
      <span className="mj-mj-change-toolbar__group" aria-label="放大">
        {[1, 2, 3, 4].map((i) => (
          <button
            key={`mj-up-${i}`}
            type="button"
            className="mj-mj-change-toolbar__btn"
            disabled={disabled}
            title={`${MJ_GRID_CORNER[i] ?? ""}-放大`}
            onClick={() => onUpscale(i)}
          >
            U{i}放大
          </button>
        ))}
      </span>
      <span className="mj-mj-change-toolbar__group" aria-label="相似图">
        {[1, 2, 3, 4].map((i) => (
          <button
            key={`mj-var-${i}`}
            type="button"
            className="mj-mj-change-toolbar__btn"
            disabled={disabled}
            title={`${MJ_GRID_CORNER[i] ?? ""}-相似`}
            onClick={() => onVariation(i)}
          >
            V{i}相似
          </button>
        ))}
      </span>
      <button
        type="button"
        className="mj-mj-change-toolbar__btn mj-mj-change-toolbar__btn--reroll"
        disabled={disabled}
        title="重新生成整套 4 宫格"
        onClick={onReroll}
      >
        重新生成
      </button>
    </div>
  );
}

/** 已做过二阶放大（先 2K、先 4K、或旧括号文案）后：二阶条不再展示 2K 档，避免「Vary (Subtle)」等仍标成 2K 的误展示 */
function jobIsAfterMjSecondScale2k(j: Job): boolean {
  const t = `${j.prompt_original ?? ""}\n${j.prompt_submitted ?? ""}`.toLowerCase();
  return (
    t.includes("将图片放大到2k") ||
    t.includes("将图片放大到4k") ||
    t.includes("mj 二阶 2k") ||
    t.includes("mj 二阶 4k") ||
    (t.includes("将图片放大（") && t.includes("upscale"))
  );
}

/** 已做过「将图片放大到4k」二阶的任务：不再展示二阶放大条 */
function jobIsAfterMjSecondScale4k(j: Job): boolean {
  const t = `${j.prompt_original ?? ""}\n${j.prompt_submitted ?? ""}`.toLowerCase();
  return t.includes("将图片放大到4k") || t.includes("mj 二阶 4k");
}

function mjSecondScaleEnqueuePrompt(o: MjFollowupScaleOption): string {
  return o.tier === "2k" ? "将图片放大到2K" : "将图片放大到4K";
}

/** 单张 ``mj_change`` 成功后：仅展示二阶 **2K** 档（不展示 4K / Creative 等第二枚） */
function MjMjSecondScaleToolbar({
  job,
  disabled,
  onPick,
  embedded = false,
}: {
  job: Job;
  disabled: boolean;
  onPick: (opt: MjFollowupScaleOption) => void;
  /** true：嵌在任务卡 meta 尾栏，不占单独一行 */
  embedded?: boolean;
}) {
  const [opts, setOpts] = useState<MjFollowupScaleOption[] | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const r = await fetchMjFollowupScaleOptions(job.id);
        if (cancelled) return;
        let list = r.options.filter((o) => o.tier !== "4k");
        if (jobIsAfterMjSecondScale4k(job)) {
          list = [];
        } else if (jobIsAfterMjSecondScale2k(job)) {
          list = list.filter((o) => o.tier !== "2k");
        }
        setOpts(list);
      } catch {
        if (!cancelled) setOpts([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [job.id, job.prompt_original, job.prompt_submitted]);
  if (opts === null) return null;
  if (opts.length === 0) return null;
  const inner = (
    <div className={`mj-mj-second-scale-toolbar${embedded ? " mj-mj-second-scale-toolbar--embedded" : ""}`} role="toolbar" aria-label="二阶放大">
      <div className="mj-mj-second-scale-toolbar__btns">
        {opts.map((o) => (
          <button
            key={o.custom_id}
            type="button"
            className="mj-mj-change-toolbar__btn mj-mj-second-scale-toolbar__btn"
            disabled={disabled}
            title={o.label}
            onClick={() => onPick(o)}
          >
            放大
          </button>
        ))}
      </div>
    </div>
  );
  if (embedded) return inner;
  return <div className="mj-task-prompt-meta-row mj-task-prompt-meta-row--second-scale">{inner}</div>;
}

/** 单图后续：缩小 2× / 1.5×（Zoom Out）与自定义缩放（Custom Zoom → modal） */
function MjZoomQuickSlots({
  job,
  disabled,
  setMjChangeBusyId,
  setError,
  refreshJobs,
}: {
  job: Job;
  disabled: boolean;
  setMjChangeBusyId: (id: number | null) => void;
  setError: (msg: string | null) => void;
  refreshJobs: () => Promise<void>;
}) {
  const [opts, setOpts] = useState<MjZoomQuickOptions | null>(null);
  const [modalOpen, setModalOpen] = useState(false);
  const [modalCustomId, setModalCustomId] = useState("");
  const [zoomVal, setZoomVal] = useState(1.5);
  const zoomStep = 0.05;

  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const o = await fetchMjZoomQuickOptions(job.id);
        if (!cancelled) setOpts(o);
      } catch {
        if (!cancelled) setOpts({ zoom_out_2x: null, zoom_out_1_5x: null, custom_zoom: null });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [job.id]);

  const enqueueSlot = useCallback(
    async (customId: string, promptText: string) => {
      setMjChangeBusyId(job.id);
      setError(null);
      try {
        const tid = (job.external_job_id ?? "").trim();
        if (!tid) {
          setError("该任务缺少外部任务 ID");
          return;
        }
        await createJob({
          provider: "midjourney",
          job_type: "mj_change",
          prompt: promptText,
          aspect_ratio: job.aspect_ratio ?? "1:1",
          resolution: null,
          optimize_prompt: false,
          upload_keys: [],
          mj_change_task_id: tid,
          mj_change_custom_id: customId.trim(),
        });
        await refreshJobs();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setMjChangeBusyId(null);
      }
    },
    [job, refreshJobs, setError, setMjChangeBusyId],
  );

  const confirmCustomZoom = useCallback(async () => {
    const cid = modalCustomId.trim();
    if (!cid) return;
    const snapped = Math.round(zoomVal / zoomStep) * zoomStep;
    const v = Math.min(2, Math.max(1, Math.round(snapped * 100) / 100));
    setModalOpen(false);
    setMjChangeBusyId(job.id);
    setError(null);
    try {
      const tid = (job.external_job_id ?? "").trim();
      if (!tid) {
        setError("该任务缺少外部任务 ID");
        return;
      }
      await createJob({
        provider: "midjourney",
        job_type: "mj_change",
        prompt: `自定义缩放 ${v}`,
        aspect_ratio: job.aspect_ratio ?? "1:1",
        resolution: null,
        optimize_prompt: false,
        upload_keys: [],
        mj_change_task_id: tid,
        mj_change_custom_id: cid,
        mj_custom_zoom_value: v,
      });
      await refreshJobs();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setMjChangeBusyId(null);
    }
  }, [job, modalCustomId, refreshJobs, setError, setMjChangeBusyId, zoomVal, zoomStep]);

  if (opts === null) return null;
  const z2 = opts.zoom_out_2x;
  const z15 = opts.zoom_out_1_5x;
  const cz = opts.custom_zoom;
  if (!z2 && !z15 && !cz) return null;

  const bump = (delta: number) =>
    setZoomVal((x) => {
      const snapped = Math.round((x + delta) / zoomStep) * zoomStep;
      const clamped = Math.min(2, Math.max(1, snapped));
      return Math.round(clamped * 100) / 100;
    });

  const modal =
    modalOpen && cz
      ? createPortal(
          <div
            className="mj-custom-zoom-overlay"
            role="presentation"
            onClick={(e) => {
              if (e.target === e.currentTarget) setModalOpen(false);
            }}
          >
            <div className="mj-custom-zoom-dialog" role="dialog" aria-modal="true" aria-labelledby="mj-cz-title">
              <div className="mj-custom-zoom-dialog__head">
                <div className="mj-custom-zoom-dialog__icon" aria-hidden>
                  <svg width="22" height="22" viewBox="0 0 24 24" fill="none">
                    <circle cx="11" cy="11" r="7" stroke="currentColor" strokeWidth="1.6" />
                    <path d="M16 16l4 4" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" />
                    <path d="M11 8v6M8 11h6" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" />
                  </svg>
                </div>
                <div>
                  <h2 id="mj-cz-title" className="mj-custom-zoom-dialog__title">
                    自定义缩放
                  </h2>
                  <p className="mj-custom-zoom-dialog__subtitle">请设置缩放值，范围在1.0到2.0之间</p>
                </div>
              </div>
              <div className="mj-custom-zoom-dialog__row">
                <span className="mj-custom-zoom-dialog__label">缩放值</span>
                <span className="mj-custom-zoom-dialog__value-readout">
                  {String(Math.round(zoomVal * 100) / 100)}
                </span>
              </div>
              <div className="mj-custom-zoom-dialog__slider-wrap">
                <button
                  type="button"
                  className="mj-custom-zoom-step"
                  aria-label="减小"
                  onClick={() => bump(-zoomStep)}
                  disabled={zoomVal <= 1 + 1e-6}
                >
                  −
                </button>
                <input
                  type="range"
                  className="mj-custom-zoom-range"
                  min={1}
                  max={2}
                  step={zoomStep}
                  value={zoomVal}
                  onChange={(e) => {
                    const raw = parseFloat(e.target.value);
                    if (Number.isNaN(raw)) return;
                    const snapped = Math.round(raw / zoomStep) * zoomStep;
                    setZoomVal(Math.min(2, Math.max(1, Math.round(snapped * 100) / 100)));
                  }}
                />
                <button
                  type="button"
                  className="mj-custom-zoom-step"
                  aria-label="增大"
                  onClick={() => bump(zoomStep)}
                  disabled={zoomVal >= 2 - 1e-6}
                >
                  +
                </button>
              </div>
              <div className="mj-custom-zoom-dialog__ticks" aria-hidden>
                <span>1.0</span>
                <span>1.5</span>
                <span>2.0</span>
              </div>
              <p className="mj-custom-zoom-dialog__hint">
                提示: 较高的缩放值会创建更加细节丰富的图像区域，但可能会丢失部分原始画面。
              </p>
              <div className="mj-custom-zoom-dialog__footer">
                <button type="button" className="mj-custom-zoom-btn mj-custom-zoom-btn--ghost" onClick={() => setModalOpen(false)}>
                  取消
                </button>
                <button type="button" className="mj-custom-zoom-btn mj-custom-zoom-btn--primary" onClick={() => void confirmCustomZoom()}>
                  确认
                </button>
              </div>
            </div>
          </div>,
          document.body,
        )
      : null;

  return (
    <>
      {z2 ? (
        <button
          type="button"
          className="mj-task-prompt-quick-btn"
          disabled={disabled}
          title={z2.label || "Zoom Out 2x"}
          onClick={() => void enqueueSlot(z2.custom_id, "缩小2倍")}
        >
          缩小2倍
        </button>
      ) : null}
      {z15 ? (
        <button
          type="button"
          className="mj-task-prompt-quick-btn"
          disabled={disabled}
          title={z15.label || "Zoom Out 1.5x"}
          onClick={() => void enqueueSlot(z15.custom_id, "缩小1.5倍")}
        >
          缩小1.5倍
        </button>
      ) : null}
      {cz ? (
        <button
          type="button"
          className="mj-task-prompt-quick-btn"
          disabled={disabled}
          title={cz.label || "Custom Zoom"}
          onClick={() => {
            setModalCustomId(cz.custom_id);
            setZoomVal(1.5);
            setModalOpen(true);
          }}
        >
          自定义缩放
        </button>
      ) : null}
      {modal}
    </>
  );
}

/** 任务卡「扩图」：下拉 Pan 四向（Lcon ``mj_change`` + ``customId``；模型 pill 与其它 MJ 一致为 Midjourney V7） */
function MjPanExpandMenu({
  job,
  disabled,
  setMjChangeBusyId,
  setError,
  refreshJobs,
}: {
  job: Job;
  disabled: boolean;
  setMjChangeBusyId: (id: number | null) => void;
  setError: (msg: string | null) => void;
  refreshJobs: () => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [opts, setOpts] = useState<MjPanOptions | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setOpen(false);
    setOpts(null);
  }, [job.id]);

  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      const t = e.target;
      if (rootRef.current && t instanceof Node && !rootRef.current.contains(t)) setOpen(false);
    };
    document.addEventListener("mousedown", onDoc);
    return () => document.removeEventListener("mousedown", onDoc);
  }, [open]);

  const toggle = useCallback(async () => {
    if (disabled) return;
    if (!open) {
      setError(null);
      try {
        const o = await fetchMjPanOptions(job.id);
        setOpts(o);
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
        return;
      }
    }
    setOpen((v) => !v);
  }, [disabled, job.id, open, setError]);

  const runPan = useCallback(
    async (dir: "left" | "right" | "up" | "down", zh: string) => {
      const o = opts;
      if (!o) return;
      const slot = o[dir];
      if (!slot?.custom_id?.trim()) {
        setError(`当前成图未解析到「${zh}」Pan 按钮，请确认上游已提供平移扩展`);
        setOpen(false);
        return;
      }
      setOpen(false);
      setMjChangeBusyId(job.id);
      setError(null);
      try {
        const tid = (job.external_job_id ?? "").trim();
        if (!tid) {
          setError("该任务缺少外部任务 ID");
          return;
        }
        await createJob({
          provider: "midjourney",
          job_type: "mj_change",
          prompt: `扩图 ${zh}`,
          aspect_ratio: job.aspect_ratio ?? "1:1",
          resolution: null,
          optimize_prompt: false,
          upload_keys: [],
          mj_change_task_id: tid,
          mj_change_custom_id: slot.custom_id.trim(),
          mj_pan_direction: dir,
        });
        await refreshJobs();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setMjChangeBusyId(null);
      }
    },
    [job, opts, refreshJobs, setError, setMjChangeBusyId],
  );

  const rows: { dir: "left" | "right" | "up" | "down"; zh: string }[] = [
    { dir: "left", zh: "向左" },
    { dir: "right", zh: "向右" },
    { dir: "up", zh: "向上" },
    { dir: "down", zh: "向下" },
  ];

  return (
    <div className="mj-pan-expand" ref={rootRef}>
      <button
        type="button"
        className="mj-task-prompt-quick-btn mj-pan-expand__trigger"
        disabled={disabled}
        aria-haspopup="menu"
        aria-expanded={open}
        title="平移扩展（Pan）"
        onClick={() => void toggle()}
      >
        扩图
      </button>
      {open && opts ? (
        <div className="mj-pan-expand__menu" role="menu" aria-label="扩图方向">
          {rows.map(({ dir, zh }) => (
            <button
              key={dir}
              type="button"
              role="menuitem"
              className="mj-pan-expand__item"
              disabled={disabled || !opts[dir]?.custom_id?.trim()}
              onClick={() => void runPan(dir, zh)}
            >
              {zh}
            </button>
          ))}
        </div>
      ) : null}
    </div>
  );
}

/** 任务卡片：可选垫图在提示词左侧 + 文案（两行/悬停展开）；右下角「提示词 / 复制」 */
function MjTaskPromptBlock({
  text,
  onUsePrompt,
  modelName,
  sizeLabel,
  aspectRatio,
  referenceThumbUrls,
  onReferenceThumbClick,
  metaPillsMode = "full",
  mjChangeBar,
  mjSecondScaleBar,
  metaPillsTrailing,
}: {
  text: string;
  onUsePrompt: () => void;
  modelName: string;
  sizeLabel: string | null;
  aspectRatio: string | null;
  /** 非空时在提示词左侧展示垫图缩略（已带鉴权 URL） */
  referenceThumbUrls?: string[];
  /** 点击某张垫图：加入新建任务垫图区（url + 槽位索引） */
  onReferenceThumbClick?: (url: string, slotIndex: number) => void | Promise<void>;
  /** ``model_only``：仅展示模型名（反推 Describe 等无尺寸展示场景） */
  metaPillsMode?: "full" | "model_only";
  /** Midjourney Change 操作条，置于 ``mj-task-prompt-meta`` 同排右侧 */
  mjChangeBar?: ReactNode;
  /** 单张 ``mj_change`` 二阶条（未嵌在 meta 尾栏时单独一行） */
  mjSecondScaleBar?: ReactNode;
  /** 嵌在模型/尺寸 pills 同一行右侧（局部重绘、扩图、内嵌二阶等） */
  metaPillsTrailing?: ReactNode;
}) {
  const trimmed = text.trim();
  const [copyOkTip, setCopyOkTip] = useState(false);
  const [promptExpanded, setPromptExpanded] = useState(false);
  const copyTipTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  /** 与 Nano 任务卡一致：长文案默认两行省略，点击正文展开/收起（悬停展开仍可用） */
  const promptToggleable = trimmed.length > 96;

  const metaPills =
    metaPillsMode === "model_only" ? (
      <div className="mj-task-prompt-meta" aria-label="模型">
        <span className="mj-task-prompt-pill">{modelName}</span>
      </div>
    ) : (
      <div
        className={`mj-task-prompt-meta${metaPillsTrailing ? " mj-task-prompt-meta--split" : ""}`}
        aria-label="模型与尺寸"
      >
        <div className="mj-task-prompt-meta__pills">
          <span className="mj-task-prompt-pill">{modelName}</span>
          <span className="mj-task-prompt-pill">{sizeLabel ?? "—"}</span>
          <span className="mj-task-prompt-pill">{aspectRatio ?? "—"}</span>
        </div>
        {metaPillsTrailing ? <div className="mj-task-prompt-meta__trailing">{metaPillsTrailing}</div> : null}
      </div>
    );

  const metaRow =
    mjChangeBar != null ? (
      <div className="mj-task-prompt-meta-row">
        {metaPills}
        {mjChangeBar}
      </div>
    ) : (
      metaPills
    );

  const metaSection = (
    <>
      {metaRow}
      {mjSecondScaleBar}
    </>
  );

  const onCopyPrompt = useCallback(async () => {
    try {
      await navigator.clipboard.writeText(trimmed);
      if (copyTipTimerRef.current) clearTimeout(copyTipTimerRef.current);
      setCopyOkTip(true);
      copyTipTimerRef.current = setTimeout(() => {
        setCopyOkTip(false);
        copyTipTimerRef.current = null;
      }, 2200);
    } catch {
      /* 无权限或非 HTTPS 时静默失败 */
    }
  }, [trimmed]);

  useEffect(() => {
    return () => {
      if (copyTipTimerRef.current) clearTimeout(copyTipTimerRef.current);
    };
  }, []);

  useEffect(() => {
    setPromptExpanded(false);
  }, [trimmed]);

  if (!trimmed) {
    return <div className="mj-task-prompt">{metaSection}</div>;
  }

  return (
    <div
      className={`mj-task-prompt${promptExpanded ? " mj-task-prompt--prompt-expanded" : ""}`}
      data-content={trimmed}
    >
      <div className="mj-task-prompt-top">
        <div className="mj-task-prompt-text-row">
          {referenceThumbUrls && referenceThumbUrls.length > 0 ? (
            <div className="mj-task-prompt-refs" aria-label="垫图">
              {referenceThumbUrls.map((src, i) => (
                <div key={`${src}-${i}`} className="mj-task-prompt-ref-wrap">
                  {onReferenceThumbClick ? (
                    <button
                      type="button"
                      className="mj-task-prompt-ref-btn"
                      title="点击加入左侧「垫图」区"
                      aria-label={`将垫图 ${i + 1} 加入新建任务垫图`}
                      onClick={(e) => {
                        e.preventDefault();
                        e.stopPropagation();
                        void onReferenceThumbClick(src, i);
                      }}
                    >
                      <img
                        src={src}
                        alt=""
                        className="mj-task-prompt-ref-img mj-task-prompt-ref-img--clickable"
                        loading="lazy"
                        decoding="async"
                      />
                    </button>
                  ) : (
                    <img
                      src={src}
                      alt="垫图"
                      className="mj-task-prompt-ref-img"
                      loading="lazy"
                      decoding="async"
                    />
                  )}
                </div>
              ))}
            </div>
          ) : null}
          <p
            className={`mj-task-prompt-text${promptToggleable ? " mj-task-prompt-text--toggleable" : ""}`}
            title={promptToggleable ? (promptExpanded ? "点击收起" : "点击展开全文") : undefined}
            role={promptToggleable ? "button" : undefined}
            tabIndex={promptToggleable ? 0 : undefined}
            aria-expanded={promptToggleable ? promptExpanded : undefined}
            onClick={(e) => {
              if (!promptToggleable) return;
              e.preventDefault();
              setPromptExpanded((v) => !v);
            }}
            onKeyDown={(e) => {
              if (!promptToggleable) return;
              if (e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                setPromptExpanded((v) => !v);
              }
            }}
          >
            {trimmed}
          </p>
        </div>
        <div className="mj-task-prompt-copy">
          {copyOkTip ? (
            <span className="mj-task-prompt-copy-toast" role="status">
              <span className="mj-task-prompt-copy-toast-icon" aria-hidden>
                ✓
              </span>
              复制成功
            </span>
          ) : null}
          <button type="button" className="mj-task-prompt-copy-item" onClick={onUsePrompt}>
            <IconUsePrompt />
            提示词
          </button>
          <button type="button" className="mj-task-prompt-copy-item" onClick={() => void onCopyPrompt()}>
            <IconCopy />
            复制
          </button>
        </div>
      </div>
      {metaSection}
    </div>
  );
}

function storageDownloadExt(mime: string): string {
  const m = mime.toLowerCase();
  if (m.includes("jpeg") || m === "image/jpg") return "jpg";
  if (m.includes("webp")) return "webp";
  if (m.includes("gif")) return "gif";
  return "png";
}

function formatStorageBytes(n: number): string {
  const units = ["B", "KB", "MB", "GB"] as const;
  let v = Math.max(0, n);
  let i = 0;
  while (v >= 1024 && i < units.length - 1) {
    v /= 1024;
    i += 1;
  }
  const rounded = i === 0 || v >= 10 ? Math.round(v) : Math.round(v * 10) / 10;
  return `${rounded} ${units[i]}`;
}

/** 顶栏/文案用：3GB、230MB（数字与单位之间无空格） */
function formatStorageBytesTight(n: number): string {
  return formatStorageBytes(n).replace(/\s+/g, "");
}

function gcdPair(a: number, b: number): number {
  let x = Math.abs(Math.floor(a));
  let y = Math.abs(Math.floor(b));
  while (y !== 0) {
    const t = y;
    y = x % y;
    x = t;
  }
  return x || 1;
}

function storageProviderLabel(p: string | undefined): string {
  if (p === "midjourney") return "Midjourney V7";
  if (p === "nano") return NANO_BRAND_DISPLAY;
  if (p === "nano_max") return NANO_MAX_BRAND_DISPLAY;
  if (p === "gpt_image_2") return GPT_IMAGE_2_LITE_BRAND_DISPLAY;
  if (p === "gpt_image_2_max") return GPT_IMAGE_2_MAX_BRAND_DISPLAY;
  return p?.trim() ? p : "—";
}

/** 比例标签：优先任务设置的 aspect_ratio，否则由像素化简 */
function storageAspectTag(width: number | null, height: number | null, jobAspect: string | null | undefined): string {
  const ja = (jobAspect ?? "").trim();
  if (ja) return ja;
  const w = width ?? 0;
  const h = height ?? 0;
  if (w <= 0 || h <= 0) return "—";
  const g = gcdPair(w, h);
  return `${w / g}:${h / g}`;
}

function UserStorageQuota({
  summary,
  variant,
  onOpenManage,
}: {
  summary: StorageSummary | null;
  variant: "default" | "mj-pink";
  onOpenManage: () => void;
}) {
  const quota = summary?.quota_bytes ?? 3 * 1024 ** 3;
  const used = summary?.used_bytes ?? 0;
  const pct = quota > 0 ? Math.min(100, Math.round((used / quota) * 100)) : 0;
  const cls = variant === "mj-pink" ? "user-storage-quota user-storage-quota--mj" : "user-storage-quota";
  return (
    <div className={cls}>
      <div className="user-storage-quota__left">
        <svg className="user-storage-quota__icon" width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" aria-hidden>
          <path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M3 7v10a2 2 0 002 2h14a2 2 0 002-2V9a2 2 0 00-2-2h-6l-2-2H5a2 2 0 00-2 2z" />
        </svg>
        <span>存储空间: {pct}%</span>
        <button type="button" className="user-storage-quota__link" onClick={onOpenManage}>
          查看
        </button>
      </div>
      <div className="user-storage-quota__right">
        {formatStorageBytes(used)} / {formatStorageBytes(quota)}
      </div>
    </div>
  );
}

const STORAGE_MODAL_PAGE = 48;

function UserStorageSection({
  summary,
  variant,
  userEmail,
  onRefresh,
  manageOpen,
  onManageOpenChange,
  showQuota = true,
}: {
  summary: StorageSummary | null;
  variant: "default" | "mj-pink";
  /** 用于本机恢复存储列表缓存（按邮箱隔离；登出保留，换账号用不同 key） */
  userEmail: string;
  onRefresh: () => void | Promise<void>;
  /** 受控：与侧栏「管理」等共用同一弹窗；不传则内部 useState */
  manageOpen?: boolean;
  onManageOpenChange?: (open: boolean) => void;
  /** 为 false 时仅挂载弹窗（配额条可放在顶栏等固定位置，避免侧栏被长表单挤出视口） */
  showQuota?: boolean;
}) {
  const [internalOpen, setInternalOpen] = useState(false);
  const controlled = onManageOpenChange != null;
  const open = controlled ? Boolean(manageOpen) : internalOpen;
  const setManageOpen = (v: boolean) => {
    if (controlled) onManageOpenChange(v);
    else setInternalOpen(v);
  };
  return (
    <>
      {showQuota ? <UserStorageQuota summary={summary} variant={variant} onOpenManage={() => setManageOpen(true)} /> : null}
      <UserStorageModal
        open={open}
        variant={variant}
        userEmail={userEmail}
        onClose={() => setManageOpen(false)}
        onDeleted={onRefresh}
      />
    </>
  );
}

function UserStorageModal({
  open,
  variant,
  userEmail,
  onClose,
  onDeleted,
}: {
  open: boolean;
  variant: "default" | "mj-pink";
  userEmail: string;
  onClose: () => void;
  onDeleted: () => void | Promise<void>;
}) {
  const [busyId, setBusyId] = useState<number | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [items, setItems] = useState<StorageImageItem[]>(() => readPersistedModalStorage(userEmail)?.items ?? []);
  const [quota, setQuota] = useState(() => readPersistedModalStorage(userEmail)?.quota_bytes ?? 3 * 1024 ** 3);
  const [used, setUsed] = useState(() => readPersistedModalStorage(userEmail)?.used_bytes ?? 0);
  const [itemsTotal, setItemsTotal] = useState(() => readPersistedModalStorage(userEmail)?.items_total ?? 0);
  const [hasMore, setHasMore] = useState(() => readPersistedModalStorage(userEmail)?.has_more ?? false);
  const [nextOffset, setNextOffset] = useState(() => readPersistedModalStorage(userEmail)?.next_offset ?? 0);
  const [loadingBoot, setLoadingBoot] = useState(false);
  const [loadingMore, setLoadingMore] = useState(false);
  const [selectedIds, setSelectedIds] = useState<Set<number>>(() => new Set());
  const [preview, setPreview] = useState<{
    thumbSrc: string | null;
    fullSrc: string;
    title: string;
    item: StorageImageItem;
  } | null>(null);
  const [lightboxHiReady, setLightboxHiReady] = useState(false);
  const [copyOkTip, setCopyOkTip] = useState(false);
  const [batchBusy, setBatchBusy] = useState(false);
  const loadMoreLockRef = useRef(false);
  const scrollRef = useRef<HTMLDivElement | null>(null);
  const copyOkTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const itemsRef = useRef(items);
  itemsRef.current = items;

  useEffect(() => {
    setCopyOkTip(false);
    if (copyOkTimerRef.current) {
      clearTimeout(copyOkTimerRef.current);
      copyOkTimerRef.current = null;
    }
  }, [preview?.item.asset_id]);

  useEffect(() => {
    setLightboxHiReady(false);
  }, [preview?.item.asset_id, preview?.fullSrc]);

  /** 本机按账号持久化弹窗列表，刷新或再次登录同一账号时可先展示缓存再与接口对齐 */
  useEffect(() => {
    if (!userEmail) return;
    writePersistedModalStorage(userEmail, {
      items,
      quota_bytes: quota,
      used_bytes: used,
      items_total: itemsTotal,
      has_more: hasMore,
      next_offset: nextOffset,
    });
  }, [userEmail, items, quota, used, itemsTotal, hasMore, nextOffset]);

  const onCopyPromptInLightbox = useCallback(async () => {
    if (!preview) return;
    const text = preview.item.prompt_text ?? "";
    try {
      await navigator.clipboard.writeText(text);
      if (copyOkTimerRef.current) clearTimeout(copyOkTimerRef.current);
      setCopyOkTip(true);
      copyOkTimerRef.current = setTimeout(() => {
        setCopyOkTip(false);
        copyOkTimerRef.current = null;
      }, 2200);
    } catch {
      setErr("复制失败，请检查浏览器权限或 HTTPS 环境");
    }
  }, [preview]);

  const toggleSelect = useCallback((assetId: number) => {
    setSelectedIds((prev) => {
      const n = new Set(prev);
      if (n.has(assetId)) n.delete(assetId);
      else n.add(assetId);
      return n;
    });
  }, []);

  /** 选中当前已加载到弹窗内的全部缩略图（含滚动加载出的多页合并列表） */
  const onSelectAllLoaded = useCallback(() => {
    setSelectedIds(new Set(items.map((it) => it.asset_id)));
  }, [items]);

  useEffect(() => {
    if (!open) {
      setErr(null);
      setLoadingMore(false);
      loadMoreLockRef.current = false;
      setSelectedIds(new Set());
      setPreview(null);
      setCopyOkTip(false);
      if (copyOkTimerRef.current) {
        clearTimeout(copyOkTimerRef.current);
        copyOkTimerRef.current = null;
      }
      setBatchBusy(false);
      return;
    }
    let cancelled = false;
    setSelectedIds(new Set());
    setPreview(null);
    setCopyOkTip(false);
    if (copyOkTimerRef.current) {
      clearTimeout(copyOkTimerRef.current);
      copyOkTimerRef.current = null;
    }
    setErr(null);
    loadMoreLockRef.current = false;
    const cachedCount = itemsRef.current.length;
    const firstFetchLimit =
      cachedCount > 0 ? Math.min(200, Math.max(STORAGE_MODAL_PAGE, cachedCount)) : STORAGE_MODAL_PAGE;
    if (cachedCount === 0) {
      setLoadingBoot(true);
    }
    void fetchStoragePage({ limit: firstFetchLimit, offset: 0 })
      .then((p) => {
        if (cancelled) return;
        setQuota(p.quota_bytes);
        setUsed(p.used_bytes);
        setItemsTotal(p.items_total);
        setItems(p.items);
        setHasMore(p.has_more);
        setNextOffset(p.items.length);
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setErr(e instanceof Error ? e.message : String(e));
      })
      .finally(() => {
        if (!cancelled) setLoadingBoot(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open]);

  /** 大图预览：Esc 先关预览；存储弹窗：Esc 关弹窗（与「关闭」按钮一致） */
  useEffect(() => {
    if (!open) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      if (preview) setPreview(null);
      else onClose();
    };
    document.addEventListener("keydown", onKeyDown, true);
    return () => document.removeEventListener("keydown", onKeyDown, true);
  }, [open, preview, onClose]);

  const loadMore = useCallback(async () => {
    if (!open || !hasMore || loadingBoot || loadingMore || loadMoreLockRef.current) return;
    loadMoreLockRef.current = true;
    setLoadingMore(true);
    setErr(null);
    try {
      const p = await fetchStoragePage({ limit: STORAGE_MODAL_PAGE, offset: nextOffset });
      setQuota(p.quota_bytes);
      setUsed(p.used_bytes);
      setItemsTotal(p.items_total);
      setItems((prev) => {
        const seen = new Set(prev.map((x) => x.asset_id));
        const merged = [...prev];
        for (const row of p.items) {
          if (!seen.has(row.asset_id)) {
            seen.add(row.asset_id);
            merged.push(row);
          }
        }
        return merged;
      });
      setHasMore(p.has_more);
      setNextOffset((o) => o + p.items.length);
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setLoadingMore(false);
      loadMoreLockRef.current = false;
    }
  }, [open, hasMore, loadingBoot, loadingMore, nextOffset]);

  /** 首屏内容填不满滚动区时不会触发 onScroll，需主动再拉一页 */
  useEffect(() => {
    if (!open || loadingBoot || loadingMore || !hasMore) return;
    const el = scrollRef.current;
    if (!el) return;
    if (el.scrollHeight <= el.clientHeight + 12) void loadMore();
  }, [open, loadingBoot, loadingMore, hasMore, items.length, loadMore]);

  const onScrollGrid = useCallback(
    (e: UIEvent<HTMLDivElement>) => {
      const el = e.currentTarget;
      if (el.scrollHeight - el.scrollTop - el.clientHeight > 240) return;
      void loadMore();
    },
    [loadMore],
  );

  const reloadFirstPage = useCallback(async () => {
    const p = await fetchStoragePage({ limit: STORAGE_MODAL_PAGE, offset: 0 });
    setQuota(p.quota_bytes);
    setUsed(p.used_bytes);
    setItemsTotal(p.items_total);
    setItems(p.items);
    setHasMore(p.has_more);
    setNextOffset(p.items.length);
  }, []);

  const onBatchDelete = useCallback(async () => {
    if (selectedIds.size === 0 || batchBusy) return;
    if (!window.confirm(`确定删除已选的 ${selectedIds.size} 张吗？`)) return;
    setBatchBusy(true);
    setErr(null);
    try {
      for (const id of selectedIds) {
        await deleteStoredAsset(id);
      }
      setSelectedIds(new Set());
      await onDeleted();
      await reloadFirstPage();
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBatchBusy(false);
    }
  }, [selectedIds, batchBusy, onDeleted, reloadFirstPage]);

  /** 存储弹窗内统一下载：fetchMediaBlob + 本地触发保存（避免 <a download> 跨域失效、误打开新页大图） */
  const downloadOneStorageFile = useCallback(async (url: string, filename: string) => {
    const blob = await fetchMediaBlob(url);
    const obj = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = obj;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(obj);
  }, []);

  const onBatchDownload = useCallback(async () => {
    const list = items.filter((it) => selectedIds.has(it.asset_id) && (it.download_url ?? "").trim());
    if (list.length === 0 || batchBusy) return;
    setBatchBusy(true);
    setErr(null);
    try {
      for (const it of list) {
        const url = withAssetAuth(resolveMediaUrl((it.download_url ?? "").trim()));
        if (!url) continue;
        await downloadOneStorageFile(
          url,
          `job-${it.job_id}-asset-${it.asset_id}.${storageDownloadExt(it.mime)}`,
        );
        await new Promise<void>((res) => setTimeout(res, 280));
      }
    } catch (e: unknown) {
      setErr(e instanceof Error ? e.message : String(e));
    } finally {
      setBatchBusy(false);
    }
  }, [items, selectedIds, batchBusy, downloadOneStorageFile]);

  const modalCls = variant === "mj-pink" ? "user-storage-modal user-storage-modal--mj" : "user-storage-modal";

  if (!open) return null;

  const selCount = selectedIds.size;
  const batchDisabled = batchBusy || busyId !== null;
  /** 当前已加载列表中的每一项都被选中（与点「全选」后的状态一致） */
  const allLoadedSelected =
    items.length > 0 && items.every((it) => selectedIds.has(it.asset_id));

  return (
    <div
      className="user-storage-modal-overlay"
      role="dialog"
      aria-modal="true"
      aria-labelledby="user-storage-modal-title"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className={modalCls}>
        <div className="user-storage-modal__head row" style={{ justifyContent: "space-between", alignItems: "flex-start" }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <h2 id="user-storage-modal-title" style={{ margin: 0, fontSize: 19 }}>
              图片存储管理
            </h2>
            <p className="muted" style={{ margin: "8px 0 0", fontSize: 14 }}>
              共计{itemsTotal}张，总容量{formatStorageBytesTight(quota)}，已用{formatStorageBytesTight(used)}
            </p>
            <div className="user-storage-modal__batch-bar row" style={{ marginTop: 10, flexWrap: "wrap", gap: 8 }}>
              <button
                type="button"
                className="user-storage-modal__btn-sm"
                disabled={selCount === 0 || batchDisabled}
                onClick={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  void onBatchDownload();
                }}
              >
                批量下载
              </button>
              <button
                type="button"
                className="danger user-storage-modal__btn-sm"
                disabled={selCount === 0 || batchDisabled}
                onClick={(e) => {
                  e.preventDefault();
                  e.stopPropagation();
                  void onBatchDelete();
                }}
              >
                批量删除
              </button>
              <button
                type="button"
                className="user-storage-modal__btn-sm"
                disabled={items.length === 0 || batchDisabled}
                onClick={onSelectAllLoaded}
              >
                全选
              </button>
              {allLoadedSelected ? (
                <button
                  type="button"
                  className="user-storage-modal__btn-sm"
                  disabled={batchDisabled}
                  onClick={() => setSelectedIds(new Set())}
                >
                  取消全选
                </button>
              ) : null}
              {batchBusy ? <span className="muted" style={{ fontSize: 12 }}>处理中…</span> : null}
            </div>
          </div>
          <button type="button" onClick={onClose} title="关闭（Esc）">
            关闭
          </button>
        </div>
        {err ? <div style={{ color: "var(--danger, #ff6b6b)", marginBottom: 10 }}>{err}</div> : null}
        {loadingBoot && items.length === 0 ? <div className="muted">加载中…</div> : null}
        <div ref={scrollRef} className="user-storage-modal__scroll" onScroll={onScrollGrid}>
          <div className="user-storage-modal__grid">
            {!loadingBoot && items.length === 0 ? <div className="muted">暂无已存储的成图</div> : null}
            {items.map((it) => {
              const thumbPath = (it.thumb_download_url?.trim() || it.download_url).trim();
              const src = thumbPath ? withAssetAuth(resolveMediaUrl(thumbPath)) : null;
              const fullPath = (it.download_url ?? "").trim();
              const fullSrc = fullPath ? withAssetAuth(resolveMediaUrl(fullPath)) : null;
              const dlName = `job-${it.job_id}-asset-${it.asset_id}.${storageDownloadExt(it.mime)}`;
              const isSel = selectedIds.has(it.asset_id);
              return (
                <div
                  key={it.asset_id}
                  className={`user-storage-modal__cell card${isSel ? " user-storage-modal__cell--selected" : ""}`}
                >
                  <label className="user-storage-modal__chk-label">
                    <input
                      type="checkbox"
                      className="user-storage-modal__chk"
                      checked={isSel}
                      onChange={() => toggleSelect(it.asset_id)}
                      aria-label="选中"
                    />
                  </label>
                  <div
                    className="user-storage-modal__thumb-wrap user-storage-modal__thumb-wrap--clickable"
                    role="button"
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        if (fullSrc) {
                          const thumbSrc = src ?? fullSrc;
                          setPreview({ thumbSrc, fullSrc, title: dlName, item: it });
                        }
                      }
                    }}
                    onClick={() => {
                      if (fullSrc) {
                        const thumbSrc = src ?? fullSrc;
                        setPreview({ thumbSrc, fullSrc, title: dlName, item: it });
                      }
                    }}
                  >
                    {src ? (
                      <img className="user-storage-modal__thumb" src={src} alt="" loading="eager" decoding="async" />
                    ) : (
                      <div className="muted">无预览</div>
                    )}
                  </div>
                  <div
                    className="user-storage-modal__actions"
                    onMouseDown={(e) => e.stopPropagation()}
                    onClick={(e) => e.stopPropagation()}
                  >
                    {fullSrc ? (
                      <button
                        type="button"
                        className="user-storage-modal__btn-sm"
                        disabled={busyId !== null || batchBusy}
                        onClick={() => {
                          setErr(null);
                          void (async () => {
                            try {
                              await downloadOneStorageFile(fullSrc, dlName);
                            } catch (e) {
                              setErr(e instanceof Error ? e.message : String(e));
                            }
                          })();
                        }}
                      >
                        下载
                      </button>
                    ) : null}
                    <button
                      type="button"
                      className="danger user-storage-modal__btn-sm"
                      disabled={busyId !== null || batchBusy}
                      onClick={() => {
                        setErr(null);
                        setBusyId(it.asset_id);
                        void (async () => {
                          try {
                            await deleteStoredAsset(it.asset_id);
                            setSelectedIds((prev) => {
                              const n = new Set(prev);
                              n.delete(it.asset_id);
                              return n;
                            });
                            await onDeleted();
                            await reloadFirstPage();
                          } catch (e) {
                            setErr(e instanceof Error ? e.message : String(e));
                          } finally {
                            setBusyId(null);
                          }
                        })();
                      }}
                    >
                      {busyId === it.asset_id ? "…" : "删除"}
                    </button>
                  </div>
                </div>
              );
            })}
          </div>
          {loadingMore ? <div className="muted" style={{ marginTop: 10, textAlign: "center" }}>加载更多…</div> : null}
          {!loadingBoot && hasMore && !loadingMore ? (
            <div className="muted" style={{ marginTop: 8, textAlign: "center", fontSize: 12 }}>
              向下滚动加载更多
            </div>
          ) : null}
        </div>
        {preview ? (
          <div
            className="user-storage-lightbox"
            role="presentation"
            onMouseDown={(e) => {
              if (e.target === e.currentTarget) setPreview(null);
            }}
          >
            <div
              className={`user-storage-lightbox__shell${variant === "mj-pink" ? " user-storage-lightbox__shell--mj" : ""}`}
            >
              <button type="button" className="user-storage-lightbox__close-top" title="关闭（Esc）" onClick={() => setPreview(null)}>
                关闭
              </button>
              <div className="user-storage-lightbox__layout">
                <div className="user-storage-lightbox__img-col">
                  <div className="user-storage-lightbox__img-stack">
                    {preview.thumbSrc && preview.thumbSrc !== preview.fullSrc ? (
                      <img
                        className="user-storage-lightbox__img user-storage-lightbox__img--thumb"
                        src={preview.thumbSrc}
                        alt=""
                        decoding="async"
                      />
                    ) : null}
                    <img
                      className={
                        "user-storage-lightbox__img user-storage-lightbox__img--hi" +
                        (lightboxHiReady || preview.thumbSrc === preview.fullSrc
                          ? " user-storage-lightbox__img--hi-ready"
                          : "")
                      }
                      src={preview.fullSrc}
                      alt={preview.title}
                      decoding="async"
                      onLoad={() => setLightboxHiReady(true)}
                    />
                  </div>
                </div>
                <aside className="user-storage-lightbox__sidebar">
                  <div className="user-storage-lightbox__side-h">生成参数</div>
                  <div className="user-storage-lightbox__block">
                    <div className="user-storage-lightbox__label-row">
                      <span className="user-storage-lightbox__label">提示词</span>
                      <div className="user-storage-lightbox__label-actions">
                        {copyOkTip ? (
                          <span className="user-storage-lightbox__copy-toast" role="status">
                            <span className="user-storage-lightbox__copy-toast-icon" aria-hidden>
                              ✓
                            </span>
                            已复制
                          </span>
                        ) : null}
                        <button type="button" className="user-storage-lightbox__copy-btn" onClick={() => void onCopyPromptInLightbox()}>
                          复制
                        </button>
                      </div>
                    </div>
                    <pre className="user-storage-lightbox__prompt-body">{preview.item.prompt_text?.trim() || "（无）"}</pre>
                  </div>
                  <div className="user-storage-lightbox__block">
                    <div className="user-storage-lightbox__label">基础信息</div>
                    <div className="user-storage-lightbox__pills">
                      <span className="pill">{storageProviderLabel(preview.item.provider)}</span>
                      <span className="pill">
                        {preview.item.width && preview.item.height
                          ? `${preview.item.width}×${preview.item.height}`
                          : "—"}
                      </span>
                      <span className="pill">{storageAspectTag(preview.item.width, preview.item.height, preview.item.aspect_ratio)}</span>
                    </div>
                  </div>
                  <div className="user-storage-lightbox__footer">
                    <button
                      type="button"
                      className="user-storage-modal__btn-sm"
                      disabled={batchBusy || busyId !== null}
                      onClick={() => {
                        setErr(null);
                        void (async () => {
                          try {
                            const name = `job-${preview.item.job_id}-asset-${preview.item.asset_id}.${storageDownloadExt(preview.item.mime)}`;
                            await downloadOneStorageFile(preview.fullSrc, name);
                          } catch (e) {
                            setErr(e instanceof Error ? e.message : String(e));
                          }
                        })();
                      }}
                    >
                      下载
                    </button>
                    <button
                      type="button"
                      className="danger user-storage-modal__btn-sm"
                      disabled={busyId !== null || batchBusy}
                      onClick={() => {
                        const id = preview.item.asset_id;
                        setErr(null);
                        setBusyId(id);
                        void (async () => {
                          try {
                            await deleteStoredAsset(id);
                            setPreview(null);
                            setSelectedIds((prev) => {
                              const n = new Set(prev);
                              n.delete(id);
                              return n;
                            });
                            await onDeleted();
                            await reloadFirstPage();
                          } catch (e) {
                            setErr(e instanceof Error ? e.message : String(e));
                          } finally {
                            setBusyId(null);
                          }
                        })();
                      }}
                    >
                      {busyId === preview.item.asset_id ? "…" : "删除"}
                    </button>
                  </div>
                </aside>
              </div>
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}

export default function App() {
  const [tab, setTab] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [authBusy, setAuthBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [user, setUser] = useState<{ email: string; queue_paused: boolean } | null>(null);

  const [provider, setProvider] = useState<Provider>("nano");
  const [jobType, setJobType] = useState<JobType>("text_to_image");
  /** Midjourney 局部重绘 / 扩图：Lcon ``/mj/submit/modal`` 的 ``taskId``（由任务卡 / 灯箱写入，也可在侧栏手填） */
  const [mjModalTaskId, setMjModalTaskId] = useState("");
  /** ``/mj/submit/modal``：均须 ``taskId``。局部重绘须 2 张参考；扩图（``zoom``）0～2 张（0=空蒙版），提示词可选。 */
  const [mjModalIntent, setMjModalIntent] = useState<"inpaint" | "zoom">("inpaint");
  const [aspect, setAspect] = useState<string>("1:1");
  const [resolution, setResolution] = useState<"1k" | "2k" | "4k">("2k");
  const [prompt, setPrompt] = useState("");
  const [uploadKeys, setUploadKeys] = useState<string[]>([]);
  const [uploadNames, setUploadNames] = useState<string[]>([]);
  /** 与 uploadKeys 顺序一致，用于参考图区内预览（object URL） */
  const [uploadPreviewUrls, setUploadPreviewUrls] = useState<string[]>([]);
  const [dragOver, setDragOver] = useState(false);
  const fileRef = useRef<HTMLInputElement | null>(null);
  /** 供 document paste：始终指向当前 render 的 addFiles */
  const addFilesRef = useRef<((files: FileList | File[]) => Promise<void>) | null>(null);
  /** 新建任务提示词：粘贴剪贴板图片时不应写入参考图区 */
  const newTaskPromptRef = useRef<HTMLTextAreaElement | null>(null);
  /** 参考图整块（标签 + 拖放区 + 已选说明）；悬停时 Ctrl+V 粘贴剪贴板图片加入上传 */
  const refUploadAreaRef = useRef<HTMLDivElement | null>(null);
  const refUploadHoverRef = useRef(false);
  const refDragEnabled = jobType !== "text_to_image" && jobType !== "shorten";

  const [jobs, setJobs] = useState<Job[]>([]);
  /** 我的任务：Midjourney Change 提交中，禁用同一卡片上的 U/V/重试防重复点 */
  const [mjChangeBusyId, setMjChangeBusyId] = useState<number | null>(null);
  const [mjSecondScaleBusyId, setMjSecondScaleBusyId] = useState<number | null>(null);
  /** Midjourney：任务卡「局部变化」打开页内灯箱（填提示词 + 涂抹，直接提交，不切换侧栏「局部重绘」） */
  const [mjInpaintToolbarLaunch, setMjInpaintToolbarLaunch] = useState<{
    jobId: number;
    launchKey: number;
    url: string;
    alt: string;
    defaultPrompt: string;
  } | null>(null);
  const [storageSummary, setStorageSummary] = useState<StorageSummary | null>(null);
  /** 全模型存储：侧栏配额 + 缩略图与「查看」共用同一管理弹窗（与当前模型无关） */
  const [mjStorageManageOpen, setMjStorageManageOpen] = useState(false);
  const jobsRef = useRef<Job[]>([]);
  jobsRef.current = jobs;
  const userEmailRef = useRef<string | null>(null);
  useEffect(() => {
    userEmailRef.current = user?.email ?? null;
  }, [user?.email]);
  const esRef = useRef<EventSource | null>(null);
  const sseBackoffRef = useRef(0);
  const sseTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  const aspects = useMemo(
    () =>
      provider === "nano" || provider === "nano_max" || provider === "gpt_image_2"
      || provider === "gpt_image_2_max"
        ? NANO_ASPECTS
        : MJ_ASPECTS,
    [provider],
  );

  /** 「我的任务」展示最近若干条（新→旧）；单条内多图仍由画廊展示（如 MJ 四宫格）。 */
  const tasksPanelJobs = useMemo(() => jobs.slice(0, MY_TASKS_PANEL_LIMIT), [jobs]);

  useEffect(() => {
    document.body.classList.toggle("mj-pink-body", Boolean(user));
    return () => document.body.classList.remove("mj-pink-body");
  }, [user]);

  useEffect(() => {
    if (!aspects.some((x) => x === aspect)) {
      setAspect(aspects[0]!);
    }
  }, [aspects, aspect]);

  /** 图生图 / 多图参考已合并为单一「图生图」：旧状态 multi_image 与下拉选项对齐 */
  useEffect(() => {
    if (
      (provider === "nano" ||
        provider === "nano_max" ||
        provider === "midjourney" ||
        provider === "gpt_image_2" ||
        provider === "gpt_image_2_max") &&
      jobType === "multi_image"
    ) {
      setJobType("image_to_image");
    }
  }, [provider, jobType]);

  useEffect(() => {
    if (provider !== "midjourney" && jobType === "blend") {
      setJobType("text_to_image");
    }
  }, [provider, jobType]);

  useEffect(() => {
    if (jobType === "blend") setPrompt("");
  }, [jobType]);

  useEffect(() => {
    if (provider !== "midjourney" && jobType === "reverse_image") {
      setJobType("text_to_image");
    }
  }, [provider, jobType]);

  useEffect(() => {
    if (provider !== "midjourney" && jobType === "shorten") {
      setJobType("text_to_image");
    }
  }, [provider, jobType]);

  useEffect(() => {
    if (provider !== "midjourney" && jobType === "inpaint") {
      setJobType("text_to_image");
    }
  }, [provider, jobType]);

  useEffect(() => {
    if (provider !== "midjourney") {
      setMjModalIntent("inpaint");
    }
  }, [provider]);

  useEffect(() => {
    if (jobType === "shorten") {
      clearRefUploads();
    }
    if (jobType !== "inpaint") {
      setMjModalTaskId("");
      setMjModalIntent("inpaint");
    }
  }, [jobType]);

  const refreshJobs = useCallback(async () => {
    try {
      const first = await listJobs({ limit: JOB_LIST_LIMIT, offset: 0 });
      setJobs((prev) => mergeJobsAfterRefresh(first, prev));
    } catch {
      /* API 重启 / 网络瞬断时保留旧列表，定时器与 SSE 会继续重试 */
    }
    try {
      const s = await fetchStoragePage({ limit: MJ_SIDEBAR_STORAGE_PREVIEW_LIMIT, offset: 0 });
      setStorageSummary(s);
      const em = userEmailRef.current;
      if (em) writeCachedStorageSummary(em, s);
    } catch {
      /* 未鉴权或接口不可用时忽略 */
    }
  }, []);

  const enqueueMjChangeFromTask = useCallback(
    async (parent: Job, action: "UPSCALE" | "VARIATION" | "REROLL", index?: number) => {
      setMjChangeBusyId(parent.id);
      setError(null);
      try {
        const tid = (parent.external_job_id ?? "").trim();
        if (!tid) {
          setError("该任务缺少外部任务 ID，无法调用 Change（仅 Midjourney Lcon 成功后可用）");
          return;
        }
        const cornerWord: Record<number, string> = {
          1: "左上角",
          2: "右上角",
          3: "左下角",
          4: "右下角",
        };
        let promptText = "";
        if (action === "REROLL") {
          promptText = "重新生成 4 宫格";
        } else if (index != null && index >= 1 && index <= 4) {
          const w = cornerWord[index];
          if (action === "UPSCALE") {
            promptText = `放大${w}第 ${index} 张图`;
          } else {
            promptText = `基于${w}第 ${index} 张图生成相似图`;
          }
        }
        await createJob({
          provider: "midjourney",
          job_type: "mj_change",
          prompt: promptText,
          aspect_ratio: parent.aspect_ratio ?? "1:1",
          resolution: null,
          optimize_prompt: false,
          upload_keys: [],
          mj_change_task_id: tid,
          mj_change_action: action,
          ...(index != null ? { mj_change_index: index } : {}),
        });
        await refreshJobs();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setMjChangeBusyId(null);
      }
    },
    [refreshJobs],
  );

  /** 单图后续：Lcon ``Vary (Subtle)`` / ``Vary (Strong)``（轻微变化 / 强烈变化），经 ``GET …/mj-vary-style-options`` 解析 ``customId`` 后 ``mj_change`` 提交。 */
  const enqueueMjVaryStyleFromTask = useCallback(
    async (parent: Job, kind: "subtle" | "strong") => {
      setMjChangeBusyId(parent.id);
      setError(null);
      try {
        const { subtle, strong } = await fetchMjVaryStyleOptions(parent.id);
        const pick = kind === "subtle" ? subtle : strong;
        if (!pick?.custom_id?.trim()) {
          setError(
            kind === "subtle"
              ? "当前成图未解析到「轻微变化」（Vary Subtle）按钮，请确认上游单图任务已成功且版本提供该操作"
              : "当前成图未解析到「强烈变化」（Vary Strong）按钮，请确认上游单图任务已成功且版本提供该操作",
          );
          return;
        }
        const tid = (parent.external_job_id ?? "").trim();
        if (!tid) {
          setError("该任务缺少外部任务 ID");
          return;
        }
        await createJob({
          provider: "midjourney",
          job_type: "mj_change",
          prompt: kind === "subtle" ? "轻微变化" : "强烈变化",
          aspect_ratio: parent.aspect_ratio ?? "1:1",
          resolution: null,
          optimize_prompt: false,
          upload_keys: [],
          mj_change_task_id: tid,
          mj_change_custom_id: pick.custom_id.trim(),
        });
        await refreshJobs();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setMjChangeBusyId(null);
      }
    },
    [refreshJobs],
  );

  const enqueueMjSecondScaleFromTask = useCallback(
    async (parent: Job, opt: MjFollowupScaleOption) => {
      setMjSecondScaleBusyId(parent.id);
      setError(null);
      try {
        const tid = (parent.external_job_id ?? "").trim();
        if (!tid) {
          setError("该任务缺少外部任务 ID，无法二阶放大");
          return;
        }
        await createJob({
          provider: "midjourney",
          job_type: "mj_change",
          prompt: mjSecondScaleEnqueuePrompt(opt),
          aspect_ratio: parent.aspect_ratio ?? "1:1",
          resolution: null,
          optimize_prompt: false,
          upload_keys: [],
          mj_change_task_id: tid,
          mj_change_custom_id: opt.custom_id,
        });
        await refreshJobs();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setMjSecondScaleBusyId(null);
      }
    },
    [refreshJobs],
  );

  const navigateMjSidebarToNewTask = useCallback(() => {
    document.querySelector(".mj-pink-dashboard__sidebar")?.scrollIntoView({ behavior: "smooth", block: "start" });
  }, []);

  const openMjInpaintLightboxFromTask = useCallback((sourceJob: Job) => {
    setError(null);
    const tid = (sourceJob.external_job_id ?? "").trim();
    if (!tid) {
      setError("该任务缺少外部任务 ID，无法提交局部重绘");
      return;
    }
    const gItems = mjGalleryItems(sourceJob);
    const first = gItems[0];
    const raw = (first?.full ?? "").trim() || (first?.thumb ?? "").trim();
    if (!raw) {
      setError("暂无可用于局部重绘的成图");
      return;
    }
    const u = withAssetAuth(resolveMediaUrl(raw)) ?? raw;
    setMjInpaintToolbarLaunch({
      jobId: sourceJob.id,
      launchKey: Date.now(),
      url: u,
      alt: "局部重绘",
      defaultPrompt: mjJobCardPromptText(sourceJob),
    });
  }, []);

  const submitMjInpaintFromLightbox = useCallback(
    async (sourceJob: Job, payload: MjLightboxInpaintSubmitPayload) => {
      setError(null);
      const tid = (sourceJob.external_job_id ?? "").trim();
      if (!tid) {
        setError("该任务缺少外部任务 ID，无法提交局部重绘");
        return;
      }
      setMjChangeBusyId(sourceJob.id);
      try {
        const k1 = (await uploadFile(payload.baseFile)).key;
        const k2 = (await uploadFile(payload.maskPng)).key;
        const job = await createJob({
          provider: "midjourney",
          job_type: "inpaint",
          prompt: payload.prompt,
          aspect_ratio: sourceJob.aspect_ratio ?? "1:1",
          resolution: null,
          optimize_prompt: false,
          upload_keys: [k1, k2],
          mj_modal_intent: "inpaint",
          mj_modal_task_id: tid,
        });
        if (job.status === "paused") {
          setError(
            "当前为「暂停队列」：任务已保存为「已暂停」，未调用 Celery，Worker 终端不会有日志。请关闭上方「暂停队列」后对本任务点「重试」。",
          );
        }
        setMjInpaintToolbarLaunch(null);
        await refreshJobs();
      } catch (e) {
        setError(e instanceof Error ? e.message : String(e));
      } finally {
        setMjChangeBusyId(null);
      }
    },
    [refreshJobs],
  );

  const beginMjInpaintFromTask = useCallback(
    async (sourceJob: Job, files?: { baseFile: File; maskPng: File }) => {
      setError(null);
      const tid = (sourceJob.external_job_id ?? "").trim();
      if (!tid) {
        setError("该任务缺少外部任务 ID，无法提交局部重绘");
        return;
      }
      setProvider("midjourney");
      setJobType("inpaint");
      setMjModalIntent("inpaint");
      setMjModalTaskId(tid);
      setAspect(sourceJob.aspect_ratio ?? "1:1");
      clearRefUploads();
      setPrompt("");
      navigateMjSidebarToNewTask();
      if (files) {
        try {
          const k1 = (await uploadFile(files.baseFile)).key;
          const k2 = (await uploadFile(files.maskPng)).key;
          const p1 = URL.createObjectURL(files.baseFile);
          const p2 = URL.createObjectURL(files.maskPng);
          setUploadKeys([k1, k2]);
          setUploadNames([files.baseFile.name, files.maskPng.name]);
          setUploadPreviewUrls([p1, p2]);
        } catch (e) {
          setError(e instanceof Error ? e.message : String(e));
        }
      }
    },
    [clearRefUploads, navigateMjSidebarToNewTask],
  );

  const beginMjZoomOutFromTask = useCallback(
    (sourceJob: Job) => {
      const tid = (sourceJob.external_job_id ?? "").trim();
      if (!tid) {
        setError("该任务缺少外部任务 ID，无法扩图");
        return;
      }
      setError(null);
      setProvider("midjourney");
      setJobType("inpaint");
      setMjModalIntent("zoom");
      setMjModalTaskId(tid);
      setAspect(sourceJob.aspect_ratio ?? "1:1");
      clearRefUploads();
      setPrompt("");
    },
    [clearRefUploads],
  );

  const connectSse = useCallback(() => {
    esRef.current?.close();
    if (sseTimerRef.current) {
      clearTimeout(sseTimerRef.current);
      sseTimerRef.current = null;
    }
    const url = streamUrl();
    const es = new EventSource(url);
    es.onopen = () => {
      sseBackoffRef.current = 0;
    };
    es.onmessage = () => {
      void refreshJobs();
    };
    es.onerror = () => {
      es.close();
      // 长连 SSE 在 API 重启 / Redis 瞬断 / 代理掐连接时常见；退避重连并拉一次列表
      const step = Math.min(5, sseBackoffRef.current);
      const delay = Math.min(30_000, 1000 * 2 ** step);
      sseBackoffRef.current = step + 1;
      sseTimerRef.current = setTimeout(() => {
        sseTimerRef.current = null;
        void refreshJobs().then(() => connectSse());
      }, delay);
    };
    esRef.current = es;
  }, [refreshJobs]);

  useEffect(() => {
    const t = localStorage.getItem("token");
    if (!t) return;
    void (async () => {
      try {
        const u = await me();
        setUser({ email: u.email, queue_paused: u.queue_paused });
        const sum = readCachedStorageSummary(u.email);
        if (sum) setStorageSummary(sum);
        await refreshJobs();
        connectSse();
      } catch {
        localStorage.removeItem("token");
      }
    })();
    return () => {
      esRef.current?.close();
      if (sseTimerRef.current) clearTimeout(sseTimerRef.current);
    };
  }, [connectSse, refreshJobs]);

  // 不完全依赖 SSE：登录后轮询拉列表（间隔随是否有排队/生成中任务变化），避免因 Redis/代理断连导致界面假死
  useEffect(() => {
    if (!user) return;
    const tick = () => {
      const busy = jobsRef.current.some((j) => j.status === "running" || j.status === "queued");
      void refreshJobs();
      return busy ? 900 : 14000;
    };
    let id: ReturnType<typeof setTimeout>;
    const loop = () => {
      const next = tick();
      id = window.setTimeout(loop, next);
    };
    id = window.setTimeout(loop, 800);
    return () => clearTimeout(id);
  }, [user, refreshJobs]);

  // 切回标签页时拉一次列表，避免后台已「完成」但页面仍停在「生成中」
  useEffect(() => {
    if (!user) return;
    const onVis = () => {
      if (document.visibilityState === "visible") void refreshJobs();
    };
    document.addEventListener("visibilitychange", onVis);
    return () => document.removeEventListener("visibilitychange", onVis);
  }, [user, refreshJobs]);

  /** 参考图区域：鼠标悬停在参考图整块上时，剪贴板图片粘贴加入上传（勿依赖焦点在区域内） */
  useEffect(() => {
    if (!user || jobType === "text_to_image") return;
    const onPaste = (ev: Event) => {
      if (!("clipboardData" in ev)) return;
      const e = ev as ClipboardEvent;
      const files = imageFilesFromClipboardEvent(e);
      if (!files.length) return;
      const ae = document.activeElement as HTMLElement | null;
      if (ae && newTaskPromptRef.current && newTaskPromptRef.current === ae) return;
      if (!refUploadHoverRef.current) return;
      e.preventDefault();
      setError(null);
      const run = addFilesRef.current;
      if (run) void run(files).catch((err) => setError(err instanceof Error ? err.message : String(err)));
    };
    document.addEventListener("paste", onPaste);
    return () => document.removeEventListener("paste", onPaste);
  }, [user, jobType]);

  async function onAuth() {
    if (authBusy) return;
    setAuthBusy(true);
    setError(null);
    try {
      if (tab === "register") {
        await register(email, password);
      }
      const tok = await login(email, password);
      localStorage.setItem("token", tok.access_token);
      const u = await me();
      setUser({ email: u.email, queue_paused: u.queue_paused });
      const sum = readCachedStorageSummary(u.email);
      if (sum) setStorageSummary(sum);
      await refreshJobs();
      connectSse();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setAuthBusy(false);
    }
  }

  function clearRefUploads() {
    setUploadPreviewUrls((urls) => {
      urls.forEach((u) => URL.revokeObjectURL(u));
      return [];
    });
    setUploadKeys([]);
    setUploadNames([]);
  }

  function removeRefUploadAt(index: number) {
    setUploadPreviewUrls((urls) => {
      const next = urls.filter((_, i) => i !== index);
      const removed = urls[index];
      if (removed) URL.revokeObjectURL(removed);
      return next;
    });
    setUploadKeys((k) => k.filter((_, i) => i !== index));
    setUploadNames((n) => n.filter((_, i) => i !== index));
  }

  function logout() {
    localStorage.removeItem("token");
    setUser(null);
    setJobs([]);
    setStorageSummary(null);
    clearRefUploads();
    esRef.current?.close();
    if (sseTimerRef.current) clearTimeout(sseTimerRef.current);
    sseTimerRef.current = null;
    sseBackoffRef.current = 0;
  }

  async function appendRefFile(file: File) {
    const mjCap =
      provider === "midjourney"
        ? jobType === "shorten"
          ? 0
          : jobType === "blend"
            ? 5
            : jobType === "reverse_image"
              ? 1
              : jobType === "inpaint"
                ? 2
                : 4
        : 32;
    if (uploadKeys.length >= mjCap) {
      setError(
        provider === "midjourney"
          ? jobType === "blend"
            ? "参考图最多 5 张"
            : jobType === "reverse_image"
              ? "反推仅需 1 张图片"
              : jobType === "inpaint"
                ? mjModalIntent === "zoom"
                  ? "扩图参考图最多 2 张（可 0～2 张，可不传蒙版交空值）"
                  : "局部重绘仅需 2 张（底图 + 蒙版）"
                : "Midjourney 参考图最多 4 张"
          : "参考图数量已达上限",
      );
      return;
    }
    /** 与当前 ``addFiles`` 串行顺序一致，用于上传失败时三列对齐回滚 */
    const slotIndex = uploadKeys.length;
    const prev = URL.createObjectURL(file);
    const pendingId = `__pending__${Date.now()}_${Math.random().toString(36).slice(2, 11)}`;
    setUploadKeys((k) => [...k, pendingId]);
    setUploadNames((n) => [...n, file.name]);
    setUploadPreviewUrls((u) => [...u, prev]);
    try {
      const up = await uploadFile(file);
      setUploadKeys((keys) => keys.map((k) => (k === pendingId ? up.key : k)));
    } catch (e) {
      URL.revokeObjectURL(prev);
      setUploadKeys((keys) => keys.filter((_, i) => i !== slotIndex));
      setUploadNames((names) => names.filter((_, i) => i !== slotIndex));
      setUploadPreviewUrls((urls) => urls.filter((_, i) => i !== slotIndex));
      throw e;
    }
  }

  async function addFiles(files: FileList | File[]) {
    for (const f of Array.from(files)) {
      await appendRefFile(f);
    }
  }
  addFilesRef.current = addFiles;

  function guessImageExt(blob: Blob): string {
    const t = (blob.type || "").toLowerCase();
    if (t.includes("webp")) return "webp";
    if (t.includes("jpeg") || t === "image/jpg") return "jpg";
    if (t.includes("gif")) return "gif";
    return "png";
  }

  async function appendRefFromFetchedBlob(blob: Blob, filename: string) {
    const mjCap =
      provider === "midjourney"
        ? jobType === "shorten"
          ? 0
          : jobType === "blend"
            ? 5
            : jobType === "reverse_image"
              ? 1
              : jobType === "inpaint"
                ? 2
                : 4
        : 32;
    if (uploadKeys.length >= mjCap) {
      setError(
        provider === "midjourney"
          ? jobType === "blend"
            ? "参考图最多 5 张"
            : jobType === "reverse_image"
              ? "反推仅需 1 张图片"
              : jobType === "inpaint"
                ? mjModalIntent === "zoom"
                  ? "扩图参考图最多 2 张（可 0～2 张，可不传蒙版交空值）"
                  : "局部重绘仅需 2 张（底图 + 蒙版）"
                : "Midjourney 参考图最多 4 张"
          : "参考图数量已达上限",
      );
      return;
    }
    const slotIndex = uploadKeys.length;
    const prev = URL.createObjectURL(blob);
    const mime = blob.type || "image/png";
    const pendingId = `__pending__${Date.now()}_${Math.random().toString(36).slice(2, 11)}`;
    setUploadKeys((k) => [...k, pendingId]);
    setUploadNames((n) => [...n, filename]);
    setUploadPreviewUrls((u) => [...u, prev]);
    try {
      const file = new File([blob], filename, { type: mime });
      const up = await uploadFile(file);
      setUploadKeys((keys) => keys.map((k) => (k === pendingId ? up.key : k)));
    } catch (e) {
      URL.revokeObjectURL(prev);
      setUploadKeys((keys) => keys.filter((_, i) => i !== slotIndex));
      setUploadNames((names) => names.filter((_, i) => i !== slotIndex));
      setUploadPreviewUrls((urls) => urls.filter((_, i) => i !== slotIndex));
      throw e;
    }
  }

  /** 从任务卡片参考缩略图 URL 拉取并加入当前图生图参考（走上传接口得到新 key） */
  async function ingestReferenceThumbUrl(
    url: string,
    filenameHint: string,
    opts?: { sourceJobId?: number },
  ) {
    setError(null);
    try {
      const blob = await fetchMediaBlob(url);
      const ext = guessImageExt(blob);
      const base = filenameHint.includes(".") ? filenameHint : `${filenameHint}.${ext}`;
      await appendRefFromFetchedBlob(blob, base);
      if (opts?.sourceJobId != null) {
        const jb = jobsRef.current.find((x) => x.id === opts.sourceJobId);
        const tid = (jb?.external_job_id ?? "").trim();
        if (provider === "midjourney" && jobType === "inpaint" && tid) {
          setMjModalTaskId(tid);
        }
      }
      if (jobType === "text_to_image") {
        setJobType("image_to_image");
      }
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function ingestDroppedGenimgRef(raw: string) {
    let p: { kind?: string; jobId?: number; assetId?: number; downloadUrl?: string };
    try {
      p = JSON.parse(raw) as typeof p;
    } catch {
      setError("无法识别拖拽的来源");
      return;
    }
    setError(null);
    try {
      if (p.kind === "job_asset" && typeof p.jobId === "number" && typeof p.assetId === "number") {
        const job = jobsRef.current.find((j) => j.id === p.jobId);
        const asset = job?.assets.find((a) => a.id === p.assetId);
        const path = asset?.download_url;
        if (!path?.trim()) {
          setError("未找到该成图，请先刷新任务列表后再从「我的任务」拖拽。");
          return;
        }
        const url = withAssetAuth(resolveMediaUrl(path));
        if (!url) return;
        const blob = await fetchMediaBlob(url);
        const ext = guessImageExt(blob);
        await appendRefFromFetchedBlob(blob, `task-${p.jobId}-ref-${p.assetId}.${ext}`);
        const jFromDrag = jobsRef.current.find((j) => j.id === p.jobId);
        const dragTid = (jFromDrag?.external_job_id ?? "").trim();
        if (provider === "midjourney" && jobType === "inpaint" && dragTid) {
          setMjModalTaskId(dragTid);
        }
        return;
      }
      if (p.kind === "storage_asset" && typeof p.downloadUrl === "string" && p.downloadUrl.trim()) {
        const url = withAssetAuth(resolveMediaUrl(p.downloadUrl.trim()));
        if (!url) return;
        const blob = await fetchMediaBlob(url);
        const ext = guessImageExt(blob);
        const aid = typeof p.assetId === "number" ? p.assetId : "img";
        await appendRefFromFetchedBlob(blob, `storage-${aid}.${ext}`);
        return;
      }
      setError("无法识别拖拽的来源");
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function onSubmit() {
    setError(null);
    try {
      if (uploadKeys.some((k) => typeof k === "string" && k.startsWith("__pending__"))) {
        setError("参考图正在上传，请稍候再提交");
        return;
      }
      const readyKeys = uploadKeys.filter(
        (k) => typeof k === "string" && k.length > 0 && !k.startsWith("__pending__"),
      );
      if (jobType === "blend") {
        if (provider !== "midjourney") {
          setError("混图仅支持 Midjourney");
          return;
        }
        if (readyKeys.length < 2 || readyKeys.length > 5) {
          setError("请上传 2～5 张参考图");
          return;
        }
      } else if (jobType === "reverse_image") {
        if (provider !== "midjourney") {
          setError("反推提示词仅支持 Midjourney");
          return;
        }
        if (readyKeys.length !== 1) {
          setError("反推请上传 1 张图片");
          return;
        }
      } else if (jobType === "shorten") {
        if (provider !== "midjourney") {
          setError("提示词精简仅支持 Midjourney");
          return;
        }
        if (!prompt.trim()) {
          setError("请填写需要精简的提示词");
          return;
        }
        if (readyKeys.length > 0) {
          setError("提示词精简不需要上传图片");
          return;
        }
      } else if (jobType === "inpaint") {
        if (provider !== "midjourney") {
          setError("局部重绘/扩图仅支持 Midjourney");
          return;
        }
        if (!mjModalTaskId.trim()) {
          setError(
            "缺少上游任务 id：请先将「我的任务」中的 Midjourney 成图**拖入**侧栏参考区以自动关联，或点任务卡上的「扩图/局部重绘」",
          );
          return;
        }
        if (mjModalIntent === "zoom") {
          if (uploadKeys.length > 2) {
            setError("扩图参考图不可超过 2 张");
            return;
          }
        } else if (readyKeys.length !== 2) {
          setError("局部重绘请按顺序上传 2 张图：底图、蒙版 PNG");
          return;
        }
        if (mjModalIntent === "inpaint" && !prompt.trim()) {
          setError("请填写局部重绘提示词");
          return;
        }
      } else if (jobType === "image_to_image" && readyKeys.length === 0) {
        setError(img2imgUploadRequiredMsg(provider, jobType));
        return;
      }
      const submitJobType: JobType =
        jobType === "blend"
          ? "blend"
          : jobType === "inpaint"
            ? "inpaint"
            : jobType === "image_to_image" && readyKeys.length >= 2
              ? "multi_image"
              : jobType;
      const job = await createJob({
        provider,
        job_type: submitJobType,
        prompt: jobType === "reverse_image" ? null : jobType === "blend" ? null : prompt,
        aspect_ratio: aspect,
        resolution:
          provider === "nano" ||
          provider === "nano_max" ||
          provider === "gpt_image_2" ||
          provider === "gpt_image_2_max"
            ? resolution
            : null,
        optimize_prompt: false,
        upload_keys: readyKeys,
        ...(jobType === "inpaint"
          ? {
              mj_modal_intent: mjModalIntent,
              ...(mjModalTaskId.trim() ? { mj_modal_task_id: mjModalTaskId.trim() } : {}),
            }
          : {}),
      });
      if (job.status === "paused") {
        setError(
          "当前为「暂停队列」：任务已保存为「已暂停」，未调用 Celery，Worker 终端不会有日志。请关闭上方「暂停队列」后对本任务点「重试」。",
        );
      }
      setPrompt("");
      setMjModalTaskId("");
      if (jobType === "inpaint" && mjModalIntent === "zoom") {
        setJobType("text_to_image");
        setMjModalIntent("inpaint");
      }
      clearRefUploads();
      await refreshJobs();
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    }
  }

  async function toggleQueuePause() {
    if (!user) return;
    const next = !user.queue_paused;
    const u = await setQueuePaused(next);
    setUser({ email: user.email, queue_paused: u.queue_paused });
    await refreshJobs();
  }

  return (
    <div className={`layout${user ? " layout-mj-pink" : ""}`}>
      <h1 style={{ fontWeight: 650, letterSpacing: 0.2 }}>Ab</h1>
      {user ? (
        <p style={{ margin: "-6px 0 8px", fontSize: 15, fontWeight: 500, color: "#9d4a6f" }}>
          {provider === "midjourney"
            ? "Midjourney 中途之旅"
            : provider === "nano_max"
              ? `${NANO_MAX_BRAND_DISPLAY} · 工作室`
              : provider === "gpt_image_2"
                ? `${GPT_IMAGE_2_LITE_BRAND_DISPLAY} · 工作室`
                : provider === "gpt_image_2_max"
                  ? `${GPT_IMAGE_2_MAX_BRAND_DISPLAY} · 工作室`
                : `${NANO_BRAND_DISPLAY} · 工作室`}
        </p>
      ) : null}
      {!user ? (
        <p className="muted">
          {NANO_BRAND_DISPLAY} / {NANO_MAX_BRAND_DISPLAY} / {GPT_IMAGE_2_LITE_BRAND_DISPLAY} / {GPT_IMAGE_2_MAX_BRAND_DISPLAY} + Midjourney V7 · 异步任务 · 缩略图预览 · 账号隔离历史 · API{" "}
          <span className="pill">{API_BASE}</span>
        </p>
      ) : null}

      {!user ? (
        <div className="card stack">
          <div className="row">
            <button type="button" className={tab === "login" ? "primary" : ""} onClick={() => setTab("login")}>
              登录
            </button>
            <button type="button" className={tab === "register" ? "primary" : ""} onClick={() => setTab("register")}>
              注册
            </button>
          </div>
          <form
            className="stack"
            onSubmit={(e) => {
              e.preventDefault();
              void onAuth();
            }}
          >
            <div className="stack">
              <label>邮箱</label>
              <input
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                autoComplete="username"
                disabled={authBusy}
              />
            </div>
            <div className="stack">
              <label>密码（至少 8 位）</label>
              <input
                type="password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                autoComplete="current-password"
                disabled={authBusy}
              />
            </div>
            <button type="submit" className="primary" disabled={authBusy}>
              {authBusy ? "处理中…" : tab === "login" ? "进入" : "注册并登录"}
            </button>
            <p className="muted" style={{ margin: 0, fontSize: 12 }}>
              首次使用请先点「注册」；登录失败请看下方红字。若提示无法连接，请核对上方 API 灰字与 uvicorn 的 <code>--port</code>（并在{" "}
              <code>frontend/.env.development</code> 设 <code>VITE_API_PORT</code> 后重启 dev）。在密码框按 Enter 也可提交。
            </p>
            {error ? <div style={{ color: "#ffb4b4" }}>{error}</div> : null}
          </form>
        </div>
      ) : (
        <div className="mj-pink-dashboard">
          <div className="mj-pink-dashboard__left">
          <div className="mj-pink-dashboard__user card row" style={{ justifyContent: "space-between" }}>
            <div>
              <div style={{ fontWeight: 600 }}>{user.email}</div>
            </div>
            <div className="row">
              <button type="button" onClick={() => void toggleQueuePause()}>
                {user.queue_paused ? "恢复队列" : "暂停队列"}
              </button>
              <button type="button" onClick={() => void refreshJobs()}>
                刷新列表
              </button>
              <button type="button" className="danger" onClick={logout}>
                退出
              </button>
            </div>
          </div>

          <div className="mj-pink-dashboard__sidebar">
            <div className="card stack">
            <h2 style={{ margin: 0, fontSize: 18 }}>新建任务</h2>
            <div className="stack form-selects-vertical">
              <div className="stack">
                <label>模型</label>
                <select value={provider} onChange={(e) => setProvider(e.target.value as Provider)}>
                  <option value="nano">{NANO_BRAND_DISPLAY}</option>
                  <option value="nano_max">{NANO_MAX_BRAND_DISPLAY}</option>
                  <option value="gpt_image_2">{GPT_IMAGE_2_LITE_BRAND_DISPLAY}</option>
                  <option value="gpt_image_2_max">{GPT_IMAGE_2_MAX_BRAND_DISPLAY}</option>
                  <option value="midjourney">Midjourney V7</option>
                </select>
              </div>
              <div className="stack">
                <label>模式</label>
                <select
                  value={jobType === "inpaint" && mjModalIntent === "zoom" ? "mj_expand" : jobType}
                  onChange={(e) => {
                    const v = e.target.value;
                    if (v === "mj_expand") {
                      setJobType("inpaint");
                      setMjModalIntent("zoom");
                      return;
                    }
                    setMjModalIntent("inpaint");
                    setJobType(v as JobType);
                  }}
                >
                  <option value="text_to_image">文生图</option>
                  <option value="image_to_image">{img2imgModeLabel(provider)}</option>
                  {provider === "midjourney" ? <option value="blend">混图</option> : null}
                  {provider === "midjourney" ? <option value="reverse_image">反推提示词</option> : null}
                  {provider === "midjourney" ? <option value="shorten">提示词精简</option> : null}
                  {/* Midjourney V7：下拉不展示局部重绘/扩图；从任务卡进入时保留 hidden option 以维持 select 值与提交 */}
                  {provider === "midjourney" && jobType === "inpaint" ? (
                    <option value={mjModalIntent === "zoom" ? "mj_expand" : "inpaint"} hidden>
                      {mjModalIntent === "zoom" ? "扩图" : "局部重绘"}
                    </option>
                  ) : null}
                </select>
              </div>
              {jobType !== "reverse_image" && jobType !== "shorten" ? (
                <div className="stack">
                  <label>宽高比</label>
                  <select value={aspect} onChange={(e) => setAspect(e.target.value)}>
                    {aspects.map((a) => (
                      <option key={a} value={a}>
                        {a}
                      </option>
                    ))}
                  </select>
                </div>
              ) : null}
              {provider === "nano" ||
              provider === "nano_max" ||
              provider === "gpt_image_2" ||
              provider === "gpt_image_2_max" ? (
                <div className="stack">
                  <label>分辨率</label>
                  <select
                    value={resolution}
                    onChange={(e) => setResolution(e.target.value as "1k" | "2k" | "4k")}
                  >
                    <option value="1k">1K</option>
                    <option value="2k">2K</option>
                    <option value="4k">4K</option>
                  </select>
                </div>
              ) : null}
            </div>

            {jobType === "blend" || jobType === "reverse_image" ? null : (
              <div className="stack">
                <label>
                  {provider === "midjourney" && jobType === "inpaint" && mjModalIntent === "zoom"
                    ? "提示词（可选）"
                    : "提示词"}
                </label>
                <textarea
                  ref={newTaskPromptRef}
                  value={prompt}
                  onChange={(e) => setPrompt(e.target.value)}
                  placeholder="描述画面…"
                />
              </div>
            )}

            {jobType !== "text_to_image" && jobType !== "shorten" ? (
              <div
                className="stack"
                ref={refUploadAreaRef}
                onMouseEnter={() => {
                  refUploadHoverRef.current = true;
                }}
                onMouseLeave={() => {
                  refUploadHoverRef.current = false;
                }}
              >
                <label>{refUploadFieldLabel(provider, jobType, mjModalIntent)}</label>
                <div
                  className={`dropzone${dragOver ? " drag" : ""}`}
                  role="group"
                  aria-label={`${refUploadFieldLabel(provider, jobType, mjModalIntent)}：拖到此处、选择图片、粘贴图片`}
                  onDragEnter={(e) => {
                    e.preventDefault();
                    e.stopPropagation();
                  }}
                  onDragOver={(e) => {
                    e.preventDefault();
                    e.dataTransfer.dropEffect = "copy";
                    setDragOver(true);
                  }}
                  onDragLeave={() => setDragOver(false)}
                  onDrop={(e) => {
                    e.preventDefault();
                    setDragOver(false);
                    const raw = e.dataTransfer.getData(GENIMG_REF_DRAG_MIME);
                    if (raw) {
                      void ingestDroppedGenimgRef(raw);
                      return;
                    }
                    if (e.dataTransfer.files?.length) void addFiles(e.dataTransfer.files);
                  }}
                  onClick={(e) => {
                    if (e.button !== 0) return;
                    const t = e.target as HTMLElement;
                    if (t.closest("button")) return;
                    fileRef.current?.click();
                  }}
                >
                  {uploadPreviewUrls.length > 0 ? (
                    <div className="dropzone-previews">
                      {uploadPreviewUrls.map((src, i) => (
                        <div key={`${uploadKeys[i] ?? i}-${i}`} className="dropzone-preview-cell">
                          <img
                            src={src}
                            alt=""
                            className="dropzone-preview-thumb"
                            onClick={(ev) => ev.stopPropagation()}
                          />
                          <button
                            type="button"
                            className="dropzone-preview-remove"
                            aria-label="移除此参考图"
                            title="移除"
                            onClick={(ev) => {
                              ev.preventDefault();
                              ev.stopPropagation();
                              removeRefUploadAt(i);
                            }}
                          >
                            <span aria-hidden>×</span>
                          </button>
                        </div>
                      ))}
                    </div>
                  ) : (
                    <span className="dropzone-hint">将图片拖到此处、选择图片、粘贴图片</span>
                  )}
                </div>
                <input
                  ref={fileRef}
                  type="file"
                  multiple
                  accept="image/*"
                  style={{ display: "none" }}
                  onChange={(e) => {
                    if (e.target.files) void addFiles(e.target.files);
                    e.target.value = "";
                  }}
                />
                {uploadKeys.length ? (
                  <div className="muted">
                    已选 {uploadKeys.length} 张：{uploadNames.join(", ")}
                    <button
                      type="button"
                      style={{ marginLeft: 10 }}
                      onClick={() => {
                        clearRefUploads();
                        if (provider === "midjourney" && jobType === "inpaint") {
                          setMjModalTaskId("");
                        }
                      }}
                    >
                      清空
                    </button>
                  </div>
                ) : null}
              </div>
            ) : null}

            <div className="stack">
              <button type="button" className="primary" style={{ width: "100%" }} onClick={() => void onSubmit()}>
                提交任务
              </button>
            </div>
            {error ? <div style={{ color: "#ffb4b4" }}>{error}</div> : null}
            </div>
            <div className="card mj-pink-sidebar-preview">
              <div className="mj-pink-dashboard__storage">
                <UserStorageSection
                  key={user.email}
                  userEmail={user.email}
                  summary={storageSummary}
                  variant="mj-pink"
                  onRefresh={() => void refreshJobs()}
                  manageOpen={mjStorageManageOpen}
                  onManageOpenChange={setMjStorageManageOpen}
                />
              </div>
              <MjSidebarStoragePreview
                items={storageSummary?.items ?? []}
                itemsTotal={storageSummary?.items_total ?? 0}
                onManage={() => setMjStorageManageOpen(true)}
                enableReferenceDrag={refDragEnabled}
              />
            </div>
          </div>
          </div>

          <div className="mj-pink-dashboard__tasks card mj-pink-tasks-panel">
            <h2 className="mj-pink-tasks-panel__title" style={{ margin: 0, fontSize: 18 }}>
              我的任务
            </h2>
            <div className="mj-pink-tasks-scroll">
              {tasksPanelJobs.length === 0 ? <div className="muted">暂无记录</div> : null}
              {tasksPanelJobs.map((j) => {
                const isMjReverse = j.provider === "midjourney" && j.job_type === "reverse_image";
                const isMjShorten = j.provider === "midjourney" && j.job_type === "shorten";
                const isMjTextPanel = isMjReverse || isMjShorten;
                const hasResultFile = jobHasResultFile(j);
                const galleryItems =
                  !isMjTextPanel && (j.status === "succeeded" || hasResultFile) ? mjGalleryItems(j) : [];
                const gn = galleryItems.length;
                const thumbOnlyGallery =
                  galleryItems.length > 0 && galleryItems.every((c) => c.assetId == null);
                // 与 Midjourney 任务卡一致：第一粒仅模型名；第二粒为像素（有成图用实际；未完成不展示）；第三粒为宽高比
                const dimLabel = jobTaskSizePillLabel(j);
                const progressPct = Math.round(j.progress * 100);
                /** 终态失败应立刻隐藏「加载」条；若后端已写 error_message 而状态尚未刷新，也视为失败展示（对齐其它模型观感） */
                const hasErr = Boolean((j.error_message ?? "").trim());
                const showProgressPill =
                  (j.status === "running" || j.status === "queued") && !hasErr;
                const showFailedOutcome =
                  j.status === "failed" || ((j.status === "running" || j.status === "queued") && hasErr);
                const modelBlockName =
                  j.provider === "midjourney"
                    ? "Midjourney V7"
                    : j.provider === "nano_max"
                      ? NANO_MAX_BRAND_DISPLAY
                      : j.provider === "gpt_image_2"
                        ? GPT_IMAGE_2_LITE_BRAND_DISPLAY
                      : j.provider === "gpt_image_2_max"
                        ? GPT_IMAGE_2_MAX_BRAND_DISPLAY
                        : NANO_BRAND_DISPLAY;
                const refKeys = j.payload?.upload_keys ?? [];
                const showRefThumbs =
                  refKeys.length > 0 &&
                  !isMjTextPanel &&
                  (j.job_type === "image_to_image" ||
                    j.job_type === "multi_image" ||
                    j.job_type === "reverse_image" ||
                    j.job_type === "blend" ||
                    j.job_type === "inpaint");
                const referenceThumbUrls: string[] = [];
                if (showRefThumbs) {
                  for (let i = 0; i < refKeys.length; i++) {
                    const u = withAssetAuth(jobReferenceUploadFileUrl(j.id, i));
                    if (u) referenceThumbUrls.push(u);
                  }
                }
                const reverseResultBase =
                  isMjTextPanel && j.result_text
                    ? mjDescribeResultTextForDisplay(j.result_text)
                    : (j.result_text ?? "");
                const reverseResultText = isMjShorten ? mjShortenStripAnalysisPrefix(reverseResultBase) : reverseResultBase;
                const describeVariants = isMjTextPanel
                  ? splitDescribeResultVariants(reverseResultText)
                  : [];
                const showMjModalQuick = !isMjTextPanel && jobSupportsMjSingleImageModalActions(j);
                const mjMetaPillsTrailing = showMjModalQuick ? (
                  <div className="mj-task-prompt-meta-quick" role="toolbar" aria-label="单图快捷操作">
                    <MjZoomQuickSlots
                      job={j}
                      disabled={mjChangeBusyId === j.id || mjSecondScaleBusyId === j.id}
                      setMjChangeBusyId={setMjChangeBusyId}
                      setError={setError}
                      refreshJobs={refreshJobs}
                    />
                    <button
                      type="button"
                      className="mj-task-prompt-quick-btn"
                      disabled={mjChangeBusyId === j.id || mjSecondScaleBusyId === j.id}
                      title="Vary (Subtle)"
                      onClick={() => void enqueueMjVaryStyleFromTask(j, "subtle")}
                    >
                      轻微变化
                    </button>
                    <button
                      type="button"
                      className="mj-task-prompt-quick-btn"
                      disabled={mjChangeBusyId === j.id || mjSecondScaleBusyId === j.id}
                      title="Vary (Strong)"
                      onClick={() => void enqueueMjVaryStyleFromTask(j, "strong")}
                    >
                      强烈变化
                    </button>
                    <button
                      type="button"
                      className="mj-task-prompt-quick-btn"
                      disabled={mjChangeBusyId === j.id || mjSecondScaleBusyId === j.id}
                      onClick={() => void openMjInpaintLightboxFromTask(j)}
                    >
                      局部变化
                    </button>
                    <MjPanExpandMenu
                      job={j}
                      disabled={mjChangeBusyId === j.id || mjSecondScaleBusyId === j.id}
                      setMjChangeBusyId={setMjChangeBusyId}
                      setError={setError}
                      refreshJobs={refreshJobs}
                    />
                    {jobSupportsMjSecondScale(j) ? (
                      <MjMjSecondScaleToolbar
                        embedded
                        job={j}
                        disabled={mjSecondScaleBusyId === j.id}
                        onPick={(o) => void enqueueMjSecondScaleFromTask(j, o)}
                      />
                    ) : null}
                  </div>
                ) : undefined;
                return (
                  <div key={j.id} className="job mj-job-card">
                    <div className="mj-job-layout mj-job-layout--mj">
                      <div className="mj-job-media-column">
                        <MjTaskPromptBlock
                          text={mjJobCardPromptText(j)}
                          onUsePrompt={() => setPrompt(mjJobCardPromptText(j))}
                          modelName={modelBlockName}
                          sizeLabel={dimLabel}
                          aspectRatio={j.aspect_ratio}
                          referenceThumbUrls={referenceThumbUrls.length ? referenceThumbUrls : undefined}
                          onReferenceThumbClick={(url, slot) =>
                            void ingestReferenceThumbUrl(url, `from-task-${j.id}-ref-${slot}`, { sourceJobId: j.id })
                          }
                          metaPillsMode={isMjTextPanel ? "model_only" : "full"}
                          mjChangeBar={
                            jobSupportsMjChangeBar(j) ? (
                              <MjMjChangeToolbar
                                disabled={mjChangeBusyId === j.id}
                                onUpscale={(ix) => void enqueueMjChangeFromTask(j, "UPSCALE", ix)}
                                onVariation={(ix) => void enqueueMjChangeFromTask(j, "VARIATION", ix)}
                                onReroll={() => void enqueueMjChangeFromTask(j, "REROLL")}
                              />
                            ) : undefined
                          }
                          mjSecondScaleBar={
                            showMjModalQuick
                              ? undefined
                              : jobSupportsMjSecondScale(j)
                                ? (
                                    <MjMjSecondScaleToolbar
                                      job={j}
                                      disabled={mjSecondScaleBusyId === j.id}
                                      onPick={(o) => void enqueueMjSecondScaleFromTask(j, o)}
                                    />
                                  )
                                : undefined
                          }
                          metaPillsTrailing={mjMetaPillsTrailing}
                        />
                        <div
                          className={
                            isMjTextPanel
                              ? "mj-preview-with-progress mj-preview-with-progress--text-only"
                              : "mj-preview-with-progress"
                          }
                        >
                          {showFailedOutcome ? (
                            <div className="mj-job-outcome-badge mj-job-outcome-badge--failed" role="status">
                              生成失败
                            </div>
                          ) : null}
                          {j.status === "cancelled" ? (
                            <div className="mj-job-outcome-badge mj-job-outcome-badge--cancelled" role="status">
                              已取消
                            </div>
                          ) : null}
                          {showProgressPill && isMjTextPanel ? (
                            <div
                              className="mj-progress-flow mj-text-panel-progress-flow--task"
                              role="progressbar"
                              aria-valuenow={progressPct}
                              aria-valuemin={0}
                              aria-valuemax={100}
                              aria-valuetext={`${progressPct}% 加载`}
                              aria-label={`${isMjShorten ? "精简" : "反推"}进度 ${progressPct}%`}
                            >
                              <div
                                className="mj-progress-flow-fill"
                                style={{ width: `${Math.min(100, Math.max(1, progressPct))}%` }}
                              />
                              <div className="mj-progress-flow-label">{progressPct}% 加载</div>
                            </div>
                          ) : showProgressPill ? (
                            <div
                              className="mj-progress-badge"
                              role="progressbar"
                              aria-valuenow={progressPct}
                              aria-valuemin={0}
                              aria-valuemax={100}
                              aria-label={`${progressPct}% 加载`}
                            >
                              {progressPct}% 加载
                            </div>
                          ) : null}
                          {!isMjTextPanel ? (
                            <div
                              className="mj-pink-gallery-preview"
                              aria-label={gn === 0 ? "暂无预览图" : `生成图（${gn} 张）`}
                            >
                              <MjGalleryPreview
                                key={j.id}
                                jobId={j.id}
                                items={galleryItems}
                                assetActions={{ onDeleted: () => void refreshJobs() }}
                                emptyJobActions={
                                  galleryItems.length === 0
                                    ? {
                                        onDeleted: () => void refreshJobs(),
                                        ...(j.status === "queued" || j.status === "running"
                                          ? {
                                              onCancel: async () => {
                                                await cancelJob(j.id);
                                                await refreshJobs();
                                              },
                                            }
                                          : {}),
                                        ...(j.status === "failed" || j.status === "cancelled"
                                          ? {
                                              onRetry: async () => {
                                                await resubmitJob(j.id);
                                                await refreshJobs();
                                              },
                                            }
                                          : {}),
                                      }
                                    : undefined
                                }
                                thumbOnlyJobDelete={
                                  thumbOnlyGallery ? { onDeleted: () => void refreshJobs() } : undefined
                                }
                                enableReferenceDrag={refDragEnabled}
                                enableLightboxInpaintBrush={jobSupportsMjSingleImageModalActions(j)}
                                onLightboxInpaintApply={(files) => void beginMjInpaintFromTask(j, files)}
                                onLightboxInpaintSubmit={(payload) => void submitMjInpaintFromLightbox(j, payload)}
                                inpaintToolbarLaunch={
                                  mjInpaintToolbarLaunch?.jobId === j.id
                                    ? {
                                        launchKey: mjInpaintToolbarLaunch.launchKey,
                                        url: mjInpaintToolbarLaunch.url,
                                        alt: mjInpaintToolbarLaunch.alt,
                                        defaultPrompt: mjInpaintToolbarLaunch.defaultPrompt,
                                      }
                                    : null
                                }
                                onInpaintToolbarLightboxClose={() => {
                                  setMjInpaintToolbarLaunch((p) => (p?.jobId === j.id ? null : p));
                                }}
                              />
                            </div>
                          ) : null}
                        </div>
                        {isMjTextPanel && !reverseResultText.trim() && (j.status === "queued" || j.status === "running") ? (
                          <div className="mj-describe-result-actions mj-describe-result-actions--mj-text" style={{ marginTop: 8 }}>
                            <button
                              type="button"
                              className="mj-task-prompt-copy-item"
                              onClick={() =>
                                void (async () => {
                                  if (
                                    !window.confirm(
                                      "确定删除这条任务吗？排队或进行中的任务将不再执行；若已有成图将一并从存储中移除。",
                                    )
                                  )
                                    return;
                                  try {
                                    await deleteJob(j.id);
                                    await refreshJobs();
                                  } catch (err) {
                                    window.alert(err instanceof Error ? err.message : String(err));
                                  }
                                })()
                              }
                            >
                              删除
                            </button>
                            <button
                              type="button"
                              className="mj-task-prompt-copy-item"
                              title="取消该任务（已进入上游的请求可能仍会完成）"
                              onClick={() =>
                                void (async () => {
                                  if (!window.confirm("确定取消该生成任务吗？")) return;
                                  try {
                                    await cancelJob(j.id);
                                    await refreshJobs();
                                  } catch (err) {
                                    window.alert(err instanceof Error ? err.message : String(err));
                                  }
                                })()
                              }
                            >
                              取消
                            </button>
                          </div>
                        ) : null}
                        {isMjTextPanel && !reverseResultText.trim() && (j.status === "failed" || j.status === "cancelled") ? (
                          <div className="mj-describe-result-actions mj-describe-result-actions--mj-text" style={{ marginTop: 8 }}>
                            <button
                              type="button"
                              className="mj-task-prompt-copy-item"
                              onClick={() =>
                                void (async () => {
                                  if (
                                    !window.confirm(
                                      "确定删除这条任务吗？排队或进行中的任务将不再执行；若已有成图将一并从存储中移除。",
                                    )
                                  )
                                    return;
                                  try {
                                    await deleteJob(j.id);
                                    await refreshJobs();
                                  } catch (err) {
                                    window.alert(err instanceof Error ? err.message : String(err));
                                  }
                                })()
                              }
                            >
                              删除
                            </button>
                            <button
                              type="button"
                              className="mj-task-prompt-copy-item"
                              title="复制参数重新入队"
                              onClick={() =>
                                void (async () => {
                                  try {
                                    await resubmitJob(j.id);
                                    await refreshJobs();
                                  } catch (err) {
                                    window.alert(err instanceof Error ? err.message : String(err));
                                  }
                                })()
                              }
                            >
                              重试
                            </button>
                          </div>
                        ) : null}
                        {reverseResultText ? (
                          <div className="mj-describe-result-wrap" style={{ marginTop: 10 }}>
                            <div className="muted">{isMjShorten ? "精简结果" : "反推结果"}</div>
                            <pre className="mj-describe-result-pre" style={{ whiteSpace: "pre-wrap", margin: "6px 0 0" }}>
                              {reverseResultText}
                            </pre>
                            <div
                              className={
                                isMjTextPanel
                                  ? "mj-describe-result-actions mj-describe-result-actions--mj-text"
                                  : "mj-describe-result-actions"
                              }
                            >
                              {isMjTextPanel ? (
                                <>
                                  <button
                                    type="button"
                                    className="mj-task-prompt-copy-item"
                                    aria-label="删除该任务记录"
                                    onClick={() =>
                                      void (async () => {
                                        if (
                                          !window.confirm(
                                            "确定删除这条任务吗？排队或进行中的任务将不再执行；若已有成图将一并从存储中移除。",
                                          )
                                        )
                                          return;
                                        try {
                                          await deleteJob(j.id);
                                          await refreshJobs();
                                        } catch (err) {
                                          window.alert(err instanceof Error ? err.message : String(err));
                                        }
                                      })()
                                    }
                                  >
                                    删除
                                  </button>
                                  <div className="mj-describe-result-actions__tail">
                                    {describeVariants.map((variant, i) => {
                                      const v = variant.trim();
                                      const label = `提示词${i + 1}`;
                                      return (
                                        <button
                                          key={`describe-prompt-${i + 1}`}
                                          type="button"
                                          className="mj-task-prompt-copy-item"
                                          disabled={!v}
                                          title={v ? (v.length > 160 ? `${v.slice(0, 160)}…` : v) : undefined}
                                          onClick={() => {
                                            if (!v) return;
                                            setPrompt(v);
                                            void navigator.clipboard.writeText(v);
                                          }}
                                        >
                                          <IconUsePrompt />
                                          {label}
                                        </button>
                                      );
                                    })}
                                    {j.status === "queued" || j.status === "running" ? (
                                      <button
                                        type="button"
                                        className="mj-task-prompt-copy-item"
                                        title="取消该任务（已进入上游的请求可能仍会完成）"
                                        onClick={() =>
                                          void (async () => {
                                            if (!window.confirm("确定取消该生成任务吗？")) return;
                                            try {
                                              await cancelJob(j.id);
                                              await refreshJobs();
                                            } catch (err) {
                                              window.alert(err instanceof Error ? err.message : String(err));
                                            }
                                          })()
                                        }
                                      >
                                        取消
                                      </button>
                                    ) : null}
                                    {j.status === "failed" || j.status === "cancelled" ? (
                                      <button
                                        type="button"
                                        className="mj-task-prompt-copy-item"
                                        title="复制参数重新入队"
                                        onClick={() =>
                                          void (async () => {
                                            try {
                                              await resubmitJob(j.id);
                                              await refreshJobs();
                                            } catch (err) {
                                              window.alert(err instanceof Error ? err.message : String(err));
                                            }
                                          })()
                                        }
                                      >
                                        重试
                                      </button>
                                    ) : null}
                                    <button
                                      type="button"
                                      className="mj-task-prompt-copy-item"
                                      onClick={() =>
                                        void navigator.clipboard.writeText(mjDescribeClipboardAllCleaned(reverseResultText))
                                      }
                                    >
                                      <IconCopy />
                                      复制
                                    </button>
                                  </div>
                                </>
                              ) : (
                                <>
                                  <button
                                    type="button"
                                    className="mj-task-prompt-copy-item"
                                    disabled={!reverseResultText.trim()}
                                    onClick={() => {
                                      const t = reverseResultText.trim();
                                      if (!t) return;
                                      setPrompt(t);
                                      void navigator.clipboard.writeText(mjDescribeClipboardAllCleaned(reverseResultText));
                                    }}
                                  >
                                    <IconUsePrompt />
                                    反推提示词一致
                                  </button>
                                  <button
                                    type="button"
                                    className="mj-task-prompt-copy-item"
                                    onClick={() =>
                                      void navigator.clipboard.writeText(mjDescribeClipboardAllCleaned(reverseResultText))
                                    }
                                  >
                                    <IconCopy />
                                    复制
                                  </button>
                                </>
                              )}
                            </div>
                          </div>
                        ) : null}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
