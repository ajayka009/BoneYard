/// <reference types="vitest/config" />
import { defineConfig } from "vite";

// Library build of the core Dashboard web components. The Dashboard server (task 10.3) mounts
// `dist/` as static files; `public/index.html` is copied there as the split-screen shell page.
// `lit` is bundled so the page needs no import map; app panel modules (served under `/app/`)
// define their own custom elements and receive data through properties.
export default defineConfig({
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: true,
    target: "es2022",
    lib: {
      entry: "src/index.ts",
      formats: ["es"],
      fileName: () => "boneyard-ui.js",
    },
  },
  test: {
    environment: "happy-dom",
    globals: true,
    include: ["test/**/*.test.ts"],
  },
});
