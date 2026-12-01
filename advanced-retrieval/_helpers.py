"""Shared display, plotting, evaluation, and polling helpers for advanced-retrieval notebooks."""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import subprocess
import time
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean
from urllib.parse import urlparse

import matplotlib.pyplot as plt
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# ---------------------------------------------------------------------------
# General helpers
# ---------------------------------------------------------------------------

def read_titles(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip() and not line.startswith("#")]


def slugify(title: str) -> str:
    ascii_title = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", ascii_title).strip("-").lower()


def score_checklist(text: str, checklist: dict[str, str]) -> list[str]:
    return [item for item, pattern in checklist.items() if re.search(pattern, text, re.IGNORECASE)]


def print_table(rows: list[dict], columns: list[str], max_width: int = 32) -> None:
    widths = {c: min(max_width, max([len(c)] + [len(str(r.get(c, ""))) for r in rows])) for c in columns[:-1]}
    cell = lambda r, c: str(r.get(c, ""))[:max_width].ljust(widths[c]) if c in widths else str(r.get(c, ""))
    print("  ".join(c.ljust(widths.get(c, 0)) for c in columns))
    print("  ".join("-" * widths.get(c, len(c)) for c in columns))
    for row in rows:
        print("  ".join(cell(row, c) for c in columns))
    print(f"({len(rows)} rows)")


def chat_complete(
    ai_services_endpoint: str,
    deployment: str,
    credential,
    system_prompt: str,
    user_prompt: str,
    json_mode: bool = False,
) -> str:
    token = credential.get_token("https://cognitiveservices.azure.com/.default").token
    payload = {
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
    }
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    for attempt in range(3):
        response = requests.post(
            f"{ai_services_endpoint}/openai/deployments/{deployment}/chat/completions?api-version=2024-10-21",
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
            timeout=120,
        )
        if response.status_code in (429, 500, 502, 503, 504) and attempt < 2:
            time.sleep(2 * (attempt + 1))
            continue
        response.raise_for_status()
        return response.json()["choices"][0]["message"]["content"]


def write_answer(
    ai_services_endpoint: str,
    deployment: str,
    credential,
    question: str,
    chunks: list[dict],
    system_prompt: str = (
        "Answer only from the sources, in 2-4 concise sentences. "
        "If part of the question isn't covered by the sources, say 'not in sources' for that part."
    ),
    max_chunk_chars: int = 1200,
) -> str:
    sources = "\n\n".join(f"[{c.get('title', 'source')}] {c.get('chunk', '')[:max_chunk_chars]}" for c in chunks)
    return chat_complete(
        ai_services_endpoint,
        deployment,
        credential,
        system_prompt,
        f"Question: {question}\n\nSources:\n{sources}",
    )


# ---------------------------------------------------------------------------
# Dataset preparation helpers
# ---------------------------------------------------------------------------

def fetch_wikipedia_articles(titles: list[str], cache_dir: Path, user_agent: str | None = None):
    from tqdm import tqdm

    cache_dir.mkdir(parents=True, exist_ok=True)
    session = requests.Session()
    session.headers.update({
        "User-Agent": user_agent or os.environ.get("WIKI_USER_AGENT", "foundry-iq-space-demo/1.0 (Azure AI Search samples)")
    })
    session.mount("https://", HTTPAdapter(max_retries=Retry(
        total=6, backoff_factor=2, status_forcelist=[429, 503], respect_retry_after_header=True,
    )))

    articles, skipped = {}, []
    progress = tqdm(titles, desc="Fetching articles", unit="article")
    for title in progress:
        progress.set_postfix_str(title[:30])
        cache_file = cache_dir / f"{slugify(title)}.json"
        if cache_file.exists():
            articles[title] = json.loads(cache_file.read_text(encoding="utf-8"))
            continue
        response = session.get(
            "https://en.wikipedia.org/w/api.php",
            params={
                "action": "query", "format": "json", "formatversion": 2, "redirects": 1,
                "prop": "extracts|info", "explaintext": 1, "inprop": "url", "titles": title,
            },
            timeout=30,
        )
        response.raise_for_status()
        page = response.json()["query"]["pages"][0]
        if page.get("missing") or len(page.get("extract", "")) < 500:
            skipped.append(title)
            continue
        article = {"title": page["title"], "url": page["fullurl"], "text": page["extract"]}
        cache_file.write_text(json.dumps(article, ensure_ascii=False), encoding="utf-8")
        articles[title] = article
        time.sleep(1)  # stay polite to the Wikimedia API
    return articles, skipped


