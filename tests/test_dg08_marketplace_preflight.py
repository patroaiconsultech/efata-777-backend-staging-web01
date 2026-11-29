from dataclasses import replace
from datetime import datetime, timedelta, timezone
import unittest

from orkio_v2.services.dg08_marketplace_preflight import (
    Candidate, ReviewContext, ReviewRecord, review_candidate,
)


class MarketplacePreflightTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 27, tzinfo=timezone.utc)
        self.candidate = Candidate('sample.reader', '1.2.3', 'a' * 64, frozenset({'documents.read'}))
        self.context = ReviewContext('tenant-a', 'user-a', self.now, True)
        self.record = ReviewRecord('tenant-a', 'user-a', self.candidate, 'review-1', self.now + timedelta(minutes=1))

    def check(self, reason, **overrides):
        args = dict(candidate=self.candidate, context=self.context, trusted_catalog=(self.candidate,), record=self.record)
        args.update(overrides)
        decision = review_candidate(**args)
        self.assertEqual(decision.reason, reason)
        self.assertFalse(decision.execution_allowed)
        self.assertEqual(decision.eligible_for_review, reason == 'ELIGIBLE_FOR_FURTHER_REVIEW')

    def test_review_only(self): self.check('ELIGIBLE_FOR_FURTHER_REVIEW')
    def test_disabled(self): self.check('DISABLED', context=replace(self.context, enabled=False))
    def test_default_disabled(self): self.check('DISABLED', context=ReviewContext('t', 'u', self.now))
    def test_missing_identity(self): self.check('INVALID_CONTEXT', context=replace(self.context, tenant_id=''))
    def test_naive_clock(self): self.check('INVALID_CONTEXT', context=replace(self.context, now=self.now.replace(tzinfo=None)))
    def test_unknown_scope(self): self.check('INVALID_OR_UNSUPPORTED_CANDIDATE', candidate=replace(self.candidate, scopes=frozenset({'root'})))
    def test_wildcard(self): self.check('INVALID_OR_UNSUPPORTED_CANDIDATE', candidate=replace(self.candidate, scopes=frozenset({'*'})))
    def test_write(self): self.check('INVALID_OR_UNSUPPORTED_CANDIDATE', candidate=replace(self.candidate, scopes=frozenset({'documents.write'})))
    def test_empty_scope(self): self.check('INVALID_OR_UNSUPPORTED_CANDIDATE', candidate=replace(self.candidate, scopes=frozenset()))
    def test_invalid_version(self): self.check('INVALID_OR_UNSUPPORTED_CANDIDATE', candidate=replace(self.candidate, version='latest'))
    def test_invalid_hash(self): self.check('INVALID_OR_UNSUPPORTED_CANDIDATE', candidate=replace(self.candidate, artifact_sha256='unverified'))
    def test_missing_catalog(self): self.check('CATALOG_PIN_MISMATCH', trusted_catalog=())
    def test_duplicate_catalog(self): self.check('CATALOG_PIN_MISMATCH', trusted_catalog=(self.candidate, self.candidate))
    def test_changed_artifact(self): self.check('CATALOG_PIN_MISMATCH', candidate=replace(self.candidate, artifact_sha256='b'*64))
    def test_no_record(self): self.check('REVIEW_RECORD_REQUIRED', record=None)
    def test_no_approval_id(self): self.check('REVIEW_RECORD_REQUIRED', record=replace(self.record, approval_id=''))
    def test_other_tenant(self): self.check('REVIEW_SUBJECT_MISMATCH', context=replace(self.context, tenant_id='tenant-b'))
    def test_other_user(self): self.check('REVIEW_SUBJECT_MISMATCH', context=replace(self.context, user_id='user-b'))
    def test_scope_changed(self): self.check('REVIEW_PIN_MISMATCH', record=replace(self.record, candidate=replace(self.candidate, scopes=frozenset({'calendar.read'}))))
    def test_revoked(self): self.check('REVIEW_REVOKED', record=replace(self.record, revoked=True))
    def test_expired(self): self.check('REVIEW_EXPIRED_OR_INVALID', record=replace(self.record, expires_at=self.now))
    def test_naive_expiry(self): self.check('REVIEW_EXPIRED_OR_INVALID', record=replace(self.record, expires_at=self.now.replace(tzinfo=None)))


if __name__ == '__main__':
    unittest.main()
