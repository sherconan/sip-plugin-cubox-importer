// Cubox 收藏、正文与标注的增量导入器（Sip 社区插件 sip-plugin/v2）
// 数据来源：Cubox 官方 CLI 的只读接口（/c/api/cli/*），凭据是本机保存的 API 链接。
// 宿主约束：单次执行最多 16 次 HTTP 请求；正文要逐篇调用 card/detail，
// 因此大库首次同步需要多次点击「立即导入」，每次都会从上次的位置继续。
// Author: sherconan | 域名白名单：cubox.pro、cubox.cc

var MAX_HTTP_CALLS = 16; // 与沙箱单次执行的 HTTP 上限保持一致
var PAGE_LIMIT_MAX = 50; // Cubox 列表接口每页上限（官方 CLI 默认 50）
var STATE_VERSION = 3;
var LOOKBACK_MS = 24 * 60 * 60 * 1000; // 标注增量窗口的回看时长，覆盖同步期间的改动
var MAX_DETAIL_FAILURES = 3; // 同一篇卡片连续拉取失败多少次后跳过，避免卡死整个同步
var MAX_SKIPPED = 500;
var MAX_ANN_SEEN = 2000; // 记录"已导入且未变化"的标注上限，超出就清空重来
var COLOR_MAP = {
  yellow: "yellow",
  amber: "yellow",
  orange: "yellow",
  green: "green",
  blue: "blue",
  pink: "red",
  red: "red",
  purple: "purple"
};

// ---------- 基础工具 ----------

function logInfo(msg) {
  try {
    sip.log.info(String(msg));
  } catch (e) {
    // 日志失败不影响主流程
  }
}

function logWarn(msg) {
  try {
    sip.log.warn(String(msg));
  } catch (e) {
    // 日志失败不影响主流程
  }
}

// cardLevel 表示问题出在这一篇卡片本身（比如已被删除），连续多次后可以跳过。
function pluginError(code, message, cardLevel) {
  var err = new Error(code + "：" + message);
  err.code = code;
  err.cardLevel = !!cardLevel;
  return err;
}

function errorText(e) {
  return e && e.message ? String(e.message) : String(e);
}

function idOf(v) {
  if (v === null || v === undefined) return "";
  return String(v).trim();
}

function asBool(v, fallback) {
  if (typeof v === "boolean") return v;
  if (v === null || v === undefined) return fallback;
  if (typeof v === "number") return v !== 0;
  var s = String(v).trim().toLowerCase();
  if (s === "") return fallback;
  return !(s === "false" || s === "0" || s === "off" || s === "no");
}

function asStringArray(v) {
  var out = [];
  if (v === null || v === undefined) return out;
  var src = Array.isArray(v) ? v : [v];
  for (var i = 0; i < src.length; i++) {
    var s = idOf(src[i]);
    if (s && out.indexOf(s) === -1) out.push(s);
  }
  return out;
}

function toMap(arr) {
  var m = {};
  for (var i = 0; i < arr.length; i++) m["$" + arr[i]] = true;
  return m;
}

function pickArray(data) {
  if (Array.isArray(data)) return data;
  if (data && typeof data === "object") {
    var keys = ["items", "list", "cards", "annotations"];
    for (var i = 0; i < keys.length; i++) {
      if (Array.isArray(data[keys[i]])) return data[keys[i]];
    }
  }
  return [];
}

function pad(n, width) {
  var s = String(Math.abs(n));
  while (s.length < width) s = "0" + s;
  return s;
}

// Cubox 时间形如 2006-01-02T15:04:05.000-0700（偏移可能没有冒号），统一转成 RFC3339。
function toIso(raw) {
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "number" && isFinite(raw)) {
    var ms = raw < 10000000000 ? raw * 1000 : raw;
    return new Date(ms).toISOString();
  }
  var s = String(raw).trim();
  if (!s) return null;
  var m = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?(?:\.(\d{1,6}))?)?\s*(Z|[+-]\d{2}:?\d{2})?$/.exec(s);
  if (!m) {
    var t = Date.parse(s);
    return isNaN(t) ? null : new Date(t).toISOString();
  }
  var msPart = m[7] ? Number((m[7] + "000").slice(0, 3)) : 0;
  var utc = Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3]), m[4] ? Number(m[4]) : 0, m[5] ? Number(m[5]) : 0, m[6] ? Number(m[6]) : 0, msPart);
  var off = m[8];
  if (!off) {
    // 没有时区信息时按本机时区解释
    utc = new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]), m[4] ? Number(m[4]) : 0, m[5] ? Number(m[5]) : 0, m[6] ? Number(m[6]) : 0, msPart).getTime();
  } else if (off !== "Z") {
    var sign = off.charAt(0) === "-" ? -1 : 1;
    var digits = off.slice(1).replace(":", "");
    utc -= sign * (Number(digits.slice(0, 2)) * 60 + Number(digits.slice(2, 4))) * 60000;
  }
  return new Date(utc).toISOString();
}

