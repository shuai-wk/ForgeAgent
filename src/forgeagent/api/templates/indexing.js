let indexTimer, indexView=0;
async function indexes(project,version,wanted){
  resetChat();
  const view=++indexView;
  const current=()=>version===generation&&view===indexView;
  clearTimeout(indexTimer);
  const base=projects+'/'+project.id;
  const history=el('history'),state=el('indexState'),catalog=el('catalog');
  const refresh=()=>indexes(project,version,history.value);
  const [repos,samples]=await Promise.all([all(base+'/repositories'),api('/v1/catalog')]);
  const groups=await Promise.all(repos.map(r=>all('/v1/repositories/'+r.id+'/versions')));
  if(!current())return;
  const builds=groups.flat().sort((a,b)=>b.created_at.localeCompare(a.created_at));
  const active=b=>b.current_version===b.version_id&&b.active===b.generation;
  const allowed=project.permissions.import;
  el('indexPanel').hidden=false;
  el('importRow').hidden=!allowed;
  el('browse').hidden=el('indexActions').hidden=true;
  el('refreshIndex').onclick=act(refresh);
  if(!catalog.length) samples.items.forEach((item,i)=>catalog.add(new Option(item.catalog_id+' · '+item.revision.slice(0,10),i)));
  const keys=new Map();
  const submit=async (path,body,btn)=>{
    const signature=JSON.stringify([path,body]);
    if(!keys.has(signature))keys.set(signature,crypto.randomUUID());
    btn.disabled=true;
    try{
      const job=await api(path,'POST',body,keys.get(signature));
      keys.delete(signature);
      if(current())await indexes(project,version,job.task_id);
    }finally{btn.disabled=false}
  };
  el('import').onclick=act(async()=>{
    const {catalog_id,revision}=samples.items[Number(catalog.value)];
    await submit(base+'/repositories',{catalog_id,revision},el('import'));
  });
  const selected=builds.find(b=>b.id===wanted)||builds.find(active)||builds[0];
  history.replaceChildren();
  history.disabled=!selected;
  if(!selected){
    history.add(new Option('暂无索引',''));
    state.textContent=allowed?'选择已审核的提交后导入。':'项目中暂无可用版本。';
    return;
  }
  const labels={READY:'已发布',BUILDING:'构建中',FAILED:'构建失败',SUPERSEDED:'已被替代'};
  for(const b of builds)history.add(new Option(b.catalog+' · '+b.revision.slice(0,8)+' · 第 '+b.generation+' 代 · '+(active(b)?'当前':labels[b.state]),b.id,false,b===selected));
  history.onchange=act(refresh);
  const job=selected;
  state.textContent=labels[job.state]+' · '+job.count+' 个代码块 · 复用 '+job.reused+' 个向量'+(job.error?' · '+job.error:'');
  el('indexActions').hidden=!allowed||job.state==='BUILDING';
  el('rebuild').onclick=act(()=>submit('/v1/repositories/'+job.repo_id+'/reindex',{revision:job.revision},el('rebuild')));
  el('rollback').hidden=active(job)||job.state!=='READY';
  el('rollback').onclick=act(async()=>{
    if(!confirm('切换到选中的版本与代次？'))return;
    await api('/v1/versions/'+job.version_id+'/activate/'+job.generation,'POST');
    if(current())await refresh();
  });
  if(job.state==='BUILDING'){
    indexTimer=setTimeout(()=>{if(current())refresh().catch(e=>state.textContent=e.message)},1800);
  }
  if(job.state!=='READY')return;
  const root='/v1/versions/'+job.version_id+'/files';
  const suffix='?generation='+job.generation;
  const tree=await api(root+suffix+'&limit=100');
  if(!current())return;
  const code=el('code'),hits=el('hits');
  code.textContent='';hits.replaceChildren();
  el('browse').hidden=false;
  async function show(item){
    const path=root+'/'+(item.file_id||item.id)+suffix+(item.first_line?'&start='+item.first_line+'&end='+item.last_line:'');
    const data=await api(path);
    if(!current())return;
    code.textContent=data.path+' @ '+data.revision.slice(0,8)+' · 第 '+data.generation+' 代\n\n'+data.text.trimEnd().split('\n').map((line,i)=>String(i+data.start).padStart(4)+'  '+line).join('\n');
    code.focus();
  }
  el('tree').replaceChildren(...tree.items.sort((a,b)=>a.path.localeCompare(b.path)).map(f=>button(f.path,()=>show(f))));
  await chatPanel(project,job,version,current,show);
  if(!current())return;
  el('search').onsubmit=act(async()=>{
    const data=await api(base+'/search','POST',{version_id:job.version_id,generation:job.generation,question:el('question').value});
    if(!current())return;
    hits.replaceChildren();code.textContent='';
    const hint=document.createElement('p');
    hint.textContent=(data.mode==='hybrid'?'混合检索':'向量不可用，已降级')+(data.rerank?.mode==='local-v1'?' · 本地精排':data.rerank?.mode==='disabled'?'':' · 精排降级')+' · '+data.elapsed_ms+' ms · '+(data.items.length?data.items.length+' 条结果':'证据不足');
    hits.append(hint);
    for(const r of data.items){
      const meta=document.createElement('p');
      meta.textContent='RRF '+r.score.toFixed(5)+' · '+Object.entries(r.ranks).map(([k,v])=>k+' #'+v).join(' · ');
      hits.append(button(r.path+':'+r.first_line+'–'+r.last_line+'  '+(r.symbol||r.kind),()=>show(r)),meta);
    }
  });
}
