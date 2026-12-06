from datetime import date
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from job_application_agents.auto_apply.matcher import JobMatchScorer
from job_application_agents.job_search.candidate import load_ranking_candidate
from job_application_agents.job_search.ranking import rank_jobs

ROOT = Path(__file__).resolve().parents[2]


class RankingTests(unittest.TestCase):
    def test_unrelated_french_role_and_years(self):
        candidate = {"skills": ["Excel"], "target_roles": ["Gestionnaire de scolarité"],
                     "locations": ["Lyon"], "years_experience": 1}
        job = {"role": "Responsable de cuisine", "location": "Paris",
               "requirements": ["10 ans d’expérience en restauration."]}
        score = JobMatchScorer.score_job(job, candidate)
        self.assertEqual(score.role_score, 0)
        self.assertEqual(score.location_score, 0)
        self.assertEqual(score.matched_skills, [])
        self.assertLess(score.experience_score, 5)
        self.assertNotIn("sponsorship", score.analysis)
        self.assertEqual(JobMatchScorer.score_job(job).total_score, 0)

    def test_technical_matches_have_evidence_and_respect_word_boundaries(self):
        result = JobMatchScorer.score_job(
            {"requirements": ["Excellent knowledge of PostgreSQL and Excel."], "technologies": ["C++"]},
            {"skills": ["Excel", "SQL", "C"]},
        )
        self.assertEqual(result.matched_skills, ["Excel"])
        self.assertEqual(result.skill_evidence["Excel"], ["skills[0]"])
        self.assertEqual(set(result.missing_skills), {"C++", "PostgreSQL"})

    def test_sparse_non_technical_posting_and_negated_skill(self):
        candidate = {
            "skill_claims": {"MC-SKILL-001": "Maîtrise d’Excel mais aucune expérience avec Apogée."},
            "target_roles": ["Gestionnaire de scolarité"],
            "experience_by_domain": [{"years": 11, "domain": "administration scolaire"}],
        }
        same_role = {"role": "Gestionnaire de scolarité"}
        title_only = JobMatchScorer.score_job(same_role, candidate)
        self.assertLess(title_only.total_score, 60)
        score = JobMatchScorer.score_job({
            **same_role, "technologies": ["Excel", "Apogée"],
            "requirements": ["3 à 5 ans d’expérience en administration scolaire."],
        }, candidate)
        self.assertEqual(score.comparable_points, 75)
        self.assertEqual(score.experience_score, 25)
        self.assertEqual(score.skill_evidence, {"Excel": ["MC-SKILL-001"]})
        self.assertGreaterEqual(score.total_score, 60)
        unrelated = JobMatchScorer.score_job({
            "role": "Chef de cuisine", "requirements": ["5 ans d'expérience en restauration."],
        }, candidate)
        self.assertEqual(unrelated.experience_score, 0)
        self.assertEqual(unrelated.total_score, 0)
        without_role_or_skills = JobMatchScorer.score_job({
            "role": "Chef", "requirements": ["3 years of experience"], "location": "Lyon",
        }, {"years_experience": 5, "locations": ["Lyon"]})
        self.assertLess(without_role_or_skills.total_score, 60)

    def test_reference_aliases_partial_order_and_expiry(self):
        first = {"source_job_id": "123", "company": "A", "canonical_url": "https://portal.test/1",
                 "extraction_status": "partial"}
        second = {**first, "canonical_url": "https://employer.test/1", "role": "Archiviste",
                  "extraction_status": "complete", "closes_at": "2026-03-01"}
        other = {**second, "company": "B", "canonical_url": "https://elsewhere.test/1"}
        today = date(2026, 3, 1)
        for jobs in ([first, second, other], [other, second, first]):
            self.assertEqual([r["company"] for r in rank_jobs(jobs, today=today)], ["A", "B"])
            self.assertEqual([r["company"] for r in rank_jobs(
                jobs, today=today, tracked_keys={"url:https://portal.test/1"}
            )], ["B"])
        expired = {**second, "closes_at": "2020-03-01"}
        self.assertEqual(rank_jobs([expired, {**second, "closes_at": None}], today=today), [])
        self.assertEqual(rank_jobs([{"status": "STAGED", "job_data": first}], today=today), [])
        self.assertEqual(rank_jobs([expired, second], today=today)[0]["role"], "Archiviste")

    def test_transitive_variants_do_not_yield_duplicate_rows(self):
        shared = {"company": "Company", "role": "Analyst"}
        jobs = [
            {**shared, "canonical_url": "https://ats.test/1"},
            {**shared, "canonical_url": "https://portal.test/2"},
            {**shared, "canonical_url": "https://ats.test/1", "source_url": "https://portal.test/2"},
        ]
        self.assertEqual(len(rank_jobs(jobs)), 1)
        self.assertEqual(rank_jobs(jobs, tracked_keys={"url:https://portal.test/2"}), [])

    def test_cli_loads_hash_verified_approved_facts_from_setup_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            data_root = home / "Documents/job-search"
            sources = data_root / "sources"
            sources.mkdir(parents=True)
            data = {
                "identity.md": "- [MC-ID-001] Headline: Archiviste\n",
                "skills.md": "- [MC-SKILL-001] Gestion de tableaux sous Excel.\n",
                "experience.md": "- [MC-EXP-001] Plus de onze ans d’expérience en administration scolaire.\n",
            }
            hashes = {}
            for name, content in data.items():
                (sources / name).write_text(content, encoding="utf-8")
                hashes[name] = hashlib.sha256(content.encode()).hexdigest()
            (sources / "current.json").write_text(json.dumps({
                "schema_version": 2, "version": "v001", "source_dir": str(sources),
                "markdown_sources": list(hashes), "source_hashes": hashes,
            }), encoding="utf-8")
            job_dir = data_root / "staging_job/first"
            job_dir.mkdir(parents=True)
            (job_dir / "job.json").write_text(json.dumps({
                "company": "A", "role": "Archiviste", "technologies": ["Excel", "Docker"],
            }), encoding="utf-8")
            env = {**os.environ, "HOME": str(home), "JAA_DATA_ROOT": "", "INTEGRATIONS_DATA_ROOT": ""}
            result = subprocess.run([sys.executable, str(ROOT / "scripts/rank_jobs.py")],
                                    cwd=home, env=env, capture_output=True, text=True, check=True)
            row = json.loads(result.stdout)["results"][0]
            self.assertEqual(row["match_breakdown"]["skill_evidence"], {"Excel": ["MC-SKILL-001"]})
            self.assertEqual(row["match_breakdown"]["role_score"], 20)
            self.assertEqual(load_ranking_candidate(data_root)["experience_by_domain"],
                             [{"years": 11, "domain": "administration scolaire"}])
            (sources / "skills.md").write_text("- [MC-SKILL-001] Docker.", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                load_ranking_candidate(data_root)
