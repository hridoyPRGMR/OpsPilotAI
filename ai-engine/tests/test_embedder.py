"""Embedder handles providers that do or do not number their results."""

import asyncio
from types import SimpleNamespace

from opspilot_ai_engine.retrieval import Embedder


class FakeEmbeddings:
    def __init__(self, indexed: bool, reverse: bool = False) -> None:
        self._indexed = indexed
        self._reverse = reverse

    async def create(self, *, model: str, input: list[str]) -> SimpleNamespace:  # noqa: A002
        items = [
            SimpleNamespace(index=i if self._indexed else None, embedding=[float(len(text)), 0.0])
            for i, text in enumerate(input)
        ]
        if self._reverse:
            items.reverse()
        return SimpleNamespace(data=items)


def embed(client: FakeEmbeddings, texts: list[str]) -> list[list[float]]:
    embedder = Embedder(SimpleNamespace(embeddings=client), "m", dimensions=2, batch_size=16)  # type: ignore[arg-type]
    return asyncio.run(embedder.embed(texts))


def test_missing_index_keeps_input_order() -> None:
    # Gemini's OpenAI-compatible endpoint returns index=None for batched inputs.
    assert embed(FakeEmbeddings(indexed=False), ["a", "bb", "ccc"]) == [
        [1.0, 0.0],
        [2.0, 0.0],
        [3.0, 0.0],
    ]


def test_out_of_order_results_are_sorted_by_index() -> None:
    assert embed(FakeEmbeddings(indexed=True, reverse=True), ["a", "bb", "ccc"]) == [
        [1.0, 0.0],
        [2.0, 0.0],
        [3.0, 0.0],
    ]
