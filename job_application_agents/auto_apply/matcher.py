from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import re
import unicodedata
from typing import Any


@dataclass
class MatchBreakdown:
    skills_score: int  # 0–30
    experience_score: int  # 0–25
    role_score: int  # 0–20
    location_score: int  # 0–15
    company_fit_score: int  # 0–5
    compensation_score: int  # 0–5
    total_score: int = 0  # 0–100
    rating: str = "Medium Match"  # High Match (>=80), Medium Match (60-79), Low Match (<60)
    matched_skills: list[str] = field(default_factory=list)
    missing_skills: list[str] = field(default_factory=list)
    analysis: str = ""
    skill_evidence: dict[str, list[str]] = field(default_factory=dict)
    comparable_points: int = 100

    def __post_init__(self) -> None:
        earned = (
            self.skills_score
            + self.experience_score
            + self.role_score
            + self.location_score
            + self.company_fit_score
            + self.compensation_score
        )
        # A title alone carries at most 20/50. Sparse postings need independent
        # evidence before they can reach the usual shortlist threshold of 60.
        minimum = 50 if self.matched_skills or self.role_score else 100
        self.total_score = round(100 * earned / max(minimum, self.comparable_points))
        if self.rating == "Unscored":
            return
        if self.total_score >= 80:
            self.rating = "High Match"
        elif self.total_score >= 60:
            self.rating = "Medium Match"
        else:
            self.rating = "Low Match"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MatchBreakdown:
        return cls(
            skills_score=int(data.get("skills_score", 0)),
            experience_score=int(data.get("experience_score", 0)),
            role_score=int(data.get("role_score", 0)),
            location_score=int(data.get("location_score", 0)),
            company_fit_score=int(data.get("company_fit_score", 0)),
            compensation_score=int(data.get("compensation_score", 0)),
            rating=data.get("rating", "Low Match"),
            matched_skills=list(data.get("matched_skills", [])),
            missing_skills=list(data.get("missing_skills", [])),
            analysis=str(data.get("analysis", "")),
            skill_evidence=dict(data.get("skill_evidence", {})),
            comparable_points=int(data.get("comparable_points", 100)),
        )


ROLE_STOPWORDS = frozenset(
    "a an and as at au aux d de des du en et for h f l la le les of or the to un une with".split()
)
# Terms used to recognize tools in prose when an extractor supplies no structured list.
SKILL_NAMES = (
    "Excel", "Word", "Outlook", "Google Sheets", "Python", "React", "TypeScript", "Node.js",
    "Kubernetes", "Docker", "Terraform", "GCP", "AWS", "Kafka", "PostgreSQL", "Redis",
    "LangChain", "BigQuery", "Datadog", "CI/CD", "GraphQL", "SQL",
)


