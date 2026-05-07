/** 生产/预览走同源 /api；本地 dev 默认直连后端，避免 Vite 代理对长连 SSE 与 reload 时 ECONNRESET */
function defaultApiBase(): string {
  const fromEnv = (import.meta.env.VITE_API_BASE as string | undefined)?.trim();
  if (fromEnv) return fromEnv.replace(/\/$/, "");
  if (!import.meta.env.DEV) return "/api";
  if (typeof window === "undefined") return "/api";
  const { protocol, hostname } = window.location;
  const port = (import.meta.env.VITE_API_PORT as string | undefined)?.trim() || "8001";
  // Windows 上 localhost 常解析为 ::1，uvicorn --host 0.0.0.0 仅 IPv4 时会出现请求挂起、Network 里仅「Provisional headers」
  const apiHost = hostname === "localhost" ? "127.0.0.1" : hostname;
  return `${protocol}//${apiHost}:${port}`;
}

const API_BASE = defaultApiBase();

/**
 * 后端 `download_url` 形如 `/api/jobs/{id}/assets/{aid}/file`（便于走 Vite 的 `/api` 代理）。
 * 当 `API_BASE` 为绝对 URL（本地直连后端）时，`<img src="/api/...">` 仍会指向**页面源站**（如 :5176），
 * 若代理未命中或与直连混用，会出现「任务已成功、列表有缩略图地址但图不显示」。
 * 此处去掉 `/api` 前缀并拼到 `API_BASE`，使图片与 `fetch` 一样直连 FastAPI 的 `/jobs/...`。
 */
export function resolveMediaUrl(path: string | null): string | null {
  if (!path) return null;
  if (API_BASE.startsWith("http") && path.startsWith("/api/")) {
    return `${API_BASE.replace(/\/$/, "")}${path.replace(/^\/api/, "")}`;
  }
  return path;
}

/** 任务参考图（与 ``payload.upload_keys`` 顺序一致）；需经 ``resolveMediaUrl`` / 鉴权 query 后用于 ``<img src>`` */
export function jobReferenceUploadFileUrl(jobId: number, slot: number): string {
  return `/api/jobs/${jobId}/reference-uploads/${slot}/file`;
}

export type Provider = "nano" | "nano_max" | "midjourney" | "gpt_image_2" | "gpt_image_2_max";
export type JobType =
  | "text_to_image"
  | "image_to_image"
  | "multi_image"
  | "reverse_image"
  | "blend"
  | "shorten"
  | "inpaint"
  | "mj_change";
export type JobStatus = "queued" | "running" | "succeeded" | "failed" | "cancelled" | "paused";

export type JobAsset = {
  id: number;
  kind: string;
  storage_key: string;
  mime: string;
  width: number | null;
  height: number | null;
  bytes_size: number | null;
  download_url: string | null;
};

export type Job = {
  id: number;
  provider: Provider;
  job_type: JobType;
  status: JobStatus;
  progress: number;
  /** Midjourney Lcon 上游任务 id（轮询 / Change 等）；其它提供方可能为 null */
  external_job_id: string | null;
  prompt_original: string | null;
  prompt_submitted: string | null;
  optimize_prompt: boolean;
  aspect_ratio: string | null;
  resolution: string | null;
  actual_width: number | null;
  actual_height: number | null;
  result_text: string | null;
  error_message: string | null;
  payload: {
    upload_keys?: string[];
    mj_modal_task_id?: string;
    mj_modal_intent?: "inpaint" | "zoom";
    mj_change_task_id?: string;
    mj_change_action?: string;
    mj_change_index?: number;
    mj_change_custom_id?: string;
    mj_custom_zoom_value?: number;
    mj_pan_direction?: "left" | "right" | "up" | "down";
  };
  created_at: string;
  updated_at: string;
  assets: JobAsset[];
};

function authHeader(): HeadersInit {
  const t = localStorage.getItem("token");
  return t ? { Authorization: `Bearer ${t}` } : {};
}

