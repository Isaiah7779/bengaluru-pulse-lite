// Copies MapLibre's prebuilt web worker into public/ so it is served untouched.
// CRA runs Babel over node_modules, which breaks the worker that maplibre-gl inlines,
// so BaseMap.js points MapLibre at this file instead. Runs before `npm start` and
// `npm run build` (prestart / prebuild), so it always matches the installed version.
const fs = require("fs");
const path = require("path");

const src = require.resolve("maplibre-gl/dist/maplibre-gl-csp-worker.js");
const dest = path.join(__dirname, "..", "public", "maplibre-gl-csp-worker.js");
fs.copyFileSync(src, dest);
console.log(`Copied MapLibre worker to ${path.relative(process.cwd(), dest)}`);
