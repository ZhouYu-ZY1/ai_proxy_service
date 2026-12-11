let configData = null;
let editingProviderId = null;
let addingKeyProviderId = null;
let editingRemarkProviderId = null;
let editingRemarkKeyIndex = null;
let currentProviderTab = 'message';
let selectedProviderTags = [];
let providerSearchKeyword = "";

let editingModelMapProviderId = null;
let editingModelMapDraft = null;
let draftProviderModelMap = null;
let fetchedProviderModels = { openai: [], anthropic: [], gemini: [] };

const PROVIDER_TAGS = [
    { value: "checkin", label: "可签到" },
    { value: "claude", label: "Claude" },
    { value: "openai", label: "OpenAI" },
    { value: "gemini", label: "Gemini" },
    { value: "image", label: "可生图" },
];

function escapeHtml(text) {
    return String(text ?? "").replace(/[&<>"']/g, ch => (
        { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]
    ));
}

function getKeyValue(entry) {
    return typeof entry === "object" ? entry.key : entry;
}

function getKeyRemark(entry) {
    return typeof entry === "object" ? (entry.remark || "") : "";
}

function getProviderTags(provider) {
    if (Array.isArray(provider.tags)) return provider.tags;
    const text = `${provider.name || ""} ${provider.id || ""} ${provider.base_url || ""} ${provider.description || ""}`.toLowerCase();
    const tags = [];
    if (text.includes("签到")) tags.push("checkin");
    if (text.includes("claude") || text.includes("anthropic")) tags.push("claude");
    if (text.includes("openai") || text.includes("gpt") || text.includes("codex")) tags.push("openai");
    if (text.includes("gemini") || text.includes("generativelanguage.googleapis.com")) tags.push("gemini");
    if (text.includes("生图")) tags.push("image");
    return tags;
}

function getProviderSortLevel(provider) {
    const level = Number(provider?.sort_level);
    return Number.isFinite(level) ? Math.trunc(level) : 0;
}

function getSelectedProviderTags() {
    return PROVIDER_TAGS
        .filter(tag => document.getElementById(`providerTag-${tag.value}`)?.checked)
        .map(tag => tag.value);
}

function setProviderTagChecks(tags) {
    PROVIDER_TAGS.forEach(tag => {
        const input = document.getElementById(`providerTag-${tag.value}`);
        if (input) input.checked = tags.includes(tag.value);
    });
}

const OPENAI_MODELS = [
    "gpt-5.1-codex",
    "gpt-5.3-codex",
    "gpt-5.4",
    "gpt-5.5",
];

const ANTHROPIC_MODELS = [
    "claude-3-5-haiku-20241022",
    "claude-haiku-4-5-20251001",
    "claude-opus-4-5-20251101",
    "claude-opus-4-6",
    "claude-opus-4-6-thinking-medium",
    "claude-opus-4-7",
    "claude-sonnet-4-20250514",
    "claude-sonnet-4-5",
    "claude-sonnet-4-5-20250929",
    "claude-sonnet-4-6",
];

const GEMINI_MODELS = ["gemini-2.5-flash-lite", "gemini-2.5-flash", "gemini-2.5-pro"];
const MODEL_PROTOCOLS = ["openai", "anthropic", "gemini"];

function ensureGeminiModelControls() {
    if (!document.getElementById("providerTag-gemini")) {
        document.querySelector("#providerModal .provider-tag-options")?.insertAdjacentHTML("beforeend",
            '<label class="provider-tag-option"><input type="checkbox" id="providerTag-gemini" value="gemini"><span>Gemini</span></label>');
    }
    if (document.getElementById("modal-combo-gemini-high")) return;
    const grid = document.querySelector("#providerModelMapModal .model-map-grid");
    if (!grid) return;
    const row = (tier, label) => `
        <div class="model-map-row${tier === "other" ? " other-model-target" : ""}"${tier === "other" ? ' id="modal-other-target-gemini"' : ""}>
            <span class="tier-label">${label}</span>
            <div class="model-combo" id="modal-combo-gemini-${tier}">
                <select aria-label="Gemini ${label}" onchange="onModalModelSelectChange(this, 'gemini', '${tier}')"></select>
                <input type="text" placeholder="自定义模型名" oninput="onModalModelCustomInput(this, 'gemini', '${tier}')">
            </div>
            <button class="btn btn-outline tier-test-btn" id="tier-test-gemini-${tier}" onclick="testTierModel('gemini', '${tier}')">测试</button>
        </div>`;
    grid.insertAdjacentHTML("beforeend", `<details class="model-map-group model-map-disclosure" id="modal-gemini-native-models">
        <summary class="gemini-disclosure-summary">
            <span class="protocol-mark" aria-hidden="true">G</span>
            <span class="gemini-disclosure-copy"><strong>Gemini 原生</strong><small>gemini-low / medium / high</small></span>
            <span class="gemini-disclosure-chevron" aria-hidden="true"></span>
        </summary>
        <div class="model-map-disclosure-content">
            ${row("high", "High")}${row("medium", "Medium")}${row("low", "Low")}
            <div class="other-model-settings"><div class="other-model-title">其他模型</div>
                <label class="other-model-mode"><span>处理方式</span>
                    <select id="modal-other-mode-gemini" onchange="onOtherModelModeChange('gemini')">
                        <option value="passthrough">保持请求模型</option><option value="override">统一使用指定模型</option>
                    </select>
                </label>${row("other", "目标")}
            </div>
            <div class="provider-draft-status"><span>原生测试接口</span><code>/v1beta/models/{model}:generateContent</code></div>
        </div>
    </details>`);
}

const imageProviderModelLists = new Map();

function getComboId(prefix, type, tier) {
    const suffix = `combo-${type}-${tier}`;
    if (prefix) {
        return `${prefix}-${suffix}`;
    }
    return suffix;
}

function buildModelOptions(prefix, type, tier, currentValue, onlyFetched = false) {
    const baseModels = { openai: OPENAI_MODELS, anthropic: ANTHROPIC_MODELS, gemini: GEMINI_MODELS }[type] || [];
    const fetched = fetchedProviderModels[type] || [];
    let models;
    if (onlyFetched) {
        models = [...fetched];
    } else {
        const seen = new Set(baseModels);
        models = [...baseModels];
        fetched.forEach(m => { if (!seen.has(m)) models.push(m); });
    }
    const comboId = getComboId(prefix, type, tier);
    const comboEl = document.getElementById(comboId);
    if (!comboEl) return;
    const select = comboEl.querySelector("select");
    const input = comboEl.querySelector("input");

    select.innerHTML = "";
    const placeholder = document.createElement("option");
    placeholder.value = "";
    placeholder.textContent = "选择预设模型...";
    select.appendChild(placeholder);

    let matched = false;
    models.forEach(m => {
        const opt = document.createElement("option");
        opt.value = m;
        opt.textContent = m;
        if (m === currentValue) {
            opt.selected = true;
            matched = true;
        }
        select.appendChild(opt);
    });

    const customOpt = document.createElement("option");
    customOpt.value = "__custom__";
    customOpt.textContent = "自定义输入...";
    select.appendChild(customOpt);

    if (!matched && currentValue) {
        select.value = "__custom__";
        input.value = currentValue;
        input.classList.add("show");
    } else {
        input.value = "";
        input.classList.remove("show");
    }
}

function onModelSelectChange(selectEl, type, tier) {
    const comboEl = selectEl.closest(".model-combo");
    const input = comboEl.querySelector("input");
    if (selectEl.value === "__custom__") {
        input.classList.add("show");
        input.focus();
    } else {
        input.classList.remove("show");
        input.value = "";
    }
}

function onModelCustomInput(inputEl, type, tier) {
}

function onModalModelSelectChange(selectEl, type, tier) {
    onModelSelectChange(selectEl, type, tier);
}

function onModalModelCustomInput(inputEl, type, tier) {
}

function getModelValue(prefix, type, tier) {
    const comboId = getComboId(prefix, type, tier);
    const comboEl = document.getElementById(comboId);
    if (!comboEl) return "";
    const select = comboEl.querySelector("select");
    const input = comboEl.querySelector("input");
    if (select.value === "__custom__") {
        return input.value.trim();
    }
    return select.value;
}

function getOtherModelMode(type) {
    return document.getElementById(`modal-other-mode-${type}`)?.value || "passthrough";
}

function getOtherModelRule(type) {
    return {
        mode: getOtherModelMode(type),
        model: getModelValue("modal", type, "other"),
    };
}

function onOtherModelModeChange(type) {
    const target = document.getElementById(`modal-other-target-${type}`);
    if (target) {
        target.classList.toggle("show", getOtherModelMode(type) === "override");
    }
}

function renderModelMapForProvider(modelMap, prefix) {
    MODEL_PROTOCOLS.forEach(type => {
        ["low", "medium", "high"].forEach(tier => {
            const current = (modelMap[type] || {})[tier] || "";
            buildModelOptions(prefix, type, tier, current);
        });

        const other = (modelMap[type] || {}).other || {};
        const modeEl = document.getElementById(`${prefix}-other-mode-${type}`);
        if (modeEl) modeEl.value = other.mode === "override" ? "override" : "passthrough";
        buildModelOptions(prefix, type, "other", other.model || "");
        onOtherModelModeChange(type);
    });
}

function resetProviderModelMapForm() {
    MODEL_PROTOCOLS.forEach(type => {
        ["low", "medium", "high", "other"].forEach(tier => {
            const comboEl = document.getElementById(`modal-combo-${type}-${tier}`);
            if (comboEl) {
                comboEl.querySelector("select").value = "";
                comboEl.querySelector("input").value = "";
                comboEl.querySelector("input").classList.remove("show");
            }
        });
        const modeEl = document.getElementById(`modal-other-mode-${type}`);
        if (modeEl) modeEl.value = "passthrough";
        onOtherModelModeChange(type);
    });
    const geminiNativeModels = document.getElementById("modal-gemini-native-models");
    if (geminiNativeModels) geminiNativeModels.open = false;
}

