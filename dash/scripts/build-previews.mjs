// Capture real Chromium screenshots for README previews (Node 22+, no extra npm packages).
import { spawn } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const rootDir = path.resolve(__dirname, "../..");
const htmlPath = path.join(rootDir, "pages/control/index.html");
const outDir = path.join(rootDir, "docs/assets");

const MOCK_HOST_SCRIPT = `
  window.AstrBotPluginView = {
    ready: async () => ({ locale: "zh-CN", isDark: false }),
    getContext: () => ({ locale: "zh-CN", isDark: false }),
    getLocale: () => "zh-CN",
    t: (_k, fb) => fb,
    onContext: () => () => {},
    apiGet: async (ep) => {
      if (ep === "bootstrap") {
        return {
          csrf: "demo",
          flags: { remote_menu_sync: false },
          flags_revision: "1",
          instances: [{ id: "qq_v2", appid: "102030405" }],
        };
      }
      if (ep === "connection") {
        return {
          platform_id: "qq_v2",
          exists: true,
          fingerprint: "fp1",
          fields: {
            appid: "102030405",
            use_markdown: true,
            type: "qq_official_v2",
            intents: 1174409216,
            shard_mode: "auto",
            shard: [0, 1],
            enable: true,
          },
          credentials_configured: true,
          runtime_state: "online",
          runtime: {
            state: "online",
            message_ready: true,
            gateway_group: {
              state: "online",
              recommended: 2,
              planned: 2,
              connected: 2,
              shards: [
                { index: 0, count: 2, state: "online" },
                { index: 1, count: 2, state: "online" },
              ],
            },
          },
          capabilities: { sdk: { native_implemented: [] }, actions: {} },
        };
      }
      if (ep === "config") {
        return {
          platform_id: "qq_v2",
          revision: 1,
          fingerprint: "cfp",
          versions: [1],
          draft: {
            title: "菜单",
            panels: { group: { mode: "default", selected: [] } },
            layout: {},
            scene_overrides: {},
            node_overrides: {},
            extensions: {},
          },
          remote_state: {},
        };
      }
      if (ep === "commands") return { nodes: [] };
      return {};
    },
    apiPost: async () => ({}),
  };
`;

function isExecutable(file) {
  try {
    fs.accessSync(file, fs.constants.X_OK);
    return fs.statSync(file).isFile();
  } catch {
    return false;
  }
}

