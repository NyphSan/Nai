"""Generic safe-error regression tests, without production identities."""
import unittest
from companion_errors import SafeFailure,safe_cli_failure_payload
class SafeErrorTests(unittest.TestCase):
 def test_known_category_preserved(self):
  self.assertEqual(safe_cli_failure_payload(SafeFailure('timeout')),{'status':'refused','category':'timeout'})
 def test_unrecognized_details_are_not_published(self):
  error=RuntimeError('synthetic private detail')
  error.phase='untrusted phase'
  error.agent_run_id='not-a-run-id'
  payload=safe_cli_failure_payload(error)
  self.assertEqual(payload,{'status':'refused','category':'internal_error'})
  self.assertNotIn('synthetic private detail',str(payload))
 def test_safe_run_pointer_preserved(self):
  error=SafeFailure('cli_turn_failed');error.phase='turn/start'
  error.agent_run_id='00000000-0000-4000-8000-000000000001'
  payload=safe_cli_failure_payload(error)
  self.assertEqual(payload['phase'],'turn/start')
  self.assertEqual(payload['agent_run_id'],error.agent_run_id)
