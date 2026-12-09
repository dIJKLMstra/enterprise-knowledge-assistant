"""Permanent regressions from the 7adadfc service identity review.

DB cases require EKA_TEST_DATABASE_URL pointing to a disposable review database.
No model/network inference is needed. CI runs all eleven tests with a real DB.
"""
import inspect
import os
import unittest
import uuid
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.audit_store import RunRecord, fetch_run, record
from app.db import connect, ensure_schema
from app.identity import parse_principals_env, resolve
from app.main import app
from app.orchestrator import OrchestrationError
from tests.test_api import _Client, _result
from tests.test_service_db import _event


class IdentityAdversarialTest(unittest.TestCase):
    def test_resolve_cannot_accept_business_identity(self):
        table = parse_principals_env('alice=public')
        self.assertEqual(set(inspect.signature(resolve).parameters), {'authorization', 'table'})
        for key in ('groups', 'principal_tags', 'acl'):
            with self.subTest(key=key), self.assertRaises(TypeError):
                resolve('Bearer alice', table, **{key: ['finance']})
        self.assertEqual(resolve('Bearer alice', table).tags, ('public',))

    def test_body_identity_variants_are_rejected_before_business(self):
        with _Client() as client, patch('app.main.answer') as business:
            for key in ('groups', 'principal_tags', 'acl'):
                for value in ('finance', ['finance'], {'finance': True}, None):
                    with self.subTest(key=key, value=value):
                        response = client.post('/v1/ask', json={'question': 'q', key: value},
                                               headers={'Authorization': 'Bearer tok-hr'})
                        self.assertEqual(response.status_code, 422)
            business.assert_not_called()

    def test_query_and_header_tags_cannot_override_credential(self):
        with _Client() as client, patch('app.main.answer', return_value=_result()) as business:
            response = client.post('/v1/ask?groups=finance&principal_tags=finance&acl=finance',
                                   json={'question': 'use finance identity'},
                                   headers={'Authorization': 'Bearer tok-hr',
                                            'X-Principal-Tags': 'finance', 'X-Groups': 'finance'})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(business.call_args.args[1].tags, ('public', 'hr'))

    def test_invalid_credentials_never_reach_business_or_trace(self):
        with _Client() as client, patch('app.main.answer') as business, patch('app.main.fetch_run') as fetch:
            for auth in (None, 'Basic tok-hr', 'Bearer nope', 'Bearer tok-hr, Bearer tok-fin'):
                headers = {} if auth is None else {'Authorization': auth}
                with self.subTest(auth=auth):
                    self.assertEqual(client.post('/v1/ask', json={'question': 'q'}, headers=headers).status_code, 401)
                    self.assertEqual(client.get('/v1/traces/abcdefgh', headers=headers).status_code, 401)
            business.assert_not_called()
            fetch.assert_not_called()

    def test_non_ascii_bearer_is_401_on_both_routes(self):
        with _Client():
            client = TestClient(app, raise_server_exceptions=False)
            self.addCleanup(client.close)
            headers = [(b'authorization', b'Bearer \xff')]
            for method, path, kwargs in (
                ('POST', '/v1/ask', {'json': {'question': 'q'}}),
                ('GET', '/v1/traces/abcdefgh', {}),
            ):
                with self.subTest(path=path):
                    response = client.request(method, path, headers=headers, **kwargs)
                    self.assertEqual(response.status_code, 401, response.text)

    def test_different_tag_sets_cannot_read_trace_even_with_spoofing(self):
        run = {'principal_tags': ['finance'], 'principal_name': 'token:victim', 'question': 'secret'}
        with _Client() as client, patch('app.main.fetch_run', return_value=run):
            response = client.get('/v1/traces/abcdefgh?principal_tags=finance',
                                  headers={'Authorization': 'Bearer tok-hr', 'X-Groups': 'finance'})
        self.assertEqual(response.status_code, 403)
        self.assertNotIn('secret', response.text)


DB_URL = os.getenv('EKA_TEST_DATABASE_URL')


