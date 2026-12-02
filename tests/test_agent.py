"""LangGraph agent, tools as native function calls, and the Groq tool-call parsing."""
import json
import os

import pytest

from adaptive_context.chunking import chunk_repo, load_repo_dir
from adaptive_context.llm import LLMReply, ToolCall, _parse_tool_calls
from adaptive_context.retrieval import BM25Retriever
from adaptive_context.tools import DIAGNOSE_SCHEMA, TOOL_SCHEMAS, Tools

PAYMENT = os.path.join(os.path.dirname(__file__), "..", "examples", "payment_bug")

FIXED_CHECKOUT = '''def checkout(price, discount):
    """Return the amount the customer pays."""
    return apply_discount(price, discount)'''
WRONG_CHECKOUT = FIXED_CHECKOUT.replace("apply_discount(price, discount)", "apply_discount(price, 0)")
DIAG = {"file": "payment.py", "function": "checkout", "cause": "the discounted value is discarded",
        "fix": FIXED_CHECKOUT, "confidence": "high"}


class ToolScript:
    """Scripted LLM speaking native tool calls (or text), recording what it was offered each round."""

    def __init__(self, steps):
        self.steps, self.seen = list(steps), []

    def chat(self, messages, tools=None, tool_choice=None):
        self.seen.append({"tools": [t["function"]["name"] for t in tools or []], "choice": tool_choice,
                          "prompt": messages[-1]["content"]})
        step = self.steps.pop(0) if self.steps else ToolCall("diagnose", {})
        if isinstance(step, str):
            return LLMReply(step, 10, 5, 0.0)
        return LLMReply("", 10, 5, 0.0, step if isinstance(step, list) else [step])


def _retriever(files=None):
    return BM25Retriever(chunk_repo(files if files is not None else load_repo_dir(PAYMENT)))


def _agent(script, **kw):
    pytest.importorskip("langgraph")
    from adaptive_context import agent_graph as lg
    retr = _retriever()
    return lg.LangGraphAgent(retr, script, tools=Tools(retr, PAYMENT, test_path="test_payment.py"), **kw)


# ---------------------------------------------------------------- llm
def test_groq_tool_calls_are_parsed_safely():
    msg = {"tool_calls": [{"id": "c1", "function": {"name": "read_function", "arguments": '{"name": "checkout"}'}},
                          {"id": "c2", "function": {"name": "diagnose", "arguments": "{not json"}}]}
    calls = _parse_tool_calls(msg)
    assert calls[0] == ToolCall("read_function", {"name": "checkout"}, "c1")
    assert calls[1].name == "diagnose" and "__invalid_json__" in calls[1].arguments
    assert _parse_tool_calls({"content": "hi"}) == []


# ---------------------------------------------------------------- tools
def test_schemas_cover_the_tools_and_diagnose():
    names = [s["function"]["name"] for s in TOOL_SCHEMAS]
    assert names == ["search_code", "grep_symbol", "read_function", "get_callers", "get_callees", "get_related",
                     "run_failing_test"]
    assert "other_changes" in DIAGNOSE_SCHEMA["function"]["parameters"]["properties"]
    assert DIAGNOSE_SCHEMA["function"]["parameters"]["required"] == ["file", "function", "cause", "fix", "confidence"]
    assert "run_failing_test" not in [s["function"]["name"] for s in Tools(_retriever()).schemas()]


def test_tool_execute_validates_and_pins():
    files = {"pkg/core.py": "def run(c):\n    return helper(c)\n\n\ndef helper(c):\n    return c\n"}
    t = Tools(_retriever(files))
    assert not t.execute("delete_repo", {}).ok
    assert not t.execute("read_function", {"name": ""}).ok
    assert not t.execute("run_failing_test", {}).ok                   # no test configured
    res = t.execute("read_function", {"name": "helper"})
    assert res.ok and res.pin and [c.name for c, _ in res.chunks] == ["helper"]
    assert [c.name for c, _ in t.execute("get_callees", {"name": "run"}).chunks] == ["helper"]
    assert [c.name for c, _ in t.execute("get_callers", {"name": "helper"}).chunks] == ["run"]


