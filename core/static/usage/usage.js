function formatNumber(value, digits = 0) { return Number(value || 0).toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits }); }
function formatLatency(value) { return value == null ? "-" : `${formatNumber(value)} ms`; }
function formatTokenNumber(value) { const num = Number(value || 0); return num < 10000 ? formatNumber(num) : num < 100000000 ? `${formatNumber(num / 10000, 2)}万` : `${formatNumber(num / 100000000, 2)}亿`; }
function formatUsageTime(value) { const date = new Date(value); return value && !Number.isNaN(date.getTime()) ? date.toLocaleString("zh-CN") : "-"; }
function formatRequestTokens(item) {
    if (item.input_tokens == null && item.output_tokens == null && item.total_tokens == null) return "-";
    const value = tokenCount => tokenCount == null ? "-" : formatNumber(tokenCount);
    return `${value(item.input_tokens)} / ${value(item.output_tokens)} / ${value(item.total_tokens)}`;
}
function formatStreamMode(value) { return value == null ? "未知" : Number(value) ? "流式" : "非流式"; }
function formatRequestModes(item) {
    if (item.client_stream == null && item.upstream_stream == null) return "-";
    return `${formatStreamMode(item.client_stream)} → ${formatStreamMode(item.upstream_stream)}`;
}
const stability$ = id => document.getElementById(id);
const pct = value => `${Number(value || 0).toFixed(1)}%`;
const twoDigits = value => String(value).padStart(2, "0");
const dayKey = date => `${date.getFullYear()}-${twoDigits(date.getMonth() + 1)}-${twoDigits(date.getDate())}`;
const STABILITY_RANGE_KEY = "usage.stability.range";
const STABILITY_RANGE_VALUES = new Set(["today", "3", "7", "15", "30", "all"]);
function formatTrendHour(value) {
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return value || "-";
    return `${twoDigits(date.getMonth() + 1)}-${twoDigits(date.getDate())} ${twoDigits(date.getHours())}:00`;
}
let stabilityPage = 1;
let stabilityModels = [];
let stabilityModelsPage = 1;
const STABILITY_MODELS_PAGE_SIZE = 5;
let usageStatsLoadId = 0;
let stabilityLoadId = 0;

function selectedUsageKey() {
    return stability$("usageKeyFilter")?.value || "all";
}

async function loadUsageKeys() {
    try {
        if (stability$("usageKeyError")) stability$("usageKeyError").hidden = true;
        const response = await adminFetch(apiUrl("/usage/keys"));
        if (!response.ok) throw new Error(await response.text());
        const data = await response.json();
        const select = stability$("usageKeyFilter");
        const current = select.value;
        select.replaceChildren(new Option("全部 Key", "all"), ...data.items.map(item => new Option(
            `${item.name}${item.deleted ? "（已删除）" : !item.enabled && item.id !== "unauthenticated" ? "（已禁用）" : ""}`, item.id,
        )));
        select.value = data.items.some(item => item.id === current) ? current : "all";
    } catch (error) { if (stability$("usageKeyError")) stability$("usageKeyError").hidden = false; showToast(`加载 Key 筛选失败：${error.message}`, "error"); }
}

function updateUsageKeyHint() {
    const id = selectedUsageKey();
    stability$("usageKeyHint").textContent = id === "all"
        ? "按 Key 筛选会同时更新用量、稳定性、模型与请求明细。"
        : `${id === "general" ? "包含上线前未标记 Key 的历史记录。" : ""}用量按该 Key 的请求审计统计（含失败请求）；下方可继续按日期、模型与状态筛选。`;
}