def upload_articles(blob_service, container_name: str, articles: list[dict], max_chars: int | None = None) -> None:
    from tqdm import tqdm

    for article in tqdm(articles, desc=f"Uploading to {container_name}", unit="blob"):
        text = article["text"] if max_chars is None else article["text"][:max_chars]
        metadata = {
            "title": unicodedata.normalize("NFKD", article["title"]).encode("ascii", "ignore").decode(),
            "source_url": article["url"],
        }
        blob_service.get_blob_client(container_name, f"{slugify(article['title'])}.txt").upload_blob(
            f"{article['title']}\n\n{text}".encode("utf-8"), overwrite=True, metadata=metadata
        )


def wait_for_indexer(indexer_client, indexer_name: str, total_items: int, poll_seconds: int = 20):
    from tqdm import tqdm

    progress = tqdm(total=total_items, desc="Indexing articles", unit="article")
    while True:
        last = indexer_client.get_indexer_status(indexer_name).last_result
        state = last.status if last else "notStarted"
        processed, failed = (last.item_count, last.failed_item_count) if last else (0, 0)
        progress.update(max(0, processed - progress.n))
        progress.set_postfix(state=state, failed=failed)
        if state not in ("inProgress", "notStarted", "reset"):
            break
        time.sleep(poll_seconds)
    progress.close()
    for error in (last.errors or [])[:5]:
        print(f"  ERROR {error.key}: {error.error_message}")
    for warning in (last.warnings or [])[:5]:
        print(f"  WARN  {warning.key}: {warning.message}")
    return last


# ---------------------------------------------------------------------------
# Microsoft Retriever 1 helpers
# ---------------------------------------------------------------------------

def print_agentic_debug(agentic) -> None:
    if agentic is None:
        print("No agentic debug info returned")
        return
    reason = getattr(agentic.termination_reason, "value", agentic.termination_reason)
    print(f"Stopped because: {reason}")
    if agentic.usage:
        print(f"Tokens used:     planning {agentic.usage.agentic_planning_tokens:,}, reasoning {agentic.usage.reasoning_tokens:,}")
    for sub in agentic.sub_queries or []:
        print(f"  subquery (iter {sub.iteration}): {sub.search}")


def show_fact_comparison(question: str, facts: dict[str, str], plain_chunks: list[dict], agentic_chunks: list[dict], answer_fn) -> None:
    plain_ans = answer_fn(question, plain_chunks)
    agentic_ans = answer_fn(question, agentic_chunks)
    plain_hits = set(score_checklist(plain_ans, facts))
    agentic_hits = set(score_checklist(agentic_ans, facts))

    rows = [
        {"Fact needed": f, "Plain hybrid": "✔" if f in plain_hits else "✘", "Retriever 1": "✔" if f in agentic_hits else "✘"}
        for f in facts
    ]
    print(f"Question: {question}\n")
    print_table(rows, ["Fact needed", "Plain hybrid", "Retriever 1"])
    print(f"\n── Plain hybrid ({len(plain_hits)}/{len(facts)}) ──\n{plain_ans}")
    print(f"\n── Retriever 1 ({len(agentic_hits)}/{len(facts)}) ──\n{agentic_ans}\n")


def planning_models(response) -> list[str]:
    return [
        record.model.model_name
        for record in response.activity or []
        if record.type == "modelQueryPlanning" and getattr(record, "model", None)
    ]


