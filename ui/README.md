# agentevals UI

React + TypeScript frontend for agentevals, built with Vite.

## Stack

- **React 19** with TypeScript
- **Ant Design** for tables and form controls
- **Emotion** (`@emotion/react`) for CSS-in-JS
- **Lucide** icons, **Framer Motion** for animations
- **Chart.js** (`react-chartjs-2`) for charts, **react-virtuoso** for long lists
- **@bufbuild/protobuf** to decode API responses with the generated types in `src/generated/` (regenerate with `make proto-generate` from the repo root)
- Dark theme with CSS variables defined in `src/index.css`

## Development

```bash
npm install
npm run dev          # Vite dev server on http://localhost:5173
```

The dev server calls the backend at `http://localhost:8001` directly (CORS, no proxy). Set `VITE_API_BASE_URL` to point it elsewhere. Run the backend in a separate terminal:

```bash
# from repo root
make dev-backend     # or: uv run agentevals serve --dev
```

## Building

```bash
npm run build        # type check and production build → dist/
npx tsc -b           # type check only
npm run lint         # ESLint, also run in CI
```

The `dist/` output is embedded into the Python wheel by `make build-bundle` (see root `DEVELOPMENT.md`).
