import logging
import unittest


class LogLevelTests(unittest.TestCase):
    def test_http_client_logs_hide_request_urls(self) -> None:
        import app.main  # noqa: F401  (로그 수준은 모듈을 불러올 때 정해짐)

        for name in ("httpx", "httpcore"):
            self.assertGreaterEqual(logging.getLogger(name).level, logging.WARNING)


if __name__ == "__main__":
    unittest.main()
