function getAppBasePath() {
    const path = window.location.pathname || "";
    const adminIdx = path.lastIndexOf("/admin");
    if (adminIdx > 0) return path.slice(0, adminIdx);
    return "";
}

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
    const version = window.APP_ASSET_VERSION || "20261130-access-key-provider-sort";
    return `${proxyUrl(path)}?v=${encodeURIComponent(version)}`;
}

function showToast(msg, type = "success") {
    const toast = document.getElementById("toast");
    if (!toast) return;
    toast.textContent = msg;
    toast.className = "toast " + type + " show";
    setTimeout(() => { toast.classList.remove("show"); }, 2500);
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
        icon.textContent = "☀️";
        label.textContent = "日间模式";
    } else {
        icon.textContent = "🌙";
        label.textContent = "夜间模式";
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

function loadRouteStyle(routeName, href) {
    return new Promise((resolve, reject) => {
        const existed = document.querySelector(`link[data-page-style="${routeName}"]`);
        if (existed && existed.getAttribute("href") === href) {
            resolve();
            return;
        }

        const link = document.createElement("link");
        link.rel = "stylesheet";
        link.href = href;
        link.dataset.pageStyle = routeName;
        link.onload = () => {
            document.querySelectorAll("link[data-page-style]").forEach(item => {
                if (item !== link) item.remove();
            });
            resolve();
        };
        link.onerror = () => {
            link.remove();
            reject(new Error(`加载样式失败：${href}`));
        };
        document.head.appendChild(link);
    });
}

function loadRouteScript(routeName, src) {
    return new Promise((resolve, reject) => {
        const existed = document.querySelector(`script[data-page-script="${routeName}"]`);
        if (existed) {
            resolve();
            return;
        }
        const script = document.createElement("script");
        script.src = src;
        script.dataset.pageScript = routeName;
        script.onload = resolve;
        script.onerror = () => reject(new Error(`加载脚本失败：${src}`));
        document.body.appendChild(script);
    });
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
    const route = ADMIN_ROUTES[routeName] || ADMIN_ROUTES.provider;
    const routeView = document.getElementById("routeView");
    if (!routeView) return;

    document.querySelectorAll(".sidebar-nav-item").forEach(btn => {
        btn.classList.toggle("active", btn.dataset.route === routeName);
    });
    document.querySelector(".topbar-title h2").textContent = route.title;

    routeView.innerHTML = `
        <div class="route-loading" role="status" aria-live="polite">
            <div class="route-loading-mark"></div>
            <div class="route-loading-text">正在加载${route.title}</div>
        </div>
    `;

    const [resp] = await Promise.all([
        fetch(route.fragment),
        loadRouteStyle(routeName, route.style),
        loadRouteScript(routeName, route.script),
    ]);
    if (!resp.ok) throw new Error(`加载页面失败：${resp.status}`);

    const html = await resp.text();
    routeView.innerHTML = html;

    const init = window[route.init];
    if (typeof init === "function") await init();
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
    if (!key) return;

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
            if (errorEl) errorEl.style.display = "block";
            if (input) input.value = "";
        }
    } catch (e) {
        if (errorEl) {
            errorEl.textContent = "网络错误，请重试";
            errorEl.style.display = "block";
        }
    }
}

document.addEventListener("DOMContentLoaded", async () => {
    const authed = await checkStoredAuth();
    if (authed) {
        hideAuthOverlay();
        navigateAdmin(getCurrentRouteName(), { replace: true }).catch(e => showToast(e.message, "error"));
    }
});
