# Grok Cloud Agents

Backup of Trevor Pomedli's Grok Bot agent setups (concise prompt files).  
Live FOMO desk rules snapshot: Wed Dec 23, 2026 (`/workspace/fomo-desk/RULES.md`; Brain sizing and exposure cap approved 2026-12-22).  
Do not change live desk settings without Trevor's approval. No secrets in this repo.

## Agents

| Agent | File | Role |
|---|---|---|
| FOMO Scanner | [agents/fomo-scanner.md](agents/fomo-scanner.md) | New-pool watch, L1–L3 filter, feed Analyst |
| FOMO Analyst | [agents/fomo-analyst.md](agents/fomo-analyst.md) | 8-layer checks + score; pass only 8/8 to Brain |
| FOMO Brain | [agents/fomo-brain.md](agents/fomo-brain.md) | Size only; never picks coins |
| FOMO Executor | [agents/fomo-executor.md](agents/fomo-executor.md) | Dip-entry buys + take-profit; locked size |
| FOMO Risk | [agents/fomo-risk.md](agents/fomo-risk.md) | Exit guard; stop only tightens |
| Trading Agent Tatiana | [agents/trading-agent-tatiana.md](agents/trading-agent-tatiana.md) | Separate single-process paper desk |
| New test Shania | [agents/new-test-shania.md](agents/new-test-shania.md) | Separate test trading agent (thin setup) |
| Homestead Sample Pages | [agents/homestead-sample-pages.md](agents/homestead-sample-pages.md) | One-shot ~20 recipe page batch |
| Homestead Recipe Formatter | [agents/homestead-recipe-formatter.md](agents/homestead-recipe-formatter.md) | Daily 10-page recipe book digitization |

Desk-wide FOMO rules: [shared/fomo-desk.md](shared/fomo-desk.md).
