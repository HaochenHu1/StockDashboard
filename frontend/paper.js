// Paper Trading tab (SPY 0DTE, EMA9 / VWAP). Display + commands only: the trading engine runs in the
// backend, so switching tabs or reloading this page can never place or repeat an order.
// Chart: TradingView Lightweight Charts (Apache-2.0, vendored in /static/vendor) fed only with OpenD data.
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const isNum = (v) => typeof v === "number" && isFinite(v);
const fx = (v, d = 2) => (isNum(v) ? v.toFixed(d) : "—");
const pct = (v, d = 1) => (isNum(v) ? (v > 0 ? "+" : "") + v.toFixed(d) + "%" : "—");
const usd = (v) => (isNum(v) ? (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(2) : "—");
const money = (v) => (isNum(v) ? v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : "—");
const dir = (v) => (!isNum(v) || v === 0 ? "flat" : v > 0 ? "up" : "down");
const hms = (sec) => { if (!isNum(sec)) return "—"; const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = Math.floor(sec % 60); return h ? `${h}h ${m}m` : `${m}m ${String(s).padStart(2, "0")}s`; };
const tOnly = (s) => (s ? String(s).slice(11, 19) : "—");
const optName = (code) => { const m = /^US\.([A-Z.]+?)(\d{2})(\d{2})(\d{2})([CP])(\d+)$/.exec(code || ""); return m ? `${m[1]} ${m[3]}/${m[4]} ${+m[6] / 1000}${m[5]}` : String(code || "—"); };
const MODE = { official: "官方模拟账户", local: "本地模拟撮合" };
const TS = { entry_pending: "入场挂单", open: "持仓中", exit_pending: "平仓挂单", closed: "已平仓", cancelled: "已取消", expired: "到期（未托管）", unresolved: "待人工核对" };
const gross = (t) => (isNum(t.pnl_gross) ? t.pnl_gross : t.pnl);
const facts = (a, cls = "") => `<span class="facts ${cls}">${a.filter(Boolean).map((x) => `<span>${x}</span>`).join("")}</span>`;
// chart colors come from the CSS variables of the current theme
const C = {};
function readColors() {
  const cs = getComputedStyle(document.documentElement);
  for (const [k, v] of Object.entries({ up: "--up", down: "--down", vwap: "--chart-vwap", ema: "--chart-ema", grid: "--chart-grid", line: "--hairline", text: "--text-2" })) C[k] = cs.getPropertyValue(v).trim();
}
const alpha = (hex, a) => { const n = parseInt(hex.slice(1), 16); return `rgba(${n >> 16},${(n >> 8) & 255},${n & 255},${a})`; };
const volColor = (up) => alpha(up ? C.up : C.down, 0.35);

let ctx = null;          // { api, toast, openSheet, closeSheet }
let V = null;            // latest /api/paper view
let chart = null, sCandle = null, sVol = null, sVwap = null, sEma = null, eqChart = null, eqLine = null;
let chartDays = 5, lastBarTime = 0, chartLoaded = false, shown = false, perfMode = "current";
let TR = null;           // trades view
// SPY options only. A backend that was not restarted yet does not send spy_only: its totals mix in older contracts, so
// they are left blank, its lists are filtered here, and nothing is labelled SPY unless it says it trades SPY.
const isSpy = (code) => /^US\.SPY\d/.test(code || "");
const spyOnly = () => !!(V && V.spy_only);
const what = () => (V && V.option_symbol === "SPY" ? "SPY 0DTE" : "0DTE");
const AFTER = "重启后端后显示";
// contracts of the old underlying that are still outstanding: the only case in which they are shown
const legacyOpen = () => (!V ? [] : V.legacy_open || (V.position && !isSpy(V.position.code) ? [{ ...V.position, managed: true }] : []));
const oldText = (s) => /XSP/.test(s || "");
const logShown = (e) => spyOnly() || !oldText(e.text) || legacyOpen().some((t) => String(e.text).includes(t.code));

function setHTML(el, html) {
  if (!el || el._html === html) return;
  const a = document.activeElement;
  if (a && el.contains(a) && (a.tagName === "INPUT" || a.tagName === "SELECT")) return;
  el._html = html; el.innerHTML = html;
}

// OpenD time_key = bar END time, US Eastern. The chart shows bar START times in Chicago wall-clock
// (ET is always CT + 1 h), encoded as a UTC timestamp because the chart library displays UTC.
function etKeyToChart(key) {
  const m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})/.exec(key || "");
  if (!m) return null;
  return Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) / 1000 - 3600 - 180;
}
function ctStrToChart(s, floor = true) {
  const m = /^(\d{4})-(\d{2})-(\d{2}) (\d{2}):(\d{2}):(\d{2})/.exec(s || "");
  if (!m) return null;
  const t = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +m[6]) / 1000;
  return floor ? Math.floor(t / 180) * 180 : t;
}

// ─────────────────────────────────────────────────────────────── chart
function ensureLib() {
  if (window.LightweightCharts) return Promise.resolve();
  return new Promise((ok, bad) => {
    const s = document.createElement("script");
    s.src = "/static/vendor/lightweight-charts.standalone.production.js";
    s.onload = ok; s.onerror = () => bad(new Error("图表库加载失败"));
    document.head.append(s);
  });
}

function themeOpts() {
  return {
    layout: { background: { type: "solid", color: "rgba(0,0,0,0)" }, textColor: C.text, fontSize: 12, fontFamily: getComputedStyle(document.body).fontFamily },
    grid: { vertLines: { color: C.grid }, horzLines: { color: C.grid } },
    rightPriceScale: { borderColor: C.line }, timeScale: { borderColor: C.line },
  };
}
const candleOpts = () => ({ upColor: C.up, downColor: C.down, wickUpColor: C.up, wickDownColor: C.down });
const areaOpts = () => ({ lineColor: C.ema, topColor: alpha(C.ema, 0.18), bottomColor: alpha(C.ema, 0.02) });