function _isAbortError(e: unknown): boolean {
  if (e instanceof Error && e.name === "AbortError") return true;
  return typeof DOMException !== "undefined" && e instanceof DOMException && e.name === "AbortError";
}

/** 包装 fetch：连接被拒/超时等给出可操作的提示（常见于 API 端口与 VITE_API_PORT 不一致） */
async function apiFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init);
  } catch (e) {
    if (_isAbortError(e)) {
      throw new Error(
        "请求超时或已中断。若发生在登录：多为后端连数据库卡住，请检查 backend/.env 的 DATABASE_URL 与数据库是否可达。",
      );
    }
    const m = e instanceof Error ? e.message : String(e);
    throw new Error(
      `无法连接后端 ${String(input)}（${m}）。请确认：① uvicorn 已启动；② 页面灰字 API 地址与后端端口一致（默认 8001；不一致时在 frontend/.env.development 设 VITE_API_PORT 并重启 npm run dev）。`,
    );
  }
}

function _detailFromErrorBody(text: string): string {
  const raw = text.trim() || "请求失败";
  if (!raw.startsWith("{")) return raw;
  try {
    const j = JSON.parse(raw) as { detail?: unknown };
    if (typeof j.detail === "string") return j.detail;
    if (Array.isArray(j.detail))
      return j.detail.map((x: { msg?: string }) => (typeof x?.msg === "string" ? x.msg : JSON.stringify(x))).join("; ");
  } catch {
    /* ignore */
  }
  return raw;
}

async function parse<T>(r: Response): Promise<T> {
  const text = await r.text();
  if (!r.ok) {
    throw new Error(_detailFromErrorBody(text || r.statusText));
  }
  if (!text) return undefined as T;
  return JSON.parse(text) as T;
}

const AUTH_FETCH_MS = 30_000;

