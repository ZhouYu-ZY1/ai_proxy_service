const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const root = path.join(__dirname, '../core/static');
function commonContext(overrides = {}) {
    const elements = new Map();
    const document = {
        documentElement: {setAttribute() {}},
        getElementById(id) { return elements.get(id) || null; },
        addEventListener() {}, querySelectorAll() {return [];},
        querySelector() {return {textContent: ''};},
    };
    const context = vm.createContext({
        window: {location: {pathname: '/admin'}, addEventListener() {}},
        document, localStorage: {getItem() {return null;}},
        setTimeout, clearTimeout, Headers,
        ...overrides,
    });
    vm.runInContext(fs.readFileSync(path.join(root, 'comm/common.js'), 'utf8'), context);
    return {context, elements};
}

test('Empty states escape content and provide an accessible next action', () => {
    const {context} = commonContext();
    const html = context.emptyStateMarkup({title: '<暂无>', description: '筛选 "A&B"', icon: 'search', action: 'reset-providers', actionLabel: '清除筛选'});
    assert.ok(html.includes('&lt;暂无&gt;'));
    assert.ok(html.includes('A&amp;B'));
    assert.ok(!html.includes('<暂无>'));
    assert.match(html, /data-ui-action="reset-providers"/);
    assert.match(html, /<button[^>]+type="button"/);
    assert.match(html, /清除筛选/);
});

test('A slow previous route cannot overwrite the page selected afterwards', async () => {
    const resolvers = [];
    const {context, elements} = commonContext({fetch: () => new Promise(resolve => resolvers.push(resolve))});
    const view = {innerHTML: '', dataset: {}, setAttribute() {}, querySelectorAll() {return [];}};
    elements.set('routeView', view);
    vm.runInContext('loadRouteStyle = loadRouteScript = async () => {};', context);
    const first = context.loadAdminRoute('provider');
    const second = context.loadAdminRoute('usage');
    resolvers[1]({ok: true, text: async () => 'usage page'});
    await second;
    resolvers[0]({ok: true, text: async () => 'old provider page'});
    await first;
    assert.equal(view.innerHTML, 'usage page');
});

test('Failed page loads offer a persistent retry action instead of leaving a spinner', async () => {
    const {context, elements} = commonContext({fetch: async () => {throw new Error('offline');}});
    const view = {innerHTML: '', dataset: {}, setAttribute() {}, querySelectorAll() {return [];}};
    elements.set('routeView', view);
    vm.runInContext('loadRouteStyle = loadRouteScript = async () => {};', context);
    await context.loadAdminRoute('provider');
    assert.match(view.innerHTML, /data-ui-action="reload-route"/);
    assert.doesNotMatch(view.innerHTML, /route-loading-mark/);
});

test('No requests means no measured success rate or latency', () => {
    const elements = new Map();
    const context = vm.createContext({document: {getElementById(id) {
        if (!elements.has(id)) elements.set(id, {textContent: ''});
        return elements.get(id);
    }}});
    vm.runInContext(fs.readFileSync(path.join(root, 'usage/usage.js'), 'utf8'), context);
    context.renderStabilityMetrics({total: 0, success: 0, failed: 0, success_rate: 0,
        average_first_token_latency_ms: null, average_total_latency_ms: null});
    assert.equal(elements.get('stabilityTotal').textContent, '0');
    assert.equal(elements.get('stabilitySuccessRate').textContent, '—');
    assert.equal(elements.get('stabilityTotalLatency').textContent, '-');
    context.renderStabilityMetrics({total: 4, success: 3, failed: 1, success_rate: 75,
        average_first_token_latency_ms: 120, average_total_latency_ms: 900});
    assert.equal(elements.get('stabilitySuccessRate').textContent, '75.0%');
});

test('Key search combines client names and enabled status without reordering the source', () => {
    const context = vm.createContext({});
    vm.runInContext(fs.readFileSync(path.join(root, 'access-keys/access-keys.js'), 'utf8'), context);
    const items = [{id: 'a', name: 'Codex 工作', enabled: true}, {id: 'b', name: 'Codex 备用', enabled: false}, {id: 'c', name: 'Cursor', enabled: true}];
    assert.deepEqual(Array.from(context.filterAccessKeys(items, '  CODEX ', 'all'), item => item.id), ['a', 'b']);
    assert.deepEqual(Array.from(context.filterAccessKeys(items, 'codex', 'disabled'), item => item.id), ['b']);
    assert.deepEqual(Array.from(context.filterAccessKeys(items, '', 'enabled'), item => item.id), ['a', 'c']);
    assert.deepEqual(items.map(item => item.id), ['a', 'b', 'c']);
});

test('Opening chat must not replace the provider HTML escaping helper', () => {
    const {context} = commonContext();
    vm.runInContext(fs.readFileSync(path.join(root, 'provider/provider.js'), 'utf8'), context);
    const escaped = context.escapeHtml('"name" & <tag>');
    vm.runInContext(fs.readFileSync(path.join(root, 'chat/chat.js'), 'utf8'), context);
    assert.equal(context.escapeHtml('"name" & <tag>'), escaped);
});

