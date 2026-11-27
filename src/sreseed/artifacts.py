"""Safe JSON artifact serialization used by the CLI and CI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sreseed.control_plane import OnboardingResult


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(path)


def write_json_artifact(path: Path, payload: Any) -> Path:
    """Atomically write an arbitrary JSON-serializable artifact."""

    resolved = path.expanduser().resolve()
    _write_json(resolved, payload)
    return resolved


def write_onboarding_result(result: OnboardingResult, output_dir: Path) -> list[Path]:
    """Write versionable artifacts and return their paths."""

    destination = output_dir.expanduser().resolve()
    written: list[Path] = []

    profile_path = destination / "system-profile.json"
    _write_json(profile_path, result.profile.model_dump(mode="json"))
    written.append(profile_path)

    claims_path = destination / "knowledge-claims.json"
    _write_json(
        claims_path,
        [claim.model_dump(mode="json") for claim in result.claims],
    )
    written.append(claims_path)

    if result.package is not None:
        package_path = destination / "agent-package.json"
        _write_json(package_path, result.package.model_dump(mode="json"))
        written.append(package_path)

    summary_path = destination / "summary.json"
    _write_json(
        summary_path,
        {
            "system_id": result.profile.system_id,
            "fingerprint": result.profile.fingerprint,
            "resources": len(result.profile.resources),
            "services": len(result.profile.services),
            "dependencies": len(result.profile.dependencies),
            "knowledge_gaps": len(result.profile.knowledge_gaps),
            "claims": len(result.claims),
            "package_id": result.package.package_id if result.package else None,
        },
    )
    written.append(summary_path)
    return written
