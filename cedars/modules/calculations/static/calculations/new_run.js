// New run: when files are chosen, the form is sent with XMLHttpRequest so the page can show how much of the upload has gone (a large
// job zip takes a while). Without scripts, or without XMLHttpRequest upload events, the form posts as it always does. The pressed button
// is sent too ("Check the inputs only" is a submit button with a name). Progress is shown in text and a <progress> element, and spoken
// through window.cedarsAnnounce at each quarter. The buttons are never disabled (a disabled focused control loses the focus): a second
// press while sending is ignored and the buttons say so with aria-disabled.
(function () {
  "use strict";
  var form = document.querySelector("form[data-upload-progress]");
  var box = document.getElementById("upload-progress");
  if (!form || !box || !window.FormData || !window.XMLHttpRequest) return;
  var bar = box.querySelector("progress");
  var text = box.querySelector("[data-upload-text]");
  var sending = false;

  function hasFile() {
    return Array.prototype.some.call(form.querySelectorAll("input[type=file]"), function (i) { return i.files && i.files.length; });
  }
  function buttons(on) {
    Array.prototype.forEach.call(form.querySelectorAll("button[type=submit]"), function (b) {
      if (on) b.setAttribute("aria-disabled", "true"); else b.removeAttribute("aria-disabled");
    });
  }
  function say(t) {
    text.textContent = t;
    if (window.cedarsAnnounce) window.cedarsAnnounce(t);
  }

  form.addEventListener("submit", function (e) {
    if (sending) { e.preventDefault(); return; }
    if (!hasFile()) return; // nothing to upload: the plain post is quick
    e.preventDefault();
    var data = new FormData(form);
    var by = e.submitter;
    if (by && by.name && !data.has(by.name)) data.append(by.name, by.value);
    var xhr = new XMLHttpRequest();
    xhr.open("POST", form.getAttribute("action") || window.location.href);
    xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
    var said = -1;
    xhr.upload.addEventListener("progress", function (ev) {
      if (!ev.lengthComputable) return;
      var pct = Math.floor((100 * ev.loaded) / ev.total);
      bar.value = pct;
      bar.textContent = pct + "%";
      var quarter = Math.floor(pct / 25);
      text.textContent = "Uploading: " + pct + "% sent.";
      if (quarter !== said) { said = quarter; if (window.cedarsAnnounce) window.cedarsAnnounce("Uploading: " + pct + "% sent."); }
      if (pct >= 100) say("Uploaded. Checking the job and queuing the run…");
    });
    xhr.addEventListener("load", function () {
      // a queued run redirects to its page; anything else (the form with its errors) is shown as the server sent it
      var to = xhr.responseURL;
      if (to && to.split("#")[0] !== window.location.href.split("#")[0]) { window.location.assign(to); return; }
      document.open();
      document.write(xhr.responseText);
      document.close();
    });
    xhr.addEventListener("error", function () {
      sending = false;
      buttons(false);
      box.hidden = false;
      say("The upload did not go through (the connection dropped). Nothing was queued; press Start the run to try again.");
    });
    sending = true;
    buttons(true);
    box.hidden = false;
    bar.value = 0;
    say("Uploading: 0% sent.");
    xhr.send(data);
  });
})();

