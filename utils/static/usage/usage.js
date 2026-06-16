function formatNumber(value, digits = 0) {
    const num = Number(value || 0);
    return num.toLocaleString("zh-CN", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
    });
}

function formatTokenNumber(value) {
    const num = Number(value || 0);
    if (num < 1000) return formatNumber(num, 0);
    if (num < 1000000) return `${formatNumber(num / 1000, 2)}K`;
    return `${formatNumber(num / 1000000, 2)}M`;
}

function formatUsageTime(value) {
    if (!value) return "-";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "-";
    return date.toLocaleString("zh-CN");
}

async function loadUsageStats() {
    const totalTokensEl = document.getElementById("usageTotalTokens");
    const totalRequestsEl = document.getElementById("usageTotalRequests");
    const todayRequestsEl = document.getElementById("usageTodayRequests");
    const todayTokensEl = document.getElementById("usageTodayTokens");
    const updatedAtEl = document.getElementById("usageUpdatedAt");
    if (!totalTokensEl || !totalRequestsEl || !todayRequestsEl || !todayTokensEl || !updatedAtEl) return;

    try {
        const resp = await fetch(apiUrl("/usage-stats"));
        if (!resp.ok) throw new Error(await resp.text());
        const data = await resp.json();
        totalTokensEl.textContent = formatTokenNumber(data.total_tokens);
        totalRequestsEl.textContent = formatNumber(data.total_requests, 0);
        todayRequestsEl.textContent = formatNumber(data.today_requests, 0);
        todayTokensEl.textContent = formatTokenNumber(data.today_tokens);
        updatedAtEl.textContent = "最后更新：" + formatUsageTime(data.updated_at);
    } catch (e) {
        showToast("加载使用数据失败: " + e.message, "error");
    }
}

function initUsagePage() {
    return loadUsageStats();
}