def reference_titles(response) -> set[str]:
    return {(ref.source_data or {}).get("title") for ref in response.references or []} - {None}


def show_retrieval(response, elapsed: float) -> None:
    print(f"Elapsed: {elapsed:.1f}s\n")
    print(f"  {'step':<22} {'model':<22} {'tokens in/out':<16} time")
    for record in response.activity or []:
        model = getattr(getattr(record, "model", None), "model_name", "") or "-"
        tokens = f"{record.input_tokens:,}/{record.output_tokens:,}" if getattr(record, "input_tokens", None) is not None else "-"
        elapsed_ms = f"{record.elapsed_ms} ms" if record.elapsed_ms else "-"
        print(f"  {record.type:<22} {model:<22} {tokens:<16} {elapsed_ms}")
        if record.error:
            print(f"    error: {record.error}")
    titles = sorted(reference_titles(response))
    print(f"\nEvidence from {len(titles)} articles: {', '.join(titles)}")


def run_retriever_scoreboard(questions: dict[str, dict[str, str]], paths: dict, answer_fn) -> list[dict]:
    rows = []
    print(f"{'question':<44} {'path':<10} {'secs':>5} {'facts':>6}  planners")
    for question, facts in questions.items():
        for path, runner in paths.items():
            start = time.perf_counter()
            chunks, planners = runner(question)
            secs = time.perf_counter() - start
            found = score_checklist(answer_fn(question, chunks), facts)
            rows.append({"question": question, "path": path, "secs": secs, "found": len(found), "total": len(facts)})
            label = question[:42] if path == next(iter(paths)) else ""
            print(f"{label:<44} {path:<10} {secs:>5.1f} {len(found):>3}/{len(facts):<2}  {planners}")
        print()
    return rows


def plot_retriever_scoreboard(rows: list[dict], path_names: list[str]) -> None:
    coverage = [100 * sum(r["found"] for r in rows if r["path"] == p) / sum(r["total"] for r in rows if r["path"] == p) for p in path_names]
    latency = [sum(r["secs"] for r in rows if r["path"] == p) / len({r["question"] for r in rows}) for p in path_names]
    colors = ["#9AA3B5", "#7B5BD6", "#7B5BD6", "#3B6FD8", "#D98E1C"][:len(path_names)]
    fig, (left, right) = plt.subplots(1, 2, figsize=(11.5, 3.6))
    left.bar(path_names, coverage, color=colors)
    left.set_title("Facts in the answer (all questions)")
    left.set_ylabel("%")
    left.set_ylim(0, 105)
    right.bar(path_names, latency, color=colors)
    right.set_title("Average retrieval time")
    right.set_ylabel("seconds")
    plt.tight_layout()
    plt.show()


# ---------------------------------------------------------------------------
# Topic graph helpers
# ---------------------------------------------------------------------------

def generate_topic_graph_prompts(
    search_endpoint: str,
    content_index: str,
    vector_field: str,
    knowledge_source: str,
    knowledge_base: str,
    foundry_endpoint: str,
    chat_deployment: str,
    embedding_model: str,
) -> None:
    search_service = urlparse(search_endpoint).hostname.split(".")[0]
    resource_group, subscription = "<resource-group>", "<subscription-id>"
    if shutil.which("az"):
        found = subprocess.run(
            ["az", "resource", "list", "--name", search_service,
             "--resource-type", "Microsoft.Search/searchServices", "--query", "[0].id", "-o", "tsv"],
            capture_output=True, text=True,
        ).stdout.strip()
        if found:
            parts = found.split("/")
            subscription, resource_group = parts[2], parts[4]

    print(f"Search service:   {search_service}  (RG: {resource_group}, sub: {subscription})")
    print(f"Foundry endpoint: {foundry_endpoint}  (chat: {chat_deployment}, embedding: {embedding_model})")
    if "<" in resource_group:
        print("\n⚠️ Run `az account set -s <subscription>` or replace <placeholders> below by hand.")

    print(f"""
── Prompt 1: plan and build (paste into Copilot CLI) ──
Check whether this machine is ready to build a Topic Graph. Then inspect the source index `{content_index}` \
on search service `{search_service}` (resource group `{resource_group}`, subscription `{subscription}`) and plan \
a Topic Graph build. Use key field `chunk_id`, text field `chunk`, source field `source_url`, title field `title`, \
vector field `{vector_field}`, embedding model `{embedding_model}`, and name topics with chat deployment \
`{chat_deployment}` on `{foundry_endpoint}`. Show me the approval card before changing anything.

── Prompt 2: enable retrieval (after the build is verified) ──
Turn on topic retrieval for the verified generation using knowledge source `{knowledge_source}` and knowledge \
base `{knowledge_base}` on search service `{search_service}`. Keep the stored default off.
""")


