const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const test = require('node:test');

const root = path.join(__dirname, '../core/static');
function harness(file) {
    const elements = new Map();
    const calls = [];
    function element() {
        const children = new Map();
        return {value: '', checked: false, innerHTML: '', textContent: '', disabled: false,
            classList: {add() {}, remove() {}, toggle() {}}, focus() {}, appendChild() {},
            querySelector(selector) {
                if (!children.has(selector)) children.set(selector, element());
                return children.get(selector);
            },
        };
    }
    const context = vm.createContext({
        document: {querySelectorAll: () => [], getElementById(id) {
            if (!elements.has(id)) elements.set(id, element());
            return elements.get(id);
        }, createElement: element},
        URLSearchParams, URL, console, showToast() {}, confirm: () => true,
        apiUrl: value => `/api${value}`, emptyStateMarkup: () => '',
        adminFetch: async (url, options = {}) => {
            calls.push({url, body: options.body ? JSON.parse(options.body) : null, method: options.method});
            return {ok: true, json: async () => ({ok: true})};
        },
    });
    vm.runInContext(fs.readFileSync(path.join(root, file), 'utf8'), context);
    const run = source => vm.runInContext(source, context);
    return {context, elements, calls, run};
}

test('Gemini model probes and batches select native endpoints independently', async () => {
    const {run, calls} = harness('provider/provider.js');
    run("editingModelMapDraft = {baseUrl:'https://native.invalid',apiKey:'secret'}");
    await run("requestModelTest('gemini', 'gemini-pro')");
    assert.equal(calls[0].body.api_type, 'gemini');
    assert.equal(calls[0].body.endpoint, '/v1beta/models/gemini-pro:generateContent');
    run("fetchedProviderModels = {openai:[],anthropic:[],gemini:['gemini-pro']}");
    const groups = JSON.parse(run('JSON.stringify(collectBatchTestModels())'));
    assert.deepEqual(groups.map(group => group.type), ['gemini']);
    assert.match(groups[0].endpoint, /generateContent/);
});

test('Gemini mapping draft serializes all tiers and independent other rule', async () => {
    const {run, elements} = harness('provider/provider.js');
    run("editingModelMapDraft = {baseUrl:'https://native.invalid',apiKey:'secret'}; getModelValue = (prefix,type,tier) => type + '-' + tier; getOtherModelRule = type => ({mode:'override', model:type+'-custom'})");
    await run('saveProviderModelMap()');
    const draft = JSON.parse(run('JSON.stringify(draftProviderModelMap)'));
    assert.deepEqual(draft.gemini, {low:'gemini-low',medium:'gemini-medium',high:'gemini-high',other:{mode:'override',model:'gemini-custom'}});
    assert.equal(draft.openai.high, 'openai-high');
    assert.equal(draft.anthropic.high, 'anthropic-high');
    assert.equal(elements.get('providerDraftModelMapStatus').textContent, '已配置模型映射');
});

test('Gemini discovery updates native-only model dropdowns', async () => {
    const {context, run} = harness('provider/provider.js');
    context.adminFetch = async () => ({ok:true, json:async () => ({openai_models:['compatible'],anthropic_models:['claude'],gemini_models:['gemini-native']})});
    run('const built = []; buildModelOptions = (...args) => built.push(args)');
    await run('doFetchProviderModels()');
    assert.deepEqual(JSON.parse(run('JSON.stringify(fetchedProviderModels.gemini)')), ['gemini-native']);
    assert.equal(run("built.filter(args => args[1] === 'gemini').length"), 4);
});

