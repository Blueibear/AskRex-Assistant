"""US-123 upload ownership, context eligibility, and provenance tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from rex import file_transactions
from rex.context.source_policy import ContextSourcePolicyStore
from rex.knowledge_base import KnowledgeBase


def _kb(tmp_path) -> KnowledgeBase:
    return KnowledgeBase(
        docs_path=tmp_path / "docs.json",
        index_path=tmp_path / "index.json",
        source_policy_store=ContextSourcePolicyStore(tmp_path / "source-policy"),
    )


def test_next_upload_policy_transaction_discards_abandoned_stages(tmp_path) -> None:
    kb = _kb(tmp_path)
    doc = kb.ingest_text(
        "marigold fixture",
        "Example",
        owner_user_id="user1",
        audience_scope="private",
        context_enabled=False,
    )
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, sys\n"
            "from pathlib import Path\n"
            "from rex import file_transactions\n"
            "from rex.context.source_policy import ContextSourcePolicyStore\n"
            "from rex.knowledge_base import KnowledgeBase\n"
            "root = Path(sys.argv[1])\n"
            "store = ContextSourcePolicyStore(root / 'source-policy')\n"
            "kb = KnowledgeBase(root / 'docs.json', root / 'index.json', source_policy_store=store)\n"
            "file_transactions.os.replace = lambda *_: os._exit(17)\n"
            "kb.assign_document_policy(sys.argv[2], owner_user_id='user1', actor_user_id='user1', "
            "audience_scope='household', context_enabled=True)\n",
            os.fspath(tmp_path),
            doc.doc_id,
        ],
        check=False,
        timeout=15,
    )
    assert result.returncode == 17
    stages = list((tmp_path / "source-policy").glob("*/context/.source_policy.json.*.tmp"))
    assert len(stages) == 3
    assert {stage.parent.parent.name for stage in stages} == {"user1", "household"}

    reopened = _kb(tmp_path)
    assert reopened.get_document_for_user(doc.doc_id, requester_user_id="user2") is None
    reopened.assign_document_policy(
        doc.doc_id,
        owner_user_id="user1",
        actor_user_id="user1",
        audience_scope="private",
        context_enabled=False,
    )

    assert all(not stage.exists() for stage in stages)
    assert reopened.get_document_for_user(doc.doc_id, requester_user_id="user1") is not None
    assert reopened.get_document_for_user(doc.doc_id, requester_user_id="user2") is None


def test_context_disabled_upload_is_explicit_query_only(tmp_path) -> None:
    kb = _kb(tmp_path)
    kb.ingest_text(
        "secret recipe",
        title="Recipe",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=False,
    )
    assert kb.search_for_user("recipe", requester_user_id="james", context_only=True) == []
    assert [
        doc.title
        for doc in kb.search_for_user("recipe", requester_user_id="james", context_only=False)
    ] == ["Recipe"]


def test_private_upload_never_crosses_users_even_for_explicit_search(tmp_path) -> None:
    kb = _kb(tmp_path)
    kb.ingest_text(
        "private tax notes",
        title="Taxes",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )

    assert kb.search_for_user("tax", requester_user_id="cole", context_only=True) == []
    assert kb.search_for_user("tax", requester_user_id="cole", context_only=False) == []


def test_household_upload_is_visible_to_other_user_when_context_enabled(tmp_path) -> None:
    kb = _kb(tmp_path)
    kb.ingest_text(
        "household warranty details",
        title="Warranty",
        owner_user_id="james",
        audience_scope="household",
        context_enabled=True,
    )

    results = kb.search_for_user("warranty", requester_user_id="cole", context_only=True)
    assert [doc.title for doc in results] == ["Warranty"]


def test_legacy_unscoped_document_never_enters_background_context(tmp_path) -> None:
    docs_path = tmp_path / "docs.json"
    index_path = tmp_path / "index.json"
    docs_path.write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "doc_id": "doc_legacy",
                        "title": "Legacy Notes",
                        "content": "legacy private material",
                        "source_path": None,
                        "tags": [],
                        "created_at": "2026-01-01T00:00:00Z",
                        "word_count": 3,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    kb = KnowledgeBase(docs_path=docs_path, index_path=index_path)

    legacy = kb.get_document("doc_legacy")
    assert legacy is not None
    assert legacy.audience_scope == "legacy_unassigned"
    assert legacy.context_enabled is False
    assert kb.search_for_user("legacy", requester_user_id="james", context_only=True) == []
    assert kb.search_for_user("legacy", requester_user_id="james", context_only=False) == []


def test_partial_new_upload_policy_is_rejected(tmp_path) -> None:
    kb = _kb(tmp_path)

    with pytest.raises(ValueError, match="audience_scope.*context_enabled"):
        kb.ingest_text("partial", title="Partial", owner_user_id="james")


def test_owner_can_assign_policy_to_legacy_document(tmp_path) -> None:
    kb = _kb(tmp_path)
    legacy = kb.ingest_text("claim me", title="Legacy")
    before = legacy.policy_revision

    updated = kb.assign_document_policy(
        legacy.doc_id,
        owner_user_id="james",
        actor_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )

    assert updated.owner_user_id == "james"
    assert updated.context_enabled is True
    assert updated.policy_revision != before
    assert [
        doc.title
        for doc in kb.search_for_user("claim", requester_user_id="james", context_only=True)
    ] == ["Legacy"]


def test_other_user_cannot_assign_or_reassign_document_policy(tmp_path) -> None:
    kb = _kb(tmp_path)
    doc = kb.ingest_text(
        "owned data",
        title="Owned",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )

    with pytest.raises(PermissionError, match="owner authorization required"):
        kb.assign_document_policy(
            doc.doc_id,
            owner_user_id="james",
            actor_user_id="cole",
            audience_scope="household",
            context_enabled=True,
        )


def test_upload_policy_updates_canonical_source_revision(tmp_path) -> None:
    policy_store = ContextSourcePolicyStore(tmp_path / "source-policy")
    kb = KnowledgeBase(
        docs_path=tmp_path / "docs.json",
        index_path=tmp_path / "index.json",
        source_policy_store=policy_store,
    )
    before = policy_store.revision_for_user("james")
    doc = kb.ingest_text(
        "contextual notes",
        title="Notes",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )
    after_ingest = policy_store.revision_for_user("james")

    assert after_ingest != before
    assert doc.policy_revision

    updated = kb.assign_document_policy(
        doc.doc_id,
        owner_user_id="james",
        actor_user_id="james",
        audience_scope="private",
        context_enabled=False,
    )
    after_disable = policy_store.revision_for_user("james")

    assert after_disable != after_ingest
    assert updated.policy_revision != doc.policy_revision
    assert kb.search_for_user("contextual", requester_user_id="james", context_only=True) == []


def test_context_results_carry_stable_upload_source_ids(tmp_path) -> None:
    kb = _kb(tmp_path)
    doc = kb.ingest_text(
        "project launch notes",
        title="Launch",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )

    results = kb.search_for_user("launch", requester_user_id="james", context_only=True)
    assert len(results) == 1
    assert results[0].source_id == f"upload:{doc.doc_id}"


def test_context_builder_formats_upload_provenance_without_credentials(tmp_path) -> None:
    from rex.context.builder import ContextBuilder

    kb = _kb(tmp_path)
    doc = kb.ingest_text(
        "meeting moved to Thursday",
        title="Schedule Notes",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )
    builder = ContextBuilder(settings=object(), history=[], user_id="james")

    rendered = builder.format_context_documents(
        kb.search_for_user("meeting", requester_user_id="james", context_only=True)
    )

    assert f"upload:{doc.doc_id}" in rendered
    assert "Schedule Notes" in rendered
    assert "meeting moved to Thursday" in rendered
    assert "policy_revision" not in rendered


def test_legacy_migration_persists_fail_closed_policy_fields(tmp_path) -> None:
    docs_path = tmp_path / "docs.json"
    index_path = tmp_path / "index.json"
    docs_path.write_text(
        json.dumps(
            {
                "documents": [
                    {
                        "doc_id": "doc_old",
                        "title": "Old",
                        "content": "legacy content",
                        "source_path": None,
                        "tags": [],
                        "created_at": "2026-01-01T00:00:00Z",
                        "word_count": 2,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    KnowledgeBase(docs_path=docs_path, index_path=index_path)
    saved = json.loads(docs_path.read_text(encoding="utf-8"))["documents"][0]
    assert saved["owner_user_id"] is None
    assert saved["audience_scope"] == "legacy_unassigned"
    assert saved["context_enabled"] is False


def test_list_documents_for_user_filters_before_returning_metadata(tmp_path) -> None:
    kb = _kb(tmp_path)
    kb.ingest_text(
        "private one",
        title="James Private",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )
    kb.ingest_text(
        "shared one",
        title="House Shared",
        owner_user_id="james",
        audience_scope="household",
        context_enabled=True,
    )
    kb.ingest_text("legacy one", title="Legacy")

    james_titles = {doc.title for doc in kb.list_documents_for_user("james")}
    cole_titles = {doc.title for doc in kb.list_documents_for_user("cole")}

    assert james_titles == {"James Private", "House Shared"}
    assert cole_titles == {"House Shared"}


def test_memories_bridge_lists_only_safe_document_metadata(tmp_path) -> None:
    import importlib

    from rex.knowledge_base import set_knowledge_base

    kb = _kb(tmp_path)
    doc = kb.ingest_text(
        "do not expose this content in metadata",
        title="Private Upload",
        source_path="C:/private/secret.txt",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )
    bridge = importlib.import_module("rex_memories_bridge")
    set_knowledge_base(kb)
    try:
        result = bridge._handle_documents_list("james")
    finally:
        set_knowledge_base(None)

    assert result["ok"] is True
    assert len(result["documents"]) == 1
    metadata = result["documents"][0]
    assert metadata["id"] == doc.doc_id
    assert metadata["sourceId"] == doc.source_id
    assert metadata["title"] == "Private Upload"
    assert metadata["audienceScope"] == "private"
    assert metadata["contextEnabled"] is True
    assert "content" not in metadata
    assert "source_path" not in metadata
    assert "sourcePath" not in metadata
    assert "C:/private/secret.txt" not in repr(metadata)


def test_memories_bridge_cannot_change_another_users_upload_policy(tmp_path) -> None:
    import importlib

    from rex.knowledge_base import set_knowledge_base

    kb = _kb(tmp_path)
    doc = kb.ingest_text(
        "owned by james",
        title="Owned Upload",
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )
    bridge = importlib.import_module("rex_memories_bridge")
    set_knowledge_base(kb)
    try:
        with pytest.raises(PermissionError, match="owner authorization required"):
            bridge._handle_document_policy(
                "cole",
                doc.doc_id,
                {"audience_scope": "household", "context_enabled": True},
            )
    finally:
        set_knowledge_base(None)


def test_deleting_scoped_upload_invalidates_context_revision(tmp_path) -> None:
    policy_store = ContextSourcePolicyStore(tmp_path / "source-policy")
    kb = KnowledgeBase(
        docs_path=tmp_path / "docs.json",
        index_path=tmp_path / "index.json",
        source_policy_store=policy_store,
    )
    doc = kb.ingest_text(
        "temporary shared context",
        title="Temporary",
        owner_user_id="user1",
        audience_scope="household",
        context_enabled=True,
    )
    reader_before = policy_store.revision_for_user("user2")
    warm = KnowledgeBase(kb.docs_path, kb.index_path, source_policy_store=policy_store)

    assert kb.delete_document(doc.doc_id, requester_user_id="user1") is True

    assert policy_store.revision_for_user("user2") != reader_before
    assert policy_store.get(doc.source_id, subject_user_id="user2") is None
    assert warm.get_document_for_user(doc.doc_id, requester_user_id="user2") is None
    assert warm.get_document_for_user(doc.doc_id, requester_user_id="user1") is None
    assert not policy_store.is_context_eligible(
        doc.source_id,
        subject_user_id="user1",
        requester_user_id="user2",
    )


def test_ingest_with_open_store_preserves_newer_upload_policy(tmp_path) -> None:
    source_store = ContextSourcePolicyStore(tmp_path / "sources")
    docs_path, index_path = tmp_path / "docs.json", tmp_path / "index.json"
    first = KnowledgeBase(docs_path, index_path, source_policy_store=source_store)
    doc = first.ingest_text(
        "synthetic fixture",
        "Shared fixture",
        owner_user_id="user1",
        audience_scope="household",
        context_enabled=True,
    )
    second = KnowledgeBase(docs_path, index_path, source_policy_store=source_store)

    saved = first.assign_document_policy(
        doc.doc_id,
        owner_user_id="user1",
        actor_user_id="user1",
        audience_scope="private",
        context_enabled=False,
    )
    unrelated = second.ingest_text("unrelated fixture", "Unrelated")

    reopened = KnowledgeBase(docs_path, index_path, source_policy_store=source_store)
    assert reopened.get_document_for_user(doc.doc_id, requester_user_id="user1") == saved
    assert reopened.get_document_for_user(doc.doc_id, requester_user_id="user2") is None
    assert reopened.get_document(unrelated.doc_id) == unrelated


def test_owner_can_recover_upload_with_missing_source_policy(tmp_path) -> None:
    kb = _kb(tmp_path)
    doc = kb.ingest_text(
        "synthetic recovery marker",
        "Recovery fixture",
        owner_user_id="user1",
        audience_scope="household",
        context_enabled=True,
    )
    reopened = _kb(tmp_path)
    store = kb._source_policy_store
    assert store is not None
    store.remove_upload_policy(doc.source_id, "user1")

    for reader in (kb, reopened, _kb(tmp_path)):
        visible = reader.get_document_for_user(doc.doc_id, requester_user_id="user1")
        assert visible is not None
        assert visible.audience_scope == "private"
        assert not visible.context_enabled
        assert reader.list_documents_for_user("user1") == [visible]
        assert reader.search_for_user(
            "recovery marker", requester_user_id="user1", context_only=False
        ) == [visible]
        assert reader.list_documents_for_user("user1", context_only=True) == []
        assert reader.list_documents_for_user("user2") == []

    with pytest.raises(PermissionError):
        reopened.assign_document_policy(
            doc.doc_id,
            owner_user_id="user2",
            actor_user_id="user2",
            audience_scope="household",
            context_enabled=True,
        )
    with pytest.raises(PermissionError):
        reopened.assign_document_policy(
            doc.doc_id,
            owner_user_id="user1",
            actor_user_id="user1",
            audience_scope=None,
            context_enabled=True,
        )
    reopened.assign_document_policy(
        doc.doc_id,
        owner_user_id="user1",
        actor_user_id="user1",
        audience_scope="private",
        context_enabled=True,
    )
    assert kb.list_documents_for_user("user1", context_only=True)
    assert kb.list_documents_for_user("user2") == []
    assert reopened.delete_document(doc.doc_id, requester_user_id="user1")
    assert kb.list_documents_for_user("user1") == []


def test_legacy_compatibility_apis_cannot_expose_scoped_upload(tmp_path) -> None:
    kb = _kb(tmp_path)
    source = tmp_path / "private.txt"
    source.write_text("changed private content", encoding="utf-8")
    doc = kb.ingest_text(
        "private compatibility secret",
        title="Scoped",
        source_path=str(source),
        owner_user_id="james",
        audience_scope="private",
        context_enabled=True,
    )

    assert kb.get_document(doc.doc_id) is None
    assert kb.list_documents() == []
    assert kb.get_citations("compatibility") == []
    assert kb.refresh_document(doc.doc_id) is None
    assert kb.delete_document(doc.doc_id) is False
    owned = kb.get_document_for_user(doc.doc_id, requester_user_id="james")
    assert owned is not None and owned.content == "private compatibility secret"
    assert kb.get_document_for_user(doc.doc_id, requester_user_id="cole") is None


def test_legacy_reader_stops_exposing_a_promoted_private_document(tmp_path) -> None:
    writer = _kb(tmp_path)
    doc = writer.ingest_text("synthetic promotion marker", "Legacy", tags=["old-tag"])
    reader = _kb(tmp_path)
    assert reader.get_document(doc.doc_id) == doc
    assert reader.search("promotion marker") == [doc]

    writer.assign_document_policy(
        doc.doc_id,
        owner_user_id="user1",
        actor_user_id="user1",
        audience_scope="private",
        context_enabled=False,
    )

    assert reader.get_document(doc.doc_id) is None
    assert reader.search("promotion marker") == []
    assert reader.get_citations("promotion marker") == []
    assert reader.list_documents() == []
    assert reader.list_tags() == []
    assert len(reader) == 0
    assert reader.get_document_for_user(doc.doc_id, requester_user_id="user1") is not None
    assert reader.get_document_for_user(doc.doc_id, requester_user_id="user2") is None


@pytest.mark.parametrize("failed_file", ["docs.json", "source_policy.json"])
def test_failed_owned_ingest_does_not_publish_either_copy(tmp_path, monkeypatch, failed_file):
    kb = _kb(tmp_path)
    original = kb.ingest_text("original document", "Original")
    store = kb._source_policy_store
    assert store is not None
    original_replace = file_transactions.os.replace
    failed = False

    def fail_once(source, destination):
        nonlocal failed
        if not failed and destination.name == failed_file:
            failed = True
            raise OSError("synthetic replacement failure")
        original_replace(source, destination)

    monkeypatch.setattr(file_transactions.os, "replace", fail_once)
    with pytest.raises(OSError, match="synthetic replacement failure"):
        kb.ingest_text(
            "synthetic new upload",
            "New upload",
            owner_user_id="user1",
            audience_scope="household",
            context_enabled=True,
        )

    assert failed
    assert store.list_for_user("user1") == store.list_for_user("user2") == ()
    for reader in (kb, _kb(tmp_path)):
        assert reader.list_documents_for_user("user1") == []
        assert reader.list_documents_for_user("user2") == []
        assert reader.list_documents() == [original]


def test_owner_can_search_ingest_interrupted_after_document_write(tmp_path, monkeypatch):
    class Interrupted(BaseException):
        pass

    kb = _kb(tmp_path)
    kb.ingest_text("original document", "Original")
    original_replace = file_transactions.os.replace

    def stop_after_document(source, destination):
        original_replace(source, destination)
        if destination == kb.docs_path:
            raise Interrupted

    monkeypatch.setattr(file_transactions.os, "replace", stop_after_document)
    with pytest.raises(Interrupted):
        kb.ingest_text(
            "marigold fixture cedar",
            "New upload",
            owner_user_id="user1",
            audience_scope="household",
            context_enabled=True,
        )

    reopened = _kb(tmp_path)
    matches = reopened.search_for_user(
        "marigold cedar", requester_user_id="user1", context_only=False
    )
    assert len(matches) == 1
    assert matches[0].audience_scope == "private"
    assert not matches[0].context_enabled
    assert reopened.list_documents_for_user("user1", context_only=True) == []
    assert reopened.list_documents_for_user("user2") == []
