"""Schedule-risk forecast for each open submittal, as a P50-P90 range of days of delay to the
linked install activity. Plain arithmetic over cited inputs, shown in full so a PM can check it.

  approval needed by = activity start - fabrication lead time - delivery buffer
  forecast submit    = vendor's promised date + vendor's historical promise slip (P50 / P90)
                       or, with no promise: today + no-response prior (5 / 14 days, +3 per unanswered reminder)
  forecast approval  = forecast submit + review days (+ a resubmittal cycle at P90 if a deviation is open)
  delay to activity  = max(0, forecast approval - approval needed by - activity total float)
"""
from __future__ import annotations

import datetime as dt

from ..tools.project_files import ProjectFiles

D = dt.date.fromisoformat


def forecast(reg: dict, today: dt.date, files: ProjectFiles) -> dict:
    act, act_c = files.activity(reg["activity_id"])
    ven, ven_c = files.vendor(reg["vendor_id"])
    buffer = int(files.project.get("delivery_buffer_days", 7))
    lead = int(reg["fab_lead_weeks"]) * 7
    review = int(reg["review_days"])
    start = D(act["start"])
    flt = int(act["total_float_days"])
    needed = start - dt.timedelta(days=lead + buffer)
    cites = [
        {"source": "schedule.csv", "row": act_c["row"], "key": act["activity_id"], "field": "start", "value": act["start"]},
        {"source": "schedule.csv", "row": act_c["row"], "key": act["activity_id"], "field": "total_float_days", "value": act["total_float_days"]},
        {"source": "submittal_register.csv", "row": reg["_row"], "key": reg["submittal_id"], "field": "fab_lead_weeks", "value": reg["fab_lead_weeks"]},
        {"source": "vendors.csv", "row": ven_c["row"], "key": ven["vendor_id"], "field": "promise_slip_p90_days", "value": ven["promise_slip_p90_days"]},
    ]
    if reg["status"] in ("Approved",):
        return {"submittal_id": reg["submittal_id"], "title": reg["title"], "status": reg["status"], "p50_days": 0, "p90_days": 0, "level": "low",
                "basis": "approved", "approval_needed_by": needed.isoformat(), "citations": cites[:1], "confidence": 0.95}
    if reg.get("submitted_on") and not reg.get("missing_docs"):
        s50 = s90 = D(reg["submitted_on"])
        basis = f"submitted complete on {reg['submitted_on']}"
        conf = 0.85
        if reg.get("deviation"):
            basis += "; open deviation, so P90 includes a full resubmittal cycle"
            conf = 0.7
    elif reg.get("missing_docs"):
        s50 = today + dt.timedelta(days=3)
        s90 = today + dt.timedelta(days=8)
        basis = "package received but incomplete (missing: " + ", ".join(reg["missing_docs"]) + ")"
        conf = 0.7
    elif reg.get("promised_date"):
        p = D(reg["promised_date"])
        s50 = max(today, p + dt.timedelta(days=int(ven["promise_slip_p50_days"])))
        s90 = max(today, p + dt.timedelta(days=int(ven["promise_slip_p90_days"])))
        basis = f"vendor promised {reg['promised_date']}; their past promises slipped {ven['promise_slip_p50_days']}-{ven['promise_slip_p90_days']} days"
        conf = 0.75
    else:
        unanswered = int(reg.get("reminders_unanswered", 0))
        s50 = today + dt.timedelta(days=5 + 3 * unanswered)
        s90 = today + dt.timedelta(days=14 + 3 * unanswered)
        basis = f"no submission or promised date; {unanswered} unanswered reminder(s)"
        conf = 0.6
    a50 = s50 + dt.timedelta(days=review)
    a90 = s90 + dt.timedelta(days=review + (review if reg.get("deviation") else review // 2))
    d50 = max(0, (a50 - needed).days - flt)
    d90 = max(0, (a90 - needed).days - flt)
    level = "high" if d50 > 0 else "medium" if d90 > 0 else "low"
    return {
        "submittal_id": reg["submittal_id"], "title": reg["title"], "activity_id": reg["activity_id"],
        "activity": act["name"], "activity_start": act["start"], "float_days": flt,
        "approval_needed_by": needed.isoformat(),
        "forecast_approval_p50": a50.isoformat(), "forecast_approval_p90": a90.isoformat(),
        "p50_days": d50, "p90_days": d90, "level": level, "basis": basis,
        "math": f"needed {needed} = start {start} - {lead}d fab - {buffer}d delivery; approval P50 {a50} / P90 {a90}; float {flt}d",
        "citations": cites, "confidence": conf,
    }


def rank(risks: list[dict]) -> list[dict]:
    return sorted(risks, key=lambda r: (-r["p90_days"], -r["p50_days"], r["submittal_id"]))
