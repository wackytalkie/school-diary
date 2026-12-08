(function () {
  "use strict";

  function values(question) {
    var controls = question.querySelectorAll("input, textarea, select");
    return Array.prototype.map.call(controls, function (control) {
      if ((control.type === "radio" || control.type === "checkbox") && !control.checked) return "";
      return control.value;
    }).filter(Boolean).join("|");
  }

  function enforceNumberNA(question, changed) {
    var number = question.querySelector('input[type="number"]');
    var na = question.querySelector('input[type="checkbox"][value="na"]');
    if (!number || !na) return;
    if (changed === na && na.checked) number.value = "";
    if (changed === number && number.value) na.checked = false;
  }

  function mark(form) {
    var questions = form.querySelectorAll("[data-question]");
    var count = 0;
    questions.forEach(function (question) {
      var isChanged = values(question) !== (question.dataset.original || "");
      question.classList.toggle("changed", isChanged);
      if (isChanged) count += 1;
      // editing a past submission: "Changed" status and the previous answer (resp-17)
      var state = question.querySelector("[data-state]");
      if (state) state.textContent = isChanged ? state.dataset.changedLabel : state.dataset.base;
      var previous = question.querySelector("[data-previous]");
      if (previous) previous.hidden = !isChanged;
    });
    // The save bar sits outside the form (full width, as in the mockup) and names it.
    var output = form.querySelector("[data-changed-count]") ||
      (form.id ? document.querySelector('[data-changed-count="' + form.id + '"]') : null);
    if (!output) return;
    if (output.dataset.none) {
      output.textContent = count === 0 ? output.dataset.none :
        count === 1 ? output.dataset.one : output.dataset.many.replace("{n}", String(count));
    } else if (count) {
      output.textContent = String(count);
    }
  }

  function install(form) {
    var autosave = form.dataset.autosave === "true";
    var status = document.querySelector("[data-autosave-status]");
    var timer = null;
    var dirty = false;
    var revision = 0;
    // Weekly questionnaires: the "This questionnaire is for" card sits above the form (form="fill-form").
    var periodCard = form.id === "fill-form" ? document.querySelector("[data-period-choice]") : null;
    var saving = false;

    // The draft now belongs to another day or week: the next save and every link of the page start from it.
    function followPeriod(period) {
      if (!periodCard || !period) return;
      var from = form.querySelector('input[name="period_from"]');
      if (from) from.value = period;
      form.setAttribute("action", form.getAttribute("action").replace(/period=[^&#]*/, "period=" + period));
      document.querySelectorAll('.r9-section-nav a[href*="period="]').forEach(function (link) {
        link.setAttribute("href", link.getAttribute("href").replace(/period=[^&#]*/, "period=" + period));
      });
    }

    function periodProblem(message) {
      var output = periodCard && periodCard.querySelector("[data-period-error]");
      if (!output) return;
      output.textContent = message || "";
      output.hidden = !message;
    }

    function statusText(kind, time) {
      if (!status) return;
      var text = status.dataset[kind] || "";
      status.textContent = text.replace("{time}", time || "");
    }

    function payload() {
      var data = new URLSearchParams(new FormData(form));
      data.set("action", "autosave");
      return data;
    }

    function save(leaving) {
      if (!autosave || !dirty) return;
      if (timer) window.clearTimeout(timer);
      timer = null;
      // One save at a time while the period can change: the next one must know where the draft went.
      if (periodCard && saving && !leaving) return;
      saving = true;
      var savingRevision = revision;
      statusText("saving");
      if (leaving) dirty = false;
      // form.action is shadowed by the bar's name="action" buttons (a RadioNodeList): read the attribute.
      window.fetch(form.getAttribute("action"), {
        method: "POST",
        body: payload(),
        credentials: "same-origin",
        keepalive: Boolean(leaving),
        headers: {"Accept": "application/json"}
      }).then(function (response) {
        if (periodCard && response.status === 422) {
          return response.json().then(function (body) {
            if (body.error === "period") periodProblem(body.message);
            throw new Error("autosave refused");
          });
        }
        if (!response.ok) throw new Error("autosave failed");
        return response.json();
      }).then(function (body) {
        saving = false;
        if (savingRevision === revision) dirty = false;
        statusText("saved", body.saved_at || "");
        if (!periodCard) return;
        periodProblem("");
        // body.open: that day or week already had saved answers which this page does not show.  Until they are
        // shown the page keeps its old start, so that its empty fields never clear them.
        if (!body.open) followPeriod(body.period);
        if (dirty) save(false);                       // changed while the previous save was under way
        else if (body.open && !leaving) window.location.assign(body.open);
      }).catch(function () {
        saving = false;
        dirty = true;
        statusText("failed");
      });
    }

    function changed() {
      if (!autosave) return;
      dirty = true;
      revision += 1;
      if (timer) window.clearTimeout(timer);
      timer = window.setTimeout(function () { save(false); }, 2000);
    }

    form.addEventListener("change", function (event) {
      var question = event.target.closest("[data-question]");
      if (question) enforceNumberNA(question, event.target);
      mark(form);
      changed();
    });
    form.addEventListener("input", function (event) {
      var question = event.target.closest("[data-question]");
      if (question) enforceNumberNA(question, event.target);
      var counter = question && event.target.tagName === "TEXTAREA" && question.querySelector("[data-count]");
      if (counter) counter.textContent = event.target.value.length + "/" + counter.dataset.max;
      mark(form);
      changed();
    });
    if (periodCard) {
      periodCard.addEventListener("change", function (event) {
        if (event.target.tagName === "SELECT") {      // picking a day or a week also picks its card
          var radio = event.target.closest(".wk-opt").querySelector('input[type="radio"]');
          if (radio && !radio.disabled) radio.checked = true;
        }
        changed();
        save(false);
      });
    }
    form.addEventListener("submit", function () {
      if (timer) window.clearTimeout(timer);
      dirty = false;
    });
    if (autosave) {
      window.addEventListener("pagehide", function () { save(true); });
      document.addEventListener("visibilitychange", function () {
        if (document.visibilityState === "hidden") save(true);
      });
    }
  }

  if (window.App9) {
    window.App9.register("fill9-form", install);
    window.App9.register("edit-markers", install);
  }
}());
