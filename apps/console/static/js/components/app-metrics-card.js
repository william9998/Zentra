// app-metrics-card.js —— 用量與流量（specs/application.md〈用量與流量〉）。
//
// - 用量：每個副本現在用了多少 CPU / 記憶體、占上限幾 %（平台請 worker 問 k3s，一定有）。
// - 流量：最近 1 小時經過入口的請求數、5xx 比例、回應時間 P95（平台要接監控的 Prometheus 才有）。
// 跟「執行狀況」一樣要請 worker 去讀 k3s，所以不自動輪詢：按「重新整理」才抓。
//
// 圖：三張單線小圖（每張一個量、一個 y 軸，標題就是圖例），滑過去顯示那個時間點的值。
// 數字一律 textContent；SVG 用 createElementNS 建。

import { ApiError, getAppMetrics } from '../api.js';
import { createErrorBox, el, formatDateTime } from '../dom.js';

const SVG = 'http://www.w3.org/2000/svg';

const FRAME = `
  <section class="card" data-mx-card>
    <div class="card-header">
      <h2 class="card-title">用量與流量</h2>
      <button type="button" class="btn-ghost btn-sm" data-mx-refresh>重新整理</button>
    </div>
    <div data-mx-error hidden></div>
    <h3 class="fold-sub-title">現在每個副本用了多少</h3>
    <div class="data-list" data-mx-pods></div>
    <h3 class="fold-sub-title">最近 1 小時的請求（經過入口）</h3>
    <div data-mx-traffic></div>
  </section>
`;

const USAGE_NOTE = {
  METRICS_UNAVAILABLE: 'k3s 沒有裝 metrics-server，看不到用量。',
  WORKER_TIMEOUT: 'worker 沒有及時回應，稍後再按重新整理。',
  K3S_ERROR: '讀 k3s 失敗，稍後再試。',
  NOT_CONFIGURED: '平台沒有設定 k3s。',
};
const TRAFFIC_NOTE = {
  NOT_CONFIGURED: '未接監控：平台沒有設定 PROMETHEUS_URL，所以看不到請求數與回應時間（用量照常）。',
  UNREACHABLE: '監控（Prometheus）沒有回應，稍後再試。',
  NO_INGRESS: '這個 Application 沒有經過入口的流量（背景工作、排程工作，或 expose = none）。',
};

const fmt = (value, digits = 0) => (value === null || value === undefined ? '—' : value.toFixed(digits));
const percent = (ratio) => (ratio === null ? '—' : (ratio * 100).toFixed(ratio < 0.1 ? 1 : 0) + '%');
const clock = (date) => date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });

/** 一個「已用 / 上限」加一條細長的量表。量表超過 90% 換成 danger 色，旁邊的百分比一直都在（不只靠顏色）。 */
function meter(used, limit, pct, unit) {
  const cell = el('div', 'usage-cell');
  cell.appendChild(el('span', 'mono', fmt(used, 1) + unit + ' / ' + fmt(limit, 0) + unit
    + (pct === null ? '' : '（' + fmt(pct, 1) + '%）')));
  const track = el('div', 'usage-meter');
  const fill = el('div', 'usage-meter-fill' + (pct !== null && pct >= 90 ? ' usage-meter-fill--high' : ''));
  fill.style.width = Math.min(100, Math.max(0, pct || 0)) + '%';
  track.appendChild(fill);
  track.setAttribute('role', 'meter');
  track.setAttribute('aria-valuemin', '0');
  track.setAttribute('aria-valuemax', '100');
  track.setAttribute('aria-valuenow', String(pct || 0));
  cell.appendChild(track);
  return cell;
}

