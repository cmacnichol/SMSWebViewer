// Starts Swagger UI on /docs. A file of its own, because the browser doesn't run scripts inside a page.
SwaggerUIBundle({
    url: document.getElementById('swagger-ui').dataset.api,
    dom_id: '#swagger-ui',
    deepLinking: true,
    showExtensions: true,
    showCommonExtensions: true,
});
