"""Deploy one immutable image to the existing Azure Container App."""

import json
import os
import re
import subprocess
import sys
import time
from urllib.request import urlopen


POLL_SECONDS = 10
READY_TIMEOUT_SECONDS = 600
PUBLIC_HEALTH_TIMEOUT_SECONDS = 120


def run_az(*arguments: str) -> str:
    return subprocess.run(
        ["az", *arguments], check=True, capture_output=True, text=True
    ).stdout


def app_state(resource_group: str, app_name: str) -> dict:
    return json.loads(
        run_az(
            "containerapp", "show", "--name", app_name,
            "--resource-group", resource_group, "--output", "json",
        )
    )


def revisions(resource_group: str, app_name: str) -> list[dict]:
    return json.loads(
        run_az(
            "containerapp", "revision", "list", "--name", app_name,
            "--resource-group", resource_group, "--output", "json",
        )
    )


def properties(revision: dict) -> dict:
    return revision.get("properties", {})


def revision_name(revision: dict) -> str:
    name = revision.get("name") or properties(revision).get("name")
    if not name:
        raise RuntimeError("Azure returned a revision without a name.")
    return name


def dashboard_image(revision: dict, registry: str) -> str:
    prefix = f"{registry}.azurecr.io/dashboard:"
    containers = properties(revision).get("template", {}).get("containers", [])
    matches = [
        container.get("image", "")
        for container in containers
        if container.get("image", "").startswith(prefix)
    ]
    if len(matches) != 1:
        raise RuntimeError("Could not uniquely identify the dashboard image in a revision.")
    return matches[0]


def is_healthy(revision: dict) -> bool:
    state = properties(revision)
    return (
        str(state.get("healthState", "")).lower() == "healthy"
        and str(state.get("runningState", "")).lower() == "running"
    )


def active_revision(items: list[dict], mode: str, registry: str) -> dict:
    active = [
        item for item in items
        if properties(item).get("active") is True and is_healthy(item)
    ]
    if mode == "multiple":
        active = [
            item for item in active
            if int(properties(item).get("trafficWeight") or 0) > 0
        ]
        if len(active) != 1 or int(properties(active[0]).get("trafficWeight") or 0) != 100:
            raise RuntimeError("Expected one healthy active revision receiving 100% of traffic.")
    elif len(active) != 1:
        raise RuntimeError("Expected exactly one healthy active revision.")
    dashboard_image(active[0], registry)
    return active[0]


def wait_for_revision(
    image: str, resource_group: str, app_name: str, registry: str
) -> dict:
    deadline = time.monotonic() + READY_TIMEOUT_SECONDS
    while True:
        matching = [
            item for item in revisions(resource_group, app_name)
            if dashboard_image(item, registry) == image and is_healthy(item)
        ]
        if matching:
            return max(
                matching,
                key=lambda item: properties(item).get("createdTime", ""),
            )
        if time.monotonic() >= deadline:
            raise TimeoutError(f"Container App revision did not become ready for image {image}.")
        time.sleep(POLL_SECONDS)


def assert_active_image(
    image: str, mode: str, resource_group: str, app_name: str, registry: str
) -> dict:
    items = revisions(resource_group, app_name)
    selected = active_revision(items, mode, registry)
    if dashboard_image(selected, registry) != image:
        raise RuntimeError("The active Container App revision does not match the requested image.")
    return selected


def verify_public_health(fqdn: str, sha: str | None = None) -> None:
    deadline = time.monotonic() + PUBLIC_HEALTH_TIMEOUT_SECONDS
    while True:
        try:
            with urlopen(f"https://{fqdn}/healthz", timeout=15) as response:
                body = response.read().decode("ascii")
                if response.status != 200 or body != "ok":
                    raise RuntimeError("The public HTTPS /healthz response was not healthy.")
                if sha is not None and response.headers.get("X-Build-Sha") != sha:
                    raise RuntimeError("The public /healthz build SHA does not match the release commit.")
                if sha is not None and response.headers.get("Cache-Control", "").lower() != "no-store":
                    raise RuntimeError("The public /healthz response is missing Cache-Control: no-store.")
            return
        except (OSError, RuntimeError) as failure:
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"The public HTTPS /healthz check did not verify: {failure}"
                ) from failure
            time.sleep(POLL_SECONDS)


