# Databricks notebook source
# MAGIC %md
# MAGIC # Sinh kịch bản test theo flow cho một backlog
# MAGIC Sửa cell cấu hình rồi **Run all**. Không bước nào dừng: nghi vấn được hiển thị ở bước 2 và lưu vào bảng `flow_issue`.

# COMMAND ----------

# MAGIC %pip install /Volumes/analytics_ai/rmd_bau/libs/rmd_llm-0.1.0-py3-none-any.whl pyyaml --quiet

# COMMAND ----------

MANIFEST = "/Volumes/risk_qa/test_agent/files/backlogs/BL-PRIVATE-USC-001.yaml"
FORCE_REBUILD = False
SEARCH_BUDGET = 5000
TARGETED_ROUND = True

# COMMAND ----------

import os, sys, importlib
_p = dbutils.notebook.entry_point.getDbutils().notebook().getContext().notebookPath().get()
sys.path.insert(0, os.path.dirname(_p if _p.startswith("/Workspace") else "/Workspace" + _p))
import tcagent as tc
importlib.reload(tc)
import pandas as pd

manifest = tc.load_manifest(MANIFEST)
print("backlog:", manifest["backlog_id"], "| tài liệu:", manifest["documents"])

# COMMAND ----------

# MAGIC %md ### Bước 1 · Đọc tài liệu → flow và spec từng rule

# COMMAND ----------

built = tc.step_build_flow(spark, manifest, force=FORCE_REBUILD)
print("Dùng lại flow đã dịch" if built["cached"] else "Vừa dịch flow mới", "| doc_hash:", built["doc_hash"])
stages = pd.DataFrame([{"stage": st["stage_id"], "tên stage": st.get("name"), "loại": st.get("type"),
                        "rule": r["rule_id"], "output": r["output"], "loại output": r.get("output_type"),
                        "mã lý do": r.get("reason_code"), "đã dịch": r["rule_id"] in {s["rule_id"] for s in built["specs"]}}
                       for st in built["skeleton"]["stages"] for r in st.get("rules", [])])
display(stages)

# COMMAND ----------

# MAGIC %md ### Bước 2 · Kiểm tra flow, bảng biến, nghi vấn

# COMMAND ----------

flow, issues, variables, missing = tc.step_review(spark, manifest, built)
iss = pd.DataFrame(issues)
print(f"{len(flow.specs)} rule · {len(flow.leaves)} input · output cuối: {flow.final_outputs}")
print("Input không có nguồn (vẫn chạy tiếp, giá trị do agent tự đặt):", missing or "không")
print("Nghi vấn:", iss["severity"].value_counts().to_dict() if len(iss) else 0)
display(pd.DataFrame(variables))
display(iss[["id", "severity", "type", "rule_id", "text", "question"]] if len(iss) else iss)

# COMMAND ----------

# MAGIC %md ### Bước 3 · Sinh kịch bản theo tầng (L0 cổng vào · L1 lọc · L2 trung gian · L3 output cuối · L4 chân dung)

# COMMAND ----------

RUN_ID, res = tc.step_design(spark, manifest, flow, built["doc_hash"], missing_inputs=missing,
                             budget=SEARCH_BUDGET, targeted_round=TARGETED_ROUND)
cases, goals = pd.DataFrame(res["cases"]), pd.DataFrame(res["goals"])
print(f"RUN_ID = {RUN_ID} · {len(cases)} test case · mục tiêu đạt {(goals.status == 'COVERED').sum()}/{len(goals)}")
display(pd.crosstab(goals["layer"], goals["status"]))
display(cases)
display(goals[goals.status != "COVERED"])

# COMMAND ----------

# MAGIC %md ### Bước 4 · Xuất bảng feature cho bước điền XML

# COMMAND ----------

out = tc.step_export(spark, manifest, RUN_ID)
print("Bảng:", *out["tables"], sep="\n  ")
if out["unmapped"]:
    print("Chưa xuất (không phải feature XML):", out["unmapped"])
display(spark.table(out["tables"][-1]))

# COMMAND ----------

u = tc.usage_summary()
print(f"LLM: {u['calls']} lần gọi · {u['input_tokens']} token vào · {u['output_tokens']} token ra")
display(pd.DataFrame(u["by_step"]))
