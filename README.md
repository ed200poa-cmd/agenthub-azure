# AgentHub — Azure Port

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
  └─► Azure OpenAI Service (chat completion, temperature 0)
        answers strictly from the retrieved document, and says so
        plainly if the answer isn't in it

Response: { "question", "source_document", "answer" }
```

This is intentionally a minimal RAG pattern (keyword overlap rather than
embeddings) so the full path — storage, compute, and the LLM call — is
provable end to end quickly. Swapping in Azure AI Search or an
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
  --deployment-name gpt-4o-mini \
  --model-name gpt-4o-mini \
  --model-version "2024-07-18" \
  --model-format OpenAI \
  --sku-capacity 1 --sku-name Standard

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
  --runtime python --runtime-version 3.11 \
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
    AZURE_OPENAI_DEPLOYMENT="gpt-4o-mini" \
    AZURE_STORAGE_CONNECTION_STRING="<value>"

func azure functionapp publish <function-app>
```

## Verified live example

<!--
Fill this in after deployment:
- Live endpoint URL
- curl request + response (or screenshot)
- Date verified
-->

```
curl -X POST https://<function-app>.azurewebsites.net/api/ask \
  -H "Content-Type: application/json" \
  -d '{"question": "What is our refund policy?"}'

# Response:
# { "question": "...", "source_document": "policy.txt", "answer": "..." }
```

## Cost

Consumption plan (pay-per-execution) + Azure OpenAI S0 tier with a
low-cost model (gpt-4o-mini). Expected cost for development and testing:
well under $5.

## Related project

[DocMind AI](https://docmind-ai-production-ae3a.up.railway.app) — the
AWS/Claude version of the same pattern, with a full evaluation harness
(fixed dataset, protected metrics, citation grounding, refusal accuracy).
