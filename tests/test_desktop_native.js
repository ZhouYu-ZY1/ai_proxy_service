const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const {test} = require('node:test');

test('Large history clears can outlive the normal command timeout and still receive their result', async () => {
    const timers = [], sent = [];
    let reply;
    const qt = {webChannelTransport: {}};
    const context = vm.createContext({
        window: {qt}, qt,
        QWebChannel: class {
            constructor(transport, ready) {
                ready({objects: {desktop: {
                    reply: {connect(listener) {reply = listener;}},
                    event: {connect() {}},
                    invoke(encoded) {sent.push(JSON.parse(encoded));},
                }}});
            }
        },
        setTimeout(callback, delay) {const timer = {callback, delay, cleared: false}; timers.push(timer); return timer;},
        clearTimeout(timer) {timer.cleared = true;},
    });
    vm.runInContext(fs.readFileSync(path.join(__dirname, '../desktop/web/native.js'), 'utf8'), context);
    const clearing = context.window.Native.call('history.clear');
    await Promise.resolve();
    assert.equal(sent[0].method, 'history.clear');
    assert.ok(timers[0].delay > 30000, 'Clearing a large database must not fail at the usual 30 second deadline');
    reply(JSON.stringify({id: sent[0].id, data: {deletedCount: 1200}, error: ''}));
    assert.equal((await clearing).deletedCount, 1200);
    assert.equal(timers[0].cleared, true);
    const loading = context.window.Native.call('history.load');
    const rejection = assert.rejects(loading, /操作超时/);
    await Promise.resolve();
    assert.equal(timers[1].delay, 30000);
    timers[1].callback();
    await rejection;
});
