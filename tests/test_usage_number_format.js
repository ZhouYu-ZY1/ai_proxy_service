const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../core/static/usage/usage.js'), 'utf8');

test('Token totals use Chinese units with two decimal places', () => {
    const context = vm.createContext({});
    vm.runInContext(source, context);
    for (const [value, expected] of [
        [undefined, '0'],
        [null, '0'],
        [0, '0'],
        [999, '999'],
        [1000, '1,000'],
        [9999, '9,999'],
        [10000, '1.00万'],
        [12345, '1.23万'],
        [1000000, '100.00万'],
        [97460000, '9,746.00万'],
        [99990000, '9,999.00万'],
        [100000000, '1.00亿'],
        [123456789, '1.23亿'],
        [6242700000, '62.43亿'],
        ['10000', '1.00万'],
    ]) {
        assert.equal(context.formatTokenNumber(value), expected, `Token count: ${value}`);
    }
});

test('Request counts, latency and per-request tokens keep exact number formatting', () => {
    const context = vm.createContext({});
    vm.runInContext(source, context);
    assert.equal(context.formatNumber(49978), '49,978');
    assert.equal(context.formatLatency(12345), '12,345 ms');
    assert.equal(context.formatRequestTokens({
        input_tokens: 10000, output_tokens: 20000, total_tokens: 30000,
    }), '10,000 / 20,000 / 30,000');
});

test('Usage cards render Chinese Token units from raw API counts', async () => {
    const elements = new Map();
    const context = vm.createContext({
        document: {
            getElementById(id) {
                if (!elements.has(id)) elements.set(id, { textContent: '' });
                return elements.get(id);
            },
        },
        URLSearchParams,
        apiUrl: route => `/api${route}`,
        adminFetch: async url => {
            const request = new URL(url, 'http://test');
            assert.equal(request.pathname, '/api/usage-stats');
            assert.equal(request.searchParams.get('timezone_offset_minutes'), String(-new Date().getTimezoneOffset()));
            return { ok: true, json: async () => ({
                total_tokens: 6242700000,
                total_requests: 49978,
                today_requests: 852,
                today_tokens: 97460000,
                updated_at: '2026-10-27T16:23:11+08:00',
            }) };
        },
        showToast: message => assert.fail(message),
    });
    vm.runInContext(source, context);
    await context.loadUsageStats();
    assert.equal(elements.get('usageTotalTokens').textContent, '62.43亿');
    assert.equal(elements.get('usageTodayTokens').textContent, '9,746.00万');
    assert.equal(elements.get('usageTotalRequests').textContent, '49,978');
    assert.equal(elements.get('usageTodayRequests').textContent, '852');
    assert.ok(elements.get('usageUpdatedAt').textContent.startsWith('最后更新：'));
});

test('All Key scopes send the same browser timezone when loading today usage', async () => {
    for (const offset of [-480, 300, -330]) {
        const filter = {value: 'all'};
        const calls = [];
        const context = vm.createContext({
            document: {getElementById: id => id === 'usageKeyFilter' ? filter : {textContent: ''}},
            Date: class extends Date {getTimezoneOffset() {return offset;}},
            URLSearchParams, apiUrl: route => `/api${route}`,
            adminFetch: async url => {
                calls.push(new URL(url, 'http://test'));
                return {ok: true, json: async () => ({})};
            },
            showToast: message => assert.fail(message),
        });
        vm.runInContext(source, context);
        for (const key of ['all', 'general', 'dedicated', 'all']) {
            filter.value = key;
            await context.loadUsageStats();
            const request = calls.at(-1);
            assert.equal(request.searchParams.get('timezone_offset_minutes'), String(-offset));
            assert.equal(request.searchParams.get('access_key_id') || 'all', key);
        }
    }
});
