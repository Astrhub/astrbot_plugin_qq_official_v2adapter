<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref } from "vue";
import AbSelect from "./AbSelect.vue";
import ConnectionPanel from "./ConnectionPanel.vue";
import CommandPanel from "./CommandPanel.vue";
import RemotePanel from "./RemotePanel.vue";
import SdkPanel from "./SdkPanel.vue";
import MessageStoragePanel from "./MessageStoragePanel.vue";
import { changed, clone, connectionFields, createApi, draftPatch, defaultProfilePolicy, defaultStatePolicy, defaultStoragePolicy, runtimePolicyFields } from "./api.js";
import { applyHostContext, t, tError, tState } from "./i18n.js";
import "./styles.css";

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
const status = ref(t("page.waitingBridge"));
const busy = ref(false);
const tab = ref("overview");
const workspace = ref(null);
const section = computed(() => tab.value === "remote" ? "commands" : ["recovery", "database", "cleanup"].includes(tab.value) ? "storage" : tab.value);
const targetInput = ref("qq_v2");
let offContext = null;
let runtimePollTimer = 0;

function isTransitionalRuntime(view) {
  const st = view?.runtime?.state || view?.runtime_state;
  if (["connecting", "waiting_identify", "authenticating"].includes(st)) return true;
  const shards = view?.runtime?.gateway_group?.shards || [];
  return shards.some(sh => ["connecting", "waiting_identify", "authenticating"].includes(sh.state));
}

function scheduleRuntimePoll(attempts = 15) {
  window.clearTimeout(runtimePollTimer);
  if (attempts <= 0 || !isTransitionalRuntime(state.view)) return;
  runtimePollTimer = window.setTimeout(async () => {
    try {
      const next = await bridge.apiGet("connection", { platform_id: state.platformId });
      if (state.view && next.platform_id === state.platformId) {
        state.view.runtime = next.runtime;
        state.view.runtime_state = next.runtime_state;
        state.view.capabilities = next.capabilities;
        state.view.reload = next.reload;
        if (!isTransitionalRuntime(next)) return;
      }
      scheduleRuntimePoll(attempts - 1);
    } catch {
      scheduleRuntimePoll(attempts - 1);
    }
  }, 1000);
}

const dialog = reactive({ open: false, message: "", resolve: null });
function askConfirm(message) {
  return new Promise(resolve => {
    dialog.message = message;
    dialog.resolve = resolve;
    dialog.open = true;
  });
}
function closeDialog(result) {
  const fn = dialog.resolve;
  dialog.open = false;
  dialog.resolve = null;
  if (fn) fn(result);
}

const state = reactive({
  bridge,
  boot: null,
  view: null,
  current: null,
  catalog: null,
  draft: null,
  scene: "group",
  platformId: "qq_v2",
  scan: null,
  layer: "home",
  previewNode: "",
  previewPage: 0,
  confirmBindings: false,
  restoreRevision: 0,
  extensions: {},
  secret: "",
  secretAction: "keep",
  confirmSecret: false,
  confirmIdentity: false,
  panelTargetType: "all",
  storagePolicy: defaultStoragePolicy(),
  storagePolicySnapshot: JSON.stringify(defaultStoragePolicy()),
  storageStatus: null,
  profilePolicy: defaultProfilePolicy(),
  profilePolicySnapshot: JSON.stringify(defaultProfilePolicy()),
  profileStatus: null,
  statePolicy: defaultStatePolicy(),
  statePolicySnapshot: JSON.stringify(defaultStatePolicy()),
  stateStatus: null,
  panelTargets: "",
  menuOnly: false,
  form: {
    appid: "", use_markdown: true, reply_markdown: true, markdown_image_material: true,
    type: "qq_official_v2", intents: 1174409216,
    shard_mode: "auto", shardIndex: 0, shardCount: 1, enable: false,
  },
});
const api = createApi(state);

const instanceOptions = computed(() =>
  (state.boot?.instances || []).map(item => ({
    value: item.id,
    label: item.id,
    sublabel: item.appid ? `AppID ${item.appid}` : t("page.unconfigured"),
  }))
);
const sceneOptions = computed(() => [
  { value: "group", label: t("scene.group") },
  { value: "c2c", label: t("scene.c2c") },
  { value: "channel", label: t("scene.channel") },
  { value: "dm", label: t("scene.dm") },
]);

