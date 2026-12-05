(() => {
  "use strict";
  const sites = {
    GPT: "https://chatgpt.com/robots.txt", GitHub: "https://github.com/robots.txt",
    Google: "https://www.google.com/generate_204", Apple: "https://www.apple.com/",
    YouTube: "https://www.youtube.com/generate_204"
  };
  let data, view, group = "", target = "GPT", custom = "", timer, tick = 0;
  let visible = false, fetching = false, note = "", submitting = false, signature = "";
  const root = () => document.getElementById("proxy-extra");
  function el(tag, text, css) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (css) node.className = css;
    return node;
  }
  function button(label, handler, css) {
    const node = el("button", label, css || "px-btn");
    node.type = "button";
    node.addEventListener("click", handler);
    node.disabled = submitting || data?.job?.state === "running";
    return node;
  }
  function select(items, value, label, change) {
    const input = el("select");
    input.setAttribute("aria-label", label);
    for (const [id, title] of items) {
      const opt = el("option",title); opt.value=id; input.append(opt);
    }
    input.value = value;
    input.onchange = () => change(input.value);
    return input;
  }
  const chosenTarget = () => target === "自定义" ? custom.trim() : sites[target];
  async function action(values) {
    if (submitting || data?.job?.state === "running") return;
    if (values.action === "delay" && !/^https:\/\//i.test(values.target || "")) {
      note = "请输入完整的 HTTPS 地址"; render(); return;
    }
    submitting = true; note = ""; render();
    try {
      await window.jzApi("/api/proxy-plus", values);
    } catch (e) { note = e.message || "操作失败"; }
    finally { submitting = false; signature = ""; await refresh(); }
  }
  function allMembers(profile) {
    if (!group) return profile.nodes;
    const groups = new Map(profile.groups.map(g => [g.name,g]));
    const allowed = new Set(), seen = new Set();
    function walk(name) {
      if (seen.has(name)) return;
      seen.add(name);
      if (groups.has(name)) groups.get(name).proxies.forEach(walk);
      else allowed.add(name);
    }
    walk(group);
    return profile.nodes.filter(n => allowed.has(n.name));
  }
  function quota(card,p) {
    const q = p.quota || {};
    if (typeof q.total !== "number" || q.total <= 0) { card.append(el("small","余量未回报")); return; }
    const left = Math.max(0,q.total-(q.download||0)-(q.upload||0)), gb = n => (n/2**30).toLocaleString("zh-CN",{maximumFractionDigits:2});
    const expired=q.expire>0 && q.expire*1000<Date.now();
    card.append(el("small",(expired?"已到期 · 余量 ":"剩余 ")+gb(left)+" / "+gb(q.total)+" GB"));
    if (p.quota_updated || p.updated) card.title="余量更新于 "+new Date((p.quota_updated || p.updated)*1000).toLocaleString("zh-CN");
    const bar = el("progress"); bar.max=q.total; bar.value=left; bar.setAttribute("aria-label","剩余流量"); card.append(bar);
  }
  function importForm() {
    const popup = el("dialog",undefined,"px-dialog");
    const form = el("form"); const heading=el("h3","导入 Clash 订阅");
    const name = el("input"), url = el("input");
    name.placeholder="订阅名称"; name.required=true; name.maxLength=80; name.setAttribute("aria-label","订阅名称");
    url.type="url"; url.placeholder="HTTPS 订阅链接"; url.autocomplete="off"; url.required=true; url.setAttribute("aria-label","订阅链接");
    const actions=el("div",undefined,"px-tools");
    const save=el("button","导入","px-btn"); save.type="submit";
    actions.append(button("取消",()=>popup.close()),save); form.append(heading,name,url,actions);popup.append(form);
    form.onsubmit=async e=>{e.preventDefault();popup.close();await action({action:"import",name:name.value,url:url.value});};
    popup.addEventListener("close",()=>popup.remove(),{once:true});document.body.append(popup);popup.showModal();name.focus();
  }
  function render() {
    const wrap=root(); if (!wrap || !data) return;
    const profiles=data.profiles||[];
    if (!profiles.length) {
      wrap.replaceChildren(el("p","尚未载入本机订阅"),button("导入订阅",importForm));
      return;
    }
    const p=profiles.find(x=>x.id===view)||profiles.find(x=>x.id===data.active)||profiles[0];view=p.id;
    if (!p.groups.some(g=>g.name===group)) group="";
    const layout=el("section",undefined,"px-layout"), side=el("aside",undefined,"px-aside"), main=el("div",undefined,"px-main");
    const active=profiles.find(x=>x.id===data.active);
    side.append(el("h3","当前节点"),el("strong",active?.selected||"—","px-current"));
    if(data.routing==="rule-direct")side.append(el("small","规则分流 · 默认直连"));
    side.append(el("h3","Clash 订阅"));
    for (const item of profiles) {
      const selected=item.id===data.active;
      const card=el("div",undefined,"px-source"+(selected?" px-selected":""));
      const choose=button("",()=>{view=item.id;group="";render();if (!selected) action({action:"switch",profile:item.id});},"px-choice");
      const title=el("strong",item.name);choose.append(title);choose.setAttribute("aria-pressed",String(selected));
      quota(choose,item);
      const update=button("",()=>action({action:"update",profile:item.id}),"px-icon");update.title="刷新订阅";update.setAttribute("aria-label","刷新 "+item.name);
      update.innerHTML='<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 7v5h-5"/><path d="M19.4 12a7.5 7.5 0 1 0-1.8 4.7"/></svg>';
      card.append(choose,update);side.append(card);
    }
    const ops=el("div",undefined,"px-tools");
    ops.append(button("导入订阅",importForm)); if(data.previous) ops.append(button("回退",()=>action({action:"rollback"})));
    side.append(ops);
    const head=el("header",undefined,"px-tools");head.append(el("h3",p.name+" · 代理节点"),select([["","全部节点"],...p.groups.map(g=>[g.name,g.name])],group,"节点组",v=>{group=v;render();}));
    const tools=el("div",undefined,"px-tools");
    tools.append(select([...Object.keys(sites),"自定义"].map(v=>[v,v]),target,"测速站点",v=>{target=v;render();}));
    if(target==="自定义") {
      const input=el("input");input.type="url";input.value=custom;input.placeholder="https://";input.setAttribute("aria-label","自定义测速网址");input.oninput=()=>{custom=input.value;};tools.append(input);
    }
    tools.append(button("一键测速全部节点",()=>action({action:"delay",profile:p.id,target:chosenTarget()})));
    const job=data.job||{};
    const message=note || (job.state==="running" ? (job.total ? "已测 "+job.done+" / "+job.total : "处理中…") : job.message);
    if(message) tools.append(el("span",message,"px-meta"));
    const grid=el("div",undefined,"px-grid"), cache=data.results?.[p.id];
    for(const n of allMembers(p)) {
      const current=active?.id===p.id && n.name===p.selected;
      const card=el("div",undefined,"px-node"+(current?" px-selected":""));
      const choose=button("",()=>action({action:"switch",profile:p.id,node:n.name}),"px-choice");
      choose.setAttribute("aria-pressed",String(current));choose.title=n.name;choose.append(el("strong",n.name),el("small",n.type));
      const v=cache?.target===chosenTarget()?cache.values[n.name]:undefined;
      const test=button(v===undefined?"测延迟":v===null?"重测":v+" ms",()=>action({action:"delay",profile:p.id,node:n.name,target:chosenTarget()}),"px-delay");
      card.append(choose,test);grid.append(card);
    }
    main.append(head,tools,grid);layout.append(side,main);
    const offset=wrap.querySelector(".px-grid")?.scrollTop||0;wrap.replaceChildren(layout);grid.scrollTop=offset;
  }
  async function refresh() {
    clearTimeout(timer);
    if(fetching||!visible||document.hidden||!root()||!window.jzApi) return;
    fetching=true;const version=++tick;
    try {
      const d=await window.jzApi("/api/proxy-plus");
      if(version!==tick||!visible)return;
      const s=JSON.stringify(d);
      data=d;
      if(s!==signature){signature=s;render();}
    } catch(e){note=e.message||"读取订阅失败";if(data)render();else root().textContent=note;}
    finally {fetching=false;if(visible&&!document.hidden)timer=setTimeout(refresh,data?.job?.state==="running"?900:8000);}
  }
  function enter(page){visible=page==="proxy";clearTimeout(timer);if(visible)refresh();}
  document.addEventListener("jz:page",e=>enter(e.detail.page));
  document.addEventListener("visibilitychange",()=>{if(visible)refresh();});
  function init(){enter(location.hash.replace(/^#\/?/,""));}
  window.addEventListener("hashchange",init);
  if(document.readyState==="loading")document.addEventListener("DOMContentLoaded",init);else init();
})();
