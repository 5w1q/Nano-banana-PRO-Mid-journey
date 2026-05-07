/// <reference types="vite/client" />

interface ImportMetaEnv {
  readonly VITE_API_BASE?: string;
  /** 与 uvicorn --port 一致；8000 被占用时设为 8001 等 */
  readonly VITE_API_PORT?: string;
  /** Vite dev server 端口，默认由 vite.config 决定 */
  readonly VITE_DEV_PORT?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
