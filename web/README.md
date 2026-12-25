# Tomato Live web client

## Run the sample

Use Node 24.22.3 (see `.nvmrc`) and npm. From the repository root, run

```sh
cd web
npm ci
npm run dev
```

Visit [localhost:5173](http://localhost:5173/). The paused sample works without accounts, a database or network services. Try **Play**, **Show signal loss**, **Restore signal**, and **Restart**. Tab to the timeline and use the arrow keys, Home or End to seek. Restart returns to placement and pauses.

The sample replays a sanitized trace from a signed, synthetic order on a disposable local PostGIS stack. `src/sample/trace.json` retains the stage, payment, revision and estimate changes. It uses an inert order reference, invented positions and relative times. The replay skips an uneventful period between seconds 34 and 84. The illustrated neighborhood and sample answers are local. They are never used in an authenticated delivery.

## Try the complete ordering demo

Use a dedicated test database. Follow the [local setup](../README.md#run-locally).
Set `ENABLE_DEMO_STORE=true`, `ENABLE_EVAL=false`, `ENABLE_RATE_LIMITS=true`
and `WEB_ORIGINS=http://localhost:5173` for Compose. Run `docker compose up -d --build`
from the repo root. Open the sign-in screen in three windows. The account selector
lists all six kitchens. Each demo password is `1234`.

1. Sign in as `customer`. Choose Tawa House, add dishes, change quantities and select **Place order**. Tap **Payment done**. This records a simulated receipt. No money moves and no payment script is needed.
2. Sign in as `restaurant`. Open the new ticket in **Kitchen orders** and **Accept order**. Choose the matching kitchen for other menus.
3. Sign in as `rider`, select **Go online** and keep the window visible. In the kitchen select **Mark ready**. The rider can now **Accept offer**, **Confirm pickup** and **Mark delivered**. If the private confirmation feature is enabled, the customer selects **Show delivery code** after pickup and shares the code with the assigned rider, who enters it before marking delivered. The customer can track progress or reopen the receipt under **My orders**.

| Kitchen | Username |
| --- | --- |
| Tawa House | restaurant |
| Slice Society | restaurant2 |
| Filter & Fold | restaurant3 |
| Red Wok | restaurant4 |
| Dum Diaries | restaurant5 |
| Sugar Lane | restaurant6 |

All demo sessions for a given role and kitchen share the same data. Use synthetic orders only.
The flag defaults to false. Enabling it provisions missing demo profiles without changing
existing accounts. Turning it off and restarting the API rejects demo logins and tokens.
Normal accounts keep the password policy and signed webhook. To provision a regular
restaurant with a menu, add `--menu tawa` (or another key from `tomato/catalog.py`) to
the restaurant provisioning command with `--pickup`. The UUID checkout remains available
for old test setups without menus.

## Session and network boundaries

- Only `VITE_API_BASE_URL` is public. Use an exact HTTPS origin without a trailing slash, credentials, path, query or fragment. The only HTTP exception is the local default. No browser secrets, device location, cookies, third-party imagery or persistent order storage are needed.
- Reloading signs you out. Sign back in to view orders or assignments. Checkout locks the body and key after an ambiguous send. Use **Retry same order** within that tab. A deliberate new attempt has a different key.
- The customer opens one authenticated streaming fetch. SSE comments are transport activity only. A missing drop reference on a reopened order means text-only tracking. Expired fixes, lost connections and final receipts suppress coordinates and estimates. A terminal event or sign-out ends tracking. A stopped connection has manual reconnect.
- The newest kitchen page refreshes every ten seconds in the foreground. Open a ticket to act on it. Pending payment refreshes every five seconds for up to twelve foreground checks. For later changes use refresh or return to the tab.
- The simulator sends serialized synthetic fixes every five seconds in the foreground. Hiding the tab stops sharing and requires a deliberate restart. Offers refresh only while looking, once per second, slowing after 60 empty responses. The identity response omits rider capacity and the offers endpoint omits expiry. The server enforces both. Assigned orders load automatically on sign-in and return to the tab. Going offline stops browser updates. The last location ages out on the server after 60 seconds.

## Checks and static build

From `web/`, stop the dev server before the browser suite. Use a clean build with the same API origin throughout.

```sh
npm run lint
npm run typecheck
npm run test:unit
npm run build
npx playwright install --with-deps --only-shell chromium webkit
npm run test:e2e
```

The browser suite uses synthetic HTTP fixtures, no real account secrets and no recorded traces. For a local production preview run `npm run preview -- --port 5173 --strictPort`. The preview serves the generated headers. To refresh `src/api/schema.ts`, run `npm run schema` only against an isolated local API with the optional evaluation and route endpoints enabled. Disable evaluation again for the live demo. Tracking frames are validated separately because the stream is documented as text.

## Check a release without publishing

Use Node 24 in `web/`. Set the API's `WEB_ORIGINS` to the exact HTTPS website origin. Replace the placeholder below with the actual Render API origin, without a trailing slash or `/api`. Keep the same shell for all three commands after the export.

```sh
export VITE_API_BASE_URL='https://<your-service>.onrender.com'
npm run build
npm run test:e2e
WRANGLER_SEND_METRICS=false npx wrangler deploy --dry-run
```

Local builds still default to `http://localhost:8080`. Wrangler rejects a missing or loopback API and checks that the security headers in `dist/` match the configured origin before upload. If the origin changes, rebuild and retest. The check leaves the tested files untouched. CI uses a reserved test hostname and mocked requests. It cannot establish that the live API is reachable or allows the website's origin.

The static Worker has no script or bindings. The pinned tooling supports the 2026-12-17 compatibility date. Confirm the project name is available before publishing. Keep the API directly accessible. Verify navigation, hash reloads, preflight, errors, streaming, support throttling and role isolation from an independent network. Record the deployed asset version and previous working version for rollback. See [release checks](../deploy/README.md).
