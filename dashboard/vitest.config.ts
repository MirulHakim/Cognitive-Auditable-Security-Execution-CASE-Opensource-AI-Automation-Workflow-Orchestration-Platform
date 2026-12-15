import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

/**
 * Component tests run in jsdom against the real dashboard components. Network
 * calls are mocked per test, so no backend or Google session is needed here.
 */
export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    setupFiles: "./src/test/setup.ts",
    restoreMocks: true,
    clearMocks: true,
  },
});
