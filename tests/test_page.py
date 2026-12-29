"""Run the control API and connection panel state transitions in Node."""

import json
import os
import subprocess
from pathlib import Path

from qq_v2_sdk import EVENT_FAMILIES

from v2.connection_config import DEFAULT_INTENTS
from v2.settings import DEFAULTS

ROOT = Path(__file__).parents[1]

CONNECTION_PANEL_SETUP = r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { createSSRApp, reactive } from 'vue';
import { compileScript, parse } from 'vue/compiler-sfc';
import { renderToString } from 'vue/server-renderer';
import { applyHostContext, isDark, locale, t, tError } from './src/i18n.js';
import {
  changed, connectionFields, createApi, createIntentsEditor, defaultStoragePolicy, draftPatch,
  KNOWN_INTENT_BITS, normalizeStoragePolicy, toUint32, unknownIntentBits, withIntentBit,
} from './src/api.js';

registerHooks({ load(url, context, nextLoad) {
  if (!url.endsWith('.vue')) return nextLoad(url, context);
  const { descriptor } = parse(readFileSync(new URL(url), 'utf8'), { filename: url });
  return { format: 'module', shortCircuit: true, source: compileScript(descriptor, { id: url }).content };
} });
const { default: panel } = await import('./src/ConnectionPanel.vue');

async function check(label, run) {
  try {
    await run();
  } catch (error) {
    console.error('[' + label + ']', error);
    process.exit(1);
  } finally {
    delete globalThis.window;
    delete globalThis.document;
  }
}

async function setupPanel(state, api, busy = false) {
  const clock = { timer: null, count: 0 };
  globalThis.window = {
    setTimeout(fn) { clock.timer = fn; return ++clock.count; },
    clearTimeout() { clock.timer = null; },
  };
  let controls;
  await renderToString(createSSRApp({
    ...panel,
    setup(props, ctx) {
      controls = panel.setup(props, ctx);
      return () => null;
    },
  }, { state, api, busy, confirm: () => true, reload: () => {} }));
  return { controls, clock };
}
"""


def test_control_api_scan_and_intents_dialog():
    node = os.environ["V2_NODE"]
    script = CONNECTION_PANEL_SETUP + r"""
