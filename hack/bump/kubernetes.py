#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "PyGithub>=2.6,<3",
#   "PyYAML>=6.0.2,<7",
# ]
# ///

from __future__ import annotations

import argparse
import os
import re
import sys
import unittest
from dataclasses import dataclass
from pathlib import Path
from textwrap import dedent
from typing import Any

import yaml
from github import Auth, Github
from github.GithubException import GithubException, UnknownObjectException

RELEASE_REPOSITORY = "vexxhost/capo-image-elements"
CNI_PROVIDER_REPOSITORY = "vexxhost/cluster-api-addon-provider-cni"
IMAGE_PREFIX = "ubuntu-24.04"

BASE_JOB_NAME = "magnum-cluster-api-hydrophone"
PROJECT_TEMPLATE_NAME = f"{BASE_JOB_NAME}-jobs"
VERSIONED_JOB_PREFIX = f"{BASE_JOB_NAME}-v"
NETWORK_DRIVERS = ("calico", "cilium")
IMAGE_URL = (
    "https://github.com/vexxhost/capo-image-elements/releases/download/"
    "{{ image_release }}/{{ image_prefix }}-{{ kube_tag }}.qcow2"
)

# Runs on the newest Kubernetes version with the default CNI, creates the
# cluster with kubelet serving certificate verification and runs only the
# tests that reach the kubelet through kube-apiserver.
KUBELET_SERVING_CERT_VERIFICATION_JOB = (
    f"{BASE_JOB_NAME}-kubelet-serving-cert-verification"
)
KUBELET_SERVING_CERT_VERIFICATION_FOCUS = [
    "Kubectl logs logs should be able to retrieve and filter logs",
    "Pods should support remote command execution over websockets",
    "Pods should support retrieving logs from the container over websockets",
    "Kubectl Port forwarding With a server listening on localhost "
    "should support forwarding over websockets",
]

