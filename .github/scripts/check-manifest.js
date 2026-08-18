// walks manifest.json and asserts every path it points at is really in the tree.
// a missing icon or a renamed content script only shows up as a silent load
// failure in chrome, so catch it here instead.
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..", "..", "extension");
const manifest = JSON.parse(fs.readFileSync(path.join(root, "manifest.json"), "utf8"));

const refs = [];
const add = (v, where) => {
  if (typeof v === "string") refs.push([v, where]);
  // icon maps are {size: path}; resource lists are arrays
  else if (Array.isArray(v)) v.forEach((x) => add(x, where));
  else if (v && typeof v === "object") Object.values(v).forEach((x) => add(x, where));
};

add(manifest.background?.service_worker, "background.service_worker");
add(manifest.background?.scripts, "background.scripts");
add(manifest.icons, "icons");
add(manifest.action?.default_popup, "action.default_popup");
add(manifest.action?.default_icon, "action.default_icon");
add(manifest.options_page, "options_page");
add(manifest.options_ui?.page, "options_ui.page");
add(manifest.devtools_page, "devtools_page");
add(manifest.side_panel?.default_path, "side_panel.default_path");
add(manifest.chrome_url_overrides, "chrome_url_overrides");
add(manifest.sandbox?.pages, "sandbox.pages");
for (const cs of manifest.content_scripts ?? []) {
  add(cs.js, "content_scripts[].js");
  add(cs.css, "content_scripts[].css");
}
for (const war of manifest.web_accessible_resources ?? []) {
  add(war.resources, "web_accessible_resources[].resources");
}

const missing = [];
for (const [ref, where] of refs) {
  // web_accessible_resources may use globs; those are patterns, not files
  if (ref.includes("*") || ref.includes("?")) continue;
  if (!fs.existsSync(path.join(root, ref))) missing.push(`${ref}  (from ${where})`);
}

console.log(`manifest.json parsed; checked ${refs.length} referenced path(s)`);
if (missing.length) {
  console.error("missing files referenced by manifest.json:");
  for (const m of missing) console.error(`  - ${m}`);
  process.exit(1);
}
console.log("all referenced files exist");
