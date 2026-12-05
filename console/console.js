(() => {
  "use strict";

  const $ = id => document.getElementById(id);
  const show = (id, value) => { $(id).textContent = value; };
  const light = (id, active) => { $(id).dataset.live = Boolean(active); };
  const unit = (value, suffix) => Number.isFinite(value) ? value + " " + suffix : "—";
  const rate = value => Number.isFinite(value) ? value.toFixed(3) + " MB/s" : "—";
  const numberRate = value => Number.isFinite(value) ? value.toFixed(3) : "—";
  function count(value) {
    if (!Number.isFinite(value)) return "—";
    if (value < 1000000) return (value / 1000).toFixed(1) + " KB";
    if (value < 1e9) return (value / 1e6).toFixed(1) + " MB";
    return (value / 1e9).toFixed(2) + " GB";
  }

  window.jzApi = async function jzApi(path, body) {
    const options = {cache: "no-store", headers: {}};
    if (body !== undefined) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      throw new Error(error?.error?.message || (typeof error?.error === "string" && error.error) ||
        error?.message || (response.status === 403 ? "访问受到限制" : "请求失败（" + response.status + "）"));
    }
    if (response.status === 204) return null;
    const result = await response.text();
    return result ? JSON.parse(result) : null;
  };

  const pages = [...document.querySelectorAll("main > .page")];
  const nav = [...document.querySelectorAll("a.nav-item")];
  let page = "";
  function navPosition() {
    const selected = nav.find(item => item.dataset.page === page);
    if (!selected) return;
    const marker = document.querySelector(".nav-highlight");
    marker.style.width = selected.offsetWidth + "px";
    marker.style.transform = "translateX(" + selected.offsetLeft + "px)";
  }
  function navigate() {
    const hash = location.hash.slice(1);
    const target = ({messages: "communication", maintenance: "maintain"})[hash] || hash;
    const nextPage = pages.some(item => item.id === target) ? target : "network";
    if (nextPage === page) return;
    page = nextPage;
    for (const item of pages) item.hidden = item.id !== page;
    for (const tab of nav) {
      if (tab.dataset.page === page) {
        tab.setAttribute("aria-current", "page");
        document.title = "JZ07U 管理台 · " + tab.textContent;
      } else tab.removeAttribute("aria-current");
    }
    navPosition();
    window.scrollTo(0, 0);
    document.dispatchEvent(new CustomEvent("jz:page", {detail: {page}}));
    if (page === "network") layoutTopology();
    if (page === "maintain") refreshTimeline();
  }

  const pics = [
    [/ipad|tablet|平板/i, 0, 100], [/macbook|本机 Mac|laptop|notebook|笔记本/i, 50, 0],
    [/iphone|android|pixel|手机/i, 50, 100], [/工位机|本机 Windows|workstation|desktop|台式/i, 100, 0],
    [/电视|smart.?tv/i, 100, 100]
  ];
  const svgNS = "http://www.w3.org/2000/svg";
  const nodes = new Map();
  let latestClients = [], extra = {}, anim = 0, layoutID = "", viewerIp = "";
  let deviceRates = {};
  function viewerName() {
    const ua = navigator.userAgent;
    if (/iPad/i.test(ua) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)) return "本机 iPad";
    if (/iPhone/i.test(ua)) return "本机 iPhone";
    if (/Android/i.test(ua)) return "本机 Android";
    if (/Macintosh/i.test(ua)) return "本机 Mac";
    if (/Windows/i.test(ua)) return "本机 Windows";
    return "本机";
  }
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  function createNode(mac) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "device-node";
    button.innerHTML = '<span class="sprite"></span><span class="node-chip"><b></b><small></small></span>';
    button.addEventListener("click", () => {
      if (typeof window.jzDevice === "function") window.jzDevice(mac);
      else document.dispatchEvent(new CustomEvent("jz:device", {detail: {mac}}));
    });
    const label = document.createElement("small");
    label.className = "wire-label";
    $("topology-clients").append(label, button);
    const links = ["link", "flow", "flow upload"].map(className => {
      const path = document.createElementNS(svgNS, "path");
      path.setAttribute("class", className);
      $("topology-links").append(path);
      return path;
    });
    return {button, label, links, x: null, y: null};
  }
  function renderNodeRate(mac, node) {
    const [down, up] = deviceRates[mac] || [];
    const label = Number.isFinite(down) || Number.isFinite(up) ?
      "↓ " + numberRate(down) + "  ↑ " + numberRate(up) + " MB/s" : "";
    if (node.label.textContent !== label) node.label.textContent = label;
    node.links[1].classList.toggle("inactive", !(down > 0));
    node.links[2].classList.toggle("inactive", !(up > 0));
  }
  function renderRates(data) {
    show("down", rate(data.down_mb_s));
    show("up", rate(data.up_mb_s));
    deviceRates = data.devices || {};
    for (const [mac, node] of nodes) renderNodeRate(mac, node);
    document.dispatchEvent(new CustomEvent("jz:device-rates", {detail:deviceRates}));
  }
  function renderNodes() {
    const keep = new Set();
    for (const client of latestClients || []) {
      const mac = client.mac;
      keep.add(mac);
      if (!nodes.has(mac)) nodes.set(mac, createNode(mac));
      const node = nodes.get(mac);
      const info = extra.devices?.[mac] || {};
      const ip = client.ip || info.ip;
      const name = info.name || client.name || (viewerIp && ip === viewerIp ? viewerName() : "设备 " + mac.slice(-5));
      node.button.title = name + (ip ? " · " + ip : "") + " · 设备详情";
      node.button.querySelector("b").textContent = name;
      node.button.querySelector("small").textContent = ip || "地址待读取";
      const art = pics.find(([pattern]) => pattern.test(name));
      const sprite = node.button.querySelector(".sprite");
      sprite.classList.toggle("unknown", !art);
      if (art) {
        sprite.style.setProperty("--art-x", art[1] + "%");
        sprite.style.setProperty("--art-y", art[2] + "%");
        sprite.replaceChildren();
      } else if (!sprite.firstChild) {
        sprite.innerHTML = '<svg class="ico" aria-hidden="true"><use href="#i-wifi"></use></svg>';
      }
      renderNodeRate(mac, node);
    }
    for (const [mac, node] of nodes) {
      if (keep.has(mac)) continue;
      nodes.delete(mac);
      node.links.forEach(path => path.remove());
      node.label.remove();
      if (reduce.matches) node.button.remove();
      else {
        node.button.disabled = true;
        node.button.animate([{opacity: 1}, {opacity: 0}], {duration: 160})
          .finished.then(() => node.button.remove());
      }
    }
    layoutTopology();
  }

  function layoutTopology() {
    if (page !== "network") return;
    const stage = $("topology-stage");
    const w = stage.clientWidth, n = nodes.size;
    if (!w) return;
    const grid = n > 8 || (n > 5 && w < 420);
    const columns = Math.max(2, Math.floor(w / 125));
    const rows = Math.ceil(n / columns);
    if (grid) {
      const tallest = Math.max(stage.querySelector(".topology-hub").offsetHeight,
        ...Array.from(nodes.values(), node => node.button.offsetHeight));
      stage.style.minHeight = Math.max(350, (rows + 1) * (tallest + 14)) + "px";
    } else {
      stage.style.minHeight = "";
    }
    const h = stage.clientHeight;
    const entries = [...nodes].sort(([a], [b]) => a.localeCompare(b));
    entries.forEach(([, node]) => {
      node.label.hidden = grid || w < 530 || n > 6;
    });
    const id = [w,h,...entries.map(([mac]) => mac)].join("|");
    if (layoutID === id) return;
    layoutID = id;
    cancelAnimationFrame(anim);
    const cx = w / 2, cy = h / 2;
    const topRows = Math.ceil(rows / 2);
    const hubY = grid ? (topRows + .5) * h / (rows + 1) : cy;
    stage.querySelector(".topology-hub").style.top = hubY + "px";
    const tracks = entries.map(([,node],i) => {
      const angle = (n < 3 ? Math.PI : -Math.PI/2) + i*2*Math.PI/n;
      const row = Math.floor(i / columns);
      const countInRow = Math.min(columns, n-row*columns);
      const x = grid ? (i%columns+.5)*w/countInRow : cx + (cx - Math.min(71, w*.16))*Math.cos(angle);
      const y = grid ? (row + (row >= topRows ? 1 : 0) + .5)*h/(rows+1) : cy + (cy-55)*Math.sin(angle);
      return {node, x, y, startX: node.x ?? cx, startY: node.y ?? hubY};
    });
    const start = performance.now();
    function frame(now) {
      const t = reduce.matches ? 1 : Math.min(1, (now-start)/340);
      const ease = 1-Math.pow(1-t,3);
      for (const {node,x,y,startX,startY} of tracks) {
        node.x = startX + (x-startX)*ease; node.y = startY + (y-startY)*ease;
        node.button.style.transform = 'translate('+node.x+'px,'+node.y+'px) translate(-50%,-50%)';
        const dx = node.x-cx, dy = node.y-hubY;
        const path = 'M '+cx+' '+hubY+' C '+(cx+dx*.55)+' '+hubY+' '+(node.x-dx*.38)+' '+node.y+' '+node.x+' '+node.y;
        node.links.forEach(link => link.setAttribute("d", path));
        node.label.style.left = (cx+dx*.53) + "px";
        node.label.style.top = (hubY+dy*.5-5) + "px";
      }
      if (t<1) anim = requestAnimationFrame(frame);
    }
    anim = requestAnimationFrame(frame);
  }
  new ResizeObserver(layoutTopology).observe($("topology-stage"));

  const charges = {Charging:"正在充电",Full:"已充满",Discharging:"电池供电","Not charging":"已接电源"};
  function render({battery,wifi,cellular,system,proxy,viewer_ip}) {
    viewerIp = viewer_ip || "";
    renderProxy(proxy);
    show("status","JZ07U 在线");light("status-dot",true);
    show("battery",unit(battery.percent,"%"));
    show("charging",charges[battery.status] || (battery.usb_online ? "已接电源" : "—"));
    show("battery-temp",unit(battery.temperature_c,"°C"));
    show("soc",unit(system.soc_c,"°C"));show("maint-soc",unit(system.soc_c,"°C"));
    show("cpu",unit(system.cpu_percent,"%"));
    show("ram",Number.isFinite(system.memory_used_mib) ? system.memory_used_mib + " / " + system.memory_total_mib+" MiB" : "—");
    show("maint-ram",$("ram").textContent);
    const minutes = Math.floor(system.uptime_s/60);
    show("uptime",Number.isFinite(minutes) ? Math.floor(minutes/60) + " 小时 " + minutes%60 + " 分" : "—");
    show("cell",cellular.online ? "已联网":"未联网");light("cell-dot",cellular.online);
    show("downloaded",count(cellular.down_bytes));show("uploaded",count(cellular.up_bytes));
    show("total",count(Number.isFinite(cellular.down_bytes) && Number.isFinite(cellular.up_bytes) ? cellular.down_bytes+cellular.up_bytes : null));
    show("traffic-status",({pending:"累计暂未写入存储",unavailable:"蜂窝计数暂不可读"})[cellular.traffic_status] || "");
    show("ssid",wifi.name || "Wi-Fi 热点");show("top-wifi",wifi.name || "—");show("maint-wifi",wifi.name || "—");
    show("channel",wifi.channel ? "2.4 GHz · 信道 "+wifi.channel : "—");
    show("clients-count",Array.isArray(wifi.clients) ? wifi.clients.length+" 台在线":"设备采样暂不可读");
    latestClients = wifi.clients;
    $("clients-empty").hidden = Boolean(latestClients?.length);
    show("clients-empty",Array.isArray(latestClients) ? "暂无设备连接" : "设备列表暂不可读");
    renderNodes();
  }
  let proxySignature = "";
  function renderProxy(data) {
    if (!data) return;
    const signature = JSON.stringify(data);
    if (signature===proxySignature) return;
    proxySignature = signature;
    show("proxy-status",data.detail);
    show("top-proxy",data.active?"代理已开启":data.enabled?"探测中":"直连");
    show("maint-proxy",data.detail);
    const controls=$("proxy-controls"); controls.replaceChildren();
    function toggle(label, action, enabled) {
      const line=document.createElement("label"), box=document.createElement("input");
      box.type="checkbox";box.checked=enabled;
      box.addEventListener("change",async()=>{
        box.disabled=true;
        try {
          await window.jzApi("/api/proxy",{action,value:box.checked});
          proxySignature=""; await refresh();
        } catch(error) {
          box.checked=!box.checked;show("proxy-status",error.message);
        } finally {box.disabled=false;}
      });
      line.append(document.createTextNode(label),box);controls.append(line);
    }
    toggle("代理总开关","enabled",data.enabled);
    for (const [mac,item] of Object.entries(data.devices)) {
      toggle((item.name || "设备 "+mac.slice(-5))+" · "+item.ip,mac,item.proxy);
    }
  }
  let maintenanceTicket=0;
  async function refreshTimeline() {
    const ticket=++maintenanceTicket;
    const period=$("event-period").value;
    try {
      const data=await window.jzApi("/api/maintenance?hours="+period);
      if(ticket!==maintenanceTicket) return;
      const rows=(data.events || []).map(event=>{
        const item=document.createElement("li"), when=document.createElement("time"), text=document.createElement("div");
        const title=document.createElement("b"),detail=document.createElement("small");
        const date=new Date(event.time*1000);
        when.textContent=event.time && Number.isFinite(date.getTime()) ? date.toLocaleString("zh-CN",{timeZone:"Asia/Shanghai",month:"2-digit",day:"2-digit",hour:"2-digit",minute:"2-digit"}) : Number.isFinite(event.tick) ? "启动后 " + Math.floor(event.tick/60) + " 分" : "待校时";
        title.textContent=event.title;detail.textContent=event.detail || "";
        text.append(title,detail);item.append(when,text);return item;
      });
      $("timeline").replaceChildren(...rows);
      show("timeline-status",rows.length ? (data.clock?.synced === false ? "设备待校时，按启动后时长显示" : "") : "所选时段暂无事件");
    } catch(error) {if(ticket===maintenanceTicket) show("timeline-status","时间线读取失败 · "+error.message);}
  }
  let next, running=false;
  let rateTimer, ratePending = false;
  const ratesVisible = () => page === "network" && !document.hidden;
  const rateTimeout = location.port === "18773" ? 5000 : 2000;
  async function refreshRates() {
    clearTimeout(rateTimer);
    if (!ratesVisible() || ratePending) return;
    const started = performance.now();
    ratePending = true;
    try {
      const response = await fetch("/api/cellular-rate?devices=1", {cache:"no-store", signal:AbortSignal.timeout(rateTimeout)});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (ratesVisible()) renderRates(data);
    } catch {
      if (ratesVisible()) renderRates({});
    } finally {
      ratePending = false;
      if (ratesVisible()) rateTimer = setTimeout(refreshRates, Math.max(500, 2000 - (performance.now() - started)));
    }
  }
  async function refresh() {
    clearTimeout(next);
    if(document.hidden || running) return;
    running=true;
    try {
      const response=await fetch("/api/status",{cache:"no-store",signal:AbortSignal.timeout(5000)});
      if(!response.ok) throw new Error();
      render(await response.json());
      if(page==="maintain") refreshTimeline();
    } catch {
      show("status","连接中断 · 上次读数"); light("status-dot",false);
    } finally {
      running=false;
      if(!document.hidden) next=setTimeout(refresh,10000);
    }
  }
  document.addEventListener("jz:network",event=>{
    extra=event.detail || {};
    show("latency",unit(extra.latency_ms,"ms"));
    const dbm = extra.radio?.dbm;
    show("signal",unit(dbm,"dBm"));
    $("signal-bars").dataset.level = Number.isFinite(dbm) ? 1 + Number(dbm >= -103) + Number(dbm >= -93) + Number(dbm >= -83) : 0;
    show("carrier",extra.radio?.operator || "蜂窝网络");
    renderNodes();
  });
  document.addEventListener("visibilitychange",refresh);
  document.addEventListener("visibilitychange",refreshRates);
  document.addEventListener("jz:page",refreshRates);
  $("event-period").addEventListener("change",refreshTimeline);
  window.addEventListener("resize",navPosition);
  document.addEventListener("click", event => {
    const link = event.target.closest(".tabs a, .site-header a");
    if (!link || event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (location.hash !== link.hash) history.pushState(null, "", link.hash);
    navigate();
  });
  window.addEventListener("popstate", navigate);
  window.addEventListener("hashchange",navigate);
  document.addEventListener("DOMContentLoaded",()=>{navigate();refresh();});
})();
