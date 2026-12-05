(() => {
  const pane = document.querySelector('.pi-management');
  if (!pane) return;
  const heading = document.getElementById('pi-entry');
  const placeholder = document.getElementById('pi-entry-status');
  const url = new URL(heading.querySelector('a').href);
  let frame, visible, reached = false, fallback;
  function tellFrame() {
    frame?.contentWindow?.postMessage({type:'jz:pi-visible',visible},url.origin);
  }
  function show(active) {
    visible = active;
    if (!frame && visible) {
      frame = document.createElement('iframe');
      frame.title = '树莓派管理';
      frame.addEventListener('load',tellFrame);
      frame.src = url.href;
      pane.append(frame);
      fallback = setTimeout(() => {
        if (!reached) placeholder.textContent = '暂时无法连接。可在已连接 Tailscale 的受信 Mac 上独立打开。';
      },7000);
    }
    tellFrame();
  }
  addEventListener('message',event => {
    if (event.origin !== url.origin || event.source !== frame?.contentWindow || event.data?.type !== 'jz:pi-height') return;
    const height = event.data.height;
    if (!Number.isFinite(height) || height < 100 || height > 1200) return;
    clearTimeout(fallback);
    reached = true;
    frame.style.height = height + 'px';
    pane.dataset.ready = 'true';
    heading.hidden = true;
    placeholder.hidden = true;
  });
  document.addEventListener('jz:page',event => show(event.detail.page === 'maintain'));
  show(!document.querySelector('#maintain').hidden);
})();
