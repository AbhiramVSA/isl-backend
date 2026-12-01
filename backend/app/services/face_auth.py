"""Face sign-in for the mobile app.

Matching runs here, never on the phone: the Rekognition credentials cannot ship
inside an app. `face_matcher()` picks Amazon Rekognition when a collection is
configured and a mock otherwise, so the flow works end to end before the AWS key
arrives.
"""

from __future__ import annotations

import hashlib
from typing import Protocol

import anyio

from app.core.config import settings


class FaceError(Exception):
    """The photo cannot be used: no face, several faces, or unreadable."""


class FaceUnavailable(Exception):
    """Face sign-in is not configured on this deployment."""


class FaceMatcher(Protocol):
    async def enroll(self, account_id: int, image: bytes) -> str:
        """Stores the face and returns its id, to be kept on the account."""

    async def matches(self, account_id: int, face_id: str, image: bytes) -> bool:
        """Whether the photo is the face enrolled as `face_id` for this account."""

    async def forget(self, face_id: str) -> None: ...


class MockFaceMatcher:
    # shortcut: accepts any photo for an enrolled account, so it proves the flow, not
    # the face. Opt-in via FACE_ALLOW_MOCK; set FACE_REKOGNITION_COLLECTION once keyed.
    async def enroll(self, account_id: int, image: bytes) -> str:
        _require_image(image)
        return "mock-" + hashlib.sha256(image).hexdigest()[:24]

    async def matches(self, account_id: int, face_id: str, image: bytes) -> bool:
        _require_image(image)
        return face_id.startswith("mock-")

    async def forget(self, face_id: str) -> None:
        return None


class RekognitionFaceMatcher:
    def __init__(self) -> None:
        import boto3

        self.collection = settings.face_rekognition_collection
        self.client = boto3.client("rekognition", region_name=settings.face_rekognition_region)

    async def enroll(self, account_id: int, image: bytes) -> str:
        _require_image(image)
        await anyio.to_thread.run_sync(self._ensure_collection)
        result = await anyio.to_thread.run_sync(
            lambda: self.client.index_faces(
                CollectionId=self.collection,
                Image={"Bytes": image},
                ExternalImageId=str(account_id),
                MaxFaces=1,
                QualityFilter="AUTO",
            )
        )
        records = result.get("FaceRecords", [])
        if len(records) != 1 or result.get("UnindexedFaces"):
            for record in records:
                await self.forget(record["Face"]["FaceId"])
            raise FaceError(
                "Use a photo with just your face in it, well lit and facing the camera."
            )
        return records[0]["Face"]["FaceId"]

    async def matches(self, account_id: int, face_id: str, image: bytes) -> bool:
        _require_image(image)
        try:
            result = await anyio.to_thread.run_sync(
                lambda: self.client.search_faces_by_image(
                    CollectionId=self.collection,
                    Image={"Bytes": image},
                    FaceMatchThreshold=settings.face_match_threshold,
                    MaxFaces=5,
                )
            )
        except self.client.exceptions.InvalidParameterException as error:
            raise FaceError("No face was found in that photo.") from error
        # 1:1, not 1:N: the best match must be this account's own enrolled face.
        return any(
            match["Face"]["FaceId"] == face_id
            and match["Face"].get("ExternalImageId") == str(account_id)
            for match in result.get("FaceMatches", [])
        )

    async def forget(self, face_id: str) -> None:
        await anyio.to_thread.run_sync(
            lambda: self.client.delete_faces(CollectionId=self.collection, FaceIds=[face_id])
        )

    def _ensure_collection(self) -> None:
        try:
            self.client.create_collection(CollectionId=self.collection)
        except self.client.exceptions.ResourceAlreadyExistsException:
            pass


def _require_image(image: bytes) -> None:
    if len(image) < 1024:
        raise FaceError("That photo did not come through. Try again.")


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