function getModelProviderRequestData() {
    if (editingModelMapProviderId) {
        return { provider: editingModelMapProviderId };
    }
    if (editingModelMapDraft) {
        return {
            base_url: editingModelMapDraft.baseUrl,
            api_key: editingModelMapDraft.apiKey,
        };
    }
    return {};
}

async function loadConfig() {
    try {
        const resp = await adminFetch(apiUrl("/config"));
        if (!resp.ok) throw new Error('无法读取服务商配置');
        configData = await resp.json();
        render();
    } catch (e) {
        showToast("加载配置失败: " + e.message, "error");
        throw e;
    }
}

async function saveConfig(data) {
    try {
        const resp = await adminFetch(apiUrl("/config"), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(data)
        });
        if (!resp.ok) throw new Error(await resp.text());
        configData = await resp.json();
        render();
        showToast("保存成功", "success");
    } catch (e) {
        showToast("保存失败: " + e.message, "error");
    }
}



function render() {
    if (!configData) return;

    const msgContainer = document.getElementById("curMessageProviders");
    const imageContainer = document.getElementById("curImageProviders");
    if (!msgContainer || !imageContainer) return;

    const msgToggle = document.getElementById("msgConcurrentToggle");
    if (msgToggle) msgToggle.checked = !!configData.message_concurrent_enabled;

    const autoSwitchToggle = document.getElementById("msgAutoSwitchToggle");
    if (autoSwitchToggle) autoSwitchToggle.checked = configData.message_auto_switch_enabled !== false;

    const nonStreamToggle = document.getElementById("msgNonStreamToggle");
    if (nonStreamToggle) nonStreamToggle.checked = configData.message_non_stream_enabled !== false;

    function renderSlots(configs, retryFn, timeoutFn) {
        return configs.map((cfg, idx) => {
            const provider = configData.providers.find(p => p.id === cfg.provider_id);
            const keyIndex = cfg.key_index ?? provider?.active_message_key_index ?? provider?.active_key_index ?? 0;
            const entry = provider ? (provider.keys || [])[keyIndex] : null;
            const key = entry ? getKeyValue(entry) : "-";
            const remark = entry ? getKeyRemark(entry) : "";
            const retryAttempts = cfg.retry_attempts ?? provider?.retry_attempts ?? 3;
            const timeoutSeconds = cfg.timeout_seconds ?? 300;
            return `
                <div class="current-image-slot">
                    <div class="label"><span class="route-node"></span>线路 ${idx + 1}</div>
                    <div class="value route-provider-name">${escapeHtml(provider ? provider.name : "服务商已失效")}</div>
                    <div class="value muted route-url">${escapeHtml(provider ? provider.base_url : "请重新分配服务商")}</div>
                    <div class="value muted">${escapeHtml(provider?.key_rotation_enabled ? "按服务商 Key 列表轮换" : provider ? maskKey(key) + (remark ? " (" + remark + ")" : "") : "-")}</div>
                    <div class="route-model">${escapeHtml(cfg.model || "跟随模型映射")}</div>
                    <details class="route-tuning"><summary>重试 ${retryAttempts} 次 · 超时 ${timeoutSeconds} 秒</summary><div class="slot-controls">
                        <div class="retry-control">
                            <span class="retry-label">重试</span>
                            <input type="number" class="retry-input" min="1" max="10" value="${retryAttempts}"
                                   onchange="${retryFn}(${idx + 1}, this.value)"
                                   onclick="event.stopPropagation();">
                            <span class="retry-unit">次</span>
                        </div>
                        <div class="retry-control">
                            <span class="retry-label">超时</span>
                            <input type="number" class="retry-input" min="1" max="3600" value="${timeoutSeconds}"
                                   onchange="${timeoutFn}(${idx + 1}, this.value)"
                                   onclick="event.stopPropagation();">
                            <span class="retry-unit">秒</span>
                        </div>
                    </div></details>
                </div>
            `;
        }).join("");
    }

    const geminiRouteExpanded = msgContainer.querySelector(".route-protocol--gemini")?.open ?? false;
    msgContainer.innerHTML = `
        <section class="route-protocol"><div class="route-protocol-title"><span class="protocol-mark">O</span><strong>OpenAI</strong><span>Chat / Responses</span></div><div class="route-slots">
        ${renderSlots(getActiveOpenaiConfigs(), "saveOpenaiSlotRetryAttempts", "saveOpenaiSlotTimeout") || '<div class="route-empty">尚未分配线路<span>在下方服务商卡片中指定 OpenAI 线路。</span></div>'}</div></section>
        <section class="route-protocol"><div class="route-protocol-title"><span class="protocol-mark">A</span><strong>Anthropic</strong><span>Messages</span></div><div class="route-slots">
        ${renderSlots(getActiveAnthropicConfigs(), "saveAnthropicSlotRetryAttempts", "saveAnthropicSlotTimeout") || '<div class="route-empty">尚未分配线路<span>在下方服务商卡片中指定 Claude 线路。</span></div>'}</div></section>
        <details class="route-protocol route-protocol--gemini" id="gemini-route-group">
        <summary class="route-protocol-title gemini-disclosure-summary">
            <span class="protocol-mark" aria-hidden="true">G</span>
            <span class="gemini-disclosure-copy"><strong>Gemini</strong><small>Generate / Stream</small></span>
            <span class="gemini-disclosure-chevron" aria-hidden="true"></span>
        </summary><div class="route-slots">
        ${renderSlots(getActiveGeminiConfigs(), "saveGeminiSlotRetryAttempts", "saveGeminiSlotTimeout")}</div></details>
    `;
    const geminiRouteGroup = msgContainer.querySelector(".route-protocol--gemini");
    if (geminiRouteGroup) geminiRouteGroup.open = geminiRouteExpanded;

    const imageConfigs = getActiveImageConfigs();
    imageContainer.innerHTML = '<div class="route-protocol-title"><span class="protocol-mark">I</span><strong>Images</strong><span>Generation / Edit</span></div><div class="route-slots">' + (imageConfigs.map((cfg, idx) => {
        const provider = configData.providers.find(p => p.id === cfg.provider_id);
        const keyIndex = cfg.key_index ?? provider?.active_key_index ?? 0;
        const entry = provider ? (provider.keys || [])[keyIndex] : null;
        const key = entry ? getKeyValue(entry) : "-";
        const remark = entry ? getKeyRemark(entry) : "";
        return `
            <div class="current-image-slot">
                <div class="label"><span class="route-node"></span>线路 ${idx + 1}</div>
                <div class="value route-provider-name">${escapeHtml(provider ? provider.name : "服务商已失效")}</div>
                <div class="value muted route-url">${escapeHtml(provider ? provider.base_url : "请重新分配服务商")}</div>
                <div class="value muted">${escapeHtml(maskKey(key))}${remark ? " (" + escapeHtml(remark) + ")" : ""}</div>
                <div class="route-model">${escapeHtml(cfg.model || "跟随请求模型")}</div>
            </div>
        `;
    }).join("") || '<div class="route-empty">尚未分配线路<span>切换到“图像生成”，为服务商指定线路。</span></div>') + '</div>';

    renderProviderCards();
}

function getActiveImageConfigs() {
    if (Array.isArray(configData.active_image_providers) && configData.active_image_providers.length > 0) {
        return configData.active_image_providers.slice(0, 2);
    }
    return configData.active_image_provider ? [{ provider_id: configData.active_image_provider, model: "" }] : [];
}

function getImageSlotConfig(slot) {
    if (!Array.isArray(configData.active_image_providers)) {
        configData.active_image_providers = getActiveImageConfigs();
    }
    while (configData.active_image_providers.length < slot) {
        configData.active_image_providers.push({ provider_id: "", model: "" });
    }
    return configData.active_image_providers[slot - 1];
}

// ==================== 消息 Slot helpers (OpenAI) ====================

function getActiveOpenaiConfigs() {
    let configs = [];
    if (Array.isArray(configData.active_openai_providers) && configData.active_openai_providers.length > 0) {
        configs = configData.active_openai_providers.slice(0, 2);
    } else if (Array.isArray(configData.active_message_providers) && configData.active_message_providers.length > 0) {
        configs = configData.active_message_providers.slice(0, 2);
    } else if (configData.active_provider) {
        configs = [{ provider_id: configData.active_provider, model: "" }];
    }
    while (configs.length < 2) {
        configs.push({ provider_id: "", model: "" });
    }
    return configs;
}

function getOpenaiSlotConfig(slot) {
    if (!Array.isArray(configData.active_openai_providers)) {
        configData.active_openai_providers = getActiveOpenaiConfigs();
    }
    while (configData.active_openai_providers.length < slot) {
        configData.active_openai_providers.push({ provider_id: "", model: "" });
    }
    return configData.active_openai_providers[slot - 1];
}

// ==================== 消息 Slot helpers (Anthropic) ====================

function getActiveAnthropicConfigs() {
    let configs = [];
    if (Array.isArray(configData.active_anthropic_providers) && configData.active_anthropic_providers.length > 0) {
        configs = configData.active_anthropic_providers.slice(0, 2);
    } else if (Array.isArray(configData.active_message_providers) && configData.active_message_providers.length > 0) {
        configs = configData.active_message_providers.slice(0, 2);
    } else if (configData.active_provider) {
        configs = [{ provider_id: configData.active_provider, model: "" }];
    }
    while (configs.length < 2) {
        configs.push({ provider_id: "", model: "" });
    }
    return configs;
}