function newChart(el) {
  const t = themeOpts();
  return window.LightweightCharts.createChart(el, {
    ...t, autoSize: true,   // the library puts a ResizeObserver on the host element
    timeScale: { ...t.timeScale, timeVisible: true, secondsVisible: false, rightOffset: 6 },
    crosshair: { mode: 0 }, handleScroll: true, handleScale: true,
  });
}

async function initChart() {
  await ensureLib();
  if (!chart) {
    readColors();
    chart = newChart($("#ppChart"));
    chart.priceScale("right").applyOptions({ scaleMargins: { top: 0.06, bottom: 0.24 } });
    sCandle = chart.addCandlestickSeries({ ...candleOpts(), borderVisible: false, priceLineVisible: false });
    sVol = chart.addHistogramSeries({ priceFormat: { type: "volume" }, priceScaleId: "vol", priceLineVisible: false, lastValueVisible: false });
    chart.priceScale("vol").applyOptions({ scaleMargins: { top: 0.8, bottom: 0 } });
    sVwap = chart.addLineSeries({ color: C.vwap, lineWidth: 2, priceLineVisible: false, lastValueVisible: true, crosshairMarkerVisible: false });
    sEma = chart.addLineSeries({ color: C.ema, lineWidth: 2, priceLineVisible: false, lastValueVisible: true, crosshairMarkerVisible: false });
    chart.subscribeCrosshairMove((p) => legend(p));
  }
  if (!eqChart) {
    eqChart = newChart($("#ppEquity"));
    new ResizeObserver(() => eqChart.timeScale().fitContent()).observe($("#ppEquity"));   // autoSize resizes; this refits the curve
    eqLine = eqChart.addAreaSeries({ ...areaOpts(), lineWidth: 2, priceLineVisible: false });
    renderPerf();   // the trades may have arrived before the chart library
  }
}

// theme switch: series and axes take new options; volume bars and markers carry their color in the data
function recolor() {
  readColors();
  if (!chart || !eqChart) return;
  chart.applyOptions(themeOpts()); eqChart.applyOptions(themeOpts());
  sCandle.applyOptions(candleOpts()); sVwap.applyOptions({ color: C.vwap }); sEma.applyOptions({ color: C.ema });
  eqLine.applyOptions(areaOpts());
  if (shown && chartLoaded) loadChart().catch(() => {});
}
new MutationObserver(recolor).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });

let legendBars = new Map();
function legend(p) {
  let b = p && p.time ? legendBars.get(p.time) : null;
  if (!b) b = legendBars.get(lastBarTime);
  if (!b) { setHTML($("#ppLegend"), ""); return; }
  setHTML($("#ppLegend"), `<span class="muted">SPY 3m ${esc(b.label || "")}</span> 开 <b>${fx(b.open)}</b> 高 <b>${fx(b.high)}</b> 低 <b>${fx(b.low)}</b> 收 <b>${fx(b.close)}</b>
    <span class="lg vw">VWAP ${fx(b.vwap, 3)}</span><span class="lg em">EMA9 ${fx(b.ema, 3)}</span><span class="muted">量 ${isNum(b.volume) ? Math.round(b.volume).toLocaleString("en-US") : "—"}</span>`);
}
const label = (key) => { const t = etKeyToChart(key); if (t == null) return ""; const d = new Date(t * 1000); return `${d.getUTCMonth() + 1}/${d.getUTCDate()} ${String(d.getUTCHours()).padStart(2, "0")}:${String(d.getUTCMinutes()).padStart(2, "0")} CT`; };

async function loadChart() {
  try { await initChart(); } catch (e) { setHTML($("#ppChart"), `<div class="empty">${esc(e.message)}</div>`); return; }
  const d = await ctx.api("GET", `/api/paper/chart?days=${chartDays}`);
  const bars = d.bars || [];
  legendBars = new Map();
  const cs = [], vs = [], ws = [], es = [];
  for (const b of bars) {
    const t = etKeyToChart(b.time_key);
    cs.push({ time: t, open: b.open, high: b.high, low: b.low, close: b.close });
    vs.push({ time: t, value: b.volume, color: volColor(b.close >= b.open) });
    if (isNum(b.vwap)) ws.push({ time: t, value: b.vwap });
    if (isNum(b.ema)) es.push({ time: t, value: b.ema });
    legendBars.set(t, { ...b, label: label(b.time_key) });
  }
  sCandle.setData(cs); sVol.setData(vs); sVwap.setData(ws); sEma.setData(es);
  lastBarTime = cs.length ? cs[cs.length - 1].time : 0;
  setMarkers(d);
  if (d.forming) onBar(d.forming);
  if (!chartLoaded) chart.timeScale().setVisibleLogicalRange({ from: Math.max(0, cs.length - 140), to: cs.length + 4 });
  chartLoaded = true;
  legend(null);
}

function setMarkers(d) {
  const ms = [];
  const tradeBySignal = new Map((d.trades || []).map((t) => [t.signal_time, t]));
  for (const s of d.signals || []) {
    const t = etKeyToChart(s.time_key);
    if (t == null) continue;
    const own = tradeBySignal.get(s.time_key);
    if ((own && !isSpy(own.code)) || oldText(s.reason)) continue;
    const traded = s.action === "enter" && tradeBySignal.has(s.time_key) && tradeBySignal.get(s.time_key).status !== "cancelled";
    const call = s.side === "CALL";
    ms.push({ time: t, position: call ? "belowBar" : "aboveBar", shape: call ? "arrowUp" : "arrowDown",
      color: traded ? (call ? C.up : C.down) : C.text, size: traded ? 1.4 : 0.8,
      text: traded ? (call ? "Buy Call" : "Buy Put") : (call ? "Call 跳过" : "Put 跳过") });
  }
  for (const tr of d.trades || []) {
    if (!tr.exit_time || tr.status !== "closed" || !isSpy(tr.code)) continue;
    const t = ctStrToChart(tr.exit_time);
    ms.push({ time: t, position: tr.side === "CALL" ? "aboveBar" : "belowBar", shape: "circle",
      color: (gross(tr) || 0) >= 0 ? C.up : C.down, size: 1, text: `Exit ${pct(tr.pnl_pct)}` });
  }
  ms.sort((a, b) => a.time - b.time);
  sCandle.setMarkers(ms);
}

