"""RekognitionFaceMatcher against a fake boto3 client: enrollment, matching, cleanup."""

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from app.services import face_auth
from app.services.face_auth import FaceError, FaceUnavailable, RekognitionFaceMatcher

IMG = b"\xff\xd8" + b"0" * 4096


class FakeRekognition:
    class exceptions:
        class ResourceAlreadyExistsException(Exception):
            pass

    def __init__(self, *, unindexed=None, others_match=True, existing_user=None):
        self.faces: dict[str, str | None] = {}  # face id -> user id
        self.users: set[str] = set()
        self.unindexed = unindexed or []
        self.others_match = others_match
        self.existing_user = existing_user
        self.down = False

    def _check(self):
        if self.down:
            raise EndpointConnectionError(endpoint_url="https://rekognition")

    def create_collection(self, **_):
        raise self.exceptions.ResourceAlreadyExistsException()

    def index_faces(self, **_):
        self._check()
        if self.unindexed:
            return {"FaceRecords": [], "UnindexedFaces": [{"Reasons": self.unindexed}]}
        face_id = f"f{len(self.faces) + 1}"
        self.faces[face_id] = None
        return {"FaceRecords": [{"Face": {"FaceId": face_id}}], "UnindexedFaces": []}

    def search_faces(self, FaceId, **_):
        others = [f for f in self.faces if f != FaceId] if self.others_match else []
        return {"FaceMatches": [{"Face": {"FaceId": f}} for f in others]}

    def search_users_by_image(self, **_):
        self._check()
        user = self.existing_user or next(iter(self.users), None)
        return {"UserMatches": [{"User": {"UserId": user}}] if user else []}

    def create_user(self, UserId, **_):
        self.users.add(UserId)

    def associate_faces(self, UserId, FaceIds, **_):
        for face_id in FaceIds:
            self.faces[face_id] = UserId
        return {"AssociatedFaces": [{"FaceId": f} for f in FaceIds]}

    def list_faces(self, UserId, **_):
        return {"Faces": [{"FaceId": f} for f, u in self.faces.items() if u == UserId]}

    def delete_faces(self, FaceIds, **_):
        for face_id in FaceIds:
            self.faces.pop(face_id, None)

    def delete_user(self, UserId, **_):
        self.users.discard(UserId)


def matcher(fake: FakeRekognition) -> RekognitionFaceMatcher:
    m = RekognitionFaceMatcher.__new__(RekognitionFaceMatcher)
    m.collection, m.client = "test", fake
    return m


async def test_enroll_stores_three_faces_under_one_user_then_matches():
    fake = FakeRekognition()
    m = matcher(fake)
    user = await m.enroll(7, [IMG] * 3)
    assert user.startswith("acct-7-")
    assert sorted(fake.faces.values()) == [user] * 3
    assert await m.matches(7, user, IMG)
    await m.forget(user)
    assert fake.faces == {} and fake.users == set()


async def test_bad_photo_gives_an_actionable_reason_and_leaves_nothing_behind():
    fake = FakeRekognition(unindexed=["LOW_BRIGHTNESS"])
    with pytest.raises(FaceError, match="too dark"):
        await matcher(fake).enroll(7, [IMG] * 3)
    assert fake.faces == {} and fake.users == set()


async def test_different_people_are_refused():
    fake = FakeRekognition(others_match=False)
    with pytest.raises(FaceError, match="same person"):
        await matcher(fake).enroll(7, [IMG] * 3)
    assert fake.faces == {} and fake.users == set()


async def test_face_already_on_another_account_is_refused():
    fake = FakeRekognition(existing_user="acct-99-abcd")
    with pytest.raises(FaceError, match="another account"):
        await matcher(fake).enroll(7, [IMG] * 3)
    assert fake.faces == {}


async def test_someone_elses_user_does_not_match():
    fake = FakeRekognition(existing_user="acct-99-abcd")
    assert not await matcher(fake).matches(7, "acct-7-1234", IMG)


async def test_aws_outage_is_unavailable_not_a_crash():
    fake = FakeRekognition()
    fake.down = True
    with pytest.raises(FaceUnavailable):
        await matcher(fake).matches(7, "acct-7-1234", IMG)


async def test_no_face_in_photo_is_a_face_error():
    fake = FakeRekognition()

    def no_face(**_):
        raise ClientError({"Error": {"Code": "InvalidParameterException"}}, "SearchUsersByImage")

    fake.search_users_by_image = no_face
    with pytest.raises(FaceError, match="No face"):
        await matcher(fake).matches(7, "acct-7-1234", IMG)


def test_enroll_photo_count_is_three():
    assert face_auth.ENROLL_PHOTOS == 3
