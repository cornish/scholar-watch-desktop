/* Scholar Watch Desktop - Shared JavaScript */

function escapeHtml(str) {
    if (!str) return "";
    var div = document.createElement("div");
    div.appendChild(document.createTextNode(str));
    return div.innerHTML;
}

function showAlert(message, type) {
    var area = document.getElementById("alert-area");
    if (!area) return;
    var div = document.createElement("div");
    div.className = "alert alert-" + (type || "info");
    div.textContent = message;
    area.appendChild(div);
    setTimeout(function () { div.remove(); }, 5000);
}

function renderDelta(deltas, field) {
    if (!deltas || deltas[field] == null || deltas[field] === 0) return "";
    var val = deltas[field];
    if (val > 0) {
        return ' <span class="delta-indicator delta-up" title="since ' + escapeHtml(deltas.since) + '">' +
            '<span class="delta-arrow">&#9650;</span>' + val + '</span>';
    } else {
        return ' <span class="delta-indicator delta-down" title="since ' + escapeHtml(deltas.since) + '">' +
            '<span class="delta-arrow">&#9660;</span>' + Math.abs(val) + '</span>';
    }
}

function renderChart(divId, plotlyJson) {
    var el = document.getElementById(divId);
    if (!el || !plotlyJson) return;
    var data = plotlyJson.data || [];
    var layout = plotlyJson.layout || {};
    layout.autosize = true;
    Plotly.newPlot(el, data, layout, { responsive: true });
}

function initTabs() {
    document.querySelectorAll(".tab-btn").forEach(function (btn) {
        btn.addEventListener("click", function () {
            var group = btn.closest(".tabs").dataset.tabGroup;
            document.querySelectorAll('.tabs[data-tab-group="' + group + '"] .tab-btn').forEach(function (b) {
                b.classList.remove("active");
            });
            document.querySelectorAll('.tab-panel[data-tab-group="' + group + '"]').forEach(function (p) {
                p.classList.remove("active");
            });
            btn.classList.add("active");
            var panel = document.getElementById(btn.dataset.tab);
            if (panel) {
                panel.classList.add("active");
                // Resize Plotly charts when tab becomes visible
                panel.querySelectorAll(".js-plotly-plot").forEach(function (plot) {
                    Plotly.Plots.resize(plot);
                });
            }
        });
    });
}

async function updateNotifBadge() {
    try {
        var count = await eel.get_unread_count()();
        var badge = document.getElementById("notif-badge");
        if (badge) {
            if (count > 0) {
                badge.textContent = count;
                badge.style.display = "flex";
            } else {
                badge.style.display = "none";
            }
        }
    } catch (e) {
        // Ignore - eel may not be ready yet
    }
}

// --- Click-to-sort for every table -------------------------------------
// Any <table> rendered into the page gets sortable headers automatically.
// Tables that manage their own sorting (any th already marked .sortable)
// and headers with no text (e.g. action-button columns) are left alone.
// A cell can override its sort key with data-sort="..."; otherwise the
// leading number in its text is used, falling back to case-insensitive
// text. Blank / "-" / "—" cells always sort to the bottom.
// Mark the column a table opens sorted on with data-default-sort="asc"|"desc"
// on its <th>; it is applied on render so the arrow shows from the start.

function sortKeyFor(cell) {
    if (!cell) return null;
    var raw = cell.hasAttribute("data-sort") ? cell.getAttribute("data-sort") : cell.textContent;
    var text = (raw || "").trim();
    if (text === "" || text === "-" || text === "—") return null;
    if (/^\d{4}-\d{2}-\d{2}/.test(text)) return text;           // ISO dates: compare as text
    var m = text.replace(/,/g, "").match(/^[~+]?(-?\d*\.?\d+)/);
    if (m) return parseFloat(m[1]);
    return text.toLowerCase();
}

function sortTableBy(table, col, th, forceDir) {
    var tbody = table.tBodies[0];
    if (!tbody) return;
    var dir;
    if (forceDir) {
        dir = forceDir;
    } else if (table._sortCol === col) {
        dir = -table._sortDir;                                    // same column: flip
    } else {
        // First click: text ascending, numbers descending (biggest first).
        var sample = null;
        for (var i = 0; i < tbody.rows.length && sample === null; i++) {
            sample = sortKeyFor(tbody.rows[i].cells[col]);
        }
        dir = typeof sample === "number" ? -1 : 1;
    }
    table._sortCol = col;
    table._sortDir = dir;

    var rows = Array.prototype.slice.call(tbody.rows);
    rows.sort(function (a, b) {
        var va = sortKeyFor(a.cells[col]), vb = sortKeyFor(b.cells[col]);
        if (va === null && vb === null) return 0;
        if (va === null) return 1;
        if (vb === null) return -1;
        if (typeof va !== typeof vb) {                            // numbers before text
            return typeof va === "number" ? -1 : 1;
        }
        return va < vb ? -dir : va > vb ? dir : 0;
    });
    rows.forEach(function (r) { tbody.appendChild(r); });

    table.querySelectorAll("th .sort-caret").forEach(function (c) { c.textContent = ""; });
    var caret = th.querySelector(".sort-caret");
    if (caret) caret.textContent = dir === 1 ? " ↑" : " ↓";
}

function makeTableSortable(table) {
    if (table._sortable || !table.tHead) return;
    table._sortable = true;
    if (table.tHead.querySelector("th.sortable")) return;         // has its own sorter
    var ths = table.tHead.rows[0] ? table.tHead.rows[0].cells : [];
    Array.prototype.forEach.call(ths, function (th, col) {
        if (!th.textContent.trim()) return;
        th.classList.add("sortable");
        var caret = document.createElement("span");
        caret.className = "sort-caret";
        th.appendChild(caret);
        th.addEventListener("click", function () { sortTableBy(table, col, th); });
        var def = th.getAttribute("data-default-sort");
        if (def) sortTableBy(table, col, th, def === "asc" ? 1 : -1);
    });
}

(function () {
    function scan(root) {
        if (root.tagName === "TABLE") makeTableSortable(root);
        if (root.querySelectorAll) root.querySelectorAll("table").forEach(makeTableSortable);
    }
    function start() {
        scan(document.body);
        new MutationObserver(function (muts) {
            muts.forEach(function (m) {
                m.addedNodes.forEach(function (n) { if (n.nodeType === 1) scan(n); });
            });
        }).observe(document.body, { childList: true, subtree: true });
    }
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start);
    } else {
        start();
    }
})();
