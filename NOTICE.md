# Third-Party Notices

The 404-subnet codebase is licensed under MIT (see [LICENSE](./LICENSE)). It depends on
third-party models and software whose licenses operators must comply with at deployment
time. This file lists the components that carry attribution or non-MIT redistribution
terms; standard MIT/Apache/BSD-licensed Python and Node dependencies are covered by
their own packages' LICENSE files inside `.venv/` and `node_modules/` respectively.

---

## GPT-6.3 Astra (OpenAI) — duel judge

- **Component:** `gpt-6.3-astra` with high reasoning effort.
- **Used in:** `judge-service/judge_service/judges/astra.py` via a Codex subscription.
  Model weights are hosted by OpenAI.

## Three.js (MPL-2.0) — used by render-service-js to render Three.js modules

- **Component:** `three` npm package, plus standard three loaders and helpers.
- **Used in:** `render-service-js/` (Node.js + Puppeteer rendering pipeline).
- **License:** MPL-2.0 (Mozilla Public License). Bundled per `render-service-js/
  node_modules/three/LICENSE`.

## Bittensor (MIT) — used by submission-collector to read on-chain submissions

- **Component:** `bittensor` Python package.
- **Used in:** `submission-collector/submission_collector/collection_iteration.py`.
- **License:** MIT (Opentensor Foundation).

## OpenAI Python SDK (Apache-2.0)

- **Component:** `openai` Python package used by the witness client for request
  and response types.
- **License:** Apache-2.0 (OpenAI).

---

## Operator obligations

Honor the attribution requirements of any model whose output you publish or
redistribute downstream.
