(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const numberFormatter=new Intl.NumberFormat('en-US');
  const number = value => numberFormatter.format(value);
  const escape = value => String(value).replace(/[&<>"']/g, char => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char]));
  const state = {service:'stopped',uptime:0,pid:null,updatedAt:Date.now(),query:'',paused:false,errorsOnly:false,unread:0,tray:false,pending:null,logs:[],requests:[]};
  let serviceInfo={healthy:false,address:'',listenAddress:'',error:''};
  const labels = {running:'生成中',completed:'已完成',failed:'请求失败',interrupted:'已中断'};
  const serviceLabels = {running:'运行中',stopped:'已停止',starting:'启动中',stopping:'停止中',restarting:'重启中',external:'端口已占用'};
  let toastTimer,uptimeBase=state.uptime,uptimeAnchor=performance.now();
  const detailView={request:null,tab:'context',opener:null,contextSignature:null,archive:null,draft:null};
  const replayDrafts=new Map();
  const replayPending=new Set(),interruptPending=new Set();
  const historyState={ready:false,busy:false,config:{enabled:false,value:7,unit:'days'},records:[],query:'',error:'',expiryTimer:null};
  const historyDelete={ids:[],all:false,opener:null};
  let historyDetailSequence=0;
  let historyWork=Promise.resolve();
  const titleCache=new WeakMap(),dirtyRequests=new Set(),logNodes=new Map(),detailFields=new Set();
  const messageGroupCache=new WeakMap(),elapsedClocks=new WeakMap(),requestOrder=new WeakMap(),requestStarts=new WeakMap();
  const requestGroups={nodes:new Map(),expanded:new Set()},finishedGroups={nodes:new Map(),expanded:new Set()},historyGroups={nodes:new Map(),expanded:new Set()};
  finishedGroups.expanded=requestGroups.expanded;
  let requestSequence=0,groupSequence=0,requestStartSequence=0;
  let activePage='overview',renderTimer=null,requestListDirty=true,countsDirty=true,logsDirty=true,detailDirty=false,serviceDirty=false;
  function scheduleRender(){
    if(renderTimer===null&&!document.hidden)renderTimer=setTimeout(flushRender,50);
  }
  function flushRender(){
    renderTimer=null;if(document.hidden)return;
    if(!$('requestDetailDialog').open){
      if(serviceDirty){renderService();serviceDirty=false;}
      if(countsDirty){renderCounts();countsDirty=false;}
      if(activePage==='requests'&&(requestListDirty||dirtyRequests.size)){
        renderRequests(requestListDirty);requestListDirty=false;dirtyRequests.clear();
      }
      if(activePage==='logs'&&logsDirty){renderLogs();logsDirty=false;}
    }
    if(detailDirty){renderRequestDetail(new Set(detailFields));detailFields.clear();detailDirty=false;}
  }
  function requestTitle(request){
    const cached=titleCache.get(request);if(cached?.messages===request.messages)return cached.title;
    const message=(request.messages||[]).findLast(item=>item.role==='user');
    if(!message)return '暂无用户消息';
    let content=message.content;
    try{
      const blocks=JSON.parse(content);
      if(Array.isArray(blocks))content=blocks.filter(item=>typeof item?.text==='string').map(item=>item.text).join(' ')||'（图片或结构化消息）';
    }catch{}
    const title=content.trim().replace(/\s+/g,' ')||'（用户消息为空）';
    titleCache.set(request,{messages:request.messages,title});return title;
  }
  function messageGroupKey(request){
    const messages=request.messages||[],cached=messageGroupCache.get(request);
    if(cached?.messages===messages)return cached.key;
    const users=[];
    for(let index=messages.length-1;index>=0&&users.length<2;index--)if(messages[index].role==='user')users.unshift(messages[index].content);
    const key=users.length?'messages:'+JSON.stringify(users):'request:'+request.id;
    messageGroupCache.set(request,{messages,key});return key;
  }
  function markRequestUpdate(request){
    if(!requestStarts.has(request))requestStarts.set(request,{time:Date.now(),order:++requestStartSequence});
    if(Number.isFinite(request.startedAt))requestStarts.get(request).time=request.startedAt;
    const order=Number.isFinite(request.updateSequence)?request.updateSequence:requestSequence+1;
    requestSequence=Math.max(requestSequence,order);requestOrder.set(request,order);
    elapsedSeconds(request);
  }
  function compareRequestStart(a,b){
    const startA=requestStarts.get(a),startB=requestStarts.get(b);
    return startB.time-startA.time||startB.order-startA.order;
  }
  function elapsedSeconds(record,live=true,now=performance.now()){
    const elapsed=Number(record.elapsed)||0;
    if(!live||record.status!=='running')return elapsed;
    let clock=elapsedClocks.get(record);
    if(!clock||clock.sample!==elapsed||clock.startedAt!==record.startedAt){
      const age=Number.isFinite(record.startedAt)?Math.max(0,(Date.now()-record.startedAt)/1000):elapsed;
      clock={sample:elapsed,startedAt:record.startedAt,base:Math.max(elapsed,age),anchor:now};elapsedClocks.set(record,clock);
    }
    return clock.base+Math.max(0,now-clock.anchor)/1000;
  }
  function renderGroupedRows(rows,records,view,requestFor,itemClass,markup,update){
    if(!records.length){
      if(rows.firstChild)rows.replaceChildren();
      view.nodes.clear();
      return;
    }
    const groups=new Map(),existing=new Map([...rows.querySelectorAll('.'+itemClass)].map(item=>[item.dataset.id,item]));
    for(const record of records){
      const key=messageGroupKey(requestFor(record));
      if(!groups.has(key))groups.set(key,[]);
      groups.get(key).push(record);
    }
    const wantedItems=new Set(),wantedRoots=new Set(),nextNodes=new Map();
    let position=0;
    for(const [key,members] of groups){
      let parent=rows,root=null,shown=members;
      if(members.length>1){
        root=view.nodes.get(key);
        if(!root){
          root=document.createElement('li');root.className='request-group';root._groupKey=key;
          const controls='requestGroupRecords'+(++groupSequence);
          const toggle='<button type="button" class="request-group-toggle" aria-controls="'+controls+'"><span class="request-group-summary"></span><span class="request-group-statuses"></span><span class="request-group-action"></span><svg class="icon" aria-hidden="true"><use href="#i-chevron"/></svg></button>';
          root.innerHTML=(view===historyGroups?'<div class="request-group-header">'+toggle+historyDeleteMarkup('删除整组')+'</div>':toggle)+'<ul class="request-group-records" id="'+controls+'"></ul>';
        }
        if(view===historyGroups){root._historyIds=members.map(record=>record.id);root.querySelector('.history-delete').title='删除该组全部 '+members.length+' 条历史记录';}
        const expanded=view.expanded.has(key),button=root.querySelector('.request-group-toggle'),counts=new Map();
        for(const member of members){const status=requestFor(member).status;counts.set(status,(counts.get(status)||0)+1);}
        setDetailText(button.querySelector('.request-group-summary'),members.length+' 次请求');
        setDetailText(button.querySelector('.request-group-statuses'),[...counts].map(([status,count])=>count+' '+labels[status]).join(' · '));
        setDetailText(button.querySelector('.request-group-action'),expanded?'收起':'展开');
        button.setAttribute('aria-expanded',String(expanded));root.dataset.expanded=String(expanded);
        parent=root.querySelector('.request-group-records');shown=expanded?members:members.slice(0,1);nextNodes.set(key,root);
      }
      shown.forEach((record,index)=>{
        let item=existing.get(record.id);const created=!item;
        if(created){const template=document.createElement('template');template.innerHTML=markup(record);item=template.content.firstElementChild;}
        item._request=requestFor(record);update(item,record,created);wantedItems.add(item);
        if(root){if(parent.children[index]!==item)parent.insertBefore(item,parent.children[index]||null);}
        else root=item;
      });
      wantedRoots.add(root);if(rows.children[position]!==root)rows.insertBefore(root,rows.children[position]||null);position++;
    }
    for(const item of existing.values())if(!wantedItems.has(item))item.remove();
    for(const root of [...rows.children])if(!wantedRoots.has(root))root.remove();
    view.nodes=nextNodes;
  }
  function toggleRequestGroup(event,view,render){
    const button=event.target.closest('.request-group-toggle');if(!button)return false;
    const key=button.closest('.request-group')._groupKey;
    if(view.expanded.has(key))view.expanded.delete(key);else view.expanded.add(key);
    render();button.focus({preventScroll:true});return true;
  }
  function formatHistoryTime(stamp){return new Date(stamp).toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false});}
  function historyDeleteMarkup(label){return '<button type="button" class="history-delete"><svg class="icon" aria-hidden="true"><use href="#i-trash"/></svg><span>'+label+'</span></button>';}
  function historyMarkup(record){
    return '<li class="history-item" data-id="'+escape(record.id)+'"><div class="history-card"><button class="history-open" aria-haspopup="dialog" aria-controls="requestDetailDialog"><span class="history-main"><span class="history-title"></span><span class="history-meta"><time class="history-time"></time><code class="history-model"></code><span class="history-retries"></span><span class="request-origin" hidden>独立重发</span></span></span><span class="history-outcome"><span class="history-status"></span><span class="history-numbers"></span></span></button>'+historyDeleteMarkup('删除')+'</div></li>';
  }
  function renderHistory(){
    const rows=$('historyRows'),now=Date.now();
    const retained=historyState.records.filter(record=>record.expiresAt>now);
    const visible=retained.filter(record=>!historyState.query||requestTitle(record.snapshot).toLowerCase().includes(historyState.query));
    renderGroupedRows(rows,visible,historyGroups,record=>record.snapshot,'history-item',historyMarkup,(item,record)=>{
      const request=record.snapshot,title=requestTitle(request),button=item.querySelector('.history-open');
      setDetailText(item.querySelector('.history-title'),title);item.querySelector('.history-title').title=title;
      setDetailText(item.querySelector('.history-time'),formatHistoryTime(record.capturedAt));item.querySelector('.history-time').dateTime=new Date(record.capturedAt).toISOString();
      setDetailText(item.querySelector('.history-model'),request.model+' → '+request.actualModel);
      setDetailText(item.querySelector('.history-retries'),'重试 '+request.retries+' 次');
      item.querySelector('.request-origin').hidden=!request.sourceRequestId;
      setDetailText(item.querySelector('.history-numbers'),number(request.tokens)+' Token · '+request.elapsed.toFixed(1)+' s');
      const badge=item.querySelector('.history-status');
      if(badge.dataset.status!==request.status){badge.innerHTML=request.status==='running'?'<span class="history-running">记录时生成中</span>':statusMarkup(request);badge.dataset.status=request.status;}
      button.title='查看完整请求 · '+title;button.setAttribute('aria-label','查看历史请求：'+title);
    });
    renderHistoryControls(retained.length);
    $('historyCount').textContent=historyState.ready?(historyState.query?visible.length+' 条匹配 · 共 '+retained.length+' 条记录':'共 '+retained.length+' 条记录'):'正在读取记录…';
    $('historyEmpty').hidden=visible.length>0;
    const searching=!!historyState.query,enabled=historyState.config.enabled;
    $('historyEmptyTitle').textContent=historyState.error&&!historyState.ready?'本地存储暂不可用':!historyState.ready?'正在读取本地记录':searching?'没有匹配的历史请求':enabled?'暂无历史请求':'历史记录尚未开启';
    $('historyEmptyDescription').textContent=historyState.error&&!historyState.ready?'实时请求监控仍可正常使用。':!historyState.ready?'请稍候。':searching?'试试最后一条用户消息中的其他关键词。':enabled?'收到新的客户端请求后会自动保存。':'开启上方开关后开始保存新请求，已有实时请求不会补存。';
  }
  function renderHistoryControls(count=historyState.records.length){
    const enabled=historyState.config.enabled;
    $('historyRows').inert=historyState.busy;
    $('historyRows').setAttribute('aria-busy',String(historyState.busy));
    $('clearHistory').disabled=!historyState.ready||historyState.busy||!count;
    if(!historyState.busy)$('historyEnabled').checked=enabled;
    $('historyEnabled').disabled=!historyState.ready||historyState.busy;
    $('saveHistorySettings').disabled=!historyState.ready||historyState.busy;
    $('historySwitchLabel').textContent=enabled?'已开启':'已关闭';
    $('historyDot').classList.toggle('off',!enabled);
    $('historyStorageState').textContent=historyState.error?'本地存储操作失败':!historyState.ready?'本地存储准备中':enabled?'正在保存新请求':'已关闭 · 保留未过期记录';
    $('historySettingsError').hidden=!historyState.error;$('historySettingsError').textContent=historyState.error;
    $('historyPage').dataset.ready=String(historyState.ready);
    if(historyState.busy)$('historyPage').dataset.busy='true';else delete $('historyPage').dataset.busy;
  }
  function applyHistoryResult(result,updateFields=false){
    historyState.config=result.config;historyState.records=result.records;historyState.ready=true;historyState.error='';
    if(!result.records.length)historyGroups.expanded.clear();
    if(updateFields){$('historyRetentionValue').value=result.config.value;$('historyRetentionUnit').value=result.config.unit;}
    $('historyRetentionValue').max=result.config.unit==='hours'?8760:365;
    renderHistory();scheduleHistoryExpiry();
  }
  function queueHistoryWork(action){
    const next=historyWork.then(action);historyWork=next.catch(()=>{});return next;
  }
  function historyFailure(error){
    historyState.error=error?.name==='QuotaExceededError'?'本地空间不足，记录未保存。可缩短保留时间后重试。':'本地存储操作未完成：'+(error?.message||'请检查磁盘空间后重试。');
    renderHistory();
  }
  function scheduleHistoryExpiry(){
    clearTimeout(historyState.expiryTimer);
    const next=historyState.records.reduce((earliest,record)=>Math.min(earliest,record.expiresAt),Infinity);
    if(Number.isFinite(next))historyState.expiryTimer=setTimeout(refreshHistory,Math.max(20,Math.min(next-Date.now()+10,60000)));
  }
  function refreshHistory(){
    return queueHistoryWork(async()=>{
      try{applyHistoryResult(await ServiceManagerHistory.load());}catch(error){historyFailure(error);}
    });
  }
  async function saveHistoryConfig(config,message){
    let checked;
    try{checked=ServiceManagerHistory.validateConfig(config);}catch(error){historyState.error=error.message;renderHistory();return;}
    if(historyState.busy)return;
    historyState.busy=true;renderHistoryControls();
    try{
      await queueHistoryWork(async()=>applyHistoryResult(await ServiceManagerHistory.configure(checked),true));
      toast(message);
    }catch(error){historyFailure(error);}
    finally{historyState.busy=false;renderHistoryControls();}
  }
  function confirmHistoryDelete(button,all=false){
    if(historyState.busy||$('historyDeleteDialog').open)return;
    const count=all?historyState.records.filter(record=>record.expiresAt>Date.now()).length:0;
    if(all&&!count)return;
    historyDelete.all=all;
    historyDelete.ids=all?[]:[...(button.closest('.request-group')?._historyIds||[button.closest('.history-item').dataset.id])];
    historyDelete.opener=button;
    $('historyDeleteTitle').textContent=all?'清空全部历史请求？':historyDelete.ids.length>1?'删除这组历史请求？':'删除这条历史请求？';
    $('historyDeleteDescription').textContent=all?'将永久清空全部本地历史请求记录（当前共 '+count+' 条，包含搜索未显示的记录），无法恢复。正在进行的请求会继续运行，清空后不再写回；新请求仍按原设置保存。':'将永久删除 '+historyDelete.ids.length+' 条历史请求记录，无法恢复。正在进行的请求会继续运行。';
    $('acceptHistoryDelete').textContent=all?'确认清空':'确认删除';
    $('historyDeleteError').hidden=true;
    $('historyDeleteDialog').showModal();$('cancelHistoryDelete').focus();
  }
  async function deleteHistoryRecords(){
    if(historyState.busy||(!historyDelete.all&&!historyDelete.ids.length))return;
    const ids=[...historyDelete.ids],all=historyDelete.all,verb=all?'清空':'删除';
    // Keep focus in the dialog when disabling its buttons. Otherwise Chromium
    // searches the large background list for a new focus target and forces layout.
    $('historyDeleteDialog').focus({preventScroll:true});
    historyState.busy=true;renderHistoryControls();
    $('cancelHistoryDelete').disabled=true;$('acceptHistoryDelete').disabled=true;
    $('acceptHistoryDelete').textContent='正在'+verb+'…';$('historyDeleteError').hidden=true;
    try{
      const result=await queueHistoryWork(async()=>{const result=await (all?ServiceManagerHistory.clear():ServiceManagerHistory.delete(ids));applyHistoryResult(result);return result;});
      $('historyDeleteDialog').close();toast('已'+verb+' '+result.deletedCount+' 条历史请求记录');
    }catch(error){
      $('historyDeleteError').textContent=verb+'未完成：'+(error.message||'请稍后重试。');$('historyDeleteError').hidden=false;
    }finally{
      historyState.busy=false;renderHistoryControls();
      $('cancelHistoryDelete').disabled=false;$('acceptHistoryDelete').disabled=false;$('acceptHistoryDelete').textContent='确认'+verb;
    }
  }
  async function openHistoryDetail(record,opener){
    if(!record.summary){openRequestDetail(record.id,opener,record);return;}
    const sequence=++historyDetailSequence,page=activePage;
    if(opener){opener.disabled=true;opener.setAttribute('aria-busy','true');}
    try{
      const detail=await ServiceManagerHistory.detail(record.id);
      if(sequence!==historyDetailSequence||page!==activePage)return;
      if(!detail){toast('该历史请求已删除或到期。');refreshHistory();return;}
      openRequestDetail(record.id,opener,detail);
    }catch(error){toast('读取请求详情失败：'+error.message);}
    finally{if(opener){opener.disabled=false;opener.removeAttribute('aria-busy');}}
  }
  const roleNames={system:'系统指令',user:'用户消息',assistant:'历史回复',tool:'工具结果'};
  function replayUnavailable(){
    const request=detailView.request;
    if(detailView.archive)return '历史请求无法编辑重发。';
    if(!request||request.status!=='running')return request?.replayReason||'原请求已结束，无法编辑重发。';
    if(!request.replayable)return request.replayReason||'此请求无法编辑重发（未认证、内容过大或已开始输出）。';
    return '';
  }
  function renderRequestActions(){
    const request=detailView.request,editing=detailView.tab==='edit';
    const available=!replayUnavailable();
    $('detailEditTab').hidden=!available;
    $('editAndReplay').hidden=editing||!available;
    $('interruptRequest').hidden=!!detailView.archive||!request||request.status!=='running';
    $('interruptRequest').disabled=state.service!=='running'||interruptPending.has(request?.id);
    if(editing)renderReplaySummary();
  }
  function ensureReplayDraft(){
    const request=detailView.request;if(!request)return null;
    if(!replayDrafts.has(request.id)){
      const draft=ServiceManagerReplay.createDraft(request);
      draft.expanded=new Set(draft.items.length?[draft.items.at(-1).id]:[]);
      replayDrafts.set(request.id,draft);
    }
    detailView.draft=replayDrafts.get(request.id);
    return detailView.draft;
  }
  function replayMessageMarkup(item,draft){
    const message=item.message,expanded=draft.expanded.has(item.id),edited=message.content!==item.original;
    const preview=message.content.slice(0,160).trim().replace(/\s+/g,' ')||'（空消息）';
    return '<article class="replay-message" data-message-id="'+item.id+'" data-role="'+message.role+'" data-edited="'+edited+'"><div class="replay-message-header"><button class="replay-message-toggle" data-replay-toggle="'+item.id+'" type="button" aria-expanded="'+expanded+'" aria-controls="replayEditorWrap'+item.id+'"><svg class="icon"><use href="#i-chevron"/></svg><span class="replay-message-label">'+escape(message.name||roleNames[message.role])+'</span><span class="replay-message-preview">'+escape(preview)+'</span></button><span class="replay-edited"'+(edited?'':' hidden')+'>已修改</span><button class="replay-delete" data-replay-delete="'+item.id+'" type="button" aria-label="删除第 '+(draft.items.indexOf(item)+1)+' 条'+escape(roleNames[message.role])+'"><svg class="icon"><use href="#i-close"/></svg>删除</button></div><div class="replay-editor-wrap" id="replayEditorWrap'+item.id+'"'+(expanded?'':' hidden')+'>'+(expanded?replayEditorMarkup(item,draft):'')+'</div></article>';
  }
  function replayEditorMarkup(item,draft){
    return '<textarea class="replay-editor" data-replay-editor="'+item.id+'" aria-label="编辑第 '+(draft.items.indexOf(item)+1)+' 条'+escape(roleNames[item.message.role])+'" spellcheck="false">'+escape(item.message.content)+'</textarea><p class="replay-editor-note">'+escape(roleNames[item.message.role])+' · <span data-replay-size>'+number(item.message.content.length)+'</span> 字符</p>';
  }
  function renderReplaySummary(){
    const draft=detailView.draft;if(!draft)return;
    const summary=ServiceManagerReplay.summary(draft);
    const selected=selectedMessageCategories(),visible=draft.items.filter(item=>selected.has(item.message.role)).length;
    $('replayMessageCount').textContent=visible===summary.count?summary.count+' 条消息':'显示 '+visible+' / '+summary.count+' 条';
    $('resetReplay').disabled=!summary.dirty;
    $('replayDeleted').hidden=summary.deleted===0;
    $('replayDeletedText').textContent='已移除 '+summary.deleted+' 条上下文，提交重发后生效。';
    $('replayEmpty').hidden=visible>0;
    $('replayEmpty').textContent=summary.count?'当前分类下没有显示的输入消息。隐藏的消息仍参与重发。':'上下文已全部移除，可撤销删除或恢复原始上下文。';
    const message=replayUnavailable()||(!summary.valid?'至少保留一条非空的用户消息后再发送。':state.service!=='running'?'服务尚未运行，无法编辑重发。':'');
    $('replayValidation').hidden=!message;$('replayValidation').textContent=message;
    $('sendReplay').disabled=!!message||replayPending.has(draft.sourceId)||interruptPending.has(draft.sourceId);
    updateCopySelection();
  }
  function renderReplay(){
    const draft=ensureReplayDraft();if(!draft)return;
    $('replayMessages').innerHTML=draft.items.map(item=>replayMessageMarkup(item,draft)).join('');
    applyMessageCategories();
    renderReplaySummary();
  }
  async function submitReplay(){
    const draft=detailView.draft;if(!draft||!ServiceManagerReplay.summary(draft).valid)return;
    const reason=replayUnavailable();if(reason){toast(reason);return;}
    if(replayPending.has(draft.sourceId)||interruptPending.has(draft.sourceId))return;
    replayPending.add(draft.sourceId);
    $('sendReplay').disabled=true;
    try{
      const result=await Native.call('replay',{sourceId:draft.sourceId,messages:ServiceManagerReplay.messages(draft)});
      replayDrafts.delete(draft.sourceId);navigate('requests',{focus:false});
      if(state.requests.some(item=>item.id===result.id))openRequestDetail(result.id,null);
      else pendingDetailId=result.id;
      toast('已替换当前请求上下文，结果将返回原调用方');
    }catch(error){toast(error.message);}
    finally{replayPending.delete(draft.sourceId);if(detailView.draft)renderReplaySummary();}
  }
  async function interruptRequest(){
    const request=detailView.request;
    if(detailView.archive||!request||request.status!=='running'||interruptPending.has(request.id))return;
    interruptPending.add(request.id);renderRequestActions();
    try{
      await Native.call('interrupt',{requestId:request.id});
      toast('已中断当前请求及其全部重试');
    }catch(error){toast(error.message);}
    finally{interruptPending.delete(request.id);renderRequestActions();}
  }
  async function viewSourceRequest(){
    const id=detailView.request?.sourceRequestId;if(!id)return;
    const live=state.requests.find(item=>item.id===id);
    if(live){openRequestDetail(id,null);return;}
    let archive=historyState.records.find(item=>item.id===id&&item.expiresAt>Date.now());
    if(!archive){await refreshHistory();archive=historyState.records.find(item=>item.id===id&&item.expiresAt>Date.now());}
    if(detailView.request?.sourceRequestId!==id)return;
    if(archive){await openHistoryDetail(archive,null);return;}
    toast('原请求已不在当前列表或保留期限内。');
  }
  function messageMarkup(message,index,expanded){
    return '<article class="context-message" data-role="'+message.role+'"><div class="message-heading"><button class="message-toggle" data-message-toggle="'+index+'" aria-expanded="'+expanded+'" aria-controls="contextMessage'+index+'"><svg class="icon"><use href="#i-chevron"/></svg><span class="message-role '+message.role.toUpperCase()+'">'+message.role.toUpperCase()+'</span><span class="message-name">'+escape(message.name||roleNames[message.role])+'</span><span class="message-size">'+number(message.content.length)+' 字符</span></button><button class="copy-inline message-copy" data-copy-message="'+index+'" aria-label="复制第 '+(index+1)+' 条消息" title="复制消息"><svg class="icon"><use href="#i-copy"/></svg></button></div><pre class="message-content" id="contextMessage'+index+'"'+(expanded?'':' hidden')+'>'+(expanded?escape(message.content):'')+'</pre></article>';
  }
  function renderAttempts(request){
    const rows=$('attemptList'),attempts=(request.attempts||[]).slice().reverse();
    const signature=JSON.stringify(attempts.map(attempt=>attempt.id));
    if(rows.dataset.signature!==signature){
      rows.innerHTML=attempts.map((attempt,index)=>{const number=attempts.length-1-index;return '<li class="attempt-item"><div class="attempt-heading"><span class="attempt-title">'+(number===0?'首次请求':'重试 '+number)+'<span class="attempt-time"></span></span><span class="attempt-outcome"><span class="attempt-elapsed"></span><span class="attempt-state"></span></span></div><div class="attempt-card"><div class="attempt-provider"></div><div class="attempt-url"></div><div class="attempt-route"><span class="attempt-model"></span><span class="attempt-key"></span></div><p class="attempt-reason"></p></div></li>';}).join('');
      rows.dataset.signature=signature;
    }
    attempts.forEach((attempt,index)=>{
      const row=rows.children[index];row.dataset.status=attempt.status;row._attempt=attempt;
      const fields={'.attempt-time':attempt.time,'.attempt-elapsed':elapsedSeconds(attempt,!detailView.archive&&request.status==='running').toFixed(1)+' s','.attempt-state':labels[attempt.status],'.attempt-provider':attempt.provider,'.attempt-url':attempt.baseUrl,'.attempt-model':attempt.actualModel,'.attempt-key':attempt.keyMasked,'.attempt-reason':attempt.reason};
      for(const [selector,value] of Object.entries(fields))setDetailText(row.querySelector(selector),value);
      row.querySelector('.attempt-key').title=attempt.keyName;
    });
    $('attemptsSummary').textContent=attempts.length?'共 '+attempts.length+' 次尝试 · 首次请求 + '+request.retries+' 次重试':'暂无尝试记录 · 当前重试 '+request.retries+' 次';
    const missing=attempts.length!==request.retries+1;
    $('attemptRecordNote').hidden=!missing;
    $('attemptRecordNote').textContent=missing?'已收到重试次数，部分尝试的详细记录尚未提供。':'';
  }
  function setDetailText(element,value){value=String(value??'');if(element.textContent!==value)element.textContent=value;}
  function setReply(element,value){
    const previous=element._reply||'';if(value===previous)return;
    if(element.firstChild?.nodeType===Node.TEXT_NODE&&value.startsWith(previous))element.firstChild.appendData(value.slice(previous.length));
    else element.textContent=value;
    element._reply=value;
  }
  function renderRequestDetail(fields=null){
    const request=detailView.request;if(!$('requestDetailDialog').open||!request)return;
    const changed=(...names)=>!fields||names.some(name=>fields.has(name));
    if(changed('sourceRequestId','sourceTitle')){
      $('detailLineage').hidden=!request.sourceRequestId||detailView.tab==='edit';
      setDetailText($('viewSourceRequest'),request.sourceTitle||request.sourceRequestId||'');
      $('viewSourceRequest').title='查看原请求：'+(request.sourceRequestId||'');
    }
    if(changed('id'))setDetailText($('detailId'),request.id);
    if(changed('baseUrl'))setDetailText($('detailUrl'),request.baseUrl);
    if(changed('model'))setDetailText($('detailRequestedModel'),request.model);
    if(changed('actualModel'))setDetailText($('detailActualModel'),request.actualModel);
    if(changed('tokens'))setDetailText($('detailTokens'),number(request.tokens));
    if(changed('elapsed','status'))setDetailText($('detailElapsed'),elapsedSeconds(request,!detailView.archive).toFixed(1)+' s');
    if(changed('status')){
      const badge=$('detailStatus');if(badge.dataset.status!==request.status){badge.innerHTML=statusMarkup(request);badge.dataset.status=request.status;}
    }
    if(changed('status','replayable','replayReason'))renderRequestActions();
    const messages=request.messages||[],signature=messages;
    if(changed('messages')&&detailView.contextSignature!==signature){
      const position=$('contextPanel').scrollTop;
      const expanded=new Set([...$('contextMessages').querySelectorAll('[aria-expanded=true]')].map(button=>Number(button.dataset.messageToggle)));
      $('contextMessages').innerHTML=messages.map((message,index)=>messageMarkup(message,index,detailView.contextSignature===null?index===messages.length-1&&message.content.length<=16000:expanded.has(index))).join('');
      detailView.contextSignature=signature;
      applyMessageCategories();
      $('contextPanel').scrollTop=position;
    }
    if(changed('retries'))setDetailText($('detailRetryCount'),String(request.retries));
    if(detailView.tab==='context'&&changed('response','status')){
      setReply($('detailReply'),request.response||(request.status==='running'?'等待上游返回内容…':request.status==='failed'?'请求失败，上游未返回回复。':'未收到回复内容。'));
      $('detailReply').classList.toggle('empty',!request.response);
    }else if(detailView.tab==='edit'&&changed('response','status')){
      setReply($('replayReply'),request.response||'（尚无回复）');
      $('replayReply').classList.toggle('empty',!request.response);
    }
    if(changed('status'))setDetailText($('detailReplyState'),request.status==='running'?(detailView.archive?'记录时仍在生成':'实时生成中'):request.status==='completed'?'回复已完成':request.status==='interrupted'?'回复已中断':'请求失败');
    if(detailView.tab==='attempts'&&changed('attempts','retries','status'))renderAttempts(request);
  }
  function selectDetailTab(tab,focus=false){
    if(tab==='edit'&&replayUnavailable()){toast(replayUnavailable());return;}
    detailView.tab=['context','attempts','edit'].includes(tab)?tab:'context';
    const editing=detailView.tab==='edit';
    $('requestDetailDialog').dataset.view=detailView.tab;
    $('detailTitle').textContent=editing?'编辑并重发':'请求详情';
    document.querySelectorAll('[data-detail-tab]').forEach(button=>{
      const active=button.dataset.detailTab===detailView.tab;
      button.setAttribute('aria-selected',String(active));button.tabIndex=active?0:-1;
      if(active&&focus)button.focus();
    });
    $('contextPanel').hidden=detailView.tab!=='context';$('attemptsPanel').hidden=detailView.tab!=='attempts';$('editPanel').hidden=!editing;
    $('copyOptions').hidden=detailView.tab==='attempts';
    $('copyRequestDetail').hidden=false;$('sendReplay').hidden=!editing;
    renderRequestActions();
    $('detailLineage').hidden=editing||!detailView.request?.sourceRequestId;
    if(editing)renderReplay();
    updateCopySelection();
    renderRequestDetail();
  }
  function openRequestDetail(id,opener,archive=null){
    if(archive&&archive.expiresAt<=Date.now()){toast('该历史请求已到期。');refreshHistory();return;}
    const request=archive?structuredClone(archive.snapshot):state.requests.find(item=>item.id===id);if(!request)return;
    detailView.request=request;detailView.opener=opener;detailView.contextSignature=null;detailView.archive=archive;detailView.draft=null;
    $('contextMessages').replaceChildren();$('attemptList').dataset.signature='';
    selectDetailTab('context');$('requestDetailDialog').append($('toast'));if(!$('requestDetailDialog').open)$('requestDetailDialog').showModal();renderRequestDetail();
    $('contextPanel').scrollTop=0;$('attemptsPanel').scrollTop=0;$('closeRequestDetail').focus();
  }
  function closeRequestDetail(){
    $('requestDetailDialog').close();
  }
  function selectedMessageCategories(){return new Set([...document.querySelectorAll('[data-message-category]:checked')].map(input=>input.dataset.messageCategory));}
  function applyMessageCategories(){
    const selected=selectedMessageCategories(),request=detailView.request;
    document.querySelectorAll('#contextMessages .context-message,#replayMessages .replay-message').forEach(item=>{item.hidden=!selected.has(item.dataset.role);});
    $('detailReplyCard').hidden=!selected.has('response');$('replayReplyCard').hidden=!selected.has('response');
    const total=request?.messages?.length||0,visible=(request?.messages||[]).filter(message=>selected.has(message.role)).length;
    $('contextMessageCount').textContent=visible===total?String(total):visible+'/'+total;
    $('contextVisibilityEmpty').hidden=visible>0;
  }
  function updateCopySelection(){
    const count=selectedMessageCategories().size,context=detailView.tab!=='attempts';
    $('copyRequestDetail').disabled=context&&count===0;
    $('copyRequestDetail').querySelector('span').textContent=context?'复制显示内容':'复制重试记录';
    if(detailView.tab==='edit'){
      const summary=detailView.draft?ServiceManagerReplay.summary(detailView.draft):{edited:0,deleted:0};
      $('detailHint').textContent=summary.edited||summary.deleted?'修改 '+summary.edited+' 条 · 删除 '+summary.deleted+' 条':'提交后替换当前请求 · 隐藏消息仍会发送';
      return;
    }
    const source=detailView.archive?'历史快照 · '+formatHistoryTime(detailView.archive.savedAt):'实时请求';
    $('detailHint').textContent=source+(context?' · 显示 '+count+' 类':' · 完整重试记录');
  }
  function copyRequestDetail(){
    const request=detailView.request;if(!request)return;
    const selected=selectedMessageCategories(),context=detailView.tab!=='attempts';
    const messages=detailView.tab==='edit'&&detailView.draft?ServiceManagerReplay.messages(detailView.draft):request.messages||[];
    const sections=messages.filter(message=>selected.has(message.role)).map(message=>'['+message.role+(message.name?' · '+message.name:'')+']\n'+message.content);
    if(selected.has('response'))sections.push('[assistant · 当前回复]\n'+(request.response||'（尚无回复）'));
    const text=context?sections.join('\n\n'):(request.attempts||[]).map((attempt,index)=>(index===0?'首次请求':'重试 '+index)+' · '+attempt.time+' · '+labels[attempt.status]+' · '+elapsedSeconds(attempt,!detailView.archive&&request.status==='running').toFixed(1)+' s\n'+attempt.provider+'\n'+attempt.baseUrl+'\n'+attempt.actualModel+' · '+attempt.keyMasked+'\n'+attempt.reason).reverse().join('\n\n');
    if(!text){toast('所选分类暂无内容。');return;}
    copy(text,context?'当前显示内容已复制':'重试记录已复制');
  }
  function toast(message){$('toastText').textContent=message;if($('requestDetailDialog').open)$('toast').style.bottom=($('requestDetailDialog').querySelector('.detail-footer').offsetHeight+($('copyOptions').hidden?0:$('copyOptions').offsetHeight)+12)+'px';else $('toast').style.removeProperty('bottom');$('toast').classList.add('visible');clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('toast').classList.remove('visible'),2800);}
  async function copy(text,success){try{await Native.call('copy',{text});toast(success);}catch(error){toast('复制未成功：'+error.message);}}
  function renderLogs(){
    const consoleBox=$('logConsole'),oldTop=consoleBox.scrollTop;
    const logs=state.logs.filter(log=>!state.errorsOnly || log.level==='ERROR');
    const wanted=new Set(logs),lines=$('logLines');
    for(const [log,node] of logNodes)if(!wanted.has(log)){node.remove();logNodes.delete(log);}
    lines.querySelector('.log-empty')?.remove();
    const fragment=document.createDocumentFragment();
    for(const log of logs)if(!logNodes.has(log)){
      const template=document.createElement('template');
      template.innerHTML=`<div class="log-line"><span class="log-time">${escape(log.time)}</span><span class="log-level ${escape(log.level)}">${escape(log.level)}</span><span class="log-message ${log.level==='ERROR'?'error':''}">${escape(log.message)}</span></div>`;
      const node=template.content.firstChild;logNodes.set(log,node);fragment.append(node);
    }
    lines.append(fragment);
    logs.forEach((log,index)=>{const node=logNodes.get(log);if(lines.children[index]!==node)lines.insertBefore(node,lines.children[index]||null);});
    if(!logs.length)lines.innerHTML='<div class="log-empty" style="color:#8d95ac;padding:12px 0">暂无日志。</div>';
    $('logCount').textContent=`${logs.length} 条`;
    $('logFollowState').textContent=state.paused?`已暂停滚动${state.unread?' · '+state.unread+' 条新日志':''}`:'正在跟随最新日志';
    $('jumpToLatest').hidden=!state.paused;
    $('pauseLogs').classList.toggle('active',state.paused);$('pauseLogs').setAttribute('aria-pressed',String(state.paused));
    $('pauseLogs').querySelector('span').textContent=state.paused?'恢复滚动':'暂停滚动';
    $('pauseLogs').querySelector('use').setAttribute('href',state.paused?'#i-play':'#i-pause');
    $('errorOnly').classList.toggle('active',state.errorsOnly);$('errorOnly').setAttribute('aria-pressed',String(state.errorsOnly));
    consoleBox.scrollTop=state.paused?oldTop:consoleBox.scrollHeight;
  }
  function requestMatches(request){return !state.query||`${requestTitle(request)} ${request.id} ${request.model} ${request.actualModel} ${request.provider} ${request.baseUrl} ${request.keyName} ${request.keyMasked}`.toLowerCase().includes(state.query);}
  function statusMarkup(request){return `<span class="state ${request.status}">${request.status==='running'?'<span class="pulse-bars" aria-hidden="true"><i></i><i></i><i></i></span>':request.status==='completed'?'<svg class="icon" style="width:11px;height:11px"><use href="#i-check"/></svg>':'<svg class="icon" style="width:11px;height:11px"><use href="#i-info"/></svg>'}${labels[request.status]}</span>`;}
  function requestMarkup(request){return `<li class="request-item" data-id="${escape(request.id)}"><div class="request-top"><div class="request-url-wrap"><span class="request-url">${escape(request.baseUrl)}</span><button class="copy-inline" data-copy-url="${escape(request.baseUrl)}" title="复制 URL" aria-label="复制 URL ${escape(request.baseUrl)}"><svg class="icon"><use href="#i-copy"/></svg></button></div><div class="request-metrics"><span class="token-readout ${request.status==='running'?'running':''}"><span class="token-value">${number(request.tokens)}</span><span class="token-unit">Token</span></span><span class="duration">${elapsedSeconds(request).toFixed(1)} s</span><span class="request-status" data-status="${request.status}">${statusMarkup(request)}</span></div></div><p class="request-message-preview">${escape(requestTitle(request))}</p><div class="request-bottom"><span class="request-origin"${request.sourceRequestId?'':' hidden'}>独立重发</span><div class="model-flow" aria-label="请求模型到实际模型"><span class="requested-model">${escape(request.model)}</span><span class="model-arrow" aria-hidden="true">→</span><span class="actual-model">${escape(request.actualModel)}</span></div><span class="request-route" title="${escape(request.routeName||'未知')}">请求线路：${escape(request.routeName||'未知')}</span><span class="request-provider" title="${escape(request.provider)}">${escape(request.provider)}</span><span class="credential" title="${escape(request.keyName)}"><span class="meta-label">Key</span><span class="key-value">${escape(request.keyMasked)}</span></span><span class="retry-count ${request.retries?'has-retries':''}"><span class="meta-label">重试</span><span class="retry-value">${request.retries}</span><span class="meta-label">次</span></span><button class="copy-inline request-copy-id" data-copy-id="${escape(request.id)}" title="复制请求 ID：${escape(request.id)}" aria-label="复制请求 ${escape(request.id.slice(0,8))} 的 ID"><svg class="icon"><use href="#i-copy"/></svg></button><button class="request-detail-trigger" aria-label="查看请求上下文与重试记录" aria-haspopup="dialog" aria-controls="requestDetailDialog">详情<svg class="icon"><use href="#i-chevron"/></svg></button></div><p class="request-error"${request.error?'':' hidden'}>${escape(request.error||'')}</p></li>`;}
  function updateRequestItem(item,request){
    const preview=item.querySelector('.request-message-preview'),title=requestTitle(request);
    setDetailText(preview,title);if(preview.title!==title)preview.title=title;
    setDetailText(item.querySelector('.request-route'),'请求线路：'+(request.routeName||'未知'));
    item.querySelector('.request-route').title=request.routeName||'未知';
    item.querySelector('.request-origin').hidden=!request.sourceRequestId;
    setDetailText(item.querySelector('.request-url'),request.baseUrl);
    const urlCopy=item.querySelector('[data-copy-url]');urlCopy.dataset.copyUrl=request.baseUrl;urlCopy.setAttribute('aria-label',`复制 URL ${request.baseUrl}`);
    setDetailText(item.querySelector('.requested-model'),request.model);setDetailText(item.querySelector('.actual-model'),request.actualModel);
    setDetailText(item.querySelector('.request-provider'),request.provider);item.querySelector('.request-provider').title=request.provider;
    setDetailText(item.querySelector('.key-value'),request.keyMasked);item.querySelector('.credential').title=request.keyName;
    setDetailText(item.querySelector('.token-value'),number(request.tokens));item.querySelector('.token-readout').classList.toggle('running',request.status==='running');
    setDetailText(item.querySelector('.duration'),`${elapsedSeconds(request).toFixed(1)} s`);
    setDetailText(item.querySelector('.retry-value'),request.retries);item.querySelector('.retry-count').classList.toggle('has-retries',request.retries>0);
    const status=item.querySelector('.request-status');if(status.dataset.status!==request.status){status.innerHTML=statusMarkup(request);status.dataset.status=request.status;}
    const error=item.querySelector('.request-error');error.hidden=!request.error;setDetailText(error,request.error||'');
  }
  function renderRequests(full=true){
    const groups=new Map(),runningGroups=[],endedGroups=[];
    for(const request of state.requests){const key=messageGroupKey(request);if(!groups.has(key))groups.set(key,[]);groups.get(key).push(request);}
    for(const members of groups.values()){
      if(!members.some(requestMatches))continue;
      members.sort((a,b)=>{
        if((a.status==='running')!==(b.status==='running'))return a.status==='running'?-1:1;
        return a.status==='running'?compareRequestStart(a,b):(requestOrder.get(b)||0)-(requestOrder.get(a)||0);
      });
      (members[0].status==='running'?runningGroups:endedGroups).push(members);
    }
    runningGroups.sort((a,b)=>compareRequestStart(a[0],b[0]));
    endedGroups.sort((a,b)=>(requestOrder.get(b[0])||0)-(requestOrder.get(a[0])||0));
    const running=runningGroups.flat(),finished=endedGroups.flat();
    const update=(item,request,created)=>{
      if(!created&&(full||dirtyRequests.has(request.id)))updateRequestItem(item,request);
    };
    renderGroupedRows($('runningRequestRows'),running,requestGroups,request=>request,'request-item',requestMarkup,update);
    renderGroupedRows($('finishedRequestRows'),finished,finishedGroups,request=>request,'request-item',requestMarkup,update);
    $('requestEmpty').hidden=running.length>0;
    $('finishedRequestEmpty').hidden=finished.length>0;
    renderCounts();
    const updated=new Date(state.updatedAt);$('requestFoot').textContent=`更新于 ${updated.toLocaleTimeString('zh-CN',{hour12:false})}.${String(updated.getMilliseconds()).padStart(3,'0')}`;
  }
  function renderCounts(){
    const running=state.requests.filter(request=>request.status==='running').length;
    const activeKeys=new Set(state.requests.filter(request=>request.status==='running').map(messageGroupKey));
    setDetailText($('countAll'),state.requests.filter(request=>!activeKeys.has(messageGroupKey(request))).length);setDetailText($('countRunning'),running);
    setDetailText($('navCount'),running);setDetailText($('activeSummary'),running);
  }
  function renderClocks(){
    if(document.hidden)return;
    const now=performance.now();
    if(state.service==='running')state.uptime=uptimeBase+(performance.now()-uptimeAnchor)/1000;
    const hours=Math.floor(state.uptime/3600),minutes=Math.floor(state.uptime%3600/60),seconds=Math.floor(state.uptime%60);
    const detailOpen=$('requestDetailDialog').open;
    if(!detailOpen)$('uptime').textContent=state.service!=='running'?'—':[hours,minutes,seconds].map(n=>String(n).padStart(2,'0')).join(':');
    if(!detailOpen&&activePage==='requests')for(const item of $('requestRows').querySelectorAll('.request-item')){
      const request=item._request;
      if(request?.status==='running')setDetailText(item.querySelector('.duration'),elapsedSeconds(request,true,now).toFixed(1)+' s');
    }
    if($('requestDetailDialog').open&&detailView.request&&!detailView.archive){
      const request=detailView.request;
      if(request.status==='running')setDetailText($('detailElapsed'),elapsedSeconds(request,true,now).toFixed(1)+' s');
      if(request.status==='running'&&detailView.tab==='attempts')for(const row of $('attemptList').children){
        if(row._attempt?.status==='running')setDetailText(row.querySelector('.attempt-elapsed'),elapsedSeconds(row._attempt,true,now).toFixed(1)+' s');
      }
    }
  }
  function renderService(){
    const running=state.service==='running',stopped=state.service==='stopped',busy=!running&&!stopped;
    $('serviceCard').dataset.service=state.service;
    $('serviceState').classList.toggle('green',running);$('serviceState').classList.toggle('muted-value',!running);
    $('serviceState').innerHTML=`<span class="status-halo" style="${!running?'background:#f3f1f8;border-color:#e5e1ef':''}"><span class="dot" style="${!running?'background:#aaa1bb':''}"></span></span>${serviceLabels[state.service]}`;
    $('apiState').classList.toggle('green',running);$('apiState').classList.toggle('muted-value',!serviceInfo.healthy);
    $('apiState').innerHTML=serviceInfo.healthy?'正常 <span class="mini-badge">HTTP 200</span>':running?'接口不可用':stopped?'未连接':state.service==='external'?'其他进程占用':'检测中…';
    $('apiState').classList.toggle('green',serviceInfo.healthy);
    $('processId').textContent=running?state.pid:'—';
    $('heroDescription').textContent=serviceInfo.error||(running?'服务已就绪，可以接收客户端请求。':stopped?'启动后即可接收客户端请求。':'正在切换服务状态，请稍候。');
    $('serviceEmblem').classList.toggle('inactive',!running);
    $('startService').classList.toggle('primary',stopped);
    $('restartService').classList.toggle('primary',running);
    renderClocks();
    $('startService').disabled=!stopped;$('restartService').disabled=!running;$('stopService').disabled=!running;
    $('startService').querySelector('span').textContent=state.service==='starting'?'启动中…':'启动服务';
    $('restartService').querySelector('span').textContent=state.service==='restarting'?'重启中…':'重启';
    $('stopService').querySelector('span').textContent=state.service==='stopping'?'停止中…':'停止';
    $('startService').title=running?'服务正在运行，已防止重复启动':busy?'正在切换服务状态，请稍候':'启动本地 AI 代理服务';
    $('requestLive').innerHTML=running?'<span class="dot"></span>实时':'<span class="dot" style="background:#b9b3c5"></span>已暂停';
    $('requestFeedState').textContent=running?'实时更新':'已暂停';
    $('copyAddress').firstChild.textContent=serviceInfo.listenAddress;
    document.querySelectorAll('.admin-link,a[href$="/admin"]').forEach(link=>link.href=serviceInfo.address+'/admin');
  }
  async function control(method){try{await Native.call(method);}catch(error){toast(error.message);}}
  function start(){return control('start');}
  function stop(exit=false){return control(exit?'exit':'stop');}
  function restart(){return control('restart');}
  function confirmAction(action){
    if($('confirmDialog').open)return;
    const count=state.requests.filter(request=>request.status==='running').length;
    const names={stop:['停止服务？','确认停止'],restart:['重启服务？','确认重启'],exit:['退出管理器并停止服务？','停止并退出'],close:['关闭管理器？','关闭窗口']};
    state.pending=action;$('confirmTitle').textContent=names[action][0];$('acceptConfirm').textContent=names[action][1];
    $('confirmDescription').textContent=action==='close'?'关闭窗口将停止服务并退出管理器。':`${count?`当前有 ${count} 个请求正在生成，操作会中断这些请求。`:'当前没有进行中的请求。'}${action==='restart'?'重启完成后可以继续接收新请求。':action==='exit'?'后台服务将停止接收新请求。':'启动服务后可以重新接收请求。'}`;
    $('confirmDialog').showModal();$('cancelConfirm').focus();
  }
  function showTray(){control('hide');}
  function navigate(target,options={}){
    const names={overview:'服务状态',requests:'请求监控',logs:'服务日志',historyPage:'历史请求'};
    if(!Object.hasOwn(names,target))target='overview';
    activePage=target;
    document.querySelectorAll('.page').forEach(page=>{page.hidden=page.id!==target;});
    document.querySelectorAll('[data-nav]').forEach(button=>{
      const active=button.dataset.nav===target;
      button.classList.toggle('active',active);
      if(active)button.setAttribute('aria-current','page');else button.removeAttribute('aria-current');
    });
    const route='#'+target;
    if(location.hash!==route)history[options.replace?'replaceState':'pushState'](null,'',route);
    document.title=names[target]+' · AI Proxy';
    $(target).scrollTop=0;
    if(target==='requests'){renderRequests();requestListDirty=false;dirtyRequests.clear();}
    if(target==='logs'){renderLogs();logsDirty=false;}
    if(target==='logs'&&!state.paused)$('logConsole').scrollTop=$('logConsole').scrollHeight;
    if(target==='historyPage'&&historyState.ready)refreshHistory();
    if(options.focus!==false)$(target).querySelector('h1').focus({preventScroll:true});
  }
  window.addEventListener('hashchange',()=>navigate(location.hash.slice(1),{replace:true,focus:false}));
  $('startService').addEventListener('click',start);$('restartService').addEventListener('click',()=>confirmAction('restart'));$('stopService').addEventListener('click',()=>confirmAction('stop'));
  $('cancelConfirm').addEventListener('click',()=>{$('confirmDialog').close();state.pending=null;});
  $('confirmDialog').addEventListener('cancel',()=>{state.pending=null;});
  $('acceptConfirm').addEventListener('click',()=>{const action=state.pending;state.pending=null;$('confirmDialog').close();if(action==='stop')stop();else if(action==='restart')restart();});
  $('requestSearch').addEventListener('input',event=>{state.query=event.target.value.trim().toLowerCase();renderRequests();});
  $('requestRows').addEventListener('click',event=>{
    if(toggleRequestGroup(event,event.target.closest('#finishedRequestRows')?finishedGroups:requestGroups,renderRequests))return;
    const copyButton=event.target.closest('[data-copy-url], [data-copy-id]');
    if(copyButton){if(copyButton.hasAttribute('data-copy-url'))copy(copyButton.dataset.copyUrl,'URL 已复制');else copy(copyButton.dataset.copyId,'请求 ID 已复制');return;}
    if(!event.target.closest('.request-detail-trigger')&&window.getSelection()?.toString())return;
    const item=event.target.closest('.request-item');
    if(item)openRequestDetail(item.dataset.id,item.querySelector('.request-detail-trigger'));
  });
  $('closeRequestDetail').addEventListener('click',closeRequestDetail);
  $('requestDetailDialog').addEventListener('close',()=>{document.body.append($('toast'));const opener=detailView.opener;detailView.request=null;detailView.opener=null;detailView.archive=null;detailView.draft=null;detailFields.clear();detailDirty=false;scheduleRender();renderClocks();if(opener?.isConnected&&opener.getClientRects().length)opener.focus({preventScroll:true});else if(!$('historyPage').hidden)$('historySearch').focus({preventScroll:true});else if(!$('requests').hidden)$('requestSearch').focus({preventScroll:true});});
  document.querySelectorAll('[data-detail-tab]').forEach(button=>{
    button.addEventListener('click',()=>selectDetailTab(button.dataset.detailTab));
    button.addEventListener('keydown',event=>{
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
      event.preventDefault();
      const tabs=['context','attempts',...($('detailEditTab').hidden?[]:['edit'])],index=Math.max(0,tabs.indexOf(detailView.tab));
      selectDetailTab(event.key==='Home'?tabs[0]:event.key==='End'?tabs.at(-1):tabs[(index+(event.key==='ArrowRight'?1:tabs.length-1))%tabs.length],true);
    });
  });
  $('contextMessages').addEventListener('click',event=>{
    const request=detailView.request;if(!request)return;
    const copyButton=event.target.closest('[data-copy-message]');
    if(copyButton){const message=request.messages[Number(copyButton.dataset.copyMessage)];if(message)copy(message.content,'消息已复制');return;}
    const toggle=event.target.closest('[data-message-toggle]');if(!toggle)return;
    const expanded=toggle.getAttribute('aria-expanded')!=='true',content=$(toggle.getAttribute('aria-controls'));
    if(expanded&&!content.textContent)content.textContent=request.messages[Number(toggle.dataset.messageToggle)].content;
    toggle.setAttribute('aria-expanded',String(expanded));content.hidden=!expanded;
  });
  $('copyDetailId').addEventListener('click',()=>{if(detailView.request)copy(detailView.request.id,'请求 ID 已复制');});
  $('copyRequestDetail').addEventListener('click',copyRequestDetail);
  $('editAndReplay').addEventListener('click',()=>selectDetailTab('edit',true));
  $('sendReplay').addEventListener('click',submitReplay);
  $('interruptRequest').addEventListener('click',interruptRequest);
  $('viewSourceRequest').addEventListener('click',viewSourceRequest);
  $('resetReplay').addEventListener('click',()=>{const draft=detailView.draft;if(!draft)return;ServiceManagerReplay.reset(draft);renderReplay();toast('已恢复原始上下文');});
  $('undoReplayDelete').addEventListener('click',()=>{const draft=detailView.draft;if(!draft)return;const id=draft.removed.at(-1)?.item.id;ServiceManagerReplay.undo(draft);renderReplay();$('replayMessages').querySelector('[data-replay-toggle="'+id+'"]')?.focus({preventScroll:true});});
  $('replayMessages').addEventListener('input',event=>{
    const editor=event.target.closest('[data-replay-editor]'),draft=detailView.draft;if(!editor||!draft)return;
    const id=Number(editor.dataset.replayEditor);ServiceManagerReplay.edit(draft,id,editor.value);
    const row=editor.closest('.replay-message'),item=draft.items.find(item=>item.id===id),edited=item.message.content!==item.original;
    row.dataset.edited=String(edited);row.querySelector('.replay-edited').hidden=!edited;
    row.querySelector('.replay-message-preview').textContent=editor.value.slice(0,160).trim().replace(/\s+/g,' ')||'（空消息）';
    row.querySelector('[data-replay-size]').textContent=number(editor.value.length);renderReplaySummary();
  });
  $('replayMessages').addEventListener('click',event=>{
    const draft=detailView.draft;if(!draft)return;
    const remove=event.target.closest('[data-replay-delete]');
    if(remove){ServiceManagerReplay.remove(draft,Number(remove.dataset.replayDelete));renderReplay();$('undoReplayDelete').focus({preventScroll:true});return;}
    const toggle=event.target.closest('[data-replay-toggle]');if(!toggle)return;
    const id=Number(toggle.dataset.replayToggle),expanded=toggle.getAttribute('aria-expanded')!=='true';
    if(expanded)draft.expanded.add(id);else draft.expanded.delete(id);
    const editor=$(toggle.getAttribute('aria-controls'));
    if(expanded&&!editor.firstChild)editor.innerHTML=replayEditorMarkup(draft.items.find(item=>item.id===id),draft);
    toggle.setAttribute('aria-expanded',String(expanded));editor.hidden=!expanded;
  });
  $('copyOptions').addEventListener('change',()=>{applyMessageCategories();if(detailView.tab==='edit')renderReplaySummary();else updateCopySelection();});
  $('selectAllCopyCategories').addEventListener('click',()=>{document.querySelectorAll('[data-message-category]').forEach(input=>{input.checked=true;});applyMessageCategories();if(detailView.tab==='edit')renderReplaySummary();else updateCopySelection();});
  $('historyEnabled').addEventListener('change',event=>saveHistoryConfig({...historyState.config,enabled:event.target.checked},event.target.checked?'已开启历史请求存储':'已关闭存储，已有记录保留至到期'));
  $('historyRetentionForm').addEventListener('submit',event=>{event.preventDefault();saveHistoryConfig({enabled:historyState.config.enabled,value:Number($('historyRetentionValue').value),unit:$('historyRetentionUnit').value},'保留时间已更新');});
  $('historyRetentionUnit').addEventListener('change',()=>{$('historyRetentionValue').max=$('historyRetentionUnit').value==='hours'?8760:365;});
  $('historySearch').addEventListener('input',event=>{historyState.query=event.target.value.trim().toLowerCase();renderHistory();});
  $('clearHistory').addEventListener('click',event=>confirmHistoryDelete(event.currentTarget,true));
  $('historyRows').addEventListener('click',event=>{
    if(historyState.busy)return;
    const remove=event.target.closest('.history-delete');if(remove){confirmHistoryDelete(remove);return;}
    if(toggleRequestGroup(event,historyGroups,renderHistory))return;
    const button=event.target.closest('.history-open');if(!button)return;
    const record=historyState.records.find(item=>item.id===button.closest('.history-item').dataset.id);
    if(record)openHistoryDetail(record,button);
  });
  $('cancelHistoryDelete').addEventListener('click',()=>{if(!historyState.busy)$('historyDeleteDialog').close();});
  $('acceptHistoryDelete').addEventListener('click',deleteHistoryRecords);
  $('historyDeleteDialog').addEventListener('cancel',event=>{if(historyState.busy)event.preventDefault();});
  $('historyDeleteDialog').addEventListener('close',()=>{const opener=historyDelete.opener;historyDelete.ids=[];historyDelete.all=false;historyDelete.opener=null;if(opener?.isConnected&&!opener.disabled)opener.focus({preventScroll:true});else $('historySearch').focus({preventScroll:true});});
  document.addEventListener('contextmenu',event=>event.preventDefault());
  document.addEventListener('visibilitychange',()=>{if(document.visibilityState==='visible'){scheduleRender();renderClocks();if(historyState.ready&&activePage==='historyPage')refreshHistory();}});
  $('pauseLogs').addEventListener('click',()=>{state.paused=!state.paused;state.unread=0;renderLogs();});$('jumpToLatest').addEventListener('click',()=>{state.paused=false;state.unread=0;renderLogs();});
  $('errorOnly').addEventListener('click',()=>{state.errorsOnly=!state.errorsOnly;state.unread=0;renderLogs();});
  $('copyLogs').addEventListener('click',()=>{const logs=state.logs.filter(log=>!state.errorsOnly||log.level==='ERROR');copy(logs.map(log=>`${log.time} [${log.level}] ${log.message}`).join('\n'),`已复制 ${logs.length} 条${state.errorsOnly?'错误':''}日志`);});
  $('copyAddress').addEventListener('click',()=>copy(serviceInfo.address,'接口地址已复制'));
  $('previewTray').addEventListener('click',showTray);
  document.querySelectorAll('[data-nav]').forEach(button=>button.addEventListener('click',()=>navigate(button.dataset.nav)));
  let pendingDetailId=null,historyRefreshTimer=null;
  function applyService(info){
    const previous=state.service;
    serviceInfo=info;state.service=info.service;state.uptime=info.uptime;state.pid=info.pid;
    uptimeBase=state.uptime;uptimeAnchor=performance.now();serviceDirty=true;scheduleRender();
    if(previous!==state.service&&$('requestDetailDialog').open)renderRequestActions();
  }
  function applyRecord(record){
    let request=state.requests.find(item=>item.id===record.id);
    const {responseAppend,...fields}=record;
    if(request)Object.assign(request,fields);else{request=fields;state.requests.unshift(request);requestListDirty=true;}
    if(responseAppend)request.response=(request.response||'')+responseAppend;
    markRequestUpdate(request);
    state.updatedAt=Date.now();dirtyRequests.add(request.id);countsDirty=true;
    if(detailView.request===request){detailDirty=true;for(const key of Object.keys(record))detailFields.add(key==='responseAppend'?'response':key);}
    scheduleRender();
    if(pendingDetailId===record.id){pendingDetailId=null;openRequestDetail(record.id,null);}
  }
  Native.on(event=>{
    if(event.type==='service')applyService(event.data);
    else if(event.type==='request'||event.type==='request-update')applyRecord(event.data);
    else if(event.type==='evict'){
      state.requests=state.requests.filter(item=>!event.data.includes(item.id));
      for(const id of event.data)replayDrafts.delete(id);
      requestListDirty=true;countsDirty=true;scheduleRender();
    }else if(event.type==='log'){
      state.logs.push(event.data);if(state.logs.length>2000)state.logs.shift();
      if(state.paused&&(!state.errorsOnly||event.data.level==='ERROR'))state.unread++;
      logsDirty=true;scheduleRender();
    }else if(event.type==='history-changed'&&!historyRefreshTimer){
      if(activePage==='historyPage')historyRefreshTimer=setTimeout(()=>{historyRefreshTimer=null;refreshHistory();},500);
    }
  });
  document.querySelectorAll('a[href$="/admin"]').forEach(link=>link.addEventListener('click',event=>{event.preventDefault();control('openAdmin');}));
  $('previewTray').textContent='收进托盘';
  $('traySetting').addEventListener('change',()=>Native.call('traySetting',{enabled:$('traySetting').checked}).catch(error=>toast(error.message)));
  renderService();renderRequests();renderLogs();renderHistory();
  navigate(location.hash.slice(1)||'overview',{replace:true,focus:false});
  Native.call('snapshot').then(snapshot=>{
    applyService(snapshot.service);state.requests=snapshot.requests;state.logs=snapshot.logs;
    state.requests.slice().reverse().forEach(markRequestUpdate);
    $('traySetting').checked=snapshot.trayEnabled;requestListDirty=true;countsDirty=true;logsDirty=true;scheduleRender();
  }).catch(error=>toast(error.message));
  queueHistoryWork(async()=>{try{applyHistoryResult(await ServiceManagerHistory.load(),true);}catch(error){historyFailure(error);}});
  setInterval(renderClocks,1000);
})();
