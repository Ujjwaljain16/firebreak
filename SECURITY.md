# Security

## Reporting a vulnerability

Please report security problems privately, through GitHub's **Report a vulnerability** button on this repository's Security tab. That opens a private advisory, visible only to the maintainers and you. Please don't open a public issue for one.

A useful report says:

- what an attacker can do;
- the steps or input that show it;
- the commit you tested.

You can expect a first reply within a week. Fixes land on `main`; there are no release branches to backport to.

## What counts

Firebreak investigates incidents from telemetry and proposes fixes that a person approves. These are in scope:

- text in logs, traces, alerts or deploy records that gets the agent to take or propose an action no one approved;
- secrets or personal data from telemetry reaching the model, the traces or the UI unmasked;
- one tenant reading or changing another's runs or memory;
- calling the API beyond your token's role;
- forging or replaying alert webhooks;
- changing the audit log without `firebreak audit verify` noticing.

[docs/threat-model.md](docs/threat-model.md) lists each threat, its defence, the test that checks it, and what isn't defended yet. A bug in something that list names as not yet defended is still welcome as a report.

The gym (`gym/`) is a deliberately broken practice environment. The faults it injects are not vulnerabilities.
