# AgentHub, Azure port

Azure version of AgentHub, an AI document Q&A agent originally built on
AWS Lambda + Claude. This port swaps each AWS/Claude component for its
Azure equivalent, keeping the same "ingest → retrieve → generate →
answer with source" pattern.

## Stack mapping

| AWS / Claude version | Azure version |
|---|---|
| Claude API | Azure OpenAI Service |
| AWS Lambda | Azure Functions (Python v2 programming model) |
| Amazon S3 | Azure Blob Storage |
| API Gateway | Azure Functions HTTP trigger |

## Architecture

```
Client
  │  POST /api/ask  { "question": "..." }
  ▼
Azure Functions (HTTP trigger, Python)
  │
  ├─► Azure Blob Storage ("documents" container)
  │     naive keyword-overlap search picks the most relevant document
  │
  └─► Azure OpenAI Service (chat completion, model default temperature)
        answers strictly from the retrieved document, and says so
        plainly if the answer isn't in it

Response: { "question", "source_document", "answer",
            "document_chars", "context_chars", "context_truncated" }
```

This is intentionally a minimal RAG pattern (keyword overlap rather than
embeddings) so the full path, storage then compute then the LLM call, is provable
end to end quickly. Swapping in Azure AI Search or an
embedding-based retriever is a natural next step, not required for this
version.

## Local development

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp local.settings.json.example local.settings.json
# fill in AZURE_OPENAI_ENDPOINT, AZURE_OPENAI_KEY,
# AZURE_OPENAI_DEPLOYMENT, AZURE_STORAGE_CONNECTION_STRING

func start
```

Upload a test document:

```bash
az storage blob upload \
  --account-name <storage-account-name> \
  --container-name documents \
  --name policy.txt \
  --file ./sample-docs/policy.txt
```

Ask a question:

```bash
curl -X POST http://localhost:7071/api/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "What is our refund policy?"}'
```

## Deployment

```bash
az group create --name <resource-group> --location eastus

az cognitiveservices account create \
  --name <openai-account> \
  --resource-group <resource-group> \
  --kind OpenAI --sku S0 --location eastus

az cognitiveservices account deployment create \
  --name <openai-account> \
  --resource-group <resource-group> \
  --deployment-name gpt-5-mini \
  --model-name gpt-5-mini \
  --model-version "2025-08-07" \
  --model-format OpenAI \
  --sku-capacity 10 --sku-name GlobalStandard

az storage account create \
  --name <storage-account-name> \
  --resource-group <resource-group> \
  --sku Standard_LRS

az storage container create \
  --name documents \
  --account-name <storage-account-name>

az functionapp create \
  --resource-group <resource-group> \
  --consumption-plan-location eastus \
  --runtime python --runtime-version 3.12 \
  --functions-version 4 \
  --name <function-app> \
  --storage-account <storage-account-name> \
  --os-type linux

az functionapp config appsettings set \
  --name <function-app> \
  --resource-group <resource-group> \
  --settings \
    AZURE_OPENAI_ENDPOINT="<value>" \
    AZURE_OPENAI_KEY="<value>" \
    AZURE_OPENAI_DEPLOYMENT="gpt-5-mini" \
    AZURE_STORAGE_CONNECTION_STRING="<value>"

func azure functionapp publish <function-app>
```

### Model and API version, which have to agree

The client pins `api_version="2024-08-01-preview"` at `function_app.py:63`, and
the deployment above is `gpt-5-mini` version `2025-08-07`.

The arguments a chat completion accepts depend on which model is behind the
deployment name, and the deployment name arrives as an environment variable, so
the code cannot tell. This bit once: the call site was written for an earlier
model and passed `max_tokens` and `temperature=0`, both of which `gpt-5-mini`
refuses with a 400. It now passes `max_completion_tokens` and no temperature at
all, which is valid for both. If you point `AZURE_OPENAI_DEPLOYMENT` at a
different model, check that first.

## Authentication

The `ask` trigger runs at `http_auth_level=func.AuthLevel.FUNCTION`
(`function_app.py:30`). The route decorator declares no auth level of its own
and inherits it, so one line decides this for the whole app.

| condition | response |
|---|---|
| no key | `401` |
| wrong key | `401` |
| plain HTTP | `301`, redirected to https, because `httpsOnly` is set on the app |
| correct key | `200` |

Send the key as an `x-functions-key` header rather than in the query string,
which is the other form the platform accepts. A key in a query string ends up in
whatever keeps a copy of the url: access logs, telemetry fields, shell history, a
browser's address bar. A key in a header does not. The query string form is not
written out here, because a document that spells a key parameter matches every
secret scan run against it and teaches you to ignore the result.

```bash
az functionapp function keys list \
  --resource-group <resource-group> \
  --name <function-app> \
  --function-name ask \
  --query default -o tsv
```

Read it into an environment variable at the moment of use rather than writing it
into a file:

```bash
export AZURE_FUNCTION_KEY=$(az functionapp function keys list \
  --resource-group <resource-group> --name <function-app> \
  --function-name ask --query default -o tsv)
```

Enforce HTTPS on the app:

```bash
az functionapp update --resource-group <resource-group> \
  --name <function-app> --set httpsOnly=true
```

## Calling it

```bash
curl -X POST https://<function-app>.azurewebsites.net/api/ask \
  -H "Content-Type: application/json" \
  -H "x-functions-key: $AZURE_FUNCTION_KEY" \
  -d '{"question": "What is our refund policy?"}'

# Response:
# { "question": "...", "source_document": "...", "answer": "...",
#   "document_chars": 0, "context_chars": 0, "context_truncated": false }
```

`document_chars` is the size of the selected document, `context_chars` is how
much of it reached the model, and `context_truncated` says whether the two
differ. See the context budget note below.

## Cost, and how it runs away

**Every call spends Azure OpenAI tokens.** The function downloads the selected
document from Blob Storage and sends it to a chat completion, so one HTTP
request is one paid model call. There is no cache and no rate limit in the
application code.

Three things bound it, and only the first two are in this repository:

1. **The function key.** Without it the endpoint answers 401 and no model call happens. This is the reason the trigger is not anonymous: an anonymous endpoint that spends tokens is an open meter.
2. **The context budget.** `MAX_CONTEXT_CHARS = 24000` at `function_app.py:51` caps how much document text enters one prompt. Without it a large blob produces a request the service refuses, and with a smaller blob it caps the prompt tokens per call.
3. **The deployment capacity.** On a GlobalStandard deployment, `--sku-capacity` is a rate limit rather than a reservation: capacity N is enforced as roughly N thousand tokens per 60 seconds. It does not cap your monthly bill, it caps how fast the bill can grow. Setting it to 1 makes the endpoint unusable for anything interactive; the deployment command above uses 10.

**Set a budget alert on the subscription.** Capacity limits the rate, not the
total, and nothing in this code stops a caller with a valid key from calling it
all day. A budget with an email notification is the only thing here that tells
you before the invoice does.

```bash
az consumption budget create-with-rg \
  --resource-group <resource-group> \
  --budget-name <budget-name> \
  --amount 20 --time-grain Monthly \
  --start-date <YYYY-MM-DD> --end-date <YYYY-MM-DD> \
  --category Cost
```

Hosting itself is small: a Y1 consumption plan bills per execution, and Azure
OpenAI S0 bills per token consumed. The model calls are the variable, not the
plan.

## Related project

[DocMind AI](https://docmind-ai-production-ae3a.up.railway.app), the
AWS/Claude version of the same pattern, with a full evaluation harness
(fixed dataset, protected metrics, citation grounding, refusal accuracy).
