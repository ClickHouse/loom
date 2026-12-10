# Captured conflict simulation

The seven-day model compares the resolver's default `manual_review` policy with the captured
row opt-in for settling high-confidence updates between authenticated captured rows. Both arms
keep the namespace policy at `manual_review`, as required while capture credentials or rows
exist. It uses the production decision helpers and fixed verdicts; it does not call an LLM or
ClickHouse.

Run it from the repository root:

```bash
uv run --locked --extra code python scripts/ops/simulate_captured_conflicts.py
```

## Results

| Scenario | Captured rows | Human-reviewable pairs, default | Human-reviewable pairs, opt-in | All automatic settlements, default | All automatic settlements, opt-in | Captured-policy settlements, opt-in |
| -------- | ------------: | ------------------------------: | -----------------------------: | ---------------------------------: | --------------------------------: | ----------------------------------: |
| Light    |           700 |                             548 |                            317 |                                  0 |                               231 |                                 231 |
| Steady   |         1,750 |                           1,388 |                            741 |                                  0 |                               647 |                                 647 |
| Surge    |         3,500 |                           2,794 |                          1,474 |                                  0 |                             1,320 |                               1,320 |

At 2,000 reviews per sitting, the default surge exceeded capacity by 794 pairs.
The other five runs stayed within capacity. No run automatically settled a genuine contradiction.
The model produced no failed resolver jobs and left no resolver work pending.

## Model inputs and limits

- Seven days of seeded synthetic cases use fixed resolver verdicts and confidence scores.
- Resolver batches contain 40 rows, concurrency is 8, bursts last at most 300 seconds, and a
  row gets at most three attempts.
- A daily resolver call cap stands in for the namespace cost-share limit; it is not a provider
  price estimate.
- Review capacity is an input, not a measured operator rate. The generated workload contains
  no Undo events.
- Synthetic case mixes and fixed verdicts do not represent production distributions. The model
  excludes database races, provider latency distributions, and real restore writes.
