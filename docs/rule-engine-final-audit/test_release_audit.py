"""Independent characterization of release boundary and evidence binding."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/rule_engine_independent'))
from conftest import make_context
from app.services.rules.engine import RuleEngine
from app.services.rules.schemas import HarnessVerdict
from app.api.routes.rules import list_verdicts


def test_synthetic_accept_explicitly_ineligible():
    verdict = RuleEngine().evaluate_context(make_context(RuleEngine()))
    assert verdict.verdict == 'ACCEPT'
    assert verdict.production_release_eligible is False
    assert verdict.production_uncertainty_policy == 'unapproved'


def test_foreign_reference_is_not_authenticated_by_engine():
    engine = RuleEngine()
    context = make_context(engine)
    context.observations['MSIL-TOL-D0'].reference = 'another-product-another-revision'
    verdict = engine.evaluate_context(context)
    assert verdict.verdict == 'ACCEPT'
    assert verdict.production_release_eligible is False


def test_verdict_list_drops_release_eligibility():
    from types import SimpleNamespace
    from datetime import datetime
    class Query:
        def order_by(self, *args): return self
        def offset(self, *args): return self
        def limit(self, *args): return self
        def all(self):
            return [SimpleNamespace(verdict_id='1', timestamp=datetime(2026, 1, 1), verdict='ACCEPT', variant='A', part_no='P', rule_pack_version='1', calibration_provenance='verified_physical', total_rules=1, passed_count=1, failed_count=0, review_count=0, not_evaluated_count=0, reaction_plan='', results_json={'production_release_eligible': False})]
    class DB:
        def query(self, *args): return Query()
    result = list_verdicts(limit=20, offset=0, db=DB())[0]
    assert result['verdict'] == 'ACCEPT'
    assert 'production_release_eligible' not in result


def test_image_results_are_separate_from_input():
    engine = RuleEngine()
    context = make_context(engine)
    verdict = engine.evaluate_context(context)
    verdict.rule_results.clear()
    assert engine.evaluate_context(context).verdict == 'ACCEPT'
    assert len(engine.evaluate_context(context).rule_results) > 0