// New run's run purpose and Basic / Advanced switch (Jake, 2026-12-12). Choosing a purpose fills in the settings it sets; changing one of
// them makes the run Custom, and "This run will use" says so and names what changed. The switch shows or hides Advanced at once and keeps
// the choice for next time. Without scripts the server does all of this when the form is sent (the switch is a submit button).
(function () {
  "use strict";
  var form = document.getElementById("new-run-form");
  var data = document.getElementById("run-purposes");
  if (!form || !data) return;
  var cfg = JSON.parse(data.textContent);
  var purposes = cfg.purposes || {};
  var fields = cfg.fields || [];
  var labels = cfg.labels || {};
  var select = form.elements.purpose;
  var shown = form.elements.purpose_shown;
  var advanced = document.getElementById("advanced");
  var modeInput = form.elements.mode;

  function say(t) { if (window.cedarsAnnounce) window.cedarsAnnounce(t); }
  function el(name) { return form.elements[name]; }
  function text(v) {
    if (v === null || v === undefined || v === false || v === "") return "";
    if (v === true) return "on";
    var n = Number(v);
    return isNaN(n) || String(v).trim() === "" ? String(v) : String(n);
  }
  function value(name) {
    var e = el(name);
    if (!e) return "";
    if (e.type === "checkbox") return e.checked ? "on" : "";
    return text(e.value);
  }
  function setValue(name, v) {
    var e = el(name);
    if (!e) return;
    if (e.type === "checkbox") e.checked = !!v; else e.value = v === null || v === undefined ? "" : String(v);
  }
  function optionText(name) {
    var e = el(name);
    if (!e) return "";
    if (e.tagName === "SELECT") return e.selectedIndex >= 0 ? e.options[e.selectedIndex].text : "";
    return e.value;
  }
  function ownSet() {
    var b = el("cost_test_build"), f = el("cost_tests_file");
    return !!((b && b.value) || (f && f.files && f.files.length));
  }
  function changed(key) {
    var p = purposes[key];
    if (!p) return [];
    var out = fields.filter(function (f) { return value(f) !== text(p.values[f]); });
    if (ownSet() && out.indexOf("cost_test_set") < 0) out.push("cost_test_set");
    return out;
  }
  function refresh() {
    var key = select ? select.value : "";
    var p = purposes[key];
    var ch = changed(key);
    var custom = !p || ch.length > 0;
    var name = document.getElementById("uses-name");
    name.textContent = !p ? "Custom" : ch.length ? "Custom (from " + p.name + ")" : p.name + " (version " + p.version + ")";
    name.className = custom ? "custom" : "";
    var statewide = "Not allocated";
    if (value("allocate_statewide")) {
      statewide = "Allocated to the IOUs, " + (value("allocation_version") ? optionText("allocation_version") : "newest confirmed factors for the job's year");
    }
    var rows = [
      optionText("engine"),
      optionText("acc_version"),
      optionText("market_effects"),
      value("base_year") || "The earliest claim year in the job",
      optionText("filing_validation"),
      ownSet() ? "Your own set" : optionText("cost_test_set"),
      statewide,
    ];
    rows.forEach(function (t, i) {
      var dd = document.querySelector('#uses-rows [data-uses="' + i + '"]');
      if (dd) dd.textContent = t;
    });
    var foot = document.getElementById("uses-foot");
    foot.textContent = ch.length && p
      ? "Changed from the purpose: " + ch.map(function (f) { return labels[f] || f; }).join("; ") + "."
      : custom ? "Each setting is yours to choose under Advanced." : "Change any of these under Advanced; the run then becomes Custom.";
    return { custom: custom, changed: ch, name: name.textContent };
  }

  if (select) {
    select.addEventListener("change", function () {
      var p = purposes[select.value];
      if (p) {
        fields.forEach(function (f) { setValue(f, p.values[f]); });
        if (shown) shown.value = select.value;
        refresh();
        say("Settings filled in from " + p.name + ".");
      } else {
        if (shown) shown.value = "";
        refresh();
        say("Custom: choose each setting under Advanced.");
      }
    });
  }
  var lastCustom = refresh().custom;
  form.addEventListener("change", function (e) {
    if (e.target === select) return;
    var r = refresh();
    if (r.custom !== lastCustom && purposes[select && select.value]) say(r.custom ? "The run is now " + r.name + "." : "The run uses " + r.name + " again.");
    lastCustom = r.custom;
  });

  // the switch: shown or hidden here, saved for next time; the server's own switch stays for pages without scripts
  var buttons = document.querySelectorAll('#modebar button[name="switch"]');
  Array.prototype.forEach.call(buttons, function (b) {
    b.addEventListener("click", function (e) {
      e.preventDefault();
      var mode = b.value;
      Array.prototype.forEach.call(buttons, function (o) { o.setAttribute("aria-pressed", o === b ? "true" : "false"); });
      advanced.hidden = mode !== "advanced";
      if (modeInput) modeInput.value = mode;
      say(mode === "advanced" ? "Advanced: every setting is shown." : "Basic: the run purpose sets everything else.");
      var body = new FormData();
      body.append("mode", mode);
      body.append("csrfmiddlewaretoken", form.elements.csrfmiddlewaretoken.value);
      if (window.fetch) fetch(form.getAttribute("data-mode-url"), { method: "POST", body: body, credentials: "same-origin" }).catch(function () {});
    });
  });
})();
