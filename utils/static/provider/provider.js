let configData = null;
let editingProviderId = null;
let addingKeyProviderId = null;
let editingRemarkProviderId = null;
let editingRemarkKeyIndex = null;
let currentProviderTab = 'message';
let selectedProviderTags = [];

let editingModelMapProviderId = null;
let fetchedProviderModels = { openai: [], anthropic: [] };

const PROVIDER_TAGS = [
    { value: "checkin", label: "可签到" },
    { value: "claude", label: "Claude" },
    { value: "openai", label: "OpenAI" },
    { value: "image", label: "可生图" },
];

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
    if (text.includes("生图")) tags.push("image");
    return tags;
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

const IMAGE_MODELS = [
    "gpt-image-1",
    "gpt-image-2",
    "gpt-4o-image",
];

function getComboId(prefix, type, tier) {
    const suffix = `combo-${type}-${tier}`;
    if (prefix) {
        return `${prefix}-${suffix}`;
    }
    return suffix;
}

function buildModelOptions(prefix, type, tier, currentValue, onlyFetched = false) {
    const baseModels = type === "openai" ? OPENAI_MODELS : ANTHROPIC_MODELS;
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

function renderModelMapForProvider(modelMap, prefix) {
    [["openai", OPENAI_MODELS], ["anthropic", ANTHROPIC_MODELS]].forEach(([type]) => {
        ["low", "medium", "high"].forEach(tier => {
            const current = (modelMap[type] || {})[tier] || "";
            buildModelOptions(prefix, type, tier, current);
        });
    });
}

async function loadConfig() {
    try {
        const resp = await fetch(apiUrl("/config"));
        configData = await resp.json();
        render();
    } catch (e) {
        showToast("加载配置失败: " + e.message, "error");
    }
}

async function saveConfig(data) {
    try {
        const resp = await fetch(apiUrl("/config"), {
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

    // 消息服务商 Slot 展示
    const msgConfigs = getActiveMessageConfigs();
    const msgToggle = document.getElementById("msgConcurrentToggle");
    if (msgToggle) msgToggle.checked = !!configData.message_concurrent_enabled;

    const autoSwitchToggle = document.getElementById("msgAutoSwitchToggle");
    if (autoSwitchToggle) autoSwitchToggle.checked = configData.message_auto_switch_enabled !== false;

    msgContainer.innerHTML = msgConfigs.map((cfg, idx) => {
        const provider = configData.providers.find(p => p.id === cfg.provider_id);
        const keyIndex = cfg.key_index ?? provider?.active_message_key_index ?? provider?.active_key_index ?? 0;
        const entry = provider ? (provider.keys || [])[keyIndex] : null;
        const key = entry ? getKeyValue(entry) : "-";
        const remark = entry ? getKeyRemark(entry) : "";
        const retryAttempts = cfg.retry_attempts ?? provider?.retry_attempts ?? 3;
        return `
            <div class="current-image-slot">
                <div class="label">Slot ${idx + 1}</div>
                <div class="value">${provider ? provider.name : "未选择"}</div>
                <div class="value muted">${provider ? provider.base_url : "点击服务商卡片中的 消息" + (idx + 1) + " 选择"}</div>
                <div class="value muted">${provider ? maskKey(key) + (remark ? " (" + remark + ")" : "") : "-"}</div>
                <div class="value muted">${cfg.model || "按模型映射"}</div>
                <div class="retry-control">
                    <span class="retry-label">重试</span>
                    <input type="number" class="retry-input" min="1" max="10" value="${retryAttempts}"
                           onchange="saveMessageSlotRetryAttempts(${idx + 1}, this.value)"
                           onclick="event.stopPropagation();">
                    <span class="retry-unit">次</span>
                </div>
            </div>
        `;
    }).join("");

    const imageConfigs = getActiveImageConfigs();
    imageContainer.innerHTML = imageConfigs.map((cfg, idx) => {
        const provider = configData.providers.find(p => p.id === cfg.provider_id);
        const keyIndex = cfg.key_index ?? provider?.active_key_index ?? 0;
        const entry = provider ? (provider.keys || [])[keyIndex] : null;
        const key = entry ? getKeyValue(entry) : "-";
        const remark = entry ? getKeyRemark(entry) : "";
        return `
            <div class="current-image-slot">
                <div class="label">Slot ${idx + 1}</div>
                <div class="value">${provider ? provider.name : "-"}</div>
                <div class="value muted">${provider ? provider.base_url : "-"}</div>
                <div class="value muted">${maskKey(key)}${remark ? " (" + remark + ")" : ""}</div>
                <div class="value muted">${cfg.model || "未覆盖模型"}</div>
            </div>
        `;
    }).join("");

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

// ==================== 消息 Slot helpers ====================

function getActiveMessageConfigs() {
    let configs = [];
    if (Array.isArray(configData.active_message_providers) && configData.active_message_providers.length > 0) {
        configs = configData.active_message_providers.slice(0, 3);
    } else if (configData.active_provider) {
        configs = [{ provider_id: configData.active_provider, model: "" }];
    }
    while (configs.length < 3) {
        configs.push({ provider_id: "", model: "" });
    }
    return configs;
}

function getMessageSlotConfig(slot) {
    if (!Array.isArray(configData.active_message_providers)) {
        configData.active_message_providers = getActiveMessageConfigs();
    }
    while (configData.active_message_providers.length < slot) {
        configData.active_message_providers.push({ provider_id: "", model: "" });
    }
    return configData.active_message_providers[slot - 1];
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

async function activateMessageProviderSlot(id, slot) {
    const provider = configData.providers.find(p => p.id === id);
    const cfg = getMessageSlotConfig(slot);
    cfg.provider_id = id;
    cfg.key_index = provider?.active_message_key_index ?? provider?.active_key_index ?? 0;
    if (!cfg.model) cfg.model = "";
    configData.active_provider = getActiveMessageConfigs()[0]?.provider_id || id;
    configData.active_message_providers = configData.active_message_providers.slice(0, 3);
    await saveConfig(configData);
}

async function selectMessageKey(providerId, keyIndex, slot) {
    const cfg = getMessageSlotConfig(slot);
    if (cfg.provider_id === providerId) {
        cfg.key_index = keyIndex;
        configData.active_message_providers = configData.active_message_providers.slice(0, 3);
        await saveConfig(configData);
    }
}

function onMessageModelSelectChange(selectEl, slot) {
    const wrapper = selectEl.closest(".image-slot-model");
    const input = wrapper.querySelector("input");
    if (selectEl.value === "__custom__") {
        input.classList.add("show");
        input.focus();
        return;
    }
    input.classList.remove("show");
    input.value = "";
    saveMessageSlotModel(slot, selectEl.value);
}

function onMessageModelCustomInput(inputEl, slot) {
    saveMessageSlotModel(slot, inputEl.value);
}

async function saveMessageSlotModel(slot, model) {
    const cfg = getMessageSlotConfig(slot);
    cfg.model = model.trim();
    configData.active_message_providers = configData.active_message_providers.slice(0, 3);
    await saveConfig(configData);
}

async function saveMessageSlotRetryAttempts(slot, attempts) {
    const cfg = getMessageSlotConfig(slot);
    cfg.retry_attempts = parseInt(attempts, 10) || 3;
    configData.active_message_providers = configData.active_message_providers.slice(0, 3);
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

async function showProviderModelMapModal(providerId) {
    editingModelMapProviderId = providerId;
    fetchedProviderModels = { openai: [], anthropic: [] };
    const provider = configData.providers.find(p => p.id === providerId);
    if (!provider) return;
    document.getElementById("providerModelMapModalTitle").textContent = `${provider.name} - 模型映射配置`;

    [["openai", OPENAI_MODELS], ["anthropic", ANTHROPIC_MODELS]].forEach(([type]) => {
        ["low", "medium", "high"].forEach(tier => {
            const comboEl = document.getElementById(`modal-combo-${type}-${tier}`);
            if (comboEl) {
                comboEl.querySelector("select").value = "";
                comboEl.querySelector("input").value = "";
                comboEl.querySelector("input").classList.remove("show");
            }
        });
    });

    document.getElementById("providerModelMapModal").classList.add("show");

    try {
        const resp = await fetch(apiUrl(`/model-map?provider=${encodeURIComponent(providerId)}`));
        const data = await resp.json();
        renderModelMapForProvider(data, "modal");
    } catch (e) {
        showToast("加载模型映射失败: " + e.message, "error");
        return;
    }

    await doFetchProviderModels().catch(() => {});
}

async function saveProviderModelMap() {
    if (!editingModelMapProviderId) return;
    const newMap = {
        openai: {
            low: getModelValue("modal", "openai", "low"),
            medium: getModelValue("modal", "openai", "medium"),
            high: getModelValue("modal", "openai", "high"),
        },
        anthropic: {
            low: getModelValue("modal", "anthropic", "low"),
            medium: getModelValue("modal", "anthropic", "medium"),
            high: getModelValue("modal", "anthropic", "high"),
        },
    };
    try {
        const resp = await fetch(apiUrl(`/model-map?provider=${encodeURIComponent(editingModelMapProviderId)}`), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(newMap),
        });
        if (!resp.ok) throw new Error(await resp.text());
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
    if (!editingModelMapProviderId) return;
    if (!confirm("确定要重置为全局默认映射吗？")) return;
    try {
        const resp = await fetch(apiUrl(`/model-map/reset?provider=${encodeURIComponent(editingModelMapProviderId)}`), { method: "POST" });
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
    const resp = await fetch(apiUrl(`/provider-models?provider=${encodeURIComponent(editingModelMapProviderId)}`));
    if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        throw new Error(err.detail || resp.statusText);
    }
    const data = await resp.json();
    fetchedProviderModels.openai = data.openai_models || [];
    fetchedProviderModels.anthropic = data.anthropic_models || [];

    ["openai", "anthropic"].forEach(type => {
        ["low", "medium", "high"].forEach(tier => {
            const current = getModelValue("modal", type, tier);
            buildModelOptions("modal", type, tier, current, true);
        });
    });

    const total = fetchedProviderModels.openai.length + fetchedProviderModels.anthropic.length;
    showToast(`已获取 ${total} 个模型（OpenAI: ${fetchedProviderModels.openai.length}，Anthropic: ${fetchedProviderModels.anthropic.length}）`, "success");
}

async function fetchProviderModels() {
    if (!editingModelMapProviderId) return;
    const btn = document.getElementById("fetchProviderModelsBtn");
    btn.disabled = true;
    btn.textContent = "获取中...";
    try {
        await doFetchProviderModels();
    } catch (e) {
        showToast("获取模型失败：" + e.message, "error");
    } finally {
        btn.disabled = false;
        btn.textContent = "⬇ 获取服务商模型";
    }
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

function renderProviderCards() {
    if (!configData) return;
    renderProviderFilterBar();
    const imageConfigs = getActiveImageConfigs();
    const activeImageIds = imageConfigs.map(cfg => cfg.provider_id).filter(Boolean);
    const msgConfigs = getActiveMessageConfigs();
    const activeMsgIds = msgConfigs.map(cfg => cfg.provider_id).filter(Boolean);
    const hasDualMessage = msgConfigs.length >= 2;
    const activeId = currentProviderTab === 'message'
        ? (hasDualMessage ? activeMsgIds[0] : configData.active_provider)
        : activeImageIds[0];

    const list = document.getElementById("providerList");
    list.innerHTML = "";
    const sorted = [...configData.providers]
        .filter(providerMatchesSelectedTags)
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
            if (currentProviderTab === 'message' && hasDualMessage) {
                const slotA = activeMsgIds.indexOf(a.id);
                const slotB = activeMsgIds.indexOf(b.id);
                if (slotA >= 0 || slotB >= 0) {
                    if (slotA < 0) return 1;
                    if (slotB < 0) return -1;
                    return slotA - slotB;
                }
            }
            if (a.id === activeId) return -1;
            if (b.id === activeId) return 1;
            return (a.sort_level ?? 0) - (b.sort_level ?? 0);
        });
    if (sorted.length === 0) {
        list.innerHTML = '<div class="provider-empty">没有匹配当前标签的服务商</div>';
        return;
    }
    sorted.forEach(provider => {
        const isActive = currentProviderTab === 'message'
            ? (hasDualMessage ? activeMsgIds.includes(provider.id) : provider.id === activeId)
            : activeImageIds.includes(provider.id);
        const card = document.createElement("div");
        card.className = "provider-card" + (isActive ? " active" : "");

        let keysHtml = "";
        (provider.keys || []).forEach((entry, idx) => {
            let activeKeyIndex, keyClick;
            if (currentProviderTab === 'message') {
                if (hasDualMessage) {
                    const msgSlots = msgConfigs
                        .map((cfg, slotIndex) => ({ cfg, slot: slotIndex + 1 }))
                        .filter(item => item.cfg.provider_id === provider.id);
                    activeKeyIndex = msgSlots[0]?.cfg.key_index ?? provider.active_message_key_index ?? provider.active_key_index ?? 0;
                    keyClick = msgSlots.map(item => `selectMessageKey('${provider.id}', ${idx}, ${item.slot})`).join(";");
                } else {
                    activeKeyIndex = provider.active_message_key_index ?? provider.active_key_index ?? 0;
                    keyClick = `selectKey('${provider.id}', ${idx})`;
                }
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
                    <div class="key-text">${maskKey(keyVal)}</div>
                    ${remark ? `<div class="key-remark" title="${remark}">${remark}</div>` : ""}
                    <div class="key-actions">
                        <button class="btn btn-ghost" onclick="event.stopPropagation(); showEditRemarkModal('${provider.id}', ${idx})" title="编辑备注">&#9998;</button>
                        <button class="btn btn-ghost" onclick="event.stopPropagation(); removeKey('${provider.id}', ${idx})" title="删除">&#10005;</button>
                    </div>
                </div>
            `;
        });

        const tagHtml = getProviderTags(provider)
            .sort((a, b) => {
                const idxA = PROVIDER_TAGS.findIndex(t => t.value === a);
                const idxB = PROVIDER_TAGS.findIndex(t => t.value === b);
                return idxA - idxB;
            })
            .map(tagValue => {
                const tag = PROVIDER_TAGS.find(item => item.value === tagValue);
                return tag ? `<span class="provider-tag">${tag.label}</span>` : "";
            }).join("");

        let activateBtn;
        if (currentProviderTab === 'message') {
            if (hasDualMessage) {
                activateBtn = `
                    <button class="btn btn-primary" onclick="event.stopPropagation(); activateMessageProviderSlot('${provider.id}', 1)">💬 消息1</button>
                    <button class="btn btn-primary" onclick="event.stopPropagation(); activateMessageProviderSlot('${provider.id}', 2)">💬 消息2</button>
                    <button class="btn btn-primary" onclick="event.stopPropagation(); activateMessageProviderSlot('${provider.id}', 3)">💬 消息3</button>
                `;
            } else {
                activateBtn = !isActive ? `<button class="btn btn-primary" onclick="event.stopPropagation(); activateProvider('${provider.id}')">✓ 设为当前</button>` : "";
            }
        } else {
            activateBtn = `
                <button class="btn btn-primary" onclick="event.stopPropagation(); activateImageProviderSlot('${provider.id}', 1)">🖼 生图1</button>
                <button class="btn btn-primary" onclick="event.stopPropagation(); activateImageProviderSlot('${provider.id}', 2)">🖼 生图2</button>
            `;
        }

        let badgeText;
        if (currentProviderTab === 'message') {
            if (hasDualMessage && activeMsgIds.includes(provider.id)) {
                badgeText = `● 消息${activeMsgIds.indexOf(provider.id) + 1}`;
            } else if (!hasDualMessage && isActive) {
                badgeText = "● 消息中";
            } else {
                badgeText = "○ 未激活";
            }
        } else {
            badgeText = isActive ? `🖼 生图${activeImageIds.indexOf(provider.id) + 1}` : "○ 未激活";
        }

        // 消息 tab 下已激活 provider 显示模型选择
        let msgModelHtml = "";
        if (currentProviderTab === 'message' && hasDualMessage && isActive) {
            const ALL_MSG_MODELS = [...OPENAI_MODELS, ...ANTHROPIC_MODELS];
            msgModelHtml = activeMsgIds.map((providerId, index) => {
                if (providerId !== provider.id) return "";
                const cfg = msgConfigs[index];
                const customSelected = cfg.model && !ALL_MSG_MODELS.includes(cfg.model);
                const options = ALL_MSG_MODELS.map(model => `<option value="${model}" ${cfg.model === model ? "selected" : ""}>${model}</option>`).join("");
                return `
                    <div class="image-slot-model" onclick="event.stopPropagation();">
                        <span>消息${index + 1}模型</span>
                        <select onchange="onMessageModelSelectChange(this, ${index + 1})">
                            <option value="" ${!cfg.model ? "selected" : ""}>按模型映射</option>
                            ${options}
                            <option value="__custom__" ${customSelected ? "selected" : ""}>自定义输入...</option>
                        </select>
                        <input type="text" class="${customSelected ? "show" : ""}" value="${customSelected ? cfg.model : ""}" placeholder="输入自定义模型名" oninput="onMessageModelCustomInput(this, ${index + 1})">
                    </div>
                `;
            }).join("");
        }

        const imageModelHtml = currentProviderTab === 'image' && isActive
            ? activeImageIds.map((providerId, index) => {
                if (providerId !== provider.id) return "";
                const cfg = imageConfigs[index];
                const customSelected = cfg.model && !IMAGE_MODELS.includes(cfg.model);
                const options = IMAGE_MODELS.map(model => `<option value="${model}" ${cfg.model === model ? "selected" : ""}>${model}</option>`).join("");
                return `
                    <div class="image-slot-model" onclick="event.stopPropagation();">
                        <span>生图${index + 1}模型</span>
                        <select onchange="onImageModelSelectChange(this, ${index + 1})">
                            <option value="" ${!cfg.model ? "selected" : ""}>使用客户端模型</option>
                            ${options}
                            <option value="__custom__" ${customSelected ? "selected" : ""}>自定义输入...</option>
                        </select>
                        <input type="text" class="${customSelected ? "show" : ""}" value="${customSelected ? cfg.model : ""}" placeholder="输入自定义模型名" oninput="onImageModelCustomInput(this, ${index + 1})">
                    </div>
                `;
            }).join("")
            : "";

        card.innerHTML = `
            <div class="card-header">
                <div class="name">${provider.name}</div>
                <div class="card-header-right">
                    <span class="sort-level" title="排序等级">Lv.${provider.sort_level ?? 0}</span>
                    <div class="badge">${badgeText}</div>
                </div>
            </div>
            ${tagHtml ? `<div class="provider-tags">${tagHtml}</div>` : ""}
            ${provider.description ? `<div class="provider-desc">${provider.description}</div>` : ""}
            <div class="url">${provider.base_url}</div>
            ${msgModelHtml}
            ${imageModelHtml}
            <div class="key-list">${keysHtml || '<div style="color:#94a3b8;font-size:13px;text-align:center;padding:16px;">暂无 API Key</div>'}</div>
            <div class="card-actions">
                ${activateBtn}
                <button class="btn btn-outline" onclick="event.stopPropagation(); showAddKeyModal('${provider.id}')">+ Key</button>
                <button class="btn btn-outline" onclick="event.stopPropagation(); showEditProviderModal('${provider.id}')">✎ 编辑</button>
                <button class="btn btn-outline" onclick="event.stopPropagation(); showProviderModelMapModal('${provider.id}')">📐 模型映射</button>
                <button class="btn btn-ghost" style="color:#f87171;" onclick="event.stopPropagation(); removeProvider('${provider.id}')">✕ 删除</button>
            </div>
        `;
        list.appendChild(card);
    });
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
    cfg.provider_id = id;
    cfg.key_index = provider?.active_key_index ?? 0;
    if (!cfg.model) cfg.model = "gpt-image-1";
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
    document.getElementById("providerModalTitle").textContent = "添加服务商";
    document.getElementById("providerName").value = "";
    document.getElementById("providerId").value = "";
    document.getElementById("providerId").disabled = false;
    document.getElementById("providerBaseUrl").value = "";
    document.getElementById("providerDescription").value = "";
    document.getElementById("providerSortLevel").value = "0";
    setProviderTagChecks([]);
    document.getElementById("providerProcessSystemPrompt").checked = false;
    document.getElementById("providerModal").classList.add("show");
}

function showEditProviderModal(id) {
    const provider = configData.providers.find(p => p.id === id);
    if (!provider) return;
    editingProviderId = id;
    document.getElementById("providerModalTitle").textContent = "编辑服务商";
    document.getElementById("providerName").value = provider.name;
    document.getElementById("providerId").value = provider.id;
    document.getElementById("providerId").disabled = true;
    document.getElementById("providerBaseUrl").value = provider.base_url;
    document.getElementById("providerDescription").value = provider.description || "";
    document.getElementById("providerSortLevel").value = provider.sort_level ?? 0;
    setProviderTagChecks(getProviderTags(provider));
    document.getElementById("providerProcessSystemPrompt").checked = !!provider.process_system_prompt;
    document.getElementById("providerModal").classList.add("show");
}

async function saveProvider() {
    const name = document.getElementById("providerName").value.trim();
    const id = document.getElementById("providerId").value.trim();
    const baseUrl = document.getElementById("providerBaseUrl").value.trim();
    const description = document.getElementById("providerDescription").value.trim() || null;
    const sortLevel = parseInt(document.getElementById("providerSortLevel").value, 10) || 0;
    const tags = getSelectedProviderTags();
    const processSystemPrompt = document.getElementById("providerProcessSystemPrompt").checked;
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
            keys: [],
            active_key_index: 0,
            sort_level: sortLevel,
            process_system_prompt: processSystemPrompt
        });
    }
    closeModal("providerModal");
    await saveConfig(configData);
}

async function removeProvider(id) {
    if (!confirm("确定删除该服务商？")) return;
    configData.providers = configData.providers.filter(p => p.id !== id);
    if (configData.active_provider === id) {
        configData.active_provider = configData.providers.length > 0 ? configData.providers[0].id : "";
    }
    if (configData.active_image_provider === id) {
        configData.active_image_provider = configData.providers.length > 0 ? configData.providers[0].id : "";
    }
    if (Array.isArray(configData.active_image_providers)) {
        configData.active_image_providers = configData.active_image_providers.filter(cfg => cfg.provider_id !== id);
    }
    await saveConfig(configData);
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

document.querySelectorAll(".modal-overlay").forEach(overlay => {
    overlay.addEventListener("click", (e) => {
        if (e.target === overlay) overlay.classList.remove("show");
    });
});

function initProviderPage() {
    document.querySelector('.inline-tab[data-tab="message"]')?.classList.add('active');
    if (!configData) return loadConfig();
    render();
}

