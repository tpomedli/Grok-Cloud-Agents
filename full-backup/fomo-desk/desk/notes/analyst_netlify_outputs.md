# Analyst outputs -> public Netlify site
Site: fomo-analyst (id 277691c9-680a-4ae6-b34b-0c9f252e8a12), https://fomo-analyst.netlify.app  (PUBLIC, no password)
Files: public/decisions/<mint>.json, public/decisions-summary.json, public/dryrun-<mint>.json, public/index.html
Every file is redacted and leak-checked before write; deploy leak-checks the public tree again before upload.
Code: analyst/site_export.py (export on each decision; loop calls maybe_deploy(): deploy only if content changed, >=10 min apart).
CLI: python3 -m analyst.site_export backfill|deploy|status
Deploy credential (chmod 600): secrets/analyst_netlify_deploy.env (NETLIFY_MCP_PROXY_PATH). If it expires, deploys fail closed (logged as site_deploy_failed); ask the bot to re-run the Netlify deploy-site op and replace the token in that file.
