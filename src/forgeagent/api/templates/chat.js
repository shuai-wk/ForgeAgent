let answerFeed,chatEpoch=0;
function renewSession(){
  return refreshing??=api(auth+'refresh','POST',undefined,null,false).finally(()=>refreshing=null);
}
function resetChat(){
  chatEpoch++;
  answerFeed?.close();
  el('chat').hidden=true;
  el('dialogue').replaceChildren();
  el('prompt').value='';
}
async function chatPanel(project,job,version,current,show){
  const path=projects+'/'+project.id+'/conversations', select=el('threads');
  const log=el('dialogue'),form=el('ask'),input=el('prompt');
  const store='conversation:'+job.id;
  const mine=(await all(path)).filter(t=>t.build_id===job.id).sort((a,b)=>b.created_at.localeCompare(a.created_at));
  if(!current())return;
  select.replaceChildren(new Option('新会话',''),...mine.map(t=>new Option(t.title+' · '+t.id.slice(0,6),t.id)));
  if(mine.some(t=>t.id===sessionStorage[store]))select.value=sessionStorage[store];
  el('binding').textContent=job.catalog+' @ '+job.revision.slice(0,10)+' · 第 '+job.generation+' 代 · 仅本人可见';
  el('chat').hidden=false;
  form.hidden=el('newChat').hidden=project.status!=='active';
  const pending=m=>['GENERATING','QUEUED'].includes(m.status);
  const busy=flag=>form.querySelector('button').disabled=flag;
  function line(parent,tag,text){
    const node=document.createElement(tag);node.textContent=text;parent.append(node);return node;
  }
  async function load(){
    const epoch=++chatEpoch,cid=select.value;
    sessionStorage[store]=cid;
    answerFeed?.close();log.replaceChildren();busy(true);
    const active=()=>current()&&epoch===chatEpoch;
    const rows=cid?await all('/v1/conversations/'+cid+'/messages'):[];
    if(!active())return;
    busy(rows.some(pending));
    for(const m of rows){
      const card=line(log,'article','');
      if(m.role==='user'){line(card,'strong','你 · '+m.content);continue}
      const root='/v1/messages/'+m.id,cursor='seq:'+m.id;
      const state=line(card,'p',m.status+' · '+(m.context.retrieval==='lexical_only'?'向量不可用，已降级':m.context.retrieval?'混合检索':'等待生成')+(m.error?' · '+m.error:''));
      const refs=line(card,'div','');
      function cite(items){
        refs.replaceChildren(...items.map(x=>button(x.path+':'+x.start+'–'+x.end+' · '+x.symbol,()=>show({...x,first_line:x.start,last_line:x.end}))));
      }
      cite(m.citations);
      const text=line(card,'pre',m.content);
      sessionStorage[cursor]=m.seq;
      if(m.status==='INCOMPLETE'&&!form.hidden){
        const key=crypto.randomUUID();
        card.append(button('重新回答',async()=>{await api(root+'/retry','POST',undefined,key);if(active())await load()}));
      }
      if(m.status==='COMPLETE'&&project.permissions.repair&&m.citations.some(x=>x.symbol==='cancel')){
        const key=crypto.randomUUID();
        card.append(button('查看修复草稿',async()=>{
          const d=await api(root+'/draft');
          if(!active()||!confirm([d.params.instruction,d.params.revision,d.params.test_profile,'仅运行已登记库存练习，离线回放，费用 0 美元。确认提交？'].join('\n')))return;
          const task=await api(projects+'/'+project.id+'/tasks','POST',{...d.params,source_message_id:d.source_message_id,require_approval:el('approval').checked},key);
          if(active()){await listJobs(version);await showJob(task.task_id,version)}
        }));
      }
      if(!pending(m))continue;
      card.append(button('停止生成',async()=>{await api(root+'/cancel','POST');if(active())await load()}));
      const stream=answerFeed=new EventSource(root+'/events?after='+m.seq);
      async function resume(renew){
        if(!active())return;
        stream.close();
        try{
          if(renew)await renewSession();
          if(active())await load();
        }catch(e){if(active()){log.replaceChildren();el('note').textContent=e.message}}
      }
      stream.addEventListener('reauth',()=>resume(true));
      stream.addEventListener('answer',e=>{
        if(!active())return;
        const data=JSON.parse(e.data);
        if(data.seq<=m.seq)return;
        if(data.seq!==m.seq+1)return resume(false);
        if(data.kind==='citations')cite(data.payload.items);
        if(data.kind==='delta')text.textContent+=data.payload.text;
        if(data.kind==='progress')state.textContent='正在检索…';
        sessionStorage[cursor]=m.seq=data.seq;
        if(data.kind==='end')resume(false);
      });
      stream.onerror=()=>{stream.close();setTimeout(()=>resume(false),2500)};
    }
  }
  select.onchange=act(()=>{input.value='';return load()});
  el('newChat').onclick=act(()=>{select.value='';input.value='';input.focus();return load()});
  let last='',key;
  form.onsubmit=act(async()=>{
    const epoch=chatEpoch,question=input.value.trim();
    if(!question)return;
    busy(true);
    try{
      if(!select.value){
        const t=await api(path,'POST',{version_id:job.version_id,generation:job.generation});
        if(!current()||epoch!==chatEpoch)return;
        select.add(new Option(t.title+' · '+t.id.slice(0,6),t.id,true,true));
      }
      const signature=JSON.stringify([select.value,question]);
      if(last!==signature){key=crypto.randomUUID();last=signature}
      await api('/v1/conversations/'+select.value+'/messages','POST',{question},key);
      last='';
      if(current()&&epoch===chatEpoch){input.value='';await load()}
    }finally{if(current()&&epoch===chatEpoch)busy(false)}
  });
  await load();
}
