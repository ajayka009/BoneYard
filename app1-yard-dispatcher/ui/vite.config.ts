import { defineConfig } from "vite";

// App 1 panel bundle. The Core_Engine mounts `dist/` under `/app/` (13.5) and reads the
// `panels` export of `panels.js` to place each custom element in a shell slot. `public/` is
// copied as-is, so `public/theme.css` becomes `dist/theme.css` (served as the theme). Lit is
// bundled into the panel module because the shell page has no import map.
export default defineConfig({
  publicDir: "public",
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: true,
    target: "es2022",
    lib: {
      entry: "src/panels.ts",
      formats: ["es"],
      fileName: () => "panels.js",
    },
  },
});
