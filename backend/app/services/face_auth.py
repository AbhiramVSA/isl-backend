"""Face sign-in for the mobile app.

Matching runs here, never on the phone: the Rekognition credentials cannot ship
inside an app. `face_matcher()` picks Amazon Rekognition when a collection is
configured and a mock otherwise, so the flow works end to end before the AWS key
arrives.

Enrollment takes several photos (straight on, then turned a little each way) and
stores them under one Rekognition *user*, so sign-in matches against all of them
rather than a single snapshot. The account keeps that user id.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from collections.abc import Callable
from typing import Any, Protocol, TypeVar

import anyio

from app.core.config import settings

log = logging.getLogger(__name__)

T = TypeVar("T")

ENROLL_PHOTOS = 3
# Same-person check across the enrollment photos. Below the sign-in threshold on
# purpose: the photos are deliberately taken at different angles.
SAME_PERSON_THRESHOLD = 90.0
USER_PREFIX = "acct-"

# Rekognition's reasons for refusing a face, in the words a caller can act on.
_REASONS = {
    "EXCEEDS_MAX_FACES": "Only your face should be in the photo.",
    "SMALL_BOUNDING_BOX": "Hold the phone a little closer to your face.",
    "LOW_BRIGHTNESS": "It is too dark. Move somewhere with more light.",
    "LOW_SHARPNESS": "The photo was blurry. Hold the phone still.",
    "EXTREME_POSE": "Turn your face more towards the camera.",
}
_GENERIC = "Use a photo with just your face in it, well lit and facing the camera."


class FaceError(Exception):
    """The photo cannot be used: no face, several faces, or unreadable."""


class FaceUnavailable(Exception):
    """Face sign-in is not configured on this deployment, or AWS is unreachable."""


class FaceMatcher(Protocol):
    async def enroll(self, account_id: int, images: list[bytes]) -> str:
        """Stores the faces and returns the reference to keep on the account."""

    async def matches(self, account_id: int, face_ref: str, image: bytes) -> bool:
        """Whether the photo is the face enrolled as `face_ref` for this account."""

    async def forget(self, face_ref: str) -> None: ...


class MockFaceMatcher:
    # shortcut: accepts any photo for an enrolled account, so it proves the flow, not
    # the face. Opt-in via FACE_ALLOW_MOCK; set FACE_REKOGNITION_COLLECTION once keyed.
    async def enroll(self, account_id: int, images: list[bytes]) -> str:
        _require_images(images)
        return "mock-" + hashlib.sha256(b"".join(images)).hexdigest()[:24]

    async def matches(self, account_id: int, face_ref: str, image: bytes) -> bool:
        _require_image(image)
        return face_ref.startswith("mock-")

    async def forget(self, face_ref: str) -> None:
        return None


class RekognitionFaceMatcher:
    def __init__(self) -> None:
        import boto3

        self.collection = settings.face_rekognition_collection
        self.client = boto3.client("rekognition", region_name=settings.face_rekognition_region)

    async def enroll(self, account_id: int, images: list[bytes]) -> str:
        _require_images(images)
        await self._aws(self._ensure_collection)
        # A fresh user id per enrollment: the old one stays valid until the new one is saved.
        user_id = f"{USER_PREFIX}{account_id}-{secrets.token_hex(4)}"

        owner = await self._best_user(images[0], settings.face_match_threshold)
        if owner and not owner.startswith(f"{USER_PREFIX}{account_id}-"):
            raise FaceError("This face is already registered to another account.")

        face_ids: list[str] = []
        user_created = False
        try:
            for image in images:
                face_ids.append(await self._index(account_id, image))
            same = await self._aws(
                lambda: self.client.search_faces(
                    CollectionId=self.collection,
                    FaceId=face_ids[0],
                    FaceMatchThreshold=SAME_PERSON_THRESHOLD,
                    MaxFaces=100,
                )
            )
            matched = {m["Face"]["FaceId"] for m in same.get("FaceMatches", [])}
            if not set(face_ids[1:]) <= matched:
                raise FaceError("The photos did not all look like the same person. Try again.")
            await self._aws(
                lambda: self.client.create_user(CollectionId=self.collection, UserId=user_id)
            )
            user_created = True
            result = await self._aws(
                lambda: self.client.associate_faces(
                    CollectionId=self.collection, UserId=user_id, FaceIds=face_ids
                )
            )
            if result.get("UnsuccessfulFaceAssociations"):
                raise FaceError("The photos could not be saved together. Try again.")
        except BaseException:
            await self._cleanup(face_ids, user_id if user_created else None)
            raise
        return user_id

    async def matches(self, account_id: int, face_ref: str, image: bytes) -> bool:
        _require_image(image)
        if not face_ref.startswith(USER_PREFIX):
            return await self._matches_single_face(account_id, face_ref, image)
        # 1:1, not 1:N: the match must be this account's own user.
        return await self._best_user(image, settings.face_match_threshold) == face_ref

    async def forget(self, face_ref: str) -> None:
        if not face_ref.startswith(USER_PREFIX):
            await self._aws(
                lambda: self.client.delete_faces(CollectionId=self.collection, FaceIds=[face_ref])
            )
            return
        face_ids: list[str] = []
        token: str | None = None
        while True:
            kwargs: dict[str, Any] = {"CollectionId": self.collection, "UserId": face_ref}
            if token:
                kwargs["NextToken"] = token
            page = await self._aws(lambda kwargs=kwargs: self.client.list_faces(**kwargs))
            face_ids += [face["FaceId"] for face in page.get("Faces", [])]
            token = page.get("NextToken")
            if not token:
                break
        await self._cleanup(face_ids, face_ref, strict=True)

    async def _index(self, account_id: int, image: bytes) -> str:
        result = await self._aws(
            lambda: self.client.index_faces(
                CollectionId=self.collection,
                Image={"Bytes": image},
                ExternalImageId=str(account_id),
                MaxFaces=1,
                QualityFilter="AUTO",
            )
        )
        records = result.get("FaceRecords", [])
        reasons = [r for face in result.get("UnindexedFaces", []) for r in face.get("Reasons", [])]
        if len(records) == 1 and not reasons:
            return records[0]["Face"]["FaceId"]
        await self._cleanup([r["Face"]["FaceId"] for r in records], None)
        if not records and not reasons:
            raise FaceError("No face was found in that photo.")
        raise FaceError(next((_REASONS[r] for r in reasons if r in _REASONS), _GENERIC))

    async def _best_user(self, image: bytes, threshold: float) -> str | None:
        result = await self._aws(
            lambda: self.client.search_users_by_image(
                CollectionId=self.collection,
                Image={"Bytes": image},
                UserMatchThreshold=threshold,
                MaxUsers=1,
            )
        )
        matches = result.get("UserMatches", [])
        return matches[0]["User"]["UserId"] if matches else None

    async def _matches_single_face(self, account_id: int, face_id: str, image: bytes) -> bool:
        """Accounts enrolled before multi-photo enrollment hold one face id."""
        result = await self._aws(
            lambda: self.client.search_faces_by_image(
                CollectionId=self.collection,
                Image={"Bytes": image},
                FaceMatchThreshold=settings.face_match_threshold,
                MaxFaces=5,
            )
        )
        return any(
            m["Face"]["FaceId"] == face_id and m["Face"].get("ExternalImageId") == str(account_id)
            for m in result.get("FaceMatches", [])
        )

    async def _cleanup(
        self, face_ids: list[str], user_id: str | None, strict: bool = False
    ) -> None:
        """Removes faces and the user. Best effort during a failed enrollment."""
        try:
            if face_ids:
                await self._aws(
                    lambda: self.client.delete_faces(CollectionId=self.collection, FaceIds=face_ids)
                )
            if user_id:
                await self._aws(
                    lambda: self.client.delete_user(CollectionId=self.collection, UserId=user_id)
                )
        except (FaceError, FaceUnavailable):
            if strict:
                raise
            log.warning("face cleanup failed for %s faces, user %s", len(face_ids), user_id)

    async def _aws(self, call: Callable[[], T]) -> T:
        """Runs a boto3 call off the event loop and turns AWS errors into ours."""
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return await anyio.to_thread.run_sync(call)
        except ClientError as error:
            code = error.response.get("Error", {}).get("Code")
            if code == "InvalidParameterException":
                raise FaceError("No face was found in that photo.") from error
            log.warning("rekognition error %s", code)
            raise FaceUnavailable(
                "Face sign-in is unavailable right now. Use your passcode."
            ) from error
        except BotoCoreError as error:
            log.warning("rekognition unreachable: %s", error)
            raise FaceUnavailable(
                "Face sign-in is unavailable right now. Use your passcode."
            ) from error

    def _ensure_collection(self) -> None:
        try:
            self.client.create_collection(CollectionId=self.collection)
        except self.client.exceptions.ResourceAlreadyExistsException:
            pass


def _require_image(image: bytes) -> None:
    if len(image) < 1024:
        raise FaceError("That photo did not come through. Try again.")


def _require_images(images: list[bytes]) -> None:
    if len(images) != ENROLL_PHOTOS:
        raise FaceError(f"Registering a face takes {ENROLL_PHOTOS} photos.")
    for image in images:
        _require_image(image)


_matcher: FaceMatcher | None = None


def face_matcher() -> FaceMatcher:
    global _matcher
    if _matcher is None:
        if settings.face_rekognition_collection:
            _matcher = RekognitionFaceMatcher()
        elif settings.face_allow_mock or settings.environment == "test":
            _matcher = MockFaceMatcher()
        else:
            # The mock accepts any photo; on a real deployment that is an open door.
            raise FaceUnavailable(
                "Face sign-in isn't set up on this server yet. Use your passcode."
            )
    return _matcher
