import os
import sqlite3
from typing import TypedDict, List, Optional, Literal
import pandas as pd
import sqlglot
from sqlglot import exp
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, inspect, text
from dotenv import load_dotenv
from langchain_groq import ChatGroq
from langgraph.graph import StateGraph, START, END

load_dotenv()

# =====================================================================
# 1. DATABASE CONNECTION & AUTOMATIC FALLBACK (POSTGRESQL -> SQLITE)
# =====================================================================
def get_db_engine(silent: bool = False):
    db_url = os.getenv("DATABASE_URL", "").strip()
    if db_url:
        try:
            engine = create_engine(db_url)
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            return engine, "PostgreSQL (Olist Production DB)"
        except Exception as e:
            if not silent:
                print(f"[WARNING] PostgreSQL connection failed ({e}). Falling back to embedded Olist sample SQLite DB.")

    sqlite_path = "olist_sample.db"
    engine = create_engine(f"sqlite:///{sqlite_path}")
    if not os.path.exists(sqlite_path):
        conn = sqlite3.connect(sqlite_path)
        cur = conn.cursor()
        cur.executescript("""
        CREATE TABLE olist_orders (
            order_id TEXT PRIMARY KEY, customer_id TEXT, order_status TEXT,
            order_purchase_timestamp TEXT, order_delivered_customer_date TEXT,
            order_estimated_delivery_date TEXT
        );
        CREATE TABLE olist_order_items (
            order_id TEXT, order_item_id INT, product_id TEXT,
            seller_id TEXT, price REAL, freight_value REAL
        );
        CREATE TABLE olist_products (
            product_id TEXT PRIMARY KEY, product_category_name TEXT
        );
        CREATE TABLE olist_customers (
            customer_id TEXT PRIMARY KEY, customer_city TEXT, customer_state TEXT
        );
        INSERT INTO olist_customers VALUES
            ('c1','Sao Paulo','SP'),('c2','Rio de Janeiro','RJ'),('c3','Belo Horizonte','MG'),
            ('c4','Sao Paulo','SP'),('c5','Curitiba','PR'),('c6','Rio de Janeiro','RJ');
        INSERT INTO olist_products VALUES
            ('p1','health_beauty'),('p2','computers_accessories'),
            ('p3','bed_bath_table'),('p4','watches_gifts');
        INSERT INTO olist_orders VALUES
            ('o1','c1','delivered','2025-07-10','2025-07-15','2025-07-18'),
            ('o2','c2','delivered','2025-07-18','2025-07-29','2025-07-25'),
            ('o3','c3','delivered','2025-08-05','2025-08-10','2025-08-12'),
            ('o4','c4','delivered','2025-08-22','2025-09-04','2025-08-30'),
            ('o5','c5','delivered','2025-09-12','2025-09-16','2025-09-20'),
            ('o6','c6','delivered','2025-09-25','2025-10-08','2025-10-02');
        INSERT INTO olist_order_items VALUES
            ('o1',1,'p1','s1',120.0,15.0),('o2',1,'p2','s2',450.0,32.0),
            ('o3',1,'p3','s1',89.9,14.0),('o4',1,'p2','s2',520.0,35.0),
            ('o5',1,'p4','s3',210.0,18.0),('o6',1,'p2','s2',490.0,34.0);
        """)
        conn.commit()
        conn.close()
    return engine, "SQLite (Embedded Olist Sample)"

# =====================================================================
# 2. PYDANTIC SCHEMAS FOR STRUCTURED LLM OUTPUTS
# =====================================================================
class SQLGenerationOutput(BaseModel):
    reasoning: str = Field(description="Step-by-step logic for selecting tables, joins, and filters.")
    sql_query: Optional[str] = Field(
        default=None,
        description="A single valid read-only SELECT SQL query, or null if required tables/columns are missing."
    )

class InsightOutput(BaseModel):
    executive_summary: str = Field(description="Concise 3-4 sentence root-cause business summary with numbers.")
    chart_type: Literal["bar", "line", "none"] = Field(description="Best chart type for the returned dataset.")
    x_col: Optional[str] = Field(default=None, description="Exact column name for the X-axis.")
    y_col: Optional[str] = Field(default=None, description="Exact numeric column name for the Y-axis.")
    chart_title: Optional[str] = Field(default=None, description="Clear business title for the chart.")