def linked_topic_index(index_client, content_index: str, vector_field: str) -> tuple[str | None, str | None]:
    idx = index_client.get_index(content_index)
    field = next(f for f in idx.fields if f.name == vector_field)
    profiles = idx.vector_search.topic_graph_profiles or []
    profile = next((p for p in profiles if p.name == field.topic_graph_profile), None)
    return field.topic_graph_profile, (profile.index_name if profile else None)


def show_evidence(question: str, evidence_fn, settings: list[str]) -> dict[str, list[dict]]:
    print(f"Question: {question}\n")
    collected = {}
    for setting in settings:
        chunks = evidence_fn(question, setting)
        collected[setting] = chunks
        titles = Counter(c["title"] for c in chunks)
        tally = ", ".join(f"{t} ×{n}" if n > 1 else t for t, n in titles.most_common())
        print(f"{setting:<9} {len(titles):>2} articles │ {tally}\n")
    return collected


def plot_source_spread(question: str, chunks_by_setting: dict[str, list[dict]]) -> None:
    """Horizontal bar chart showing how chunks cluster vs spread across articles."""
    settings = list(chunks_by_setting)
    fig, axes = plt.subplots(1, len(settings), figsize=(4.5 * len(settings), 3.6), sharex=True)
    if len(settings) == 1:
        axes = [axes]
    palette = ["#9AA3B5", "#3B6FD8", "#2E9E6A"]
    for ax, setting, color in zip(axes, settings, palette):
        counts = Counter(c["title"] for c in chunks_by_setting[setting]).most_common()
        labels = [t[:26] for t, _ in reversed(counts)]
        values = [n for _, n in reversed(counts)]
        ax.barh(labels, values, color=color)
        ax.set_title(f"topic_graph = {setting} ({len(counts)} articles)")
        ax.set_xlabel("chunks")
    fig.suptitle(question, fontsize=10)
    plt.tight_layout()
    plt.show()


def run_topic_scoreboard(checklists: dict[str, dict[str, str]], evidence_fn, settings: list[str]) -> dict:
    scores = {}
    print(f"{'question':<48} {'setting':<9} {'articles':>8}   checklist covered")
    for question, checklist in checklists.items():
        for setting in settings:
            chunks = evidence_fn(question, setting)
            hits = score_checklist(" ".join(c["chunk"] for c in chunks), checklist)
            scores[(question, setting)] = len(hits) / len(checklist)
            label = question[:46] if setting == settings[0] else ""
            print(f"{label:<48} {setting:<9} {len({c['title'] for c in chunks}):>8}   {len(hits):>2}/{len(checklist)}")
        print()
    return scores


def plot_topic_scores(scores: dict, checklists: dict, settings: list[str]) -> None:
    questions = list(checklists)
    width = 0.27
    plt.figure(figsize=(11, 3.8))
    for i, setting in enumerate(settings):
        values = [100 * scores[(q, setting)] for q in questions]
        plt.bar([x + (i - 1) * width for x in range(len(questions))], values, width, label=setting)
    plt.xticks(range(len(questions)), [q[:30] + "…" for q in questions], fontsize=8)
    plt.ylabel("checklist covered (%)")
    plt.ylim(0, 105)
    plt.legend(title="topic_graph")
    plt.tight_layout()
    plt.show()


