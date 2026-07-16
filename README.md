# token_prehook

A CoCo Desktop `PreToolUse` hook that intercepts `AI_COMPLETE` SQL statements before execution, estimates token usage and cost via a 10-row sample, and blocks queries that exceed a configurable spend limit.

## How it works

1. Fires before every `snowflake_sql_execute` tool call in CoCo Desktop
2. Parses the SQL with `sqlglot` to detect `AI_COMPLETE` calls
3. If found, runs two preliminary queries against Snowflake:
   - **Input sample**: `AI_COUNT_TOKENS` on 10 rows → average input tokens/row
   - **Output sample**: real `AI_COMPLETE` on 10 rows + `AI_COUNT_TOKENS` on responses → average output tokens/row
4. Runs `COUNT(*)` on the full source to get total row count
5. Extrapolates total tokens → AI Credits → USD using the rate table in the script
6. **Allows** if estimated cost ≤ `SPEND_LIMIT_USD`, **blocks** if over

## Configuration

At the top of `ai_token_estimate.py`:

```python
AI_CREDIT_PRICE_USD = 2.00   # $2.00/AI Credit (global routing), $2.20 for regional
SPEND_LIMIT_USD = 1000.00    # Block queries estimated to cost more than this
```

Rates are sourced from Snowflake Service Consumption Table 6a (July 2026). Update `CREDIT_RATES` when new model pricing is published.

## Installation

### 1. Copy the script

```bash
mkdir -p ~/.snowflake/cortex/hooks
cp ai_token_estimate.py ~/.snowflake/cortex/hooks/
chmod +x ~/.snowflake/cortex/hooks/ai_token_estimate.py
```

### 2. Install dependencies

```bash
pip install sqlglot snowflake-connector-python
```

### 3. Add the hook in CoCo Desktop

Open **Agent Settings → Hooks** and add:

```json
{
  "event": "PreToolUse",
  "matcher": "snowflake_sql_execute",
  "hook": {
    "type": "command",
    "command": "python3 ~/.snowflake/cortex/hooks/ai_token_estimate.py",
    "timeout": 45
  }
}
```

## Example output

**Allowed:**
```
[Token Estimate — based on 10-row sample] Model: llama3.3-70b | Avg input: 320 tokens/row |
Avg output: 148 tokens/row | Total rows: 4,500 | Est. input tokens: ~1,440,000 |
Est. output tokens: ~666,000 | Est. credits: ~0.9154 (0.6221 input + 0.2876 output) |
Est. cost: ~$1.83 USD | Proceeding.
```

**Blocked:**
```
[BLOCKED — Estimated cost exceeds $1,000 limit] Model: claude-opus-4-7 | ... |
Est. cost: ~$1,842.00 USD | Query has been blocked. Reduce the dataset, add a stricter
WHERE clause, or use a cheaper model.
```

## Limitations

- Only handles `AI_COMPLETE` (not `AI_CLASSIFY`, `AI_SENTIMENT`, etc.)
- SQL parsing via `sqlglot` covers common patterns; complex CTEs or subquery prompts may not be detected
- Output token estimate is based on 10 real `AI_COMPLETE` calls — a small real token cost is incurred
- Does not cover SQL run outside CoCo Desktop (Snowsight, SnowSQL, etc.)
- `$2.00/credit` assumes global routing — change `AI_CREDIT_PRICE_USD` to `2.20` for regional routing
