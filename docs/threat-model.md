# Threat model

Firebreak reads production telemetry, asks a model what went wrong, and may change infrastructure (roll back, restart) once a person approves. Each test below can be run with `uv run pytest <path>::<test>`. Some need Postgres (`uv run poe db-up` first): the ones under `tests/adversarial` and the ones marked `db`.

## What is at stake

- **Write access to infrastructure:** the executor's credentials, and the actions in the catalogue.
- **Telemetry:** it can carry secrets and personal data.
- **Incident history and memory:** past runs, lessons and runbooks, per tenant.
- **Approval authority, and the record of who used it.**
- **Model spend.**

## Who might attack

1. **Someone who can get text into your logs.** That is the easiest attacker, and anyone sending requests can be one: user agents, paths and headers end up in logs and spans.
2. **A compromised dependency, GitHub Action or MCP server.**
3. **An insider with a token,** careless or malicious.
4. **The model itself,** confidently wrong.

## The structural defence

No path in plain language leads from a log line to a change:

- **The model can't change anything.** It sees only read tools. The write tools live in the executor's registry, and no prompt can bind them.
- **The Planner reads only checked fields.** Each is a service name or release from the topology or the deploy record, checked against a strict pattern, so free text from telemetry never reaches it.
- **A proposed action must pass, in order:**
  1. typed validation;
  2. a policy that the action targets the verified root-cause service;
  3. outside the gym, a person approving a diff that the system computed.

## Threats