function onBar(b) {
  if (!chart || !chartLoaded || !b) return;
  const upd = (bar, ind) => {
    const t = etKeyToChart(bar.time_key);
    if (t == null || t < lastBarTime) return;
    const o = +bar.open, h = +bar.high, l = +bar.low, c = +bar.close, v = +bar.volume;
    sCandle.update({ time: t, open: o, high: h, low: l, close: c });
    sVol.update({ time: t, value: v, color: volColor(c >= o) });
    if (ind && isNum(ind.vwap)) sVwap.update({ time: t, value: ind.vwap });
    if (ind && isNum(ind.ema)) sEma.update({ time: t, value: ind.ema });
    lastBarTime = t;
    legendBars.set(t, { open: o, high: h, low: l, close: c, volume: v, vwap: ind && ind.vwap, ema: ind && ind.ema, label: label(bar.time_key) + (ind && ind.forming ? " 未收盘" : "") });
  };
  if (b.last) upd(b.last, b.last);
  if (b.forming) upd(b.forming, b.forming_ind ? { ...b.forming_ind, forming: true } : null);
  legend(null);
}

// ─────────────────────────────────────────────────────────────── render
function kpi(k, v, s = "", cls = "") {
  return `<div class="stat"><div class="stat-k">${k}</div><div class="stat-v ${cls}">${v}</div>${s ? `<div class="stat-s">${s}</div>` : ""}</div>`;
}

function renderOverview() {
  const v = V; if (!v) return;
  const o = v.overview || {}, b = o.balance || {};
  const pos = v.position;
  const stCls = v.state === "RUNNING" ? "accent" : v.state === "STOPPED" ? "dark" : "";
  const sess = v.session || {};
  setHTML($("#ppKpis"), [
    kpi("模拟账户余额", `<span class="num">${money(b.total_assets)}</span>`,
      o.mode === "official" ? facts([esc(o.account_id || "未识别"), `现金 ${money(b.cash)}`]) : facts(["本地撮合", `初始 ${money(b.starting_cash)}`])),
    ...(!v.spy_only ? ["当日盈亏（毛）", "累计盈亏（毛）", "胜率"].map((k) => kpi(k, "—", AFTER)) : [
      kpi("当日盈亏（毛）", `<span class="num ${dir(o.today_pnl)}">${usd(o.today_pnl)}</span>`, facts([`已实现 ${usd(o.today_realized)}`, `今日 ${o.trades_today ?? 0} 笔`])),
      kpi("累计盈亏（毛）", `<span class="num ${dir(o.cum_pnl)}">${usd(o.cum_pnl)}</span>`,
        isNum(o.cum_pnl_net) ? `净 ${usd(o.cum_pnl_net)}` : `净盈亏未知，${o.net_unknown ?? 0} 笔费用未知`),
      kpi("胜率", `<span class="num">${isNum(o.win_rate) ? o.win_rate.toFixed(1) + "%" : "—"}</span>`, `${o.trades ?? 0} 笔`)]),
    kpi("当前持仓", pos ? `<span>${esc(optName(pos.code))}</span>` : "无", pos ? facts([TS[pos.status] || pos.status, `<span class="num ${dir(pos.pct)}">${pct(pos.pct)}</span>`]) : ""),
    kpi("系统状态", `<span class="tag ${stCls}">${esc(v.state_label)}</span>`,
      facts([esc(v.phase_label || ""), sess.early_close ? "提前收盘" : "", v.realtime ? "实时行情" : "非实时", `CT ${tOnly(v.now_ct)}`])),
  ].join(""));
  const warns = [];
  for (const t of legacyOpen()) warns.push([`例外警告：遗留的非 SPY 合约尚未了结，${optName(t.code)}，${TS[t.status] || t.status}`,
    `${t.managed && t.status !== "unresolved" ? "引擎仍按该合约自己的报价管理它" : "引擎不会自动处理，请在 moomoo 模拟账户中核对"}；了结前请勿开新仓${t.note ? `。${t.note}` : ""}`, "down"]);
  if (!v.option_symbol) warns.push(["后端仍是旧版本", "正在运行的后端尚未改为 SPY 期权，重启后端后生效；重启前请不要点击 Start Trading", "down"]);
  else if (!v.spy_only) warns.push(["后端需要重启", "正在运行的后端是较早版本，SPY 统计、回放和导出在重启后显示"]);
  if (v.connection !== "connected") warns.push(["OpenD 未连接", "引擎会在重连后自动恢复；持仓状态保存在本地数据库"]);
  if (v.warm_error) warns.push(["K线预热失败", v.warm_error]);
  if (v.realtime_problem && v.warm) warns.push(["已禁止自动开仓", v.realtime_problem]);
  if (o.acc_error) warns.push(["模拟账户", o.acc_error + "。可在 Settings 中改用本地模拟撮合"]);
  if (v.broker_ready && v.warm) warns.push([`${o.mode_label}不可用`, v.broker_ready]);
  if (pos && pos.status === "unresolved") warns.push(["持仓/订单待人工核对", pos.note || "引擎不会自动下单，请在 moomoo 模拟账户中核对"]);
  if (pos && pos.exit_blocked) warns.push(["平仓受阻（持仓保留）", pos.exit_blocked]);
  else if (pos && pos.bid_problem) warns.push(["持仓报价不新鲜", `${pos.bid_problem}；不会按过期买价止盈止损`]);
  for (const u of v.unmanaged || []) warns.push([oldText(u.code) ? "例外警告：账户中有遗留的非 SPY 合约" : "未托管持仓", `模拟账户中有 ${optName(u.code)} ${u.qty} ${u.code === "US.SPY" ? "股（可能来自期权行权或指派，请核对）" : "张"}不属于本策略，引擎不会管理它`, oldText(u.code) ? "down" : ""]);
  if (v.anytime) warns.push(["模拟模式", "未连接 OpenD：行情、期权和成交均为模拟数据，交易时段放开为全天，仅用于测试界面"]);
  setHTML($("#ppWarn"), warns.map(([a, b, c]) => `<div class="status-row alertrow"><div class="msg"><strong class="${c || ""}">${esc(a)}</strong><span class="muted">${esc(b)}</span></div></div>`).join(""));
  $("#ppStart").disabled = v.state === "RUNNING";
  $("#ppPause").disabled = v.state !== "RUNNING";
  $("#ppClose").disabled = !pos;
  const r = v.recording || {};
  $("#ppTag").textContent = what();
  const rec = $("#ppRec");
  rec.hidden = !v.option_symbol;
  rec.textContent = r.enabled === false ? "盘口录制已关闭" : `已录制 ${r.days ?? 0} 天盘口`;
}