function findChromium() {
  if (process.env.CHROMIUM_PATH) {
    if (isExecutable(process.env.CHROMIUM_PATH)) return process.env.CHROMIUM_PATH;
    throw new Error(`CHROMIUM_PATH is not an executable binary: ${process.env.CHROMIUM_PATH}`);
  }

  for (const dir of (process.env.PATH || "").split(path.delimiter)) {
    if (!dir) continue;
    for (const name of ["chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "chrome-headless-shell"]) {
      const candidate = path.join(dir, name);
      if (isExecutable(candidate)) return candidate;
    }
  }

  const home = os.homedir();
  const cacheRoots = [
    path.join(home, ".cache/ms-playwright"),
    path.join(home, "Library/Caches/ms-playwright"),
    path.join(home, "AppData/Local/ms-playwright"),
  ].filter(Boolean);
  const relBins = [
    ["chromium_headless_shell", [
      "chrome-headless-shell-linux64/chrome-headless-shell",
      "chrome-headless-shell-linux-arm64/chrome-headless-shell",
      "chrome-headless-shell-mac/chrome-headless-shell",
      "chrome-headless-shell-mac-arm64/chrome-headless-shell",
      "chrome-headless-shell-win64/chrome-headless-shell.exe",
    ]],
    ["chromium", [
      "chrome-linux64/chrome",
      "chrome-linux/chrome",
      "chrome-linux-arm64/chrome",
      "chrome-mac/Chromium.app/Contents/MacOS/Chromium",
      "chrome-mac-arm64/Chromium.app/Contents/MacOS/Chromium",
      "chrome-mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
      "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
      "chrome-win/chrome.exe",
      "chrome-win64/chrome.exe",
    ]],
  ];

  const candidates = [];
  for (const root of cacheRoots) {
    if (!fs.existsSync(root)) continue;
    for (const entry of fs.readdirSync(root)) {
      for (const [prefix, rels] of relBins) {
        if (!entry.startsWith(prefix)) continue;
        const ver = Number(entry.slice(prefix.length).replace(/^-/, "")) || 0;
        for (const rel of rels) {
          const full = path.join(root, entry, rel);
          if (isExecutable(full)) candidates.push({ full, ver });
        }
      }
    }
  }
  if (candidates.length) {
    candidates.sort((a, b) => b.ver - a.ver);
    return candidates[0].full;
  }

  throw new Error("Chromium not found. Install Chrome/Chromium or set CHROMIUM_PATH to generate README previews.");
}

function launchChromium(executable) {
  const profileDir = fs.mkdtempSync(path.join(os.tmpdir(), "qq-v2-preview-"));
  const child = spawn(executable, [
    "--headless",
    "--no-sandbox",
    "--disable-gpu",
    "--disable-dev-shm-usage",
    "--hide-scrollbars",
    "--remote-debugging-port=0",
    `--user-data-dir=${profileDir}`,
    "about:blank",
  ], { stdio: ["ignore", "ignore", "pipe"] });

  const ready = new Promise((resolve, reject) => {
    let stderr = "";
    const timer = setTimeout(() => reject(new Error(`Timed out waiting for Chromium. stderr: ${stderr.slice(-800)}`)), 20000);
    const onData = (chunk) => {
      stderr += chunk.toString("utf8");
      const m = stderr.match(/DevTools listening on (ws:\/\/[^\s]+)/);
      if (m) {
        clearTimeout(timer);
        resolve(m[1]);
      }
    };
    child.stderr.on("data", onData);
    child.once("exit", (code) => {
      clearTimeout(timer);
      reject(new Error(`Chromium exited early with code ${code}: ${stderr.slice(-800)}`));
    });
  });

  return { child, profileDir, ready };
}

async function connectCdp(browserWsUrl) {
  const httpBase = browserWsUrl.replace(/^ws:\/\//, "http://").split("/devtools/")[0];
  const targets = await fetch(`${httpBase}/json/list`).then((r) => r.json());
  const pageTarget = targets.find((t) => t.type === "page");
  if (!pageTarget) throw new Error("No page target exposed by Chromium.");

  const ws = new WebSocket(pageTarget.webSocketDebuggerUrl);
  await new Promise((resolve, reject) => {
    ws.addEventListener("open", resolve, { once: true });
    ws.addEventListener("error", () => reject(new Error("Failed to connect to Chromium DevTools WebSocket.")), { once: true });
  });

  let nextId = 0;
  const pending = new Map();
  ws.addEventListener("message", (event) => {
    const msg = JSON.parse(String(event.data));
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) reject(new Error(`${msg.error.message}: ${msg.error.data || ""}`));
      else resolve(msg.result || {});
    }
  });
  ws.addEventListener("close", () => {
    for (const { reject } of pending.values()) reject(new Error("Chromium DevTools WebSocket closed."));
    pending.clear();
  });

  return {
    send(method, params = {}) {
      const id = ++nextId;
      return new Promise((resolve, reject) => {
        pending.set(id, { resolve, reject });
        ws.send(JSON.stringify({ id, method, params }));
      });
    },
    close() {
      ws.close();
    },
  };
}

async function readPngDimensions(file) {
  const buf = fs.readFileSync(file);
  if (buf.length < 24 || !buf.subarray(0, 8).equals(Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]))) {
    throw new Error(`Invalid PNG signature in ${file}`);
  }
  return { width: buf.readUInt32BE(16), height: buf.readUInt32BE(20), bytes: buf.length };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function openOverviewPage(cdp) {
  const targetUrl = pathToFileURL(htmlPath).href;
  await cdp.send("Emulation.setDeviceMetricsOverride", {
    width: 1360,
    height: 760,
    deviceScaleFactor: 2,
    mobile: false,
  });
  await cdp.send("Page.navigate", { url: targetUrl });

  const deadline = Date.now() + 15000;
  for (;;) {
    const r = await cdp.send("Runtime.evaluate", {
      expression: `location.href === ${JSON.stringify(targetUrl)} && document.readyState === "complete" && Boolean(document.querySelector("#app") && document.body.innerText.includes("运行与网关状态"))`,
      returnByValue: true,
    });
    if (r.result && r.result.value === true) break;
    if (Date.now() > deadline) throw new Error("Control page did not finish initial load.");
    await sleep(100);
  }
  await cdp.send("Runtime.evaluate", { expression: "document.fonts.ready", awaitPromise: true });
}

