# Other models' eval results

Each folder is one model, run through the same frozen prompts, agent and checks as Haiku 4.5, on the cached Textract output (only the model calls are new). See "Comparing other models" in the main README for the tables and caveats.

| Folder | Model id (Bedrock route) | Runs |
|---|---|---|
| `kimi-k3.1/` | `us.moonshotai.kimi-k3.1` (US cross-region profile) | dev invoices and claims; held-out claims once (post-hoc) |
| `nova-pro/` | `amazon.nova-pro-v1:0` (in-region) | dev invoices and claims |

Files per document type (`<split>` is `dev` or `heldout`):

- `structuring_only_<split>.json`: Textract + that model's structuring call, no agent. Written by `run_eval --approach haiku` (the approach is named after the default model) with `BEDROCK_MODEL_ID` set to the model above, then renamed so it is not mistaken for a Haiku result.
- `agent_v2_<split>.json` (invoices) and `agent_<split>.json` (claims): the full pipeline with that model in every model call (structuring, corrections, image check).

The Haiku results are in `results/invoice/` and `results/cms1500/`.
