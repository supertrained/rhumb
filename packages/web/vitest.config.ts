import { defineConfig } from "vitest/config";

export default defineConfig({
  // Some tests import ../../scripts, which has no node_modules of its own.
  resolve: { dedupe: ["yaml"] },
  test: {
    environment: "node"
  }
});
