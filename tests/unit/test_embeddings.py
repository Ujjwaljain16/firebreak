import math

from firebreak.memory.embeddings import HashingEmbedder, cosine


def test_the_hashing_embedder_is_deterministic_and_unit_length() -> None:
    e = HashingEmbedder(dim=64)
    (a,) = e.embed(["GatewayCheckoutSlow payment INSERT"])
    (again,) = HashingEmbedder(dim=64).embed(["GatewayCheckoutSlow payment INSERT"])
    assert a is not None
    assert a == again  # stable across instances and processes: no salted hash()
    assert len(a) == 64
    assert math.isclose(math.sqrt(sum(x * x for x in a)), 1.0)


def test_shared_words_make_texts_closer() -> None:
    e = HashingEmbedder(dim=256)
    base, near, far = e.embed(
        [
            "GatewayCheckoutSlow payment INSERT slow",
            "GatewayCheckoutSlow payment pool wait",
            "GatewayErrorRateHigh cart store unavailable",
        ]
    )
    assert base is not None
    assert near is not None
    assert far is not None
    assert cosine(base, near) > cosine(base, far)


def test_text_without_words_has_no_embedding() -> None:
    # A zero vector has no direction: cosine distance to it is undefined, so store nothing
    assert HashingEmbedder(dim=8).embed(["", "  "]) == [None, None]
