const fs=require('node:fs');
const vm=require('node:vm');
const assert=require('node:assert/strict');
const html=fs.readFileSync('src/stock_gplm/app/static/live.html','utf8');
const code=html.slice(html.indexOf('async function openScreenChart'),html.indexOf('function drawCriteria('));
const elements=new Map();let removed=0;const plotted=[],urls=[];
const context={screenMatches:[{symbol:'TCS',tf:'1d',asof:'2026-11-23'},{symbol:'ICICIBANK',tf:'15m',asof:'2026-11-23'}],screenExpression:'ema(close, 13) > ema(close, 20)',
  inlineScreenChart:null,inlineScreenRequest:0,
  $:id=>{if(!elements.has(id))elements.set(id,{});return elements.get(id)},css:()=> '#123456',
  fetch:async url=>{urls.push(url);return {ok:true,json:async()=>({candles:Array.from({length:40},(_,i)=>({time:i+1,open:100,high:102,low:99,close:101}))})}},
  window:{LightweightCharts:true},LightweightCharts:{createChart:()=>({remove:()=>removed++,addCandlestickSeries:()=>({setData:data=>plotted.push(data)}),addLineSeries:()=>({setData:()=>{}}),timeScale:()=>({fitContent:()=>{}})})}};
vm.createContext(context);vm.runInContext(code,context);
(async()=>{await context.openScreenChart(0);assert.match(urls[0],/s=TCS&tf=1D/);assert.equal(elements.get('inlineScreenTitle').textContent,'TCS · 1d');assert.match(elements.get('inlineScreenRule').textContent,/ema\(close, 13\)/);await context.openScreenChart(1);assert.match(urls[1],/s=ICICIBANK&tf=15m/);assert.equal(removed,1);assert.equal(plotted.length,2);console.log('Screener inline chart: symbol switching, timeframe, criteria and chart replacement passed')})().catch(e=>{console.error(e);process.exitCode=1});
