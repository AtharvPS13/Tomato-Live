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

## Exercise a real local order

Use a disposable stack with the database credentials and JWT key from the [local setup](../README.md#run-locally). Run these commands at the repository root in a **separate terminal**, outside the frontend process. Keep the temporary signing key in the same shell for payment. If the test stack already has a private webhook key, use that same key instead of generating another.

```sh
export WEB_ORIGINS=http://localhost:5173
export WEBHOOK_SECRET="$(openssl rand -hex 32)"
export ENABLE_EVAL=false ENABLE_ROUTE_BATCHING=true ENABLE_RATE_LIMITS=true
docker compose up --build -d
docker compose ps
docker compose exec api python -m tomato.accounts customer demo-customer
docker compose exec api python -m tomato.accounts restaurant demo-cafe --pickup 18.52 73.86
docker compose exec api python -m tomato.accounts rider demo-rider --capacity 2
```

Provision each account once. Choose throwaway passwords when prompted. Keep the restaurant UUID. The default API is `http://localhost:8080`. Use the exact browser origin listed above. Loopback aliases and different ports are separate origins. Leave model credentials unset for the built-in support response.

1. Open three separate browser windows and keep them visible. Sign in as a customer, the restaurant and the rider. Roles come from `/api/auth/me`. Admin accounts have no web tools.
2. Create a test order with the restaurant UUID and the default ₹129.00 (12900 paise) and pin. Use **Copy order ID**. Open that UUID in the kitchen. The payment gate should prevent acceptance.
3. From the trusted terminal run the command below with the copied UUID. Requires Python 3.12 and uv. The helper signs the exact test event, sends it once to loopback, and verifies the paid receipt. For a different total supply `--amount` in paise. For local TLS supply an exact loopback `--origin` and a trusted `--ca` file. No financial transaction occurs.

```sh
uv run --locked python scripts/pay_test_order.py ORDER_UUID
```

4. **Accept order** in the kitchen. On the rider screen choose **Start simulated GPS** and **Look for offers**. **Mark ready** in the kitchen. Accept the offer and confirm pickup. To show stale GPS, stop sharing for 60 seconds, select the movement path and start sharing again. Mark delivered and check the customer receipt. Stop looking, stop sharing and sign out.
5. For two stops, provision a second customer and repeat with two orders at (18.538, 73.86) and (18.5416, 73.86). Accept both before pickup. Check both customer windows and complete each pickup and delivery. To check independent orders use (18.502, 73.86) for the second pin, or start the API with batching off.
6. Test cancellation on another placed order. Try Escape in the confirmation and then submit a reason. The cancelled receipt omits the delivery history.

## Session and network boundaries

- Only `VITE_API_BASE_URL` is public. Use an exact HTTPS origin without a trailing slash, credentials, path, query or fragment. The only HTTP exception is the local default. No browser secrets, device location, cookies, third-party imagery or persistent order storage are needed.
- Reloading signs you out. Keep a copy of the order ID for reopening. Checkout locks the body and key after an ambiguous send. Use **Retry same order** within that tab. A deliberate new attempt has a different key.
- The customer opens one authenticated streaming fetch. SSE comments are transport activity only. A missing drop reference on a reopened order means text-only tracking. Expired fixes, lost connections and final receipts suppress coordinates and estimates. A terminal event or sign-out ends tracking. A stopped connection has manual reconnect.
- The kitchen reads one ticket. Pending payment refreshes every five seconds for up to twelve foreground checks. For later changes use refresh or return to the tab.
- The simulator sends serialized synthetic fixes every five seconds in the foreground. Hiding the tab stops sharing and requires a deliberate restart. Offers refresh only while looking, once per second, slowing after 60 empty responses. Stop looking when full. The identity response omits rider capacity and the offers endpoint omits expiry. The server enforces both. Use **Reopen an assignment** after signing back in. The API has no general order, assignment or kitchen queue endpoint.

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
