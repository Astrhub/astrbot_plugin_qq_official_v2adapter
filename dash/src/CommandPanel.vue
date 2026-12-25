<script setup>
import { computed, nextTick, ref, watch } from "vue";
import AbSelect from "./AbSelect.vue";
import DraftActions from "./DraftActions.vue";
import { draftPatch } from "./api.js";
import { t, tError } from "./i18n.js";

const props = defineProps({
  api: { type: Object, required: true },
  state: { type: Object, required: true },
  busy: Boolean,
  confirm: { type: Function, required: true },
  reload: { type: Function, required: true },
});
const emit = defineEmits(["status", "run"]);
const query = ref("");
const help = ref(null);
const commandText = ref("");
const commandRef = ref(null);
const editor = ref("manage");
const mobilePreview = ref(false);
const preview = ref(null);
const previewError = ref("");
const refresh = ref(0);
const previewPages = ref(1);
const newSceneKey = ref("group");
const newSceneLayer = ref("home");
const newNodeId = ref("");

const layers = ["home", "plugin", "group", "detail"];
const scenes = ["group", "c2c", "channel", "dm"];

const allNodes = computed(() => props.state.catalog?.nodes || []);
const allPlugins = computed(() => [...new Set(allNodes.value.map(node => node.plugin))]);
const visible = computed(() => allNodes.value.filter(node =>
  `${node.name} ${node.plugin} ${node.description}`.toLowerCase().includes(query.value.toLowerCase())));
const panel = computed(() => props.state.draft?.panels?.[props.state.scene]);
const selected = computed(() => {
  if (!panel.value || !props.state.catalog) return [];
  return panel.value.mode === "default" ? allNodes.value.filter(node => node.system && node.enabled).map(node => node.id) : panel.value.selected;
});
const plugins = computed(() => [...new Set(visible.value.map(node => node.plugin))]);

const modeOptions = computed(() => [
  { value: "default", label: t("cmd.modeDefault") },
  { value: "custom", label: t("cmd.modeCustom") },
]);
const styleOptions = computed(() => [
  { value: "plain", label: t("cmd.stylePlain") },
  { value: "heading", label: t("cmd.styleHeading") },
  { value: "quote", label: t("cmd.styleQuote") },
]);
const layerOptions = computed(() => layers.map(l => ({ value: l, label: t(`cmd.layer.${l}`) })));
const sceneSelectOptions = computed(() => scenes.map(s => ({ value: s, label: t(`scene.${s}`) })));
const nodeOptions = computed(() => {
  if (props.state.layer === "home") {
    return [{ value: "", label: t("cmd.rootNode") }];
  }
  if (props.state.layer === "plugin") {
    return allPlugins.value.map(p => ({ value: p, label: p }));
  }
  if (props.state.layer === "group") {
    const parentIds = new Set(allNodes.value.map(n => n.parent).filter(Boolean));
    const groups = allNodes.value.filter(n => n.kind === "group" || parentIds.has(n.id));
    const list = groups.length ? groups : allNodes.value;
    return list.map(n => ({ value: n.id, label: n.name, sublabel: n.plugin }));
  }
  return allNodes.value.map(n => ({ value: n.id, label: n.name, sublabel: n.plugin }));
});
const overrideNodeOptions = computed(() =>
  (props.state.catalog?.nodes || []).map(n => ({ value: n.id, label: `${n.name} (${n.plugin})` }))
);

const sceneOverrideRows = computed(() => {
  const rows = [];
  const obj = props.state.draft?.scene_overrides || {};
  for (const [sc, lMap] of Object.entries(obj)) {
    for (const [ly, cfg] of Object.entries(lMap || {})) {
      rows.push({ scene: sc, layer: ly, cfg });
    }
  }
  return rows;
});

const nodeOverrideRows = computed(() => {
  const obj = props.state.draft?.node_overrides || {};
  return Object.entries(obj).map(([nodeId, cfg]) => ({
    nodeId,
    label: props.state.catalog?.nodes?.find(n => n.id === nodeId)?.name || nodeId,
    cfg,
  }));
});