/** 單線小圖：x = 時間，y 從 0 起。null 的點斷開。標題列右邊平常顯示最高值，滑過去換成那個時間點的值。 */
function lineChart(title, points, pick, format) {
  const W = 320;
  const H = 96;
  const PAD = { top: 8, right: 8, bottom: 18, left: 8 };
  const box = el('figure', 'spark');
  const caption = el('figcaption', 'spark-title');
  const readout = el('span', 'mono');
  caption.append(el('span', null, title), readout);
  box.appendChild(caption);
  const values = points.map(pick);
  const present = values.filter((v) => v !== null);
  if (points.length === 0 || present.length === 0) {
    box.appendChild(el('p', 'empty-text', '這段時間沒有資料'));
    return box;
  }
  const peak = Math.max(...present);
  const max = peak || 1;
  const t0 = points[0].at.getTime();
  const t1 = points[points.length - 1].at.getTime();
  const x = (t) => PAD.left + (t1 === t0 ? 0 : (t - t0) / (t1 - t0)) * (W - PAD.left - PAD.right);
  const y = (v) => PAD.top + (1 - v / max) * (H - PAD.top - PAD.bottom);

  const svg = document.createElementNS(SVG, 'svg');
  svg.setAttribute('viewBox', '0 0 ' + W + ' ' + H);
  svg.setAttribute('class', 'spark-svg');
  svg.setAttribute('role', 'img');
  svg.setAttribute('aria-label', title + '，最高 ' + format(peak) + '，最新 ' + format(present[present.length - 1]));
  const line = (x1, y1, x2, y2, cls) => {
    const node = document.createElementNS(SVG, 'line');
    node.setAttribute('x1', x1); node.setAttribute('y1', y1);
    node.setAttribute('x2', x2); node.setAttribute('y2', y2);
    node.setAttribute('class', cls);
    svg.appendChild(node);
    return node;
  };
  const text = (tx, ty, value, anchor) => {
    const node = document.createElementNS(SVG, 'text');
    node.setAttribute('x', tx); node.setAttribute('y', ty);
    node.setAttribute('text-anchor', anchor);
    node.setAttribute('class', 'spark-axis');
    node.textContent = value;
    svg.appendChild(node);
  };
  // 底線、最高值的參考線（淡，全是 0 時不畫）、頭尾時間。
  line(PAD.left, y(0), W - PAD.right, y(0), 'spark-base');
  if (peak > 0) line(PAD.left, y(max), W - PAD.right, y(max), 'spark-grid');
  const idle = '最高 ' + format(peak);
  readout.textContent = idle;
  text(PAD.left, H - 4, clock(points[0].at), 'start');
  text(W - PAD.right, H - 4, clock(points[points.length - 1].at), 'end');

  let d = '';
  let pen = false;
  points.forEach((point, i) => {
    const v = values[i];
    if (v === null) { pen = false; return; }
    d += (pen ? 'L' : 'M') + x(point.at.getTime()).toFixed(1) + ' ' + y(v).toFixed(1) + ' ';
    pen = true;
  });
  const path = document.createElementNS(SVG, 'path');
  path.setAttribute('d', d.trim());
  path.setAttribute('class', 'spark-line');
  svg.appendChild(path);

  // 滑過去：最近的時間點，十字線 + 點 + 提示。
  const cross = line(0, PAD.top, 0, y(0), 'spark-cross');
  cross.style.display = 'none';
  const dot = document.createElementNS(SVG, 'circle');
  dot.setAttribute('r', '4');
  dot.setAttribute('class', 'spark-dot');
  dot.style.display = 'none';
  svg.appendChild(dot);
  const hit = document.createElementNS(SVG, 'rect');
  hit.setAttribute('x', '0'); hit.setAttribute('y', '0');
  hit.setAttribute('width', W); hit.setAttribute('height', H);
  hit.setAttribute('class', 'spark-hit');
  svg.appendChild(hit);
  const show = (event) => {
    const rect = svg.getBoundingClientRect();
    const px = ((event.clientX - rect.left) / rect.width) * W;
    let best = 0;
    points.forEach((point, i) => {
      if (Math.abs(x(point.at.getTime()) - px) < Math.abs(x(points[best].at.getTime()) - px)) best = i;
    });
    const cx = x(points[best].at.getTime());
    cross.setAttribute('x1', cx); cross.setAttribute('x2', cx);
    cross.style.display = '';
    const v = values[best];
    if (v === null) dot.style.display = 'none';
    else { dot.setAttribute('cx', cx); dot.setAttribute('cy', y(v)); dot.style.display = ''; }
    readout.textContent = clock(points[best].at) + '　' + (v === null ? '沒有請求' : format(v));
  };
  const hide = () => { cross.style.display = 'none'; dot.style.display = 'none'; readout.textContent = idle; };
  hit.addEventListener('pointermove', show);
  hit.addEventListener('pointerleave', hide);
  box.appendChild(svg);
  return box;
}