async function loadUsageStats() {
    const loadId = ++usageStatsLoadId;
    if (stability$("usageStatsError")) stability$("usageStatsError").hidden = true;
    try {
        const key = selectedUsageKey();
        const params = new URLSearchParams({timezone_offset_minutes: String(-new Date().getTimezoneOffset())});
        if (key !== "all") params.set("access_key_id", key);
        const resp = await adminFetch(apiUrl(`/usage-stats?${params}`));
        if (!resp.ok) throw new Error(await resp.text());
        const data = await resp.json();
        if (loadId !== usageStatsLoadId || !stability$("usageTotalTokens")) return;
        stability$("usageTotalTokens").textContent = formatTokenNumber(data.total_tokens);
        stability$("usageTotalRequests").textContent = formatNumber(data.total_requests);
        stability$("usageTodayRequests").textContent = formatNumber(data.today_requests);
        stability$("usageTodayTokens").textContent = formatTokenNumber(data.today_tokens);
        stability$("usageUpdatedAt").textContent = `最后更新：${formatUsageTime(data.updated_at)}`;
        if (stability$("usageEmptyGuide")) stability$("usageEmptyGuide").hidden = Number(data.total_requests) > 0;
    } catch (error) {
        if (loadId !== usageStatsLoadId) return;
        ['usageTotalTokens', 'usageTotalRequests', 'usageTodayRequests', 'usageTodayTokens'].forEach(id => {if (stability$(id)) stability$(id).textContent = '—';});
        if (stability$('usageStatsError')) stability$('usageStatsError').hidden = false;
        if (stability$('usageEmptyGuide')) stability$('usageEmptyGuide').hidden = true;
        if (stability$('usageUpdatedAt')) stability$('usageUpdatedAt').textContent = '未能获取最新数据';
        showToast(`加载使用数据失败：${error.message}`, 'error');
    }
}

