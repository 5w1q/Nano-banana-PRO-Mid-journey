import react from "@vitejs/plugin-react";
import { defineConfig, loadEnv } from "vite";

export default defineConfig(({ mode }) => {
  const env = loadEnv(mode, process.cwd(), "");
  const apiPort = env.VITE_API_PORT || "8001";
  const devPort = parseInt(env.VITE_DEV_PORT || "5176", 10);

  return {
    plugins: [react()],
    server: {
      // 仅绑 ::1 时，部分环境用 http://127.0.0.1:端口 会连不到 Vite，看起来像「改了代码没生效」
      host: true,
      port: devPort,
      strictPort: false,
      // 仅用于 <img src="/api/jobs/.../file"> 等同源相对地址；fetch/SSE 在 dev 下见 src/api.ts（VITE_API_PORT / VITE_API_BASE）
      proxy: {
        "/api": {
          target: `http://127.0.0.1:${apiPort}`,
          changeOrigin: true,
          rewrite: (p) => p.replace(/^\/api/, ""),
        },
      },
    },
  };
});
