/* Draft edits stay local to the modal. Store complete layer parameters, never recipe IDs. */
(() => {
  const styles=['默认','自然','电影'];
  const ranges=[
    ['intensity','增强强度',2,1],['local_structure','局部结构',2,1],
    ['local_tone','局部色调',2,1],['global_tone','全局色调',2,1],
    ['skin','皮肤细节',2,1],['detail','效果融合',2,1],
    ['color','色彩融合',1,1],['protect_skin','肤色保护',1,0],
    ['protect_highlights','高光保护',1,0],['stability','时序稳定',1,0]
  ];
  const maxLayers=5;
  // These are starting values, not a linear equivalence to a single 100% pass.
  const tapers={2:[.7,.3],3:[.5,.3,.2],4:[.4,.3,.2,.1],5:[.35,.25,.2,.15,.05]};
  const model=layer=>'ABC'[layer.preset-1];
  const percent=n=>Math.round(n*100)+'%';
  const summary=layers=>layers.length+' 层 · '+layers.map(model).join(' → ');
  function normalize(rows){
    if(!Array.isArray(rows)||rows.length>maxLayers||rows.some(v=>!v||typeof v!=='object'))return [];
    return rows.map(v=>{
      const row={
        preset:[1,2,3].includes(v.preset)?v.preset:2,
        style:[0,1,2].includes(v.style)?v.style:1,
        render_scale:[.5,.75,1].includes(v.render_scale)?v.render_scale:1,
        edge_aware:v.edge_aware===true
      };
      for(const [key,,max,initial] of ranges){
        row[key]=Number.isFinite(v[key])?Math.max(0,Math.min(max,v[key])):initial;
      }
      return row;
    });
  }
  function first(rows){
    const {preset,style,...parameters}=rows[0];
    return {...parameters,style:styles[style]};
  }
  function equal(a=[],b=[],video=false){
    return a.length===b.length&&a.every((row,i)=>Object.keys(row).every(key=>{
      if(key==='stability'&&!video||key==='edge_aware'&&row.render_scale===1)return true;
      return row[key]===b[i]?.[key];
    }));
  }
  function fromControls(values,base={}){
    return normalize([{...base,...values,preset:base.preset,style:styles.indexOf(values.style)}])[0];
  }
  function tip(row,key,mask=false){
    if(key==='skin')return mask?'皮肤细节交给模型处理。要减少脸部改动，可调高肤色保护。'
      :'自动遮罩已关闭。部分运行库此时不响应皮肤细节，想保留原貌可调肤色保护。';
    if(key==='detail'||row.detail===0)return row.detail===0?'融合为 0%，输出与进入此层的画面相同。移除此层可省一次推理。'
      :'效果融合决定本层传给下一层的改动量。叠加过重时，先把末层降到 20% 至 35%。';
    if(key==='intensity')return '增强强度传给模型，部分运行库在 100% 以上变化很小。要减弱成图，优先调效果融合。';
    if(key==='protect_skin')return '肤色保护按颜色减弱本层效果，也可能保护木色、橙色衣物。不能精确识别人脸。';
    if(key==='protect_highlights')return '强光、白云或积雪发灰时，可提高每层的高光保护。末层不能恢复前面已丢失的层次。';
    if(key==='color')return '降低色彩融合可保留进入此层的颜色，亮度仍会变化。平涂角色可先试 10% 至 20%。';
    if(key==='local_tone')return '局部色调影响明暗对比。眉眼发黑、屋檐发白时，先试 0% 至 30%。';
    if(key==='global_tone')return '全局色调由运行库处理。部分环境下它不会改变输出，可先试局部色调和色彩融合。';
    if(key==='local_structure')return '调结构时放大检查眉眼、线稿和瓦片。出现假纹理时，优先减弱末层。';
    if(key==='render_scale'||key==='edge_aware')return '推理比例只影响本层模型输入。需要保留细线时可在末层使用 100%。';
    return '模型是向运行库提交的偏好。部分环境下 B 与 C 输出相同。';
  }
  if(typeof module!=='undefined'&&module.exports){
    module.exports={normalize,first,equal,summary,fromControls,tip,tapers};
    return;
  }
  const dialog=$('#layers-dialog'),open=$('#open-layers'),library=$('#layer-recipes');
  const editor=$('#layer-editor'),list=$('#layer-list'),nameInput=$('#layer-name');
  const statusText=$('#layers-status'),test=$('#layers-test'),cost=$('#layers-cost');
  const inspect=$('#inspect-result'),comparison=$('#layer-comparison');
  const taper=$('#layer-taper'),mask=$('#layer-mask');
  let draft=[],index=0,inspectRequest=null,undoBlend=null;
  function read(values){
    const rows=normalize(state.layers);
    // The image view hides the video controls, but the recipe must survive mode switches.
    rows[0]=fromControls({...values,stability:Number(form.elements.stability.value)},rows[0]);
    return rows;
  }
  function refresh(values){
    const rows=values.layers||[],active=rows.length>0;
    const output=currentOutput();
    inspect.hidden=state.mode!=='image'||!output?.preview||state.busy||state.restoring||state.uploading;
    if(!inspect.hidden){
      const label=output.layer_previews?.length?'逐层对比':'配方对比';
      if(inspect.textContent!==label)inspect.textContent=label;
      inspect.title='对比已生成的图片与同一素材的其他结果';
    }
    const vis=form.elements.motion_vis;
    vis.disabled=active||state.busy||state.restoring||state.uploading||state.mode!=='video';
    if(active)vis.checked=false;
    const label=active?summary(rows):'多层配方';
    const tooltip=active?['编辑多层配方',...rows.map((row,i)=>layerTitle(row,i)+' · '+layerDetail(row))].join('\n')
      :'选用社区配方，或自行调整 1 至 5 层';
    if(open.title!==tooltip)open.title=tooltip;
    if(open.dataset.summary===label)return;
    open.dataset.summary=label;
    open.classList.toggle('active',active);
    open.textContent=active?rows.length+' 层':'多层配方';
    if(active)open.append(element('span',' · '+rows.map(model).join('')));
    open.setAttribute('aria-label',active?'编辑多层配方，'+label:open.title);
    $('#look-label').textContent=active?'首层风格':'画面风格';
    $('label[for=intensity]').textContent=active?'首层强度':'增强强度';
    $('#intensity-number').setAttribute('aria-label',active?'首层强度百分比':'增强强度百分比');
    $('#scene-apply').textContent=active?'应用为普通单层':'应用配方';
    vis.closest('label').title=active?'使用配方时无法显示光流，请先回到普通单层。':'';
    // Advanced settings contain both per-layer sliders and global switches.
    for(const [key,title] of [...ranges,['edge_aware','低分辨率边缘重建 · SDR'],['render_scale','推理精度']]){
      if(key==='intensity')continue;
      const input=form.elements[key],row=input.closest('.advanced-range')||input.closest('label');
      const caption=row.querySelector('label,span')||row;
      const text=[...caption.childNodes].find(node=>node.nodeType===3&&node.textContent.trim());
      if(text)text.textContent=(active?'首层 · ':'')+title;
    }
  }
  window.StudioLayers={normalize,first,equal,summary,read,refresh,completed};

  function element(tag,text,className){
    const el=document.createElement(tag);
    if(text)el.textContent=text;
    if(className)el.className=className;
    return el;
  }
  function action(label,handler){
    const button=element('button',label,'glass-button');
    button.type='button';
    button.onclick=handler;
    return button;
  }
  function apply(rows,name='',fromEditor=false){
    if(state.busy||state.restoring||state.uploading)return;
    const values=first(rows);
    if(fromEditor&&state.mode==='image')values.auto_mask=mask.checked;
    if(name){
      const error=savePreset(name,{...settings(),...values,motion_vis:false,layers:rows});
      if(error){statusText.textContent=error;nameInput.focus();return}
      $('#preset-status').textContent='设置已保存在此工作台。';
    }
    state.layers=normalize(rows);
    form.elements.motion_vis.checked=false;
    applyLook(values);
    dialog.close();
    showNotice('已应用 '+summary(rows)+(name?'，并保存到「我的设置」。':'，输出尺寸与格式保持不变。'));
    return true;
  }
  function showEditor(edit){
    for(const b of [$('#layers-library'),$('#layers-custom')]){
      const selected=edit===(b.id==='layers-custom');
      b.classList.toggle('active',selected);
      b.setAttribute('aria-pressed',String(selected));
    }
    library.hidden=edit;
    editor.hidden=$('#layer-save').hidden=!edit;
    cost.hidden=true;
    $('#layer-note').textContent=state.mode==='image'&&!edit
      ?'点「微调」可处理图片并对比每一层。套用只改各层参数，保留当前遮罩和输出尺寸。'
      :'每层接着处理上一层的结果。层数越多，处理时间通常越长。';
    statusText.textContent='';
    $('.layers-body').scrollTop=0;
    if(edit)selectLayer(index);
    else StudioFinish.estimateDraft(null);
  }
  function addRecipe(recipe){
    const rows=normalize(recipe.layers);
    if(!rows.length)return;
    const item=element('article'),info=element('div');
    item.dataset.recipe=recipe.id;
    const heading=element('h3',recipe.name);
    heading.append(element('span',summary(rows)));
    info.append(heading);
    if(recipe.description)info.append(element('p',recipe.description));
    if(recipe.source){
      const source=element('a',recipe.source+' ↗');
      if(/^https:\/\//.test(recipe.url)){
        source.href=recipe.url;source.target='_blank';source.rel='noopener noreferrer';
      }
      info.append(source);
    }
    const buttons=element('div',null,'layer-actions');
    buttons.append(action('微调',()=>{
      draft=normalize(rows);index=0;
      mask.checked=form.elements.auto_mask.checked;
      nameInput.value='';nameInput.oninput();showEditor(true);
    }),
      action('套用',()=>apply(rows)));
    item.append(info,buttons);
    library.append(item);
  }
  function populateLibrary(){
    library.replaceChildren();
    const personal=userPresets.filter(p=>p.settings.layers?.length);
    if(personal.length){
      library.append(element('h4','我的设置 · 仅套用各层参数'));
      for(const p of personal)addRecipe({...p,layers:p.settings.layers});
    }
    if(state.mode==='image'&&options.image_recipes?.length){
      library.append(element('h4','图片实测 · 角色与景观'));
      for(const recipe of options.image_recipes)addRecipe(recipe);
    }
    library.append(element('h4','社区配方与实验组合'));
    for(const recipe of options.layer_recipes||[])addRecipe(recipe);
  }
  function layerTitle(layer,i){
    return '第 '+(i+1)+' 层 · '+model(layer)+' / '+styles[layer.style];
  }
  function layerDetail(row){
    return '推理 '+percent(row.render_scale)+' · 融合 '+percent(row.detail);
  }
  function explain(key){
    const layer=draft[index];
    $('#layer-edge').disabled=layer.render_scale===1||(state.mode==='image'&&form.elements.hdr.checked);
    const text=tip(layer,key,mask.checked);
    if($('#layer-tip').textContent!==text)$('#layer-tip').textContent=text;
  }
  function layerButton(button,layer,i){
    button.firstChild.textContent=layerTitle(layer,i);
    button.lastChild.textContent=layerDetail(layer);
    button.dataset.compact=(i+1)+' '+model(layer);
    button.title=layerTitle(layer,i)+' · '+layerDetail(layer);
    button.setAttribute('aria-label',button.title);
  }
  function updateTaper(){
    if(undoBlend&&(undoBlend.length!==draft.length||undoBlend.some((v,i)=>v.row!==draft[i])))undoBlend=null;
    taper.hidden=state.mode!=='image'||draft.length<2;
    if(taper.hidden)return;
    taper.textContent=undoBlend?'撤销递减':'递减融合';
    const amounts=undoBlend?undoBlend.map(v=>v.detail):tapers[draft.length];
    taper.title='只改效果融合，按顺序设为 '+amounts.map(percent).join(' → ');
  }
  taper.onclick=()=>{
    const restore=undoBlend;
    undoBlend=restore?null:draft.map(row=>({row,detail:row.detail}));
    draft.forEach((row,i)=>row.detail=restore?restore[i].detail:tapers[draft.length][i]);
    selectLayer(index);
    $('#layer-tip').textContent=(restore?'已恢复效果融合。':'已按层递减效果融合。')+draft.map(v=>percent(v.detail)).join(' → ');
  };
  function selectLayer(i){
    index=i;
    const row=draft[i];
    $('#layer-title').textContent='第 '+(i+1)+' 层';
    const focused=list.contains(document.activeElement);
    list.replaceChildren();
    draft.forEach((layer,j)=>{
      const button=action('',()=>selectLayer(j));
      button.append(document.createTextNode(''),element('span'));
      layerButton(button,layer,j);
      button.setAttribute('aria-pressed',String(i===j));
      list.append(button);
    });
    if(focused)list.children[i].focus({preventScroll:true});
    if(list.scrollWidth>list.clientWidth){
      const selected=list.children[i];
      list.scrollLeft=selected.offsetLeft-list.children[0].offsetLeft;
    }
    $('#layer-up').disabled=i===0;
    $('#layer-down').disabled=i===draft.length-1;
    $('#layer-remove').disabled=draft.length===1;
    $('#layer-copy').disabled=$('#layer-add').disabled=draft.length>=maxLayers;
    updateTaper();
    $('#layer-stability').closest('label').hidden=state.mode!=='video';
    mask.closest('label').hidden=state.mode!=='image';
    test.hidden=cost.hidden=state.mode!=='image'||draft.length<2;
    test.disabled=$('#start-button').disabled;
    cost.textContent=!state.asset?'请先选择图片，再处理并逐层对比。':test.disabled?'当前无法处理，请先检查工作台状态。':
      '逐层对比会保留 '+(draft.length-1)+' 张中间 PNG'+(sizeKey().startsWith('原始')?'':'，调整尺寸时再加 1 张')+'。常规处理只保存最终图。';
    for(const input of $$('#layer-controls [data-field]')){
      const value=row[input.dataset.field];
      if(input.type==='checkbox')input.checked=value;
      else input.value=value;
      if(input.type==='range')paint(input);
    }
    explain();
    StudioFinish.estimateDraft(draft);
  }
  function paint(input){
    paintRanges(input);
    input.closest('label').querySelector('output').value=percent(input.value);
  }
  for(const [key,title,max] of ranges){
    const label=element('label'),input=element('input');
    const caption=element('span',title);
    caption.append(element('output'));
    input.type='range';input.min=0;input.max=max;input.step=.05;
    input.id='layer-'+key;input.dataset.field=key;
    input.setAttribute('aria-label',title);
    input.setAttribute('aria-describedby','layer-tip');
    label.append(caption,input);
    $('#layer-ranges').append(label);
  }
  $('#layer-controls').addEventListener('focusin',event=>{
    if(event.target.dataset.field)explain(event.target.dataset.field);
  });
  $('#layer-controls').oninput=event=>{
    const input=event.target,key=input.dataset.field;
    if(!key)return;
    const row=draft[index],button=list.children[index];
    row[key]=input.type==='checkbox'?input.checked:Number(input.value);
    if(input.type==='range')paint(input);
    layerButton(button,row,index);
    if(key==='detail'&&undoBlend){undoBlend=null;updateTaper()}
    explain(key);
    StudioFinish.estimateDraft(draft);
  };
  function move(delta){
    const target=index+delta;
    draft.splice(target,0,draft.splice(index,1)[0]);
    selectLayer(target);
  }
  $('#layer-up').onclick=()=>move(-1);
  $('#layer-down').onclick=()=>move(1);
  $('#layer-remove').onclick=()=>{draft.splice(index,1);selectLayer(Math.min(index,draft.length-1))};
  $('#layer-copy').onclick=()=>{draft.splice(index+1,0,{...draft[index]});selectLayer(index+1)};
  $('#layer-add').onclick=()=>{draft.push(normalize([{}])[0]);selectLayer(draft.length-1)};
  $('#layers-library').onclick=()=>showEditor(false);
  $('#layers-custom').onclick=()=>showEditor(true);
  $('#layers-close').onclick=()=>dialog.close();
  dialog.addEventListener('close',()=>StudioFinish.estimateDraft(null));
  mask.onchange=()=>explain('skin');
  $('#layers-apply').onclick=()=>apply(draft,nameInput.value.trim(),true);
  test.onclick=()=>{
    if(state.mode!=='image'||draft.length<2||$('#start-button').disabled)return;
    if(!apply(draft,nameInput.value.trim(),true))return;
    inspectRequest=crypto.randomUUID();
    startRender(inspectRequest);
  };
  nameInput.oninput=()=>{
    const save=!!nameInput.value.trim();
    statusText.textContent='';
    $('#layers-apply').textContent=save?'保存并应用':'应用配方';
    test.textContent=save?'保存并逐层对比':'处理并逐层对比';
  };
  $('#layers-reset').onclick=()=>{
    state.layers=[];
    settingsChanged({type:'change'});
    dialog.close();
    showNotice('已恢复普通单层，保留了首层参数。');
  };
  function edit(rows,autoMask=form.elements.auto_mask.checked){
    const current=settings();
    mask.checked=autoMask;
    index=rows?rows.length-1:0;
    draft=rows||current.layers||[fromControls({...current,stability:Number(form.elements.stability.value)})];
    nameInput.value='';nameInput.oninput();
    $('#layers-reset').hidden=!state.layers.length;
    populateLibrary();
    showEditor(!!rows||!!state.layers.length);
    dialog.showModal();
  }
  open.onclick=()=>edit();

  // Keep the main preview, download, clipboard and unsaved controls on the final result.
  const fineTune=$('#compare-edit');
  let revision=0,selected;
  const viewer=new LayerViewer($('#layer-viewer'),(a,b)=>{
    selected=b;
    fineTune.hidden=!b.rows?.length;
    $('#compare-detail').textContent=b.detail+(b.rows?.length?' · 遮罩'+(b.mask?'开':'关'):'');
  });
  function describe(rows){
    const row=rows.at(-1);
    return layerTitle(row,rows.length-1)+' · '+layerDetail(row)+' · 强度 '+percent(row.intensity)
      +' · 局部色调 '+percent(row.local_tone)+' · 色彩融合 '+percent(row.color);
  }
  function resultItem(job,recent=false){
    const rows=normalize(job.settings?.layers);
    const info=rows.length?summary(rows):'单层 · '+(job.settings?.style||'默认');
    const time=new Date(job.created_at*1000).toLocaleTimeString('zh-CN',{hour12:false});
    return {name:(recent?time+' · ':'最终图 · ')+info,url:job.preview,rows,mask:!!job.settings?.auto_mask,
      detail:rows.length?describe(rows):settingSummary(job.settings)};
  }
  async function compare(job){
    if(!job?.preview||state.mode!=='image'||job!==currentOutput()||comparison.open)return;
    const ticket=++revision,asset=state.asset,final=resultItem(job);
    const items=[{name:'原图',url:asset.url,detail:asset.name}];
    const snapshots=job.layer_previews||[];
    if(snapshots.length===final.rows.length-1&&snapshots.length){
      if(job.resized_preview)items.push({name:'仅调整尺寸',url:job.resized_preview,step:'调尺寸',
        detail:'已调整至 '+job.width+' × '+job.height+'，尚未进入第 1 层。'});
      snapshots.forEach((url,i)=>{
        const rows=final.rows.slice(0,i+1);
        items.push({name:layerTitle(rows[i],i),url,rows,mask:final.mask,detail:describe(rows),step:'第 '+(i+1)+' 层'});
      });
      final.step='第 '+final.rows.length+' 层';
    }
    items.push(final);
    $('#compare-title').textContent=final.step?'逐层对比':'配方对比';
    $('#compare-info').textContent=final.step?'点层号看这一步的变化，或选择任意两张图。':'左右可选同一张图片的最近结果。';
    comparison.showModal();
    viewer.show(items,job.width||asset.width,job.height||asset.height,0,items.length-1);
    try{
      const history=await apiRequest('/api/jobs?source='+encodeURIComponent(asset.id)+'&limit=20',{},6000);
      if(ticket!==revision||!comparison.open)return;
      const others=history.jobs.filter(j=>j.status==='done'&&j.preview&&j.asset_id===asset.id&&j.id!==job.id);
      viewer.add(others.map(j=>resultItem(j,true)));
    }catch{
      if(ticket===revision)$('#compare-info').textContent='暂时无法读取其他结果，当前画面仍可对比。';
    }
  }
  function completed(job){
    if(!inspectRequest||inspectRequest!==job.request_id)return;
    inspectRequest=null;
    if(!document.querySelector('dialog[open]'))compare(job);
  }
  inspect.onclick=()=>compare(currentOutput());
  $('#compare-close').onclick=()=>comparison.close();
  comparison.onclose=()=>{
    revision++;
    viewer.clear();
    selected=null;
  };
  fineTune.onclick=()=>{
    if(!selected?.rows?.length)return;
    const {rows,mask}=selected;
    comparison.close();
    edit(normalize(rows),mask);
  };
})();
