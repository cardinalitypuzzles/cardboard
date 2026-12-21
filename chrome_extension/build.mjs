import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_DIR = path.join(__dirname, "cardboard");
const DIST_DIR = path.join(__dirname, "dist");

const TARGETS = {
  prod: (manifest) => ({
    ...manifest,
    name: "Cardboard",
    description:
      "Quickly add and update puzzles in Cardboard during puzzle hunts.",
    host_permissions: [
      "https://cardboard.rocks/*",
      "https://www.cardboard.rocks/*",
    ],
    optional_host_permissions: ["https://*/*"],
  }),
  dev: (manifest) => ({
    ...manifest,
    name: "Cardboard (Dev)",
    description:
      "Development build of the Cardboard Chrome extension (supports localhost).",
    host_permissions: [
      "https://cardboard.rocks/*",
      "https://www.cardboard.rocks/*",
      "http://localhost/*",
      "http://127.0.0.1/*",
    ],
    optional_host_permissions: ["https://*/*"],
  }),
};

function shouldCopyFile(srcPath) {
  const base = path.basename(srcPath);
  if (
    base.startsWith(".") ||
    base.endsWith(".swp") ||
    base.endsWith(".bak") ||
    base.endsWith("~")
  ) {
    return false;
  }
  return true;
}

function buildTarget(target) {
  const transform = TARGETS[target];
  if (!transform) {
    throw new Error(
      `Unknown target "${target}". Expected one of: ${Object.keys(TARGETS).join(
        ", "
      )}, all`
    );
  }

  const outDir = path.join(DIST_DIR, target);
  fs.rmSync(outDir, { recursive: true, force: true });
  fs.mkdirSync(outDir, { recursive: true });
  fs.cpSync(SRC_DIR, outDir, { recursive: true, filter: shouldCopyFile });

  const manifestPath = path.join(outDir, "manifest.json");
  const baseManifest = JSON.parse(fs.readFileSync(manifestPath, "utf8"));
  const finalManifest = transform(baseManifest);
  fs.writeFileSync(
    manifestPath,
    `${JSON.stringify(finalManifest, null, 2)}\n`,
    "utf8"
  );

  console.log(`Built Chrome extension (${target}) -> ${outDir}`);
}

const arg = process.argv[2] || "all";
if (arg === "all") {
  for (const target of Object.keys(TARGETS)) {
    buildTarget(target);
  }
} else {
  buildTarget(arg);
}