function addSceneOverride() {
  const sc = newSceneKey.value;
  const ly = newSceneLayer.value;
  if (!props.state.draft.scene_overrides[sc]) props.state.draft.scene_overrides[sc] = {};
  if (!props.state.draft.scene_overrides[sc][ly]) {
    props.state.draft.scene_overrides[sc][ly] = { ...props.state.draft.layout[ly] };
  }
}
function removeSceneOverride(sc, ly) {
  if (!props.state.draft.scene_overrides[sc]) return;
  delete props.state.draft.scene_overrides[sc][ly];
  if (!Object.keys(props.state.draft.scene_overrides[sc]).length) {
    delete props.state.draft.scene_overrides[sc];
  }
}
function addNodeOverride() {
  const id = (newNodeId.value || overrideNodeOptions.value[0]?.value || "").trim();
  if (!id) return;
  if (!props.state.draft.node_overrides[id]) {
    props.state.draft.node_overrides[id] = { ...props.state.draft.layout.home };
  }
}
function removeNodeOverride(id) {
  delete props.state.draft.node_overrides[id];
}

function customize() {
  if (panel.value.mode === "default") panel.value.selected = [...selected.value];
  panel.value.mode = "custom";
}
function toggle(node, checked) {
  customize();
  panel.value.selected = panel.value.selected.filter(id => id !== node.id);
  if (checked) panel.value.selected.push(node.id);
}
function move(index, delta) {
  customize();
  const target = index + delta;
  if (target >= 0 && target < panel.value.selected.length) {
    [panel.value.selected[index], panel.value.selected[target]] = [panel.value.selected[target], panel.value.selected[index]];
  }
}
function onLayerChange(nextLayer) {
  props.state.layer = nextLayer;
  props.state.previewNode = nodeOptions.value[0]?.value ?? "";
  props.state.previewPage = 0;
}

function onNodeChange(nextNode) {
  props.state.previewNode = nextNode;
  props.state.previewPage = 0;
}

const patch = computed(() => props.state.current ? draftPatch(props.state) : {});
watch(patch, () => { props.state.previewPage = 0; });
watch(() => props.state.catalog, () => {
  help.value = null;
  newSceneKey.value = props.state.scene;
  newNodeId.value = "";
}, { immediate: true });

// Invalidate an in-flight preview whenever its draft, scene or page changes.
watch([patch, () => props.state.catalog, () => props.state.layer, () => props.state.previewNode,
  () => props.state.previewPage, refresh], ([changes, catalog, layer, node, page], previous, onCleanup) => {
  preview.value = null;
  previewError.value = "";
  if (!catalog) return;
  let current = true;
  const editing = previous.length > 0 && changes !== previous[0] && catalog === previous[1];
  const timer = window.setTimeout(async () => {
    try {
      const result = await props.api.preview({ patch: changes, layer, node: node || null, page });
      if (!current) return;
      preview.value = result;
      previewPages.value = result.card.pages || 1;
    } catch (error) {
      if (current) previewError.value = tError(error);
    }
  }, editing ? 350 : 0);
  onCleanup(() => {
    current = false;
    window.clearTimeout(timer);
  });
}, { immediate: true });

async function selectText() {
  await nextTick();
  commandRef.value?.focus();
  commandRef.value?.select();
  emit("status", t("cmd.selectedTextStatus"));
}
</script>

