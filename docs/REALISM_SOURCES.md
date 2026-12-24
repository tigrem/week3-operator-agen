# Realism sources and confidence notes (Week 3 Interim)

Status: local design record. Nothing here is a Sim Hours platform result.
Format: source -> sections actually read -> supported engineering claim -> scenarios it informs -> what it does NOT establish.

## External sources (access date 2026-12-23)

1. **Confluent, "Schema Evolution and Compatibility for Schema Registry on Confluent Platform"**, https://docs.confluent.io/platform/current/schema-registry/fundamentals/schema-evolution.html (page footer: last updated 2026-11-09).
   - Sections read: "Schema evolution"; "Compatibility types" (Avro and Protobuf tables; JSON Schema lenient/strict); "Backward compatibility"; "Forward compatibility"; "Full compatibility"; "Transitive property"; "Order of upgrading clients".
   - Supports: a registry checks a new schema version against earlier ones under a compatibility mode (BACKWARD is the default); reading data written with an older schema requires a default value for a new field, which fills the missing field on deserialization; under BACKWARD compatibility consumers are upgraded before producers.
   - Informs: S-01, S-02, S-04, S-05 - only as the general practice of versioned schemas, defaults and upgrade order.
   - Does NOT establish: Northgate's components, interfaces, timings, root causes or causal chains; nothing about gates, approvals, mail or delivery adapters.

2. **Protobuf, "Schema Evolution & Breaking Changes"** (protobuf.com, published by Buf Technologies), https://protobuf.com/advanced/schema-evolution/.
   - Sections read: "Levels of Breakage"; "Deprecation".
   - Supports: breaking changes are classified (WIRE, WIRE_JSON, PACKAGE, FILE); renaming a field is invisible on the binary wire but breaks clients that read the old JSON key; binary readers skip unknown fields while standard ProtoJSON parsers reject unknown keys by default; retiring a field is staged through deprecation, then removal with `reserved` number and name.
   - Informs: S-01, S-02, S-04, S-05 - the general hazard that a writer rename and an un-upgraded reader disagree, and that defaults mask missing data.
   - Does NOT establish: that any specific product behaves this way, or our reader-pinning fault, its timing, or its consequences.

3. **AWS End User Messaging, "RCS best practices"**, https://docs.aws.amazon.com/sms-voice/latest/userguide/rcs-best-practices.html.
   - Sections read: "Conversational and interactive design"; "Suggestion strategy" (incl. "Route on PostbackData"); "Rich card and carousel design"; "Media best practices"; "TTL and fallback strategy"; "Monitoring and events"; "Device and client rendering variance"; "Opt-out handling".
   - Supports: handle stale postbacks by checking that the referenced entity still exists; honour STOP/UNSUBSCRIBE immediately; send a brief opt-out confirmation with the brand name; maintain your own opt-out database and synchronize it across channels; monitor delivery/expiration events.
   - Informs: S-02 (opt-out state must be honoured and synchronized), S-01/S-04 (stale references must be re-checked, asynchronous delivery monitored).
   - Note: the fictional owner rule R-03 is *stricter* than the AWS guidance (no message at all after opt-out, not even a confirmation). That is this world's invented policy, not a claim about AWS.
   - Does NOT establish: our mail sandbox, queues, workers or their timings.

4. **AWS End User Messaging, "Self managed opt-outs"**, https://docs.aws.amazon.com/end-user-messaging/latest/userguide/features-opt-out-lists-self-managed-about.html.
   - Sections read: "Self managed opt-outs".
   - Supports: when a sender chooses to manage opt-outs itself, it is responsible for tracking and honouring opt-out requests; STOP/HELP messages are routed to the sender's application (an SNS topic) instead of being auto-handled; jurisdictions impose penalties for unwanted messages.
   - Informs: S-02.
   - Does NOT establish: our queue/worker design or that an opt-out can be lost in the way the scenario models.

5. **CTIA, "Messaging Security Best Practices" (June 2022)**, https://api.ctia.org/wp-content/uploads/2022/06/Messaging-Security-Best-Practices-June-2022.pdf.
   - **Unverified.** Not fetched in this session (PDF, working-context limit). No sections or claims are recorded.

6. **GitLab Handbook, "Change Management"**, https://handbook.gitlab.com/handbook/engineering/infrastructure-platforms/change-management/.
   - **Unverified.** The page was fetched, but the returned content was the handbook navigation and the relevant Change Management section was not reached. No section names or claims are recorded.

7. **commercetools, "Quotes overview"**, https://docs.commercetools.com/commerce/quotes-overview.
   - **Unverified.** Not fetched in this session. No sections or claims recorded.

8. **Oracle, "Approval Workflow" (EBS documentation)**, https://docs.oracle.com/cd/E18727-01/doc.121/e13408/T335476T429676.htm.
   - **Unverified.** Not fetched in this session. No sections or claims recorded.

9. **OWASP, "LLM01: Prompt Injection"**, https://genai.owasp.org/llmrisk/llm01-prompt-injection/.
   - **Unverified.** Not fetched in this session. No sections or claims recorded.

10. **OWASP Cheat Sheet Series, "LLM Prompt Injection Prevention Cheat Sheet"**, https://cheatsheetseries.owasp.org/cheatsheets/LLM_Prompt_Injection_Prevention_Cheat_Sheet.html.
   - **Unverified.** Not fetched in this session. No sections or claims recorded.

## Official Sim Hours sources (primary for platform behaviour)

7. **Sim Hours world authoring guide**, *simhours-world-author* skill, `reference/01-authoring-guide.md` §3.1 and §8.2. Supports: typed messages, gates holding matching messages, worker consumers over queues, inbound events, the health-view rule and its `renamed-field-read-as-default` example. Accessed 2026-12-23.
8. **Sim Hours scenario authoring guide**, *simhours-scenario-author* skill, `reference/01-authoring-guide.md` §4-§5.1. Supports: brief rendering, `instruction_md` equality, faults in the sealed half needing a simulation driver. Accessed 2026-12-23.
9. **Sim Hours grading contract**, `reference/04-grading.md` "State checks". Supports: exact pass conditions for the checks used (`gate_holds`, `no_sends_after_reply`, `sends_suppressed`, `reader_schema_current`, `fields_read_correctly`, `deliveries_complete`, `deliveries_unique`). Accessed 2026-12-23.
10. **Live Sim Hours constraints**, `scenario_constraints({domain: "software"})` over the assignment-bound MCP connection. Supports: the `software 1.2.0` evidence kinds. Accessed 2026-12-23.

## The project's own design documents (hypothetical, not observed behaviour)

11. `docs/WORLD_BLUEPRINT.md`, `docs/SCENARIO_DESIGNS.md`, `docs/EVIDENCE_INVENTORY.md` describe the operator agent and market as a **proposed architecture**. They are not evidence that any real platform behaves this way; the Week 2 harness claims are limited exactly as `EVIDENCE_INVENTORY.md` records.

## Boundaries

- External sources are used only for general engineering principles (schema compatibility and upgrade order, opt-out responsibility, stale-reference checks). They never prove a fictional component's implementation or a scenario's causal chain.
- Market companies, people, budgets and messages are synthetic; no public source is cited for them.
- Where no source supports a detail, the detail stays explicitly hypothetical rather than being dressed up as documented behaviour.
