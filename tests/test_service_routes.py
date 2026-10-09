"""The private MergeSeat service: two funded routes to Claude, metered per client.

Every test here is free. The Anthropic client and the Bedrock client are fakes that record each
request, OpenRouter is a transport that fails the test when reached, the meter and the service
configuration are temporary files, and no key is read. Nothing is sent anywhere.

What is held here: a run goes to the route that is funded that day (credits first, the cheaper
of two credit routes, a self-paid route only on the founder's yes); every call is a meter row
that names its client; a call that would cross its client's cap or the global cap is refused
before it is sent; no call is sent or booked twice, across a retry, a rerun or a fallback
between routes; no call carries more than 100,000 input tokens; and Claude Code, which runs on
the founder's subscription, is never served by the service.
"""

import json
import threading
from pathlib import Path

import httpx
import pytest

from rlm import cli, models, notes, routes, service, settings
from rlm.gateway import CapExceeded, ClaudeCode, Gateway, NoReply, ProviderError
from rlm.providers import AnthropicProvider, BedrockProvider
from test_phase8_command import FAKE_REPORT, copy_room, run_json
from test_providers import MESSAGES, FakeAnthropic, FakeBedrock, NoNetwork, StatusError, message

ROOT = Path(__file__).resolve().parents[1]

B_HAIKU = "bedrock/claude-haiku-5-5"
B_SONNET = "bedrock/claude-sonnet-5-5"
A_HAIKU = "anthropic/claude-haiku-5-5"
A_SONNET = "anthropic/claude-sonnet-5-5"

TODAY = {"bedrock": "credits", "anthropic": "self"}
ROOMY = {"global": 100.0, "default_client": 50.0, "clients": {}}


def config_file(tmp_path, funding=None, allow_self_paid=None, caps=None, batch_notes=False) -> Path:
    """A service configuration in tmp_path; allow_self_paid is left out of the file when None."""
    data = {
        "funding": funding or TODAY,
        "region": "eu-central-1",
        "batch_notes": batch_notes,
        "caps": caps or ROOMY,
        "meter": str(tmp_path / "meter.jsonl"),
    }
    if allow_self_paid is not None:
        data["allow_self_paid"] = allow_self_paid
    path = tmp_path / "service.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def inner_gateway(anthropic=None, bedrock=None, claude_code=None) -> Gateway:
    return Gateway(
        api_key="",
        transport=NoNetwork(),
        rate_limit_waits=(),
        claude_code=claude_code,
        anthropic=AnthropicProvider(client=anthropic or FakeAnthropic(), window=0.05, poll=0.0),
        bedrock=BedrockProvider(client=bedrock or FakeBedrock(), region="eu-central-1"),
    )


def service_gateway(
    tmp_path,
    funding=None,
    allow_self_paid=None,
    caps=None,
    client="acme",
    run="run-1",
    anthropic=None,
    bedrock=None,
    claude_code=None,
    order=None,
) -> service.ServiceGateway:
    config = routes.load_config(config_file(tmp_path, funding, allow_self_paid, caps))
    order = order or routes.allowed(config, {"anthropic": 1.0, "bedrock": 1.0})
    return service.ServiceGateway(
        inner_gateway(anthropic, bedrock, claude_code),
        client=client,
        run=run,
        config=config,
        routes=order,
        replies=tmp_path / run / "calls.jsonl",
    )


def booked(gateway) -> list[dict]:
    return [row for row in gateway.book.rows() if row["kind"] == "book"]


# ---------------------------------------------------------------- the route a run takes


def test_today_bedrock_on_credits_is_taken_over_a_cheaper_self_paid_anthropic(tmp_path):
    config = routes.load_config(config_file(tmp_path, TODAY))
    assert routes.allowed(config, {"anthropic": 1.0, "bedrock": 1.1}) == ["bedrock"]
    assert routes.choose(config, {"anthropic": 1.0, "bedrock": 1.1}) == "bedrock"


