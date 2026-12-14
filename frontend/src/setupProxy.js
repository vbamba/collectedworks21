// frontend/src/setupProxy.js — dev server only (`npm start`); not part of the build.
// NEW (2026-12-13): send Savitri share links (/savitri/<book>/<canto>/<line>)
// to Flask, which redirects them to the canto with ?line=N. package.json's
// "proxy" only forwards non-HTML requests, so a link opened in a browser tab
// got the React app instead — which has no /savitri route — and a blank page.
// In production nginx does this routing (docs/DEPLOY.md § 2.5e).
const { createProxyMiddleware } = require('http-proxy-middleware');

module.exports = function (app) {
  app.use('/savitri', createProxyMiddleware({ target: 'http://127.0.0.1:5001' }));
};
