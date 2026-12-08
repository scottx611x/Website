/* Every player on the site hands out the same link for a recording: its
 * standalone page, /birds/rec/<clip name>. One helper so the URL and the
 * button look the same on the species page, Live, the log and the gallery.
 *
 *   recHref("melanerpes_carolinus_87p_20261207T112254Z.m4a")
 *     -> "/birds/rec/melanerpes_carolinus_87p_20261207T112254Z"
 *   recLink(audio, extraClass) -> '<a class="rec-link" ...>' (or "" with no clip)
 */
(function (w) {
  "use strict";
  var ICON = '<svg viewBox="0 0 24 24" aria-hidden="true" fill="none" stroke="currentColor" stroke-width="1.8" ' +
    'stroke-linecap="round" stroke-linejoin="round"><path d="M10 14a3.5 3.5 0 0 0 5 0l2.5-2.5a3.5 3.5 0 0 0-5-5L11 8"/>' +
    '<path d="M14 10a3.5 3.5 0 0 0-5 0l-2.5 2.5a3.5 3.5 0 0 0 5 5L13 16"/></svg>';
  function recHref(audio) {
    var stem = String(audio || "").split("/").pop().replace(/\.[a-z0-9]+$/i, "");
    return /^[a-z0-9_]+_\d+p_\d{8}T\d{6}Z$/.test(stem) ? "/birds/rec/" + stem : "";
  }
  function recLink(audio, cls) {
    var h = recHref(audio);
    return h ? '<a class="rec-link' + (cls ? " " + cls : "") + '" href="' + h +
      '" title="Open this recording on its own page" aria-label="Open this recording on its own page">' + ICON + '</a>' : "";
  }
  w.recHref = recHref;
  w.recLink = recLink;
  w.REC_LINK_ICON = ICON;
})(window);