const navigation = computed(() => [
  { id: "overview", label: t("nav.overview"), path: "M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z" },
  { id: "connection", label: t("nav.connection"), path: "M4 7h5m4 0h7M4 17h10m4 0h2M9 4v6h4V4zM14 14v6h4v-6z", badge: connectionDirty.value },
  { id: "commands", label: t("nav.commands"), path: "M3 6h2m3 0h13M3 12h2m3 0h13M3 18h2m3 0h13", disabled: !state.current, badge: draftDirty.value || remoteAttention.value },
  { id: "messages", label: t("nav.messages"), path: "M3 4h18v13H9l-6 4z M7 9h10M7 13h6", disabled: !state.current },
  { id: "storage", label: t("nav.storage"), path: "M3 6a9 3 0 1 0 18 0a9 3 0 1 0-18 0v12a9 3 0 0 0 18 0V6M3 12a9 3 0 0 0 18 0", badge: storageDirty.value || profileDirty.value || stateDirty.value },
  { id: "sdk", label: t("nav.sdk"), path: "M8 6l-6 6 6 6m8-12 6 6-6 6M14 4l-4 16" },
]);

const configuredAppId = computed(() => (state.view?.fields?.appid || state.form.appid || "").trim());
const runtimeDotClass = computed(() => {
  const rt = state.view?.runtime;
  if (rt?.state === "online" && rt?.message_ready) return "ok";
  if (state.view?.exists && configuredAppId.value) return "warn";
  return "";
});

const connectionDirty = computed(() => {
  if (!state.view) return false;
  try {
    const base = {
      appid: state.view.fields?.appid || "",
      use_markdown: state.view.fields?.use_markdown !== false,
      reply_markdown: state.view.fields?.reply_markdown !== false,
      markdown_image_material: state.view.fields?.markdown_image_material !== false,
      type: state.view.fields?.type || "qq_official_v2",
      intents: Number(state.view.fields?.intents ?? 1174409216),
      shard_mode: state.view.fields?.shard_mode || "auto",
      shard: Array.isArray(state.view.fields?.shard) ? state.view.fields.shard : [0, 1],
      enable: Boolean(state.view.fields?.enable),
    };
    return Object.keys(changed(base, connectionFields(state.form))).length > 0
      || (state.current && JSON.stringify(runtimePolicyFields(state.extensions)) !== JSON.stringify(runtimePolicyFields(state.current.draft.extensions)))
      || Boolean(state.secret) || state.secretAction !== "keep";
  } catch {
    return true;
  }
});
const draftDirty = computed(() => Boolean(state.current && Object.keys(draftPatch(state)).length));
const storageDirty = computed(() => {
  if (!state.storagePolicySnapshot) return false;
  return JSON.stringify(state.storagePolicy) !== state.storagePolicySnapshot;
});
const profileDirty = computed(() => {
  if (!state.profilePolicySnapshot) return false;
  return JSON.stringify(state.profilePolicy) !== state.profilePolicySnapshot;
});
const stateDirty = computed(() => {
  if (!state.statePolicySnapshot) return false;
  return JSON.stringify(state.statePolicy) !== state.statePolicySnapshot;
});
const dirty = computed(() => connectionDirty.value || draftDirty.value || storageDirty.value || profileDirty.value || stateDirty.value);
const remoteAttention = computed(() => {
  const remote = state.current?.remote_state?.[state.scene];
  return Boolean(remote?.pending || remote?.state === "unknown");
});

function fillConnection(value) {
  const fields = value.fields || {};
  const shard = Array.isArray(fields.shard) ? fields.shard : [0, 1];
  state.view = value;
  state.platformId = value.platform_id;
  targetInput.value = value.platform_id;
  state.form = {
    appid: fields.appid || "",
    use_markdown: fields.use_markdown !== false,
    reply_markdown: fields.reply_markdown !== false,
    markdown_image_material: fields.markdown_image_material !== false,
    type: fields.type || "qq_official_v2",
    intents: Number(fields.intents ?? 1174409216),
    shard_mode: fields.shard_mode || "auto",
    shardIndex: Number(shard[0] || 0),
    shardCount: Number(shard[1] || 1),
    enable: Boolean(fields.enable),
  };
  state.secret = "";
  state.secretAction = "keep";
  state.confirmSecret = false;
  state.confirmIdentity = false;
  state.scan = null;
  state.panelTargets = "";
  state.panelTargetType = "all";
  state.menuOnly = false;
  state.profileStatus = null;
  state.stateStatus = null;
  state.profilePolicy = defaultProfilePolicy();
  state.statePolicy = defaultStatePolicy();
  state.profilePolicySnapshot = JSON.stringify(state.profilePolicy);
  state.statePolicySnapshot = JSON.stringify(state.statePolicy);
  state.storageStatus = null;
  state.storagePolicy = defaultStoragePolicy();
  state.storagePolicySnapshot = JSON.stringify(state.storagePolicy);
}