def test_of_two_credit_routes_the_cheaper_for_this_run_is_taken_and_the_other_is_the_fallback(tmp_path):
    config = routes.load_config(config_file(tmp_path, {"bedrock": "credits", "anthropic": "credits"}))
    assert routes.allowed(config, {"anthropic": 2.0, "bedrock": 1.5}) == ["bedrock", "anthropic"]
    assert routes.allowed(config, {"anthropic": 1.4, "bedrock": 1.5}) == ["anthropic", "bedrock"]


def test_with_no_credit_route_and_no_founders_yes_the_run_is_refused(tmp_path):
    config = routes.load_config(config_file(tmp_path, {"bedrock": "self", "anthropic": "self"}))
    with pytest.raises(routes.RouteRefused, match="self-paid"):
        routes.choose(config, {"anthropic": 1.0, "bedrock": 1.0})


def test_a_self_paid_route_runs_only_with_the_founders_yes_and_after_every_credit_route(tmp_path):
    config = routes.load_config(config_file(tmp_path, {"bedrock": "self", "anthropic": "self"}, allow_self_paid=True))
    assert routes.choose(config, {"anthropic": 1.0, "bedrock": 1.2}) == "anthropic"
    config = routes.load_config(config_file(tmp_path, TODAY, allow_self_paid=True))
    assert routes.allowed(config, {"anthropic": 0.5, "bedrock": 9.0}) == ["bedrock", "anthropic"]


def test_a_route_that_is_off_is_never_taken(tmp_path):
    config = routes.load_config(config_file(tmp_path, {"bedrock": "off", "anthropic": "credits"}))
    assert routes.allowed(config, {"anthropic": 9.0, "bedrock": 1.0}) == ["anthropic"]
    config = routes.load_config(config_file(tmp_path, {"bedrock": "off", "anthropic": "off"}, allow_self_paid=True))
    with pytest.raises(routes.RouteRefused):
        routes.choose(config, {"anthropic": 1.0, "bedrock": 1.0})


def test_funding_is_read_from_the_file_the_environment_names_and_the_founders_yes_defaults_off(tmp_path, monkeypatch):
    path = config_file(tmp_path, {"bedrock": "credits", "anthropic": "self"})
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(path))
    config = routes.load_config()
    assert config.funding == {"bedrock": "credits", "anthropic": "self"}
    assert config.allow_self_paid is False
    assert config.meter == tmp_path / "meter.jsonl"
    assert config.region == "eu-central-1"


@pytest.mark.parametrize(
    "data",
    [
        {"funding": {"bedrock": "free"}},
        {"funding": {"azure": "credits"}},
        {"funding": {"bedrock": "credits"}, "allow_self_paid": "yes"},
        {"funding": {"bedrock": "credits"}, "caps": {"global": -1}},
    ],
)
def test_a_configuration_that_cannot_be_read_refuses_the_run(tmp_path, data):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(routes.RouteRefused):
        routes.load_config(path)
    with pytest.raises(routes.RouteRefused):
        routes.load_config(tmp_path / "missing.json")


def test_the_shipped_configuration_is_today_bedrock_on_credits_and_no_self_paid_route():
    config = routes.load_config(ROOT / "deploy" / "service.json")
    assert config.funding == {"bedrock": "credits", "anthropic": "self"}
    assert config.allow_self_paid is False


def test_a_route_model_is_the_same_claude_on_the_other_provider():
    assert models.route_model(B_HAIKU, "anthropic") == A_HAIKU
    assert models.route_model(A_SONNET, "bedrock") == B_SONNET
    assert models.route_model(A_SONNET, "anthropic") == A_SONNET


# ---------------------------------------------------------------- every call is metered per client


def test_every_call_is_one_meter_row_naming_its_client_route_tokens_and_price(tmp_path):
    bedrock = FakeBedrock(lambda params, index: message("{}", fresh=1000, out=500, read=4000, write=2000))
    gateway = service_gateway(tmp_path, bedrock=bedrock)
    completion = gateway.complete(B_HAIKU, MESSAGES, max_tokens=100)

    assert completion.text == "{}"
    rows = booked(gateway)
    assert len(rows) == 1
    row = rows[0]
    assert (row["client"], row["run"], row["route"], row["model"]) == ("acme", "run-1", "bedrock", B_HAIKU)
    assert (row["tokens_in"], row["tokens_out"], row["cache_read"], row["cache_write"]) == (7000, 500, 4000, 2000)
    assert row["dollars"] == pytest.approx(models.cost(B_HAIKU, 1000, 500, cache_read=4000, cache_write=2000))
    assert row["outcome"] == "reply" and row["call"]
    assert all(row["client"] == "acme" for row in gateway.book.rows())


