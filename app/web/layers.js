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
  if(typeof module!=='undefined'&&module.exports){
    module.exports={normalize,first,equal,summary,fromControls};
    return;
  }
  const dialog=$('#layers-dialog'),open=$('#open-layers'),library=$('#layer-recipes');
  const editor=$('#layer-editor'),list=$('#layer-list'),nameInput=$('#layer-name');
  const statusText=$('#layers-status');
  let draft=[],index=0;
  function read(values){
    const rows=normalize(state.layers);
    // The image view hides the video controls, but the recipe must survive mode switches.
    rows[0]=fromControls({...values,stability:Number(form.elements.stability.value)},rows[0]);
    return rows;
  }
  function refresh(values){
    const rows=values.layers||[],active=rows.length>0;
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
  window.StudioLayers={normalize,first,equal,summary,read,refresh};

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
  function apply(rows,name=''){
    if(state.busy||state.restoring||state.uploading)return;
    const values=first(rows);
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
  }
  function showEditor(edit){
    for(const b of [$('#layers-library'),$('#layers-custom')]){
      const selected=edit===(b.id==='layers-custom');
      b.classList.toggle('active',selected);
      b.setAttribute('aria-pressed',String(selected));
    }
    library.hidden=edit;
    editor.hidden=$('#layer-save').hidden=!edit;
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
    buttons.append(action('微调',()=>{draft=normalize(rows);index=0;nameInput.value='';nameInput.oninput();showEditor(true)}),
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
    library.append(element('h4','社区配方与实验组合'));
    for(const recipe of options.layer_recipes||[])addRecipe(recipe);
  }
  function layerTitle(layer,i){
    return '第 '+(i+1)+' 层 · '+model(layer)+' / '+styles[layer.style];
  }
  function layerDetail(row){
    const effect=row.detail===1?'强度 '+percent(row.intensity):'融合 '+percent(row.detail);
    return '推理 '+percent(row.render_scale)+' · '+effect;
  }
  function selectLayer(i){
    index=i;
    const row=draft[i];
    $('#layer-title').textContent='第 '+(i+1)+' 层';
    const focused=list.contains(document.activeElement);
    list.replaceChildren();
    draft.forEach((layer,j)=>{
      const button=action(layerTitle(layer,j),()=>selectLayer(j));
      button.append(element('span',layerDetail(layer)));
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
    $('#layer-stability').closest('label').hidden=state.mode!=='video';
    for(const input of $$('#layer-controls [data-field]')){
      const value=row[input.dataset.field];
      if(input.type==='checkbox')input.checked=value;
      else input.value=value;
      if(input.type==='range')paint(input);
    }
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
    label.append(caption,input);
    $('#layer-ranges').append(label);
  }
  $('#layer-controls').oninput=event=>{
    const input=event.target,key=input.dataset.field;
    if(!key)return;
    const row=draft[index],button=list.children[index];
    row[key]=input.type==='checkbox'?input.checked:Number(input.value);
    if(input.type==='range')paint(input);
    button.firstChild.textContent=layerTitle(row,index);
    button.lastChild.textContent=layerDetail(row);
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
  $('#layers-apply').onclick=()=>apply(draft,nameInput.value.trim());
  nameInput.oninput=()=>{statusText.textContent='';$('#layers-apply').textContent=nameInput.value.trim()?'保存并应用':'应用配方'};
  $('#layers-reset').onclick=()=>{
    state.layers=[];
    settingsChanged({type:'change'});
    dialog.close();
    showNotice('已恢复普通单层，保留了首层参数。');
  };
  open.onclick=()=>{
    const current=settings();
    index=0;
    draft=current.layers||[fromControls({...current,stability:Number(form.elements.stability.value)})];
    nameInput.value='';nameInput.oninput();
    $('#layers-reset').hidden=!state.layers.length;
    populateLibrary();
    showEditor(!!state.layers.length);
    dialog.showModal();
  };
})();
