import { resolve } from "node:path";
import { defineConfig } from "vite";
import tailwindcss from "@tailwindcss/vite";

export default defineConfig({
  plugins: [tailwindcss()],
  resolve: {
    alias: [
      { find: "@", replacement: resolve(import.meta.dirname, "src") },
      { find: /^zod$/, replacement: resolve(import.meta.dirname, "node_modules/zod/v3/index.js") },
    ],
  },
  define: {
    "process.env.NODE_ENV": JSON.stringify("production"),
  },
  build: {
    assetsInlineLimit: Number.POSITIVE_INFINITY,
    cssCodeSplit: false,
    emptyOutDir: true,
    outDir: resolve(import.meta.dirname, "../templates/markdown_assets"),
    lib: {
      entry: resolve(import.meta.dirname, "src/main.js"),
      name: "HyperBotMarkdownRenderer",
      formats: ["iife"],
      fileName: () => "markdown-render.js",
      cssFileName: "markdown-render",
    },
    rollupOptions: {
      output: {
        assetFileNames: (asset) => asset.name === "style.css" ? "markdown-render.css" : "[name][extname]",
      },
    },
  },
});