def test_the_meter_says_what_each_client_spent(tmp_path):
    bedrock = FakeBedrock(lambda params, index: message("{}", fresh=1_000_000, out=0))
    service_gateway(tmp_path, client="acme", bedrock=bedrock).complete(B_HAIKU, MESSAGES, max_tokens=10)
    beta = service_gateway(tmp_path, client="beta", bedrock=bedrock)
    beta.complete(B_HAIKU, [*MESSAGES, {"role": "assistant", "content": "x"}, {"role": "user", "content": "y"}], max_tokens=10)
    one = models.cost(B_HAIKU, 1_000_000, 0)
    assert beta.book.spent("acme") == pytest.approx(one)
    assert beta.book.spent("beta") == pytest.approx(one)
    assert beta.book.spent() == pytest.approx(2 * one)


# ---------------------------------------------------------------- caps hold before a call is sent


def test_a_call_that_would_cross_its_clients_cap_is_refused_before_it_is_sent(tmp_path):
    bedrock = FakeBedrock()
    gateway = service_gateway(tmp_path, caps={"global": 100.0, "default_client": 0.001, "clients": {}}, bedrock=bedrock)
    with pytest.raises(CapExceeded, match="acme"):
        gateway.complete(B_SONNET, MESSAGES, max_tokens=1000)
    assert not bedrock.calls
    assert not booked(gateway)


def test_a_clients_own_cap_stands_over_the_default(tmp_path):
    caps = {"global": 100.0, "default_client": 50.0, "clients": {"acme": 0.0}}
    bedrock = FakeBedrock()
    with pytest.raises(CapExceeded):
        service_gateway(tmp_path, caps=caps, client="acme", bedrock=bedrock).complete(B_HAIKU, MESSAGES, max_tokens=10)
    service_gateway(tmp_path, caps=caps, client="beta", bedrock=bedrock).complete(B_HAIKU, MESSAGES, max_tokens=10)
    assert len(bedrock.calls) == 1


def test_the_global_cap_counts_every_clients_spend(tmp_path):
    caps = {"global": 0.05, "default_client": 50.0, "clients": {}}
    dear = FakeBedrock(lambda params, index: message("{}", fresh=10_000, out=4_000))
    service_gateway(tmp_path, caps=caps, client="beta", bedrock=dear).complete(B_SONNET, MESSAGES, max_tokens=100)
    bedrock = FakeBedrock()
    with pytest.raises(CapExceeded, match="global"):
        service_gateway(tmp_path, caps=caps, client="acme", bedrock=bedrock).complete(B_HAIKU, MESSAGES, max_tokens=10)
    assert not bedrock.calls


def test_the_worst_case_of_a_call_is_two_draws_of_its_input_at_the_cache_write_rate_and_its_whole_reply_cap():
    rates = models.family_of(B_SONNET).rates
    expected = 2 * (1000 * rates.cache_write + 500 * rates.output) / 1e6 * models.BEDROCK_PREMIUM
    assert service.worst_case(B_SONNET, 1000, 500) == pytest.approx(expected)


