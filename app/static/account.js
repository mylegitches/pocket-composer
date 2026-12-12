// The avatar at the top right and its menu (Profile, Settings, Theme, Help, Sign out), used by the app and the
// website. Who is signed in comes from /auth/me; on the home network nobody signs in, so the menu says so.
(function () {
  var THEMES = [["system", "◐", "System"], ["light", "☀", "Light"], ["dark", "☾", "Dark"]];

  function el(tag, attrs, kids) {
    var e = document.createElement(tag);
    for (var k in attrs || {}) {
      if (k === "text") e.textContent = attrs[k];
      else if (k === "class") e.className = attrs[k];
      else e.setAttribute(k, attrs[k]);
    }
    (kids || []).forEach(function (c) { if (c) e.appendChild(c); });
    return e;
  }

  function initials(me) {
    var name = (me.name || "").trim();
    if (name) {
      var w = name.split(/\s+/);
      return ((w[0][0] || "") + (w.length > 1 ? w[w.length - 1][0] : "")).toUpperCase();
    }
    return me.email ? me.email[0].toUpperCase() : "?";
  }

  // A round avatar: the Google photo when there is one, otherwise initials (or a house on the home network).
  function avatar(me, size) {
    var a = el("span", { class: "avatar" + (size ? " " + size : "") + (me.email ? "" : " home"), "aria-hidden": "true" });
    if (!me.email) { a.textContent = "⌂"; return a; }
    a.textContent = initials(me);
    if (me.picture) {
      var img = el("img", { src: me.picture, alt: "", referrerpolicy: "no-referrer" });
      img.onload = function () { a.textContent = ""; a.appendChild(img); };
    }
    return a;
  }

  function displayName(me) { return me.name || (me.email ? me.email.split("@")[0] : "Home network"); }

  // System / Light / Dark buttons; stays in step with changes made elsewhere (another menu, another tab).
  function themeControl() {
    var seg = el("div", { class: "theme-seg", role: "group", "aria-label": "Theme" });
    THEMES.forEach(function (t) {
      var b = el("button", { type: "button", "data-mode": t[0], title: t[2] + " theme" },
        [el("span", { text: t[1], "aria-hidden": "true" }), el("span", { text: t[2] })]);
      b.addEventListener("click", function (e) { e.stopPropagation(); window.pcTheme.set(t[0]); });
      seg.appendChild(b);
    });
    function sync() {
      var m = window.pcTheme.get();
      seg.querySelectorAll("button").forEach(function (b) { b.setAttribute("aria-pressed", String(b.dataset.mode === m)); });
    }
    window.addEventListener("pc-theme", sync);
    sync();
    return seg;
  }

  // A one-tap switch between light and dark, for the website header before signing in.
  function themeButton() {
    var b = el("button", { type: "button", class: "theme-btn" });
    function sync() {
      var light = window.pcTheme.effective() === "light";
      b.textContent = light ? "☾" : "☀";
      b.title = light ? "Switch to dark theme" : "Switch to light theme";
      b.setAttribute("aria-label", b.title);
    }
    b.addEventListener("click", function () { window.pcTheme.set(window.pcTheme.effective() === "light" ? "dark" : "light"); });
    window.addEventListener("pc-theme", sync);
    sync();
    return b;
  }

  // opts.app: true inside the app (links are hashes there), false on the website (links go to the app at /).
  function mount(host, me, opts) {
    opts = opts || {};
    var base = opts.app ? "" : "/";
    var btn = el("button", { type: "button", class: "acct-btn", "aria-haspopup": "true", "aria-expanded": "false",
      "aria-label": "Account: " + displayName(me), title: me.email || "Home network" },
      [avatar(me), el("span", { class: "caret", text: "▾", "aria-hidden": "true" })]);
    var who = el("div", { class: "acct-who" }, [avatar(me, "lg"), el("div", {}, [
      el("b", { text: displayName(me) }),
      el("span", { text: me.email || "No sign-in needed at home" })])]);
    function item(href, icon, label, cls) {
      return el("a", { class: "acct-item" + (cls ? " " + cls : ""), href: href, role: "menuitem" },
        [el("span", { class: "ic", text: icon, "aria-hidden": "true" }), el("span", { text: label })]);
    }
    var kids = [who];
    if (!opts.app) kids.push(item("/", "♫", "Open app"));
    kids.push(item(base + "#:profile", "👤", "Profile"), item(base + "#:settings", "⚙", "Settings"),
      el("div", { class: "acct-row" }, [el("span", { text: "Theme" }), themeControl()]),
      item("/docs", "?", "Help & docs"), el("hr", { class: "acct-sep" }));
    if (me.email) kids.push(item("/auth/logout", "⎋", "Sign out", "danger"));
    else kids.push(el("p", { class: "acct-note", text: "You're on the home network, so no sign-in is needed. " +
      "From the internet, PocketComposer asks for a Google sign-in." }));
    var menu = el("div", { class: "acct-menu", role: "menu", hidden: "" }, kids);

    function open(show) {
      menu.hidden = !show;
      btn.setAttribute("aria-expanded", String(show));
      if (show) { var first = menu.querySelector("a,button"); if (first) first.focus(); }
    }
    btn.addEventListener("click", function (e) { e.stopPropagation(); open(menu.hidden); });
    document.addEventListener("click", function (e) { if (!menu.hidden && !menu.contains(e.target)) open(false); });
    menu.addEventListener("click", function (e) { if (e.target.closest("a")) open(false); });
    window.addEventListener("hashchange", function () { open(false); });
    document.addEventListener("keydown", function (e) {
      if (menu.hidden) return;
      if (e.key === "Escape") { open(false); btn.focus(); return; }
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      var items = Array.prototype.slice.call(menu.querySelectorAll("a,button"));
      var i = items.indexOf(document.activeElement);
      items[(i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length].focus();
      e.preventDefault();
    });
    host.replaceChildren(el("div", { class: "acct" }, [btn, menu]));
  }

  window.pcAccount = { mount: mount, avatar: avatar, themeControl: themeControl, themeButton: themeButton,
    displayName: displayName };
})();
