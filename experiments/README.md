# Experiments

`veridone-eval` writes each run to `mock/<timestamp>/` or `live/<timestamp>/`:

- `manifest.json`: mode, models, thresholds, scenario hash and options
- `summary.json`: metrics per configuration
- `episodes.jsonl`: every receipt and grade

Numbered experiments such as `E001/` are tracked and include a `report.md`.

Git ignores the output of ordinary runs. To publish a live run, copy it somewhere tracked and keep its
manifest. Never move results between `mock` and `live`.
