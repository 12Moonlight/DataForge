"""Opt-in operator probes for a trusted, isolated Local API session. No CLI.

No model loading, remote service, client fallback or retry. The caller owns
the session, native lifecycle, isolated environment and absolute time budget.
Importing this module makes no request and requires only the standard library.
"""
import json
import re
import subprocess
import tempfile

LIMIT = 131_072
FIXTURE = "Say hello."


def require(ok):
    if not ok:
        raise ValueError("Incomplete Local API evidence")


def _target(base, credential, model):
    # Never derive the destination or expected model from a discovery result.
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", base)
    require(match and int(match[1]) <= 65535)
    require(re.fullmatch(r"[0-9a-f]{64}", credential))
    require(re.fullmatch(r"df-[0-9a-f]{64}", model) and model != "df-" + "0" * 64)


def _decode(raw):
    def unique(pairs):
        require(len(dict(pairs)) == len(pairs))
        return dict(pairs)

    require(0 < len(raw) < LIMIT)
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                      parse_constant=lambda _: require(False))


def discovery(raw, model):
    page = _decode(raw)
    require(set(page) == {"object", "data"} and page["object"] == "list")
    require(type(page["data"]) is list and len(page["data"]) == 1)
    item = page["data"][0]
    require(item["id"] == model and item["object"] == "model" and item["owned_by"] == "local")


def _choice(raw, model, kind):
    obj = _decode(raw)
    require(set(obj) == {"object", "id", "model", "choices", "created"})
    require(obj["object"] == kind and obj["model"] == model)
    require(re.fullmatch(r"chatcmpl-[0-9a-f]{32}", obj["id"]))
    require(type(obj["created"]) is int and obj["created"] > 0)
    require(type(obj["choices"]) is list and len(obj["choices"]) == 1)
    item = obj["choices"][0]
    require(type(item["index"]) is int and item["index"] == 0)
    key = "message" if kind == "chat.completion" else "delta"
    require(set(item) == {"index", "finish_reason", "logprobs", key} and item["logprobs"] is None)
    return obj["id"], obj["created"], item


def _terminal(reason):
    require(reason in ("stop", "length"))
    return "PASS" if reason == "stop" else "TRUNCATED"


def _json_message(raw, model):
    ident, created, item = _choice(raw, model, "chat.completion")
    message = item["message"]
    require(set(message) == {"role", "content"} and message["role"] == "assistant")
    require(type(message["content"]) is str and message["content"].strip())
    return ident, created, model, 0, item["finish_reason"], message["role"], message["content"]


def json_result(raw, model):
    return _terminal(_json_message(raw, model)[4])


def sdk_json_result(raw, model, typed, eof):
    """Validate the raw message before comparing SDK values for this exchange."""
    require(eof is True)
    observed = _json_message(raw, model)
    require(observed == typed)
    return _terminal(observed[4])


def stream_result(raw, model, typed, eof):
    """Only this server's single-line SSE dialect; compare the very same HTTP exchange."""
    require(eof is True and 0 < len(raw) < LIMIT and raw.endswith(b"\n\n"))
    events = raw[:-2].split(b"\n\n")
    require(3 <= len(events) <= 4098 and events[-1] == b"data: [DONE]")
    seen = []
    for i, event in enumerate(events[:-1]):
        require(event.startswith(b"data: ") and b"\n" not in event and b"\r" not in event)
        ident, created, item = _choice(event[6:], model, "chat.completion.chunk")
        reason, delta = item["finish_reason"], item["delta"]
        if i == len(events) - 2:
            require(delta == {} and reason in ("stop", "length"))
        else:
            require(reason is None and set(delta) == ({"role", "content"} if i == 0 else {"content"}))
            require(i != 0 or delta["role"] == "assistant")
            require(type(delta["content"]) is str and delta["content"])
        seen.append((ident, created, model, 0, reason, delta.get("role"), delta.get("content")))
    require(len({row[:2] for row in seen}) == 1 and seen == typed)
    require("".join(row[-1] for row in seen[:-1]).strip())
    return _terminal(seen[-1][4])


class FixtureAdd:
    """In-memory DF-032 canary, never attached to the stock HTTP or SDK path."""

    def __init__(self):
        self._spent = False

    def answer(self, calls):
        require(not self._spent)
        self._spent = True
        require(type(calls) is list and len(calls) == 1)
        call = calls[0]
        require(type(call) is dict and call.keys() == {"id", "type", "function"})
        ident, function = call["id"], call["function"]
        require(type(ident) is str and re.fullmatch(r"call_[a-z0-9_]{1,32}", ident))
        require(call["type"] == "function" and type(function) is dict
                and function.keys() == {"name", "arguments"} and function["name"] == "fixture_add")
        wire = function["arguments"]
        require(type(wire) is str and wire.isascii() and len(wire) <= 128)
        args = _decode(wire.encode("ascii"))
        require(type(args) is dict and args.keys() == {"left", "right"}
                and all(type(value) is int and -1000 <= value <= 1000 for value in args.values()))
        return {"role": "tool", "tool_call_id": ident,
                "content": str(args["left"] + args["right"])}


