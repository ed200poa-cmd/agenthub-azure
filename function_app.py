"""
AgentHub Azure — HTTP endpoint that answers a question using a document
stored in Azure Blob Storage as context, generated via Azure OpenAI.

Minimal RAG pattern:
  1. List blobs in the "documents" container.
  2. Naive keyword-overlap scoring to pick the most relevant document
     (no embeddings in this minimal version — kept intentionally simple
     so the whole path from Blob -> LLM -> response is provable quickly).
  3. Send the question + document text to Azure OpenAI chat completion.
  4. Return the answer as JSON, including which document was used.

This mirrors the same "ingest -> retrieve -> generate -> cite" shape as
DocMind (the AWS/Claude version), so the two projects document the same
engineering pattern on two different cloud stacks.
"""

import json
import logging
import os

import azure.functions as func
from azure.storage.blob import BlobServiceClient
from openai import AzureOpenAI

# FUNCTION, not ANONYMOUS. The trigger reads a Blob Storage container and
# spends Azure OpenAI tokens on every call, so an unauthenticated endpoint is an
# open meter. The route decorator below sets no auth level of its own and
# inherits this one, which is why there is exactly one place to change it.
app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)

CONTAINER_NAME = "documents"

# How much of the selected document is allowed into one prompt.
#
# find_best_document returns whole blobs, and the "documents" container holds
# documents up to 1,147,342 bytes. Sending one of those unbounded is refused
# before the model sees it: a 1,147,448 character prompt came back as
# 429 rate_limit_exceeded, because the deployment was GlobalStandard at
# capacity 50 when this was measured, which the service enforces as 50000 tokens
# per 60 seconds. Capacity has since been lowered to 10, which tightens that
# ceiling and does not change the bound chosen below.
#
# 24000 characters was measured, not guessed. At this budget the largest
# document in the container produced a 5250 token prompt and a completed
# answer. Evidence: copilot-mcp-bridge
# docs/evidence/azure-openai/20260829T042001Z/defect-probes-large-doc.json,
# probe C.
#
# This is a bound, not a retrieval improvement. Anything past the cut is not
# seen by the model, so an answer that depended on it is no longer available.
# The response reports whether the cut happened so a caller can tell.
MAX_CONTEXT_CHARS = 24000


def get_blob_service_client() -> BlobServiceClient:
    conn_str = os.environ["AZURE_STORAGE_CONNECTION_STRING"]
    return BlobServiceClient.from_connection_string(conn_str)


def get_openai_client() -> AzureOpenAI:
    return AzureOpenAI(
        azure_endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
        api_key=os.environ["AZURE_OPENAI_KEY"],
        api_version="2024-08-01-preview",
    )


def score_overlap(question: str, text: str) -> int:
    """Naive keyword overlap score. Not semantic search — intentionally
    simple so the pipeline is easy to verify end to end. Swap for
    Azure AI Search or embeddings once the base path is proven."""
    q_words = set(w.lower() for w in question.split() if len(w) > 3)
    t_words = set(w.lower() for w in text.split() if len(w) > 3)
    return len(q_words & t_words)


def find_best_document(blob_service: BlobServiceClient, question: str):
    container = blob_service.get_container_client(CONTAINER_NAME)
    best_name, best_text, best_score = None, "", -1

    for blob in container.list_blobs():
        blob_client = container.get_blob_client(blob.name)
        text = blob_client.download_blob().readall().decode("utf-8", errors="ignore")
        score = score_overlap(question, text)
        if score > best_score:
            best_name, best_text, best_score = blob.name, text, score

    return best_name, best_text


@app.route(route="ask", methods=["POST"])
def ask(req: func.HttpRequest) -> func.HttpResponse:
    logging.info("agenthub-azure: /api/ask called")

    try:
        body = req.get_json()
    except ValueError:
        return func.HttpResponse(
            json.dumps({"error": "Request body must be JSON with a 'question' field."}),
            status_code=400,
            mimetype="application/json",
        )

    question = (body or {}).get("question", "").strip()
    if not question:
        return func.HttpResponse(
            json.dumps({"error": "Field 'question' is required and cannot be empty."}),
            status_code=400,
            mimetype="application/json",
        )

    try:
        blob_service = get_blob_service_client()
        doc_name, doc_text = find_best_document(blob_service, question)
    except Exception as exc:  # noqa: BLE001 - surface storage errors to the caller
        logging.exception("Blob Storage lookup failed")
        return func.HttpResponse(
            json.dumps({"error": f"Storage lookup failed: {exc}"}),
            status_code=500,
            mimetype="application/json",
        )

    if not doc_name:
        return func.HttpResponse(
            json.dumps({"error": "No documents found in the 'documents' container."}),
            status_code=404,
            mimetype="application/json",
        )

    system_prompt = (
        "You answer questions using only the provided document context. "
        "If the answer is not in the context, say so plainly instead of guessing."
    )
    context = doc_text[:MAX_CONTEXT_CHARS]
    truncated = len(doc_text) > MAX_CONTEXT_CHARS
    user_prompt = f"Document ({doc_name}):\n{context}\n\nQuestion: {question}"

    try:
        client = get_openai_client()
        completion = client.chat.completions.create(
            model=os.environ["AZURE_OPENAI_DEPLOYMENT"],
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            # temperature is not passed. The deployment this runs against
            # accepts only its own default and rejects 0 outright, and the
            # deployment name arrives as an environment variable, so the code
            # cannot know which model family it points at without a lookup
            # table that would have to be corrected every time the deployment
            # changes. Omitting the argument is valid for every chat model,
            # including the gpt-4o-mini this call site was written for. What is
            # given up is real: against a model that does accept 0, the answers
            # were repeatable and now are not.
            max_completion_tokens=500,
        )
        answer = completion.choices[0].message.content
    except Exception as exc:  # noqa: BLE001 - surface LLM errors to the caller
        logging.exception("Azure OpenAI call failed")
        return func.HttpResponse(
            json.dumps({"error": f"Azure OpenAI call failed: {exc}"}),
            status_code=500,
            mimetype="application/json",
        )

    return func.HttpResponse(
        json.dumps({
            "question": question,
            "source_document": doc_name,
            "answer": answer,
            "document_chars": len(doc_text),
            "context_chars": len(context),
            "context_truncated": truncated,
        }),
        status_code=200,
        mimetype="application/json",
    )
