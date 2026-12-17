"""Agent package import must not queue template field extraction.

Package files come from a third party, so ``create_template_record(...,
skip_extract=True)`` (used by the import) creates an active template without
sending the file to the LibreOffice / PDF parsers. Regular uploads keep the
existing behaviour. No database or honker worker is used.
"""

from types import SimpleNamespace

import pytest

from docy.utils.enums import DocumentTemplateStatusEnum, FileExtEnum


@pytest.fixture
def template_manager(monkeypatch):
    from docy.services.template import manager as M

    env = SimpleNamespace(created=[], queued=[], audits=[])

    class FakeDao:
        async def create_model(self, db, schema, flush=False, commit=False):
            env.created.append(schema)
            return SimpleNamespace(id=f"tpl-{len(env.created)}")

    class FakeAudit:
        async def write_quick(self, **kwargs):
            env.audits.append(kwargs)

    monkeypatch.setattr(M, "template_dao", FakeDao())
    monkeypatch.setattr(M, "audit", lambda request, db: FakeAudit())
    monkeypatch.setattr(M, "extract_template_table_fields", lambda *args: env.queued.append(args))
    env.manager = M.DocumentTemplateManager(
        db=object(), request=SimpleNamespace(user=SimpleNamespace(id="u1"))
    )
    return env


async def test_skip_extract_never_queues_and_is_active(template_manager):
    template_id = await template_manager.manager.create_template_record(
        "space-1", "Invoice", FileExtEnum.PDF, "template/Invoice-AbCdEfGhIjKlMnOp.pdf", {},
        skip_extract=True,
    )
    assert template_id == "tpl-1"
    assert template_manager.queued == []
    assert template_manager.created[0].status == DocumentTemplateStatusEnum.active.value


async def test_regular_create_keeps_extracting_empty_field_dict(template_manager):
    manager = template_manager.manager
    await manager.create_template_record("space-1", "A", FileExtEnum.PDF, "template/a.pdf")
    await manager.create_template_record(
        "space-1", "B", FileExtEnum.PDF, "template/b.pdf", {"auto": []}
    )
    assert template_manager.queued == [("tpl-1", "template/a.pdf")]
    assert all(
        schema.status == DocumentTemplateStatusEnum.processing.value
        for schema in template_manager.created
    )
