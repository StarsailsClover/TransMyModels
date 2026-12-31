import unittest

from transmymodels.server import (
    FAILOVER_STATUS,
    KEY_BAD_STATUS,
    _model_down,
    _model_eligible,
    _model_up,
    _should_retry_with_other_key,
)


class FailoverStatusTests(unittest.TestCase):
    def test_server_errors_trigger_model_failover(self):
        for code in (408, 409, 429, 500, 502, 503, 504):
            self.assertIn(code, FAILOVER_STATUS, f"status {code} should fail over")

    def test_terminal_statuses_do_not_fail_over(self):
        # 2xx and 400 are terminal; 401/402/403 are key-bad (fail over via the
        # KEY_BAD path, not the FAILOVER_STATUS upstream-unhealthy path).
        for code in (200, 400):
            self.assertNotIn(code, FAILOVER_STATUS, f"status {code} should stay terminal")
        for code in KEY_BAD_STATUS:
            self.assertNotIn(code, FAILOVER_STATUS)

    def test_breaker_cycle(self):
        name = "test-model-breach"
        self.assertTrue(_model_eligible(name))
        _model_down(name)
        self.assertFalse(_model_eligible(name))
        _model_up(name)
        self.assertTrue(_model_eligible(name))


class RetryClassificationTests(unittest.TestCase):
    def test_auth_failures_retry(self):
        self.assertTrue(_should_retry_with_other_key(401, b""))
        self.assertTrue(_should_retry_with_other_key(403, b""))

    def test_function_calling_capability_400_retries(self):
        body = (
            b'{"error":{"message":"the requested model does not support '
            b'function calling"}}'
        )
        self.assertTrue(_should_retry_with_other_key(400, body))

    def test_unrelated_400_is_returned(self):
        self.assertFalse(
            _should_retry_with_other_key(400, b'{"error":{"message":"bad json"}}')
        )

    def test_success_is_not_retried(self):
        self.assertFalse(_should_retry_with_other_key(200, b"ok"))


if __name__ == "__main__":
    unittest.main()