await check("api.js", async () => {
  const payload = JSON.parse(readFileSync(0, "utf8"));
  const defaults = payload.defaults;
  const defaultIntents = payload.default_intents;
  const attrs = new Map([["data-theme", "light"]]);
  globalThis.document = {
    title: "",
    documentElement: {
      lang: "zh-CN",
      getAttribute: (k) => attrs.get(k) || null,
      setAttribute: (k, v) => attrs.set(k, v),
    },
  };

  const calls = [];
  const bridge = {
    getLocale: () => "zh-CN",
    t: key => key === "views.control.title" ? "Host title" : "",
    async apiPost(endpoint, body = {}) {
      calls.push(["POST", endpoint, body]);
      assert.equal(body.csrf, "csrf-1");
      if (endpoint === "flags") return { flags: { ...body.patch }, revision: "flags-2" };
      return { ok: true, endpoint, body };
    },
  };

  applyHostContext({ locale: "en-US", isDark: true }, bridge);
  assert.equal(locale.value, "en-US");
  assert.equal(isDark.value, true);
  assert.equal(attrs.get("data-theme"), "dark");
  assert.equal(document.documentElement.lang, "en-US");
  assert.equal(document.title, "Host title");

  applyHostContext({ locale: "zh-CN", isDark: false }, bridge);
  assert.equal(locale.value, "zh-CN");
  assert.equal(isDark.value, false);
  assert.equal(attrs.get("data-theme"), "light");
  assert.equal(document.documentElement.lang, "zh-CN");
  assert.equal(tError({ response: { data: { code: "csrf_expired" } } }), t("msg.csrfExpiredRetry"));

  const unlimited = normalizeStoragePolicy({ mode: "unlimited", max_age_seconds: 60, max_count: 1, max_bytes: 4096 });
  assert.deepEqual(unlimited, defaultStoragePolicy());
  assert.equal(unlimited.max_age_seconds, null);
  assert.equal(unlimited.max_count, null);
  assert.equal(unlimited.max_bytes, null);
  assert.equal(normalizeStoragePolicy({ mode: "max_count", max_count: 1 }).max_count, 1);
  assert.equal(normalizeStoragePolicy({ mode: "max_count", max_count: 1 }).max_age_seconds, null);

  assert.deepEqual(
    changed({ a: 1, nested: { keep: true, drop: "x" } }, { a: 1, nested: { keep: true } }),
    { nested: { drop: null } }
  );

  const draftState = {
    current: { draft: { title: "Menu", extensions: { media_max_bytes: 100, keyboard_enabled: false } } },
    draft: { title: "Menu", extensions: { media_max_bytes: 100, keyboard_enabled: false } },
    extensions: { media_max_bytes: 200, keyboard_enabled: true },
  };
  assert.deepEqual(draftPatch(draftState), { extensions: { keyboard_enabled: true } });
  assert.equal(draftState.draft.extensions.keyboard_enabled, false);
  draftState.extensions.keyboard_enabled = false;
  assert.deepEqual(draftPatch(draftState), {});

  // Preview and save both cross the iframe bridge via postMessage.
  const menu = reactive({
    current: { draft: defaults },
    draft: structuredClone(defaults),
    extensions: { ...defaults.extensions },
  });
  menu.draft.panels.group = { mode: "custom", selected: ["cmd2", "cmd1"] };
  menu.draft.scene_overrides.group = { home: { columns: 2 } };
  assert.deepEqual(structuredClone(draftPatch(menu)), {
    panels: { group: { mode: "custom", selected: ["cmd2", "cmd1"] } },
    scene_overrides: { group: { home: { columns: 2 } } },
  });

  assert.throws(() => connectionFields({ type: "qq_official_v2", shard_mode: "manual", shardIndex: 2, shardCount: 2 }), /分片/);
  assert.deepEqual(connectionFields({ type: "qq_official_v2_webhook", shard_mode: "manual", shardIndex: 1, shardCount: 2 }).shard, [0, 1]);

  const knownSum = payload.intent_families.reduce((sum, { bit }) => sum + 2 ** bit, 0);
  for (const { name, bit } of payload.intent_families) {
    const option = KNOWN_INTENT_BITS.find(entry => entry.name === name);
    const single = createIntentsEditor(2 ** 31);
    single.toggle(option.bit, true);
    assert.equal(single.apply(), 2 ** 31 + 2 ** bit, name);
    assert.ok(single.has(bit));
    assert.equal(single.unknownBits(), 2 ** 31);
    single.toggle(option.bit, false);
    assert.equal(single.apply(), 2 ** 31);
  }
  assert.equal(toUint32(-1), 4294967295);
  assert.equal(unknownIntentBits(4294967295), 4294967295 - knownSum);
  assert.equal(withIntentBit(4294967295, 30, true), 4294967295);
  assert.equal(withIntentBit(4294967295, 30, false), 4294967295 - 2 ** 30);

  // A saved legacy mask with unlisted bits must keep them across toggles.
  const legacyMask = defaultIntents + 2 ** 31 + 2 ** 9 + 3;
  assert.equal(unknownIntentBits(legacyMask), 2 ** 31);
  const editor = createIntentsEditor(legacyMask);
  assert.equal(editor.value, legacyMask);
  assert.equal(editor.has(30) && editor.has(26) && editor.has(25) && editor.has(12), true);
  editor.toggle(25, false);
  assert.equal(editor.value, legacyMask - 2 ** 25);
  assert.equal(editor.unknownBits(), 2 ** 31);
  editor.toggle(12, false);
  assert.equal(editor.value, legacyMask - 2 ** 25 - 2 ** 12);
  editor.setDecimal("0");
  assert.equal(editor.valid, true);
  editor.toggle(26, true);
  const applied = editor.apply();
  assert.equal(applied, 2 ** 26);
  assert.equal(Number.isInteger(applied), true);
  const afterApply = connectionFields({ appid: "102030", use_markdown: true, type: "qq_official_v2", intents: applied, shard_mode: "auto", enable: false });
  assert.equal(afterApply.intents, 2 ** 26);
  assert.equal(Number.isInteger(afterApply.intents), true);

  // Invalid decimal input blocks apply and toggles instead of corrupting the draft.
  const guarded = createIntentsEditor(defaultIntents);
  guarded.setDecimal("3.5");
  assert.equal(guarded.valid, false);
  guarded.toggle(30, false);
  assert.equal(Number.isNaN(guarded.value), true);
  assert.equal(guarded.apply(), null);

  const normalized = connectionFields({
    appid: " 102030 ",
    use_markdown: true,
    type: "qq_official_v2",
    intents: 33554432,
    shard_mode: "manual",
    shardIndex: 1,
    shardCount: 3,
    enable: false,
  });
  assert.deepEqual(normalized.shard, [1, 3]);
  assert.equal(normalized.appid, "102030");
  assert.equal("onebot" in normalized, false);
  const state = {
    bridge,
    boot: { csrf: "csrf-1", flags: { remote_menu_sync: false }, flags_revision: "flags-1" },
    view: { platform_id: "qq_v2", fingerprint: "conn-fp" },
    current: { platform_id: "qq_v2", revision: 3, fingerprint: "cfg-fp", draft: structuredClone(defaults) },
    scene: "group",
    platformId: "qq_v2",
    confirmBindings: true,
    scan: { state: "pending", platform_id: "qq_v2", ticket: "old-ticket", commit_handle: "h1" },
  };
  const api = createApi(state);
  await api.startScan();
  assert.equal(calls[0][1], "onboarding/cancel");
  assert.equal(calls[0][2].ticket, "old-ticket");
  assert.equal(calls[1][1], "onboarding/start");
  assert.equal(calls[1][2].confirm, true);

  state.scan = { state: "pending", platform_id: "qq_v2", ticket: "new-ticket", commit_handle: "h2" };
  const requestedScan = state.scan;
  await api.refreshScan();
  assert.equal(state.scan, requestedScan);
  const statusCall = calls.at(-1);
  assert.equal(statusCall[0], "POST");
  assert.equal(statusCall[1], "onboarding/status");
  assert.equal(statusCall[2].renew, true);

  state.scan = { state: "ready_to_commit", platform_id: "qq_v2", ticket: "new-ticket", commit_handle: "h2" };
  await api.commitScan();
  const commitCall = calls.at(-1);
  assert.equal(commitCall[1], "onboarding/commit");
  assert.equal(commitCall[2].confirm, true);
  assert.equal(commitCall[2].confirm_secret, true);
  assert.equal(commitCall[2].confirm_identity, true);

  Object.assign(state, { secret: "fixture", secretAction: "replace", confirmSecret: true, confirmIdentity: true });
  await api.saveConnection({ secret_action: state.secretAction, secret: state.secret, runtime_policy: { typing_enabled: true } });
  assert.equal(calls.at(-1)[2].secret_action, "replace");
  assert.equal(state.secret, "");
  assert.equal(state.secretAction, "keep");
  assert.equal(state.confirmSecret, false);
  assert.equal(state.confirmIdentity, false);
  await api.saveConnection({ secret_action: state.secretAction, runtime_policy: { typing_enabled: false } });
  assert.equal(calls.at(-1)[2].secret_action, "keep");

  await api.mutate("apply", { title: "Updated" }, 2);
  const mutateCall = calls.at(-1);
  assert.equal(mutateCall[1], "config/mutate");
  assert.equal(mutateCall[2].confirm, true);
  assert.equal(mutateCall[2].confirm_bindings, true);
  assert.equal(mutateCall[2].revision, 3);

  await api.enablePanels({ target_type: "all", targets: [], menu_only: true, plan_fingerprint: "plan-fp" });
  const enableCall = calls.at(-1);
  assert.equal(enableCall[1], "panels/enable");
  assert.equal(enableCall[2].fingerprint, "cfg-fp");
  assert.equal(enableCall[2].plan_fingerprint, "plan-fp");
  assert.equal(enableCall[2].confirm, true);

  await api.setFlag("remote_menu_sync", true);
  assert.equal(state.boot.flags_revision, "flags-2");
  assert.equal(state.boot.flags.remote_menu_sync, true);

  function csrfState(nextBridge, csrf) {
    return {
      bridge: nextBridge,
      boot: { csrf, flags: { remote_menu_sync: false }, flags_revision: "flags-1" },
      view: { platform_id: "qq_v2", fingerprint: "conn-fp" },
      current: { platform_id: "qq_v2", revision: 3, fingerprint: "cfg-fp", draft: structuredClone(defaults) },
      scene: "group",
      platformId: "qq_v2",
      confirmBindings: false,
      scan: null,
    };
  }

  const expiredCalls = [];
  const expiredBridge = {
    async apiGet(endpoint) {
      expiredCalls.push(["GET", endpoint]);
      assert.equal(endpoint, "bootstrap");
      return { csrf: "fresh-csrf", flags: {}, flags_revision: "flags-1" };
    },
    async apiPost(endpoint, body = {}) {
      expiredCalls.push(["POST", endpoint, body.csrf]);
      if (body.csrf !== "fresh-csrf") {
        throw {
          code: "csrf_expired",
          csrf: "attacker-csrf",
          token: "attacker-token",
          secret: "attacker-secret",
          message: "Reload the page to obtain a management confirmation token.",
        };
      }
      return { ok: true, endpoint };
    },
  };
  const expiredState = csrfState(expiredBridge, "stale-csrf");
  const expiredApi = createApi(expiredState);
  await assert.rejects(() => expiredApi.mutate("save", { title: "once" }), (err) => {
    assert.equal(err.code, "csrf_expired");
    assert.equal(err.message, t("msg.csrfExpiredRetry"));
    return true;
  });
  assert.equal(expiredState.boot.csrf, "fresh-csrf");
  assert.deepEqual(expiredCalls, [["POST", "config/mutate", "stale-csrf"], ["GET", "bootstrap"]]);
  expiredCalls.length = 0;
  const saved = await expiredApi.mutate("save", { title: "once" });
  assert.equal(saved.ok, true);
  assert.deepEqual(expiredCalls, [["POST", "config/mutate", "fresh-csrf"]]);

  const otherCalls = [];
  const otherBridge = {
    async apiGet(endpoint) { otherCalls.push(["GET", endpoint]); return {}; },
    async apiPost() { otherCalls.push(["POST"]); throw new Error("Confirm creating a QQ binding task."); },
  };
  await assert.rejects(() => createApi(csrfState(otherBridge, "csrf-1")).mutate("save", { title: "x" }), /Confirm creating/);
  assert.deepEqual(otherCalls, [["POST"]]);

  const failCalls = [];
  const failState = csrfState({
    async apiGet() { failCalls.push("GET"); throw new Error("bootstrap down"); },
    async apiPost() {
      failCalls.push("POST");
      const err = new Error("Reload the page to obtain a management confirmation token.");
      err.code = "csrf_expired";
      throw err;
    },
  }, "stale-csrf");
  Object.assign(failState, { secret: "fixture", secretAction: "replace", confirmSecret: true });
  await assert.rejects(() => createApi(failState).saveConnection({ confirm: true }), (err) => {
    assert.equal(err.code, "csrf_refresh_failed");
    assert.equal(err.message, t("msg.csrfRefreshFailed"));
    return true;
  });
  assert.equal(failState.boot.csrf, "stale-csrf");
  assert.equal(failState.secret, "fixture");
  assert.equal(failState.secretAction, "replace");
  assert.equal(failState.confirmSecret, true);
  assert.deepEqual(failCalls, ["POST", "GET"]);
});

