"""
Tests for the messages module
"""
import unittest
from unittest.mock import patch, MagicMock

from mac_messages_mcp.messages import run_applescript, get_messages_db_path, query_messages_db, _RateLimiter


class TestRateLimiter(unittest.TestCase):
    """Tests for the _RateLimiter class"""

    def test_allows_sends_within_per_minute_limit(self):
        """Sends under the per-minute cap succeed."""
        limiter = _RateLimiter(per_minute=3, per_day=100)
        for _ in range(3):
            self.assertIsNone(limiter.check_and_record())

    def test_blocks_send_over_per_minute_limit(self):
        """The 4th send within a minute is refused when cap is 3."""
        limiter = _RateLimiter(per_minute=3, per_day=100)
        for i in range(3):
            self.assertIsNone(limiter.check_and_record(), msg=f"setup send {i} unexpectedly refused")
        result = limiter.check_and_record()
        self.assertIsNotNone(result)
        self.assertIn("per minute", result)
        self.assertIn("Nothing was sent", result)

    def test_blocks_send_over_per_day_limit(self):
        """Sends beyond the daily cap are refused."""
        limiter = _RateLimiter(per_minute=0, per_day=5)
        for i in range(5):
            self.assertIsNone(limiter.check_and_record(), msg=f"setup send {i} unexpectedly refused")
        result = limiter.check_and_record()
        self.assertIsNotNone(result)
        self.assertIn("per day", result)
        self.assertIn("Nothing was sent", result)

    def test_per_minute_zero_disables_minute_window(self):
        """Setting per_minute=0 disables the per-minute limit."""
        limiter = _RateLimiter(per_minute=0, per_day=1000)
        # Drive 50 rapid sends; none should be refused by the minute window
        for i in range(50):
            self.assertIsNone(limiter.check_and_record(), msg=f"send {i} unexpectedly refused")

    def test_per_day_zero_disables_day_window(self):
        """Setting per_day=0 disables the per-day limit."""
        limiter = _RateLimiter(per_minute=0, per_day=0)
        for i in range(200):
            self.assertIsNone(limiter.check_and_record(), msg=f"send {i} unexpectedly refused")

    def test_refused_send_does_not_consume_quota(self):
        """A refused call must not count against the quota."""
        import time
        limiter = _RateLimiter(per_minute=2, per_day=100)
        self.assertIsNone(limiter.check_and_record())
        self.assertIsNone(limiter.check_and_record())
        # This call is refused
        refused = limiter.check_and_record()
        self.assertIsNotNone(refused)
        # The refusal must not have added a timestamp.
        with limiter._lock:
            count_before_clear = len(limiter._timestamps)
        self.assertEqual(count_before_clear, 2, "refused call must not append a timestamp")
        # Simulate a minute passing so the window clears
        with limiter._lock:
            limiter._timestamps.clear()
        # Now 2 fresh sends should succeed again
        self.assertIsNone(limiter.check_and_record())
        self.assertIsNone(limiter.check_and_record())

    def test_per_minute_window_expires(self):
        """Sends older than 60 seconds no longer count against the per-minute cap."""
        import time
        limiter = _RateLimiter(per_minute=2, per_day=100)
        # Manually insert old monotonic timestamps (65 seconds ago)
        old_ts = time.monotonic() - 65
        with limiter._lock:
            limiter._timestamps.append(old_ts)
            limiter._timestamps.append(old_ts)
        # Both old sends should have expired: two fresh sends must succeed
        self.assertIsNone(limiter.check_and_record())
        self.assertIsNone(limiter.check_and_record())

    @patch.dict('os.environ', {
        'MAC_MESSAGES_RATE_LIMIT_PER_MINUTE': '5',
        'MAC_MESSAGES_RATE_LIMIT_PER_DAY': '50',
    })
    def test_build_rate_limiter_reads_env_vars(self):
        """_build_rate_limiter uses env vars for defaults."""
        from mac_messages_mcp.messages import _build_rate_limiter
        limiter = _build_rate_limiter()
        self.assertEqual(limiter._per_minute, 5)
        self.assertEqual(limiter._per_day, 50)

    @patch('mac_messages_mcp.messages._send_rate_limiter')
    @patch('subprocess.Popen')
    def test_send_message_to_recipient_refuses_when_over_limit(self, mock_popen, mock_limiter):
        """_send_message_to_recipient returns the limiter error without calling AppleScript."""
        mock_limiter.check_and_record.return_value = (
            "Error: rate limit exceeded: 10 sends per minute. Nothing was sent."
        )
        from mac_messages_mcp.messages import _send_message_to_recipient
        result = _send_message_to_recipient("+15551234567", "hi")
        self.assertIn("rate limit exceeded", result)
        mock_popen.assert_not_called()


class TestMessages(unittest.TestCase):
    """Tests for the messages module"""

    @patch('subprocess.Popen')
    def test_run_applescript_success(self, mock_popen):
        """Test running AppleScript successfully"""
        # Setup mock
        process_mock = MagicMock()
        process_mock.returncode = 0
        process_mock.communicate.return_value = (b'Success', b'')
        mock_popen.return_value = process_mock
        
        # Run function
        result = run_applescript('tell application "Messages" to get name')
        
        # Check results
        self.assertEqual(result, 'Success')
        mock_popen.assert_called_with(
            ['osascript', '-e', 'tell application "Messages" to get name'],
            stdout=-1, 
            stderr=-1
        )
    
    @patch('subprocess.Popen')
    def test_run_applescript_error(self, mock_popen):
        """Test running AppleScript with error"""
        # Setup mock
        process_mock = MagicMock()
        process_mock.returncode = 1
        process_mock.communicate.return_value = (b'', b'Error message')
        mock_popen.return_value = process_mock
        
        # Run function
        result = run_applescript('invalid script')
        
        # Check results
        self.assertEqual(result, 'Error: Error message')
    
    @patch('os.path.expanduser')
    def test_get_messages_db_path(self, mock_expanduser):
        """Test getting the Messages database path"""
        # Setup mock
        mock_expanduser.return_value = '/Users/testuser'
        
        # Run function
        result = get_messages_db_path()
        
        # Check results
        self.assertEqual(result, '/Users/testuser/Library/Messages/chat.db')
        mock_expanduser.assert_called_with('~')

if __name__ == '__main__':
    unittest.main() 