test('Provider masonry updates changing card heights and disconnects after leaving the page', () => {
    let callback, disconnected = false, masonry = false;
    const cards = [120, 260, 100, 140].map(height => ({height, style: {}, getBoundingClientRect() {return {height:this.height};}}));
    const list = {isConnected:true, classList:{toggle(name, value) {masonry = value;}}, querySelectorAll() {return cards;}};
    const {context} = commonContext({
        window: {location:{pathname:'/admin'}, addEventListener() {}, getComputedStyle() {return {getPropertyValue() {return '18px';}};}},
        ResizeObserver: class {constructor(handler) {callback=handler;} observe() {} disconnect() {disconnected=true;}},
    });
    vm.runInContext(fs.readFileSync(path.join(root, 'provider/provider.js'), 'utf8'), context);
    context.observeProviderCards(list);
    assert.equal(masonry, true);
    assert.deepEqual(cards.map(card => card.style.gridRowEnd), ['span 138', 'span 278', 'span 118', 'span 158']);
    cards[1].height = 80;
    callback();
    assert.equal(cards[1].style.gridRowEnd, 'span 98');
    list.isConnected = false;
    callback();
    assert.equal(disconnected, true);
});

test('Returning to chat restores the same conversation and composer DOM', () => {
    const original = {name: 'conversation with an unfinished draft'};
    let workspace = original;
    const routeView = {replaceChildren(node) {workspace = node;}};
    const context = vm.createContext({
        document: {querySelector() {return workspace;}, getElementById(id) {return id === 'routeView' ? routeView : null;}},
        localStorage: {getItem() {return 'same-management-key';}},
    });
    vm.runInContext(fs.readFileSync(path.join(root, 'chat/chat.js'), 'utf8'), context);
    vm.runInContext('onModelChange = () => {};', context);
    context.initChatPage();
    workspace = {name: 'new empty fragment'};
    context.initChatPage();
    assert.equal(workspace, original);
});

test('A chat response can finish after navigating away from its send button', async () => {
    const elements = new Map(Object.entries({
        userInput: {value: 'hello', style: {}}, modelSelect: {value: 'openai-high'},
        apiKey: {value: 'fixture-key'}, streamToggle: {checked: false},
        systemPrompt: {value: ''}, sendBtn: {disabled: false},
    }));
    let finish;
    const context = vm.createContext({document: {getElementById(id) {return elements.get(id) || null;}}, AbortController});
    vm.runInContext(fs.readFileSync(path.join(root, 'chat/chat.js'), 'utf8'), context);
    context.appendUserMsg = () => {};
    context.createAssistantMsg = () => ({});
    context.callOpenAI = () => new Promise(resolve => {finish = resolve;});
    const sendButton = elements.get('sendBtn');
    const sending = context.sendMessage();
    assert.equal(sendButton.disabled, true);
    elements.delete('sendBtn');
    finish();
    await assert.doesNotReject(sending);
    assert.equal(sendButton.disabled, false);
});

test('An empty model result preserves the active filter until the user changes it', () => {
    const select = {value: 'lab-retired', options: [], replaceChildren(...options) {this.options = options; this.value = options[0].value;}};
    const context = vm.createContext({
        document: {getElementById() {return select;}},
        Option: function(text, value) {this.text = text; this.value = value;},
    });
    vm.runInContext(fs.readFileSync(path.join(root, 'usage/usage.js'), 'utf8'), context);
    context.syncModelOptions([]);
    assert.equal(select.value, 'lab-retired');
    assert.ok(select.options.some(option => option.value === 'lab-retired'));
});

test('Invalidating authentication aborts chat and prevents late context from entering a new session', async () => {
    const elements = new Map(Object.entries({
        userInput: {value: 'old session', style: {}}, modelSelect: {value: 'openai-high'},
        apiKey: {value: 'fixture-key'}, streamToggle: {checked: false},
        systemPrompt: {value: ''}, sendBtn: {disabled: false},
    }));
    let finish, signal;
    const pending = new Promise(resolve => {finish = resolve;});
    const context = vm.createContext({
        document: {getElementById(id) {return elements.get(id) || null;}}, AbortController,
        proxyUrl: value => value,
        fetch: async (url, options) => {signal = options.signal; return {ok: true, json: () => pending};},
    });
    vm.runInContext(fs.readFileSync(path.join(root, 'chat/chat.js'), 'utf8'), context);
    context.appendUserMsg = () => {};
    context.createAssistantMsg = () => ({});
    const sending = context.sendMessage();
    await Promise.resolve();
    context.resetChatSession();
    assert.equal(signal.aborted, true);
    finish({choices: [{message: {content: 'old response'}}]});
    await sending;
    assert.equal(vm.runInContext('chatHistory.length', context), 0);
});

test('Keyboard focus stays in the top modal and gives authentication priority', () => {
    for (const showAuth of [false, true]) {
        const listeners = new Map();
        const makeModal = id => {
            const modal = {id, hasAttribute() {return true;}, getClientRects() {return [1];},
                contains(el) {return this.controls.includes(el);}, querySelectorAll() {return this.controls;}};
            modal.controls = [0, 1].map(index => ({disabled: false, getClientRects() {return [1];}, focus() {document.activeElement = this;}, index}));
            return modal;
        };
        const underlying = makeModal('providerModelMapModal');
        const top = makeModal('batchModelTestModal');
        const auth = makeModal('authOverlay');
        auth.getClientRects = () => showAuth ? [1] : [];
        const document = {documentElement: {setAttribute() {}},
            getElementById(id) {return id === 'authOverlay' ? auth : null;},
            addEventListener(type, listener) {listeners.set(type, listener);},
            querySelector() {return underlying;}, querySelectorAll() {return [underlying, top];}};
        commonContext({document, window: {location: {pathname: '/admin'}, addEventListener() {}, getComputedStyle() {return {zIndex: '100'};}}});
        const expected = showAuth ? auth : top;
        document.activeElement = expected.controls.at(-1);
        let prevented = false;
        listeners.get('keydown')({key: 'Tab', preventDefault() {prevented = true;}});
        assert.equal(prevented, true);
        assert.equal(document.activeElement, expected.controls[0]);
    }
});
