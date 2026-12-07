"""Credential ownership, legacy rows and service persistence regressions."""
import os
import unittest
import uuid
from unittest.mock import patch

from app.audit_store import fetch_run
from app.db import connect, ensure_schema
from app.identity import parse_principals_env
from app.orchestrator import OrchestrationError
from tests.test_api import _Client, _result
from tests.test_service_db import _event


class TraceOwnershipTest(unittest.TestCase):
    def test_legacy_or_empty_owner_is_denied_even_with_same_tags(self):
        for owner in (None, ''):
            with self.subTest(owner=owner), _Client() as client, patch(
                'app.main.fetch_run', return_value={'principal_tags': ['public', 'hr'], 'credential_id': owner}
            ):
                response = client.get('/v1/traces/abcdefgh', headers={'Authorization': 'Bearer tok-hr'})
                self.assertEqual(response.status_code, 403)

    def test_matching_display_name_and_tags_do_not_grant_access(self):
        table = parse_principals_env('same-alice=public;same-bob=public', debug_tokens='same-alice;same-bob')
        run = {'principal_name': table['same-alice'].name, 'principal_tags': ['public'],
               'credential_id': table['same-alice'].credential_id}
        with _Client() as client, patch.dict('app.main._STATE', {'principals': table}), \
                patch('app.main.fetch_run', return_value=run):
            response = client.get('/v1/traces/abcdefgh', headers={'Authorization': 'Bearer same-bob'})
        self.assertEqual(response.status_code, 403)

    def test_owner_access_uses_credential_not_current_tags_and_hides_fingerprint(self):
        table = parse_principals_env('alice=finance', debug_tokens='alice')
        run = {'principal_tags': ['public'], 'credential_id': table['alice'].credential_id}
        with _Client() as client, patch.dict('app.main._STATE', {'principals': table}), \
                patch('app.main.fetch_run', return_value=run):
            response = client.get('/v1/traces/abcdefgh', headers={'Authorization': 'Bearer alice'})
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('credential_id', response.json())


@unittest.skipUnless(os.getenv('EKA_TEST_DATABASE_URL'), 'requires disposable PostgreSQL')
class ServiceOwnershipPersistenceTest(unittest.TestCase):
    def test_ask_persists_owner_on_success_and_failure_then_trace_checks_it(self):
        db_url = os.environ['EKA_TEST_DATABASE_URL']
        with connect(db_url) as conn:
            ensure_schema(conn, 1024, with_index=False)
        table = parse_principals_env('alice=public;bob=public', debug_tokens='alice;bob')
        for failure in (False, True):
            with self.subTest(failure=failure):
                rid = uuid.uuid4()
                result = _result(rid.hex)
                outcome = ({'side_effect': OrchestrationError('failed', events=(_event(),))}
                           if failure else {'return_value': result})
                with _Client() as client, patch.dict('app.main._STATE', {'principals': table}), \
                        patch('app.main.connect', side_effect=lambda _: connect(db_url)), \
                        patch('app.service.uuid.uuid4', return_value=rid), \
                        patch('app.service.run_fixed_sequence', **outcome):
                    response = client.post('/v1/ask', json={'question': 'private'},
                                           headers={'Authorization': 'Bearer alice'})
                    self.assertEqual(response.status_code, 502 if failure else 200)
                    with connect(db_url) as observer:
                        run = fetch_run(observer, rid.hex)
                    self.assertEqual(run['credential_id'], table['alice'].credential_id)
                    self.assertEqual(run['status'], 'error' if failure else 'ok')
                    for token, status in [('alice', 200), ('bob', 403)]:
                        trace = client.get('/v1/traces/' + rid.hex,
                                           headers={'Authorization': 'Bearer ' + token})
                        self.assertEqual(trace.status_code, status)
