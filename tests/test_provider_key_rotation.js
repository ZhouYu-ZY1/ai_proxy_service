const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../core/static/provider/provider.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../core/static/index.html'), 'utf8');
assert.ok(html.includes('id="providerKeyRotationEnabled"'), 'Provider edit modal must contain key rotation checkbox');
const elements = new Map();
const document = {
    getElementById(id) {
        if (!elements.has(id)) elements.set(id, { value: '', checked: false, classList: { add() {}, remove() {} } });
        return elements.get(id);
    },
    addEventListener() {},
    querySelectorAll() { return []; },
};
const context = vm.createContext({ document, console });
vm.runInContext(source, context);
vm.runInContext(`
configData = { providers: [
    { id: 'on', name: 'On', base_url: 'https://test.example', key_rotation_enabled: true },
    { id: 'old', name: 'Old', base_url: 'https://test.example' },
] };
saveConfig = async () => {};
closeModal = () => {};
showToast = () => {};
`, context);
vm.runInContext("showEditProviderModal('on')", context);
assert.equal(document.getElementById('providerKeyRotationEnabled').checked, true);
vm.runInContext("showEditProviderModal('old')", context);
assert.equal(document.getElementById('providerKeyRotationEnabled').checked, false);
vm.runInContext("showEditProviderModal('on'); showAddProviderModal()", context);
assert.equal(document.getElementById('providerKeyRotationEnabled').checked, false);

(async () => {
    vm.runInContext("showEditProviderModal('old')", context);
    document.getElementById('providerKeyRotationEnabled').checked = true;
    await vm.runInContext('saveProvider()', context);
    assert.equal(vm.runInContext("configData.providers[1].key_rotation_enabled", context), true);
    document.getElementById('providerKeyRotationEnabled').checked = false;
    await vm.runInContext('saveProvider()', context);
    assert.equal(vm.runInContext("configData.providers[1].key_rotation_enabled", context), false);
    assert.equal(vm.runInContext("configData.providers[0].key_rotation_enabled", context), true);
    vm.runInContext("showEditProviderModal('on')", context);
    assert.equal(document.getElementById('providerKeyRotationEnabled').checked, true);
    document.getElementById('providerKeyRotationEnabled').checked = false;
    vm.runInContext("closeModal('providerModal'); showEditProviderModal('on')", context);
    assert.equal(document.getElementById('providerKeyRotationEnabled').checked, true, 'Cancel must not persist checkbox');
    vm.runInContext("showEditProviderModal('old')", context);
    assert.equal(document.getElementById('providerKeyRotationEnabled').checked, false, 'Other provider stays disabled');
    vm.runInContext('showAddProviderModal()', context);
    document.getElementById('providerName').value = 'New';
    document.getElementById('providerId').value = 'new';
    document.getElementById('providerBaseUrl').value = 'https://test.example';
    document.getElementById('providerKeyRotationEnabled').checked = true;
    await vm.runInContext('saveProvider()', context);
    assert.equal(vm.runInContext("configData.providers[2].key_rotation_enabled", context), true);
    console.log('Provider rotation modal tests passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
