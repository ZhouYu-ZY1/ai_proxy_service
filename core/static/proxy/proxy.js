let proxyConfig = [];
let proxySavedSnapshot = "";

function proxyDirectDefault() {
    return {id: "direct", name: "直连", type: "direct", enabled: true};
}

function normalizeProxyConfig(items) {
    const routes = Array.isArray(items) ? items.filter(item => item && typeof item === "object") : [];
    if (!routes.some(route => route.type === "direct")) routes.unshift(proxyDirectDefault());
    return routes;
}

function proxyEscape(value) {
    return String(value ?? "").replace(/[&<>'"]/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;","'":"&#39;",'"':"&quot;"}[ch]));
}

function proxyDefault(index) {
    return {
        id: (crypto.randomUUID ? crypto.randomUUID() : `proxy-${Date.now()}-${index}`),
        name: `代理 ${index + 1}`,
        type: "socks5",
        server: "",
        port: 1080,
        username: "",
        password: "",
        udp: false,
        enabled: false,
    };
}

function proxyField(index, field, value) {
    proxyConfig[index][field] = value;
    updateProxyOverview();
    if (field === "type") {
        if (value === "url") {
            if (!proxyConfig[index].username) proxyConfig[index].username = "x-proxy-key";
            proxyConfig[index].port = 0;
        } else if (!proxyConfig[index].port) {
            proxyConfig[index].port = value === "socks5" ? 1080 : 8080;
        }
        renderProxyPage();
    }
}

function setProxyEnabled(index, enabled) {
    const route = proxyConfig[index];
    if (!route) return;
    const enabledCount = proxyConfig.filter(item => item.enabled !== false).length;
    if (!enabled && route.enabled !== false && enabledCount <= 1) {
        showToast("全局至少需要保留一条启用线路", "error");
        renderProxyPage();
        return;
    }
    route.enabled = enabled;
    renderProxyPage();
}

function proxyTypeLabel(type) {
    return {direct: "DIRECT", socks5: "SOCKS5", http: "HTTP", https: "HTTPS", url: "URL 网关"}[type] || String(type || "未知").toUpperCase();
}

function updateProxyOverview() {
    const status = document.getElementById('proxySaveStatus');
    if (status) {const dirty = JSON.stringify(proxyConfig) !== proxySavedSnapshot; status.textContent = dirty ? '有未保存的更改' : '配置已保存'; status.classList.toggle('is-dirty', dirty);}
    const guide = document.getElementById('proxyEmptyGuide');
    if (guide) guide.hidden = proxyConfig.some(route => route.type !== 'direct');
    const total = proxyConfig.length;
    const enabled = proxyConfig.filter(proxy => proxy.enabled !== false).length;
    const directEnabled = proxyConfig.some(proxy => proxy.type === "direct" && proxy.enabled !== false);
    document.getElementById("proxyCount").textContent = `${total} 条线路 · ${enabled} 条启用`;
    document.getElementById("proxyTotal").textContent = total;
    document.getElementById("proxyEnabled").textContent = enabled;
    document.getElementById("proxyDirectStatus").textContent = directEnabled ? "启用" : "关闭";
    document.getElementById("proxyDirectNote").textContent = directEnabled ? "参与线路轮换" : "不参与线路轮换";
}

function proxyTypeOptions(type) {
    return [
        ["socks5", "SOCKS5"],
        ["http", "HTTP"],
        ["https", "HTTPS"],
        ["url", "URL"],
    ].map(([value, label]) =>
        `<option value="${value}" ${type === value ? "selected" : ""}>${label}</option>`
    ).join("");
}

function renderProxyFields(proxy, index) {
    if (proxy.type === "url") {
        return `
                <label>类型<select onchange="proxyField(${index}, 'type', this.value)">${proxyTypeOptions(proxy.type)}</select></label>
                <label class="proxy-field-wide">网关 URL<input value="${proxyEscape(proxy.server)}" placeholder="https://gateway.example.com/" onchange="proxyField(${index}, 'server', this.value)"></label>
                <label>鉴权头名<input value="${proxyEscape(proxy.username || "x-proxy-key")}" placeholder="x-proxy-key" onchange="proxyField(${index}, 'username', this.value)"></label>
                <label>鉴权密钥<input type="password" value="${proxyEscape(proxy.password)}" placeholder="可选" onchange="proxyField(${index}, 'password', this.value)"></label>
                <button class="btn btn-outline proxy-test" type="button" onclick="testProxy(${index})">测试连通性</button>
        `;
    }
    return `
                <label>类型<select onchange="proxyField(${index}, 'type', this.value)">${proxyTypeOptions(proxy.type)}</select></label>
                <label>服务器<input value="${proxyEscape(proxy.server)}" placeholder="proxy.example.com" onchange="proxyField(${index}, 'server', this.value)"></label>
                <label>端口<input type="number" min="1" max="65535" value="${proxyEscape(proxy.port)}" onchange="proxyField(${index}, 'port', Number(this.value))"></label>
                <label>用户名<input value="${proxyEscape(proxy.username)}" placeholder="可选" onchange="proxyField(${index}, 'username', this.value)"></label>
                <label>密码<input type="password" value="${proxyEscape(proxy.password)}" placeholder="可选" onchange="proxyField(${index}, 'password', this.value)"></label>
                <button class="btn btn-outline proxy-test" type="button" onclick="testProxy(${index})">测试连通性</button>
    `;
}

function renderProxyPage() {
    const rows = document.getElementById("proxyRows");
    updateProxyOverview();
    rows.innerHTML = proxyConfig.map((proxy, index) => {
        const isDirect = proxy.type === "direct";
        return `
        <article class="proxy-row ${isDirect ? "proxy-row-direct" : ""} ${proxy.enabled !== false ? "is-enabled" : "is-disabled"}" data-index="${index}">
            <div class="proxy-row-top">
                <div class="proxy-order ${isDirect ? "proxy-order-direct" : ""}">${index + 1}</div>
                <div class="proxy-name-wrap">${isDirect
                    ? `<div class="proxy-name proxy-name-static">直连</div>`
                    : `<input class="proxy-name" value="${proxyEscape(proxy.name)}" placeholder="代理名称" aria-label="代理名称" onchange="proxyField(${index}, 'name', this.value)">`
                }<span class="proxy-type-badge">${proxyTypeLabel(proxy.type)}</span></div>
                <label class="proxy-enabled"><input type="checkbox" ${proxy.enabled !== false ? "checked" : ""} onchange="setProxyEnabled(${index}, this.checked)"><span>启用</span></label>
                <span class="proxy-status ${proxy.enabled !== false ? "enabled" : "disabled"}"><i></i>${proxy.enabled !== false ? "已启用" : "已停用"}</span>
                <div class="proxy-row-actions">
                    <button class="btn btn-ghost" type="button" title="上移" onclick="moveProxy(${index}, -1)" ${index === 0 ? "disabled" : ""}>↑</button>
                    <button class="btn btn-ghost" type="button" title="下移" onclick="moveProxy(${index}, 1)" ${index === proxyConfig.length - 1 ? "disabled" : ""}>↓</button>
                    ${isDirect ? "" : `<button class="btn btn-ghost proxy-delete" type="button" title="删除" onclick="removeProxy(${index})">×</button>`}
                </div>
            </div>
            ${isDirect ? "" : `<div class="proxy-fields ${proxy.type === "url" ? "proxy-fields-url" : ""}">
                ${renderProxyFields(proxy, index)}
            </div>
            <div class="proxy-test-result" id="proxyResult-${index}" aria-live="polite"></div>`}
        </article>
    `;}).join("");
}

function addProxy() { proxyConfig.push(proxyDefault(proxyConfig.length)); renderProxyPage(); }
function moveProxy(index, direction) { const target = index + direction; if (target < 0 || target >= proxyConfig.length) return; [proxyConfig[index], proxyConfig[target]] = [proxyConfig[target], proxyConfig[index]]; renderProxyPage(); }
function removeProxy(index) {
    const route = proxyConfig[index];
    if (!route || route.type === "direct") return;
    if (route.enabled !== false && proxyConfig.filter(item => item.enabled !== false).length <= 1) {
        showToast("全局至少需要保留一条启用线路", "error");
        return;
    }
    proxyConfig.splice(index, 1);
    renderProxyPage();
}

async function saveProxies() {
    if (!proxyConfig.some(route => route.enabled !== false)) {
        showToast("全局至少需要保留一条启用线路", "error");
        return;
    }
    const button = document.getElementById('proxySaveButton');
    if (button?.disabled) return;
    if (button) {button.disabled = true; button.textContent = '正在保存…';}
    try {
        const current = await (await adminFetch(apiUrl("/config"))).json();
        current.proxies = proxyConfig;
        const response = await adminFetch(apiUrl("/config"), {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(current)});
        if (!response.ok) throw new Error(await response.text());
        const saved = await response.json();
        proxyConfig = normalizeProxyConfig(saved.proxies);
        proxySavedSnapshot = JSON.stringify(proxyConfig);
        renderProxyPage();
        showToast("代理配置已保存", "success");
    } catch (error) { showToast(`保存代理失败：${error.message}`, "error"); }
    finally {if (button) {button.disabled = false; button.textContent = "保存配置";}}
}

async function testProxy(index) {
    if (!proxyConfig[index] || proxyConfig[index].type === "direct") return;
    const result = document.getElementById(`proxyResult-${index}`);
    result.className = "proxy-test-result pending";
    result.textContent = "正在测试连接...";
    try {
        const response = await adminFetch(apiUrl("/proxies/test"), {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(proxyConfig[index])});
        const data = await response.json();
        result.className = `proxy-test-result ${data.ok ? "success" : "failure"}`;
        result.textContent = data.ok ? `连接成功 · ${data.latency_ms} ms · HTTP ${data.status_code}` : `连接失败 · ${data.latency_ms} ms · ${data.message}`;
    } catch (error) { result.className = "proxy-test-result failure"; result.textContent = `测试失败 · ${error.message}`; }
}

async function initProxyPage() {
    try {
        const response = await adminFetch(apiUrl("/config"));
        if (!response.ok) throw new Error(await response.text());
        const data = await response.json();
        proxyConfig = normalizeProxyConfig(data.proxies);
        proxySavedSnapshot = JSON.stringify(proxyConfig);
        renderProxyPage();
    } catch (error) { showToast(`加载代理配置失败：${error.message}`, "error"); throw error; }
}
