<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, watch } from "vue";
import AbSelect from "./AbSelect.vue";

import { changed, clone, connectionFields, createIntentsEditor, KNOWN_INTENT_BITS, runtimePolicyFields } from "./api.js";
import { t, tError, tScanHint, tState } from "./i18n.js";

const props = defineProps({
  api: { type: Object, required: true },
  state: { type: Object, required: true },
  busy: Boolean,
  overview: Boolean,
  otherDirty: Boolean,
  confirm: { type: Function, required: true },
  reload: { type: Function, required: true },
});
const emit = defineEmits(["status", "run", "navigate"]);
const canvas = ref(null);
let timer = 0;

const active = computed(() => ["creating", "pending", "ready_to_commit"].includes(props.state.scan?.state));
const ready = computed(() => props.state.scan?.state === "ready_to_commit");
const runtime = computed(() => props.state.view?.runtime || {});
const gatewayGroup = computed(() => runtime.value.gateway_group || null);
const audit = computed(() => runtime.value.delivery_audit);
const auditAvailable = computed(() => audit.value?.available !== false);
const auditSummary = computed(() => audit.value?.summary || {});
const debugLog = computed(() => audit.value?.debug_log || []);
const auditNotice = computed(() => {
  if (!auditAvailable.value) {
    return audit.value.reason === "identity_mismatch" ? t("conn.auditIdentityMismatch") : t("conn.auditUnavailable");
  }
  return audit.value?.debug_log_complete === false ? t("conn.auditDebugLogIncomplete") : "";
});

const typeOptions = [
  { value: "qq_official_v2", label: "WebSocket" },
  { value: "qq_official_v2_webhook", label: "Webhook" },
];
const shardModeOptions = computed(() => [
  { value: "auto", label: t("conn.shardAuto") },
  { value: "manual", label: t("conn.shardManual") },
]);
const secretActionOptions = computed(() => [
  { value: "keep", label: t("conn.secretKeep") },
  { value: "replace", label: t("conn.secretReplace") },
  { value: "clear", label: t("conn.secretClear") },
]);
const streamFallbackOptions = computed(() => [
  { value: "aggregate", label: t("conn.streamAggregate") },
  { value: "reject", label: t("conn.streamReject") },
]);
const knownIntentOptions = computed(() =>
  KNOWN_INTENT_BITS.map(entry => ({ ...entry, label: t(`conn.intentsBit.${entry.name}`) }))
);

const intentsDialog = reactive({ open: false, editor: null });
const intentsCard = ref(null);
const intentsDecimal = computed({
  get: () => intentsDialog.editor?.decimalText() ?? "",
  set: raw => intentsDialog.editor?.setDecimal(raw),
});

function openIntents() {
  intentsDialog.editor = createIntentsEditor(props.state.form.intents);
  intentsDialog.open = true;
  nextTick(() => intentsCard.value?.focus());
}

function cancelIntents() {
  intentsDialog.open = false;
  intentsDialog.editor = null;
}

function applyIntents() {
  const next = intentsDialog.editor?.apply();
  if (next === null || next === undefined) return;
  props.state.form.intents = next;
  intentsDialog.open = false;
  intentsDialog.editor = null;
}

