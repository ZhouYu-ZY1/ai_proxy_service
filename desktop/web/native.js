(() => {
  'use strict';
  const pending=new Map(),listeners=new Set();
  let sequence=0;
  const ready=new Promise((resolve,reject)=>{
    if(!window.qt?.webChannelTransport){reject(new Error('请通过桌面管理器打开界面。'));return;}
    new QWebChannel(qt.webChannelTransport,channel=>{
      const bridge=channel.objects.desktop;
      bridge.reply.connect(encoded=>{
        const result=JSON.parse(encoded),task=pending.get(result.id);if(!task)return;
        clearTimeout(task.timer);pending.delete(result.id);
        if(result.error)task.reject(new Error(result.error));else task.resolve(result.data);
      });
      bridge.event.connect(encoded=>{const event=JSON.parse(encoded);listeners.forEach(listener=>listener(event));});
      resolve(bridge);
    });
  });
  async function call(method,payload){
    const bridge=await ready,id=String(++sequence);
    return new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>{pending.delete(id);reject(new Error('操作超时，请查看服务日志后重试。'));},method==='history.clear'?300000:30000);
      pending.set(id,{resolve,reject,timer});
      bridge.invoke(JSON.stringify({id,method,payload}));
    });
  }
  window.Native={call,on(listener){listeners.add(listener);return()=>listeners.delete(listener);}};
})();
