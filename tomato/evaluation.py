from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tomato.auth import Actor, Database, Role, SigningKey, issue_token

router = APIRouter(tags=["Evaluation"])
Count = Annotated[int, Field(strict=True, ge=0, le=1000)]


class Point(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class ActorRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    riders: Count
    restaurants: Count
    customers: Count
    near: Point
    rider_capacity: int = Field(strict=True, ge=1, le=20)


class Fixture(BaseModel):
    id: UUID
    token: str


class RiderFixture(Fixture):
    capacity: int


class ActorBatch(BaseModel):
    riders: list[RiderFixture]
    restaurants: list[Fixture]
    customers: list[Fixture]


async def insert_actors(
    conn: AsyncConnection, role: Role, count: int, near: Point, capacity: int | None = None
) -> list[UUID]:
    ids = await conn.scalars(
        text("""
            INSERT INTO actors (role, is_eval, origin, rider_capacity)
            SELECT :role, true, ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography, :capacity
            FROM generate_series(1, :count)
            RETURNING id
        """),
        {
            "role": role.value,
            "lng": near.lng,
            "lat": near.lat,
            "count": count,
            "capacity": capacity,
        },
    )
    return list(ids)


@router.post("/api/eval/actors")
async def create_actors(
    data: ActorRequest, db: Database, secret: SigningKey, response: Response
) -> ActorBatch:
    """Create synthetic actors at the supplied coordinates. Requires ENABLE_EVAL=true."""
    response.headers["Cache-Control"] = "no-store"
    async with db.begin() as conn:
        riders = await insert_actors(conn, Role.RIDER, data.riders, data.near, data.rider_capacity)
        if riders:
            await conn.execute(
                text("""
                    INSERT INTO rider_locations (rider_id, position)
                    SELECT id, origin FROM actors WHERE id = ANY(:ids)
                """),
                {"ids": riders},
            )
        restaurants = await insert_actors(conn, Role.RESTAURANT, data.restaurants, data.near)
        customers = await insert_actors(conn, Role.CUSTOMER, data.customers, data.near)

        def fixture(actor_id: UUID, role: Role) -> Fixture:
            return Fixture(id=actor_id, token=issue_token(Actor(id=actor_id, role=role), secret))

        return ActorBatch(
            riders=[
                RiderFixture(
                    id=i,
                    token=issue_token(Actor(id=i, role=Role.RIDER), secret),
                    capacity=data.rider_capacity,
                )
                for i in riders
            ],
            restaurants=[fixture(i, Role.RESTAURANT) for i in restaurants],
            customers=[fixture(i, Role.CUSTOMER) for i in customers],
        )