# =====================================================================
# 3. LANGGRAPH AGENT STATE DEFINITION
# =====================================================================
class AgentState(TypedDict):
    question: str
    dialect: str
    schema_context: str
    sql_query: str
    sql_error: Optional[str]
    retry_count: int
    data_records: List[dict]
    columns: List[str]
    executive_summary: str
    chart_config: dict
    trace_logs: List[str]

# =====================================================================
# 4. SQL AST GUARDRAIL (BLOCKS ALL NON-SELECT / DESTRUCTIVE QUERIES)
# =====================================================================
def validate_readonly_sql(query: str, dialect: str) -> tuple[bool, str]:
    cleaned = query.strip().rstrip(";")
    if not cleaned:
        return False, "Empty SQL query generated."
    try:
        parsed = sqlglot.parse(cleaned, read=dialect)
        if len(parsed) != 1:
            return False, "Only a single SELECT statement is allowed."
        stmt = parsed[0]
        if not isinstance(stmt, (exp.Select, exp.Union)):
            return False, f"Security Block: Only SELECT queries are permitted (detected {type(stmt).__name__})."
        forbidden = (exp.Drop, exp.Delete, exp.Update, exp.Insert, exp.Alter, exp.Create, exp.Command)
        for node in stmt.walk():
            if isinstance(node, forbidden):
                return False, f"Security Block: Forbidden SQL operation {type(node).__name__} detected."
        return True, "Valid read-only SELECT query."
    except Exception as e:
        return False, f"SQL Syntax/Parse Error: {str(e)}"

