import time
from app import get_db_engine, build_bi_agent

TEST_QUESTIONS = [
    "What is the total revenue across all delivered orders?",
    "Top 5 customer states by total order count.",
    "Average order value (AOV) by payment type.",
    "Top 5 product categories by total freight value.",
    "Monthly order count trend in 2017 and 2018.",
    "Average customer review score per product category (top 10).",
    "Percentage of orders delivered after the estimated delivery date.",
    "Top 5 sellers by total revenue generated.",
    "Average number of installments used per payment type.",
    "Compare average delivery days between SP and RJ states.",
    "Which city has the highest number of unique customers?",
    "What is the cancellation rate across all orders?",
    "Top 5 product categories by average product price.",
    "Total payment value grouped by payment type.",
    "How many orders had a review score of 1 vs 5?"
]

def run_evaluation():
    engine, db_label = get_db_engine(silent=True)
    print(f"\n🔌 Connected to: {db_label}")
    print(f"🚀 Running {len(TEST_QUESTIONS)}-Query Evaluation Benchmark...\n" + "-"*55)

    agent = build_bi_agent(engine, db_label)
    first_pass_success = 0
    total_success = 0

    for i, q in enumerate(TEST_QUESTIONS, 1):
        res = agent.invoke({"question": q, "trace_logs": []})
        failed = bool(res.get("sql_error")) or len(res.get("data_records", [])) == 0
        attempts = res.get("retry_count", 1)

        if not failed:
            total_success += 1
            if attempts == 1:
                first_pass_success += 1
                status = "✅ PASS (1st Try)"
            else:
                status = f"🔄 PASS (Self-Corrected in {attempts} tries)"
        else:
            status = f"❌ FAIL ({res.get('sql_error', 'Empty Result')})"

        print(f"[{i:02d}/{len(TEST_QUESTIONS)}] {status} | {q}")
        time.sleep(2)

    n = len(TEST_QUESTIONS)
    print("-" * 55)
    print(f"📊 First-Pass Accuracy:          {first_pass_success}/{n} ({first_pass_success / n * 100:.1f}%)")
    print(f"🎯 Post-Self-Correction Accuracy: {total_success}/{n} ({total_success / n * 100:.1f}%)\n")

if __name__ == "__main__":
    run_evaluation()