function readStabilityRange() {
    try {
        const saved = localStorage.getItem(STABILITY_RANGE_KEY);
        return STABILITY_RANGE_VALUES.has(saved) ? saved : "7";
    } catch (_) {
        return "7";
    }
}
function saveStabilityRange(value) {
    try {
        localStorage.setItem(STABILITY_RANGE_KEY, value);
    } catch (_) {
        // Filtering remains usable when browser storage is unavailable.
    }
}
function setStabilityDates(range) {
    const end = new Date();
    const startInput = stability$("stabilityStart");
    stability$("stabilityEnd").value = dayKey(end);
    startInput.disabled = range === "all";
    if (range === "all") {
        startInput.value = "";
        return;
    }
    const days = range === "today" ? 1 : Number(range);
    const start = new Date(end);
    start.setDate(start.getDate() - days + 1);
    startInput.value = dayKey(start);
}
function syncModelOptions(models) {
    const select = stability$("stabilityModel");
    const current = select.value || "all";
    const options = models.map(item => new Option(item.model, item.model));
    if (current !== "all" && !models.some(item => item.model === current)) {
        options.unshift(new Option(current + "（当前筛选）", current));
    }
    select.replaceChildren(new Option("全部模型", "all"), ...options);
    select.value = current;
}
function renderStabilityMetrics(summary) { stability$("stabilityTotal").textContent = formatNumber(summary.total); stability$("stabilitySuccessRate").textContent = summary.total ? pct(summary.success_rate) : "—"; stability$("stabilityFirstTokenLatency").textContent = formatLatency(summary.average_first_token_latency_ms); stability$("stabilityTotalLatency").textContent = formatLatency(summary.average_total_latency_ms); stability$("stabilityFails").textContent = formatNumber(summary.failed); stability$("stabilitySuccessHint").textContent = summary.total ? `${formatNumber(summary.success)} 次成功` : "暂无请求记录"; stability$("stabilityFirstTokenLatencyHint").textContent = summary.average_first_token_latency_ms == null ? "暂无首字数据" : "统计首个文本或工具调用增量"; stability$("stabilityTotalLatencyHint").textContent = summary.total ? "请求完成前的平均耗时" : "暂无耗时数据"; stability$("stabilityFailHint").textContent = summary.failed ? "请查看失败明细" : "当前筛选内无失败请求"; }
function renderStabilityChart(trend) {
    const svg = stability$("stabilityChart");
    const ns = "http://www.w3.org/2000/svg";
    svg.replaceChildren();
    stability$("stabilityChartLabel").textContent = trend.length
        ? `${formatTrendHour(trend[0].hour)} 至 ${formatTrendHour(trend.at(-1).hour)} · 按小时汇总`
        : "当前筛选没有请求记录";
    const hasData = trend.some(item => item.total > 0);
    svg.style.display = hasData ? '' : 'none';
    const empty = stability$('stabilityChartEmpty');
    if (empty) {
        empty.hidden = hasData;
        if (!hasData) empty.innerHTML = emptyStateMarkup({title: '当前范围内没有请求', description: '试试其他时间或筛选条件，模型请求完成后会在这里显示趋势。', icon: 'chart', action: 'reset-usage', actionLabel: '重置筛选'});
    }
    if (!hasData) {
        const text = document.createElementNS(ns, "text");
        text.setAttribute("x", "360");
        text.setAttribute("y", "130");
        text.setAttribute("text-anchor", "middle");
        text.setAttribute("fill", "#94a3b8");
        text.textContent = "暂无真实请求数据";
        svg.append(text);
        return;
    }

    const width = 720, height = 260, left = 46, right = 46, top = 18, bottom = 34;
    const innerWidth = width - left - right, innerHeight = height - top - bottom;
    const maxRequests = Math.max(4, Math.ceil(Math.max(...trend.map(item => item.total)) / 4) * 4);
    const timestamps = trend.map(item => new Date(item.hour).getTime());
    const firstTimestamp = timestamps[0], lastTimestamp = timestamps.at(-1);
    const timeSpan = lastTimestamp - firstTimestamp;
    const xAt = index => timeSpan
        ? left + (timestamps[index] - firstTimestamp) / timeSpan * innerWidth
        : left + innerWidth / 2;
    const pos = (value, index, maxValue) => [
        xAt(index),
        top + innerHeight - value / maxValue * innerHeight,
    ];

    [0, .5, 1].forEach(value => {
        const line = document.createElementNS(ns, "line");
        const y = top + innerHeight - value * innerHeight;
        line.setAttribute("x1", left);
        line.setAttribute("x2", width - right);
        line.setAttribute("y1", y);
        line.setAttribute("y2", y);
        line.setAttribute("stroke", "var(--border-color)");
        line.setAttribute('stroke-dasharray', '3 5');
        [[left - 10, 'end', formatNumber(Math.round(value * maxRequests))], [width - right + 10, 'start', `${value * 100}%`]].forEach(([x, anchor, label]) => {
            const text = document.createElementNS(ns, 'text');
            text.setAttribute('x', x); text.setAttribute('y', y + 3); text.setAttribute('text-anchor', anchor);
            text.setAttribute('fill', 'var(--text-muted)'); text.setAttribute('font-size', '11'); text.textContent = label; svg.append(text);
        });
        svg.append(line);
    });

    const requestPoints = trend.map((item, index) => pos(item.total, index, maxRequests));
    const ratePoints = trend.map((item, index) => pos(item.success_rate, index, 100));
    const area = document.createElementNS(ns, 'polygon');
    area.setAttribute('points', `${left},${height - bottom} ${requestPoints.map(point => point.join(',')).join(' ')} ${requestPoints.at(-1)[0]},${height - bottom}`);
    area.setAttribute('fill', 'var(--accent-soft)'); area.setAttribute('opacity', '.7'); svg.append(area);
    [[requestPoints, "var(--accent-primary)"], [ratePoints, "var(--chart-success)"]].forEach(([points, color]) => {
        const line = document.createElementNS(ns, "polyline");
        line.setAttribute("points", points.map(point => point.join(",")).join(" "));
        line.setAttribute("fill", "none");
        line.setAttribute("stroke", color);
        line.setAttribute("stroke-width", "2");
        if (points === ratePoints) line.setAttribute("stroke-dasharray", "5 4");
        svg.append(line);
    });

    const appendPoint = ([x, y], color, description) => {
        const point = document.createElementNS(ns, "circle");
        point.setAttribute("cx", x);
        point.setAttribute("cy", y);
        point.setAttribute("r", "4");
        point.setAttribute("fill", color);
        point.setAttribute("aria-label", description);
        const title = document.createElementNS(ns, "title");
        title.textContent = description;
        point.append(title);
        svg.append(point);
    };
    const labelStep = Math.max(1, Math.ceil(trend.length / 6));
    trend.forEach((item, index) => {
        const hourLabel = formatTrendHour(item.hour);
        appendPoint(requestPoints[index], "var(--accent-primary)", `${hourLabel}：${item.total} 个请求`);
        appendPoint(ratePoints[index], "var(--chart-success)", `${hourLabel}：成功率 ${pct(item.success_rate)}`);
        if (index % labelStep !== 0 && index !== trend.length - 1) return;
        const label = document.createElementNS(ns, "text");
        label.setAttribute("x", xAt(index));
        label.setAttribute("y", height - 10);
        label.setAttribute("text-anchor", "middle");
        label.setAttribute("fill", "var(--text-muted)");
        label.setAttribute("font-size", "11");
        label.textContent = hourLabel;
        svg.append(label);
    });
}
function renderStabilityModels(models = stabilityModels) {
    stabilityModels = Array.isArray(models) ? models : [];
    const container = stability$("stabilityModels");
    const pagination = stability$("stabilityModelsPagination");
    const pages = Math.max(1, Math.ceil(stabilityModels.length / STABILITY_MODELS_PAGE_SIZE));
    stabilityModelsPage = Math.min(Math.max(1, stabilityModelsPage), pages);
    container.replaceChildren();
    if (!stabilityModels.length) {
        container.innerHTML = emptyStateMarkup({title: '暂无模型表现数据', description: '当前范围内的请求会按模型汇总在这里。', icon: 'grid'});
        container.className = 'models-empty';
        pagination.hidden = true;
        return;
    }
    container.className = "";
    const start = (stabilityModelsPage - 1) * STABILITY_MODELS_PAGE_SIZE;
    const pageModels = stabilityModels.slice(start, start + STABILITY_MODELS_PAGE_SIZE);
    pageModels.forEach(item => {
        const row = document.createElement("button");
        row.type = "button";
        row.className = "stability-model-row";
        row.dataset.model = item.model;
        row.innerHTML = `<div><strong></strong><small>${formatNumber(item.total)} 个请求</small></div><div><div class="model-bar"><span style="width:${Math.max(0, Math.min(100, item.success_rate))}%"></span></div><small>${pct(item.success_rate)} 成功率</small></div><div class="align-right"><strong>${item.average_first_token_latency_ms == null ? "-" : formatNumber(item.average_first_token_latency_ms)} / ${formatNumber(item.average_total_latency_ms)} ms</strong><small>首字 / 总耗时</small></div><div class="align-right"><strong class="failure-count">${formatNumber(item.failed)}</strong><small>失败</small></div>`;
        row.querySelector("strong").textContent = item.model;
        row.onclick = () => { stability$("stabilityModel").value = item.model; loadStability(); };
        container.append(row);
    });
    pagination.hidden = stabilityModels.length <= STABILITY_MODELS_PAGE_SIZE;
    stability$("stabilityModelsPageInfo").textContent = `第 ${stabilityModelsPage} / ${pages} 页 · 共 ${formatNumber(stabilityModels.length)} 个模型`;
    stability$("stabilityModelsPrev").disabled = stabilityModelsPage <= 1;
    stability$("stabilityModelsNext").disabled = stabilityModelsPage >= pages;
}
function renderStabilityRequests(requests, pagination) {
    const body = stability$("stabilityErrorRows");
    body.replaceChildren();
    stability$("stabilityErrorCaption").textContent = pagination.total ? `共 ${formatNumber(pagination.total)} 条请求，每页 10 条` : "当前筛选条件下没有请求";
    stability$("stabilityPageInfo").textContent = `第 ${pagination.page} / ${pagination.pages} 页`;
    stability$("stabilityPrev").disabled = pagination.page <= 1;
    stability$("stabilityNext").disabled = pagination.page >= pagination.pages;
    if (!requests.length) {
        const row = body.insertRow();
        const cell = row.insertCell();
        cell.colSpan = 10;
        cell.className = 'requests-empty';
        cell.innerHTML = emptyStateMarkup({title: '没有符合条件的请求', description: '尝试扩大时间范围，或重置模型与状态筛选。', icon: 'search', action: 'reset-usage', actionLabel: '重置筛选'});
        return;
    }
    requests.forEach(item => {
        const row = body.insertRow();
        const cells = [
            [formatUsageTime(item.created_at), ""],
            [item.access_key_name || (item.access_key_id && item.access_key_id !== "general" ? item.access_key_id : "通用 Key（历史）"), ""],
            [item.model, ""],
            [String(item.status_code), `status-code s${String(item.status_code)[0]}`],
            [item.first_token_latency_ms == null ? "-" : `${formatNumber(item.first_token_latency_ms)} ms`, ""],
            [`${formatNumber(item.total_latency_ms)} ms`, ""],
            [formatRequestTokens(item), "token-breakdown"],
            [formatRequestModes(item), "stream-mode"],
            [item.request_id, "request-id"],
            [item.error_summary || "-", ""],
        ];
        cells.forEach(([value, className]) => {
            const cell = row.insertCell();
            cell.textContent = value;
            cell.title = value;
            if (className.startsWith('status-code')) {
                cell.textContent = '';
                const badge = document.createElement('span'); badge.className = className; badge.textContent = value; cell.append(badge);
            } else if (className) cell.className = className;
        });
    });
}
async function loadStability() {
    const loadId = ++stabilityLoadId;
    const content = stability$('stabilityContent');
    content?.setAttribute?.('aria-busy', 'true');
    if (stability$('stabilityLoadError')) stability$('stabilityLoadError').hidden = true;
    const params = new URLSearchParams({
        start_date: stability$("stabilityStart").value,
        end_date: stability$("stabilityEnd").value,
        model: stability$("stabilityModel").value,
        status: stability$("stabilityStatus").value,
        page: String(stabilityPage),
        timezone_offset_minutes: String(-new Date().getTimezoneOffset()),
    });
    if (selectedUsageKey() !== "all") params.set("access_key_id", selectedUsageKey());
    try {
        const response = await adminFetch(apiUrl(`/usage/stability?${params}`));
        if (!response.ok) throw new Error(await response.text());
        const data = await response.json();
        if (loadId !== stabilityLoadId || !stability$("stabilityErrorRows")) return;
        if (content) content.hidden = false;
        stabilityPage = data.pagination.page;
        syncModelOptions(data.models);
        renderStabilityMetrics(data.summary);
        renderStabilityChart(data.trend);
        renderStabilityModels(data.models);
        renderStabilityRequests(data.requests, data.pagination);
    } catch (error) {
        if (loadId !== stabilityLoadId) return;
        if (content) content.hidden = true;
        if (stability$('stabilityLoadError')) stability$('stabilityLoadError').hidden = false;
        showToast(`加载请求稳定性失败：${error.message}`, 'error');
    } finally {if (loadId === stabilityLoadId) content?.setAttribute?.('aria-busy', 'false');}
}
async function initUsagePage() {
    await loadUsageKeys();
    updateUsageKeyHint();
    const savedRange = readStabilityRange();
    stability$("stabilityRange").value = savedRange;
    setStabilityDates(savedRange);
    stability$("usageKeyFilter").addEventListener("change", () => {
        stabilityPage = 1;
        stabilityModelsPage = 1;
        stability$("stabilityModel").value = "all";
        updateUsageKeyHint();
        loadUsageStats();
        loadStability();
    });
    ["stabilityRange", "stabilityStart", "stabilityEnd", "stabilityModel", "stabilityStatus"].forEach(id => stability$(id).addEventListener("change", () => {
        if (id === "stabilityRange") {
            const range = stability$(id).value;
            setStabilityDates(range);
            saveStabilityRange(range);
        }
        stabilityPage = 1;
        stabilityModelsPage = 1;
        loadStability();
    }));
    stability$("stabilityPrev").onclick = () => { if (stabilityPage > 1) { stabilityPage--; loadStability(); } };
    stability$("stabilityNext").onclick = () => { stabilityPage++; loadStability(); };
    stability$("stabilityModelsPrev").onclick = () => {
        if (stabilityModelsPage > 1) {
            stabilityModelsPage--;
            renderStabilityModels();
        }
    };
    stability$("stabilityModelsNext").onclick = () => {
        const pages = Math.max(1, Math.ceil(stabilityModels.length / STABILITY_MODELS_PAGE_SIZE));
        if (stabilityModelsPage < pages) {
            stabilityModelsPage++;
            renderStabilityModels();
        }
    };
    stability$("stabilityReset").onclick = () => {
        stability$("usageKeyFilter").value = "all";
        updateUsageKeyHint();
        stability$("stabilityRange").value = "7";
        stability$("stabilityModel").value = "all";
        stability$("stabilityStatus").value = "all";
        setStabilityDates("7");
        saveStabilityRange("7");
        stabilityPage = 1;
        stabilityModelsPage = 1;
        loadUsageStats();
        loadStability();
    };
    return Promise.all([loadUsageStats(), loadStability()]);
}
