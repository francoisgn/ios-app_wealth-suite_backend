# Diagram sources

The two diagrams of the [README](../../README.md#how-it-works), light and dark, are generated from code in the
Excalidraw style:

- `functional*.svg`: how bank data reaches the phone, with the checks along the way. It follows
  `app/powens_webhook/server.py` (webhook, `/api`), `signature.py`, `store.py` (one user, one event, state),
  `powens.py` (calls to Powens) and the `/api` block of the `Caddyfile`.
- `architecture*.svg`: the files, where they run and what they talk to. It follows `compose.yaml`, `Caddyfile`,
  `Dockerfile`, `app/powens_webhook/`, `deploy/`, `mtls/` and `.github/workflows/ci.yml`.

| File | Role |
|---|---|
| `gen.py` | layout as code, fixed seeds: **edit this**, never the generated files |
| `*.excalidraw` | generated scenes, open them on excalidraw.com for a look |
| `render.py` | exports each scene to a self-contained SVG (Excalifont embedded) and a 2x PNG preview, with headless Chrome |
| `*.svg` | the exports shown in the README, stamped with the hash of their scene |

Update a diagram in the same PR as the change it describes. Public repository: no hostname, address, router detail,
account, bank name or amount in a label.

## Regenerate

`render.py` needs a tools folder that is not committed. Build it once, outside the repository (Node.js and npm):

```sh
tools=$HOME/.cache/diagram-tools && mkdir -p "$tools" && cd "$tools"
npm init -y >/dev/null
npm install --no-fund --no-audit --save-exact \
  @excalidraw/excalidraw@0.18.0 react@18.3.1 react-dom@18.3.1 esbuild@0.25.12
printf '%s\n' 'export { exportToSvg } from "@excalidraw/excalidraw";' >entry.js
npx esbuild entry.js --bundle --minify --format=iife --global-name=ExcalidrawLib \
  --define:process.env.NODE_ENV='"production"' --define:import.meta.env='{}' \
  --define:import.meta.url='"http://localhost/"' --loader:.css=empty \
  --outfile=excalidraw.bundle.js
mkdir -p fonts && cp -R node_modules/@excalidraw/excalidraw/dist/prod/fonts/Excalifont fonts/
```

Then, from the root of the repository (`CHROME` is the path of Chrome or Chromium; default: the macOS location):

```sh
names="functional functional-dark architecture architecture-dark"
python3 docs/diagrams/gen.py docs/diagrams
EXCALIDRAW_TOOLS=$HOME/.cache/diagram-tools python3 docs/diagrams/render.py docs/diagrams $(echo $names)
for n in $(echo $names); do python3 .harness/scripts/diagrams-render.py --stamp "$n"; done
python3 .harness/scripts/diagrams-render.py --check
rm docs/diagrams/*.png   # previews: look at them, do not commit them
```
