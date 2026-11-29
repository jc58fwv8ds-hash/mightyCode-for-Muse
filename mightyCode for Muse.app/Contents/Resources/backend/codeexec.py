"""Code-execution style shaping of Claude Code's requests for the local model.

After Anthropic's "Code execution with MCP" (the model reads tool definitions on demand, data is filtered in the
execution environment, loops run in code, secrets stay out of the context, working code is kept as skills). Claude Code
sends every request with ~74k characters of tool definitions and ~28k of system prompt; a local model reads all of it
before each answer. Here, applied to the Anthropic request before it is translated:

1. On-demand tools: the core tools (Bash, Read, Edit, Write, Glob, Grep) go with short descriptions; every other tool
   is one line of a catalog in the system prompt, and its definition is sent from the request in which it is first
   named (by the user's latest message or by an earlier call) on - not up front.
2. Large tool results stay in the environment: a result over SPILL_CHARS is saved to a file and the model sees its
   head, tail and the path, to search with Grep/Read/Bash instead of reading it whole. The replacement depends only
   on the result, so the conversation prefix stays the same from request to request.
3. Loops in code: the system note asks for one script run with Bash for repetitive or multi-file work, printing only
   a summary, instead of a tool call per step.
4. Secrets stay out of the context: keys, tokens and private keys in tool results become placeholders; the proxy puts
   the real values back into the tool inputs the model writes, so commands still work (restore_secrets).
5. Skills: scripts that worked can be saved under SKILLS_DIR with a one-line comment header; the system note lists
   their names only, and the model reads one when it needs it.

CODEEXEC=0 turns all of it off.
"""
import hashlib
import json
import os
import re
import threading

ENABLED = os.environ.get("CODEEXEC", "1") != "0"
DATA = os.environ.get("LOCALCODE_DATA", os.path.expanduser("~/Library/Application Support/LocalCode"))
SPILL_DIR = os.environ.get("CODEEXEC_SPILL_DIR", os.path.join(DATA, "results"))
SKILLS_DIR = os.environ.get("CODEEXEC_SKILLS_DIR", os.path.join(DATA, "skills"))
SPILL_CHARS = int(os.environ.get("CODEEXEC_SPILL_CHARS", "6000"))
HEAD_CHARS, TAIL_CHARS = 2500, 1500
CORE = ("Bash", "Read", "Edit", "Write", "Glob", "Grep")
CORE_DESC_CHARS = 400
PARAM_DESC_CHARS = 120

# --------------------------------------------------------------------------- 1. tools on demand

