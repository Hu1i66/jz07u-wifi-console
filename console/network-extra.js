(() => {
  'use strict';
  const style = document.createElement('link');
  style.rel = 'stylesheet';
  style.href = '/network-extra.css';
  document.head.append(style);
  const byId = id => document.getElementById(id);
  const node = (tag, text = '', cls = '') => {
    const e = document.createElement(tag);
    if (text !== '') e.textContent = text;
    if (cls) e.className = cls;
    return e;
  };
  function button(text, action, cls = '') {
    const b = node('button', text, cls);
    b.type = 'button';
    b.onclick = action;
    return b;
  }
  const bytes = n => !Number.isFinite(n) ? '—' : n < 1e6 ? (n / 1e3).toFixed(1) + ' KB' : n < 1e9 ? (n / 1e6).toFixed(1) + ' MB' : (n / 1e9).toFixed(2) + ' GB';
  let state, selectedDay = '', activeTest = false, activePage = 'network', networkBusy = false;
  let deviceRates = {};
  const deviceRateLabels = new Map();
  function renderDeviceRates() {
    const format = n => Number.isFinite(n) ? n.toFixed(3) : '—';
    for (const [mac, label] of deviceRateLabels) {
      const [down, up] = deviceRates[mac] || [];
      const text = '↓ ' + format(down) + '  ↑ ' + format(up) + ' MB/s';
      if (label.textContent !== text) label.textContent = text;
    }
  }
  document.addEventListener('jz:device-rates', event => {
    deviceRates = event.detail;
    renderDeviceRates();
  });
  const dialog = node('dialog', '', 'jzn-dialog');
  document.body.append(dialog);
  function open(title) {
    const head = node('header');
    head.append(node('h3', title), button('关闭', () => dialog.close()));
    dialog.replaceChildren(head);
    if (!dialog.open) dialog.showModal();
    return dialog;
  }
  function field(parent, label, value, type = 'text') {
    const row = node('label', label, 'jzn-field');
    const input = node('input');
    input.type = type;
    input.value = value ?? '';
    row.append(input);
    parent.append(row);
    return input;
  }
  function action(label, collect, path, parent = dialog) {
    const out = node('p', '', 'jzn-error');
    out.setAttribute('role','status');
    const b = button(label, async () => {
      b.disabled = true;
      out.textContent = '';
      out.classList.add('jzn-error');
      try {
        const data = collect();
        if (data === null) return;
        await window.jzApi(path,data);
        if(parent === dialog) dialog.close();
        else {
          out.classList.remove('jzn-error');
          out.textContent = '已应用';
        }
        await load();
      } catch(e) { out.textContent = e.message; } finally { b.disabled = false; }
    });
    parent.append(b,out);
  }
  function grid(values) {
    const e = node('div','','jzn-grid');
    for (const [name,value] of values) {
      const d = node('div');
      d.append(node('small',name),node('strong',value));
      e.append(d);
    }
    return e;
  }
  function usageDetail(row,label) {
    open(label + ' · ' + row.date);
    dialog.append(grid([['总量',bytes(row.down+row.up)],['下载',bytes(row.down)],['上传',bytes(row.up)]]));
    const rows = Object.entries(row.devices).sort((a,b)=>b[1][0]+b[1][1]-a[1][0]-a[1][1]);
    let accounted=[0,0];
    const table=node('table');
    const headings=table.createTHead().insertRow();
    for(const s of ['来源','下载','上传']) headings.append(node('th',s));
    const body=table.createTBody();
    function add(name, list) {
      const tr=body.insertRow();
      for(const s of [name,...list.map(bytes)]) tr.insertCell().textContent=s;
    }
    for(const [mac,v] of rows){
      accounted=accounted.map((n,i)=>n+v[i]);
      add(state.devices[mac]?.name || mac,v);
    }
    add('设备自身及未归属',[Math.max(0,row.down-accounted[0]),Math.max(0,row.up-accounted[1])]);
    dialog.append(table);
    if (accounted[0]>row.down || accounted[1]>row.up) dialog.append(node('p','热点设备与蜂窝接口分别采样，包含代理封装等差异。'));
  }
  function renderUsage() {
    const parent=byId('net-usage');
    if(!parent) return;
    const parts=[];
    if(state.profile?.identified) {
      const profile=button(state.profile.name || 'SIM 档案',()=>{
        open('SIM 档案');
        const alias=field(dialog,'卡片名称',state.profile.name);
        const phone=field(dialog,'本机号码','','tel');phone.placeholder=state.profile.phone_mask || '选填';
        action('保存',()=>({name:alias.value,phone:phone.value}),'/api/sim-profile');
      },'jzn-profile');
      parts.push(profile);
    }
    const day=state.days.find(x=>x.date===selectedDay) || state.today;
    for (const [title,row] of [['本月蜂窝用量',state.month],['每日消耗',day]]) {
      const section=node('div','','jzn-section');
      const head=node('header');
      head.append(button(title+' ›',()=> row && usageDetail(row,title),'jzn-title'));
      if(title==='每日消耗' && day){
        const select=node('select');
        select.setAttribute('aria-label','查看日期');
        for(const r of state.days){const o=new Option(r.date===state.today?.date?'今天 · '+r.date.slice(5):r.date,r.date);select.add(o);}
        select.value=day.date;
        select.onchange=()=>{selectedDay=select.value;renderUsage();};
        head.append(select);
      }
      section.append(head,grid([['总量',row?bytes(row.down+row.up):'—'],['下载',bytes(row?.down)],['上传',bytes(row?.up)]]));
      parts.push(section);
    }
    const q=node('div','','jzn-section');
    const h=node('header');
    h.append(node('strong','本月套餐余量'),button('录入余量',()=>{
      open('录入本月套餐余量');
      const input=field(dialog,'运营商显示的剩余 GB','','number');
      input.min=0;input.step='.001';
      action('保存',()=>{if(!input.value) throw new Error('请输入余量'); return {gb:input.value};},'/api/sim-quota');
    }));
    q.append(h,node('b',Number.isFinite(state.quota.estimated)?'约 '+(state.quota.estimated/1024**3).toFixed(3)+' GB':'—'));
    const queryLink=node('a','运营商查询');queryLink.href='#communication';queryLink.className='jzn-quota-link';
    q.append(queryLink);
    if(state.quota.source)q.append(node('small',[state.quota.source,
      {general:'国内通用流量',general_shared:'国内通用流量（含共享）',total:'套餐总流量'}[state.quota.kind],
      state.quota.partial?'记录起点晚于回执':''].filter(Boolean).join(' · ')));
    if(state.usage_error)q.append(node('small',state.usage_error));
    parts.push(q);
    parent.replaceChildren(...parts);
  }
  function devices(){
    const parent=byId('net-device-list');
    if(!parent)return;
    const rows=[];
    deviceRateLabels.clear();
    for(const [mac,d] of Object.entries(state.devices).sort((a,b)=>Number(b[1].online)-Number(a[1].online))){
      const b=button('',()=>window.jzDevice(mac),'jzn-client');
      const name=node('strong',d.name || '设备 '+mac.slice(-5));
      const live=d.online;
      const dot=node('i','','jzn-dot');dot.dataset.on=live;
      name.prepend(dot);
      const detail=node('div','','jzn-client-detail');
      detail.append(name,node('small',d.ip + (d.blocked?' · 已拉黑':live?' · 在线':' · 离线')));
      b.append(detail);
      if(live) {
        const label=node('small','','jzn-device-rate');
        deviceRateLabels.set(mac,label);
        b.append(label);
      }
      rows.push(b);
    }
    parent.replaceChildren(...rows);
    renderDeviceRates();
  }
  window.jzDevice = mac => {
    const d=state?.devices[mac];
    if(!d)return;
    open(d.name || '设备 '+mac.slice(-5));
    dialog.append(node('p',d.ip+' · '+mac),grid([['累计用量',bytes(d.down+d.up)],['下载',bytes(d.down)],['上传',bytes(d.up)]]));
    const name=field(dialog,'设备名称',d.name);
    action('保存名称',()=>({mac,action:'name',name:name.value}),'/api/device-settings');
    const down=field(dialog,'下行限速 MB/s',d.limits.down_mb_s), up=field(dialog,'上行限速 MB/s',d.limits.up_mb_s);
    down.placeholder=up.placeholder='不限';
    action('保存限速',()=>({mac,action:'limits',down_mb_s:down.value,up_mb_s:up.value}),'/api/device-settings');
    if(state.acl_error) dialog.append(node('p',state.acl_error));
    else action(d.blocked?'移出黑名单':'加入黑名单',()=>d.blocked || confirm('确定阻止这台设备连接热点？') ? {mac,action:'block',blocked:!d.blocked}:null,'/api/device-settings');
  };
  function editHotspot(){
    if(!state)return;
    open('热点设置');
    const d=state.hotspot;
    const name=field(dialog,'Wi-Fi 名称',d.name);
    const pass=field(dialog,'新密码','','password');pass.placeholder='留空保留现有密码';pass.autocomplete='new-password';
    const details=node('details');details.append(node('summary','高级设置'));dialog.append(details);
    const chan=node('label','信道','jzn-field'),select=node('select');chan.append(select);details.append(chan);
    for(const c of d.channels)select.add(new Option(c.number+' · '+c.band,c.number));
    select.value=d.channel;
    const limit=field(details,'最多连接设备',d.max_devices,'number');limit.max=32;limit.min=1;limit.placeholder='默认';
    const hidden=field(details,'隐藏热点名称','','checkbox');hidden.checked=d.hidden;
    if(d.coverage){
      const range=node('label','覆盖范围','jzn-field'), coverage=node('select');
      coverage.add(new Option('大范围','wide'));
      coverage.add(new Option('小范围','narrow'));
      coverage.value=d.coverage.mode;
      range.append(coverage);
      details.append(range);
      if(!d.coverage.applied)details.append(node('small','等待热点应用已保存的范围'));
      action('应用范围',()=>({mode:coverage.value}),'/api/hotspot/coverage',details);
    }
    action('保存并应用',()=>confirm('应用热点设置会让 Wi-Fi 设备短暂重连，继续吗？') ? {name:name.value,password:pass.value,
      channel:select.value||String(d.channel), max_devices:limit.value,hidden:hidden.checked?'1':'0'}:null,'/api/hotspot');
  }
  async function load() {
    if(networkBusy || document.hidden || activePage!=='network')return;
    networkBusy=true;
    try {
      state=await window.jzApi('/api/network-extra');
      renderUsage(); devices();
      document.dispatchEvent(new CustomEvent('jz:network',{detail:state}));
      byId('net-hotspot-edit')?.addEventListener('click',editHotspot);
    } catch(e){
      if(!state && byId('net-usage'))byId('net-usage').textContent=e.message;
    } finally{networkBusy=false;}
  }

  const svgNS='http://www.w3.org/2000/svg';
  function svgEl(tag,attrs){const e=document.createElementNS(svgNS,tag);for(const [k,v] of Object.entries(attrs))e.setAttribute(k,v);return e;}
  const angle=v=>{const values=[0,.25,1,4,16];for(let i=1;i<values.length;i++)if(v<=values[i])return -120+(i-1+(v-values[i-1])/(values[i]-values[i-1]))*60;return 120;};
  const polar=(ang,r)=>[77+Math.sin(ang*Math.PI/180)*r,75-Math.cos(ang*Math.PI/180)*r];
  function speedPanel(){
    const p=byId('net-speed');if(!p)return;
    const dial=svgEl('svg',{viewBox:'0 0 154 120',role:'img','aria-label':'蜂窝测速表'});
    for(let i=0;i<=32;i++){
      const a=-120+i*7.5, [x1,y1]=polar(a,i%8?58:51),[x2,y2]=polar(a,61);
      dial.append(svgEl('line',{x1,y1,x2,y2,stroke:'#91a5c2','stroke-width':i%8?1:2}));
      if(i%8===0){const [x,y]=polar(a,41),t=svgEl('text',{x,y,'text-anchor':'middle','font-size':10,fill:'#536982'});t.textContent=['0','.25','1','4','16+'][i/8];dial.append(t);}
    }
    const needle=color=>{const n=svgEl('path',{d:'M75 77 L77 23 L79 77 Z',fill:color,class:'jzn-needle'});dial.append(n);return n;};
    const dn=needle('#185add'),un=needle('#088570');
    dial.append(svgEl('circle',{cx:77,cy:75,r:3,fill:'#263950'}));
    const units=svgEl('text',{x:77,y:109,'text-anchor':'middle','font-size':10,fill:'#536982'});units.textContent='MB/s';dial.append(units);
    const box=node('div','','jzn-meter'),measure=node('div');box.append(dial,measure);
    const select=node('select');select.add(new Option('蜂窝直连','direct'));select.add(new Option('当前代理','proxy'));
    const msg=node('small','下载、上传各约 2 MB');
    const start=button('开始测速',async()=>{
      start.disabled=true;
      try{const r=await window.jzApi(activeTest?'/api/speed-test/cancel':'/api/speed-test',activeTest?{}:{path:select.value});update(r);}
      catch(e){msg.textContent=e.message;}finally{start.disabled=false;}
    });
    p.replaceChildren(node('h3','一键测速'),box,msg,select,start);
    function update(r){
      activeTest=r.status==='running';
      start.textContent=activeTest?'取消测速':'开始测速';select.disabled=activeTest;
      const down=(r.phase==='download' && activeTest?r.live_mb_s:r.down_mb_s)??null;
      const up=(r.phase==='upload' && activeTest?r.live_mb_s:r.up_mb_s)??null;
      dn.style.transform='rotate('+angle(down||0)+'deg)';un.style.transform='rotate('+angle(up||0)+'deg)';
      measure.replaceChildren(node('small','HTTP 首字节'),node('b',r.latency_ms==null?'—':r.latency_ms+' ms'),node('small','下行 / 上行 MB/s'),node('b',[down,up].map(x=>x==null?'—':x.toFixed(3)).join(' / ')));
      msg.textContent=r.error || ({latency:'测试延迟',download:'正在下载',upload:'正在上传'})[activeTest?r.phase:''] || ({done:'测速完成',cancelled:'已取消'})[r.status] || '下载、上传各约 2 MB';
    }
    let pending=false;
    async function poll(){
      if(!pending && !document.hidden && activePage==='network'){
        pending=true;
        try{update(await window.jzApi('/api/speed-test'));}catch{}finally{pending=false;}
      }
      setTimeout(poll,activeTest?450:3500);
    }
    poll();
  }
  document.addEventListener('jz:page',e=>{activePage=e.detail.page;load();});
  speedPanel();load();setInterval(load,10000);
})();
