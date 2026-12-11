/* 微信适配器设置页：AstrBot 插件页（bridge SDK）+ 深色/浅色主题。 */
(() => {
  "use strict";

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));
  const form = $("#cfg");
  const bridge = window.AstrBotPluginView;
  const TAB_META = {
    overview: ["概览", "运行状态、功能开关与最近一次错误"],
    connection: ["连接", "消息源、轮询与 WeFlow 回退"],
    sessions: ["会话", "轮询白名单、机器人与主人别名"],
    send: ["发送", "无焦点发送引擎与测试"],
    voice: ["语音", "总开关、TTS、Soundpad 与失败降级"],
    fullscreen: ["全屏守门", "全屏暂存、QQ 确认与游戏识别"],
    advanced: ["高级", "媒体、补投、状态文件与诊断"],
    logs: ["日志", "插件最近 500 行"],
  };
  const LIST_KEYS = new Set([
    "sessions", "bot_nicknames", "owner_names",
    "fullscreen_game_classes", "fullscreen_game_processes",
  ]);
  const SECRET_KEYS = ["weflow_access_token", "voice_tts_token"];

  let lastState = null;
  let dirty = false;
  let currentTab = "overview";
  let toastTimer = 0;

  // ── bridge 封装 ────────────────────────────────────────────────────────────
  function unwrap(res) {
    if (res && typeof res === "object" && "success" in res) {
      if (res.success === false) throw new Error(res.error || "请求失败");
      return res.data;
    }
    return res;
  }
  async function apiGet(path, params) {
    if (!bridge) throw new Error("Bridge SDK 未就绪");
    return unwrap(await bridge.apiGet(path, params || {}));
  }
  async function apiPost(path, body) {
    if (!bridge) throw new Error("Bridge SDK 未就绪");
    return unwrap(await bridge.apiPost(path, body || {}));
  }

  function applyTheme(isDark) {
    if (typeof isDark !== "boolean") return;
    document.documentElement.dataset.theme = isDark ? "dark" : "light";
  }

  // ── 标签页 ─────────────────────────────────────────────────────────────────
  function switchTab(name) {
    currentTab = name;
    $$("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.tab === name));
    $$(".panel").forEach((p) => p.classList.toggle("on", p.dataset.panel === name));
    const meta = TAB_META[name] || ["", ""];
    $("#tab-title").textContent = meta[0];
    $("#tab-sub").textContent = meta[1];
    if (name === "logs") loadLogs();
  }

  // ── 状态渲染 ───────────────────────────────────────────────────────────────
  function fmtTime(ts) {
    const n = Number(ts || 0);
    if (!n) return "—";
    const d = new Date(n * 1000);
    const p = (x) => String(x).padStart(2, "0");
    return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
  }

  function tone(state) {
    if (state === "up") return "ok";
    if (state === "degraded" || state === "starting") return "warn";
    if (state === "down") return "bad";
    return "";
  }

  function renderStatus(s) {
    if (!s) return;
    const t = tone(s.state);
    const label = { up: "在线", starting: "启动中", degraded: "降级", down: "离线" }[s.state] || "未知";
    const pill = $("#state-pill");
    pill.textContent = label;
    pill.className = `pill ${t}`;
    $("#ov-state").textContent = label;
    $("#ov-state").style.color = t === "ok" ? "var(--accent)" : t === "bad" ? "var(--bad)" : t === "warn" ? "var(--warn)" : "var(--text)";
    $("#ov-error").textContent = s.lastError || (s.state === "up" ? "运行正常" : "等待心跳…");

    $("#ov-source").textContent = s.source === "wcdb" ? "WCDB 直读" : s.source === "weflow" ? "WeFlow 推送" : (s.source || "—");
    $("#ov-db").textContent = s.dbOpen === true ? "已开库" : s.dbOpen === false ? "失败" : "—";
    $("#ov-db").style.color = s.dbOpen === true ? "var(--accent)" : s.dbOpen === false ? "var(--bad)" : "";
    $("#ov-client").textContent = s.clientRunning === true ? "运行中" : s.clientRunning === false ? "未运行" : "—";
    $("#ov-client").style.color = s.clientRunning === false ? "var(--warn)" : "";
    $("#ov-pid").textContent = s.helperPid || "—";
    $("#ov-poll").textContent = s.pollSec ? `${s.pollSec}s` : "—";
    $("#ov-backend").textContent = s.sendBackend || "—";
    $("#ov-sender").textContent = s.senderReady === true ? "就绪" : s.senderReady === false ? "未就绪" : "待首次发送";
    $("#ov-sender").style.color = s.senderReady === false ? "var(--bad)" : "";
    $("#ov-win").textContent = s.windowOffscreen === true ? "屏外 ✓" : s.windowOffscreen === false ? "屏内/找不到" : "—";
    $("#ov-win").style.color = s.windowOffscreen === false ? "var(--bad)" : s.windowOffscreen === true ? "var(--accent)" : "";
    $("#ov-sessions").textContent = `${s.sessions || 0} 个`;
    $("#ov-counts").textContent = `${s.inCount || 0} / ${s.outCount || 0}`;
    $("#ov-last").textContent = fmtTime(s.lastMsgAt);
    $("#ov-last-text").textContent = `最近一条消息：${s.lastMsgText || "—"}`;

    const dot = $("#conn-dot");
    dot.className = `dot ${t}`;
    $("#conn-text").textContent = s.state === "up" ? "适配器在线" : label;
  }

  // ── 表单 ───────────────────────────────────────────────────────────────────
  function renderFeatures(cfg) {
    const box = $("#feature-strip");
    if (!box || !cfg) return;
    const items = [
      ["消息源", cfg.source_mode === "wcdb" ? "WCDB 直读" : cfg.source_mode === "weflow" ? "WeFlow SSE" : "WCDB + 回退", "ok"],
      ["语音", cfg.voice_enabled ? (cfg.voice_backend === "vbcable" ? "VB-Cable" : "Soundpad") : "关闭", cfg.voice_enabled ? "ok" : "off"],
      ["全屏暂存", cfg.fullscreen_defer_enabled ? `${cfg.fullscreen_defer_max_min || 480} 分钟` : "关闭", cfg.fullscreen_defer_enabled ? "ok" : "off"],
      ["QQ 确认", cfg.fullscreen_confirm_qq_enabled ? "开启" : "关闭", cfg.fullscreen_confirm_qq_enabled ? "ok" : "off"],
      ["TTS", cfg.voice_tts_appid || cfg.voice_tts_token_set ? "已配置" : "未配置", cfg.voice_tts_appid || cfg.voice_tts_token_set ? "ok" : "warn"],
      ["白名单", `${(cfg.sessions || []).length} 个会话`, (cfg.sessions || []).length ? "ok" : "warn"],
    ];
    box.textContent = "";
    items.forEach(([label, value, tone]) => {
      const cell = document.createElement("div");
      cell.className = "feature";
      const span = document.createElement("span");
      span.textContent = label;
      const b = document.createElement("b");
      b.className = tone;
      b.textContent = value;
      cell.append(span, b);
      box.appendChild(cell);
    });
  }

  function fillForm(cfg) {
    if (!cfg) return;
    renderFeatures(cfg);
    $$("[name]", form).forEach((el) => {
      const name = el.name;
      if (!(name in cfg)) return;
      if (el.type === "checkbox") el.checked = !!cfg[name];
      else if (LIST_KEYS.has(name)) el.value = (cfg[name] || []).join(name === "bot_nicknames" || name === "owner_names" ? ", " : "\n");
      else if (SECRET_KEYS.includes(name)) {
        el.value = cfg[name] || "";
        el.dataset.masked = cfg[`${name}_set`] ? "1" : "";
        el.dataset.touched = "";
        const hint = $(`#${name === "weflow_access_token" ? "token-hint" : "voice-token-hint"}`);
        if (hint) hint.textContent = cfg[`${name}_set`]
          ? "已配置；留空/不改则保持原值，清空后再保存＝删除"
          : "未配置";
      } else el.value = cfg[name] ?? "";
    });
  }

  function collectForm() {
    const out = {};
    $$("[name]", form).forEach((el) => {
      const name = el.name;
      if (el.type === "checkbox") out[name] = !!el.checked;
      else if (LIST_KEYS.has(name)) {
        out[name] = el.value.split(/\n|,/).map((x) => x.trim()).filter(Boolean);
      } else if (el.type === "number") {
        const n = parseInt(el.value, 10);
        out[name] = Number.isNaN(n) ? 0 : n;
      } else if (SECRET_KEYS.includes(name)) {
        out[name] = el.dataset.touched ? el.value.trim() : "__KEEP__";
      } else {
        out[name] = el.value;
      }
    });
    return out;
  }

  async function save() {
    const btn = $("#save-btn");
    btn.disabled = true;
    try {
      const res = await apiPost("config", { config: collectForm() });
      dirty = false;
      SECRET_KEYS.forEach((name) => {
        const el = $(`[name="${name}"]`, form);
        if (el) el.dataset.touched = "";
      });
      if (res && res.config) fillForm(res.config);
      if (res && res.status) renderStatus(res.status);
      const changed = res && res.applied && res.applied.changed;
      toast(changed && changed.length ? `已保存并热应用：${changed.join(" / ")}` : "已保存");
    } catch (err) {
      toast(`保存失败：${err.message || err}`, true);
    } finally {
      btn.disabled = false;
    }
  }

  // ── 会话选择器 ─────────────────────────────────────────────────────────────
  function splitSessions(text) {
    return String(text || "").split(/\n|,/).map((x) => x.trim()).filter(Boolean);
  }

  function renderSessionList(items) {
    const box = $("#session-list");
    box.textContent = "";
    if (!items || !items.length) {
      box.innerHTML = '<div class="note">没有拉到会话。确认 source_mode=auto/wcdb 且助手已开库。</div>';
      return;
    }
    const current = splitSessions($('[name="sessions"]', form).value);
    items.forEach((item) => {
      const id = String(item.username || "");
      const row = document.createElement("div");
      row.className = "session-item" + (current.includes(id) ? " on" : "");
      row.dataset.id = id;
      const who = document.createElement("div");
      who.className = "who";
      const name = document.createElement("b");
      name.textContent = item.nickname || "(无昵称)";
      const sub = document.createElement("span");
      sub.textContent = id;
      who.append(name, sub);
      const tag = document.createElement("div");
      tag.className = "tag";
      tag.textContent = `${id.endsWith("@chatroom") ? "群" : "私聊"} · ${item.last ? fmtTime(item.last) : "—"}`;
      row.append(who, tag);
      row.addEventListener("click", () => toggleSession(id));
      box.appendChild(row);
    });
  }

  function toggleSession(id) {
    const ta = $('[name="sessions"]', form);
    const list = splitSessions(ta.value);
    const i = list.indexOf(id);
    if (i >= 0) list.splice(i, 1);
    else list.push(id);
    ta.value = list.join("\n");
    dirty = true;
    $$(".session-item").forEach((row) => row.classList.toggle("on", list.includes(row.dataset.id)));
    $("#pick-hint").textContent = `已选 ${list.length} 个会话；点「保存并应用」生效`;
  }

  async function pickSessions() {
    $("#pick-hint").textContent = "读取中…";
    try {
      const res = await apiGet("sessions");
      renderSessionList((res && res.items) || []);
      $("#pick-hint").textContent = `库里共 ${res && res.count || 0} 个会话；点一行即可加入/移出`;
    } catch (err) {
      $("#pick-hint").textContent = `读取失败：${err.message || err}`;
    }
  }

  // ── 动作 ───────────────────────────────────────────────────────────────────
  async function doAction(action, extra) {
    try {
      const res = await apiPost("action", { action, ...(extra || {}) });
      if (action === "restart_source") {
        toast("已请求重建源；状态将在几秒内刷新");
        setTimeout(() => loadState(false), 3000);
        return res;
      }
      if (action === "test_open") {
        if (res && res.ok) toast(`开库正常，读到 ${res.sessions || 0} 个会话`);
        else toast(`开库失败：${(res && res.error) || "未知原因"}`, true);
        return res;
      }
      return res;
    } catch (err) {
      toast(`${action} 失败：${err.message || err}`, true);
      throw err;
    }
  }

  async function testSend() {
    const contact = $("#test-contact").value.trim();
    const text = $("#test-text").value.trim();
    const out = $("#send-result");
    if (!contact || !text) {
      out.textContent = "会话与文本都不能为空";
      return;
    }
    out.textContent = "发送中…";
    try {
      const res = await apiPost("action", { action: "test_send", contact, text });
      out.textContent = res && res.ok ? `发送成功 → ${contact}` : `发送失败：${(res && res.error) || "未知"}`;
      out.style.color = res && res.ok ? "var(--accent)" : "var(--bad)";
      if (res && res.status) renderStatus(res.status);
    } catch (err) {
      out.textContent = `发送失败：${err.message || err}`;
      out.style.color = "var(--bad)";
    }
  }

  async function loadLogs() {
    try {
      const res = await apiGet("logs", { lines: 300 });
      const lines = (res && res.lines) || [];
      $("#logs-hint").textContent = `${lines.length} 行`;
      $("#log-box").textContent = lines.length ? lines.join("\n") : "暂无日志";
      $("#log-box").scrollTop = $("#log-box").scrollHeight;
    } catch (err) {
      $("#logs-hint").textContent = `加载失败：${err.message || err}`;
    }
  }

  function copyDiag() {
    const text = JSON.stringify(lastState || {}, null, 2);
    const fallback = () => {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); } catch (_) {}
      ta.remove();
      toast("诊断 JSON 已复制");
    };
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(() => toast("诊断 JSON 已复制"), fallback);
    } else fallback();
  }

  // ── 状态轮询 ───────────────────────────────────────────────────────────────
  async function loadState(fill) {
    try {
      const res = await apiGet("state");
      lastState = res;
      if (res && res.status) renderStatus(res.status);
      if (fill || !dirty) {
        fillForm(res && res.config);
        dirty = false;
      }
      $("#conn-dot").className = `dot ${tone(res && res.status && res.status.state)}`;
    } catch (err) {
      $("#state-pill").textContent = "离线";
      $("#state-pill").className = "pill bad";
      $("#ov-state").textContent = "读取失败";
      $("#ov-error").textContent = err.message || String(err);
      $("#conn-dot").className = "dot bad";
      $("#conn-text").textContent = "插件未响应";
    }
  }

  // ── 提示 ───────────────────────────────────────────────────────────────────
  function toast(msg, bad) {
    const el = $("#toast");
    el.textContent = msg;
    el.className = `toast on${bad ? " bad" : ""}`;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.className = "toast"; }, 2800);
  }

  // ── 启动 ───────────────────────────────────────────────────────────────────
  function bind() {
    $$("#nav button").forEach((b) => b.addEventListener("click", () => switchTab(b.dataset.tab)));
    $("#save-btn").addEventListener("click", save);
    form.addEventListener("input", () => { dirty = true; });
    form.addEventListener("change", () => { dirty = true; });
    form.addEventListener("submit", (e) => { e.preventDefault(); save(); });
    SECRET_KEYS.forEach((name) => {
      const token = $(`[name="${name}"]`, form);
      if (!token) return;
      token.addEventListener("focus", () => {
        if (token.dataset.masked) {
          token.value = "";
          token.dataset.masked = "";
        }
        token.dataset.touched = "1";
      });
    });
    $$("[data-action]").forEach((b) => b.addEventListener("click", () => doAction(b.dataset.action)));
    $("#pick-sessions").addEventListener("click", pickSessions);
    $("#test-send").addEventListener("click", testSend);
    $$("#copy-diag, #copy-diag-2").forEach((b) => b.addEventListener("click", copyDiag));
    $("#refresh-logs").addEventListener("click", loadLogs);
  }

  async function boot() {
    bind();
    if (bridge && bridge.onContext) bridge.onContext((ctx) => applyTheme(ctx && ctx.isDark));
    if (bridge && bridge.ready) {
      try { await Promise.race([bridge.ready(), new Promise((r) => setTimeout(r, 2000))]); } catch (_) {}
    }
    await loadState(true);
    setInterval(() => loadState(false), 10000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