function getAnthropicSlotConfig(slot) {
    if (!Array.isArray(configData.active_anthropic_providers)) {
        configData.active_anthropic_providers = getActiveAnthropicConfigs();
    }
    while (configData.active_anthropic_providers.length < slot) {
        configData.active_anthropic_providers.push({ provider_id: "", model: "" });
    }
    return configData.active_anthropic_providers[slot - 1];
}

function getActiveGeminiConfigs() {
    const configs = Array.isArray(configData.active_gemini_providers)
        ? configData.active_gemini_providers.slice(0, 2) : [];
    while (configs.length < 2) configs.push({ provider_id: "", model: "" });
    return configs;
}

function getGeminiSlotConfig(slot) {
    configData.active_gemini_providers = getActiveGeminiConfigs();
    return configData.active_gemini_providers[slot - 1];
}

async function activateGeminiProviderSlot(id, slot) {
    const provider = configData.providers.find(p => p.id === id);
    const configs = getActiveGeminiConfigs();
    const target = slot - 1;
    const current = configs.findIndex(cfg => cfg.provider_id === id);
    if (current >= 0 && current !== target) {
        [configs[target], configs[current]] = [configs[current], configs[target]];
    } else if (current < 0) {
        configs[target] = {
            provider_id: id,
            key_index: provider?.active_message_key_index ?? provider?.active_key_index ?? 0,
            model: configs[target].model || "",
            retry_attempts: configs[target].retry_attempts,
            timeout_seconds: configs[target].timeout_seconds,
        };
    }
    configData.active_gemini_providers = configs;
    await saveConfig(configData);
}

async function selectGeminiKey(providerId, keyIndex, slot) {
    const cfg = getGeminiSlotConfig(slot);
    if (cfg.provider_id !== providerId) return;
    cfg.key_index = keyIndex;
    await saveConfig(configData);
}

async function saveGeminiSlotRetryAttempts(slot, attempts) {
    getGeminiSlotConfig(slot).retry_attempts = Math.min(10, Math.max(1, parseInt(attempts, 10) || 3));
    await saveConfig(configData);
}

async function saveGeminiSlotTimeout(slot, seconds) {
    getGeminiSlotConfig(slot).timeout_seconds = Math.min(3600, Math.max(1, parseInt(seconds, 10) || 300));
    await saveConfig(configData);
}

async function toggleMessageConcurrent() {
    const checked = document.getElementById("msgConcurrentToggle").checked;
    configData.message_concurrent_enabled = checked;
    try {
        await saveConfig(configData);
    } catch (e) {
        configData.message_concurrent_enabled = !checked;
        document.getElementById("msgConcurrentToggle").checked = !checked;
    }
}

async function toggleMessageNonStream() {
    const checked = document.getElementById("msgNonStreamToggle").checked;
    configData.message_non_stream_enabled = checked;
    try {
        await saveConfig(configData);
    } catch (e) {
        configData.message_non_stream_enabled = !checked;
        document.getElementById("msgNonStreamToggle").checked = !checked;
    }
}

async function toggleMessageAutoSwitch() {
    const checked = document.getElementById("msgAutoSwitchToggle").checked;
    configData.message_auto_switch_enabled = checked;
    try {
        await saveConfig(configData);
    } catch (e) {
        configData.message_auto_switch_enabled = !checked;
        document.getElementById("msgAutoSwitchToggle").checked = !checked;
    }
}

async function activateOpenaiProviderSlot(id, slot) {
    const provider = configData.providers.find(p => p.id === id);
    if (!Array.isArray(configData.active_openai_providers)) {
        configData.active_openai_providers = getActiveOpenaiConfigs();
    }
    while (configData.active_openai_providers.length < 2) {
        configData.active_openai_providers.push({ provider_id: "", model: "" });
    }
    const configs = configData.active_openai_providers;
    const targetIdx = slot - 1;
    const currentIdx = configs.findIndex(c => c.provider_id === id);

    if (currentIdx >= 0 && currentIdx !== targetIdx) {
        // 已在其他 slot，与目标 slot 互换
        const tmp = { ...configs[targetIdx] };
        configs[targetIdx] = { ...configs[currentIdx] };
        configs[currentIdx] = tmp;
    } else if (currentIdx < 0) {
        // 不在任何 slot，直接赋值到目标 slot
        configs[targetIdx] = {
            provider_id: id,
            key_index: provider?.active_message_key_index ?? provider?.active_key_index ?? 0,
            model: configs[targetIdx].model || "",
            retry_attempts: configs[targetIdx].retry_attempts,
            timeout_seconds: configs[targetIdx].timeout_seconds,
        };
    }
    // currentIdx === targetIdx：已是该 slot，无需操作

    configData.active_openai_providers = configs.slice(0, 2);
    configData.active_provider = configData.active_openai_providers[0]?.provider_id || id;
    await saveConfig(configData);
}

async function activateAnthropicProviderSlot(id, slot) {
    const provider = configData.providers.find(p => p.id === id);
    if (!Array.isArray(configData.active_anthropic_providers)) {
        configData.active_anthropic_providers = getActiveAnthropicConfigs();
    }
    while (configData.active_anthropic_providers.length < 2) {
        configData.active_anthropic_providers.push({ provider_id: "", model: "" });
    }
    const configs = configData.active_anthropic_providers;
    const targetIdx = slot - 1;
    const currentIdx = configs.findIndex(c => c.provider_id === id);

    if (currentIdx >= 0 && currentIdx !== targetIdx) {
        // 已在其他 slot，与目标 slot 互换
        const tmp = { ...configs[targetIdx] };
        configs[targetIdx] = { ...configs[currentIdx] };
        configs[currentIdx] = tmp;
    } else if (currentIdx < 0) {
        // 不在任何 slot，直接赋值到目标 slot
        configs[targetIdx] = {
            provider_id: id,
            key_index: provider?.active_message_key_index ?? provider?.active_key_index ?? 0,
            model: configs[targetIdx].model || "",
            retry_attempts: configs[targetIdx].retry_attempts,
            timeout_seconds: configs[targetIdx].timeout_seconds,
        };
    }

    configData.active_anthropic_providers = configs.slice(0, 2);
    await saveConfig(configData);
}

async function selectOpenaiKey(providerId, keyIndex, slot) {
    const cfg = getOpenaiSlotConfig(slot);
    if (cfg.provider_id === providerId) {
        cfg.key_index = keyIndex;
        configData.active_openai_providers = configData.active_openai_providers.slice(0, 2);
        await saveConfig(configData);
    }
}

async function selectAnthropicKey(providerId, keyIndex, slot) {
    const cfg = getAnthropicSlotConfig(slot);
    if (cfg.provider_id === providerId) {
        cfg.key_index = keyIndex;
        configData.active_anthropic_providers = configData.active_anthropic_providers.slice(0, 2);
        await saveConfig(configData);
    }
}

async function saveOpenaiSlotRetryAttempts(slot, attempts) {
    const cfg = getOpenaiSlotConfig(slot);
    cfg.retry_attempts = parseInt(attempts, 10) || 3;
    configData.active_openai_providers = configData.active_openai_providers.slice(0, 2);
    await saveConfig(configData);
}

async function saveOpenaiSlotTimeout(slot, timeoutSeconds) {
    const cfg = getOpenaiSlotConfig(slot);
    cfg.timeout_seconds = Math.min(3600, Math.max(1, parseInt(timeoutSeconds, 10) || 300));
    configData.active_openai_providers = configData.active_openai_providers.slice(0, 2);
    await saveConfig(configData);
}

async function saveAnthropicSlotRetryAttempts(slot, attempts) {
    const cfg = getAnthropicSlotConfig(slot);
    cfg.retry_attempts = parseInt(attempts, 10) || 3;
    configData.active_anthropic_providers = configData.active_anthropic_providers.slice(0, 2);
    await saveConfig(configData);
}

async function saveAnthropicSlotTimeout(slot, timeoutSeconds) {
    const cfg = getAnthropicSlotConfig(slot);
    cfg.timeout_seconds = Math.min(3600, Math.max(1, parseInt(timeoutSeconds, 10) || 300));
    configData.active_anthropic_providers = configData.active_anthropic_providers.slice(0, 2);
    await saveConfig(configData);
}

function switchProviderTab(tab) {
    currentProviderTab = tab;
    document.querySelectorAll('.inline-tab').forEach(el => {
        el.classList.toggle('active', el.dataset.tab === tab);
    });
    renderProviderCards();
}

function toggleProviderFilter(tagValue) {
    if (selectedProviderTags.includes(tagValue)) {
        selectedProviderTags = selectedProviderTags.filter(value => value !== tagValue);
    } else {
        selectedProviderTags.push(tagValue);
    }
    renderProviderCards();
}

function renderProviderFilterBar() {
    const bar = document.getElementById("providerFilterBar");
    if (!bar) return;
    bar.innerHTML = PROVIDER_TAGS.map(tag => {
        const active = selectedProviderTags.includes(tag.value);
        return `<button class="provider-filter-btn${active ? " active" : ""}" onclick="toggleProviderFilter('${tag.value}')">${tag.label}</button>`;
    }).join("");
}

function providerMatchesSelectedTags(provider) {
    if (selectedProviderTags.length === 0) return true;
    const providerTags = getProviderTags(provider);
    return selectedProviderTags.every(tag => providerTags.includes(tag));
}

// ==================== 服务商搜索（名称 / 描述模糊匹配） ====================

// 空格分词，每个词都要命中才算匹配，顺序无关。
function getProviderSearchTerms() {
    return providerSearchKeyword.toLowerCase().split(/\s+/).filter(Boolean);
}

function providerMatchesSearch(provider) {
    const terms = getProviderSearchTerms();
    if (terms.length === 0) return true;
    const haystack = `${provider.name || ""} ${provider.description || ""}`.toLowerCase();
    return terms.every(term => haystack.includes(term));
}

