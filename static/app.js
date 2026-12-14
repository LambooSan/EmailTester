"use strict";

/** Собирает тело запроса из полей формы. */
function collect() {
  const val = (id) => document.getElementById(id).value;
  return {
    smtp: {
      host: val("host"),
      port: val("port"),
      username: val("username"),
      password: val("password"),
      security: val("security"),
      timeout: val("timeout"),
      local_hostname: val("local_hostname"),
    },
    mail: {
      from_display: val("from_display"),
      from_address: val("from_address"),
      sender_address: val("sender_address"),
      to: val("to"),
      cc: val("cc"),
      subject: val("subject"),
      body: val("body"),
      html: document.getElementById("html").checked,
      reply_to: val("reply_to"),
      return_path: val("return_path"),
      message_id_domain: val("message_id_domain"),
      extra_headers: val("extra_headers"),
      attachments: val("attachments"),
    },
  };
}

function setStatus(text, kind) {
  const el = document.getElementById("status");
  el.textContent = text || "";
  el.className = "status" + (kind ? " " + kind : "");
}

function setBusy(busy) {
  for (const id of ["btn-preview", "btn-dryrun", "btn-send", "btn-save", "btn-clear"]) {
    document.getElementById(id).disabled = busy;
  }
}

function post(url, body) {
  return fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  }).then(async (resp) => {
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  });
}

function renderResult(data) {
  const ok = !!data.ok;
  const status = document.getElementById("res-status");
  status.textContent = ok ? (data.dry_run ? "dry-run: собрано" : "отправлено") : "ошибка";
  status.className = ok ? "ok-text" : "fail-text";

  document.getElementById("res-from").textContent = data.envelope_from || "—";
  document.getElementById("res-to").textContent = (data.envelope_to || []).join(", ") || "—";
  document.getElementById("res-msgid").textContent = data.message_id || "—";
  const attach = document.getElementById("res-attachments");
  const names = data.attachments || [];
  attach.textContent = names.length ? names.join(", ") : "нет (письмо без вложений)";
  document.getElementById("res-server").textContent = data.server_response || "—";
  document.getElementById("res-error").textContent = data.error || "—";

  const transcript = document.getElementById("res-transcript");
  transcript.textContent = (data.transcript || []).join("\n") || "—";

  const tbody = document.querySelector("#res-headers tbody");
  tbody.textContent = "";
  const headers = data.headers || {};
  // Имя «headerNames», а не «names»: в этой же функции выше уже объявлен
  // ``const names`` для вложений, а два ``const`` с одним именем на уровне
  // функции — SyntaxError, из-за которой не парсится весь файл и умирает UI.
  const headerNames = Object.keys(headers);
  if (!headerNames.length) {
    const tr = document.createElement("tr");
    tr.appendChild(document.createTextNode("—"));
    tbody.appendChild(tr);
  } else {
    for (const name of headerNames) {
      const tr = document.createElement("tr");
      const key = document.createElement("td");
      key.textContent = name;
      const value = document.createElement("td");
      value.textContent = headers[name];
      tr.appendChild(key);
      tr.appendChild(value);
      tbody.appendChild(tr);
    }
  }

  document.getElementById("res-raw").textContent = data.raw || "—";
}

function renderLog(entries) {
  const tbody = document.getElementById("log-body");
  tbody.textContent = "";
  if (!entries || !entries.length) {
    const tr = document.createElement("tr");
    const td = document.createElement("td");
    td.colSpan = 7;
    td.textContent = "Журнал пуст.";
    tr.appendChild(td);
    tbody.appendChild(tr);
    return;
  }
  for (const entry of entries) {
    const tr = document.createElement("tr");
    const cells = [
      entry.sent_at || "—",
      entry.ok ? (entry.dry_run ? "dry-run" : "ok") : "fail",
      (entry.headers && entry.headers.From) || "—",
      (entry.envelope_to || []).join(", ") || "—",
      entry.envelope_from || "—",
      (entry.attachments && entry.attachments.length)
        ? entry.attachments.join(", ")
        : "—",
      entry.error || entry.server_response || "—",
    ];
    cells.forEach((text, index) => {
      const td = document.createElement("td");
      td.textContent = text;
      if (index === 1) {
        td.className = entry.ok ? "ok-text" : "fail-text";
      }
      tr.appendChild(td);
    });
    tbody.appendChild(tr);
  }
}

