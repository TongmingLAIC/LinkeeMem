/* LinkeeMem 内置页面：看一个库里都有什么。
 *
 * 原生写法，不依赖任何库，也不构建。页面上所有文字都通过 textContent 写进去，不拼 HTML。
 * 页面本身不带数据，数据由这里带着令牌去 /admin 取；令牌只放在 sessionStorage，关掉标签页就没了。 */
(function () {
  "use strict";

  const TOKEN_KEY = "linkee.console.token";
  const SVG = "http://www.w3.org/2000/svg";
  const DAY = 86400;
  const LIMIT = 500;
  const KINDS = [
    ["fact", "事实"], ["preference", "偏好"], ["decision", "决定"], ["workflow", "流程"],
    ["summary", "总结"], ["experience", "经验"], ["skill", "技能"],
  ];
  const KIND_CLASS = {
    fact: "tag-blue", preference: "tag-gold", decision: "tag-purple", workflow: "tag-cyan",
    summary: "tag-geekblue", experience: "tag-volcano", skill: "tag-green",
  };
  const REVIEW = { pending: ["待评测", "tag-gold"], approved: ["已通过", "tag-green"], rejected: ["已驳回", "tag-default"] };
  const SECTIONS = [
    ["overview", "总览"], ["memories", "记忆"], ["shortcuts", "常用语与沉淀"], ["kb", "知识库"],
    ["db", "数据表"], ["graph", "图谱"], ["skills", "技能"], ["requests", "请求记录"],
    ["conflicts", "冲突"], ["tidy", "整理建议"],
  ];
  const RANGES = [[0, "全部时间"], [7, "近 7 天"], [30, "近 30 天"], [90, "近 90 天"]];
  const SORTS = [["created", "最新写入"], ["updated", "最近更新"], ["recall", "召回最多"]];
  const LAYERS = [["", "全部"], ["team", "团队共享"], ["member", "个人"]];
  const DEVICE_TYPES = {
    phone: "手机", watch: "手表", pc: "电脑", tablet: "平板",
    speaker: "音箱", car: "车机", server: "服务端", unknown: "设备",
  };
  const SCOPES = { profile: "本库", global: "所有库", session: "会话" };
  const DREAM_FIELDS = [
    ["idleSeconds", "空闲多少秒后开始", 0],
    ["accumulateRounds", "攒够几轮对话", 1],
    ["accumulateMaxChars", "单次最多处理多少字", 1],
    ["intervalSeconds", "两次之间间隔多少秒", 1],
  ];

  const state = {
    token: "",
    status: null,
    libraries: [],
    workspace: "",
    section: "overview",
    counts: null,
    filters: { kind: "", layer: "", person: "", device: "", state: "active", range: 0, sort: "created", q: "", applied: "" },
    open: "",
    editing: false,
    draft: "",
    graph: { q: "", entity: "" },
    requests: { tool: "", caller: "", status: "", min_ms: "", since: "", until: "", sort: "time", page: 1 },
    ticket: 0,
  };
  let loginMessage = "";
  let drawer = null;
  let mask = null;

  /* ---- 建页面元素 ---- */

  function h(tag, attrs, ...children) {
    return settle(document.createElement(tag), attrs, children);
  }

  function s(tag, attrs, ...children) {
    return settle(document.createElementNS(SVG, tag), attrs, children);
  }

  function settle(node, attrs, children) {
    // 下拉框要等选项都放进去以后才能选中，所以先记下来。
    const chosen = node.tagName === "SELECT" && attrs ? attrs.value : undefined;
    for (const [key, value] of Object.entries(attrs || {})) {
      if (value === undefined || value === null || value === false) continue;
      if (key === "class") node.setAttribute("class", value);
      else if (key === "text") node.textContent = value;
      else if (key === "value" && node.tagName !== "SELECT") node.value = value;
      else if (key === "checked" || key === "disabled") node[key] = Boolean(value);
      else if (key.startsWith("on") && typeof value === "function") node.addEventListener(key.slice(2).toLowerCase(), value);
      else if (key === "vars") for (const [name, setting] of Object.entries(value)) node.style.setProperty(name, setting);
      else node.setAttribute(key, value === true ? "" : String(value));
    }
    for (const child of children.flat(Infinity)) {
      if (child === undefined || child === null || child === false || child === "") continue;
      node.append(child instanceof Node ? child : document.createTextNode(String(child)));
    }
    if (chosen !== undefined && chosen !== null) node.value = chosen;
    return node;
  }

  function tag(text, cls) {
    return h("span", { class: `tag ${cls || "tag-default"}`, text });
  }

  function kindTag(kind) {
    return tag(kindName(kind), KIND_CLASS[kind] || "tag-default");
  }

  function layerTag(layer, person) {
    return layer === "team" ? tag("团队共享", "tag-blue") : tag(person ? `个人 · ${person}` : "个人", "tag-gold");
  }

  function kv(name, value) {
    return [h("dt", { text: name }), h("dd", { text: value })];
  }

  function select(options, value, onChange, label) {
    return h("label", { class: "field" }, label, h("select", { "aria-label": label, onchange: (event) => onChange(event.target.value), value },
      options.map(([key, text]) => h("option", { value: key, text }))));
  }

  function head(title, description) {
    return h("div", { class: "page-head" }, h("h1", { text: title }), description ? h("p", { text: description }) : null);
  }

  function panelHead(title, description, extra) {
    return h("div", { class: "panel-head" }, h("div", {}, h("h3", { text: title }), description ? h("p", { text: description }) : null), extra);
  }

  function tile(label, value, hint, onClick, gradient) {
    return h("div", { class: `tile${onClick ? " is-link" : ""}`, onclick: onClick }, h("span", { text: label }),
      h("strong", { class: gradient ? "is-gradient" : "", text: value }), hint ? h("small", { text: hint }) : null);
  }

  function chip(label, count, onClick) {
    return h("button", { type: "button", class: "chip", onclick: onClick }, label, h("b", { text: count }));
  }

  function notice(text, kind) {
    return h("div", { class: `notice${kind ? ` notice-${kind}` : ""}`, text });
  }

  function table(headers, rows) {
    return h("table", { class: "table" },
      h("thead", {}, h("tr", {}, headers.map((header) => h("th", { text: header })))),
      h("tbody", {}, rows.map((row) => h("tr", {}, row.map((cell) => h("td", {}, cell))))));
  }

  function bars(days, max) {
    const today = days[days.length - 1].day;
    return h("div", { class: "bars" }, days.map((day) => h("div", {
      class: `bar${day.day === today ? " is-today" : ""}`, title: `${day.day}：${day.count} 条`,
    }, h("i", { vars: { "--h": `${Math.round((day.count / max) * 100)}%` } }))));
  }

  function share(label, value, total) {
    const percent = total ? Math.min(100, Math.round((value / total) * 100)) : 0;
    return h("div", { class: "share-row" }, h("span", { text: `${label} ${value} / ${total || 0}` }),
      h("div", { class: "share" }, h("i", { vars: { "--w": `${percent}%` } })));
  }

  /* ---- 文字和时间 ---- */

  function kindName(kind) {
    return (KINDS.find(([key]) => key === kind) || [kind, kind])[1];
  }

  function fmtTime(seconds) {
    if (!seconds) return "—";
    return new Date(Number(seconds) * 1000).toLocaleString("zh-CN", { hour12: false });
  }

  function fmtIso(value) {
    if (!value) return "—";
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : date.toLocaleString("zh-CN", { hour12: false });
  }

  function fmtDay(value) {
    return value ? String(value).slice(0, 10) : "";
  }

  function relTime(seconds) {
    if (!seconds) return "—";
    const diff = Math.round(Date.now() / 1000 - Number(seconds));
    if (diff < 0) return fmtTime(seconds);
    if (diff < 60) return "刚刚";
    if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
    if (diff < DAY) return `${Math.floor(diff / 3600)} 小时前`;
    if (diff < 30 * DAY) return `${Math.floor(diff / DAY)} 天前`;
    return fmtTime(seconds);
  }

  function fmtSize(bytes) {
    if (bytes === null || bytes === undefined || bytes < 0) return "—";
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1048576) return `${(bytes / 1024).toFixed(1)} KB`;
    return `${(bytes / 1048576).toFixed(1)} MB`;
  }

  /* ---- 取数 ---- */

  function qs(params) {
    const search = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) {
      if (value !== "" && value !== undefined && value !== null) search.set(key, String(value));
    }
    return search.toString();
  }

  function library(path, extra) {
    return `${path}?${qs({ workspace: state.workspace, ...extra })}`;
  }

  async function api(path, { method = "GET", body } = {}) {
    const response = await fetch(path, {
      method,
      headers: { Authorization: `Bearer ${state.token}`, "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (response.status === 401) {
      signOut("令牌不对，请重新粘贴");
      throw new Error("令牌不对，请重新粘贴");
    }
    if (!response.ok) {
      const error = new Error((payload && (payload.error || payload.detail)) || `请求失败（${response.status}）`);
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  // 按钮和链接里的报错变成页面顶部的一行提示，不弹窗。
  async function guarded(action) {
    try {
      await action();
    } catch (error) {
      flash(error.message || "操作失败", "error");
    }
  }

  function flash(message, kind) {
    const content = document.getElementById("content");
    if (!content) return;
    const line = notice(message, kind);
    content.prepend(line);
    setTimeout(() => line.remove(), 5000);
  }

  /* ---- 整体骨架 ---- */

  function render() {
    const root = document.getElementById("root");
    root.replaceChildren();
    if (!state.token) {
      root.append(renderLogin());
      return;
    }
    if (!state.status) {
      root.append(h("p", { class: "note", text: "正在连接记忆库…" }));
      return;
    }
    root.append(renderTop(), renderBody());
    renderSection();
  }

  function renderTop() {
    const team = state.status.mode !== "personal";
    const tools = h("div", { class: "top-tools" }, tag(team ? "团队模式" : "个人模式", team ? "tag-geekblue" : "tag-gold"));
    if (team) {
      const options = state.libraries.map((name) => [name, name]);
      if (!state.libraries.includes(state.workspace)) options.unshift([state.workspace, state.workspace]);
      tools.append(select(options, state.workspace, (name) => {
        state.workspace = name;
        state.counts = null;
        state.graph = { q: "", entity: "" };
        closeDrawer();
        render();
      }, "库"));
    } else {
      tools.append(h("span", { class: "field" }, "库", h("span", { class: "mono", text: state.workspace })));
    }
    tools.append(h("button", { class: "btn", type: "button", onclick: () => signOut(""), text: "断开" }));
    return h("header", { class: "top" },
      h("div", { class: "brand" }, h("span", { class: "brand-mark", text: "lm" }), "LinkeeMem 记忆浏览", h("small", { text: "内置页面" })), tools);
  }

  function renderBody() {
    const nav = h("nav", { class: "nav", "aria-label": "维度" }, SECTIONS.map(([key, label]) => h("button", {
      type: "button", class: key === state.section ? "is-on" : "", onclick: () => go(key),
    }, label, h("span", { class: "count", "data-count": key }))));
    return h("div", { class: "body" }, nav, h("main", { class: "main", id: "content" }));
  }

  function updateNav() {
    const counts = state.counts || {};
    for (const node of document.querySelectorAll("[data-count]")) {
      const value = counts[node.dataset.count];
      node.textContent = value === undefined || value === null ? "" : String(value);
    }
  }

  function sectionFromHash() {
    const section = window.location.hash.slice(1);
    return SECTIONS.some(([key]) => key === section) ? section : "overview";
  }

  function restoreSection() {
    const section = sectionFromHash();
    if (section === state.section) return;
    state.section = section;
    closeDrawer();
    render();
  }

  function go(section, filters) {
    state.section = SECTIONS.some(([key]) => key === section) ? section : "overview";
    const hash = `#${state.section}`;
    if (window.location.hash !== hash) window.location.hash = hash;
    if (filters) state.filters = { ...state.filters, ...filters };
    closeDrawer();
    render();
  }

  function renderSection() {
    const content = document.getElementById("content");
    const ticket = ++state.ticket;
    const view = h("div", { class: "page" });
    content.replaceChildren(view);
    updateNav();
    VIEWS[state.section](view, ticket);
  }

  // 先写一行“加载中”，等数据回来再换成内容；期间用户切走了就不再往里写。
  async function load(view, ticket, requests, build) {
    view.append(h("p", { class: "note", text: "加载中…" }));
    try {
      const data = await Promise.all(requests);
      if (ticket !== state.ticket) return;
      view.replaceChildren(...build(...data).filter(Boolean));
    } catch (error) {
      if (ticket !== state.ticket) return;
      view.replaceChildren(notice(error.message || "加载失败", "error"));
    }
  }

  async function connect() {
    const status = await api("/admin/status");
    state.status = status;
    state.workspace = status.profile;
    state.counts = null;
    state.libraries = status.mode === "personal" ? [] : (await api("/admin/libraries")).items;
    try {
      sessionStorage.setItem(TOKEN_KEY, state.token);
    } catch {
      // 存不了就只在这次打开的页面里有效。
    }
    render();
  }

  function signOut(message) {
    loginMessage = message || "";
    state.token = "";
    state.status = null;
    state.counts = null;
    closeDrawer();
    try {
      sessionStorage.removeItem(TOKEN_KEY);
    } catch {
      // 同上。
    }
    render();
  }

  /* ---- 登录卡 ---- */

  function renderLogin() {
    const input = h("input", { type: "password", placeholder: "粘贴令牌", autocomplete: "off", spellcheck: "false" });
    const error = h("p", { class: `notice notice-error${loginMessage ? "" : " hidden"}`, text: loginMessage });
    const submit = (event) => {
      event.preventDefault();
      const value = input.value.trim();
      if (!value) return;
      loginMessage = "";
      error.classList.add("hidden");
      state.token = value;
      render();
      guarded(async () => {
        try {
          await connect();
        } catch (problem) {
          loginMessage = problem.message || "连不上记忆库";
          state.token = "";
          render();
        }
      });
    };
    return h("div", { class: "login" }, h("div", { class: "login-card" },
      h("div", { class: "login-hero" }, h("h1", { text: "看一个库里都有什么" }),
        h("p", { text: "记忆按类型、层、成员和时间的分布，以及常用语、知识库、数据表、图谱和技能。" })),
      h("form", { class: "login-form", onsubmit: submit },
        h("h2", { text: "连接记忆库" }),
        h("label", {}, "令牌", input),
        error,
        h("button", { class: "btn btn-primary", type: "submit", text: "连接" }),
        h("p", { class: "note", text: "个人模式：令牌是启动日志里“HTTP 令牌文件”指向的那个文件的内容，或者启动时设置的 LINKEE_MCP_TOKEN。" }),
        h("p", { class: "note", text: "团队模式：填管理平台用的 LINKEE_ADMIN_TOKEN。令牌只放在这个标签页里，关掉就没了。" }))));
  }

  /* ---- 总览 ---- */

  function viewOverview(view, ticket) {
    load(view, ticket, [api(library("/admin/overview"))], (data) => {
      const memories = data.memories;
      const experiences = data.experiences;
      const counts = data.counts;
      state.counts = { ...counts, memories: memories.total };
      updateNav();
      const toMemories = (filters) => () => go("memories", filters);
      const peak = Math.max(1, ...memories.byDay.map((day) => day.count));
      return [
        head("总览", `库 ${data.workspace} 里的记忆按类型、层、成员和时间的分布，以及其他几个维度的数量。`),
        h("div", { class: "tiles" },
          tile("记忆", memories.total, `有效 ${memories.active} · 归档 ${memories.archived}`, toMemories({}), true),
          tile("团队共享", memories.byLayer.team || 0, "团队管理员写入，全员可召回", toMemories({ layer: "team" })),
          tile("个人记忆", memories.byLayer.member || 0, "记在成员自己名下", toMemories({ layer: "member" })),
          tile("从未召回", memories.recalled.never, `累计召回 ${memories.recalled.calls} 次`)),
        h("div", { class: "split" },
          h("section", { class: "panel" }, panelHead("按类型", "点一种类型就按它筛选记忆"),
            h("div", { class: "panel-body" }, h("div", { class: "chips" },
              KINDS.map(([kind]) => chip(kindName(kind), memories.byKind[kind] || 0, toMemories({ kind })))))),
          h("section", { class: "panel" }, panelHead("近 30 天写入", "深色的是今天"),
            h("div", { class: "panel-body" }, bars(memories.byDay, peak),
              h("div", { class: "bars-axis" }, h("span", { text: memories.byDay[0].day.slice(5) }), h("span", { text: "今天" }))))),
        h("div", { class: "split" },
          h("section", { class: "panel" }, panelHead("按成员", "个人层的记忆数，前 20 位"),
            memories.byPerson.length ? h("ul", { class: "rows" }, memories.byPerson.slice(0, 20).map((person) => h("li", { class: "is-link", onclick: toMemories({ layer: "member", person: person.person }) },
              h("span", { text: person.person }), h("span", { class: "grow" }), h("span", { class: "meta", text: `${person.count} 条` }))))
              : h("p", { class: "empty", text: "还没有个人层的记忆" })),
          h("section", { class: "panel" }, panelHead("经验和向量", "经验沉淀进来后先待评测；向量决定能不能按语义召回"),
            h("div", { class: "panel-body" },
              h("div", { class: "chips" }, chip("待评测", experiences.pending, toMemories({ kind: "experience" })), chip("已通过", experiences.approved, toMemories({ kind: "experience" })), chip("已驳回", experiences.rejected, toMemories({ kind: "experience" }))),
              share("已建向量的有效记忆", memories.vectors.built, memories.vectors.total)))),
        h("section", { class: "panel" }, panelHead("接入设备", "按最近活跃排序，点设备筛选它写入的记忆"),
          (data.devices && data.devices.length)
            ? h("ul", { class: "rows" }, data.devices.slice(0, 20).map((device) => h("li", { class: "is-link", onclick: toMemories({ device: device.id }) },
              h("span", { class: "chips" },
                tag(DEVICE_TYPES[device.type] || device.type || "设备", "tag-cyan"),
                device.verified ? tag("令牌绑定", "tag-green") : null),
              h("span", { text: device.name || device.id }),
              h("span", { class: "grow meta", text: [device.owner ? `归属 ${device.owner}` : "", device.agents && device.agents.length ? device.agents.join(" / ") : ""].filter(Boolean).join(" · ") }),
              h("span", { class: "meta", text: `${device.memoryCount || 0} 条 · 最近 ${relTime(device.lastSeenAt)}` }))))
            : h("p", { class: "empty", text: "还没有记录到接入设备" })),
        h("section", { class: "panel" }, panelHead("其他维度", "这个库里除了记忆正文以外的东西"),
          h("div", { class: "panel-body" }, h("div", { class: "chips" },
            chip("常用语", counts.shortcuts, () => go("shortcuts")),
            chip("知识库文档", counts.kbDocuments, () => go("kb")),
            chip("数据表", counts.tables, () => go("db")),
            chip("图谱节点", counts.graphNodes, () => go("graph")),
            chip("技能", counts.skills, () => go("skills"))))),
      ];
    });
  }

  /* ---- 记忆 ---- */

  function viewMemories(view, ticket) {
    const filters = state.filters;
    const since = filters.range ? Math.floor(Date.now() / 1000) - filters.range * DAY : "";
    load(view, ticket, [
      api(library("/admin/memories", {
        limit: LIMIT, kind: filters.kind, layer: filters.layer, person: filters.person, device: filters.device,
        state: filters.state, sort: filters.sort, q: filters.applied, since,
      })),
      api(library("/admin/overview")),
    ], (list, overview) => {
      state.counts = { ...overview.counts, memories: overview.memories.total };
      updateNav();
      const set = (patch) => {
        state.filters = { ...state.filters, ...patch };
        render();
      };
      const people = overview.memories.byPerson.map((person) => person.person);
      if (filters.person && !people.includes(filters.person)) people.unshift(filters.person);
      const devices = (overview.devices || []).map((device) => [
        device.id,
        `${DEVICE_TYPES[device.type] || "设备"} · ${device.name || device.id}`,
      ]);
      if (filters.device && !devices.some(([id]) => id === filters.device)) {
        devices.unshift([filters.device, filters.device]);
      }
      const search = h("input", {
        type: "search", placeholder: "搜索正文", value: filters.q,
        oninput: (event) => { state.filters.q = event.target.value; },
        onkeydown: (event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            set({ applied: event.target.value.trim() });
          }
        },
      });
      return [
        head("记忆", "按类型、层、成员、状态和时间筛选。点一条看全文。"),
        h("section", { class: "panel" },
          h("div", { class: "toolbar" },
            select([["", "全部类型"], ...KINDS], filters.kind, (kind) => set({ kind }), "类型"),
            select(LAYERS, filters.layer, (layer) => set({ layer }), "层"),
            select([["", "全部成员"], ...people.map((person) => [person, person])], filters.person, (person) => set({ person }), "成员"),
            select([["", "全部设备"], ...devices], filters.device, (device) => set({ device }), "设备"),
            h("div", { class: "seg" }, [["active", "有效"], ["archived", "已归档"], ["all", "全部"]].map(([key, label]) => h("button", {
              type: "button", class: filters.state === key ? "is-on" : "", onclick: () => set({ state: key }), text: label,
            }))),
            select(RANGES, String(filters.range), (range) => set({ range: Number(range) }), "写入时间"),
            select(SORTS, filters.sort, (sort) => set({ sort }), "排序"),
            h("span", { class: "spacer" }), search,
            h("button", { class: "btn", type: "button", onclick: () => set({ applied: state.filters.q.trim() }), text: "搜索" })),
          list.items.length ? h("ul", { class: "rows" }, list.items.map(memoryRow)) : h("p", { class: "empty", text: "没有符合筛选条件的记忆" }),
          h("p", { class: "note", text: `${list.items.length} 条${list.items.length >= LIMIT ? "（已达单次上限，请缩小筛选范围）" : ""}` })),
      ];
    });
  }

  function memoryRow(item) {
    return h("li", { class: "is-link", onclick: () => guarded(() => openMemory(item.id)) },
      h("span", { class: "chips" }, memoryTags(item)),
      h("span", { class: "grow", text: item.excerpt }),
      h("span", { class: "meta", text: `${item.occurredAt ? `发生 ${fmtDay(item.occurredAt)} · ` : ""}写入 ${relTime(item.createdAt)}${item.recallCount ? ` · 召回 ${item.recallCount} 次` : ""}` }));
  }

  function deviceLabel(device) {
    if (!device || !device.id) return "";
    const typeName = DEVICE_TYPES[device.type] || device.type || "设备";
    return `${typeName} · ${device.name || device.id}`;
  }

  function memoryTags(item) {
    return [
      kindTag(item.kind),
      layerTag(item.layer, item.layer === "member" ? item.person : ""),
      item.device ? tag(deviceLabel(item.device), "tag-cyan") : null,
      item.kind === "experience" && REVIEW[item.status] ? tag(...REVIEW[item.status]) : null,
      item.recordStatus === "archived" ? tag("已归档", "tag-default") : null,
    ];
  }

  function closeDrawer() {
    if (mask) mask.remove();
    if (drawer) drawer.remove();
    mask = drawer = null;
    state.open = "";
    state.editing = false;
    document.removeEventListener("keydown", escapeCloses);
  }

  function escapeCloses(event) {
    if (event.key === "Escape") closeDrawer();
  }

  async function openMemory(id) {
    closeDrawer();
    state.open = id;
    mask = h("div", { class: "mask", onclick: closeDrawer });
    const body = h("div", { class: "drawer-body" }, h("p", { class: "note", text: "加载中…" }));
    drawer = h("aside", { class: "drawer", role: "dialog", "aria-label": "记忆详情" },
      h("div", { class: "drawer-head" }, h("h3", { text: "记忆详情" }), h("span", { class: "spacer" }),
        h("button", { class: "btn", type: "button", onclick: closeDrawer, text: "关闭" })),
      body);
    document.body.append(mask, drawer);
    document.addEventListener("keydown", escapeCloses);
    await drawMemory(body);
  }

  async function drawMemory(body) {
    const id = state.open;
    body.replaceChildren(h("p", { class: "note", text: "加载中…" }));
    let item;
    try {
      item = await api(library("/admin/memory", { id }));
    } catch (error) {
      body.replaceChildren(notice(error.message, "error"));
      return;
    }
    if (state.open !== id || !drawer) return;
    const archived = item.recordStatus === "archived";
    const personal = state.status.mode === "personal";
    const reviewable = personal && !archived && item.kind === "experience" && (!item.status || item.status === "pending");
    const refresh = async () => {
      await drawMemory(body);
      render();
    };
    const change = (route, extra) => guarded(async () => {
      await api(route, { method: "POST", body: { workspace: state.workspace, id, ...extra } });
      await refresh();
    });
    const actions = state.editing
      ? [
        h("button", { class: "btn btn-primary", type: "button", onclick: () => guarded(async () => {
          if (!state.draft.trim()) throw new Error("正文不能为空");
          await api(reviewable ? "/admin/experiences/update" : "/admin/memories/update", { method: "POST", body: { workspace: state.workspace, id, content: state.draft } });
          state.editing = false;
          await refresh();
        }), text: "保存" }),
        h("button", { class: "btn", type: "button", onclick: () => { state.editing = false; drawMemory(body); }, text: "取消" }),
      ]
      : [
        h("button", { class: "btn", type: "button", onclick: () => { state.editing = true; state.draft = item.content; drawMemory(body); }, text: "改正文" }),
        h("button", { class: `btn${archived ? "" : " btn-danger"}`, type: "button",
          onclick: () => change(archived ? "/admin/memories/restore" : "/admin/memories/archive"), text: archived ? "恢复" : "归档" }),
      ];
    if (!state.editing && personal) {
      actions.push(h("button", { class: "btn btn-danger", type: "button", onclick: () => guarded(async () => {
        if (!window.confirm("彻底删除后无法恢复，确定吗？")) return;
        await api("/admin/memories/delete", { method: "POST", body: { workspace: state.workspace, id } });
        closeDrawer();
        render();
        flash("记忆已彻底删除");
      }), text: "彻底删除" }));
    }
    let review = null;
    if (!state.editing && reviewable) {
      const publish = h("input", { type: "checkbox", checked: true });
      const decide = (approve) => guarded(async () => {
        if (!approve && !window.confirm("驳回后会把这条经验归档，确定吗？")) return;
        const route = approve ? "/admin/experiences/approve" : "/admin/experiences/reject";
        const result = await api(route, { method: "POST", body: { id, publishSkill: publish.checked } });
        await refresh();
        if (!approve) flash("经验已驳回并归档");
        else if (result.skill.published) flash("经验已通过，已发布技能 " + result.skill.name);
        else if (result.skill.skipped) flash("经验已通过");
        else flash("经验已通过，技能发布失败。" + result.skill.reason, "warn");
      });
      review = h("div", { class: "drawer-actions" },
        h("label", { class: "field" }, publish, "通过时发布到本库技能库"),
        h("button", { class: "btn btn-primary", type: "button", onclick: () => decide(true), text: "通过" }),
        h("button", { class: "btn btn-danger", type: "button", onclick: () => decide(false), text: "驳回" }));
    }
    // replaceChildren 会把 null 变成文字“null”，所以先收进数组再滤掉空的。
    body.replaceChildren(...[
      h("div", { class: "chips" }, memoryTags(item), tag(item.hasVector ? "已建向量" : "未建向量", item.hasVector ? "tag-green" : "tag-default")),
      review,
      Array.isArray(item.unverified) && item.unverified.length
        ? tag("未在工具记录中核实的命令 " + item.unverified.join("、"), "tag-gold") : null,
      h("div", { class: "drawer-actions" }, actions),
      state.editing
        ? h("textarea", { value: state.draft, rows: 12, oninput: (event) => { state.draft = event.target.value; } })
        : h("div", { class: "content-text", text: item.content }),
      h("dl", { class: "kv" },
        kv("成员", item.person || "—"),
        kv("来源设备", item.device ? `${deviceLabel(item.device)}${item.device.platform ? ` (${item.device.platform})` : ""}` : "—"),
        kv("来源智能体", item.agent || "—"),
        kv("范围", SCOPES[item.scope] || item.scope || "—"),
        kv("写入时间", fmtTime(item.createdAt)), kv("更新时间", fmtTime(item.updatedAt)), kv("发生时间", fmtIso(item.occurredAt)),
        kv("召回", `${item.recallCount || 0} 次，最近 ${item.lastRecalledAt ? relTime(item.lastRecalledAt) : "从未"}`)),
      item.supersedes || item.replacedBy
        ? h("div", { class: "chain" },
          item.supersedes ? ["这条替代了", chainLink(item.supersedes)] : null,
          item.replacedBy ? ["这条已被", chainLink(item.replacedBy), "替代"] : null)
        : null,
    ].filter(Boolean));
  }

  function chainLink(id) {
    return h("button", { class: "btn-link mono", type: "button", onclick: () => guarded(() => openMemory(id)), text: id.slice(0, 8) });
  }

  /* ---- 常用语与沉淀 ---- */

  function viewShortcuts(view, ticket) {
    load(view, ticket, [api(library("/admin/shortcuts")), api(library("/admin/dream")), api(library("/admin/evolution"))], (data, dream, status) => {
      const personal = state.status.mode === "personal";
      return [
        head("常用语与沉淀", "智能体沉淀经验时的设置，以及它积累下来的常用语。"),
        h("section", { class: "panel" }, panelHead("经验沉淀", "沉淀时机是整个进程的设置，对所有库生效"),
          h("div", { class: "panel-body" },
            personal ? dreamForm(dream) : h("dl", { class: "kv" }, ...dreamRows(dream)),
            personal ? null : h("p", { class: "note", text: "团队模式下请到管理平台修改沉淀时机。" }),
            h("dl", { class: "kv" },
              kv("生成方式", status.modelMode === "configured" ? "服务自己请求模型" : "交回当前智能体的模型作答"),
              kv("排队会话", dream.pendingSessions), kv("排队素材", dream.pendingMaterials),
              kv("上次运行", dream.lastRunAt ? fmtTime(dream.lastRunAt / 1000) : "还没运行过"),
              status.lastModelError ? kv("最近一次错误", String(status.lastModelError).slice(0, 300)) : null))),
        h("section", { class: "panel" },
          panelHead("常用语", data.scope === "team"
            ? "团队模式下常用语按团队打标签，所有团队存在同一个库里；这里只列当前团队的"
            : "个人模式下是启动库的那一份", h("span", { class: "tag", text: `${data.items.length} 条` })),
          data.items.length
            ? h("ul", { class: "rows" }, data.items.map((item) => h("li", {},
              h("span", { text: item.description }),
              h("span", { class: "grow", text: item.scene || "" }),
              h("span", { class: "meta" }, item.tags.map((name) => tag(name)), ` ${relTime(item.updatedAt)}`))))
            : h("p", { class: "empty", text: "还没有常用语" })),
      ];
    });
  }

  function dreamRows(dream) {
    return DREAM_FIELDS.map(([key, label]) => kv(label, dream[key])).concat([kv("状态", dream.enabled ? "开启" : "关闭"), kv("后台", dream.running ? "正在沉淀" : "空闲")]);
  }

  function dreamForm(dream) {
    const enabled = h("input", { type: "checkbox", checked: dream.enabled });
    const inputs = Object.fromEntries(DREAM_FIELDS.map(([key, , low]) => [key, h("input", { type: "number", min: String(low), value: dream[key] })]));
    return h("div", { class: "dream-form" },
      h("label", { class: "field" }, enabled, "空闲后自动沉淀"),
      h("div", { class: "chips" }, DREAM_FIELDS.map(([key, label]) => h("label", { class: "field" }, label, inputs[key]))),
      h("div", {}, h("button", { class: "btn btn-primary", type: "button", onclick: () => guarded(async () => {
        const body = { enabled: enabled.checked };
        for (const [key, label, low] of DREAM_FIELDS) {
          const value = Number(inputs[key].value);
          if (!Number.isInteger(value) || value < low) throw new Error(`“${label}”要是大于等于 ${low} 的整数`);
          body[key] = value;
        }
        const saved = await api("/admin/dream", { method: "POST", body });
        render();
        flash(`已保存，空闲 ${saved.dream.idleSeconds} 秒后开始沉淀`);
      }), text: "保存沉淀时机" })));
  }

  /* ---- 知识库 ---- */

  function viewKb(view, ticket) {
    load(view, ticket, [api(library("/admin/kb"))], (data) => {
      const KIND_LABEL = { docs: "资料", chunks: "分块", triplets: "三元组", tables: "数据", images: "图片" };
      const searchState = tile("检索状态",
        ({ ready: "已建立索引", empty: "索引为空", missing: "尚未建立索引", unknown: "状态待确认" })[data.indexStatus] || "状态待确认",
        data.indexStatus === "ready" && data.chunks !== null && data.indexedDocuments !== null
          ? `${data.indexedDocuments} 份文档 · ${data.chunks} 个分块可供检索`
          : ({ empty: "暂无可检索分块", missing: "导入文档后建立索引", unknown: "暂无法确认检索状态" })[data.indexStatus]);
      searchState.append(h("details", { class: "kb-index-details" },
        h("summary", { text: "技术详情" }),
        h("dl", {},
          h("dt", { text: "检索方式" }), h("dd", { text: data.provider === "keyword" ? "关键词检索" : ["chroma", "lancedb"].includes(data.provider) ? "向量检索" : "未知" }),
          h("dt", { text: "索引存储" }), h("dd", { text: ({ keyword: "关键词索引", chroma: "Chroma", lancedb: "LanceDB" })[data.provider] || "未知" }),
          data.embeddingProvider && data.embeddingProvider !== "keyword"
            ? [h("dt", { text: "向量接口" }), h("dd", { text: data.embeddingProvider === "openai" ? "OpenAI 兼容接口" : data.embeddingProvider })] : null,
          data.embeddingModel ? [h("dt", { text: "向量模型" }), h("dd", { text: data.embeddingModel })] : null)));
      return [
        head("知识库", "放进这个库的文档，以及索引里的分块。"),
        h("div", { class: "tiles" },
          tile("文档", data.documentCount, data.fileCount > data.documentCount ? `另有 ${data.fileCount - data.documentCount} 个分块和证据文件` : "资料目录里的文件"),
          tile("分块", data.chunks === null ? "—" : data.chunks, data.chunks === null ? "暂无法统计" : `来自 ${data.indexedDocuments} 份文档`),
          searchState),
        !data.available ? notice(data.reason, "warn") : data.reason ? h("p", { class: "note", text: data.reason }) : null,
        data.documents.length
          ? h("section", { class: "panel" }, panelHead("文件", "路径相对这个库的资料目录"),
            table(["类别", "路径", "大小"], [...data.documents].sort((a, b) => a.path.localeCompare(b.path)).map((item) => [
              tag(KIND_LABEL[item.kind] || item.kind), h("span", { class: "mono", text: item.path }), fmtSize(item.size),
            ])))
          : null,
      ];
    });
  }

  /* ---- 数据表 ---- */

  function viewDb(view, ticket) {
    load(view, ticket, [api(library("/admin/db"))], (data) => {
      const columns = data.tables.reduce((sum, item) => sum + item.columns.length, 0);
      return [
        head("数据表", "导入这个库的结构化数据。"),
        !data.available ? notice(data.reason, "warn") : null,
        data.available && !data.tables.length ? h("p", { class: "note", text: data.reason || "还没有数据表" }) : null,
        data.tables.length ? h("div", { class: "tiles" }, tile("表", data.tableCount), tile("列", columns), tile("行", data.tables.reduce((sum, item) => sum + (item.rows || 0), 0))) : null,
        ...data.tables.map((item) => h("section", { class: "panel" },
          panelHead(item.name, item.rows === null ? "行数读不到" : `${item.rows} 行`),
          table(["列", "类型", "可空", "主键"], item.columns.map((column) => [
            h("span", { class: "mono", text: column.name }), column.type || "—", column.nullable ? "是" : "否", column.primary ? "是" : "",
          ])))),
      ];
    });
  }

  /* ---- 图谱 ---- */

  function viewGraph(view, ticket) {
    const graph = state.graph;
    load(view, ticket, [api(library("/admin/graph", { q: graph.q, entity: graph.entity, full: 1 }))], (data) => {
      const pick = (id) => {
        state.graph.entity = id;
        render();
      };
      const search = h("input", {
        type: "search", placeholder: "按名称或标识搜实体", value: graph.q,
        oninput: (event) => { state.graph.q = event.target.value; },
        onkeydown: (event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            render();
          }
        },
      });
      const colors = LinkeeGraph.typeColors(data.nodeTypes);
      return [
        head("图谱", "实体和它们之间的关系。先看整张图，再搜一个实体，看它连着什么。"),
        h("div", { class: "tiles" },
          tile("节点", data.nodes), tile("关系", data.edges),
          tile("实体类型", Object.keys(data.nodeTypes).length), tile("关系类型", Object.keys(data.relations).length)),
        h("div", { class: "split" },
          h("section", { class: "panel" }, panelHead("实体类型", "按节点上的 type 数，颜色和全图里的一样"),
            h("div", { class: "panel-body" }, h("div", { class: "chips" }, Object.entries(data.nodeTypes).map(([name, count]) => h("span", { class: "chip" },
              h("i", { class: "dot", vars: { "--c": colors[name] || "#64748b" } }), name, h("b", { text: count })))))),
          h("section", { class: "panel" }, panelHead("关系类型", "按边上的 rel 数"),
            h("div", { class: "panel-body" }, h("div", { class: "chips" }, Object.entries(data.relations).map(([name, count]) => h("span", { class: "chip" }, name, h("b", { text: count }))))))),
        wholeGraphPanel(data, pick),
        h("section", { class: "panel" },
          h("div", { class: "toolbar" }, search, h("button", { class: "btn", type: "button", onclick: () => render(), text: "搜索" }),
            graph.entity ? h("button", { class: "btn", type: "button", onclick: () => { state.graph.entity = ""; render(); }, text: "清除选中" }) : null),
          data.missing ? notice(`没有找到标识为 ${data.missing} 的实体`, "warn") : null,
          data.entities.length
            ? h("ul", { class: "rows" }, data.entities.map((entity) => h("li", { class: "is-link", onclick: () => pick(entity.id) },
              h("span", { class: "chips" }, tag(entity.label), tag(entity.type)),
              h("span", { class: "grow mono", text: entity.id }),
              h("span", { class: "meta", text: "看邻居" }))))
            : h("p", { class: "empty", text: graph.q ? "没有匹配的实体" : "图谱里还没有节点，或者还没有搜索" })),
        data.around
          ? h("section", { class: "panel" },
            panelHead(`${data.around.center.label} 的邻居`, `${data.around.edges.length} 条关系${data.around.edges.length >= 60 ? "（只显示前 60 条）" : ""}`),
            h("div", { class: "panel-body graph" }, radial(data.around),
              table(["方向", "关系", "对方", "权重"], data.around.edges.map((edge) => {
                const other = edge.source === data.around.center.id ? edge.target : edge.source;
                return [edge.direction === "out" ? "指出去" : "指进来", edge.relation, chainLink(other), edge.weight];
              }))))
          : null,
      ];
    });
  }

  function radial(around) {
    const width = 600;
    const height = 320;
    const cx = width / 2;
    const cy = height / 2;
    const nodes = around.nodes.slice(0, 32);
    // 前 16 个排在里圈，其余排外圈。
    const point = (index) => {
      const inner = index < 16;
      const count = inner ? Math.min(nodes.length, 16) : nodes.length - 16;
      const offset = inner ? index : index - 16;
      const radius = inner ? 105 : 148;
      const angle = (2 * Math.PI * offset) / count - Math.PI / 2;
      return [cx + radius * Math.cos(angle), cy + radius * Math.sin(angle)];
    };
    const spots = new Map(nodes.map((node, index) => [node.id, point(index)]));
    const center = around.center.id;
    const picture = s("svg", { viewBox: `0 0 ${width} ${height}`, role: "img", "aria-label": `${around.center.label} 的邻居` });
    for (const edge of around.edges) {
      const other = edge.source === center ? edge.target : edge.source;
      if (!spots.has(other)) continue;
      const [x, y] = spots.get(other);
      picture.append(
        s("line", { x1: cx, y1: cy, x2: x, y2: y }),
        s("text", { class: "is-label", x: (cx + x) / 2, y: (cy + y) / 2 - 4, "text-anchor": "middle", text: edge.relation }),
      );
    }
    for (const node of nodes) {
      const [x, y] = spots.get(node.id);
      picture.append(
        s("circle", { cx: x, cy: y, r: 7 }),
        s("text", { x, y: y + 20, "text-anchor": "middle", text: node.label.length > 12 ? `${node.label.slice(0, 11)}…` : node.label }),
      );
    }
    picture.append(
      s("circle", { class: "is-center", cx, cy, r: 11 }),
      s("text", { x: cx, y: cy - 17, "text-anchor": "middle", text: around.center.label }),
    );
    return picture;
  }

  /* ---- 图谱全图（可以收起） ---- */

  const ZOOM_MIN = 0.5;
  const ZOOM_MAX = 4;
  const HOME = { x: 0, y: 0, k: 1 };
  // 实体名称的方框这么高；写在圆的下方时，纵坐标是方框顶边，要往下挪半格才居中。
  const NAME_HEIGHT = 14;

  /** 全图面板。收起后只剩标题行，再点一下展开；收起的状态在这次打开的页面里一直保持着。 */
  function wholeGraphPanel(data, pick) {
    const whole = data.graph;
    if (!whole) return null;
    const folded = Boolean(state.graph.folded);
    const shown = whole.nodes.length;
    const description = shown
      ? `共 ${data.nodes} 个实体、${data.edges} 条关系${whole.truncated ? `，图中是连接最多的 ${shown} 个实体、${whole.edges.length} 条关系` : ""}。点一个实体看它连着什么；滚轮缩放，拖动平移。`
      : "图谱里还没有实体和关系";
    if (!shown) return h("section", { class: "panel" }, panelHead("全图", description));
    const body = h("div", { class: `whole${folded ? " hidden" : ""}`, id: "whole-graph" }, wholeGraph(whole, data, pick));
    const toggle = h("button", {
      class: "btn", type: "button", "aria-expanded": String(!folded), "aria-controls": "whole-graph",
      onclick: () => {
        state.graph.folded = !state.graph.folded;
        body.classList.toggle("hidden", state.graph.folded);
        toggle.textContent = state.graph.folded ? "展开" : "收起";
        toggle.setAttribute("aria-expanded", String(!state.graph.folded));
      },
      text: folded ? "展开" : "收起",
    });
    return h("section", { class: "panel" }, panelHead("全图", description, toggle), body);
  }

  /** 整张图画在一块 SVG 上。点实体选中它，它的直接关系会高亮；点空白处取消选中。布局在 graph.js 里算。 */
  function wholeGraph(whole, data, pick) {
    const { GRAPH_WIDTH: width, GRAPH_HEIGHT: height, layoutGraph, nodeLabel, edgePoint } = LinkeeGraph;
    const layout = layoutGraph(whole);
    const colors = LinkeeGraph.typeColors(data.nodeTypes);
    const names = new Map(layout.nodes.map((node) => [node.id, node.label]));
    const selected = state.graph.entity;
    const labelled = new Set(layout.labels.map((label) => label.edge));
    let hovered = "";
    let view = HOME;

    const picture = s("svg", { class: "whole-graph", viewBox: `0 0 ${width} ${height}`, role: "group", "aria-label": "图谱全图" });
    const mover = s("g");
    const apply = () => mover.setAttribute("transform", `translate(${view.x} ${view.y}) scale(${view.k})`);
    apply();
    const scale = () => {
      const box = picture.getBoundingClientRect();
      return box.width ? width / box.width : 0;
    };
    const zoom = (clientX, clientY, factor) => {
      const box = picture.getBoundingClientRect();
      if (!box.width) return;
      // SVG 按宽度等比缩放，鼠标位置换算成 viewBox 坐标；缩放前后鼠标指着的那一点不动。
      const mx = (clientX - box.left) * (width / box.width), my = (clientY - box.top) * (width / box.width);
      const k = Math.max(ZOOM_MIN, Math.min(ZOOM_MAX, view.k * factor));
      view = { k, x: mx - (mx - view.x) * (k / view.k), y: my - (my - view.y) * (k / view.k) };
      apply();
    };
    const zoomHere = (factor) => {
      const box = picture.getBoundingClientRect();
      if (box.width) zoom(box.left + box.width / 2, box.top + box.height / 2, factor);
    };

    // 滚轮缩放要拦住页面跟着滚，得写明不是被动监听，所以单独挂。
    picture.addEventListener("wheel", (event) => {
      event.preventDefault();
      zoom(event.clientX, event.clientY, Math.exp(-event.deltaY * 0.0015));
    }, { passive: false });
    let drag = null;
    picture.addEventListener("pointerdown", (event) => {
      if (event.button !== 0 || event.target.closest(".wg-node")) return;
      drag = { px: event.clientX, py: event.clientY, x: view.x, y: view.y, moved: false };
      // 拖出面板也继续跟着走。页面上只有这一张全图，抓不住指针也不要紧。
      try {
        picture.setPointerCapture(event.pointerId);
      } catch {
        // 有些环境里没有活动的指针可以抓，忽略。
      }
    });
    picture.addEventListener("pointermove", (event) => {
      if (!drag || !scale()) return;
      if (Math.hypot(event.clientX - drag.px, event.clientY - drag.py) > 4) drag.moved = true;
      if (!drag.moved) return;
      view = { ...view, x: drag.x + (event.clientX - drag.px) * scale(), y: drag.y + (event.clientY - drag.py) * scale() };
      apply();
    });
    picture.addEventListener("pointerup", () => {
      const start = drag;
      drag = null;
      // 按下没拖动，就是点了一下空白处：取消选中。
      if (start && !start.moved) pick("");
    });
    picture.addEventListener("pointercancel", () => { drag = null; });

    const arrow = { viewBox: "0 0 10 10", refX: "8.5", refY: "5", markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse" };
    picture.append(
      s("defs", {},
        s("marker", { ...arrow, id: "graph-arrow" }, s("path", { class: "wg-arrow", d: "M0,0.8 L10,5 L0,9.2 Z" })),
        s("marker", { ...arrow, id: "graph-arrow-on" }, s("path", { class: "wg-arrow-on", d: "M0,0.8 L10,5 L0,9.2 Z" }))),
      // 铺满整块的一层，空白处也接得住按下和拖动。
      s("rect", { class: "wg-hit", width, height }),
      mover,
    );
    const paths = layout.edges.map((edge) => s("path", {
      class: "wg-edge", "marker-end": "url(#graph-arrow)",
      d: edge.straight ? `M${edge.x1},${edge.y1} L${edge.x2},${edge.y2}` : `M${edge.x1},${edge.y1} Q${edge.cx},${edge.cy} ${edge.x2},${edge.y2}`,
    }, s("title", { text: `${names.get(edge.source) ?? edge.source} → ${edge.relation} → ${names.get(edge.target) ?? edge.target}` })));
    const relation = (label, extra) => ({ extra, node: s("text", {
      class: `wg-relation${extra ? " wg-extra" : ""}`, x: label.x, y: label.y, "text-anchor": "middle", "dominant-baseline": "central", text: label.text,
    }) });
    const relations = layout.edges.map((edge, index) => {
      const items = layout.labels.filter((label) => label.edge === index).map((label) => relation(label, false));
      // 放不下的关系名平时不写；和选中、悬停的实体相连时写在线的中点。
      if (!labelled.has(index)) {
        const [x, y] = edge.loop ? [edge.cx, edge.cy] : edgePoint(edge, 0.5);
        items.push(relation({ edge: index, x, y, text: edge.relation }, true));
      }
      return items;
    });
    const parts = layout.nodes.map((node) => {
      const spot = nodeLabel(node);
      const group = s("g", {
        class: "wg-node", tabindex: "0", role: "button", "aria-label": `${node.label}，${node.type}`,
        onclick: () => pick(node.id),
        onkeydown: (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            pick(node.id);
          }
        },
        onpointerenter: () => { hovered = node.id; paint(); },
        onpointerleave: () => { hovered = ""; paint(); },
      },
      s("title", { text: `${node.label}\n${node.type} · ${node.degree ? `${node.degree} 条关系` : "还没有关系"}` }),
      s("circle", { class: "wg-ring", cx: node.x, cy: node.y, r: node.r + 5 }),
      s("circle", { class: "wg-dot", cx: node.x, cy: node.y, r: node.r, fill: colors[node.type] || "#64748b" }),
      // 实体太多时不写名称，只写选中、悬停的和它们连着的；孤立的实体总写，不然不知道它是什么。
      s("text", {
        class: `wg-name${layout.showNames || node.degree === 0 ? "" : " wg-optional"}`, x: spot.x,
        y: spot.y + (spot.anchor === "middle" ? NAME_HEIGHT / 2 : 0), "text-anchor": spot.anchor, "dominant-baseline": "central", text: node.name,
      }));
      return { node, group };
    });
    mover.append(...paths, ...relations.flat().map((item) => item.node), ...parts.map((part) => part.group));

    /** 选中或悬停某个实体时，和它相连的关系、实体突出出来，其余变淡。 */
    function paint() {
      const focus = hovered || selected;
      const touches = (edge) => edge.source === focus || edge.target === focus;
      const near = new Set();
      if (focus) for (const edge of layout.edges) if (touches(edge)) near.add(edge.source === focus ? edge.target : edge.source);
      layout.edges.forEach((edge, index) => {
        const on = Boolean(focus) && touches(edge);
        const tone = `${on ? " is-on" : ""}${focus && !on ? " is-off" : ""}`;
        paths[index].setAttribute("class", `wg-edge${tone}`);
        paths[index].setAttribute("marker-end", `url(#graph-arrow${on ? "-on" : ""})`);
        for (const item of relations[index]) item.node.setAttribute("class", `wg-relation${item.extra ? " wg-extra" : ""}${tone}`);
      });
      for (const { node, group } of parts) {
        const isFocus = node.id === focus;
        const beside = near.has(node.id);
        group.setAttribute("class", `wg-node${node.id === selected ? " is-selected" : ""}${isFocus ? " is-focus" : ""}${beside ? " is-near" : ""}${focus && !isFocus && !beside ? " is-off" : ""}`);
      }
    }
    paint();

    return h("div", { class: "whole-canvas" },
      h("div", { class: "whole-tools" },
        h("button", { class: "btn", type: "button", "aria-label": "放大", title: "放大", onclick: () => zoomHere(1.3), text: "放大" }),
        h("button", { class: "btn", type: "button", "aria-label": "缩小", title: "缩小", onclick: () => zoomHere(1 / 1.3), text: "缩小" }),
        h("button", { class: "btn", type: "button", title: "回到整张图", onclick: () => { view = HOME; apply(); }, text: "复位" })),
      picture);
  }

  /* ---- 技能 ---- */

  function viewSkills(view, ticket) {
    load(view, ticket, [api(library("/admin/skills"))], (data) => {
      const items = [...data.items].sort((a, b) => a.name.localeCompare(b.name));
      const rows = items.map((item) => {
        const source = item.source === "profile" ? tag("库内", "tag-purple") : tag("内置", "tag-default");
        return h("li", {},
          h("span", { class: "chips" }, h("span", { class: "mono", text: item.name }), source),
          h("span", { class: "grow" }, item.description),
          item.keywords.length ? h("span", { class: "meta", text: item.keywords.join("、") }) : h("span"));
      });
      return [
        head("技能", "智能体可以照着做的流程。库里的技能会覆盖同名的内置技能。"),
        rows.length ? h("ul", { class: "rows" }, rows) : h("p", { class: "empty", text: "还没有技能" }),
      ];
    });
  }

  /* ---- 请求耗时 ---- */

  const PHASE_NAMES = {
    "trace.initialize": "请求记录初始化与写入", "request.prepare": "参数、身份与权限准备",
    queue: "等待执行", response: "构造响应", setup: "准备存储配置", operation: "打开 / 校验数据操作",
    assemble: "初始化数据服务", call: "执行底层工具", close: "关闭数据服务", save_skills: "保存技能使用记录", workspace: "准备工作区",
    "device.resolve": "识别设备", "device.update": "更新设备档案与拓扑", "device.list": "查询设备",
    "tool.dispatch": "处理工具参数与业务", "tool.catalogue": "查找工具定义", "tool.forward": "转发底层工具",
    "tool.validate": "校验工具参数", "tool.handler": "执行工具处理逻辑", "hooks.before": "执行前权限与审计检查", "hooks.after": "执行后审计与记账",
    "memory.save": "保存记忆", "memory.save_batch": "批量保存记忆", "memory.import": "导入对话",
    "memory.deduplicate": "检查重复记忆", "memory.exact_match": "查找精确匹配", "memory.check_replaceable": "校验记忆替换权限",
    "memory.save_turns": "去重并保存原始对话", "memory.recall": "召回与过滤记忆", "memory.recall_context": "检索经验参考记忆",
    "memory.get": "读取记忆", "memory.lookup": "查询记忆归属", "memory.forget": "删除 / 归档记忆", "memory.rollup": "准备团队汇总", "memory.commit_team": "写入团队汇总",
    "memory.store_save": "记忆存储写入", "memory.store_save_batch": "记忆存储批量写入", "memory.store_recall": "检索与合并候选记忆",
    "memory.store_get": "读取存储记录", "memory.store_forget": "修改存储记录状态", "memory.vector_write": "生成并保存记忆向量",
    "memory.vector_batch": "批量生成并保存向量", "memory.recall_counter": "更新召回计数", "memory.exact_search": "精确检索",
    "memory.vector_search": "向量召回", "memory.vector_rank": "向量相似度计算与排序", "memory.keyword_search": "关键词检索",
    "evolution.normalize": "整理消息", "evolution.check_skip": "判断是否跳过", "evolution.ingest": "接收经验材料",
    "evolution.run": "触发经验处理", "evolution.continue": "接收模型续跑结果", "evolution.generate": "准备经验生成",
    "evolution.model": "请求并解析经验模型结果", "evolution.accept_summary": "处理摘要结果", "evolution.accept_decision": "处理决策结果",
    "evolution.apply": "应用经验处理结果", "evolution.commit_experience": "保存经验", "evolution.write_shortcut": "保存生成的常用语",
    "evolution.pending_write": "保存待续跑任务", "evolution.pending_read": "读取待续跑任务", "evolution.pending_delete": "清理待续跑任务",
    "evolution.config_read": "读取沉淀配置", "evolution.config_write": "修改沉淀配置", "evolution.enqueue": "加入后台沉淀队列",
    "evolution.claim": "领取待处理任务", "evolution.material_write": "保存待沉淀资料", "evolution.queue_material": "收集新增资料", "evolution.lock_wait": "等待经验存储锁",
    "shortcut.list": "查询常用语", "shortcut.lookup": "检查已有常用语", "shortcut.create": "新增常用语", "shortcut.update": "修改常用语", "shortcut.delete": "删除常用语",
    "db.connect": "连接记忆数据库", "db.schema": "检查数据库结构", "db.query": "执行记忆查询", "db.write_transaction": "数据库写入与提交（含锁等待）", "db.vector_write": "写入向量数据",
    "db.list_tables": "列出数据表", "db.describe": "读取数据表结构", "db.query_sql": "执行数据表查询", "db.query_nl": "生成并执行 SQL",
    "db.query_snapshot": "查询数据快照", "db.rollback": "回退数据版本", "db.validate_sql": "校验只读 SQL", "db.execute_sql": "连接数据库并执行 SQL", "db.schema_read": "读取数据库元数据",
    "db.read_csv": "读取与解析 CSV", "db.import_rows": "写入导入的数据行", "db.prepare_records": "整理导入记录",
    "kb.compatibility": "检查索引兼容性", "kb.search": "检索知识库", "kb.reindex": "重建知识索引", "kb.fallback": "切换关键词检索",
    "kb.list_documents": "列出知识文档", "kb.search_snapshot": "检索知识快照", "kb.rollback": "回退知识版本", "kb.keyword_index": "加载关键词索引", "kb.keyword_snapshot": "加载快照关键词索引",
    "kb.vector_search": "向量检索（含重试）", "kb.keyword_search": "关键词检索与排序", "kb.embedding": "生成查询向量", "kb.vector_query": "查询向量索引", "kb.rewrite": "生成检索子问题", "kb.merge": "合并与排序检索结果",
    "kb.import_text": "导入知识正文", "kb.import_file": "读取与导入知识文件", "kb.index_write": "生成向量并写入分块索引", "kb.delete": "删除知识文档",
    "graph.load": "加载图谱", "graph.search": "检索图谱实体", "graph.traverse": "遍历图谱", "graph.neighbors": "查询相邻实体", "graph.write": "更新图谱",
    "graph.import_text": "导入图谱文本", "graph.extract": "抽取图谱关系", "graph.persist": "保存图谱来源与关系",
    "skill.load": "加载技能目录", "skill.catalogue": "读取技能清单", "skill.list": "列出技能", "skill.get": "读取技能", "skill.search": "匹配技能", "skill.write": "更新技能", "skill.persist": "保存技能与文件",
    "model.request": "请求模型服务", "model.parse": "解析模型输出", "embedding.request": "请求向量服务",
    "workspace.inspect": "检查工作区", "workspace.import": "导入工作区文件", "file.read": "读取源文件", "graph.lineage": "构建图谱来源链",
    "build.status": "读取构建状态", "build.start": "准备构建", "build.freeze": "冻结构建结果", "build.verify": "校验构建", "build.export": "导出构建结果",
    "kb.import_path": "导入知识目录", "kb.update_workspace": "更新知识工作区", "graph.import_file": "从文件导入图谱",
    "db.import_csv": "导入 CSV", "db.import_records": "导入结构化记录", "db.import_file": "导入数据文件", "db.update_csv": "更新 CSV 数据", "db.update_records": "更新结构化记录", "db.update_file": "更新数据文件", "db.delete_source": "删除来源数据",
    audit_tail_load: "加载审计日志末尾", audit_append: "写入审计日志", ledger_append: "写入导入台账", store_schema_open: "打开存储与检查结构",
  };

  function viewRequests(view, ticket) {
    const filters = state.requests;
    const params = { ...filters, limit: 50 };
    for (const key of ["since", "until"]) {
      if (params[key]) params[key] = new Date(params[key]).toISOString();
    }
    const statusName = (value) => ({ success: "成功", error: "失败", cancelled: "取消", running: "执行中", interrupted: "已中断", unknown: "状态未知", recorded: "已记录" }[value] || value);
    const date = (value) => value ? new Date(value).toLocaleString(undefined, {
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit", fractionalSecondDigits: 3,
    }) : "—";
    const ms = (value) => value == null ? "—" : `${value.toFixed(2)} ms`;
    const records = api(library("/admin/requests", params)).catch((error) => {
      if (error.status !== 404) throw error;
      return { unsupported: true };
    });
    load(view, ticket, [records], (data) => {
      if (data.unsupported) return [
        head("请求记录", "查看每次工具请求及内部操作的起止时间与耗时。"),
        notice("请求记录功能尚未就绪。请重启 LinkeeMem 服务，再刷新此页。"),
        h("button", { class: "btn", text: "刷新", onclick: () => renderSection() }),
      ];
      const totalPages = Math.max(1, Math.ceil(data.total / data.limit));
      // 保留期限清理后，原来的末页可能已不存在。
      if (data.available !== false && data.page > totalPages) {
        filters.page = totalPages;
        renderSection();
        return [];
      }
      const goToPage = (value) => {
        if (String(value).trim() === "") return;
        const page = Number(value);
        if (!Number.isFinite(page)) return;
        filters.page = Math.max(1, Math.min(totalPages, Math.trunc(page)));
        jump.value = filters.page;
        if (filters.page !== data.page) renderSection();
      };
      const pages = [...new Set([1, totalPages, ...Array.from({ length: 5 }, (_, index) => data.page + index - 2)])]
        .filter((page) => page >= 1 && page <= totalPages).sort((a, b) => a - b);
      const pageButtons = [];
      pages.forEach((page, index) => {
        if (index && page - pages[index - 1] > 1) pageButtons.push(h("span", { class: "page-gap", text: "…", "aria-hidden": "true" }));
        pageButtons.push(h("button", { class: `btn${page === data.page ? " btn-primary" : ""}`, type: "button",
          text: page, "aria-label": `第 ${page} 页`, "aria-current": page === data.page ? "page" : null, onclick: () => goToPage(page) }));
      });
      const jump = h("input", { type: "number", min: 1, max: totalPages, step: 1, value: data.page, "aria-label": "跳转页码" });
      const change = (key, value) => { filters[key] = value; filters.page = 1; };
      const input = (label, key, type) => h("label", { class: "field" }, label, h("input", {
        type: type || "text", value: filters[key], onchange: (event) => change(key, event.target.value),
      }));
      const details = h("div", { class: "request-detail", "aria-live": "polite" });
      let detailTicket = 0;
      let expanded = null;
      const open = (item, row, button) => guarded(async () => {
        const selected = ++detailTicket;
        const sameRow = expanded && expanded.row === row;
        if (expanded) {
          expanded.button.setAttribute("aria-expanded", "false");
          expanded.row.classList.remove("is-expanded");
          expanded.detailRow.remove();
          expanded = null;
        }
        if (sameRow) return;
        details.id = `request-detail-${item.trace_id}`;
        const detailRow = h("tr", { class: "request-detail-row" }, h("td", { colspan: 6 }, details));
        row.after(detailRow);
        row.classList.add("is-expanded");
        button.setAttribute("aria-expanded", "true");
        expanded = { row, button, detailRow };
        details.replaceChildren(h("p", { text: "读取调用明细…" }));
        let result;
        try {
          result = await api(library("/admin/requests", { trace_id: item.trace_id }));
        } catch (error) {
          if (ticket === state.ticket && selected === detailTicket) details.replaceChildren(notice(error.message || "调用明细加载失败，请收起后重试。", "error"));
          return;
        }
        if (ticket !== state.ticket || selected !== detailTicket) return;
        if (!result.request) {
          details.replaceChildren(notice("这条记录已被清理"));
          return;
        }
        const request = result.request;
        const spans = result.spans || [];
        const byId = new Map(spans.map((span) => [span.span_id, span]));
        const depth = (span) => {
          let count = 0;
          let parent = span.parent_span_id;
          while (parent && byId.has(parent) && count < 20) { count++; parent = byId.get(parent).parent_span_id; }
          return count;
        };
        const total = Math.max(request.duration_ms || 0, 1);
        const phaseTable = h("div", { class: "trace-phases" });
        const renderPhases = (all) => phaseTable.replaceChildren(table(["操作", "开始 / 结束", "耗时", "时间线（整次请求）"],
          spans.filter((item) => all || depth(item) <= 2 || item.kind === "internal_tool").map((item) => [
            h("div", { class: "trace-name", title: item.name, vars: { "--depth": depth(item) } }, h("span", { text: PHASE_NAMES[item.name] || item.name }),
              h("small", { text: `${({ tool: "工具", internal_tool: "内部工具", phase: "阶段", overhead: "记录开销" }[item.kind] || item.kind)} · ${statusName(item.status)}${item.error_type ? ` · ${item.error_type}` : ""}` })),
            h("span", { text: `${date(item.started_at)} / ${date(item.ended_at)}` }), ms(item.duration_ms),
            h("div", { class: "trace-track", title: `请求开始后 +${item.offset_ms.toFixed(2)} ms 执行，持续 ${ms(item.duration_ms)}` },
              h("span", { class: "trace-bar", vars: { "--offset": `${Math.min(100, item.offset_ms / total * 100)}%`, "--width": `${Math.min(100, item.duration_ms / total * 100)}%` } })),
          ])));
        renderPhases(false);
        details.replaceChildren(...[
          h("h2", { text: `${request.tool} · ${statusName(request.status)}` }),
          h("p", {}, "请求编号：", h("span", { class: "mono", text: request.trace_id })),
          h("p", { text: `${date(request.started_at)} → ${date(request.ended_at)} · ${ms(request.duration_ms)} · ${request.transport}` }),
          h("p", { text: "服务端耗时，包含排队和响应构造。嵌套、并行操作的耗时不能相加；执行中的明细在结束后写入。" }),
          h("p", { class: "meta", text: `灰色为整次请求，深色为该操作执行区间。${result.uncovered_ms == null ? "" : `未覆盖耗时 ${ms(result.uncovered_ms)}（已合并嵌套和并行区间）。`}最终保存性能记录的耗时不计入本次请求。` }),
          request.error_type ? notice(request.error_type, "error") : null,
          h("label", { class: "trace-toggle" }, h("input", { type: "checkbox", onchange: (event) => renderPhases(event.target.checked) }), ` 显示全部细分阶段（共 ${spans.length} 项）`),
          phaseTable,
        ].filter(Boolean));
      });
      const rows = data.items.map((item) => {
        const button = h("button", { class: "btn", type: "button", text: item.tool,
          "aria-expanded": "false", "aria-controls": `request-detail-${item.trace_id}`, onclick: () => open(item, row, button) });
        const cells = [date(item.started_at), button, item.caller, ms(item.duration_ms), statusName(item.status), item.transport];
        const row = h("tr", { class: "request-source-row" }, cells.map((cell) => h("td", {}, cell)));
        return row;
      });
      const recordsTable = table(["开始时间", "工具（点击展开 / 收起）", "调用端", "服务端耗时", "状态", "入口"], []);
      recordsTable.tBodies[0].append(...rows);
      const filtered = ["tool", "caller", "status", "min_ms", "since", "until"].some((key) => filters[key]);
      return [head("请求记录", "查看每次工具请求及内部操作的起止时间与耗时。时间按浏览器本地时区显示。"),
        !data.enabled ? notice("请求计时已关闭，已有记录仍可查询") : null,
        data.available === false ? notice(data.error, "error") : null,
        h("form", { class: "request-filters", onsubmit: (event) => { event.preventDefault(); renderSection(); } },
          input("工具名", "tool"), input("调用端", "caller"),
          select([["", "全部"], ["success", "成功"], ["error", "失败"], ["cancelled", "取消"], ["running", "未完成"]], filters.status, (value) => change("status", value), "状态"),
          input("最低耗时（ms）", "min_ms", "number"), input("开始于", "since", "datetime-local"), input("结束于", "until", "datetime-local"),
          select([["time", "最近请求"], ["duration", "耗时最长"]], filters.sort, (value) => change("sort", value), "排序"),
          h("button", { class: "btn btn-primary", type: "submit", text: "查询 / 刷新" })),
        h("p", { text: `共 ${data.total} 条 · 第 ${data.page} 页` }),
        rows.length ? h("div", { class: "request-table" }, recordsTable) :
          data.available === false ? null : notice(filtered ? "暂无匹配的请求记录，请调整筛选条件。" : "还没有请求记录。调用 LinkeeMem 工具后，可在这里查看耗时。"),
        h("nav", { class: "request-pagination", "aria-label": "请求记录分页" },
          h("button", { class: "btn", type: "button", disabled: data.page <= 1, text: "上一页", onclick: () => goToPage(data.page - 1) }),
          ...pageButtons,
          h("button", { class: "btn", type: "button", disabled: data.page >= totalPages, text: "下一页", onclick: () => goToPage(data.page + 1) }),
          h("span", { class: "meta", text: `共 ${totalPages} 页` }),
          h("form", { class: "page-jump", novalidate: true, onsubmit: (event) => { event.preventDefault(); goToPage(jump.value); } },
            h("label", {}, "跳至 ", jump, " 页"), h("button", { class: "btn", type: "submit", text: "跳转" })))];
    });
  }

  function viewProposals(view, ticket, conflicts) {
    const listPath = conflicts ? "/admin/conflicts" : "/admin/tidy/proposals";
    const actions = conflicts ? {
      resolve: "/admin/conflicts/resolve", dismiss: "/admin/conflicts/dismiss", undo: "/admin/conflicts/undo",
    } : {
      apply: "/admin/tidy/proposals/apply", dismiss: "/admin/tidy/proposals/dismiss", undo: "/admin/tidy/proposals/undo",
    };
    const status = state.proposalStatus || "open";
    const post = async (action, data) => {
      try {
        await api(actions[action], { method: "POST", body: { workspace: state.workspace, ...data } });
        renderSection();
      } catch (error) {
        view.prepend(notice(error.message, "error"));
      }
    };
    const control = (label, fn) => h("button", { type: "button", text: label, onclick: fn });
    const rows = (proposal) => {
      const buttons = [];
      if (status === "open") {
        if (conflicts) {
          buttons.push(control("查看并裁决", async () => {
            try {
              const info = await api(library("/admin/conflict", { id: proposal.id }));
              const details = h("section", { class: "panel" }, head("冲突详情", info.reason));
              if (info.suggestion?.winner) details.append(notice("建议理由：" + info.suggestion.reason));
              for (const item of info.items || []) {
                const label = item.id === info.payload.a ? "A" : "B";
                const hint = item.id === info.suggestion?.winner ? "（建议采用）" : "";
                details.append(h("p", { text: label + hint + " · " + item.content }), control("采用此条", () =>
                  post("resolve", { id: info.id, action: "pick", winner: item.id })));
              }
              const body = h("textarea", { "aria-label": "合并正文", placeholder: "合并后的记忆正文" });
              const scopes = h("textarea", { "aria-label": "适用范围", placeholder: '{"a":{"project":"north"},"b":{"project":"south"}}' });
              const assignee = h("input", { "aria-label": "负责人", placeholder: "项目负责人" });
              details.append(body, control("合并", () => post("resolve", { id: info.id, action: "merge", content: body.value })),
                scopes, control("保存适用范围", () => {
                  try { post("resolve", { id: info.id, action: "scope", scopes: JSON.parse(scopes.value) }); }
                  catch { details.prepend(notice("请输入有效的 a、b 范围 JSON。", "error")); }
                }));
              if (info.layer === "team" && info.project) {
                details.append(assignee, control("转交", () => post("resolve", { id: info.id, action: "assign", to: assignee.value })));
              }
              view.querySelector("[data-conflict-detail]")?.remove();
              details.dataset.conflictDetail = "1";
              view.append(details);
            } catch (error) { view.prepend(notice(error.message, "error")); }
          }));
        } else if (proposal.kind === "review") {
          for (const [action, label] of [["keep","保留"],["archive","归档"]]) {
            buttons.push(control(label, () => post("apply", { id: proposal.id, action })));
          }
        } else if (proposal.kind === "supersede") {
          for (const winner of proposal.targets) {
            buttons.push(control("采用 " + winner.slice(0, 8), () => post("apply", { id: proposal.id, winner })));
          }
        } else if (!["share","conflict"].includes(proposal.kind)) {
          buttons.push(control("采用建议", () => post("apply", { id: proposal.id })));
        }
        if (proposal.kind !== "share") buttons.push(control("忽略", () => post("dismiss", { id: proposal.id })));
      } else if (["applied","dismissed"].includes(status) && proposal.canUndo && proposal.kind !== "share") {
        buttons.push(control("撤回", () => post("undo", { id: proposal.id })));
      }
      return [proposal.kind, proposal.project || "—", proposal.person || "—", proposal.reason, h("div", {}, buttons)];
    };
    load(view, ticket, [api(library(listPath, { status }))], (data) => [
      head(conflicts ? "冲突" : "整理建议", ""),
      select([["open","待处理"],["applied","已采用"],["dismissed","已忽略"],["undone","已撤回"]],
        status, (value) => { state.proposalStatus = value; renderSection(); }, "状态"),
      (data.items || []).length ? table(["类型","项目","成员","原因","操作"], data.items.map(rows)) :
        h("p", { class: "note", text: "当前没有符合条件的建议。" }),
    ]);
  }

  const VIEWS = {
    overview: viewOverview, memories: viewMemories, shortcuts: viewShortcuts, kb: viewKb, db: viewDb, graph: viewGraph, skills: viewSkills, requests: viewRequests,
    conflicts: (view, ticket) => viewProposals(view, ticket, true),
    tidy: (view, ticket) => viewProposals(view, ticket, false),
  };

  /* ---- 启动 ---- */

  state.section = sectionFromHash();
  window.addEventListener("hashchange", restoreSection);
  try {
    state.token = sessionStorage.getItem(TOKEN_KEY) || "";
  } catch {
    state.token = "";
  }
  render();
  if (state.token) {
    guarded(async () => {
      try {
        await connect();
      } catch (problem) {
        loginMessage = problem.message || "连不上记忆库";
        state.token = "";
        render();
      }
    });
  }
})();