<template>
  <section v-if="state.current && state.draft" class="command-workspace" :class="{ 'show-preview': mobilePreview }">
    <div class="editor-toolbar">
      <div class="subnav">
        <button v-for="name in ['manage', 'styleTab', 'buttons', 'history']" :key="name" type="button"
          :aria-pressed="editor === name" @click="editor = name; mobilePreview = false">
          {{ t('cmd.' + name) }}
        </button>
      </div>
      <span class="muted">{{ t("page.version", { draft: state.current.revision, active: state.current.applied_revision ?? 0 }) }}</span>
    </div>
    <div class="panel-grid command-grid" :class="{ managing: editor === 'manage' }" :key="editor + mobilePreview" :inert="busy">
      <article v-if="editor === 'manage'" class="card command-catalog">
        <h2>{{ t("cmd.catalogTitle") }} · {{ visible.length }}</h2>
        <input v-model="query" :placeholder="t('cmd.catalogSearch')">
        <div class="catalog-scroll">
          <details v-for="plugin in plugins" :key="plugin" open>
            <summary>{{ plugin }}</summary>
            <div v-for="node in visible.filter(item => item.plugin === plugin)" :key="node.id" class="command-row">
              <input type="checkbox" :checked="node.menu_entry || selected.includes(node.id)" :disabled="node.menu_entry || !node.enabled" @change="toggle(node, $event.target.checked)">
              <button type="button" class="link-button" @click="help = node; commandText = node.usage; mobilePreview = true">{{ node.usage }}{{ node.enabled ? '' : t("cmd.disabledSuffix") }}</button>
            </div>
          </details>
        </div>
      </article>

      <article v-if="editor === 'manage'" class="card command-config">
        <h2>{{ t("cmd.configTitle") }} · {{ selected.length }}</h2>
        <div class="menu-fields">
          <label>{{ t("cmd.menuTitle") }}<input v-model="state.draft.title" maxlength="80"></label>
          <label>{{ t("cmd.selectMode") }}<AbSelect v-model="panel.mode" :options="modeOptions" /></label>
        </div>
        <ol class="selected-list">
          <li v-for="(id, index) in selected" :key="id">
            <span>{{ state.catalog.nodes.find(node => node.id === id)?.command || t("cmd.missingNode", { id }) }}</span>
            <span>
              <button type="button" class="small-button" :disabled="index === 0" @click="move(index, -1)">{{ t("cmd.moveUp") }}</button>
              <button type="button" class="small-button" :disabled="index === selected.length - 1" @click="move(index, 1)">{{ t("cmd.moveDown") }}</button>
            </span>
          </li>
        </ol>
        <label class="check-row"><input v-model="state.confirmBindings" type="checkbox"> {{ t("cmd.confirmBindings") }}</label>

      </article>

      <article v-else-if="editor === 'styleTab'" class="card">
        <h2>{{ t("cmd.layoutTitle") }}</h2>
        <div class="layout-grid">
          <fieldset v-for="layer in layers" :key="layer">
            <legend>{{ t(`cmd.layer.${layer}`) }}</legend>
            <label>{{ t("cmd.pageSize") }}<input v-model.number="state.draft.layout[layer].page_size" type="number" min="1" max="21"></label>
            <label>{{ t("cmd.columns") }}<input v-model.number="state.draft.layout[layer].columns" type="number" min="1" max="5"></label>
            <label>{{ t("cmd.style") }}<AbSelect v-model="state.draft.layout[layer].style" :options="styleOptions" /></label>
            <label class="check-row"><input v-model="state.draft.layout[layer].show_description" type="checkbox"> {{ t("cmd.showDesc") }}</label>
          </fieldset>
        </div>

        <details>
          <summary>{{ t("cmd.overridesSummary") }}</summary>
          <div class="override-block">
            <h4>{{ t("cmd.sceneOverridesTitle") }}</h4>
            <div class="override-add-row">
              <AbSelect v-model="newSceneKey" :options="sceneSelectOptions" />
              <AbSelect v-model="newSceneLayer" :options="layerOptions" />
              <button type="button" class="secondary" @click="addSceneOverride">{{ t("cmd.addOverride") }}</button>
            </div>
            <div v-if="sceneOverrideRows.length" class="override-list">
              <div v-for="row in sceneOverrideRows" :key="`${row.scene}-${row.layer}`" class="override-card">
                <div class="override-card-head">
                  <span class="badge badge-primary">{{ t(`scene.${row.scene}`) }} · {{ t(`cmd.layer.${row.layer}`) }}</span>
                  <button type="button" class="small-button" @click="removeSceneOverride(row.scene, row.layer)">{{ t("cmd.removeOverride") }}</button>
                </div>
                <div class="form-grid">
                  <label>{{ t("cmd.pageSize") }}<input v-model.number="row.cfg.page_size" type="number" min="1" max="21"></label>
                  <label>{{ t("cmd.columns") }}<input v-model.number="row.cfg.columns" type="number" min="1" max="5"></label>
                  <label>{{ t("cmd.style") }}<AbSelect v-model="row.cfg.style" :options="styleOptions" /></label>
                  <label class="check-row"><input v-model="row.cfg.show_description" type="checkbox"> {{ t("cmd.showDesc") }}</label>
                </div>
              </div>
            </div>
            <p v-else class="muted">{{ t("cmd.noOverrides") }}</p>
          </div>

          <div class="override-block">
            <h4>{{ t("cmd.nodeOverridesTitle") }}</h4>
            <div class="override-add-row">
              <AbSelect v-model="newNodeId" :options="overrideNodeOptions" editable :placeholder="t('cmd.previewNode')" />
              <button type="button" class="secondary" @click="addNodeOverride">{{ t("cmd.addOverride") }}</button>
            </div>
            <div v-if="nodeOverrideRows.length" class="override-list">
              <div v-for="row in nodeOverrideRows" :key="row.nodeId" class="override-card">
                <div class="override-card-head">
                  <code>{{ row.label }}</code>
                  <button type="button" class="small-button" @click="removeNodeOverride(row.nodeId)">{{ t("cmd.removeOverride") }}</button>
                </div>
                <div class="form-grid">
                  <label>{{ t("cmd.pageSize") }}<input v-model.number="row.cfg.page_size" type="number" min="1" max="21"></label>
                  <label>{{ t("cmd.columns") }}<input v-model.number="row.cfg.columns" type="number" min="1" max="5"></label>
                  <label>{{ t("cmd.style") }}<AbSelect v-model="row.cfg.style" :options="styleOptions" /></label>
                  <label class="check-row"><input v-model="row.cfg.show_description" type="checkbox"> {{ t("cmd.showDesc") }}</label>
                </div>
              </div>
            </div>
            <p v-else class="muted">{{ t("cmd.noOverrides") }}</p>
          </div>
        </details>

      </article>

      <article v-else-if="editor === 'buttons'" class="card">
        <h2>{{ t("cmd.extSummary") }}</h2>
          <label>{{ t("cmd.ticketTtl") }}<input v-model.number="state.extensions.ticket_ttl" type="number" min="30" max="300"></label>
          <label class="check-row"><input v-model="state.extensions.keyboard_enabled" type="checkbox"> {{ t("cmd.keyboardEnabled") }}</label>
          <label class="check-row"><input v-model="state.extensions.keyboard_execute" type="checkbox"> {{ t("cmd.keyboardExecute") }}</label>
      </article>

      <article v-else class="card version-card">
        <h2>{{ t("cmd.history") }}</h2>
        <DraftActions history :api="api" :state="state" :busy="busy" :confirm="confirm" :reload="reload"
          @run="emit('run', $event)" @status="emit('status', $event)" />
      </article>

      <article class="card preview-card">
        <div class="card-head">
          <h2>{{ t("cmd.previewTitle") }}</h2>
          <div class="actions">
            <button type="button" :disabled="busy" @click="refresh++">{{ t("cmd.previewBtn") }}</button>
            <button type="button" class="secondary" :disabled="busy || !preview || state.previewPage === 0" @click="state.previewPage--">{{ t("cmd.prevPage") }}</button>
            <span v-if="preview" class="runtime-pill">{{ t("cmd.previewPageInfo", { page: state.previewPage + 1, total: previewPages }) }}</span>
            <button type="button" class="secondary" :disabled="busy || !preview || state.previewPage + 1 >= previewPages" @click="state.previewPage++">{{ t("cmd.nextPage") }}</button>
          </div>
        </div>

        <div class="form-grid preview-controls">
          <label>{{ t("cmd.previewLayer") }}<AbSelect :model-value="state.layer" :options="layerOptions" @change="onLayerChange" /></label>
          <label>{{ t("cmd.previewNode") }}<AbSelect :model-value="state.previewNode" :options="nodeOptions" :disabled="state.layer === 'home'" @change="onNodeChange" /></label>
        </div>

        <p v-if="previewError" class="field-error" role="alert">{{ previewError }}</p>
        <p v-else-if="!preview" class="muted">{{ t("cmd.refreshing") }}</p>
        <div v-else class="preview-stage">
          <div class="qq-preview-pane">
            <div class="qq-pane-head">
              <strong>{{ state.draft.title }}</strong>
              <span class="badge badge-primary">{{ t(`cmd.layer.${state.layer}`) }} · {{ t(`cmd.style${(preview.card.layout?.style || 'plain').replace(/^./, c => c.toUpperCase())}`) }}</span>
            </div>
            <div v-if="preview.card.items?.length" class="qq-msg-list" :class="`style-${preview.card.layout?.style || 'plain'}`">
              <div v-for="item in preview.card.items" :key="item.id || item.usage" class="qq-msg-item">
                <code>{{ item.usage }}</code>
                <span v-if="preview.card.layout?.show_description && item.description" class="muted">{{ item.description }}</span>
              </div>
            </div>
            <p v-else class="muted" style="padding: 20px 0; text-align: center;">—</p>
          </div>

          <div class="qq-preview-pane">
            <div class="qq-pane-head">
              <strong>{{ t("cmd.columns") }}: {{ preview.card.layout?.columns || 2 }}</strong>
              <span class="badge badge-muted">{{ preview.card.items?.length || 0 }} / {{ preview.card.page_size || 0 }}</span>
            </div>
            <div
              class="qq-kb-grid"
              :style="{ gridTemplateColumns: `repeat(${Math.max(1, Math.min(5, preview.card.layout?.columns || 2))}, minmax(0, 1fr))` }"
            >
              <button type="button" v-for="item in preview.card.items" :key="item.id || item.usage" class="qq-kb-btn" @click="help = item; commandText = item.usage">
                <span>{{ item.command || item.name }}</span>
              </button>
            </div>
            <div class="qq-kb-nav">
              <span class="qq-kb-nav-btn">{{ t("cmd.prevPage") }}</span>
              <span class="qq-kb-nav-btn">{{ t("cmd.previewPageInfo", { page: state.previewPage + 1, total: previewPages }) }}</span>
              <span class="qq-kb-nav-btn">{{ t("cmd.nextPage") }}</span>
              <span class="qq-kb-nav-btn">{{ t("cmd.layer.home") }}</span>
            </div>
          </div>
        </div>

        <div v-if="help" class="help-box">
          <div class="override-card-head">
            <strong>{{ help.name }}</strong>
            <button class="secondary" type="button" @click="selectText">{{ t("cmd.selectCommandText") }}</button>
          </div>
          <p class="muted">{{ help.description }}</p>
          <textarea ref="commandRef" v-model="commandText" readonly rows="2"></textarea>
        </div>
      </article>
    </div>
    <DraftActions :api="api" :state="state" :busy="busy" :confirm="confirm" :reload="reload"
      @run="emit('run', $event)" @status="emit('status', $event)">
      <button class="secondary preview-toggle" @click="mobilePreview = !mobilePreview">
        {{ mobilePreview ? t("cmd.back") : t("cmd.see") }}
      </button>
    </DraftActions>
  </section>
  <section v-else class="empty-state"><h2>{{ t("cmd.emptyTitle") }}</h2><p class="muted">{{ t("cmd.emptyDesc") }}</p></section>
</template>