def test_ambiguous_name_adds_nothing_and_asks_for_module_path():
    files = {f"pkg/r{i}.py": f"def match(c):\n    return c == {i}\n" for i in range(9)}
    res = Tools(_retriever(files)).execute("read_function", {"name": "match"})
    assert res.ok and res.chunks == [] and "ambiguous" in res.summary and "module path" in res.summary


def test_module_paths_and_pytest_ids_resolve_one_function():
    files = {f"pkg/r{i}.py": f"def match(c):\n    return c == {i}\n" for i in range(9)}
    files["pkg/sub/__init__.py"] = "class Rule:\n    def match(self, c):\n        return False\n"
    files["tests/test_r.py"] = "class TestR:\n    def test_match(self):\n        assert True\n"
    t = Tools(_retriever(files))
    for name, want in (("pkg.r3.match", "pkg/r3.py::match"), ("pkg/r5.py::match", "pkg/r5.py::match"),
                       ("pkg.sub.Rule.match", "pkg/sub/__init__.py::Rule.match"),
                       ("tests/test_r.py::TestR::test_match", "tests/test_r.py::TestR.test_match")):
        res = t.execute("read_function", {"name": name})
        assert [c.id for c, _ in res.chunks] == [want], name


# ---------------------------------------------------------------- agent graph
def test_agent_calls_tools_then_diagnoses():
    script = ToolScript([ToolCall("run_failing_test", {}), ToolCall("read_function", {"name": "apply_discount"}),
                         ToolCall("diagnose", DIAG)])
    res = _agent(script).run("checkout(100, 0.20) returns 100 instead of 80")
    assert res.stop_reason == "diagnosed" and res.diagnosis.function == "checkout"
    assert res.stats.tool_calls == 2 and res.stats.llm_calls == 3 and res.stats.wall_s > 0
    assert "run_failing_test" in script.seen[0]["tools"] and "diagnose" in script.seen[0]["tools"]
    assert "assert 100 == 80" in script.seen[1]["prompt"]               # the traceback reached the next prompt
    assert any(cid == "discount.py::apply_discount" for cid, _ in res.context_items)
    assert [t.get("calls", [{}])[0].get("name") for t in res.trace][:2] == ["run_failing_test", "read_function"]


def test_agent_forces_diagnosis_on_last_round():
    script = ToolScript([ToolCall("search_code", {"query": "discount"}), ToolCall("diagnose", DIAG)])
    res = _agent(script, max_rounds=2).run("checkout returns the wrong amount")
    assert script.seen[1]["tools"] == ["diagnose"]
    assert script.seen[1]["choice"] == {"type": "function", "function": {"name": "diagnose"}}
    assert res.diagnosis.valid and res.stats.rounds == 2


def test_agent_recovers_from_invalid_replies_then_gives_up():
    script = ToolScript(["not json", ToolCall("diagnose", {"file": "payment.py"}), ToolCall("diagnose", DIAG)])
    res = _agent(script).run("checkout returns the wrong amount")
    assert res.stop_reason == "diagnosed" and res.stats.failures == 2
    res2 = _agent(ToolScript(["?", '{"action":"diagnose"}', "?", "?"])).run("checkout returns the wrong amount")
    assert res2.stop_reason == "invalid_exhausted" and not res2.diagnosis.valid     # empty diagnosis never counts


def test_agent_accepts_legacy_json_text():
    script = ToolScript(['{"action":"request","symbols":["apply_discount"],"queries":[]}',
                         json.dumps({"action": "diagnose", **DIAG})])
    res = _agent(script).run("checkout returns the wrong amount")
    assert res.diagnosis.valid and res.stats.tool_calls == 1