def _first_sentences(text, limit):
    text = (text or "").strip()
    para = text.split("\n\n", 1)[0].replace("\n", " ").strip()
    if len(para) <= limit:
        return para
    cut = para[:limit]
    dot = max(cut.rfind(". "), cut.rfind("。"))
    return (cut[:dot + 1] if dot > limit // 3 else cut.rstrip() + "...")


def _short_schema(schema):
    if not isinstance(schema, dict):
        return schema
    out = {}
    for k, v in schema.items():
        if k == "description" and isinstance(v, str):
            out[k] = _first_sentences(v, PARAM_DESC_CHARS)
        elif isinstance(v, dict):
            out[k] = _short_schema(v)
        elif isinstance(v, list):
            out[k] = [_short_schema(x) for x in v]
        else:
            out[k] = v
    return out


def _short_tool(tool, limit):
    t = dict(tool)
    t["description"] = _first_sentences(tool.get("description", ""), limit)
    if "input_schema" in t:
        t["input_schema"] = _short_schema(t["input_schema"])
    return t


def _used_tool_names(messages):
    names = set()
    for m in messages or []:
        content = m.get("content")
        if isinstance(content, list):
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    names.add(b.get("name", ""))
    return names


def _latest_user_text(messages):
    for m in reversed(messages or []):
        if m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return c
        texts = [b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text"]
        if texts:
            return "\n".join(texts)
    return ""


def select_tools(req):
    """Returns (tools to send, catalog lines of the tools held back)."""
    tools = req.get("tools") or []
    used = _used_tool_names(req.get("messages"))
    # the person's own words: Claude Code's <system-reminder> blocks list every tool and agent by name
    named = re.sub(r"<system-reminder>[\s\S]*?</system-reminder>", "", _latest_user_text(req.get("messages")))
    forced = ((req.get("tool_choice") or {}).get("name")) or ""
    send, catalog = [], []
    for t in tools:
        name = t.get("name", "")
        if name in CORE:
            send.append(_short_tool(t, CORE_DESC_CHARS))
        elif name in used or name == forced or re.search(r"\b%s\b" % re.escape(name), named):
            send.append(_short_tool(t, CORE_DESC_CHARS * 2))
        else:
            catalog.append("- %s: %s" % (name, _first_sentences(t.get("description", ""), 110)))
    return send, catalog

# --------------------------------------------------------------------------- 2. large results stay outside

def spill(text, key):
    if len(text) <= SPILL_CHARS:
        return text
    name = hashlib.sha256((key + "\0" + text).encode("utf-8", "replace")).hexdigest()[:20] + ".txt"
    path = os.path.join(SPILL_DIR, name)
    try:
        os.makedirs(SPILL_DIR, exist_ok=True)
        if not os.path.exists(path):
            with open(path + ".part", "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(path + ".part", path)
    except OSError:
        path = None
    lines = text.count("\n") + 1
    head, tail = text[:HEAD_CHARS], text[-TAIL_CHARS:]
    where = ("The full output (%d characters, %d lines) is saved at %s - search it with Grep or Bash "
             "(grep/sed/awk) instead of reading it whole." % (len(text), lines, path)) if path else \
            "(%d characters, %d lines; the middle was dropped)" % (len(text), lines)
    return "%s\n\n[... %d characters not shown. %s ...]\n\n%s" % (head, len(text) - HEAD_CHARS - TAIL_CHARS, where, tail)

# --------------------------------------------------------------------------- 4. secrets as placeholders

SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_\-]{20,}"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"\bhf_[A-Za-z0-9]{30,}"),
    re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"),
]
# key = value: only the value is replaced
KEYED_SECRET = re.compile(r"(?i)((?:password|passwd|secret|token|api_key|apikey)[\"']?\s?[:=]\s?[\"']?)([^\s\"',;]{8,})")
_secrets = {}            # placeholder -> value (this process only; never written to disk)
_secrets_lock = threading.Lock()


def _placeholder(value):
    ph = "<<SECRET_%s>>" % hashlib.sha256(value.encode()).hexdigest()[:10]
    with _secrets_lock:
        _secrets[ph] = value
    return ph


def redact(text):
    for p in SECRET_PATTERNS:
        text = p.sub(lambda m: _placeholder(m.group(0)), text)
    return KEYED_SECRET.sub(lambda m: m.group(1) + (m.group(2) if m.group(2).startswith("<<SECRET_")
                                                    else _placeholder(m.group(2))), text)


def restore_secrets(obj):
    """Puts the real values back into a tool input the model wrote (str, dict or list)."""
    if isinstance(obj, str):
        if "<<SECRET_" not in obj:
            return obj
        with _secrets_lock:
            for ph, value in _secrets.items():
                obj = obj.replace(ph, value)
        return obj
    if isinstance(obj, dict):
        return {k: restore_secrets(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [restore_secrets(v) for v in obj]
    return obj


def restore_secrets_json(raw):
    """The same for a tool input still as JSON text."""
    if not raw or "<<SECRET_" not in raw:
        return raw
    try:
        return json.dumps(restore_secrets(json.loads(raw)), ensure_ascii=False)
    except (json.JSONDecodeError, TypeError):
        return restore_secrets(raw)

# --------------------------------------------------------------------------- 5. skills by name

def skill_lines(limit=30):
    try:
        names = sorted(n for n in os.listdir(SKILLS_DIR) if not n.startswith("."))[:limit]
    except OSError:
        return []
    out = []
    for n in names:
        first = ""
        try:
            with open(os.path.join(SKILLS_DIR, n), encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("#!"):
                        continue
                    first = line.lstrip("#/ ").strip()
                    break
        except OSError:
            pass
        out.append("- %s: %s" % (n, first[:100]))
    return out

# --------------------------------------------------------------------------- the request

def _note(catalog, skills):
    parts = ["# Working with this local model (harness note)",
             "- Repetitive or multi-file work (loops, retries, filtering, counting): write one script, run it once with "
             "Bash, and print only the summary you need - not one tool call per step. Never print whole large files or "
             "logs; filter them in the script.",
             "- Long tool outputs are cut to their head and tail; the full text is saved to a file whose path is given. "
             "Search that file instead of asking for the output again.",
             "- Values shown as <<SECRET_...>> are real secrets kept out of this conversation. Use the placeholder "
             "as-is in commands; it is replaced with the real value when the command runs. Never try to print them."]
    if catalog:
        parts.append("- More tools exist; their definitions are sent once you name one in a call:\n" + "\n".join(catalog))
    parts.append("- Skills: scripts that worked are kept in %s (first line: what it does). Before writing a new "
                 "script, check whether one there fits and read it; after a new script works and may be needed "
                 "again, save it there with a one-line comment header." % SKILLS_DIR)
    if skills:
        parts.append("  Saved skills:\n" + "\n".join("  " + s for s in skills))
    return "\n".join(parts)


def shape(req):
    """Rewrites an Anthropic Messages request in place (tools, tool results, system note). Returns stats."""
    if not ENABLED:
        return {}
    before = len(json.dumps(req.get("tools") or [], ensure_ascii=False))
    stats = {"tools_chars_before": before}
    if req.get("tools"):
        send, catalog = select_tools(req)
        req["tools"] = send
        stats.update(tools_sent=len(send), tools_held=len(catalog))
    else:
        catalog = []
    spilled = redacted = 0
    for m in req.get("messages") or []:
        content = m.get("content")
        if m.get("role") != "user" or not isinstance(content, list):
            continue
        for b in content:
            if not isinstance(b, dict) or b.get("type") != "tool_result":
                continue
            c = b.get("content")
            if isinstance(c, str):
                blocks = [{"type": "text", "text": c}]
            elif isinstance(c, list):
                blocks = c
            else:
                continue
            for tb in blocks:
                if isinstance(tb, dict) and tb.get("type") == "text":
                    t0 = tb.get("text", "")
                    t1 = redact(t0)
                    redacted += t1 != t0
                    t2 = spill(t1, b.get("tool_use_id", ""))
                    spilled += t2 != t1
                    tb["text"] = t2
            b["content"] = blocks
    if req.get("tools") is not None or catalog:
        note = _note(catalog, skill_lines())
        system = req.get("system")
        if isinstance(system, list):
            req["system"] = system + [{"type": "text", "text": note}]
        elif isinstance(system, str) and system:
            req["system"] = system + "\n\n" + note
        else:
            req["system"] = note
    stats.update(tools_chars_after=len(json.dumps(req.get("tools") or [], ensure_ascii=False)),
                 spilled=spilled, redacted=redacted)
    return stats
