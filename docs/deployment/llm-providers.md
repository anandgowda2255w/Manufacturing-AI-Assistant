# Choosing a language-model provider

The assistant uses a language model to understand each question (the Classifier and Router calls) and to write the answer in plain words. Every figure in an answer is calculated by the assistant from the factory database, never by the model. The model only sees the question and the already-verified answer text, not raw database rows.

The provider is chosen in `src/.env`. No assistant code is changed.

## Providers

| Name | Use for | Needs |
|---|---|---|
| `groq` | Groq (default primary) | `MFG_GROQ_API_KEY` |
| `openai_compat` | Any endpoint that accepts the OpenAI chat-completions request: OpenAI, Azure OpenAI, Google Vertex AI and Amazon Bedrock OpenAI-compatible endpoints, Mistral, Together, DeepSeek, vLLM, LM Studio, a LiteLLM proxy, or a company LLM gateway | `MFG_OPENAI_COMPAT_BASE_URL`, `MFG_OPENAI_COMPAT_MODEL`, and usually `MFG_OPENAI_COMPAT_API_KEY` |
| `custom` | An LLM none of the above can reach: its own API format, company-specific sign-in, data masking before anything leaves the network | `MFG_CUSTOM_PROVIDER` pointing to the client's own function |
| `ollama` | Local model on the same server (default fallback, no key) | Ollama running with `MFG_OLLAMA_MODEL` pulled |

`MFG_LLM_PROVIDERS` lists the providers to try, in order. When it is not set, the assistant uses `groq,ollama`. A provider in the list that is not configured is skipped. An unknown name stops every LLM call with an error naming the setting, so a typo never quietly changes which model answers.

When a provider fails (timeout, error, rate limit after its retries), the assistant moves to the next one in the list. If all fail, nothing is invented: answers are worded with the assistant's own built-in text, and a question that needs the model to be understood gets a clarification reply instead of a guessed analysis.

## openai_compat

```
MFG_LLM_PROVIDERS=openai_compat,ollama
MFG_OPENAI_COMPAT_BASE_URL=https://<host>/v1
MFG_OPENAI_COMPAT_API_KEY=<key>
MFG_OPENAI_COMPAT_MODEL=<model name or deployment>
```

| Setting | Default | Meaning |
|---|---|---|
| `MFG_OPENAI_COMPAT_BASE_URL` | none | The API base (`https://host/v1`) or the full `.../chat/completions` URL. A query string is kept. |
| `MFG_OPENAI_COMPAT_API_KEY` | none | Left empty, no key is sent (self-hosted endpoints). |
| `MFG_OPENAI_COMPAT_MODEL` | none | Model name, or the deployment name on Azure. |
| `MFG_OPENAI_COMPAT_AUTH_HEADER` | `Authorization` | `Authorization` sends `Bearer <key>`. Any other name (Azure: `api-key`) sends the key as it is. |
| `MFG_OPENAI_COMPAT_MAX_TOKENS_FIELD` | `max_tokens` | Use `max_completion_tokens` for OpenAI reasoning models that reject `max_tokens`. |
| `MFG_OPENAI_COMPAT_JSON_MODE` | `on` | Asks for JSON-only replies on the question-routing calls. Set `off` if the endpoint rejects `response_format`. |
| `MFG_OPENAI_COMPAT_TIMEOUT_SECONDS` | 15 | Per call. |
| `MFG_OPENAI_COMPAT_MAX_RETRIES` | 1 | Retries on timeouts, 429 and 5xx. Wrong key, wrong model or a rejected request are not retried. |

Notes for some providers:

- **Azure OpenAI:** base URL `https://<resource>.openai.azure.com/openai/v1`, model = your deployment name, `MFG_OPENAI_COMPAT_AUTH_HEADER=api-key`.
- **Google Vertex AI, Amazon Bedrock:** their OpenAI-compatible endpoints cover many, not all, models, and some sign in with short-lived tokens rather than a fixed key. Check the provider's current documentation for the chosen model. Where the endpoint or sign-in does not fit, put a LiteLLM proxy in between (the assistant then points at the proxy) or use `custom`.
- **Self-hosted (vLLM, LM Studio):** base URL of the server, no key.

## custom

The client writes one Python function and names it in `.env`:

```
MFG_LLM_PROVIDERS=custom,ollama
MFG_CUSTOM_PROVIDER=client_llm.adapter:call
```

`client_llm/adapter.py` must be importable by the assistant process (placed next to `src/`, or on `PYTHONPATH`):

```python
def call(messages, options, label):
    # messages: [{"role": "user", "content": "<full prompt>"}]
    # options:  temperature, num_predict (maximum reply tokens), top_p, ... (may be None)
    # label:    "Classifier" or "Router" -> the reply must be JSON only; others are plain text
    reply = my_llm_client.chat(messages, timeout=15)   # the client's own SDK, gateway and sign-in
    return reply.text, reply.input_tokens, reply.output_tokens   # or just reply.text
```

Rules for the function:

- Enforce its own timeout. The assistant cannot stop it.
- Raise an exception on any failure. The assistant then retries up to `MFG_CUSTOM_MAX_RETRIES` times (default 0) and moves to the next provider.
- Never return an invented answer, and return an empty reply only on failure (an empty reply counts as a failure).

`MFG_CUSTOM_MODEL` (default `custom`) is only the name shown in logs. A wrong `MFG_CUSTOM_PROVIDER` (missing module or function) is reported in the log, naming the setting, and the next provider is used.

The function runs inside the assistant with the same access as the assistant. Only the server administrator should be able to edit `.env` and the adapter file, as already required for the database password and token secret.

## Before switching a client to a new model

- Run the routing tests and the end-to-end question bank (`src/scripts/e2e/run_question_bank.py`) against the new model. The prompts were tuned on `openai/gpt-oss-20b` and `llama3.2:3b`; a different model can route some questions differently.
- Size the provider plan for about two model calls per question. The routing call is large (about 3,300 tokens).
- Small, fast models are enough: the model words answers but never calculates them.
- The server needs outbound network access to the provider's endpoint.

The provider code is covered by tests with mocked HTTP responses only. A provider is verified for a client only after a real run with that client's endpoint and credentials.