test('Gemini main/backup assignment, keys and tuning preserve other protocols', async () => {
    const {run} = harness('provider/provider.js');
    run(`configData = {providers:[{id:'native-a',active_key_index:1},{id:'native-b',active_key_index:0}],
        active_provider:'legacy', active_openai_providers:[{provider_id:'openai'}], active_anthropic_providers:[{provider_id:'claude'}]};
        saveConfig = async () => {}`);
    assert.equal(run('typeof activateGeminiProviderSlot'), 'function');
    assert.deepEqual(JSON.parse(run('JSON.stringify(getActiveGeminiConfigs().filter(slot => slot.provider_id))')), []);
    await run("activateGeminiProviderSlot('native-a',1); activateGeminiProviderSlot('native-b',2)");
    await run("activateGeminiProviderSlot('native-a',2)");
    await run("selectGeminiKey('native-a',0,2); saveGeminiSlotRetryAttempts(2,'4'); saveGeminiSlotTimeout(2,'123')");
    const saved = JSON.parse(run('JSON.stringify(configData)'));
    assert.deepEqual(saved.active_gemini_providers.map(slot => slot.provider_id), ['native-b','native-a']);
    assert.equal(saved.active_gemini_providers[1].key_index, 0);
    assert.equal(saved.active_gemini_providers[1].retry_attempts, 4);
    assert.equal(saved.active_gemini_providers[1].timeout_seconds, 123);
    assert.equal(saved.active_provider, 'legacy');
    assert.deepEqual(saved.active_openai_providers, [{provider_id:'openai'}]);
    run("removeProviderFromActiveConfig('native-a')");
    assert.equal(run("configData.active_gemini_providers.some(slot => slot.provider_id === 'native-a')"), false);
});

test('Gemini controls join the existing model modal and provider route controls', () => {
    const {context, run} = harness('provider/provider.js');
    const inserted = [];
    context.document.getElementById = () => null;
    context.document.querySelector = selector => ({insertAdjacentHTML: (position, html) => inserted.push({selector, html})});
    assert.equal(run('typeof ensureGeminiModelControls'), 'function');
    run('ensureGeminiModelControls()');
    const html = inserted.map(entry => entry.html).join('');
    for (const tier of ['high','medium','low','other']) {
        assert.ok(html.includes(`modal-combo-gemini-${tier}`));
        assert.ok(html.includes(`testTierModel('gemini', '${tier}')`));
    }
    assert.match(html, /modal-other-mode-gemini/);
    assert.match(html, /generateContent/);
    const disclosure = html.match(/<details\b[^>]*id="modal-gemini-native-models"[^>]*>([\s\S]*?)<\/details>/);
    assert.ok(disclosure, 'Gemini mapping must have one disclosure containing the entire form');
    const content = disclosure[1].split('</summary>')[1];
    for (const tier of ['high', 'medium', 'low', 'other']) {
        assert.ok(content.includes(`modal-combo-gemini-${tier}`), `${tier} must collapse with Gemini`);
    }
    assert.match(content, /class="other-model-settings"/);
    assert.match(content, /id="modal-other-mode-gemini"/);
    assert.match(content, /原生测试接口[\s\S]*generateContent/);
    assert.doesNotMatch(disclosure[0].split('>')[0], /\sopen(?:\s|=|$)/);
    const details = {open: true};
    context.document.getElementById = id => id === 'modal-gemini-native-models' ? details : null;
    run('resetProviderModelMapForm()');
    assert.equal(details.open, false);
    const source = fs.readFileSync(path.join(root, 'provider/provider.js'), 'utf8');
    assert.match(source, /activateGeminiProviderSlot\('\$\{provider.id\}', 1\)/);
    assert.match(source, /activateGeminiProviderSlot\('\$\{provider.id\}', 2\)/);
});

test('Gemini route group renders collapsed by default', () => {
    const {context, elements, run} = harness('provider/provider.js');
    run(`configData = {providers: []}; getActiveOpenaiConfigs = () => []; getActiveAnthropicConfigs = () => [];
        getActiveGeminiConfigs = () => [{provider_id:'native',model:'gemini-2.5-pro'}];
        getActiveImageConfigs = () => []; renderProviderCards = () => {}`);
    const msgContainer = context.document.getElementById('curMessageProviders');
    msgContainer.querySelector = selector => {
        assert.equal(selector, '.route-protocol--gemini');
        return null;
    };

    run('render()');

    const html = elements.get('curMessageProviders').innerHTML;
    assert.match(html, /<details class="route-protocol route-protocol--gemini" id="gemini-route-group">/);
    assert.match(html, /<summary class="route-protocol-title gemini-disclosure-summary">[\s\S]*<strong>Gemini<\/strong>[\s\S]*Generate \/ Stream/);
    assert.doesNotMatch(html, /<details class="route-protocol route-protocol--gemini" id="gemini-route-group" open/);
    assert.match(html, /gemini-2\.5-pro/);
});

