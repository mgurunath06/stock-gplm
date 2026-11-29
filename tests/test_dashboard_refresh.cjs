const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const html = fs.readFileSync('src/stock_gplm/app/static/live.html', 'utf8');
const code = html.slice(html.indexOf('let refreshBusy='), html.indexOf('function sse()'));
let releaseFirst;
let fetches = 0;
let renders = 0;
const first = new Promise(resolve => { releaseFirst = resolve; });
const response = {ok: true, json: async () => ({groups: []})};
const context = {
  fetch: async () => (++fetches === 1 ? first : response),
  render: () => { renders++; },
  $: () => ({classList: {add() {}, remove() {}}, querySelector: () => ({textContent: ''})}),
  SEL: 'NIFTY', S: null, select() {}, Error, String, setTimeout, clearTimeout,
};
vm.createContext(context);
vm.runInContext(code, context);

(async () => {
  const active = context.refresh();
  await context.refresh();
  assert.equal(fetches, 1, 'overlapping state download must be suppressed');
  releaseFirst(response);
  await active;
  await new Promise(resolve => setTimeout(resolve, 500));
  assert.equal(fetches, 2, 'one coalesced refresh should follow');
  assert.equal(renders, 2);
  console.log('Dashboard state refreshes are single-flight and coalesced');
})().catch(error => {
  console.error(error);
  process.exitCode = 1;
});
