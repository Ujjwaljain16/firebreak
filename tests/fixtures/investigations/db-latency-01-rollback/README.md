# db-latency-01-rollback

The `db-latency-01` recording with its answer reordered: the checkout deploy regression it ranked
last (0.1) now ranks first (0.65), and the payment-db latency it ranked first now ranks last. Only
the final `submit_diagnosis` response and `diagnosis.json` differ; every request, tool result and
the deploy history are the recording's own.

It exists so a replayed run has something to remediate: the recorded deploy of checkout 1.4.2
before the alert gives a rollback to 1.4.0. The remediation kill test uses it. It is not a real
diagnosis of the incident, which was payment-db latency.