async function runSend(dryRun) {
  const payload = collect();
  payload.dry_run = dryRun;
  setBusy(true);
  setStatus(dryRun ? "Собираю письмо…" : "Отправляю…");
  try {
    const data = await post("/api/send", payload);
    renderResult(data);
    renderLog(data.entries);
    setStatus(
      data.ok ? (dryRun ? "Письмо собрано" : "Письмо отправлено") : data.error,
      data.ok ? "ok" : "fail",
    );
  } catch (err) {
    setStatus(err.message, "fail");
  } finally {
    setBusy(false);
  }
}

async function runPreview() {
  setBusy(true);
  setStatus("Собираю письмо…");
  try {
    const data = await post("/api/preview", { mail: collect().mail });
    const status = document.getElementById("res-status");
    status.textContent = "предпросмотр";
    status.className = "";
    document.getElementById("res-from").textContent = data.envelope_from || "—";
    document.getElementById("res-to").textContent = (data.envelope_to || []).join(", ") || "—";
    document.getElementById("res-attachments").textContent =
      (data.attachments && data.attachments.length)
        ? data.attachments.join(", ")
        : "нет (письмо без вложений)";
    document.getElementById("res-raw").textContent = data.raw || "—";
    setStatus(
      (data.content_type || "").startsWith("multipart/")
        ? `Предпросмотр готов: ${data.content_type}`
        : `Предпросмотр готов: ${data.content_type || "одиночное письмо"}`,
      "ok",
    );
  } catch (err) {
    setStatus(err.message, "fail");
  } finally {
    setBusy(false);
  }
}

async function runSave() {
  setBusy(true);
  setStatus("Сохраняю профиль…");
  try {
    await post("/api/config", collect());
    setStatus("Профиль сохранён в config.json", "ok");
  } catch (err) {
    setStatus(err.message, "fail");
  } finally {
    setBusy(false);
  }
}

async function runClearLog() {
  setBusy(true);
  try {
    const data = await post("/api/log/clear");
    renderLog(data.entries);
    setStatus("Журнал очищен", "ok");
  } catch (err) {
    setStatus(err.message, "fail");
  } finally {
    setBusy(false);
  }
}

/** Состояние локальной SMTP-заглушки. */
async function refreshSmtpState() {
  const el = document.getElementById("smtp-state");
  let data;
  try {
    data = await fetch("/api/smtp").then((resp) => resp.json());
  } catch (err) {
    el.textContent = `Локальный SMTP: не удалось спросить сервер (${err.message}).`;
    el.className = "hint smtp-state fail";
    return;
  }
  if (data.ok) {
    el.textContent =
      `Локальный SMTP запущен: ${data.host}:${data.port}. ` +
      `Письма складываются в outbox/ и mailbox/.`;
    el.className = "hint smtp-state ok";
    // Host/Port подставляем только если они ещё дефолтные, чтобы не затирать
    // профиль, который пользователь уже настроил под внешнее реле.
    const host = document.getElementById("host");
    const port = document.getElementById("port");
    if (host.value === "localhost" || host.value === "127.0.0.1") {
      host.value = data.host;
    }
    if (port.value === "" || port.value === "25") {
      port.value = data.port;
    }
  } else {
    el.textContent =
      `Локальный SMTP не поднят: порт ${data.port} занят другим сервером. ` +
      `Отправка пойдёт туда, куда укажут Host и Port.`;
    el.className = "hint smtp-state fail";
  }
}

document.addEventListener("DOMContentLoaded", () => {
  document.getElementById("btn-preview").addEventListener("click", runPreview);
  document.getElementById("btn-dryrun").addEventListener("click", () => runSend(true));
  document.getElementById("btn-send").addEventListener("click", () => runSend(false));
  document.getElementById("btn-save").addEventListener("click", runSave);
  document.getElementById("btn-clear").addEventListener("click", runClearLog);
  refreshSmtpState();
});