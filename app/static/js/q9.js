(function () {
  "use strict";
  if (!window.App9) return;

  App9.register("q9-move", function (form) {
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      App9.fetchFragment(form.action, { form: form }).then(function (html) {
        var parsed = new DOMParser().parseFromString(html, "text/html");
        var next = parsed.querySelector("#questions");
        var current = document.querySelector("#questions");
        if (next && current) App9.swap(current, next.innerHTML);
        else window.location.assign(form.action);
      }).catch(function () { form.submit(); });
    });
  });

  // Filters apply on change (admin-23 has no Apply button); the button stays for no-JS use.
  App9.register("q9-autosubmit", function (form) {
    var button = form.querySelector("[data-autosubmit-button]");
    if (button) button.style.display = "none";
    form.querySelectorAll("select").forEach(function (control) {
      control.addEventListener("change", function () { form.submit(); });
    });
  });

  document.querySelectorAll(".q9-na-toggle input[name=allow_na]").forEach(function (control) {
    var preview = control.closest(".q9-options").querySelector("[data-na-preview] .na");
    if (!preview) return;
    control.addEventListener("change", function () {
      preview.classList.toggle("q9-na-hidden", !control.checked);
    });
  });
}());

/* ================= Round 10: shared hierarchy picker, Reuse page, Link dialog, Duplicate, Create category ===== */
(function () {
  "use strict";
  if (!window.App9) return;

  function fold(text) {
    return String(text || "").normalize("NFKD").replace(/[̀-ͯ]/g, "").toLowerCase();
  }
  function pluralKey(lang, n) {
    var rule = "many";
    try { rule = new Intl.PluralRules(lang).select(n); } catch (e) { rule = n === 1 ? "one" : "many"; }
    if (lang === "fr") return n <= 1 ? "one" : "many";
    return rule === "one" ? "one" : rule === "few" ? "few" : "many";
  }
  function plural(dict, lang, key, n, extra) {
    var text = dict[key + "_" + pluralKey(lang, n)] || dict[key + "_many"] || "";
    text = text.replace("{n}", n);
    if (extra) Object.keys(extra).forEach(function (k) { text = text.replace("{" + k + "}", extra[k]); });
    return text;
  }
  function escapeHtml(text) {
    return String(text).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", "\"": "&quot;" }[c]; });
  }
  function markText(text, needle) {
    if (!needle) return escapeHtml(text);
    var chars = [], map = [];
    for (var i = 0; i < text.length; i++) {
      var f = fold(text[i]);
      for (var j = 0; j < f.length; j++) { chars.push(f[j]); map.push(i); }
    }
    var hay = chars.join(""), marks = new Array(text.length), at = hay.indexOf(needle);
    while (at >= 0) {
      for (var k = at; k < at + needle.length; k++) marks[map[k]] = true;
      at = hay.indexOf(needle, at + needle.length);
    }
    var out = "", open = false;
    for (var m = 0; m < text.length; m++) {
      if (marks[m] && !open) { out += "<mark>"; open = true; }
      if (!marks[m] && open) { out += "</mark>"; open = false; }
      out += escapeHtml(text[m]);
    }
    return out + (open ? "</mark>" : "");
  }

  /* Tree controller: tri-state parents (Reuse), live search with highlights and match counts. */
  function Tree(root, opts) {
    var self = this;
    var tree = root.querySelector(".pk-tree");
    var dict = JSON.parse(root.getAttribute("data-pk-i18n") || "{}");
    var lang = document.documentElement.lang || "en";
    var pickName = opts.pickName;
    tree.querySelectorAll(".pk-label").forEach(function (label) { label.setAttribute("data-text", label.textContent); });
    function questions(scope) { return Array.prototype.slice.call(scope.querySelectorAll("input[name='" + pickName + "']")); }
    function nodeBox(details) { return details.querySelector(":scope > summary input[data-node]"); }
    self.refreshStates = function () {
      tree.querySelectorAll("details.pk-node").forEach(function (details) {
        var box = nodeBox(details);
        if (!box) return;
        var qs = questions(details).filter(function (q) { return !q.disabled; });
        var on = qs.filter(function (q) { return q.checked; }).length;
        box.checked = qs.length > 0 && on === qs.length;
        box.indeterminate = on > 0 && on < qs.length;
        if (box.indeterminate) box.setAttribute("aria-checked", "mixed"); else box.removeAttribute("aria-checked");
      });
    };
    tree.addEventListener("change", function (event) {
      var target = event.target;
      if (target.matches("input[data-node]")) {
        var details = target.closest("details.pk-node");
        var wasMixed = target.getAttribute("aria-checked") === "mixed";
        var on = wasMixed ? true : target.checked;
        questions(details).forEach(function (q) {
          var row = q.closest(".pk-row");
          if (!q.disabled && !(row && row.hidden)) q.checked = on;
        });
      }
      if (target.matches("input[data-node], input[name='" + pickName + "']")) {
        self.refreshStates();
        if (opts.onChange) opts.onChange();
      }
    });
    tree.querySelectorAll("summary label, summary input").forEach(function (el) {
      el.addEventListener("click", function (event) { event.stopPropagation(); });
    });
    var search = root.querySelector("[data-pk-search]");
    var result = root.querySelector("[data-pk-result]");
    var resultText = root.querySelector("[data-pk-result-text]");
    var rule = root.querySelector("[data-pk-rule]");
    function apply(raw) {
      var needle = fold(raw.trim());
      var total = 0;
      function visit(el, ancestorMatch) {
        if (el.matches(".pk-row.pk-question")) {
          var label = el.querySelector(".pk-label");
          var text = (el.querySelector(".pk-title") || el).textContent;
          var own = needle && fold(text).indexOf(needle) >= 0;
          var shown = !needle || ancestorMatch || own;
          el.hidden = !shown;
          if (label) label.innerHTML = markText(label.getAttribute("data-text"), needle);
          if (shown) total += 1;
          return { shown: shown ? 1 : 0, total: 1 };
        }
        var summary = el.matches("details") ? el.querySelector(":scope > summary") : el;
        var lab = summary.querySelector(".pk-label");
        var titleText = (summary.querySelector(".pk-title") || summary).textContent;
        var match = needle && fold(titleText).indexOf(needle) >= 0;
        if (lab) lab.innerHTML = markText(lab.getAttribute("data-text"), needle);
        var counts = { shown: 0, total: 0 };
        if (el.matches("details")) {
          Array.prototype.forEach.call(el.children, function (child) {
            if (child.tagName === "SUMMARY") return;
            var c = visit(child, ancestorMatch || match);
            counts.shown += c.shown; counts.total += c.total;
          });
        }
        el.hidden = !!needle && counts.shown === 0;
        var small = summary.querySelector(".pk-text > small");
        if (small && small.hasAttribute("data-base")) {
          small.textContent = small.getAttribute("data-base") + (needle && counts.shown && counts.shown < counts.total ?
            " · " + plural(dict, lang, "match", counts.shown) : "");
        }
        if (el.matches("details")) {
          if (needle) el.open = !el.hidden;
          else el.open = questions(el).some(function (q) { return q.checked && !q.disabled; });
        }
        return counts;
      }
      Array.prototype.forEach.call(tree.children, function (child) { visit(child, false); });
      if (result) {
        result.hidden = !needle;
        if (resultText) resultText.textContent = needle ? plural(dict, lang, "match_query", total, { query: raw.trim() }) : "";
      }
      if (rule) rule.hidden = !needle;
      if (opts.onSearch) opts.onSearch();
    }
    var timer = null;
    if (search) {
      search.addEventListener("input", function () {
        clearTimeout(timer);
        timer = setTimeout(function () { apply(search.value); }, 150);
      });
      search.addEventListener("keydown", function (event) { if (event.key === "Enter") { event.preventDefault(); apply(search.value); } });
    }
    root.querySelectorAll("[data-pk-clear]").forEach(function (button) {
      button.addEventListener("click", function (event) { event.preventDefault(); if (search) search.value = ""; apply(""); });
    });
    self.hiddenSelected = function () {
      return questions(tree).filter(function (q) { return q.checked && !q.disabled && q.closest(".pk-row").hidden; }).length;
    };
    self.picked = function () {
      return questions(tree).filter(function (q) { return q.checked && !q.disabled; });
    };
    tree.querySelectorAll("input[data-mixed]").forEach(function (box) { box.indeterminate = true; });
  }

  /* Reuse page: live tri-state + search; the footer ("Where copies go") is recomputed by the server. */
  App9.register("q10-reuse", function (form) {
    var js = form.querySelector("[data-pk-js]");
    if (js) js.value = "1";
    var footer = form.querySelector("[data-pk-footer]");
    var pending = null, timer = null;
    function refresh() {
      clearTimeout(timer);
      timer = setTimeout(function () {
        if (pending) pending.abort();
        pending = new AbortController();
        var body = new FormData(form);
        body.set("action", "update");
        App9.fetchFragment(form.getAttribute("action"), { method: "POST", body: body, signal: pending.signal }).then(function (html) {
          var next = new DOMParser().parseFromString(html, "text/html").querySelector("[data-pk-footer]");
          if (next && footer) App9.swap(footer, next.innerHTML);
        }).catch(function () {});
      }, 200);
    }
    new Tree(form, { pickName: "pick", onChange: refresh, onSearch: refresh });
    form.addEventListener("change", function (event) {
      if (event.target.name && event.target.name.indexOf("near_") === 0) refresh();
      if (event.target.name === "link_copies") form.querySelector("[name=link_default]") &&
        (form.querySelector("[name=link_default]").value = event.target.checked ? "0" : "1");
    });
  });

  /* Link similar question: the picker opens over the form (fetched with the form's current values). */
  function linkDialog(scope) {
    var dialog = scope.querySelector(".pk-dialog");
    if (!dialog) return;
    var backdrop = scope.querySelector(".pk-backdrop");
    var dict = JSON.parse(dialog.getAttribute("data-pk-i18n") || "{}");
    var lang = document.documentElement.lang || "en";
    var footerText = dialog.querySelector("[data-pk-count]");
    var footerError = dialog.querySelector("[data-pk-bad]");
    var apply = dialog.querySelector("[data-pk-apply]");
    var tree;
    // A ticked question linked to other questions needs "Unlink and link to this question" (yellow warning).
    function relinkState(row, confirmed) {
      var box = row.querySelector("[data-relink-box]");
      if (!box) return;
      box.classList.toggle("is-confirmed", confirmed);
      var input = box.querySelector("input[name=link_relink]");
      if (input) input.disabled = !confirmed;
    }
    function update() {
      var picked = tree.picked();
      var stages = {}, bad = 0, confirm = 0;
      picked.forEach(function (box) {
        var row = box.closest(".pk-row");
        var same = row.querySelector("[data-err=same]");
        var stage = row.getAttribute("data-stage");
        var dup = !row.hasAttribute("data-problem") && stages[stage];
        if (same) same.hidden = !dup;
        row.classList.toggle("has-error", !!dup);
        if (row.hasAttribute("data-problem") || dup) bad += 1;
        else if (row.hasAttribute("data-relink") && !row.querySelector("[data-relink-box].is-confirmed")) confirm += 1;
        if (!row.hasAttribute("data-problem")) stages[stage] = true;
      });
      dialog.querySelectorAll("input[name=link_pick]:not(:checked)").forEach(function (box) {
        var row = box.closest(".pk-row");
        var same = row.querySelector("[data-err=same]");
        if (same) same.hidden = true;
        row.classList.remove("has-error");
        relinkState(row, false);
      });
      if (footerText) footerText.textContent = picked.length ? plural(dict, lang, "selected", picked.length) : dict.none;
      if (footerError) {
        footerError.hidden = !bad && !confirm;
        footerError.classList.toggle("is-warn", !bad && confirm > 0);
        footerError.textContent = bad ? plural(dict, lang, "bad", bad) : confirm ? plural(dict, lang, "confirm", confirm) : "";
      }
      if (apply) {
        apply.disabled = !picked.length || bad > 0 || confirm > 0;
        apply.textContent = picked.length ? plural(dict, lang, "apply", picked.length) : dict.apply_none;
      }
    }
    tree = new Tree(dialog, { pickName: "link_pick", onChange: update });
    // Only the "Unlink and link to this question" buttons — the row itself also carries data-relink.
    dialog.querySelectorAll("button[data-relink]").forEach(function (button) {
      button.addEventListener("click", function (event) {
        event.preventDefault();
        relinkState(button.closest(".pk-row"), true);
        update();
      });
    });
    update();
    function place() {
      if (window.matchMedia("(max-width: 760px)").matches) { window.scrollTo(0, 0); return; }
      dialog.style.top = (window.scrollY + 64) + "px";
      if (backdrop) backdrop.style.height = document.documentElement.scrollHeight + "px";
    }
    place();
    var first = dialog.querySelector("[data-pk-search]");
    if (first) first.focus({ preventScroll: true });
    dialog.addEventListener("keydown", function (event) {
      if (event.key === "Escape") { var cancel = dialog.querySelector("[data-pk-cancel]"); if (cancel) cancel.click(); }
    });
  }

  App9.register("q10-qform", function (form) {
    var host = document.querySelector("[data-pk-host]");
    var scaleEditor = form.querySelector("[data-scale-labels]");
    if (scaleEditor) {
      var scaleRows = scaleEditor.querySelector("[data-scale-label-rows]");
      var scaleCache = {};
      function rememberScaleLabels() {
        scaleRows.querySelectorAll("input[name^=scale_label_]").forEach(function (input) {
          scaleCache[input.name] = input.value;
        });
      }
      function rebuildScaleLabels() {
        rememberScaleLabels();
        var low = Number(form.querySelector("input[name=min]").value);
        var high = Number(form.querySelector("input[name=max]").value);
        scaleRows.innerHTML = "";
        if (!Number.isInteger(low) || !Number.isInteger(high) || high - low + 1 < 2 || high - low + 1 > 10) return;
        for (var point = low; point <= high; point++) {
          var row = document.createElement("div");
          row.className = "q9-scale-label-row";
          row.dataset.scalePoint = String(point);
          var number = document.createElement("strong");
          number.textContent = String(point);
          row.appendChild(number);
          ["fr", "lt", "en"].forEach(function (language) {
            var input = document.createElement("input");
            input.name = "scale_label_" + point + "_" + language;
            input.value = scaleCache[input.name] || "";
            input.maxLength = 500;
            input.placeholder = scaleEditor.dataset.placeholder || "";
            input.setAttribute("aria-label", point + " · " + language.toUpperCase());
            input.addEventListener("input", function () { scaleCache[input.name] = input.value; });
            row.appendChild(input);
          });
          scaleRows.appendChild(row);
        }
      }
      rememberScaleLabels();
      [form.querySelector("input[name=min]"), form.querySelector("input[name=max]")].forEach(function (input) {
        if (input && !input.readOnly) input.addEventListener("input", rebuildScaleLabels);
      });
    }
    function section() { return form.querySelector(".pk-linked"); }
    function post(action, extra) {
      var body = new FormData(form);
      body.set("action", action);
      (extra || []).forEach(function (pair) { body.append(pair[0], pair[1]); });
      return App9.fetchFragment(form.getAttribute("action"), { method: "POST", body: body }).then(function (html) {
        return new DOMParser().parseFromString(html, "text/html");
      });
    }
    function swapSection(doc) {
      var next = doc.querySelector(".pk-linked");
      if (next && section()) { section().replaceWith(next); App9.enhance(next); }
    }
    function closeDialog() { if (host) host.innerHTML = ""; }
    function bindDialog() {
      if (!host) return;
      var cancel = host.querySelector("[data-pk-cancel]");
      if (cancel) cancel.addEventListener("click", function (event) { event.preventDefault(); closeDialog(); });
      var applyBtn = host.querySelector("[data-pk-apply]");
      if (applyBtn) applyBtn.addEventListener("click", function (event) {
        event.preventDefault();
        var picks = Array.prototype.map.call(host.querySelectorAll("input[name=link_pick]:checked:not(:disabled)"),
          function (box) { return ["link_pick", box.value]; }).concat(Array.prototype.map.call(
          host.querySelectorAll("input[name=link_relink]:not(:disabled)"), function (box) { return ["link_relink", box.value]; }));
        post("link_apply", picks).then(function (doc) {
          if (doc.querySelector(".pk-dialog")) { host.innerHTML = ""; host.appendChild(doc.querySelector(".pk-host-inner") || doc.querySelector(".pk-dialog")); bindDialog(); return; }
          swapSection(doc); closeDialog();
        }).catch(function () { applyBtn.form.requestSubmit(applyBtn); });
      });
      host.querySelectorAll("[data-pk-backdrop]").forEach(function (b) { b.addEventListener("click", closeDialog); });
      linkDialog(host);
    }
    form.addEventListener("click", function (event) {
      var open = event.target.closest("[data-pk-open]");
      var unlink = event.target.closest("button[name=unlink]");
      if (open && host) {
        event.preventDefault();
        post("link_open").then(function (doc) {
          var inner = doc.querySelector("[data-pk-host]");
          if (!inner) throw new Error("no picker");
          host.innerHTML = inner.innerHTML;
          bindDialog();
        }).catch(function () { form.requestSubmit(open); });
      } else if (unlink) {
        event.preventDefault();
        post("unlink_row", [["unlink", unlink.value]]).then(swapSection).catch(function () { form.requestSubmit(unlink); });
      }
    });
    if (host && host.querySelector(".pk-dialog")) bindDialog();
  });

  /* Duplicate…: who would be left out in the chosen project (server check), Cancel closes the popover. */
  App9.register("q10-duplicate", function (form) {
    var select = form.querySelector("select[name=project_id]");
    var box = form.querySelector("[data-dup-warning]");
    if (select && box) select.addEventListener("change", function () {
      App9.fetchFragment(form.getAttribute("data-check") + "?project_id=" + encodeURIComponent(select.value))
        .then(function (html) {
          var doc = new DOMParser().parseFromString(html, "text/html");
          var warn = doc.querySelector(".q10-pop-warn");
          box.innerHTML = warn ? warn.outerHTML : "";
        }).catch(function () { box.innerHTML = ""; });
    });
    form.querySelectorAll("[data-close-popup]").forEach(function (link) {
      link.addEventListener("click", function (event) {
        event.preventDefault();
        var details = form.closest("details");
        if (details) details.removeAttribute("open");
      });
    });
  });

  /* Create category: show the field that belongs to the chosen option (existing / new, New group…). */
  App9.register("q10-addcat", function (form) {
    function sync() {
      var choice = form.querySelector("input[name=category_choice]:checked");
      var isNew = !choice || choice.value === "new";
      form.querySelectorAll("[data-when=existing]").forEach(function (el) { el.hidden = isNew; });
      form.querySelectorAll("[data-when=new]").forEach(function (el) { el.hidden = !isNew; });
      var catSelect = form.querySelector("select[name=category_id]");
      var groupSelect = form.querySelector("select[name=group_id]");
      if (groupSelect) {
        var cat = isNew ? "" : (catSelect ? catSelect.value : "");
        Array.prototype.forEach.call(groupSelect.options, function (option) {
          var owner = option.getAttribute("data-category");
          option.hidden = !!owner && owner !== cat;
          option.disabled = option.hidden;
        });
        if (groupSelect.selectedOptions[0] && groupSelect.selectedOptions[0].hidden) groupSelect.value = "";
        var groupName = form.querySelector("[data-group-name]");
        if (groupName) groupName.hidden = groupSelect.value !== "new";
      }
      var submit = form.querySelector("[data-addcat-submit]");
      if (submit) submit.textContent = (isNew || (groupSelect && groupSelect.value === "new")) ?
        submit.getAttribute("data-label-create") : submit.getAttribute("data-label-add");
    }
    form.addEventListener("change", sync);
    sync();
    form.querySelectorAll("[data-close-popup]").forEach(function (link) {
      link.addEventListener("click", function (event) {
        event.preventDefault();
        var details = form.closest("details");
        if (details) details.removeAttribute("open");
      });
    });
  });
}());

