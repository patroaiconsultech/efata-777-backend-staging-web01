"""Offline contract oracle only. Not an authorization service or runtime adapter."""
from dataclasses import dataclass, replace
import pytest

@dataclass(frozen=True)
class Fixture:
    classification: str | None = 'internal'
    tenant_match: bool = True
    active_membership: bool = True
    scope_allowed: bool = True
    purpose_allowed: bool = True
    canonical_agent: bool = True
    audience_known: bool = True
    current_epoch: bool = True
    dependencies_ok: bool = True
    active_version: bool = True


def phase0_reference(f: Fixture, fetch):
    # Lab oracle: no sensitive grant path, even with all flags true.
    if f.classification not in ('public', 'internal'):
        return False
    if not all(v is True for v in (f.tenant_match, f.active_membership,
        f.scope_allowed, f.purpose_allowed, f.canonical_agent,
        f.audience_known, f.current_epoch, f.dependencies_ok, f.active_version)):
        return False
    fetch()
    return True

@pytest.mark.parametrize('classification', ['confidential','restricted',None,'','unknown','INTERNAL'])
def test_sensitive_or_untrusted_classification_no_fetch(classification):
    reads=[]
    assert not phase0_reference(replace(Fixture(),classification=classification),lambda:reads.append(1))
    assert reads == []

@pytest.mark.parametrize('field', ['tenant_match','active_membership','scope_allowed','purpose_allowed','canonical_agent','audience_known','current_epoch','dependencies_ok','active_version'])
def test_missing_evidence_no_fetch(field):
    reads=[]
    assert not phase0_reference(replace(Fixture(), **{field: False}),lambda:reads.append(1))
    assert reads == []

@pytest.mark.parametrize('classification', ['public','internal'])
def test_compatible_fixture(classification):
    reads=[]
    assert phase0_reference(replace(Fixture(),classification=classification),lambda:reads.append(1))
    assert reads == [1]