function onProviderSearchInput(value) {
    providerSearchKeyword = value.trim();
    const clearBtn = document.getElementById("providerSearchClear");
    if (clearBtn) clearBtn.hidden = !value;
    renderProviderCards();
}

function clearProviderSearch() {
    const input = document.getElementById("providerSearchInput");
    if (input) input.value = "";
    onProviderSearchInput("");
    input?.focus();
}

function onProviderSearchKeydown(event) {
    if (event.key === "Escape") {
        event.preventDefault();
        clearProviderSearch();
    }
}

// 页面片段每次路由都会重建，需把内存中的关键词回填到输入框。
function syncProviderSearchInput() {
    const input = document.getElementById("providerSearchInput");
    if (input) input.value = providerSearchKeyword;
    const clearBtn = document.getElementById("providerSearchClear");
    if (clearBtn) clearBtn.hidden = !providerSearchKeyword;
}

function updateProviderSearchCount(matched) {
    const countEl = document.getElementById("providerSearchCount");
    if (!countEl) return;
    countEl.hidden = !providerSearchKeyword;
    countEl.textContent = providerSearchKeyword ? `${matched} 个结果` : "";
}

// 转义后再插入高亮标签，避免服务商名称/描述里的 HTML 被执行。
function highlightProviderText(text) {
    const raw = String(text ?? "");
    const terms = getProviderSearchTerms();
    if (!raw || terms.length === 0) return escapeHtml(raw);

    const lower = raw.toLowerCase();
    const ranges = [];
    terms.forEach(term => {
        let from = 0;
        while (from <= lower.length - term.length) {
            const idx = lower.indexOf(term, from);
            if (idx < 0) break;
            ranges.push([idx, idx + term.length]);
            from = idx + term.length;
        }
    });
    if (ranges.length === 0) return escapeHtml(raw);

    // 多个词的命中区间可能重叠，先按起点排序再合并。
    ranges.sort((a, b) => a[0] - b[0]);
    const merged = [ranges[0]];
    for (const [start, end] of ranges.slice(1)) {
        const last = merged[merged.length - 1];
        if (start <= last[1]) {
            last[1] = Math.max(last[1], end);
        } else {
            merged.push([start, end]);
        }
    }

    let html = "";
    let cursor = 0;
    for (const [start, end] of merged) {
        html += escapeHtml(raw.slice(cursor, start));
        html += `<mark class="provider-search-hit">${escapeHtml(raw.slice(start, end))}</mark>`;
        cursor = end;
    }
    return html + escapeHtml(raw.slice(cursor));
}

function renderProviderTags(provider) {
    return getProviderTags(provider)
        .sort((a, b) => {
            const idxA = PROVIDER_TAGS.findIndex(t => t.value === a);
            const idxB = PROVIDER_TAGS.findIndex(t => t.value === b);
            return idxA - idxB;
        })
        .map(tagValue => {
            const tag = PROVIDER_TAGS.find(item => item.value === tagValue);
            return tag ? `<span class="provider-tag">${tag.label}</span>` : "";
        }).join("");
}

async function showProviderModelMapModal(providerId) {
    ensureGeminiModelControls();
    editingModelMapProviderId = providerId;
    editingModelMapDraft = null;
    fetchedProviderModels = { openai: [], anthropic: [], gemini: [] };
    const provider = configData.providers.find(p => p.id === providerId);
    if (!provider) return;
    document.getElementById("providerModelMapModalTitle").textContent = `${provider.name} - 模型映射配置`;
    resetProviderModelMapForm();
    document.getElementById("providerModelMapModal").classList.add("show");

    try {
        const resp = await adminFetch(apiUrl(`/model-map?provider=${encodeURIComponent(providerId)}`));
        const data = await resp.json();
        renderModelMapForProvider(data, "modal");
    } catch (e) {
        showToast("加载模型映射失败: " + e.message, "error");
        return;
    }

    await doFetchProviderModels().catch(() => {});
}

async function showDraftProviderModelMap() {
    ensureGeminiModelControls();
    const baseUrl = document.getElementById("providerBaseUrl").value.trim();
    const apiKey = document.getElementById("providerApiKey").value.trim();
    if (!baseUrl || !apiKey) {
        showToast("请先填写 Base URL 和 API Key", "error");
        return;
    }
    try {
        const parsed = new URL(baseUrl);
        if (!['http:', 'https:'].includes(parsed.protocol)) throw new Error();
    } catch (e) {
        showToast("Base URL 必须是有效的 HTTP(S) 地址", "error");
        return;
    }

    editingModelMapProviderId = null;
    editingModelMapDraft = { baseUrl, apiKey };
    fetchedProviderModels = { openai: [], anthropic: [], gemini: [] };
    const name = document.getElementById("providerName").value.trim() || "未保存服务商";
    document.getElementById("providerModelMapModalTitle").textContent = `${name} - 模型映射配置（草稿）`;
    resetProviderModelMapForm();
    document.getElementById("providerModelMapModal").classList.add("show");

    try {
        if (draftProviderModelMap) {
            renderModelMapForProvider(draftProviderModelMap, "modal");
        } else {
            const resp = await adminFetch(apiUrl("/model-map?scope=global"));
            if (!resp.ok) throw new Error(await resp.text());
            renderModelMapForProvider(await resp.json(), "modal");
        }
    } catch (e) {
        showToast("加载模型映射失败: " + e.message, "error");
        return;
    }

    await doFetchProviderModels().catch(() => {});
}

async function saveProviderModelMap() {
    if (!editingModelMapProviderId && !editingModelMapDraft) return;
    const newMap = {
        openai: {
            low: getModelValue("modal", "openai", "low"),
            medium: getModelValue("modal", "openai", "medium"),
            high: getModelValue("modal", "openai", "high"),
            other: getOtherModelRule("openai"),
        },
        gemini: {
            low: getModelValue("modal", "gemini", "low"),
            medium: getModelValue("modal", "gemini", "medium"),
            high: getModelValue("modal", "gemini", "high"),
            other: getOtherModelRule("gemini"),
        },
        anthropic: {
            low: getModelValue("modal", "anthropic", "low"),
            medium: getModelValue("modal", "anthropic", "medium"),
            high: getModelValue("modal", "anthropic", "high"),
            other: getOtherModelRule("anthropic"),
        },
    };
    for (const type of MODEL_PROTOCOLS) {
        if (newMap[type].other.mode === "override" && !newMap[type].other.model) {
            showToast(`${{openai: "OpenAI", anthropic: "Anthropic", gemini: "Gemini"}[type]} 选择统一使用指定模型时，必须填写目标模型`, "error");
            return;
        }
    }
    if (editingModelMapDraft) {
        draftProviderModelMap = newMap;
        document.getElementById("providerDraftModelMapStatus").textContent = "已配置模型映射";
        renderModelMapForProvider(newMap, "modal");
        showToast("模型映射已保存到本地草稿", "success");
        return;
    }
    try {
        const resp = await adminFetch(apiUrl(`/model-map?provider=${encodeURIComponent(editingModelMapProviderId)}`), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(newMap),
        });
        if (!resp.ok) {
            const error = await resp.json().catch(() => ({}));
            throw new Error(error.detail || resp.statusText);
        }
        const data = await resp.json();
        const provider = configData?.providers?.find(p => p.id === editingModelMapProviderId);
        if (provider) {
            provider.model_map = data;
        }
        renderModelMapForProvider(data, "modal");
        showToast("模型映射已保存", "success");
    } catch (e) {
        showToast("保存失败: " + e.message, "error");
    }
}

async function resetProviderModelMap() {
    if (!editingModelMapProviderId && !editingModelMapDraft) return;
    if (!confirm("确定要重置为全局默认映射吗？")) return;
    if (editingModelMapDraft) {
        try {
            const resp = await adminFetch(apiUrl("/model-map?scope=global"));
            if (!resp.ok) throw new Error(await resp.text());
            draftProviderModelMap = null;
            document.getElementById("providerDraftModelMapStatus").textContent = "使用全局默认映射";
            renderModelMapForProvider(await resp.json(), "modal");
            showToast("草稿已重置为全局默认映射", "success");
        } catch (e) {
            showToast("重置失败: " + e.message, "error");
        }
        return;
    }
    try {
        const resp = await adminFetch(apiUrl(`/model-map/reset?provider=${encodeURIComponent(editingModelMapProviderId)}`), { method: "POST" });
        if (!resp.ok) throw new Error(await resp.text());
        const data = await resp.json();
        const provider = configData?.providers?.find(p => p.id === editingModelMapProviderId);
        if (provider) {
            delete provider.model_map;
        }
        renderModelMapForProvider(data, "modal");
        showToast("已重置为全局默认映射", "success");
    } catch (e) {
        showToast("重置失败: " + e.message, "error");
    }
}

async function doFetchProviderModels() {
    const resp = await adminFetch(apiUrl("/provider-models/discover"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(getModelProviderRequestData()),
    });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || resp.statusText);
    }
    const data = await resp.json();
    fetchedProviderModels.openai = data.openai_models || [];
    fetchedProviderModels.anthropic = data.anthropic_models || [];
    fetchedProviderModels.gemini = data.gemini_models || [];

    MODEL_PROTOCOLS.forEach(type => {
        ["low", "medium", "high", "other"].forEach(tier => {
            const current = getModelValue("modal", type, tier);
            buildModelOptions("modal", type, tier, current, true);
        });
    });

    const total = MODEL_PROTOCOLS.reduce((sum, type) => sum + fetchedProviderModels[type].length, 0);
    showToast(`已获取 ${total} 个模型（OpenAI: ${fetchedProviderModels.openai.length}，Anthropic: ${fetchedProviderModels.anthropic.length}，Gemini: ${fetchedProviderModels.gemini.length}）`, "success");
}

