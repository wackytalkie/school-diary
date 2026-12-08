(function () {
  "use strict";

  // Phones show three compact charts at a time (mockup dyn-21). The server page of twelve is
  // split client-side; at either end "Previous/Next" continue with the server page links.
  var MOBILE_PAGE = 3;

  function parsedWorkspace(html) {
    return new DOMParser().parseFromString(html, "text/html").querySelector("#trends9-workspace");
  }

  function fill(template, values) {
    return template.replace(/%(\d)/g, function (_match, index) { return String(values[Number(index) - 1]); });
  }

  function mobilePages(root) {
    var results = root.querySelector("[data-chart-results].trends9-grid");
    if (!results || !window.matchMedia("(max-width: 720px)").matches) return;
    var cards = Array.prototype.slice.call(results.children);
    var serverPager = root.querySelector(".trends9-pager[id='chart-more']");
    var serverPrev = serverPager && serverPager.querySelector("[data-page-charts]:not(.trends9-next)");
    var serverNext = serverPager && serverPager.querySelector("[data-page-charts].trends9-next");
    if (cards.length <= MOBILE_PAGE) return;
    var first = Number(results.getAttribute("data-first")) || 1;
    var total = Number(results.getAttribute("data-total")) || cards.length;
    var pager = document.createElement("nav");
    pager.className = "trends9-pager trends9-mobile-pager";
    pager.setAttribute("aria-label", results.getAttribute("data-pager-label") || "");
    var prev = document.createElement("button");
    var status = document.createElement("strong");
    var next = document.createElement("button");
    prev.type = "button";
    next.type = "button";
    prev.className = "btn secondary";
    next.className = "btn secondary trends9-next";
    prev.textContent = "← " + results.getAttribute("data-prev-label");
    next.textContent = results.getAttribute("data-next-label") + " →";
    status.setAttribute("data-mobile-status", "");
    pager.append(prev, status, next);
    results.after(pager);
    if (serverPager) serverPager.hidden = true;
    var statusLine = root.querySelector(".trends9-why");
    var offset = 0;

    function show() {
      cards.forEach(function (card, index) {
        card.hidden = index < offset || index >= offset + MOBILE_PAGE;
      });
      var from = first + offset;
      var to = first + Math.min(offset + MOBILE_PAGE, cards.length) - 1;
      status.textContent = fill(results.getAttribute("data-page-template") || "%1–%2 / %3", [from, to, total]);
      if (statusLine) statusLine.textContent = status.textContent;
      // "Show the next N": never more than the cards that are really left (1 when one remains).
      var left = cards.length - (offset + MOBILE_PAGE);
      var nextN = left > 0 ? Math.min(MOBILE_PAGE, left)
        : Number(serverNext && serverNext.getAttribute("data-next-n")) || MOBILE_PAGE;
      var nextTemplate = results.getAttribute("data-next-template");
      if (nextTemplate) next.textContent = fill(nextTemplate, [nextN]) + " →";
      prev.hidden = offset === 0 && !serverPrev;
      next.hidden = offset + MOBILE_PAGE >= cards.length && !serverNext;
    }

    function move(delta) {
      offset = Math.max(0, offset + delta);
      show();
      results.scrollIntoView({ block: "start" });
    }

    prev.addEventListener("click", function () {
      if (offset === 0 && serverPrev) serverPrev.click();
      else move(-MOBILE_PAGE);
    });
    next.addEventListener("click", function () {
      if (offset + MOBILE_PAGE >= cards.length && serverNext) serverNext.click();
      else move(MOBILE_PAGE);
    });
    show();
  }

  // On phones a full chart is wider than the screen: show its latest weeks first.
  function latestFirst(root) {
    if (!window.matchMedia("(max-width: 720px)").matches) return;
    root.querySelectorAll(".dyn-chart-card:not(.dyn-chart-compact) .dyn-plot-scroll").forEach(function (box) {
      box.scrollLeft = box.scrollWidth;
    });
    // Heatmaps open on the current week: its column starts right after the sticky name column.
    root.querySelectorAll(".dyn-event-fit, .dyn-event-scroll").forEach(function (box) {
      var head = box.querySelector(".dyn-event-head");
      var week = head && (head.querySelector("thead th.today") || head.querySelector("thead th:last-child"));
      var name = head && head.querySelector("thead th:first-child");
      if (!week || !name) return;
      // Phones: every week column is exactly as wide as the room beside the name column, so the
      // heatmap opens on the whole current week with no cut tile on either side.
      if (window.matchMedia("(max-width: 720px)").matches) {
        box.style.setProperty("--wk", Math.max(160, box.clientWidth - name.offsetWidth) + "px");
      }
      box.scrollLeft = Math.max(0, Math.min(week.offsetLeft - name.offsetWidth,
                                            box.scrollWidth - box.clientWidth));
    });
  }

  // Round 10: a long numbers table (many weeks) starts collapsed on phones (sheet 27b).
  function collapseLongTables(root) {
    if (!window.matchMedia("(max-width: 720px)").matches) return;
    root.querySelectorAll("details[data-mobile-collapse]").forEach(function (box) { box.open = false; });
  }

  // A category with only some of its groups included is shown as indeterminate.
  function indeterminate(root) {
    root.querySelectorAll("input[data-indeterminate]").forEach(function (box) { box.indeterminate = true; });
  }

  // ---- Question tree (Fix 11): tri-state parents, live count label, Reset.
  // Rule: ticking a parent ticks all its questions, unticking it unticks them; a question ticks
  // only itself; a parent is ticked when all its questions are, indeterminate when some are,
  // unticked when none are; during a search a parent (un)ticks only its visible questions.

  function pluralForm(lang, n) {
    if (lang === "lt") {
      if (n % 10 === 1 && n % 100 !== 11) return "one";
      if (n % 10 >= 2 && n % 10 <= 9 && !(n % 100 >= 11 && n % 100 <= 19)) return "few";
      return "many";
    }
    if (lang === "fr") return n === 0 || n === 1 ? "one" : "many";
    return n === 1 ? "one" : "many";
  }

  function leaves(node) {
    return Array.prototype.slice.call(node.querySelectorAll("input[data-tree-leaf]"));
  }

  function typeLeaves(node) {
    return leaves(node).filter(function (row) {
      return !row.closest("[data-type-off]");
    });
  }

  function questionCount(row) {
    var holder = row.closest("[data-question-count]");
    return holder && holder.hasAttribute("data-parent-selected")
      ? Number(holder.getAttribute("data-question-count") || 1) : 1;
  }

  function treeSync(root) {
    var list = root.querySelector("[data-tree-list]");
    if (!list) return;
    list.querySelectorAll("details[data-tree-parent]").forEach(function (node) {
      var box = node.querySelector(":scope > summary input[data-tree-box]");
      if (!box) return;
      var rows = typeLeaves(node);
      var on = rows.filter(function (row) { return row.checked; }).length;
      box.checked = rows.length > 0 && on === rows.length;
      box.indeterminate = on > 0 && on < rows.length;
    });
    var all = typeLeaves(list);
    var selected = all.filter(function (row) { return row.checked; });
    var count = selected.reduce(function (sum, row) { return sum + questionCount(row); }, 0);
    var label = root.querySelector("[data-picker-label]");
    if (label) {
      label.textContent = all.length && selected.length === all.length ? label.getAttribute("data-all")
        : fill(label.getAttribute("data-" + pluralForm(label.getAttribute("data-lang") || "en", count)) || "%1", [count]);
    }
    // Nothing ticked is no selection: "Show charts" needs at least one question.
    var submit = root.querySelector("[data-tree-submit]");
    if (submit) submit.disabled = count === 0;
    var empty = root.querySelector("[data-tree-empty]");
    if (empty) empty.hidden = count !== 0;
  }

  function treeInit(root) {
    // The live cascade keeps the boxes consistent: the no-JS "parent was ticked" markers go.
    root.querySelectorAll("input[data-tree-was]").forEach(function (input) { input.disabled = true; });
    treeSync(root);
  }

  function shown(el, stop) {
    for (var node = el; node && node !== stop; node = node.parentElement) if (node.hidden) return false;
    return true;
  }

  // Search and the answer-type chips both hide rows; a row is shown when it passes both.  A
  // parent whose own name matches shows all its questions.
  function treeVisibility(root) {
    var list = root.querySelector("[data-tree-list]");
    if (!list) return;
    var search = root.querySelector("[data-tree-search]");
    var needle = search ? search.value.trim().toLocaleLowerCase() : "";
    function own(node) {
      var label = node.matches("details") ? node.querySelector(":scope > summary label") : node;
      return (label ? label.textContent : "").toLocaleLowerCase().indexOf(needle) >= 0;
    }
    function visit(node, inherited) {
      var match = !needle || inherited || own(node);
      if (!node.matches("details")) {
        node.hidden = !match || node.hasAttribute("data-type-off");
        return !node.hidden;
      }
      var any = false;
      node.querySelectorAll(":scope > details, :scope > [data-atype]").forEach(function (child) {
        if (visit(child, match && Boolean(needle))) any = true;
      });
      node.hidden = Boolean(needle) && !match && !any;
      if (needle && !node.hidden) node.open = true;
      return !node.hidden;
    }
    list.querySelectorAll(":scope > details").forEach(function (node) { visit(node, false); });
    list.querySelectorAll("fieldset [data-tree-node]").forEach(function (node) {
      node.hidden = Boolean(needle && node.textContent.toLocaleLowerCase().indexOf(needle) < 0);
    });
  }

  window.App9.register("trends9", function (root, app) {
    function replaceWorkspace(url, form) {
      return app.fetchFragment(url, form ? { form: form } : {}).then(function (html) {
        var fresh = parsedWorkspace(html);
        if (!fresh) throw new Error("Trends fragment is missing");
        app.swap(root, fresh.innerHTML);
        window.history.pushState({}, "", url);
        mobilePages(root);
        latestFirst(root);
        indeterminate(root);
        treeInit(root);
        collapseLongTables(root);
      });
    }

    root.addEventListener("input", function (event) {
      if (!event.target.matches("[data-tree-search]")) return;
      treeVisibility(root);
    });

    root.addEventListener("change", function (event) {
      var target = event.target;
      if (target.matches("input[data-tree-box]")) {
        var node = target.closest("details");
        var search = root.querySelector("[data-tree-search]");
        var searching = Boolean(search && search.value.trim());
        typeLeaves(node).forEach(function (row) {
          if (!searching || shown(row, node)) {
            row.checked = target.checked;
            var holder = row.closest("[data-question-count]");
            if (holder) holder.toggleAttribute("data-parent-selected", target.checked);
          }
        });
        var marker = root.querySelector('input[name="tree_explicit"][value="' +
          (target.name === "categories" ? "c" : "g") + target.value + '"]');
        if (!marker) {
          marker = document.createElement("input");
          marker.type = "hidden";
          marker.name = "tree_explicit";
          marker.value = (target.name === "categories" ? "c" : "g") + target.value;
          root.querySelector("[data-tree-list]").appendChild(marker);
        }
        treeSync(root);
      } else if (target.matches("input[data-tree-leaf]")) {
        var rowHolder = target.closest("[data-question-count]");
        if (rowHolder) rowHolder.removeAttribute("data-parent-selected");
        treeSync(root);
      }
    });

    // Reset: the default selection (every question, every role, all respondents, last four
    // weeks, every answer type) in the tree; "Show charts" applies it.
    root.addEventListener("click", function (event) {
      var reset = event.target.closest("[data-tree-reset]");
      if (!reset) return;
      event.preventDefault();
      var panel = reset.closest("[data-picker]") || root;
      var search = panel.querySelector("[data-tree-search]");
      if (search) search.value = "";
      var all = panel.querySelector("[data-picker-type='']");
      if (all) all.click();
      panel.querySelectorAll("input[data-tree-leaf], input[name=roles], input[name=period][value='4_weeks']")
        .forEach(function (box) { box.checked = true; });
      panel.querySelectorAll("[data-question-count]").forEach(function (row) {
        row.setAttribute("data-parent-selected", "");
      });
      panel.querySelectorAll("input[name=authors]").forEach(function (box) { box.checked = false; });
      treeVisibility(root);
      treeSync(root);
    });

    root.addEventListener("click", function (event) {
      var refine = event.target.closest("[data-refine-selection]");
      var picker = root.querySelector("[data-picker]");
      if (refine && picker) {
        // In place: open the question tree instead of reloading the page.
        event.preventDefault();
        // The tree is a popup (details[name=popup]); the page-wide "click outside closes popups" handler
        // must not see this click, or it shuts the tree the moment it opens (prod v9.5: page jumped, no tree).
        event.stopPropagation();
        picker.open = true;
        // Owner 2026-12-07: glide to the tree instead of jumping (no motion when the user asks for less).
        var still = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        picker.scrollIntoView({ block: "start", behavior: still ? "auto" : "smooth" });
        var search = picker.querySelector("[data-tree-search]");
        if (search) search.focus({ preventScroll: true });
        return;
      }
      var link = event.target.closest("[data-chip-remove], [data-page-charts]");
      if (!link) return;
      event.preventDefault();
      var paging = link.hasAttribute("data-page-charts");
      replaceWorkspace(link.href).then(function () {
        var results = root.querySelector("[data-chart-results]");
        if (paging && results) results.scrollIntoView({ block: "start" });
      }).catch(function () { window.location.assign(link.href); });
    });

    // Round 10: card selects (View, Chart, Period A/B, custom dates) apply on change; the
    // <noscript> Apply button is the fallback without JavaScript.
    root.addEventListener("change", function (event) {
      var field = event.target.closest("[data-autosubmit]");
      if (!field) return;
      var form = field.form;
      if (!form) return;
      if (field.type === "date") {
        var dates = form.querySelectorAll("input[type=date]");
        for (var i = 0; i < dates.length; i += 1) if (!dates[i].value) return;
      }
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    });

    // Answer type inside the question tree filters the tree at once; "Use selection" applies it.
    root.addEventListener("click", function (event) {
      var chip = event.target.closest("[data-picker-type]");
      if (!chip) return;
      event.preventDefault();
      var group = chip.closest("[data-picker-types]");
      var key = chip.getAttribute("data-picker-type");
      group.querySelectorAll("[data-picker-type]").forEach(function (other) {
        var on = other === chip;
        other.classList.toggle("primary", on);
        other.classList.toggle("secondary", !on);
        if (on) other.setAttribute("aria-current", "true"); else other.removeAttribute("aria-current");
      });
      var input = group.querySelector("[data-picker-type-input]");
      if (input) { input.value = key; input.disabled = !key; }
      var list = root.querySelector("[data-tree-list]");
      if (list) {
        list.querySelectorAll("[data-atype]").forEach(function (row) {
          if (key && row.getAttribute("data-atype") !== key) row.setAttribute("data-type-off", "");
          else row.removeAttribute("data-type-off");
        });
        treeVisibility(root);
        list.querySelectorAll("details").forEach(function (node) {
          var count = node.querySelector(":scope > summary [data-tree-count]");
          if (!count) return;
          var rows = node.querySelectorAll("[data-atype]");
          var typed = 0;
          rows.forEach(function (row) {
            if (row.hasAttribute("data-type-off")) return;
            typed += Number(row.getAttribute("data-question-count") || 1);
          });
          count.textContent = String(typed);
          if (key && !typed) node.open = false;
        });
        treeSync(root);
      }
      var note = root.querySelector("[data-picker-type-note]");
      if (note) {
        note.hidden = !key;
        note.textContent = key ? fill(group.getAttribute("data-note-template") || "",
          [chip.getAttribute("data-type-label"), chip.getAttribute("data-type-count")]) : "";
      }
    });

    // A chart's own settings (type, value mode, lines, dose mode) change that chart in place:
    // same opened chart, same grid page, same scroll position; the URL keeps the new state.
    root.addEventListener("submit", function (event) {
      var chartForm = event.target.closest("[data-chart-form]");
      if (!chartForm) return;
      event.preventDefault();
      var target = new URL(window.location.pathname, window.location.href);
      new FormData(chartForm).forEach(function (value, key) { target.searchParams.append(key, value); });
      var submitter = event.submitter;
      if (submitter && submitter.name) target.searchParams.set(submitter.name, submitter.value);
      var card = chartForm.closest("figure[id]");
      var global = chartForm.hasAttribute("data-global") || Boolean(submitter && (
        submitter.name === "value_mode" || submitter.name === "compare" || submitter.name === "spread"));
      app.fetchFragment(target.href).then(function (html) {
        var fresh = parsedWorkspace(html);
        if (!fresh || !card) throw new Error("Chart fragment is missing");
        var before = card.getBoundingClientRect().top;
        var ids = global ? Array.prototype.map.call(root.querySelectorAll("figure.dyn-chart-card[id]"),
          function (figure) { return figure.id; }) : [card.id];
        var swapped = null;
        ids.forEach(function (id) {
          var mine = document.getElementById(id);
          var theirs = fresh.querySelector("#" + CSS.escape(id));
          if (!mine || !theirs) return;
          var copy = theirs.cloneNode(true);
          mine.replaceWith(copy);
          app.enhance(copy);
          if (id === card.id) swapped = copy;
        });
        if (!swapped) throw new Error("Chart card is missing");
        window.scrollBy(0, swapped.getBoundingClientRect().top - before);
        window.history.replaceState({}, "", target.href);
        latestFirst(root);
        indeterminate(root);
      }).catch(function () {
        window.location.assign(target.href + (chartForm.getAttribute("action") || ""));
      });
    });

    root.addEventListener("submit", function (event) {
      var form = event.target.closest("[data-trends-filter]");
      if (!form) return;
      event.preventDefault();
      var target = new URL(form.action, window.location.href);
      new FormData(form).forEach(function (value, key) { target.searchParams.append(key, value); });
      replaceWorkspace(target.href).catch(function () { form.submit(); });
    });

    mobilePages(root);
    latestFirst(root);
    indeterminate(root);
    treeInit(root);
    collapseLongTables(root);
  });
}());