function prow(k, v, s = "") { return `<div class="prow"><div class="lbl">${k}${s ? `<small>${s}</small>` : ""}</div><div class="val">${v}</div></div>`; }

function renderSignal() {
  const v = V; if (!v) return;
  const s = v.signal || {};
  const ls = s.last_signal && !oldText(s.last_signal.reason) ? s.last_signal : null;
  const rel = s.relation === "above" ? `<span class="tag">EMA9 在 VWAP 上方</span>` : s.relation === "below" ? `<span class="tag">EMA9 在 VWAP 下方</span>` : "";
  const lastTxt = ls ? facts([`<strong>BUY ${esc(ls.side)}</strong>`, esc(label(ls.time_key)), ls.action === "enter" ? "已下单" : "未开仓"]) : "—";
  setHTML($("#ppSignal"), [
    prow("SPY Price", `<strong class="num">${fx(s.spy)}</strong>`, s.push_age != null ? `K线推送 ${s.push_age}s 前` : ""),
    v.option_symbol ? prow("SPY 快照价（选行权价）", `<strong class="num">${fx(s.spot)}</strong>`, s.spot_age != null ? `源时间 ${s.spot_age}s 前` : "尚未取得") : "",
    prow("EMA9", `<strong class="num em">${fx(s.ema, 3)}</strong>`, facts([`已收盘 ${esc(label(s.bar_time))}`, isNum(s.forming_ema) ? `未收盘 ${fx(s.forming_ema, 3)}` : ""])),
    prow("VWAP", `<strong class="num vw">${fx(s.vwap, 3)}</strong>`, isNum(s.forming_vwap) ? `未收盘 ${fx(s.forming_vwap, 3)}` : ""),
    prow("EMA9 − VWAP", `<strong class="num">${isNum(s.diff) ? (s.diff > 0 ? "+" : "") + s.diff.toFixed(3) : "—"}</strong> ${rel}`),
    v.session && v.session.date ? prow("今日时段（CT）", v.session.trading ? facts([`开仓 <strong class="num">${esc(v.session.monitor)}–${esc(v.session.cutoff)}</strong>`, `强制平仓 <strong class="num">${esc(v.session.force)}</strong>`]) : "休市") : "",
    prow("距下一根K线收盘", `<strong class="num" id="ppCountdown" data-next="${s.next_close_ts || ""}">—</strong>`),
    prow("当前交易信号", lastTxt, ls && ls.reason ? esc(ls.reason) : ""),
    prow("下一步触发条件", `<span class="pp-next">${esc(s.next || "—")}</span>`, s.block ? esc(s.block) : ""),
  ].join(""));
  tick();
}

