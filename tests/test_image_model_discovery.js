const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../core/static/provider/provider.js'), 'utf8');
const calls = [];
const context = vm.createContext({
    document: { querySelectorAll() { return []; } },
    apiUrl: value => `/api${value}`,
    adminFetch: async (url, options) => {
        const body = JSON.parse(options.body);
        calls.push(body);
        return { ok: true, json: async () => ({ openai_models: body.provider === 'a' ? ['flux-provider-a', 'flux-provider-a', 'custom<model>'] : ['image-provider-b'], anthropic_models: [] }) };
    },
});
vm.runInContext(source, context);
vm.runInContext(`configData = { providers: [
    {id:'a', base_url:'https://a.invalid', keys:[{key:'a1'}]},
    {id:'b', base_url:'https://b.invalid', keys:[{key:'b1'}]},
], active_image_providers:[{provider_id:'a',key_index:0,model:'saved-private-model'}] };
saveConfig = async () => {};`, context);
assert.equal(vm.runInContext('typeof fetchImageProviderModels', context), 'function', 'Image models must be fetched from each provider, not hard-coded');
(async () => {
    await vm.runInContext("fetchImageProviderModels('a')", context);
    await vm.runInContext("fetchImageProviderModels('a')", context);
    assert.equal(calls.length, 1, 'Cache must avoid repeated fetches');
    await vm.runInContext("fetchImageProviderModels('b')", context);
    assert.deepEqual(calls, [{provider:'a'}, {provider:'b'}]);
    const htmlA = vm.runInContext("renderImageSlotModel(configData.providers[0], configData.active_image_providers[0], 1)", context);
    const htmlB = vm.runInContext("renderImageSlotModel(configData.providers[1], {model:''}, 2)", context);
    assert.ok(htmlA.includes('flux-provider-a'));
    assert.ok(htmlA.includes('saved-private-model'), 'Existing custom selection must remain visible');
    assert.ok(htmlA.includes('custom&lt;model&gt;'), 'Provider model IDs must be escaped');
    assert.ok(!htmlA.includes('image-provider-b'));
    assert.ok(htmlB.includes('image-provider-b'));
    assert.ok(!htmlB.includes('flux-provider-a'));
    assert.equal((htmlA.match(/value="flux-provider-a"/g) || []).length, 1);
    assert.ok(!htmlA.includes('gpt-image-1'), 'Do not inject fixed models');
    assert.ok(htmlA.includes('onchange="onImageModelCustomInput'), 'Custom edits must not save on every keystroke');
    await vm.runInContext("fetchImageProviderModels('a', true)", context);
    assert.equal(calls.length, 3, 'Refresh must bypass cache');
    vm.runInContext("configData.providers[0].base_url = 'https://new-a.invalid'", context);
    await vm.runInContext("fetchImageProviderModels('a')", context);
    assert.equal(calls.length, 4, 'Credentials changes must invalidate cache');
    context.adminFetch = async () => ({ ok: false, json: async () => ({detail:'Synthetic failure'}) });
    await vm.runInContext("fetchImageProviderModels('a', true)", context);
    const failedHtml = vm.runInContext("renderImageSlotModel(configData.providers[0], configData.active_image_providers[0], 1)", context);
    assert.ok(failedHtml.includes('Synthetic failure'));
    assert.ok(failedHtml.includes('saved-private-model'));
    assert.ok(failedHtml.includes('自定义输入'));
    await vm.runInContext("activateImageProviderSlot('b',1)", context);
    assert.equal(vm.runInContext('configData.active_image_providers[0].model', context), '', 'Switching providers must not carry an old or hard-coded image model');
    await vm.runInContext("saveImageSlotModel(1,' image-provider-b ')", context);
    assert.equal(vm.runInContext('configData.active_image_providers[0].model', context), 'image-provider-b');
    let completeOld;
    let completeNew;
    context.adminFetch = () => new Promise(resolve => { completeOld = resolve; });
    const oldRequest = vm.runInContext("fetchImageProviderModels('a', true)", context);
    const duplicateRequest = vm.runInContext("fetchImageProviderModels('a', true)", context);
    vm.runInContext("configData.providers[0].keys = [{key:'new-key'}]", context);
    context.adminFetch = () => new Promise(resolve => { completeNew = resolve; });
    const newRequest = vm.runInContext("fetchImageProviderModels('a')", context);
    completeNew({ok:true,json:async()=>({openai_models:['new-key-model']})});
    await newRequest;
    completeOld({ok:true,json:async()=>({openai_models:['stale-key-model']})});
    await Promise.all([oldRequest, duplicateRequest]);
    const currentHtml = vm.runInContext("renderImageSlotModel(configData.providers[0], {model:''}, 1)", context);
    assert.ok(currentHtml.includes('new-key-model'));
    assert.ok(!currentHtml.includes('stale-key-model'), 'Old responses cannot overwrite the new credential list');
    console.log('Image model discovery tests passed');
})().catch(error => { console.error(error); process.exitCode = 1; });