def test_agent_verifier_feeds_back_a_failing_fix_once():
    seen = []

    def verifier(d):                                                  # stands in for fixcheck.check_fix
        seen.append(d.fix)
        ok = d.fix == FIXED_CHECKOUT
        return {"applied": True, "mode": "function", "passed": ok, "reason": "tests_pass" if ok else "tests_fail",
                "output": "" if ok else "E   assert 100 == 80.0"}

    script = ToolScript([ToolCall("diagnose", {**DIAG, "fix": WRONG_CHECKOUT}), ToolCall("diagnose", DIAG)])
    res = _agent(script, verifier=verifier).run("checkout returns the wrong amount")
    assert len(seen) == 2 and res.stop_reason == "verified" and res.verification["passed"]
    assert "the failing test still fails" in script.seen[1]["prompt"]      # target-first repair note

    always_fails = ToolScript([ToolCall("diagnose", {**DIAG, "fix": WRONG_CHECKOUT})] * 3)
    res2 = _agent(always_fails, verifier=verifier).run("checkout returns the wrong amount")
    assert res2.stop_reason == "verify_failed"


def test_rejected_tool_call_is_recovered_not_fatal():
    """Live thefuck-5: with only diagnose offered, the model called read_function and Groq answered HTTP 400."""
    class Rejecting(ToolScript):
        def chat(self, messages, tools=None, tool_choice=None):
            if not self.seen:
                self.seen.append({"tools": [t["function"]["name"] for t in tools], "choice": tool_choice,
                                  "prompt": messages[-1]["content"]})
                return LLMReply("", 0, 0, 0.0, [], rejected="attempted to call tool 'read_function' which was not "
                                                            "in request.tools")
            return super().chat(messages, tools, tool_choice)

    script = Rejecting([ToolCall("diagnose", DIAG)])
    res = _agent(script).run("checkout returns the wrong amount")
    assert res.stop_reason == "diagnosed" and res.stats.failures == 1
    assert "rejected" in res.trace[0] and "API rejected" in script.seen[1]["prompt"]


def test_malformed_tool_call_is_repaired_from_the_refused_generation():
    """Live thefuck-17: the model sent the same broken arguments 3 times at temperature 0 -> invalid_exhausted."""
    broken = '{"name": "search_code", "arguments": {"query":"discount",""}"}'

    class Broken(ToolScript):
        def chat(self, messages, tools=None, tool_choice=None):
            if not self.seen:
                self.seen.append({"tools": [t["function"]["name"] for t in tools], "choice": tool_choice,
                                  "prompt": messages[-1]["content"]})
                return LLMReply(broken, 0, 0, 0.0, [], rejected="Failed to parse tool call arguments as JSON")
            return super().chat(messages, tools, tool_choice)

    script = Broken([ToolCall("diagnose", DIAG)])
    res = _agent(script).run("checkout returns the wrong amount")
    assert res.stop_reason == "diagnosed" and res.stats.tool_calls == 1 and res.stats.failures == 1
    assert "repaired" in res.trace[0] and res.trace[0]["calls"] == [{"name": "search_code", "args": {"query": "discount"}}]
    pytest.importorskip("langgraph")
    from adaptive_context.agent_graph import _salvage
    assert _salvage('{"name": "read_function", "arguments": {"name": "a.b"}}', [DIAGNOSE_SCHEMA]) == []   # not offered
    assert _salvage('{"name": "diagnose", "arguments": {"file": "x.py"}}', [DIAGNOSE_SCHEMA]) == []       # incomplete


def test_groq_tool_use_failed_becomes_a_rejected_reply(monkeypatch):
    import io
    import urllib.error

    from adaptive_context.llm import GroqLLM
    body = (b'{"error":{"message":"Tool call validation failed: attempted to call tool \'read_function\' which was '
            b'not in request.tools","type":"invalid_request_error","code":"tool_use_failed",'
            b'"failed_generation":"{\\"name\\": \\"read_function\\"}"}}')

    def refuse(*a, **k):
        raise urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(body))

    monkeypatch.setattr("urllib.request.urlopen", refuse)
    reply = GroqLLM(api_key="x").chat([{"role": "user", "content": "hi"}], tools=[DIAGNOSE_SCHEMA])
    assert reply.tool_calls == [] and "not in request.tools" in reply.rejected and "read_function" in reply.text