function renderPosition() {
  const p = V && V.position;
  if (!p) {
    setHTML($("#ppPos"), `<div class="empty">当前没有策略持仓。</div>`);
    return;
  }
  const g = (x, d) => fx(x, d);
  const val = isNum(p.pct) ? Math.max(-1, Math.min(1, p.pct / (p.pct >= 0 ? p.tp_pct : p.sl_pct))) : 0;
  const bar = `<div class="pbar"><i class="mid"></i><i class="fill ${val >= 0 ? "pos" : "neg"}" style="${val >= 0 ? `left:50%;width:${val * 50}%` : `left:${50 + val * 50}%;width:${-val * 50}%`}"></i>
    <i class="knob" style="left:${50 + val * 50}%"></i><span class="l">-${p.sl_pct}%</span><span class="r">+${p.tp_pct}%</span></div>`;
  setHTML($("#ppPos"), [
    prow("Contract", `<strong>${esc(optName(p.code))}</strong>`, facts([esc(p.code), MODE[p.mode] || p.mode, TS[p.status] || p.status])),
    prow("Strike / Type", `<strong class="num">${fx(p.strike)}</strong> <span class="tag">${p.side === "CALL" ? "Call" : "Put"}</span>`, esc(p.select_note || "")),
    prow("Entry Price", `<strong class="num">${fx(p.entry_price)}</strong>`, p.entry_time ? `成交 ${esc(tOnly(p.entry_time))} CT` : `限价 ${fx(p.entry_limit)}，等待成交`),
    prow("Current Bid / Ask", `<strong class="num">${fx(p.bid)} / ${fx(p.ask)}</strong>`),
    prow("Unrealized P&amp;L", `<strong class="num ${dir(p.unrealized)}">${usd(p.unrealized)}</strong>`),
    prow("Return", `<strong class="num ${dir(p.pct)}">${pct(p.pct, 2)}</strong>`),
    `<div class="prow pbar-row">${bar}</div>`,
    prow("Take Profit / Stop Loss", `<strong class="num">${fx(p.tp_price)} / ${fx(p.sl_price)}</strong>`),
    !p.stop_mode ? "" : prow("止损方式", p.stop_mode === "trend" ? facts(["趋势辅助", `硬止损 <strong class="num">${fx(p.hard_sl_price)}</strong>`]) : "固定止损",
      p.stop_mode !== "trend" ? "" : isNum(p.grace_left) ? `止损宽限中，剩余最多 ${p.grace_left} 秒`
        : p.grace_end ? `宽限已结束：${esc(String(p.grace_end).split(":").slice(1).join(":"))}` : "宽限未使用"),
    prow("Holding Time",`<strong class="num" id="ppHeld" data-held="${p.held_sec ?? ""}" data-at="${Date.now()}">${hms(p.held_sec)}</strong>`),
    prow("Delta / Gamma / Theta / Vega", `<span class="num">${g(p.delta, 3)} / ${g(p.gamma, 4)} / ${g(p.theta, 3)} / ${g(p.vega, 3)}</span>`, isNum(p.iv) ? `隐含波动率 ${p.iv.toFixed(1)}%` : ""),
  ].join(""));
}

function renderTrades() {
  if (!TR) return;
  $("#ppExport").hidden = !TR.spy_only;      // an older backend would export the old contracts too
  const rows = (TR.trades || []).filter((t) => isSpy(t.code)).map((t) => {
    const hold = t.entry_time && t.exit_time ? (new Date(t.exit_time.replace(" ", "T")) - new Date(t.entry_time.replace(" ", "T"))) / 1000 : null;
    return `<tr><td class="num">${esc((t.entry_time || t.entry_submit_ct || "").slice(5, 19))}</td><td class="num">${esc((t.exit_time || "").slice(11, 19) || "—")}</td>
      <td>${t.side === "CALL" ? "Call" : "Put"}</td><td>${esc(optName(t.code))}</td>
      <td class="r num">${fx(t.entry_price)}</td><td class="r num">${fx(t.exit_price)}</td>
      <td class="r num ${dir(gross(t))}" title="${t.status === "closed" ? (isNum(t.pnl_net) ? `净 ${usd(t.pnl_net)}（${t.fees_status === "local_estimate" ? "本地估算费用" : "已知费用"}）` : "毛盈亏；费用未知，净盈亏未计算") : ""}">${usd(gross(t))}${t.status === "closed" && !isNum(t.pnl_net) ? "<small class=\"muted\"> 毛</small>" : ""}</td><td class="r num ${dir(t.pnl_pct)}">${pct(t.pnl_pct)}</td><td class="r num">${hms(hold)}</td>
      <td style="white-space:normal">${esc(t.exit_reason || t.note || "")}</td><td>${MODE[t.mode] || esc(t.mode)}</td><td><span class="tag">${TS[t.status] || esc(t.status)}</span></td></tr>`;
  }).join("");
  setHTML($("#ppTrades tbody"), rows || `<tr><td colspan="12" class="empty">暂无 SPY 期权交易记录。</td></tr>`);
  renderPerf();
}

function statKpis(p, unit = "美元") {
  const f = (v) => (isNum(v) ? usd(v) : "—");
  return [
    kpi("Cumulative P&amp;L（毛）", `<span class="num ${dir(p.total)}">${f(p.total)}</span>`, unit),
    kpi("Max Drawdown", `<span class="num">${isNum(p.max_drawdown) ? "−" + p.max_drawdown.toFixed(2) : "—"}</span>`, unit),
    kpi("Win Rate", `<span class="num">${isNum(p.win_rate) ? p.win_rate.toFixed(1) + "%" : "—"}</span>`, `${p.wins ?? 0} 胜 / ${p.losses ?? 0} 负 / ${p.trades ?? 0} 笔`),
    kpi("Profit Factor", `<span class="num">${isNum(p.profit_factor) ? p.profit_factor.toFixed(2) : (p.wins && !p.losses ? "无亏损" : "—")}</span>`),
    kpi("Average Win", `<span class="num ${dir(p.avg_win)}">${f(p.avg_win)}</span>`, unit),
    kpi("Average Loss", `<span class="num ${dir(p.avg_loss)}">${f(p.avg_loss)}</span>`, unit),
    kpi("Expected Value", `<span class="num ${dir(p.expectancy)}">${f(p.expectancy)}</span>`, facts(["每笔", unit])),
  ].join("");
}
function sumTable(rows, first) {
  return `<table class="grid"><thead><tr><th>${first}</th><th class="r">笔数</th><th class="r">胜率</th><th class="r">合计</th><th class="r">平均盈利</th><th class="r">平均亏损</th><th class="r">期望值</th></tr></thead><tbody>${
    rows.map(([k, s]) => `<tr><td>${esc(k)}</td><td class="r num">${s.trades}</td><td class="r num">${isNum(s.win_rate) ? s.win_rate.toFixed(1) + "%" : "—"}</td>
      <td class="r num ${dir(s.total)}">${s.trades ? usd(s.total) : "—"}</td><td class="r num">${usd(s.avg_win)}</td><td class="r num">${usd(s.avg_loss)}</td><td class="r num ${dir(s.expectancy)}">${usd(s.expectancy)}</td></tr>`).join("")}</tbody></table>`;
}

