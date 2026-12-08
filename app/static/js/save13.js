/* Round 13: Save without a jump.
   - Before a form is posted, remember where the page was scrolled; when the same page comes back with the green
     "Saved at" toast, return to that place (a Save reloads the page).
   - When the form comes back with the red "Not saved" banner, bring the first marked field into view.
   - The green toast floats over the page (CSS) and fades out by itself after a few seconds. */
(function () {
  "use strict";
  // Round 14: loaded twice on a page with the toast (early, at the end of the body; and deferred) — run once.
  if (window.__save13) return;
  window.__save13 = true;
  var KEY = "save13.scroll";
  var here = function () { return location.pathname + location.search; };

  document.addEventListener("submit", function (event) {
    var form = event.target;
    if (!(form instanceof HTMLFormElement) || (form.getAttribute("method") || "").toLowerCase() !== "post") return;
    try { sessionStorage.setItem(KEY, JSON.stringify({ page: here(), y: window.scrollY, at: Date.now() })); } catch (e) { /* no storage */ }
  }, true);

  function restore() {
    var saved = null;
    try { saved = JSON.parse(sessionStorage.getItem(KEY) || "null"); sessionStorage.removeItem(KEY); } catch (e) { saved = null; }
    if (document.querySelector(".save-flash.alert.danger")) {
      var field = document.querySelector('[aria-invalid="true"], .sec-error, p.error, .error[role="alert"]');
      if (field) field.scrollIntoView({ block: "center" });
      return;
    }
    if (saved && document.querySelector(".a10-toast.save-flash") && saved.page === here() && Date.now() - saved.at < 60000) {
      window.scrollTo(0, saved.y);
      // The deferred scripts still enhance a few fields: the page shrinks for a moment and the browser cuts the
      // scroll short. Put it back once they ran (and after load) — unless the person has moved the page meanwhile.
      var moved = false;
      ["wheel", "touchstart", "keydown", "mousedown"].forEach(function (name) {
        window.addEventListener(name, function () { moved = true; }, { once: true, passive: true });
      });
      var again = function () { if (!moved && window.scrollY !== saved.y) window.scrollTo(0, saved.y); };
      document.addEventListener("DOMContentLoaded", again);
      window.addEventListener("load", again);
    }
  }

  function fade() {
    var toast = document.querySelector(".a10-toast.save-flash");
    if (!toast) return;
    var hide = function () { toast.classList.add("is-hidden"); };
    toast.addEventListener("click", hide);
    window.setTimeout(hide, 4000);
  }

  // Restore right away: this deferred script runs once the page is parsed and before Chrome's first paint of the
  // new page (paint holding), so the page appears already at its place. Waiting for "load" painted it at the top
  // first (round 14: "the screen still twitches").
  restore();
  if (document.readyState === "complete") fade(); else window.addEventListener("load", fade);
})();
