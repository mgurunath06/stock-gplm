const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const html = fs.readFileSync('src/stock_gplm/app/static/live.html', 'utf8');
const code = html.slice(html.indexOf('let screenBusy='), html.indexOf('async function openScreenChart'));
const elements = new Map();
function element() {
  const classes = new Set();
  return {value: '', disabled: false, textContent: '', innerHTML: '', classes,
    classList: {add: x => classes.add(x), remove: x => classes.delete(x),
      toggle: (x, on) => on ? classes.add(x) : classes.delete(x)}};
}
const context = {
  $: id => {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
  fetch: async () => ({status: 500, text: async () => '<!DOCTYPE html><h1>Server ingestion failed</h1>'}),
  crypto: {randomUUID: () => 'request-error'},
  AbortController,
  plain: String,
  px: String,
  post: async () => ({ok: true}),
};
context.$('screenText').value = 'outside bollinger bands';
context.$('screenTf').value = '5m';
context.$('screenScope').value = 'all';
vm.createContext(context);
vm.runInContext(code, context);

(async () => {
  await context.$('screenRun').onclick();
  assert.equal(context.$('screenStatus').textContent, 'Could not run filter');
  assert(context.$('screenStatus').classes.has('dn'));
  assert(context.$('screenRule').classes.has('dn'));
  assert.match(context.$('screenRule').textContent, /HTTP 500.*Server ingestion failed/);
  assert.match(context.$('inlineScreenRule').textContent, /Filter failed/);
  assert.equal(context.$('screenRun').disabled, false);
  console.log('Screener HTTP/HTML errors are readable, red, and reset Run');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