async function captureViewport(cdp, { width, height, outFile }) {
  await cdp.send("Emulation.setDeviceMetricsOverride", {
    width,
    height,
    deviceScaleFactor: 2,
    mobile: false,
  });

  const deadline = Date.now() + 10000;
  for (;;) {
    const r = await cdp.send("Runtime.evaluate", {
      expression: `window.innerWidth === ${width} && document.documentElement.clientWidth === ${width} && Boolean(document.querySelector("#app") && document.body.innerText.includes("运行与网关状态"))`,
      returnByValue: true,
    });
    if (r.result && r.result.value === true) break;
    if (Date.now() > deadline) throw new Error(`Viewport ${width}px was not applied with overview content visible for ${outFile}`);
    await sleep(100);
  }

  await cdp.send("Runtime.evaluate", { expression: "document.fonts.ready", awaitPromise: true });
  await sleep(200);
  const box = await cdp.send("Runtime.evaluate", {
    expression: `(() => {
      const main = document.querySelector("main") || document.querySelector("#app");
      let bottom = 0;
      for (const el of main.querySelectorAll("*")) {
        const cs = getComputedStyle(el);
        if (cs.display === "none" || cs.visibility === "hidden" || cs.position === "fixed") continue;
        const r = el.getBoundingClientRect();
        if (r.height > 0 && r.width > 0) bottom = Math.max(bottom, r.bottom);
      }
      return Math.ceil(Math.max(bottom, 320));
    })()`,
    returnByValue: true,
  });
  const contentHeight = (box.result && box.result.value) || height;
  const captureHeight = Math.min(height, contentHeight + 24);

  const shot = await cdp.send("Page.captureScreenshot", {
    format: "png",
    captureBeyondViewport: true,
    clip: { x: 0, y: 0, width, height: captureHeight, scale: 1 },
  });
  fs.writeFileSync(outFile, Buffer.from(shot.data, "base64"));
  const meta = await readPngDimensions(outFile);
  if (meta.width < width || meta.height < 300) {
    throw new Error(`Unexpected screenshot dimensions for ${outFile}: ${meta.width}x${meta.height}`);
  }
  console.log(`Wrote ${path.relative(rootDir, outFile)} (${meta.width}x${meta.height}, ${meta.bytes} bytes)`);
}

async function main() {
  if (!fs.existsSync(htmlPath)) throw new Error(`Missing built control page: ${htmlPath}`);
  const executable = findChromium();
  console.log(`Using Chromium binary: ${executable}`);
  const { child, profileDir, ready } = launchChromium(executable);

  try {
    const browserWs = await ready;
    const cdp = await connectCdp(browserWs);
    try {
      await cdp.send("Page.enable");
      await cdp.send("Runtime.enable");
      await cdp.send("Page.addScriptToEvaluateOnNewDocument", { source: MOCK_HOST_SCRIPT });
      await openOverviewPage(cdp);

      fs.mkdirSync(outDir, { recursive: true });
      await captureViewport(cdp, { width: 1360, height: 760, outFile: path.join(outDir, "vue-control-preview-pc.png") });
      await captureViewport(cdp, { width: 390, height: 844, outFile: path.join(outDir, "vue-control-preview-mobile.png") });
    } finally {
      cdp.close();
    }
  } finally {
    child.kill("SIGTERM");
    await new Promise((resolve) => {
      const timer = setTimeout(() => {
        child.kill("SIGKILL");
        resolve();
      }, 5000);
      child.once("exit", () => {
        clearTimeout(timer);
        resolve();
      });
    });
    fs.rmSync(profileDir, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(`Error: ${(err && err.message) || String(err)}`);
  process.exitCode = 1;
});
