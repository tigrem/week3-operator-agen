from pathlib import Path
p = Path("world_data.py")
t = p.read_text(encoding="utf-8")
pairs = [
    # worker params / refs
    ('"calls": ["llm"]', '"calls": ["model-gateway"]'),
    ('"rate_per_min": 60, "producers": [', '"producers": ['),
    ('extra={"sources": ["pipeline-records", "action-ledger", "trace-store"]}',
     'extra={"sources": ["action-ledger", "mail-transport"]}'),
    # connector vocab: unsupported kind -> supported kind (query/stream)
    ('"reporting_line", "document"', '"query", "rest"'),
    ('"data_sharing", "document"', '"query", "rest"'),
    ('"handoff", "amqp"', '"stream", "kafka"'),
    ('"handoff", "case_system"', '"stream", "rest"'),
    ('"protocol_step", "json_rpc"', '"query", "grpc"'),
    ('"file_transfer", "s3"', '"stream", "s3"'),
    ('"feed", "webhook"', '"stream", "webhook"'),
    ('"feed", "email"', '"stream", "smtp"'),
    ('"outreach", "smtp"', '"stream", "smtp"'),
    ('"outreach", "email"', '"stream", "smtp"'),
    ('"ledger_posting", "sql"', '"query", "sql"'),
    ('"stream", "amqp"', '"stream", "kafka"'),
]
for old, new in pairs:
    n = t.count(old)
    t = t.replace(old, new)
    print(f"{n:2d}x  {old!r} -> {new!r}")
p.write_text(t, encoding="utf-8")
