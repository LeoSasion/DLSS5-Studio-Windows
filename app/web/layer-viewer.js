/* Compare two real files, never a browser approximation. One transform for both sides. */
window.LayerViewer=class LayerViewer {
  constructor(root,onChange){
    this.root=root;
    this.onChange=onChange;
    this.ticket=0;
    root.classList.add('layer-viewer');
    root.innerHTML=`
      <div class="lv-tools">
        <div class="lv-pair">
          <label>左<select aria-label="左侧画面"></select></label>
          <button type="button" class="lv-swap" aria-label="交换左右画面" title="交换左右画面">⇄</button>
          <label>右<select aria-label="右侧画面"></select></label>
        </div>
        <div class="lv-zoom" role="group" aria-label="对比缩放">
          <button type="button" data-zoom="0">适应</button>
          <button type="button" data-zoom="1">100%</button>
          <button type="button" data-zoom="2">200%</button>
        </div>
      </div>
      <div class="lv-stage" aria-label="拖动分割线比较左右画面，放大后可拖动画面">
        <div class="lv-images" hidden></div>
        <div class="lv-line" aria-hidden="true"><span>‹ ›</span></div>
        <input type="range" min="0" max="100" value="50" aria-label="左右画面分割位置">
        <span class="lv-status" role="status"></span>
      </div>
      <div class="lv-strip" role="group" aria-label="选择相邻两层"></div>`;
    this.stage=root.querySelector('.lv-stage');
    this.images=root.querySelector('.lv-images');
    this.status=root.querySelector('.lv-status');
    this.strip=root.querySelector('.lv-strip');
    this.split=root.querySelector('input');
    [this.left,this.right]=root.querySelectorAll('select');
    this.left.onchange=this.right.onchange=()=>this.load();
    root.querySelector('.lv-swap').onclick=()=>this.select(this.right.value,this.left.value);
    this.zooms=[...root.querySelectorAll('[data-zoom]')];
    for(const btn of this.zooms)btn.onclick=()=>this.focusAt(+btn.dataset.zoom);
    this.split.oninput=()=>this.position();
    this.stage.onpointerdown=e=>{
      if(e.button!==0||this.drag)return;
      const r=this.stage.getBoundingClientRect();
      const pan=this.zoom&&Math.abs(e.clientX-r.left-r.width*this.split.value/100)>22;
      this.drag={pan,id:e.pointerId,x:e.clientX-this.x,y:e.clientY-this.y};
      this.stage.setPointerCapture(e.pointerId);
      if(!pan)this.split.focus({preventScroll:true});
      this.move(e);
    };
    this.stage.onpointermove=e=>this.move(e);
    this.stage.onlostpointercapture=()=>{this.drag=null};
    this.resize=new ResizeObserver(()=>this.position());
  }
  move(e){
    if(this.drag?.id!==e.pointerId)return;
    if(this.drag.pan){
      this.x=e.clientX-this.drag.x;
      this.y=e.clientY-this.drag.y;
    }else{
      const r=this.stage.getBoundingClientRect();
      this.split.value=100*(e.clientX-r.left)/r.width;
    }
    this.position();
  }
  focusAt(zoom,x=.5,y=.5){
    this.zoom=zoom;
    this.x=(.5-x)*this.width*zoom;
    this.y=(.5-y)*this.height*zoom;
    for(const btn of this.zooms)btn.setAttribute('aria-pressed',String(+btn.dataset.zoom===zoom));
    this.position();
  }
  position(){
    const w=this.stage.clientWidth,h=this.stage.clientHeight;
    if(!w||!h||!this.width)return;
    const scale=this.zoom||Math.min(w/this.width,h/this.height);
    const width=Math.round(this.width*scale),height=Math.round(this.height*scale);
    const limit=(v,d)=>d>0?Math.round(Math.max(-d,Math.min(d,v))):0;
    this.x=limit(this.x,(width-w)/2);
    this.y=limit(this.y,(height-h)/2);
    const left=Math.round((w-width)/2+this.x),top=Math.round((h-height)/2+this.y);
    const seam=Math.round(this.split.value*w/100);
    this.stage.style.setProperty('--cut',seam+'px');
    this.stage.classList.toggle('lv-pan',!!this.zoom);
    Object.assign(this.images.style,{width:width+'px',height:height+'px',left:left+'px',top:top+'px'});
    this.images.style.setProperty('--inset',Math.min(width,Math.max(0,seam-left))+'px');
  }
  add(items){
    for(const item of items){
      const i=this.items.push(item)-1;
      for(const side of [this.left,this.right])side.add(new Option(item.name,i));
    }
  }
  show(items,width,height,left=0,right=1){
    this.clear();
    this.width=width;
    this.height=height;
    this.add(items);
    this.resize.observe(this.stage);
    this.split.value=50;
    this.focusAt(0);
    items.forEach((item,i)=>{
      if(!i||!item.step)return;
      const btn=document.createElement('button');
      btn.type='button';
      btn.textContent=item.step;
      btn.title=items[i-1].name+' 对比 '+item.name;
      btn.setAttribute('aria-label',btn.title);
      btn.onclick=()=>this.select(i-1,i);
      this.strip.append(btn);
    });
    this.strip.hidden=!this.strip.childElementCount;
    return this.select(left,right);
  }
  select(left,right){
    this.left.value=left;
    this.right.value=right;
    return this.load();
  }
  async load(){
    const ticket=++this.ticket;
    const i=+this.left.value,j=+this.right.value;
    const a=this.items[i],b=this.items[j];
    if(!a||!b)return;
    for(const [k,btn] of [...this.strip.children].entries()){
      btn.setAttribute('aria-pressed',String(i===k&&j===k+1));
    }
    this.images.hidden=true;
    this.status.textContent='正在读取画面…';
    this.onChange(a,b);
    const images=[a,b].map(item=>{
      const el=new Image();
      el.alt=item.name;
      el.draggable=false;
      el.src=item.url;
      return el;
    });
    try{
      await Promise.all(images.map(el=>el.decode()));
      if(ticket!==this.ticket)return;
      this.images.replaceChildren(...images);
      this.status.textContent='';
      this.position();
      this.images.hidden=false;
    }catch{
      if(ticket===this.ticket)this.status.textContent='画面读取失败，请切换到其他结果或重新处理。';
    }
  }
  clear(){
    this.ticket++;
    this.resize.disconnect();
    this.drag=null;
    this.items=[];
    this.width=0;
    for(const el of [this.left,this.right,this.images,this.strip])el.replaceChildren();
    this.status.textContent='';
  }
};
