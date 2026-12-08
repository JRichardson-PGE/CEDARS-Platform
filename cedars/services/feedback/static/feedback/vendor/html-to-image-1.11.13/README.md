# html-to-image 1.11.13

Takes the screenshot of a page in the browser for the Feedback form (`feedback/capture.js`): it draws the page's own elements, with
their styles, into a canvas, so nothing leaves the browser until the person sends the request. MIT licensed (LICENSE). Vendored
unchanged from the npm package `html-to-image@1.11.13`, whose tarball's integrity was checked against the registry's
(`sha512-cuOPoI7WApyhBElTTb9oqsawRvZ0rHhaHwghRLlTuffoD1B2aDemlCruLeZrUIIdvG7gs9xeELEPm6PhuASqrg==`). Served from this site only
(the CSP allows same-origin scripts), and loaded only when someone chooses Screenshot feedback. `tests/test_feedback_screenshots.py`
holds the files to these SHA-256s:

| File | From the package | SHA-256 |
| --- | --- | --- |
| html-to-image.js | dist/html-to-image.js | a90b42909d80964269ef6d5f3d1e4a5a7e2a4c263a5d2a76a9e7151901343262 |
| html-to-image.js.map | dist/html-to-image.js.map | 08d578b3ebca8854895c208a101eb9ac088adf6ad766137cb9a4ef260d9c5c8d |
| LICENSE | LICENSE | 9fe73723f7a9e91057f73aafc9b6a3c3b2174db2b3ddc0a3a6a8ddf2bad68e37 |

The source map is vendored because the script names it and the static-file manifest refuses a reference it cannot find.
