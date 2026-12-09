'use strict';
(function(global){
  function classify(error){
    const status=Number(error&&error.status||0),name=String(error&&error.name||''),detail=String(error&&error.message||'').trim();
    if(name==='AbortError'||error&&error.timeout)return {kind:'timeout',message:'PC busy — retrying'};
    if(status===401)return {kind:'auth',message:'Sign in'};
    if(status===502||status===503||status===504||status===0)return {kind:'network',message:'PC or tunnel down'};
    if(status>=500)return {kind:'server',message:detail||`Server error ${status}`};
    return {kind:'error',message:detail||'Request failed'};
  }
  async function json(path,options={},timeout){
    const controller=new AbortController(),timer=setTimeout(()=>controller.abort(),timeout);
    try{
      const response=await fetch(path,{...options,signal:controller.signal,cache:'no-store'}),text=await response.text();
      let data;try{data=JSON.parse(text)}catch(_){data={error:text||`HTTP ${response.status}`}}
      if(!response.ok){const error=Error(data.error||data.detail||`HTTP ${response.status}`);error.status=response.status;throw error}
      return data;
    }catch(error){if(error&&error.name==='AbortError')error.timeout=true;const state=classify(error);error.userMessage=state.message;error.kind=state.kind;throw error}
    finally{clearTimeout(timer)}
  }
  const timeoutFor=path=>/\/api\/v1\/(today|strategies)(?:[/?]|$)/.test(path)?20000:10000;
  global.GplmReliability={classify,json,timeoutFor};
})(window);
