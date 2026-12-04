import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// base 用相对路径，Electron 打包后可从静态目录直接加载。
export default defineConfig({
  plugins: [react()],
  base: "./",
  server: {
    port: 5173,
  },
});
