import json
import unittest
from unittest.mock import patch

import deploy_container_app as deployment


SHA = "a" * 40
OLD_SHA = "b" * 40
REGISTRY = "exampleacr"
TARGET_IMAGE = f"{REGISTRY}.azurecr.io/dashboard:{SHA}"
OLD_IMAGE = f"{REGISTRY}.azurecr.io/dashboard:{OLD_SHA}"


def revision(name, image, *, active=True, health="Healthy", running="Running", weight=100):
    return {
        "name": name,
        "properties": {
            "active": active,
            "healthState": health,
            "runningState": running,
            "trafficWeight": weight,
            "createdTime": name,
            "template": {"containers": [{"name": "dashboard", "image": image}]},
        },
    }


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.mode = "Single"
        self.current_image = OLD_IMAGE
        self.old = revision("old", OLD_IMAGE)
        self.new = revision("new", TARGET_IMAGE, active=False, weight=0)
        self.commands = []

    def run_az(self, *args):
        self.commands.append(args)
        if args[:2] == ("containerapp", "show"):
            return json.dumps({
                "properties": {
                    "configuration": {
                        "activeRevisionsMode": self.mode,
                        "ingress": {"external": True, "fqdn": "service.example.net"},
                    }
                }
            })
        if args[:3] == ("containerapp", "revision", "list"):
            if self.current_image == OLD_IMAGE:
                items = [self.old]
            elif self.mode.lower() == "multiple":
                items = [self.old, self.new]
            else:
                self.old = revision("old", OLD_IMAGE, active=False, weight=0)
                self.new = revision("new", TARGET_IMAGE, weight=100)
                items = [self.old, self.new]
            return json.dumps(items)
        if args[:2] == ("containerapp", "update"):
            image = args[args.index("--image") + 1]
            self.current_image = image
            if image == OLD_IMAGE:
                self.old = revision("old", OLD_IMAGE, weight=100)
            return ""
        if args[:4] == ("containerapp", "ingress", "traffic", "set"):
            selected = args[args.index("--revision-weight") + 1].split("=", 1)[0]
            self.old = revision("old", OLD_IMAGE, active=selected == "old", weight=100 if selected == "old" else 0)
            self.new = revision("new", TARGET_IMAGE, active=selected == "new", weight=100 if selected == "new" else 0)
            return ""
        self.fail(f"Unexpected Azure CLI call: {args}")

    def test_multiple_revision_deploy_routes_after_readiness_and_verifies_sha(self):
        self.mode = "Multiple"
        health_checks = []
        with (
            patch.object(deployment, "run_az", side_effect=self.run_az),
            patch.object(
                deployment, "verify_public_health",
                side_effect=lambda *args: health_checks.append(args),
            ),
            patch.object(deployment, "READY_TIMEOUT_SECONDS", 0),
        ):
            deployment.deploy(TARGET_IMAGE, "rg", "app", REGISTRY)

        calls = [command for command in self.commands]
        update = next(command for command in calls if command[:2] == ("containerapp", "update"))
        route = next(command for command in calls if command[:4] == ("containerapp", "ingress", "traffic", "set"))
        self.assertEqual(update[-2:], ("--image", TARGET_IMAGE))
        self.assertIn("new=100", route)
        self.assertEqual(health_checks, [("service.example.net", SHA)])

    def test_public_sha_failure_restores_previous_single_revision_image(self):
        health_checks = iter([RuntimeError("wrong public build SHA"), None])

        def verify(*_args):
            result = next(health_checks)
            if result:
                raise result

        with (
            patch.object(deployment, "run_az", side_effect=self.run_az),
            patch.object(deployment, "verify_public_health", side_effect=verify),
            patch.object(deployment, "READY_TIMEOUT_SECONDS", 0),
        ):
            with self.assertRaisesRegex(RuntimeError, "wrong public build SHA"):
                deployment.deploy(TARGET_IMAGE, "rg", "app", REGISTRY)

        updates = [command for command in self.commands if command[:2] == ("containerapp", "update")]
        self.assertEqual([command[-1] for command in updates], [TARGET_IMAGE, OLD_IMAGE])
        self.assertEqual(self.current_image, OLD_IMAGE)

    def test_rejects_non_commit_tag_before_azure_calls(self):
        with self.assertRaisesRegex(ValueError, "full commit SHA"):
            deployment.deploy(f"{REGISTRY}.azurecr.io/dashboard:latest", "rg", "app", REGISTRY)
        self.assertEqual(self.commands, [])

    def test_public_health_requires_matching_sha_and_no_store(self):
        class FakeResponse:
            status = 200
            headers = {"X-Build-Sha": SHA, "Cache-Control": "no-store"}

            def read(self):
                return b"ok"

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

        with (
            patch.object(deployment, "urlopen", return_value=FakeResponse()),
            patch.object(deployment, "PUBLIC_HEALTH_TIMEOUT_SECONDS", 0),
        ):
            deployment.verify_public_health("service.example.net", SHA)
            with self.assertRaisesRegex(RuntimeError, "build SHA"):
                deployment.verify_public_health("service.example.net", OLD_SHA)


if __name__ == "__main__":
    unittest.main()
