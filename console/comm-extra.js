(() => {
  const root = document.getElementById('comm-extra');
  if (!root) return;
  const make = (tag, value, css) => {
    const el = document.createElement(tag);
    if (value) el.textContent = value;
    if (css) el.className = css;
    return el;
  };
  const button = (name, run) => {
    const el = make('button', name, 'btn');
    el.type = 'button';
    el.addEventListener('click', run);
    return el;
  };
  function hint(text) { notice.textContent = text; }
  function api(path, body) { return window.jzApi('/api/communication'+path,body); }
  function at(iso) {
    const date = new Date(iso);
    return Number.isFinite(+date) ? date.toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '时间未知';
  }
  const notice = make('p','','muted');
  const content = make('div','','comm-layout');
  const inbox = make('section','','comm-pane');
  const reader = make('section','','comm-pane');
  const aside = make('aside','','comm-pane');
  const search = make('input');
  search.type='search';search.placeholder='搜索发送方或短信内容';search.setAttribute('aria-label',search.placeholder);
  let page=1, selected='', sequence=0, timer, active=false, unlocked=false, selectedVersion=0;
  const smsList=make('div','','comm-list'), callsList=make('div','','comm-list'), detail=make('div','','comm-detail');
  const pager=make('div','','comm-pager');
  const prefs=make('div','','comm-bark'), smsState=make('small','','muted'), callState=make('small','','muted');
  function header(name,state) {const h=make('header');h.append(make('h2',name),state);return h;}
  inbox.append(header('收件箱',smsState),search,smsList,pager);
  reader.append(header('短信内容',make('span')),detail);
  aside.append(header('来电',callState),callsList,header('Bark 通知',make('span')),prefs);
  const quota=make('div','','comm-bark');
  aside.append(header('运营商余量',make('span')),quota);
  content.append(inbox,reader,aside);
  root.append(notice,content);content.hidden=true;
  async function select(id) {
    selected=id;
    const version=++selectedVersion;
    try {
      const msg=await api('/sms/'+id);
      if(version!==selectedVersion || !active)return;
      detail.replaceChildren(make('h3',msg.sender),make('small',at(msg.received_at),'muted'),make('p',msg.content));
      if(msg.verification_code)detail.append(make('strong','验证码 '+msg.verification_code));
      if(!msg.is_read)await api('/sms/read',{id});
      smsList.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.id===id)));
    } catch(e){if(version===selectedVersion)hint(e.message);}
  }
  async function update(action) {
    try { await action();hint('');await load(); } catch(e){hint(e.message);}
  }
  function renderBark(bark) {
    const rows=[];
    if(!bark.configured){
      rows.push(button('配置 Bark',()=>update(async()=>{
        const url=prompt('粘贴手机 Bark 的推送地址');if(url)await api('/bark/config',{url:url.trim()});
      })));
    } else {
      for(const [kind,label] of [['sms','短信通知'],['call','来电通知']]){
        const toggle=make('input');toggle.type='checkbox';toggle.checked=bark[kind+'_enabled'];
        const wrap=make('label',label);wrap.append(toggle);
        toggle.onchange=()=>update(()=>api('/bark/settings',{kind,enabled:toggle.checked}));
        rows.push(wrap);
      }
      rows.push(button('发送测试通知',()=>update(()=>api('/bark/test',{}))));
      if(bark.last_test)rows.push(make('small',({pending:'等待发送',accepted:'Bark 已接收测试通知',failed:'测试发送失败'})[bark.last_test.state],'muted'));
    }
    prefs.replaceChildren(...rows);
  }
  function source(value) {return ({ready:'采集中',starting:'正在接入',busy:'基带忙',unavailable:'基带暂不可读'})[value]||'正在读取';}
  async function load(){
    if(!active)return;
    const gen=++sequence;
    try {
      const info=await api('');
      const [sms,calls]=await Promise.all([api('/sms?query='+encodeURIComponent(search.value)+'&page='+page), api('/calls')]);
      if(gen!==sequence || !active)return;
      unlocked=true;content.hidden=false;hint('');
      smsState.textContent=sms.total+' 条 · '+source(info.sources.sms);
      callState.textContent=source(info.sources.calls);
      const buttons=sms.items.map(row=>{
        const b=button('',()=>select(row.id));
        b.append(make('strong',row.sender),make('small',at(row.received_at),'muted'));
        b.dataset.id=row.id;b.setAttribute('aria-pressed',String(selected===row.id));return b;
      });
      smsList.replaceChildren(...(buttons.length?buttons:[make('p',search.value?'没有匹配的短信':'暂无短信记录','muted')]));
      if (!buttons.length){selected='';selectedVersion++;detail.replaceChildren(make('p','暂无可显示的短信','muted'));}
      else if(!sms.items.some(r=>r.id===selected)){select(sms.items[0].id);}
      pager.replaceChildren();
      const pages=Math.ceil(sms.total/sms.limit);
      if(pages>1){
        const prev=button('上一页',()=>{--page;load();}),next=button('下一页',()=>{++page;load();});
        prev.disabled=page<=1;next.disabled=page>=pages;pager.append(prev,make('span',page+' / '+pages),next);
      }
      callsList.replaceChildren(...(calls.items.length?calls.items.map(c=>{
        const el=make('div','','comm-call');el.append(make('strong',c.number||'未知号码'),make('small',at(c.received_at),'muted'));return el;
      }):[make('p','暂无来电记录','muted')]));
      renderBark(info.bark);
      const ask=button('向 10086 查询',()=>update(async()=>{
        if(confirm('用当前 SIM 向 10086 发送一条 CXLL？')) await api('/quota/query',{});
      }));
      const auto=make('input');auto.type='checkbox';auto.disabled=!info.query.verified;auto.checked=!!info.query.daily;
      auto.onchange=()=>update(()=>api('/quota/daily',{enabled:auto.checked}));
      const label=make('label','每日自动查询');label.append(auto);
      const scope=info.balance?.kind==='general'?'国内通用':'套餐总流量';
      const amount=info.balance ? scope+' · '+(info.balance.bytes/1024**3).toFixed(2)+' GB · '+at(info.balance.observed_at) : '暂无运营商数值';
      const state=({sending:'正在发送',waiting:'等待运营商回复',received:'已收到余量',unconfirmed:'本次提交未确认',
        link:'10086 返回了查询链接，请登录中国移动查看。',
        unrecognized:'10086 未识别本次查询，请登录中国移动查看。',
        timeout:'本次查询未收到可读取的余量。'})[info.query.result];
      quota.replaceChildren(make('strong',amount),ask,label);
      if(state)quota.append(make('small',state,'muted'));
      if(!info.balance || ['link','unrecognized','timeout'].includes(info.query.result)){
        const portal=make('a','打开官方余量查询','btn');
        portal.href='https://shop.10086.cn/i/?f=packremainqry';
        portal.target='_blank';portal.rel='noopener noreferrer';
        quota.append(portal);
      }
    }catch(e){if(gen===sequence){hint(e.message||'暂时无法读取');unlocked=false;content.hidden=true;selected='';selectedVersion++;detail.replaceChildren();}}
  }
  search.oninput=()=>{page=1;clearTimeout(timer);timer=setTimeout(()=>load(),250);};
  function activate(pageName){
    active=pageName==='communication' && !document.hidden;
    if(active)load();else{++sequence;selectedVersion++;}
  }
  document.addEventListener('jz:page',e=>activate(e.detail.page));
  document.addEventListener('visibilitychange',()=>activate(location.hash.slice(1)));
  setInterval(()=>{if(active && unlocked)load();},15000);
  activate(location.hash.slice(1));
})();
