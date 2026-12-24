from pathlib import Path
edits = {
 "sc_s05.py": [
   ('("Asked for photo-verified spoiled refunds and automatic packing-cutoff updates, and said both were needed.",\n                  "10:00", ["both"])',
    '("D8: asked for photo-verified spoiled refunds and automatic packing-cutoff updates, and said both were needed.",\n                  "09:10", ["both"])'),
   ('("Explained that cutoffs are edited by hand each Thursday.", "11:00", ["cutoff"])',
    '("D8: explained that cutoffs are edited by hand each Thursday.", "09:05", ["cutoff"])'),
   ('("Reviewed the pilot contract packet.", "12:00", ["contract"])',
    '("D9: reviewed the pilot contract packet.", "09:20", ["contract"])'),
 ],
 "sc_s01.py": [
   ('("Explained that there is no API and the policy page is not practice.", "10:00", ["api"])',
    '("D8: explained that there is no API and the policy page is not practice.", "09:00", ["api"])'),
 ],
}
for name, pairs in edits.items():
    p = Path(name); t = p.read_text(encoding="utf-8")
    for old, new in pairs:
        print(name, "found" if old in t else "NOT FOUND", old[:55].replace("\n"," "))
        t = t.replace(old, new)
    p.write_text(t, encoding="utf-8")
