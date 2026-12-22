<script setup>
import { computed, ref, watch } from "vue";
import { t, tState } from "./i18n.js";

const props = defineProps({ state: { type: Object, required: true } });
const emit = defineEmits(["status"]);
const page = ref("methods");
const panel = ref(null);
const query = ref("");
const actionQuery = ref("");
const categories = ["message", "group", "guild", "media", "panel"];
const category = ref("all");

watch([query, category, actionQuery], () => {
  panel.value?.scrollIntoView({ block: "start" });
});

const cap = computed(() => props.state.view?.capabilities || {});
const sdk = computed(() => cap.value.sdk || {});
const sending = computed(() => cap.value.sending || {});
const mediaMatrix = computed(() => (typeof sending.value.media === "object" && sending.value.media) || {});
const methods = computed(() => sdk.value.native_implemented || []);

function classify(name) {
  if (/upload|_file$|media_image/.test(name)) return "media";
  if (/panel|menu|gateway|ws_url|reaction|interaction|^me$/.test(name)) return "panel";
  if (/group|join_approval|^generate_url_link$/.test(name) && !/message|file|upload/.test(name)) return "group";
  if (/guild|channel|mute|role|announce|pin|schedule|thread|audio|mic|dms|voice_members|delete_member|permission/.test(name) && !/post_message|post_dms|post_keyboard|recall|patch_guild_message|get_message/.test(name)) return "guild";
  return "message";
}

const methodGroups = computed(() => {
  const q = query.value.trim().toLowerCase();
  const groups = new Map(categories.map(key => [key, []]));
  for (const name of methods.value) {
    const key = classify(name);
    if (category.value !== "all" && category.value !== key) continue;
    if (name.toLowerCase().includes(q)) groups.get(key).push(name);
  }
  return [...groups].filter(([, names]) => names.length);
});

const actionsList = computed(() => {
  const raw = cap.value.actions || {};
  const q = actionQuery.value.trim().toLowerCase();
  return Object.entries(raw)
    .filter(([name]) => name.toLowerCase().includes(q))
    .map(([name, info]) => ({
      name,
      support: info.support || "unknown",
      params: Object.keys(info.parameters || {}),
      returns: info.returns || [],
    }));
});

async function copyMethod(name) {
  const path = `event.bot.qq.${name}`;
  try {
    await navigator.clipboard.writeText(path);
    emit("status", t("sdk.copied", { name: path }));
  } catch {
    emit("status", t("sdk.copyManually", { name: path }));
  }
}
</script>

