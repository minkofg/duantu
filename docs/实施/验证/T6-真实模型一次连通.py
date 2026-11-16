"""One explicitly budgeted live adapter probe; no automatic retry or trip writes."""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

IMPLEMENTATION=Path(r"D:\ai\deepseek\毕业设计")
sys.path.insert(0,str(IMPLEMENTATION))
os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings")
import django
django.setup()

from aiadapter import load_config, redact_mapping
from experiments import formal as f
from planning import ai_budget
from planning.models import AiBudget, AiLedger


def budget_snapshot():
    b=AiBudget.current()
    return {"budget_micros":b.budget_micros,"spent_micros":b.spent_micros,
            "reserved_micros":b.reserved_micros}


def main():
    out=Path(sys.argv[1])
    out.mkdir(parents=True,exist_ok=True)
    config=load_config()
    budget=AiBudget.current()
    price=config.price_table if config.price_table.configured else ai_budget.price_table_from_budget(budget)
    config=config.with_price(price)
    provider=f.real_provider_from_config(config=config,price=price)
    provider.stage_label="experiment_probe"
    before=budget_snapshot()
    request={"kind":"single live connectivity probe, not a planning or formal experiment result",
             "frozen_at_utc":datetime.now(timezone.utc).isoformat(),
             "requested_model":config.model_id,
             "generation_params":{"temperature":0,"max_tokens":64},
             "messages":[{"role":"system","content":"只输出JSON，不调用工具。"},
                         {"role":"user","content":'请返回{"order":["SYN-A"],"reason":"连通检查"}'}],
             "price":price.as_dict(),"budget_before":before,"maximum_requests":1}
    # A tool interruption must not cause an unobserved paid request to be repeated.
    with (out/"请求前记录.json").open("x",encoding="utf8") as h:
        json.dump(redact_mapping(request,limit=None),h,ensure_ascii=False,indent=2)
    result={"status":"not_sent","calls":0,"actual_supplier_charge_micros":None}
    try:
        response=provider.respond(task_id="T6-CONNECTIVITY-ONLY",stage="candidate",attempt=1,
                                  messages=request["messages"],requested_model=config.model_id,
                                  generation_params=request["generation_params"])
        result.update(status="succeeded",response=response.as_dict())
    except f.ProviderBlocked as exc:
        result.update(status="blocked_before_send",reason=str(exc))
    except f.ProviderSentError as exc:
        result.update(status="failed_after_send",reason=str(exc),provider_detail=exc.detail)
    finally:
        result["calls"]=provider.calls
        result["budget_before"]=before
        result["budget_after"]=budget_snapshot()
        result["recorded_at_utc"]=datetime.now(timezone.utc).isoformat()
        result["formal_experiment"]=False
        call_uid=provider.seen_requests[-1]["call_uid"] if provider.seen_requests else None
        result["own_ledger_entry"]=list(AiLedger.objects.filter(call_uid=call_uid).values(
            "id","stage","status","reserved_micros","settled_micros","price_version")) if call_uid else []
        result=redact_mapping(result,limit=None)
        (out/"连通结果.json").write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf8")
    response=result.get("response",{})
    print(json.dumps({"status":result["status"],"calls":result["calls"],
                      "requested_model":response.get("requested_model"),
                      "served_model":response.get("served_model"),"source":response.get("source"),
                      "usage":response.get("usage"),"ledger":result["own_ledger_entry"],
                      "actual_supplier_charge_micros":None,"output":str(out)},ensure_ascii=False,indent=2))
    if result["status"]!="succeeded": raise SystemExit(1)


if __name__=="__main__": main()
