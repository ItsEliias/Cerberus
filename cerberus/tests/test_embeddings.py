"""Tests for embeddings.py"""
from unittest.mock import MagicMock, patch
from src.embeddings import EmbeddingClient


class TestEmbeddingClient:
    _MOCK_RESPONSE = {
        "data": [{"embedding": [0.1], "index": 0}],
    }

    def _make_mock_resp(self):
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = self._MOCK_RESPONSE
        resp.raise_for_status = MagicMock()
        return resp

    @patch("src.embeddings.httpx.Client")
    def test_bearer_header_sent_when_api_key_set(self, mock_httpx):
        """
        Test that the EmbeddingClient sends the Authorization header with the correct value when api_key is set.
        """
        mock_httpx.return_value.post.return_value = self._make_mock_resp()

        client = EmbeddingClient(
            url="http://test:11434/v1/embeddings",
            model="all-minilm:l6-v2",
            api_key="secret-key",
        )
        client.encode(["x"])

        headers = mock_httpx.return_value.post.call_args.kwargs["headers"]
        assert headers.get("Authorization") == "Bearer secret-key"

    @patch("src.embeddings.httpx.Client")
    def test_no_bearer_header_when_api_key_none(self, mock_httpx):
        """
        Test that the EmbeddingClient does not send the Authorization header when api_key is None.
        """
        mock_httpx.return_value.post.return_value = self._make_mock_resp()

        client = EmbeddingClient(url="http://test:11434/v1/embeddings")
        client.encode(["x"])

        headers = mock_httpx.return_value.post.call_args.kwargs["headers"]
        assert "Authorization" not in headers


def test_saved_endpoint_is_not_sent_the_key_of_another_host(monkeypatch):
    from src import embeddings

    monkeypatch.setattr(embeddings, "_http_embed_down", True)  # skip the network probe
    monkeypatch.setattr(embeddings, "FastEmbedClient", MagicMock())
    monkeypatch.setenv("EMBEDDING_MODEL", "m")

    def key_after(saved, env_url="https://embed.example/v1/embeddings"):
        monkeypatch.setenv("EMBEDDING_URL", env_url)
        monkeypatch.setenv("EMBEDDING_API_KEY", "sk-env")
        monkeypatch.setattr(embeddings, "_load_persisted_endpoint", lambda: saved)
        embeddings.get_embedding_client()
        return embeddings.EmbeddingClient().api_key

    assert key_after({"url": "http://192.168.1.9:8000/v1/embeddings"}) is None
    assert key_after({"url": "http://embed.example/v1/embeddings"}) is None  # https to http
    assert key_after({"url": "https://embed.example/v2/embeddings"}) == "sk-env"
    assert key_after({"url": "http://localhost:8000/v1"}, env_url="") == "sk-env"  # key only, no URL beside it