test('Gemini route group preserves its expanded state when routes rerender', () => {
    const {context, run} = harness('provider/provider.js');
    run(`configData = {providers: []}; getActiveOpenaiConfigs = () => []; getActiveAnthropicConfigs = () => [];
        getActiveGeminiConfigs = () => []; getActiveImageConfigs = () => []; renderProviderCards = () => {}`);
    const msgContainer = context.document.getElementById('curMessageProviders');
    const routeStates = [{open: true}, {open: false}];
    let queryCount = 0;
    msgContainer.querySelector = selector => {
        assert.equal(selector, '.route-protocol--gemini');
        return routeStates[Math.min(queryCount++, routeStates.length - 1)];
    };

    run('render()');

    assert.equal(routeStates[1].open, true);
});

test('Gemini provider tag is explicit and available in existing tag controls', () => {
    const {context, run} = harness('provider/provider.js');
    const inserted = [];
    context.document.getElementById = () => null;
    context.document.querySelector = selector => ({insertAdjacentHTML: (position, html) => inserted.push({selector, html})});
    assert.equal(run("PROVIDER_TAGS.some(tag => tag.value === 'gemini' && tag.label === 'Gemini')"), true);
    run('ensureGeminiModelControls()');
    assert.ok(inserted.some(entry => entry.html.includes('providerTag-gemini')));
    assert.deepEqual(JSON.parse(run("JSON.stringify(getProviderTags({name:'Gemini native'}))")), ['gemini']);
});

test('Dedicated key Gemini drafts initialize and serialize alongside existing protocols', async () => {
    const {context, run, calls, elements} = harness('access-keys/access-keys.js');
    run('editAccessKey()');
    assert.deepEqual(JSON.parse(run('JSON.stringify(accessKeyDraft.gemini)')), []);
    run("accessKeyProviders = [{id:'native',name:'Native',key_options:[]}]; addAccessKeySlot('gemini'); setAccessKeySlot('gemini',0,'provider_id','native')");
    assert.match(elements.get('accessKeySlotsGemini').innerHTML, /Native/);
    elements.get('accessKeyName').value = 'Gemini client';
    elements.get('accessKeyEnabled').checked = true;
    context.adminFetch = async (url, options) => {
        calls.push({url, body:JSON.parse(options.body)});
        return {ok:true,json:async()=>({id:'saved',name:'Gemini client',enabled:true,masked_key:'****saved',openai:[],anthropic:[],gemini:[{provider_id:'native'}],invalid_providers:[]})};
    };
    await run('saveAccessKey()');
    assert.equal(calls[0].body.gemini[0].provider_id, 'native');
    assert.deepEqual(calls[0].body.openai, []);
    assert.deepEqual(calls[0].body.anthropic, []);
    assert.match(elements.get('accessKeyList').innerHTML, /Gemini/);
    assert.match(fs.readFileSync(path.join(root, 'access-keys/access-keys.html'), 'utf8'), /addAccessKeySlot\('gemini'\)/);
});

test('Dedicated key Gemini picker uses native discovery list and selected provider key', async () => {
    const {context, run, calls, elements} = harness('access-keys/access-keys.js');
    run(`accessKeyProviders = [{id:'native',name:'Native',key_options:[{id:'key-b',label:'B',masked_key:'****abcd'}],model_map:{gemini:{high:'mapped-native'}}}];
        accessKeyDraft = {openai:[],anthropic:[],gemini:[{provider_id:'native',provider_key_id:'key-b',model_mode:'fixed',model:'private-native'}]}`);
    context.adminFetch = async url => {
        calls.push({url});
        return {ok:true,json:async()=>({openai_models:['gpt-compatible'],anthropic_models:['claude-compatible'],gemini_models:['gemini-native','<unsafe-native>']})};
    };
    await run("loadAccessKeyModels('gemini',0)");
    assert.equal(new URL(calls[0].url,'https://test.invalid').searchParams.get('provider_key_id'),'key-b');
    const html = elements.get('accessKeySlotsGemini').innerHTML;
    assert.match(html, /gemini-native/);
    assert.match(html, /mapped-native/);
    assert.match(html, /private-native/);
    assert.match(html, /&lt;unsafe-native&gt;/);
    assert.doesNotMatch(html, /gpt-compatible|claude-compatible/);
});
