(() => {
  const root=document.getElementById('studio-updates');
  if(!root)return;
  const bridge=window.chrome?.webview;
  const label=document.createElement('span');
  label.setAttribute('role','status');
  label.textContent='工作台版本';
  root.append(label);
  function show(text){
    label.textContent=text;
    label.title=text;
  }
  if(!bridge){
    const link=document.createElement('a');
    link.href='https://github.com/LeoSasion/DLSS5-Studio-Windows/releases';
    link.target='_blank'; link.rel='noopener'; link.textContent='查看更新 ↗';
    link.title='请在桌面版偏好设置中安装更新';
    root.append(link);
    fetch('/version.json',{cache:'no-store'}).then(r=>r.json()).then(v=>show(v.version)).catch(()=>{});
    return;
  }
  function button(text,action){
    const item=document.createElement('button');
    item.type='button'; item.className='glass-button'; item.textContent=text;
    item.onclick=action;
    root.append(item);
    return item;
  }
  let offered='', current='工作台版本';
  const download=button('发布页',()=>bridge.postMessage('update-downloads'));
  const back=button('回退',()=>request('rollback'));
  const check=button('检查更新',()=>request(offered?'install':'check'));
  back.hidden=download.hidden=true;
  function request(action){
    if(['install','rollback'].includes(action) && (state.busy||state.uploading||state.restoring)){
      show('请等待当前操作完成');return;
    }
    back.disabled=check.disabled=true;
    show(({check:'正在检查…',install:'正在准备更新…',rollback:'正在准备回退…'})[action]||current);
    bridge.postMessage('update-'+action);
  }
  bridge.addEventListener('message',event=>{
    const {type,action,result}=event.data||{};
    if(type!=='studio-update')return;
    check.disabled=back.disabled=false;
    if(result.error){
      offered=''; check.textContent='重新检查'; download.hidden=false;
      show('更新未完成');
      if(action!=='status')window.alert(result.error.includes('发布页')?result.error:result.error+'\n可在发布页下载完整包。');
      return;
    }
    if(action==='status'){
      current=result.current;back.hidden=!result.rollback;show(current);
    }else if(action==='cancel'){
      show(offered||current);
    }else if(action==='check'){
      offered=result.available&&!result.manual?result.version:'';
      download.hidden=!result.manual;
      check.textContent=offered?'安装更新':'检查更新';
      show(result.available?(result.manual?'请下载完整包':result.version):current+' · 已是最新');
    }
  });
  request('status');
})();
