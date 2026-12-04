import { defineConfig, loadEnv } from "vite";
import react from "@vitejs/plugin-react";

// base 用相对路径，Electron 打包后可从静态目录直接加载。
export default defineConfig(({ command, mode }) => {
  // 只有 dev server 才注入 mock 默认值；生产构建必须留空，
  // 否则 shell 注入 / localStorage 会被 VITE_WS_URL 抢先覆盖。
  // vitest 也走 serve 命令，但注入默认值会让连接解析测试失真，故排除 test 模式。
  const env = loadEnv(mode, ".", "");
  const isDev = command === "serve" && mode !== "test";
  const wsUrl = env.VITE_WS_URL || (isDev ? "ws://127.0.0.1:8765/ws" : undefined);
  const token = env.VITE_PA_TOKEN || (isDev ? "dev-token" : undefined);

  const define: Record<string, string> = {};
  if (wsUrl) define["import.meta.env.VITE_WS_URL"] = JSON.stringify(wsUrl);
  if (token) define["import.meta.env.VITE_PA_TOKEN"] = JSON.stringify(token);

  return {
    plugins: [react()],
    base: "./",
    define,
    server: {
      port: 5173,
      strictPort: true,
      proxy: {
        "/api": {
          target: (wsUrl ?? "http://127.0.0.1:8765").replace(/^ws/, "http"),
          changeOrigin: true,
        },
      },
    },
  };
});