def compare_topic_answers(question: str, checklist: dict[str, str], evidence_fn, answer_fn, settings=("none", "diverse")) -> None:
    print(f"Question: {question}\n")
    for setting in settings:
        answer = answer_fn(question, evidence_fn(question, setting))
        hits = score_checklist(answer, checklist)
        print(f"{'═' * 16} topic_graph = {setting}: {len(hits)}/{len(checklist)} items {'═' * 16}")
        print(answer)
        print(f"\n✔ {', '.join(hits) or '—'}\n")


def describe_topic_index(index_client, search_endpoint: str, search_credential, name: str, sample: int = 5) -> None:
    from azure.search.documents import SearchClient

    topic_index = index_client.get_index(name)
    print(f"Topic index '{name}' fields:")
    for field in topic_index.fields:
        dims = f"dims={field.vector_search_dimensions}" if field.vector_search_dimensions else ""
        print(f"  {field.name:<26} {str(field.type):<36} {dims}")
    results = SearchClient(search_endpoint, name, search_credential).search(search_text="*", include_total_count=True, top=sample)
    rows = list(results)
    print(f"\n{results.get_count()} rows (subject → predicate → object). Sample:")
    for doc in rows:
        print({k: v for k, v in doc.items() if not k.startswith("@") and k != "id" and v not in (None, "", [])})


def show_topic_tree(search_endpoint: str, search_credential, name: str, max_children: int = 4) -> None:
    from azure.search.documents import SearchClient

    rows = list(SearchClient(search_endpoint, name, search_credential).search(
        search_text="*",
        filter="predicate eq 'HasRootTopic' or predicate eq 'HasSubTopic'",
        select=["subject_id", "predicate", "object_id", "object_id_display_name"],
        top=1000,
    ))
    roots = [r for r in rows if r["predicate"] == "HasRootTopic"]
    children = defaultdict(list)
    for r in rows:
        if r["predicate"] == "HasSubTopic":
            children[r["subject_id"]].append(r["object_id_display_name"])
    print(f"{len(roots)} root topics, {sum(map(len, children.values()))} sub-topics. Largest first:\n")
    for root in sorted(roots, key=lambda r: -len(children[r["object_id"]])):
        subs = children[root["object_id"]]
        more = f", … (+{len(subs) - max_children})" if len(subs) > max_children else ""
        print(f"• {root['object_id_display_name']}")
        if subs:
            print(f"    └ {', '.join(subs[:max_children])}{more}")


# ---------------------------------------------------------------------------
# Entity graph helpers
# ---------------------------------------------------------------------------

def describe_ontology(ontology: dict) -> None:
    for item in ontology["@graph"]:
        name = item["@id"].split(":")[-1]
        if item["@type"] == "owl:Class":
            print(f"  class     {name:<14} {item['rdfs:comment']}")
        else:
            domain = item["rdfs:domain"]["@id"].split(":")[-1]
            range_ = item["rdfs:range"]["@id"].split(":")[-1]
            print(f"  relation  {name:<14} {domain} → {range_}")


def ontology_classes(ontology: dict) -> list[str]:
    return [i["@id"].split(":")[-1] for i in ontology["@graph"] if i["@type"] == "owl:Class"]


def extract_triples_local(ai_services_endpoint: str, deployment: str, credential, text: str, ontology: dict) -> list[dict]:
    prompt = (
        "Extract knowledge-graph triples from the text. Use ONLY the classes and relationships in this ontology; "
        'ignore facts that do not fit it. Return JSON: {"triples": [{"subject", "subjectType", "predicate", '
        '"object", "objectType"}]}.\n\nOntology:\n' + json.dumps(ontology["@graph"]) + "\n\nText:\n" + text
    )
    raw = chat_complete(ai_services_endpoint, deployment, credential, "You extract ontology-constrained triples.", prompt, json_mode=True)
    return json.loads(raw)["triples"]


