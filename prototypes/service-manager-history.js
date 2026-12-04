(() => {
  'use strict';
  const databaseName='ai-proxy-manager-history';
  const day=86400000;
  const defaults={enabled:false,value:7,unit:'days'};
  let databasePromise;
  function validateConfig(config){
    const value=Number(config.value),unit=config.unit;
    if(!Number.isInteger(value)||value<1||!['hours','days'].includes(unit)||value*(unit==='hours'?3600000:day)>365*day)throw new Error('保留时间须为正整数，最长 365 天。');
    return {enabled:config.enabled===true,value,unit};
  }
  function retention(config){return config.value*(config.unit==='hours'?3600000:day);}
  function openDatabase(){
    if(databasePromise)return databasePromise;
    databasePromise=new Promise((resolve,reject)=>{
      if(!globalThis.indexedDB){reject(new Error('当前浏览器无法使用本地存储。'));return;}
      const request=indexedDB.open(databaseName,1);
      request.onupgradeneeded=()=>{
        const db=request.result;
        db.createObjectStore('settings');
        db.createObjectStore('requests',{keyPath:'id'}).createIndex('expiresAt','expiresAt');
      };
      request.onerror=()=>reject(request.error);
      request.onblocked=()=>reject(new Error('请关闭其他旧版管理器页面后重试。'));
      request.onsuccess=()=>{
        const db=request.result;
        db.onversionchange=()=>{db.close();databasePromise=null;};
        resolve(db);
      };
    });
    databasePromise.catch(()=>{databasePromise=null;});
    return databasePromise;
  }
  function result(request){
    return new Promise((resolve,reject)=>{request.onsuccess=()=>resolve(request.result);request.onerror=()=>reject(request.error);});
  }
  async function transaction(mode,action){
    const db=await openDatabase();
    const tx=db.transaction(['settings','requests'],mode);
    const done=new Promise((resolve,reject)=>{tx.oncomplete=resolve;tx.onerror=()=>reject(tx.error);tx.onabort=()=>reject(tx.error||new Error('本地存储操作未完成。'));});
    try{
      const value=await action(tx.objectStore('settings'),tx.objectStore('requests'));
      await done;
      return value;
    }catch(error){
      try{tx.abort();}catch{}
      await done.catch(()=>{});
      throw error;
    }
  }
  async function configFrom(settings){
    const config=await result(settings.get('config'));
    try{return validateConfig(config||defaults);}catch{return {...defaults};}
  }
  async function retainedRecords(store,config){
    const now=Date.now(),records=await result(store.getAll()),kept=[];
    for(const record of records){
      const expiresAt=record.capturedAt+retention(config);
      if(!Number.isFinite(expiresAt)||expiresAt<=now){await result(store.delete(record.id));continue;}
      if(record.expiresAt!==expiresAt){record.expiresAt=expiresAt;await result(store.put(record));}
      kept.push(record);
    }
    return kept.sort((a,b)=>b.capturedAt-a.capturedAt||b.savedAt-a.savedAt);
  }
  async function load(){
    return transaction('readwrite',async(settings,store)=>{
      const config=await configFrom(settings);
      return {config,records:await retainedRecords(store,config)};
    });
  }
  async function configure(config){
    const checked=validateConfig(config);
    return transaction('readwrite',async(settings,store)=>{
      await result(settings.put(checked,'config'));
      return {config:checked,records:await retainedRecords(store,checked)};
    });
  }
  async function save(records){
    return transaction('readwrite',async(settings,store)=>{
      const config=await configFrom(settings);
      if(!config.enabled)return {config,records:await retainedRecords(store,config)};
      const now=Date.now();
      for(const input of records){
        if(!input||typeof input.id!=='string'||!Number.isFinite(input.capturedAt)||!input.snapshot)continue;
        const existing=await result(store.get(input.id));
        const capturedAt=existing?existing.capturedAt:input.capturedAt;
        const expiresAt=capturedAt+retention(config);
        if(expiresAt<=now)continue;
        const snapshot={};
        for(const key of ['id','model','actualModel','baseUrl','provider','keyName','keyMasked','tokens','elapsed','retries','status','time','error','messages','response','attempts','sourceRequestId','sourceTitle'])if(Object.hasOwn(input.snapshot,key))snapshot[key]=structuredClone(input.snapshot[key]);
        await result(store.put({id:input.id,capturedAt,savedAt:now,expiresAt,snapshot}));
      }
      return {config,records:await retainedRecords(store,config)};
    });
  }
  window.ServiceManagerHistory={load,configure,save,validateConfig,defaults:{...defaults}};
})();
