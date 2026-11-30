const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

const source = fs.readFileSync(path.join(__dirname, '../core/static/access-keys/access-keys.js'), 'utf8');
const sample = {id: 'test/id', name: 'Test client', enabled: true, masked_key: '****test', openai: [], anthropic: [], invalid_providers: []};

function setup({clipboard = true, legacyCopy = false, denied = false} = {}) {
    const elements = new Map();
    const requests = [], copied = [], toasts = [], temporary = [];
    function element() {
        const classes = new Set();
        return {value: '', textContent: '', innerHTML: '', checked: true, disabled: false, readOnly: false,
            style: {}, focus() {}, select() {}, setAttribute() {},
            remove() {temporary.splice(temporary.indexOf(this), 1);},
            classList: {add(value) {classes.add(value);}, remove(value) {classes.delete(value);}, contains(value) {return classes.has(value);}}};
    }
    const document = {
        getElementById(id) {if (!elements.has(id)) elements.set(id, element()); return elements.get(id);},
        createElement() {return element();},
        body: {appendChild(value) {temporary.push(value);}},
        execCommand(command) {assert.equal(command, 'copy'); if (legacyCopy) copied.push(temporary.at(-1).value); return legacyCopy;},
    };
    const context = vm.createContext({
        document,
        navigator: clipboard ? {clipboard: {async writeText(value) {if (denied) throw new Error('denied'); copied.push(value);}}} : {},
        apiUrl: value => `/prefix/api${value}`,
        adminFetch: async (url, options = {}) => {
            requests.push({url, options});
            return {ok: true, json: async () => options.method === 'PUT' ? {...sample, name: 'renamed', can_copy: true} : {key: 'synthetic-copy-secret'}};
        },
        showToast: (...args) => toasts.push(args),
    });
    vm.runInContext(source, context);
    vm.runInContext(`accessKeyItems = [${JSON.stringify(sample)}];`, context);
    return {context, elements, document, requests, copied, toasts, temporary};
}

test('Saved key cards offer copying without including the secret in their markup', () => {
    const {context, elements} = setup();
    context.renderAccessKeys();
    assert.match(elements.get('accessKeyList').innerHTML, /onclick="copyAccessKey\(0, this\)"/);
    assert.match(elements.get('accessKeyList').innerHTML, /复制 Key/);
    assert.doesNotMatch(elements.get('accessKeyList').innerHTML, /synthetic-copy-secret/);
});

test('A saved key can be copied repeatedly, including after a page reload', async () => {
    for (let reload = 0; reload < 2; reload++) {
        const {context, requests, copied, elements} = setup();
        const button = {disabled: false};
        await context.copyAccessKey(0, button);
        await context.copyAccessKey(0, button);
        assert.deepEqual(copied, ['synthetic-copy-secret', 'synthetic-copy-secret']);
        assert.ok(requests.every(item => item.url === '/prefix/api/access-keys/test%2Fid/secret'));
        assert.equal(button.disabled, false);
        assert.equal(elements.get('accessKeySecret')?.textContent || '', '');
        assert.equal(vm.runInContext('accessKeyItems[0].key', context), undefined);
    }
});

test('Editing metadata locks the existing key and never sends a replacement', async () => {
    const {context, document, requests} = setup();
    context.editAccessKey(0);
    assert.equal(document.getElementById('accessKeyValue').readOnly, true);
    assert.equal(document.getElementById('accessKeyValue').value, sample.masked_key);
    assert.match(document.getElementById('accessKeyValueHint').textContent, /不可修改/);
    document.getElementById('accessKeyName').value = 'renamed';
    document.getElementById('accessKeyValue').value = 'tampered-in-the-browser';
    await context.saveAccessKey();
    assert.equal(requests[0].options.method, 'PUT');
    assert.equal(Object.hasOwn(JSON.parse(requests[0].options.body), 'key'), false);
    context.editAccessKey();
    assert.equal(document.getElementById('accessKeyValue').readOnly, false);
    assert.equal(document.getElementById('accessKeyValue').value, '');
});

