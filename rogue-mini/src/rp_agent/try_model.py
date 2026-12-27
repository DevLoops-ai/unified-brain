"""One small real call of each of rogue-mini's two models, with the settings
in use: the model that writes a change, and the model that finds and reads
the tests. Each call is made by the same function, with the same options, as
a real change makes it, so what works here works there.

The app's "Test keys and models" button runs this:  python -m rp_agent.try_model
One line of JSON comes out: {"change": {"ok", "detail"}, "test": {"ok", "detail"}}.
No key is printed."""
import json
import os
import sys
import tempfile

ASK = [{"role": "user", "content": "Reply with the one word: ok"}]


def one(who):
    from rp_agent.frame import discovered_tests, local
    from rp_agent.frame import swebench_pro_run as run
    key = ""
    try:
        args = local.settings()

        class Model:
            model = args.model if who == "change" else args.test_model
            provider = getattr(args, "provider" if who == "change" else "test_provider", "")
            api = getattr(args, "api" if who == "change" else "test_api", "")
            api_key = getattr(args, "api_key" if who == "change" else "test_api_key", "")
            temperature = getattr(
                args, "temperature" if who == "change" else "test_temperature", 0.2)
        if who == "change":
            effort, limit = args.reasoning, args.think_limit
        else:
            effort = args.test_reasoning
            limit = None if Model.provider else \
                args.test_limit or discovered_tests.model_limit(args.test_model)
        key = Model.api_key if Model.provider else run.writer_key()
        with tempfile.TemporaryDirectory() as tmp:
            thinking = os.path.join(tmp, "thinking.txt")
            text, use = run.ask_writer(key, Model, ASK, thinking, effort, limit)
            thought = bool(run.read(thinking).strip())
        where = ("OpenRouter" if not Model.provider else Model.api
                 if Model.provider == "own" else Model.provider
                 + (f" ({Model.api})" if Model.api else ""))
        level = f"reasoning {effort}" if effort else "no reasoning level sent"
        level += (", no temperature sent" if Model.temperature is None
                  else f", temperature {Model.temperature:g}")
        said = text.strip()
        if not said:
            return {"ok": False, "detail": (
                f"{Model.model} at {where}: the call went through, but the "
                f"answer was empty (it ended with: {use.get('finish')}).")}
        cost = use.get("cost")
        return {"ok": True, "detail": (
            f'{Model.model} at {where}, {level}: replied "{said[:60]}" in '
            f"{use.get('secs')}s. "
            + ("Thinking came back. " if thought else "")
            + ("Token counts came back. " if use.get("input") is not None
               else "No token counts came back. ")
            + (f"Cost of this call: ${cost:.4f}." if cost is not None
               else "Cost: not known (no price for this model)."))}
    except SystemExit as e:                   # no OpenRouter key
        return {"ok": False, "detail": str(e)}
    except Exception as e:
        text = str(e)
        if key:
            text = text.replace(key, "(the key)")
        return {"ok": False, "detail": f"{type(e).__name__}: {text[:400]}"}


if __name__ == "__main__":
    print(json.dumps({who: one(who) for who in ("change", "test")}))