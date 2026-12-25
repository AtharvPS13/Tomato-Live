# AI usage log

[Project README](README.md) · [Architecture](ARCHITECTURE.md)

This log records how AI tools were used during the Tomato Live project and how their outputs were checked. It also distinguishes development assistance from the optional Gemini integration available to users of the application.

| Area | Tools and contribution | Verification / project decisions |
| --- | --- | --- |
| Requirements and architecture | ChatGPT and Gemini helped interpret the brief, compare dispatch approaches, choose the storage and deployment direction, and refine the architecture. | I set the project priorities, cost constraint and feature scope, and asked for trade-off comparisons before implementation. |
| Backend implementation | Coding assistants contributed to Python handlers, SQL migrations, queue processing, GPS and SSE tracking, payment validation, and support tooling. | Reviewed PRs, requested fixes, and used integration tests and reservation audits to check concurrency, replay and authorization. |
| Bonus and additional features | Used AI assistance to plan and implement bounded surge wakeups, route batching, optional rate limits and experiments with GPS-based pickup estimates. | Asked to preserve dispatch latency and the nearest-rider contract. Compared behavior and performance with flags off and on where applicable. |
| Web client and deployment | Used AI-assisted implementation plans and coding assistance for the React interfaces, hosted release configuration, deployment checks and troubleshooting. | Chose the deployment constraints and reviewed the setup and demo flow. |
| Documentation and testing | AI helped draft and revise technical docs, review code, write tests, and interpret simulator results. | Checked repository state, CI outcomes, and the live sample and readiness links. |

## AI feature inside the application

The optional Gemini feature helps select grounded support tools for order status and delay questions. The server enforces order ownership, validates tool selection and builds the final response from committed order data. A deterministic local-tool path is used when the provider is disabled, unavailable or returns invalid output.

[Support implementation](tomato/support.py) · [Tool tests](tests/test_support.py) · [CI history](https://github.com/AtharvPS13/Tomato-Live/actions)

The commit and PR history records code changes and reviews. The architecture guide explains the rationale, limitations and safeguards behind the selected design.
