import { defineConfig, devices } from "@playwright/test";

// The tests run against the REAL backend (scripts/e2e_server.py): frozen clock, offline demo data, scripted model.
const PORT = Number(process.env.E2E_PORT ?? 8765);
const AUTH_PORT = PORT + 1; // a second server with sign-in switched on (e2e/auth.spec.ts)
const python = process.env.E2E_PYTHON ?? "uv run python";

export default defineConfig({
  testDir: "./e2e",
  fullyParallel: false,
  workers: 1, // one shared server, state accumulates by design; specs are written to tolerate that
  retries: 0,
  timeout: 45_000,
  expect: { timeout: 10_000 },
  reporter: [["list"]],
  use: {
    baseURL: `http://127.0.0.1:${PORT}`,
    trace: "retain-on-failure",
    ...devices["Desktop Chrome"],
  },
  globalSetup: "./e2e/global-setup.ts",
  webServer: [
    {
      command: `${python} scripts/e2e_server.py --port ${PORT}`,
      cwd: "..",
      url: `http://127.0.0.1:${PORT}/health`,
      reuseExistingServer: !process.env.CI,
      timeout: 90_000,
      stdout: "ignore",
      stderr: "pipe",
    },
    {
      command: `${python} scripts/e2e_server.py --port ${AUTH_PORT} --auth local`,
      cwd: "..",
      url: `http://127.0.0.1:${AUTH_PORT}/health`,
      reuseExistingServer: !process.env.CI,
      timeout: 90_000,
      stdout: "ignore",
      stderr: "pipe",
    },
  ],
});