function fillConfig(value, catalog) {
  state.current = value;
  state.catalog = catalog;
  state.layer = "home";
  state.draft = clone(value.draft);
  state.extensions = { ...state.draft.extensions };
  state.restoreRevision = value.versions.at(-1) || 0;
  state.previewPage = 0;
  state.previewNode = "";
  state.confirmBindings = false;
}

async function fetchTarget(id) {
  const view = await bridge.apiGet("connection", { platform_id: id });
  // Unbound bots have a host configuration but no QQ identity for settings or history.
  if (!view.exists || !view.fields?.appid) return { view, current: null, catalog: null };
  const [current, catalog] = await Promise.all([
    bridge.apiGet("config", { platform_id: id }),
    tab.value === "commands" ? bridge.apiGet("commands", { platform_id: id, scene: state.scene }) : null,
  ]);
  return { view, current, catalog };
}

async function read(force = false) {
  const id = (force && state.view ? state.platformId : targetInput.value || state.platformId || "").trim();
  if (!id) throw new Error(t("msg.enterTargetId"));
  if (!force && dirty.value && !(await askConfirm(t(id === state.platformId ? "msg.confirmRefresh" : "msg.confirmDiscardTarget")))) {
    targetInput.value = state.platformId;
    return;
  }
  let result;
  try {
    result = await fetchTarget(id);
  } catch (error) {
    targetInput.value = state.platformId;
    throw error;
  }
  fillConnection(result.view);
  if (result.current) fillConfig(result.current, result.catalog);
  else {
    if (["commands", "remote", "recovery", "messages", "storage", "cleanup"].includes(tab.value)) tab.value = "overview";
    state.current = null;
    state.catalog = null;
    state.draft = null;
    state.extensions = {};
  }
  status.value = result.view.exists ? "" : t("msg.loadedNewTarget");
  scheduleRuntimePoll();
}

async function navigate(next) {
  if (next === "storage" && !state.current) next = "database";
  if (next === "commands" && !state.catalog) {
    state.catalog = await bridge.apiGet("commands", { platform_id: state.platformId, scene: state.scene });
  }
  status.value = "";
  tab.value = next;
  await nextTick();
  workspace.value?.scrollTo(0, 0);
}

async function changeScene(nextScene) {
  if (!state.current) return;
  const catalog = tab.value === "commands"
    ? await bridge.apiGet("commands", { platform_id: state.platformId, scene: nextScene })
    : null;
  state.scene = nextScene;
  state.catalog = catalog;
  state.layer = "home";
  state.previewPage = 0;
  state.previewNode = "";
  state.confirmBindings = false;
  state.panelTargets = "";
  state.panelTargetType = "all";
  state.menuOnly = false;
  status.value = "";
}

async function run(action) {
  if (busy.value) return;
  busy.value = true;
  try { await action(); }
  catch (error) { status.value = tError(error); }
  finally { busy.value = false; }
}

async function reloadMenu() {
  const id = state.platformId;
  const [current, catalog] = await Promise.all([
    bridge.apiGet("config", { platform_id: id }),
    bridge.apiGet("commands", { platform_id: id, scene: state.scene }),
  ]);
  const policy = changed(runtimePolicyFields(state.current.draft.extensions), runtimePolicyFields(state.extensions));
  fillConfig(current, catalog);
  Object.assign(state.extensions, policy);
}

onMounted(() => run(async () => {
  if (!bridge) throw new Error(t("page.openFromHost"));
  const initialCtx = await bridge.ready();
  applyHostContext(initialCtx || bridge.getContext?.(), bridge);
  if (typeof bridge.onContext === "function") {
    offContext = bridge.onContext(ctx => applyHostContext(ctx, bridge));
  }
  state.boot = await bridge.apiGet("bootstrap");
  targetInput.value = state.boot.instances[0]?.id || "qq_v2";
  await read(true);
}));

onBeforeUnmount(() => {
  window.clearTimeout(runtimePollTimer);
  if (typeof offContext === "function") offContext();
});
</script>