// Cubox 接口要求的时间格式：2006-01-02T15:04:05.000-0700（按本机时区）。
function toApiTime(ms) {
  var d = new Date(ms);
  var off = -d.getTimezoneOffset();
  var sign = off < 0 ? "-" : "+";
  var abs = Math.abs(off);
  return (
    d.getFullYear() + "-" + pad(d.getMonth() + 1, 2) + "-" + pad(d.getDate(), 2) + "T" +
    pad(d.getHours(), 2) + ":" + pad(d.getMinutes(), 2) + ":" + pad(d.getSeconds(), 2) + "." + pad(d.getMilliseconds(), 3) +
    sign + pad(Math.floor(abs / 60), 2) + pad(abs % 60, 2)
  );
}

function esc(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function looksLikeHtml(s) {
  var head = s.replace(/^\s+/, "").slice(0, 200);
  if (head.charAt(0) !== "<") return false;
  return /<(?:p|div|h[1-6]|ul|ol|table|blockquote|section|article|figure|pre|hr)\b/i.test(s);
}

// ---------- 配置 ----------

function parseApiLink(raw) {
  var s = idOf(raw);
  if (!s) {
    throw pluginError("NOT_CONFIGURED", "请先在插件设置里填写 Cubox API 链接并保存");
  }
  var m = /^https?:\/\/([A-Za-z0-9.-]+)(?::\d+)?\/c\/api\/save\/([A-Za-z0-9._~%-]+)\/?(?:[?#].*)?$/.exec(s);
  if (m) {
    var host = m[1].toLowerCase();
    if (!/(^|\.)cubox\.(pro|cc)$/.test(host)) {
      throw pluginError("NOT_CONFIGURED", "API 链接的域名不是 cubox.pro 或 cubox.cc，请检查后重新填写");
    }
    return { server: host, token: m[2] };
  }
  // 也接受直接粘贴 token（默认国内版服务器）
  if (/^[A-Za-z0-9._~%-]{8,}$/.test(s)) return { server: "cubox.pro", token: s };
  throw pluginError("NOT_CONFIGURED", "API 链接格式不对，应形如 https://cubox.pro/c/api/save/xxxx");
}

function resolveConfig(ctx) {
  var settings = (ctx && ctx.settings) || {};
  var cred = parseApiLink(settings.cuboxApiLink);
  var pageSize = parseInt(settings.pageSize, 10);
  if (!isFinite(pageSize) || pageSize < 1) pageSize = PAGE_LIMIT_MAX;
  if (pageSize > PAGE_LIMIT_MAX) pageSize = PAGE_LIMIT_MAX;
  var folderIds = asStringArray(settings.folderFilter);
  var tagIds = asStringArray(settings.tagFilter);
  return {
    server: cred.server,
    token: cred.token,
    fetchContent: asBool(settings.fetchContent, true),
    fetchHighlights: asBool(settings.fetchHighlights, true),
    folderAsTag: asBool(settings.folderAsTag, true),
    includeInsight: asBool(settings.includeInsight, false),
    pageSize: pageSize,
    folderIds: folderIds,
    tagIds: tagIds,
    filtersKey: JSON.stringify([folderIds, tagIds])
  };
}

// ---------- HTTP ----------

function requestJson(cfg, calls, method, path, body) {
  if (calls.used >= MAX_HTTP_CALLS) {
    throw pluginError("BUDGET_EXHAUSTED", "本次执行的请求次数已用完");
  }
  calls.used++;
  var headers = { Authorization: "Bearer " + cfg.token, Accept: "application/json" };
  var opts = { url: "https://" + cfg.server + path, method: method, headers: headers };
  if (body !== null && body !== undefined) {
    headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  var resp;
  try {
    resp = sip.http.fetch(opts);
  } catch (e) {
    throw pluginError("UPSTREAM_ERROR", "请求 Cubox 接口失败（" + errorText(e) + "）");
  }
  var status = resp && typeof resp.status === "number" ? resp.status : 0;
  if (status === 401 || status === 403) {
    throw pluginError("AUTH_EXPIRED", "Cubox API 链接已失效，请在插件设置里重新粘贴并保存");
  }
  if (status === 429) {
    throw pluginError("RATE_LIMITED", "Cubox 接口限流，请稍后再点一次「立即导入」");
  }
  if (status >= 500) {
    throw pluginError("UPSTREAM_ERROR", "Cubox 服务暂时不可用（HTTP " + status + "）");
  }
  if (status < 200 || status >= 300) {
    throw pluginError("UPSTREAM_ERROR", "Cubox 接口返回异常（HTTP " + status + "）", true);
  }
  var payload;
  try {
    payload = JSON.parse((resp && resp.body) || "{}");
  } catch (e2) {
    throw pluginError("UPSTREAM_ERROR", "Cubox 接口返回的不是 JSON");
  }
  var code = payload && payload.code;
  if (code !== undefined && code !== null && Number(code) !== 200) {
    var msg = idOf(payload && payload.message);
    if (Number(code) === 401 || Number(code) === 403 || /token|auth|登录|授权|凭证/i.test(msg)) {
      throw pluginError("AUTH_EXPIRED", "Cubox API 链接已失效，请在插件设置里重新粘贴并保存");
    }
    throw pluginError("UPSTREAM_ERROR", "Cubox 接口报错（code " + code + (msg ? "：" + msg : "") + "）", true);
  }
  return payload && payload.data !== undefined && payload.data !== null ? payload.data : {};
}

function fetchDetail(cfg, calls, cardId) {
  return requestJson(cfg, calls, "GET", "/c/api/cli/card/detail?id=" + encodeURIComponent(cardId), null);
}

function fetchNameMap(cfg, calls, path) {
  var arr = pickArray(requestJson(cfg, calls, "GET", path, null));
  var map = {};
  for (var i = 0; i < arr.length; i++) {
    var it = arr[i] || {};
    var id = idOf(it.id);
    if (id) map[id] = idOf(it.nested_name) || idOf(it.name) || id;
  }
  return map;
}

// ---------- 数据转换 ----------

function cardTitle(card) {
  return idOf(card.title) || idOf(card.article_title) || idOf(card.url) || "未命名收藏";
}

function cardAuthor(card) {
  return idOf(card.author) || idOf(card.domain);
}

function folderName(folder) {
  if (!folder) return "";
  if (typeof folder === "string") return folder.trim();
  if (typeof folder === "object") return idOf(folder.nested_name) || idOf(folder.name);
  return "";
}

function cardTagNames(card) {
  var names = [];
  var raw = Array.isArray(card.tags) ? card.tags : [];
  for (var i = 0; i < raw.length; i++) {
    var t = raw[i];
    var name = typeof t === "string" ? t.trim() : (t && typeof t === "object" ? idOf(t.nested_name) || idOf(t.name) : "");
    if (name && names.indexOf(name) === -1) names.push(name);
  }
  return names;
}

function cardTags(card, cfg, folderTag) {
  var tags = cardTagNames(card);
  if (cfg.folderAsTag) {
    var folder = folderTag === undefined ? folderName(card.folder) : folderTag;
    if (folder && tags.indexOf(folder) === -1) tags.push(folder);
  }
  return tags;
}

// 标注增量阶段会碰到筛选范围之外的卡片，这里按同一筛选条件再判断一次。
function cardMatchesFilters(card, cfg, tagNames) {
  if (cfg.folderIds.length) {
    var fid = card.folder && typeof card.folder === "object" ? idOf(card.folder.id) : "";
    if (cfg.folderIds.indexOf(fid) === -1) return false;
  }
  if (cfg.tagIds.length && tagNames) {
    var names = cardTagNames(card);
    var hit = false;
    for (var i = 0; i < cfg.tagIds.length; i++) {
      var nm = tagNames[cfg.tagIds[i]];
      if (nm && names.indexOf(nm) !== -1) {
        hit = true;
        break;
      }
    }
    if (!hit) return false;
  }
  return true;
}

function insightMarkdown(insight) {
  if (!insight || typeof insight !== "object") return "";
  var parts = [];
  var summary = idOf(insight.summary);
  if (summary) parts.push("## AI 摘要\n\n" + summary);
  var qas = Array.isArray(insight.qas) ? insight.qas : [];
  for (var i = 0; i < qas.length; i++) {
    var qa = qas[i] || {};
    var q = idOf(qa.q) || idOf(qa.question);
    var a = idOf(qa.a) || idOf(qa.answer);
    if (q) parts.push("### " + q + (a ? "\n\n" + a : ""));
  }
  return parts.join("\n\n");
}

function insightHtml(insight) {
  if (!insight || typeof insight !== "object") return "";
  var parts = [];
  var summary = idOf(insight.summary);
  if (summary) parts.push("<h2>AI 摘要</h2><p>" + esc(summary) + "</p>");
  var qas = Array.isArray(insight.qas) ? insight.qas : [];
  for (var i = 0; i < qas.length; i++) {
    var qa = qas[i] || {};
    var q = idOf(qa.q) || idOf(qa.question);
    var a = idOf(qa.a) || idOf(qa.answer);
    if (q) parts.push("<h3>" + esc(q) + "</h3>" + (a ? "<p>" + esc(a) + "</p>" : ""));
  }
  return parts.join("\n");
}

function buildArticle(card, cfg, withContent, folderTag) {
  var article = {
    id: "cb-" + idOf(card.id),
    title: cardTitle(card),
    url: idOf(card.url),
    author: cardAuthor(card),
    summary: idOf(card.description),
    tags: cardTags(card, cfg, folderTag),
    bookmarked: !!card.starred,
    publishedAt: toIso(card.create_time)
  };
  if (withContent) {
    var content = idOf(card.content);
    if (content) {
      if (looksLikeHtml(content)) {
        var extraHtml = cfg.includeInsight ? insightHtml(card.insight) : "";
        article.html = extraHtml ? content + "\n<hr>\n" + extraHtml : content;
      } else {
        var extraMd = cfg.includeInsight ? insightMarkdown(card.insight) : "";
        article.markdown = extraMd ? content + "\n\n---\n\n" + extraMd : content;
      }
    }
  }
  return article;
}

function buildHighlights(card) {
  var out = [];
  var anns = Array.isArray(card.annotations) ? card.annotations : [];
  if (!anns.length) return out;
  var title = cardTitle(card);
  var url = idOf(card.url);
  var author = cardAuthor(card);
  for (var i = 0; i < anns.length; i++) {
    var a = anns[i] || {};
    var text = idOf(a.text);
    if (!text) continue; // 只有图片、没有文字的标注无法作为划线导入
    var hl = {
      externalId: "cb-ann-" + (idOf(a.id) || idOf(card.id) + "-" + i),
      sourceTitle: title,
      sourceUrl: url,
      sourceAuthor: author,
      quoteOrig: text,
      positionOrder: i
    };
    var note = idOf(a.note);
    if (note) hl.note = note;
    var color = COLOR_MAP[idOf(a.color).toLowerCase()];
    if (color) hl.color = color;
    var createdAt = toIso(a.create_time);
    if (createdAt) hl.createdAt = createdAt;
    out.push(hl);
  }
  return out;
}

function toOptions(data) {
  var arr = pickArray(data);
  var out = [];
  for (var i = 0; i < arr.length; i++) {
    var it = arr[i] || {};
    var value = idOf(it.id);
    if (!value) continue;
    out.push({ value: value, label: idOf(it.nested_name) || idOf(it.name) || value });
  }
  out.sort(function (a, b) {
    return a.label < b.label ? -1 : a.label > b.label ? 1 : 0;
  });
  return out;
}

// ---------- 游标状态 ----------
//
// 列表接口的排序方向官方没有写明，所以增量分两路扫描，兼容正序和倒序：
//   头部扫描：从最新一页开始，遇到已知卡片就停（倒序接口的新卡片在顶部）。
//   尾部扫描：从上次的位置继续往后翻，直到空页（正序接口的新卡片在末尾）。
// 每次执行开始时两路都会重新开始；写入是幂等的，重复的卡片只会刷新。

function emptyState(filtersKey) {
  return {
    v: STATE_VERSION,
    filtersKey: filtersKey,
    headIds: [], // 上一轮头部扫描完成时第一页的卡片 ID，用来判断哪些是新卡片
    headCursor: null,
    headFirstIds: [], // 本轮头部扫描第一页的卡片 ID
    headPageFirstId: null,
    headDone: false,
    tailCursor: null,
    tailPageFirstId: null,
    tailDone: false,
    detailsSkipped: false, // 扫描列表时没有拉取详情，之后打开开关需要重新扫描
    pending: [], // 已列出、还没拉取正文的卡片 ID
    annSince: null, // 标注增量窗口起点（Cubox 时间格式）
    annCursor: null, // 标注列表游标
    annPending: [], // 标注列表里出现、还没拉取详情的卡片 ID
    annFullScan: false, // 需要从最早开始扫描全部标注
    annSeen: {}, // 时间窗内已导入且未变化的标注：$标注ID -> 标注列表里的 update_time（没有就记 create_time）
    hlSkipped: false, // 首次同步时关闭了标注，之后打开需要全量扫描标注
    failCounts: {}, // 连续拉取失败的卡片及次数（键带 $ 前缀）
    skipped: [] // 已跳过的卡片 ID（详情接口一直报错）
  };
}

function loadState(cursor, filtersKey) {
  var st = emptyState(filtersKey);
  if (cursor === null || cursor === undefined) return st;
  var s = String(cursor).trim();
  if (!s) return st;
  var parsed = null;
  try {
    parsed = JSON.parse(s);
  } catch (e) {
    parsed = null;
  }
  // 版本不匹配或筛选条件变了：重新扫描（写入是幂等的，不会产生重复）
  if (!parsed || typeof parsed !== "object" || parsed.v !== STATE_VERSION) return st;
  if (parsed.filtersKey !== filtersKey) return st;
  st.headIds = asStringArray(parsed.headIds);
  st.headCursor = idOf(parsed.headCursor) || null;
  st.headFirstIds = asStringArray(parsed.headFirstIds);
  st.headPageFirstId = idOf(parsed.headPageFirstId) || null;
  st.headDone = !!parsed.headDone;
  st.tailCursor = idOf(parsed.tailCursor) || null;
  st.tailPageFirstId = idOf(parsed.tailPageFirstId) || null;
  st.tailDone = !!parsed.tailDone;
  st.detailsSkipped = !!parsed.detailsSkipped;
  st.pending = asStringArray(parsed.pending);
  st.annSince = idOf(parsed.annSince) || null;
  st.annCursor = idOf(parsed.annCursor) || null;
  st.annPending = asStringArray(parsed.annPending);
  st.annFullScan = !!parsed.annFullScan;
  if (parsed.annSeen && typeof parsed.annSeen === "object") {
    var seenKeys = Object.keys(parsed.annSeen);
    for (var s = 0; s < seenKeys.length && s < MAX_ANN_SEEN; s++) {
      var stamp = parsed.annSeen[seenKeys[s]];
      if (seenKeys[s].charAt(0) === "$" && typeof stamp === "string" && stamp) st.annSeen[seenKeys[s]] = stamp;
    }
  }
  st.hlSkipped = !!parsed.hlSkipped;
  if (parsed.failCounts && typeof parsed.failCounts === "object") {
    var fcKeys = Object.keys(parsed.failCounts);
    for (var i = 0; i < fcKeys.length; i++) {
      var n = Number(parsed.failCounts[fcKeys[i]]);
      if (fcKeys[i].charAt(0) === "$" && isFinite(n) && n > 0) st.failCounts[fcKeys[i]] = n;
    }
  }
  st.skipped = asStringArray(parsed.skipped).slice(0, MAX_SKIPPED);
  return st;
}

// ---------- 动作 ----------

function testConnection(ctx) {
  var cfg = resolveConfig(ctx);
  var calls = { used: 0 };
  var folders = pickArray(requestJson(cfg, calls, "GET", "/c/api/cli/folder/list", null));
  var tags = pickArray(requestJson(cfg, calls, "GET", "/c/api/cli/tag/list", null));
  return {
    ok: true,
    message: "连接成功（" + cfg.server + "）：" + folders.length + " 个收藏夹、" + tags.length + " 个标签"
  };
}

function listFolders(ctx) {
  var cfg = resolveConfig(ctx);
  var calls = { used: 0 };
  return { options: toOptions(requestJson(cfg, calls, "GET", "/c/api/cli/folder/list", null)) };
}

function listTags(ctx) {
  var cfg = resolveConfig(ctx);
  var calls = { used: 0 };
  return { options: toOptions(requestJson(cfg, calls, "GET", "/c/api/cli/tag/list", null)) };
}

function importBatch(ctx, input) {
  var cfg = resolveConfig(ctx);
  var st = loadState(input ? input.cursor : null, cfg.filtersKey);
  var calls = { used: 0 };
  var detailOn = cfg.fetchContent || cfg.fetchHighlights;
  var articles = [];
  var articleIndex = {};
  var highlights = [];
  var highlightSeen = {};
  var notes = [];
  var pendingMap = toMap(st.pending);
  var tagNames = null;
  var folderMap = null; // 收藏夹 ID -> 层级名，按需拉取一次
  var annStamps = {}; // 本次标注列表里看到的 $标注ID -> 时间戳，导入成功后记入 annSeen

  // 卡片里的收藏夹只有 name，没有层级名；第一次用到时拉一次收藏夹列表把层级名补上。
  function folderTagOf(folder) {
    if (!cfg.folderAsTag || !folder || typeof folder !== "object") return "";
    if (idOf(folder.nested_name)) return idOf(folder.nested_name);
    var fid = idOf(folder.id);
    if (!fid) return folderName(folder);
    if (!folderMap) {
      try {
        folderMap = fetchNameMap(cfg, calls, "/c/api/cli/folder/list");
      } catch (e) {
        var folderCode = e && e.code ? String(e.code) : "";
        if (folderCode === "AUTH_EXPIRED" || folderCode === "NOT_CONFIGURED") throw e;
        logWarn("拉取收藏夹列表失败：" + errorText(e));
        folderMap = {};
      }
    }
    return folderMap[fid] || folderName(folder);
  }

  function pushArticle(article) {
    var key = "$" + article.id;
    if (articleIndex[key] !== undefined) {
      articles[articleIndex[key]] = article;
      return;
    }
    articleIndex[key] = articles.length;
    articles.push(article);
  }

  function pushHighlights(list) {
    for (var i = 0; i < list.length; i++) {
      var key = "$" + list[i].externalId;
      if (highlightSeen[key]) continue;
      highlightSeen[key] = true;
      highlights.push(list[i]);
    }
  }

  // 先写入元数据，再排队拉取正文和标注。
  function enqueue(card) {
    var cid = idOf(card.id);
    if (!cid) return "";
    pushArticle(buildArticle(card, cfg, false, folderTagOf(card.folder)));
    if (detailOn && !pendingMap["$" + cid]) {
      pendingMap["$" + cid] = true;
      st.pending.push(cid);
    }
    return cid;
  }

  function listBody(cursor) {
    var body = { limit: cfg.pageSize };
    if (cursor) body.last_card_id = cursor;
    if (cfg.folderIds.length) body.folder_filters = cfg.folderIds;
    if (cfg.tagIds.length) body.tag_filters = cfg.tagIds;
    return body;
  }

  // 记录这篇卡片里的标注已经导入，之后时间窗里再看到且没有变化就不用重新拉取。
  // 详情里的标注没有 update_time，所以统一记标注列表里看到的那个时间戳，下次才能对上。
  function markSeen(card) {
    var anns = Array.isArray(card.annotations) ? card.annotations : [];
    for (var i = 0; i < anns.length; i++) {
      var aid = idOf((anns[i] || {}).id);
      if (aid && annStamps["$" + aid]) st.annSeen["$" + aid] = annStamps["$" + aid];
    }
  }

  // 逐篇拉取详情；遇到限流或上游错误就停在当前这一篇，下次从它继续。
  // 如果是这一篇卡片本身的问题（比如已被删除），连续失败 MAX_DETAIL_FAILURES 次后跳过。
  function drain(queue, checkFilters) {
    while (queue.length && calls.used < MAX_HTTP_CALLS) {
      var cardId = queue[0];
      var detail = null;
      try {
        detail = fetchDetail(cfg, calls, cardId);
      } catch (e) {
        var code = e && e.code ? String(e.code) : "";
        if (code === "AUTH_EXPIRED" || code === "NOT_CONFIGURED") throw e;
        var failKey = "$" + cardId;
        if (e && e.cardLevel) {
          var fails = (st.failCounts[failKey] || 0) + 1;
          if (fails >= MAX_DETAIL_FAILURES) {
            delete st.failCounts[failKey];
            queue.shift();
            if (st.skipped.indexOf(cardId) === -1 && st.skipped.length < MAX_SKIPPED) st.skipped.push(cardId);
            logWarn("已跳过无法拉取详情的卡片 id=" + cardId + "（连续失败 " + fails + " 次）");
            continue;
          }
          st.failCounts[failKey] = fails;
        }
        logWarn("card/detail 失败 id=" + cardId + "：" + errorText(e));
        notes.push("拉取正文时中断（" + errorText(e) + "），下次从这一篇继续");
        return false;
      }
      queue.shift();
      delete st.failCounts["$" + cardId];
      if (!detail || !idOf(detail.id)) continue;
      if (checkFilters && !cardMatchesFilters(detail, cfg, tagNames)) continue;
      pushArticle(buildArticle(detail, cfg, cfg.fetchContent, folderTagOf(detail.folder)));
      if (cfg.fetchHighlights) pushHighlights(buildHighlights(detail));
      if (checkFilters) markSeen(detail);
    }
    return true;
  }

  // 时间窗之外的标注不会再出现在标注列表里，对应的记录可以丢掉。
  function pruneSeen() {
    var keys = Object.keys(st.annSeen);
    if (keys.length > MAX_ANN_SEEN) {
      st.annSeen = {};
      return;
    }
    var cutoff = Date.now() - LOOKBACK_MS - 60 * 60 * 1000;
    for (var i = 0; i < keys.length; i++) {
      var iso = toIso(st.annSeen[keys[i]]);
      var t = iso ? Date.parse(iso) : NaN;
      if (!isFinite(t) || t < cutoff) delete st.annSeen[keys[i]];
    }
  }

  // 0) 设置变化：补齐之前跳过的内容；两路扫描每次执行都重新开始
  if (!detailOn) {
    st.pending = [];
    pendingMap = {};
    st.detailsSkipped = true;
  } else if (st.detailsSkipped) {
    st.detailsSkipped = false;
    st.headIds = [];
    st.headCursor = null;
    st.headFirstIds = [];
    st.headPageFirstId = null;
    st.headDone = false;
    st.tailCursor = null;
    st.tailPageFirstId = null;
    st.tailDone = false;
    notes.push("已重新扫描收藏以补齐正文和标注");
  }
  if (st.headDone) {
    st.headDone = false;
    st.headCursor = null;
    st.headFirstIds = [];
    st.headPageFirstId = null;
  }
  if (st.tailDone) st.tailDone = false;
  if (!cfg.fetchHighlights) {
    st.annPending = [];
  } else if (st.hlSkipped) {
    st.hlSkipped = false;
    st.annFullScan = true;
    st.annCursor = null;
    st.annPending = [];
    st.annSeen = {};
    notes.push("开始补齐历史标注");
  }

  // 1) 头部扫描：从最新一页开始，遇到已知卡片就停
  if (!st.headDone) {
    var page = pickArray(requestJson(cfg, calls, "POST", "/c/api/cli/card/filter", listBody(st.headCursor)));
    var ids = [];
    for (var i = 0; i < page.length; i++) ids.push(idOf((page[i] || {}).id));
    if (!st.headFirstIds.length) st.headFirstIds = ids.slice(0, cfg.pageSize);
    var knownMap = toMap(st.headIds);
    var hitKnown = false;
    var lastId = "";
    for (var j = 0; j < page.length; j++) {
      var cid = ids[j];
      if (!cid) continue;
      lastId = cid;
      if (knownMap["$" + cid]) {
        hitKnown = true;
        continue;
      }
      enqueue(page[j] || {});
    }
    var firstId = ids.length ? ids[0] : "";
    if (!lastId) {
      // 空页：整库都扫完了
      st.headDone = true;
      st.tailDone = true;
      st.tailCursor = st.headCursor;
      if (st.headFirstIds.length) st.headIds = st.headFirstIds;
    } else if (hitKnown) {
      st.headDone = true;
      st.headIds = st.headFirstIds;
    } else if (st.headPageFirstId && firstId === st.headPageFirstId) {
      st.headDone = true;
      st.tailDone = true;
      st.tailCursor = st.headCursor;
      st.headIds = st.headFirstIds;
      logWarn("列表游标没有前进，停止扫描（firstId=" + firstId + "）");
      notes.push("列表游标没有前进，已停止扫描，请检查筛选条件");
    } else {
      st.headCursor = lastId;
      st.headPageFirstId = firstId;
    }
  }

  // 2) 尾部扫描：从上次的位置继续往后翻，直到空页
  if (st.headDone && !st.tailDone) {
    var page2 = pickArray(requestJson(cfg, calls, "POST", "/c/api/cli/card/filter", listBody(st.tailCursor)));
    var first2 = "";
    var last2 = "";
    for (var k = 0; k < page2.length; k++) {
      var got = enqueue(page2[k] || {});
      if (!got) continue;
      if (!first2) first2 = got;
      last2 = got;
    }
    if (!last2) {
      st.tailDone = true;
    } else if (st.tailPageFirstId && first2 === st.tailPageFirstId) {
      st.tailDone = true;
      logWarn("尾部扫描的游标没有前进，停止扫描（firstId=" + first2 + "）");
      notes.push("列表游标没有前进，已停止扫描，请检查筛选条件");
    } else {
      st.tailCursor = last2;
      st.tailPageFirstId = first2;
    }
  }

  // 3) 详情：给已列出的卡片补正文和标注
  var ok = drain(st.pending, false);

  // 4) 标注增量：两路扫描都完成、详情也补齐后，按时间窗拉取新标注
  var listDone = st.headDone && st.tailDone;
  var annCaughtUp = !cfg.fetchHighlights;
  if (ok && cfg.fetchHighlights && listDone && !st.pending.length) {
    if (st.annSince === null && !st.annFullScan) st.annSince = toApiTime(Date.now() - LOOKBACK_MS);
    var pageFetched = false;
    var pageFull = false;
    if (!st.annPending.length && calls.used < MAX_HTTP_CALLS) {
      var body2 = { limit: cfg.pageSize };
      if (st.annCursor) body2.last_annotation_id = st.annCursor;
      if (st.annSince) body2.start_time = st.annSince;
      var anns = pickArray(requestJson(cfg, calls, "POST", "/c/api/cli/annotation/filter", body2));
      pageFetched = true;
      pageFull = anns.length >= cfg.pageSize;
      var annMap = toMap(st.annPending);
      var skippedMap = toMap(st.skipped);
      var lastAnn = "";
      for (var a = 0; a < anns.length; a++) {
        var ann = anns[a] || {};
        var aid = idOf(ann.id);
        if (aid) lastAnn = aid;
        var ac = idOf(ann.card_id);
        if (!ac || skippedMap["$" + ac]) continue;
        var stamp = idOf(ann.update_time) || idOf(ann.create_time);
        if (aid && stamp) annStamps["$" + aid] = stamp;
        if (aid && stamp && st.annSeen["$" + aid] === stamp) continue; // 已导入且没有变化
        if (!annMap["$" + ac]) {
          annMap["$" + ac] = true;
          st.annPending.push(ac);
        }
      }
      if (lastAnn) st.annCursor = lastAnn;
    }
    if (st.annPending.length) {
      if (cfg.tagIds.length && !tagNames && calls.used < MAX_HTTP_CALLS) {
        try {
          tagNames = fetchNameMap(cfg, calls, "/c/api/cli/tag/list");
        } catch (e) {
          var tagCode = e && e.code ? String(e.code) : "";
          if (tagCode === "AUTH_EXPIRED" || tagCode === "NOT_CONFIGURED") throw e;
          logWarn("拉取标签列表失败：" + errorText(e));
          notes.push("拉取标签列表失败（" + errorText(e) + "），下次继续");
          ok = false;
        }
      }
      // 有标签筛选但还没拿到标签名时先不处理，避免导入筛选范围之外的卡片
      if (ok && (!cfg.tagIds.length || tagNames)) ok = drain(st.annPending, true);
    }
    if (pageFetched && ok && !st.annPending.length) {
      if (pageFull) {
        logInfo("标注页已满，继续下一页（cursor=" + st.annCursor + "）");
      } else {
        st.annSince = toApiTime(Date.now() - LOOKBACK_MS);
        st.annCursor = null;
        st.annFullScan = false;
        annCaughtUp = true;
        pruneSeen();
      }
    }
  }
  if (!cfg.fetchHighlights && listDone && !st.pending.length) st.hlSkipped = true;

  var hasMore = !listDone || st.pending.length > 0 || st.annPending.length > 0 || !annCaughtUp;
  var waiting = st.pending.length + st.annPending.length;
  var parts = ["本次拉取文章 " + articles.length + " 篇、划线 " + highlights.length + " 条"];
  if (waiting > 0) {
    parts.push("还有 " + waiting + " 篇待补正文或标注，请再点一次「立即导入」");
  } else if (hasMore) {
    parts.push("还有内容没拉完，请再点一次「立即导入」");
  } else {
    parts.push("已同步到最新");
  }
  if (st.skipped.length) parts.push("有 " + st.skipped.length + " 篇卡片无法拉取详情，已跳过");
  for (var n = 0; n < notes.length; n++) parts.push(notes[n]);
  var message = parts.join("；");
  logInfo(message);

  return {
    feedTitle: "Cubox 收藏",
    groupName: "插件导入",
    articles: articles,
    highlights: highlights,
    hasMore: hasMore,
    nextCursor: JSON.stringify(st),
    message: message
  };
}

globalThis.plugin = {
  testConnection: testConnection,
  importBatch: importBatch,
  listFolders: listFolders,
  listTags: listTags
};