function paint(matrix) {
  const node = canvas.value;
  if (!node || !matrix) return;
  const size = matrix.length;
  node.width = node.height = size * 4;
  const context = node.getContext("2d");
  context.fillStyle = "#fff";
  context.fillRect(0, 0, node.width, node.height);
  context.fillStyle = "#202124";
  matrix.forEach((row, y) => row.forEach((dark, x) => { if (dark) context.fillRect(x * 4, y * 4, 4, 4); }));
}
async function show(value) {
  props.state.scan = value;
  emit("status", tScanHint(value));
  await nextTick();
  paint(value?.qr_matrix);
}
function stopPolling() {
  window.clearTimeout(timer);
  timer = 0;
}
function later() {
  stopPolling();
  if (!active.value) return;
  const scan = props.state.scan;
  const delay = scan.state === "creating" || !scan.qr_matrix ? 400 : 3000;
  // The lease must renew even while a foreground confirmation is open.
  const id = window.setTimeout(async () => {
    if (timer !== id || props.state.scan !== scan) return;
    try {
      const next = await props.api.refreshScan();
      if (timer !== id || props.state.scan !== scan) return;
      await show(next);
      if (timer === id) later();
    } catch (error) {
      if (timer !== id || props.state.scan !== scan) return;
      props.state.scan = null;
      emit("status", tError(error));
    }
  }, delay);
  timer = id;
}
async function changeScan(action) {
  stopPolling();
  try {
    await action();
    await show(props.state.scan);
  } finally {
    later();
  }
}
async function start() { await changeScan(props.api.startScan); }
async function cancel() { await changeScan(props.api.cancelScan); }
async function saveScan() {
  if (props.otherDirty && !(await props.confirm(t("msg.confirmRefresh")))) return;
  if (!ready.value) return;
  stopPolling();
  try {
    await props.api.commitScan();
  } catch (error) {
    later();
    throw error;
  }
  props.state.scan = null;
  await props.reload();
}

function save() {
  emit("run", async () => {
    const form = props.state.form;
    const next = connectionFields(form);
    const secret = props.state.secret;
    if (secret && props.state.secretAction !== "replace") throw new Error(t("conn.errSecretReplace"));
    const base = {
      appid: props.state.view.fields?.appid || "",
      use_markdown: props.state.view.fields?.use_markdown !== false,
      reply_markdown: props.state.view.fields?.reply_markdown !== false,
      markdown_image_material: props.state.view.fields?.markdown_image_material !== false,
      type: props.state.view.fields?.type || "qq_official_v2",
      intents: Number(props.state.view.fields?.intents ?? 1174409216),
      shard_mode: props.state.view.fields?.shard_mode || "auto",
      shard: Array.isArray(props.state.view.fields?.shard) ? props.state.view.fields.shard : [0, 1],
      enable: Boolean(props.state.view.fields?.enable),
    };
    const runtimePolicy = runtimePolicyFields(props.state.extensions);
    const savedRuntimePolicy = runtimePolicyFields(props.state.current?.draft?.extensions || {});
    const runtimeChanged = JSON.stringify(runtimePolicy) !== JSON.stringify(savedRuntimePolicy);
    if (runtimeChanged && next.appid !== base.appid) throw new Error(t("conn.runtimeIdentityRequired"));
    const localDraft = props.state.draft ? clone(props.state.draft) : null;
    if (props.otherDirty && !runtimeChanged && !(await props.confirm(t("msg.confirmRefresh")))) return;
    const response = await props.api.saveConnection({
      patch: changed(base, next),
      ...(runtimeChanged ? { settings_revision: props.state.current.revision, runtime_policy: runtimePolicy } : {}),
      secret_action: props.state.secretAction,
      ...(secret ? { secret } : {}),
      confirm: true,
      confirm_secret: props.state.confirmSecret,
      confirm_identity: props.state.confirmIdentity,
    });
    if (response?.settings) {
      props.state.view = response;
      props.state.current = response.settings;
      props.state.draft = localDraft || clone(response.settings.draft);
      props.state.draft.extensions = {
        ...props.state.draft.extensions,
        ...runtimePolicyFields(response.settings.draft.extensions),
      };
      props.state.extensions = {
        ...props.state.extensions,
        ...runtimePolicyFields(response.settings.draft.extensions),
      };
      props.state.restoreRevision = response.settings.versions?.at(-1) || response.settings.revision;
    } else {
      await props.reload();
    }
    emit("status", t("conn.savedStatus"));
  });
}

async function reloadConnection() {
  if (props.otherDirty && !(await props.confirm(t("msg.confirmRefresh")))) return;
  if (!(await props.confirm(t("conn.confirmReload")))) return;
  await props.api.reloadConnection();
  emit("status", t("conn.reloadedStatus"));
  await props.reload();
}

