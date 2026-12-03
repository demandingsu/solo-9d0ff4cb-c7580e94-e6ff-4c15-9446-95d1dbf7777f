/* 跳高叫号台叫号页脚本：慢网连续记分。
 *
 * 纯函数部分（hjApply/hjNextCall/hjReplay）与 app/engine.py 规则一一对应，
 * 供页面在本页赛况上“预演”刚选的结果，也供 tests/test_board_js.js 对拍。
 *
 * 页面状态机：
 *   confirmed  服务器确认的赛况（页面载入或回执/轮询带回来的权威数据）
 *   inflight   已提交、等待回执的一笔（最多一笔）
 *   prefill    首笔回执到达前预填的一笔（最多一笔，确认后才续交）
 *   paused     首笔回执超时/丢失后为 true：暂停续交，提示到流水核对
 */
"use strict";

/* ================= 纯函数：规则引擎的 JS 对应版 ================= */

function hjApply(call, result, strike, alive, doneHeight) {
  const aid = call.athlete_id, hid = call.height_id;
  if (result === "fail") {
    strike[aid] = (strike[aid] || 0) + 1;
    if (strike[aid] >= 3) {
      alive.delete(aid);
      doneHeight.get(aid).add(hid); // 淘汰同时结束本高度待跳身份
    }
  } else if (result === "clear") {
    strike[aid] = 0;
    doneHeight.get(aid).add(hid);
  } else if (result === "pass") {
    doneHeight.get(aid).add(hid); // 免跳保留连续失败计数
  }
}

function hjNextCall(athletes, heights, alive, doneHeight) {
  for (const h of heights) {
    for (const a of athletes) {
      if (alive.has(a.id) && !doneHeight.get(a.id).has(h.id)) {
        return { athlete_id: a.id, height_id: h.id };
      }
    }
  }
  return null;
}

function hjReplay(athletes, heights, attempts) {
  const as = [...athletes].sort((x, y) => x.ord - y.ord);
  const hs = [...heights].sort((x, y) => x.ord - y.ord);
  const atts = [...attempts].sort((x, y) => x.seq - y.seq);
  const strike = {}, alive = new Set(), doneHeight = new Map();
  for (const a of as) {
    strike[a.id] = 0;
    alive.add(a.id);
    doneHeight.set(a.id, new Set());
  }
  for (const att of atts) {
    hjApply(att, att.result, strike, alive, doneHeight);
  }
  const current = as.length && hs.length ? hjNextCall(as, hs, alive, doneHeight) : null;
  return {
    seq: atts.length + 1,
    current,
    alive,
    strike,
    doneHeight,
    finished: current === null,
  };
}

/* ================= 页面状态机（仅浏览器环境） ================= */

let boardBooted = false;

if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initBoard);
  } else {
    initBoard(); // 脚本晚于解析完成才加载时直接启动
  }
}

