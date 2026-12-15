const params = new URLSearchParams(location.search);
const monitoring = document.querySelector("[data-running]") || params.get("message") === "Обновление запущено";
if (monitoring) {
  let revision = "";
  const updateStatus = async () => {
    try {
      const response = await fetch("/api/run", {cache: "no-store"});
      if (!response.ok) return;
      const {run} = await response.json();
      if (!run) return;
      if (run.state !== "working") {
        params.delete("message");
        location.replace(location.pathname + (params.size ? "?" + params : ""));
        return;
      }
      const p = run.progress;
      const stage = document.querySelector("#stage");
      const count = document.querySelector("#run-count");
      if (stage) stage.textContent = p.stage;
      if (count) count.textContent = `Обработано ${p.processed} · В работе ${Object.keys(p.active || {}).length} · ${p.per_minute || 0} закупок/мин`;
      for (const cell of document.querySelectorAll("[data-metric]")) {
        cell.textContent = p[cell.dataset.metric] ?? "—";
      }
      const active = document.querySelector("#scan-active");
      if (active) active.replaceChildren(...Object.entries(p.active || {}).map(([number, phase]) => {
        const li = document.createElement("li");
        li.textContent = `№ ${number} · ${phase}`;
        return li;
      }));
      const results = document.querySelector("#scan-results");
      const latest = [p.processed, p.updated, p.supplier_batches].join("/");
      if (results && latest !== revision && !results.contains(document.activeElement)) {
        const page = await fetch(location.href, {cache: "no-store"});
        if (page.ok) {
          const doc = new DOMParser().parseFromString(await page.text(), "text/html");
          const replacement = doc.querySelector("#scan-results");
          if (replacement) {
            results.replaceWith(replacement);
            const tabs = doc.querySelector(".category-scroll");
            if (tabs) document.querySelector(".category-scroll")?.replaceWith(tabs);
            revision = latest;
          }
        }
      }
    } finally {
      window.setTimeout(() => updateStatus().catch(() => {}), 3500);
    }
  };
  updateStatus().catch(() => {});
}

if (!monitoring && (location.pathname === "/" || location.pathname === "/sources")) {
  const watch = async () => {
    try {
      if (!document.hidden && document.activeElement === document.body) {
        const response = await fetch("/api/run", {cache: "no-store"});
        if (response.ok && (await response.json()).run?.state === "working") {
          location.reload();
          return;
        }
      }
    } finally {
      window.setTimeout(() => watch().catch(() => {}), 10000);
    }
  };
  window.setTimeout(() => watch().catch(() => {}), 10000);
}
