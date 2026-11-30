function getAppBasePath() {
    const path = window.location.pathname || "";
    const adminIdx = path.lastIndexOf("/admin");
    if (adminIdx > 0) return path.slice(0, adminIdx);
    return "";
}

const UI_ICONS = {
    grid: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
    key: '<circle cx="8" cy="15" r="5"/><path d="m11.5 11.5 9-9m-4 4 3 3m-6 0 3 3"/>',
    chart: '<path d="M4 3v17h17M8 15v-4m5 4V7m5 8V4"/>',
    route: '<circle cx="5" cy="5" r="2"/><circle cx="19" cy="19" r="2"/><path d="M7 5h9a4 4 0 0 1 0 8H8a4 4 0 0 0 0 8h6m3-4 2 2-2 2"/>',
    chat: '<path d="M21 11.5a8.5 8.5 0 0 1-8.5 8.5H4l-2 2V11.5a9.5 9.5 0 0 1 19 0Z"/><path d="M7 10h9m-9 4h6"/>',
    search: '<circle cx="10.5" cy="10.5" r="6.5"/><path d="m16 16 4.5 4.5"/>',
    plus: '<path d="M12 5v14M5 12h14"/>',
    box: '<path d="m3 7 9-5 9 5v10l-9 5-9-5V7Zm0 0 9 5 9-5M12 12v10M7.5 4.5l9 5"/>',
    archive: '<rect x="3" y="3" width="18" height="4" rx="1"/><path d="M5 7v13h14V7M9 11h6"/>',
    alert: '<path d="m12 3 10 18H2L12 3Zm0 6v5m0 3v.1"/>',
    sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1.5 1.5m11 11L19 19M5 19l1.5-1.5m11-11L19 5"/>',
    moon: '<path d="M20.8 13A9 9 0 0 1 11 3.2 9 9 0 1 0 20.8 13Z"/>',
    arrow: '<path d="M4 12h16m-6-6 6 6-6 6"/>',
    refresh: '<path d="M20 7v5h-5M4 17v-5h5"/><path d="M6 7a7 7 0 0 1 11-2l3 3M4 16l3 3a7 7 0 0 0 11-2"/>',
    shield: '<path d="m12 2 9 4v6c0 5-9 10-9 10S3 17 3 12V6l9-4Z"/><path d="m8 12 3 3 5-6"/>',
    image: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8" cy="8" r="1"/><path d="m3 17 6-6 4 4 3-3 5 5"/>',
    close: '<path d="m6 6 12 12M6 18 18 6"/>',
};

function uiEscape(value) {
    return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
}

function uiIcon(name) {
    return `<svg class="ui-icon" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${UI_ICONS[name] || UI_ICONS.box}</svg>`;
}

function hydrateIcons(root = document) {
    root.querySelectorAll('[data-icon]').forEach(el => {el.innerHTML = uiIcon(el.dataset.icon);});
}

function emptyStateMarkup({title, description, icon = 'box', action, actionLabel}) {
    return `<div class="ui-empty"><div class="ui-empty-icon">${uiIcon(icon)}</div><h3>${uiEscape(title)}</h3><p>${uiEscape(description)}</p>${action && actionLabel ? `<button class="btn btn-outline" type="button" data-ui-action="${uiEscape(action)}">${uiEscape(actionLabel)}${uiIcon('arrow')}</button>` : ''}</div>`;
}

function resetProviderFilters() {
    providerSearchKeyword = '';
    selectedProviderTags = [];
    const input = document.getElementById('providerSearchInput');
    if (input) input.value = '';
    renderProviderCards();
}

