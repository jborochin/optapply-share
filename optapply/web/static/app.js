// optapply: the few behaviours HTMX doesn't cover. Event delegation only, so boosted page swaps need no re-binding.
(function () {
  "use strict";
  var root = document.documentElement;
  var toastTimer = null;

  // Screenshot viewer: a tapped screenshot opens over the dashboard at full width; a long page scrolls inside
  // it, with a scroll bar of its own (phones hide the native one) that can be dragged or tapped.
  function el(id) { return document.getElementById(id); }
  function syncRail() {
    var v = el("viewer"), sc = el("viewer-scroll"), rail = el("viewer-rail"), knob = el("viewer-knob");
    if (!v || !v.open) return;
    var h = sc.scrollHeight, c = sc.clientHeight, long = h > c + 1;
    v.classList.toggle("long", long);
    rail.hidden = !long;
    el("viewer-pos").textContent = long ? Math.round(100 * sc.scrollTop / (h - c)) + "%" : "";
    if (!long) return;
    var th = rail.clientHeight, kh = Math.max(40, th * c / h);
    knob.style.height = kh + "px";
    knob.style.transform = "translateY(" + ((th - kh) * sc.scrollTop / (h - c)) + "px)";
  }
  function railTo(e) {
    var sc = el("viewer-scroll"), r = el("viewer-rail").getBoundingClientRect(), kh = el("viewer-knob").offsetHeight;
    var at = (e.clientY - r.top - kh / 2) / Math.max(1, r.height - kh);
    sc.scrollTop = Math.max(0, Math.min(1, at)) * (sc.scrollHeight - sc.clientHeight);
  }
  var dragging = false;
  document.addEventListener("pointerdown", function (e) {
    var rail = e.target.closest && e.target.closest("#viewer-rail");
    if (!rail) return;
    dragging = true;
    rail.classList.add("dragging");
    rail.setPointerCapture(e.pointerId);
    railTo(e);
    e.preventDefault();
  });
  document.addEventListener("pointermove", function (e) { if (dragging) railTo(e); });
  function stopDrag() { dragging = false; var r = el("viewer-rail"); if (r) r.classList.remove("dragging"); }
  document.addEventListener("pointerup", stopDrag);
  document.addEventListener("pointercancel", stopDrag);
  // scroll and load don't bubble, but they do pass the document on the way down
  document.addEventListener("scroll", function (e) { if (e.target.id === "viewer-scroll") syncRail(); }, true);
  document.addEventListener("load", function (e) {
    if (e.target.id !== "viewer-img") return;
    el("viewer-wait").hidden = true;
    syncRail();
  }, true);
  document.addEventListener("error", function (e) {
    if (e.target.id !== "viewer-img" || !e.target.getAttribute("src")) return;
    el("viewer-wait").hidden = true;
    el("viewer-error").hidden = false;
    e.target.removeAttribute("src");
  }, true);
  window.addEventListener("resize", syncRail);

  // Say what a button did on the button itself: toasts are hidden behind the open viewer
  function flash(node, text) {
    if (!node.dataset.label) node.dataset.label = node.textContent;
    node.textContent = text;
    clearTimeout(node.flashTimer);
    node.flashTimer = setTimeout(function () { node.textContent = node.dataset.label; }, 1800);
  }

  document.addEventListener("click", function (e) {
    var shot = e.target.closest("[data-shot]");
    var v = el("viewer");
    if (shot && v && v.showModal) {
      e.preventDefault();
      var img = el("viewer-img");
      el("viewer-title").textContent = shot.dataset.shot || "Screenshot";
      img.alt = shot.dataset.shot || "Screenshot";
      // A PDF shows as an image of its pages (data-src); the link itself still opens the file
      var file = el("viewer-file");
      file.hidden = !shot.dataset.src;
      file.href = shot.getAttribute("href");
      // Every resume has the same file name, so say which folder this one is in
      el("viewer-path").hidden = !shot.dataset.path;
      el("viewer-path-text").textContent = shot.dataset.path || "";
      el("viewer-reveal").hidden = !shot.dataset.reveal;
      el("viewer-reveal").dataset.url = shot.dataset.reveal || "";
      el("viewer-error").hidden = true;
      el("viewer-wait").hidden = !shot.dataset.src;
      img.removeAttribute("src");
      img.src = shot.dataset.src || shot.getAttribute("href");
      el("viewer-scroll").scrollTop = 0;
      v.classList.remove("zoom");
      v.showModal();
      el("viewer-scroll").focus({ preventScroll: true });
      syncRail();
      return;
    }
    if (v && v.open && (e.target.closest("[data-viewer-close]") || e.target === v)) { v.close(); return; }
    var copyText = e.target.closest("[data-copy]");
    if (copyText) {  // a plain value (the phone address) to the clipboard
      var val = copyText.dataset.copy;
      var viaSelection = function () {
        var box = document.createElement("textarea");
        box.value = val; document.body.appendChild(box); box.select();
        var ok = document.execCommand("copy");
        box.remove();
        flash(copyText, ok ? "Copied" : "Copy it by hand");
      };
      if (navigator.clipboard) navigator.clipboard.writeText(val).then(function () { flash(copyText, "Copied"); }, viaSelection);
      else viaSelection();
      return;
    }
    var copy = e.target.closest("[data-copy-path]");
    if (copy) {
      var text = el("viewer-path-text");
      var range = document.createRange();
      range.selectNodeContents(text);
      var byHand = function () {  // no clipboard permission: copy the selection, or leave it selected for Ctrl+C
        var sel = window.getSelection();
        sel.removeAllRanges();
        sel.addRange(range);
        flash(copy, document.execCommand("copy") ? "Copied" : "Press Ctrl+C");
      };
      if (navigator.clipboard) navigator.clipboard.writeText(text.textContent).then(function () { flash(copy, "Copied"); }, byHand);
      else byHand();
      return;
    }
    var reveal = e.target.closest("[data-reveal-file]");
    if (reveal) {
      fetch(reveal.dataset.url, { method: "POST" }).then(function (r) {
        flash(reveal.querySelector("span"), r.ok ? "Opened" : "Couldn't open");
      }, function () { flash(reveal.querySelector("span"), "Couldn't open"); });
      return;
    }
    if (e.target.id === "viewer-img") {  // tap: twice the width (readable on a phone) or back to fitting it
      var sc = el("viewer-scroll"), at = sc.scrollTop / Math.max(1, sc.scrollHeight);
      v.classList.toggle("zoom");
      sc.scrollTop = at * sc.scrollHeight;
      syncRail();
      return;
    }

    var t = e.target.closest("[data-theme-toggle]");
    if (t) {
      var next = root.dataset.theme === "light" ? "dark" : "light";
      root.dataset.theme = next;
      try { localStorage.setItem("optapply-theme", next); } catch (err) { /* private mode */ }
      var meta = document.querySelector('meta[name="theme-color"]');
      if (meta) meta.content = next === "light" ? "#f3f3ef" : "#0f0f0f";
      return;
    }

    var f = e.target.closest("[data-filter]");
    if (f) {
      var bar = f.closest("[data-filter-group]");
      var table = document.querySelector('[data-filter-target="' + bar.dataset.filterGroup + '"]');
      bar.querySelectorAll("[data-filter]").forEach(function (b) {
        var on = b === f;
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      });
      // "now" items (an emailed code) stay visible under every filter: they expire in minutes.
      if (table) table.querySelectorAll("[data-group]").forEach(function (row) {
        var g = row.dataset.group;
        row.hidden = f.dataset.filter !== "all" && g !== f.dataset.filter && g !== "now";
      });
      return;
    }

    var ed = e.target.closest("[data-edit]");
    if (ed) {  // show or hide one answer's retype form on the approval page
      var box = document.getElementById(ed.dataset.edit);
      if (box) {
        box.hidden = !box.hidden;
        document.querySelectorAll('[data-edit="' + ed.dataset.edit + '"][aria-expanded]').forEach(function (b) {
          b.setAttribute("aria-expanded", box.hidden ? "false" : "true");
        });
        if (!box.hidden) { var f = box.querySelector("input:not([type=hidden]), select, textarea"); if (f) f.focus(); }
      }
      return;
    }
    if (e.target.closest("[data-refresh]")) {
      e.target.closest("[data-refresh]").classList.add("is-spinning");
      location.reload();
      return;
    }
    // A table row opens its row link wherever it's tapped (but a link or control in it does its own thing)
    var row = e.target.closest("tr");
    if (row && !e.target.closest("a, button, input, select, textarea, label")) {
      var link = row.querySelector(".row-link");
      if (link) { link.click(); return; }
    }

    var p = e.target.closest("[data-days]");
    if (p) {
      var form = p.closest("form");
      var want = p.dataset.days.split(",");
      form.querySelectorAll('input[name="days"]').forEach(function (box) { box.checked = want.indexOf(box.value) !== -1; });
    }
  });

  // Toasts: shown when a POST answers into #toast, gone after 4 seconds.
  document.addEventListener("htmx:afterSwap", function (e) {
    var el = e.detail.target;
    if (!el || el.id !== "toast") return;
    el.classList.remove("out");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () {
      el.classList.add("out");
      setTimeout(function () { el.innerHTML = ""; el.classList.remove("out"); }, 200);
    }, 4000);
  });

  // After a boosted navigation, move focus to the page so screen readers and the keyboard start there.
  document.addEventListener("htmx:afterSettle", function (e) {
    if (e.detail.boosted) {
      var main = document.getElementById("main");
      if (main) main.focus({ preventScroll: true });
    }
  });

  // A request that fails (the app was closed, the PC slept) says so instead of doing nothing.
  document.addEventListener("htmx:sendError", function () {
    var el = document.getElementById("toast");
    if (el) { el.innerHTML = '<p class="error">Couldn’t reach optapply. Is it still running?</p>'; }
  });
})();
