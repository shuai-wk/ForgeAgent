function inspectJob(job,path){
  const root=document.createElement('div');
  el('inspect').replaceChildren(root);
  function add(parent,tag,text,cls=''){
    const node=document.createElement(tag);
    node.textContent=text;node.className=cls;parent.append(node);return node;
  }
  const stages={queued:'进入队列',created:'创建任务',claimed:'开始执行',reproduced:'已复现问题',planned:'生成修复计划',approval_required:'等待审批',approved:'批准计划',rollback:'回退候选',candidate:'候选测试完成',verified:'验证通过',finished:'任务结束',retry:'重新排队',lease_lost:'执行中断',fallback:'回退检查点',expired:'任务超时',cancel:'申请取消',cleaned:'清理完成'};
  add(root,'h3','执行时间线');
  const list=add(root,'ol','','trail');
  let last=0;
  function append(event){
    if(event.seq<=last)return;
    last=event.seq;
    const row=add(list,'li','');
    add(row,'small',new Date(event.created_at).toLocaleTimeString('zh-CN',{hour12:false}));
    add(row,'span',(stages[event.phase]||event.phase)+' · '+event.state);
    if(event.attempt)add(row,'small','　尝试 '+event.attempt);
  }
  job.timeline.forEach(append);
  if(job.trace_id)add(root,'small','追踪 ID · '+job.trace_id);
  add(root,'h3','模型用量 · 美元');
  if(!job.costs.length)add(root,'div','暂无模型调用','bill');
  for(const c of job.costs){
    const bill=add(root,'div','','bill');
    add(bill,'div',(c.mode==='replay'?'离线回放':'外部模型')+' · '+c.calls+' 次 · 已确认 '+c.tokens+' Token');
    add(bill,'div','已结算 $'+c.settled+'　预留 $'+c.held);
    add(bill,'small','待结算 '+c.pending+' 次　用量未知 '+c.unknown+' 次');
  }
  if(job.expired){add(root,'p','产物已过期。可重新修复以生成新报告。');return append}
  if(job.error)add(root,'p',failureAdvice[job.error]||'请核对工具记录与测试配置后再重新修复。','bad');
  if(job.report?.tests){
    add(root,'h3','测试对比');
    const labels={baseline:'原始版本',candidate:'候选版本',verify:'干净环境复测',acceptance:'独立验收'};
    for(const test of job.report.tests)add(root,'div',(labels[test.stage]||test.stage)+' · '+test.result+' · 收集 '+test.collected+' 项',test.result==='PASSED'?'good':'');
  }
  const panel=add(root,'div','');
  if(job.workflow.best!==undefined||!job.can_cancel){
    api(path+'/patches').then(data=>{
      if(!root.isConnected||!data.items.length)return;
      add(panel,'h3','候选版本 · V0 为原始版本');
      const tree=add(panel,'div',''),label=add(panel,'p',''),diff=add(panel,'pre','');
      let request=0;
      async function view(v){
        const ticket=++request;
        const item=await api(path+'/patches/'+v.number);
        if(!root.isConnected||ticket!==request)return;
        label.textContent='V'+item.number+' 相对原始版本 · '+item.files+' 个文件 · '+item.lines+' 行改动'+(item.failed.length?' · 失败项 '+item.failed.join('、'):' · 候选测试通过');
        diff.replaceChildren();
        for(const line of item.patch.split('\n'))add(diff,'code',line||' ',line.startsWith('+')?'plus':line.startsWith('-')?'minus':'');
      }
      for(const v of data.items){
        const chosen=v.number===data.best;
        const text='V'+v.parent+' → V'+v.number+' · '+(chosen?'当前最优':v.failed.length?'已回退':'历史版本')+' · 失败 '+v.failed.length+' 项';
        const node=button(text,()=>view(v));node.className=chosen?'':'soft';tree.append(node);
      }
      add(tree,'small','按失败项、改动文件数和行数择优，新增回归的版本不入选。');
      return view(data.items.find(v=>v.number===data.best)||data.items.at(-1));
    }).catch(()=>{if(root.isConnected)add(panel,'p','无法读取候选，请刷新并核对权限。','bad')});
  }
  return append;
}