def test_calls_in_flight_count_against_the_cap(tmp_path):
    worst = service.worst_case(B_HAIKU, service.count_input_tokens(MESSAGES), 1000)
    caps = {"global": 100.0, "default_client": worst * 2.5, "clients": {}}
    release = threading.Event()
    started = threading.Semaphore(0)

    def slow(params, index):
        started.release()
        release.wait(10)
        return message("{}", fresh=1, out=1)

    bedrock = FakeBedrock(slow)
    gateway = service_gateway(tmp_path, caps=caps, bedrock=bedrock)
    outcomes = []

    def one(index):
        messages = [MESSAGES[0], {"role": "user", "content": f"DOC {index:02d}"}]
        try:
            gateway.complete(B_HAIKU, messages, max_tokens=1000)
            outcomes.append("sent")
        except CapExceeded:
            outcomes.append("refused")

    threads = [threading.Thread(target=one, args=(index,)) for index in range(4)]
    for thread in threads:
        thread.start()
    assert started.acquire(timeout=10) and started.acquire(timeout=10)
    while sum(1 for outcome in outcomes if outcome == "refused") < 2:
        threading.Event().wait(0.01)
    release.set()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(outcomes) == ["refused", "refused", "sent", "sent"]
    assert len(bedrock.calls) == 2


# ---------------------------------------------------------------- nothing pays twice


def test_the_same_call_twice_is_sent_once_and_booked_once(tmp_path):
    bedrock = FakeBedrock(lambda params, index: message('{"n": 1}', fresh=100, out=10))
    gateway = service_gateway(tmp_path, bedrock=bedrock)
    first = gateway.complete(B_HAIKU, MESSAGES, max_tokens=100)
    again = gateway.complete(B_HAIKU, MESSAGES, max_tokens=100)
    assert again.text == first.text == '{"n": 1}'
    assert (again.tokens_in, again.tokens_out, again.cost) == (0, 0, 0.0)
    assert len(bedrock.calls) == 1
    assert len(booked(gateway)) == 1


def test_a_run_started_again_in_a_new_process_pays_nothing_for_a_call_it_already_has(tmp_path):
    bedrock = FakeBedrock()
    service_gateway(tmp_path, bedrock=bedrock).complete(B_HAIKU, MESSAGES, max_tokens=100)
    again = service_gateway(tmp_path, bedrock=bedrock)
    assert again.complete(B_HAIKU, MESSAGES, max_tokens=100).text == "{}"
    assert len(bedrock.calls) == 1 and len(booked(again)) == 1


def test_another_run_or_another_client_is_another_call(tmp_path):
    bedrock = FakeBedrock()
    service_gateway(tmp_path, bedrock=bedrock, run="run-1").complete(B_HAIKU, MESSAGES, max_tokens=100)
    service_gateway(tmp_path, bedrock=bedrock, run="run-2").complete(B_HAIKU, MESSAGES, max_tokens=100)
    service_gateway(tmp_path, bedrock=bedrock, run="run-1", client="beta").complete(B_HAIKU, MESSAGES, max_tokens=100)
    assert len(bedrock.calls) == 3


def test_a_route_that_refuses_falls_back_once_and_the_call_is_booked_once(tmp_path):
    def denied(params, index):
        raise StatusError(403, "not allowed")

    bedrock, anthropic = FakeBedrock(denied), FakeAnthropic(lambda params, index: message('{"ok": 1}'))
    gateway = service_gateway(
        tmp_path, funding={"bedrock": "credits", "anthropic": "credits"}, bedrock=bedrock, anthropic=anthropic,
        order=["bedrock", "anthropic"],
    )
    completion = gateway.complete(B_HAIKU, MESSAGES, max_tokens=100)
    assert completion.text == '{"ok": 1}' and completion.model == A_HAIKU
    assert len(bedrock.calls) == 1 and len(anthropic.calls) == 1
    rows = booked(gateway)
    assert len(rows) == 1 and rows[0]["route"] == "anthropic" and rows[0]["model"] == A_HAIKU
    assert gateway.complete(B_HAIKU, MESSAGES, max_tokens=100).text == '{"ok": 1}'
    assert len(bedrock.calls) == 1 and len(anthropic.calls) == 1


def test_no_fallback_to_a_self_paid_route_without_the_founders_yes(tmp_path):
    def denied(params, index):
        raise StatusError(403, "not allowed")

    bedrock, anthropic = FakeBedrock(denied), FakeAnthropic()
    gateway = service_gateway(tmp_path, funding=TODAY, bedrock=bedrock, anthropic=anthropic)
    with pytest.raises(ProviderError):
        gateway.complete(B_HAIKU, MESSAGES, max_tokens=100)
    assert len(bedrock.calls) == 1 and not anthropic.calls
    assert not booked(gateway)