async function fetchProviderModels() {
    if (!editingModelMapProviderId && !editingModelMapDraft) return;
    const btn = document.getElementById("fetchProviderModelsBtn");
    btn.disabled = true;
    btn.textContent = "获取中...";
    try {
        await doFetchProviderModels();
    } catch (e) {
        showToast("获取模型失败：" + e.message, "error");
    } finally {
        btn.disabled = false;
        btn.textContent = "获取服务商模型";
    }
}

// ==================== 模型可用性测试 ====================

const TIER_LABELS = { low: "Low", medium: "Medium", high: "High", other: "其他模型目标" };
const BATCH_TEST_CONCURRENCY = 3;
let batchTestRunning = false;

function escapeModelText(text) {
    return escapeHtml(text);
}

function getOpenaiTestEndpoint() {
    return document.getElementById("modelTestEndpoint")?.value || "/v1/chat/completions";
}

function onModelTestEndpointChange() {
    const batchSelect = document.getElementById("batchTestEndpoint");
    if (batchSelect) batchSelect.value = getOpenaiTestEndpoint();
}

async function requestModelTest(type, model) {
    const resp = await adminFetch(apiUrl("/provider-models/test"), {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
            ...getModelProviderRequestData(),
            model,
            api_type: type,
            endpoint: type === "gemini" ? `/v1beta/models/${encodeURIComponent(model.replace(/^models\//, ""))}:generateContent` : type === "openai" ? getOpenaiTestEndpoint() : "/v1/messages",
        }),
    });
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || resp.statusText);
    }
    return await resp.json();
}

async function testTierModel(type, tier) {
    if (!editingModelMapProviderId && !editingModelMapDraft) return;
    const model = getModelValue("modal", type, tier);
    if (!model) {
        showToast(`${TIER_LABELS[tier]} 未配置模型`, "error");
        return;
    }
    const btn = document.getElementById(`tier-test-${type}-${tier}`);
    if (btn) {
        btn.disabled = true;
        btn.textContent = "测试中";
    }
    try {
        const result = await requestModelTest(type, model);
        showToast(`${model}：${result.message}`, result.ok ? "success" : "error");
    } catch (e) {
        showToast(`${model} 测试失败：${e.message}`, "error");
    } finally {
        if (btn) {
            btn.disabled = false;
            btn.textContent = "测试";
        }
    }
}

function collectBatchTestModels() {
    const groups = [
        { type: "openai", title: "OpenAI 兼容", endpoint: getOpenaiTestEndpoint() },
        { type: "anthropic", title: "Anthropic 兼容", endpoint: "/v1/messages" },
        { type: "gemini", title: "Gemini 原生", endpoint: "/v1beta/models/{model}:generateContent" },
    ];
    return groups.map(group => {
        const seen = new Set();
        const models = [];
        // 已配置的映射模型排在前面，其余为已获取的服务商模型。
        const tiers = ["high", "medium", "low"];
        if (getOtherModelMode(group.type) === "override") tiers.push("other");
        tiers.forEach(tier => {
            const model = getModelValue("modal", group.type, tier);
            if (model && !seen.has(model)) {
                seen.add(model);
                models.push({ model, tierLabel: TIER_LABELS[tier] });
            }
        });
        (fetchedProviderModels[group.type] || []).forEach(model => {
            if (!seen.has(model)) {
                seen.add(model);
                models.push({ model, tierLabel: "" });
            }
        });
        return { ...group, models };
    }).filter(group => group.models.length > 0);
}

function showBatchModelTestModal() {
    if (!editingModelMapProviderId && !editingModelMapDraft) return;
    const provider = configData?.providers?.find(p => p.id === editingModelMapProviderId);
    const draftName = document.getElementById("providerName")?.value.trim();
    document.getElementById("batchModelTestTitle").textContent =
        `批量测试模型${provider ? " - " + provider.name : (draftName ? " - " + draftName + "（草稿）" : "")}`;
    document.getElementById("batchTestEndpoint").value = getOpenaiTestEndpoint();

    const groups = collectBatchTestModels();
    const list = document.getElementById("batchTestModelList");
    if (groups.length === 0) {
        list.innerHTML = '<div class="test-empty">暂无可测试模型，请先配置映射或点击「获取服务商模型」</div>';
    } else {
        list.innerHTML = groups.map(group => `
            <section class="test-group">
                <div class="test-group-title">
                    ${group.title}
                    <span class="test-protocol" data-type="${group.type}">${group.endpoint}</span>
                    <span class="test-group-count">${group.models.length} 个模型</span>
                </div>
                ${group.models.map(item => `
                    <div class="test-model-row" data-type="${group.type}" data-model="${escapeModelText(item.model)}">
                        <input class="test-model-check" type="checkbox" checked onchange="updateBatchTestCount()">
                        <span class="test-model-name" title="${escapeModelText(item.model)}"><span class="test-model-id">${escapeModelText(item.model)}</span>${item.tierLabel ? `<span class="test-tier-tag">${item.tierLabel}</span>` : ""}</span>
                        <span class="test-status">未测试</span>
                        <button class="btn btn-outline test-one" onclick="testOneBatchRow(this)">测试</button>
                    </div>
                `).join("")}
            </section>
        `).join("");
    }
    document.getElementById("batchTestSelectAll").checked = true;
    document.getElementById("batchTestSummary").textContent = "请选择模型后开始测试";
    updateBatchTestCount();
    document.getElementById("batchModelTestModal").classList.add("show");
}

function onBatchTestEndpointChange() {
    const endpoint = document.getElementById("batchTestEndpoint").value;
    const mainSelect = document.getElementById("modelTestEndpoint");
    if (mainSelect) mainSelect.value = endpoint;
    document.querySelectorAll('.test-protocol[data-type="openai"]').forEach(el => {
        el.textContent = endpoint;
    });
}

function batchTestRows() {
    return [...document.querySelectorAll("#batchTestModelList .test-model-row")];
}

function updateBatchTestCount() {
    const checks = [...document.querySelectorAll("#batchTestModelList .test-model-check")];
    const selected = checks.filter(c => c.checked).length;
    document.getElementById("batchTestSelectedCount").textContent = `已选择 ${selected} 个模型`;
    const selectAll = document.getElementById("batchTestSelectAll");
    selectAll.checked = checks.length > 0 && selected === checks.length;
    selectAll.indeterminate = selected > 0 && selected < checks.length;
}

function toggleAllBatchTestModels(checked) {
    document.querySelectorAll("#batchTestModelList .test-model-check").forEach(c => { c.checked = checked; });
    updateBatchTestCount();
}

function clearBatchTestResults() {
    document.querySelectorAll("#batchTestModelList .test-status").forEach(el => {
        el.textContent = "未测试";
        el.className = "test-status";
        el.removeAttribute("title");
    });
    document.getElementById("batchTestSummary").textContent = "请选择模型后开始测试";
}

function setBatchTestStatus(row, text, state, title = "") {
    const status = row.querySelector(".test-status");
    status.textContent = text;
    status.className = `test-status${state ? " " + state : ""}`;
    if (title) {
        status.title = title;
    } else {
        status.removeAttribute("title");
    }
}

async function testBatchRow(row) {
    const button = row.querySelector(".test-one");
    setBatchTestStatus(row, "测试中…", "testing");
    if (button) button.disabled = true;
    try {
        const result = await requestModelTest(row.dataset.type, row.dataset.model);
        setBatchTestStatus(row, result.message, result.ok ? "success" : "failed", result.message);
        return result.ok;
    } catch (e) {
        setBatchTestStatus(row, `失败：${e.message}`, "failed", e.message);
        return false;
    } finally {
        if (button) button.disabled = false;
    }
}

async function testOneBatchRow(button) {
    await testBatchRow(button.closest(".test-model-row"));
    updateBatchTestSummary();
}

function updateBatchTestSummary() {
    const success = document.querySelectorAll("#batchTestModelList .test-status.success").length;
    const failed = document.querySelectorAll("#batchTestModelList .test-status.failed").length;
    document.getElementById("batchTestSummary").textContent = `测试结果：${success} 个可用，${failed} 个失败`;
}

async function runBatchModelTest() {
    if (batchTestRunning) return;
    const selected = batchTestRows().filter(row => row.querySelector(".test-model-check").checked);
    if (selected.length === 0) {
        document.getElementById("batchTestSummary").textContent = "请至少选择一个模型";
        return;
    }
    const btn = document.getElementById("batchTestRunBtn");
    batchTestRunning = true;
    btn.disabled = true;
    btn.textContent = "批量测试中…";

    let cursor = 0;
    let done = 0;
    const workers = Array.from({ length: Math.min(BATCH_TEST_CONCURRENCY, selected.length) }, async () => {
        while (cursor < selected.length) {
            const row = selected[cursor++];
            await testBatchRow(row);
            done++;
            btn.textContent = `批量测试中… ${done}/${selected.length}`;
        }
    });
    try {
        await Promise.all(workers);
    } finally {
        batchTestRunning = false;
        btn.disabled = false;
        btn.textContent = "测试已选模型";
        updateBatchTestSummary();
    }
}

function getImageProviderModelState(provider) {
    const signature = JSON.stringify([provider.base_url, provider.active_key_index ?? 0,
        (provider.keys || []).map(getKeyValue)]);
    let state = imageProviderModelLists.get(provider.id);
    if (!state || state.signature !== signature) {
        state = { signature, models: [], status: "idle", error: "", promise: null };
        imageProviderModelLists.set(provider.id, state);
    }
    return state;
}

