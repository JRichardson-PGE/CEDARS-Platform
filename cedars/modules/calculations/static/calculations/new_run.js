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
  // the filing checks a purpose offers: its own kind's or none; Custom and an analysis purpose every one (the server refuses the rest)
  var checksSelect = el("filing_validation");
  var allChecks = checksSelect ? Array.prototype.map.call(checksSelect.options, function (o) { return [o.value, o.text]; }) : [];
  function fitChecks(key) {
    if (!checksSelect) return;
    var p = purposes[key];
    var keep = p ? p.checks : null;
    var current = checksSelect.value;
    while (checksSelect.options.length) checksSelect.remove(0);
    allChecks.forEach(function (c) {
      if (!keep || keep.indexOf(c[0]) >= 0) checksSelect.add(new Option(c[1], c[0]));
    });
    checksSelect.value = keep && keep.indexOf(current) < 0 ? "" : current;
  }
  function ownSet() {
    var b = el("cost_test_build");
    return !!(b && b.value);
  }
  function ratesDraft() {
    var box = document.getElementById("id_rates_draft");
    return !!(box && box.checked);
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
      ratesDraft() ? "Your utility's newest draft; the other utilities' published rates" : "Each utility's published rates for the run's ACC",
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
      fitChecks(select.value);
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
  fitChecks(select ? select.value : "");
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

// What the chosen job zip holds (Jake, 2026-12-12), read in the browser from the zip's own list of files (its central directory; only
// the end of the file is read, and RunOptions when the browser can unzip it), and named as the platform will read it: a file it does not
// take is marked, with the nearest name it does take. Nothing is sent. Without scripts, or for a file that is not a zip, the same checks
// run when the form is sent.
(function () {
  "use strict";
  var input = document.getElementById("id_job");
  var box = document.getElementById("zip-contents");
  var data = document.getElementById("zip-names");
  if (!input || !box || !data || !window.DataView || !window.Blob || !Blob.prototype.arrayBuffer) return;
  var cfg = JSON.parse(data.textContent);
  var summary = document.getElementById("zip-summary");
  var list = box.querySelector(".zip-list");

  function say(t) { if (window.cedarsAnnounce) window.cedarsAnnounce(t); }
  function stem(name) {
    var base = name.replace(/\\/g, "/").split("/").pop();
    var dot = base.lastIndexOf(".");
    var s = (dot > 0 ? base.slice(0, dot) : base).replace(/[\s_\-]/g, "").toLowerCase();
    return s.indexOf("template") === 0 ? s.slice(8) : s;
  }
  function suffix(name) { var m = /\.[^./\\]+$/.exec(name); return m ? m[0].toLowerCase() : ""; }
  function distance(a, b) {
    var d = [], i, j;
    for (i = 0; i <= a.length; i++) d[i] = [i];
    for (j = 0; j <= b.length; j++) d[0][j] = j;
    for (i = 1; i <= a.length; i++) for (j = 1; j <= b.length; j++)
      d[i][j] = Math.min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
    return d[a.length][b.length];
  }
  function nearest(name) {
    var s = stem(name), best = null, score = 0;
    Object.keys(cfg.known).forEach(function (k) {
      var r = 1 - distance(s, k) / Math.max(s.length, k.length, 1);
      if (r > score) { score = r; best = k; }
    });
    return score >= 0.75 ? cfg.known[best] : "";
  }
  function skipped(name) {
    var parts = name.split("/"), base = parts[parts.length - 1];
    return parts.indexOf("__MACOSX") >= 0 || base.charAt(0) === "." || cfg.skipped.indexOf(base.toLowerCase()) >= 0;
  }
  function what(name) {
    var s = stem(name), sx = suffix(name);
    if (cfg.labels[s] && cfg.suffixes[s].indexOf(sx) >= 0) return s;
    if (/outputs$/.test(s) && (sx === ".csv" || sx === ".txt")) return "cetoutputs";
    return null;
  }

  function u16(v, at) { return v.getUint16(at, true); }
  function u32(v, at) { return v.getUint32(at, true); }
  function entries(file) {
    var tail = Math.min(file.size, 65557);
    return file.slice(file.size - tail).arrayBuffer().then(function (buf) {
      var v = new DataView(buf), at = -1, i;
      for (i = buf.byteLength - 22; i >= 0; i--) if (u32(v, i) === 0x06054b50) { at = i; break; }
      if (at < 0) return null;
      var size = u32(v, at + 12), offset = u32(v, at + 16);
      if ((offset === 0xffffffff || size === 0xffffffff) && at >= 20 && u32(v, at - 20) === 0x07064b50) {
        var z64 = Number(v.getBigUint64(at - 12, true));
        return file.slice(z64, z64 + 56).arrayBuffer().then(function (b) {
          var w = new DataView(b);
          return directory(file, Number(w.getBigUint64(48, true)), Number(w.getBigUint64(40, true)));
        });
      }
      return directory(file, offset, size);
    });
  }
  function directory(file, offset, size) {
    return file.slice(offset, offset + size).arrayBuffer().then(function (buf) {
      var v = new DataView(buf), out = [], at = 0, dec = new TextDecoder();
      while (at + 46 <= buf.byteLength && u32(v, at) === 0x02014b50) {
        var n = u16(v, at + 28), e = u16(v, at + 30), c = u16(v, at + 32);
        out.push({
          name: dec.decode(new Uint8Array(buf, at + 46, n)),
          method: u16(v, at + 10),
          flags: u16(v, at + 8),
          packed: u32(v, at + 20),
          header: u32(v, at + 42),
        });
        at += 46 + n + e + c;
      }
      return out;
    });
  }
  function readOptions(file, entry) {
    if (entry.flags & 1 || entry.packed > (1 << 20)) return Promise.resolve(null);
    if (entry.method !== 0 && !(entry.method === 8 && window.DecompressionStream)) return Promise.resolve(null);
    return file.slice(entry.header, entry.header + 30).arrayBuffer().then(function (b) {
      var v = new DataView(b), start = entry.header + 30 + u16(v, 26) + u16(v, 28);
      var raw = file.slice(start, start + entry.packed);
      var stream = entry.method === 8 ? raw.stream().pipeThrough(new DecompressionStream("deflate-raw")) : raw.stream();
      return new Response(stream).text();
    }).then(function (text) {
      var rows = text.replace(/^﻿/, "").split(/\r?\n/).map(function (l) { return l.split(l.indexOf("|") >= 0 ? "|" : ","); });
      return rows.filter(function (r, i) { return r[0] && r[0].trim() && !(i === 0 && r[0].trim().toLowerCase() === "setting"); })
        .map(function (r) { return r[0].trim() + " = " + (r[1] || "").trim(); });
    }).catch(function () { return null; });
  }

  function item(name, text, cls) {
    var li = document.createElement("li");
    var code = document.createElement("code");
    code.textContent = name;
    var span = document.createElement("span");
    span.textContent = text;
    if (cls) span.className = cls;
    li.appendChild(code);
    li.appendChild(span);
    list.appendChild(li);
    return li;
  }

  input.addEventListener("change", function () {
    list.textContent = "";
    var file = input.files && input.files[0];
    if (!file) { box.hidden = true; return; }
    entries(file).then(function (all) {
      if (!all) {
        box.hidden = false;
        summary.textContent = "This is not a zip the page can read; it is checked when you start the run.";
        say(summary.textContent);
        return;
      }
      var names = all.map(function (e) { return e.name; });
      if (names.indexOf("[Content_Types].xml") >= 0 && names.indexOf("xl/workbook.xml") >= 0) {
        box.hidden = false;
        summary.textContent = "An Excel job workbook: its sheets are read when the run starts.";
        say(summary.textContent);
        return;
      }
      var files = all.filter(function (e) { return !/\/$/.test(e.name) && !skipped(e.name); });
      var bad = 0, seen = {}, options = null, measure = false;
      files.forEach(function (e) {
        var key = what(e.name);
        var deep = e.name.split("/").length > 2;
        if (!key || deep) {
          bad += 1;
          var near = nearest(e.name);
          item(e.name, "Not a file the job takes" + (near ? ": did you mean " + near + "?" : ""), "bad");
          return;
        }
        var label = cfg.labels[key] || cfg.labels.cetoutputs;
        if (seen[label]) { bad += 1; item(e.name, "A second " + label.toLowerCase() + " file: keep one", "bad"); return; }
        seen[label] = true;
        if (key === "measure") measure = true;
        var note = cfg.not_used.indexOf(key) >= 0 ? " (not used: the platform's own is every run's)" :
          cfg.analysis_only.indexOf(key) >= 0 ? " (analysis runs only)" : "";
        var li = item(e.name, label + note);
        if (key === "runoptions") options = { entry: e, li: li };
        if (e.flags & 1) { bad += 1; item(e.name, "Password-protected: zip it without a password", "bad"); }
      });
      if (!measure) { bad += 1; item("Measure.csv", "Missing: the zip needs the measure records", "bad"); }
      box.hidden = false;
      summary.textContent = bad
        ? "The zip holds " + files.length + " file" + (files.length === 1 ? "" : "s") + "; " + bad + " to fix before the run can start:"
        : "The zip holds " + files.length + " file" + (files.length === 1 ? "" : "s") + ", each one the run takes:";
      say(summary.textContent);
      if (options) {
        readOptions(file, options.entry).then(function (rows) {
          if (!rows) return;
          var s = document.createElement("span");
          s.className = "note";
          s.textContent = rows.length ? "Sets " + rows.join("; ") + "; a setting you change here wins" : "Sets nothing";
          options.li.appendChild(s);
        });
      }
    }).catch(function () { box.hidden = true; });
  });
})();