def wait_for_ks_sync(index_client, ks_name: str, not_before: float, poll_seconds: int = 30):
    while True:
        status = index_client.get_knowledge_source_status(ks_name)
        current, last = status.current_synchronization_state, status.last_synchronization_state
        if current:
            print(f"{time.strftime('%H:%M:%S')}  running: {current.items_updates_processed} processed, {current.items_updates_failed} failed")
            for error in (current.errors or [])[:3]:
                print(f"    error: {error}")
        elif last and last.end_time and last.end_time.timestamp() >= not_before:
            print(f"{time.strftime('%H:%M:%S')}  finished: {last.items_updates_processed} processed, {last.items_updates_failed} failed")
            if last.graph_statistics:
                print(f"Relationships (triples) written: {last.graph_statistics.triples_written}")
            return status
        else:
            print(f"{time.strftime('%H:%M:%S')}  waiting for synchronization to start…")
        time.sleep(poll_seconds)


def apply_ontology(index_client, indexer_client, ks_name: str, ks_builder, ontology: dict, ontology_name: str):
    if ks_name in {ks.name for ks in index_client.list_knowledge_sources()}:
        assert not index_client.get_knowledge_source_status(ks_name).current_synchronization_state, \
            "A synchronization is still running; wait for it to finish before changing the ontology."
    started = time.time()
    index_client.create_or_update_knowledge_source(ks_builder(ontology, ontology_name))
    print(f"Knowledge source '{ks_name}' updated with ontology '{ontology_name}'")
    time.sleep(120)
    if not index_client.get_knowledge_source_status(ks_name).current_synchronization_state:
        indexer = dict(index_client.get_knowledge_source(ks_name).azure_blob_parameters.created_resources or {}).get("indexer")
        if indexer:
            indexer_client.run_indexer(indexer)
            print(f"Triggered generated indexer '{indexer}'")
    return wait_for_ks_sync(index_client, ks_name, started)


def load_graph(gql_fn, ontology: dict):
    import networkx as nx

    graph = nx.DiGraph()
    for label in ontology_classes(ontology):
        for row in gql_fn(f"MATCH (n:{label}) RETURN n.name AS name LIMIT 2000"):
            graph.add_node(row["name"], label=label)
    for label in ontology_classes(ontology):
        for row in gql_fn(f"MATCH (a:{label})-[r]->(b) RETURN a.name AS source, r.predicate AS predicate, b.name AS target LIMIT 5000"):
            graph.add_edge(row["source"], row["target"], predicate=row["predicate"])
    return graph


def summarize_graph(graph) -> None:
    print(f"Entities: {graph.number_of_nodes()}, relationships: {graph.number_of_edges()}")
    print("Entities per class:    ", dict(Counter(d.get("label", "?") for _, d in graph.nodes(data=True))))
    print("Relationships per type:", dict(Counter(d["predicate"] for *_, d in graph.edges(data=True))))


GRAPH_COLORS = {
    "Astronaut": "#4c9be8", "Mission": "#f2a541", "Agency": "#7bc47f",
    "LaunchSite": "#d95f5f", "Place": "#a37acc", "Spacecraft": "#8c8c8c",
}


def draw_graph(graph, title: str, center: str | None = None, radius: int = 2) -> None:
    import networkx as nx

    if center:
        match = next((n for n in graph if center.lower() in n.lower()), None)
        if match is None:
            print(f"No node matching '{center}'")
            return
        graph = nx.ego_graph(graph.to_undirected(as_view=True), match, radius=radius).copy()
    plt.figure(figsize=(13, 8.5))
    layout = nx.spring_layout(graph, k=0.6, seed=7)
    colors = [GRAPH_COLORS.get(graph.nodes[n].get("label"), "#cccccc") for n in graph]
    nx.draw_networkx(graph, layout, node_color=colors, node_size=500, font_size=7, arrows=True, edge_color="#bbbbbb")
    nx.draw_networkx_edge_labels(graph, layout, edge_labels=nx.get_edge_attributes(graph, "predicate"), font_size=6)
    plt.legend(handles=[plt.Line2D([], [], marker="o", ls="", color=c, label=l) for l, c in GRAPH_COLORS.items()], loc="lower left")
    plt.title(title)
    plt.axis("off")
    plt.show()


