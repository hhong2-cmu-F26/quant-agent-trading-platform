# Operator dashboard

The Next.js dashboard shows research, proposals, portfolio state, and broker
results from the [trading API](../api/README.md).

## Run locally

Use Node.js 22. From the repository root, run these commands.

```sh
npm --prefix apps/web ci
npm --prefix apps/web run dev
```

Open http://localhost:3000. The browser calls the API at
`http://localhost:8000` by default. Set `NEXT_PUBLIC_API_BASE_URL` before
building to change that address. The dashboard stores the API token in the
browser under `localStorage.tradingPlatformApiToken`.

```sh
npm --prefix apps/web run typecheck
npm --prefix apps/web run build
```