def test_a_lookup_miss_gets_one_more_round_before_forcing():
    script = ToolScript([ToolCall("read_function", {"name": "no_such_function"}),
                         ToolCall("read_function", {"name": "apply_discount"}), ToolCall("diagnose", DIAG)])
    res = _agent(script).run("checkout returns the wrong amount")
    assert "read_function" in script.seen[1]["tools"] and "found nothing" in script.seen[1]["prompt"]
    assert res.stop_reason == "diagnosed" and res.stats.tool_calls == 2

    repeats = ToolScript([ToolCall("search_code", {"query": "checkout returns the wrong amount"}),
                          ToolCall("diagnose", DIAG)])
    _agent(repeats, initial_k=10).run("checkout returns the wrong amount")
    assert repeats.seen[1]["tools"] == ["diagnose"]                  # nothing new and nothing missed: done searching


def test_read_function_on_a_file_path_returns_its_functions():
    files = {"pkg/rules/git_push.py": "def match(c):\n    return 1\n\n\ndef get_new_command(c):\n    return 2\n",
             "pkg/rules/other.py": "def match(c):\n    return 3\n"}
    t = Tools(_retriever(files))
    for name in ("pkg/rules/git_push.py", "pkg.rules.git_push"):
        res = t.execute("read_function", {"name": name})
        assert res.pin and sorted(c.id for c, _ in res.chunks) == ["pkg/rules/git_push.py::get_new_command",
                                                                  "pkg/rules/git_push.py::match"]
    big = Tools(_retriever({"pkg/big.py": "".join(f"def f{i}():\n    return {i}\n\n\n" for i in range(9))}))
    res = big.execute("read_function", {"name": "pkg/big.py"})
    assert not res.pin and len(res.chunks) == 9 and "is a file with 9 functions" in res.summary   # outlines
    assert "outlines were added" in res.summary


SHELLS = {"pkg/shells/generic.py": "class Generic:\n    def from_shell(self, c):\n        return c\n",
          "pkg/shells/fish.py": "class Fish(Generic):\n    def from_shell(self, c):\n        return c + 'f'\n",
          "pkg/shells/bash.py": "class Bash(Generic):\n    def app_alias(self, n):\n        return n\n\n"
                                "    def get_aliases(self):\n        return {}\n",
          "pkg/types.py": "class Settings(dict):\n    def update(self, **kw):\n        return Settings(kw)\n\n"
                          "    def __getattr__(self, k):\n        return self.get(k)\n",
          "tests/test_bash.py": "class TestBash:\n    def test_from_shell(self, x):\n        assert x\n"}


def test_an_explicit_file_is_respected_and_inheritance_is_hinted():
    """Live thefuck-17: 'bash.py::Bash.from_shell' (inherited) used to return Fish/Generic.from_shell as if found."""
    res = Tools(_retriever(SHELLS)).execute("read_function", {"name": "pkg/shells/bash.py::Bash.from_shell"})
    assert res.chunks == [] and "no function 'Bash.from_shell' in pkg/shells/bash.py" in res.summary
    assert "pkg/shells/generic.py::Generic.from_shell" in res.summary and "inherited" in res.summary


def test_a_class_name_returns_its_methods():
    """Live thefuck-29: read_function('thefuck/types.py::Settings') found nothing; the bug was in Settings.update."""
    t = Tools(_retriever(SHELLS))
    for name in ("pkg/types.py::Settings", "pkg.types.Settings", "Settings"):
        assert sorted(c.id for c, _ in t.execute("read_function", {"name": name}).chunks) == \
            ["pkg/types.py::Settings.__getattr__", "pkg/types.py::Settings.update"], name
    assert [c.id for c, _ in t.execute("read_function", {"name": "tests/test_bash.py::TestBash::test_from_shell[x]"})
            .chunks] == ["tests/test_bash.py::TestBash.test_from_shell"]