def set_traffic(resource_group: str, app_name: str, revision: str) -> None:
    run_az(
        "containerapp", "ingress", "traffic", "set", "--name", app_name,
        "--resource-group", resource_group, "--revision-weight", f"{revision}=100",
    )


def restore_previous(
    previous: dict,
    previous_image: str,
    mode: str,
    resource_group: str,
    app_name: str,
    registry: str,
    fqdn: str,
) -> None:
    if mode == "multiple":
        set_traffic(resource_group, app_name, revision_name(previous))
    else:
        run_az(
            "containerapp", "update", "--name", app_name,
            "--resource-group", resource_group, "--image", previous_image,
        )
        wait_for_revision(previous_image, resource_group, app_name, registry)
    previous_tag = previous_image.rsplit(":", 1)[1]
    previous_sha = previous_tag if re.fullmatch(r"[0-9a-f]{40}", previous_tag) else None
    verify_public_health(fqdn, previous_sha)
    assert_active_image(previous_image, mode, resource_group, app_name, registry)
    print(f"Restored healthy revision {revision_name(previous)}.")


def deploy(
    target_image: str,
    resource_group: str,
    app_name: str,
    registry: str,
) -> None:
    match = re.fullmatch(
        rf"{re.escape(registry)}\.azurecr\.io/dashboard:([0-9a-f]{{40}})",
        target_image,
    )
    if not match:
        raise ValueError("TARGET_IMAGE must use the ACR dashboard repository and a full commit SHA tag.")
    sha = match.group(1)

    app = app_state(resource_group, app_name)
    config = app.get("properties", {}).get("configuration", {})
    mode = str(config.get("activeRevisionsMode", "")).lower()
    if mode not in {"single", "multiple"}:
        raise RuntimeError("Container App must report Single or Multiple active revision mode.")
    ingress = config.get("ingress", {})
    fqdn = ingress.get("fqdn")
    if not fqdn or ingress.get("external") is not True:
        raise RuntimeError("Container App must retain its existing external HTTPS ingress.")

    items = revisions(resource_group, app_name)
    serving = [
        item for item in items if properties(item).get("active") is True
        and (mode == "single" or int(properties(item).get("trafficWeight") or 0) > 0)
    ]
    if len(serving) == 1 and not is_healthy(serving[0]):
        verify_public_health(fqdn)
        wait_for_revision(dashboard_image(serving[0], registry), resource_group, app_name, registry)
        items = revisions(resource_group, app_name)
    previous = active_revision(items, mode, registry)
    previous_image = dashboard_image(previous, registry)
    update_started = previous_image != target_image
    try:
        if update_started:
            run_az(
                "containerapp", "update", "--name", app_name,
                "--resource-group", resource_group, "--image", target_image,
            )
        ready = wait_for_revision(target_image, resource_group, app_name, registry)
        if mode == "multiple":
            set_traffic(resource_group, app_name, revision_name(ready))
        verify_public_health(fqdn, sha)
        assert_active_image(target_image, mode, resource_group, app_name, registry)
        print(f"Deployment verified: {revision_name(ready)} serves commit {sha}.")
    except Exception as failure:
        if update_started:
            try:
                restore_previous(
                    previous, previous_image, mode, resource_group, app_name,
                    registry, fqdn,
                )
            except Exception as rollback_failure:
                raise RuntimeError(
                    f"Deployment failed ({failure}); restoring the prior healthy revision also failed "
                    f"({rollback_failure})."
                ) from failure
        raise


def main() -> int:
    required = (
        "TARGET_IMAGE", "AZURE_RESOURCE_GROUP",
        "AZURE_CONTAINER_APP", "AZURE_ACR_NAME",
    )
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        print(f"Missing deployment environment variables: {', '.join(missing)}", file=sys.stderr)
        return 2
    deploy(
        os.environ["TARGET_IMAGE"],
        os.environ["AZURE_RESOURCE_GROUP"],
        os.environ["AZURE_CONTAINER_APP"],
        os.environ["AZURE_ACR_NAME"],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