<template>
  <div class="ab-app-layout">
    <aside class="ab-sidebar">
      <div class="ab-brand">
        <span class="ab-brand-dot" :class="runtimeDotClass"></span>
        <span class="ab-brand-title">{{ t("page.title") }}</span>
      </div>

      <nav class="tabs" :aria-label="t('nav.aria')">
        <button v-for="item in navigation" :key="item.id" :class="{ active: section === item.id }"
          :aria-current="section === item.id ? 'page' : undefined" :aria-label="item.label" :disabled="item.disabled || !state.view"
          @click="run(() => navigate(item.id))">
          <svg class="nav-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round" aria-hidden="true">
            <path :d="item.path" />
          </svg>
          <span class="full-label">{{ item.label }}</span>
          <span class="short-label">{{ t('short.' + item.id) }}</span>
          <span v-if="item.badge" class="nav-badge" aria-hidden="true"></span>
        </button>
      </nav>
    </aside>

    <div class="ab-main-wrap">
      <header class="page-header">
        <div class="runtime-strip">
          <span class="runtime-dot" :class="runtimeDotClass"></span>
          <strong>{{ tState(state.view?.runtime?.state || state.view?.runtime_state) }}</strong>
          <span v-if="dirty" class="dirty-label" role="status" :title="t('page.unsavedNotice')">
            <span class="full-label">{{ t("page.unsavedNotice") }}</span>
            <span class="short-label">{{ t("page.unsavedShort") }}</span>
          </span>
          <span class="muted header-appid">AppID {{ configuredAppId || t("page.unconfigured") }}</span>
        </div>
        <div class="toolbar target-toolbar">
          <label class="instance-picker">
            <span>{{ t("page.targetId") }}</span>
            <AbSelect
              v-model="targetInput"
              :options="instanceOptions"
              editable
              :disabled="busy"
              @change="run(() => read(false))"
              @enter="run(() => read(false))"
            />
          </label>
          <button type="button" class="secondary" :disabled="busy" @click="run(() => read(false))">{{ t("page.reloadBtn") }}</button>
        </div>
        <p v-if="status" class="status" role="status" aria-live="polite">{{ status }}</p>
        <div v-if="busy" class="progress-line" aria-hidden="true"></div>
      </header>

      <main ref="workspace" class="workspace-main">
        <div v-if="section === 'commands'" class="context-bar">
          <div class="subnav">
            <button v-for="name in ['commands', 'remote']" :key="name" :aria-pressed="tab === name" @click="run(() => navigate(name))">
              {{ name === "commands" ? t("page.localMenu") : t("nav.remote") }}
            </button>
          </div>
          <label class="scene-picker">{{ t("page.scene") }}
            <AbSelect :model-value="state.scene" :options="sceneOptions" :disabled="busy" @change="val => run(() => changeScene(val))" />
          </label>
        </div>
        <div v-if="section === 'storage'" class="subnav">
          <button :aria-pressed="tab === 'storage'" :disabled="!state.current" @click="run(() => navigate('storage'))">{{ t("storage.history") }}</button>
          <button :aria-pressed="tab === 'database'" @click="run(() => navigate('database'))">{{ t("storage.database") }}</button>
          <button :aria-pressed="tab === 'cleanup'" :disabled="!state.current" @click="run(() => navigate('cleanup'))">{{ t("storage.cleanup") }}</button>
          <button :aria-pressed="tab === 'recovery'" :disabled="!state.current" @click="run(() => navigate('recovery'))">{{ t("nav.recovery") }}</button>
        </div>
        <ConnectionPanel v-if="tab === 'overview' || tab === 'connection'" :key="tab + state.platformId" :overview="tab === 'overview'" @navigate="next => run(() => navigate(next))" :api="api" :state="state" :busy="busy" :confirm="askConfirm" @status="status = $event" @run="run" :reload="() => read(true)" :other-dirty="draftDirty || storageDirty || profileDirty || stateDirty" />
        <MessageStoragePanel v-else-if="tab === 'messages' || ['storage', 'database', 'cleanup'].includes(tab)" :tab="tab" :key="tab + state.platformId" :api="api" :state="state" :busy="busy" :confirm="askConfirm" @status="status = $event" @run="run" />
        <CommandPanel v-else-if="tab === 'commands'" :api="api" :state="state" :busy="busy" :confirm="askConfirm" @status="status = $event" @run="run" :reload="reloadMenu" />
        <RemotePanel v-else-if="tab === 'remote' || tab === 'recovery'" :recovery="tab === 'recovery'" :key="state.platformId" :api="api" :state="state" :busy="busy" :confirm="askConfirm" @status="status = $event" @run="run" />
        <SdkPanel v-else :state="state" @status="status = $event" />
      </main>
    </div>

    <div v-if="dialog.open" class="ab-modal-backdrop" role="dialog" aria-modal="true" @click.self="closeDialog(false)">
      <div class="ab-modal-card">
        <h3>{{ t("dialog.confirmTitle") }}</h3>
        <p>{{ dialog.message }}</p>
        <div class="actions modal-actions">
          <button type="button" class="secondary" @click="closeDialog(false)">{{ t("dialog.cancelBtn") }}</button>
          <button type="button" @click="closeDialog(true)">{{ t("dialog.confirmBtn") }}</button>
        </div>
      </div>
    </div>
  </div>
</template>
