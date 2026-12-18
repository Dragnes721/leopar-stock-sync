(function () {
  const CHANNEL_LABEL = {
    magaza: "Mağaza",
    ideasoft: "Web site",
    ticimax: "Web site",
    trendyol: "Trendyol",
  };

  const CURSOR_KEY = "leopar.orderAlertCursorV2";
  const INIT_KEY = "leopar.orderAlertInitV2";
  const PENDING_KEY = "leopar.orderAlertPending";

  function channelLabel(channel) {
    return CHANNEL_LABEL[channel] || channel;
  }

  function moneyText(value) {
    return `${Number(value).toLocaleString("tr-TR", {
      minimumFractionDigits: 2,
      maximumFractionDigits: 2,
    })} ₺`;
  }

  function loadPending() {
    try {
      const rows = JSON.parse(sessionStorage.getItem(PENDING_KEY) || "[]");
      return Array.isArray(rows) ? rows : [];
    } catch {
      return [];
    }
  }

  function savePending(rows) {
    sessionStorage.setItem(PENDING_KEY, JSON.stringify(rows));
  }

  function beep() {
    try {
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      if (!AudioCtx) return;
      const ctx = new AudioCtx();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.value = 880;
      gain.gain.value = 0.07;
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.16);
    } catch {
      /* ignore */
    }
  }

  function desktopNotify(title, body, tag) {
    if (!("Notification" in window) || Notification.permission !== "granted") {
      return;
    }
    try {
      const note = new Notification(title, { body, tag });
      note.onclick = () => {
        window.focus();
        note.close();
      };
    } catch {
      /* ignore */
    }
  }

  function notifyEls() {
    return {
      host: document.getElementById("nav-notify"),
      button: document.getElementById("nav-alert"),
      count: document.getElementById("nav-alert-count"),
      panel: document.getElementById("nav-alert-panel"),
    };
  }

  function panelOpen() {
    const { panel } = notifyEls();
    return Boolean(panel && !panel.hidden);
  }

  function closePanel() {
    const { host, panel } = notifyEls();
    if (panel) panel.hidden = true;
    if (host && !loadPending().length) host.hidden = true;
  }

  function renderChip() {
    const { host, button, count, panel } = notifyEls();
    if (!host || !button) return;
    const pending = loadPending();
    const open = panel && !panel.hidden;
    if (count) count.textContent = String(pending.length);
    button.hidden = pending.length === 0;
    host.hidden = pending.length === 0 && !open;
  }

  function renderPanel(events) {
    const { panel } = notifyEls();
    if (!panel) return;
    if (!events.length) {
      panel.hidden = true;
      return;
    }
    panel.innerHTML = events
      .map((event) => {
        const extra = [event.size, event.color].filter(Boolean).join(" ");
        return `
          <article class="nav-alert-item">
            <strong>${channelLabel(event.channel)}</strong>
            <span>${event.product_name}${extra ? ` · ${extra}` : ""}</span>
            <span>${event.quantity} adet · ${moneyText(event.line_total)}</span>
          </article>`;
      })
      .join("");
    panel.hidden = false;
  }

  function openAndDismiss(event) {
    if (event) event.stopPropagation();
    const { host, panel } = notifyEls();
    if (!host || !panel) return;
    if (!panel.hidden) {
      closePanel();
      return;
    }
    const pending = loadPending();
    if (!pending.length) return;
    renderPanel(pending);
    savePending([]);
    host.hidden = false;
    renderChip();
  }

  function bindUi() {
    if (window.__navAlertBound) {
      renderChip();
      return;
    }
    window.__navAlertBound = true;
    const { button, panel } = notifyEls();
    if (button) {
      button.addEventListener("click", openAndDismiss);
    }
    if (panel) {
      panel.addEventListener("click", (event) => event.stopPropagation());
    }
    document.addEventListener("click", closePanel);
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") closePanel();
    });
    renderChip();
  }

  function mergePending(incoming) {
    const pending = loadPending();
    const known = new Set(pending.map((item) => item.id));
    const added = incoming.filter((item) => item && !known.has(item.id));
    if (!added.length) return [];
    savePending(pending.concat(added));
    return added;
  }

  function startOrderAlerts(requestFn) {
    bindUi();
    let timer = 0;

    async function poll() {
      if (!requestFn) return;
      const stored = Number(sessionStorage.getItem(CURSOR_KEY) || 0);
      const payload = await requestFn(
        `/api/v1/reports/alerts?after_id=${encodeURIComponent(stored)}`,
      );
      const incoming = payload.new_events || [];
      const added = mergePending(incoming);
      const latest = Number(payload.latest_id || 0);
      const firstLoad = !sessionStorage.getItem(INIT_KEY);
      sessionStorage.setItem(INIT_KEY, "1");
      if (added.length && !firstLoad) {
        beep();
        for (const item of added) {
          desktopNotify(
            `${channelLabel(item.channel)} siparişi`,
            `${item.product_name} · ${item.quantity} adet · ${moneyText(item.line_total)}`,
            `leopar-order-${item.id}`,
          );
        }
      }
      if (latest > stored) {
        sessionStorage.setItem(CURSOR_KEY, String(latest));
      }
      renderChip();
    }

    const ready =
      "Notification" in window && Notification.permission === "default"
        ? Notification.requestPermission().catch(() => "default")
        : Promise.resolve();
    ready.finally(() => {
      poll().catch(() => {});
    });
    timer = window.setInterval(() => {
      poll().catch(() => {});
    }, 10000);
    window.addEventListener("beforeunload", () => window.clearInterval(timer));
  }

  window.startOrderAlerts = startOrderAlerts;
})();
