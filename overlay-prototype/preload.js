"use strict";
// The page's only way out: a fixed list of messages to the main process.
const { contextBridge, ipcRenderer } = require("electron");
const SEND = ["ready", "height", "over", "click", "drag", "setup"];
contextBridge.exposeInMainWorld("overlay", {
  on: (fn) => { ipcRenderer.on("to-page", (_e, kind, x) => fn(kind, x)); },
  send: (kind, x) => { if (SEND.includes(kind)) ipcRenderer.send("from-page", kind, x); },
});