def test_a_call_paid_for_no_reply_is_booked_once_and_neither_resent_nor_sent_elsewhere(tmp_path):
    bedrock = FakeBedrock(lambda params, index: message(None, fresh=100, out=40))
    anthropic = FakeAnthropic()
    gateway = service_gateway(
        tmp_path, funding={"bedrock": "credits", "anthropic": "credits"}, bedrock=bedrock, anthropic=anthropic,
        order=["bedrock", "anthropic"],
    )
    with pytest.raises(NoReply):
        gateway.complete(B_HAIKU, MESSAGES, max_tokens=100)
    rows = booked(gateway)
    assert len(rows) == 1 and rows[0]["outcome"] == "no-reply" and rows[0]["dollars"] > 0
    with pytest.raises(NoReply):
        gateway.complete(B_HAIKU, MESSAGES, max_tokens=100)
    assert len(bedrock.calls) == 2 and not anthropic.calls
    assert len(booked(gateway)) == 1


# ---------------------------------------------------------------- no call carries more than 100,000 input tokens


def test_the_input_of_a_call_is_counted_at_three_characters_a_token():
    assert service.count_input_tokens([{"role": "user", "content": "x" * 300}]) == 100
    assert service.count_input_tokens([{"role": "system", "content": "x" * 2}, {"role": "user", "content": "y"}]) == 1
    assert service.MAX_CALL_INPUT_TOKENS == 100_000


def test_a_call_over_100k_input_tokens_is_refused_before_it_is_sent_and_one_at_the_limit_is_not(tmp_path):
    bedrock = FakeBedrock()
    gateway = service_gateway(tmp_path, bedrock=bedrock)
    over = [{"role": "user", "content": "x" * (3 * 100_000 + 1)}]
    with pytest.raises(service.InputTooLarge) as raised:
        gateway.complete(B_HAIKU, over, max_tokens=100)
    assert isinstance(raised.value, NoReply) and raised.value.cut_off and raised.value.tokens_in == 0
    assert not bedrock.calls and not gateway.book.rows()
    gateway.complete(B_HAIKU, [{"role": "user", "content": "x" * (3 * 100_000)}], max_tokens=100)
    assert len(bedrock.calls) == 1


def test_a_note_piece_too_large_for_one_call_is_split_in_two_not_dropped(tmp_path):
    empty_note = json.dumps({"what": "a part", "flags": [], "figures": [], "cross_references": [], "concealed": []})
    bedrock = FakeBedrock(lambda params, index: message(empty_note))
    gateway = service_gateway(tmp_path, bedrock=bedrock)
    piece = [
        {"doc": "big.md", "anchor": f"big.md#l{index}", "heading": "", "kind": "paragraph", "ordinal": index,
         "text": "word " * 40_000}
        for index in (1, 2)
    ]

    def call(messages):
        return gateway.complete(B_HAIKU, messages, max_tokens=1000)

    found, _ = notes.note_piece("big.md", B_HAIKU, "a", piece, call, ())
    assert len(found) == 2
    assert len(bedrock.calls) == 2
    sent = [sum(len(block["text"]) for block in params.get("system", [])) + len(params["messages"][0]["content"])
            for params in bedrock.calls]
    assert all(characters <= 3 * service.MAX_CALL_INPUT_TOKENS for characters in sent)


# ---------------------------------------------------------------- Claude Code is never served by the service


def test_the_service_gateway_refuses_claude_code_and_open_router_ids_before_any_call(tmp_path):
    ran = []
    code = ClaudeCode(runner=lambda *args: ran.append(args), pause=0.0)
    gateway = service_gateway(tmp_path, claude_code=code)
    for model in ("claude-code/claude-sonnet-5-5", "z-ai/glm-5.3"):
        with pytest.raises(routes.RouteRefused):
            gateway.complete(model, MESSAGES, max_tokens=100)
    assert not ran and not gateway.book.rows()


