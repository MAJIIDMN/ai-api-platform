"""Errors end up in logs, so they must not carry what tenants send."""

import pytest
from pydantic import ValidationError
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError

from apiplatform.contracts import ChatMessage
from apiplatform.core.db import Database
from apiplatform.jobs.store import items, metadata

PRIVATE = "the patient has"


def test_a_validation_error_does_not_print_the_input():
    with pytest.raises(ValidationError) as e:
        ChatMessage(role=PRIVATE, content=[PRIVATE])
    assert PRIVATE not in str(e.value)


def test_a_database_error_does_not_print_the_parameters(tmp_path):
    db = Database(f"sqlite:///{tmp_path}/jobs.db", metadata)
    with pytest.raises(IntegrityError) as e, db.write() as connection:
        connection.execute(insert(items).values(job_id="missing", index=0, document=PRIVATE))
    assert PRIVATE not in str(e.value)
    db.close()
