"use strict";
// Everything a tester sent is placed with textContent, never as HTML.
const money = (v) => Number(v).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const when = (v) => (v ? v.slice(0, 16).replace("T", " ") : "never");

function fill(id, columns, rows, empty) {
  const table = document.getElementById(id);
  table.replaceChildren();
  const head = table.insertRow();
  for (const c of columns) {
    const th = document.createElement("th");
    th.textContent = c.label;
    if (c.num) th.className = "num";
    head.appendChild(th);
  }
  if (!rows.length) {
    const cell = table.insertRow().insertCell();
    cell.colSpan = columns.length;
    cell.className = "empty";
    cell.textContent = empty;
    return;
  }
  for (const row of rows) {
    const tr = table.insertRow();
    for (const c of columns) {
      const cell = tr.insertCell();
      const value = row[c.key];
      cell.textContent = c.format ? c.format(value) : value;
      const sign = c.signed ? Number(value) : 0;
      cell.className = [c.num ? "num" : "", sign > 0 ? "up" : sign < 0 ? "down" : ""].join(" ").trim();
    }
  }
}

const num = (key, label, extra) => ({ key, label, num: true, ...extra });
const col = (key, label, format) => ({ key, label, format });

async function refresh() {
  const status = document.getElementById("status");
  try {
    const response = await fetch("/api/summary");
    if (!response.ok) throw new Error(String(response.status));
    const data = await response.json();
    fill("testers", [col("name", "Tester"), col("active", "Invite", (v) => (v ? "active" : "revoked")),
      col("last_seen_at", "Last sent", when)], data.testers, "No testers invited yet.");
    fill("totals", [col("tester", "Tester"), col("mode", "Mode"), num("trades", "Trades"), num("wins", "Wins"),
      num("today", "Today", { signed: true, format: money }), num("pnl", "Total", { signed: true, format: money }),
      num("costs", "Costs", { format: money }), col("currency", "Currency")], data.totals, "No trades shared yet.");
    fill("recent", [col("closed_at", "Closed", when), col("tester", "Tester"), col("mode", "Mode"),
      col("symbol", "Symbol"), col("side", "Side"), num("quantity", "Qty"), num("entry_price", "Entry"),
      num("exit_price", "Exit"), num("pnl", "P&L", { signed: true, format: money }), col("currency", "Currency")],
      data.recent, "No trades shared yet.");
    status.textContent = "Updated " + new Date().toLocaleTimeString();
  } catch {
    status.textContent = "Cannot reach the monitor. Is it still running?";
  }
}

refresh();
setInterval(refresh, 15000);