def test_in_the_service_a_claude_code_model_is_refused_even_where_claude_is_installed(monkeypatch):
    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.delenv("RLM_CLAUDE_CODE")
    monkeypatch.setattr("rlm.settings.shutil.which", lambda name: "/usr/bin/claude")
    chosen = settings.Settings(notes="claude-code/claude-haiku-5-5", group=B_SONNET, writer=B_SONNET)
    with pytest.raises(settings.SettingsError, match="Claude Code"):
        settings.validate(chosen)
    with pytest.raises(settings.SettingsError, match="Claude Code"):
        settings.validate(chosen, require_claude_code=True)
    assert settings.default_settings() == settings.SERVICE_DEFAULTS
    assert not any(settings.on_claude_code(settings.SERVICE_DEFAULTS.task(task)) for task in settings.TASKS)


def test_in_the_service_the_page_offers_no_claude_code_and_refuses_it(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from test_model_api import RecordingRunner

    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.delenv("RLM_CLAUDE_CODE")
    monkeypatch.setattr("rlm.settings.shutil.which", lambda name: "/usr/bin/claude")
    app = create_app(runner=RecordingRunner(), runs_root=tmp_path / "runs", web_dir=tmp_path / "noweb")
    app.state.listing = lambda: {}
    with TestClient(app) as client:
        found = client.get("/api/settings").json()
        assert found["claude_code"] is False
        assert not any(choice.startswith("claude-code/") for choice in found["choices"])
        assert B_HAIKU in found["choices"] and A_SONNET in found["choices"]
        response = client.put("/api/settings", json={"writer": "claude-code/claude-sonnet-5-5"})
        assert response.status_code == 422 and "Claude Code" in response.json()["message"]


def test_the_image_and_every_kubernetes_job_run_as_the_service(tmp_path):
    dockerfile = (ROOT / "deploy" / "Dockerfile").read_text(encoding="utf-8")
    runtime = dockerfile[dockerfile.index("AS runtime"):]
    assert "RLM_SERVICE=1" in runtime
    assert "RLM_SERVICE_CONFIG=" in runtime

    from app.runner_k8s import KubernetesRunner

    account = tmp_path / "serviceaccount"
    account.mkdir()
    (account / "token").write_text("t", encoding="utf-8")
    (account / "namespace").write_text("ns", encoding="utf-8")
    runner = KubernetesRunner(server="https://kubernetes.test", account_dir=account, transport=NoNetwork())
    try:
        job = runner.job("job-1", "run-1", tmp_path / "room", tmp_path / "run", "token")
    finally:
        runner.close()
    env = job["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "RLM_SERVICE", "value": "1"} in env


def test_a_service_run_naming_claude_code_stops_before_any_call(tmp_path, monkeypatch):
    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(config_file(tmp_path)))
    room = copy_room(tmp_path)
    run_dir = tmp_path / "run"
    bedrock, anthropic = FakeBedrock(), FakeAnthropic()
    code = cli.main(
        ["run", str(room), "--out", str(run_dir), "--yes", "--client", "acme",
         "--writer-model", "claude-code/claude-sonnet-5-5"],
        gateway=inner_gateway(anthropic, bedrock),
    )
    assert code == 1
    assert run_json(run_dir)["code"] in ("bad-settings", "unknown-model")
    assert not bedrock.calls and not anthropic.calls


# ---------------------------------------------------------------- the service runs end to end on both routes


def room_answer(params, index):
    """A note for a note request, FAKE_REPORT for anything else, as the Messages API returns them."""
    system = "".join(block["text"] for block in params.get("system", []))
    if system.startswith(notes.SYSTEM_PROMPT[:60]):
        document = params["messages"][0]["content"][len(notes.USER_PREFIX):]
        first = next(line for line in document.splitlines() if line.strip())
        note = {"what": "a document of the room", "flags": [{"flag": "a line", "quote": first, "consequence": "none", "about": []}],
                "figures": [], "cross_references": [], "concealed": []}
        return message(json.dumps(note), fresh=1000, out=200)
    return message(FAKE_REPORT, fresh=20000, out=5000)


def service_run(tmp_path, monkeypatch, funding, client="acme", batch_notes=False, extra=()):
    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(config_file(tmp_path, funding, batch_notes=batch_notes)))
    room = copy_room(tmp_path)
    run_dir = tmp_path / "run"
    plain = tmp_path / "plain.json"
    plain.write_text(json.dumps({"write": ""}), encoding="utf-8")
    bedrock, anthropic = FakeBedrock(room_answer), FakeAnthropic(room_answer)
    code = cli.main(
        ["run", str(room), "--out", str(run_dir), "--yes", "--client", client, "--settings", str(plain), *extra],
        gateway=inner_gateway(anthropic, bedrock),
    )
    return code, run_dir, bedrock, anthropic


