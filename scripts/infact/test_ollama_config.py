from pathlib import Path

import pytest

from analyze_all_nodes import (
    DEFAULT_EMBED_MODEL,
    configured_ollama_endpoints,
    configured_output_dir,
    ollama_url,
)


def test_ports_are_expanded_across_a_single_host() -> None:
    endpoints = configured_ollama_endpoints(
        None,
        None,
        None,
        {
            "OLLAMA_HOSTS": "localhost",
            "OLLAMA_PORTS": "11434,11435",
            "OLLAMA_MODELS": "judge-a",
            "OLLAMA_EMBEDDING_MODEL": "embed-a",
        },
    )
    assert endpoints == [
        endpoints[0].__class__("http://localhost:11434", "judge-a", "embed-a"),
        endpoints[0].__class__("http://localhost:11435", "judge-a", "embed-a"),
    ]


def test_per_endpoint_hosts_ports_and_models() -> None:
    endpoints = configured_ollama_endpoints(
        None,
        None,
        None,
        {
            "OLLAMA_HOSTS": "gpu-one,gpu-two",
            "OLLAMA_PORTS": "11434,11435",
            "OLLAMA_MODELS": "judge-a,judge-b",
        },
    )
    assert [endpoint.url for endpoint in endpoints] == ["http://gpu-one:11434", "http://gpu-two:11435"]
    assert [endpoint.model for endpoint in endpoints] == ["judge-a", "judge-b"]
    assert all(endpoint.embed_model == DEFAULT_EMBED_MODEL for endpoint in endpoints)


def test_singular_ollama_model_is_accepted() -> None:
    endpoints = configured_ollama_endpoints(
        None,
        None,
        None,
        {"OLLAMA_PORTS": "11434,11435", "OLLAMA_MODEL": "judge"},
    )
    assert [endpoint.model for endpoint in endpoints] == ["judge", "judge"]


def test_model_count_must_match_endpoint_count() -> None:
    with pytest.raises(ValueError, match="OLLAMA_MODEL"):
        configured_ollama_endpoints(
            None,
            None,
            None,
            {"OLLAMA_PORTS": "11434,11435,11436", "OLLAMA_MODELS": "judge-a,judge-b"},
        )


def test_cli_url_overrides_env_endpoint_lists() -> None:
    endpoints = configured_ollama_endpoints(
        "http://override:9999",
        "cli-model",
        "cli-embed",
        {"OLLAMA_HOSTS": "ignored", "OLLAMA_PORTS": "1,2", "OLLAMA_MODELS": "ignored"},
    )
    assert endpoints == [endpoints[0].__class__("http://override:9999", "cli-model", "cli-embed")]


def test_ollama_url_construction() -> None:
    assert ollama_url("localhost", "11434") == "http://localhost:11434"
    assert ollama_url("http://gpu.example", "11435") == "http://gpu.example:11435"
    assert ollama_url("https://gpu.example:11436", "") == "https://gpu.example:11436"


def test_output_dir_env_is_resolved_from_repo_root() -> None:
    path = configured_output_dir(None, {"OUTPUT_DIR": "outputs/custom-infact"})
    assert path.name == "custom-infact"
    assert path.parent == Path(__file__).resolve().parent.parent.parent / "outputs"


def test_output_dir_cli_overrides_env(tmp_path) -> None:
    assert configured_output_dir(tmp_path, {"OUTPUT_DIR": "outputs/ignored"}) == tmp_path


def test_endpoint_workers_draw_tasks_dynamically(monkeypatch, tmp_path) -> None:
    import argparse
    import queue
    import threading
    import time

    import analyze_all_nodes as analyzer

    used_endpoints = []
    lock = threading.Lock()

    def fake_process(task, _args, _reactors, endpoint_index, endpoint, *_resources):
        time.sleep(0.01)
        with lock:
            used_endpoints.append(endpoint.url)
        index, _total, details, detail_path = task
        return details["name"], {"node_label": details["name"], "status": "ok", "worker": endpoint_index, "index": index, "path": str(detail_path)}

    monkeypatch.setattr(analyzer, "process_node_task", fake_process)
    endpoints = [
        analyzer.OllamaEndpoint("http://one:11434", "judge", "embed"),
        analyzer.OllamaEndpoint("http://two:11435", "judge", "embed"),
    ]
    tasks = queue.Queue()
    results = queue.Queue()
    for index in range(4):
        tasks.put((index + 1, 4, {"name": f"node-{index}"}, tmp_path / f"node-{index}.json"))
    tasks.put(None)
    tasks.put(None)
    args = argparse.Namespace(output_dir=tmp_path, no_followup=True)
    stats = [{} for _ in endpoints]
    threads = [
        threading.Thread(
            target=analyzer.endpoint_worker,
            args=(index, endpoint, args, {}, tasks, results, None, stats),
        )
        for index, endpoint in enumerate(endpoints)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()

    rows = [results.get_nowait() for _ in range(4)]
    assert sorted(row[1][1]["node_label"] for row in rows) == [f"node-{index}" for index in range(4)]
    assert set(used_endpoints) == {"http://one:11434", "http://two:11435"}
