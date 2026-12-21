from orbix.database import ProfileRepository
from orbix.domain import BusinessProfile


def test_profile_versions_and_audit_events_are_persisted(tmp_path):
    repository = ProfileRepository(tmp_path / "orbix.sqlite3")
    initial = BusinessProfile(profile_id="test")

    version_one = repository.load_or_create(initial)
    version_two = repository.save(
        version_one.model_copy(update={"business_name": "Example"}),
        "business_name_updated",
        {"field": "business_name"},
    )

    loaded = repository.load_latest("test")
    events = repository.list_events()

    assert version_one.profile_version == 1
    assert version_two.profile_version == 2
    assert loaded is not None
    assert loaded.business_name == "Example"
    assert len(events) == 2
    assert events[0]["event_type"] == "business_name_updated"
