"use strict";
const byId = id => document.getElementById(id);
const schema = JSON.parse(byId("openapi").textContent);
const models = schema.components?.schemas ?? {};
const query = byId("query");
const main = byId("content");
const navigation = byId("navigation");
const narrow = matchMedia("(max-width: 800px)");
let chinese = true;
const t = (zh, en) => chinese ? zh : en;
const localized = (labels, term) => chinese ? labels[term] || term : term;
const guides = Array.from(document.querySelectorAll("template"), template =>
  Array.from(template.content.querySelectorAll("article")));
const tags = {
  "workspace-agents": "智能体角色", conversations: "会话与消息", tasks: "任务与委派",
  results: "结果与文件", a2a: "A2A 协议", workspaces: "工作空间", auth: "身份认证",
  "workspace-model-presets": "模型预设", "api-keys": "个人密钥", "background-tasks": "后台任务",
  "workspace-settings": "工作空间设置", "workspace-members": "成员", health: "健康检查",
  system: "系统信息", attachments: "附件", memory: "记忆", artifacts: "产物", other: "其他"
};
const actions = {
  "List My Workspaces": "查看我的工作空间", "Get Workspace Model Presets": "查看模型预设",
  "Create Conversation": "创建会话", "Send Message": "发送消息", "List Messages": "消息历史",
  "Get Conversation Bootstrap": "读取会话快照", "Get Agent Instances": "查询智能体实例",
  "Stream Conversation": "订阅会话事件与续传", "Stream Run": "单次运行事件",
  "Execution Graph": "查看会话执行图", "Run Graph": "查看运行图", "Cancel Active Run": "停止运行",
  "Submit Worker Answer": "提交审批答复", "List Agents": "列出智能体", "Get Agent": "查看智能体",
  "Create Agent": "新建角色草稿", "Edit Draft": "更新草稿", Publish: "发布角色",
  "Update Policy": "更新授权策略", Restore: "恢复草稿", Preview: "测试角色",
  "Read Task": "查询任务状态", Delegate: "委派子任务", "Cancel Task": "取消任务",
  "Retry Task": "重试任务", "Revise Task": "修订目标", External: "委派外部服务",
  "External Status": "查询外部任务状态", "Read Messages": "查询任务收件箱",
  "Subscribe Task": "订阅任务", "Publish Message": "发布消息", "Request Reply": "发起请求",
  Reply: "答复请求", Result: "按引用读取结果", Download: "下载文件版本", Operations: "文件操作记录"
};
const aliases = {
  Result: "result_ref data.result 成果 子任务",
  "Send Message": "Supervisor 主智能体 子智能体 追问",
  "Stream Conversation": "SSE Last-Event-ID cursor 授权错误 撤权",
  "Get Conversation Bootstrap": "审批 pending_approvals active_runs cursor",
  "Read Task": "子任务 result_ref", "External Status": "外部服务"
};

function element(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}

function link(href, text) {
  const node = element("a", text);
  node.href = href;
  return node;
}

function methodLabel(method) {
  const node = element("span", method, "method");
  node.dataset.method = method;
  return node;
}