watch(
  () => props.state.view,
  (current, previous) => {
    if (current !== previous) cancelIntents();
  },
);

function leave() {
  stopPolling();
  if (!active.value || !props.state.scan?.ticket || !props.state.boot) return;
  props.state.bridge.apiPost("onboarding/cancel", {
    csrf: props.state.boot.csrf,
    platform_id: props.state.scan.platform_id,
    ticket: props.state.scan.ticket,
  }).catch(() => {});
  props.state.scan = null;
}
onMounted(() => window.addEventListener("pagehide", leave));
onBeforeUnmount(() => { window.removeEventListener("pagehide", leave); leave(); });
</script>

<template>
  <section class="panel-grid">
    <article v-if="overview" class="card overview-card">
      <div class="card-head">
        <div>
          <p class="muted">{{ t("page.app") }}</p>
          <h1>{{ state.platformId }}</h1>
          <span class="muted">AppID {{ state.view?.fields?.appid || t("page.unconfigured") }}</span>
        </div>
        <button type="button" class="secondary" :disabled="busy" @click="emit('navigate', 'connection')">{{ t("nav.connection") }}</button>
      </div>
      <p v-if="state.view && !state.view.credentials_configured" class="state-banner">{{ t("conn.next") }}</p>
      <p v-else-if="state.view && !runtime.message_ready" class="state-banner">{{ t("conn.offlineHint") }}</p>
      <h2>{{ t("conn.statusTitle") }}</h2>
      <dl class="facts facts-4">
        <div>
          <dt>{{ t("conn.factType") }}</dt>
          <dd>{{ state.form.type === 'qq_official_v2_webhook' ? 'Webhook' : 'WebSocket' }}</dd>
        </div>
        <div>
          <dt>{{ t("conn.factCredentials") }}</dt>
          <dd>
            <span class="badge" :class="state.view?.credentials_configured ? 'badge-ok' : 'badge-warn'">
              {{ state.view?.credentials_configured ? t("conn.factConfigured") : t("conn.factUnconfigured") }}
            </span>
          </dd>
        </div>
        <div>
          <dt>{{ t("conn.factRuntime") }}</dt>
          <dd>
            <span class="badge" :class="runtime.state === 'online' ? 'badge-ok' : runtime.state === 'degraded' ? 'badge-warn' : 'badge-muted'">
              {{ tState(runtime.state || state.view?.runtime_state) }}
            </span>
          </dd>
        </div>
        <div>
          <dt>{{ t("conn.factMessagePath") }}</dt>
          <dd>
            <span class="badge" :class="runtime.message_ready ? 'badge-ok' : 'badge-muted'">
              {{ runtime.message_ready ? t("page.messageReady") : t("page.messageNotReady") }}
            </span>
          </dd>
        </div>
      </dl>
      <div v-if="state.form.type === 'qq_official_v2_webhook' || state.view?.webhook_path" class="subcard">
        <div class="subcard-head">
          <h3>{{ t("conn.webhookPath") }}</h3>
          <button
            v-if="state.view?.webhook_path"
            type="button"
            class="small-button"
            @click="navigator.clipboard?.writeText?.(state.view.webhook_path)?.catch?.(() => {}); emit('status', t('conn.copiedPath', { path: state.view.webhook_path }))"
          >
            {{ t("conn.copyPath") }}
          </button>
        </div>
        <code v-if="state.view?.webhook_path" class="code-tag">{{ state.view.webhook_path }}</code>
        <p v-else class="muted">{{ t("conn.webhookPending") }}</p>
      </div>

      <details v-if="state.view?.fields?.type !== 'qq_official_v2_webhook'">
        <summary>
          {{ t("conn.gatewayTitle") }}
          <span v-if="gatewayGroup" class="badge" :class="gatewayGroup.state === 'online' ? 'badge-ok' : 'badge-warn'">
            {{ gatewayGroup.connected || 0 }}/{{ gatewayGroup.planned || "?" }} · {{ tState(gatewayGroup.state) }}
          </span>
        </summary>
        <div v-if="gatewayGroup" class="gateway-visual">
          <div class="gateway-metrics">
            <span>{{ t("conn.gwRec") }} <strong>{{ gatewayGroup.recommended || gatewayGroup.planned || "?" }}</strong></span>
            <span>{{ t("conn.gwPlanned") }} <strong>{{ gatewayGroup.planned || "?" }}</strong></span>
            <span>{{ t("conn.gwConn") }} <strong>{{ gatewayGroup.connected || 0 }}</strong></span>
          </div>
          <div v-if="gatewayGroup.shards?.length" class="shard-grid">
            <div v-for="sh in gatewayGroup.shards" :key="sh.index" class="shard-item">
              <code>[{{ sh.index }}, {{ sh.count }}]</code>
              <span class="badge" :class="sh.state === 'online' ? 'badge-ok' : 'badge-warn'">{{ tState(sh.state) }}</span>
              <span v-if="sh.failure && sh.state !== 'online'" class="code-tag danger-tag">{{ tState(sh.failure.code) }}</span>
            </div>
          </div>
        </div>
        <p v-else class="muted">{{ t("conn.noGatewayGroup") }}</p>
      </details>
      <details :open="!state.view?.credentials_configured || active">
        <summary>{{ state.view?.credentials_configured ? t("conn.rebind") : t("conn.scanTitle") }}</summary>
        <p class="muted">{{ t("conn.scanDesc") }}</p>
        <canvas ref="canvas" v-show="state.scan?.qr_matrix" class="qr"></canvas>
        <p v-if="!state.scan?.qr_matrix" class="muted">{{ t("conn.scanEmpty") }}</p>
        <div class="actions">
          <button type="button" :disabled="busy || !state.view" @click="emit('run', start)">{{ t("conn.scanStart") }}</button>
          <button v-if="active" type="button" class="secondary" :disabled="busy" @click="emit('run', cancel)">{{ t("conn.scanCancel") }}</button>
          <button v-if="ready" type="button" class="success" :disabled="busy" @click="emit('run', saveScan)">{{ t("conn.scanCommit") }}</button>
        </div>
      </details>
      <div v-if="state.current" class="quick-actions">
        <h3>{{ t("page.actions") }}</h3>
        <div class="actions">
          <button v-for="name in ['commands', 'messages', 'storage']" :key="name" class="secondary" :disabled="busy" @click="emit('navigate', name)">
            {{ t('nav.' + name) }} →
          </button>
        </div>
      </div>
    </article>

    <form v-else class="card" @submit.prevent="save">
      <h2>{{ t("conn.basic") }}</h2>
      <div class="form-grid">
        <label>
          {{ t("conn.appid") }}
          <input v-model="state.form.appid" maxlength="128">
        </label>
        <label>
          {{ t("conn.type") }}
          <AbSelect v-model="state.form.type" :options="typeOptions" />
        </label>
        <label class="wide check-row">
          <input v-model="state.form.enable" type="checkbox">
          {{ t("conn.enable") }}
        </label>
        <div class="wide">
          <span class="field-label">{{ t("conn.intents") }}</span>
          <div class="intents-entry">
            <code class="intents-entry-mask">{{ Number(state.form.intents) || 0 }}</code>
            <button type="button" class="secondary" @click="openIntents">{{ t("conn.intentsConfigure") }}</button>
          </div>
        </div>
      </div>

      <details :open="!state.view?.credentials_configured">
        <summary>{{ t("conn.credentials") }}</summary>
        <div class="form-grid">
          <label>
            {{ t("conn.secretAction") }}
            <AbSelect v-model="state.secretAction" :options="secretActionOptions" />
          </label>
          <label>
            {{ t("conn.newSecret") }}
            <input v-model="state.secret" type="password" maxlength="512" autocomplete="new-password" :placeholder="t('conn.newSecretPlaceholder')">
          </label>
        </div>
        <label class="check-row"><input v-model="state.confirmSecret" type="checkbox"> {{ t("conn.confirmSecret") }}</label>
        <label class="check-row"><input v-model="state.confirmIdentity" type="checkbox"> {{ t("conn.confirmIdentity") }}</label>
      </details>
      <details>
        <summary>{{ t("conn.sending") }}</summary>
        <div class="form-grid">
          <label class="wide check-row">
            <input v-model="state.form.use_markdown" type="checkbox">
            {{ t("conn.useMarkdown") }}
          </label>
          <label class="wide check-row">
            <input v-model="state.form.reply_markdown" type="checkbox">
            {{ t("conn.replyMarkdown") }}
          </label>
          <label class="wide check-row">
            <input v-model="state.form.markdown_image_material" type="checkbox">
            {{ t("conn.markdownImageMaterial") }}
          </label>
        </div>
        <fieldset v-if="state.current">
          <legend>{{ t("conn.runtimePolicyTitle") }}</legend>
          <p class="muted">{{ t("conn.runtimePolicyDesc") }}</p>
          <div class="form-grid">
            <label>{{ t("conn.mediaMaxBytes") }}<input v-model.number="state.extensions.media_max_bytes" type="number" min="1" max="200000000"></label>
            <label>{{ t("conn.streamFallback") }}<AbSelect v-model="state.extensions.stream_fallback" :options="streamFallbackOptions" /></label>
            <label>{{ t("conn.streamMaxChars") }}<input v-model.number="state.extensions.stream_max_chars" type="number" min="1" max="4096"></label>
            <label>{{ t("conn.streamTimeout") }}<input v-model.number="state.extensions.stream_timeout" type="number" min="1" max="180"></label>
          </div>
          <label class="check-row"><input v-model="state.extensions.typing_enabled" type="checkbox"> {{ t("conn.typingEnabled") }}</label>
          <label class="check-row"><input v-model="state.extensions.panel_writes" type="checkbox"> {{ t("conn.panelWrites") }}</label>
        </fieldset>
      </details>
      <details v-if="state.form.type === 'qq_official_v2'">
        <summary>{{ t("conn.advanced") }}</summary>
        <fieldset>
          <legend>{{ t("conn.shardLegend") }}</legend>
          <label>
            {{ t("conn.shardMode") }}
            <AbSelect v-model="state.form.shard_mode" :options="shardModeOptions" />
          </label>
          <div v-if="state.form.shard_mode === 'manual'" class="form-grid">
            <label>{{ t("conn.shardIndex") }}<input v-model.number="state.form.shardIndex" type="number" min="0" max="1023"></label>
            <label>{{ t("conn.shardCount") }}<input v-model.number="state.form.shardCount" type="number" min="1" max="1024"></label>
          </div>
        </fieldset>
      </details>
      <div class="actions" style="margin-top: 16px;">
        <button type="submit" :disabled="busy || !state.view">{{ t("conn.saveBtn") }}</button>
        <button type="button" class="secondary" :disabled="busy || !state.view?.exists || (state.view.fields?.enable && !state.view.credentials_configured)" @click="emit('run', reloadConnection)">{{ t("conn.reloadInstanceBtn") }}</button>
      </div>
    </form>
    <article v-if="audit" class="card audit-card">
      <div class="subcard-head">
        <h2>{{ t("conn.auditTitle") }}</h2>
        <span v-if="auditAvailable" class="muted">{{ t("conn.auditUnknownHint") }}</span>
      </div>
      <dl class="facts">
        <div><dt>{{ t("conn.adapterVersion") }}</dt><dd>{{ runtime.versions?.adapter || t("page.notLoaded") }}</dd></div>
        <div><dt>{{ t("conn.sdkVersion") }}</dt><dd>{{ runtime.versions?.qq_v2_sdk || t("page.notLoaded") }}</dd></div>
        <template v-if="auditAvailable">
          <div><dt>{{ t("conn.auditSent") }}</dt><dd>{{ auditSummary.sent || 0 }}</dd></div>
          <div><dt>{{ t("conn.auditRejected") }}</dt><dd>{{ auditSummary.rejected || 0 }}</dd></div>
          <div><dt>{{ t("conn.auditUnknown") }}</dt><dd>{{ auditSummary.unknown || 0 }}</dd></div>
          <div><dt>{{ t("conn.auditRetries") }}</dt><dd>{{ audit.retry_count_total ?? t("conn.auditUnavailableValue") }}</dd></div>
        </template>
      </dl>
      <p v-if="auditNotice" class="state-banner">{{ auditNotice }}</p>
      <details v-if="auditAvailable && debugLog.length">
        <summary>{{ t("conn.auditDebugLog") }}</summary>
        <ol>
          <li v-for="entry in debugLog" :key="`${entry.operation_id}-${entry.timestamp}-${entry.stage}-${entry.attempt}`">
            <code>{{ entry.operation_id }}</code>
            · {{ entry.lane }} · {{ entry.scene || "" }} · {{ entry.stage }} · {{ entry.state }}
            <span v-if="entry.attempt > 0"> · #{{ entry.attempt }}</span>
            <span v-else-if="entry.attempt === 0"> · {{ t("conn.auditNotAttempted") }}</span>
            <span v-else> · {{ t("conn.auditAttemptUnavailable") }}</span>
            <span v-if="entry.error" class="code-tag danger-tag">
              {{ entry.error.code || t("page.unknown") }}
              <span v-if="entry.error.business_code"> · {{ entry.error.business_code }}</span>
              <span v-if="entry.error.http_status"> · HTTP {{ entry.error.http_status }}</span>
              <span v-if="entry.error.trace_id"> · {{ entry.error.trace_id }}</span>
            </span>
          </li>
        </ol>
      </details>
    </article>

    <div
      v-if="intentsDialog.open"
      class="ab-modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="intents-dialog-title"
      @click.self="cancelIntents"
    >
      <div ref="intentsCard" class="ab-modal-card intents-modal" tabindex="-1" @keydown.esc.prevent="cancelIntents">
        <h3 id="intents-dialog-title">{{ t("conn.intentsDialogTitle") }}</h3>
        <p class="muted">{{ t("conn.intentsDialogDesc") }}</p>
        <div class="intents-option-list">
          <label v-for="opt in knownIntentOptions" :key="opt.name" class="intents-option">
            <input
              type="checkbox"
              :checked="intentsDialog.editor.has(opt.bit)"
              :disabled="!intentsDialog.editor.valid"
              @change="intentsDialog.editor.toggle(opt.bit, $event.target.checked)"
            >
            <span class="intents-option-text">
              <code class="code-tag">{{ opt.name }}</code>
              <span class="intents-option-desc">{{ opt.label }}</span>
            </span>
            <span class="code-tag intents-option-bit">1 &lt;&lt; {{ opt.bit }}</span>
          </label>
        </div>
        <p v-if="intentsDialog.editor.unknownBits() > 0" class="muted">{{ t("conn.intentsUnknownRetained", { mask: intentsDialog.editor.unknownBits() }) }}</p>
        <details class="intents-advanced">
          <summary>{{ t("conn.intentsAdvanced") }}</summary>
          <label>
            {{ t("conn.intentsDecimal") }}
            <input v-model="intentsDecimal" type="number" min="0" max="4294967295" step="1">
          </label>
        </details>
        <p v-if="!intentsDialog.editor.valid" class="field-error">{{ t("conn.intentsInvalid") }}</p>
        <div class="actions modal-actions">
          <button type="button" class="secondary" @click="cancelIntents">{{ t("dialog.cancelBtn") }}</button>
          <button type="button" :disabled="!intentsDialog.editor.valid" @click="applyIntents">{{ t("conn.intentsApply") }}</button>
        </div>
      </div>
    </div>
  </section>
</template>
