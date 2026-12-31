# ArguLex

**Evidence-grounded legal research and argument drafting with retrieval-augmented generation (RAG).**

ArguLex is an end-to-end legal AI research pilot built with Python, FastAPI, Azure AI Search, and Azure OpenAI. It helps users explore U.S. appellate opinions, inspect the underlying evidence, and develop research drafts while keeping source attribution visible.

The repository contains the cloud-ready application, a versioned public-opinion corpus, automated regression tests, and a controlled container delivery workflow.

[View CI/CD runs](https://github.com/liteshperumalla/argulex-cli/actions) · [Deployment and delivery guide](deploy/CI-CD.md)

## Problem and solution

Legal research involves finding relevant authorities, interpreting a court's reasoning, distinguishing a case's actual holding from precedent it discusses, and verifying every important citation. General-purpose language models may produce plausible but unsupported statements or fabricated citations.

ArguLex addresses this problem by retrieving relevant passages from a curated court-opinion collection **before** calling a language model. Responses are streamed alongside numbered evidence, case metadata, and links to the original opinions. The system asks the model to identify insufficient evidence rather than invent an answer. Researchers can inspect the cited passages and use the generated text as a starting point for further review.

## Key capabilities

| Capability | Implementation |
| --- | --- |
| Legal research | Natural-language questions, named-case matching, disposition-aware evidence retrieval, source cards, and citation-guided streaming answers |
| Hybrid search | Azure AI Search keyword retrieval and vector similarity, combined using reciprocal-rank fusion and explicit-phrase prioritization |
| Model flexibility | Azure OpenAI, Groq, OpenRouter, and Gemini providers with server-side configuration |
| Document intelligence | Bounded PDF extraction and Azure-powered OCR/layout analysis for public or synthetic documents |
| Language analysis | Opt-in entity and personally identifiable information (PII) detection with Azure AI Language |
| Research workspace | Save, list, retrieve, and delete research snapshots in an owner-partitioned Cosmos DB container with a 90-day retention policy |
| Safety controls | Entra ID sign-in, managed identities, Key Vault secrets, and opt-in Prompt Shields checks for user queries and retrieved evidence |
| Operations | Aggregate Application Insights telemetry, scale-to-zero hosting, weekday scheduling, and automated container build and regression testing |

The experimental Blob Storage archive is **local-development only**; it is not an authenticated hosted document-management feature.

## System architecture

```mermaid
flowchart TD
    U["Researcher"] --> A["Entra ID / Authenticated web workspace"]
    A --> API["FastAPI research API"]
    API --> Q["Query normalization and named-case matching"]
    Q --> E["Azure OpenAI embeddings"]
    E --> V["Azure AI Search vector index"]
    Q --> K["Azure AI Search keyword index"]
    V --> R["Rank fusion and evidence selection"]
    K --> R
    C["Versioned public-opinion corpus"] --> R
    R --> G["Azure AI Content Safety / Prompt Shields"]
    G -->|"Accepted evidence"| L["Configured language model"]
    G -->|"Attack or security-check failure"| B["Stop generation"]
    L --> S["Streaming answer and source citations"]
    S --> W["Research workspace"]
    W --> DB["Azure Cosmos DB"]
    A --> D["Document extraction and language review"]
    D --> DI["Document Intelligence and Azure AI Language"]
    API --> I["Application Insights metrics"]
    KV["Azure Key Vault and managed identity"] -.-> API
```

### Research pipeline

1. Match a named case or citation when possible, and embed the research question.
2. Retrieve relevant passages from the cloud vector index and keyword index.
3. Combine rankings, prioritize relevant phrases, and surface the named opinion's disposition when available.
4. Check the question and selected passages with Prompt Shields when enabled.
5. Send only the selected evidence and research question to the configured generation provider.
6. Stream the answer with numbered supporting sources. Users can review the original opinion and optionally save a research snapshot.

## Dataset and embedding model

Source: public U.S. court opinions obtained through [CourtListener](https://www.courtlistener.com/), maintained by the [Free Law Project](https://free.law/).

The current release is `us-appellate-v4-azure`.

| Measure | Current release |
| --- | ---: |
| Total opinions | 2,000 |
| Supreme Court of the United States | 1,220 |
| U.S. Court of Appeals for the Fifth Circuit | 780 |
| Indexed passages | 12,840 |
| Filing-year range in stored metadata | 1782–2025 |
| Embedding model | `text-embedding-3-small` |
| Embedding dimensions | 512 |

The corpus contains opinion text and case metadata. Azure AI Search hosts the keyword and vector indexes; the repository retains the public opinions, release manifest, and cloud index verification receipt, not the local vector database or model weights.

The dataset is a selected, static appellate research corpus, **not** a comprehensive or continuously updated database of U.S. law. It does not guarantee coverage of other jurisdictions, statutes, regulations, subsequent negative treatment, or new decisions.

## Model and retrieval stack

| Layer | Technology |
| --- | --- |
| Primary generation provider | Azure OpenAI — GPT-4.1 mini in the pilot deployment |
| Alternative generation | Groq — GPT-OSS 20B; OpenRouter and Gemini options are configurable |
| Embedding | Azure OpenAI `text-embedding-3-small`, 512 dimensions |
| Search | Azure AI Search; separate keyword and compact vector indexes |
| Orchestration | LlamaIndex Core, OpenAI-compatible SDKs, and custom retrieval logic |
| Backend | Python 3.11, FastAPI, Uvicorn, Pydantic, HTTPX |
| Frontend | HTML/CSS/JavaScript research workspace; Server-Sent Events (SSE) |

Model routes depend on configured keys, deployment names, provider availability, quotas, and cost. No local LLM or GPU is required for the hosted release. The earlier local ingestion and embedding experiments belong to the full development project, not this cloud checkout.

## Azure cloud services

| Service | Role in ArguLex |
| --- | --- |
| Azure OpenAI | Hosted generation and embeddings |
| Azure AI Search | Keyword and vector retrieval over the legal corpus |
| Azure AI Document Intelligence | OCR and PDF document extraction |
| Azure AI Language | Entity recognition and PII review |
| Azure AI Content Safety | Prompt Shields for prompt-injection screening |
| Microsoft Entra ID | Pilot authentication and identity |
| Azure Key Vault | Centralized secrets |
| Azure App Configuration | Runtime configuration, such as retrieval limits |
| Azure Blob Storage | Experimental local-only archive of public/synthetic PDFs |
| Azure Cosmos DB for NoSQL | Persist user-owned research snapshots |
| Azure Container Apps | Hosted container on the Consumption workload profile |
| Azure Application Insights | Privacy-minimized aggregate operational metrics |
| Azure Logic Apps | Weekday start/stop scheduling for the pilot |

The pilot is cost-conscious: it uses available free tiers, bounded input sizes, low concurrency, 0–1 application replicas, and a weekday 10 AM–5 PM U.S. Central operating schedule. Model inference and metered services may incur charges. Service availability, pricing, and regional support vary by subscription.

## Evaluation and quality

### Retrieval benchmark

Recorded results for the Azure embedding release at retrieval limit 5, using 16 labeled in-corpus questions and four outside-corpus questions:

| Retrieval method | Expected case retrieved | Supporting excerpt retrieved |
| --- | ---: | ---: |
| Semantic only | 15/16 | 13/16 |
| Local hybrid | 16/16 | 15/16 |
| Azure hybrid | 16/16 | 16/16 |
| Azure cloud vector + keyword hybrid | 16/16 | 16/16 |

These are **retrieval** results, not answer-accuracy or legal-correctness scores. All four outside-corpus questions returned some retrieved sources, so reliable out-of-scope detection and abstention remain important evaluation priorities. The benchmark is small and should not be interpreted as general legal-domain accuracy.

### Automated checks

The cloud CI suite includes **149 regression tests** covering retrieval, source formatting, streaming providers, document services, authentication, privacy-minimized telemetry, Cosmos DB, Prompt Shields, packaging, and guarded deployment logic.

The [verified GitHub Actions run](https://github.com/liteshperumalla/argulex-cli/actions/runs/52873543997) completed successfully. Tests run with mock service responses and no live Azure credentials; they are distinct from live end-to-end evaluation.

## Repository structure

```text
argulex-cli/
├── .github/workflows/          # Cloud CI and manual container publishing
├── backend/
│   ├── main.py                 # FastAPI application and RAG orchestration
│   ├── research.html           # Research workspace
│   ├── documents.html          # Document review workspace
│   ├── azure_embeddings.py     # Embedding client
│   ├── azure_search.py         # Keyword retrieval
│   ├── azure_vectors.py        # Cloud vector retrieval and index verification
│   ├── hybrid_search.py        # Rank fusion and optional local search
│   ├── authorities.py          # Case and citation matching
│   ├── providers.py            # Configurable model routing
│   ├── prompt_shields.py       # Prompt-injection screening
│   ├── cosmos_workspace.py     # Saved research records
│   ├── corpora/                # Versioned public-opinion release
│   ├── prepare_container.py    # Allowlisted cloud build context
│   └── test_*.py               # Automated regression tests
└── deploy/
    ├── Dockerfile
    ├── requirements-cloud.txt
    ├── ci_build.sh
    └── CI-CD.md
```

## Getting started

### Run the cloud build and tests

Prerequisites: Git, Python 3.11, and Docker with Linux AMD64 build support.

```bash
git clone https://github.com/liteshperumalla/argulex-cli.git
cd argulex-cli
bash deploy/ci_build.sh
```

The script prepares an allowlisted build context, builds the container, and runs the cloud test suite with networking disabled. Building requires network access to download dependencies. Tests do not require cloud keys.

### Connect a configured environment

Live research requires matching Azure OpenAI and Azure AI Search deployments, an authorized Entra configuration for hosted use, and the relevant service permissions. The release receipt is bound to the verified search and embedding environment; it is not a portable index or a generic Azure provisioning template.

Representative server-side settings:

| Configuration | Purpose |
| --- | --- |
| `ARGULEX_CORPUS_RELEASE` | Active verified corpus release |
| `AZURE_OPENAI_ENDPOINT` | Authorized Azure OpenAI endpoint |
| `ARGULEX_AZURE_DEPLOYMENT` | Generation deployment name |
| `ARGULEX_AZURE_EMBEDDING_DEPLOYMENT` | Compatible embedding deployment name |
| `AZURE_SEARCH_ENDPOINT` | Authorized Azure AI Search endpoint |
| `ARGULEX_VECTOR_SEARCH=azure` | Enable verified cloud vector retrieval |
| `ARGULEX_KEYWORD_SEARCH=azure` | Enable cloud keyword retrieval |
| `ARGULEX_AUTH_ENABLED=true` | Enable configured authentication |

Keep credentials out of Git and browser code. Hosted credentials are loaded server-side through the configured Key Vault integration. Resource provisioning, ingestion, and index migration remain administrative tasks.

The hosted research interface is available at `/app` for authorized pilot users.

### Main API surface

| Endpoint | Purpose |
| --- | --- |
| `GET /app` | Research UI |
| `POST /streamresponse` | Stream sourced research results |
| `GET /corpus` | Active corpus and retrieval metadata |
| `GET /guardrails/status` | Prompt Shields configuration status |
| `GET /documents` | Document review UI |
| `POST /documents/extract` | Bounded PDF extraction |
| `POST /documents/language` | Entity or PII analysis |
| `GET /workspaces`, `POST /workspaces` | List or save an authorized research snapshot |
| `GET /workspaces/{id}`, `DELETE /workspaces/{id}` | Retrieve or delete an owned snapshot |

Hosted access is subject to authentication and pilot authorization. Document processing and workspace storage require explicit public/synthetic-data consent where implemented.

## CI/CD

1. Push or open a pull request against `main` to run the cloud build and offline regression suite.
2. After review, manually dispatch **ArguLex cloud CI and delivery** with publishing enabled.
3. Publish only the tested candidate to the existing GitHub Container Registry package; use its immutable image digest.
4. Validate and promote the candidate to Azure separately during the approved maintenance window.

The workflow does not deploy to Azure automatically or store Azure credentials in GitHub Actions. See [deployment and delivery instructions](deploy/CI-CD.md).

## Security, limitations, and responsible use

- This is a research and engineering pilot, not a production legal advice or litigation prediction service.
- Use only public or synthetic material. Do not submit confidential, privileged, personally identifying client information, or sealed records.
- Review citations, source passages, court jurisdiction, and subsequent case treatment independently. Retrieval relevance does not establish that a case remains good law.
- Prompt Shields reduce prompt-injection risk but do not guarantee detection of every attack. When enabled, security-check failures stop generation; regional service availability must be verified.
- Generated text can be incomplete, inaccurate, or misleading. A qualified legal professional must review any legal work product before reliance.

### Planned improvements

- Expand curated coverage to more courts and additional legal practice areas.
- Build a larger, held-out legal QA and retrieval benchmark with answer-groundedness and abstention metrics.
- Improve citation validation, authority treatment, and temporal coverage.
- Complete controlled deployment promotion and rollback automation.
- Evaluate authorization, operational reliability, privacy safeguards, and cost before any broader pilot.

## Maintainer

**Litesh Perumalla** — [GitHub profile](https://github.com/liteshperumalla)

Built as an applied AI engineering project demonstrating legal RAG, cloud-native system design, secure integration, evaluation, and delivery automation.