document.addEventListener('click', event => {
    const button = event.target.closest('[data-ui-action]');
    if (!button) return;
    const actions = {
        'add-provider': () => showAddProviderModal(),
        'reset-providers': () => resetProviderFilters(),
        'new-key': () => editAccessKey(),
        'reset-keys': () => {document.getElementById('accessKeySearch').value = ''; document.getElementById('accessKeyStatus').value = 'all'; renderAccessKeys();},
        'reload-route': () => loadAdminRoute(getCurrentRouteName()),
        'open-providers': () => navigateAdmin('provider'),
        'reset-usage': () => document.getElementById('stabilityReset')?.click(),
    };
    actions[button.dataset.uiAction]?.();
});

function apiUrl(path) {
    const cleanPath = path.startsWith("/") ? path : `/${path}`;
    return `${getAppBasePath()}/api${cleanPath}`;
}

async function adminFetch(url, options = {}) {
    const headers = new Headers(options.headers || {});
    const key = localStorage.getItem("proxy_api_key");
    if (key) headers.set("Authorization", `Bearer ${key}`);
    const response = await fetch(url, {...options, headers});
    if (response.status === 401 || response.status === 403) {
        if (typeof resetChatSession === 'function') resetChatSession();
        const overlay = document.getElementById("authOverlay");
        const shell = document.getElementById("dashboardShell");
        if (overlay) overlay.style.display = "flex";
        if (shell) shell.style.display = "none";
    }
    return response;
}

function proxyUrl(path) {
    const cleanPath = path.startsWith("/") ? path : `/${path}`;
    return `${getAppBasePath()}${cleanPath}`;
}

function staticAssetUrl(path) {
    const version = window.APP_ASSET_VERSION || "20261130-console-refinement";
    return `${proxyUrl(path)}?v=${encodeURIComponent(version)}`;
}

let toastTimer;
function showToast(msg, type = "success") {
    const toast = document.getElementById("toast");
    if (!toast) return;
    toast.textContent = msg;
    toast.className = "toast " + type + " show";
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { toast.classList.remove("show"); }, type === 'error' ? 6000 : 3200);
}

function toggleTheme() {
    const html = document.documentElement;
    const current = html.getAttribute("data-theme");
    const next = current === "dark" ? "light" : "dark";
    html.setAttribute("data-theme", next);
    localStorage.setItem("theme", next);
    updateThemeUI(next);
}

function updateThemeUI(theme) {
    const icon = document.getElementById("themeIcon");
    const label = document.getElementById("themeLabel");
    if (!icon || !label) return;
    if (theme === "dark") {
        icon.innerHTML = uiIcon('sun');
        label.textContent = "浅色外观";
    } else {
        icon.innerHTML = uiIcon('moon');
        label.textContent = "深色外观";
    }
}

function initTheme() {
    const saved = localStorage.getItem("theme") || "light";
    document.documentElement.setAttribute("data-theme", saved);
    updateThemeUI(saved);
}

initTheme();
const ADMIN_ROUTES = {
    provider: { path: "/admin", title: "服务商配置", fragment: staticAssetUrl("/static/provider/provider.html"), style: staticAssetUrl("/static/provider/provider.css"), script: staticAssetUrl("/static/provider/provider.js"), init: "initProviderPage" },
    keys: { path: "/admin/keys", title: "Key 配置", fragment: staticAssetUrl("/static/access-keys/access-keys.html"), style: staticAssetUrl("/static/access-keys/access-keys.css"), script: staticAssetUrl("/static/access-keys/access-keys.js"), init: "initAccessKeysPage" },
    usage: { path: "/admin/usage", title: "使用数据", fragment: staticAssetUrl("/static/usage/usage.html"), style: staticAssetUrl("/static/usage/usage.css"), script: staticAssetUrl("/static/usage/usage.js"), init: "initUsagePage" },
    proxy: { path: "/admin/proxy", title: "代理配置", fragment: staticAssetUrl("/static/proxy/proxy.html"), style: staticAssetUrl("/static/proxy/proxy.css"), script: staticAssetUrl("/static/proxy/proxy.js"), init: "initProxyPage" },
    chat: { path: "/admin/chat", title: "在线聊天", fragment: staticAssetUrl("/static/chat/chat.html"), style: staticAssetUrl("/static/chat/chat.css"), script: staticAssetUrl("/static/chat/chat.js"), init: "initChatPage" },
};

