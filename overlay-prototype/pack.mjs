// Builds the Windows zip on any OS: dist/overlay-prototype-win-x64.zip
import fs from "node:fs";
import path from "node:path";
import { execFileSync } from "node:child_process";
import { packager } from "@electron/packager";
import { flipFuses, FuseVersion, FuseV1Options } from "@electron/fuses";
const dir = import.meta.dirname, out = path.join(dir, "dist");
const [app] = await packager({ dir, out, platform: "win32", arch: "x64", asar: true, overwrite: true, prune: true,
  executableName: "overlay-prototype", ignore: [/^\/dist/, /^\/node_modules/, /\.test\.js$/, /\.mjs$/, /^\/\.gitignore/] });
await flipFuses(path.join(app, "overlay-prototype.exe"), { version: FuseVersion.V1,
  [FuseV1Options.RunAsNode]: false,
  [FuseV1Options.EnableNodeOptionsEnvironmentVariable]: false,
  [FuseV1Options.EnableNodeCliInspectArguments]: false,
  [FuseV1Options.EnableCookieEncryption]: true,     // the Discord session, on disk
  [FuseV1Options.OnlyLoadAppFromAsar]: true });
fs.copyFileSync(path.join(dir, "README.md"), path.join(app, "README-TESTERS.md"));
const zip = path.join(out, "overlay-prototype-win-x64.zip");
fs.rmSync(zip, { force: true });
execFileSync(...(process.platform === "win32" ? ["tar", ["-a", "-cf", zip, path.basename(app)]]
  : ["zip", ["-qry", zip, path.basename(app)]]), { cwd: out });
console.log(zip, (fs.statSync(zip).size / 1e6).toFixed(0) + " MB");
