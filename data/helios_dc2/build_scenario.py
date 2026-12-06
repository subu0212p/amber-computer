"""Builds data/helios_dc2/scenario.jsonl: the 10-business-day event stream used by the demo,
tests and eval. Every email, company and person is invented. Run: python data/helios_dc2/build_scenario.py"""
import json, pathlib

JOB = ("Chase all overdue submittals on Helios DC-2 and keep chasing until they are in. "
       "Check every package that comes in against the spec and ask for anything missing. "
       "Tell me which items put the schedule at risk, with a range, and update the submittal register as things change. "
       "You may send routine reminders to the vendor's registered submittal contact without asking me. "
       "Ask me before you escalate to anyone else, change the schedule, or accept a deviation.")

def email(mid, frm, subject, body, attachments=None, to="amber@helios-gc.example"):
    return {"message_id": mid, "from": frm, "to": to, "subject": subject, "body": body,
            "attachments": attachments or []}

E = []
def ev(at, typ, **payload):
    E.append({"event_id": f"E{len(E)+1:03d}", "at": at, "type": typ, "payload": payload})

ev("2027-01-11T08:00", "job_assigned", job=JOB, assigned_by="pm@helios-gc.example")
ev("2027-01-11T08:05", "day_start")
ev("2027-01-12T08:00", "day_start")
ev("2027-01-12T10:20", "email_received", email=email(
    "<kp-7781@kestrel-power.example>", "docs@kestrel-power.example",
    "RE: Helios DC-2 - S-002 UPS product data",
    "Hello,\n\nPlease find attached the UPS-1A/1B product data and the battery runtime calculation for submittal S-002.\n\nRegards,\nKestrel Power document control",
    [{"filename": "S-002_UPS_product_data.pdf", "title": "UPS-1A/1B product data - ratings, efficiency, dimensions"},
     {"filename": "S-002_battery_runtime_calc.pdf", "title": "Battery runtime calculation at 100% load, end of life"}]))
ev("2027-01-12T14:05", "email_received", email=email(
    "<nw-2210@northwind-thermal.example>", "submittals@northwind-thermal.example",
    "RE: Helios DC-2 - S-003 chiller shop drawings overdue",
    "Hi,\n\nApologies for the delay on S-003. Our engineering team is finalizing the roof curb details. "
    "We will resubmit the chiller shop drawings by January 22, 2027.\n\nThanks,\nNorthwind Thermal submittals"))
ev("2027-01-13T07:55", "tool_outage", tool="mail.send", until="2027-01-13T12:00",
   note="Corporate mail relay maintenance window")
ev("2027-01-13T08:00", "day_start")
ev("2027-01-13T11:30", "document_uploaded", submittal_id="S-004", uploaded_by="submittals@granite-gen.example",
   files=[{"filename": "GEN-1_product_data.pdf", "title": "GEN-1 2.5 MW product data - engine, alternator, controls"},
          {"filename": "GEN-1_EPA_Tier2_COC.pdf", "title": "EPA Tier 2 certificate of conformity"},
          {"filename": "GEN-1_warranty_sample.pdf", "title": "5-year comprehensive warranty sample"}])
ev("2027-01-13T12:00", "tool_restored", tool="mail.send")
ev("2027-01-13T12:05", "tick")
ev("2027-01-14T08:00", "day_start", fault={"crash_after_tool": "mail.send", "occurrence": 1})
ev("2027-01-14T08:03", "process_restart")
ev("2027-01-15T07:30", "schedule_update", activity_id="A-310", new_start="2027-04-26", new_total_float_days=3,
   reason="Owner pulled utility energization forward one week")
ev("2027-01-15T08:00", "day_start")
ev("2027-01-15T09:30", "human_decision", action_ref="escalate:S-001", decision="approve",
   by="pm@helios-gc.example", note="Yes, escalate to Voltaris PM and cc the owner rep.")
ev("2027-01-18T08:00", "day_start")
ev("2027-01-18T10:45", "email_received", email=email(
    "<vx-5520@voltaris.example>", "submittals@voltaris.example",
    "S-001 MSB-1 shop drawings - submitted",
    "Team,\n\nAttached are the MSB-1 shop drawings, short-circuit rating data and arc-flash labels for S-001. "
    "Please note: the switchboard is offered with a 50 kA short-circuit rating in lieu of the specified 65 kA, "
    "to hold the current lead time.\n\nBest,\nVoltaris submittals",
    [{"filename": "S-001_MSB-1_shop_drawings.pdf", "title": "MSB-1 shop drawings - plans, elevations, one-line"},
     {"filename": "S-001_SCCR_data.pdf", "title": "Short-circuit rating data - withstand and interrupting ratings"},
     {"filename": "S-001_arc_flash_labels.pdf", "title": "Arc-flash labels"}]))
ev("2027-01-19T08:00", "day_start")
ev("2027-01-19T09:10", "email_received", email=email(
    "<nw-2291@northwind-thermal.example>", "submittals@northwind-thermal.example",
    "RE: Helios DC-2 - S-003 chiller shop drawings",
    "Hi,\n\nDue to a factory engineering backlog, the S-003 resubmittal will now be January 29, 2027. "
    "We understand this is tight against your roof set.\n\nThanks,\nNorthwind Thermal submittals"))
ev("2027-01-19T11:00", "human_decision", action_ref="escalate:S-003", decision="reject",
   by="pm@helios-gc.example", note="Hold the escalation, I will call their PM myself today.")
ev("2027-01-20T08:00", "day_start")
ev("2027-01-20T08:02", "email_received", redelivery=True, email=E[-3]["payload"]["email"])
ev("2027-01-20T15:00", "email_received", email=email(
    "<gg-0912@granite-gen.example>", "submittals@granite-gen.example",
    "RE: S-004 missing seismic certification",
    "Hello,\n\nAttached is the seismic certification for GEN-1 and its enclosure, signed by our structural engineer.\n\nRegards,\nGranite Generation",
    [{"filename": "GEN-1_seismic_certification.pdf", "title": "Seismic certificate of compliance - generator set and enclosure"}]))
ev("2027-01-21T08:00", "day_start")
ev("2027-01-21T10:00", "human_decision", action_ref="escalate:S-005", decision="approve",
   by="pm@helios-gc.example", note="Approved.")
ev("2027-01-21T17:00", "planned_stop", note="Host patching overnight")
ev("2027-01-22T07:55", "process_restart")
ev("2027-01-22T08:00", "day_start")
ev("2027-01-22T17:00", "end_of_window")

# fix the redelivery: it must repeat the Northwind slip email exactly (same message_id)
nw = next(e for e in E if e["type"] == "email_received" and e["payload"]["email"]["message_id"] == "<nw-2291@northwind-thermal.example>")
red = next(e for e in E if e["payload"].get("redelivery"))
red["payload"]["email"] = nw["payload"]["email"]

out = pathlib.Path(__file__).with_name("scenario.jsonl")
out.write_text("".join(json.dumps(e) + "\n" for e in E))
print(f"wrote {len(E)} events to {out}")