function initBoard() {
  if (boardBooted) return; // 防止 DOMContentLoaded 与直接启动重复初始化
  boardBooted = true;
  const boot = window.BOARD_BOOT;
  if (!boot || !boot.state) return;

  const LABELS = boot.labels || { clear: "过杆", fail: "失败", pass: "免跳" };
  let confirmed = boot.state;          // 服务器确认的权威赛况
  let inflight = null;                 // 已提交待回执的一笔
  let prefill = null;                  // 已预填待续交的一笔
  let paused = false;                  // 回执收不到：暂停续交
  let lastError = null;                // 红色提示（被拒/对不上/核对结果）
  let lastInfo = null;                 // 绿色提示（入账确认）
  let inflightAbort = null;

  const $ = (id) => document.getElementById(id);
  const esc = (s) =>
    String(s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c])
    );
  const labelOf = (r) => LABELS[r] || r;
  const athleteName = (id) => {
    const a = (confirmed.athletes || []).find((x) => x.id === id);
    return a ? a.name : "#" + id;
  };
  const heightValue = (id) => {
    const h = (confirmed.heights || []).find((x) => x.id === id);
    return h ? h.value : "#" + id;
  };

  /* ---------- 视图计算 ---------- */

  // 在已确认赛况上叠加本地笔，重放出“预计”叫号
  function predictAfter(extraEntries) {
    const rep = hjReplay(
      confirmed.athletes,
      confirmed.heights,
      (confirmed.attempts || []).concat(extraEntries)
    );
    return rep;
  }

  // 当前按钮所针对的叫号：无在途=权威叫号；有在途=叠加在途后的预计叫号
  function viewCall() {
    if (!inflight) {
      return {
        seq: confirmed.seq,
        current: confirmed.current
          ? { athlete_id: confirmed.current.athlete_id, height_id: confirmed.current.height_id }
          : null,
        predicted: false,
      };
    }
    const rep = predictAfter([inflight]);
    return { seq: rep.seq, current: rep.current, predicted: true };
  }

  /* ---------- 渲染 ---------- */

  function render() {
    const ready = confirmed.ready !== false && (confirmed.athletes || []).length > 0;
    const view = ready ? viewCall() : { seq: 0, current: null, predicted: false };
    const busy = !!(inflight || prefill);
    document.body.classList.toggle("busy", busy);

    // 叫号卡
    $("meet-num").textContent = confirmed.meet_id != null ? confirmed.meet_id : "-";
    $("seq-num").textContent = view.seq || "-";
    const badge = $("call-badge");
    if (!ready) {
      $("cur-name").textContent = "本场已清空";
      $("cur-height").textContent = "—";
      badge.textContent = "";
      $("queue-info").textContent = "名单已清空重开，请前往“名单/高度录入”页重新开赛。";
    } else if (!view.current) {
      $("cur-name").textContent = "比赛结束";
      $("cur-height").textContent = "—";
      badge.textContent = "";
    } else {
      $("cur-name").textContent = athleteName(view.current.athlete_id);
      $("cur-height").textContent = heightValue(view.current.height_id);
      if (view.predicted) {
        badge.textContent = "预计下一跳 · 待第 " + inflight.seq + " 笔回执";
        badge.className = "badge badge-warn";
      } else {
        badge.textContent = "已确认";
        badge.className = "badge badge-ok";
      }
    }

    // 按钮：暂停、比赛结束、或未开赛时禁用；有在途且仍有人待跳时可预填
    const canClick = ready && !paused && !!view.current;
    document.querySelectorAll("#score-buttons button").forEach((b) => {
      b.disabled = !canClick;
    });

    // 在途/预填说明
    if (ready) {
      const lines = [];
      if (inflight) {
        lines.push(
          "在途：第 " + inflight.seq + " 笔 " + athleteName(inflight.athlete_id) +
          " / 高度 " + heightValue(inflight.height_id) + " —— " + labelOf(inflight.result) +
          (paused ? "，回执未到，已暂停续交" : "，已提交，等待回执…")
        );
      }
      if (prefill) {
        lines.push(
          "已预填：第 " + prefill.seq + " 笔 " + athleteName(prefill.athlete_id) +
          " / 高度 " + heightValue(prefill.height_id) + " —— " + labelOf(prefill.result) +
          "（首笔确认入账后自动续交；再点结果按钮可更改预填）"
        );
      }
      if (!inflight && !prefill) {
        lines.push("点击结果即提交；回执未到前可再预填一笔，慢网也能连续记分。");
      }
      $("queue-info").innerHTML = lines.map(esc).join("<br>");
    }

    // 提示区
    $("call-error").style.display = lastError ? "block" : "none";
    $("call-error").textContent = lastError || "";
    $("call-info").style.display = lastInfo ? "block" : "none";
    $("call-info").textContent = lastInfo || "";
    $("call-warn").style.display = paused ? "block" : "none";

    renderGrid();
    renderLedger();
  }

  function renderGrid() {
    const wrap = $("grid-wrap");
    const st = confirmed;
    if (st.ready === false || !(st.athletes || []).length) {
      wrap.innerHTML = '<p class="muted">暂无赛况。</p>';
      return;
    }
    const grid = {};
    (st.attempts || []).forEach((a) => {
      (grid[a.athlete_id] = grid[a.athlete_id] || {})[a.height_id] = a;
    });
    let html = "<table><thead><tr><th>选手</th>" +
      st.heights.map((h) => "<th>" + esc(h.value) + "</th>").join("") +
      "<th>连续失败</th><th>状态</th></tr></thead><tbody>";
    for (const a of st.athletes) {
      const alive = (st.alive || []).includes(a.id);
      html += '<tr class="' + (alive ? "" : "out") + '"><td>' + esc(a.name) + "</td>";
      for (const h of st.heights) {
        const att = (grid[a.id] || {})[h.id];
        if (att) {
          const opts = ["clear", "fail", "pass"].map((r) =>
            '<option value="' + r + '"' + (r === att.result ? " selected" : "") + ">" +
            esc(labelOf(r)) + "</option>"
          ).join("");
          html += "<td>" +
            '<span class="tag tag-' + att.result + '">' + esc(labelOf(att.result)) + "</span>" +
            '<form method="post" action="' + esc(boot.correctUrl) + '" class="inline">' +
            '<input type="hidden" name="meet_id" value="' + st.meet_id + '">' +
            '<input type="hidden" name="seq" value="' + att.seq + '">' +
            '<select name="result" class="btn-small" style="width:auto;padding:4px">' + opts + "</select>" +
            '<button class="btn btn-small btn-ghost">改判</button></form>' +
            '<div class="muted">#' + att.seq + "</div></td>";
        } else {
          html += "<td>—</td>";
        }
      }
      html += "<td>" + (st.strike ? st.strike[a.id] : 0) + "</td><td>" +
        (alive ? "在赛" : "淘汰") + "</td></tr>";
    }
    html += "</tbody></table>";
    wrap.innerHTML = html;
    $("grid-lock-hint").style.display = inflight || prefill ? "block" : "none";
  }

  function renderLedger() {
    const wrap = $("ledger-wrap");
    let html = "<table><thead><tr><th>笔号</th><th>选手</th><th>高度</th><th>结果</th><th>状态</th></tr></thead><tbody>";
    const pendRow = (e, status, cls) =>
      '<tr class="pending-row ' + cls + '"><td>' + e.seq + "</td><td>" +
      esc(athleteName(e.athlete_id)) + "</td><td>" + esc(heightValue(e.height_id)) + "</td><td>" +
      '<span class="tag tag-' + e.result + '">' + esc(labelOf(e.result)) + "</span></td><td>" +
      esc(status) + "</td></tr>";
    if (prefill) html += pendRow(prefill, "已预填·待续交", "pending-prefill");
    if (inflight) html += pendRow(inflight, paused ? "回执未到·已暂停" : "待回执", "pending-inflight");
    const atts = (confirmed.attempts || []).slice().reverse();
    for (const a of atts) {
      html += "<tr><td>" + a.seq + "</td><td>" + esc(athleteName(a.athlete_id)) + "</td><td>" +
        esc(heightValue(a.height_id)) + '</td><td><span class="tag tag-' + a.result + '">' +
        esc(labelOf(a.result)) + '</span></td><td class="muted">已入账</td></tr>';
    }
    if (!atts.length && !inflight && !prefill) {
      html += '<tr><td colspan="5" class="muted">暂无记录</td></tr>';
    }
    html += "</tbody></table>";
    wrap.innerHTML = html;
  }

  /* ---------- 提交与回执 ---------- */

  function onScore(result) {
    lastError = null;
    lastInfo = null;
    if (paused) return;
    if (!inflight) {
      if (!confirmed.current) return;
      submit({
        meet_id: confirmed.meet_id,
        seq: confirmed.seq,
        athlete_id: confirmed.current.athlete_id,
        height_id: confirmed.current.height_id,
        result: result,
      });
      return;
    }
    // 首笔回执未到：若仍有人待跳，预填一笔试跳结果（再点可改）
    const rep = predictAfter([inflight]);
    if (!rep.current) return;
    prefill = {
      meet_id: confirmed.meet_id,
      seq: rep.seq,
      athlete_id: rep.current.athlete_id,
      height_id: rep.current.height_id,
      result: result,
    };
    render();
  }

  async function submit(entry) {
    inflight = entry;
    render();
    inflightAbort = new AbortController();
    const timer = setTimeout(() => inflightAbort.abort(), boot.receiptTimeoutMs);
    let data = null;
    try {
      const resp = await fetch(boot.scoreUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(entry),
        signal: inflightAbort.signal,
        cache: "no-store",
      });
      data = await resp.json();
    } catch (e) {
      data = null; // 超时或断网：首笔回执收不到
    } finally {
      clearTimeout(timer);
    }

    if (!inflight || inflight.seq !== entry.seq) {
      // 重新同步已接管；若迟到的回执显示已入账，采用其权威状态
      if (data && data.ok && data.state) {
        confirmed = data.state;
        render();
      }
      return;
    }
    if (data === null) {
      paused = true; // 暂停续交，提示裁判到流水核对
      render();
      return;
    }
    inflight = null;
    if (data.ok) {
      confirmed = data.state;
      paused = false;
      lastInfo = "第 " + entry.seq + " 笔已入账：" + labelOf(entry.result);
      if (prefill) {
        const p = prefill;
        prefill = null;
        submit(p); // 首笔确认入账后才续交预填笔
        return;
      }
      render();
    } else {
      const hadPrefill = !!prefill;
      prefill = null; // 首笔被拒或叫号对不上：丢弃预填
      if (data.state) confirmed = data.state;
      paused = false;
      lastError =
        "第 " + entry.seq + " 笔未入账：" + (data.reason || "被服务器拒绝") +
        (hadPrefill ? "；本页预填的一笔已一并丢弃" : "");
      render();
    }
  }

  // 到流水核对：拉取权威赛况，确认在途笔是否入账后恢复或重录
  async function resync() {
    let s = null;
    try {
      s = await (await fetch(boot.stateUrl, { cache: "no-store" })).json();
    } catch (e) {
      return; // 网络仍不通，下轮再试
    }
    if (inflight) {
      const landed = (s.attempts || []).some(
        (a) =>
          a.seq === inflight.seq &&
          a.athlete_id === inflight.athlete_id &&
          a.height_id === inflight.height_id &&
          a.result === inflight.result
      );
      if (landed) {
        confirmed = s;
        inflight = null;
        paused = false;
        lastError = null;
        lastInfo = "流水核对：该笔已入账，继续。";
        if (prefill) {
          const p = prefill;
          prefill = null;
          submit(p);
          return;
        }
        render();
        return;
      }
      const note = "流水核对：第 " + inflight.seq + " 笔未入账（回执丢失或被拒）";
      const hadPrefill = !!prefill;
      inflight = null;
      prefill = null;
      paused = false;
      confirmed = s;
      lastError = note + (hadPrefill ? "，本页预填已丢弃" : "") + "；请按当前叫号重新录入";
      render();
      return;
    }
    confirmed = s;
    prefill = null;
    paused = false;
    render();
  }

  async function poll() {
    if (inflight && !paused) return; // 等回执，不打扰
    if (paused) {
      resync(); // 暂停期间自动到流水核对
      return;
    }
    if (inflight || prefill) return;
    let s = null;
    try {
      s = await (await fetch(boot.stateUrl, { cache: "no-store" })).json();
    } catch (e) {
      return;
    }
    // 其它页面推进了叫号、或本场被清空重开：跟随权威赛况
    if (s.ready !== confirmed.ready || s.meet_id !== confirmed.meet_id || s.seq !== confirmed.seq) {
      confirmed = s;
      render();
    }
  }

  /* ---------- 事件绑定 ---------- */

  document.querySelectorAll("#score-buttons button").forEach((b) => {
    b.addEventListener("click", () => onScore(b.dataset.result));
  });
  $("resync-btn").addEventListener("click", resync);
  setInterval(poll, 2500);
  render();
}

/* node 对拍测试用（浏览器里无 module，自动跳过） */
if (typeof module !== "undefined" && module.exports) {
  module.exports = { hjApply, hjNextCall, hjReplay };
}
