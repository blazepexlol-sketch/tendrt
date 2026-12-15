(() => {
  const events = document.querySelector("#search-log-events");
  const table = document.querySelector("#search-log-table");
  const state = document.querySelector("#search-log-state");
  const number = new URLSearchParams(location.search).get("number");
  const endpoint = number ? "/api/search-log?number=" + encodeURIComponent(number) : "/api/search-log";
  const labels = {
    started: "Поиск начат", requirements: "Чтение ТЗ", searching: "Поиск товаров",
    checking: "Проверка карточки", found: "Предложение найдено", gap: "Нужно уточнить",
    saved: "Сохранено в сканер", finished: "Поиск завершён", no_results: "Поиск завершён без предложений",
  };
  const time = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow", dateStyle: "short", timeStyle: "medium",
  });
  let latest;
  async function update() {
    try {
      const response = await fetch(endpoint, { cache: "no-store" });
      if (!response.ok) throw new Error("Сайт недоступен");
      const data = await response.json();
      const last = data.events[0]?.id ?? 0;
      if (last !== latest) {
        const rows = data.events.map(event => {
          const row = document.createElement("tr");
          row.insertCell().textContent = time.format(new Date(event.created));
          const link = document.createElement("a");
          link.href = "/notice/" + encodeURIComponent(event.number);
          link.textContent = event.number;
          row.insertCell().append(link);
          row.insertCell().textContent = event.position || "—";
          row.insertCell().textContent = labels[event.stage] || event.stage;
          row.insertCell().textContent = event.note;
          return row;
        });
        events.replaceChildren(...rows);
        latest = last;
      }
      table.hidden = !data.events.length;
      state.textContent = data.events.length ? "Обновляется автоматически · московское время"
        : "Пока нет событий поиска Codex. Они появятся после начала подбора.";
    } catch {
      state.textContent = "Журнал временно недоступен. Повторяю проверку.";
    }
  }
  update();
  window.setInterval(update, 3500);
})();