await check("scan polling", async () => {
  const pending = { state: "pending", ticket: "test", qr_matrix: [[true]] };
  const state = reactive({ scan: pending });
  let release;
  const api = {
    async refreshScan() {
      if (!state.scan.renewed) return { ...pending, renewed: true };
      return new Promise(resolve => { release = resolve; });
    },
    async cancelScan() { state.scan = { state: "cancelled" }; },
  };
  const { controls, clock } = await setupPanel(state, api, true);
  controls.later();
  await clock.timer();
  assert.equal(state.scan.renewed, true);
  assert.equal(clock.count, 2);
  const inflight = clock.timer();
  await controls.cancel();
  release(pending);
  await inflight;
  assert.equal(state.scan.state, "cancelled");
  assert.equal(clock.timer, null);
});

await check("intents dialog", async () => {
  const original = 2 ** 31 + 2 ** 25;
  const state = reactive({ form: { intents: original } });
  const { controls } = await setupPanel(state, {});
  const { openIntents, cancelIntents, applyIntents, intentsDialog } = controls;
  openIntents();
  intentsDialog.editor.toggle(24, true);
  cancelIntents();
  assert.equal(state.form.intents, original);

  openIntents();
  assert.equal(intentsDialog.editor.has(24), false);
  intentsDialog.editor.toggle(24, true);
  assert.equal(state.form.intents, original);
  applyIntents();
  assert.equal(intentsDialog.open, false);
  assert.equal(state.form.intents, original + 2 ** 24);
  assert.ok(Number.isInteger(state.form.intents));
});
"""
    result = subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT / "dash",
        input=json.dumps({"defaults": DEFAULTS, "default_intents": DEFAULT_INTENTS, "intent_families": [
            {"name": family, "bit": bit} for family, (bit, _) in EVENT_FAMILIES.items()
        ]}),
        text=True,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
