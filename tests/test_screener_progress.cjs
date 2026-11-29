const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const html = fs.readFileSync('src/stock_gplm/app/static/live.html', 'utf8');
const code = html.slice(html.indexOf('let screenBusy='), html.indexOf('async function openScreenChart'));
const elements = new Map();
const replies = [
  {ok: true, source: 'Rule converter', expression: 'close > 100', interpretation: 'Close above 100'},
  {ok: true, rows: [{symbol: 'AAA', tf: '1d', asof: '2026-11-24', close: 101}], skipped: [], scanned: 10, cursor: 10, total: 12, done: false},
  {ok: true, rows: [], skipped: [], scanned: 2, cursor: 12, total: 12, done: true},
];
let calls = 0;
const context = {
  $: id => {
    if (!elements.has(id)) elements.set(id, {value: '', disabled: false, textContent: '', innerHTML: '',
      classList: {add() {}, remove() {}, toggle() {}}});
    return elements.get(id);
  },
  fetch: async () => ({status: 200, text: async () => JSON.stringify(replies[calls++])}),
  crypto: {randomUUID: () => 'request-1'},
  AbortController,
  plain: String,
  px: String,
  post: async () => ({ok: true}),
};
context.$('screenText').value = 'close above 100';
context.$('screenTf').value = '1d';
context.$('screenScope').value = 'all';
vm.createContext(context);
vm.runInContext(code, context);

(async () => {
  await context.$('screenRun').onclick();
  assert.equal(calls, 3, 'preview plus two scan batches');
  assert.match(context.$('screenRows').innerHTML, /AAA/);
  assert.equal(context.$('screenStatus').textContent, '1 matches / 12 evaluated · 0 unavailable');
  assert.equal(context.$('screenRun').disabled, false);
  assert.equal(context.$('screenRun').textContent, 'Run');
  console.log('Screener progressive batches and Run reset passed');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
