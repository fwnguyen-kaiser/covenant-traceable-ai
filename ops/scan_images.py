"""Scan the immutable Linux/amd64 Compose images using a local Trivy process in Docker."""
import argparse
import json
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
SCANNER = "aquasec/trivy@sha256:6c905f47039ccead7e05e9c452b9a880e02d5a410d7eb6b70fa71fd9f7f54a36"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--all-profiles", action="store_true", help="Include optional Redis and Adminer.")
    args = parser.parse_args()
    compose = ["docker", "compose", "--env-file", ".env.example", "-f", "docker-compose.yml"]
    if args.all_profiles:
        compose.extend(["--profile", "*"])
    images = subprocess.check_output([*compose, "config", "--images"], cwd=ROOT, text=True).splitlines()
    if not images or any(not re.fullmatch(r"[\w./:-]+@sha256:[0-9a-f]{64}", img) for img in images):
        raise ValueError("Each selected Compose image must have an immutable digest.")
    findings = False
    for image in sorted(set(images)):
        result = subprocess.run([
            "docker", "run", "--rm", "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "-v", "covenant_trivy_db:/root/.cache/trivy", SCANNER, "image",
            "--image-src", "remote", "--platform", "linux/amd64", "--scanners", "vuln",
            "--severity", "HIGH,CRITICAL", "--no-progress", "--format", "json", image,
        ], stdout=subprocess.PIPE, check=True)
        report = json.loads(result.stdout)
        if report.get("SchemaVersion") != 2 or not report.get("Results"):
            raise ValueError(f"No usable scan results for {image}.")
        print(f"\n{image}", flush=True)
        issues = [item for target in report["Results"] for item in target.get("Vulnerabilities") or []]
        print(f"HIGH {sum(i['Severity'] == 'HIGH' for i in issues)}, "
              f"CRITICAL {sum(i['Severity'] == 'CRITICAL' for i in issues)}")
        for issue in issues:
            print(issue["Severity"], issue["VulnerabilityID"], issue["PkgName"],
                  issue["InstalledVersion"], "fixed:", issue.get("FixedVersion") or "unavailable")
        findings = findings or bool(issues)
    return 1 if findings else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Scan incomplete: {exc}", file=sys.stderr)
        sys.exit(2)
