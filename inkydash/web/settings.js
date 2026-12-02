// Settings tab: a form generated from the config schema, next to the raw text editor.
//
// One draft object is shared by both views. The form only writes keys you change: a field
// left at its default stays out of the file, and ↺ takes it out again. Uses api(), toast()
// and loadStatus() from index.html.
"use strict";
(() => {
  const $ = (s) => document.querySelector(s);
  const el = (tag, props = {}, ...kids) => {
    const e = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === "class") e.className = v;
      else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
      else if (v !== undefined && v !== null && v !== false) e.setAttribute(k, v === true ? "" : v);
    }
    e.append(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false));
    return e;
  };

  // ---------------------------------------------------------------- state
  let schema = null, defs = {}, extras = { timezones: [], languages: [] };
  let draft = null, loadedData = null, loadedText = "", mtime = null;
  let mode = "form", section = "general", textDirty = false, comments = false;
  let errors = [];                       // [{path: [...], msg}]
  let fields = new Map();                // path string → error element of a rendered field
  const openState = new Map();           // path string → open flag of collapsible cards
  let prunable = new Set();              // objects reached through a declared property
  let checkTimer = null, renderTimer = null, formEdited = false;

  const SECTIONS = [
    ["general", "General", ["timezone", "display", "locale", "holidays", "off_days", "default_screen",
                            "remove_expired_rules", "web"]],
    ["locations", "Locations", ["locations"]],
    ["albums", "Albums", ["albums"]],
    ["screens", "Screens", ["screens"]],
    ["schedule", "Schedule", ["schedule"]],
    ["buttons", "Buttons", ["buttons"]],
    ["providers", "Providers", ["providers"]],
  ];
  const sectionOf = (key) => (SECTIONS.find(([, , keys]) => keys.includes(key)) || ["general"])[0];

  // ---------------------------------------------------------------- paths and the draft
  const pathStr = (path) => path.reduce((s, k) => typeof k === "number" ? `${s}[${k}]` : (s ? `${s}.${k}` : String(k)), "");
  const get = (path, obj = draft) => path.reduce((o, k) => (o == null ? undefined : o[k]), obj);
  const clone = (v) => v === undefined ? undefined : JSON.parse(JSON.stringify(v));

  function set(path, value) {
    let o = draft;
    for (let i = 0; i < path.length - 1; i++) {
      if (o[path[i]] === undefined || o[path[i]] === null || typeof o[path[i]] !== "object") {
        o[path[i]] = typeof path[i + 1] === "number" ? [] : {};
      }
      o = o[path[i]];
    }
    o[path[path.length - 1]] = value;
    changed();
  }

  function unset(path) {
    const parent = get(path.slice(0, -1));
    if (parent && typeof parent === "object" && !Array.isArray(parent)) delete parent[path[path.length - 1]];
    // drop objects that became empty, like "display": {} once its last change is undone
    for (let p = path.slice(0, -1); p.length && prunable.has(pathStr(p)); p = p.slice(0, -1)) {
      const o = get(p);
      if (!o || typeof o !== "object" || Array.isArray(o) || Object.keys(o).length) break;
      delete get(p.slice(0, -1))[p[p.length - 1]];
    }
    changed();
  }

  const serialize = () => JSON.stringify(draft, null, 2) + "\n";
  const formDirty = () => draft !== null && JSON.stringify(draft) !== JSON.stringify(loadedData);
  const dirty = () => (mode === "text" ? textDirty : formDirty());
  // differs from the file as loaded: the row gets a marker, cards and tabs a dot
  const isChanged = (path) => loadedData !== null
    && JSON.stringify(get(path)) !== JSON.stringify(get(path, loadedData));
  const changedClass = (cls, path) => (isChanged(path) ? `${cls} f-changed` : cls);

  function changed() {
    if (mode === "form") formEdited = true;
    showDirty();
    clearTimeout(checkTimer);
    checkTimer = setTimeout(liveCheck, 600);
  }

  function showDirty() {
    const d = dirty();
    $("#config-state").textContent = d ? "unsaved changes" : "";
    $("#config-actions").classList.toggle("dirty", d);
  }

  // ---------------------------------------------------------------- schema helpers
  const INHERIT = ["title", "description", "default", "x-ref", "x-widget"];

  function deref(node) {
    if (!node) return {};
    while (node.$ref) {
      const { $ref, ...rest } = node;
      node = { ...defs[$ref.split("/").pop()], ...rest };
    }
    return node;
  }

  // anyOf [X, null] → X with nullable; other anyOf stay a union of variants
  function resolve(raw) {
    let node = deref(raw);
    if (node.anyOf) {
      const variants = node.anyOf.map(deref);
      const rest = variants.filter((v) => v.type !== "null");
      const nullable = rest.length < variants.length;
      const carry = Object.fromEntries(INHERIT.filter((k) => node[k] !== undefined).map((k) => [k, node[k]]));
      if (rest.length === 1) return { ...rest[0], ...carry, nullable };
      return { ...carry, union: rest.map((v) => ({ ...v, "x-ref": node["x-ref"] ?? v["x-ref"] })), nullable };
    }
    return node;
  }

  const isObject = (n) => n.type === "object" || n.properties || n.additionalProperties;

  function emptyFor(node) {
    node = resolve(node);
    if (node.union) return emptyFor(node.union[0]);
    if (node.oneOf) return { type: Object.keys(node.discriminator.mapping)[0] };
    if (node.const !== undefined) return node.const;
    if (node.enum) return node.enum[0];
    if (node["x-ref"]) return refNames(node["x-ref"])[0] ?? "";
    if (node.type === "array") return [];
    if (isObject(node)) return {};
    if (node.type === "boolean") return false;
    if (node.type === "integer" || node.type === "number") return node.minimum ?? 0;
    if (node["x-widget"] === "time") return "07:00";
    if (node["x-widget"] === "duration") return "10m";
    if (node["x-widget"] === "offset") return "+15m";
    return "";
  }

  function variantLabel(v) {
    if (v.const === false) return "off";
    if (v.const !== undefined) return String(v.const);
    if (v.type === "boolean") return "on / off";
    if (v.type === "array") return "list";
    if (isObject(v)) return v.title ? v.title.replace(/(Opts|Spec|Config)$/, "").toLowerCase() || "options" : "options";
    if (v.type === "integer" || v.type === "number") return "number";
    if (v["x-ref"]) return "one";
    return v["x-widget"] || "text";
  }

  function variantIndex(node, value) {
    const i = node.union.findIndex((v) => {
      if (v.const !== undefined) return value === v.const;
      if (v.type === "array") return Array.isArray(value);
      if (isObject(v)) return value !== null && typeof value === "object" && !Array.isArray(value);
      if (v.type === "boolean") return typeof value === "boolean";
      if (v.type === "integer" || v.type === "number") return typeof value === "number";
      if (v.type === "string") return typeof value === "string";
      return false;
    });
    return i < 0 ? 0 : i;
  }

  function refNames(kind) {
    return Object.keys((draft && draft[kind]) || {});
  }

  // from the field name, not the schema title (which is the class name for nested models)
  const label = (key) => typeof key === "number" ? `#${key + 1}`
    : String(key).replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());

  // ---------------------------------------------------------------- field rows
  // A row: label, widget, "default" badge, ↺ (unset), and an error line.
  function row(key, path, raw, required) {
    const node = resolve(raw);
    const value = get(path);
    const err = el("div", { class: "f-error" });
    fields.set(pathStr(path), err);
    const isDefault = value === undefined && node.default !== undefined && node.default !== null;
    const badge = isDefault ? el("span", { class: "f-badge" }, "default") : null;
    const reset = value !== undefined && !required
      ? el("button", { class: "f-reset", title: "back to the default (remove from the file)", type: "button",
                       onclick: () => { unset(path); render(); } }, "↺")
      : null;
    const help = node.description ? el("div", { class: "f-help" }, node.description) : null;
    const widget = render1(node, path, value, { required, key });
    const block = isObject(node) && !node.union && !node.oneOf || node.type === "array" && !isChoiceList(node);
    return el("div", { class: changedClass(block ? "f-row f-block" : "f-row", path) },
      el("label", { class: "f-label" }, label(key),
         required && (value === undefined || value === null || value === "")
           ? el("span", { class: "f-req", title: "required" }, " *") : null,
         badge, reset),
      el("div", { class: "f-widget" }, widget, help, err));
  }

  function isChoiceList(node) {
    const items = resolve(node.items || {});
    return node.type === "array" && (items.enum || node["x-ref"] || items["x-ref"]) && !isObject(items);
  }

  // ---------------------------------------------------------------- widgets
  function render1(node, path, value, opts = {}) {
    if (node.oneOf && node.discriminator) return discriminated(node, path, value);
    if (node.union) return union(node, path, value, opts);
    if (node.const !== undefined) return el("span", { class: "muted" }, String(node.const));
    if (node.enum) return select(node.enum.map((v) => [v, String(v)]), path, value, node, opts);
    if (node["x-ref"] && node.type !== "array") return refSelect(node, path, value, opts);
    if (node.type === "boolean") return checkbox(path, value, node);
    if (node.type === "integer" || node.type === "number") return number(node, path, value, opts);
    if (node.type === "array") return array(node, path, value);
    if (isObject(node)) return node.properties ? object(node, path, value) : map(node, path, value);
    return string(node, path, value, opts);
  }

  function commit(path, v, opts, rerender = true) {
    if (v === undefined || (v === "" && !opts.required)) unset(path);
    else set(path, v);
    if (rerender) queueRender();
  }

  function queueRender() {
    clearTimeout(renderTimer);
    renderTimer = setTimeout(render, 0);
  }

  function select(options, path, value, node, opts) {
    const current = value ?? node.default;
    const s = el("select", { onchange: (e) => { commit(path, e.target.value === "\u0000" ? undefined : options.find(([v]) => String(v) === e.target.value)[0], opts); render(); } });
    if (node.nullable || (current === undefined && !opts.required)) s.append(new Option("(not set)", "\u0000"));
    if (current === undefined && opts.required) s.append(new Option("choose…", "\u0000"));
    for (const [v, text] of options) s.append(new Option(text, String(v)));
    s.value = current === undefined || current === null ? "\u0000" : String(current);
    return s;
  }

  function refSelect(node, path, value, opts) {
    const names = refNames(node["x-ref"]);
    const options = names.map((n) => [n, n]);
    if (typeof value === "string" && !names.includes(value)) options.push([value, `${value} (missing)`]);
    return select(options, path, value, node, opts);
  }

  function checkbox(path, value, node) {
    const c = el("input", { type: "checkbox", onchange: (e) => { set(path, e.target.checked); render(); } });
    c.checked = value ?? node.default ?? false;
    return c;
  }

  function number(node, path, value, opts) {
    const read = (s) => (s === "" ? undefined : node.type === "integer" ? parseInt(s, 10) : parseFloat(s));
    const n = el("input", { type: "number", step: node.type === "integer" ? 1 : "any", min: node.minimum,
                            max: node.maximum, placeholder: node.default ?? "",
                            onchange: (e) => commit(path, read(e.target.value), opts) });
    n.value = value ?? "";
    if (node.minimum === undefined || node.maximum === undefined) return n;
    const r = el("input", { type: "range", min: node.minimum, max: node.maximum,
                            step: node.type === "integer" ? 1 : (node.maximum - node.minimum) / 100,
                            oninput: (e) => { n.value = e.target.value; commit(path, read(e.target.value), opts, false); },
                            onchange: () => queueRender() });
    r.value = value ?? node.default ?? node.minimum;
    n.addEventListener("input", () => { r.value = n.value; });
    return el("span", { class: "f-inline" }, r, n);
  }

  function string(node, path, value, opts) {
    const w = node["x-widget"];
    if (w === "time") return input("time", path, value, node, opts);
    if (w === "duration" || w === "offset") return duration(node, path, value, opts, w === "offset");
    if (w === "off-day") return offDay(path, value, opts);
    if (node.format === "date-time") return input("datetime-local", path, value, node, opts);
    const key = pathStr(path);
    const list = key === "timezone" ? extras.timezones : key === "locale.language" ? extras.languages : null;
    const i = input("text", path, value, node, opts);
    if (list) {
      const id = `dl-${key.replace(/\W/g, "-")}`;
      i.setAttribute("list", id);
      return el("span", {}, i, el("datalist", { id }, list.map((v) => el("option", { value: v }))));
    }
    return i;
  }

  function input(type, path, value, node, opts) {
    const i = el("input", { type, placeholder: node.default ?? (node.examples || [])[0] ?? "",
                            onchange: (e) => commit(path, e.target.value, opts) });
    i.value = value ?? "";
    return i;
  }

  function duration(node, path, value, opts, offset) {
    const m = /^\+?(\d+)([smhd])$/.exec(value ?? node.default ?? "");
    const num = el("input", { type: "number", min: 0, step: 1, class: "f-short", placeholder: m && value === undefined ? m[1] : "" });
    const unit = el("select", {}, [["s", "sec"], ["m", "min"], ["h", "hours"], ["d", "days"]].map(([v, t]) => new Option(t, v)));
    if (value !== undefined && m) num.value = m[1];
    unit.value = m ? m[2] : "m";
    const write = () => commit(path, num.value === "" ? undefined : `${offset ? "+" : ""}${parseInt(num.value, 10)}${unit.value}`, opts);
    num.addEventListener("change", write);
    unit.addEventListener("change", () => { if (num.value !== "") write(); });
    if (value !== undefined && !m) {               // something the widget can't show: plain text
      return input("text", path, value, node, opts);
    }
    return el("span", { class: "f-inline" }, offset ? "+" : null, num, unit);
  }

  function offDay(path, value, opts) {
    const [a, b] = String(value ?? "").split("/");
    const from = el("input", { type: "date" }), to = el("input", { type: "date" });
    from.value = a || ""; to.value = b || "";
    const write = () => commit(path, from.value ? (to.value && to.value !== from.value ? `${from.value}/${to.value}` : from.value) : "", { required: true });
    from.addEventListener("change", write); to.addEventListener("change", write);
    return el("span", { class: "f-inline" }, from, el("span", { class: "muted" }, "to"), to,
              el("span", { class: "muted" }, "(optional)"));
  }

  // choose one variant of a union, then show that variant's widget
  function union(node, path, value, opts) {
    const current = value === undefined ? node.default : value;
    const idx = current === undefined || current === null ? -1 : variantIndex(node, current);
    const kind = el("select", { class: "f-kind", onchange: (e) => {
      const i = +e.target.value;
      if (i < 0) unset(path); else set(path, emptyFor(node.union[i]));
      render();
    } });
    if (node.nullable || current === undefined || current === null) kind.append(new Option("(not set)", "-1"));
    node.union.forEach((v, i) => kind.append(new Option(variantLabel(v), String(i))));
    kind.value = String(idx);
    if (idx < 0) return kind;
    const v = node.union[idx];
    if (v.const !== undefined) return kind;
    const inner = value === undefined
      ? el("span", { class: "muted" }, `default: ${JSON.stringify(node.default)}`)
      : render1({ ...v, "x-ref": v["x-ref"] ?? node["x-ref"] }, path, value, { ...opts, required: true });
    return el("div", { class: "f-union" }, kind, inner);
  }

  // screens: a type dropdown, then that type's options
  function discriminated(node, path, value) {
    const prop = node.discriminator.propertyName;
    const mapping = node.discriminator.mapping;
    const type = value && value[prop];
    const s = el("select", { onchange: (e) => {
      const keep = value && Object.keys(value).length > 1;
      if (keep && !confirm(`Change the type? This screen's other options are removed.`)) { e.target.value = type; return; }
      set(path, { [prop]: e.target.value }); render();
    } }, Object.keys(mapping).map((t) => new Option(t, t)));
    s.value = type || "";
    const sub = mapping[type] ? deref({ $ref: mapping[type] }) : null;
    return el("div", {}, el("div", { class: "f-row" }, el("label", { class: "f-label" }, "Type"), el("div", { class: "f-widget" }, s)),
              sub ? object(sub, path, value, [prop]) : null);
  }

  function object(node, path, value, skip = []) {
    if (path.length && value === undefined && node.nullable) {
      return el("button", { type: "button", onclick: () => { set(path, {}); render(); } }, "+ Add");
    }
    const box = el("div", { class: "f-object" });
    const required = new Set(node.required || []);
    for (const [k, raw] of Object.entries(node.properties || {})) {
      if (skip.includes(k) || k === "$schema") continue;
      const child = [...path, k];
      if (isObject(resolve(raw))) prunable.add(pathStr(child));
      box.append(row(k, child, raw, required.has(k)));
    }
    if (path.length && node.nullable && value !== undefined) {
      box.append(el("button", { type: "button", class: "danger", onclick: () => { unset(path); render(); } }, "Remove"));
    }
    return box;
  }

  function card(path, title, body, controls) {
    const key = pathStr(path);
    const d = el("details", { class: "f-card", ontoggle: (e) => openState.set(key, e.target.open) });
    d.open = openState.get(key) ?? false;
    const dot = isChanged(path) ? el("span", { class: "f-dot", title: "changed" }) : null;
    d.append(el("summary", {}, title, dot), el("div", { class: "f-card-body" }, controls, body));
    const err = el("div", { class: "f-error" });
    fields.set(key, err);
    d.querySelector(".f-card-body").prepend(err);
    return d;
  }

  // dicts: screens, locations, route_names, buttons.map, …
  function map(node, path, value) {
    const itemNode = node.additionalProperties === true ? { type: "string" } : node.additionalProperties || { type: "string" };
    const entries = Object.entries(value || {});
    const box = el("div", { class: "f-map" });
    // screens are a oneOf without a "type": they still get a card
    const resolved = resolve(itemNode);
    const scalar = resolved.union || !(isObject(resolved) || resolved.oneOf);
    for (const [name] of entries) {
      const child = [...path, name];
      const rename = el("input", { type: "text", value: name, class: "f-name", onchange: (e) => {
        const to = e.target.value.trim();
        if (!to || to === name) { e.target.value = name; return; }
        if (to in value) { toast(`"${to}" already exists`); e.target.value = name; return; }
        renameKey(path, name, to); render();
      } });
      const del = el("button", { type: "button", class: "danger f-small", title: `delete "${name}"`, onclick: () => {
        if (!confirm(`Delete "${name}"?`)) return;
        delete get(path)[name]; changed(); render();
      } }, scalar ? "✕" : "Delete");
      if (scalar) {
        const err = el("div", { class: "f-error" });
        fields.set(pathStr(child), err);
        box.append(el("div", { class: changedClass("f-row", child) },
          el("div", { class: "f-label f-inline f-nowrap" }, rename, del),
          el("div", { class: "f-widget" }, render1(resolved, child, get(child), { required: true }), err)));
      } else {
        const v = get(child);
        const sub = v && v.type && v.type !== name ? el("span", { class: "f-tag" }, v.type) : null;
        box.append(card(child, [name, sub], render1(resolved, child, v, { required: true }),
                        el("div", { class: "row f-controls" }, el("span", { class: "muted" }, "Name"), rename, del)));
      }
    }
    const name = el("input", { type: "text", placeholder: "new name", class: "f-name" });
    const add = () => {
      const n = name.value.trim();
      if (!n) { name.focus(); return; }
      if (value && n in value) { toast(`"${n}" already exists`); return; }
      const fresh = addType ? { type: addType.value }
        : path.length === 1 && path[0] === "albums" ? { path: `photos/${n}` } : emptyFor(itemNode);
      if (fresh.type === "gallery") fresh.albums = Object.keys(draft.albums || {}).slice(0, 1);
      set([...path, n], fresh); openState.set(pathStr([...path, n]), true); render();
    };
    let addType = null;
    const addRow = el("div", { class: "row f-add" }, name);
    if (path[0] === "screens" && path.length === 1) {
      const node1 = resolve(itemNode);
      addType = el("select", {}, Object.keys(node1.discriminator.mapping).map((t) => new Option(t, t)));
      addRow.append(addType);
    }
    addRow.append(el("button", { type: "button", onclick: add }, "+ Add"));
    name.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); add(); } });
    box.append(addRow);
    if (!entries.length) box.prepend(el("p", { class: "muted" }, "None yet."));
    return box;
  }

  function array(node, path, value) {
    const items = resolve(node.items || {});
    const ref = node["x-ref"] || items["x-ref"];
    if (items.enum && !ref) {                          // weekdays, skip_on, modes: checkboxes
      const current = value ?? node.default ?? [];
      const box = el("span", { class: "f-checks" });
      for (const opt of items.enum) {
        const c = el("input", { type: "checkbox", onchange: () => {
          const now = [...box.querySelectorAll("input")].filter((i) => i.checked).map((i) => i.value);
          set(path, items.enum.filter((v) => now.includes(v)));
        } });
        c.value = opt; c.checked = current.includes(opt);
        box.append(el("label", { class: "f-chip" }, c, " ", opt));
      }
      return box;
    }
    const list = value ?? [];
    const box = el("div", { class: "f-list" });
    const move = (i, d) => {
      const arr = get(path); const [x] = arr.splice(i, 1); arr.splice(i + d, 0, x);
      openState.clear(); changed(); render();
    };
    list.forEach((item, i) => {
      const child = [...path, i];
      const controls = el("span", { class: "f-inline f-controls" },
        el("button", { type: "button", class: "f-small", disabled: i === 0, onclick: () => move(i, -1), title: "move up" }, "↑"),
        el("button", { type: "button", class: "f-small", disabled: i === list.length - 1, onclick: () => move(i, 1), title: "move down" }, "↓"),
        el("button", { type: "button", class: "f-small danger", title: "remove", onclick: () => {
          get(path).splice(i, 1); openState.clear(); changed(); render();
        } }, "✕"));
      const itemNode = ref && !items["x-ref"] ? { ...items, "x-ref": ref } : items;
      if (isObject(itemNode)) {
        const title = item && item.name ? `${item.name}${summary(item)}` : `#${i + 1}`;
        box.append(card(child, title, render1(itemNode, child, item, { required: true }), controls));
      } else {
        const err = el("div", { class: "f-error" });
        fields.set(pathStr(child), err);
        box.append(el("div", { class: "f-item" }, el("span", { class: "f-inline" }, render1(itemNode, child, item, { required: true }), controls), err));
      }
    });
    const add = el("button", { type: "button", onclick: () => {
      const fresh = path.length === 1 && path[0] === "schedule" ? newRule() : emptyFor(ref ? { ...items, "x-ref": ref } : items);
      set(path, [...(get(path) ?? clone(node.default) ?? []), fresh]);
      openState.set(pathStr([...path, (get(path) || []).length - 1]), true);
      render();
    } }, "+ Add");
    if (!list.length && value === undefined && node.default != null && node.default.length) {
      box.append(el("p", { class: "muted" }, `default: ${JSON.stringify(node.default)}`));
    }
    box.append(add);
    return box;
  }

  function summary(rule) {
    const w = rule.when || {};
    const at = Array.isArray(w.at) ? w.at.join(", ") : w.at;
    const what = rule.screen || (rule.screens || []).join(" → ");
    return ` · ${what || "?"} · ${w.every || "?"}${at ? " " + at : ""}${w.until ? "–" + w.until : ""}${rule.enabled === false ? " · off" : ""}`;
  }

  function newRule() {
    const names = (draft.schedule || []).map((r) => r.name);
    let n = 1;
    while (names.includes(`rule-${n}`)) n++;
    return { name: `rule-${n}`, when: { every: "day", at: "07:00" }, screen: draft.default_screen || refNames("screens")[0] || "" };
  }

  // ---------------------------------------------------------------- renames follow references
  function renameKey(path, from, to) {
    const obj = get(path);
    const rebuilt = {};
    for (const [k, v] of Object.entries(obj)) rebuilt[k === from ? to : k] = v;
    const parent = path.length ? get(path.slice(0, -1)) : null;
    if (parent) parent[path[path.length - 1]] = rebuilt; else draft = rebuilt;
    const os = pathStr([...path, from]);
    if (openState.has(os)) openState.set(pathStr([...path, to]), openState.get(os));
    if (path.length === 1 && path[0] === "screens") renameRefs("screens", from, to);
    if (path.length === 1 && path[0] === "locations") renameRefs("locations", from, to);
    if (path.length === 1 && path[0] === "albums") renameRefs("albums", from, to);
    changed();
  }

  function renameRefs(kind, from, to) {
    const swap = (v) => (v === from ? to : Array.isArray(v) ? v.map((x) => (x === from ? to : x)) : v);
    const screens = draft.screens || {};
    if (kind === "screens") {
      if (draft.default_screen === from) draft.default_screen = to;
      for (const rule of draft.schedule || []) {
        if (rule.screen === from) rule.screen = to;
        if (rule.screens) rule.screens = swap(rule.screens);
      }
      for (const s of Object.values(screens)) if (s && s.show === from) s.show = to;
      const bmap = draft.buttons && draft.buttons.map;
      if (bmap) {
        if (from in bmap) {
          const re = {};
          for (const [k, v] of Object.entries(bmap)) re[k === from ? to : k] = v;
          draft.buttons.map = re;
        }
        for (const m of Object.values(draft.buttons.map)) {
          for (const [k, v] of Object.entries(m)) if (v === `goto:${from}`) m[k] = `goto:${to}`;
        }
      }
    } else if (kind === "albums") {
      for (const s of Object.values(screens)) if (s && Array.isArray(s.albums)) s.albums = swap(s.albums);
    } else {
      for (const s of Object.values(screens)) {
        if (!s) continue;
        for (const k of ["from", "to", "location"]) if (k in s) s[k] = swap(s[k]);
      }
    }
  }

  // ---------------------------------------------------------------- rendering
  function render() {
    if (!draft || !schema) return;
    const scrollY = window.scrollY;
    const form = $("#form");
    const focusIdx = [...form.querySelectorAll("input, select, button, summary")].indexOf(document.activeElement);
    fields = new Map();
    prunable = new Set();
    const root = schema;
    const keys = SECTIONS.find(([id]) => id === section)[2];
    const box = el("div", { class: "f-object" });
    const required = new Set(root.required || []);
    for (const k of keys) {
      const raw = root.properties[k];
      if (!raw) continue;
      const node = resolve(raw);
      if (isObject(node)) prunable.add(k);
      if (keys.length === 1) {                        // a whole section for one map or list
        const err = el("div", { class: "f-error" });
        fields.set(k, err);
        box.append(err, render1(node, [k], get([k]), { required: required.has(k) }));
      } else {
        box.append(row(k, [k], raw, required.has(k)));
      }
    }
    form.replaceChildren(box);
    renderTabs();
    showErrors();
    if (focusIdx >= 0) form.querySelectorAll("input, select, button, summary")[focusIdx]?.focus({ preventScroll: true });
    window.scrollTo(0, scrollY);
  }

  function renderTabs() {
    const counts = {};
    for (const e of errors) counts[sectionOf(e.path[0])] = (counts[sectionOf(e.path[0])] || 0) + 1;
    $("#form-tabs").replaceChildren(...SECTIONS.map(([id, name, keys]) => el("button", {
      type: "button", "aria-current": id === section ? "true" : "false",
      onclick: () => { section = id; render(); window.scrollTo(0, 0); } }, name,
      keys.some((k) => isChanged([k])) ? el("span", { class: "f-dot", title: "changed" }) : null,
      counts[id] ? el("span", { class: "f-count" }, String(counts[id])) : null)));
  }

  // ---------------------------------------------------------------- errors
  // "schedule[2].when.at: …" → ["schedule", 2, "when", "at"]; pydantic puts the screen type
  // into the location of screen errors ("screens.photos.gallery.fit"), which is dropped here.
  function parseError(line) {
    const m = /^([A-Za-z_$][\w$-]*(?:\[\d+\]|\.[^\s.:[\]]+)*)(?::\s|\s)(.*)$/s.exec(line);
    if (!m) return { path: [], msg: line };
    const path = [];
    m[1].replace(/\[(\d+)\]|\.?([^.[\]]+)/g, (_, i, k) => { path.push(i !== undefined ? +i : k); return ""; });
    if (path[0] === "screens" && path.length > 2) {
      const t = draft && draft.screens && draft.screens[path[1]] && draft.screens[path[1]].type;
      if (path[2] === t) path.splice(2, 1);
    }
    if (!(path[0] in (schema ? schema.properties : {}))) return { path: [], msg: line };
    return { path, msg: line, short: m[2] };
  }

  function showErrors() {
    for (const e of fields.values()) e.textContent = "";
    const global = [];
    for (const e of errors) {
      let p = e.path.slice();
      while (p.length && !fields.has(pathStr(p))) p.pop();
      const target = p.length ? fields.get(pathStr(p)) : null;
      if (target) {
        target.textContent += (target.textContent ? "\n" : "") + (p.length === e.path.length ? e.short || e.msg : e.msg);
        let d = target.closest("details");
        while (d) { d.open = true; d = d.parentElement.closest("details"); }
      } else if (!e.path.length || sectionOf(e.path[0]) === section) {
        global.push(e.msg);
      }
    }
    const others = errors.filter((e) => e.path.length && sectionOf(e.path[0]) !== section).length;
    if (others) global.push(`${others} more in other sections (see the red counts on the tabs).`);
    $("#config-errors").textContent = mode === "form" ? global.join("\n") : errors.map((e) => e.msg).join("\n");
  }

  async function liveCheck() {
    if (mode !== "form" || !draft) return;
    try {
      const r = await api("POST", "/api/config/check", { text: serialize() });
      errors = r.errors.map(parseError);
      renderTabs();
      showErrors();
    } catch (e) { /* offline or logged out: the save will say */ }
  }

  // ---------------------------------------------------------------- loading, modes, saving
  async function load() {
    if (!schema) {
      const s = await api("GET", "/api/schema");
      schema = s.schema; defs = schema.$defs || {}; extras = s;
    }
    const c = await api("GET", "/api/config");
    loadedText = c.text; mtime = c.mtime;
    $("#config").value = c.text; textDirty = false;
    $("#config-path").textContent = c.path;
    $("#config-state").textContent = "";
    $("#config-actions").classList.remove("dirty");
    errors = [];
    const p = await api("POST", "/api/config/parse", { text: c.text });
    if (p.errors) {
      draft = null; loadedData = null;
      setMode("text", true);
      errors = p.errors.map((m) => ({ path: [], msg: m }));
      showErrors();
      toast("The config isn't valid JSON: fix it in the text view");
      return;
    }
    draft = p.data; loadedData = clone(p.data); comments = p.comments;
    setMode(mode, true);
    liveCheck();
  }

  async function setMode(to, quiet) {
    if (to === "form" && mode === "text" && !quiet) {
      const p = await api("POST", "/api/config/parse", { text: $("#config").value });
      if (p.errors) { $("#config-errors").textContent = p.errors.join("\n"); toast("Fix the JSON first"); return; }
      draft = p.data; comments = p.comments;
      if (!loadedData) loadedData = clone(p.data);
    }
    if (to === "text" && mode === "form" && !quiet && draft && formEdited) {
      $("#config").value = serialize();
      textDirty = $("#config").value !== loadedText;
    }
    if (to === "form") formEdited = false;
    mode = to;
    $("#form-view").hidden = mode !== "form";
    $("#text-view").hidden = mode !== "text";
    document.querySelectorAll("#mode button").forEach((b) => b.setAttribute("aria-current", String(b.dataset.mode === mode)));
    $("#comments-note").hidden = !(mode === "form" && comments);
    if (mode === "form") { render(); liveCheck(); } else showErrors();
    showDirty();
  }

  async function save() {
    let text;
    if (mode === "form") {
      if (!formDirty()) { toast("Nothing changed"); $("#config-state").textContent = "no changes"; return; }
      text = serialize();
    } else {
      text = $("#config").value;
    }
    try {
      const r = await api("PUT", "/api/config", { text, mtime });
      if (!r.ok) {
        errors = r.errors.map(parseError);
        if (mode === "form") { renderTabs(); }
        showErrors();
        toast("Not saved: fix the errors");
        return;
      }
      mtime = r.mtime; loadedText = text; $("#config").value = text; textDirty = false;
      const p = await api("POST", "/api/config/parse", { text });
      if (p.data) { draft = p.data; loadedData = clone(p.data); comments = p.comments; }
      errors = [];
      $("#config-actions").classList.remove("dirty");
      $("#config-state").textContent = r.unchanged ? "no changes" : `saved · backup ${r.backup}`;
      toast(r.unchanged ? "Nothing changed" : "Saved: reloading on the Pi");
      if (mode === "form") render(); else showErrors();
      setTimeout(loadStatus, 3000);
    } catch (e) { $("#config-errors").textContent = e.message; toast("Not saved"); }
  }

  async function check() {
    const text = mode === "form" ? serialize() : $("#config").value;
    try {
      const r = await api("POST", "/api/config/check", { text });
      errors = r.errors.map(parseError);
      if (mode === "form") renderTabs();
      showErrors();
      toast(r.ok ? "Config is valid" : "Config has errors");
    } catch (e) { toast(e.message); }
  }

  // ---------------------------------------------------------------- wiring
  const editor = $("#config");
  editor.addEventListener("input", () => { textDirty = true; showDirty(); });
  document.addEventListener("keydown", (e) => {     // Ctrl+S / Cmd+S saves while the Settings tab is open
    if (!(e.ctrlKey || e.metaKey) || e.key.toLowerCase() !== "s" || !$("#settings").classList.contains("on")) return;
    e.preventDefault();
    document.activeElement?.blur?.();               // commits a field that's still being typed in
    setTimeout(save, 0);
  });
  editor.addEventListener("keydown", (e) => {        // Tab indents instead of leaving the editor
    if (e.key !== "Tab" || e.shiftKey) return;
    e.preventDefault(); document.execCommand("insertText", false, "  ");
  });
  document.querySelectorAll("#mode button").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
  $("#check").addEventListener("click", check);
  $("#save").addEventListener("click", save);
  $("#reload").addEventListener("click", () => {
    if (!dirty() || confirm("Discard your unsaved changes?")) load().catch((e) => toast(e.message));
  });
  window.addEventListener("beforeunload", (e) => { if (dirty()) e.preventDefault(); });

  window.settings = {
    open: () => (mtime === null ? load().catch((e) => toast(e.message)) : undefined),
    dirty,
  };
})();
