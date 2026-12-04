"""python3 -m unittest discover -s tests   (from the repository root)"""
import os, sys, tempfile, time, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mightyCode for Muse.app", "Contents", "Resources", "backend"))
os.environ.setdefault("CODEEXEC_SPILL_DIR", tempfile.mkdtemp())
os.environ.setdefault("CODEEXEC_SKILLS_DIR", tempfile.mkdtemp())
import proxy  # noqa: E402


def msg(role, text):
    return {"role": role, "content": text}


def conversation(n_middle, size=220):
    msgs = [msg("system", "SYS"), msg("user", "TASK: do the thing")]
    for i in range(n_middle):
        msgs.append(msg("user", "middle-%02d " % i + "x" * size))
    return msgs


def texts(messages):
    return "\n".join(m.get("content") or "" for m in messages)


class FakeUpstream:
    """Counts calls; returns a fixed recap, or raises when fail=True."""

    def __init__(self, recap="RECAP-TEXT", fail=False):
        self.calls = 0
        self.recap = recap
        self.fail = fail

    def __call__(self, payload, timeout=1200):
        self.calls += 1
        if self.fail:
            raise RuntimeError("upstream down")
        return {"choices": [{"message": {"content": self.recap}}]}


class EoCC(unittest.TestCase):
    def setUp(self):
        proxy._recap_state.clear()
        proxy._recap_backoff.clear()
        self._saved = (proxy.THRESHOLD, proxy.RECENT_BUDGET,
                       proxy._upstream_chat)
        proxy.THRESHOLD = 1000
        proxy.RECENT_BUDGET = 300

    def tearDown(self):
        (proxy.THRESHOLD, proxy.RECENT_BUDGET,
         proxy._upstream_chat) = self._saved
        proxy._recap_state.clear()
        proxy._recap_backoff.clear()

    def test_small_conversation_unchanged(self):
        up = FakeUpstream()
        proxy._upstream_chat = up
        msgs = [msg("system", "SYS"), msg("user", "TASK: do the thing"),
                msg("user", "a short follow-up")]
        out, compacted = proxy.maybe_compact(msgs, True)
        self.assertFalse(compacted)
        self.assertEqual(out, msgs)
        self.assertEqual(up.calls, 0)

    def test_recap_generated_then_cached_and_reused(self):
        up = FakeUpstream()
        proxy._upstream_chat = up
        msgs = conversation(20)
        out, compacted = proxy.maybe_compact(list(msgs), True)
        self.assertTrue(compacted)
        self.assertEqual(up.calls, 1)
        self.assertIn("RECAP-TEXT", texts(out))
        self.assertNotIn("middle-00", texts(out))
        self.assertIn("middle-19", texts(out))
        self.assertLess(proxy.estimate_tokens(out), proxy.THRESHOLD)
        # client resends the full history plus new turns: the cached recap
        # must be reused, with no second recap generation
        grown = msgs + [msg("user", "middle-20 " + "x" * 220),
                        msg("user", "middle-21 " + "x" * 220),
                        msg("user", "middle-22 " + "x" * 220)]
        out2, compacted2 = proxy.maybe_compact(grown, True)
        self.assertTrue(compacted2)
        self.assertEqual(up.calls, 1)
        self.assertIn("RECAP-TEXT", texts(out2))
        self.assertNotIn("middle-00", texts(out2))
        self.assertIn("middle-22", texts(out2))
        self.assertLess(proxy.estimate_tokens(out2), proxy.THRESHOLD)

    def test_recap_failure_hard_truncates(self):
        up = FakeUpstream(fail=True)
        proxy._upstream_chat = up
        msgs = conversation(20)
        out, compacted = proxy.maybe_compact(list(msgs), True)
        self.assertTrue(compacted)
        self.assertEqual(up.calls, 1)
        self.assertLess(len(out), len(msgs))
        self.assertIn("[Context was truncated", texts(out))
        self.assertNotIn("middle-00", texts(out))
        self.assertIn("middle-19", texts(out))

    def test_failure_backoff_suppresses_retry(self):
        up = FakeUpstream(fail=True)
        proxy._upstream_chat = up
        msgs = conversation(20)
        key = proxy._task_key(msgs[1])
        proxy.maybe_compact(list(msgs), True)
        self.assertEqual(up.calls, 1)
        self.assertGreater(proxy._recap_backoff.get(key, 0), time.time())
        # a later, larger request within the backoff window must not retry
        grown = msgs + [msg("user", "middle-20 " + "x" * 220)]
        out, compacted = proxy.maybe_compact(grown, True)
        self.assertTrue(compacted)
        self.assertEqual(up.calls, 1)
        self.assertNotIn("middle-00", texts(out))
        # once the backoff has expired, generation is retried
        proxy._recap_backoff[key] = 0
        up.fail = False
        out, compacted = proxy.maybe_compact(grown, True)
        self.assertTrue(compacted)
        self.assertEqual(up.calls, 2)
        self.assertIn("RECAP-TEXT", texts(out))

    def test_rewind_discards_cached_recap(self):
        up = FakeUpstream()
        proxy._upstream_chat = up
        proxy.maybe_compact(conversation(20), True)
        self.assertEqual(up.calls, 1)
        self.assertEqual(len(proxy._recap_state), 1)
        # client restarted under the same task text with a short history
        short = conversation(2)
        out, compacted = proxy.maybe_compact(list(short), True)
        self.assertFalse(compacted)
        self.assertEqual(out, short)
        self.assertEqual(proxy._recap_state, {})
        self.assertEqual(up.calls, 1)


if __name__ == "__main__":
    unittest.main()
