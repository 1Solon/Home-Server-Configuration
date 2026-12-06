// Workaround for firecrawl/firecrawl#6133: firecrawl-py injects storeInCache
// and maxAge defaults that self-hosted Firecrawl v2 strict schemas reject.
// Remove this preload once upstream fixes #6133 or releases #6134 and clients
// pick it up.
"use strict";

const bodyParser = require(
  require.resolve("body-parser", { paths: [process.cwd()] }),
);
const origJson = bodyParser.json;

function stripCacheKeys(body) {
  if (!body || typeof body !== "object") {
    return;
  }
  delete body.storeInCache;
  delete body.maxAge;
  if (body.scrapeOptions && typeof body.scrapeOptions === "object") {
    delete body.scrapeOptions.storeInCache;
    delete body.scrapeOptions.maxAge;
  }
}

Object.defineProperty(bodyParser, "json", {
  configurable: true,
  enumerable: true,
  writable: true,
  value: function (...args) {
    const middleware = origJson.apply(this, args);
    return function (req, res, next) {
      middleware(req, res, (err) => {
        if (!err && typeof req.url === "string" && req.url.startsWith("/v2/")) {
          stripCacheKeys(req.body);
        }
        next(err);
      });
    };
  },
});