def decode_parent_id(parent_id: str) -> str:
    return base64.urlsafe_b64decode(parent_id[:-1] + "=" * int(parent_id[-1])).decode()


def article_title_map(subset_path: Path) -> dict[str, str]:
    return {slugify(t): t for t in read_titles(subset_path)}


def article_title(blob_url: str, title_map: dict[str, str]) -> str:
    slug = blob_url.rstrip("/").split("/")[-1].removesuffix(".txt")
    return title_map.get(slug, slug)


def source_articles(row, title_map: dict[str, str]) -> list[str]:
    evidence = (row.provenance or {}).get("evidence", [])
    return sorted({article_title(decode_parent_id(e["parentId"]), title_map) for e in evidence if e.get("parentId")})


def graph_searches(response) -> list:
    return [r.graph_search_arguments for r in response.activity or [] if getattr(r, "graph_search_arguments", None)]


def graph_rows(response) -> tuple[list[str], list[dict]]:
    for ref in response.references or []:
        data = ref.source_data or {}
        if "rows" in data:
            return data.get("columns", []), data["rows"]
    return [], []


def print_traversed_paths(rows: list[dict], limit: int = 10) -> None:
    """Print each traversed multi-hop path in readable arrow notation."""
    for row in rows[:limit]:
        print(f"  {row['astronaut']} —crewOf→ {row['mission']} —launchedFrom→ {row['site']} —locatedIn→ {row['place']}")
    if len(rows) > limit:
        print(f"  … (+{len(rows) - limit} more rows)")


def show_graph_answer(response) -> None:
    for record in response.activity or []:
        elapsed = f"{record.elapsed_ms} ms" if record.elapsed_ms else ""
        print(f"  {record.type:<22} {elapsed}")
    for search in graph_searches(response):
        print(f"\nGenerated GQL ({search.outcome}):\n  {search.gql}")
    columns, rows = graph_rows(response)
    text = response.response[0].content[0].text
    if text.lstrip().startswith("["):
        print("\nGraph rows returned:")
        print_table(rows, columns) if rows else print("  (none)")
    else:
        print(f"\nAnswer:\n{text}")


def show_graph_references(response, title_map: dict[str, str], limit: int = 6) -> None:
    _, rows = graph_rows(response)
    names = {str(v) for r in rows for v in r.values()}
    passages = [ref.source_data for ref in response.references or [] if (ref.source_data or {}).get("snippet")]
    print(f"Graph result: {len(rows)} rows. Supporting passages ({len(passages)}):\n")
    for data in passages[:limit]:
        sentences = re.split(r"(?<=[.!?])\s+", " ".join(data["snippet"].split()))
        best = max(sentences, key=lambda s: sum(n in s for n in names))[:260]
        print(f"- {article_title(data['blob_url'], title_map)}\n  \"{best}\"")


def compare_graph_answers(answers: dict) -> None:
    for label, response in answers.items():
        print(f"{'=' * 22} {label} {'=' * 22}")
        searches = graph_searches(response)
        for search in searches:
            print(f"Generated GQL ({search.outcome}):\n  {search.gql}")
        if not searches:
            print("Generated GQL: none")
        print(f"\nAnswer:\n{response.response[0].content[0].text}\n")


# ---------------------------------------------------------------------------
# Agent comparison helpers
# ---------------------------------------------------------------------------

