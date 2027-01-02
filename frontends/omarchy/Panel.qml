import QtQuick
import QtQuick.Controls as QQC
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui

// KI-Sessions: list UI in the style of sid.sessions (MIT, Sudhanshugtm/omarchy-session-browser:
// brand pills, agent tiles, expanding rows with key hints), fed by our own `session-tower`
// collector (hosts, pins, token usage, live state) instead of that plugin's scanner.
Panel {
  id: root
  moduleName: "dnames.sessions"
  ipcTarget: "dnames.sessions"
  manageIpc: false
  Translations { id: shellStrings; directory: Qt.resolvedUrl("i18n") }
  // The panel follows the shell language unless `session-tower setting language` names one.
  readonly property string ownLanguage: {
    var choice = (head.settings || {}).language || "auto"
    return choice === "auto" ? "" : choice
  }
  readonly property string decimal: ownLanguage === "" ? I18n.decimal : ownLanguage === "de" ? "," : "."
  FileView {
    id: ownCatalog
    path: root.ownLanguage === "" ? "" : decodeURIComponent(Qt.resolvedUrl("i18n/" + root.ownLanguage + ".json").toString().replace(/^file:\/\//, ""))
    blockLoading: true
  }
  QtObject {
    id: strings
    readonly property var own: {
      if (root.ownLanguage === "") return null
      try { return JSON.parse(ownCatalog.text()) } catch (e) { return null }
    }
    function t(key) {
      if (!own || own[key] === undefined) return shellStrings.t(key)
      return typeof own[key] === "string" ? own[key] : own[key].other
    }
    function tn(key, n) {
      if (!own || own[key] === undefined) return shellStrings.tn(key, n)
      return own[key][n === 1 ? "one" : "other"]
    }
  }
  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color dimmed: Qt.darker(foreground, 1.4)
  readonly property color faint: Qt.darker(foreground, 1.9)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  // The engine ships with the plugin, so nothing has to be on the PATH.
  readonly property string cli: decodeURIComponent(Qt.resolvedUrl("../../bin/session-tower").toString().replace(/^file:\/\//, ""))
  // Every session and the statistics: megabytes, so only an open panel reads them.
  property var snapshot: ({ rows: [], usage_scopes: {}, research: {} })
  // Counters, sources and settings of the last answer, brief ones included; enough for a closed panel.
  property var head: ({ hosts: [], live_count: 0, open_count: 0 })
  // Running and recent rows that arrived while the panel was closed.
  property var recentRows: []
  property string tab: "now"
  property string query: ""
  property string hostFilter: ""
  property string toolFilter: ""
  property string selectedKey: ""
  // Session keys whose subagents are unfolded; everything else stays collapsed.
  property var expanded: ({})
  // Families that show all their subagents instead of the first `familyPreview`.
  property var expandedAll: ({})
  readonly property int familyPreview: 8
  // Filter by last known state ("" = all) and sort order: time, status or tokens.
  property string statusFilter: ""
  property string sortMode: "time"
  readonly property var sortModes: query !== "" ? ["relevance", "time", "status", "tokens"] : ["time", "status", "tokens"]
  // A search starts by relevance; the order chosen for browsing comes back when it is cleared.
  property string searchSort: "relevance"
  readonly property string activeSort: query !== "" ? searchSort : sortMode
  readonly property var sortLabels: ({ "relevance": strings.t("sort.relevance"), "time": strings.t("sort.time"), "status": strings.t("sort.status"), "tokens": strings.t("sort.tokens") })
  // Short names for the filter pills; the badge on a row keeps the long ones.
  readonly property var statusShort: ({ "running": strings.t("short.running"),
    "waiting": strings.t("short.waiting"),
    "stuck": strings.t("short.stuck"),
    "failed": strings.t("short.failed"),
    "aborted": strings.t("short.aborted"),
    "done": strings.t("short.done"),
    "idle": strings.t("short.idle") })
  readonly property var statusOrder: ["running", "waiting", "stuck", "failed", "aborted", "done", "idle"]
  // Change fingerprint of the last snapshot; the reader sends it back so an unchanged cache is not re-read.
  property string stamp: ""
  // The same for the last complete snapshot; empty: read a complete one next.
  property string fullStamp: ""
  // The ListView model is a list of keys that is only replaced when the keys change, so a data refresh
  // updates rows in place instead of rebuilding them. `modelResets` counts the replacements.
  property var listKeys: []
  property string listSig: ""
  property int modelResets: 0
  readonly property string moreMarker: "\u0001more:"
  readonly property string dayMarker: "\u0001day:"
  // Main repository to show ("" = all), and whether the pills to choose one are open.
  property string projectFilter: ""
  property bool projectsOpen: false
  // Session shown in the preview that replaces the list, and its text.
  property string previewKey: ""
  property var preview: ({ key: "", request: "", messages: [] })
  readonly property bool previewing: previewKey !== "" && listTab
  readonly property var previewed: rowByKey[previewKey] || null
  readonly property real wheelNotch: Style.space(120)
  readonly property real touchFactor: 4
  property string message: ""
  property string actionVerb: ""
  property string actionKey: ""
  // Ranked hits of the last `session-tower search`, and the tab to return to when it is cleared.
  property var hits: ({ query: "", archive_ok: true, hits: [] })
  property string tabBeforeSearch: ""
  // Who started a session: "mine" hides runs started by scripts, timers and other agents.
  property string originFilter: "mine"
  readonly property var originLabels: ({ "mine": strings.t("origin.mine"), "auto": strings.t("origin.auto"), "all": strings.t("origin.all") })
  property bool editing: false
  property string copiedKey: ""
  // Key of the session whose delete button was pressed once; a second press deletes.
  property string armedDelete: ""
  property double now: Date.now() / 1000
  readonly property var rowByKey: {
    var map = {}
    snapshot.rows.forEach(function(r) { map[r.key] = r })
    archivedRows.forEach(function(r) { map[r.key] = r })
    return map
  }
  // Hits that only the archive still holds; they exist in the list while the search does.
  readonly property var archivedRows: {
    if (query === "" || hits.query !== query) return []
    var known = {}
    snapshot.rows.forEach(function(r) { known[r.key] = true })
    return hits.hits.filter(function(h) { return h.row && !known[h.key] }).map(function(h) { return h.row })
  }
  readonly property var hitByKey: {
    var map = {}
    if (query !== "" && hits.query === query) hits.hits.forEach(function(h, i) { map[h.key] = { rank: i, prompt: h.prompt, excerpt: h.excerpt } })
    return map
  }
  readonly property var selected: rowByKey[selectedKey] || null
  // What a key acts on: never a session that a tab, filter or search has taken off the screen.
  readonly property var target: previewing ? previewed : selectedIndex >= 0 ? selected : null
  readonly property bool selectedLocal: !!selected && selected.host === snapshot.local_host
  readonly property var stats: {
    var key = hostFilter !== "" && toolFilter !== ""
      ? "host:" + hostFilter + "\0tool:" + toolFilter
      : hostFilter !== "" ? "host:" + hostFilter
      : toolFilter !== "" ? "tool:" + toolFilter : "all"
    return (snapshot.usage_scopes || {})[key] || snapshot.usage_stats || ({})
  }
  readonly property var research: snapshot.research && snapshot.research.repos ? snapshot.research : ({ repos: [] })
  readonly property bool listTab: tab !== "stats" && tab !== "research"
  readonly property bool researchShown: research.repos.length > 0 || !!(snapshot.research && snapshot.research.checked_at)
  readonly property var views: researchShown ? ["now", "next", "history", "stats", "research"] : ["now", "next", "history", "stats"]

  // Brand look per tool, colours and logos as in sid.sessions; unknown tools get a neutral tile.
  readonly property var toolBrands: ({
    "claude":       { name: "Claude Code", color: "#D97757", icon: "icons/claude.svg",   glyph: "CL" },
    "codex":        { name: "Codex",       color: "#10A37F", icon: "icons/openai.svg",   glyph: "CX" },
    "opencode":     { name: "opencode",    color: "#E5C07B", icon: "icons/opencode.svg", glyph: "OC" },
    "pi":           { name: "Pi",          color: "#E06C75", icon: "",                   glyph: "π" },
    "antigravity":  { name: "Antigravity", color: "#8AB4F8", icon: "icons/antigravity.svg", glyph: "AG" },
    "cursor":       { name: "Cursor",      color: "#E8E8E8", icon: "icons/cursor.svg",   glyph: "CU" },
    "workplace":    { name: "Workplace",   color: "#7AA2F7", icon: "",                   glyph: "WP" },
    "issue-worker": { name: "Issue-Worker", color: "#BB9AF7", icon: "",                  glyph: "IW" }
  })
  // Last known state of a session (collector field `outcome`), shown as a coloured badge.
  // "Fertig" is the agent's own end of its last turn, not proof that the task is complete.
  readonly property var outcomeLook: ({
    "running": { label: strings.t("outcome.running"),        color: "#7AA2F7" },
    "waiting": { label: strings.t("outcome.waiting"), color: "#E0AF68" },
    "done":    { label: strings.t("outcome.done"),          color: "#9ECE6A" },
    "aborted": { label: strings.t("outcome.aborted"),     color: "#F7768E" },
    "failed":  { label: strings.t("outcome.failed"),  color: "#F7768E" },
    "stuck":   { label: strings.t("outcome.stuck"),          color: "#FF9E64" },
    "idle":    { label: strings.t("outcome.idle"),          color: "#787C99" }
  })
  // One desktop notification (grouped) when sessions that ran for a while stop, wait, hang or abort,
  // and a quiet counter dot on the dock button until the panel is opened. Short turns stay silent.
  // The on/off switch is stored by the collector: `omarchy-shell dnames.sessions setNotify off`.
  readonly property bool notifyEnabled: (head.settings || {}).notify !== "off"
  property var runningSince: ({})
  property bool notifySeeded: false
  property int unseen: 0
  function plainText(value) {
    return String(value === undefined || value === null ? "" : value).replace(/&/g, strings.t("notify.and")).replace(/</g, "‹").replace(/>/g, "›")
  }
  function notifyGroup(events) {
    var title, body
    if (events.length === 1) {
      var r = events[0]
      title = plainText(brand(r.tool).name + " · " + r.title)
      body = plainText(outcomeLook[r.outcome].label + (r.summary ? ": " + r.summary : ""))
    } else {
      var counts = {}, order = []
      events.forEach(function(e) {
        var label = outcomeLook[e.outcome].label
        if (!counts[label]) { counts[label] = 0; order.push(label) }
        counts[label]++
      })
      title = strings.t("app.title")
      body = plainText(order.map(function(l) { return counts[l] + "× " + l }).join(" · ")
        + "\n" + events.slice(0, 3).map(function(e) { return e.title }).join("\n"))
    }
    Quickshell.execDetached(["notify-send", "-a", strings.t("app.title"), title, body])
  }
  function notifyTransitions(rows) {
    var t = Date.now() / 1000, next = {}, events = [], present = {}
    rows.forEach(function(r) { present[r.key] = true })
    // Keep the clock of rows missing for a refresh (a flapping source); forget old ones.
    Object.keys(runningSince).forEach(function(k) {
      if (!present[k] && t - runningSince[k] < 6 * 3600) next[k] = runningSince[k]
    })
    rows.forEach(function(r) {
      if (r.outcome === "running") { next[r.key] = runningSince[r.key] || t; return }
      if (r.stale) { if (runningSince[r.key]) next[r.key] = runningSince[r.key]; return }
      var began = runningSince[r.key]
      if (!began || !outcomeLook[r.outcome] || r.outcome === "idle" || t - began < 90) return
      events.push(r)
    })
    runningSince = next
    if (notifySeeded && events.length > 0 && !opened) {
      unseen += events.length
      if (notifyEnabled) notifyGroup(events)
    }
    notifySeeded = true
  }
  function outcomeOf(r) { return outcomeLook[r.outcome] || null }
  // Fold or unfold the subagents of a session; on a subagent row it acts on the session above.
  function toggleFamily(r) {
    if (!r) return
    var parent = isChild(r) ? rowByKey[r.parent_key] : r
    if (!parent || !childrenOf[parent.key]) return
    var next = Object.assign({}, expanded)
    if (next[parent.key]) delete next[parent.key]
    else next[parent.key] = true
    expanded = next
    if (!next[parent.key]) {
      var all = Object.assign({}, expandedAll)
      delete all[parent.key]
      expandedAll = all
    }
    // Folding from a child (or the footer) would leave the list somewhere below the family.
    select(parent)
    Qt.callLater(function() { revealKey(parent.key) })
  }
  function foldAll() {
    expanded = ({})
    expandedAll = ({})
    if (selected && isChild(selected)) select(rowByKey[selected.parent_key])
    Qt.callLater(function() { if (selected) revealKey(selected.key) })
  }
  function toggleAll(parentKey) {
    var next = Object.assign({}, expandedAll)
    if (next[parentKey]) delete next[parentKey]
    else next[parentKey] = true
    expandedAll = next
  }
  function showKey(key) {
    var i = listKeys.indexOf(key)
    if (i >= 0) sessionList.positionViewAtIndex(i, ListView.Contain)
  }
  // Jump to a row that may be far away: with rows of varying height `Contain` works from estimates and
  // misses, while `Beginning` places the row where it was actually laid out.
  function revealKey(key) {
    var i = listKeys.indexOf(key)
    if (i >= 0) sessionList.positionViewAtIndex(i, ListView.Beginning)
  }
  // The line on a session that has subagents: counts, tokens, running ones and the agent types.
  function familyLabel(r) {
    var kids = childrenOf[r.key]
    if (!kids) return ""
    var s = r.subagents
    var types = r.subagent_types ? Object.keys(r.subagent_types).slice(0, 3).map(function(t) {
      return r.subagent_types[t] + " " + (t === "?" ? strings.t("family.noType") : t)
    }).join(" · ") : ""
    return (expanded[r.key] ? "▾ " : "▸ ") + kids.length + (kids.length === 1 ? " Subagent" : " Subagents")
      + (r.subagent_tokens ? " · " + tokensShort(r.subagent_tokens) + " Tok" : "")
      + (s && s.running ? " · " + strings.t("count.running").arg(s.running) : "")
      + (types ? "  (" + types + ")" : "")
  }
  // Subtasks and counters that exist for this row: todo list, subagents, agy steps, cursor diff.
  function facts(r) {
    var out = []
    var t = r.todos
    if (t && t.total) out.push("☑ " + t.done + "/" + t.total + (t.cancelled ? " (" + strings.t("facts.cancelled").arg(t.cancelled) + ")" : ""))
    var s = r.subagents
    if (!childrenOf[r.key] && s && s.total) out.push("⑂ " + s.total + (s.total === 1 ? " Subagent" : " Subagents")
      + (s.running ? " · " + strings.t("count.running").arg(s.running) : "") + (s.aborted ? " · " + strings.t("facts.aborted").arg(s.aborted) : ""))
    if (r.steps) out.push((r.tool === "hermes"
      ? strings.tn("facts.messages", r.steps)
      : strings.tn("facts.steps", r.steps)).arg(r.steps))
    if (r.tool_calls) out.push(strings.tn("facts.toolCalls", r.tool_calls).arg(r.tool_calls))
    if (r.changes) out.push("+" + r.changes.added + " −" + r.changes.removed)
    if (r.headless) out.push("headless")
    return out.join("  ·  ")
  }
  // Only Claude, Codex and Pi have a native resume; other rows would just answer with an error.
  function canResume(r) { return !r.archived && (r.tool === "claude" || r.tool === "codex" || r.tool === "pi") }
  // Just finished or stopped work belongs on "Jetzt" too; headless and exec runs would flood it.
  function recentOutcome(r) {
    return (r.outcome === "done" || r.outcome === "aborted" || r.outcome === "failed")
      && !r.headless && r.mode !== "exec" && r.updated_at > now - 6 * 3600
  }
  function brand(tool) {
    var b = toolBrands[tool]
    return b ? b : { name: String(tool), color: "#7AA2F7", icon: "", glyph: String(tool).slice(0, 2).toUpperCase() }
  }

  function outcomeRank(r) {
    var i = statusOrder.indexOf(r.outcome)
    return i < 0 ? statusOrder.length : i
  }
  // Own tokens plus those of the subagents.
  function rowWeight(r) { return ((r.usage && r.usage.total) || 0) + (r.subagent_tokens || 0) }
  function modelOf(r) { return (r.usage && r.usage.model) || r.model || r.agent_model || "" }

  // A subagent belongs to whoever started its session, and a search finds it through that session.
  function mainOf(r) { return (r.parent_key && rowByKey[r.parent_key]) || r }
  readonly property var queryWords: query.toLowerCase().split(/\s+/).filter(function(w) { return w !== "" })
  // Instant match on what the snapshot holds, until the ranked hits arrive: every word, any order.
  function matchesWords(r) {
    var text = [r.title, r.library_title, r.suggested_title, r.project, r.tool, r.host, r.next_step, r.id,
      modelOf(r), r.topic, (r.tags || []).join(" "), r.git_branch, r.summary].join(" ").toLowerCase()
    return queryWords.every(function(w) { return text.indexOf(w) >= 0 })
  }
  // Rows that pass tab, host and search, before origin and status, so both can count what they hide.
  readonly property var matchingTab: snapshot.rows.concat(archivedRows).filter(function(r) {
    if (hostFilter !== "" && r.host !== hostFilter) return false
    if (tab === "stats" || tab === "research") return false
    if (tab === "now" && !r.live
        && !((r.tool === "workplace" || r.tool === "issue-worker") && r.updated_at > now - 86400)
        && r.outcome !== "running" && r.outcome !== "waiting" && !recentOutcome(r)) return false
    // Recent work is suggested automatically. A suggestion does not claim unfinished work.
    if (tab === "next" && r.task !== "open" && r.task !== "later"
        && !(r.task !== "done" && r.updated_at > now - 3 * 86400 && !r.live)) return false
    if (query === "") return true
    var main = mainOf(r)
    return !!hitByKey[main.key] || matchesWords(main)
  })
  // "Jetzt" shows what runs right now, whoever started it. A pinned session is always yours.
  readonly property bool originApplies: tab === "next" || tab === "history"
  function passesOrigin(r) {
    if (!originApplies || originFilter === "all") return true
    var main = mainOf(r)
    return (!!main.automated && !main.task) === (originFilter === "auto")
  }
  readonly property int originHidden: matchingTab.filter(function(r) { return mainOf(r) === r && !passesOrigin(r) }).length
  function repoOf(r) { var main = mainOf(r); return main.repo || main.project || "" }
  function repoName(path) { return path.replace(/\/+$/, "").split("/").pop() || strings.t("project.none") }
  readonly property var projectPills: {
    if (!projectsOpen) return []
    var counts = {}
    matchingTab.forEach(function(r) {
      if (mainOf(r) === r && passesOrigin(r) && repoOf(r) !== "") { var p = repoOf(r); counts[p] = (counts[p] || 0) + 1 }
    })
    return Object.keys(counts).sort(function(a, b) { return counts[b] - counts[a] || (a < b ? -1 : 1) }).slice(0, 14)
      .map(function(p) { return { path: p, name: repoName(p), count: counts[p] } })
  }
  function pickProject(path) {
    projectFilter = projectFilter === path ? "" : path
    projectsOpen = false
  }
  function cycleOrigin() {
    var keys = ["mine", "auto", "all"]
    originFilter = keys[(keys.indexOf(originFilter) + 1) % keys.length]
  }
  // Subagents included. The status filter comes after this, so the status pills can count against it.
  readonly property var matchingAll: matchingTab.filter(function(r) {
    return passesOrigin(r) && (projectFilter === "" || repoOf(r) === projectFilter)
  }).sort(function(a, b) {
    // Live first on "Jetzt", pinned first on "Weitermachen"; then the chosen order, newest last resort.
    var lead = tab === "now" ? Number(!!b.live) - Number(!!a.live)
      : tab === "next" ? Number(b.task === "open") - Number(a.task === "open") : 0
    if (lead) return lead
    if (activeSort === "relevance") {
      var ha = hitByKey[a.key], hb = hitByKey[b.key]
      var byRank = (ha ? ha.rank : 1e9) - (hb ? hb.rank : 1e9)
      if (byRank) return byRank
    } else if (activeSort === "status") {
      var byState = outcomeRank(a) - outcomeRank(b)
      if (byState) return byState
    } else if (activeSort === "tokens") {
      var byTokens = rowWeight(b) - rowWeight(a)
      if (byTokens) return byTokens
    }
    return b.updated_at - a.updated_at
  })
  readonly property var matching: statusFilter === "" ? matchingAll : matchingAll.filter(function(r) { return r.outcome === statusFilter })
  readonly property var passingKeys: {
    var keys = {}
    matching.forEach(function(r) { keys[r.key] = true })
    return keys
  }
  // A subagent is folded away only while its session is listed; otherwise it stays visible.
  function isChild(r) { return !!r.parent_key && !!passingKeys[r.parent_key] }
  readonly property var childrenOf: {
    var groups = {}
    matching.forEach(function(r) {
      if (isChild(r)) (groups[r.parent_key] = groups[r.parent_key] || []).push(r)
    })
    return groups
  }
  // Main sessions only; the tool pills count over this set.
  readonly property var baseFiltered: matching.filter(function(r) { return !isChild(r) })
  // Rows in list order plus, for an unfolded family of more than three, a footer entry with the fold
  // and show-all buttons. `rows` are real sessions (selectable), `keys` also hold the footers.
  readonly property var listLayout: {
    var rows = [], keys = [], day = ""
    var dated = tab === "history" && activeSort === "time"
    baseFiltered.forEach(function(r) {
      if (toolFilter !== "" && r.tool !== toolFilter) return
      if (dated) {
        var label = dayLabel(r.updated_at)
        if (label !== day) { day = label; keys.push(dayMarker + label) }
      }
      rows.push(r)
      keys.push(r.key)
      if (!expanded[r.key]) return
      var kids = childrenOf[r.key] || []
      var shown = kids.length > familyPreview && !expandedAll[r.key] ? kids.slice(0, familyPreview) : kids
      shown.forEach(function(c) { rows.push(c); keys.push(c.key) })
      if (kids.length > 3) keys.push(moreMarker + r.key)
    })
    return { rows: rows, keys: keys }
  }
  readonly property var filtered: listLayout.rows
  onListLayoutChanged: syncKeys()
  // Replace the ListView model only when the keys differ. A refresh keeps the scroll position; a new
  // filter, tab or sort starts at the top.
  function syncKeys() {
    var next = listLayout.keys, cur = listKeys
    var same = cur.length === next.length
    for (var i = 0; same && i < next.length; i++) if (cur[i] !== next[i]) same = false
    if (same) return
    armedDelete = ""
    var sig = [tab, query, hostFilter, toolFilter, statusFilter, originFilter, projectFilter, activeSort].join("\u0001")
    var keep = sig === listSig ? sessionList.contentY : -1
    listSig = sig
    listKeys = next
    modelResets++
    Qt.callLater(function() {
      if (keep < 0) sessionList.positionViewAtBeginning()
      else sessionList.contentY = keep
    })
  }
  // Counts per last known state for the status pills, over the rows the other filters leave.
  readonly property var statusInfo: {
    var inList = {}, counts = {}, all = 0
    matchingAll.forEach(function(r) { inList[r.key] = true })
    matchingAll.forEach(function(r) {
      if ((r.parent_key && inList[r.parent_key]) || (toolFilter !== "" && r.tool !== toolFilter)) return
      all++
      if (outcomeLook[r.outcome]) counts[r.outcome] = (counts[r.outcome] || 0) + 1
    })
    return {
      all: all,
      pills: statusOrder.filter(function(k) { return counts[k] || statusFilter === k }).map(function(k) {
        return { status: k, count: counts[k] || 0, label: outcomeLook[k].label, color: outcomeLook[k].color }
      })
    }
  }
  readonly property var toolPills: {
    var counts = {}
    baseFiltered.forEach(function(r) { counts[r.tool] = (counts[r.tool] || 0) + 1 })
    return Object.keys(counts).sort(function(a, b) { return counts[b] - counts[a] || (a < b ? -1 : 1) }).map(function(t) {
      var b = brand(t)
      return { tool: t, count: counts[t], name: b.name, color: b.color, icon: b.icon }
    })
  }
  readonly property var hostPills: {
    var counts = {}
    snapshot.rows.forEach(function(r) { counts[r.host] = (counts[r.host] || 0) + 1 })
    return Object.keys(counts).sort(function(a, b) { return counts[b] - counts[a] || (a < b ? -1 : 1) })
  }
  readonly property int selectedIndex: {
    for (var i = 0; i < filtered.length; i++) if (filtered[i].key === selectedKey) return i
    return -1
  }
  readonly property bool sourceProblem: head.hosts.some(function(h) {
    return (h.sources || []).some(function(src) { return !src.ok })
  })
  readonly property string health: head.hosts.length === 0 ? strings.t("health.noData") : head.hosts.map(function(h) {
    var age = Math.max(0, Math.floor(now - h.updated_at))
    var failed = (h.sources || []).filter(function(s) { return !s.ok }).map(function(s) { return s.name })
    var limited = (h.sources || []).filter(function(s) { return s.omitted > 0 || s.unavailable > 0 })
    return h.host + ": " + (h.stale || age > 120 ? strings.t("health.stale") + " · " : "") + age + " s"
      + (failed.length ? " · " + strings.t("health.missing") + ": " + failed.join(", ") : "")
      + (limited.length ? " · " + strings.t("health.partial") + ": " + limited.map(function(s) { return s.name + " (" + strings.t("health.omitted").arg(s.omitted || 0) + ", " + strings.t("health.unavailable").arg(s.unavailable || 0) + ")" }).join(", ") : "")
  }).join("  |  ")

  function age(ts) {
    if (!ts) return strings.t("age.unknown")
    var m = Math.max(0, Math.floor((now - ts) / 60))
    var days = Math.floor(m / 1440)
    return m < 60 ? strings.t("age.minutes").arg(m) : m < 1440 ? strings.t("age.hours").arg(Math.floor(m / 60))
      : strings.tn("age.days", days).arg(days)
  }
  function dayLabel(ts) {
    if (!ts) return strings.t("day.none")
    var d = new Date(ts * 1000), start = new Date(now * 1000)
    start.setHours(0, 0, 0, 0)
    d.setHours(0, 0, 0, 0)
    // Rounded: a day is 23 or 25 hours long when the clock changes.
    var days = Math.round((start - d) / 86400000)
    if (days <= 0) return strings.t("day.today")
    if (days === 1) return strings.t("day.yesterday")
    if (days < 7) return strings.t("day.week")
    return d.toLocaleDateString(Qt.locale(ownLanguage === "" ? I18n.formatLocale : ownLanguage), "MMMM yyyy")
  }
  function shortDir(path) {
    return path ? String(path).replace(/^\/home\/[^/]+/, "~") : strings.t("project.unknown")
  }
  function state(r) {
    if (r.stale) return strings.t("state.stale")
    if (r.live && r.identity_known === false) return strings.t("state.unmatched")
    if (r.state === "busy" || r.state === "running") return strings.t("state.running")
    if (r.state === "idle") return strings.t("state.idle")
    if (r.state === "waiting") return strings.t("state.waiting")
    if (r.state === "done" || r.state === "completed") return strings.t("state.done")
    if (r.state === "failed" || r.state === "timeout") return strings.t("state.failed")
    return r.live ? strings.t("state.liveUnknown") : strings.t("state.noSignal")
  }
  function tokens(value) {
    if (value === null || value === undefined) return strings.t("unknown")
    var text = String(Math.round(value))
    var sign = text.charAt(0) === "-" ? "-" : ""
    if (sign) text = text.slice(1)
    var groups = []
    while (text.length > 3) {
      groups.unshift(text.slice(-3))
      text = text.slice(0, -3)
    }
    groups.unshift(text)
    return sign + groups.join(decimal === "," ? "." : ",")
  }
  // Compact token count for the row: 950, 340 Tsd, 1,2 Mio.
  function tokensShort(value) {
    if (value === null || value === undefined) return ""
    var n = Math.round(value)
    var one = function(x) { return String(Math.round(x * 10) / 10).replace(".", decimal) }
    if (n >= 1000000) return strings.t("num.millions").arg(one(n / 1000000))
    if (n >= 1000) return strings.t("num.thousands").arg(one(n / 1000))
    return String(n)
  }
  // Tokens of the session itself; a session with subagents adds their share.
  function rowTokens(r) {
    var own = r.usage ? tokensShort(r.usage.total) : ""
    var kids = r.subagent_tokens ? "+" + tokensShort(r.subagent_tokens) : ""
    return own === "" && kids === "" ? "" : (own || "?") + (kids ? " " + kids : "") + " Tok"
  }
  // Agents answer in Markdown; on one line its markers are noise.
  function unmarked(text) {
    return String(text || "").replace(/[*`|]+/g, " ").replace(/(^|\s)(#{1,6}|-{3,}|:?-+:?)(?=\s|$)/g, " ").replace(/\s+/g, " ").trim()
  }
  // The line under a title. Searching: why it matched. Otherwise what the session was about, if the
  // librarian knows it better than the title, or how it ended.
  function aboutLine(r, current) {
    var hit = hitByKey[r.key]
    if (hit && (hit.prompt || hit.excerpt)) return hit.prompt ? strings.t("about.request") + unmarked(hit.prompt) : strings.t("about.talk") + unmarked(hit.excerpt)
    if (!current && r.library_title && r.library_title !== r.title) return r.library_title
    return unmarked(r.summary)
  }
  function usageLabel(r) {
    if (!r.usage) return strings.t("usage.unknown")
    var usage = r.usage
    var total = usage.total === null || usage.total === undefined ? strings.t("usage.partial") : strings.t("usage.tokens").arg(tokens(usage.total))
    var model = usage.model || r.model || strings.t("usage.noModel")
    return model + " · " + total + (r.subagent_tokens ? " + " + strings.t("usage.subagents").arg(tokens(r.subagent_tokens)) : "")
      + (usage.complete ? "" : " · " + strings.t("usage.backfill"))
  }
  // Work this session handed to other models through the delegate broker (opt-in collector log).
  function delegationLine(r) {
    var d = r.delegations
    if (!d || !d.runs) return ""
    // One entry per backend; the same model on two lanes counts together.
    var runs = {}, order = []
    ;(d.backends || []).forEach(function(b) {
      if (!runs[b.backend]) { runs[b.backend] = 0; order.push(b.backend) }
      runs[b.backend] += b.runs
    })
    order.sort(function(a, b) { return runs[b] - runs[a] })
    var by = order.slice(0, 4).map(function(b) { return b + " ×" + runs[b] }).join(" · ")
    return "⇄ " + strings.t("delegation.runs").arg(d.runs) + " · " + by + (d.failed ? " · " + strings.t("delegation.failed").arg(d.failed) : "")
      + " · " + strings.t("delegation.minutes").arg(Math.max(1, Math.round(d.seconds / 60)))
  }
  // Effort, branch and how full the context window is.
  function contextLine(r) {
    var u = r.usage || {}, out = []
    if (u.effort || r.reasoning_effort) out.push("Effort " + (u.effort || r.reasoning_effort))
    if (r.git_branch) out.push("Branch " + r.git_branch)
    if (u.context_input && u.context_window) out.push(strings.t("context.fill").arg(Math.round(100 * u.context_input / u.context_window)))
    return out.join(" · ")
  }
  function usageDetails(usage) {
    if (!usage) return strings.t("usage.detailsUnknown")
    return "in " + tokens(usage.input) + " · out " + tokens(usage.output)
      + " · cache-read " + tokens(usage.cache_read) + " · cache-write " + tokens(usage.cache_write)
      + " · " + strings.t("usage.reasoning") + " " + tokens(usage.reasoning)
  }
  // One line per fact, so a stat card never needs more width than its own.
  function statTokens(bucket) {
    return !bucket || bucket.total === undefined ? strings.t("unknown") : tokens(bucket.total) + " Tokens"
  }
  function statCounts(bucket) {
    return strings.t("stats.counts").arg(bucket && bucket.sessions || 0).arg(bucket && bucket.requests || 0)
  }
  function titleSourceLabel(r) {
    if (!r) return strings.t("unknown")
    if (r.title_source === "annotation") return strings.t("source.annotation")
    if (r.title_source === "suggestion") return strings.t("source.suggestion")
    if (r.title_source === "custom") return strings.t("source.custom")
    if (r.title_source === "automatic") return strings.t("source.automatic")
    return strings.t("source.native")
  }
  // The engine names the bucket for usage without a model, tool or project "Unknown".
  function bucketName(name) { return name === "Unknown" ? strings.t("stats.unknownName") : name }
  function researchAge(ts) {
    if (!ts) return strings.t("research.never")
    return root.age(ts)
  }

  // Ask for news; with the last stamp the CLI answers {unchanged} without rebuilding anything.
  // Brief unless `full`: parsing every session blocks the whole shell for a moment.
  function read(full) {
    var whole = full || fullStamp === "" || snapshot.rows.length === 0
    if (reader.running) { if (whole) reader.again = true; return }
    var last = whole ? fullStamp : stamp
    reader.command = ["timeout", "60", "nice", "-n", "19", root.cli, "list", whole ? "--lean" : "--brief"]
      .concat(last ? ["--unless-stamp", last] : [])
    reader.running = true
  }
  function reload() {
    fullStamp = ""
    read(true)
  }
  // Put the recent rows over the known ones, so an open panel is current without reading everything.
  function mergeRecent() {
    if (recentRows.length === 0) return
    var fresh = {}
    recentRows.forEach(function(r) { fresh[r.key] = true })
    var older = snapshot.rows.filter(function(r) { return !fresh[r.key] })
    // A session that ran and is not reported any more: only a complete read knows what became of it.
    if (older.some(function(r) { return r.live || r.outcome === "running" || r.outcome === "waiting" })) read(true)
    snapshot = Object.assign({}, snapshot, { rows: recentRows.concat(older) })
    recentRows = []
  }
  function act(args) {
    if (action.running) return
    message = ""
    actionVerb = args[0]
    if (["open", "view", "chronik"].indexOf(actionVerb) >= 0) root.close()
    actionKey = args[1] || ""
    action.command = ["timeout", "120", cli].concat(args)
    action.running = true
  }
  function select(r) {
    if (r.key !== selectedKey) editing = false
    armedDelete = ""
    selectedKey = r.key
    titleEdit.text = r.display_name || ""
    nextEdit.text = r.next_step || ""
  }
  function moveSelection(dy) {
    if (filtered.length === 0) return
    var i = selectedIndex < 0 ? (dy > 0 ? 0 : filtered.length - 1)
      : Math.max(0, Math.min(filtered.length - 1, selectedIndex + dy))
    select(filtered[i])
    showKey(filtered[i].key)
  }
  function jump(last) {
    if (filtered.length === 0) return
    select(filtered[last ? filtered.length - 1 : 0])
    if (last) sessionList.positionViewAtEnd()
    else sessionList.positionViewAtBeginning()
  }
  function cycleStatus(step) {
    var keys = [""].concat(statusInfo.pills.map(function(p) { return p.status }))
    var i = keys.indexOf(statusFilter)
    statusFilter = keys[(Math.max(i, 0) + step + keys.length) % keys.length]
  }
  function cycleSort() {
    var next = sortModes[(sortModes.indexOf(activeSort) + 1) % sortModes.length]
    if (query !== "") searchSort = next
    else sortMode = next
  }
  function cycleTool(step) {
    var keys = [""].concat(toolPills.map(function(p) { return p.tool }))
    var i = keys.indexOf(toolFilter)
    if (i < 0) i = 0
    toolFilter = keys[(i + step + keys.length) % keys.length]
  }
  function setTab(t) {
    if (t === "stats") read(true)
    tab = t
    previewKey = ""
    sessionList.positionViewAtBeginning()
  }
  function copyId(r) {
    if (!r) return
    Quickshell.execDetached(["wl-copy", "--", r.id])
    copiedKey = r.key
    copiedReset.restart()
  }
  function requestDelete() {
    var r = target
    if (!r || !selectedLocal || r.live) return
    if (armedDelete === r.key) {
      armedDelete = ""
      act(["delete", r.key, "--yes"])
    } else {
      armedDelete = r.key
      disarm.restart()
      message = "msg.armDelete"
    }
  }
  function runChip(key, r) {
    if (!r) return
    if (key === "open") act(["open", r.key])
    else if (key === "preview") { select(r); openPreview(r) }
    else if (key === "project") pickProject(repoOf(r))
    else if (key === "view") act(["view", r.key])
    else if (key === "folder") act(["folder", r.key])
    else if (key === "copy") copyId(r)
    else if (key === "delete") requestDelete()
    else if (key === "open-task") act(["annotate", r.key, "--task", "open"])
    else if (key === "later") act(["annotate", r.key, "--task", "later"])
    else if (key === "done") act(["annotate", r.key, "--task", "done"])
    else if (key === "edit") editing = !editing
    else if (key === "fold") toggleFamily(r)
  }
  function chipsFor(r) {
    var local = r.host === snapshot.local_host
    var chips = []
    if (r.live || canResume(r)) chips.push({ key: "open", label: "↵ " + (!local ? strings.t("chip.remote") : r.live ? strings.t("chip.window")
      : r.start_dir ? strings.t("chip.resumeIn").arg(shortDir(r.start_dir)) : strings.t("chip.resume")), danger: false })
    if (isChild(r)) chips.push({ key: "fold", label: "x " + strings.t("chip.collapse"), danger: false })
    else if (childrenOf[r.key]) chips.push({ key: "fold", label: expanded[r.key] ? "x " + strings.t("chip.collapse") : "x Subagents", danger: false })
    chips.push({ key: "preview", label: "p " + strings.t("chip.preview"), danger: false })
    chips.push({ key: "view", label: "P Terminal", danger: false })
    chips.push({ key: "project", label: projectFilter === repoOf(r) ? "c " + strings.t("chip.allProjects") : "c " + strings.t("chip.onlyProject").arg(repoName(repoOf(r))), danger: false })
    if (r.archived) return chips.concat([{ key: "copy", label: copiedKey === r.key ? "✓ " + strings.t("chip.copied") : "y " + strings.t("chip.copy"), danger: false }])
    if (local) chips.push({ key: "folder", label: "o " + strings.t("chip.folder"), danger: false })
    chips.push({ key: "copy", label: copiedKey === r.key ? "✓ " + strings.t("chip.copied") : "y " + strings.t("chip.copy"), danger: false })
    if (local && !r.live) chips.push({ key: "delete", label: armedDelete === r.key ? "d " + strings.t("chip.sure") : "d " + strings.t("chip.delete"), danger: true })
    chips.push({ key: "open-task", label: r.task === "open" ? "★ " + strings.t("chip.pinned") : "m " + strings.t("chip.pin"), danger: false })
    chips.push({ key: "later", label: "s " + strings.t("chip.later"), danger: false })
    chips.push({ key: "done", label: "e " + strings.t("chip.done"), danger: false })
    chips.push({ key: "edit", label: "n " + strings.t("chip.rename"), danger: false })
    return chips
  }
  function openPreview(r) {
    if (!r) return
    if (preview.key === r.key) preview = { key: "", request: "", messages: [] }  // opened again: it may have gone on
    previewKey = r.key
    previewView.contentY = 0
    loadPreview()
  }
  function loadPreview() {
    if (previewer.running || previewKey === "" || preview.key === previewKey) return
    previewer.asked = previewKey
    previewer.command = ["timeout", "30", cli, "preview", "--", previewKey]
    previewer.running = true
  }
  function stepPreview(step) {
    moveSelection(step)
    openPreview(selected)
  }
  function scrollPreview(px) {
    previewView.contentY = Math.max(0, Math.min(Math.max(0, previewView.contentHeight - previewView.height), previewView.contentY + px))
  }
  function startSearch() {
    previewKey = ""
    searchField.forceActiveFocus()
    searchField.selectAll()
  }
  function stopSearch(clear) {
    if (clear) searchField.text = ""
    applyQuery()
    keyCatcher.forceActiveFocus()
  }
  // A search covers every session, so it runs on "Verlauf" and returns to the old tab afterwards.
  function applyQuery() {
    queryDelay.stop()
    var next = searchField.text.trim()
    if (next === query) return
    if (query === "") {
      tabBeforeSearch = tab
      searchSort = "relevance"
      // A filter left over from browsing would hide hits without a hint; set one afterwards to narrow down.
      statusFilter = ""; toolFilter = ""; hostFilter = ""; projectFilter = ""
    }
    query = next
    if (next !== "") { if (tab !== "history") setTab("history"); runSearch() }
    else if (tabBeforeSearch !== "") { setTab(tabBeforeSearch); tabBeforeSearch = "" }
  }
  function runSearch() {
    if (searcher.running || query === "") return
    searcher.asked = query
    searcher.command = ["timeout", "30", cli, "search", "--", query]
    searcher.running = true
  }
  // From the field into the results: the first hit, or the one below a hit that is already selected.
  function enterResults() {
    stopSearch(false)
    if (filtered.length > 0) jump(false)
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight
  Component.onCompleted: read()
  onOpenedChanged: if (!opened) { previewKey = ""; armedDelete = "" } else { mergeRecent(); read(true); now = Date.now() / 1000; unseen = 0 }

  // Without the user service nobody collects: do it from here while the data is missing or old.
  readonly property bool collectorIdle: {
    var local = head.hosts.find(function(h) { return h.host === snapshot.local_host })
    return stamp !== "" && (!local || now - local.updated_at > 110)  // stale from 150 on
  }
  Process {
    id: collector
    command: ["timeout", "120", "nice", "-n", "19", root.cli, "collect", "--if-older", "60"]
    onExited: root.read()
  }
  Timer {
    interval: 15000; repeat: true; triggeredOnStart: true
    running: root.collectorIdle
    onTriggered: if (!collector.running) collector.running = true
  }
  // The second press must follow the first one; hours later it would be an accident.
  Timer { id: disarm; interval: 5000; onTriggered: root.armedDelete = "" }
  Timer { id: copiedReset; interval: 1500; onTriggered: root.copiedKey = "" }
  Process {
    id: reader
    property bool again: false
    onExited: if (again) { again = false; Qt.callLater(root.read, true) }
    stdout: StdioCollector {
      onStreamFinished: {
        try {
          var parsed = JSON.parse(text)
          if (parsed.unchanged) return
          root.stamp = parsed.stamp || ""
          root.head = parsed
          if (parsed.brief) {
            root.recentRows = parsed.rows
            if (root.opened) root.mergeRecent()
          } else {
            root.fullStamp = root.stamp
            root.recentRows = []
            root.snapshot = parsed
          }
        }
        catch (e) { root.message = "msg.loadFailed"; return }
        try { root.notifyTransitions(parsed.rows) }
        catch (e) { console.log("AI sessions notify:", e) }
      }
    }
  }
  Timer { id: queryDelay; interval: 180; onTriggered: root.applyQuery() }
  Process {
    id: searcher
    property string asked: ""
    stdout: StdioCollector {
      onStreamFinished: {
        try {
          var found = JSON.parse(text)
          if (!found.ok) throw new Error(found.message)
          if (searcher.asked === root.query) root.hits = found
        }
        catch (e) { root.message = "msg.searchFailed" }
      }
    }
    // Typing went on while this ran: search again for what is in the field now.
    onExited: if (asked !== root.query) Qt.callLater(root.runSearch)
  }
  Process {
    id: previewer
    property string asked: ""
    stdout: StdioCollector {
      onStreamFinished: {
        var key = previewer.asked
        try {
          var found = JSON.parse(text)
          root.preview = found.ok ? found : { key: key, request: "", messages: [], error: found.message }
        }
        catch (e) { root.preview = { key: key, request: "", messages: [], error: "msg.previewFailed" } }
      }
    }
    onExited: if (asked !== root.previewKey) Qt.callLater(root.loadPreview)
  }
  Process {
    id: action
    stdout: StdioCollector {
      onStreamFinished: {
        try {
          var result = JSON.parse(text)
          var verb = root.actionVerb
          // "open" has two outcomes; the engine focuses a live session and resumes any other.
          if (verb === "open" && (root.rowByKey[root.actionKey] || {}).live) verb = "focus"
          root.message = result.ok ? "done." + verb : result.message || ""
          if (!result.ok) root.open()
        }
        catch (e) { root.message = "msg.actionFailed" }
        root.reload()
      }
    }
  }
  Timer { interval: root.opened ? 5000 : 60000; running: true; repeat: true; onTriggered: { root.read(); root.now = Date.now() / 1000 } }
  IpcHandler {
    target: "dnames.sessions"
    function toggle(): void { root.toggle() }
    function open(): void { root.open() }
    function close(): void { root.close() }
    function tab(name: string): void { root.setTab(name); root.open() }
    function select(host: string, tool: string, nativeId: string): string {
      var key = JSON.stringify([host, tool, nativeId])
      var row = root.snapshot.rows.find(function(r) { return r.key === key })
      if (!row) return "unknown session"
      root.select(row); root.open(); return "ok"
    }
    function fold(host: string, tool: string, nativeId: string): string {
      var row = root.rowByKey[JSON.stringify([host, tool, nativeId])]
      if (!row) return "unknown session"
      root.select(row); root.toggleFamily(row); root.open(); return "ok"
    }
    function filter(state: string): void { root.statusFilter = state === "all" ? "" : state }
    function sort(mode: string): string {
      if (root.sortModes.indexOf(mode) < 0) return "usage: " + root.sortModes.join("|")
      if (root.query !== "") root.searchSort = mode
      else root.sortMode = mode
      return mode
    }
    function scrollTo(px: int): void { sessionList.contentY = px }
    function setNotify(state: string): string {
      if (state !== "on" && state !== "off") return "usage: notify on|off"
      Quickshell.execDetached([root.cli, "setting", "notify", "--value", state])
      return state
    }
    function search(text: string): void { searchField.text = text; root.applyQuery(); root.open() }
    function preview(): string { root.openPreview(root.selected); return root.previewKey }
    function project(path: string): void { root.projectFilter = path }
    function language(name: string): string {
      if (["auto", "de", "en"].indexOf(name) < 0) return "usage: language auto|de|en"
      root.act(["setting", "language", "--value", name])
      return name
    }
    function origin(name: string): string {
      if (!root.originLabels[name]) return "usage: origin mine|auto|all"
      root.originFilter = name; return name
    }
    function status(): string {
      return JSON.stringify({ opened: root.opened, tab: root.tab, rows: root.snapshot.rows.length,
        filtered: root.filtered.length, live: root.head.live_count, open: root.head.open_count,
        health: root.health, width: panel.contentWidth, height: panel.contentHeight,
        screen: panel.screen ? panel.screen.name : "", selected: root.selectedKey,
        listHeight: sessionList.height, editorHeight: trailing.height, editorBottom: trailing.y + trailing.height,
        contentY: sessionList.contentY, contentHeight: sessionList.contentHeight, stamp: root.stamp,
        modelResets: root.modelResets, statusFilter: root.statusFilter, sortMode: root.activeSort,
        query: root.query, hits: root.hits.query === root.query ? root.hits.hits.length : -1,
        preview: root.previewKey, previewParts: root.preview.messages.length, previewY: previewView.contentY,
        project: root.projectFilter, origin: root.originFilter, originHidden: root.originHidden, top: root.filtered.slice(0, 3).map(function(r) { return r.title }),
        expanded: Object.keys(root.expanded).length, selectedPos: root.listKeys.indexOf(root.selectedKey),
        topIndex: sessionList.indexAt(10, sessionList.contentY + 10), listCount: sessionList.count })
    }
  }
  WidgetButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󰋚 " + root.head.live_count + (root.unseen > 0 ? "  ● " + root.unseen : "") + (root.sourceProblem ? " !" : "")  // nf-md-history
    tooltipText: strings.t("app.title") + " · " + strings.t("tooltip.counts").arg(root.head.live_count).arg(root.head.open_count)
      + (root.unseen > 0 ? " · " + strings.t("tooltip.unseen").arg(root.unseen) : "") + "\n" + root.health
    onPressed: root.toggle()
  }

  // One pill, used for tabs, tool filters and host filters.
  component Pill: Rectangle {
    id: pill
    property string label: ""
    property string logo: ""
    property color brand: Commons.Color.accent
    property bool active: false
    property bool outlined: false
    signal clicked()
    width: pillRow.implicitWidth + Style.space(20)
    height: pillText.implicitHeight + Style.space(10)
    radius: height / 2
    color: active ? brand : (pillArea.containsMouse ? Style.hoverFillFor(Commons.Color.foreground, Commons.Color.accent) : "transparent")
    border.width: active ? 0 : 1
    border.color: Qt.darker(Commons.Color.foreground, 1.9)
    Row {
      id: pillRow
      anchors.centerIn: parent
      spacing: Style.space(5)
      Image {
        anchors.verticalCenter: parent.verticalCenter
        visible: pill.logo !== "" && !pill.active
        source: pill.logo !== "" ? Qt.resolvedUrl(pill.logo) : ""
        width: Style.space(11)
        height: Style.space(11)
        sourceSize: Qt.size(Style.space(22), Style.space(22))
        smooth: true
      }
      Text {
        id: pillText
        anchors.verticalCenter: parent.verticalCenter
        text: pill.label
        textFormat: Text.PlainText
        color: pill.active ? Commons.Color.background : Commons.Color.foreground
        font.family: Style.font.family
        font.pixelSize: Style.font.caption
        font.bold: pill.active
      }
    }
    MouseArea {
      id: pillArea
      anchors.fill: parent
      hoverEnabled: true
      cursorShape: Qt.PointingHandCursor
      onClicked: pill.clicked()
    }
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(680))
    contentHeight: panel.fittedContentHeight(Style.space(740), Style.space(820))

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      blocked: searchField.activeFocus || titleEdit.activeFocus || nextEdit.activeFocus
      onCloseRequested: {
        if (root.previewing) root.previewKey = ""
        else if (root.query !== "") root.stopSearch(true)
        else root.close()
      }
      onTabRequested: function(direction) { root.setTab(root.views[(root.views.indexOf(root.tab) + direction + root.views.length) % root.views.length]) }
      onMoveRequested: function(dx, dy) {
        if (root.previewing) {
          if (dy !== 0) root.scrollPreview(dy * root.wheelNotch)
          else root.stepPreview(dx)
          return
        }
        if (dy !== 0 && root.listTab) root.moveSelection(dy)
        if (dx !== 0 && root.listTab) root.cycleTool(dx)
      }
      // The shell's key catcher turns x and Delete into this signal before textKey sees them.
      onDeleteRequested: if (root.listTab && !root.previewing) root.toggleFamily(root.target)
      onReturnRequested: {
        var r = root.target
        if (root.listTab && r && (r.live || root.canResume(r))) root.runChip("open", r)
      }
      onTextKey: function(text) {
        if (text === "/") root.startSearch()
        else if (root.previewing) {
          if (text === "p") root.previewKey = ""
          else if (text === "g") previewView.contentY = 0
          else if (text === "G") root.scrollPreview(1e9)
          else if (text === "P" && root.previewed) root.runChip("view", root.previewed)
          else if (text === "y" && root.previewed) root.runChip("copy", root.previewed)
        }
        else if (root.listTab && text === "w") root.projectsOpen = !root.projectsOpen
        else if (root.listTab && text === "c" && root.target) root.pickProject(root.repoOf(root.target))
        else if (text === "r") root.reload()
        else if (root.listTab && text === "z") root.foldAll()
        else if (root.listTab && text === "g") root.jump(false)
        else if (root.listTab && text === "G") root.jump(true)
        else if (root.listTab && text === "f") root.cycleStatus(1)
        else if (root.listTab && text === "t") root.cycleSort()
        else if (root.originApplies && text === "a") root.cycleOrigin()
        else if (text >= "1" && text <= String(root.views.length)) root.setTab(root.views[Number(text) - 1])
        else if (root.listTab && root.target && (!root.target.archived || text === "p" || text === "P" || text === "y")) {
          if (text === "p") root.openPreview(root.target)
          else if (text === "P") root.runChip("view", root.target)
          else if (text === "o" && root.selectedLocal) root.runChip("folder", root.target)
          else if (text === "y") root.runChip("copy", root.target)
          else if (text === "d") root.runChip("delete", root.target)
          else if (text === "m") root.runChip("open-task", root.target)
          else if (text === "s") root.runChip("later", root.target)
          else if (text === "e") root.runChip("done", root.target)
          else if (text === "n") { root.runChip("edit", root.target); if (root.editing) titleEdit.forceActiveFocus() }
        }
      }

      Column {
        id: content
        anchors.fill: parent
        spacing: Style.space(6)

        // ---- Hero: title and counts.
        Item {
          width: parent.width
          height: Style.space(52)
          Column {
            anchors.left: parent.left
            anchors.leftMargin: Style.space(16)
            anchors.right: searchField.left
            anchors.rightMargin: Style.space(12)
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(2)
            Text {
              width: parent.width
              text: strings.t("app.title")
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.title
              font.bold: true
            }
            Text {
              width: parent.width
              text: root.head.hosts.length === 0 ? strings.t("health.noData")
                : root.query !== "" ? strings.tn("header.hits", root.baseFiltered.length).arg(root.baseFiltered.length) + (searcher.running ? " · " + strings.t("header.searching") : !root.hits.archive_ok ? " · " + strings.t("header.noText") : "")
                : strings.t("header.counts").arg(root.snapshot.rows.length).arg(root.head.live_count).arg(root.head.open_count)
              elide: Text.ElideRight
              color: root.dimmed
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
          }
          TextField {
            id: searchField
            anchors.right: parent.right
            anchors.rightMargin: Style.space(16)
            anchors.verticalCenter: parent.verticalCenter
            width: Style.space(390)
            placeholderText: strings.t("search.placeholder")
            onTextChanged: queryDelay.restart()
            Keys.onEscapePressed: root.stopSearch(true)
            Keys.onReturnPressed: root.enterResults()
            Keys.onEnterPressed: root.enterResults()
            Keys.onDownPressed: root.enterResults()
          }
        }

        // ---- Views.
        Flow {
          x: Style.space(16)
          width: parent.width - Style.space(32)
          spacing: Style.space(6)
          Pill { label: strings.t("tab.now"); active: root.tab === "now"; onClicked: root.setTab("now") }
          Pill { label: strings.t("tab.next"); active: root.tab === "next"; onClicked: root.setTab("next") }
          Pill { label: strings.t("tab.history"); active: root.tab === "history"; onClicked: root.setTab("history") }
          Pill { label: strings.t("tab.stats"); active: root.tab === "stats"; onClicked: root.setTab("stats") }
          Pill { visible: root.researchShown; label: strings.t("tab.research"); active: root.tab === "research"; onClicked: root.setTab("research") }
          Pill { visible: !!root.snapshot.notes_url; label: strings.t("tab.notes") + " ↗"; onClicked: root.act(["chronik"]) }
        }

        // ---- Tool and host filters.
        Flow {
          x: Style.space(16)
          width: parent.width - Style.space(32)
          spacing: Style.space(6)
          visible: root.tab !== "research" && !root.previewing
          Pill {
            label: strings.t("filter.all") + "  " + root.baseFiltered.length
            active: root.toolFilter === ""
            onClicked: root.toolFilter = ""
          }
          Repeater {
            model: root.toolPills
            Pill {
              required property var modelData
              label: modelData.name + "  " + modelData.count
              logo: modelData.icon
              brand: modelData.color
              active: root.toolFilter === modelData.tool
              onClicked: root.toolFilter = modelData.tool
            }
          }
          Repeater {
            model: root.hostPills.length > 1 ? root.hostPills : []
            Pill {
              required property var modelData
              label: "⌂ " + modelData
              active: root.hostFilter === modelData
              onClicked: root.hostFilter = root.hostFilter === modelData ? "" : modelData
            }
          }
        }

        // ---- Origin, sort order and state filter (a second click on a state clears it).
        Flow {
          x: Style.space(16)
          width: parent.width - Style.space(32)
          spacing: Style.space(6)
          visible: root.listTab && !root.previewing
          Pill {
            visible: root.originApplies
            label: "◉ " + root.originLabels[root.originFilter] + (root.originHidden > 0 ? " · " + strings.t("filter.hidden").arg(root.tokens(root.originHidden)) : "")
            onClicked: root.cycleOrigin()
          }
          Pill {
            label: "⇅ " + root.sortLabels[root.activeSort]
            outlined: true
            onClicked: root.cycleSort()
          }
          Pill {
            label: root.projectFilter !== "" ? "▣ " + root.repoName(root.projectFilter) + "  ✕" : "▣ " + strings.t("filter.project") + " " + (root.projectsOpen ? "▴" : "▾")
            active: root.projectFilter !== ""
            onClicked: if (root.projectFilter !== "") root.projectFilter = ""; else root.projectsOpen = !root.projectsOpen
          }
          Repeater {
            model: root.projectsOpen ? [] : root.statusInfo.pills
            Pill {
              required property var modelData
              label: root.statusShort[modelData.status] + "  " + modelData.count
              brand: modelData.color
              active: root.statusFilter === modelData.status
              onClicked: root.statusFilter = root.statusFilter === modelData.status ? "" : modelData.status
            }
          }
        }

        // ---- Projects to choose from, most sessions first.
        Flow {
          x: Style.space(16)
          width: parent.width - Style.space(32)
          spacing: Style.space(6)
          visible: root.listTab && root.projectsOpen && !root.previewing
          Repeater {
            model: root.projectPills
            Pill {
              required property var modelData
              label: "▣ " + modelData.name + "  " + modelData.count
              active: root.projectFilter === modelData.path
              onClicked: root.pickProject(modelData.path)
            }
          }
        }

        PanelSeparator { width: parent.width }

        // ---- Preview of the selected session, in place of the list.
        Flickable {
          id: previewView
          visible: root.previewing
          x: Style.space(16)
          width: parent.width - Style.space(32)
          height: visible ? Math.max(Style.space(110), content.height - y - trailing.height - content.spacing) : 0
          contentWidth: width
          contentHeight: previewText.implicitHeight
          clip: true
          boundsBehavior: Flickable.StopAtBounds
          QQC.ScrollBar.vertical: QQC.ScrollBar {}
          WheelHandler {
            target: null
            acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
            onWheel: function(event) {
              root.scrollPreview(event.pixelDelta.y !== 0 ? -event.pixelDelta.y * root.touchFactor : -event.angleDelta.y / 120 * root.wheelNotch)
              event.accepted = true
            }
          }
          Column {
            id: previewText
            readonly property var rec: root.rowByKey[root.previewKey] || ({})
            readonly property bool ready: root.preview.key === root.previewKey
            width: parent.width - Style.space(12)
            spacing: Style.space(10)
            component Line: Text {
              width: previewText.width
              textFormat: Text.PlainText
              wrapMode: Text.Wrap
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
            Line { text: previewText.rec.title || ""; font.pixelSize: Style.font.body; font.bold: true }
            Line {
              text: root.brand(previewText.rec.tool).name + " · " + root.shortDir(previewText.rec.project) + " · " + root.age(previewText.rec.updated_at)
              color: root.dimmed
            }
            Line {
              visible: text !== ""
              text: !previewText.ready ? strings.t("preview.loading") : root.preview.error ? strings.t(root.preview.error, root.preview.error)
                : root.preview.messages.length === 0 && !root.preview.request ? strings.t("preview.empty") : ""
              color: root.dimmed
            }
            Line { visible: previewText.ready && !!root.preview.request; text: strings.t("preview.request"); color: Commons.Color.accent; font.bold: true }
            Line { visible: previewText.ready && !!root.preview.request; text: root.preview.request || "" }
            Line { visible: previewText.ready && root.preview.messages.length > 0; text: strings.t("preview.latest"); color: Commons.Color.accent; font.bold: true }
            Repeater {
              model: previewText.ready ? root.preview.messages : []
              Column {
                required property var modelData
                width: previewText.width
                spacing: Style.space(2)
                Line { text: modelData.role === "user" ? strings.t("preview.you") : root.brand(previewText.rec.tool).name; color: root.dimmed; font.bold: true }
                Line { text: modelData.text }
              }
            }
          }
        }

        // ---- Session rows.
        ListView {
          id: sessionList
          visible: root.listTab && !root.previewing
          width: parent.width
          height: root.listTab ? Math.max(Style.space(110), content.height - y - trailing.height - content.spacing) : 0
          clip: true
          spacing: Style.space(2)
          boundsBehavior: Flickable.StopAtBounds
          model: root.listKeys
          QQC.ScrollBar.vertical: QQC.ScrollBar {}

          // Qt's default wheel step is a few pixels; move by rows instead, like the other shell panels.
          WheelHandler {
            target: null
            acceptedDevices: PointerDevice.Mouse | PointerDevice.TouchPad
            onWheel: function(event) {
              if (event.pixelDelta.y === 0 && event.angleDelta.y === 0) { event.accepted = false; return }
              var delta = event.pixelDelta.y !== 0 ? event.pixelDelta.y * root.touchFactor
                : event.angleDelta.y / 120 * root.wheelNotch
              var bottom = sessionList.originY + Math.max(0, sessionList.contentHeight - sessionList.height)
              sessionList.contentY = Math.max(sessionList.originY, Math.min(bottom, sessionList.contentY - delta))
              event.accepted = true
            }
          }

          delegate: Rectangle {
            id: row
            // A session key, moreMarker + the parent key for the footer of an unfolded family, or a date heading.
            required property var modelData
            readonly property bool isMore: modelData.indexOf(root.moreMarker) === 0
            readonly property bool isDay: modelData.indexOf(root.dayMarker) === 0
            readonly property bool isSession: !isMore && !isDay
            readonly property string moreParent: isMore ? modelData.slice(root.moreMarker.length) : ""
            readonly property var rec: root.rowByKey[isMore ? moreParent : modelData] || ({})
            readonly property bool current: isSession && modelData === root.selectedKey
            readonly property var brand: root.brand(rec.tool)
            readonly property var look: root.outcomeOf(rec)
            readonly property bool child: isSession && root.isChild(rec)
            width: sessionList.width - Style.space(10)
            height: isDay ? dayText.implicitHeight + Style.space(14) : isMore ? moreRow.implicitHeight + Style.space(12) : rowContent.implicitHeight + Style.space(16)
            radius: Style.cornerRadius
            color: (current || rowArea.containsMouse) ? Style.hoverFillFor(root.foreground, Commons.Color.accent) : "transparent"

            MouseArea {
              id: rowArea
              anchors.fill: parent
              visible: row.isSession
              hoverEnabled: true
              cursorShape: Qt.PointingHandCursor
              onClicked: root.select(row.rec)
            }

            // Tool tile in the vendor's brand colour; a dot marks a live session.
            Rectangle {
              id: badge
              visible: row.isSession
              anchors.left: parent.left
              anchors.leftMargin: Style.space(14) + (row.child ? Style.space(28) : 0)
              anchors.top: parent.top
              anchors.topMargin: Style.space(8)
              width: Style.space(34)
              height: Style.space(30)
              radius: Style.cornerRadius
              color: Qt.alpha(row.brand.color, row.current ? 0.38 : 0.14)
              Image {
                anchors.centerIn: parent
                visible: row.brand.icon !== ""
                source: row.brand.icon !== "" ? Qt.resolvedUrl(row.brand.icon) : ""
                width: Style.space(17)
                height: Style.space(17)
                sourceSize: Qt.size(Style.space(34), Style.space(34))
                smooth: true
              }
              Text {
                anchors.centerIn: parent
                visible: row.brand.icon === ""
                text: row.brand.glyph
                color: row.brand.color
                font.family: root.fontFamily
                font.bold: true
                font.pixelSize: Style.font.bodySmall
              }
              Rectangle {
                visible: !!row.rec.live
                width: Style.space(8)
                height: Style.space(8)
                radius: width / 2
                color: "#9ece6a"
                anchors.right: parent.right
                anchors.top: parent.top
                anchors.rightMargin: -Style.space(2)
                anchors.topMargin: -Style.space(2)
              }
            }

            // Left edge in the colour of the last known state.
            Rectangle {
              visible: row.look !== null && row.isSession
              x: Style.space(5)
              anchors.verticalCenter: parent.verticalCenter
              width: 3
              height: parent.height - Style.space(16)
              radius: 2
              color: row.look ? row.look.color : "transparent"
            }

            Column {
              id: rowSide
              visible: row.isSession
              anchors.right: parent.right
              anchors.rightMargin: Style.space(16)
              anchors.top: parent.top
              anchors.topMargin: Style.space(10)
              spacing: Style.space(4)
              Text {
                id: rowAge
                x: rowSide.width - width
                text: root.age(row.rec.updated_at)
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.bodySmall
              }
              Text {
                visible: text !== ""
                x: rowSide.width - width
                text: root.rowTokens(row.rec)
                textFormat: Text.PlainText
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Rectangle {
                visible: row.look !== null
                x: rowSide.width - width
                width: badgeText.implicitWidth + Style.space(14)
                height: badgeText.implicitHeight + Style.space(4)
                radius: height / 2
                color: Qt.alpha(row.look ? row.look.color : "#000000", 0.18)
                border.width: 1
                border.color: row.look ? row.look.color : "transparent"
                Text {
                  id: badgeText
                  anchors.centerIn: parent
                  text: row.look ? row.look.label : ""
                  textFormat: Text.PlainText
                  color: row.look ? row.look.color : root.dimmed
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }
              }
            }

            Column {
              id: rowContent
              visible: row.isSession
              // Above the row-wide MouseArea so the chips get clicks.
              z: 1
              anchors.left: badge.right
              anchors.leftMargin: Style.space(12)
              anchors.right: rowSide.left
              anchors.rightMargin: Style.space(12)
              anchors.top: parent.top
              anchors.topMargin: Style.space(8)
              spacing: Style.space(2)

              Text {
                width: parent.width
                text: (row.rec.task === "open" ? "★ " : row.rec.task === "done" ? "✓ " : "") + row.rec.title
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
                font.bold: row.current
              }
              Text {
                width: parent.width
                text: (row.child ? (row.rec.agent_type || "Subagent") : row.brand.name) + " · " + row.rec.host
                  + (root.modelOf(row.rec) ? " · " + root.modelOf(row.rec) : "") + " · " + root.shortDir(row.rec.project)
                textFormat: Text.PlainText
                elide: Text.ElideMiddle
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Text {
                width: parent.width
                visible: text !== ""
                text: root.facts(row.rec)
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: row.look && row.rec.outcome !== "idle" ? row.look.color : root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Rectangle {
                visible: !!root.childrenOf[row.rec.key]
                width: Math.min(parent.width, famText.implicitWidth + Style.space(16))
                height: famText.implicitHeight + Style.space(6)
                radius: height / 2
                color: famArea.containsMouse ? Commons.Color.accent : "transparent"
                border.width: 1
                border.color: famArea.containsMouse ? Commons.Color.accent : root.faint
                Text {
                  id: famText
                  anchors.centerIn: parent
                  width: parent.width - Style.space(16)
                  text: root.familyLabel(row.rec)
                  textFormat: Text.PlainText
                  elide: Text.ElideRight
                  color: famArea.containsMouse ? Commons.Color.background : root.dimmed
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                }
                MouseArea {
                  id: famArea
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.toggleFamily(row.rec)
                }
              }
              Text {
                width: parent.width
                visible: text !== ""
                text: !row.isSession ? "" : root.aboutLine(row.rec, row.current)
                textFormat: Text.PlainText
                maximumLineCount: row.current ? 4 : root.hitByKey[row.rec.key] ? 2 : 1
                wrapMode: Text.Wrap
                elide: Text.ElideRight
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.italic: true
              }
              Text {
                width: parent.width
                visible: row.current
                text: root.usageLabel(row.rec) + " · " + root.state(row.rec) + " · " + String(row.rec.id).slice(0, 8)
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Text {
                width: parent.width
                visible: row.current && root.delegationLine(row.rec) !== ""
                text: root.delegationLine(row.rec)
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                maximumLineCount: 3
                elide: Text.ElideRight
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Text {
                width: parent.width
                visible: row.current && root.contextLine(row.rec) !== ""
                text: root.contextLine(row.rec)
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Text {
                width: parent.width
                visible: row.current
                text: root.usageDetails(row.rec.usage)
                textFormat: Text.PlainText
                elide: Text.ElideRight
                color: root.dimmed
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Text {
                width: parent.width
                visible: !!row.rec.next_step
                text: "→ " + (row.rec.next_step || "")
                textFormat: Text.PlainText
                maximumLineCount: row.current ? 3 : 1
                wrapMode: Text.Wrap
                elide: Text.ElideRight
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
              }
              Flow {
                width: parent.width
                visible: row.current
                spacing: Style.space(6)
                topPadding: Style.space(4)
                Repeater {
                  model: row.current ? root.chipsFor(row.rec) : []
                  Rectangle {
                    id: chip
                    required property var modelData
                    readonly property bool armed: modelData.danger && root.armedDelete === row.rec.key
                    width: chipText.implicitWidth + Style.space(16)
                    height: chipText.implicitHeight + Style.space(8)
                    radius: height / 2
                    color: chipArea.containsMouse ? (armed ? Commons.Color.urgent : Commons.Color.accent) : "transparent"
                    border.width: 1
                    border.color: armed ? Commons.Color.urgent : root.faint
                    Text {
                      id: chipText
                      anchors.centerIn: parent
                      text: chip.modelData.label
                      textFormat: Text.PlainText
                      color: chipArea.containsMouse ? Commons.Color.background : (chip.armed ? Commons.Color.urgent : root.dimmed)
                      font.family: root.fontFamily
                      font.pixelSize: Style.font.caption
                    }
                    MouseArea {
                      id: chipArea
                      anchors.fill: parent
                      hoverEnabled: true
                      cursorShape: Qt.PointingHandCursor
                      enabled: !action.running || chip.modelData.key === "copy" || chip.modelData.key === "edit"
                      onClicked: root.runChip(chip.modelData.key, row.rec)
                    }
                  }
                }
              }
            }

            Text {
              id: dayText
              visible: row.isDay
              x: Style.space(14)
              anchors.bottom: parent.bottom
              anchors.bottomMargin: Style.space(4)
              text: row.isDay ? row.modelData.slice(root.dayMarker.length) : ""
              textFormat: Text.PlainText
              color: Commons.Color.accent
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              font.bold: true
            }

            // Footer of an unfolded family: fold it again from the bottom, or show every subagent.
            Flow {
              id: moreRow
              visible: row.isMore
              x: Style.space(42)
              y: Style.space(6)
              width: row.width - x - Style.space(16)
              spacing: Style.space(6)
              Pill { label: "▴ " + strings.t("chip.collapse"); onClicked: root.toggleFamily(row.rec) }
              Pill {
                readonly property int total: (root.childrenOf[row.moreParent] || []).length
                visible: total > root.familyPreview
                label: root.expandedAll[row.moreParent] ? strings.t("more.fewer") : strings.t("more.all").arg(total)
                onClicked: root.toggleAll(row.moreParent)
              }
            }
          }
          Text {
            anchors.centerIn: parent
            visible: sessionList.count === 0
            text: strings.t("list.empty")
            color: root.dimmed
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
          }
        }

        // ---- Statistics.
        Column {
          id: statsView
          visible: root.tab === "stats"
          x: Style.space(16)
          width: parent.width - Style.space(32)
          spacing: Style.space(8)
          Text {
            width: parent.width
            text: strings.t("stats.usage") + " · " + (root.hostFilter === "" ? strings.t("stats.allHosts") : root.hostFilter)
              + " · " + (root.toolFilter === "" ? strings.t("stats.allTools") : root.brand(root.toolFilter).name)
            textFormat: Text.PlainText; color: root.foreground; font.bold: true; font.pixelSize: Style.font.body
            elide: Text.ElideRight
          }
          Row {
            width: parent.width
            spacing: Style.space(8)
            Repeater {
              model: [root.stats.today || ({}), root.stats.seven_days || ({}), root.stats.lifetime || ({})]
              delegate: Rectangle {
                required property var modelData
                required property int index
                width: (statsView.width - Style.space(16)) / 3
                height: Style.space(68)
                radius: Style.cornerRadius
                color: Style.selectedFillFor(root.foreground, Commons.Color.accent)
                Column {
                  anchors.fill: parent; anchors.margins: Style.space(7); spacing: Style.space(3)
                  Text { width: parent.width; elide: Text.ElideRight; text: !modelData.name ? strings.t("stats.period") : index === 1 ? strings.t("stats.sevenDays") : index === 2 ? strings.t("stats.lifetime") : modelData.name; textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall }
                  Text { width: parent.width; elide: Text.ElideRight; text: root.statTokens(modelData); textFormat: Text.PlainText; color: root.foreground; font.bold: true; font.pixelSize: Style.font.body }
                  Text { width: parent.width; elide: Text.ElideRight; text: root.statCounts(modelData); textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall }
                }
              }
            }
          }
          Text {
            width: parent.width
            text: strings.t("stats.models")
            textFormat: Text.PlainText; color: root.foreground; font.bold: true; font.pixelSize: Style.font.body
          }
          Repeater {
            model: (root.stats.models || []).slice(0, 4)
            delegate: Text {
              required property var modelData
              width: statsView.width
              text: root.bucketName(modelData.name) + " · " + root.tokens(modelData.total) + " Tokens · " + (modelData.sessions || 0) + " Sessions"
              textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
              elide: Text.ElideRight
            }
          }
          Text {
            width: parent.width
            text: "Tools: " + (root.stats.tools || []).slice(0, 5).map(function(e) {
              return root.bucketName(e.name) + " " + root.tokens(e.total)
            }).join(" · ")
            textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
            wrapMode: Text.Wrap
          }
          Text {
            width: parent.width
            text: strings.t("stats.projects") + ": " + (root.stats.projects || []).slice(0, 5).map(function(e) {
              return root.shortDir(root.bucketName(e.name)) + " " + root.tokens(e.total)
            }).join(" · ")
            textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
            wrapMode: Text.Wrap
          }
          Text {
            width: parent.width
            text: strings.t("stats.dataState") + ": " + root.health
            textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
            wrapMode: Text.Wrap
          }
          Text {
            width: parent.width
            text: strings.t("stats.coverage")
              .arg(root.stats.coverage ? root.stats.coverage.complete : 0)
              .arg(root.stats.coverage ? root.stats.coverage.partial : 0)
              .arg(root.stats.coverage ? root.stats.coverage.unknown : 0)
            textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
            wrapMode: Text.Wrap
          }
          Text {
            width: parent.width
            text: strings.t("stats.components")
            textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
            wrapMode: Text.Wrap
          }
        }

        // ---- Research watch.
        Column {
          id: researchView
          visible: root.tab === "research"
          x: Style.space(16)
          width: parent.width - Style.space(32)
          spacing: Style.space(8)
          Row {
            width: parent.width
            spacing: Style.space(8)
            Text {
              width: parent.width - checkPill.width - Style.space(8)
              text: strings.t("research.header").arg(root.research.repos.length) + " · "
                + (root.research.changed ? strings.t("research.changed") : strings.t("research.unchanged"))
              textFormat: Text.PlainText; color: root.foreground; font.bold: true; font.pixelSize: Style.font.body
              elide: Text.ElideRight
              anchors.verticalCenter: parent.verticalCenter
            }
            Pill { id: checkPill; label: strings.t("research.check"); onClicked: if (!action.running) root.act(["research"]) }
          }
          Text {
            width: parent.width
            text: strings.t("research.note").arg(root.researchAge(root.research.checked_at))
            textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
            wrapMode: Text.Wrap
          }
          Repeater {
            model: root.research.repos || []
            delegate: Rectangle {
              required property var modelData
              width: researchView.width
              height: Style.space(48)
              radius: Style.cornerRadius
              color: Style.selectedFillFor(root.foreground, Commons.Color.accent)
              Column {
                anchors.fill: parent; anchors.margins: Style.space(6); spacing: Style.space(2)
                Text {
                  width: parent.width
                  text: (modelData.status === "ok" ? "● " : "! ") + (modelData.name || modelData.id || "Repository")
                  textFormat: Text.PlainText; color: root.foreground; font.bold: true; font.pixelSize: Style.font.bodySmall
                  elide: Text.ElideRight
                }
                Text {
                  width: parent.width
                  text: modelData.status === "ok"
                    ? strings.t("research.versions").arg((modelData.release || {}).tag || strings.t("research.none")).arg((modelData.commit || {}).sha || strings.t("unknown"))
                    : strings.t("research.failed") + ": " + (modelData.error || strings.t("unknown"))
                  textFormat: Text.PlainText; color: root.foreground; font.pixelSize: Style.font.bodySmall
                  elide: Text.ElideRight
                }
              }
            }
          }
        }

        // ---- Editor, messages and key hints; the list takes the remaining height.
        Column {
          id: trailing
          width: parent.width
          spacing: Style.space(6)

          Column {
            id: editor
            visible: root.editing && !!root.selected && root.listTab
            x: Style.space(16)
            width: parent.width - Style.space(32)
            spacing: Style.space(6)
            Text {
              width: parent.width
              text: root.selected ? "Native ID: " + root.selected.id + " · " + strings.t("editor.nameSource") + ": " + root.titleSourceLabel(root.selected) : ""
              textFormat: Text.PlainText; color: root.dimmed; font.family: root.fontFamily; font.pixelSize: Style.font.caption
              elide: Text.ElideMiddle
            }
            TextField {
              id: titleEdit
              width: parent.width
              placeholderText: strings.t("editor.title")
              maximumLength: 160
              Keys.onEscapePressed: { root.editing = false; keyCatcher.forceActiveFocus() }
            }
            TextField {
              id: nextEdit
              width: parent.width
              placeholderText: strings.t("editor.nextStep")
              maximumLength: 600
              Keys.onEscapePressed: { root.editing = false; keyCatcher.forceActiveFocus() }
            }
            Text {
              width: parent.width
              visible: !!root.selected && !!root.selected.suggested_title
              text: strings.t("editor.suggested") + ": " + (root.selected ? root.selected.suggested_title || "" : "")
              textFormat: Text.PlainText; color: root.dimmed; font.family: root.fontFamily; font.pixelSize: Style.font.caption
              maximumLineCount: 2; elide: Text.ElideRight; wrapMode: Text.Wrap
            }
            Flow {
              width: parent.width
              spacing: Style.space(6)
              Pill {
                label: strings.t("editor.save")
                onClicked: {
                  root.act(["annotate", root.selectedKey, "--title=" + titleEdit.text, "--next-step=" + nextEdit.text])
                  root.editing = false
                  keyCatcher.forceActiveFocus()
                }
              }
              Pill {
                label: strings.t("editor.useSuggestion")
                visible: !!root.selected && !!root.selected.suggested_title
                onClicked: {
                  titleEdit.text = root.selected.suggested_title
                  root.act(["annotate", root.selectedKey, "--title=" + titleEdit.text, "--next-step=" + nextEdit.text])
                  root.editing = false
                  keyCatcher.forceActiveFocus()
                }
              }
            }
          }

          Text {
            x: Style.space(16)
            width: parent.width - Style.space(32)
            visible: root.message !== ""
            text: strings.t(root.message, root.message)
            textFormat: Text.PlainText; color: root.foreground; font.family: root.fontFamily; font.pixelSize: Style.font.caption
            wrapMode: Text.Wrap
          }

          PanelSeparator { width: parent.width }

          Item {
            width: parent.width
            height: footerHints.implicitHeight + Style.space(14)
            Text {
              id: footerHints
              anchors.left: parent.left
              anchors.leftMargin: Style.space(16)
              anchors.right: parent.right
              anchors.rightMargin: Style.space(16)
              anchors.verticalCenter: parent.verticalCenter
              horizontalAlignment: Text.AlignRight
              wrapMode: Text.Wrap
              text: root.listTab
                ? (root.previewing ? strings.t("hint.preview")
                  : strings.t("hint.list"))
                : strings.t("hint.views").arg(root.views.length)
              color: root.dimmed
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
            }
          }
        }
      }
    }
  }
}