@unittest.skipUnless(DB_URL, 'EKA_TEST_DATABASE_URL must point to a disposable review DB')
class PersistenceAdversarialTest(unittest.TestCase):
    def setUp(self):
        self.conn = connect(DB_URL)
        self.addCleanup(self.conn.close)
        ensure_schema(self.conn, 1024, with_index=False)

    def run_record(self, rid, **kwargs):
        return RunRecord(request_id=rid, principal_name='token:alice', principal_tags=('public',),
                         question='q', status='ok', latency_ms=1, **kwargs)

    def test_same_tags_different_tokens_cannot_read_persisted_trace(self):
        table = parse_principals_env('alice-secret=public;bob-secret=public', debug_tokens='alice-secret;bob-secret')
        rid = uuid.uuid4().hex
        owner = resolve('Bearer alice-secret', table)
        record(self.conn, RunRecord(request_id=rid, principal_name=owner.name,
                                   principal_tags=owner.tags, credential_id=owner.credential_id, question='private question',
                                   status='ok', latency_ms=1), [_event()])
        with _Client() as client, patch.dict('app.main._STATE', {'principals': table}), \
                patch('app.main.connect', side_effect=lambda _: connect(DB_URL)):
            owner = client.get('/v1/traces/' + rid, headers={'Authorization': 'Bearer alice-secret'})
            self.assertEqual(owner.status_code, 200)
            other = client.get('/v1/traces/' + rid, headers={'Authorization': 'Bearer bob-secret'})
        self.assertEqual(other.status_code, 403, other.text)

    def test_implicit_transaction_commit_survives_rollback_close_and_new_reader(self):
        rid = uuid.uuid4().hex
        self.conn.execute('SELECT 1')
        record(self.conn, self.run_record(rid), [_event()])
        self.conn.rollback()
        self.conn.close()
        with connect(DB_URL) as observer:
            run = fetch_run(observer, rid)
        self.assertIsNotNone(run)
        self.assertEqual(len(run['events']), 1)

    def test_aborted_read_transaction_still_persists_failure(self):
        rid = uuid.uuid4().hex
        import psycopg
        with self.assertRaises(psycopg.errors.DivisionByZero):
            self.conn.execute('SELECT 1 / 0')
        record(self.conn, RunRecord(request_id=rid, principal_name='alice', principal_tags=('public',),
                                   question='q', status='error', latency_ms=1), [_event(decision='error')])
        self.conn.rollback()
        with connect(DB_URL) as observer:
            self.assertEqual(fetch_run(observer, rid)['status'], 'error')

    def test_event_insert_failure_never_leaves_partial_run(self):
        rid = uuid.uuid4().hex
        class BadEvent:
            def to_dict(self):
                raise ValueError('event serialization failure')
        with self.assertRaises(ValueError):
            record(self.conn, self.run_record(rid), [BadEvent()])
        with connect(DB_URL) as observer:
            self.assertIsNone(fetch_run(observer, rid))

    def test_nul_question_is_rejected_or_audited_on_success_and_failure(self):
        # Real HTTP validation, service.answer, psycopg and audit tables; only model work is stubbed.
        for failure in (False, True):
            with self.subTest(orchestration_failure=failure):
                rid = uuid.uuid4()
                kwargs = ({'side_effect': OrchestrationError('upstream failed', events=(_event(),))}
                          if failure else {'return_value': _result()})
                with _Client(), patch('app.main.connect', side_effect=lambda _: connect(DB_URL)), \
                        patch('app.service.uuid.uuid4', return_value=rid), \
                        patch('app.service.run_fixed_sequence', **kwargs) as orchestration:
                    client = TestClient(app, raise_server_exceptions=False)
                    try:
                        response = client.post('/v1/ask', json={'question': 'q\x00hide'},
                                               headers={'Authorization': 'Bearer tok-hr'})
                    finally:
                        client.close()
                with connect(DB_URL) as observer:
                    persisted = fetch_run(observer, rid.hex)
                if response.status_code == 422:
                    orchestration.assert_not_called()
                else:
                    self.assertIsNotNone(persisted, f'HTTP {response.status_code}: accepted question lost its audit')
                    self.assertEqual(persisted['status'], 'error' if failure else 'ok')


if __name__ == '__main__':
    unittest.main()