function renderImageSlotModel(provider, cfg, slot) {
    const state = getImageProviderModelState(provider);
    const customSelected = !!cfg.model && !state.models.includes(cfg.model);
    const options = state.models.map(model => `<option value="${escapeHtml(model)}" ${cfg.model === model ? "selected" : ""}>${escapeHtml(model)}</option>`).join("");
    const status = state.status === "loading" ? "正在获取服务商模型…"
        : state.error ? `获取失败：${state.error}`
        : state.status === "loaded" ? `已获取 ${state.models.length} 个模型${state.models.length ? "" : "，可自定义输入"}`
        : "从当前服务商获取模型列表";
    return `
        <div class="image-slot-model" data-image-model-slot="${slot}" onclick="event.stopPropagation();">
            <span>生图${slot}模型</span>
            <select aria-label="生图${slot}模型" onchange="onImageModelSelectChange(this, ${slot})">
                <option value="" ${!cfg.model ? "selected" : ""}>使用客户端模型</option>
                ${options}
                <option value="__custom__" ${customSelected ? "selected" : ""}>自定义输入...</option>
            </select>
            <input type="text" class="${customSelected ? "show" : ""}" value="${customSelected ? escapeHtml(cfg.model) : ""}" placeholder="输入自定义模型名" onchange="onImageModelCustomInput(this, ${slot})">
            <div class="image-model-tools">
                <button type="button" class="btn btn-outline" onclick="fetchImageProviderModels(getImageSlotConfig(${slot}).provider_id, true)" ${state.status === "loading" ? "disabled" : ""}>${state.status === "loading" ? "获取中…" : "刷新模型"}</button>
                <small role="status">${escapeHtml(status)}</small>
            </div>
        </div>
    `;
}

function updateImageModelControls(providerId) {
    const provider = configData?.providers?.find(p => p.id === providerId);
    if (!provider) return;
    const configs = getActiveImageConfigs();
    document.querySelectorAll("[data-image-model-slot]").forEach(wrapper => {
        const slot = Number(wrapper.dataset.imageModelSlot);
        const cfg = configs[slot - 1];
        if (cfg?.provider_id !== providerId) return;
        // Do not replace an input while a custom model is being typed.
        if (wrapper.querySelector("input") === document.activeElement) {
            wrapper.addEventListener("focusout", () => {
                setTimeout(() => updateImageModelControls(providerId), 0);
            }, { once: true });
            return;
        }
        wrapper.outerHTML = renderImageSlotModel(provider, cfg, slot);
    });
}

async function fetchImageProviderModels(providerId, refresh = false) {
    const provider = configData?.providers?.find(p => p.id === providerId);
    if (!provider) return;
    const state = getImageProviderModelState(provider);
    if (state.status === "loading") return state.promise;
    if (!refresh && state.status !== "idle") return;
    state.status = "loading";
    state.error = "";
    updateImageModelControls(providerId);
    state.promise = (async () => {
        try {
            const resp = await adminFetch(apiUrl("/provider-models/discover"), {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ provider: providerId }),
            });
            const data = await resp.json();
            if (!resp.ok) throw new Error(data.detail || resp.statusText || "获取模型失败");
            const models = [...(data.openai_models || []), ...(data.anthropic_models || [])];
            state.models = [...new Set(models.filter(model => typeof model === "string" && model.trim()))].sort();
            state.status = "loaded";
        } catch (error) {
            state.status = "error";
            state.error = error.message;
        } finally {
            if (imageProviderModelLists.get(providerId) === state) updateImageModelControls(providerId);
        }
    })();
    return state.promise;
}

function onImageModelSelectChange(selectEl, slot) {
    const wrapper = selectEl.closest(".image-slot-model");
    const input = wrapper.querySelector("input");
    if (selectEl.value === "__custom__") {
        input.classList.add("show");
        input.focus();
        return;
    }
    input.classList.remove("show");
    input.value = "";
    saveImageSlotModel(slot, selectEl.value);
}

function onImageModelCustomInput(inputEl, slot) {
    saveImageSlotModel(slot, inputEl.value);
}

let providerCardsObserver = null;

function observeProviderCards(list) {
    providerCardsObserver?.disconnect();
    providerCardsObserver = null;
    const cards = Array.from(list.querySelectorAll('.provider-card'));
    const masonry = cards.length > 0 && typeof ResizeObserver === 'function';
    list.classList.toggle('is-masonry', masonry);
    if (!masonry) return;
    const reflow = () => {
        if (!list.isConnected) {
            observer.disconnect();
            return;
        }
        const gap = parseFloat(window.getComputedStyle(list).getPropertyValue('--provider-card-gap')) || 18;
        const spans = cards.map(card => Math.ceil(card.getBoundingClientRect().height + gap));
        cards.forEach((card, index) => {card.style.gridRowEnd = 'span ' + spans[index];});
    };
    const observer = new ResizeObserver(reflow);
    providerCardsObserver = observer;
    reflow();
    cards.forEach(card => observer.observe(card));
}