def _fold(value: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", value.casefold()) if not unicodedata.combining(c))


def _contains(text: str, phrase: str) -> bool:
    return bool(phrase and re.search(r"(?<![\w+#])" + re.escape(phrase) + r"(?![\w+#])", text))


def _supporting_text(claim: str) -> str:
    parts = re.split(r"[;!?]|\b(?:but|mais)\b", _fold(claim))
    negative = r"\b(?:no|not|never|without|lack|lacks|lacking|sans|pas|jamais|aucune?|manque)\b"
    return " ".join(part for part in parts if not re.search(negative, part))


def _terms(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [s.strip() for s in value if isinstance(s, str) and s.strip()]


def _role_words(title: str) -> set[str]:
    return set(re.findall(r"\w+", _fold(title))) - ROLE_STOPWORDS


def _required_years(requirements: str) -> float | None:
    matches = re.findall(
        r"\b(\d+(?:[.,]\d+)?)\s*\+?\s*(?:(?:-|–|to|a)\s*\d+\s*)?(?:years?|ans?|annees?)\b",
        requirements,
    )
    return max((float(value.replace(",", ".")) for value in matches), default=None)


def _has_compensation(value: Any) -> bool:
    return bool(value and str(value).strip().lower() not in {"unspecified", "non renseigné", "none", "null"})


def _years(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        years = float(value)
    except (TypeError, ValueError):
        return None
    return years if math.isfinite(years) and years >= 0 else None


class JobMatchScorer:
    """Score only supported matches. Missing evidence earns zero points."""

    @classmethod
    def score_job(
        cls,
        job_data: dict[str, Any],
        candidate: dict[str, Any] | None = None,
    ) -> MatchBreakdown:
        if not candidate:
            return MatchBreakdown(
                0, 0, 0, 0, 0, 0, rating="Unscored", comparable_points=0,
                analysis="No approved candidate evidence supplied.",
            )

        explicit_skills = _terms(candidate.get("skills"))
        claims = {
            f"skills[{idx}]": _supporting_text(skill)
            for idx, skill in enumerate(explicit_skills)
        }
        claims.update({key: _supporting_text(value) for key, value in candidate.get("skill_claims", {}).items()})
        requirements = _fold(" ".join(_terms(job_data.get("requirements"))))
        targets = {_fold(skill): skill for skill in _terms(job_data.get("technologies"))}
        for skill in (*SKILL_NAMES, *explicit_skills):
            term = _fold(skill)
            if _contains(requirements, term):
                targets.setdefault(term, skill)

        evidence: dict[str, list[str]] = {}
        missing: list[str] = []
        for term, skill in targets.items():
            support = [ref for ref, claim in claims.items() if _contains(claim, term)]
            if support:
                evidence[skill] = support
            else:
                missing.append(skill)
        skills_score = round(30 * len(evidence) / len(targets)) if targets else 0

        role_words = _role_words(str(job_data.get("role") or job_data.get("job_title") or ""))
        vacancy_words = role_words | _role_words(requirements)
        years = _years(candidate.get("years_experience"))
        for record in candidate.get("experience_by_domain", []):
            if _role_words(record["domain"]) & vacancy_words:
                years = max(years or 0, record["years"])
        required = _required_years(requirements)
        experience_score = 0
        if years is not None and required is not None:
            experience_score = round(25 * min(years / required, 1)) if required else 25

        target_roles = _terms(candidate.get("target_roles"))
        overlaps = (
            len(words & role_words) / len(words | role_words)
            for target in target_roles
            if (words := _role_words(target))
        )
        role_score = round(20 * max(overlaps, default=0))
        location = _fold(str(job_data.get("location") or "") + " " + str(job_data.get("work_model") or ""))
        preferred_locations = _terms(candidate.get("locations"))
        home = _fold(str(candidate.get("home_location") or ""))
        location_match = any(_contains(location, _fold(s)) for s in preferred_locations or [home])
        location_score = 15 if location_match else 0
        employer = _fold(str(job_data.get("company") or ""))
        company_score = 5 if employer in {_fold(c) for c in _terms(candidate.get("preferred_companies"))} else 0
        # The compensation component measures disclosure, independently of personal salary expectations.
        compensation_score = 5 if _has_compensation(job_data.get("compensation")) else 0
        comparable = sum((
            30 if targets else 0,
            25 if required is not None else 0,
            20 if role_words and target_roles else 0,
            15 if location.strip() and (preferred_locations or location_match) else 0,
            5 if employer and candidate.get("preferred_companies") else 0,
            compensation_score,
        ))
        analysis = "\n".join((
            f"Comparable criteria: {comparable}/100 possible points. Sparse scores use a 50-point minimum "
            "when the role or a skill matches. Other scores use the full scale.",
            f"Skills ({skills_score}/30): " + (", ".join(evidence) or "No supported matches."),
            f"Experience ({experience_score}/25): candidate years {years if years is not None else 'unspecified'}, "
            f"required years {required if required is not None else 'unspecified'}.",
            f"Role title overlap: {role_score}/20. Location overlap: {location_score}/15.",
            f"Preferred employer: {company_score}/5. Disclosed compensation: {compensation_score}/5.",
        ))
        return MatchBreakdown(
            skills_score, experience_score, role_score, location_score, company_score, compensation_score,
            matched_skills=list(evidence), missing_skills=missing, skill_evidence=evidence,
            comparable_points=comparable, analysis=analysis,
        )