function appPath(path) {
    const cleanPath = path.startsWith("/") ? path : `/${path}`;
    return `${getAppBasePath()}${cleanPath}`;
}

function getCurrentRouteName() {
    const path = window.location.pathname.replace(/\/$/, "");
    if (path.endsWith("/admin/keys")) return "keys";
    if (path.endsWith("/admin/usage")) return "usage";
    if (path.endsWith("/admin/proxy")) return "proxy";
    if (path.endsWith("/admin/chat")) return "chat";
    return "provider";
}

const routeStyleLoads = new Map();
const routeScriptLoads = new Map();
let routeLoadId = 0;
function loadRouteStyle(routeName, href) {
    if (routeStyleLoads.has(href)) return routeStyleLoads.get(href);
    const promise = new Promise((resolve, reject) => {
        const link = document.createElement("link");
        link.rel = "stylesheet";
        link.href = href;
        link.media = 'not all';
        link.dataset.pageStyle = routeName;
        link.onload = () => resolve();
        link.onerror = () => {
            link.remove();
            routeStyleLoads.delete(href);
            reject(new Error(`加载样式失败：${href}`));
        };
        document.head.appendChild(link);
    });
    routeStyleLoads.set(href, promise);
    return promise;
}

function loadRouteScript(routeName, src) {
    if (routeScriptLoads.has(src)) return routeScriptLoads.get(src);
    const promise = new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = src;
        script.dataset.pageScript = routeName;
        script.onload = resolve;
        script.onerror = () => {script.remove(); routeScriptLoads.delete(src); reject(new Error(`加载脚本失败：${src}`));};
        document.body.appendChild(script);
    });
    routeScriptLoads.set(src, promise);
    return promise;
}

async function navigateAdmin(routeName, options = {}) {
    const route = ADMIN_ROUTES[routeName] || ADMIN_ROUTES.provider;
    const targetPath = appPath(route.path);
    if (!options.replace && window.location.pathname !== targetPath) {
        window.history.pushState({ route: routeName }, "", targetPath);
    } else if (options.replace) {
        window.history.replaceState({ route: routeName }, "", targetPath);
    }
    await loadAdminRoute(routeName);
}

async function loadAdminRoute(routeName) {
    const loadId = ++routeLoadId;
    const route = ADMIN_ROUTES[routeName] || ADMIN_ROUTES.provider;
    const routeView = document.getElementById("routeView");
    if (!routeView) return;

    document.querySelectorAll(".sidebar-nav-item").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.route === routeName);
        if (btn.dataset.route === routeName) btn.setAttribute('aria-current', 'page');
        else btn.removeAttribute('aria-current');
    });
    document.querySelector(".topbar-title h2").textContent = route.title;
    routeView.dataset.route = routeName;
    routeView.setAttribute('aria-busy', 'true');

    routeView.innerHTML = `
        <div class="route-loading" role="status" aria-live="polite">
            <div class="route-loading-mark"></div>
            <div class="route-loading-text">正在加载${route.title}</div>
        </div>
    `;

    try {
    const [resp] = await Promise.all([
        fetch(route.fragment),
        loadRouteStyle(routeName, route.style),
        loadRouteScript(routeName, route.script),
    ]);
    if (!resp.ok) throw new Error(`加载页面失败：${resp.status}`);

    const html = await resp.text();
    if (loadId !== routeLoadId) return;
    document.querySelectorAll('link[data-page-style]').forEach(link => {link.media = link.dataset.pageStyle === routeName ? 'all' : 'not all';});
    routeView.innerHTML = html;
    hydrateIcons(routeView);

    const init = window[route.init];
    if (typeof init === "function") await init();
    } catch (error) {
        if (loadId !== routeLoadId) return;
        routeView.innerHTML = emptyStateMarkup({title: `暂时无法加载${route.title}`, description: '请检查网络连接，然后重新加载。已经保存的配置不会丢失。', icon: 'alert', action: 'reload-route', actionLabel: '重新加载'});
    } finally {
        if (loadId === routeLoadId) routeView.setAttribute('aria-busy', 'false');
    }
}

