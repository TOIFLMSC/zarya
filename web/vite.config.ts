import { defineConfig } from "vite";

export default defineConfig(({ mode }) => ({
  build:
    mode === "portal"
      ? {
          outDir: "dist/portal",
          rollupOptions: { input: "portal.html" },
        }
      : {},
  server: {
    port: 5173,
    strictPort: true,
    proxy: {
      "/api": { target: "http://127.0.0.1:8787", changeOrigin: true },
      "/healthz": { target: "http://127.0.0.1:8787", changeOrigin: true },
    },
  },
}));
