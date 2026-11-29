"""python3 -m unittest discover -s tests   (from the repository root)"""
import json, os, sys, tempfile, unittest
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "mightyCode for Muse.app", "Contents", "Resources", "backend"))
os.environ["CODEEXEC_SPILL_DIR"] = tempfile.mkdtemp()
os.environ["CODEEXEC_SKILLS_DIR"] = tempfile.mkdtemp()
import codeexec, proxy  # noqa: E402

LONG = "Run a command. " + "Details. " * 400


def tool(name, desc=LONG):
    return {"name": name, "description": desc,
            "input_schema": {"type": "object", "properties": {"x": {"type": "string", "description": LONG}}}}


def request(messages, tools=("Bash", "Read", "Agent", "WebFetch", "CronCreate")):
    return {"model": "m", "system": [{"type": "text", "text": "SYS"}], "tools": [tool(n) for n in tools],
            "messages": messages}


class Tools(unittest.TestCase):
    def test_core_short_others_in_catalog(self):
        req = request([{"role": "user", "content": "hello"}])
        st = codeexec.shape(req)
        self.assertEqual([t["name"] for t in req["tools"]], ["Bash", "Read"])
        self.assertLess(len(req["tools"][0]["description"]), 420)
        self.assertLess(len(req["tools"][0]["input_schema"]["properties"]["x"]["description"]), 130)
        note = req["system"][-1]["text"]
        self.assertIn("- Agent:", note); self.assertIn("- WebFetch:", note)
        self.assertLess(st["tools_chars_after"], st["tools_chars_before"] / 5)
        self.assertEqual(req["system"][0]["text"], "SYS")      # Claude Code's prompt stays first and unchanged

    def test_named_or_used_tools_are_sent(self):
        req = request([{"role": "user", "content": "use WebFetch on it"}])
        codeexec.shape(req)
        self.assertIn("WebFetch", [t["name"] for t in req["tools"]])
        req = request([{"role": "user", "content": "go"},
                       {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "Agent", "input": {}}]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "done"}]}])
        codeexec.shape(req)
        self.assertIn("Agent", [t["name"] for t in req["tools"]])
        self.assertNotIn("CronCreate", [t["name"] for t in req["tools"]])


class Results(unittest.TestCase):
    def _req(self, text):
        return request([{"role": "user", "content": "go"},
                        {"role": "assistant", "content": [{"type": "tool_use", "id": "t9", "name": "Bash", "input": {}}]},
                        {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t9", "content": text}]}])

    def test_large_result_spilled_to_file_deterministically(self):
        big = "\n".join("line %d" % i for i in range(5000))
        a, b = self._req(big), self._req(big)
        codeexec.shape(a); codeexec.shape(b)
        shown = a["messages"][2]["content"][0]["content"][0]["text"]
        self.assertLess(len(shown), 4600)
        self.assertEqual(shown, b["messages"][2]["content"][0]["content"][0]["text"])   # the same prefix every request
        path = shown.split("saved at ")[1].split(" - ")[0]
        self.assertEqual(open(path).read(), big)

    def test_small_result_untouched(self):
        r = self._req("ok"); codeexec.shape(r)
        self.assertEqual(r["messages"][2]["content"][0]["content"][0]["text"], "ok")


class Secrets(unittest.TestCase):
    def test_redacted_and_restored(self):
        key = "sk-ant-" + "A" * 40
        r = request([{"role": "user", "content": "go"},
                     {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "KEY=%s\npassword: hunter2hunter2" % key}]}])
        codeexec.shape(r)
        shown = r["messages"][1]["content"][0]["content"][0]["text"]
        self.assertNotIn(key, shown); self.assertNotIn("hunter2hunter2", shown); self.assertIn("<<SECRET_", shown)
        ph = shown.split("KEY=")[1].split("\n")[0]
        self.assertEqual(codeexec.restore_secrets({"command": "curl -H 'x: %s'" % ph})["command"], "curl -H 'x: %s'" % key)

    def test_stream_restores_whole_input(self):
        key = "ghp_" + "b" * 36
        ph = codeexec.redact(key)
        tr = proxy.StreamTranslator("m")
        args = json.dumps({"command": "echo " + ph})
        for i in range(0, len(args), 7):
            tc = {"index": 0, "function": {"arguments": args[i:i + 7]}}
            if i == 0:
                tc.update(id="c1", function={"name": "Bash", "arguments": args[:7]})
            tr.feed({"choices": [{"delta": {"tool_calls": [tc]}}]})
        sse = "".join(tr.close())
        deltas = [json.loads(l[6:]) for l in sse.split("\n") if l.startswith("data: ") and "input_json_delta" in l]
        self.assertEqual(json.loads("".join(d["delta"]["partial_json"] for d in deltas))["command"], "echo " + key)


class Skills(unittest.TestCase):
    def test_names_listed_not_contents(self):
        with open(os.path.join(codeexec.SKILLS_DIR, "count_todos.sh"), "w") as f:
            f.write("#!/bin/sh\n# counts TODO lines per file\nSECRETBODY\n")
        r = request([{"role": "user", "content": "go"}]); codeexec.shape(r)
        note = r["system"][-1]["text"]
        self.assertIn("count_todos.sh: counts TODO lines per file", note); self.assertNotIn("SECRETBODY", note)


if __name__ == "__main__":
    unittest.main()
