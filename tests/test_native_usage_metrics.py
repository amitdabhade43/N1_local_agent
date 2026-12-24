from types import SimpleNamespace

import ninja_native


class _FakeCompletions:
    def create(self, **kwargs):
        return SimpleNamespace(
            choices=[SimpleNamespace(message={"content": "ok"})],
            usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7, total_tokens=18),
        )


class _FakeClient:
    chat = SimpleNamespace(completions=_FakeCompletions())


def test_model_completion_reports_provider_token_usage():
    observed = []
    result = ninja_native._model_completion(
        _FakeClient(),
        "local-test-model",
        [{"role": "user", "content": "hello"}],
        usage_callback=observed.append,
    )
    assert result == {"content": "ok"}
    assert observed == [{
        "prompt_tokens": 11,
        "completion_tokens": 7,
        "total_tokens": 18,
    }]
