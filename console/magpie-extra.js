(() => {
  const root = document.getElementById("magpie-extra");
  if (!root) return;
  const address = "http://192.0.2.10:18772/";
  let frame;
  function show() {
    if (frame) return;
    frame = document.createElement("iframe");
    frame.title = "树莓派 Magpie 看板";
    frame.src = address;
    frame.className = "magpie-dashboard-frame";
    frame.setAttribute("width", "100%");
    frame.setAttribute("height", "680");
    frame.setAttribute("frameborder", "0");
    const link = document.createElement("a");
    link.href = address;
    link.target = "_blank";
    link.rel = "noopener noreferrer";
    link.textContent = "在受信 Mac 打开完整看板";
    root.replaceChildren(link, frame);
  }
  document.addEventListener("jz:page", (event) => {
    if (event.detail.page === "magpie") show();
    else if (frame) {root.replaceChildren(); frame = null;}
  });
  if (location.hash === "#magpie") show();
})();
