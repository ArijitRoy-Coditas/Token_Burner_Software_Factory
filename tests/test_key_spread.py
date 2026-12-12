"""§23.54: the same model on several keys takes calls in turn."""

from types import SimpleNamespace

from factory.llm.client import LLMClient


def _client(models: dict[str, tuple[str, str]], fallbacks: list[str]) -> LLMClient:
    client = LLMClient.__new__(LLMClient)
    import threading
    client._writers_lock = threading.Lock()
    client.config = SimpleNamespace(
        models={n: SimpleNamespace(id=i, provider=p, context=131072, max_tokens=8192) for n, (i, p) in models.items()},
        default=SimpleNamespace(fallbacks=fallbacks))
    return client


MODELS = {"a": ("super", "k1"), "b": ("super", "k2"), "c": ("super", "k3"), "coder": ("qwen", "t")}


def test_keys_take_turns_and_other_models_stay_last() -> None:
    client = _client(MODELS, ["a", "b", "c", "coder"])
    firsts = [client._spread(client.fallback_chain("a")) for _ in range(4)]
    assert [f[0] for f in firsts] == ["a", "b", "c", "a"]
    assert all(f[-1] == "coder" and sorted(f[:3]) == ["a", "b", "c"] for f in firsts)


def test_single_key_or_other_model_keeps_order() -> None:
    client = _client(MODELS, ["a", "b", "c", "coder"])
    assert client._spread(client.fallback_chain("coder")) == ["coder", "a", "b", "c"]
    one = _client({"a": ("super", "k1"), "coder": ("qwen", "t")}, ["a", "coder"])
    assert one._spread(one.fallback_chain("a")) == ["a", "coder"]
