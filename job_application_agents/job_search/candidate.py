"""Read the current approved curriculum for local, deterministic job triage."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
from typing import Any


_NUMBER_WORDS = {
    word: number for number, word in enumerate(
        "zéro un deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze quinze seize".split()
    )
}


def _approved_roles(root: Path, manifest_bytes: bytes) -> list[str]:
    profiles = root / "master-curriculum" / "profiles"
    current = profiles / "current.json"
    if not current.is_file():
        return []
    pointer = json.loads(current.read_bytes())
    version = pointer["version"]
    if not re.fullmatch(r"p\d+", version):
        raise ValueError(f"Invalid profile version in {current}")
    approved_dir = profiles / "versions" / version
    version_manifest = json.loads((approved_dir / "manifest.json").read_bytes())
    catalog_path = approved_dir / "role-profiles.json"
    content = catalog_path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if digest != pointer["catalog_sha256"] or digest != version_manifest["catalog_sha256"]:
        raise ValueError(f"Approved profile hash mismatch: {catalog_path}")
    catalog = json.loads(content)
    binding = catalog.get("source_manifest") or {}
    if catalog.get("catalog_status") != "approved" or binding != pointer.get("source_manifest"):
        raise ValueError(f"Invalid approved profile catalog: {catalog_path}")
    if binding.get("sha256") != hashlib.sha256(manifest_bytes).hexdigest():
        # A newer CV can be scored on its own while a new role catalog is under review.
        return []
    review = (approved_dir / "profile-review.json").read_bytes()
    if hashlib.sha256(review).hexdigest() != version_manifest["review_sha256"] or json.loads(review).get("verdict") != "accept":
        raise ValueError(f"Approved profile review mismatch: {approved_dir}")
    return [role for profile in catalog["profiles"] for role in profile["target_roles"]]


def load_ranking_candidate(root: Path) -> dict[str, Any] | None:
    """Load verified current sources; staging and historical versions are never candidates."""
    sources = root / "sources"
    current = sources / "current.json"
    if not current.is_file():
        return None
    content = current.read_bytes()
    manifest = json.loads(content)
    if (manifest.get("schema_version") != 2 or not isinstance(manifest.get("source_hashes"), dict)
            or "identity.md" not in manifest["source_hashes"]):
        raise ValueError(f"Invalid approved curriculum manifest: {current}")
    claims: dict[str, str] = {}
    home_location = ""
    roles = _approved_roles(root, content)
    years: float | None = None
    by_domain = []
    for name in ("identity.md", "skills.md", "experience.md", "projects.md"):
        expected = manifest["source_hashes"].get(name)
        if expected is None:
            continue
        path = sources / name
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != expected:
            raise ValueError(f"Approved curriculum hash mismatch: {path}")
        for fact_id, claim in re.findall(r"^- \[(MC-[A-Z]+-\d+)\]\s+(.+)$", payload.decode("utf-8"), re.M):
            label, _, value = claim.partition(":")
            if name == "identity.md":
                if label.casefold() == "headline" and value.strip():
                    roles.append(value.strip())
                if label.casefold() == "location" and value.strip():
                    home_location = value.strip()
            else:
                claims[fact_id] = claim
                if label.casefold() == "years of experience" and re.fullmatch(r"\d+([.,]\d+)?", value.strip()):
                    years = float(value.strip().replace(",", "."))
                if fact_id.startswith("MC-EXP-"):
                    period = re.fullmatch(
                        r"(?:plus de |au moins |more than |over )?(\d+|\w+)\+?\s+"
                        r"(?:ans? d['’]expérience (?:en|dans)|years? (?:of )?experience (?:in|with))\s+(.+?)\.?",
                        claim, re.I,
                    )
                    if period:
                        number, domain = period.groups()
                        amount = int(number) if number.isdecimal() else _NUMBER_WORDS.get(number.casefold())
                        if amount is not None:
                            by_domain.append({"years": amount, "domain": domain})
    return {"skill_claims": claims, "target_roles": roles, "home_location": home_location,
            "years_experience": years, "experience_by_domain": by_domain}