<template>
  <section ref="panel" class="sdk-page">
    <div class="subnav" role="group" :aria-label="t('nav.sdk')">
      <button v-for="name in ['methods', 'actions', 'overview']" :key="name"
        type="button" :aria-pressed="page === name" @click="page = name; emit('status', '')">
        {{ t('sdk.' + name) }}
      </button>
    </div>

    <article v-if="page === 'methods'" class="card">
      <div class="sdk-toolbar">
        <input v-model="query" type="search" :aria-label="t('sdk.searchPlaceholder')" :placeholder="t('sdk.searchPlaceholder')">
        <select v-model="category" :aria-label="t('sdk.category')">
          <option value="all">{{ t("sdk.cat.all") }}</option>
          <option v-for="key in categories" :key="key" :value="key">{{ t('sdk.cat.' + key) }}</option>
        </select>
      </div>
      <p class="muted">{{ t("sdk.copyHint") }}</p>

      <section v-for="[key, names] in methodGroups" :key="key" class="method-group">
        <h2>{{ t('sdk.cat.' + key) }} <span class="muted">{{ names.length }}</span></h2>
        <div class="method-grid">
          <button v-for="name in names" :key="name" type="button" class="method-row" @click="copyMethod(name)">
            <code>{{ name }}</code>
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
              <rect x="8" y="8" width="13" height="13" rx="2" />
              <path d="M15 5V4a1 1 0 0 0-1-1H5a2 2 0 0 0-2 2v9a1 1 0 0 0 1 1h1" />
            </svg>
          </button>
        </div>
      </section>
      <p v-if="!methodGroups.length" class="muted">{{ t("sdk.noResults") }}</p>
    </article>

    <article v-else-if="page === 'actions'" class="card">
      <div class="sdk-toolbar">
        <input v-model="actionQuery" type="search" :aria-label="t('sdk.searchAction')" :placeholder="t('sdk.searchAction')">
      </div>
      <p class="muted">{{ t("sdk.actionHint") }}</p>
      <details v-for="act in actionsList" :key="act.name" class="action-row">
        <summary>
          <code>{{ act.name }}</code>
          <span class="badge" :class="act.support === 'supported' ? 'badge-ok' : ['conditional', 'partial'].includes(act.support) ? 'badge-warn' : 'badge-muted'">
            {{ tState(act.support) }}
          </span>
        </summary>
        <dl class="kv-list">
          <div v-for="field in ['params', 'returns']" :key="field" class="kv-row">
            <dt>{{ field === 'params' ? t('sdk.colParams') : t('sdk.colReturns') }}</dt>
            <dd class="chip-row">
              <code v-for="item in act[field]" :key="item" class="code-tag">{{ item }}</code>
              <span v-if="!act[field].length" class="muted">—</span>
            </dd>
          </div>
        </dl>
      </details>
      <p v-if="!actionsList.length" class="muted">{{ t("sdk.noResults") }}</p>
    </article>

    <div v-else class="panel-grid">
      <article class="card">
        <h2>{{ t("sdk.title") }}</h2>
        <dl class="kv-list">
          <div class="kv-row">
            <dt>{{ t("sdk.entry") }}</dt>
            <dd><code>event.bot.qq</code> / <code>event.bot.api</code></dd>
          </div>
          <div class="kv-row">
            <dt>{{ t("sdk.coverage") }}</dt>
            <dd>{{ t("sdk.coverageVal", { http: sdk.http_targets ?? "—", events: sdk.business_events ?? "—" }) }}</dd>
          </div>
          <div class="kv-row">
            <dt>{{ t("sdk.methodsCount") }}</dt>
            <dd>{{ t("sdk.methodsVal", { native: methods.length, legacy: sdk.legacy_sdk_methods ?? "—" }) }}</dd>
          </div>
          <div class="kv-row">
            <dt>{{ t("sdk.subsystems") }}</dt>
            <dd class="chip-row">
              <span class="badge" :class="cap.transport === 'implemented' ? 'badge-ok' : 'badge-muted'">HTTP/WS</span>
              <span class="badge" :class="sdk.profiles === 'durable' ? 'badge-ok' : 'badge-muted'">Profiles</span>
              <span class="badge" :class="sdk.event_observation === 'live_bounded' ? 'badge-ok' : 'badge-muted'">EventBus</span>
            </dd>
          </div>
        </dl>
      </article>
      <article class="card">
        <h2>{{ t("sdk.policyTitle") }}</h2>
        <div class="kv-list">
          <div class="kv-row">
            <span>{{ t("sdk.scenes") }}</span>
            <div class="chip-row">
              <span v-for="sc in ['group', 'c2c', 'channel', 'dm']" :key="sc" class="badge badge-primary">{{ t(`scene.${sc}`) }}</span>
            </div>
          </div>
          <div class="kv-row">
            <span>{{ t("sdk.activeFallback") }}</span>
            <div class="chip-row">
              <code v-for="code in sending.active_fallback?.rejected_codes || [304103, 40034005, 40034026, 40034128]" :key="code" class="code-tag">{{ code }}</code>
            </div>
          </div>
          <div class="kv-row">
            <span>{{ t("sdk.sessionFallback") }}</span>
            <code class="code-tag">{{ sending.session_fallback?.trigger_business_code || 40034105 }}</code>
          </div>
          <div class="kv-row">
            <span>{{ t("sdk.streaming") }}</span>
            <span class="muted">{{ t("sdk.streamingVal") }}</span>
          </div>
          <div class="kv-row">
            <span>{{ t("sdk.mediaGroup") }}</span>
            <div class="chip-row">
              <code v-for="m in mediaMatrix.group_c2c || ['image', 'record', 'video', 'file']" :key="m" class="code-tag">{{ m }}</code>
            </div>
          </div>
          <div class="kv-row">
            <span>{{ t("sdk.mediaChannel") }}</span>
            <div class="chip-row">
              <code v-for="m in mediaMatrix.channel || ['image_http_url', 'image_multipart']" :key="m" class="code-tag">{{ m }}</code>
            </div>
          </div>
          <div class="kv-row">
            <span>{{ t("sdk.mediaDm") }}</span>
            <div class="chip-row">
              <code v-for="m in mediaMatrix.dm || ['image_http_url']" :key="m" class="code-tag">{{ m }}</code>
            </div>
          </div>
        </div>
      </article>
    </div>
  </section>
</template>
