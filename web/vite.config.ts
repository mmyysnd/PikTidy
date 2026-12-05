import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

const apiTarget = process.env.PIKTIDY_API_URL ?? "http://127.0.0.1:8090";

export default defineConfig({
  plugins: [react()],
  server: {
    port: 5174,
    strictPort: true,
    proxy: {
      "/api": { target: apiTarget, changeOrigin: false },
      "/healthz": { target: apiTarget, changeOrigin: false },
    },
  },
  build: { target: "es2022", sourcemap: false },
});