(function () {
  "use strict";
  if (!window.App9) return;
  var App9 = window.App9;

  // Round 12: in-place questionnaire name and respondent comment.  Save/Cancel
  // appear once something changed; Escape or Cancel restores the saved texts.
  App9.register("q12-heading", function (form) {
    // Round 14: the Translations block (name_xx / comment_xx) counts too; the read-only row of the current
    // language mirrors the fields above while typing.
    var fields = form.querySelectorAll("input[name^='name'], textarea[name^='comment']");
    form.addEventListener("input", function (event) {
      var source = event.target, mirror = null;
      if (source.name === "name") mirror = form.querySelector("[data-heading-mirror='name']");
      if (source.name === "comment") mirror = form.querySelector("[data-heading-mirror='comment']");
      if (mirror) mirror.value = source.value;
    });
    var comment = form.querySelector("[data-heading-comment]");
    var count = form.querySelector("[data-heading-count]");
    function changed() {
      return Array.prototype.some.call(fields, function (field) { return field.value !== field.defaultValue; });
    }
    function refresh() {
      if (changed() || form.querySelector("[aria-invalid='true']")) form.setAttribute("data-dirty", "");
      else form.removeAttribute("data-dirty");
      if (count && comment) count.textContent = comment.value.length + "/" + (comment.maxLength > 0 ? comment.maxLength : 500);
    }
    form.setAttribute("data-ready", "");
    form.addEventListener("input", refresh);
    form.addEventListener("reset", function () {
      Array.prototype.forEach.call(fields, function (field) { field.removeAttribute("aria-invalid"); });
      window.setTimeout(refresh, 0);
    });
    form.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && changed()) { event.preventDefault(); form.reset(); }
    });
    refresh();
  });
}());
