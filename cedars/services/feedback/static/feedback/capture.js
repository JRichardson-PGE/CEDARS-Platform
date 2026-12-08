/* Screenshot feedback: the button at the bottom right of every page (core/base.html). It takes a picture of what the window shows,
   in the browser (the vendored html-to-image draws the page's own elements into a canvas; nothing is sent anywhere), keeps it in this
   tab's session storage and opens the Feedback form, where feedback/annotate.js shows it to mark up. The button is shown only where
   the browser can do all of that; the footer's Feedback link works without scripts.

   The picture is what the window shows: the part of the page scrolled to, at the window's width. A header that stays in view while
   the page scrolls is drawn again where it is on the screen. Blocks of the page below the window are left out of the copy, so a long
   page is quick to take. */
(function () {
  "use strict";
  var KEY = "cedars.feedback.screenshot";
  var PENDING = "cedars.feedback.screenshot.sent";
  var wrap = document.getElementById("shot-fab");
  var button = document.getElementById("screenshot-feedback");

  function storage() {
    try { return window.sessionStorage; } catch (e) { return null; }
  }

  // A screenshot handed to the form and sent: forget it on the page the form returns to.
  var store = storage();
  if (store && !document.getElementById("screenshot")) {
    try { store.removeItem(PENDING); } catch (e) { /* storage refused */ }
  }

  if (!wrap || !button || !store || !window.Promise || !HTMLCanvasElement.prototype.toBlob) return;
  try { new DataTransfer(); } catch (e) { return; }  // the form hands the marked-up picture to its file field through one
  wrap.hidden = false;

  var label = button.querySelector(".shot-fab-text");
  var words = label ? label.textContent : "";

  function announce(text) { if (window.cedarsAnnounce) window.cedarsAnnounce(text); }

  function library() {
    if (window.htmlToImage) return Promise.resolve(window.htmlToImage);
    return new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = button.getAttribute("data-library");
      s.onload = function () { window.htmlToImage ? resolve(window.htmlToImage) : reject(new Error("not loaded")); };
      s.onerror = function () { reject(new Error("not loaded")); };
      document.head.appendChild(s);
    });
  }

  function background(el) {
    var c = getComputedStyle(el).backgroundColor;
    return c && c !== "transparent" && c !== "rgba(0, 0, 0, 0)" ? c : "";
  }

  // What the copy leaves out: the button itself, the screen reader announcer, the tour's spotlight, and blocks wholly below the window
  // whose leaving out cannot move anything (each copied element keeps its measured size, so a table or a flex or grid box would
  // spread its other rows over the room left: their parts are always copied).
  var KEEP_INSIDE = /^(table|inline-table|table-row-group|table-header-group|table-footer-group|table-row|table-cell|flex|inline-flex|grid|inline-grid)$/;
  function keep(height) {
    return function (node) {
      if (node.nodeType !== 1) return true;
      if (node === wrap || node.id === "announcer" || node.classList.contains("tour-spot")) return false;
      var r = node.getBoundingClientRect();
      if (r.top <= height + 40 || !node.parentElement) return true;
      var style = getComputedStyle(node);
      if (style.position === "fixed" || style.position === "sticky") return true;
      return KEEP_INSIDE.test(getComputedStyle(node.parentElement).display) || KEEP_INSIDE.test(style.display);
    };
  }

  // Styles drawn from the page's stylesheet onto the parts of an inline SVG (the logo, icons) are not copied by the library, which
  // copies an SVG as it is written: for the moment of the copy they are written on the parts themselves, then put back.
  function pinSvgColors() {
    var undo = [];
    document.querySelectorAll("body svg *").forEach(function (el) {
      var cs = getComputedStyle(el);
      undo.push([el, el.style.fill, el.style.stroke]);
      el.style.fill = cs.fill;
      el.style.stroke = cs.stroke;
    });
    return function () { undo.forEach(function (u) { u[0].style.fill = u[1]; u[0].style.stroke = u[2]; }); };
  }

  // Elements that stay in view while the page scrolls (the header), each drawn again where the window shows it.
  function stuck(height) {
    return Array.prototype.filter.call(document.body.children, function (el) {
      if (el === wrap) return false;
      var pos = getComputedStyle(el).position;
      if (pos !== "sticky" && pos !== "fixed") return false;
      var r = el.getBoundingClientRect();
      return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < height;
    });
  }

  function take(lib) {
    var width = document.documentElement.clientWidth, height = window.innerHeight;
    var x = window.scrollX || window.pageXOffset, y = window.scrollY || window.pageYOffset;
    var bg = background(document.body) || background(document.documentElement) || "#ffffff";
    var onTop = stuck(height);
    return lib.toCanvas(document.body, {
      width: width,
      height: height,
      canvasWidth: width,
      canvasHeight: height,
      pixelRatio: 1,
      skipAutoScale: true,
      backgroundColor: bg,
      filter: keep(height),
      style: { transform: "translate(" + -x + "px, " + -y + "px)", transformOrigin: "0 0", margin: "0", minHeight: "0" }
    }).then(function (canvas) {
      var ctx = canvas.getContext("2d");
      return onTop.reduce(function (done, el) {
        return done.then(function () {
          var r = el.getBoundingClientRect();
          return lib.toCanvas(el, { pixelRatio: 1, skipAutoScale: true, backgroundColor: background(el) || bg, filter: keep(1e9) })
            .then(function (part) { ctx.drawImage(part, Math.round(r.left), Math.round(r.top)); });
        });
      }, Promise.resolve()).then(function () { return canvas; });
    });
  }

  function keepShot(canvas) {
    var page = button.getAttribute("data-page");
    var tries = [function () { return canvas.toDataURL("image/png"); }, function () { return canvas.toDataURL("image/jpeg", 0.85); }];
    for (var i = 0; i < tries.length; i++) {
      try {
        store.setItem(KEY, JSON.stringify({ page: page, image: tries[i](), captured: true, at: Date.now(), marks: [] }));
        return true;
      } catch (e) { /* too large for session storage: try the smaller form */ }
    }
    return false;
  }

  function open(failed) {
    if (failed) {
      try { store.setItem(KEY, JSON.stringify({ page: button.getAttribute("data-page"), failed: true, at: Date.now() })); } catch (e) { /* none */ }
    }
    window.location.href = button.getAttribute("data-form");
  }

  button.addEventListener("click", function () {
    if (button.getAttribute("aria-disabled") === "true") return;
    button.setAttribute("aria-disabled", "true");
    if (label) label.textContent = "Taking the screenshot";
    announce("Taking a screenshot of this page. The Feedback form opens when it is ready.");
    var unpin = function () {};
    library().then(function (lib) {
      unpin = pinSvgColors();
      return take(lib);
    }).then(function (canvas) {
      unpin();
      open(!keepShot(canvas));
    }).catch(function () {
      unpin();
      open(true);
    }).then(function () {
      // back to the page with the browser's Back button: the button works again
      button.removeAttribute("aria-disabled");
      if (label) label.textContent = words;
    });
  });
})();