function references(value) {
  const names = new Set();
  function collect(node) {
    if (!node || typeof node !== "object") return;
    const name = node.$ref?.match(/^#\/components\/schemas\/([^/]+)$/)?.[1];
    if (name && Object.hasOwn(models, name)) names.add(name);
    for (const child of Object.values(node)) collect(child);
  }
  collect(value);
  // Set iteration visits new references as they are added, including each recursive type once.
  for (const name of names) collect(models[name]);
  return [...names];
}

const groups = new Map();
const endpoints = new Map();
const ws = "/api/v1/ws/{workspace_id}";
for (const [path, item] of Object.entries(schema.paths)) {
  for (const [verb, operation] of Object.entries(item)) {
    if (!/^(get|put|post|delete|patch|head|options|trace)$/.test(verb)) continue;
    const tag = operation.tags?.[0] || "other";
    const method = verb.toUpperCase();
    const key = "#api/" + method + path;
    const summary = operation.summary || operation.operationId || path;
    const fields = references([item.parameters, operation])
      .map(name => JSON.stringify(models[name])).join(" ");
    const search = [method, path, tag, tags[tag], actions[summary], aliases[summary],
                    JSON.stringify(operation), fields].join(" ").toLowerCase();
    const entry = {key, tag, path, method, operation, summary, search};
    endpoints.set(key, entry);
    if (!groups.has(tag)) groups.set(tag, []);
    groups.get(tag).push(entry);
  }
}

function current() {
  try { return decodeURIComponent(location.hash) || "#guide/start"; }
  catch { return "#guide/start"; }
}

function menu(open) {
  document.body.classList.toggle("menu", open);
  byId("menu").setAttribute("aria-expanded", String(open));
  byId("menu").textContent = open ? t("返回", "Back") : t("目录", "Menu");
}

function active(node) {
  if (node.getAttribute("href") === current()) node.setAttribute("aria-current", "page");
  return node;
}

function buildNavigation() {
  const words = query.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
  const matches = text => words.every(word => text.includes(word));
  const pathSearch = words.some(word => word.startsWith("/"));
  const list = document.createDocumentFragment();
  const titles = guides[chinese ? 0 : 1].map((page, index) => {
    const search = guides.map(group => group[index].textContent).join(" ");
    const keys = page.dataset.keywords.toLowerCase();
    const title = page.querySelector("h1").textContent;
    const rank = matches(title.toLowerCase()) ? 0 : matches(keys) ? 1 : 2;
    return { page, title, rank, search: keys + " " + search.toLowerCase() };
  });
  titles.sort((a, b) => a.rank - b.rank);
  let found = 0;
  for (const {page, title, search} of titles) {
    if (pathSearch || !matches(search)) continue;
    if (found++ === 0) list.append(element("h2", t("接入指南", "Guides")));
    list.append(active(link("#guide/" + page.id, title)));
  }
  let count = 0;
  const order = new Set([...Object.keys(tags), ...Array.from(groups.keys()).sort()]);
  for (const tag of order) {
    const rows = groups.get(tag)?.filter(row => matches(row.search));
    if (!rows?.length) continue;
    // Prefer an actual path match over words found only in a shared response schema.
    if (pathSearch) {
      const direct = row => Number(matches(row.path.toLowerCase()));
      rows.sort((a, b) => direct(b) - direct(a));
    }
    if (!count) list.append(element("h2", t("接口目录", "Endpoints")));
    count += rows.length;
    const group = element("details");
    const heading = element("summary", localized(tags, tag));
    heading.append(element("span", rows.length));
    group.append(heading);
    group.open = words.length > 0 || rows.some(row => row.key === current());
    for (const row of rows) {
      const node = active(link(row.key));
      node.append(methodLabel(row.method), " " + localized(actions, row.summary));
      node.append(element("small", row.path.startsWith(ws) ? row.path.slice(ws.length) : row.path));
      group.append(node);
    }
    list.append(group);
  }
  const status = byId("count");
  const guidesText = found + (found === 1 ? " guide" : " guides");
  const pathsText = count + (count === 1 ? " endpoint" : " endpoints");
  status.textContent = words.length ? t(found + " 篇指南 · " + count + " 个接口",
                                        guidesText + " · " + pathsText) : "";
  if (!found && !count) {
    const reset = element("button", t("清除筛选", "Clear search"));
    reset.onclick = clearSearch;
    list.append(element("p", t("尝试输入路径或字段名。", "Try a path or field name.")), reset);
  }
  navigation.replaceChildren(list);
}

function clearSearch() {
  query.value = "";
  buildNavigation();
  query.focus();
}

function codeBox(value, label) {
  const node = element("pre", JSON.stringify(value, null, 2));
  node.dataset.label = label;
  return node;
}

function disclosure(title, node) {
  const details = element("details");
  details.append(element("summary", title), node);
  return details;
}

function decorateCode(pre) {
  const figure = element("figure");
  const label = element("figcaption", pre.dataset.label);
  const copy = element("button", t("复制", "Copy"));
  copy.setAttribute("aria-live", "polite");
  copy.onclick = async () => {
    try {
      await navigator.clipboard.writeText(pre.textContent);
      copy.textContent = t("已复制", "Copied");
    } catch {
      const selection = getSelection();
      const range = document.createRange();
      range.selectNodeContents(pre);
      selection.removeAllRanges();
      selection.addRange(range);
      copy.textContent = t("请手动复制", "Copy selection");
    }
    setTimeout(() => { copy.textContent = t("复制", "Copy"); }, 2500);
  };
  label.append(copy);
  pre.replaceWith(figure);
  figure.append(label, pre);
}

function typeLabel(spec) {
  if (spec.$ref) return spec.$ref.split("/").pop();
  if (spec.items) return typeLabel(spec.items) + "[]";
  const options = spec.anyOf || spec.oneOf || spec.allOf;
  if (options) return options.map(typeLabel).join(spec.allOf ? " & " : " | ");
  return spec.type || (spec.enum ? spec.enum.join(" | ") : "any");
}

function fieldTable(fields) {
  const table = element("table", null, "fields");
  const header = table.createTHead().insertRow();
  for (const name of [t("字段", "Field"), t("类型", "Type"), t("说明与限制", "Notes and limits")]) {
    header.append(element("th", name));
  }
  const body = table.createTBody();
  for (const field of fields) {
    const spec = field.schema || {};
    const row = body.insertRow();
    const name = row.insertCell();
    name.append(element("code", field.name), element("small", [field.in,
      field.required ? t("必填", "Required") : t("可选", "Optional")].filter(Boolean).join(" · ")));
    const type = row.insertCell();
    type.append(element("code", typeLabel(spec)));
    const notes = row.insertCell();
    notes.textContent = field.description || spec.description || "";
    for (const key of ["format", "enum", "default", "minimum", "maximum", "minLength",
                       "maxLength", "minItems", "maxItems", "pattern", "const"]) {
      if (Object.hasOwn(spec, key)) {
        notes.append(element("small", key + " = " + JSON.stringify(spec[key])));
      }
    }
    if (!notes.textContent) notes.textContent = "—";
  }
  return table;
}

function appendModels(parent, refs) {
  for (const name of refs) {
    const details = element("details");
    details.append(element("summary", name + " · JSON Schema"));
    details.ontoggle = () => {
      if (!details.open) return;
      const code = codeBox(models[name], name);
      details.append(code);
      decorateCode(code);
      details.ontoggle = null;
    };
    parent.append(details);
  }
}

function describe(spec) {
  const block = element("section");
  const refs = references(spec);
  const model = spec.$ref ? models[refs[0]] : spec;
  const fields = Object.entries(model?.properties || {}).map(([name, definition]) => ({
    name, schema: definition, required: model.required?.includes(name)
  }));
  block.append(element("code", typeLabel(spec)));
  if (fields.length) block.append(fieldTable(fields));
  appendModels(block, refs);
  return block;
}

function payload(body) {
  if (body.description) main.append(element("p", body.description));
  for (const [type, part] of Object.entries(body.content || {})) {
    main.append(element("p", type, "lead"));
    if (part.schema) main.append(describe(part.schema));
    if ("example" in part) {
      const example = codeBox(part.example, t("示例", "Example"));
      if (type === "text/event-stream" && typeof part.example === "string") {
        example.textContent = part.example;
        example.className = "wrap";
      }
      main.append(example);
    }
    if (part.examples) main.append(codeBox(part.examples, t("示例", "Examples")));
  }
}

function showOperation(row) {
  const op = row.operation;
  const title = localized(actions, row.summary);
  const path = element("div", null, "path");
  path.append(methodLabel(row.method), element("span", row.path));
  main.append(element("div", t("接口目录", "Endpoints") + " / " + localized(tags, row.tag),
                      "crumb"), element("h1", title), path);
  if (op.description) main.append(element("p", op.description));
  if (row.path.startsWith(ws)) {
    main.append(element("p", t("工作空间接口。请使用已获授权的工作空间 ID。",
      "Workspace API. Use an authorized workspace ID."), "note"));
  }
  const parameters = [...(schema.paths[row.path].parameters || []), ...(op.parameters || [])];
  if (parameters.length) {
    main.append(element("h2", t("请求参数", "Parameters")), fieldTable(parameters));
    appendModels(main, references(parameters));
  }
  if (op.requestBody) {
    main.append(element("h2", op.requestBody.required ? t("请求体 · 必填", "Request body · Required")
                                                     : t("请求体", "Request body")));
    payload(op.requestBody);
  }
  main.append(element("h2", t("响应", "Responses")));
  for (const [status, response] of Object.entries(op.responses || {})) {
    main.append(element("h3", status));
    payload(response);
  }
  main.append(disclosure(t("原始 OpenAPI 定义", "Raw OpenAPI operation"), codeBox(op, row.method)));
  const related = guides[chinese ? 0 : 1].filter(article =>
    Array.from(article.querySelectorAll("a.request"))
      .some(a => a.getAttribute("href") === row.key));
  if (related.length) main.append(element("h2", t("相关指南", "Related guides")));
  for (const guide of related) {
    main.append(link("#guide/" + guide.id, guide.querySelector("h1").textContent), element("br"));
  }
}

function render(focus) {
  const key = current();
  menu(false);
  main.replaceChildren();
  const row = endpoints.get(key);
  if (row) {
    showOperation(row);
  } else {
    const pages = guides[chinese ? 0 : 1];
    const guide = pages.find(page => key === "#guide/" + page.id) || pages[0];
    main.append(element("div", t("接入指南", "Guides") + " / " + schema.info.title, "crumb"),
                guide.cloneNode(true));
  }
  main.querySelectorAll("pre").forEach(decorateCode);
  const outline = byId("outline");
  outline.replaceChildren(element("h2", t("本页目录", "On this page")));
  for (const h of main.querySelectorAll("h2")) {
    const entry = element("button", h.textContent);
    entry.onclick = () => { h.tabIndex = -1; h.focus(); h.scrollIntoView({block:"start"}); };
    outline.append(entry);
  }
  const footer = element("p", t("离线手册 · 本页不会发送 API 请求。",
                                "Offline guide · This page never sends API requests."), "lead");
  main.append(footer);
  document.title = main.querySelector("h1").textContent + " · CubePlex API";
  byId("reader").scrollTop = 0;
  buildNavigation();
  if (focus) main.focus({preventScroll: true});
}

function translate() {
  document.documentElement.lang = t("zh-Hans", "en");
  const language = byId("language");
  language.textContent = t("English", "简体中文");
  language.lang = t("en", "zh-Hans");
  byId("heading").textContent = t("接口手册", "API guide");
  query.placeholder = t("搜索接口、字段或指南", "Find an endpoint or field");
  query.setAttribute("aria-label", query.placeholder);
  const save = byId("download");
  save.title = t("导出 OpenAPI", "Export OpenAPI");
  save.setAttribute("aria-label", save.title);
  save.querySelector("span").textContent = save.title;
  render(false);
}

byId("language").onclick = () => { chinese = !chinese; translate(); };
byId("download").onclick = () => {
  const file = new Blob([JSON.stringify(schema, null, 2)], {type:"application/json"});
  const url = URL.createObjectURL(file);
  const anchor = link(url);
  anchor.download = "openapi.json";
  anchor.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
};
byId("menu").onclick = () => menu(!document.body.classList.contains("menu"));
narrow.addEventListener("change", () => menu(false));
query.oninput = buildNavigation;
query.onkeydown = event => {
  if (event.key === "Enter" && !event.isComposing) navigation.querySelector("a")?.click();
};
document.addEventListener("keydown", event => {
  if (event.ctrlKey || event.altKey || event.metaKey || event.isComposing) return;
  if (event.key === "/" && event.target !== query) {
    event.preventDefault();
    if (narrow.matches) menu(true);
    query.focus();
    query.select();
  } else if (event.key === "Escape") {
    if (query.value) clearSearch();
    else if (narrow.matches) { menu(false); byId("menu").focus(); }
  }
});
navigation.onclick = event => {
  if (event.target.closest("a")?.getAttribute("href") === current()) {
    event.preventDefault();
    menu(false);
    main.focus();
    byId("reader").scrollTop = 0;
  }
};
window.addEventListener("hashchange", () => render(true));
translate();