def test_agent_pins_the_failing_test_named_in_the_report():
    res = _agent(ToolScript([ToolCall("diagnose", DIAG)])).run(
        "The test `test_payment.py::test_checkout_with_discount` fails.")
    assert ("test_payment.py::test_checkout_with_discount", 0) in res.context_items


def test_simulator_drives_the_graph_offline():
    pytest.importorskip("langgraph")
    from adaptive_context import agent_graph as lg
    from adaptive_context.bench.generate import generate_case
    from adaptive_context.sim import SimulatedLLM
    solved = 0
    for seed in range(20):
        case = generate_case(seed)
        res = lg.LangGraphAgent(_retriever(case.files), lg.SimToolLLM(SimulatedLLM())).run(case.bug_report)
        solved += res.diagnosis.function == case.truth.function
    assert solved >= 18


# ---------------------------------------------------------------- stakeholder cases (examples/, from his repo)
AUTH = os.path.join(os.path.dirname(__file__), "..", "examples", "auth_bug")
FIXED_CAN_ACCESS = '''def can_access(user, action):
    """Return whether an active user may perform an action."""
    role = str(user.get("role", "guest")).strip().lower()
    return bool(user.get("active", False)) and action in permissions_for(role)'''


def _auth_agent(script, **kw):
    pytest.importorskip("langgraph")
    from adaptive_context import agent_graph as lg
    retr = BM25Retriever(chunk_repo(load_repo_dir(AUTH)))
    return lg.LangGraphAgent(retr, script, tools=Tools(retr, AUTH, test_path="test_auth.py"), **kw)


def _ids(summary):
    return set(summary.split(": ", 1)[1].split(" (")[0].split(", ")) if "new matches:" in summary else set()


def test_overlapping_searches_add_only_new_code_and_repeats_are_skipped():
    """Stakeholder request: several searches that hit the same code must not fill the context with duplicates,
    and the agent should still find new, useful code (here the permissions table the bug depends on)."""
    q1 = {"query": "deactivated admin export access"}
    q2 = {"query": "admin role export permission when account is not active"}        # overlaps q1's hits
    diag = {"file": "auth.py", "function": "can_access", "cause": "admins skip the active check",
            "fix": FIXED_CAN_ACCESS, "confidence": "high"}
    script = ToolScript([ToolCall("search_code", q1), ToolCall("search_code", q2), ToolCall("search_code", q1),
                         ToolCall("diagnose", diag)])
    res = _auth_agent(script, initial_k=1).run(open(os.path.join(AUTH, "bug_report.txt")).read())
    first, second, third = (t["results"][0]["summary"] for t in res.trace[:3])
    assert _ids(first) and _ids(second) and not _ids(first) & _ids(second)      # the second search brings new code
    assert "permissions.py::permissions_for" in _ids(first) | _ids(second)
    assert third.startswith("already called in round 1")                         # an identical search is not rerun
    ids = [cid for cid, _ in res.context_items]
    assert len(ids) == len(set(ids)) and "permissions.py::permissions_for" in ids  # no duplicate chunks in context
    assert res.diagnosis.function == "can_access"


def test_agent_verify_solves_the_stakeholder_auth_bug():
    from adaptive_context.multifix import TestOracle
    oracle = TestOracle(AUTH, python=None, test_cmd="pytest -q test_auth.py")
    wrong = FIXED_CAN_ACCESS.replace('bool(user.get("active", False)) and ', "")
    script = ToolScript([ToolCall("read_function", {"name": "can_access"}),
                         ToolCall("diagnose", {"file": "auth.py", "function": "can_access", "cause": "admin bypass",
                                               "fix": wrong, "confidence": "high"}),
                         ToolCall("diagnose", {"file": "auth.py", "function": "can_access",
                                               "cause": "admins skip the active check", "fix": FIXED_CAN_ACCESS,
                                               "confidence": "high"})])
    res = _auth_agent(script, verifier=oracle.check, max_verify=2).run(
        open(os.path.join(AUTH, "bug_report.txt")).read())
    assert res.stop_reason == "verified" and res.verification["passed"]
    assert "test_deactivated_admin_cannot_export" in script.seen[2]["prompt"]       # the failure was fed back