function renderPerf() {
  if (!TR) return;
  if (!TR.spy_only) {
    for (const id of ["#ppPerfKpis", "#ppSides", "#ppBuckets"]) setHTML($(id), `<div class="empty">${AFTER}</div>`);
    if (eqLine) eqLine.setData([]);
    return;
  }
  const mode = V && V.overview ? V.overview.mode : "official";
  const p = perfMode === "all" ? TR.perf : (TR.perf_mode || {})[mode] || TR.perf;
  const pn = perfMode === "all" ? TR.perf_net : (TR.perf_mode_net || {})[mode] || TR.perf_net;
  const net = !pn ? "" : kpi("Net P&amp;L", `<span class="num ${pn.trades ? dir(pn.total) : ""}">${pn.trades ? usd(pn.total) : "—"}</span>`,
    facts([`${pn.trades ?? 0} 笔费用已知`, p.net_unknown ? `${p.net_unknown} 笔费用未知` : ""]));
  setHTML($("#ppPerfKpis"), statKpis(p) + net);
  setHTML($("#ppSides"), sumTable([["Call", p.by_side.CALL], ["Put", p.by_side.PUT]], "方向"));
  setHTML($("#ppBuckets"), sumTable(p.by_time.map((b) => [b.bucket, b]), "时段（CT）"));
  if (eqLine) {
    const seen = new Set();
    const data = (p.curve || []).map((c) => { let t = ctStrToChart(c.t, false); while (seen.has(t)) t += 1; seen.add(t); return { time: t, value: c.equity }; });
    eqLine.setData(data);
    eqChart.timeScale().fitContent();
  }
}

function btTable(cols) {
  const keys = [["trades", "交易笔数", (v) => v ?? 0], ["win_rate", "胜率", (v) => (isNum(v) ? v.toFixed(1) + "%" : "—")],
    ["total", "合计", usd], ["profit_factor", "Profit Factor", (v) => (isNum(v) ? v.toFixed(2) : "—")],
    ["avg_win", "平均盈利", usd], ["avg_loss", "平均亏损", usd], ["expectancy", "期望值（每笔）", usd], ["max_drawdown", "最大回撤", (v) => (isNum(v) ? "−" + v.toFixed(2) : "—")]];
  return `<table class="grid"><thead><tr><th></th>${cols.map((c) => `<th class="r">${c[0]}</th>`).join("")}</tr></thead><tbody>${
    keys.map(([k, n, f]) => `<tr><td>${n}</td>${cols.map((c) => `<td class="r num ${k === "total" || k === "expectancy" ? dir(c[1][k]) : ""}">${f(c[1][k])}</td>`).join("")}</tr>`).join("")}</tbody></table>`;
}

function renderBacktest(bt) {
  if (!bt) return;
  const el = $("#ppBt");
  $("#ppBtRun").disabled = bt.status === "running";
  if (bt.status === "running") { setHTML(el, `<div class="empty"><span class="spin"></span> 回测运行中：${esc(bt.progress || "")}</div>`); return; }
  if (bt.status === "error") { setHTML(el, `<div class="empty">回测失败：${esc(bt.error)}</div>`); return; }
  if (bt.status !== "done") { setHTML(el, `<div class="empty">尚未运行回测。</div>`); return; }
  const sp = bt.spy || {};
  const replayBlock = () => {
    const r = bt.replay && bt.replay.symbol === "SPY" ? bt.replay : {};      // an older backend may still send another one
    const days = r.days || [], st = (k) => (r[k] || {}).stats || {};
    const cols = [["固定 ±20%", st("fixed")], ...(r.trend ? [["趋势辅助止损", st("trend")]] : []), ["EMA9 退出", st("ema")]];
    return `<div class="subhead">SPY 期权盘口回放：止损 / 退出方式对比（美元 / 张）</div>
      <div class="pane-body"><div class="bt-meta">${facts([esc(r.label || ""), `可回放 ${days.length} 天${days.length ? "：" + esc(days.slice(-5).join("、")) : ""}`])}</div>
        ${days.length ? btTable(cols) : `<div class="empty">没有可回放的 SPY 期权盘口。</div>`}</div>`;
  };
  const recent = (sp.trades || []).slice(-12).reverse().map((t) => `<tr><td class="num">${esc(t.entry_time.slice(0, 16))}</td><td class="num">${esc(t.exit_time.slice(11, 16))}</td>
    <td>${t.side}</td><td class="r num">${fx(t.entry)}</td><td class="r num">${fx(t.exit)}</td>
    <td class="r num ${dir(t.points)}">${usd(t.points)}</td><td class="r num ${dir(t.pct)}">${pct(t.pct, 3)}</td><td>${esc(t.exit_reason)}</td></tr>`).join("");
  setHTML(el, `<div class="cols2">
    <div class="half"><div class="subhead">SPY 方向信号回测（原视频 EMA9 退出）</div>
      <div class="pane-body"><div class="bt-meta"><strong>${esc(sp.label || "")}</strong>
        ${facts([`${esc(bt.first_day || "")} 至 ${esc(bt.last_day || "")}`, `${bt.days} 个交易日`, `${(bt.bars || 0).toLocaleString("en-US")} 根K线`, `出场：${esc(sp.exit || "")}`, `完成于 ${esc(bt.finished || "")} CT`, esc(bt.note || "")])}</div>
        ${btTable([["SPY 点", sp.stats_points || {}], ["SPY 涨跌 %", sp.stats_pct || {}]])}
        <div class="subhead">最近的信号交易（仅 SPY 点位，不代表期权盈亏）</div>
        <table class="grid"><thead><tr><th>入场（CT）</th><th>出场</th><th>方向</th><th class="r">SPY 入场</th><th class="r">SPY 出场</th><th class="r">SPY 点</th><th class="r">SPY %</th><th>出场原因</th></tr></thead>
          <tbody>${recent || `<tr><td colspan="8" class="empty">没有信号交易。</td></tr>`}</tbody></table></div></div>
    <div class="half">${replayBlock()}</div></div>`);
}

