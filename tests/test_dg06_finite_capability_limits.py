"""EFATA-DG06: configuration limits must reject non-finite numbers."""
import pytest
from orkio_v2.services.capability_policy import CapabilityPolicyError, _env_float

@pytest.mark.parametrize('raw', ['nan', 'NaN', '+nan', '-nan', 'inf', '-inf', '1e999'])
def test_nonfinite_limit_rejected(monkeypatch, raw):
    monkeypatch.setenv('DG06_TEST_BOUND', raw)
    with pytest.raises(CapabilityPolicyError):
        _env_float('DG06_TEST_BOUND', 3.0, 0.25, 10.0)

@pytest.mark.parametrize('raw,expected', [('0.25',0.25), ('10',10.0), ('3.5',3.5)])
def test_finite_limit_accepted(monkeypatch, raw, expected):
    monkeypatch.setenv('DG06_TEST_BOUND', raw)
    assert _env_float('DG06_TEST_BOUND', 3.0, 0.25, 10.0) == expected

def test_default_limit(monkeypatch):
    monkeypatch.delenv('DG06_TEST_BOUND', raising=False)
    assert _env_float('DG06_TEST_BOUND', 3.0, 0.25, 10.0) == 3.0
