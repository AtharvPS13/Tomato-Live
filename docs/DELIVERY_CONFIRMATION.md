# Private delivery confirmation

Optional handoff verification prevents a rider from marking an order delivered without the customer's code. No phone number, name or new personal data is exchanged. It is a confirmation of shared possession of the code, not proof of physical presence.

Set `ENABLE_HANDOFF_CODE=true` on the API and recreate the service. It defaults to false, retaining the judge's original contract. No schema migration or dispatch changes are required.

1. After pickup, the customer opens tracking and chooses **Show delivery code**. Alternatively call `GET /api/orders/{id}/handoff` using the customer's token. The response contains a ten-character code and is private, with no caching.
2. The customer gives the code to the assigned rider at the handoff. The rider enters it before **Mark delivered**, or includes `handoff_code` in the normal status request with `status: "DELIVERED"`.
3. A missing or incorrect code returns 422 for the active assigned rider. A correct code goes through the existing transactional transition; concurrent delivery attempts cannot release a slot twice.
4. The code cannot be retrieved after delivery or cancellation. It is derived from a domain-separated HMAC of the order ID using the existing signing key (50 bits of output). It is never stored, logged or included in tracking. Rotating that key changes outstanding codes, so customers must retrieve them again.

The setting is service-wide and affects in-flight deliveries when enabled. Use an isolated demo or enable before admitting new deliveries. Keep the setting disabled when testing the original automatic evaluation contract. The integration tests exercise ownership, replay, parallel completion, invalid codes and reservation accounting.