async function loadBacktest() { try { renderBacktest(await ctx.api("GET", "/api/paper/backtest")); } catch { /* */ } }

const LV = { info: "", warn: "提醒", error: "错误" };
function addLog(list) {
  const el = $("#ppLog");
  const html = list.filter(logShown).map((e) => `<div class="log-item"><span class="t">${esc(String(e.ct || "").slice(11))}</span><span class="e">${esc(e.kind)}${e.level !== "info" ? ` ${LV[e.level] || e.level}` : ""}</span><span class="d" title="${esc(e.text)}">${esc(e.text)}</span></div>`).join("");
  return html;
}
let logRows = [];
async function loadLog() {
  try { logRows = (await ctx.api("GET", "/api/paper/events?limit=200")).events || []; setHTML($("#ppLog"), addLog(logRows) || `<div class="empty">暂无日志。</div>`); } catch { /* */ }
}

async function loadTrades() { try { TR = await ctx.api("GET", "/api/paper/trades"); renderTrades(); } catch { /* */ } }

function tick() {
  const c = $("#ppCountdown");
  if (c && c.dataset.next) { const left = Math.max(0, Math.round(+c.dataset.next - Date.now() / 1000)); c.textContent = `${Math.floor(left / 60)}:${String(left % 60).padStart(2, "0")}`; }
  const h = $("#ppHeld");
  if (h && h.dataset.held !== "") h.textContent = hms(+h.dataset.held + (Date.now() - +h.dataset.at) / 1000);
}

// ─────────────────────────────────────────────────────────────── settings
function openSettings(trigger) {
  ctx.api("GET", "/api/paper/settings").then((s) => {
    const ts = s.trailing_stop || {}, ls = s.local_sim || {}, rq = s.record_quotes || {};
    const opt = (o, cur) => Object.entries(o).map(([k, v]) => `<option value="${k}" ${k === cur ? "selected" : ""}>${esc(v)}</option>`).join("");
    const num = (k, v, step = "any") => `<input class="input" type="number" step="${step}" data-k="${k}" value="${esc(v)}">`;
    const sh = ctx.openSheet(`<h3 id="sheetTitle">Paper Trading 设置</h3>
      <p class="lead">固定规则：只交易 ${what()} 单腿期权，每次 1 张，最多 1 个仓位；仅已收盘 3 分钟K线确认交叉，每次交叉最多一笔。</p>
      <div class="form">
        <label class="field"><span>执行方式</span><select class="input" data-k="execution">${opt({ official: "moomoo 官方模拟账户（TrdEnv.SIMULATE）", local: "本地模拟撮合（Ask 买 / Bid 卖 + 滑点 + 手续费）" }, s.execution)}</select></label>
        <div class="group">
          <label class="field"><span>合约选择</span><select class="input" data-k="select_mode">${opt(s.modes, s.select_mode)}</select></label>
          <div class="field"><span>目标 Delta（绝对值）/ 目标权利金（美元）</span><div class="row">${num("target_delta", s.target_delta, "0.01")}${num("target_premium", s.target_premium, "0.05")}</div></div>
          <label class="field"><span>最大相对买卖价差（%，(Ask−Bid)/Mid）</span>${num("max_spread_pct", s.max_spread_pct, "0.5")}</label>
        </div>
        <div class="group">
          <div class="field"><span>止盈 % / 止损 %（以实际成交价为基准，按实时买价计算）</span><div class="row">${num("take_profit_pct", s.take_profit_pct, "1")}${num("stop_loss_pct", s.stop_loss_pct, "1")}</div></div>
          ${s.stop_modes ? `<label class="field"><span>止损方式</span><select class="input" data-k="stop_mode">${opt(s.stop_modes, s.stop_mode)}</select></label>` : ""}
          <label class="set-row"><span>原视频 EMA9 反向穿越 VWAP 平仓（默认关闭）</span><input type="checkbox" data-k="ema_exit" ${s.ema_exit ? "checked" : ""}></label>
          <label class="set-row"><span>移动止损（默认关闭）</span><input type="checkbox" data-ts="enabled" ${ts.enabled ? "checked" : ""}></label>
          <div class="field"><span>移动止损：收益达到 % 后启用 / 从最高点回落 %</span><div class="row"><input class="input" type="number" step="1" data-ts="activate_pct" value="${esc(ts.activate_pct)}"><input class="input" type="number" step="1" data-ts="trail_pct" value="${esc(ts.trail_pct)}"></div></div>
        </div>
        <div class="group">
          <div class="field"><span>入场限价单超时撤单（秒）/ 平仓单重新报价间隔（秒）</span><div class="row">${num("entry_timeout_sec", s.entry_timeout_sec, "1")}${num("exit_reprice_sec", s.exit_reprice_sec, "1")}</div></div>
          <div class="field"><span>本地撮合：滑点（tick，0.01）/ 手续费（美元/张）/ 初始资金</span><div class="row">
            <input class="input" type="number" step="1" data-ls="slippage_ticks" value="${esc(ls.slippage_ticks)}"><input class="input" type="number" step="0.01" data-ls="commission_per_contract" value="${esc(ls.commission_per_contract)}"><input class="input" type="number" step="1000" data-ls="starting_cash" value="${esc(ls.starting_cash)}"></div></div>
          <label class="set-row"><span>交易时段自动录制 ${what()} 期权链盘口（用于回放回测）</span><input type="checkbox" data-rq="enabled" ${rq.enabled !== false ? "checked" : ""}></label>
        </div>
        <p class="hint">${facts([`CT ${esc(s.monitor_start_ct)} 开始监控`, `${esc(s.entry_cutoff_ct)} 停止开仓`, `${esc(s.force_close_ct)} 强制平仓`])}</p>
        <div class="err" id="ppSetErr"></div>
      </div>
      <div class="acts"><button class="primary" id="ppSetSave">保存</button><button class="ghost" data-close>取消</button></div>`, trigger);
    $("#ppSetSave", sh).onclick = async () => {
      const body = { trailing_stop: {}, local_sim: {}, record_quotes: {} };
      $$("[data-k]", sh).forEach((i) => { body[i.dataset.k] = i.type === "checkbox" ? i.checked : i.tagName === "SELECT" ? i.value : Number(i.value); });
      $$("[data-ts]", sh).forEach((i) => { body.trailing_stop[i.dataset.ts] = i.type === "checkbox" ? i.checked : Number(i.value); });
      $$("[data-ls]", sh).forEach((i) => { body.local_sim[i.dataset.ls] = Number(i.value); });
      $$("[data-rq]", sh).forEach((i) => { body.record_quotes[i.dataset.rq] = i.checked; });
      try { await ctx.api("PUT", "/api/paper/settings", body); ctx.closeSheet(); ctx.toast("info", "Paper Trading 设置已保存"); }
      catch (e) { $("#ppSetErr", sh).textContent = e.message; }
    };
  }).catch((e) => ctx.toast("error", e.message));
}

