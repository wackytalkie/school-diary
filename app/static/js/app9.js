(function () {
  "use strict";

  var modules = Object.create(null);
  var enhanced = new WeakMap();

  function enhance(root) {
    var scope = root || document;
    var nodes = [];
    if (scope.nodeType === 1 && scope.matches("[data-enhance]")) nodes.push(scope);
    scope.querySelectorAll("[data-enhance]").forEach(function (node) { nodes.push(node); });
    nodes.forEach(function (node) {
      var names = (node.getAttribute("data-enhance") || "").split(/\s+/).filter(Boolean);
      var done = enhanced.get(node) || Object.create(null);
      names.forEach(function (name) {
        if (!done[name] && modules[name]) {
          modules[name](node, App9);
          done[name] = true;
        }
      });
      enhanced.set(node, done);
    });
  }

  function register(name, fn) {
    if (!name || typeof fn !== "function") throw new TypeError("App9.register needs a name and function");
    modules[name] = fn;
    if (document.readyState !== "loading") enhance(document);
  }

  function sameOrigin(url) {
    var resolved = new URL(url, window.location.href);
    if (resolved.origin !== window.location.origin) throw new TypeError("App9 only fetches same-origin URLs");
    return resolved;
  }

  function fetchFragment(url, opts) {
    opts = opts || {};
    var form = opts.form || (opts instanceof HTMLFormElement ? opts : null);
    var method = String(opts.method || (form && form.method) || "GET").toUpperCase();
    var target = sameOrigin(url || (form && form.action) || window.location.href);
    var headers = new Headers(opts.headers || {});
    headers.set("X-App9-Fragment", "1");
    var body = opts.body;
    if (form && body === undefined) body = new FormData(form);
    if (method === "GET" && body instanceof FormData) {
      body.forEach(function (value, key) { target.searchParams.append(key, value); });
      body = undefined;
    }
    return window.fetch(target.href, {
      method: method,
      headers: headers,
      body: method === "GET" || method === "HEAD" ? undefined : body,
      credentials: "same-origin",
      signal: opts.signal
    }).then(function (response) {
      if (!response.ok) throw new Error("Fragment request failed: " + response.status);
      return response.text();
    });
  }

  function focusKey(node) {
    if (!node) return null;
    if (node.id) return { kind: "id", value: node.id };
    if (node.getAttribute("name")) return { kind: "name", value: node.getAttribute("name") };
    return null;
  }

  function swap(target, html) {
    if (typeof target === "string") target = document.querySelector(target);
    if (!target) throw new TypeError("App9.swap target was not found");
    var key = target.contains(document.activeElement) ? focusKey(document.activeElement) : null;
    target.innerHTML = html;
    enhance(target);
    if (key) {
      var candidates = target.querySelectorAll(key.kind === "id" ? "[id]" : "[name]");
      Array.prototype.some.call(candidates, function (node) {
        if (node.getAttribute(key.kind) === key.value) {
          node.focus({ preventScroll: true });
          return true;
        }
        return false;
      });
    }
    return target;
  }

  var App9 = window.App9 = { register: register, enhance: enhance,
    fetchFragment: fetchFragment, swap: swap };

  document.addEventListener("click", function (event) {
    document.querySelectorAll("details[name='popup'][open]").forEach(function (popup) {
      if (!popup.contains(event.target)) popup.removeAttribute("open");
    });
  });
  /* Fix10: truncated breadcrumb links end right after their "…" (CSS ellipsis keeps the box width and
     leaves a gap before "›"). The full name stays in the title attribute. Runs on every page. */
  function fitCrumbs() {
    document.querySelectorAll(".a9-crumbs a, .r9-crumbs a, .crumbs a").forEach(function (link) {
      if (!link.dataset.full) link.dataset.full = link.textContent;
      var full = link.dataset.full;
      link.textContent = full;
      link.style.maxWidth = "";
      link.style.flex = "";
      if (link.scrollWidth <= link.clientWidth + 1) return;
      var limit = link.clientWidth;
      link.title = full;
      link.style.maxWidth = "none";
      link.style.flex = "none";
      var cut = full.length;
      while (cut > 1 && link.getBoundingClientRect().width > limit) {
        cut -= 1;
        link.textContent = full.slice(0, cut).replace(/[\s\u2014\u2013-]+$/, "") + "\u2026";
      }
    });
  }
  document.addEventListener("DOMContentLoaded", fitCrumbs);
  window.addEventListener("resize", function () {
    window.clearTimeout(fitCrumbs.timer);
    fitCrumbs.timer = window.setTimeout(fitCrumbs, 150);
  });

  /* Fix10 A2: a wide table in a horizontal scroller shows a fade where more columns are hidden. */
  register("scroll-hint", function (box) {
    function edges() {
      box.classList.toggle("has-more", box.scrollLeft + box.clientWidth < box.scrollWidth - 1);
      box.classList.toggle("has-less", box.scrollLeft > 1);
    }
    box.addEventListener("scroll", edges, { passive: true });
    window.addEventListener("resize", edges);
    edges();
  });
  /* Fix10: a tab row that scrolls sideways on mobile keeps the current tab fully visible. */
  register("nav7-scroll", function (row) {
    function edges() {
      row.classList.toggle("nav7-more", row.scrollLeft + row.clientWidth < row.scrollWidth - 1);
      row.classList.toggle("nav7-less", row.scrollLeft > 1);
    }
    row.addEventListener("scroll", edges, { passive: true });
    window.addEventListener("resize", edges);
    var current = row.querySelector("[aria-current='page']");
    if (!current || row.scrollWidth <= row.clientWidth) { edges(); return; }
    var left = current.offsetLeft - row.offsetLeft;
    var right = left + current.offsetWidth;
    if (left < row.scrollLeft || right > row.scrollLeft + row.clientWidth) {
      row.scrollLeft = Math.max(0, right - row.clientWidth + 16);
    }
    edges();
  });
  document.addEventListener("DOMContentLoaded", function () { enhance(document); });
}());
