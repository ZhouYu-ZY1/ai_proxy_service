const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = path.join(__dirname, '../core/static');
const html = fs.readFileSync(path.join(root, 'index.html'), 'utf8');
assert.match(html.match(/window\.APP_ASSET_VERSION\s*=\s*"([^"]+)"/)?.[1] || '', /^\d{8}-.+/,
    'Admin HTML must carry a release asset version');
assert.ok(html.includes('/static/comm/common.js?v='), 'Common script must use the asset version');
const source = fs.readFileSync(path.join(root, 'comm/common.js'), 'utf8');
const context = vm.createContext({
    window: { APP_ASSET_VERSION: 'test-version', location: { pathname: '/prefix/admin' }, addEventListener() {} },
    document: { documentElement: { setAttribute() {} }, getElementById() { return null; }, addEventListener() {} },
    localStorage: { getItem() { return null; } },
});
vm.runInContext(source, context);
for (const asset of ['fragment', 'script', 'style']) {
    const url = vm.runInContext(`ADMIN_ROUTES.provider.${asset}`, context);
    assert.ok(url.startsWith('/prefix/static/'), url);
    assert.ok(url.endsWith('?v=test-version'), `Unversioned provider ${asset}: ${url}`);
}
console.log('Admin asset version tests passed');
