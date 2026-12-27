import unittest

from transmymodels.server import _should_retry_with_other_key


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
