const ACCESS_KEY_PROTOCOLS = ["openai", "anthropic", "gemini"];
const ACCESS_KEY_SLOT_TARGETS = {openai: "accessKeySlotsOpenai", anthropic: "accessKeySlotsAnthropic", gemini: "accessKeySlotsGemini"};
let accessKeyItems = [];
let accessKeyProviders = [];
let accessKeyDraft = null;
let accessKeyEditingId = null;
let accessKeyRecoveryId = null;
const accessKeyModelLists = new Map();
let accessKeyCustomModelSlots = new WeakSet();

function accessKeyEscape(value) {
    return String(value ?? "").replace(/[&<>"']/g, ch => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[ch]));
}

function accessKeyProviderSortLevel(provider) {
    const level = Number(provider.sort_level);
    return Number.isFinite(level) ? Math.trunc(level) : 0;
}

async function accessKeyRequest(path, options = {}) {
    const response = await adminFetch(apiUrl(path), options);
    const data = await response.json();
    if (!response.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Key 配置请求失败，请检查填写内容");
    return data;
}

function accessKeyProtocolSummary(slots) {
    if (!slots?.length) return '<span class="access-key-muted">未配置 · 不可访问</span>';
    return slots.map((slot, index) => {
        const provider = accessKeyProviders.find(item => item.id === slot.provider_id);
        const invalid = !provider || provider.archived;
        const key = provider?.key_options?.find(item => item.id === slot.provider_key_id);
        const keyText = slot.provider_key_id ? (key ? `指定 Key：${accessKeyEscape(key.label)}（${accessKeyEscape(key.masked_key)}）` : "指定 Key 已失效，请重新选择") : "跟随服务商 Key 策略";
        return `<div class="access-key-summary ${invalid || (slot.provider_key_id && !key) ? "access-key-error" : ""}"><span>${index ? "备用" : "主要"}</span><strong>${accessKeyEscape(provider?.name || slot.provider_id)}${invalid ? "（已失效）" : ""}</strong><small>${slot.model_mode === "fixed" ? `固定模型：${accessKeyEscape(slot.model)}` : "使用服务商模型"}</small><small>${keyText}</small></div>`;
    }).join("");
}

function filterAccessKeys(items, query = '', status = 'all') {
    const keyword = query.trim().toLowerCase();
    return items.filter(item => (!keyword || item.name.toLowerCase().includes(keyword))
        && (status === 'all' || (status === 'enabled' ? item.enabled : !item.enabled)));
}

function renderAccessKeys() {
    const query = document.getElementById('accessKeySearch')?.value || '';
    const status = document.getElementById('accessKeyStatus')?.value || 'all';
    const visible = filterAccessKeys(accessKeyItems, query, status);
    document.getElementById("accessKeyCount").textContent = `共 ${accessKeyItems.length} 个`;
    document.getElementById("accessKeyList").innerHTML = visible.length ? visible.map(item => {const index = accessKeyItems.indexOf(item); return `
        <article class="access-key-card ${item.enabled ? '' : 'is-disabled'}">
            <div class="access-key-card-heading"><div><h3>${accessKeyEscape(item.name)} <span class="access-key-badge ${item.enabled ? "is-enabled" : ""}">${item.enabled ? "已启用" : "已禁用"}</span></h3><code>${accessKeyEscape(item.masked_key)}</code></div>
                <div class="access-key-actions">${item.can_copy === false ? `<button class="btn btn-outline" type="button" onclick="recoverAccessKey(${index})">补录原 Key</button>` : `<button class="btn btn-outline" type="button" onclick="copyAccessKey(${index}, this)">复制 Key</button>`}<button class="btn btn-outline" type="button" onclick="editAccessKey(${index})">编辑</button><button class="btn btn-ghost" type="button" onclick="toggleAccessKey(${index})">${item.enabled ? "禁用" : "启用"}</button><button class="btn btn-ghost access-key-error" type="button" onclick="removeAccessKey(${index})">删除</button></div></div>
            <div class="access-key-protocols"><div><h4>OpenAI</h4>${accessKeyProtocolSummary(item.openai)}</div><div><h4>Claude / Anthropic</h4>${accessKeyProtocolSummary(item.anthropic)}</div><div><h4>Gemini 原生</h4>${accessKeyProtocolSummary(item.gemini)}</div></div>
            ${item.invalid_providers.length ? '<p class="access-key-error">部分服务商已删除或归档，请重新选择；该 Key 不会回退到通用配置。</p>' : ""}
            ${item.invalid_provider_keys?.length ? '<p class="access-key-error">部分槽位指定的服务商 Key 已失效，这些槽位不会自动改用其他 Key，请重新选择。</p>' : ""}
        </article>`;}).join("") : accessKeyItems.length
        ? emptyStateMarkup({title: '没有匹配的专用 Key', description: '试试其他客户端名称，或调整启用状态筛选。', icon: 'search', action: 'reset-keys', actionLabel: '清除筛选'})
        : emptyStateMarkup(accessKeyProviders.some(item => !item.archived)
            ? {title: '给每个客户端一把专用 Key', description: '为 Codex、Claude Code 或 Cursor 分配独立的服务商与模型，之后还可以按 Key 查看调用数据。', icon: 'key', action: 'new-key', actionLabel: '创建专用 Key'}
            : {title: '先连接服务商，再分配访问权限', description: '添加一个上游服务商后，就能为不同客户端创建独立的专用 Key。', icon: 'route', action: 'open-providers', actionLabel: '配置服务商'});
}

async function initAccessKeysPage() {
    const [config, result] = await Promise.all([accessKeyRequest("/config"), accessKeyRequest("/access-keys")]);
    accessKeyProviders = (config.providers || []).map(provider => ({...provider, key_options: result.provider_keys?.[provider.id] || []}));
    accessKeyModelLists.clear();
    accessKeyItems = result.items;
    const key = localStorage.getItem("proxy_api_key") || "";
    document.getElementById("accessKeyGeneralMask").textContent = key.length >= 8 ? `****${key.slice(-4)}` : "********";
    renderAccessKeys();
}

function editAccessKey(index) {
    const item = accessKeyItems[index];
    accessKeyEditingId = item?.id || null;
    accessKeyDraft = JSON.parse(JSON.stringify(item || {name: "", enabled: true, openai: [], anthropic: [], gemini: []}));
    ACCESS_KEY_PROTOCOLS.forEach(protocol => { accessKeyDraft[protocol] ||= []; });
    accessKeyCustomModelSlots = new WeakSet();
    document.getElementById("accessKeyEditorTitle").textContent = item ? "编辑专用 Key" : "新增专用 Key";
    document.getElementById("accessKeyName").value = accessKeyDraft.name;
    document.getElementById("accessKeyEnabled").checked = accessKeyDraft.enabled;
    const keyInput = document.getElementById("accessKeyValue");
    keyInput.value = item?.masked_key || "";
    keyInput.readOnly = Boolean(item);
    keyInput.placeholder = item ? "Key 创建后不可修改" : "留空自动生成安全随机 Key";
    document.getElementById("accessKeyValueHint").textContent = item ? "Key 创建后不可修改；名称、服务商、模型和启用状态仍可编辑。可在列表中随时复制 Key。" : "Key 创建后不可修改，保存后可随时在列表中复制。";
    document.getElementById("accessKeyFormError").hidden = true;
    ACCESS_KEY_PROTOCOLS.forEach(renderAccessKeySlots);
    document.getElementById("accessKeyEditor").classList.add("show");
    document.getElementById("accessKeyName").focus();
    for (const protocol of ACCESS_KEY_PROTOCOLS) {
        accessKeyDraft[protocol].forEach((slot, index) => {
            if (slot.model_mode === "fixed") void loadAccessKeyModels(protocol, index);
        });
    }
}

function accessKeyModelCacheKey(slot) {
    return JSON.stringify([slot.provider_id, slot.provider_key_id || ""]);
}

function renderAccessKeyModel(slot, protocol, index) {
    const provider = accessKeyProviders.find(item => item.id === slot.provider_id);
    const configured = provider?.model_map?.[protocol] || {};
    const fetched = accessKeyModelLists.get(accessKeyModelCacheKey(slot));
    const models = [...new Set([
        ...["low", "medium", "high"].map(tier => configured[tier]),
        configured.other?.mode === "override" ? configured.other.model : "",
        ...(fetched?.models?.[`${protocol}_models`] || []),
    ].filter(model => typeof model === "string" && model.trim()))];
    const custom = accessKeyCustomModelSlots.has(slot) || Boolean(slot.model && !models.includes(slot.model));
    const id = `accessKeyModel-${protocol}-${index}`;
    const hint = fetched?.loading ? "正在获取服务商模型…" : fetched?.error || "可选择服务商模型，也可选择自定义输入。";
    return `<div class="access-key-model access-key-model-picker">
        <label for="${id}">目标模型</label><div class="access-key-model-controls">
            <select id="${id}" required onchange="setAccessKeyModel('${protocol}', ${index}, this.value)">
                <option value="">请选择服务商模型</option>
                ${models.map(model => `<option value="${accessKeyEscape(model)}" ${!custom && slot.model === model ? "selected" : ""}>${accessKeyEscape(model)}</option>`).join("")}
                <option value="__custom__" ${custom ? "selected" : ""}>自定义输入...</option>
            </select>
            <button type="button" class="btn btn-outline" ${!provider || provider.archived || fetched?.loading ? "disabled" : ""} onclick="loadAccessKeyModels('${protocol}', ${index}, true)">${fetched?.loading ? "获取中…" : "获取模型"}</button>
        </div>
        ${custom ? `<label for="accessKeyCustom-${protocol}-${index}">自定义模型</label><input id="accessKeyCustom-${protocol}-${index}" value="${accessKeyEscape(slot.model)}" maxlength="200" required placeholder="输入上游模型名称" oninput="setAccessKeySlot('${protocol}', ${index}, 'model', this.value)">` : ""}
        <span class="${fetched?.error ? "access-key-error" : "access-key-muted"}" role="status">${accessKeyEscape(hint)}</span>
    </div>`;
}

async function loadAccessKeyModels(protocol, index, refresh = false) {
    const slot = accessKeyDraft?.[protocol]?.[index];
    if (!slot?.provider_id || slot.model_mode !== "fixed") return;
    const provider = accessKeyProviders.find(item => item.id === slot.provider_id && !item.archived);
    if (!provider) return;
    const cacheKey = accessKeyModelCacheKey(slot);
    const previous = accessKeyModelLists.get(cacheKey);
    if (previous?.loading || (previous && !refresh)) return;
    const state = {loading: true, models: previous?.models || {}};
    accessKeyModelLists.set(cacheKey, state);
    renderAccessKeySlots(protocol);
    try {
        const params = new URLSearchParams({provider: slot.provider_id});
        if (slot.provider_key_id) params.set("provider_key_id", slot.provider_key_id);
        state.models = await accessKeyRequest(`/provider-models?${params}`);
    } catch (exc) {
        state.error = `${exc.message}；仍可自定义输入模型。`;
    } finally {
        state.loading = false;
        if (accessKeyDraft) {
            ACCESS_KEY_PROTOCOLS.forEach(renderAccessKeySlots);
        }
    }
}

function setAccessKeyModel(protocol, index, value) {
    const slot = accessKeyDraft[protocol][index];
    if (value === "__custom__") accessKeyCustomModelSlots.add(slot);
    else accessKeyCustomModelSlots.delete(slot);
    slot.model = value === "__custom__" ? "" : value;
    renderAccessKeySlots(protocol);
    if (value === "__custom__") document.getElementById(`accessKeyCustom-${protocol}-${index}`)?.focus?.();
}

function renderAccessKeySlots(protocol) {
    const target = document.getElementById(ACCESS_KEY_SLOT_TARGETS[protocol]);
    if (!target) return;
    const active = document.activeElement;
    const focus = active?.id?.startsWith(`accessKeyCustom-${protocol}-`) ? {id: active.id, start: active.selectionStart, end: active.selectionEnd} : null;
    const slots = accessKeyDraft[protocol] || [];
    target.innerHTML = slots.length ? slots.map((slot, index) => {
        const providers = accessKeyProviders.filter(item => !item.archived).sort((a, b) =>
            Number(b.id === slot.provider_id) - Number(a.id === slot.provider_id)
            || accessKeyProviderSortLevel(b) - accessKeyProviderSortLevel(a));
        const missing = slot.provider_id && !providers.some(item => item.id === slot.provider_id);
        const options = providers.map(item => `<option value="${accessKeyEscape(item.id)}" ${slot.provider_id === item.id ? "selected" : ""}>${accessKeyEscape(item.name)}</option>`).join("");
        const provider = accessKeyProviders.find(item => item.id === slot.provider_id);
        const keys = provider?.key_options || [];
        const missingKey = slot.provider_key_id && !keys.some(key => key.id === slot.provider_key_id);
        return `<div class="access-key-slot"><div class="access-key-slot-heading"><strong>${index ? "备用服务商" : "主要服务商"}</strong><button class="btn btn-ghost" type="button" onclick="removeAccessKeySlot('${protocol}', ${index})">移除</button></div>
            <div class="access-key-slot-fields">
                <label>服务商<select aria-label="${protocol} ${index ? "备用" : "主要"}服务商" required onchange="setAccessKeySlot('${protocol}', ${index}, 'provider_id', this.value)"><option value="">请选择服务商</option>${missing ? `<option value="${accessKeyEscape(slot.provider_id)}" selected>已失效：${accessKeyEscape(slot.provider_id)}</option>` : ""}${options}</select></label>
                <label>模型模式<select onchange="setAccessKeySlot('${protocol}', ${index}, 'model_mode', this.value)"><option value="provider" ${slot.model_mode === "provider" ? "selected" : ""}>使用服务商模型</option><option value="fixed" ${slot.model_mode === "fixed" ? "selected" : ""}>固定使用一个模型</option></select></label>
                <label class="access-key-model">服务商 Key<select aria-label="${protocol} ${index ? "备用" : "主要"}服务商 Key" ${!provider || provider.archived ? "disabled" : ""} onchange="setAccessKeySlot('${protocol}', ${index}, 'provider_key_id', this.value)">
                    <option value="" ${!slot.provider_key_id ? "selected" : ""}>跟随服务商 Key 策略（不指定）</option>
                    ${missingKey ? `<option value="${accessKeyEscape(slot.provider_key_id)}" selected>已失效：原指定 Key</option>` : ""}
                    ${keys.map(key => `<option value="${accessKeyEscape(key.id)}" ${slot.provider_key_id === key.id ? "selected" : ""}>${accessKeyEscape(key.label)}（${accessKeyEscape(key.masked_key)}）</option>`).join("")}
                </select><span class="${missingKey ? "access-key-error" : "access-key-muted"}">${missingKey ? "指定 Key 已失效，此槽位不会自动改用其他 Key。" : slot.provider_key_id ? "此槽位的请求与重试仅使用指定 Key，不参与轮换。" : "沿用服务商当前选中 Key 或轮换 Key 的策略。"}</span></label>
                ${slot.model_mode === "fixed" ? renderAccessKeyModel(slot, protocol, index) : '<p class="access-key-muted access-key-model">跟随该服务商的模型映射及默认回退规则，服务商调整后自动生效。</p>'}
                <label>重试次数<input type="number" min="1" max="10" required value="${slot.retry_attempts}" onchange="setAccessKeySlot('${protocol}', ${index}, 'retry_attempts', Number(this.value))"></label>
                <label>超时（秒）<input type="number" min="1" max="3600" required value="${slot.timeout_seconds}" onchange="setAccessKeySlot('${protocol}', ${index}, 'timeout_seconds', Number(this.value))"></label>
            </div></div>`;
    }).join("") : '<p class="access-key-muted access-key-unconfigured">未配置此协议，使用该 Key 访问将返回 403。</p>';
    if (focus) {
        const input = document.getElementById(focus.id);
        input?.focus?.();
        input?.setSelectionRange?.(focus.start, focus.end);
    }
}

function setAccessKeySlot(protocol, index, field, value) {
    const slot = accessKeyDraft[protocol][index];
    if (field === "provider_id" && slot.provider_id !== value) delete slot.provider_key_id;
    slot[field] = value;
    if (["model_mode", "provider_id", "provider_key_id"].includes(field)) {
        renderAccessKeySlots(protocol);
        if (slot.model_mode === "fixed") void loadAccessKeyModels(protocol, index);
    }
}

function addAccessKeySlot(protocol) {
    if (accessKeyDraft[protocol].length >= 2) return showToast("每个协议最多配置两个主备槽位", "error");
    accessKeyDraft[protocol].push({provider_id: "", model_mode: "provider", model: "", retry_attempts: 3, timeout_seconds: 300});
    renderAccessKeySlots(protocol);
}

function removeAccessKeySlot(protocol, index) {
    accessKeyDraft[protocol].splice(index, 1);
    renderAccessKeySlots(protocol);
}

function closeAccessKeyEditor() {
    document.getElementById("accessKeyEditor").classList.remove("show");
    document.getElementById("accessKeyValue").value = "";
    accessKeyDraft = null;
}

async function saveAccessKey() {
    const button = document.getElementById("accessKeySave");
    if (button.disabled) return;
    button.disabled = true;
    const error = document.getElementById("accessKeyFormError");
    error.hidden = true;
    try {
        const payload = {
            name: document.getElementById("accessKeyName").value.trim(),
            enabled: document.getElementById("accessKeyEnabled").checked,
            openai: accessKeyDraft.openai, anthropic: accessKeyDraft.anthropic, gemini: accessKeyDraft.gemini || [],
        };
        if (!accessKeyEditingId) payload.key = document.getElementById("accessKeyValue").value.trim();
        const result = await accessKeyRequest(`/access-keys${accessKeyEditingId ? `/${encodeURIComponent(accessKeyEditingId)}` : ""}`, {
            method: accessKeyEditingId ? "PUT" : "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload),
        });
        closeAccessKeyEditor();
        const {key, ...item} = result;
        const index = accessKeyItems.findIndex(entry => entry.id === item.id);
        if (index < 0) accessKeyItems.push(item); else accessKeyItems[index] = item;
        renderAccessKeys();
        if (key) showAccessKeySecret(key);
        showToast("Key 配置已保存");
    } catch (exc) {
        error.textContent = exc.message;
        error.hidden = false;
    } finally {
        button.disabled = false;
    }
}

async function toggleAccessKey(index) {
    const item = accessKeyItems[index];
    try {
        accessKeyItems[index] = await accessKeyRequest(`/access-keys/${encodeURIComponent(item.id)}`, {
            method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify({enabled: !item.enabled}),
        });
        renderAccessKeys();
        showToast(item.enabled ? "Key 已禁用，后续请求立即失效" : "Key 已启用");
    } catch (exc) { showToast(exc.message, "error"); }
}

async function removeAccessKey(index) {
    const item = accessKeyItems[index];
    if (!confirm(`确定删除专用 Key“${item.name}”？删除后该 Key 立即失效。`)) return;
    try {
        await accessKeyRequest(`/access-keys/${encodeURIComponent(item.id)}`, {method: "DELETE"});
        accessKeyItems = accessKeyItems.filter(entry => entry.id !== item.id);
        renderAccessKeys();
        showToast("Key 已删除");
    } catch (exc) { showToast(exc.message, "error"); }
}

function recoverAccessKey(index) {
    const item = accessKeyItems[index];
    if (!item || item.can_copy !== false) return;
    accessKeyRecoveryId = item.id;
    document.getElementById("accessKeyRecoveryValue").value = "";
    document.getElementById("accessKeyRecoveryError").hidden = true;
    document.getElementById("accessKeyRecoveryDialog").classList.add("show");
    document.getElementById("accessKeyRecoveryValue").focus();
}

function closeAccessKeyRecovery() {
    document.getElementById("accessKeyRecoveryValue").value = "";
    document.getElementById("accessKeyRecoveryDialog").classList.remove("show");
    accessKeyRecoveryId = null;
}

async function saveRecoveredAccessKey() {
    const button = document.getElementById("accessKeyRecoverySave");
    if (button.disabled || !accessKeyRecoveryId) return;
    button.disabled = true;
    const error = document.getElementById("accessKeyRecoveryError");
    error.hidden = true;
    try {
        const key = document.getElementById("accessKeyRecoveryValue").value.trim();
        if (!key) throw new Error("请填写创建时的原 Key");
        const item = await accessKeyRequest(`/access-keys/${encodeURIComponent(accessKeyRecoveryId)}`, {
            method: "PUT", headers: {"Content-Type": "application/json"}, body: JSON.stringify({key}),
        });
        const index = accessKeyItems.findIndex(entry => entry.id === item.id);
        if (index >= 0) accessKeyItems[index] = item;
        closeAccessKeyRecovery();
        renderAccessKeys();
        showToast("原 Key 已补录，可随时复制");
    } catch (exc) {
        error.textContent = exc.message;
        error.hidden = false;
    } finally { button.disabled = false; }
}

function showAccessKeySecret(value) {
    document.getElementById("accessKeySecret").textContent = value;
    document.getElementById("accessKeySecretDialog").classList.add("show");
}

async function writeAccessKeyClipboard(value) {
    try {
        if (navigator.clipboard?.writeText) {
            await navigator.clipboard.writeText(value);
            return true;
        }
    } catch (exc) { /* Fall back for HTTP deployments or denied clipboard access. */ }
    const activeElement = document.activeElement;
    const input = document.createElement("textarea");
    input.value = value;
    input.setAttribute("readonly", "");
    input.style.position = "fixed";
    input.style.left = "-9999px";
    try {
        document.body.appendChild(input);
        input.focus();
        input.select();
        return document.execCommand("copy") === true;
    } catch (exc) { return false; }
    finally {
        input.value = "";
        input.remove();
        activeElement?.focus();
    }
}

async function copyAccessKey(index, button) {
    const item = accessKeyItems[index];
    if (!item || button?.disabled) return;
    if (button) button.disabled = true;
    try {
        const {key} = await accessKeyRequest(`/access-keys/${encodeURIComponent(item.id)}/secret`, {cache: "no-store"});
        if (typeof key !== "string" || !key) throw new Error("无法读取 Key，请稍后重试");
        if (await writeAccessKeyClipboard(key)) {
            showToast("Key 已复制");
        } else {
            showAccessKeySecret(key);
            showToast("浏览器未开放剪贴板，请在弹窗中选中 Key 手动复制", "error");
        }
    } catch (exc) { showToast(exc.message, "error"); }
    finally { if (button) button.disabled = false; }
}

async function copyAccessKeySecret() {
    const value = document.getElementById("accessKeySecret").textContent;
    if (!value) return;
    if (await writeAccessKeyClipboard(value)) showToast("Key 已复制");
    else showToast("浏览器未开放剪贴板，请选中 Key 手动复制", "error");
}

function closeAccessKeySecret() {
    document.getElementById("accessKeySecret").textContent = "";
    document.getElementById("accessKeySecretDialog").classList.remove("show");
}