window.addEventListener("popstate", () => {
    loadAdminRoute(getCurrentRouteName()).catch(e => showToast(e.message, "error"));
});

function switchTab(tabName) {
    navigateAdmin(tabName).catch(e => showToast(e.message, "error"));
}

async function checkStoredAuth() {
    const stored = localStorage.getItem("proxy_api_key");
    if (!stored) return false;
    try {
        const resp = await fetch(apiUrl("/verify-key"), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key: stored }),
        });
        return resp.ok;
    } catch (e) {
        return false;
    }
}

function hideAuthOverlay() {
    const overlay = document.getElementById("authOverlay");
    if (overlay) overlay.style.display = "none";
    const shell = document.getElementById("dashboardShell");
    if (shell) shell.style.display = "";
}

async function submitAuthKey() {
    const input = document.getElementById("authKeyInput");
    const errorEl = document.getElementById("authError");
    const key = input ? input.value.trim() : "";
    if (!key) {if (input) input.focus(); return;}
    const button = document.getElementById('authSubmit');
    if (button?.disabled) return;
    if (button) {button.disabled = true; button.textContent = '正在验证…';}
    if (errorEl) errorEl.style.display = 'none';

    try {
        const resp = await fetch(apiUrl("/verify-key"), {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ key }),
        });
        if (resp.ok) {
            localStorage.setItem("proxy_api_key", key);
            if (errorEl) errorEl.style.display = "none";
            hideAuthOverlay();
            navigateAdmin(getCurrentRouteName(), { replace: true }).catch(e => showToast(e.message, "error"));
        } else {
            if (errorEl) {errorEl.textContent = '验证未通过，请使用通用 Key 登录管理面板。'; errorEl.style.display = 'block';}
            if (input) input.focus();
        }
    } catch (e) {
        if (errorEl) {
            errorEl.textContent = "网络错误，请重试";
            errorEl.style.display = "block";
        }
    } finally {if (button) {button.disabled = false; button.textContent = '进入控制台';}}
}

document.addEventListener("DOMContentLoaded", async () => {
    hydrateIcons();
    const authed = await checkStoredAuth();
    if (authed) {
        hideAuthOverlay();
        navigateAdmin(getCurrentRouteName(), { replace: true }).catch(e => showToast(e.message, "error"));
    }
});

function activeDialog() {
    const auth = document.getElementById('authOverlay');
    if (auth?.getClientRects().length) return auth;
    return Array.from(document.querySelectorAll('.modal-overlay.show'))
        .filter(modal => modal.getClientRects().length)
        .reduce((top, modal) => !top || (Number(window.getComputedStyle(modal).zIndex) || 0) >= (Number(window.getComputedStyle(top).zIndex) || 0) ? modal : top, null);
}

document.addEventListener('keydown', event => {
    const modal = activeDialog();
    if (!modal) return;
    if (event.key === 'Escape' && !modal.hasAttribute('data-static') && !['accessKeySecretDialog', 'authOverlay'].includes(modal.id)) {
        modal.classList.remove('show');
    }
    if (event.key !== 'Tab') return;
    const controls = Array.from(modal.querySelectorAll('button, input, select, textarea, [tabindex="0"]')).filter(el => !el.disabled && el.getClientRects().length);
    const first = controls[0], last = controls.at(-1);
    if (!first) return;
    if (event.shiftKey && (document.activeElement === first || !modal.contains(document.activeElement))) {event.preventDefault(); last.focus();}
    else if (!event.shiftKey && (document.activeElement === last || !modal.contains(document.activeElement))) {event.preventDefault(); first.focus();}
});