function confirmClose(trigger) {
  const p = V && V.position;
  if (!p) return;
  const sh = ctx.openSheet(`<h3 id="sheetTitle">平掉当前持仓？</h3><p class="lead">${esc(optName(p.code))}，${TS[p.status] || p.status}。
    ${p.status === "entry_pending" ? "将撤销尚未成交的入场单。" : "将按当前买价提交卖出限价单，未成交会自动按新买价重新报价。"}</p>
    <div class="acts"><button class="dark" id="ppCloseOk">确认平仓</button><button class="ghost" data-close>取消</button></div>`, trigger);
  $("#ppCloseOk", sh).onclick = () => { ctx.closeSheet(); ctx.api("POST", "/api/paper/close").catch((e) => ctx.toast("error", e.message)); };
}

// ─────────────────────────────────────────────────────────────── public
export function initPaper(c) {
  ctx = c;
  const cmd = (path) => ctx.api("POST", path).then((v) => { V = v; renderAll(); }).catch((e) => ctx.toast("error", e.message));
  $("#ppStart").onclick = () => cmd("/api/paper/start");
  $("#ppPause").onclick = () => cmd("/api/paper/pause");
  $("#ppStop").onclick = () => cmd("/api/paper/emergency_stop");
  $("#ppClose").onclick = (e) => confirmClose(e.currentTarget);
  $("#ppSettings").onclick = (e) => openSettings(e.currentTarget);
  $("#ppBtRun").onclick = () => ctx.api("POST", "/api/paper/backtest", { days: Number($("#ppBtDays").value) || 390 })
    .then(renderBacktest).catch((e) => ctx.toast("error", e.message));
  $("#ppDays").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-days]"); if (!b) return;
    $$("#ppDays button").forEach((x) => x.classList.toggle("active", x === b));
    chartDays = +b.dataset.days; chartLoaded = false; loadChart().catch((er) => ctx.toast("error", er.message));
  });
  $("#ppPerfMode").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-pm]"); if (!b) return;
    $$("#ppPerfMode button").forEach((x) => x.classList.toggle("active", x === b));
    perfMode = b.dataset.pm; renderPerf();
  });
  // the curve is created while the 绩效 tab is hidden: size it once each time the tab becomes visible
  $("#ppReview").addEventListener("panetab", (e) => { if (e.detail === "perf") resizeEquity(); });
  setInterval(tick, 1000);
}
function resizeEquity() {
  const el = $("#ppEquity");
  if (!eqChart || !el.clientWidth) return;
  eqChart.applyOptions({ autoSize: false });   // resize() is ignored while autoSize is on
  eqChart.resize(el.clientWidth, el.clientHeight);
  eqChart.applyOptions({ autoSize: true });
  eqChart.timeScale().fitContent();
}

function renderAll() { renderOverview(); renderSignal(); renderPosition(); }

export function setPaperState(v) { V = v; if (shown) renderAll(); }

export function onPaperShow() {
  shown = true;
  renderAll();
  loadChart().catch((e) => ctx.toast("error", e.message));
  loadTrades(); loadBacktest(); loadLog();
}
export function onPaperHide() { shown = false; }

let tradesTimer = null;
export function onPaperMessage(type, d) {
  if (type === "paper") { const prevPos = V && V.position && V.position.status; V = d; if (shown) { renderAll(); const now = d.position && d.position.status; if (prevPos !== now) { loadTrades(); if (chartLoaded) ctx.api("GET", `/api/paper/chart?days=${chartDays}`).then(setMarkers).catch(() => {}); } } }
  else if (type === "paper_bar") { if (shown) onBar(d); if (shown && d.closed && chartLoaded) ctx.api("GET", `/api/paper/chart?days=${chartDays}`).then(setMarkers).catch(() => {}); }
  else if (type === "paper_chart_reset") { if (shown) { chartLoaded = false; loadChart().catch(() => {}); } }
  else if (type === "paper_event") {
    logRows = [d, ...logRows].slice(0, 200);
    if (shown) setHTML($("#ppLog"), addLog(logRows));
    if (shown && ["close", "fill", "cancel", "recover"].includes(d.kind)) { clearTimeout(tradesTimer); tradesTimer = setTimeout(loadTrades, 400); }
  } else if (type === "paper_backtest") { if (shown) { if (d.status === "running") renderBacktest(d); else loadBacktest(); } }
}
