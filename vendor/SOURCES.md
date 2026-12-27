# Vendored document-import dependencies

All third-party files below are checked into the repository and inlined into
`mindcanvas.html` by `tools/build_import_vendor.py`; the runtime never loads
scripts or workers from a CDN or network.

| Dependency | Version | License | Vendored files |
| --- | --- | --- | --- |
| PDF.js (`pdfjs-dist`) | 3.11.174 | Apache-2.0 (`pdfjs/LICENSE`) | `pdfjs/pdf.min.js`, `pdfjs/pdf.worker.min.js` |
| Mammoth.js (`mammoth`) | 1.13.1 | BSD-2-Clause (`mammoth/LICENSE`) | `mammoth/mammoth.browser.min.js` |

- PDF.js files come from `pdfjs-dist@3.11.174` `legacy/build/` and include
  their upstream license header; the worker bundle is loaded in the page's
  main thread as PDF.js's offline fake-worker path so no external worker file
  or blob URL is required.
- Mammoth's browser bundle includes its own ZIP/XML runtime; no extra JSZip
  file is needed.
