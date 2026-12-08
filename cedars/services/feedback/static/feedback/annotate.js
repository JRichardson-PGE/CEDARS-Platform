/* The screenshot editor on the Feedback form (feedback/form.html). The picture is the one Screenshot feedback took of the page
   (feedback/capture.js, kept in this tab's session storage) or an image file the person chooses; they mark it up and, when the form
   is sent, the marked-up picture goes in the file field's place (a PNG made in the browser), with the marks as a list (the `marks`
   field) so the request's pages can say in words what was marked.

   Marks: a box, an arrow, a highlight, a hidden area (a solid block over anything personal), a freehand line and text. With a
   pointer, drag, or click one corner and then the other (no dragging needed, 2.5.7); with a keyboard, the arrow keys move a marker
   on the picture (Shift for larger steps), Enter starts a mark and finishes it, Escape cancels. Every mark is listed under the
   picture with a button that removes it, and each step is announced (window.cedarsAnnounce). Without scripts the form takes an
   image file as it is. */
(function () {
  "use strict";
  var KEY = "cedars.feedback.screenshot";
  var PENDING = "cedars.feedback.screenshot.sent";
  var MAX_AGE = 2 * 60 * 60 * 1000;
  var COLORS = { red: "#d4351c", blue: "#1d70b8", green: "#00703c", black: "#0b0c0c" };
  var NAMES = { box: "Box", arrow: "Arrow", highlight: "Highlight", hide: "Hidden area", pen: "Freehand line", text: "Text" };

  var fieldset = document.getElementById("screenshot");
  var form = document.getElementById("request-form");
  var editor = document.getElementById("shot-editor");
  var canvas = document.getElementById("shot-canvas");
  if (!fieldset || !form || !editor || !canvas || !canvas.getContext || !HTMLCanvasElement.prototype.toBlob) return;
  try { new DataTransfer(); } catch (e) { return; }

  var fileInput = form.querySelector('input[type="file"][name="screenshot"]');
  var marksInput = form.querySelector('input[name="marks"]');
  var capturedInput = form.querySelector('input[name="captured"]');
  var pageInput = form.querySelector('input[name="page"]');
  var problem = document.getElementById("shot-problem");
  var list = document.getElementById("shot-marks");
  var count = document.getElementById("shot-count");
  var colorSelect = document.getElementById("shot-color");
  var textField = document.getElementById("shot-text-field");
  var textInput = document.getElementById("shot-text");
  var undoButton = document.getElementById("shot-undo");
  var clearButton = document.getElementById("shot-clear");
  var removeButton = document.getElementById("shot-remove");
  var fileBox = document.getElementById("shot-file");
  var again = document.getElementById("shot-again");
  var fileLabel = fileBox ? fileBox.querySelector("label") : null;
  var maxBytes = (parseInt(fieldset.getAttribute("data-max-mb"), 10) || 5) * 1024 * 1024;
  var ctx = canvas.getContext("2d");

  var store = null;
  try { store = window.sessionStorage; } catch (e) { store = null; }

  var state = { img: null, source: "", captured: false, marks: [], tool: "box", cursor: null, start: null, path: null, preview: null };
  var drag = null;  // a pointer press in progress: {start, moved, path}
  var focused = false;

  function announce(text) { if (window.cedarsAnnounce) window.cedarsAnnounce(text); }
  function say(text) { problem.textContent = text; problem.hidden = !text; }
  function page() { return pageInput ? pageInput.value : ""; }

  // ---- sizes, in the picture's own pixels

  function lineWidth() { return Math.max(3, Math.round(canvas.width / 400)); }
  function fontSize() { return Math.max(16, Math.round(canvas.width / 70)); }
  function step(big) { var s = Math.max(2, Math.round(canvas.width / 200)); return big ? s * 8 : s; }
  function clamp(p) {
    return { x: Math.max(0, Math.min(canvas.width, Math.round(p.x))), y: Math.max(0, Math.min(canvas.height, Math.round(p.y))) };
  }
  function where(p) {
    return Math.round((100 * p.x) / canvas.width) + "% across and " + Math.round((100 * p.y) / canvas.height) + "% down";
  }

  // ---- drawing

  function drawMark(m, c) {
    var lw = lineWidth();
    c.save();
    c.lineJoin = "round";
    c.lineCap = "round";
    var color = COLORS[m.color] || COLORS.red;
    var x = Math.min(m.x, m.x2), y = Math.min(m.y, m.y2), w = Math.abs(m.x2 - m.x), h = Math.abs(m.y2 - m.y);
    if (m.kind === "box") {
      c.strokeStyle = color; c.lineWidth = lw; c.strokeRect(x, y, w, h);
    } else if (m.kind === "highlight") {
      c.fillStyle = "rgba(255, 221, 0, 0.38)"; c.fillRect(x, y, w, h);
      c.strokeStyle = "rgba(178, 134, 0, 0.9)"; c.lineWidth = 1; c.strokeRect(x, y, w, h);
    } else if (m.kind === "hide") {
      c.fillStyle = "#0b0c0c"; c.fillRect(x, y, w, h);
    } else if (m.kind === "arrow") {
      var angle = Math.atan2(m.y2 - m.y, m.x2 - m.x), head = lw * 5;
      c.strokeStyle = color; c.fillStyle = color; c.lineWidth = lw;
      c.beginPath(); c.moveTo(m.x, m.y); c.lineTo(m.x2 - Math.cos(angle) * head * 0.6, m.y2 - Math.sin(angle) * head * 0.6); c.stroke();
      c.beginPath(); c.moveTo(m.x2, m.y2);
      c.lineTo(m.x2 - head * Math.cos(angle - Math.PI / 7), m.y2 - head * Math.sin(angle - Math.PI / 7));
      c.lineTo(m.x2 - head * Math.cos(angle + Math.PI / 7), m.y2 - head * Math.sin(angle + Math.PI / 7));
      c.closePath(); c.fill();
    } else if (m.kind === "pen" && m.points && m.points.length) {
      c.strokeStyle = color; c.lineWidth = lw;
      c.beginPath(); c.moveTo(m.points[0][0], m.points[0][1]);
      for (var i = 1; i < m.points.length; i++) c.lineTo(m.points[i][0], m.points[i][1]);
      if (m.points.length === 1) c.lineTo(m.points[0][0] + 0.1, m.points[0][1]);
      c.stroke();
    } else if (m.kind === "text") {
      var size = fontSize(), pad = Math.round(size / 4);
      c.font = "700 " + size + "px 'Public Sans', system-ui, sans-serif";
      c.textBaseline = "top";
      var tw = c.measureText(m.text).width;
      c.fillStyle = "rgba(255, 255, 255, 0.92)"; c.fillRect(m.x - pad, m.y - pad, tw + 2 * pad, size + 2 * pad);
      c.strokeStyle = color; c.lineWidth = Math.max(1, Math.round(lw / 2)); c.strokeRect(m.x - pad, m.y - pad, tw + 2 * pad, size + 2 * pad);
      c.fillStyle = color; c.fillText(m.text, m.x, m.y);
    }
    c.restore();
  }

  function drawCursor(p) {
    var r = Math.max(10, step(false) * 4);
    ctx.save();
    [["#ffffff", lineWidth() + 2], ["#0b0c0c", Math.max(1, lineWidth() - 1)]].forEach(function (s) {
      ctx.strokeStyle = s[0]; ctx.lineWidth = s[1];
      ctx.beginPath(); ctx.moveTo(p.x - r, p.y); ctx.lineTo(p.x + r, p.y); ctx.moveTo(p.x, p.y - r); ctx.lineTo(p.x, p.y + r); ctx.stroke();
    });
    ctx.restore();
  }

  function draw() {
    if (!state.img) return;
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    ctx.drawImage(state.img, 0, 0);
    state.marks.forEach(function (m) { drawMark(m, ctx); });
    if (state.preview) drawMark(state.preview, ctx);
    if (focused && state.cursor) drawCursor(state.cursor);
  }

  function flattened() {
    var out = document.createElement("canvas");
    out.width = canvas.width; out.height = canvas.height;
    var c = out.getContext("2d");
    c.drawImage(state.img, 0, 0);
    state.marks.forEach(function (m) { drawMark(m, c); });
    return out;
  }

  // ---- the list of marks under the picture

  function describe(m) {
    var color = m.kind === "highlight" || m.kind === "hide" ? "" : ", " + m.color;
    var a = { x: m.x, y: m.y }, b = { x: m.x2, y: m.y2 };
    if (m.kind === "text") return "Text" + color + " at " + where(a) + ": “" + m.text + "”";
    if (m.kind === "arrow") return "Arrow" + color + " from " + where(a) + " pointing to " + where(b);
    if (m.kind === "pen") return "Freehand line" + color + " around " + where({ x: Math.min(m.x, m.x2), y: Math.min(m.y, m.y2) });
    return NAMES[m.kind] + color + " from " + where({ x: Math.min(a.x, b.x), y: Math.min(a.y, b.y) }) + " to " +
      where({ x: Math.max(a.x, b.x), y: Math.max(a.y, b.y) });
  }

  function render() {
    list.textContent = "";
    state.marks.forEach(function (m, i) {
      var li = document.createElement("li");
      li.appendChild(document.createTextNode(describe(m)));
      var b = document.createElement("button");
      b.type = "button";
      b.textContent = "Remove";
      b.setAttribute("aria-label", "Remove mark " + (i + 1) + ", " + NAMES[m.kind].toLowerCase());
      b.addEventListener("click", function () { removeMark(i); });
      li.appendChild(b);
      list.appendChild(li);
    });
    var n = state.marks.length;
    count.textContent = n ? n + (n === 1 ? " mark:" : " marks:") : "No marks yet.";
    list.hidden = !n;
    undoButton.setAttribute("aria-disabled", n ? "false" : "true");
    clearButton.setAttribute("aria-disabled", n ? "false" : "true");
    draw();
    save();
  }

  function removeMark(i) {
    var m = state.marks.splice(i, 1)[0];
    render();
    announce(NAMES[m.kind] + " removed. " + count.textContent.replace(":", "."));
    var next = list.querySelectorAll("button")[Math.min(i, state.marks.length - 1)];
    (next || canvas).focus();
  }

  // ---- keeping it across the form being shown again (Check for answers first, a refusal)

  function save() {
    if (!store || !state.source) return;
    try {
      store.setItem(KEY, JSON.stringify({ page: page(), image: state.source, captured: state.captured, marks: state.marks, at: Date.now() }));
    } catch (e) { /* too large to keep: it is still sent from this page */ }
  }

  function forget() {
    if (!store) return;
    try { store.removeItem(KEY); store.removeItem(PENDING); } catch (e) { /* none */ }
  }

  function read(key) {
    if (!store) return null;
    try {
      var data = JSON.parse(store.getItem(key) || "null");
      return data && data.page === page() && Date.now() - (data.at || 0) < MAX_AGE ? data : null;
    } catch (e) { return null; }
  }

  // ---- opening a picture

  function open(source, captured, marks, quiet) {
    var img = new Image();
    img.onload = function () {
      state.img = img; state.source = source; state.captured = captured; state.marks = marks || [];
      state.start = null; state.preview = null; state.path = null;
      canvas.width = img.naturalWidth; canvas.height = img.naturalHeight;
      state.cursor = { x: Math.round(canvas.width / 2), y: Math.round(canvas.height / 2) };
      editor.hidden = false;
      if (fileLabel) fileLabel.textContent = "Or choose an image file instead";
      if (fileInput) fileInput.value = "";
      if (again) again.hidden = true;
      say("");
      render();
      if (!quiet) announce("The screenshot is open to mark up. " + count.textContent.replace(":", "."));
    };
    img.onerror = function () { say("That image could not be opened. Choose a PNG or JPEG file."); };
    img.src = source;
  }

  function close() {
    state.img = null; state.source = ""; state.marks = [];
    editor.hidden = true;
    if (fileLabel) fileLabel.textContent = "Image file";
    forget();
    announce("The screenshot was removed. The message is sent without one unless you choose a file.");
    if (fileInput) fileInput.focus();
  }

  // ---- tools

  function setTool(tool) {
    state.tool = tool;
    state.start = null; state.preview = null; state.path = null; drag = null;
    editor.querySelectorAll("[data-tool]").forEach(function (b) { b.setAttribute("aria-pressed", b.getAttribute("data-tool") === tool ? "true" : "false"); });
    textField.hidden = tool !== "text";
    draw();
  }

  function add(m) {
    state.marks.push(m);
    state.start = null; state.preview = null; state.path = null;
    render();
    announce(NAMES[m.kind] + " added. " + count.textContent.replace(":", "."));
  }

  function shape(a, b) {
    return { kind: state.tool, color: colorSelect.value, x: a.x, y: a.y, x2: b.x, y2: b.y };
  }

  function tooSmall(a, b) {
    var min = lineWidth() * 2;
    return Math.abs(a.x - b.x) < min && Math.abs(a.y - b.y) < min;
  }

  function placeText(p) {
    var text = textInput.value.replace(/\s+/g, " ").trim();
    if (!text) {
      announce("Type the text to add in Text to add first.");
      textInput.focus();
      return;
    }
    add({ kind: "text", color: colorSelect.value, x: p.x, y: p.y, x2: p.x, y2: p.y, text: text.slice(0, 200) });
    textInput.value = "";
  }

  function penMark(points) {
    var xs = points.map(function (q) { return q[0]; }), ys = points.map(function (q) { return q[1]; });
    return { kind: "pen", color: colorSelect.value, points: points, x: Math.min.apply(null, xs), y: Math.min.apply(null, ys),
      x2: Math.max.apply(null, xs), y2: Math.max.apply(null, ys) };
  }

  // ---- pointer

  function at(e) {
    var r = canvas.getBoundingClientRect();
    return clamp({ x: ((e.clientX - r.left) * canvas.width) / r.width, y: ((e.clientY - r.top) * canvas.height) / r.height });
  }

  canvas.addEventListener("pointerdown", function (e) {
    if (!state.img || e.button > 0) return;
    e.preventDefault();
    canvas.focus({ preventScroll: true });  // a tall picture would otherwise jump under the pointer
    var p = at(e);
    state.cursor = p;
    if (state.tool === "text") { placeText(p); return; }
    if (state.start && state.tool !== "pen") {  // the second click of click-then-click
      var a = state.start;
      if (!tooSmall(a, p)) add(shape(a, p)); else announce("Too small. Click the other corner further away.");
      return;
    }
    drag = { start: p, moved: false, path: [[p.x, p.y]] };
    if (canvas.setPointerCapture) canvas.setPointerCapture(e.pointerId);
  });

  canvas.addEventListener("pointermove", function (e) {
    if (!state.img) return;
    var p = at(e);
    if (drag) {
      if (Math.abs(p.x - drag.start.x) + Math.abs(p.y - drag.start.y) > 4) drag.moved = true;
      if (state.tool === "pen") { drag.path.push([p.x, p.y]); state.preview = penMark(drag.path); }
      else if (drag.moved) state.preview = shape(drag.start, p);
      draw();
    } else if (state.start && state.tool !== "pen") {
      state.preview = shape(state.start, p);
      draw();
    }
  });

  function endDrag(e) {
    if (!drag) return;
    var p = at(e), d = drag;
    drag = null;
    if (state.tool === "pen") {
      if (d.path.length > 1 || d.moved) add(penMark(d.path)); else { state.preview = null; draw(); }
      return;
    }
    if (d.moved && !tooSmall(d.start, p)) { add(shape(d.start, p)); return; }
    state.start = d.start;  // a click: the first corner of click-then-click
    state.preview = null;
    draw();
    announce("First point set at " + where(d.start) + ". Click the other point.");
  }
  canvas.addEventListener("pointerup", endDrag);
  canvas.addEventListener("pointercancel", function () { drag = null; state.preview = null; draw(); });

  // ---- keyboard

  canvas.addEventListener("keydown", function (e) {
    if (!state.img) return;
    var moves = { ArrowLeft: [-1, 0], ArrowRight: [1, 0], ArrowUp: [0, -1], ArrowDown: [0, 1] };
    var c = state.cursor;
    if (moves[e.key]) {
      e.preventDefault();
      var s = step(e.shiftKey);
      state.cursor = c = clamp({ x: c.x + moves[e.key][0] * s, y: c.y + moves[e.key][1] * s });
      if (state.path) { state.path.push([c.x, c.y]); state.preview = penMark(state.path); }
      else if (state.start) state.preview = shape(state.start, c);
      draw();
      return;
    }
    if (e.key === "Enter" || e.key === " ") {
      e.preventDefault();
      if (state.tool === "text") { placeText(c); return; }
      if (state.tool === "pen") {
        if (!state.path) { state.path = [[c.x, c.y]]; announce("Line started at " + where(c) + ". Move with the arrow keys and press Enter to finish."); }
        else if (state.path.length > 1) add(penMark(state.path));
        else announce("Move with the arrow keys before you finish the line.");
        return;
      }
      if (!state.start) {
        state.start = { x: c.x, y: c.y };
        announce(NAMES[state.tool] + " started at " + where(c) + ". Move to the other point and press Enter.");
      } else if (tooSmall(state.start, c)) {
        announce("Too small. Move further before you press Enter.");
      } else {
        add(shape(state.start, c));
      }
      return;
    }
    if (e.key === "Escape" && (state.start || state.path)) {
      e.preventDefault();
      e.stopPropagation();
      state.start = null; state.path = null; state.preview = null;
      draw();
      announce("Canceled.");
    }
  });
  canvas.addEventListener("focus", function () { focused = true; draw(); });
  canvas.addEventListener("blur", function () { focused = false; draw(); });

  // ---- controls

  editor.querySelectorAll("[data-tool]").forEach(function (b) {
    b.addEventListener("click", function () {
      setTool(b.getAttribute("data-tool"));
      announce(b.textContent + " chosen.");
    });
  });
  undoButton.addEventListener("click", function () {
    if (undoButton.getAttribute("aria-disabled") === "true") return;
    removeMark(state.marks.length - 1);
    undoButton.focus();
  });
  clearButton.addEventListener("click", function () {
    if (clearButton.getAttribute("aria-disabled") === "true") return;
    state.marks = [];
    render();
    announce("Every mark removed.");
  });
  removeButton.addEventListener("click", close);
  textInput.addEventListener("keydown", function (e) {
    if (e.key === "Enter") { e.preventDefault(); canvas.focus(); announce("Now choose where the text goes: move the marker and press Enter."); }
  });

  if (fileInput) {
    fileInput.addEventListener("change", function () {
      var file = fileInput.files && fileInput.files[0];
      if (!file) return;
      if (!/^image\/(png|jpeg)$/.test(file.type)) { say("Choose a PNG or JPEG image."); return; }
      var reader = new FileReader();
      reader.onload = function () { open(reader.result, false, [], false); };
      reader.readAsDataURL(file);
    });
  }

  // ---- sending: the marked-up picture in the file field's place

  var sending = false;
  form.addEventListener("submit", function (e) {
    if (sending || !state.img) return;
    e.preventDefault();
    var submitter = e.submitter || null;
    var out = flattened();
    function send(blob, type) {
      if (!blob) { say("The screenshot could not be prepared. Remove it, or choose an image file."); return; }
      if (blob.size > maxBytes && type === "image/png") {
        out.toBlob(function (b) { send(b, "image/jpeg"); }, "image/jpeg", 0.85);
        return;
      }
      if (blob.size > maxBytes) {
        say("The screenshot is larger than " + Math.round(maxBytes / 1048576) + " MB even when made smaller. Remove it, or choose a smaller file.");
        announce(problem.textContent);
        return;
      }
      var dt = new DataTransfer();
      dt.items.add(new File([blob], type === "image/png" ? "screenshot.png" : "screenshot.jpg", { type: type }));
      fileInput.files = dt.files;
      marksInput.value = JSON.stringify(state.marks.map(function (m) {
        var o = { kind: m.kind, color: m.color, x: m.x, y: m.y, x2: m.x2, y2: m.y2 };
        if (m.text) o.text = m.text;
        return o;
      }));
      capturedInput.value = state.captured ? "1" : "";
      // Sent: kept aside until the page the form returns to, so a refusal shown on the form can open it again.
      if (store && !(submitter && submitter.name === "check")) {
        try { store.setItem(PENDING, store.getItem(KEY) || ""); store.removeItem(KEY); } catch (err) { /* none */ }
      }
      sending = true;
      if (form.requestSubmit) form.requestSubmit(submitter || undefined); else form.submit();
    }
    out.toBlob(function (b) { send(b, "image/png"); }, "image/png");
  });

  // ---- start: the picture Screenshot feedback took, or the one this form was showing before it was sent or checked

  var params = new URLSearchParams(window.location.search);
  var posted = fieldset.getAttribute("data-posted") === "1";
  var shot = null;
  if (params.get("shot") === "1" || posted) shot = read(KEY);
  if (!shot && posted) {
    shot = read(PENDING);
    if (shot && store) { try { store.setItem(KEY, store.getItem(PENDING)); store.removeItem(PENDING); } catch (e) { /* none */ } }
  }
  if (shot && shot.failed) {
    say("The screenshot could not be taken in this browser. Choose an image file instead, or send your message without one.");
    forget();
  } else if (shot && shot.image) {
    open(shot.image, !!shot.captured, shot.marks || [], true);
  }
})();