# ---------------------------------------------------------------- small planner, large solver
class Solver(ToolScript):
    """A second scripted model: the 'large' one that writes diagnoses."""


def test_the_solver_writes_the_diagnosis_the_planner_only_gathers_evidence():
    planner = ToolScript([ToolCall("read_function", {"name": "apply_discount"}),
                          ToolCall("diagnose", {**DIAG, "fix": WRONG_CHECKOUT, "cause": "planner guess"})])
    solver = Solver([ToolCall("diagnose", DIAG)])
    res = _agent(planner, solver_llm=solver).run("checkout returns the wrong amount")
    assert res.diagnosis.cause == DIAG["cause"] and res.diagnosis.fix == FIXED_CHECKOUT      # the solver's, not the planner's
    assert solver.seen[0]["tools"] == ["diagnose"] and solver.seen[0]["choice"]["function"]["name"] == "diagnose"
    assert res.trace[-1].get("solver") and res.stats.llm_calls == 3                         # 2 planner + 1 solver


def test_diagnose_only_rounds_go_straight_to_the_solver_and_a_bad_solver_reply_is_not_fatal():
    planner = ToolScript([ToolCall("search_code", {"query": "checkout"})] * 3)
    solver = Solver([ToolCall("diagnose", DIAG)])
    res = _agent(planner, solver_llm=solver, max_rounds=2).run("checkout returns the wrong amount")
    assert len(planner.seen) == 1 and len(solver.seen) == 1 and res.diagnosis.valid       # round 2 is the solver's
    weak = Solver([ToolCall("diagnose", {"file": "payment.py"})])                          # incomplete diagnosis
    res2 = _agent(ToolScript([ToolCall("diagnose", DIAG)]), solver_llm=weak).run("checkout returns the wrong amount")
    assert res2.diagnosis.fix == FIXED_CHECKOUT and res2.stats.failures == 1             # planner's diagnosis kept


def test_too_many_invalid_replies_get_one_last_diagnose_only_round():
    script = ToolScript(["?", "?", "?", ToolCall("diagnose", DIAG)])
    res = _agent(script).run("checkout returns the wrong amount")
    assert res.diagnosis.valid and script.seen[3]["tools"] == ["diagnose"]
    assert res.stop_reason in ("diagnosed", "forced_diagnosis")


def test_groq_parse_failure_returns_the_generation_instead_of_an_error(monkeypatch):
    import io
    import urllib.error

    from adaptive_context.llm import GroqLLM
    calls = []

    def refuse(body):
        def _open(*a, **k):
            calls.append(1)
            raise urllib.error.HTTPError("u", 400, "Bad Request", {}, io.BytesIO(body))
        return _open

    gen = (b'{"error":{"message":"Parsing failed. The model generated output that could not be parsed.",'
           b'"type":"invalid_request_error","code":"output_parse_failed",'
           b'"failed_generation":"{\\"action\\": \\"diagnose\\", \\"file\\": \\"payment.py\\"}"}}')
    monkeypatch.setattr("urllib.request.urlopen", refuse(gen))
    reply = GroqLLM(api_key="x").complete("system", "user")
    assert '"action": "diagnose"' in reply.text and "Parsing failed" in reply.rejected and len(calls) == 1

    calls.clear()
    empty = b'{"error":{"message":"Parsing failed.","code":"output_parse_failed"}}'
    monkeypatch.setattr("urllib.request.urlopen", refuse(empty))
    reply = GroqLLM(api_key="x").complete("system", "user")
    assert reply.text == "" and reply.rejected and len(calls) == 2                      # retried once, then a bad reply
