import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { PRODUCT_ID } from "./src/config";

// 各产品保持独立端口，避免多仓联调时将用户会话发送到错误的后端。
const ports: Record<string, number> = {
  agentsafety: 8611,
  conversations: 8612,
  evals: 8613,
  harness: 8614,
  gateway: 8615,
  advisor: 8616,
  studio: 8617,
  assets: 8618,
  clips: 8619,
  coach: 8620,
  tuning: 8621,
};
const target = process.env.ATLAS_API_TARGET ??
  `http://127.0.0.1:${ports[PRODUCT_ID.replace(/^atlas-/, "")] ?? 8611}`;
// 保留浏览器发送的 Host 和 Origin，保证开发代理也执行服务端同源校验。
const proxy = {
  "/api": { target, changeOrigin: false },
  "/health": { target, changeOrigin: false },
};

export default defineConfig({
  plugins: [react()],
  server: { proxy },
  preview: { proxy },
  build: { outDir: "dist" },
});
