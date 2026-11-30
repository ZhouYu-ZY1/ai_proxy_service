import io
import logging
import unittest

from app import StreamProgressHandler


class TerminalStream(io.StringIO):
    def isatty(self):
        return True


class StreamProgressHandlerTests(unittest.TestCase):
    def setUp(self):
        self.stream = TerminalStream()
        self.handler = StreamProgressHandler()
        self.handler.setStream(self.stream)
        self.handler.setFormatter(logging.Formatter("%(message)s"))
        self.logger = logging.getLogger(f"test.stream_progress.{id(self)}")
        self.logger.handlers = [self.handler]
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)

    def tearDown(self):
        self.logger.handlers.clear()
        self.handler.close()

    def test_same_request_progress_overwrites_the_current_terminal_line(self):
        self.logger.info(
            "请求 request-1 · 流式输出 Token：3",
            extra={"stream_progress": True, "stream_progress_request_id": "request-1"},
        )
        self.logger.info(
            "请求 request-1 · 流式输出 Token：8",
            extra={"stream_progress": True, "stream_progress_request_id": "request-1"},
        )
        self.logger.info("流式传输完成")

        self.assertEqual(
            "\r\033[2K请求 request-1 · 流式输出 Token：3\r\033[2K请求 request-1 · 流式输出 Token：8\n流式传输完成\n",
            self.stream.getvalue(),
        )

    def test_new_request_closes_previous_progress_line_before_refreshing(self):
        self.logger.info(
            "请求 request-1 · 流式输出 Token：3",
            extra={"stream_progress": True, "stream_progress_request_id": "request-1"},
        )
        self.logger.info(
            "请求 request-2 · 流式输出 Token：5",
            extra={"stream_progress": True, "stream_progress_request_id": "request-2"},
        )

        self.assertEqual(
            "\r\033[2K请求 request-1 · 流式输出 Token：3\n\r\033[2K请求 request-2 · 流式输出 Token：5",
            self.stream.getvalue(),
        )


if __name__ == "__main__":
    unittest.main()
