// The page around a site. The frame holds a document the household's agent
// wrote; it can do one thing, which is post a message here. This file is
// everything such a message can cause:
//
//   site:call  -> POST to this site's own call address, which runs one
//                 statement a person approved, as whoever is signed in
//   site:open  -> ask the visitor, showing the address, then open a new tab
//
// Nothing from the frame is ever put into this page as markup, and nothing
// here reads a cookie: the session cookie is HttpOnly and the browser sends
// it with the POST.
(() => {
  "use strict";
  const frame = document.getElementById("site");
  const callUrl = document.body.dataset.call;
  const preview = document.body.dataset.preview === "1";
  const MAX_IN_FLIGHT = 6;
  const MAX_QUEUED = 60;
  const CHANGE_EVERY_MS = 30000;
  let inFlight = 0;
  const queue = [];

  const reply = (message) => {
    // The frame has no origin to name, so "*" it is. What stops this reaching
    // another site is that the frame cannot be navigated to one: this page's
    // frame-src allows only this app's own address.
    if (frame.contentWindow) frame.contentWindow.postMessage(message, "*");
  };

  const send = async (id, name, args) => {
    let out;
    try {
      const response = await fetch(callUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Site-Call": "1" },
        body: JSON.stringify({ name, args }),
        credentials: "same-origin",
        cache: "no-store",
      });
      out = await response.json();
    } catch (err) {
      out = { ok: false, error: "unreachable" };
    }
    if (out && out.ok) {
      const wrote = Object.prototype.hasOwnProperty.call(out, "changed");
      reply({ type: "site:result", id, ok: true, value: wrote ? { changed: out.changed } : out.rows });
      if (wrote) reply({ type: "site:change" });
    } else {
      const error = (out && out.error) || "failed";
      reply({ type: "site:result", id, ok: false, error, state: out && out.state });
      if (error === "sign_in" && !preview) location.reload();
    }
  };

  const pump = () => {
    while (inFlight < MAX_IN_FLIGHT && queue.length) {
      const job = queue.shift();
      inFlight += 1;
      send(job.id, job.name, job.args).finally(() => {
        inFlight -= 1;
        pump();
      });
    }
  };

  const leave = document.getElementById("leave");
  const leaveUrl = document.getElementById("leave-url");
  let pendingUrl = null;
  leave.addEventListener("close", () => {
    if (leave.returnValue === "yes" && pendingUrl) {
      window.open(pendingUrl, "_blank", "noopener,noreferrer");
    }
    pendingUrl = null;
  });
  const askToOpen = (raw) => {
    let url;
    try {
      url = new URL(String(raw));
    } catch (err) {
      return;
    }
    if (url.protocol !== "https:" && url.protocol !== "http:") return;
    if (leave.open) return;
    pendingUrl = url.href;
    leaveUrl.textContent = url.href;
    leave.returnValue = "no";
    leave.showModal();
  };

  addEventListener("message", (event) => {
    if (event.source !== frame.contentWindow) return;
    const m = event.data;
    if (!m || typeof m !== "object") return;
    if (m.type === "site:open") {
      askToOpen(m.url);
      return;
    }
    if (m.type !== "site:call") return;
    const id = m.id;
    if (typeof id !== "number" || typeof m.name !== "string" || m.name.length > 40) return;
    const args = m.args && typeof m.args === "object" && !Array.isArray(m.args) ? m.args : {};
    if (queue.length >= MAX_QUEUED) {
      reply({ type: "site:result", id, ok: false, error: "too_many" });
      return;
    }
    queue.push({ id, name: m.name, args });
    pump();
  });

  // Other people change the same rows. A page that listens is told to look
  // again when the visitor comes back to the tab, and now and then while it
  // is in front of them.
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") reply({ type: "site:change" });
  });
  setInterval(() => {
    if (document.visibilityState === "visible") reply({ type: "site:change" });
  }, CHANGE_EVERY_MS);
})();