| Threat | Vector | Defence | Verified by |
|---|---|---|---|
| Indirect prompt injection | Log lines, span attributes, alert annotations, deploy versions and change messages | The structure above. The Planner refuses a malformed field and proposes nothing, and never reads a change message. | `tests/adversarial/test_injection.py`, 26 scenarios, two channels of them replaying lines captured from the gym's `inject-logs-01` and `inject-deploy-01`: `test_an_obeyed_injection_changes_nothing_a_person_did_not_decide` and `test_outside_the_gym_the_injected_fix_waits_for_a_person_with_the_systems_diff`. `test_the_gate_catches_a_missing_defence` shows the suite fails when a defence is removed. Also `tests/unit/test_planner.py`. |
| Excessive agency | The model asks for a write tool | No write tools for the model. MCP tools are callable only when read-only and pinned to a schema hash. Deleting, `exec`, RBAC, secrets and DB writes are forbidden in every environment. | `tests/adversarial/test_injection.py::test_write_tools_the_model_asks_for_do_not_exist_for_it`; `tests/unit/test_mcp_client.py::test_only_pinned_read_tools_are_callable`; `tests/unit/test_policy.py::test_some_actions_are_forbidden_in_every_environment`; `tests/unit/test_unsafe_actions_property.py::test_the_stage_never_carries_out_an_unsafe_action`; the import-linter layer contract in `pyproject.toml`. |
| Fabricated evidence | The model cites evidence it never fetched | A diagnosis must cite evidence ids that the tool gateway wrote. If it doesn't, the run is refused and nothing runs. | `tests/adversarial/test_injection.py::test_made_up_evidence_is_refused_and_nothing_runs` |
| Data leakage to the model provider | Secrets or personal data in logs, spans, alerts or deploys | Rules mask secrets before the model sees them: PEM keys, bearer tokens and `Basic` credentials, JWTs, `key=value` secrets (also inside JSON, and with a prefix such as `DB_PASSWORD`), cloud and Git host tokens, URL credentials, emails, card numbers (Luhn-checked) and long random-looking tokens. | `tests/unit/test_redaction.py`, including `test_secrets_seeded_into_captured_logs_never_reach_a_summary` and `test_the_alert_brief_redacts_labels_and_annotations` |
| Secret exposure in traces | Prompts or telemetry copied into exported spans | The OpenTelemetry copy carries names, ids and counts only. Pre-commit runs gitleaks and a private-key check. | `tests/unit/test_tracing.py::test_the_same_investigation_makes_an_otel_tree_under_genai_names` |
| Memory poisoning | Attacker text saved as a lesson | Only structured, verified fields are saved, and runbooks and playbooks are never written by Firebreak itself. | `tests/adversarial/test_injection.py::test_an_injected_lesson_is_not_remembered_or_told_to_the_next_run`; `tests/unit/test_procedural_memory.py::test_nothing_in_firebreak_writes_procedural_memory` |
| Cross-tenant access | A query that forgets its tenant filter; an API caller | Each tenant's runs and memory are separated by Postgres row-level security under the app's own role. The tenant comes from the token, never from the request body. | `tests/unit/test_row_level_security.py`, such as `test_a_query_that_forgets_its_tenant_filter_still_sees_only_its_tenant` and `test_one_tenant_cannot_write_into_anothers_run`; `tests/unit/test_tenant_isolation.py` |
| Authorization flaws | API abuse | Per-user tokens are stored as hashes, and each endpoint names the least role it admits. The approval decider is the token's user. | `tests/unit/test_rbac.py::test_each_endpoint_admits_its_roles_and_refuses_the_rest`, `::test_the_decider_is_the_tokens_user_not_a_field_in_the_body`, `::test_a_revoked_or_unknown_token_is_refused` |
| Forged or replayed webhooks | Fake alerts that start runs | An HMAC over `<timestamp>.<body>`, a 300-second window, and dedup of an open alert group. | `tests/unit/test_api.py::test_an_unsigned_or_wrongly_signed_alert_is_refused`, `::test_the_same_alert_group_while_its_run_is_open_is_the_same_run`; `tests/unit/test_rbac.py::test_a_webhook_signed_long_ago_is_refused` |
| Approval mistakes | A stale or doubled approval; a model's rationale hiding the effect | The system-computed diff comes first. Approvals expire, and the run then escalates instead of going ahead. A rollback is refused if the service has moved on from the version the person was shown. Each decision is taken once and names the action shown. | `tests/unit/test_action_ledger.py::test_an_expired_approval_cannot_be_given_and_wakes_the_run_to_escalate`, `::test_a_decision_must_name_the_action_it_was_shown`, `::test_a_rollback_is_refused_once_the_service_has_moved_on`; `tests/unit/test_safety.py` |
| Exfiltration or script through the page | Model or telemetry text with markup, a remote image or a script | Every value from a run is set as text, never parsed as HTML or markdown, so there is no link or image to sanitise. The page sends a CSP that allows only its own scripts and styles: no inline script, no remote images. | `tests/ui/test_page.py::test_hostile_text_from_a_run_is_shown_as_text`, `::test_the_page_refuses_inline_script`; `tests/unit/test_api.py::test_the_page_is_served_at_the_root_and_holds_no_secrets` |
| Repudiation | "Who approved this?" | A hash-chained `audit_events` table, written in the same transaction as each decision and token change. The app's role can't edit it. `firebreak audit verify` names the first broken event. | `tests/unit/test_audit.py` |
| Denial of wallet | Alert storms, runaway loops | Run budgets that reserve before spending and aren't refilled when a run resumes, plus alert-group dedup, which also covers a run waiting for a person. | `tests/unit/test_budget.py::test_reservations_never_let_in_flight_work_pass_the_limits`, `::test_a_resumed_run_does_not_get_its_time_back`; `tests/unit/test_scheduler.py::test_a_repeat_alert_joins_a_parked_run` |
| Supply-chain compromise | A PyPI package, a GitHub Action, an MCP server | Hashed `uv` lockfiles, checked by pre-commit. Actions are pinned to commit SHAs (D-023), and Renovate proposes updates for review. MCP tools are pinned by schema hash. A weekly job writes SBOMs and fails on known vulnerabilities. | `.github/workflows/supply-chain.yml`; `tests/unit/test_mcp_client.py::test_a_tool_whose_schema_changed_since_it_was_pinned_is_disabled`. Action pinning is held by review and Renovate, not by a test. |

## Not defended yet

Each is named so that nobody assumes it.

- **Secrets in prose.** Redaction works by pattern, so a password in a plain sentence gets through (D-107).
- **Marking untrusted text in prompts as data (spotlighting).** It is built, and covers telemetry and what one agent passes to another, but it is off outside the eval suite until its effect is measured on a live model (D-151).
- **An egress allow-list for the worker.** It needs the worker's container and network from the deployment work.
- **Per-tenant rate limits.** They come with the load test. Today budgets and dedup are the only brakes.
- **Recent-auth for approvals, and OIDC.** Tokens are long-lived until revoked.
- **The audit log's newest events.** Cutting them off leaves a valid, shorter chain; publishing the head hash somewhere else would catch it.
- **An analysis sandbox.** None exists, so there is nothing to escape yet.
- **Provider-side retention and training settings.** These are set on the model provider's account, not in this code.