test('HTTP deployments can copy with the legacy clipboard fallback and remove the temporary element', async () => {
    const {context, copied, temporary} = setup({clipboard: false, legacyCopy: true});
    await context.copyAccessKey(0);
    assert.deepEqual(copied, ['synthetic-copy-secret']);
    assert.equal(temporary.length, 0);
});

test('Denied clipboard access falls back to a selectable secret dialog', async () => {
    const {context, elements, temporary} = setup({denied: true});
    await context.copyAccessKey(0);
    assert.equal(elements.get('accessKeySecret').textContent, 'synthetic-copy-secret');
    assert.equal(elements.get('accessKeySecretDialog').classList.contains('show'), true);
    assert.equal(temporary.length, 0);
    context.closeAccessKeySecret();
    assert.equal(elements.get('accessKeySecret').textContent, '');
    assert.equal(elements.get('accessKeySecretDialog').classList.contains('show'), false);
});

test('A failed secret request displays the error and releases the copy button', async () => {
    const {context, copied, toasts, elements} = setup();
    context.adminFetch = async () => ({ok: false, json: async () => ({detail: '此 Key 尚未补录原值'})});
    const button = {disabled: false};
    await context.copyAccessKey(0, button);
    assert.deepEqual(copied, []);
    assert.equal(button.disabled, false);
    assert.equal(toasts.at(-1)[0], '此 Key 尚未补录原值');
    assert.equal(elements.get('accessKeySecret')?.textContent || '', '');
});

test('Legacy keys provide a separate original-value recovery action while the editor stays locked', () => {
    const {context, elements, document} = setup();
    vm.runInContext('accessKeyItems[0].can_copy = false;', context);
    context.renderAccessKeys();
    assert.match(elements.get('accessKeyList').innerHTML, /onclick="recoverAccessKey\(0\)"/);
    assert.match(elements.get('accessKeyList').innerHTML, /补录原 Key/);
    context.editAccessKey(0);
    assert.equal(document.getElementById('accessKeyValue').readOnly, true);
    context.closeAccessKeyEditor();
    context.recoverAccessKey(0);
    assert.equal(elements.get('accessKeyRecoveryDialog').classList.contains('show'), true);
    assert.equal(elements.get('accessKeyRecoveryValue').value, '');
});

test('Recovering a legacy key submits only its original value and enables subsequent copying', async () => {
    const {context, elements, requests, copied} = setup();
    vm.runInContext('accessKeyItems[0].can_copy = false;', context);
    context.recoverAccessKey(0);
    elements.get('accessKeyRecoveryValue').value = 'synthetic-copy-secret';
    await context.saveRecoveredAccessKey();
    assert.deepEqual(JSON.parse(requests[0].options.body), {key: 'synthetic-copy-secret'});
    assert.equal(elements.get('accessKeyRecoveryValue').value, '');
    assert.equal(elements.get('accessKeyRecoveryDialog').classList.contains('show'), false);
    assert.match(elements.get('accessKeyList').innerHTML, /onclick="copyAccessKey\(0, this\)"/);
    await context.copyAccessKey(0);
    assert.deepEqual(copied, ['synthetic-copy-secret']);
});

test('A wrong recovery value keeps the recovery dialog open and displays the server rejection', async () => {
    const {context, elements} = setup();
    vm.runInContext('accessKeyItems[0].can_copy = false;', context);
    context.recoverAccessKey(0);
    elements.get('accessKeyRecoveryValue').value = 'wrong-value';
    context.adminFetch = async () => ({ok: false, json: async () => ({detail: 'Key 创建后不可修改'})});
    await context.saveRecoveredAccessKey();
    assert.equal(elements.get('accessKeyRecoveryError').hidden, false);
    assert.match(elements.get('accessKeyRecoveryError').textContent, /不可修改/);
    assert.equal(elements.get('accessKeyRecoveryDialog').classList.contains('show'), true);
    context.closeAccessKeyRecovery();
    assert.equal(elements.get('accessKeyRecoveryValue').value, '');
});
