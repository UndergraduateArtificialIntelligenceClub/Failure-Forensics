from datetime import datetime
from secrets import token_urlsafe
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field, StringConstraints
from sqlalchemy import func, select, update

from app.auth import API_KEY_HASHER, ManagementUser
from app.database import DatabaseSession
from app.models import ApiKey, Project

router = APIRouter(prefix="/v1/projects", tags=["projects"])
CapturePolicy = Literal["metadata-only", "sampled", "full"]


class ProjectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    capture_policy: CapturePolicy = "metadata-only"
    retention_days: Annotated[int, Field(gt=0, le=2_147_483_647)]


class ProjectCreated(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    capture_policy: CapturePolicy
    retention_days: int


class ApiKeyCreated(BaseModel):
    id: UUID
    project_id: UUID
    prefix: str
    created_at: datetime
    api_key: str = Field(repr=False)


@router.post("", status_code=status.HTTP_201_CREATED)
def create_project(
    payload: ProjectCreate, owner_user_id: ManagementUser, session: DatabaseSession
) -> ProjectCreated:
    project = Project(
        name=payload.name,
        owner_user_id=owner_user_id,
        capture_policy=payload.capture_policy,
        retention_days=payload.retention_days,
    )
    session.add(project)
    session.flush()
    result = ProjectCreated.model_validate(project)
    session.commit()
    return result


@router.post("/{project_id}/api-keys", status_code=status.HTTP_201_CREATED)
def create_api_key(
    project_id: UUID,
    response: Response,
    owner_user_id: ManagementUser,
    session: DatabaseSession,
) -> ApiKeyCreated:
    project = session.scalar(
        select(Project.id).where(
            Project.id == project_id, Project.owner_user_id == owner_user_id
        )
    )
    if project is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    key_id = uuid4()
    secret = token_urlsafe(32)
    key = ApiKey(
        id=key_id,
        project_id=project,
        prefix=f"ff_{key_id.hex[:8]}",
        key_hash=API_KEY_HASHER.hash(secret),
    )
    session.add(key)
    session.flush()
    result = ApiKeyCreated(
        id=key.id,
        project_id=key.project_id,
        prefix=key.prefix,
        created_at=key.created_at,
        api_key=f"ff_{key_id}.{secret}",
    )
    session.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.delete(
    "/{project_id}/api-keys/{key_id}", status_code=status.HTTP_204_NO_CONTENT
)
def revoke_api_key(
    project_id: UUID,
    key_id: UUID,
    owner_user_id: ManagementUser,
    session: DatabaseSession,
) -> Response:
    owned_projects = select(Project.id).where(Project.owner_user_id == owner_user_id)
    revoked_key_id = session.scalar(
        update(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.project_id == project_id,
            ApiKey.project_id.in_(owned_projects),
        )
        .values(revoked_at=func.coalesce(ApiKey.revoked_at, func.now()))
        .returning(ApiKey.id)
    )
    if revoked_key_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Not found")

    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
