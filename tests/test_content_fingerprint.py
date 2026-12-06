from src.core.content_fingerprint import (
    compute_articles_fingerprint,
    read_stored_fingerprint,
    read_stored_pretriage_fingerprint,
    write_stored_fingerprint,
)


def test_fingerprint_is_stable_regardless_of_article_order():
    articles_a = [{"link": "https://a"}, {"link": "https://b"}]
    articles_b = [{"link": "https://b"}, {"link": "https://a"}]

    assert compute_articles_fingerprint(articles_a) == compute_articles_fingerprint(
        articles_b
    )


def test_fingerprint_changes_when_article_set_changes():
    original = compute_articles_fingerprint([{"link": "https://a"}])
    changed = compute_articles_fingerprint(
        [{"link": "https://a"}, {"link": "https://c"}]
    )

    assert original != changed


def test_fingerprint_falls_back_to_title_when_link_missing():
    fingerprint = compute_articles_fingerprint([{"title": "Only a title"}])

    assert fingerprint == compute_articles_fingerprint([{"title": "Only a title"}])


def test_read_stored_fingerprint_returns_none_when_missing(tmp_path):
    path = tmp_path / "fingerprint"

    assert read_stored_fingerprint(str(path)) is None


def test_write_and_read_stored_fingerprint_round_trip(tmp_path):
    path = tmp_path / "fingerprint"

    write_stored_fingerprint("abc123", str(path))

    assert read_stored_fingerprint(str(path)) == "abc123"


def test_source_content_change_invalidates_fingerprint():
    from src.core.content_fingerprint import compute_articles_fingerprint

    before = [
        {"link": "https://example.test/advisory", "content": "Exploitation is unknown."}
    ]
    after = [
        {
            "link": "https://example.test/advisory",
            "content": "No evidence of exploitation.",
        }
    ]
    assert compute_articles_fingerprint(before) != compute_articles_fingerprint(after)


def test_single_line_fingerprint_is_backward_compatible(tmp_path):
    path = tmp_path / "fingerprint"
    post_fp = "a" * 64
    path.write_text(f"{post_fp}\n", encoding="utf-8")

    assert read_stored_fingerprint(str(path)) == post_fp
    assert read_stored_pretriage_fingerprint(str(path)) is None


def test_two_line_fingerprint_round_trip(tmp_path):
    path = tmp_path / "fingerprint"
    post_fp = "a" * 64
    pre_fp = "b" * 64

    write_stored_fingerprint(post_fp, str(path), pretriage_fingerprint=pre_fp)

    assert path.read_text(encoding="utf-8").splitlines() == [
        post_fp,
        f"pretriage:{pre_fp}",
    ]
    assert read_stored_fingerprint(str(path)) == post_fp
    assert read_stored_pretriage_fingerprint(str(path)) == pre_fp


def test_malformed_pretriage_line_returns_none_without_breaking_line_one(tmp_path):
    path = tmp_path / "fingerprint"
    post_fp = "c" * 64
    path.write_text(f"{post_fp}\npretriage:not-a-sha256\n", encoding="utf-8")

    assert read_stored_fingerprint(str(path)) == post_fp
    assert read_stored_pretriage_fingerprint(str(path)) is None


def test_corrupt_pretriage_on_line_one_returns_none(tmp_path):
    path = tmp_path / "fingerprint"
    path.write_text(f"pretriage:{'d' * 64}\n", encoding="utf-8")

    assert read_stored_fingerprint(str(path)) is None
    assert read_stored_pretriage_fingerprint(str(path)) is None