def test_a_service_run_on_todays_funding_runs_all_on_bedrock_and_meters_every_call(tmp_path, monkeypatch):
    code, run_dir, bedrock, anthropic = service_run(tmp_path, monkeypatch, TODAY)
    state = run_json(run_dir)
    assert code == 0, state
    assert (run_dir / "report.md").exists()
    assert state["route"] == "bedrock" and state["client"] == "acme"
    assert state["models"]["notes"] == B_HAIKU and state["models"]["writer"] == B_SONNET
    assert bedrock.calls and not anthropic.calls
    assert {params["model"] for params in bedrock.calls} == {"anthropic.claude-haiku-5-5", "anthropic.claude-sonnet-5-5"}
    rows = [json.loads(line) for line in (tmp_path / "meter.jsonl").read_text(encoding="utf-8").splitlines()]
    books = [row for row in rows if row["kind"] == "book"]
    assert len(books) == len(bedrock.calls)
    assert all(row["client"] == "acme" and row["route"] == "bedrock" for row in rows)
    assert state["dollars"] == pytest.approx(sum(row["dollars"] for row in books))


def test_a_service_run_where_only_the_anthropic_api_is_funded_runs_all_there(tmp_path, monkeypatch):
    code, run_dir, bedrock, anthropic = service_run(
        tmp_path, monkeypatch, {"bedrock": "off", "anthropic": "credits"}, batch_notes=True
    )
    state = run_json(run_dir)
    assert code == 0, state
    assert state["route"] == "anthropic"
    assert state["models"]["notes"] == A_HAIKU and state["models"]["writer"] == A_SONNET
    assert not bedrock.calls
    assert anthropic.batches_made, "the notes go as a batch on the Anthropic API when the configuration says so"
    assert all(request["params"]["model"] == "claude-haiku-5-5" for batch in anthropic.batches_made for request in batch)
    assert {params["model"] for params in anthropic.calls} == {"claude-sonnet-5-5"}


def test_a_service_run_with_no_funded_route_stops_before_any_call(tmp_path, monkeypatch):
    code, run_dir, bedrock, anthropic = service_run(tmp_path, monkeypatch, {"bedrock": "self", "anthropic": "self"})
    assert code == 1
    assert run_json(run_dir)["code"] == "no-route"
    assert not bedrock.calls and not anthropic.calls


def test_a_service_run_needs_a_client(tmp_path, monkeypatch):
    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(config_file(tmp_path)))
    room = copy_room(tmp_path)
    run_dir = tmp_path / "run"
    bedrock = FakeBedrock()
    code = cli.main(["run", str(room), "--out", str(run_dir), "--yes"], gateway=inner_gateway(bedrock=bedrock))
    assert code == 1 and run_json(run_dir)["code"] == "bad-settings"
    assert not bedrock.calls


def test_a_service_run_past_its_clients_cap_stops_on_its_own_code(tmp_path, monkeypatch):
    monkeypatch.setenv("RLM_SERVICE", "1")
    caps = {"global": 100.0, "default_client": 0.0, "clients": {}}
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(config_file(tmp_path, TODAY, caps=caps)))
    room = copy_room(tmp_path)
    run_dir = tmp_path / "run"
    bedrock = FakeBedrock(room_answer)
    code = cli.main(["run", str(room), "--out", str(run_dir), "--yes", "--client", "acme"], gateway=inner_gateway(bedrock=bedrock))
    assert code == 1 and run_json(run_dir)["code"] == "cap-reached"
    assert not bedrock.calls


