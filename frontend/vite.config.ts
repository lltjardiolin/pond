import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  build: { sourcemap: false, assetsInlineLimit: 0 },
  server: {
    port: 5173,
    proxy: { "/api": "http://127.0.0.1:9140", "/healthz": "http://127.0.0.1:9140" },
  },
});