export async function login(email: string, password: string) {
  const ctrl = new AbortController();
  const t = window.setTimeout(() => ctrl.abort(), AUTH_FETCH_MS);
  try {
    const r = await apiFetch(`${API_BASE}/auth/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
      signal: ctrl.signal,
    });
    return parse<{ access_token: string }>(r);
  } finally {
    clearTimeout(t);
  }
}

export async function register(email: string, password: string) {
  const ctrl = new AbortController();
  const t = window.setTimeout(() => ctrl.abort(), AUTH_FETCH_MS);
  try {
    const r = await apiFetch(`${API_BASE}/auth/register`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email, password }),
      signal: ctrl.signal,
    });
    return parse<{ id: number; email: string; queue_paused: boolean }>(r);
  } finally {
    clearTimeout(t);
  }
}

export async function me() {
  const r = await apiFetch(`${API_BASE}/users/me`, { headers: authHeader() });
  return parse<{ id: number; email: string; queue_paused: boolean }>(r);
}

export async function setQueuePaused(paused: boolean) {
  const r = await apiFetch(`${API_BASE}/users/me/queue`, {
    method: "PATCH",
    headers: { ...authHeader(), "Content-Type": "application/json" },
    body: JSON.stringify({ paused }),
  });
  return parse<{ queue_paused: boolean }>(r);
}

export async function uploadFile(file: File) {
  const fd = new FormData();
  fd.append("file", file);
  const r = await apiFetch(`${API_BASE}/uploads`, {
    method: "POST",
    headers: authHeader(),
    body: fd,
  });
  return parse<{ key: string; width: number | null; height: number | null; mime: string }>(r);
}

export async function createJob(body: Record<string, unknown>) {
  const r = await apiFetch(`${API_BASE}/jobs`, {
    method: "POST",
    headers: { ...authHeader(), "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return parse<Job>(r);
}

export type MjFollowupScaleOption = {
  tier: "2k" | "4k";
  label: string;
  custom_id: string;
  /** false：两枚为并列变体（如 Subtle/Creative），非真实 2K→4K 分辨率语义 */
  tier_is_literal_resolution?: boolean;
};

export async function fetchMjFollowupScaleOptions(jobId: number): Promise<{ options: MjFollowupScaleOption[] }> {
  const r = await apiFetch(`${API_BASE}/jobs/${jobId}/mj-followup-scale-options`, {
    headers: authHeader(),
    cache: "no-store",
  });
  return parse<{ options: MjFollowupScaleOption[] }>(r);
}

export async function fetchMjZoomOutCustomId(
  jobId: number,
): Promise<{ custom_id: string | null; label: string | null }> {
  const r = await apiFetch(`${API_BASE}/jobs/${jobId}/mj-zoom-out-custom-id`, {
    headers: authHeader(),
    cache: "no-store",
  });
  return parse<{ custom_id: string | null; label: string | null }>(r);
}

export type MjVaryStyleSlot = { custom_id: string; label: string };

export async function fetchMjVaryStyleOptions(jobId: number): Promise<{
  subtle: MjVaryStyleSlot | null;
  strong: MjVaryStyleSlot | null;
}> {
  const r = await apiFetch(`${API_BASE}/jobs/${jobId}/mj-vary-style-options`, {
    headers: authHeader(),
    cache: "no-store",
  });
  return parse<{ subtle: MjVaryStyleSlot | null; strong: MjVaryStyleSlot | null }>(r);
}

export type MjZoomQuickOptions = {
  zoom_out_2x: MjVaryStyleSlot | null;
  zoom_out_1_5x: MjVaryStyleSlot | null;
  custom_zoom: MjVaryStyleSlot | null;
};

export async function fetchMjZoomQuickOptions(jobId: number): Promise<MjZoomQuickOptions> {
  const r = await apiFetch(`${API_BASE}/jobs/${jobId}/mj-zoom-quick-options`, {
    headers: authHeader(),
    cache: "no-store",
  });
  return parse<MjZoomQuickOptions>(r);
}

export type MjPanOptions = {
  left: MjVaryStyleSlot | null;
  right: MjVaryStyleSlot | null;
  up: MjVaryStyleSlot | null;
  down: MjVaryStyleSlot | null;
};

export async function fetchMjPanOptions(jobId: number): Promise<MjPanOptions> {
  const r = await apiFetch(`${API_BASE}/jobs/${jobId}/mj-pan-options`, {
    headers: authHeader(),
    cache: "no-store",
  });
  return parse<MjPanOptions>(r);
}

export async function listJobs(opts?: { limit?: number; offset?: number }) {
  const limit = Math.min(200, Math.max(1, opts?.limit ?? 200));
  const offset = Math.max(0, opts?.offset ?? 0);
  const q = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  const r = await apiFetch(`${API_BASE}/jobs?${q}`, {
    headers: authHeader(),
    cache: "no-store",
  });
  return parse<Job[]>(r);
}

export async function enqueueIfQueued(id: number) {
  const r = await apiFetch(`${API_BASE}/jobs/${id}/enqueue-if-queued`, { method: "POST", headers: authHeader() });
  return parse<Job>(r);
}

export async function cancelJob(id: number) {
  const r = await apiFetch(`${API_BASE}/jobs/${id}/cancel`, { method: "POST", headers: authHeader() });
  return parse<Job>(r);
}

export async function deleteJob(id: number) {
  const r = await apiFetch(`${API_BASE}/jobs/${id}`, { method: "DELETE", headers: authHeader() });
  if (!r.ok) throw new Error(_detailFromErrorBody(await r.text()));
}

export async function resubmitJob(id: number) {
  const r = await apiFetch(`${API_BASE}/jobs/from/${id}`, { method: "POST", headers: authHeader() });
  return parse<Job>(r);
}

export function streamUrl() {
  const t = localStorage.getItem("token");
  return `${API_BASE}/events/stream?token=${encodeURIComponent(t ?? "")}`;
}

export type HealthPayload = {
  ok: boolean;
  env_file: string;
  /** 后端 provider_mode_nano / provider_mode_mj，mock 时为占位图非真实上游 */
  providers?: { nano: string; nano_max?: string; midjourney: string; gpt_image_2?: string; gpt_image_2_max?: string };
  alerts?: string[];
  celery_effective?: {
    broker_from_os_environ: boolean;
    result_backend_from_os_environ: boolean;
    settings_broker: string;
    celery_app_broker: string;
  };
  celery_broker_queue: { queue: string; depth: number | null; ok: boolean; error: string };
  redis_app: { ok: boolean; target: string; error: string };
  redis_celery_broker: { ok: boolean; target: string; error: string };
  redis_celery_result: { ok: boolean; target: string; error: string };
  database: { ok: boolean; error: string };
  s3_bucket: { ok: boolean; bucket: string; endpoint: string; error: string };
  hints: string;
};

export async function fetchHealth(): Promise<HealthPayload> {
  const r = await apiFetch(`${API_BASE}/health`);
  if (!r.ok) throw new Error(_detailFromErrorBody(await r.text()));
  return r.json() as Promise<HealthPayload>;
}

export type StorageImageItem = {
  job_id: number;
  asset_id: number;
  mime: string;
  width: number | null;
  height: number | null;
  bytes_result: number;
  bytes_thumb: number;
  bytes_total: number;
  created_at: string;
  download_url: string;
  /** 列表展示用；旧后端可能缺失，此时前端回退 download_url */
  thumb_download_url?: string;
  provider?: string;
  job_type?: string;
  prompt_text?: string | null;
  resolution?: string | null;
  aspect_ratio?: string | null;
};

export type StorageSummary = {
  quota_bytes: number;
  used_bytes: number;
  used_ratio: number;
  items: StorageImageItem[];
  items_total: number;
  offset: number;
  limit: number;
  has_more: boolean;
};

const STORAGE_PAGE_DEFAULT = 48;

export async function fetchStoragePage(opts?: { limit?: number; offset?: number }): Promise<StorageSummary> {
  const limit = opts?.limit ?? STORAGE_PAGE_DEFAULT;
  const offset = Math.max(0, opts?.offset ?? 0);
  const q = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  const r = await apiFetch(`${API_BASE}/storage?${q}`, {
    headers: authHeader(),
    cache: "no-store",
  });
  return parse<StorageSummary>(r);
}

export async function deleteStoredAsset(assetId: number): Promise<void> {
  const r = await apiFetch(`${API_BASE}/storage/assets/${assetId}`, {
    method: "DELETE",
    headers: authHeader(),
  });
  if (!r.ok) throw new Error(_detailFromErrorBody(await r.text()));
}

/** 下载地址去掉 ?token=，避免与 Authorization 重复；相对路径用当前页作 base */
function stripUrlTokenParam(url: string): string {
  try {
    const base = typeof window !== "undefined" ? window.location.origin : "http://localhost";
    const u = url.startsWith("http") ? new URL(url) : new URL(url, base);
    u.searchParams.delete("token");
    const s = u.toString();
    return s.endsWith("?") ? s.slice(0, -1) : s;
  } catch {
    return url;
  }
}

/**
 * 拉取成图等二进制（走 apiFetch：连接被拒/ CORS 等会抛出带说明的 Error）。
 * 使用 Authorization；<img> 仍可用 withAssetAuth 的 ?token=。
 */
export async function fetchMediaBlob(assetUrl: string): Promise<Blob> {
  const clean = stripUrlTokenParam(assetUrl);
  const r = await apiFetch(clean, {
    headers: authHeader(),
    cache: "no-store",
  });
  if (!r.ok) {
    const txt = await r.text().catch(() => "");
    throw new Error(_detailFromErrorBody(txt) || `下载失败 HTTP ${r.status}`);
  }
  return r.blob();
}

export { API_BASE };
