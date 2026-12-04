const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '../core/static');
const requests = [];
const context = vm.createContext({
    window: {APP_ASSET_VERSION: 'test', location: {pathname: '/prefix/admin/keys'}, addEventListener() {}},
    document: {documentElement: {setAttribute() {}}, getElementById() {return null;}, addEventListener() {}},
    localStorage: {getItem(name) {return name === 'proxy_api_key' ? 'general-key' : null;}},
    Headers,
    URLSearchParams,
    fetch: async (url, options) => {requests.push({url, options}); return {ok: true, status: 200};},
});
vm.runInContext(fs.readFileSync(path.join(root, 'comm/common.js'), 'utf8'), context);

(async () => {
    assert.equal(vm.runInContext('getCurrentRouteName()', context), 'keys');
    for (const asset of ['fragment', 'script', 'style']) {
        assert.match(vm.runInContext(`ADMIN_ROUTES.keys.${asset}`, context), /^\/prefix\/static\/access-keys\/.+\?v=test$/);
    }
    await vm.runInContext('adminFetch(apiUrl("/config"), {method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"})', context);
    assert.equal(requests[0].options.headers.get('Authorization'), 'Bearer general-key');
    assert.equal(requests[0].options.headers.get('Content-Type'), 'application/json');
    assert.equal(requests[0].url, '/prefix/api/config');
    vm.runInContext(fs.readFileSync(path.join(root, 'access-keys/access-keys.js'), 'utf8'), context);
    assert.equal(vm.runInContext('accessKeyEscape("<test>\\\"&")', context), '&lt;test&gt;&quot;&amp;');
    const slotElements = new Map();
    context.document.getElementById = id => {
        if (!slotElements.has(id)) slotElements.set(id, {innerHTML: ''});
        return slotElements.get(id);
    };
    vm.runInContext(`
        accessKeyProviders = [
            {id: 'tie-a', name: '同级 A', sort_level: 5.9},
            {id: 'selected-low', name: '选中低等级', sort_level: -10},
            {id: 'invalid', name: '无效等级', sort_level: 'invalid'},
            {id: 'high', name: '高等级', sort_level: '10'},
            {id: 'tie-b', name: '同级 B', sort_level: 5},
            {id: 'unset', name: '未设置等级'},
            {id: 'archived', name: '已归档', sort_level: 999, archived: true},
        ];
        accessKeyDraft = {
            openai: [{provider_id: 'selected-low'}, {provider_id: 'high'}],
            anthropic: [{provider_id: 'tie-b'}, {provider_id: ''}],
        };
        renderAccessKeySlots('openai');
        renderAccessKeySlots('anthropic');
    `, context);
    const providerOrders = id => Array.from(
        slotElements.get(id).innerHTML.matchAll(/<select aria-label="[^"]*服务商"[^>]*>([\s\S]*?)<\/select>/g),
        match => Array.from(match[1].matchAll(/<option value="([^"]+)"/g), option => option[1]),
    );
    assert.deepEqual(providerOrders('accessKeySlotsOpenai'), [
        ['selected-low', 'high', 'tie-a', 'tie-b', 'invalid', 'unset'],
        ['high', 'tie-a', 'tie-b', 'invalid', 'unset', 'selected-low'],
    ], 'Each OpenAI slot must pin its selection, then sort by descending integer level');
    assert.deepEqual(providerOrders('accessKeySlotsAnthropic'), [
        ['tie-b', 'high', 'tie-a', 'invalid', 'unset', 'selected-low'],
        ['high', 'tie-a', 'tie-b', 'invalid', 'unset', 'selected-low'],
    ], 'Claude slots and empty selections must use the same stable level ordering');
    assert.deepEqual(Array.from(vm.runInContext('accessKeyProviders.map(item => item.id)', context)),
        ['tie-a', 'selected-low', 'invalid', 'high', 'tie-b', 'unset', 'archived'],
        'Rendering must not reorder the shared provider list');
    vm.runInContext("setAccessKeySlot('openai', 0, 'provider_id', 'unset')", context);
    assert.deepEqual(providerOrders('accessKeySlotsOpenai')[0],
        ['unset', 'high', 'tie-a', 'tie-b', 'invalid', 'selected-low'],
        'Changing a provider must immediately pin the new selection');
    vm.runInContext("setAccessKeySlot('anthropic', 0, 'provider_id', 'archived')", context);
    assert.deepEqual(providerOrders('accessKeySlotsAnthropic')[0],
        ['archived', 'high', 'tie-a', 'tie-b', 'invalid', 'unset', 'selected-low'],
        'An existing archived selection must remain visible as an invalid reference');
    assert.match(slotElements.get('accessKeySlotsAnthropic').innerHTML, /已失效：archived/);
    vm.runInContext(`
        accessKeyProviders = [{id: 'models-a', name: '模型 A', model_map: {openai: {high: 'mapped-a'}}, key_options: [
            {id: 'key-a', label: '<key A>', masked_key: '****abcd'},
            {id: 'key-b', label: 'key B', masked_key: '****efgh'},
        ]}, {id: 'models-b', name: '模型 B', key_options: []}];
        accessKeyDraft = {openai: [{provider_id: 'models-a', model_mode: 'fixed', model: 'custom-existing', provider_key_id: 'key-b'}], anthropic: []};
        renderAccessKeySlots('openai');
    `, context);
    let modelHtml = slotElements.get('accessKeySlotsOpenai').innerHTML;
    assert.match(modelHtml, /mapped-a/);
    assert.match(modelHtml, /自定义输入/);
    assert.match(modelHtml, /custom-existing/);
    assert.match(modelHtml, /跟随服务商/);
    assert.match(modelHtml, /&lt;key A&gt;/);
    assert.match(modelHtml, /value="key-b" selected/);
    const modelRequests = [];
    context.adminFetch = async url => {
        modelRequests.push(url);
        return {ok: true, json: async () => ({openai_models: ['fetched-a', '<unsafe-model>'], anthropic_models: ['claude-a']})};
    };
    await vm.runInContext("loadAccessKeyModels('openai', 0)", context);
    assert.equal(new URL(modelRequests[0], 'http://test').searchParams.get('provider'), 'models-a');
    assert.equal(new URL(modelRequests[0], 'http://test').searchParams.get('provider_key_id'), 'key-b');
    modelHtml = slotElements.get('accessKeySlotsOpenai').innerHTML;
    assert.match(modelHtml, /fetched-a/);
    assert.match(modelHtml, /&lt;unsafe-model&gt;/);
    assert.doesNotMatch(modelHtml, /claude-a/);
    assert.match(modelHtml, /custom-existing/);
    vm.runInContext("setAccessKeyModel('openai', 0, 'fetched-a')", context);
    assert.equal(vm.runInContext('accessKeyDraft.openai[0].model', context), 'fetched-a');
    vm.runInContext("setAccessKeyModel('openai', 0, '__custom__')", context);
    assert.match(slotElements.get('accessKeySlotsOpenai').innerHTML, /自定义模型/);
    vm.runInContext("setAccessKeySlot('openai', 0, 'model', 'typed-model')", context);
    context.adminFetch = async () => ({ok: false, json: async () => ({detail: '模型列表暂不可用'})});
    await vm.runInContext("loadAccessKeyModels('openai', 0, true)", context);
    modelHtml = slotElements.get('accessKeySlotsOpenai').innerHTML;
    assert.match(modelHtml, /模型列表暂不可用/);
    assert.match(modelHtml, /typed-model/);
    vm.runInContext("setAccessKeySlot('openai', 0, 'provider_id', 'models-b')", context);
    assert.equal(vm.runInContext('accessKeyDraft.openai[0].provider_key_id || ""', context), '');
    assert.doesNotMatch(slotElements.get('accessKeySlotsOpenai').innerHTML, /mapped-a|fetched-a/);
    vm.runInContext("accessKeyDraft.openai[0].provider_key_id = 'deleted-key'; renderAccessKeySlots('openai')", context);
    assert.match(slotElements.get('accessKeySlotsOpenai').innerHTML, /已失效/);
    assert.match(fs.readFileSync(path.join(root, 'index.html'), 'utf8'), /data-route="keys"/);
    for (const file of ['provider/provider.js', 'proxy/proxy.js', 'usage/usage.js']) {
        assert.doesNotMatch(fs.readFileSync(path.join(root, file), 'utf8'), /\bfetch\(apiUrl\(/,
                            `${file} must attach authentication to admin API requests`);
    }
    const elements = new Map();
    const usageCalls = [];
    const usageContext = vm.createContext({
        document: {getElementById(id) {
            if (!elements.has(id)) elements.set(id, {value: '', textContent: '', replaceChildren(...options) {this.options = options;}});
            return elements.get(id);
        }},
        URLSearchParams, Date, apiUrl: value => `/api${value}`,
        Option: function(text, value) {return {text, value};},
        showToast(message) {assert.fail(message);},
        adminFetch: async url => {
            usageCalls.push(url);
            return {ok: true, json: async () => url.includes('/usage/keys') ? {items: [
                {id: 'general', name: '通用 Key', enabled: true, deleted: false},
                {id: 'key-b', name: '<old-key>', enabled: false, deleted: true},
            ]} : url.includes('/usage-stats') ? {total_tokens: 12000, total_requests: 2, today_tokens: 3, today_requests: 1} : {
                pagination: {page: 1}, summary: {total: 2}, models: [], trend: [], requests: [],
            }};
        },
    });
    vm.runInContext(fs.readFileSync(path.join(root, 'usage/usage.js'), 'utf8'), usageContext);
    vm.runInContext(`
        document.getElementById('usageKeyFilter').value = 'key-b';
        syncModelOptions = renderStabilityMetrics = renderStabilityChart = renderStabilityModels = renderStabilityRequests = () => {};
    `, usageContext);
    await vm.runInContext('loadUsageStats()', usageContext);
    await vm.runInContext('loadStability()', usageContext);
    assert.equal(new URL(usageCalls[0], 'http://test').searchParams.get('access_key_id'), 'key-b');
    assert.equal(new URL(usageCalls[1], 'http://test').searchParams.get('access_key_id'), 'key-b');
    assert.equal(elements.get('usageTotalTokens').textContent, '1.20万');
    await vm.runInContext('loadUsageKeys()', usageContext);
    assert.equal(elements.get('usageKeyFilter').options[2].text, '<old-key>（已删除）');
    console.log('Access key navigation, authenticated requests and escaping passed');
})().catch(error => {console.error(error); process.exitCode = 1;});
