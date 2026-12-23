"""A `kubectl` stand-in for Deployments in one namespace: revisions, rollouts, dry runs.

It records every real change as (action type, deployment) and every dry run, so a test can
check that nothing changed without a dry run first, and nothing outside the allow-list.
"""

import json
from collections.abc import Sequence
from typing import Any

from firebreak.tools.actions import ActionError, KubernetesTarget


class FakeCluster:
    def __init__(
        self, revisions: dict[str, list[str]], namespace: str = "shop", refuse: str = ""
    ) -> None:
        self.namespace = namespace
        self.revisions = {
            d: {i + 1: tag for i, tag in enumerate(tags)} for d, tags in revisions.items()
        }
        self.current = {d: len(tags) for d, tags in revisions.items()}
        self.restarted: dict[str, str] = {}
        self.refuse = refuse
        self.changes: list[tuple[str, str]] = []
        self.dry_runs: list[tuple[str, str]] = []

    def running(self, deployment: str) -> str:
        return self.revisions[deployment][self.current[deployment]]

    def _template(self, deployment: str, tag: str) -> dict[str, Any]:
        stamp = self.restarted.get(deployment)
        return {
            "metadata": {"annotations": {KubernetesTarget.RESTARTED: stamp} if stamp else {}},
            "spec": {"containers": [{"image": f"registry:5000/{deployment}:{tag}"}]},
        }

    def __call__(self, argv: Sequence[str]) -> str:
        assert argv[0] == "kubectl"
        assert argv[-2:] == ["-n", self.namespace]
        args = list(argv[1:-2])
        if args[:2] == ["get", "deployment"]:
            name = args[2]
            spec = {"template": self._template(name, self.running(name))}
            return json.dumps({"metadata": {"uid": f"uid-{name}"}, "spec": spec})
        if args[:2] == ["get", "replicasets"]:
            return json.dumps({"items": self._replica_sets()})
        if args[:2] == ["rollout", "status"]:
            return "successfully rolled out"
        change = self._change(args)
        if self.refuse and self.refuse in args:
            raise ActionError("admission webhook denied the request")
        if "--dry-run=server" in args:
            self.dry_runs.append(change)
            return "(server dry run)"
        self.changes.append(change)
        kind, name = change
        if kind == "rollback_deploy":
            tag = self.revisions[name].pop(int(args[3].removeprefix("--to-revision=")))
            self.current[name] = max([*self.revisions[name], self.current[name]]) + 1
            self.revisions[name][self.current[name]] = tag
        else:
            patch = json.loads(args[3])
            notes = patch["spec"]["template"]["metadata"]["annotations"]
            self.restarted[name] = notes[KubernetesTarget.RESTARTED]
        return ""

    def _change(self, args: list[str]) -> tuple[str, str]:
        if args[:2] == ["rollout", "undo"]:
            return "rollback_deploy", args[2].removeprefix("deployment/")
        if args[0] == "patch":
            return "restart_service", args[1].removeprefix("deployment/")
        raise AssertionError(f"unexpected kubectl call: {args}")

    def _replica_sets(self) -> list[dict[str, Any]]:
        items = [
            {
                "metadata": {
                    "annotations": {"deployment.kubernetes.io/revision": str(rev)},
                    "ownerReferences": [{"uid": f"uid-{name}"}],
                },
                "spec": {"template": self._template(name, tag)},
            }
            for name, revisions in self.revisions.items()
            for rev, tag in revisions.items()
        ]
        stray = {"metadata": {"annotations": {}}, "spec": {"template": self._template("x", "9.9")}}
        return [*items, stray]
