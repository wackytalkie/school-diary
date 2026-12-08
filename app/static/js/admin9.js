(function () {
  "use strict";
  if (!window.App9) return;
  App9.register("admin9-custom-range", function (form) {
    var picker = form.querySelector("select[name=range]");
    var dates = form.querySelector(".a9-custom-dates");
    if (!picker || !dates) return;
    picker.addEventListener("change", function () {
      dates.hidden = picker.value !== "custom";
      form.classList.toggle("a9-custom-on", picker.value === "custom");
    });
  });
  /* Filter forms apply on change (mockup: no Apply button). Without JS the Apply button stays.
     A custom date range still needs Apply: the dates are typed, not picked in one step. */
  App9.register("admin9-auto-apply", function (form) {
    var picker = form.querySelector("select[name=range]");
    function customRange() { return !!picker && picker.value === "custom"; }
    form.classList.add("a9-auto");
    form.classList.toggle("a9-custom-on", customRange());
    form.querySelectorAll("select").forEach(function (select) {
      select.addEventListener("change", function () {
        if (customRange()) return;
        if (form.requestSubmit) form.requestSubmit(); else form.submit();
      });
    });
  });
  /* Round 10 (sheet 05): "Delete project permanently" becomes available when the typed name matches
     (trimmed, case-insensitive). Without JS the button stays enabled and the server checks the name. */
  App9.register("a10-name-confirm", function (form) {
    var input = form.querySelector("input[name=confirm]");
    var name = form.querySelector("[data-name]");
    var button = form.querySelector("button[type=submit]");
    if (!input || !name || !button) return;
    var wanted = name.textContent.trim().toLowerCase();
    function check() { button.disabled = input.value.trim().toLowerCase() !== wanted; }
    input.addEventListener("input", check);
    check();
  });
  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-copy-value]");
    if (!button) return;
    var value = button.getAttribute("data-copy-value") || "";
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(value);
    } else {
      var input = button.parentElement && button.parentElement.querySelector("input");
      if (input) { input.select(); document.execCommand("copy"); }
    }
  });
}());
