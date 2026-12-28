// Collects what the app needs from the rest of the repo into build/.
import fs from "node:fs";
import lib from "./lib.js";
const at = (p) => new URL(p, import.meta.url);
const version = /^HUD_VERSION = (\d+)$/m.exec(fs.readFileSync(at("../server/hud.py"), "utf8"))[1];
fs.mkdirSync(at("build/"), { recursive: true });
fs.writeFileSync(at("build/hud.html"), lib.overlayPage(fs.readFileSync(at("../server/hud.html"), "utf8"), version));
fs.writeFileSync(at("build/version.json"), version);
fs.copyFileSync(at("../images/sc_org_navigator_logo.png"), at("build/icon.png"));
