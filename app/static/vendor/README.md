# Vendored browser libraries

Bundled here (not loaded from a CDN) so the app works fully offline.

| File | Package | Version | License |
|---|---|---|---|
| `marked.umd.js` | [marked](https://github.com/markedjs/marked) (Markdown → HTML) | 18.2.1 | MIT (`marked.LICENSE`) |
| `purify.min.js` | [DOMPurify](https://github.com/cure53/DOMPurify) (HTML sanitizer) | 3.4.18 | MPL-2.0 or Apache-2.0 (`dompurify.LICENSE`) |

SHA-256 of the files as copied from the npm packages (integrity-checked against the registry):

```
bb95d4c15f1289f78486eaacebf3bb18688475ed58a040ef762ed49337090542  marked.umd.js
8053ee2a6a09f9d50f7fcd6fb7f07072f52c7f3fa9aa12147cab4feaf65ee970  purify.min.js
```

To update: `npm pack marked@X dompurify@Y`, copy `lib/marked.umd.js` and `dist/purify.min.js`,
update this table and the hashes. Prefer releases at least two weeks old.
