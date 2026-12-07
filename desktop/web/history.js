(() => {
  'use strict';
  const defaults={enabled:false,value:7,unit:'days'};
  function validateConfig(config){
    const value=Number(config.value),unit=config.unit;
    if(!Number.isInteger(value)||value<1||!['hours','days'].includes(unit)||value*(unit==='hours'?3600000:86400000)>365*86400000)throw new Error('保留时间须为正整数，最长 365 天。');
    return {enabled:config.enabled===true,value,unit};
  }
  window.ServiceManagerHistory={defaults,validateConfig,load:()=>Native.call('history.load'),detail:id=>Native.call('history.detail',{id}),configure:config=>Native.call('history.configure',validateConfig(config)),delete:ids=>Native.call('history.delete',{ids}),clear:()=>Native.call('history.clear')};
})();
