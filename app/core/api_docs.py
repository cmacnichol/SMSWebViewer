"""The pages about the API, drawn in the browser by Swagger UI (/docs) and Redoc (/redoc).

Unlike the libraries of the main page, these two aren't bundled, because they are 3 MB and few people need them. They
are the only thing that the app loads from another site. The address has an exact version, and browsers refuse a file
that doesn't have the checksum given here, which comes from the package on npm.

FastAPI can make both pages, but without checksums, and with a script inside the page, which the policy forbids.
"""

from fastapi.responses import HTMLResponse

from app.core.browser_security import content_policy

SWAGGER_SCRIPT = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0/swagger-ui-bundle.js"
SWAGGER_SCRIPT_CHECKSUM = "sha384-fUpRgC19yPykTqzdrUbdAg8NTiu16NEKf9U12J+IJWCg8/1mEI8f2+PEIz60Wyd+"
SWAGGER_STYLE = "https://cdn.jsdelivr.net/npm/swagger-ui-dist@5.36.0/swagger-ui.css"
SWAGGER_STYLE_CHECKSUM = "sha384-z/AtSaOHGn5MJ5auAHXUypohywlIWLBZo1jeGmhdpVIbCnFhxAH92cwdV41oyINc"
REDOC_SCRIPT = "https://cdn.jsdelivr.net/npm/redoc@2.5.4/bundles/redoc.standalone.js"
REDOC_SCRIPT_CHECKSUM = "sha384-w447zOpYfw/1Tv/5AK9NfHTlQIqE3RVR6KY62jCyy9zNDgO64cMwGGP1Fj0zJVf5"

PAGE = """<!doctype html>
<html lang="en">
  <head>
    <meta charset="UTF-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1.0" />
    <title>{title}</title>
    {style}
  </head>
  <body style="margin: 0">
    {body}
  </body>
</html>
"""


def swagger_page(title: str) -> HTMLResponse:
    html = PAGE.format(
        title=title,
        style=f'<link rel="stylesheet" href="{SWAGGER_STYLE}" integrity="{SWAGGER_STYLE_CHECKSUM}" crossorigin />',
        body=f"""<div id="swagger-ui" data-api="/openapi.json"></div>
    <script src="{SWAGGER_SCRIPT}" integrity="{SWAGGER_SCRIPT_CHECKSUM}" crossorigin></script>
    <script src="/static/api-docs.js"></script>""",
    )
    policy = content_policy(script_src=f"'self' {SWAGGER_SCRIPT}", style_src=f"'unsafe-inline' {SWAGGER_STYLE}")
    return HTMLResponse(html, headers={"Content-Security-Policy": policy})


def redoc_page(title: str) -> HTMLResponse:
    html = PAGE.format(
        title=title,
        style="",
        body=f"""<redoc spec-url="/openapi.json"></redoc>
    <script src="{REDOC_SCRIPT}" integrity="{REDOC_SCRIPT_CHECKSUM}" crossorigin></script>""",
    )
    # Its search runs in the background, from a script that it makes itself. The browser refuses its logo, which comes
    # from yet another site and can't be checked. The page then leaves it out.
    policy = content_policy(script_src=REDOC_SCRIPT, worker_src="blob:")
    return HTMLResponse(html, headers={"Content-Security-Policy": policy})