function renderProviderCards() {
    if (!configData) return;
    renderProviderFilterBar();
    const imageConfigs = getActiveImageConfigs();
    const activeImageIds = imageConfigs.map(cfg => cfg.provider_id).filter(Boolean);
    const openaiConfigs = getActiveOpenaiConfigs();
    const activeOpenaiIds = openaiConfigs.map(cfg => cfg.provider_id).filter(Boolean);
    const anthropicConfigs = getActiveAnthropicConfigs();
    const activeAnthropicIds = anthropicConfigs.map(cfg => cfg.provider_id).filter(Boolean);
    const geminiConfigs = getActiveGeminiConfigs();
    const activeGeminiIds = geminiConfigs.map(cfg => cfg.provider_id).filter(Boolean);

    const activeId = currentProviderTab === 'image' ? activeImageIds[0] : activeOpenaiIds[0];

    const list = document.getElementById("providerList");
    list.innerHTML = "";
    const sorted = [...configData.providers]
        .filter(provider => currentProviderTab === 'archive' ? !!provider.archived : !provider.archived)
        .filter(providerMatchesSelectedTags)
        .filter(providerMatchesSearch)
        .sort((a, b) => {
            if (currentProviderTab === 'image') {
                const slotA = activeImageIds.indexOf(a.id);
                const slotB = activeImageIds.indexOf(b.id);
                if (slotA >= 0 || slotB >= 0) {
                    if (slotA < 0) return 1;
                    if (slotB < 0) return -1;
                    return slotA - slotB;
                }
            }
            if (currentProviderTab === 'message') {
                // 排序键：OPEN-1=0, OPEN-2=1, CLAUDE-1=2, CLAUDE-2=3, 未激活=4
                const msgRank = (id) => {
                    const oi = activeOpenaiIds.indexOf(id);
                    if (oi >= 0) return oi; // 0 or 1
                    const ai = activeAnthropicIds.indexOf(id);
                    if (ai >= 0) return 2 + ai;
                    const gi = activeGeminiIds.indexOf(id);
                    if (gi >= 0) return 4 + gi;
                    return 6;
                };
                const rankA = msgRank(a.id);
                const rankB = msgRank(b.id);
                if (rankA < 6 || rankB < 6) return rankA - rankB;
            }
            if (a.id === activeId) return -1;
            if (b.id === activeId) return 1;
            return getProviderSortLevel(b) - getProviderSortLevel(a);
        });
    updateProviderSearchCount(sorted.length);
    if (sorted.length === 0) {
        if (providerSearchKeyword || selectedProviderTags.length) {
            list.innerHTML = emptyStateMarkup({title: '没有匹配的服务商', description: providerSearchKeyword ? `没有找到与“${providerSearchKeyword}”匹配的服务商，试试其他关键词或清除筛选。` : '当前标签组合下没有服务商，可以清除筛选查看全部。', icon: 'search', action: 'reset-providers', actionLabel: '清除筛选'});
        } else {
            list.innerHTML = currentProviderTab === 'archive'
                ? emptyStateMarkup({title: '还没有归档的服务商', description: '暂时不用的服务商可以归档，连接信息与模型映射会保留，随时可以恢复。', icon: 'archive'})
                : emptyStateMarkup({title: '连接你的第一个服务商', description: '添加服务商的 API 地址与 Key，然后为 OpenAI、Anthropic 或图像生成分配线路。', icon: 'route', action: 'add-provider', actionLabel: '添加服务商'});
        }
        observeProviderCards(list);
        return;
    }
    sorted.forEach(provider => {
        const isActiveOpenai = activeOpenaiIds.includes(provider.id);
        const isActiveAnthropic = activeAnthropicIds.includes(provider.id);
        const isActiveGemini = activeGeminiIds.includes(provider.id);
        const isActiveImage = activeImageIds.includes(provider.id);
        const isActive = currentProviderTab === 'message'
            ? (isActiveOpenai || isActiveAnthropic || isActiveGemini)
            : isActiveImage;
        const card = document.createElement("div");
        card.className = "provider-card" + (isActive ? " active" : "");

        if (currentProviderTab === 'archive') {
            const tagHtml = renderProviderTags(provider);
            const keyCount = (provider.keys || []).length;
            card.className += " archived";
            card.innerHTML = `
                <div class="card-header">
                    <div class="card-title-block">
                        <div class="name">${highlightProviderText(provider.name)}</div>
                        ${tagHtml ? `<div class="provider-tags">${tagHtml}</div>` : ""}
                    </div>
                    <div class="card-header-right">
                        <div class="provider-level-badge">等级 ${getProviderSortLevel(provider)}</div>
                        <div class="badge">已归档</div>
                    </div>
                </div>
                ${provider.description ? `<div class="provider-desc">${highlightProviderText(provider.description)}</div>` : ""}
                <div class="url">${escapeHtml(provider.base_url)}</div>
                <div class="archive-summary">保留 ${keyCount} 个 Key · ${provider.model_map ? "已配置独立模型映射" : "使用全局模型映射"}</div>
                <div class="card-actions">
                    <div class="card-action-section card-management">
                        <span class="card-action-label">管理</span>
                        <div class="management-buttons">
                            <button class="btn btn-outline" onclick="event.stopPropagation(); showProviderModelMapModal('${provider.id}')">模型映射</button>
                            <button class="btn btn-primary" onclick="event.stopPropagation(); restoreProvider('${provider.id}')">恢复</button>
                            <button class="btn btn-ghost delete-provider" onclick="event.stopPropagation(); deleteArchivedProvider('${provider.id}')">永久删除</button>
                        </div>
                    </div>
                </div>
            `;
            list.appendChild(card);
            return;
        }

        let keysHtml = "";
        (provider.keys || []).forEach((entry, idx) => {
            let activeKeyIndex, keyClick;
            if (currentProviderTab === 'message') {
                const openaiSlots = openaiConfigs
                    .map((cfg, slotIndex) => ({ cfg, slot: slotIndex + 1 }))
                    .filter(item => item.cfg.provider_id === provider.id);
                const anthropicSlots = anthropicConfigs
                    .map((cfg, slotIndex) => ({ cfg, slot: slotIndex + 1 }))
                    .filter(item => item.cfg.provider_id === provider.id);
                const geminiSlots = geminiConfigs
                    .map((cfg, slotIndex) => ({ cfg, slot: slotIndex + 1 }))
                    .filter(item => item.cfg.provider_id === provider.id);
                activeKeyIndex = openaiSlots[0]?.cfg.key_index ?? anthropicSlots[0]?.cfg.key_index ?? geminiSlots[0]?.cfg.key_index ?? provider.active_message_key_index ?? provider.active_key_index ?? 0;
                const openaiClicks = openaiSlots.map(item => `selectOpenaiKey('${provider.id}', ${idx}, ${item.slot})`);
                const anthropicClicks = anthropicSlots.map(item => `selectAnthropicKey('${provider.id}', ${idx}, ${item.slot})`);
                const geminiClicks = geminiSlots.map(item => `selectGeminiKey('${provider.id}', ${idx}, ${item.slot})`);
                keyClick = [...openaiClicks, ...anthropicClicks, ...geminiClicks].join(";") || `selectKey('${provider.id}', ${idx})`;
            } else {
                const imageSlots = imageConfigs
                    .map((cfg, slotIndex) => ({ cfg, slot: slotIndex + 1 }))
                    .filter(item => item.cfg.provider_id === provider.id);
                activeKeyIndex = imageSlots[0]?.cfg.key_index ?? provider.active_key_index ?? 0;
                keyClick = imageSlots.map(item => `selectImageKey('${provider.id}', ${idx}, ${item.slot})`).join(";");
            }
            const isActiveKey = idx === activeKeyIndex;
            const keyVal = getKeyValue(entry);
            const remark = getKeyRemark(entry);
            keysHtml += `
                <div class="key-item ${isActiveKey && isActive ? "active-key" : ""}" onclick="event.stopPropagation(); ${keyClick}">
                    <div class="key-radio"></div>
                    <div class="key-text">${escapeHtml(maskKey(keyVal))}</div>
                    ${remark ? `<div class="key-remark" title="${escapeHtml(remark)}">${escapeHtml(remark)}</div>` : ""}
                    <div class="key-actions">
                        <button class="btn btn-ghost" onclick="event.stopPropagation(); showEditRemarkModal('${provider.id}', ${idx})" title="编辑备注">&#9998;</button>
                        <button class="btn btn-ghost" onclick="event.stopPropagation(); removeKey('${provider.id}', ${idx})" title="删除">&#10005;</button>
                    </div>
                </div>
            `;
        });

        const tagHtml = renderProviderTags(provider);

        let slotAssignmentHtml;
        if (currentProviderTab === 'message') {
            slotAssignmentHtml = `
                <div class="card-action-section slot-assignment">
                    <span class="card-action-label">分配线路</span>
                    <div class="slot-groups">
                        <div class="slot-group">
                            <span class="slot-group-name">OpenAI</span>
                            <button class="slot-button ${activeOpenaiIds.indexOf(provider.id) === 0 ? "active" : ""}" onclick="event.stopPropagation(); activateOpenaiProviderSlot('${provider.id}', 1)">1</button>
                            <button class="slot-button ${activeOpenaiIds.indexOf(provider.id) === 1 ? "active" : ""}" onclick="event.stopPropagation(); activateOpenaiProviderSlot('${provider.id}', 2)">2</button>
                        </div>
                        <div class="slot-group">
                            <span class="slot-group-name">Claude</span>
                            <button class="slot-button ${activeAnthropicIds.indexOf(provider.id) === 0 ? "active" : ""}" onclick="event.stopPropagation(); activateAnthropicProviderSlot('${provider.id}', 1)">1</button>
                            <button class="slot-button ${activeAnthropicIds.indexOf(provider.id) === 1 ? "active" : ""}" onclick="event.stopPropagation(); activateAnthropicProviderSlot('${provider.id}', 2)">2</button>
                        </div>
                        <div class="slot-group">
                            <span class="slot-group-name">Gemini</span>
                            <button class="slot-button ${activeGeminiIds.indexOf(provider.id) === 0 ? "active" : ""}" onclick="event.stopPropagation(); activateGeminiProviderSlot('${provider.id}', 1)">1</button>
                            <button class="slot-button ${activeGeminiIds.indexOf(provider.id) === 1 ? "active" : ""}" onclick="event.stopPropagation(); activateGeminiProviderSlot('${provider.id}', 2)">2</button>
                        </div>
                    </div>
                </div>
            `;
        } else {
            slotAssignmentHtml = `
                <div class="card-action-section slot-assignment">
                    <span class="card-action-label">分配线路</span>
                    <div class="slot-groups">
                        <div class="slot-group">
                            <span class="slot-group-name">生图</span>
                            <button class="slot-button ${activeImageIds.indexOf(provider.id) === 0 ? "active" : ""}" onclick="event.stopPropagation(); activateImageProviderSlot('${provider.id}', 1)">1</button>
                            <button class="slot-button ${activeImageIds.indexOf(provider.id) === 1 ? "active" : ""}" onclick="event.stopPropagation(); activateImageProviderSlot('${provider.id}', 2)">2</button>
                        </div>
                    </div>
                </div>
            `;
        }

        let badgeText;
        if (currentProviderTab === 'message') {
            const badges = [];
            if (isActiveOpenai) badges.push(`OPEN-${activeOpenaiIds.indexOf(provider.id) + 1}`);
            if (isActiveAnthropic) badges.push(`CLAUDE-${activeAnthropicIds.indexOf(provider.id) + 1}`);
            if (isActiveGemini) badges.push(`GEMINI-${activeGeminiIds.indexOf(provider.id) + 1}`);
            badgeText = badges.length > 0 ? `<span class="badge-dot"></span>${badges.join(" · ")}` : "未激活";
        } else {
            badgeText = isActiveImage ? `<span class="badge-dot"></span>生图-${activeImageIds.indexOf(provider.id) + 1}` : "未激活";
        }

        const imageModelHtml = currentProviderTab === 'image' && isActiveImage
            ? imageConfigs.map((cfg, index) => {
                if (cfg.provider_id !== provider.id) return "";
                return renderImageSlotModel(provider, cfg, index + 1);
            }).join("")
            : "";

        card.innerHTML = `
            <div class="card-header">
                <div class="card-title-block">
                    <div class="name">${highlightProviderText(provider.name)}</div>
                    ${tagHtml ? `<div class="provider-tags">${tagHtml}</div>` : ""}
                </div>
                <div class="card-header-right">
                    <div class="provider-level-badge">等级 ${getProviderSortLevel(provider)}</div>
                    <div class="badge">${badgeText}</div>
                </div>
            </div>
            ${provider.description ? `<div class="provider-desc">${highlightProviderText(provider.description)}</div>` : ""}
            <div class="url">${escapeHtml(provider.base_url)}</div>
            ${imageModelHtml}
            <div class="key-list">${keysHtml || '<div class="key-list-empty">尚未添加 API Key · 添加后即可分配线路</div>'}</div>
            <div class="card-actions">
                ${slotAssignmentHtml}
                <div class="card-action-section card-management">
                    <span class="card-action-label">管理</span>
                    <div class="management-buttons">
                        <button class="btn btn-outline" onclick="event.stopPropagation(); showAddKeyModal('${provider.id}')">+ Key</button>
                        <button class="btn btn-outline" onclick="event.stopPropagation(); showEditProviderModal('${provider.id}')">编辑</button>
                        <button class="btn btn-outline" onclick="event.stopPropagation(); showProviderModelMapModal('${provider.id}')">模型映射</button>
                        <button class="btn btn-ghost delete-provider" onclick="event.stopPropagation(); archiveProvider('${provider.id}')">归档</button>
                    </div>
                </div>
            </div>
        `;
        list.appendChild(card);
    });
    observeProviderCards(list);
    if (currentProviderTab === "image") {
        sorted.filter(provider => activeImageIds.includes(provider.id))
            .forEach(provider => { void fetchImageProviderModels(provider.id); });
    }
}

function maskKey(key) {
    if (!key || key.length < 12) return key || "";
    return key.substring(0, 6) + "****" + key.substring(key.length - 4);
}

async function activateProvider(id) {
    configData.active_provider = id;
    await saveConfig(configData);
}

async function activateImageProvider(id) {
    await activateImageProviderSlot(id, 1);
}

async function activateImageProviderSlot(id, slot) {
    const provider = configData.providers.find(p => p.id === id);
    const cfg = getImageSlotConfig(slot);
    if (cfg.provider_id !== id) cfg.model = "";
    cfg.provider_id = id;
    cfg.key_index = provider?.active_key_index ?? 0;
    configData.active_image_provider = getActiveImageConfigs()[0]?.provider_id || id;
    configData.active_image_providers = configData.active_image_providers.slice(0, 2);
    await saveConfig(configData);
}

