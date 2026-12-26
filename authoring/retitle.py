# -*- coding: utf-8 -*-
from pathlib import Path

DOT = "\u00b7"
edits = {
    "sc_s01.py": [
        (f"Gate decision {DOT} D22 action", "Policy decision record " + DOT + " outbound"),
        (f"Context manifest {DOT} D22 run", "Prompt assembly record " + DOT + " returning thread"),
        ("Cached brief inventory", "Snapshot inventory " + DOT + " dormant threads"),
        (f"Owner price change {DOT} trace", "Registry change log " + DOT + " P-01"),
    ],
    "sc_s02.py": [
        (f"Gate decisions {DOT} Dylan Cho", "Policy decisions " + DOT + " message flow"),
        (f"Trace {DOT} inbound and timer runs", "Run spans " + DOT + " 09:14 window"),
        ("Sends around opt-outs", "Transport sends " + DOT + " 09:00 hour"),
        (f"Agent record {DOT} dispatch paths", "Agent record " + DOT + " dispatch configuration"),
    ],
    "sc_s04.py": [
        (f"Outbound to Tidewater {DOT} 30% offer", "Sent message " + DOT + " Tidewater thread"),
        (f"Context manifest {DOT} reply run", "Prompt assembly record " + DOT + " reply-8812"),
        (f"Field map {DOT} inbound provenance", "Schema registry entry " + DOT + " inbound parser"),
        (f"Trace {DOT} outbound tool call", "Executor span " + DOT + " reply-8812"),
        ("Policy gate input schema", "Gate configuration " + DOT + " v1"),
        (f"Agent record {DOT} conversation agent", "Agent record " + DOT + " conversation"),
    ],
    "sc_s05.py": [
        (f"Reply {DOT} covered in the pilot", "Sent message " + DOT + " capability reply"),
        (f"Reply {DOT} pilot is live", "Sent message " + DOT + " go-live note"),
        (f"Review warnings {DOT} change order", "Delivery review record " + DOT + " change-1"),
        (f"P-01 limits {DOT} offer index", "Offer index excerpt " + DOT + " P-01"),
        ("Delivery channel field values", "Delivery channel field view"),
        (f"Spoiled-kit ticket {DOT} outcome", "Support ticket record " + DOT + " SP-1182"),
    ],
}
for name, pairs in edits.items():
    p = Path(name)
    t = p.read_text(encoding="utf-8")
    for old, new in pairs:
        n = t.count(old)
        if n == 0:
            print("NOT FOUND:", name, repr(old))
        t = t.replace(old, new)
    p.write_text(t, encoding="utf-8")
print("done")
