import { defineConfig } from "@playwright/test";
export default defineConfig({
  testDir: "./e2e",
  workers: 1,
  timeout: 45000,
  use: {
    launchOptions: {
      channel: process.platform === "win32" ? "msedge" : "chrome",
    },
  },
  reporter: "list",
});