async function saveImageSlotModel(slot, model) {
    const cfg = getImageSlotConfig(slot);
    cfg.model = model.trim();
    configData.active_image_providers = configData.active_image_providers.slice(0, 2);
    await saveConfig(configData);
}

async function selectKey(providerId, keyIndex) {
    const provider = configData.providers.find(p => p.id === providerId);
    if (provider) {
        provider.active_message_key_index = keyIndex;
        provider.active_key_index = keyIndex;
        await saveConfig(configData);
    }
}

async function selectImageKey(providerId, keyIndex, slot) {
    const cfg = getImageSlotConfig(slot);
    if (cfg.provider_id === providerId) {
        cfg.key_index = keyIndex;
        configData.active_image_providers = configData.active_image_providers.slice(0, 2);
        await saveConfig(configData);
    }
}

function showAddProviderModal() {
    editingProviderId = null;
    editingModelMapProviderId = null;
    editingModelMapDraft = null;
    draftProviderModelMap = null;
    document.getElementById("providerModalTitle").textContent = "添加服务商";
    document.getElementById("providerName").value = "";
    document.getElementById("providerId").value = "";
    document.getElementById("providerId").disabled = false;
    document.getElementById("providerBaseUrl").value = "";
    document.getElementById("providerApiKey").value = "";
    document.getElementById("providerApiKeyGroup").hidden = false;
    document.getElementById("providerDraftModelMapStatus").textContent = "";
    document.getElementById("providerDescription").value = "";
    document.getElementById("providerSortLevel").value = "0";
    setProviderTagChecks([]);
    document.getElementById("providerProcessSystemPrompt").checked = false;
    document.getElementById("providerKeyRotationEnabled").checked = false;
    document.getElementById("providerModal").classList.add("show");
}

function showEditProviderModal(id) {
    const provider = configData.providers.find(p => p.id === id);
    if (!provider) return;
    editingProviderId = id;
    editingModelMapDraft = null;
    draftProviderModelMap = null;
    document.getElementById("providerModalTitle").textContent = "编辑服务商";
    document.getElementById("providerName").value = provider.name;
    document.getElementById("providerId").value = provider.id;
    document.getElementById("providerId").disabled = true;
    document.getElementById("providerBaseUrl").value = provider.base_url;
    document.getElementById("providerApiKey").value = "";
    document.getElementById("providerApiKeyGroup").hidden = true;
    document.getElementById("providerDescription").value = provider.description || "";
    document.getElementById("providerSortLevel").value = provider.sort_level ?? 0;
    setProviderTagChecks(getProviderTags(provider));
    document.getElementById("providerProcessSystemPrompt").checked = !!provider.process_system_prompt;
    document.getElementById("providerKeyRotationEnabled").checked = provider.key_rotation_enabled === true;
    document.getElementById("providerModal").classList.add("show");
}

async function saveProvider() {
    const name = document.getElementById("providerName").value.trim();
    const id = document.getElementById("providerId").value.trim();
    const baseUrl = document.getElementById("providerBaseUrl").value.trim();
    const apiKey = document.getElementById("providerApiKey").value.trim();
    const description = document.getElementById("providerDescription").value.trim() || null;
    const sortLevel = parseInt(document.getElementById("providerSortLevel").value, 10) || 0;
    const tags = getSelectedProviderTags();
    const processSystemPrompt = document.getElementById("providerProcessSystemPrompt").checked;
    const keyRotationEnabled = document.getElementById("providerKeyRotationEnabled").checked;
    if (!name || !id || !baseUrl) {
        showToast("请填写完整信息", "error");
        return;
    }
    if (editingProviderId) {
        const provider = configData.providers.find(p => p.id === editingProviderId);
        if (provider) {
            provider.name = name;
            provider.base_url = baseUrl;
            provider.description = description;
            provider.sort_level = sortLevel;
            provider.tags = tags;
            provider.process_system_prompt = processSystemPrompt;
            provider.key_rotation_enabled = keyRotationEnabled;
        }
    } else {
        if (configData.providers.find(p => p.id === id)) {
            showToast("ID 已存在", "error");
            return;
        }
        configData.providers.push({
            id, name, base_url: baseUrl,
            description,
            tags,
            keys: apiKey ? [{ key: apiKey, remark: "key1" }] : [],
            active_key_index: 0,
            sort_level: sortLevel,
            process_system_prompt: processSystemPrompt,
            key_rotation_enabled: keyRotationEnabled,
            ...(draftProviderModelMap ? { model_map: draftProviderModelMap } : {}),
        });
    }
    closeModal("providerModal");
    await saveConfig(configData);
}

function removeProviderFromActiveConfig(id) {
    if (configData.active_provider === id) {
        configData.active_provider = "";
    }
    if (configData.active_image_provider === id) {
        configData.active_image_provider = "";
    }
    for (const key of [
        "active_openai_providers",
        "active_anthropic_providers",
        "active_gemini_providers",
        "active_image_providers",
        "active_message_providers",
    ]) {
        if (Array.isArray(configData[key])) {
            configData[key] = configData[key].filter(cfg => cfg.provider_id !== id);
        }
    }
}

async function archiveProvider(id) {
    const provider = configData.providers.find(p => p.id === id);
    if (!provider || !await confirmProviderKeyImpact(id, `确定归档服务商“${provider.name}”？归档后将从通用配置的所有 Slot 中移除。`)) return;
    provider.archived = true;
    removeProviderFromActiveConfig(id);
    await saveConfig(configData);
}

async function restoreProvider(id) {
    const provider = configData.providers.find(p => p.id === id && p.archived);
    if (!provider) return;
    delete provider.archived;
    await saveConfig(configData);
}

async function deleteArchivedProvider(id) {
    const provider = configData.providers.find(p => p.id === id && p.archived);
    if (!provider || !await confirmProviderKeyImpact(id, `永久删除服务商“${provider.name}”？其 Key 和模型映射也会被删除，此操作不可恢复。`)) return;
    removeProviderFromActiveConfig(id);
    configData.providers = configData.providers.filter(p => p.id !== id);
    await saveConfig(configData);
}

async function confirmProviderKeyImpact(providerId, message) {
    try {
        const response = await adminFetch(apiUrl("/access-keys"));
        if (!response.ok) throw new Error("无法检查专用 Key 引用，请稍后重试");
        const data = await response.json();
        const references = data.items.filter(item => [...(item.openai || []), ...(item.anthropic || []), ...(item.gemini || [])].some(slot => slot.provider_id === providerId));
        const warning = references.length ? `\n\n以下专用 Key 仍引用此服务商：${references.map(item => item.name).join("、")}。操作后这些槽位将失效，请到“Key 配置”重新选择服务商。` : "";
        return confirm(message + warning);
    } catch (exc) {
        showToast(exc.message, "error");
        return false;
    }
}

function showAddKeyModal(providerId) {
    addingKeyProviderId = providerId;
    document.getElementById("newKeyValue").value = "";
    document.getElementById("keyModal").classList.add("show");
}

async function saveKey() {
    const raw = document.getElementById("newKeyValue").value.trim();
    if (!raw) {
        showToast("请输入 API Key", "error");
        return;
    }
    const keys = raw.split("\n").map(k => k.trim()).filter(k => k);
    const provider = configData.providers.find(p => p.id === addingKeyProviderId);
    if (provider) {
        const startIdx = provider.keys.length;
        keys.forEach((k, i) => {
            provider.keys.push({ key: k, remark: "key" + (startIdx + i + 1) });
        });
    }
    closeModal("keyModal");
    await saveConfig(configData);
}

async function removeKey(providerId, keyIndex) {
    if (!confirm("确定删除该 Key？")) return;
    const provider = configData.providers.find(p => p.id === providerId);
    if (!provider) return;
    provider.keys.splice(keyIndex, 1);
    if (provider.active_key_index >= provider.keys.length) {
        provider.active_key_index = Math.max(0, provider.keys.length - 1);
    }
    await saveConfig(configData);
}

function showEditRemarkModal(providerId, keyIndex) {
    editingRemarkProviderId = providerId;
    editingRemarkKeyIndex = keyIndex;
    const provider = configData.providers.find(p => p.id === providerId);
    if (!provider) return;
    const entry = provider.keys[keyIndex];
    document.getElementById("remarkValue").value = getKeyRemark(entry);
    document.getElementById("remarkModal").classList.add("show");
}

async function saveRemark() {
    const remark = document.getElementById("remarkValue").value.trim();
    const provider = configData.providers.find(p => p.id === editingRemarkProviderId);
    if (!provider) return;
    const entry = provider.keys[editingRemarkKeyIndex];
    if (typeof entry === "object") {
        entry.remark = remark;
    } else {
        provider.keys[editingRemarkKeyIndex] = { key: entry, remark: remark };
    }
    closeModal("remarkModal");
    await saveConfig(configData);
}

function closeModal(id) {
    document.getElementById(id).classList.remove("show");
}

// 带 data-static 的弹框（表单类）不响应遮罩点击，避免输入时误触关闭
document.querySelectorAll(".modal-overlay:not([data-static])").forEach(overlay => {
    overlay.addEventListener("click", (e) => {
        if (e.target === overlay) overlay.classList.remove("show");
    });
});

function initProviderPage() {
    ensureGeminiModelControls();
    const overview = document.getElementById('currentConfig');
    if (overview) overview.open = !window.matchMedia('(max-width: 760px)').matches;
    currentProviderTab = 'message';
    document.querySelectorAll('.inline-tab').forEach(el => {
        el.classList.toggle('active', el.dataset.tab === 'message');
    });
    syncProviderSearchInput();
    if (!configData) return loadConfig();
    render();
}