def test_the_page_hands_the_client_to_the_command(tmp_path, monkeypatch):
    from app.runner import CLIENT_FILE, LocalRunner, client_args

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    assert client_args(run_dir) == []
    (run_dir / CLIENT_FILE).write_text("acme\n", encoding="utf-8")
    assert client_args(run_dir) == ["--client", "acme"]
    argv = LocalRunner(command=["dr"]).argv(tmp_path / "room", run_dir)
    assert "--client" in argv and argv[argv.index("--client") + 1] == "acme"


def test_a_service_upload_needs_a_client_and_keeps_it_in_the_run_folder(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.runner import CLIENT_FILE
    from test_model_api import RecordingRunner
    from test_phase8_api import room_files

    monkeypatch.setenv("RLM_SERVICE", "1")
    monkeypatch.setenv("RLM_SERVICE_CONFIG", str(config_file(tmp_path)))
    app = create_app(runner=RecordingRunner(), runs_root=tmp_path / "runs", web_dir=tmp_path / "noweb")
    app.state.listing = lambda: {}
    with TestClient(app) as client:
        response = client.post("/runs", files=room_files(tmp_path))
        assert response.status_code == 422 and response.json()["code"] == "bad-settings"
        response = client.post("/runs", files=room_files(tmp_path), data={"client": "acme"})
        assert response.status_code == 201, response.json()
        run_id = response.json()["id"]
        assert (tmp_path / "runs" / run_id / CLIENT_FILE).read_text(encoding="utf-8").strip() == "acme"


# ---------------------------------------------------------------- the one real Bedrock check, prepared and not run


def test_the_bedrock_check_calls_each_bedrock_model_once_prints_before_each_and_meters_it(tmp_path, capsys):
    from rlm import bedrock_check

    printed_before = []

    def answer(params, index):
        printed_before.append(capsys.readouterr().out)
        return message("ok", fresh=12, out=3)

    bedrock = FakeBedrock(answer)
    meter = tmp_path / "check.jsonl"
    code = bedrock_check.main(["--meter", str(meter)], gateway=inner_gateway(bedrock=bedrock))
    out = "".join(printed_before) + capsys.readouterr().out
    assert code == 0
    sent = [params["model"] for params in bedrock.calls]
    assert sorted(sent) == sorted(models.bedrock_model_id(model) for model in models.BEDROCK_IDS)
    for index, params in enumerate(bedrock.calls):
        assert params["model"] in printed_before[index] and "input tokens" in printed_before[index]
    rows = [json.loads(line) for line in meter.read_text(encoding="utf-8").splitlines()]
    books = [row for row in rows if row["kind"] == "book"]
    assert len(books) == len(models.BEDROCK_IDS)
    assert all(row["client"] == bedrock_check.CLIENT and row["route"] == "bedrock" for row in rows)
    for model in models.BEDROCK_IDS:
        assert f"{model} ok" in out
        assert f"${models.cost(model, 12, 3):.6f}" in out


def test_the_bedrock_check_stops_at_its_cap_before_a_call(tmp_path, capsys):
    from rlm import bedrock_check

    bedrock = FakeBedrock()
    code = bedrock_check.main(["--meter", str(tmp_path / "m.jsonl"), "--cap", "0.0000001"], gateway=inner_gateway(bedrock=bedrock))
    assert code == 1
    assert not bedrock.calls
    assert "refused" in capsys.readouterr().out
    assert bedrock_check.DEFAULT_CAP == 1.0


def test_the_bedrock_check_reports_a_model_that_fails_and_goes_on(tmp_path, capsys):
    from rlm import bedrock_check

    def answer(params, index):
        if params["model"] == "anthropic.claude-sonnet-5-5":
            raise StatusError(404, "no such model")
        return message("ok", fresh=12, out=3)

    bedrock = FakeBedrock(answer)
    code = bedrock_check.main(["--meter", str(tmp_path / "m.jsonl")], gateway=inner_gateway(bedrock=bedrock))
    out = capsys.readouterr().out
    assert code == 1
    assert f"{B_SONNET} fail" in out and f"{B_HAIKU} ok" in out
    assert len(bedrock.calls) == len(models.BEDROCK_IDS)
