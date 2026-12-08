# Django case workspace

The browser keeps the case, selected run and current question visible while Django resolves the signed-in user's domain identity. [Routes](covenant_web/urls.py) dispatch HTML reads to [UI views](deals/ui_views.py) and JSON commands to [API views](deals/api_views.py). Both call the shared [application services](../ai/src/covenant_ai/app/README.md).

## Following a release click

1. [Templates](deals/templates/deals/) provide the case and report workspace. [Report canvas](deals/static/deals/modules/report-canvas.js) loads the preview, compares its content hash and presents the revision for confirmation.
2. The [API module](deals/static/deals/modules/api.js) sends a same-origin request with CSRF protection. Django session handling and [actor resolution](deals/auth_service.py) identify the caller. [Settings](covenant_web/settings.py) and [middleware](covenant_web/middleware.py) govern the request boundary.
3. The release handler passes the preview binding to the service. The server verifies the live assignment, permission and history. A stale preview needs a refresh and another inspection. An authorization denial needs an eligible actor. The stored client Markdown becomes downloadable after successful release.

## Extending the workspace

Add the URL, view and service call together so a direct API request obeys the same rules as the button. Use existing [design tokens](deals/static/deals/styles/tokens.css) and [layout rules](deals/static/deals/styles/layout.css) for new panels. Check narrow and wide layouts, focus order and exact financial values in the details view. [Web tests](deals/tests.py) cover request behavior and [browser tests](deals/test_browser_e2e.py) cover the rendered interaction.

[Django migrations](deals/migrations/) own the web authentication integration. The domain schema has a [separate owner](../docs/architecture.md). [Management commands](deals/management/commands/) provision demo accounts, generate local secrets and unlock login. Use the [operations guide](../docs/ops.md) for prerequisites.
