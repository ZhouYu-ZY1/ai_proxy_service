(() => {
  'use strict';
  // Drafts contain their own deep copies. UI edits never receive the source objects.
  function createDraft(request){
    const original=structuredClone(request.messages||[]);
    const route={};
    for(const field of ['provider','baseUrl','keyName','keyMasked','model','actualModel'])route[field]=request[field];
    return {sourceId:request.id,route,original,items:original.map((message,index)=>({id:index,message:structuredClone(message),original:message.content})),removed:[]};
  }
  function edit(draft,id,content){
    const item=draft.items.find(item=>item.id===id);
    if(item)item.message.content=String(content);
  }
  function remove(draft,id){
    const index=draft.items.findIndex(item=>item.id===id);
    if(index<0)return;
    draft.removed.push({index,item:draft.items.splice(index,1)[0]});
  }
  function undo(draft){
    const last=draft.removed.pop();
    if(last)draft.items.splice(last.index,0,last.item);
  }
  function reset(draft){
    draft.items=draft.original.map((message,index)=>({id:index,message:structuredClone(message),original:message.content}));
    draft.removed=[];
  }
  function summary(draft){
    const edited=draft.items.filter(item=>item.message.content!==item.original).length;
    const deleted=draft.removed.length;
    const hasUser=draft.items.some(item=>item.message.role==='user'&&item.message.content.trim());
    return {edited,deleted,count:draft.items.length,dirty:edited+deleted>0,valid:hasUser};
  }
  function messages(draft){return draft.items.map(item=>structuredClone(item.message));}
  window.ServiceManagerReplay={createDraft,edit,remove,undo,reset,summary,messages};
})();
