import sqlite3

import pytest

from apiplatform.clients import IdentityClient, connect
from apiplatform.contracts import Limits, NewKey, NewTenant, NewUser, RotateKey, TenantUpdate
from apiplatform.core.errors import ApiError
from apiplatform.core.telemetry import Telemetry
from apiplatform.identity.app import create_app
from apiplatform.identity.store import IdentityStore


@pytest.fixture
def store(tmp_path, clock):
    store = IdentityStore(f"sqlite:///{tmp_path}/identity.db", clock=clock)
    yield store
    store.close()


@pytest.fixture
def tenant(store):
    return store.create_tenant(NewTenant(name="Acme", limits=Limits(requests_per_min=7)))


def refused(fn, *args):
    with pytest.raises(ApiError) as e:
        fn(*args)
    return e.value.status


def test_a_key_identifies_its_tenant_scopes_and_limits(store, tenant):
    key = store.create_key(tenant.id, NewKey(name="ci", scopes=["chat"]))
    principal = store.verify(key.key)
    assert principal.tenant_id == tenant.id
    assert principal.key_id == key.id
    assert principal.scopes == ["chat"]
    assert principal.limits.requests_per_min == 7


def test_the_database_never_holds_the_key(store, tenant, tmp_path):
    key = store.create_key(tenant.id, NewKey(name="ci")).key
    secret = key.split("_", 2)[2]
    dump = "\n".join(sqlite3.connect(tmp_path / "identity.db").iterdump())
    assert "scrypt$" in dump
    assert key not in dump and secret not in dump


def test_wrong_keys_are_refused(store, tenant):
    key = store.create_key(tenant.id, NewKey(name="ci")).key
    for wrong in ("", "nonsense", key[:-1] + ("A" if key[-1] != "A" else "B"), "ak_000000000000_x"):
        assert refused(store.verify, wrong) == 401


def test_listing_shows_the_prefix_only(store, tenant):
    created = store.create_key(tenant.id, NewKey(name="ci"))
    [listed] = store.list_keys(tenant.id)
    assert created.key.startswith(listed.prefix)
    assert not hasattr(listed, "key")


def test_a_revoked_key_stops_working(store, tenant):
    key = store.create_key(tenant.id, NewKey(name="ci"))
    store.revoke_key(tenant.id, key.id)
    assert refused(store.verify, key.key) == 401


def test_rotation_keeps_name_and_scopes_and_honours_the_grace_period(store, tenant, clock):
    old = store.create_key(tenant.id, NewKey(name="ci", scopes=["jobs"]))
    new = store.rotate_key(tenant.id, old.id, grace_s=60)
    assert (new.name, new.scopes) == ("ci", ["jobs"])
    assert store.verify(old.key).key_id == old.id
    clock.tick(61)
    assert refused(store.verify, old.key) == 401
    assert store.verify(new.key).key_id == new.id


def test_a_revoked_key_cannot_be_rotated_back_to_life(store, tenant):
    key = store.create_key(tenant.id, NewKey(name="ci"))
    store.revoke_key(tenant.id, key.id)
    assert refused(store.rotate_key, tenant.id, key.id, 0) == 409


def test_rotating_twice_does_not_extend_the_first_grace_period(store, tenant, clock):
    key = store.create_key(tenant.id, NewKey(name="ci"))
    store.rotate_key(tenant.id, key.id, grace_s=60)
    store.rotate_key(tenant.id, key.id, grace_s=600)
    clock.tick(61)
    assert refused(store.verify, key.key) == 401


def test_a_suspended_tenant_is_refused_until_it_is_active_again(store, tenant):
    key = store.create_key(tenant.id, NewKey(name="ci"))
    store.update_tenant(tenant.id, TenantUpdate(status="suspended"))
    assert refused(store.verify, key.key) == 403
    store.update_tenant(tenant.id, TenantUpdate(status="active"))
    assert store.verify(key.key).tenant_id == tenant.id


def test_new_limits_apply_to_existing_keys(store, tenant):
    key = store.create_key(tenant.id, NewKey(name="ci"))
    store.update_tenant(tenant.id, TenantUpdate(limits=Limits(requests_per_min=99)))
    assert store.verify(key.key).limits.requests_per_min == 99


def test_one_tenant_cannot_touch_the_keys_or_users_of_another(store, tenant):
    other = store.create_tenant(NewTenant(name="Other"))
    key = store.create_key(tenant.id, NewKey(name="ci"))
    user = store.create_user(tenant.id, NewUser(email="ada@acme.test"))
    assert refused(store.revoke_key, other.id, key.id) == 404
    assert refused(store.rotate_key, other.id, key.id, 0) == 404
    assert refused(store.create_key, other.id, NewKey(name="x", user_id=user.id)) == 404
    assert store.list_keys(other.id) == [] and store.list_users(other.id) == []
    assert store.verify(key.key).tenant_id == tenant.id


def test_an_email_is_unique_within_a_tenant(store, tenant):
    store.create_user(tenant.id, NewUser(email="ada@acme.test", role="owner"))
    assert refused(store.create_user, tenant.id, NewUser(email="Ada@acme.test")) == 409
    other = store.create_tenant(NewTenant(name="Other"))
    store.create_user(other.id, NewUser(email="ada@acme.test"))


def test_rotating_the_webhook_secret_replaces_it(store, tenant):
    assert store.webhook_secret(tenant.id).webhook_secret == tenant.webhook_secret
    new = store.rotate_webhook_secret(tenant.id).webhook_secret
    assert new != tenant.webhook_secret and new.startswith("whsec_")
    assert store.webhook_secret(tenant.id).webhook_secret == new


TOKEN = "internal-test-token"


@pytest.fixture
def app(store):
    return create_app(store, internal_token=TOKEN, telemetry=Telemetry(), max_body_bytes=100_000)


@pytest.mark.anyio
async def test_the_client_speaks_the_whole_http_api(app):
    identity = IdentityClient(connect(app, internal_token=TOKEN))
    tenant = await identity.create_tenant(NewTenant(name="Acme"))
    user = await identity.create_user(tenant.id, NewUser(email="ada@acme.test"))
    key = await identity.create_key(tenant.id, NewKey(name="ci", user_id=user.id))
    assert (await identity.verify_key(key.key)).tenant_id == tenant.id
    new = await identity.rotate_key(tenant.id, key.id, RotateKey())
    await identity.revoke_key(tenant.id, new.id)
    assert all(k.revoked_at or k.expires_at for k in await identity.list_keys(tenant.id))
    with pytest.raises(ApiError) as e:
        await identity.verify_key(new.key)
    assert (e.value.status, e.value.code) == (401, "invalid_api_key")
    await identity.aclose()


@pytest.mark.anyio
async def test_the_http_api_needs_the_internal_token(app):
    stranger = IdentityClient(connect(app, internal_token="another-test-token"))
    with pytest.raises(ApiError) as e:
        await stranger.create_tenant(NewTenant(name="Mallory"))
    assert e.value.status == 503, "a platform fault, not the caller's key"
    await stranger.aclose()