def curl_json(base, credential, model):
    """Isolated Linux host with the reviewed curl binary. Secrets go only to stdin."""
    _target(base, credential, model)
    config = ('header = "Authorization: Bearer ' + credential + '"\n').encode("ascii")
    flags = ["/usr/bin/curl", "-q", "--config", "-", "--noproxy", "*", "--proto", "=http",
             "--silent", "--fail", "--max-time", "16", "--max-filesize", str(LIMIT - 1),
             "--write-out", "\n%{response_code} %{content_type} %{num_redirects} %{num_connects}"]

    def request(route, extra=()):
        cmd = [*flags, *extra, base + route]
        result = subprocess.run(cmd, input=config, stdout=subprocess.PIPE, env={},
                                stderr=subprocess.DEVNULL, timeout=17, check=False)
        body, _, metadata = result.stdout.rpartition(b"\n")
        require(result.returncode == 0 and metadata == b"200 application/json 0 1")
        return body

    discovery(request("/models"), model)
    with tempfile.NamedTemporaryFile() as body:
        body.write(json.dumps({"model": model, "stream": False,
                               "messages": [{"role": "user", "content": FIXTURE}]}).encode())
        body.flush()
        raw = request("/chat/completions", ["-H", "Content-Type: application/json",
                                             "--data-binary", "@" + body.name])
    return json_result(raw, model)


def sdk_json(base, credential, model):
    """Opt-in text-only, nonstreaming probe using the same official sync SDK."""
    return _sdk_probe(base, credential, model, stream=False)


def sdk_sse(base, credential, model):
    """Opt-in text-only SSE probe. Reconcile the SDK with the same wire exchange."""
    return _sdk_probe(base, credential, model, stream=True)


def _sdk_probe(base, credential, model, *, stream):
    # Observe response bytes with an HTTPX hook; never edit request headers.
    _target(base, credential, model)
    import httpx
    import openai

    require(openai.__version__ == "1.109.1" and httpx.__version__ == "0.29.0")
    expected = [("GET", base + "/models", "application/json"),
                ("POST", base + "/chat/completions",
                 "text/event-stream" if stream else "application/json")]
    responses = []

    class Capture(httpx.SyncByteStream):
        def __init__(self, stream):
            self.stream, self.data, self.eof = stream, bytearray(), False

        def __iter__(self):
            for part in self.stream:
                require(len(self.data) + len(part) < LIMIT)
                self.data.extend(part)
                yield part
            self.eof = True

        def close(self):
            self.stream.close()

    def before(req):
        require(len(responses) < 2 and (req.method, str(req.url)) == expected[len(responses)][:2])

    def observe(response):
        before(response.request)
        require(response.status_code == 200)
        require(response.headers["content-type"] == expected[len(responses)][2])
        response.stream = Capture(response.stream)
        responses.append(response.stream)

    hooks = {"request": [before], "response": [observe]}
    with httpx.Client(trust_env=False, follow_redirects=False, event_hooks=hooks, timeout=16) as http:
        with openai.OpenAI(api_key=credential, base_url=base, max_retries=0, http_client=http) as sdk:
            page = sdk.models.list()
            require(len(responses) == 1 and responses[0].eof)
            discovery(bytes(responses[0].data), model)
            require(len(page.data) == 1 and page.data[0].id == model)
            rows = [{"role": "user", "content": FIXTURE}]
            if stream:
                typed = []
                with sdk.chat.completions.create(model=model, messages=rows, stream=True) as packets:
                    for packet in packets:
                        require(len(packet.choices) == 1)
                        choice = packet.choices[0]
                        typed.append((packet.id, packet.created, packet.model, choice.index,
                                      choice.finish_reason, choice.delta.role, choice.delta.content))
            else:
                reply = sdk.chat.completions.create(model=model, messages=rows, stream=False)
                require(len(reply.choices) == 1)
                choice = reply.choices[0]
                typed = (reply.id, reply.created, reply.model, choice.index,
                         choice.finish_reason, choice.message.role, choice.message.content)
    require(len(responses) == 2)
    response = responses[1]
    validate = stream_result if stream else sdk_json_result
    return validate(bytes(response.data), model, typed, response.eof)
