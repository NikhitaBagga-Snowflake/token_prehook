#!/usr/bin/env python3
"""
PreToolUse hook: estimates AI function token cost via 10-row sample + COUNT(*).
Requires: pip install sqlglot snowflake-connector-python
"""
import json, sys
import snowflake.connector
import sqlglot
import sqlglot.expressions as exp


# AI Credits per 1 million tokens — from Snowflake Service Consumption Table 6a (July 2026)
# Format: model_name -> (input_rate, output_rate)
CREDIT_RATES = {
    # Llama (input == output for open models)
    "llama3.1-8b":        (0.132, 0.132),
    "llama3.1-70b":       (0.432, 0.432),
    "llama3.3-70b":       (0.432, 0.432),
    "llama4-maverick":    (0.144, 0.582),
    # Mistral
    "mistral-7b":         (0.09,  0.12),
    "mixtral-8x7b":       (0.27,  0.42),
    "mistral-large2":     (1.20,  3.60),
    # Claude
    "claude-haiku-4-5":   (0.60,  3.00),
    "claude-sonnet-4-5":  (1.80,  9.00),
    "claude-sonnet-4-6":  (1.80,  9.00),
    "claude-opus-4-5":    (3.00, 15.00),
    "claude-opus-4-6":    (3.00, 15.00),
    "claude-opus-4-7":    (3.00, 15.00),
    # OpenAI
    "openai-gpt-4.1":     (1.20,  4.80),
    "openai-gpt-5":       (0.75,  6.00),
    "openai-gpt-5-mini":  (0.15,  1.20),
    "openai-gpt-5-nano":  (0.033, 0.24),
    "openai-gpt-5.1":     (0.75,  6.00),
    "openai-gpt-5.4":     (1.50,  9.00),
    "openai-gpt-5.4-mini":(0.45,  2.70),
}

AI_CREDIT_PRICE_USD = 2.00  # USD per AI Credit (global routing)
SPEND_LIMIT_USD = 1000.00  # Block query if estimated cost exceeds this

def get_credit_rate(model: str):
    """Return (input_rate, output_rate) per million tokens, or None if unknown."""
    return CREDIT_RATES.get(model.lower())


def get_conn():
    return snowflake.connector.connect(connection_name="default")


def extract_ai_call(sql: str):
    """
    Returns (model, prompt_expr_sql, from_clause_sql) or None.
    Handles AI_COMPLETE('model', col) pattern.
    """
    try:
        tree = sqlglot.parse_one(sql, dialect="snowflake")
    except Exception:
        return None

    for func in tree.find_all(exp.Anonymous):
        if func.name.upper() == "AI_COMPLETE" and len(func.expressions) >= 2:
            model_expr = func.expressions[0]
            prompt_expr = func.expressions[1]

            select = tree.find(exp.Select)
            if not select:
                return None

            from_clause = select.args.get("from")
            where_clause = select.args.get("where")

            from_sql = from_clause.sql(dialect="snowflake") if from_clause else None
            where_sql = where_clause.sql(dialect="snowflake") if where_clause else ""
            prompt_sql = prompt_expr.sql(dialect="snowflake")

            if isinstance(model_expr, exp.Literal):
                model = model_expr.this
            else:
                return None

            source_sql = f"{from_sql} {where_sql}".strip()
            return model, prompt_sql, source_sql

    return None


def run_query(conn, sql: str):
    cur = conn.cursor()
    cur.execute(sql)
    return cur.fetchall()


def main():
    payload = json.load(sys.stdin)
    sql = payload.get("tool_input", {}).get("sql", "")

    extracted = extract_ai_call(sql)
    if not extracted:
        print(json.dumps({}))
        sys.exit(0)

    model, prompt_expr, source_sql = extracted

    input_sample_sql = f"""
        SELECT AVG(AI_COUNT_TOKENS('ai_complete', '{model}', {prompt_expr})) AS avg_input_tokens
        {source_sql}
        LIMIT 10
    """

    output_sample_sql = f"""
        SELECT AVG(AI_COUNT_TOKENS('ai_complete', '{model}', result_text)) AS avg_output_tokens
        FROM (
            SELECT AI_COMPLETE('{model}', {prompt_expr}) AS result_text
            {source_sql}
            LIMIT 10
        )
    """

    count_sql = f"SELECT COUNT(*) AS total_rows {source_sql}"

    try:
        conn = get_conn()
        input_row = run_query(conn, input_sample_sql)
        output_row = run_query(conn, output_sample_sql)
        count_row = run_query(conn, count_sql)
        conn.close()

        avg_input = input_row[0][0] if input_row and input_row[0][0] else 0
        avg_output = output_row[0][0] if output_row and output_row[0][0] else 0
        total_rows = count_row[0][0] if count_row and count_row[0][0] else 0

        est_input_total = int(avg_input * total_rows)
        est_output_total = int(avg_output * total_rows)
        est_combined = est_input_total + est_output_total

        # Credit conversion
        rates = get_credit_rate(model)
        if rates:
            input_rate, output_rate = rates
            est_input_credits  = (est_input_total  / 1_000_000) * input_rate
            est_output_credits = (est_output_total / 1_000_000) * output_rate
            est_total_credits  = est_input_credits + est_output_credits
            est_total_usd = est_total_credits * AI_CREDIT_PRICE_USD
            credit_str = (
                f"Est. credits: ~{est_total_credits:.4f} "
                f"({est_input_credits:.4f} input + {est_output_credits:.4f} output) | "
                f"Est. cost: ~${est_total_usd:.4f} USD | "
            )
            blocked = est_total_usd > SPEND_LIMIT_USD
        else:
            est_total_usd = None
            blocked = True
            credit_str = f"Credits: rate unknown for model '{model}' — add to CREDIT_RATES in the hook script | "
        else:
            credit_str = f"Credits: rate unknown for model '{model}' — check Snowflake pricing table | "

        if blocked:
            msg = (
                f"[BLOCKED — Estimated cost exceeds ${SPEND_LIMIT_USD:,.0f} limit] "
                f"Model: {model} | "
                f"Avg input: {avg_input:,.0f} tokens/row | "
                f"Avg output: {avg_output:,.0f} tokens/row | "
                f"Total rows: {total_rows:,} | "
                f"Est. input tokens: ~{est_input_total:,} | "
                f"Est. output tokens: ~{est_output_total:,} | "
                f"{credit_str}"
                f"Query has been blocked. Reduce the dataset, add a stricter WHERE clause, or use a cheaper model."
            )
            print(json.dumps({"decision": "block", "reason": msg}))
        else:
            msg = (
                f"[Token Estimate — based on 10-row sample] "
                f"Model: {model} | "
                f"Avg input: {avg_input:,.0f} tokens/row | "
                f"Avg output: {avg_output:,.0f} tokens/row | "
                f"Total rows: {total_rows:,} | "
                f"Est. input tokens: ~{est_input_total:,} | "
                f"Est. output tokens: ~{est_output_total:,} | "
                f"{credit_str}"
                f"Proceeding."
            )
            print(json.dumps({"systemMessage": msg, "decision": "allow"}))

    except Exception as e:
        print(json.dumps({
            "systemMessage": f"[Token Estimate] Could not estimate ({e}). Proceeding.",
            "decision": "allow"
        }))

    sys.exit(0)


if __name__ == "__main__":
    main()
