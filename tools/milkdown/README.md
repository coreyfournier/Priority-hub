# Visual editor bundle

The Notes tab's visual Markdown editor is [Milkdown](https://milkdown.dev) (MIT), bundled into one file so the web
app keeps having no build step and loads nothing from a CDN:

- `notesearch/ui/vendor/milkdown.js` and `milkdown.css`: the bundle, loaded only when the visual editor is used
- `notesearch/ui/vendor/THIRD_PARTY.txt`: the packages it contains and their licences (all MIT)

To change or update it, edit `entry.js` (or the versions in `package.json`), then:

```sh
cd tools/milkdown
npm ci
npm run build
```

and commit the new `milkdown.js` and `milkdown.css`.