# =====================================================================
# 5. LANGGRAPH NODES & CONDITIONAL ROUTING
# =====================================================================
def build_bi_agent(engine, db_label: str):
    dialect = "postgres" if "PostgreSQL" in db_label else "sqlite"
    llm = ChatGroq(model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"), temperature=0)

    def inspect_schema_node(state: AgentState) -> dict:
        inspector = inspect(engine)
        tables = inspector.get_table_names()
        schema_lines = []
        for table in tables:
            cols = inspector.get_columns(table)
            col_desc = ", ".join([f"{c['name']} ({c['type']})" for c in cols])
            schema_lines.append(f"Table `{table}`: {col_desc}")
        schema_str = "\n".join(schema_lines)
        log = f"[Schema Inspector] Loaded {len(tables)} tables from {db_label}."
        return {
            "dialect": dialect,
            "schema_context": schema_str,
            "retry_count": 0,
            "trace_logs": state.get("trace_logs", []) + [log]
        }

    def generate_sql_node(state: AgentState) -> dict:
        structured_llm = llm.with_structured_output(SQLGenerationOutput, method="json_mode")
        error_feedback = ""
        if state.get("sql_error"):
            error_feedback = (
                f"\nPREVIOUS ATTEMPT FAILED!\nFailed SQL: {state['sql_query']}\n"
                f"Database/Guardrail Error: {state['sql_error']}\n"
                "Fix the exact column names, joins, or syntax error and return a valid query."
            )

        prompt = f"""You are a Senior Data Analyst writing {dialect.upper()} SQL for the Olist E-Commerce database.
Database Schema:
{state['schema_context']}

Rules:
1. Write ONE read-only SELECT query to answer the user's question accurately.
2. Always alias aggregated columns cleanly (e.g., total_revenue, order_count, avg_delivery_days).
3. Limit results to at most 50 rows unless aggregating.
4. If the schema does NOT contain the required table/columns to answer the question, set "sql_query" to null and explain why in "reasoning".
5. Respond strictly in JSON with keys: "reasoning" and "sql_query".
{error_feedback}

User Question: {state['question']}"""

        result: SQLGenerationOutput = structured_llm.invoke(prompt)

        if not result.sql_query:
            return {
                "sql_query": "",
                "sql_error": f"Schema Limitation: {result.reasoning}",
                "retry_count": 3,
                "trace_logs": state["trace_logs"] + [f"[Schema Check] {result.reasoning}"]
            }

        attempt = state.get("retry_count", 0) + 1
        log = f"[SQL Generator - Attempt {attempt}]\n{result.sql_query}"
        return {
            "sql_query": result.sql_query,
            "retry_count": attempt,
            "trace_logs": state["trace_logs"] + [log]
        }

    def execute_and_validate_node(state: AgentState) -> dict:
        if state.get("sql_error") and not state.get("sql_query"):
            return {}

        query = state["sql_query"]
        is_safe, msg = validate_readonly_sql(query, state["dialect"])
        if not is_safe:
            log = f"[Guardrail Blocked Query] {msg}"
            return {"sql_error": msg, "trace_logs": state["trace_logs"] + [log]}

        try:
            with engine.connect() as conn:
                df = pd.read_sql_query(text(query), conn)
            log = f"[Execution Success] Retrieved {len(df)} rows and {len(df.columns)} columns."
            return {
                "sql_error": None,
                "data_records": df.to_dict(orient="records"),
                "columns": list(df.columns),
                "trace_logs": state["trace_logs"] + [log]
            }
        except Exception as e:
            err_msg = str(e).split("\n")[0]
            log = f"[Execution Error] {err_msg} — Routing back for self-correction..."
            return {"sql_error": err_msg, "trace_logs": state["trace_logs"] + [log]}

    def route_after_execution(state: AgentState) -> Literal["generate_sql", "synthesize_insights"]:
        if state.get("sql_error") and state.get("retry_count", 0) < 3:
            return "generate_sql"
        return "synthesize_insights"

    def synthesize_insights_node(state: AgentState) -> dict:
        if state.get("sql_error"):
            return {
                "executive_summary": f"Analysis stopped: {state['sql_error']}",
                "chart_config": {"chart_type": "none"},
                "trace_logs": state["trace_logs"] + ["[Agent Halted] Unable to execute valid query."]
            }

        df = pd.DataFrame(state["data_records"])
        if df.empty:
            return {
                "executive_summary": "The query executed cleanly, but no matching records were found for your criteria.",
                "chart_config": {"chart_type": "none"},
                "trace_logs": state["trace_logs"] + ["[Synthesizer] Empty result set."]
            }

        structured_llm = llm.with_structured_output(InsightOutput, method="json_mode")
        preview = df.head(15).to_markdown(index=False)
        prompt = f"""You are a Lead BI Analyst presenting findings to a business stakeholder.
User Question: {state['question']}
Executed SQL: {state['sql_query']}
Data Returned ({len(df)} total rows):
{preview}

Respond strictly in JSON with keys: "executive_summary", "chart_type" ("bar", "line", or "none"), "x_col", "y_col", and "chart_title".
Use EXACT column names from: {list(df.columns)}."""

        insight: InsightOutput = structured_llm.invoke(prompt)
        log = f"[Insight Synthesizer] Generated executive summary & '{insight.chart_type}' chart config."
        return {
            "executive_summary": insight.executive_summary,
            "chart_config": insight.model_dump(),
            "trace_logs": state["trace_logs"] + [log]
        }

    workflow = StateGraph(AgentState)
    workflow.add_node("inspect_schema", inspect_schema_node)
    workflow.add_node("generate_sql", generate_sql_node)
    workflow.add_node("execute_sql", execute_and_validate_node)
    workflow.add_node("synthesize_insights", synthesize_insights_node)

    workflow.add_edge(START, "inspect_schema")
    workflow.add_edge("inspect_schema", "generate_sql")
    workflow.add_edge("generate_sql", "execute_sql")
    workflow.add_conditional_edges(
        "execute_sql",
        route_after_execution,
        {"generate_sql": "generate_sql", "synthesize_insights": "synthesize_insights"}
    )
    workflow.add_edge("synthesize_insights", END)

    return workflow.compile()

# =====================================================================
# 6. INTERACTIVE TERMINAL CLI (NO STREAMLIT)
# =====================================================================
def run_cli():
    print("\n============================================================")
    print("  Autonomous E-Commerce BI & Root-Cause Analyst Agent (CLI)")
    print("============================================================")

    if not os.getenv("GROQ_API_KEY"):
        print("[ERROR] Missing GROQ_API_KEY in .env file. Please add it and restart.")
        return

    engine, db_label = get_db_engine()
    print(f"Connected Database: {db_label}")
    agent = build_bi_agent(engine, db_label)

    print("\nType your business question below (or type 'exit' to quit):")
    while True:
        try:
            question = input("\nQuestion > ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nExiting...")
            break

        if not question:
            continue
        if question.lower() in {"exit", "quit", "q"}:
            print("Goodbye!")
            break

        print("\nRunning LangGraph agent...\n" + "-" * 60)
        result = agent.invoke({"question": question, "trace_logs": []})

        print("--- AGENT EXECUTION TRACE ---")
        for step_log in result.get("trace_logs", []):
            print(step_log)
            print("-" * 40)

        print("\n--- EXECUTIVE BUSINESS SUMMARY ---")
        print(result["executive_summary"])

        df_res = pd.DataFrame(result.get("data_records", []))
        if not df_res.empty:
            print("\n--- VERIFIED QUERY OUTPUT ---")
            print(df_res.to_string(index=False))
        print("=" * 60)

if __name__ == "__main__":
    run_cli()
    
    
    
    
# import os
# import sqlite3
# from typing import TypedDict, List, Optional, Literal
# import pandas as pd
# import matplotlib.pyplot as plt
# import streamlit as st
# import sqlglot
# from sqlglot import exp
# from pydantic import BaseModel, Field
# from sqlalchemy import create_engine, inspect, text
# from dotenv import load_dotenv
# from langchain_groq import ChatGroq
# from langgraph.graph import StateGraph, START, END

# load_dotenv()

# # =====================================================================
# # 1. DATABASE CONNECTION & AUTOMATIC FALLBACK (POSTGRESQL -> SQLITE)
# # =====================================================================
# def get_db_engine(silent: bool = False):
#     db_url = os.getenv("DATABASE_URL", "").strip()
#     if db_url:
#         try:
#             engine = create_engine(db_url)
#             with engine.connect() as conn:
#                 conn.execute(text("SELECT 1"))
#             return engine, "PostgreSQL (Olist Production DB)"
#         except Exception as e:
#             if not silent:
#                 st.warning(f"PostgreSQL connection failed ({e}). Falling back to embedded Olist sample SQLite DB.")

#     sqlite_path = "olist_sample.db"
#     engine = create_engine(f"sqlite:///{sqlite_path}")
#     if not os.path.exists(sqlite_path):
#         conn = sqlite3.connect(sqlite_path)
#         cur = conn.cursor()
#         cur.executescript("""
#         CREATE TABLE olist_orders (
#             order_id TEXT PRIMARY KEY, customer_id TEXT, order_status TEXT,
#             order_purchase_timestamp TEXT, order_delivered_customer_date TEXT,
#             order_estimated_delivery_date TEXT
#         );
#         CREATE TABLE olist_order_items (
#             order_id TEXT, order_item_id INT, product_id TEXT,
#             seller_id TEXT, price REAL, freight_value REAL
#         );
#         CREATE TABLE olist_products (
#             product_id TEXT PRIMARY KEY, product_category_name TEXT
#         );
#         CREATE TABLE olist_customers (
#             customer_id TEXT PRIMARY KEY, customer_city TEXT, customer_state TEXT
#         );
#         INSERT INTO olist_customers VALUES
#             ('c1','Sao Paulo','SP'),('c2','Rio de Janeiro','RJ'),('c3','Belo Horizonte','MG'),
#             ('c4','Sao Paulo','SP'),('c5','Curitiba','PR'),('c6','Rio de Janeiro','RJ');
#         INSERT INTO olist_products VALUES
#             ('p1','health_beauty'),('p2','computers_accessories'),
#             ('p3','bed_bath_table'),('p4','watches_gifts');
#         INSERT INTO olist_orders VALUES
#             ('o1','c1','delivered','2025-07-10','2025-07-15','2025-07-18'),
#             ('o2','c2','delivered','2025-07-18','2025-07-29','2025-07-25'),
#             ('o3','c3','delivered','2025-08-05','2025-08-10','2025-08-12'),
#             ('o4','c4','delivered','2025-08-22','2025-09-04','2025-08-30'),
#             ('o5','c5','delivered','2025-09-12','2025-09-16','2025-09-20'),
#             ('o6','c6','delivered','2025-09-25','2025-10-08','2025-10-02');
#         INSERT INTO olist_order_items VALUES
#             ('o1',1,'p1','s1',120.0,15.0),('o2',1,'p2','s2',450.0,32.0),
#             ('o3',1,'p3','s1',89.9,14.0),('o4',1,'p2','s2',520.0,35.0),
#             ('o5',1,'p4','s3',210.0,18.0),('o6',1,'p2','s2',490.0,34.0);
#         """)
#         conn.commit()
#         conn.close()
#     return engine, "SQLite (Embedded Olist Sample)"

# # =====================================================================
# # 2. PYDANTIC SCHEMAS FOR STRUCTURED LLM OUTPUTS
# # =====================================================================
# class SQLGenerationOutput(BaseModel):
#     reasoning: str = Field(description="Step-by-step logic for selecting tables, joins, and filters.")
#     sql_query: Optional[str] = Field(
#         default=None,
#         description="A single valid read-only SELECT SQL query, or null if required tables/columns are missing."
#     )

# class InsightOutput(BaseModel):
#     executive_summary: str = Field(description="Concise 3-4 sentence root-cause business summary with numbers.")
#     chart_type: Literal["bar", "line", "none"] = Field(description="Best chart type for the returned dataset.")
#     x_col: Optional[str] = Field(default=None, description="Exact column name for the X-axis.")
#     y_col: Optional[str] = Field(default=None, description="Exact numeric column name for the Y-axis.")
#     chart_title: Optional[str] = Field(default=None, description="Clear business title for the chart.")

# # =====================================================================
# # 3. LANGGRAPH AGENT STATE DEFINITION
# # =====================================================================
# class AgentState(TypedDict):
#     question: str
#     dialect: str
#     schema_context: str
#     sql_query: str
#     sql_error: Optional[str]
#     retry_count: int
#     data_records: List[dict]
#     columns: List[str]
#     executive_summary: str
#     chart_config: dict
#     trace_logs: List[str]

# # =====================================================================
# # 4. SQL AST GUARDRAIL (BLOCKS ALL NON-SELECT / DESTRUCTIVE QUERIES)
# # =====================================================================
# def validate_readonly_sql(query: str, dialect: str) -> tuple[bool, str]:
#     cleaned = query.strip().rstrip(";")
#     if not cleaned:
#         return False, "Empty SQL query generated."
#     try:
#         parsed = sqlglot.parse(cleaned, read=dialect)
#         if len(parsed) != 1:
#             return False, "Only a single SELECT statement is allowed."
#         stmt = parsed[0]
#         if not isinstance(stmt, (exp.Select, exp.Union)):
#             return False, f"Security Block: Only SELECT queries are permitted (detected {type(stmt).__name__})."
#         forbidden = (exp.Drop, exp.Delete, exp.Update, exp.Insert, exp.Alter, exp.Create, exp.Command)
#         for node in stmt.walk():
#             if isinstance(node, forbidden):
#                 return False, f"Security Block: Forbidden SQL operation {type(node).__name__} detected."
#         return True, "Valid read-only SELECT query."
#     except Exception as e:
#         return False, f"SQL Syntax/Parse Error: {str(e)}"

# # =====================================================================
# # 5. LANGGRAPH NODES & CONDITIONAL ROUTING
# # =====================================================================
# def build_bi_agent(engine, db_label: str):
#     dialect = "postgres" if "PostgreSQL" in db_label else "sqlite"
#     llm = ChatGroq(model=os.getenv("GROQ_MODEL", "openai/gpt-oss-120b"), temperature=0)

#     def inspect_schema_node(state: AgentState) -> dict:
#         inspector = inspect(engine)
#         tables = inspector.get_table_names()
#         schema_lines = []
#         for table in tables:
#             cols = inspector.get_columns(table)
#             col_desc = ", ".join([f"{c['name']} ({c['type']})" for c in cols])
#             schema_lines.append(f"Table `{table}`: {col_desc}")
#         schema_str = "\n".join(schema_lines)
#         log = f"🔍 **Schema Inspector:** Loaded {len(tables)} tables from {db_label}."
#         return {
#             "dialect": dialect,
#             "schema_context": schema_str,
#             "retry_count": 0,
#             "trace_logs": state.get("trace_logs", []) + [log]
#         }

#     def generate_sql_node(state: AgentState) -> dict:
#         structured_llm = llm.with_structured_output(SQLGenerationOutput, method="json_mode")
#         error_feedback = ""
#         if state.get("sql_error"):
#             error_feedback = (
#                 f"\nPREVIOUS ATTEMPT FAILED!\nFailed SQL: {state['sql_query']}\n"
#                 f"Database/Guardrail Error: {state['sql_error']}\n"
#                 "Fix the exact column names, joins, or syntax error and return a valid query."
#             )

#         prompt = f"""You are a Senior Data Analyst writing {dialect.upper()} SQL for the Olist E-Commerce database.
# Database Schema:
# {state['schema_context']}

# Rules:
# 1. Write ONE read-only SELECT query to answer the user's question accurately.
# 2. Always alias aggregated columns cleanly (e.g., total_revenue, order_count, avg_delivery_days).
# 3. Limit results to at most 50 rows unless aggregating.
# 4. If the schema does NOT contain the required table/columns to answer the question, set "sql_query" to null and explain why in "reasoning".
# 5. Respond strictly in JSON with keys: "reasoning" and "sql_query".
# {error_feedback}

# User Question: {state['question']}"""

#         result: SQLGenerationOutput = structured_llm.invoke(prompt)

#         if not result.sql_query:
#             return {
#                 "sql_query": "",
#                 "sql_error": f"Schema Limitation: {result.reasoning}",
#                 "retry_count": 3,
#                 "trace_logs": state["trace_logs"] + [f"🚫 **Schema Check:** {result.reasoning}"]
#             }

#         attempt = state.get("retry_count", 0) + 1
#         log = f"🧠 **SQL Generator (Attempt {attempt}):** Generated query.\n```sql\n{result.sql_query}\n```"
#         return {
#             "sql_query": result.sql_query,
#             "retry_count": attempt,
#             "trace_logs": state["trace_logs"] + [log]
#         }

#     def execute_and_validate_node(state: AgentState) -> dict:
#         if state.get("sql_error") and not state.get("sql_query"):
#             return {}

#         query = state["sql_query"]
#         is_safe, msg = validate_readonly_sql(query, state["dialect"])
#         if not is_safe:
#             log = f"🛡️ **Guardrail Blocked Query:** {msg}"
#             return {"sql_error": msg, "trace_logs": state["trace_logs"] + [log]}

#         try:
#             with engine.connect() as conn:
#                 df = pd.read_sql_query(text(query), conn)
#             log = f"✅ **Execution Success:** Retrieved {len(df)} rows and {len(df.columns)} columns."
#             return {
#                 "sql_error": None,
#                 "data_records": df.to_dict(orient="records"),
#                 "columns": list(df.columns),
#                 "trace_logs": state["trace_logs"] + [log]
#             }
#         except Exception as e:
#             err_msg = str(e).split("\n")[0]
#             log = f"⚠️ **Execution Error:** `{err_msg}` — Routing back for self-correction..."
#             return {"sql_error": err_msg, "trace_logs": state["trace_logs"] + [log]}

#     def route_after_execution(state: AgentState) -> Literal["generate_sql", "synthesize_insights"]:
#         if state.get("sql_error") and state.get("retry_count", 0) < 3:
#             return "generate_sql"
#         return "synthesize_insights"

#     def synthesize_insights_node(state: AgentState) -> dict:
#         if state.get("sql_error"):
#             return {
#                 "executive_summary": f"Analysis stopped: {state['sql_error']}",
#                 "chart_config": {"chart_type": "none"},
#                 "trace_logs": state["trace_logs"] + ["❌ **Agent Halted:** Unable to execute valid query."]
#             }

#         df = pd.DataFrame(state["data_records"])
#         if df.empty:
#             return {
#                 "executive_summary": "The query executed cleanly, but no matching records were found for your criteria.",
#                 "chart_config": {"chart_type": "none"},
#                 "trace_logs": state["trace_logs"] + ["ℹ️ **Synthesizer:** Empty result set."]
#             }

#         structured_llm = llm.with_structured_output(InsightOutput, method="json_mode")
#         preview = df.head(15).to_markdown(index=False)
#         prompt = f"""You are a Lead BI Analyst presenting findings to a business stakeholder.
# User Question: {state['question']}
# Executed SQL: {state['sql_query']}
# Data Returned ({len(df)} total rows):
# {preview}

# Respond strictly in JSON with keys: "executive_summary", "chart_type" ("bar", "line", or "none"), "x_col", "y_col", and "chart_title".
# Use EXACT column names from: {list(df.columns)}."""

#         insight: InsightOutput = structured_llm.invoke(prompt)
#         log = f"📊 **Insight Synthesizer:** Generated executive summary & `{insight.chart_type}` chart config."
#         return {
#             "executive_summary": insight.executive_summary,
#             "chart_config": insight.model_dump(),
#             "trace_logs": state["trace_logs"] + [log]
#         }

#     workflow = StateGraph(AgentState)
#     workflow.add_node("inspect_schema", inspect_schema_node)
#     workflow.add_node("generate_sql", generate_sql_node)
#     workflow.add_node("execute_sql", execute_and_validate_node)
#     workflow.add_node("synthesize_insights", synthesize_insights_node)

#     workflow.add_edge(START, "inspect_schema")
#     workflow.add_edge("inspect_schema", "generate_sql")
#     workflow.add_edge("generate_sql", "execute_sql")
#     workflow.add_conditional_edges(
#         "execute_sql",
#         route_after_execution,
#         {"generate_sql": "generate_sql", "synthesize_insights": "synthesize_insights"}
#     )
#     workflow.add_edge("synthesize_insights", END)

#     return workflow.compile()

# # =====================================================================
# # 6. STREAMLIT UI (RUNS ONLY VIA `streamlit run app.py`)
# # =====================================================================
# def run_ui():
#     st.set_page_config(page_title="Olist Autonomous BI Agent", page_icon="📊", layout="wide")
#     st.title("📊 Autonomous E-Commerce BI & Root-Cause Analyst Agent")
#     st.caption("Powered by LangGraph Cyclic State Machines • AST SQL Guardrails • PostgreSQL • Pandas")

#     if not os.getenv("GROQ_API_KEY"):
#         st.error("Missing `GROQ_API_KEY` in `.env` file. Please add it and restart.")
#         st.stop()

#     engine, db_label = get_db_engine()
#     agent = build_bi_agent(engine, db_label)

#     with st.sidebar:
#         st.header("⚙️ System Architecture")
#         st.success(f"**Connected:** {db_label}")
#         st.markdown("""
#         **Agentic Capabilities:**
#         1. **Dynamic Schema Inspection**
#         2. **AST SQL Guardrail (`sqlglot`)**
#         3. **3-Retry Self-Correction Loop**
#         4. **Automated Chart & KPI Synthesis**
#         """)
#         st.divider()
#         st.subheader("💡 Sample Interview Queries")
#         sample_queries = [
#             "Which product categories generated the highest revenue and total orders?",
#             "Show total revenue and average freight value by customer state.",
#             "Calculate the average delivery delay in days per product category where delivery was late.",
#             "DROP TABLE olist_orders; -- (Test Security Guardrail)"
#         ]
#         for q in sample_queries:
#             if st.button(q, width="stretch"):
#                 st.session_state["selected_query"] = q

#     query_input = st.text_input(
#         "Ask a business question about Olist E-Commerce data:",
#         value=st.session_state.get("selected_query", "Which product categories generated the highest revenue and total orders?")
#     )

#     if st.button("Run Autonomous Analysis", type="primary"):
#         with st.spinner("Agent inspecting schema, writing SQL, and analyzing data..."):
#             result = agent.invoke({"question": query_input, "trace_logs": []})

#         col1, col2 = st.columns([1.3, 1])

#         with col1:
#             st.subheader("📌 Executive Business Summary")
#             st.info(result["executive_summary"])

#             df_res = pd.DataFrame(result.get("data_records", []))
#             chart_cfg = result.get("chart_config", {})

#             if not df_res.empty and chart_cfg.get("chart_type") in ["bar", "line"]:
#                 x_col, y_col = chart_cfg.get("x_col"), chart_cfg.get("y_col")
#                 if x_col in df_res.columns and y_col in df_res.columns:
#                     st.subheader(f"📈 {chart_cfg.get('chart_title', 'Automated Visualization')}")
#                     fig, ax = plt.subplots(figsize=(8, 4))
#                     plot_df = df_res.head(12)
#                     if chart_cfg["chart_type"] == "bar":
#                         ax.bar(plot_df[x_col].astype(str), pd.to_numeric(plot_df[y_col], errors="coerce"), color="#4F46E5")
#                         plt.xticks(rotation=35, ha="right")
#                     else:
#                         ax.plot(plot_df[x_col].astype(str), pd.to_numeric(plot_df[y_col], errors="coerce"), marker="o", color="#4F46E5")
#                         plt.xticks(rotation=35, ha="right")
#                     ax.set_xlabel(x_col)
#                     ax.set_ylabel(y_col)
#                     plt.tight_layout()
#                     st.pyplot(fig)

#             if not df_res.empty:
#                 st.subheader("📋 Verified Query Output")
#                 st.dataframe(df_res, width="stretch")

#         with col2:
#             st.subheader("🧠 Live Agent Execution Trace")
#             for step_log in result.get("trace_logs", []):
#                 st.markdown(step_log)
#                 st.divider()

# if __name__ == "__main__":
#     run_ui()


