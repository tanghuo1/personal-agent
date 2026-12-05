// Standalone vitest config for the B00 reproductions. Lives outside the
// product tree so no product files are touched; it reuses desktop/web's
// installed React/plugin so the test can render the real App component.
import { defineConfig } from "../../desktop/web/node_modules/vitest/dist/config.js";
import react from "../../desktop/web/node_modules/@vitejs/plugin-react/dist/index.js";
import { fileURLToPath } from "node:url";
import path from "node:path";

const here = path.dirname(fileURLToPath(import.meta.url));
const web = path.resolve(here, "../../desktop/web");

export default defineConfig({
  root: here,
  plugins: [react()],
  resolve: {
    alias: [
      { find: /^react$/, replacement: path.join(web, "node_modules/react/index.js") },
      { find: /^react\/jsx-runtime$/, replacement: path.join(web, "node_modules/react/jsx-runtime.js") },
      { find: /^react\/jsx-dev-runtime$/, replacement: path.join(web, "node_modules/react/jsx-dev-runtime.js") },
      { find: /^react-dom$/, replacement: path.join(web, "node_modules/react-dom/index.js") },
      { find: /^react-dom\/client$/, replacement: path.join(web, "node_modules/react-dom/client.js") },
    ],
  },
  test: {
    environment: "jsdom",
    include: ["*.test.tsx"],
    globals: true,
    testTimeout: 15000,
  },
});
