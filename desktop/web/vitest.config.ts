import { defineConfig } from "vitest/config";

// 只需 DOM 环境：DOMPurify 依赖 window/document；组件测试用 .test.tsx。
export default defineConfig({
  test: {
    environment: "jsdom",
    include: ["src/**/*.test.{ts,tsx}"],
  },
});