function tile(label, value, note) {
  const node = el('div', 'stat-tile');
  node.appendChild(el('span', 'stat-label', label));
  node.appendChild(el('span', 'stat-value mono', value));
  if (note) node.appendChild(el('span', 'text-xs text-secondary', note));
  return node;
}

export function mount(root, props = {}) {
  root.innerHTML = FRAME;
  const appName = props.appName;
  const errorSlot = root.querySelector('[data-mx-error]');
  const pods = root.querySelector('[data-mx-pods]');
  const traffic = root.querySelector('[data-mx-traffic]');
  const button = root.querySelector('[data-mx-refresh]');

  const renderPods = (data) => {
    pods.replaceChildren();
    if (data.pods.length === 0) {
      pods.appendChild(el('p', 'empty-text', USAGE_NOTE[data.usageUnavailable] || 'k3s 上目前沒有在跑的副本。'));
      return;
    }
    const header = el('div', 'data-row data-row--header data-row--usage');
    for (const text of ['副本', '版本', 'CPU（m = 千分之一核）', '記憶體']) header.appendChild(el('span', null, text));
    pods.appendChild(header);
    for (const pod of data.pods) {
      const row = el('div', 'data-row data-row--usage');
      row.appendChild(el('code', 'mono text-break', pod.pod));
      row.appendChild(el('span', 'mono', pod.revision ? 'v' + pod.revision : '—'));
      if (pod.cpuMillicores === null && pod.memoryMib === null) {
        row.appendChild(el('span', 'text-secondary', '剛起來，還沒有數字'));
        row.appendChild(el('span', 'text-secondary', '—'));
      } else {
        row.appendChild(meter(pod.cpuMillicores, pod.cpuLimitMillicores, pod.cpuPercent, 'm'));
        row.appendChild(meter(pod.memoryMib, pod.memoryLimitMib, pod.memoryPercent, 'Mi'));
      }
      pods.appendChild(row);
    }
  };

  const renderTraffic = (data) => {
    traffic.replaceChildren();
    const t = data.traffic;
    if (!t) {
      traffic.appendChild(el('p', 'empty-text', TRAFFIC_NOTE[data.trafficUnavailable] || '看不到流量。'));
      return;
    }
    const tiles = el('div', 'stat-tiles');
    tiles.append(
      tile('請求數', String(t.requests)),
      tile('5xx 比例', percent(t.errorRatio), t.errors5xx + ' 個 5xx'),
      tile('回應時間 P95', t.p95Ms === null ? '—' : fmt(t.p95Ms) + ' ms', '95% 的請求在這之內回完'),
    );
    traffic.appendChild(tiles);
    const charts = el('div', 'spark-grid-row');
    charts.append(
      lineChart('每分鐘請求數', t.points, (p) => p.requestsPerMinute, (v) => fmt(v, v < 10 ? 1 : 0)),
      lineChart('5xx 比例', t.points, (p) => p.errorRatio, percent),
      lineChart('回應時間 P95（ms）', t.points, (p) => p.p95Ms, (v) => fmt(v) + ' ms'),
    );
    traffic.appendChild(charts);
    traffic.appendChild(el('p', 'field-hint spark-note',
      '每點是前 5 分鐘的平均。只算從網址進來的請求。更久以前的數字與 log 在監控的 Grafana「Applications」儀表板。（'
      + formatDateTime(data.observedAt) + '）'));
  };

  const load = async () => {
    button.disabled = true;
    errorSlot.hidden = true;
    try {
      const data = await getAppMetrics(appName);
      renderPods(data);
      renderTraffic(data);
    } catch (error) {
      if (!(error instanceof ApiError)) throw error;
      errorSlot.replaceChildren(createErrorBox(error));
      errorSlot.hidden = false;
    } finally {
      button.disabled = false;
    }
  };

  button.addEventListener('click', load);
  load();

  return {
    refresh: load,
    destroy() {
      button.removeEventListener('click', load);
      root.replaceChildren();
    },
  };
}
