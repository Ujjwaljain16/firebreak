# bad-deploy-01

The single agent's recorded investigation of the gym's `bad-deploy-01` incident (run
`20261223T085125Z`, D-140): checkout's 1.5.0 release is the cause, and the agent ranks checkout
`deploy_regression` first at 0.85. Nothing here is edited. Replayed with `--remediate`, it
proposes rolling checkout back from 1.5.0 to 1.4.0. The demo video uses it for the approved
rollback (D-146).
