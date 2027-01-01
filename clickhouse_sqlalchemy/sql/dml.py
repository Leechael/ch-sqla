from __future__ import annotations

from sqlalchemy.sql.dml import (
    Delete as StandardDelete,
    Insert as StandardInsert,
    Update as StandardUpdate,
)

from .selectable import _SettingsMixin

__all__ = (
    'Delete',
    'Insert',
    'Update',
    'delete',
    'insert',
    'update',
)


class Insert(_SettingsMixin, StandardInsert):
    inherit_cache = True


class Update(_SettingsMixin, StandardUpdate):
    inherit_cache = True


class Delete(_SettingsMixin, StandardDelete):
    inherit_cache = True


insert = Insert
update = Update
delete = Delete
