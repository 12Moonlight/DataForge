import { configDefaults, defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  clearScreen: false,
  server: {
    host: "127.0.0.1",
    strictPort: true,
  },
  test: {
    exclude: [...configDefaults.exclude, "src-tauri/target/**"],
    environment: "jsdom",
    environmentOptions: { jsdom: { url: "http://localhost/" } },
    css: false,
    restoreMocks: true,
    setupFiles: ["./src/test-setup.ts"],
    testTimeout: 15000,
    maxWorkers: 4,
  },
});