KUBERNETES_IMAGE_RE = re.compile(r"^.+-v(?P<version>[0-9]+\.[0-9]+\.[0-9]+)\.qcow2$")
CNI_PROVIDER_VERSION_RE = re.compile(
    r"^CNI_PROVIDER_VERSION=\$\{CNI_PROVIDER_VERSION:-(?P<version>[^}]+)\}\s*$",
    re.MULTILINE,
)
SEMVER_RE = re.compile(
    r"^v?(?P<major>[0-9]+)\.(?P<minor>[0-9]+)(?:\.(?P<patch>[0-9]+))?"
    r"(?:-(?P<prerelease>[0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
COMPARATOR_RE = re.compile(r"^(?P<op>>=|<=|==|>|<|=)\s*(?P<version>.+)$")


class ScriptError(RuntimeError):
    pass


@dataclass(frozen=True)
class Release:
    tag_name: str
    name: str
    image_prefix: str
    versions: tuple[str, ...]


class IndentedDumper(yaml.SafeDumper):
    def increase_indent(self, flow: bool = False, indentless: bool = False) -> Any:
        return super().increase_indent(flow, False)


@dataclass(frozen=True, order=True)
class Semver:
    major: int
    minor: int
    patch: int
    is_release: bool
    prerelease: tuple[tuple[int, int | str], ...] = ()


def parse_semver(raw: str) -> Semver:
    match = SEMVER_RE.match(raw.strip())
    if not match:
        raise ScriptError(f"Invalid semantic version {raw!r}")
    prerelease_raw = match.group("prerelease")
    if prerelease_raw is None:
        return Semver(
            major=int(match.group("major")),
            minor=int(match.group("minor")),
            patch=int(match.group("patch") or 0),
            is_release=True,
        )
    prerelease_parts = tuple(
        (0, int(part)) if part.isdigit() else (1, part)
        for part in prerelease_raw.split(".")
    )
    return Semver(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch") or 0),
        is_release=False,
        prerelease=prerelease_parts,
    )


def semver_matches_constraint(version: str, constraint: str) -> bool:
    target = parse_semver(version)
    or_groups = [group.strip() for group in constraint.split("||") if group.strip()]
    if not or_groups:
        raise ScriptError(f"Empty Kubernetes version constraint {constraint!r}")

    for group in or_groups:
        clauses = [clause.strip() for clause in group.split(",") if clause.strip()]
        if not clauses:
            raise ScriptError(f"Empty constraint clause in {constraint!r}")
        matched = True
        for clause in clauses:
            comp = COMPARATOR_RE.match(clause)
            if not comp:
                raise ScriptError(
                    f"Unsupported Kubernetes version comparator {clause!r} "
                    f"in {constraint!r}"
                )
            op = comp.group("op")
            bound = parse_semver(comp.group("version"))
            if op == ">=":
                ok = target >= bound
            elif op == "<=":
                ok = target <= bound
            elif op == ">":
                ok = target > bound
            elif op == "<":
                ok = target < bound
            else:
                ok = target == bound
            if not ok:
                matched = False
                break
        if matched:
            return True
    return False


def parse_cni_provider_version(plugin_text: str) -> str:
    match = CNI_PROVIDER_VERSION_RE.search(plugin_text)
    if not match:
        raise ScriptError(
            "Unable to find CNI_PROVIDER_VERSION default in devstack/plugin.sh"
        )
    return match.group("version").strip().strip("\"'")


def parse_cni_catalog_constraints(
    catalog_yaml: str, network_driver: str
) -> tuple[str, ...]:
    data = yaml.safe_load(catalog_yaml)
    if not isinstance(data, dict) or not isinstance(data.get("minors"), list):
        raise ScriptError(f"Invalid CNI catalog format for {network_driver}")
    constraints = []
    for entry in data["minors"]:
        if isinstance(entry, dict) and isinstance(entry.get("kubernetes"), str):
            constraints.append(entry["kubernetes"])
    if not constraints:
        raise ScriptError(
            f"CNI catalog for {network_driver} defines no Kubernetes constraints"
        )
    return tuple(constraints)


def cni_supports_kubernetes(
    version: str,
    network_driver: str,
    cni_catalogs: dict[str, tuple[str, ...]] | None,
) -> bool:
    if cni_catalogs is None:
        return True
    constraints = cni_catalogs.get(network_driver)
    if constraints is None:
        return True
    return any(
        semver_matches_constraint(version, constraint) for constraint in constraints
    )


def fetch_cni_catalogs(
    repository: str,
    ref: str,
    network_drivers: tuple[str, ...] = NETWORK_DRIVERS,
) -> dict[str, tuple[str, ...]]:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    github = Github(auth=Auth.Token(token)) if token else Github()

    try:
        repo = github.get_repo(repository)
        catalogs: dict[str, tuple[str, ...]] = {}
        for driver in network_drivers:
            content = repo.get_contents(f"catalog/{driver}.yaml", ref=ref)
            if isinstance(content, list):
                raise ScriptError(
                    f"Expected file for catalog/{driver}.yaml in {repository}@{ref}"
                )
            catalogs[driver] = parse_cni_catalog_constraints(
                content.decoded_content.decode("utf-8"), driver
            )
        return catalogs
    except UnknownObjectException as exc:
        raise ScriptError(f"Unable to find CNI catalog in {repository}@{ref}") from exc
    except GithubException as exc:
        message = str(exc)
        if isinstance(exc.data, dict) and exc.data.get("message"):
            message = str(exc.data["message"])
        raise ScriptError(
            f"GitHub API request failed for {repository}@{ref}: {message}"
        ) from exc
    finally:
        github.close()


def semver_key(version: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in version.split("."))  # type: ignore[return-value]


def latest_release(repository: str, image_prefix: str) -> Release:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    github = Github(auth=Auth.Token(token)) if token else Github()

    try:
        repo = github.get_repo(repository)
        release = repo.get_latest_release()
        tag_name = release.tag_name
        assets = [asset.name for asset in release.get_assets()]

        if not tag_name:
            raise ScriptError(f"Latest release for {repository} has no tag name")

        return Release(
            tag_name=tag_name,
            name=release.name or tag_name,
            image_prefix=image_prefix,
            versions=versions_from_assets(tag_name, assets, image_prefix),
        )
    except UnknownObjectException as exc:
        raise ScriptError(
            f"Unable to find the latest release for {repository}"
        ) from exc
    except GithubException as exc:
        message = str(exc)
        if isinstance(exc.data, dict) and exc.data.get("message"):
            message = str(exc.data["message"])
        raise ScriptError(
            f"GitHub API request failed for {repository}: {message}"
        ) from exc
    finally:
        github.close()


def versions_from_assets(
    tag_name: str,
    assets: list[str],
    image_prefix: str,
) -> tuple[str, ...]:
    release_versions = set()
    image_versions = set()
    image_re = re.compile(
        rf"^{re.escape(image_prefix)}-v(?P<version>[0-9]+\.[0-9]+\.[0-9]+)\.qcow2$"
    )

    for asset in assets:
        release_match = KUBERNETES_IMAGE_RE.match(asset)
        if release_match:
            release_versions.add(release_match.group("version"))

        image_match = image_re.match(asset)
        if image_match:
            image_versions.add(image_match.group("version"))

    if not image_versions:
        raise ScriptError(f"Release {tag_name} has no {image_prefix} Kubernetes images")

    missing_versions = sorted(release_versions - image_versions, key=semver_key)
    if missing_versions:
        versions = "\n".join(f"  v{version}" for version in missing_versions)
        raise ScriptError(
            f"Release {tag_name} has Kubernetes versions without "
            f"{image_prefix} images:\n{versions}"
        )

    return tuple(sorted(image_versions, key=semver_key))


def dump_yaml(path: Path, document: list[Any]) -> None:
    path.write_text(
        yaml.dump(
            document,
            Dumper=IndentedDumper,
            sort_keys=False,
            width=4096,
        )
    )


def job_name(entry: Any) -> str | None:
    if not isinstance(entry, dict):
        return None

    job = entry.get("job")
    if not isinstance(job, dict):
        return None

    name = job.get("name")
    return name if isinstance(name, str) else None


def hydrophone_jobs(
    release: Release,
    cni_catalogs: dict[str, tuple[str, ...]] | None = None,
) -> list[dict[str, Any]]:
    check_jobs: list[Any] = []
    gate_jobs: list[str] = []
    for version in release.versions:
        for network_driver in NETWORK_DRIVERS:
            name = f"{VERSIONED_JOB_PREFIX}{version}-{network_driver}"
            if cni_supports_kubernetes(version, network_driver, cni_catalogs):
                check_jobs.append(name)
                gate_jobs.append(name)
            else:
                check_jobs.append({name: {"voting": False}})

    default_cni = NETWORK_DRIVERS[0]
    supported_default_versions = [
        version
        for version in release.versions
        if cni_supports_kubernetes(version, default_cni, cni_catalogs)
    ]
    kubelet_cert_version = (
        supported_default_versions[-1]
        if supported_default_versions
        else release.versions[-1]
    )
    if supported_default_versions:
        check_jobs.append(KUBELET_SERVING_CERT_VERIFICATION_JOB)
        gate_jobs.append(KUBELET_SERVING_CERT_VERIFICATION_JOB)
    else:
        check_jobs.append({KUBELET_SERVING_CERT_VERIFICATION_JOB: {"voting": False}})

    jobs = [
        {
            "project-template": {
                "name": PROJECT_TEMPLATE_NAME,
                "check": {"jobs": check_jobs},
                "gate": {"jobs": gate_jobs},
            }
        },
        {
            "job": {
                "name": BASE_JOB_NAME,
                "parent": "magnum-cluster-api-devstack",
                "abstract": True,
                "pre-run": "zuul.d/playbooks/hydrophone/pre.yml",
                "run": "zuul.d/playbooks/hydrophone/run.yml",
                "post-run": "zuul.d/playbooks/hydrophone/post.yml",
                "vars": {
                    "image_prefix": release.image_prefix,
                    "image_url": IMAGE_URL,
                    "devstack_localrc": {
                        "MAGNUM_GUEST_IMAGE_URL": "{{ image_url }}",
                    },
                },
            }
        },
    ]

    for version in release.versions:
        jobs.append(
            {
                "job": {
                    "name": f"{VERSIONED_JOB_PREFIX}{version}",
                    "parent": BASE_JOB_NAME,
                    "vars": {
                        "image_release": release.tag_name,
                        "kube_tag": f"v{version}",
                    },
                }
            }
        )

        for network_driver in NETWORK_DRIVERS:
            jobs.append(
                {
                    "job": {
                        "name": f"{VERSIONED_JOB_PREFIX}{version}-{network_driver}",
                        "parent": f"{VERSIONED_JOB_PREFIX}{version}",
                        "vars": {
                            "network_driver": network_driver,
                        },
                    }
                }
            )

    jobs.append(
        {
            "job": {
                "name": KUBELET_SERVING_CERT_VERIFICATION_JOB,
                "parent": f"{VERSIONED_JOB_PREFIX}{kubelet_cert_version}-{default_cni}",
                "vars": {
                    "kubelet_serving_cert_verification": True,
                    "hydrophone_focus": list(KUBELET_SERVING_CERT_VERIFICATION_FOCUS),
                },
            }
        }
    )

    return jobs


def prune_jobs_text(text: str) -> str:
    blocks: list[list[str]] = []
    current_block: list[str] = []

    for line in text.splitlines(keepends=True):
        if line.startswith("- job:") and current_block:
            blocks.append(current_block)
            current_block = []
        current_block.append(line)

    if current_block:
        blocks.append(current_block)

    kept_blocks = []
    for block in blocks:
        name = None
        for line in block:
            if line.startswith("    name: "):
                name = line.split(":", 1)[1].strip().strip("\"'")
                break

        if name == BASE_JOB_NAME or (
            name is not None and name.startswith(f"{BASE_JOB_NAME}-")
        ):
            continue
        kept_blocks.append("".join(block))

    return "".join(kept_blocks).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    root = Path(__file__).resolve().parents[2]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", default=RELEASE_REPOSITORY)
    parser.add_argument("--cni-repository", default=CNI_PROVIDER_REPOSITORY)
    parser.add_argument("--cni-provider-version", default=None)
    parser.add_argument(
        "--devstack-plugin-file",
        type=Path,
        default=root / "devstack/plugin.sh",
    )
    parser.add_argument("--image-prefix", default=IMAGE_PREFIX)
    parser.add_argument("--jobs-file", type=Path, default=root / "zuul.d/jobs.yaml")
    parser.add_argument(
        "--hydrophone-jobs-file",
        type=Path,
        default=root / "zuul.d/hydrophone-jobs.yaml",
    )
    parser.add_argument(
        "--project-file", type=Path, default=root / "zuul.d/project.yaml"
    )
    parser.add_argument(
        "--self-test", action="store_true", help="run embedded unit tests"
    )
    args = parser.parse_args(argv or sys.argv[1:])

    if args.self_test:
        suite = unittest.defaultTestLoader.loadTestsFromTestCase(KubernetesBumpTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1

    try:
        release = latest_release(args.repository, args.image_prefix)
        cni_provider_version = args.cni_provider_version or parse_cni_provider_version(
            args.devstack_plugin_file.read_text()
        )
        cni_catalogs = fetch_cni_catalogs(args.cni_repository, cni_provider_version)
        args.jobs_file.write_text(prune_jobs_text(args.jobs_file.read_text()))
        dump_yaml(args.hydrophone_jobs_file, hydrophone_jobs(release, cni_catalogs))
        dump_yaml(
            args.project_file,
            [{"project": {"templates": [PROJECT_TEMPLATE_NAME]}}],
        )
    except ScriptError as exc:
        print(exc, file=sys.stderr)
        return 1

    print(
        f"Updated Kubernetes versions in Zuul jobs from "
        f"{args.repository} {release.name} ({release.tag_name}) "
        f"using {args.cni_repository} {cni_provider_version}:"
    )
    for version in release.versions:
        voting = [
            f"{driver} ({'voting' if cni_supports_kubernetes(version, driver, cni_catalogs) else 'non-voting'})"
            for driver in NETWORK_DRIVERS
        ]
        print(f"  v{version}: {', '.join(voting)}")

    return 0


class KubernetesBumpTests(unittest.TestCase):
    def test_versions_from_assets_selects_all_image_versions(self) -> None:
        assets = [
            "debian-13-v1.33.12.qcow2",
            "debian-13-v1.34.8.qcow2",
            "ubuntu-22.04-v1.34.8.qcow2",
            "ubuntu-22.04-v1.33.12.qcow2",
            "ubuntu-24.04-v1.33.12.qcow2",
            "ubuntu-24.04-v1.34.8.qcow2",
        ]

        self.assertEqual(
            versions_from_assets("2026.05-7", assets, IMAGE_PREFIX),
            ("1.33.12", "1.34.8"),
        )

    def test_versions_from_assets_requires_prefix_for_every_release_version(
        self,
    ) -> None:
        assets = [
            "debian-13-v1.33.12.qcow2",
            "ubuntu-24.04-v1.34.8.qcow2",
        ]

        with self.assertRaisesRegex(ScriptError, "v1.33.12"):
            versions_from_assets("2026.05-7", assets, IMAGE_PREFIX)

    def test_hydrophone_jobs_include_template_base_release_and_network_jobs(
        self,
    ) -> None:
        release = Release(
            tag_name="2026.05-7",
            name="2026.05-7",
            image_prefix=IMAGE_PREFIX,
            versions=("1.33.12",),
        )
        document = hydrophone_jobs(release)

        template = document[0]["project-template"]
        self.assertEqual(template["name"], PROJECT_TEMPLATE_NAME)
        self.assertEqual(
            template["check"]["jobs"],
            [
                "magnum-cluster-api-hydrophone-v1.33.12-calico",
                "magnum-cluster-api-hydrophone-v1.33.12-cilium",
                "magnum-cluster-api-hydrophone-kubelet-serving-cert-verification",
            ],
        )
        self.assertEqual(template["gate"]["jobs"], template["check"]["jobs"])
        rendered = yaml.dump(
            document,
            Dumper=IndentedDumper,
            sort_keys=False,
            width=4096,
        )
        self.assertNotIn("&id", rendered)
        self.assertNotIn("*id", rendered)

        self.assertEqual(job_name(document[1]), BASE_JOB_NAME)
        self.assertIn("{{ image_release }}", document[1]["job"]["vars"]["image_url"])
        self.assertIn("{{ image_prefix }}", document[1]["job"]["vars"]["image_url"])
        self.assertEqual(document[1]["job"]["vars"]["image_prefix"], IMAGE_PREFIX)
        self.assertEqual(
            [job_name(entry) for entry in document[2:]],
            [
                "magnum-cluster-api-hydrophone-v1.33.12",
                "magnum-cluster-api-hydrophone-v1.33.12-calico",
                "magnum-cluster-api-hydrophone-v1.33.12-cilium",
                "magnum-cluster-api-hydrophone-kubelet-serving-cert-verification",
            ],
        )
        self.assertEqual(document[2]["job"]["vars"]["image_release"], "2026.05-7")
        self.assertEqual(
            document[-1]["job"]["parent"],
            "magnum-cluster-api-hydrophone-v1.33.12-calico",
        )

    def test_parse_cni_provider_version_from_devstack_plugin(self) -> None:
        text = dedent(
            """
            #!/bin/bash
            CNI_PROVIDER_VERSION=${CNI_PROVIDER_VERSION:-v0.1.1}
            """
        )
        self.assertEqual(parse_cni_provider_version(text), "v0.1.1")
        with self.assertRaises(ScriptError):
            parse_cni_provider_version("# no version here\n")

    def test_semver_matches_catalog_constraints(self) -> None:
        self.assertTrue(semver_matches_constraint("1.35.10", ">= 1.33.0-0, < 1.37.0-0"))
        self.assertTrue(semver_matches_constraint("1.36.6", ">= 1.33.0-0, < 1.37.0-0"))
        self.assertFalse(semver_matches_constraint("1.37.0", ">= 1.33.0-0, < 1.37.0-0"))
        self.assertFalse(semver_matches_constraint("1.37.2", ">= 1.33.0-0, < 1.37.0-0"))
        self.assertFalse(semver_matches_constraint("1.32.9", ">= 1.33.0-0, < 1.37.0-0"))
        self.assertTrue(
            semver_matches_constraint(
                "1.37.2", ">= 1.32.0-0, < 1.35.0-0 || >= 1.37.0-0, < 1.38.0-0"
            )
        )
        with self.assertRaises(ScriptError):
            semver_matches_constraint("1.36.6", "~1.36")

    def test_hydrophone_jobs_marks_unsupported_cni_non_voting(self) -> None:
        release = Release(
            tag_name="2026.11-2",
            name="2026.11-2",
            image_prefix=IMAGE_PREFIX,
            versions=("1.36.6", "1.37.2"),
        )
        catalogs = {
            "calico": parse_cni_catalog_constraints(
                dedent(
                    """
                    type: calico
                    minors:
                      - minor: "3.33"
                        version: v3.33.1
                        kubernetes: ">= 1.35.0-0, < 1.38.0-0"
                    """
                ),
                "calico",
            ),
            "cilium": parse_cni_catalog_constraints(
                dedent(
                    """
                    type: cilium
                    minors:
                      - minor: "1.20"
                        version: 1.20.5
                        kubernetes: ">= 1.33.0-0, < 1.37.0-0"
                    """
                ),
                "cilium",
            ),
        }
        document = hydrophone_jobs(release, cni_catalogs=catalogs)
        template = document[0]["project-template"]
        self.assertEqual(
            template["check"]["jobs"],
            [
                "magnum-cluster-api-hydrophone-v1.36.6-calico",
                "magnum-cluster-api-hydrophone-v1.36.6-cilium",
                "magnum-cluster-api-hydrophone-v1.37.2-calico",
                {"magnum-cluster-api-hydrophone-v1.37.2-cilium": {"voting": False}},
                "magnum-cluster-api-hydrophone-kubelet-serving-cert-verification",
            ],
        )
        self.assertEqual(
            template["gate"]["jobs"],
            [
                "magnum-cluster-api-hydrophone-v1.36.6-calico",
                "magnum-cluster-api-hydrophone-v1.36.6-cilium",
                "magnum-cluster-api-hydrophone-v1.37.2-calico",
                "magnum-cluster-api-hydrophone-kubelet-serving-cert-verification",
            ],
        )
        self.assertEqual(
            document[-1]["job"]["parent"],
            "magnum-cluster-api-hydrophone-v1.37.2-calico",
        )

    def test_hydrophone_jobs_picks_newest_supported_calico_for_kubelet_cert_job(
        self,
    ) -> None:
        release = Release(
            tag_name="2026.12-1",
            name="2026.12-1",
            image_prefix=IMAGE_PREFIX,
            versions=("1.36.6", "1.38.0"),
        )
        catalogs = {
            "calico": (">= 1.35.0-0, < 1.38.0-0",),
            "cilium": (">= 1.33.0-0, < 1.37.0-0",),
        }
        document = hydrophone_jobs(release, cni_catalogs=catalogs)
        template = document[0]["project-template"]
        self.assertIn(
            {"magnum-cluster-api-hydrophone-v1.38.0-calico": {"voting": False}},
            template["check"]["jobs"],
        )
        self.assertIn(
            "magnum-cluster-api-hydrophone-kubelet-serving-cert-verification",
            template["gate"]["jobs"],
        )
        self.assertEqual(
            document[-1]["job"]["parent"],
            "magnum-cluster-api-hydrophone-v1.36.6-calico",
        )

    def test_prune_jobs_text_preserves_non_hydrophone_job_format(self) -> None:
        text = dedent(
            """
            - job:
                name: magnum-cluster-api-devstack
                required-projects:
                  - opendev.org/openstack/barbican
                  - opendev.org/openstack/magnum
                nodeset:
                  nodes:
                    - name: controller
                      label: ubuntu-noble-16

            - job:
                name: magnum-cluster-api-hydrophone
            - job:
                name: magnum-cluster-api-hydrophone-v1.32.9
            - job:
                name: magnum-cluster-api-hydrophone-ubuntu-24.04-v1.32.9
            """
        )
        expected = dedent(
            """
            - job:
                name: magnum-cluster-api-devstack
                required-projects:
                  - opendev.org/openstack/barbican
                  - opendev.org/openstack/magnum
                nodeset:
                  nodes:
                    - name: controller
                      label: ubuntu-noble-16
            """
        )

        self.assertEqual(prune_jobs_text(text), expected)

    def test_project_file_uses_hydrophone_template_only(self) -> None:
        document = [{"project": {"templates": [PROJECT_TEMPLATE_NAME]}}]

        self.assertEqual(
            yaml.dump(
                document,
                Dumper=IndentedDumper,
                sort_keys=False,
                width=4096,
            ),
            dedent(
                """
                - project:
                    templates:
                      - magnum-cluster-api-hydrophone-jobs
                """
            ).lstrip(),
        )


if __name__ == "__main__":
    sys.exit(main())
