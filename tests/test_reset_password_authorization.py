"""Authorization tests for the authenticated password-reset endpoint.

The endpoint may only reset the password of the user who owns the bearer
token (or API key). Passing another account's email must be rejected and must
leave that account's password untouched.
"""

from types import SimpleNamespace

import pytest
from docy.api.v1.auth import reset_password
from docy.exceptions.exception import NoPermission
from docy.services.auth.utils.password import check_password, make_password
from docy.services.auth.utils.user import get_user_model

OLD_PASSWORD = "Old-Password-42!"
NEW_PASSWORD = "New-Password-84!"


async def _create_user(db, username: str, email: str):
    user = get_user_model()(
        username=username,
        email=email,
        password=make_password(OLD_PASSWORD),
        is_active=True,
    )
    db.add(user)
    await db.commit()
    await db.refresh(user)
    return user


def _request_for(user):
    return SimpleNamespace(user=user)


async def test_cross_user_reset_is_rejected(db):
    alice = await _create_user(db, "alice", "alice@example.com")
    bob = await _create_user(db, "bob", "bob@example.com")
    form = SimpleNamespace(email=bob.email, password=NEW_PASSWORD)

    with pytest.raises(NoPermission):
        await reset_password(
            request=_request_for(alice),
            form_data=form,
            token="unused",
            db=db,
        )

    await db.refresh(alice)
    await db.refresh(bob)
    assert check_password(OLD_PASSWORD, alice.password)
    assert check_password(OLD_PASSWORD, bob.password)
    assert not check_password(NEW_PASSWORD, bob.password)


async def test_own_password_reset_is_allowed(db):
    alice = await _create_user(db, "alice", "alice@example.com")
    form = SimpleNamespace(email=alice.email, password=NEW_PASSWORD)

    await reset_password(
        request=_request_for(alice),
        form_data=form,
        token="unused",
        db=db,
    )

    await db.refresh(alice)
    assert check_password(NEW_PASSWORD, alice.password)
    assert not check_password(OLD_PASSWORD, alice.password)


async def test_reset_without_authenticated_user_is_rejected(db):
    alice = await _create_user(db, "alice", "alice@example.com")
    form = SimpleNamespace(email=alice.email, password=NEW_PASSWORD)

    with pytest.raises(NoPermission):
        await reset_password(
            request=SimpleNamespace(user=None),
            form_data=form,
            token="unused",
            db=db,
        )
