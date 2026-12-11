// Shared side panel (hamburger drawer) for the control screen pages.
// Shell.init({onSelectRun, page}) → builds the drawer; Shell.setCurrent(runId); Shell.refreshRuns().
(function () {
  const ENDED = ["done", "failed", "stopped"];
  let current = null, onSelect = null, page = "live";

  function el(tag, attrs = {}, ...children) {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v; else if (k.startsWith("on")) n.addEventListener(k.slice(2), v); else n.setAttribute(k, v);
    }
    for (const c of children) n.append(c instanceof Node ? c : document.createTextNode(String(c ?? "")));
    return n;
  }

  function open(yes) {
    document.getElementById("drawer").classList.toggle("open", yes);
    document.getElementById("backdrop").hidden = !yes;
    document.getElementById("menu-btn").setAttribute("aria-expanded", String(yes));
  }

  function build() {
    const drawer = el("aside", {id: "drawer", class: "drawer", "aria-label": "Menu"},
      el("header", {}, el("b", {}, "Factory"), el("button", {onclick: () => open(false), "aria-label": "Close menu"}, "✕")),
      el("nav", {},
        el("a", {href: "/#live", "data-page": "live"}, "Live view"),
        el("a", {href: "/#new", "data-page": "new"}, "New run"),
        el("a", {href: "/report", id: "nav-report", "data-page": "report"}, "Run report"),
        el("a", {href: "/#models", "data-page": "models"}, "Models")),
      el("h2", {}, "Runs"),
      el("div", {class: "run-list", id: "run-list"}, el("p", {class: "muted"}, "loading…")));
    const backdrop = el("div", {id: "backdrop", class: "backdrop", hidden: "", onclick: () => open(false)});
    document.body.prepend(backdrop, drawer);
    document.getElementById("menu-btn").addEventListener("click", () => open(!drawer.classList.contains("open")));
    document.addEventListener("keydown", e => { if (e.key === "Escape") open(false); });
    drawer.querySelectorAll("nav a").forEach(a => a.addEventListener("click", () => open(false)));
  }

  function markNav() {
    document.querySelectorAll("#drawer nav a").forEach(a => a.classList.toggle("active", a.dataset.page === page));
    const report = document.getElementById("nav-report");
    report.href = current ? "/report?run=" + encodeURIComponent(current) : "/report";
  }

  async function refreshRuns() {
    const data = await fetch("/api/runs").then(r => r.json());
    if (!current) current = data.default;
    const list = document.getElementById("run-list");
    list.replaceChildren(...(data.runs.length ? data.runs.map(r => {
      const status = ENDED.includes(r.phase) ? r.phase : "running";
      const btn = el("button", {class: "run-item" + (r.run_id === current ? " current" : "")},
        el("span", {class: "id"}, r.run_id),
        el("span", {class: "meta"}, el("span", {class: "badge " + status}, r.phase), new Date(r.started_at).toLocaleString()));
      btn.addEventListener("click", () => {
        open(false);
        if (onSelect) onSelect(r.run_id); else location.href = "/?run=" + encodeURIComponent(r.run_id) + "#live";
      });
      return btn;
    }) : [el("p", {class: "muted"}, "No runs yet. Start one with New run.")]));
    markNav();
    return data;
  }

  window.Shell = {
    el,
    init(opts = {}) { onSelect = opts.onSelectRun || null; page = opts.page || "live"; current = opts.current || null; build(); markNav(); return refreshRuns(); },
    setCurrent(run) { current = run; refreshRuns(); },
    setPage(p) { page = p; markNav(); },
    refreshRuns,
    get current() { return current; },
  };
})();