def judge_answer(
    ai_services_endpoint: str,
    deployment: str,
    credential,
    question: str,
    reference: str,
    answer: str,
) -> dict:
    prompt = (
        f"Question: {question}\nReference answer: {reference}\n\nCandidate answer:\n{answer}\n\n"
        "Grade the candidate against the reference and your own knowledge.\n"
        "- score: integer 0-100 for completeness and accuracy (penalize wrong claims).\n"
        "- correct: count of distinct correct facts/items relevant to the question.\n"
        "- wrong: count of incorrect claims.\n"
        '- reason: one short sentence.\n'
        'Return JSON: {"score": n, "correct": n, "wrong": n, "reason": "..."}.'
    )
    raw = chat_complete(ai_services_endpoint, deployment, credential, "You are a strict, fair evaluation judge.", prompt, json_mode=True)
    return json.loads(raw)


def run_agent_matrix(questions: dict[str, tuple[str, str]], layers: list[str], ask_fn, judge_fn, runs: int = 2) -> list[dict]:
    results = []
    for archetype, (question, reference) in questions.items():
        for layer in layers:
            for _ in range(runs):
                for attempt in range(3):
                    try:
                        run = ask_fn(layer, question)
                        break
                    except Exception as exc:
                        if attempt == 2:
                            raise
                        print(f"    retrying {archetype} / {layer} after error: {exc}")
                        time.sleep(2)
                grade = judge_fn(question, reference, run["answer"])
                results.append({**run, **grade, "layer": layer, "archetype": archetype})
            print(f"  done: {archetype:<16} layer {layer}")
    return results


def print_agent_matrix(results: list[dict], archetypes: list[str], layers: list[str]) -> None:
    print(f"\n{'archetype':<16} {'layer':<12} {'score':>6} {'correct':>8} {'wrong':>6} {'secs':>6}")
    for archetype in archetypes:
        for layer in layers:
            runs = [r for r in results if r["archetype"] == archetype and r["layer"] == layer]
            label = archetype if layer == layers[0] else ""
            print(
                f"{label:<16} {layer:<12} {mean(r['score'] for r in runs):>5.0f}% "
                f"{mean(r['correct'] for r in runs):>8.1f} {mean(r['wrong'] for r in runs):>6.1f} "
                f"{mean(r['secs'] for r in runs):>5.0f}s"
            )
        print()


def plot_agent_heatmap(results: list[dict], archetypes: list[str], layers: list[str]) -> None:
    """4x4 heatmap of quality score + average latency bar chart."""
    matrix = [
        [mean(r["score"] for r in results if r["archetype"] == a and r["layer"] == l) for l in layers]
        for a in archetypes
    ]
    avg_secs = [mean(r["secs"] for r in results if r["layer"] == l) for l in layers]

    fig, (ax_map, ax_lat) = plt.subplots(1, 2, figsize=(12.5, 4.2), gridspec_kw={"width_ratios": [2.2, 1]})
    im = ax_map.imshow(matrix, cmap="YlGn", vmin=0, vmax=100, aspect="auto")
    ax_map.set_xticks(range(len(layers)), layers, fontsize=9)
    ax_map.set_yticks(range(len(archetypes)), archetypes, fontsize=9)
    ax_map.set_title("Answer quality score by question archetype (0–100)")
    for i in range(len(archetypes)):
        for j in range(len(layers)):
            val = matrix[i][j]
            ax_map.text(j, i, f"{val:.0f}", ha="center", va="center",
                        color="white" if val >= 65 else "black", fontweight="bold", fontsize=10)
    fig.colorbar(im, ax=ax_map, fraction=0.04, pad=0.03)

    colors = ["#9AA3B5", "#7B5BD6", "#3B6FD8", "#2E9E6A"][:len(layers)]
    ax_lat.bar(layers, avg_secs, color=colors)
    ax_lat.set_title("Average latency per answer")
    ax_lat.set_ylabel("seconds")
    ax_lat.tick_params(axis="x", labelsize=8)
    plt.tight_layout()
    plt.show()
